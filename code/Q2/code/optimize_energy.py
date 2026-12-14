"""能耗优先的多目标搜索：补全 M–E 权衡前沿。

三种模式（--mode）：
  minE   纯节能：score = E + 1e-4·M，暖启动自能耗最低 K19 及全部存档；
  lam    标量化：score = M + lam·E（lam 越大越省电），扫不同权重；
  McapE  ε-约束：硬拒绝 M > mcap，再最小化 E（score = E + 1e-4·M）。

硬门槛与 optimize_further 一致：SOC>=20%、31 箱硬时限、软箱迟到 L=0、K<=kmax。
暖启动自 5_结果数据 与 5_结果数据/进一步优化 下所有最终方案 JSON。

用法：
  python optimize_energy.py --mode minE  --kmax 24 --iters 40000 --seed 1
  python optimize_energy.py --mode lam   --lam 5   --kmax 24 --iters 40000 --seed 1
  python optimize_energy.py --mode McapE --mcap 6600 --kmax 24 --iters 40000 --seed 1
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
from project_paths import DATA, RESULTS  # noqa: E402
sys.path.insert(0, str(ROOT))

from common import Case  # noqa: E402
import model as M  # noqa: E402
import search as S  # noqa: E402

SOC_MIN = 20.0
OPS = ("box_move", "box_swap", "route_merge", "route_split", "stop_reorder", "type_change")
OUT = RESULTS / "进一步优化"
OUT.mkdir(exist_ok=True)

# 能耗导向的定向算子：把"满载率低"的 C 型架次里的货并到其他架次或拆给 A/B，
# 或把 A/B 的小架次并入相邻区链，减少空载返航。这里复用 route_merge 已能合并，
# 额外加一个"最低能耗比架次优先合并"的偏置在 SA 邻域选择中体现。
EXTRA_OPS = ("route_merge",)  # 节能主要靠合并架次减少返航


def feasible(sm, k_max, mcap=None):
    return (sm["hard_violations"] == 0
            and sm["min_soc_pct"] + 1e-8 >= SOC_MIN
            and sm["K_sorties"] <= k_max
            and sm["L_soft_weighted_tardiness"] <= 1e-9
            and (mcap is None or sm["M_makespan_s"] <= mcap + 1e-6))


def score_of(sm, mode, lam, mcap):
    if mode == "minE":
        return sm["E_energy_kwh"] + 1e-4 * sm["M_makespan_s"]
    if mode == "lam":
        return sm["M_makespan_s"] + lam * sm["E_energy_kwh"]
    if mode == "McapE":
        return sm["E_energy_kwh"] + 1e-4 * sm["M_makespan_s"]
    raise ValueError(mode)


def load_seeds(case):
    files = []
    for d in (RESULTS, OUT):
        files += sorted(p for p in d.glob("最终方案_*.json") if not p.stem.endswith("_audit"))
        files += sorted(p for p in d.glob("opt_*.json") if not p.stem.endswith("_audit"))
    seen = set()
    specs = []
    for p in files:
        if p.name in seen:
            continue
        seen.add(p.name)
        try:
            specs.append(M.specs_from_file(case, p))
        except Exception:
            continue
    return specs


def search(case, seeds, score_fn, k_max, iterations, seed, mcap, lam):
    engine = S.Engine(case)
    rng = random.Random(seed)
    vals = [(sp, engine.evaluate(sp, seed)) for sp in seeds]
    feas = [(sp, ev) for sp, ev in vals if ev is not None and feasible(ev["summary"], k_max, mcap)]
    if not feas:
        return None, None, []
    best_sp, best_ev = min(feas, key=lambda x: score_fn(x[1]["summary"]))
    cur_sp, cur_ev = best_sp, best_ev
    cur_sc = score_fn(cur_ev["summary"])
    best_sc = cur_sc
    archive = []

    def record(sp, ev):
        m = ev["summary"]
        for e in archive:
            if (e["summary"]["M_makespan_s"] <= m["M_makespan_s"]
                    and e["summary"]["E_energy_kwh"] <= m["E_energy_kwh"]
                    and e["summary"]["K_sorties"] <= m["K_sorties"]):
                return
        archive[:] = [e for e in archive if not (
            m["M_makespan_s"] <= e["summary"]["M_makespan_s"]
            and m["E_energy_kwh"] <= e["summary"]["E_energy_kwh"]
            and m["K_sorties"] <= e["summary"]["K_sorties"])]
        archive.append({"summary": m, "specs": sp})

    record(best_sp, best_ev)
    # 节能偏置：route_merge 权重提高，type_change 次之（换机型压低能耗比）
    w = {"route_merge": 1.5, "type_change": 1.3, "box_move": 1.0, "box_swap": 1.0,
         "route_split": 0.9, "stop_reorder": 0.8}
    ops = list(w.keys())
    probs = [w[o] for o in ops]

    for k in range(iterations):
        if k and k % max(5000, iterations // 8) == 0:
            cur_sp, cur_ev, cur_sc = best_sp, best_ev, best_sc
            for _ in range(rng.randint(1, 3)):
                cand = S.mutate(cur_sp, rng.choice(OPS), rng, engine)
                if cand is not None:
                    cur_sp = cand
        op = rng.choices(ops, weights=probs, k=1)[0]
        cand = S.mutate(cur_sp, op, rng, engine)
        if cand is None:
            continue
        ce = engine.evaluate(cand, seed + k + 1)
        if ce is None or not feasible(ce["summary"], k_max, mcap):
            continue
        cs = score_fn(ce["summary"])
        temp = 0.06 * (1 - k / iterations) + 0.003
        if cs <= cur_sc or rng.random() < math.exp(-min(500.0, (cs - cur_sc) / temp)):
            cur_sp, cur_ev, cur_sc = cand, ce, cs
        if cs < best_sc - 1e-12:
            best_sp, best_ev, best_sc = cand, ce, cs
            record(cand, ce)
    return best_sp, best_ev, archive


def dump(name, specs, ev, k_max, obj_desc, seed, mode, lam, mcap):
    sm = ev["summary"]
    sorties = [{"type": sp.type, "stops": [{"area": a, "boxes": list(ids)} for a, ids in sp.stops]}
               for sp in specs]
    out = {"name": name, "objective": obj_desc, "mode": mode, "lam": lam, "mcap": mcap,
           "k_max": k_max, "seed": seed, "summary": sm, "sorties": sorties,
           "deliveries": ev["deliveries"], "dispatch_order": ev["dispatch_order"]}
    (OUT / f"{name}.json").write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    return out


def line(tag, sm):
    return (f"{tag:30s} M={sm['M_makespan_s']:8.2f}s  E={sm['E_energy_kwh']:6.3f}kWh  "
            f"K={sm['K_sorties']:2d}  SOC={sm['min_soc_pct']:6.2f}%  "
            f"slack={sm['min_hard_slack_s']:6.1f}s  M+2E={sm['M_makespan_s']+2*sm['E_energy_kwh']:8.2f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=["minE", "lam", "McapE"])
    ap.add_argument("--lam", type=float, default=2.0)
    ap.add_argument("--mcap", type=float, default=None)
    ap.add_argument("--kmax", type=int, default=24)
    ap.add_argument("--iters", type=int, default=40000)
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()

    if args.mode == "lam":
        desc = f"min(M+{args.lam:g}E)"
    elif args.mode == "McapE":
        desc = f"min E s.t. M<={args.mcap:g}"
    else:
        desc = "min(E+1e-4·M)"

    t0 = time.perf_counter()
    case = Case(DATA)
    seeds = load_seeds(case)
    print(f"seeds={len(seeds)}  mode={args.mode} lam={args.lam} mcap={args.mcap} "
          f"kmax={args.kmax} iters={args.iters} seed={args.seed}", flush=True)

    def sc(sm):
        return score_of(sm, args.mode, args.lam, args.mcap)

    best_sp, best_ev, archive = search(case, seeds, sc, args.kmax, args.iters, args.seed,
                                       args.mcap, args.lam)
    if best_sp is None:
        print("no feasible seed (Mcap 可能过低，无满足该时间预算的暖启动)", flush=True)
        return

    tag = f"en_{args.mode}"
    if args.mode == "lam":
        tag += f"_l{args.lam:g}"
    elif args.mode == "McapE":
        tag += f"_c{args.mcap:g}"
    tag += f"_s{args.seed}"
    dump(tag, best_sp, best_ev, args.kmax, desc, args.seed, args.mode, args.lam, args.mcap)
    print("\n=== best ===", flush=True)
    print(line(tag, best_ev["summary"]), flush=True)

    print(f"\n=== archive ({len(archive)} non-dominated) ===", flush=True)
    for e in sorted(archive, key=lambda e: e["summary"]["M_makespan_s"]):
        print(line("  frontier", e["summary"]), flush=True)

    print(f"\nelapsed {time.perf_counter()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
