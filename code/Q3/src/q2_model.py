"""Q2 逐箱交接送达口径的核心模型。

与旧"整站交接结束算送达"的关键区别：每箱的送达时刻是该箱自己的交接完成时刻
``到达 + 基础交接 + k×逐箱交接``（k 为该箱在停靠点内的交接序号），而非整个停靠点
最后一箱的完成时刻。硬截止、软箱迟到均按逐箱时刻判定。

本模块只做物理与资源解码，不含搜索；数值全部使用未舍入值。
"""
from __future__ import annotations

import json
import math
import random
from dataclasses import dataclass
from pathlib import Path

from common import Case, G0, J_PER_KWH, vincenty_m

UAVS = {"A": [f"U{i:02d}" for i in range(1, 5)],
        "B": ["U05", "U06"], "C": ["U07", "U08"]}
BATS = {g: [f"{g}-BAT-{i:02d}" for i in range(1, n + 1)]
        for g, n in (("A", 6), ("B", 4), ("C", 4))}
# 与《运输无人机数据.xlsx》第 19—21 行一致：A=1800 s, B=2400 s, C=3000 s
FULL_CHARGE = {"A": 1800.0, "B": 2400.0, "C": 3000.0}
MEDICAL = "医疗物资"


def hard_due(box) -> float:
    vals = []
    if box.first_batch:
        vals.append(box.first_deadline_s)
    if box.category == MEDICAL:
        vals.append(box.expected_s)
    return min(vals) if vals else math.inf


def charge_time(g: str, soc: float) -> float:
    full = FULL_CHARGE[g]
    if soc < 0.9:
        return full * (0.65 * (0.9 - soc) / 0.9 + 0.35)
    return full * 0.35 * (1 - soc) / 0.1


@dataclass(frozen=True)
class Spec:
    type: str
    stops: tuple[tuple[str, tuple[str, ...]], ...]

    @property
    def ids(self):
        return tuple(b for _, ids in self.stops for b in ids)


def merge_consecutive_stops(spec: "Spec") -> "Spec":
    """把同一架次内相邻同区停靠合并为一次停靠（保持站内交接顺序）。

    ALNS 的 route_merge / insert_box / stop_reorder 算子可能把同一服务区的货箱拆成
    相邻两段，如 O01→S014→S014→O01。语义上是同一次停靠分批交接，而非无人机离开后
    再次访问；合并后消除伪"同区往返"的爬升/下降与重复基础交接时间，是路线表示的
    规范化校正，使论文表述与"同一架次不重复访问同一服务区"的模型假设一致。
    """
    stops = []
    for area, ids in spec.stops:
        if stops and stops[-1][0] == area:
            stops[-1] = (area, stops[-1][1] + tuple(ids))
        else:
            stops.append((area, tuple(ids)))
    return Spec(spec.type, tuple(stops))


class Evaluator:
    """逐段 DEM/能耗/时间评估，产出逐箱交接偏移。按 Spec 缓存。"""

    def __init__(self, case: Case):
        self.case = case
        self.legs: dict[tuple[str, str], tuple[float, float, float, int]] = {}
        self.metrics: dict[Spec, dict | None] = {}

    def leg(self, src: str, dst: str):
        key = (src, dst)
        if key not in self.legs:
            a, b = self.case.nodes[src], self.case.nodes[dst]
            d = vincenty_m(a.lon, a.lat, b.lon, b.lat)
            peak, ncell = self.case.dem.terrain_max(a, b)
            altitude = peak + 50.0
            if altitude < max(a.work_m, b.work_m) - 1e-9:
                raise ValueError(f"Cruise height below endpoint: {src} {dst}")
            self.legs[key] = (d, altitude - a.work_m, altitude - b.work_m, ncell)
        return self.legs[key]

    def evaluate(self, spec: Spec):
        if spec in self.metrics:
            return self.metrics[spec]
        c, g = self.case, self.case.drones[spec.type]
        ids = spec.ids
        if not ids or len(ids) != len(set(ids)):
            self.metrics[spec] = None
            return None
        boxes = [c.boxes[x] for x in ids]
        mass = sum(b.mass_kg for b in boxes)
        volume = sum(b.volume_m3 for b in boxes)
        if mass > g.max_payload_kg + 1e-9 or volume > g.volume_m3 + 1e-10:
            self.metrics[spec] = None
            return None
        time = g.prep_s + g.load_per_box_s * len(ids)
        energy = 0.0
        remaining = mass
        prev = "O01"
        arrivals: list[tuple[str, float]] = []
        box_offsets: dict[str, float] = {}
        for area, stop_ids in (*spec.stops, ("O01", ())):
            d, up, down, _ = self.leg(prev, area)
            rng = g.range_empty_m - (g.range_empty_m - g.range_full_m) * (remaining / g.max_payload_kg) ** 1.5
            energy += g.energy_kwh * d / rng + (g.empty_kg + remaining) * G0 * up / (g.climb_eff * J_PER_KWH)
            time += d / g.cruise_mps + up / g.climb_mps + down / g.descent_mps
            if area != "O01":
                arrivals.append((area, time))
                time += g.handover_base_s
                for bid in stop_ids:
                    if c.boxes[bid].area != area:
                        raise ValueError(f"Box {bid} does not belong to {area}")
                    time += g.handover_per_box_s
                    box_offsets[bid] = time  # 逐箱交接完成时刻
                    remaining -= c.boxes[bid].mass_kg
            prev = area
        if abs(remaining) > 1e-7 or energy > (1 - g.reserve) * g.energy_kwh + 1e-9:
            self.metrics[spec] = None
            return None
        # 必要可行性：即使架次从 0 开始，每箱也不能超过其硬截止
        if any(box_offsets[b] > hard_due(c.boxes[b]) + 1e-9 for b in ids):
            self.metrics[spec] = None
            return None
        soc = 1 - energy / g.energy_kwh
        result = {"duration_s": time, "energy_kwh": energy, "mass_kg": mass,
                  "volume_m3": volume, "soc_end": soc,
                  "charge_s": charge_time(spec.type, soc),
                  "box_offsets": box_offsets, "arrivals": arrivals}
        self.metrics[spec] = result
        return result


@dataclass(frozen=True)
class Task:
    type: str
    stops: tuple[tuple[str, tuple[str, ...]], ...]
    arrival_offsets: tuple[tuple[str, float], ...]
    box_offsets: tuple[tuple[str, float], ...]  # (bid, 交接完成偏移) 按交接顺序
    duration: float
    charge: float
    energy: float
    soc: float


def build_task(case: Case, evaluator: Evaluator, spec: Spec) -> Task | None:
    m = evaluator.evaluate(spec)
    if m is None:
        return None
    return Task(spec.type, spec.stops, tuple(m["arrivals"]),
                tuple(sorted(m["box_offsets"].items(), key=lambda kv: kv[1])),
                m["duration_s"], m["charge_s"], m["energy_kwh"], m["soc_end"])


def build_tasks(case: Case, evaluator: Evaluator, specs) -> tuple[Task, ...] | None:
    tasks = tuple(build_task(case, evaluator, s) for s in specs)
    if any(t is None for t in tasks):
        return None
    return tasks


def schedule(case: Case, tasks: tuple[Task, ...], order: tuple[int, ...]) -> dict:
    """最早可用机/电池的贪心列表排程；逐箱送达时刻。"""
    if len(order) != len(tasks) or set(order) != set(range(len(tasks))):
        raise ValueError("Order is not a permutation")
    free_u = {u: 0.0 for group in UAVS.values() for u in group}
    free_b = {b: 0.0 for group in BATS.values() for b in group}
    rows: list[dict | None] = [None] * len(tasks)
    deliveries: dict[str, float] = {}
    for idx in order:
        task = tasks[idx]
        u = min(UAVS[task.type], key=lambda x: (free_u[x], x))
        b = min(BATS[task.type], key=lambda x: (free_b[x], x))
        start = max(free_u[u], free_b[b])
        end = start + task.duration
        ready = end + task.charge
        free_u[u], free_b[b] = end, ready
        arrivals = [start + off for _, off in task.arrival_offsets]
        for bid, off in task.box_offsets:
            deliveries[bid] = start + off
        rows[idx] = {"type": task.type, "uav": u, "battery": b,
                     "stops": [{"area": a, "boxes": list(ids)} for a, ids in task.stops],
                     "start_s": start, "return_s": end, "battery_ready_s": ready,
                     "arrival_s": arrivals, "energy_kwh": task.energy,
                     "soc_end": task.soc}
    return _summarize(case, tasks, rows, deliveries, order)


def _summarize(case: Case, tasks, rows, deliveries, order) -> dict:
    hard_slacks = [(hard_due(case.boxes[bid]) - t, bid) for bid, t in deliveries.items()
                   if math.isfinite(hard_due(case.boxes[bid]))]
    missed = [(bid, -slack) for slack, bid in hard_slacks if slack < -1e-8]
    late = sum(case.boxes[bid].priority * max(0.0, t - case.boxes[bid].expected_s)
               for bid, t in deliveries.items()
               if not math.isfinite(hard_due(case.boxes[bid])))
    summary = {"n_boxes": len(deliveries), "n_sorties": len(tasks),
               "n_hard_boxes": len(hard_slacks), "hard_violations": len(missed),
               "hard_lateness_s": sum(x[1] for x in missed),
               "min_hard_slack_s": min(hard_slacks)[0],
               "min_hard_slack_box": min(hard_slacks)[1],
               "L_soft_weighted_tardiness": late,
               "M_makespan_s": max(row["return_s"] for row in rows if row is not None),
               "E_energy_kwh": sum(t.energy for t in tasks),
               "K_sorties": len(tasks),
               "min_soc_pct": 100 * min(t.soc for t in tasks),
               "soft_late_boxes": sum(t > case.boxes[bid].expected_s + 1e-8
                                      for bid, t in deliveries.items()
                                      if not math.isfinite(hard_due(case.boxes[bid])))}
    return {"summary": summary, "sorties": rows, "deliveries": deliveries,
            "dispatch_order": list(order), "missed": missed}


def mix_order(case: Case, tasks: tuple[Task, ...]) -> tuple[int, ...]:
    """硬箱按硬截止、软箱按期望时刻的紧度排序，作为次序搜索起点。"""
    def due(t: Task) -> float:
        vals = []
        for bid, off in t.box_offsets:
            d = hard_due(case.boxes[bid])
            vals.append((d if math.isfinite(d) else case.boxes[bid].expected_s) - off)
        return min(vals) if vals else math.inf
    return tuple(sorted(range(len(tasks)), key=lambda i: (due(tasks[i]), i)))


def order_key(result: dict) -> tuple:
    s = result["summary"]
    return (s["hard_violations"], s["hard_lateness_s"],
            s["L_soft_weighted_tardiness"], s["M_makespan_s"])


def mutate_order(order: tuple[int, ...], rng: random.Random) -> tuple[int, ...]:
    seq = list(order)
    i, j = rng.sample(range(len(seq)), 2)
    if rng.random() < 0.5:
        seq[i], seq[j] = seq[j], seq[i]
    else:
        x = seq.pop(i)
        seq.insert(j, x)
    return tuple(seq)


def order_search(case: Case, tasks: tuple[Task, ...], seed_orders: list[tuple[int, ...]],
                 mode: str, seed: int, iterations: int) -> dict:
    """多种子次序局部搜索，返回最优排程 dict。"""
    rng = random.Random(seed)
    seeds = [(o, schedule(case, tasks, o)) for o in seed_orders]
    best_order, best = min(seeds, key=lambda x: order_key(x[1]))
    current_order, current = best_order, best
    for k in range(iterations):
        if k and k % 6000 == 0:
            current_order, current = best_order, best
            for _ in range(rng.randint(1, 4)):
                current_order = mutate_order(current_order, rng)
            current = schedule(case, tasks, current_order)
        cand_order = mutate_order(current_order, rng)
        cand = schedule(case, tasks, cand_order)
        if order_key(cand) < order_key(best):
            best_order, best = cand_order, cand
        if order_key(cand) < order_key(current):
            current_order, current = cand_order, cand
        elif rng.random() < 0.012:
            current_order, current = cand_order, cand
    return best


def specs_from_file(case: Case, path: Path) -> tuple[Spec, ...]:
    data = json.loads(path.read_text(encoding="utf-8"))
    specs = tuple(Spec(r["type"], tuple((x["area"], tuple(x["boxes"])) for x in r["stops"]))
                  for r in data["sorties"])
    if data.get("dispatch_order"):
        specs = tuple(specs[i] for i in data["dispatch_order"])
    return specs
