"""多目标权重扫描：在 SOC≥22%、硬时限、软箱不迟到（L=0）硬门槛下，
对 M(完成时间)/E(能耗)/K(架次) 做不同权重组合，绘制帕累托前沿。

保留 23 架次时间优先解（最终方案_时间优先_K23.json）不动，只作种子与对照。

方向：
  A) K 扫描：k_max ∈ {19..24}，纯 min-M —— 回答"每少一个架次要慢多少"；
  B) 权重剖面（k_max=24）：M / M+K / M+E / M+E+K / E 五档 —— 回答"换个权重有没有更合适"。
"""
from __future__ import annotations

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

SOC_MIN = 22.0
OPS = ("box_move", "box_swap", "route_merge", "route_split", "stop_reorder", "type_change")
OUT = RESULTS / "权重扫描"
OUT.mkdir(exist_ok=True)


def feasible(sm, k_max):
    return (sm["hard_violations"] == 0
            and sm["min_soc_pct"] + 1e-8 >= SOC_MIN
            and sm["K_sorties"] <= k_max
            and sm["L_soft_weighted_tardiness"] <= 1e-9)


def search(case, seeds, score_fn, k_max, iterations, seed):
    engine = S.Engine(case)
    rng = random.Random(seed)
    vals = [(sp, engine.evaluate(sp, seed)) for sp in seeds]
    feas = [(sp, ev) for sp, ev in vals if ev is not None and feasible(ev["summary"], k_max)]
    assert feas, "no feasible seed"
    best_sp, best_ev = min(feas, key=lambda x: score_fn(x[1]["summary"]))
    cur_sp, cur_ev = best_sp, best_ev
    cur_sc = score_fn(cur_ev["summary"])
    for k in range(iterations):
        op = rng.choice(OPS)
        cand = S.mutate(cur_sp, op, rng, engine)
        if cand is None:
            continue
        ce = engine.evaluate(cand, seed + k + 1)
        if ce is None or not feasible(ce["summary"], k_max):
            continue
        cs = score_fn(ce["summary"])
        temp = 0.08 * (1 - k / iterations) + 0.004
        if cs <= cur_sc or rng.random() < math.exp(-min(500.0, (cs - cur_sc) / temp)):
            cur_sp, cur_ev, cur_sc = cand, ce, cs
        if cs < score_fn(best_ev["summary"]):
            best_sp, best_ev = cand, ce
    return best_sp, best_ev


def dump(name, specs, ev, k_max, score_desc):
    sm = ev["summary"]
    sorties = [{"type": sp.type, "stops": [{"area": a, "boxes": list(ids)} for a, ids in sp.stops]}
               for sp in specs]
    out = {"name": name, "score": score_desc, "k_max": k_max, "summary": sm,
           "sorties": sorties, "deliveries": ev["deliveries"],
           "dispatch_order": ev["dispatch_order"]}
    (OUT / f"{name}.json").write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    return out


def line(name, sm, extra=""):
    return (f"{name:24s} M={sm['M_makespan_s']:8.1f}s  E={sm['E_energy_kwh']:6.3f}kWh  "
            f"K={sm['K_sorties']:2d}  SOC={sm['min_soc_pct']:6.2f}%  "
            f"slack={sm['min_hard_slack_s']:6.1f}s{extra}")


def pareto(rows):
    """rows: list of dict(summary=...); 返回非支配子集（M/E/K 三目标，L 均 0）。"""
    keep = []
    for r in rows:
        s = r["summary"]
        dominated = any(o["summary"]["M_makespan_s"] <= s["M_makespan_s"] + 1e-6
                        and o["summary"]["E_energy_kwh"] <= s["E_energy_kwh"] + 1e-6
                        and o["summary"]["K_sorties"] <= s["K_sorties"]
                        and (o is not r) for o in rows)
        if not dominated:
            keep.append(r)
    return keep


def main():
    t0 = time.perf_counter()
    case = Case(DATA)
    # 公开版直接从提交的方案提取种子，不依赖赛中工作目录。
    seeds = [M.specs_from_file(case, p) for p in sorted(RESULTS.glob("最终方案_*.json"))
             if not p.stem.endswith("_audit")]
    profiles = [
        ("A_K19", "minM", lambda s: s["M_makespan_s"], 19),
        ("A_K20", "minM", lambda s: s["M_makespan_s"], 20),
        ("A_K21", "minM", lambda s: s["M_makespan_s"], 21),
        ("A_K22", "minM", lambda s: s["M_makespan_s"], 22),
        ("A_K23", "minM", lambda s: s["M_makespan_s"], 23),
        ("A_K24", "minM", lambda s: s["M_makespan_s"], 24),
        ("B_MK", "M+2000*K", lambda s: s["M_makespan_s"] + 2000 * s["K_sorties"], 24),
        ("B_ME", "M+5*E", lambda s: s["M_makespan_s"] + 5 * s["E_energy_kwh"], 24),
        ("B_MEK", "0.02*M+0.1*E+500*K",
         lambda s: 0.02 * s["M_makespan_s"] + 0.1 * s["E_energy_kwh"] + 500 * s["K_sorties"], 24),
        ("B_E", "E+0.005*M", lambda s: s["E_energy_kwh"] + 0.005 * s["M_makespan_s"], 24),
    ]

    results = []
    for i, (name, desc, fn, kmax) in enumerate(profiles):
        sp, ev = search(case, seeds, fn, kmax, 20000, 20260020 + i)
        dump(name, sp, ev, kmax, desc)
        results.append({"name": name, "score": desc, "k_max": kmax, "summary": ev["summary"]})
        print(line(name, ev["summary"]), flush=True)

    print("\n=== 帕累托前沿（M/E/K 非支配，L 均 =0，SOC≥22%）===")
    for r in sorted(pareto(results), key=lambda x: x["summary"]["M_makespan_s"]):
        print(line(r["name"], r["summary"]), flush=True)

    print(f"\n总耗时 {time.perf_counter()-t0:.0f}s；结果存于 {OUT}")
    (OUT / "_frontier.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
