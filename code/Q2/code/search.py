"""逐箱交接口径下的定向 ALNS 搜索。

目标：在硬约束（硬截止、返航余量）内，优先压低最低返航 SOC 缺口与架次数
（SOC≥22%、K≤18 作为运营门槛），再依次压低 L、M、E。含一个专门把低 SOC
架次的箱子搬去有余量架次的定向算子（soc_rebalance），用于跨越 SOC 门槛。
"""
from __future__ import annotations

import json
import math
import random
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from common import Case, vincenty_m
import model as M

SOC_MIN = 22.0
K_MAX = 18
INNER_ITERS = 120  # 内层次序搜索迭代数（快速但避免贪心假阴性）


def score(sched: dict) -> float:
    s = sched["summary"]
    if s["hard_violations"] > 0:
        return 1e9 + 1e6 * s["hard_violations"] + s["hard_lateness_s"]
    soc_viol = max(0.0, SOC_MIN - s["min_soc_pct"])
    k_viol = max(0, s["K_sorties"] - K_MAX)
    return (1e6 * soc_viol + 1e6 * k_viol
            + s["L_soft_weighted_tardiness"]
            + 0.01 * s["M_makespan_s"]
            + 0.1 * s["E_energy_kwh"])


def feasible(sched: dict, *, soc_min: float = SOC_MIN, k_max: int = K_MAX) -> bool:
    s = sched["summary"]
    return (s["hard_violations"] == 0
            and s["min_soc_pct"] + 1e-8 >= soc_min
            and s["K_sorties"] <= k_max)


class Engine:
    def __init__(self, case: Case):
        self.case = case
        self.evaluator = M.Evaluator(case)
        self.task_cache: dict[M.Spec, M.Task | None] = {}
        self.evaluations = 0

    def task(self, spec: M.Spec) -> M.Task | None:
        if spec in self.task_cache:
            return self.task_cache[spec]
        t = M.build_task(self.case, self.evaluator, spec)
        self.task_cache[spec] = t
        return t

    def evaluate(self, specs, seed: int) -> dict | None:
        tasks = tuple(self.task(s) for s in specs)
        if any(t is None for t in tasks):
            return None
        self.evaluations += 1
        # 保留读入解本身的好次序（identity）作为种子，再叠加紧度序，避免贪心假阴性
        seeds = [tuple(range(len(tasks))), M.mix_order(self.case, tasks)]
        return M.order_search(self.case, tasks, seeds, "L", seed, INNER_ITERS)

    def energy_ratio(self, spec: M.Spec) -> float:
        t = self.task(spec)
        if t is None:
            return math.inf
        return t.energy / self.case.drones[spec.type].energy_kwh


# ---------------------------------------------------------------------------
# 邻域算子
# ---------------------------------------------------------------------------

def remove_box(spec: M.Spec, bid: str) -> M.Spec | None:
    stops = tuple((a, tuple(x for x in ids if x != bid)) for a, ids in spec.stops)
    stops = tuple((a, ids) for a, ids in stops if ids)
    return M.Spec(spec.type, stops) if stops else None


def insert_box(spec: M.Spec, bid: str, area: str, rng: random.Random) -> M.Spec:
    stops = list(spec.stops)
    same = [i for i, (a, _) in enumerate(stops) if a == area]
    if same and rng.random() < 0.8:
        i = rng.choice(same)
        a, ids = stops[i]
        stops[i] = (a, ids + (bid,))
    else:
        stops.insert(rng.randrange(len(stops) + 1), (area, (bid,)))
    return M.Spec(spec.type, tuple(stops))


def mutate(specs, op: str, rng: random.Random, engine: Engine):
    case = engine.case
    items = list(specs)
    n = len(items)
    if op == "box_move":
        i, j = rng.sample(range(n), 2)
        bid = rng.choice(items[i].ids)
        src = remove_box(items[i], bid)
        if src is None:
            return None
        items[i] = src
        items[j] = insert_box(items[j], bid, case.boxes[bid].area, rng)
    elif op == "box_swap":
        i, j = rng.sample(range(n), 2)
        a, b = rng.choice(items[i].ids), rng.choice(items[j].ids)
        left, right = remove_box(items[i], a), remove_box(items[j], b)
        if left is None or right is None:
            return None
        items[i] = insert_box(left, b, case.boxes[b].area, rng)
        items[j] = insert_box(right, a, case.boxes[a].area, rng)
    elif op == "route_merge":
        i, j = sorted(rng.sample(range(n), 2))
        left, right = items[i], items[j]
        stops = (left.stops + right.stops) if rng.random() < 0.5 else (right.stops + left.stops)
        if rng.random() < 0.5:
            merged = []
            for area, ids in stops:
                old = next((k for k, (a, _) in enumerate(merged) if a == area), None)
                if old is None:
                    merged.append((area, ids))
                else:
                    merged[old] = (area, merged[old][1] + ids)
            stops = tuple(merged)
        items[i] = M.Spec(rng.choice((left.type, right.type, "A", "B", "C")), stops)
        items.pop(j)
    elif op == "route_split":
        eligible = [i for i, s in enumerate(items) if len(s.ids) >= 2]
        if not eligible:
            return None
        i = rng.choice(eligible)
        s = items[i]
        if len(s.stops) > 1 and rng.random() < 0.65:
            cut = rng.randrange(1, len(s.stops))
            first, second = s.stops[:cut], s.stops[cut:]
        else:
            chosen = set(rng.sample(s.ids, rng.randrange(1, len(s.ids))))
            first = tuple((a, tuple(x for x in ids if x in chosen)) for a, ids in s.stops)
            second = tuple((a, tuple(x for x in ids if x not in chosen)) for a, ids in s.stops)
            first = tuple((a, ids) for a, ids in first if ids)
            second = tuple((a, ids) for a, ids in second if ids)
        items[i] = M.Spec(s.type, first)
        items.insert(rng.randrange(n + 1), M.Spec(rng.choice((s.type, "A", "B", "C")), second))
    elif op == "stop_reorder":
        eligible = [i for i, s in enumerate(items) if len(s.stops) > 1]
        if not eligible:
            return None
        i = rng.choice(eligible)
        s = items[i]
        stops = list(s.stops)
        a, b = rng.sample(range(len(stops)), 2)
        stops[a], stops[b] = stops[b], stops[a]
        items[i] = M.Spec(s.type, tuple(stops))
    elif op == "type_change":
        i = rng.randrange(n)
        s = items[i]
        items[i] = M.Spec(rng.choice([g for g in "ABC" if g != s.type]), s.stops)
    else:
        raise ValueError(op)
    return tuple(items)


def soc_rebalance(specs, rng: random.Random, engine: Engine, case: Case):
    """定向算子：把最低 SOC 架次的一个箱子搬到有余量架次，压低最大能耗比。

    两种放置方式：并入目标架次已有的同区停靠，或作为新停靠插入目标架次。
    在压低 SOC 缺口的候选里，优先选 L 最小者（避免为修 SOC 而牺牲及时性）。
    """
    if len(specs) < 2:
        return None
    worst = max(range(len(specs)), key=lambda i: engine.energy_ratio(specs[i]))
    wspec = specs[worst]
    if len(wspec.ids) < 2:
        return None
    base_ratio = engine.energy_ratio(wspec)
    cands: list[tuple[float, tuple[M.Spec, ...]]] = []
    for bid in wspec.ids:
        src = remove_box(wspec, bid)
        if src is None:
            continue
        area = case.boxes[bid].area
        for j, other in enumerate(specs):
            if j == worst:
                continue
            variants = []
            # (a) 并入同区已有停靠
            for k, (a, ids) in enumerate(other.stops):
                if a == area:
                    stops = list(other.stops)
                    stops[k] = (a, ids + (bid,))
                    variants.append(M.Spec(other.type, tuple(stops)))
            # (b) 作为新停靠插入
            for k in range(len(other.stops) + 1):
                stops = list(other.stops)
                stops.insert(k, (area, (bid,)))
                variants.append(M.Spec(other.type, tuple(stops)))
            for cand_other in variants:
                if engine.task(cand_other) is None:
                    continue
                items = list(specs)
                items[worst] = src
                items[j] = cand_other
                cand = tuple(items)
                new_max = max(engine.energy_ratio(s) for s in cand)
                if new_max >= base_ratio - 1e-12:
                    continue
                cands.append((new_max, cand))
    if not cands:
        return None
    # 只对 SOC 改善最明显的一批候选做忠实排程，按 (L, 最大能耗比) 选优
    cands.sort(key=lambda x: x[0])
    best = None
    best_key = None
    for _, cand in cands[:40]:
        ev = engine.evaluate(cand, rng.randrange(1 << 30))
        if ev is None or ev["summary"]["hard_violations"] > 0:
            continue
        key = (ev["summary"]["L_soft_weighted_tardiness"], ev["summary"]["min_soc_pct"] * -1)
        if best is None or key < best_key:
            best, best_key = cand, key
    return best


OPS = ("box_move", "box_swap", "route_merge", "route_split", "stop_reorder", "type_change")


def run(case: Case, seeds: list[tuple[M.Spec, ...]], iterations: int, seed: int,
        soc_min: float = SOC_MIN, k_max: int = K_MAX):
    engine = Engine(case)
    rng = random.Random(seed)
    global SOC_MIN, K_MAX
    SOC_MIN, K_MAX = soc_min, k_max
    start_t = time.perf_counter()
    seed_values = [(s, engine.evaluate(s, seed)) for s in seeds]
    feasible_seeds = [(s, r) for s, r in seed_values if r is not None]
    assert feasible_seeds, "no feasible seed"
    best_specs, best = min(feasible_seeds, key=lambda x: score(x[1]))
    current_specs, current = best_specs, best
    counts = Counter()
    improvements = Counter()
    accepted = 0
    archive = []  # 非支配存档

    def record(specs, sched, label):
        m = {"L": sched["summary"]["L_soft_weighted_tardiness"],
             "M": sched["summary"]["M_makespan_s"],
             "E": sched["summary"]["E_energy_kwh"],
             "K": sched["summary"]["K_sorties"],
             "min_soc_pct": sched["summary"]["min_soc_pct"],
             "min_hard_slack_s": sched["summary"]["min_hard_slack_s"]}
        for e in archive:
            if (e["m"]["L"] <= m["L"] and e["m"]["M"] <= m["M"] and e["m"]["E"] <= m["E"]
                    and e["m"]["K"] <= m["K"]):
                return
        archive[:] = [e for e in archive if not (
            m["L"] <= e["m"]["L"] and m["M"] <= e["m"]["M"] and m["E"] <= e["m"]["E"]
            and m["K"] <= e["m"]["K"])]
        archive.append({"m": m, "specs": specs, "label": label})

    record(best_specs, best, "seed_best")
    weights = {"soc_rebalance": 1.0}
    weights.update({op: 1.0 for op in OPS})

    for k in range(iterations):
        if k and k % max(2000, iterations // 6) == 0:
            current_specs, current = best_specs, best
        # 定向算子按 SOC 缺口加权
        soc_viol = max(0.0, soc_min - current["summary"]["min_soc_pct"])
        w_soc = weights["soc_rebalance"] if soc_viol > 1e-6 else 0.05 * weights["soc_rebalance"]
        pool = list(weights.keys())
        probs = [w_soc if op == "soc_rebalance" else weights[op] for op in pool]
        op = rng.choices(pool, weights=probs, k=1)[0]
        if op == "soc_rebalance":
            cand = soc_rebalance(current_specs, rng, engine, case)
        else:
            cand = mutate(current_specs, op, rng, engine)
            counts[op] += 1
        if cand is None:
            continue
        candidate = engine.evaluate(cand, seed + k + 1)
        if candidate is None:
            continue
        old_score, new_score = score(current), score(candidate)
        temp = 0.08 * (1 - k / iterations) + 0.004
        if new_score <= old_score or rng.random() < math.exp(-min(1000.0, (new_score - old_score) / temp)):
            current_specs, current = cand, candidate
            accepted += 1
            if op != "soc_rebalance":
                if new_score < old_score:
                    improvements[op] += 1
        if score(candidate) < score(best):
            best_specs, best = cand, candidate
            improvements[op if op == "soc_rebalance" else op] += 1
        if feasible(candidate):
            record(cand, candidate, f"iter{k}_{op}")

    log = {"iterations": iterations, "accepted": accepted,
           "operator_trials": dict(counts), "operator_improvements": dict(improvements),
           "elapsed_s": time.perf_counter() - start_t,
           "best_summary": best["summary"]}
    return best_specs, best, archive, log
