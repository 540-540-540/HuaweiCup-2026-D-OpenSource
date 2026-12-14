"""问题一：安全载荷、初始可行组批、混合机型精确优化与余量敏感性。"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable

from common import Box, Case, Drone, RouteGeometry, sortie_metrics


MASS_TOL = 1e-8
VOL_TOL = 1e-10
ENERGY_TOL = 1e-9
TIME_TOL = 1e-6


@dataclass(frozen=True)
class Group:
    category: str
    mass_kg: float
    volume_m3: float
    boxes: tuple[Box, ...]


@dataclass(frozen=True)
class Pattern:
    type_id: str
    counts: tuple[int, ...]
    mass_kg: float
    volume_m3: float
    n_boxes: int
    energy_kwh: float
    flight_s: float
    work_s: float
    soc: float


@dataclass(frozen=True)
class Label:
    sorties: int
    energy_kwh: float
    work_s: float
    witness: tuple


def groups_for_area(case: Case, area: str) -> tuple[Group, ...]:
    buckets: dict[tuple[str, float, float], list[Box]] = defaultdict(list)
    for box in case.boxes_by_area[area]:
        buckets[(box.category, box.mass_kg, box.volume_m3)].append(box)
    return tuple(Group(category, mass, vol,
                       tuple(sorted(boxes, key=lambda b: (
                           not b.first_batch, b.expected_s, b.id))))
                 for (category, mass, vol), boxes in sorted(buckets.items()))


def _energy(g: Drone, geo: RouteGeometry, mass_kg: float, rho: float, basis: str) -> float:
    return sortie_metrics(g, geo, mass_kg, 1, reserve=rho, basis=basis)["energy_kwh"]


def safe_payload(g: Drone, geo: RouteGeometry, *, rho: float | None = None,
                 basis: str = "full") -> tuple[float | None, str, float]:
    reserve = g.reserve if rho is None else rho
    budget = (1.0 - reserve) * g.energy_kwh
    empty_e = _energy(g, geo, 0.0, reserve, basis)
    if empty_e > budget + ENERGY_TOL:
        return None, "空载不可达", empty_e - budget
    full_e = _energy(g, geo, g.max_payload_kg, reserve, basis)
    if full_e <= budget + ENERGY_TOL:
        return g.max_payload_kg, "额定质量限制", budget - full_e
    low, high = 0.0, g.max_payload_kg
    while high - low > 1e-7:
        middle = (low + high) / 2.0
        if _energy(g, geo, middle, reserve, basis) <= budget:
            low = middle
        else:
            high = middle
    if _energy(g, geo, low, reserve, basis) > budget + ENERGY_TOL:
        raise ArithmeticError("二分下界不满足安全能量约束")
    return low, "能量限制", budget - _energy(g, geo, low, reserve, basis)


def payload_matrix(case: Case, *, rho: float | None = None, basis: str = "full",
                   raster_mode: str = "cells", distance_mode: str = "vincenty") -> dict[tuple[str, str], dict]:
    result = {}
    for area in case.areas:
        geo = case.geometry(area, raster_mode=raster_mode, distance_mode=distance_mode)
        for type_id, g in sorted(case.drones.items()):
            q, limit, margin = safe_payload(g, geo, rho=rho, basis=basis)
            result[(type_id, area)] = {"safe_payload_kg": q, "limit": limit,
                                       "boundary_margin_kwh": margin}
    return result


def make_patterns(case: Case, area: str, qmat: dict[tuple[str, str], dict],
                  *, rho: float | None = None, basis: str = "full",
                  handover: str = "base_plus_n", raster_mode: str = "cells",
                  distance_mode: str = "vincenty") -> tuple[tuple[Group, ...], tuple[Pattern, ...]]:
    groups = groups_for_area(case, area)
    counts = [len(group.boxes) for group in groups]
    geo = case.geometry(area, raster_mode=raster_mode, distance_mode=distance_mode)
    patterns = []
    for type_id, g in sorted(case.drones.items()):
        qstar = qmat[(type_id, area)]["safe_payload_kg"]
        if qstar is None:
            continue
        reserve = g.reserve if rho is None else rho
        for vector in itertools.product(*(range(c + 1) for c in counts)):
            n_boxes = sum(vector)
            if not n_boxes:
                continue
            mass = sum(c * group.mass_kg for c, group in zip(vector, groups))
            vol = sum(c * group.volume_m3 for c, group in zip(vector, groups))
            if mass > g.max_payload_kg + MASS_TOL or mass > qstar + MASS_TOL or vol > g.volume_m3 + VOL_TOL:
                continue
            metric = sortie_metrics(g, geo, mass, n_boxes, reserve=reserve,
                                    basis=basis, handover=handover)
            if metric["energy_margin_kwh"] < -ENERGY_TOL:
                continue
            patterns.append(Pattern(type_id, tuple(vector), mass, vol, n_boxes,
                                    metric["energy_kwh"], metric["flight_s"],
                                    metric["work_s"], metric["soc"]))
    return groups, tuple(patterns)


def _subtract(state: tuple[int, ...], pattern: Pattern) -> tuple[int, ...] | None:
    if any(p > s for s, p in zip(state, pattern.counts)):
        return None
    return tuple(s - p for s, p in zip(state, pattern.counts))


def _index_patterns(patterns: tuple[Pattern, ...], dimensions: int) -> list[list[int]]:
    return [[j for j, p in enumerate(patterns) if p.counts[i] > 0] for i in range(dimensions)]


def greedy_baseline(groups: tuple[Group, ...], patterns: tuple[Pattern, ...]) -> tuple[int, ...]:
    """三机型共用的确定性可行装箱：先降低余货下界，再提高质量装载。"""
    state = tuple(len(group.boxes) for group in groups)
    by_first = _index_patterns(patterns, len(groups))
    selected = []
    max_mass = max(p.mass_kg for p in patterns)
    max_vol = max(p.volume_m3 for p in patterns)
    while any(state):
        first = next(i for i, x in enumerate(state) if x)
        choices = []
        for j in by_first[first]:
            p = patterns[j]
            sub = _subtract(state, p)
            if sub is None:
                continue
            remain_mass = sum(x * group.mass_kg for x, group in zip(sub, groups))
            remain_vol = sum(x * group.volume_m3 for x, group in zip(sub, groups))
            bound = max(math.ceil(remain_mass / max_mass - 1e-12),
                        math.ceil(remain_vol / max_vol - 1e-12))
            choices.append(((bound, -p.mass_kg, -p.n_boxes, p.energy_kwh,
                             p.work_s, p.type_id), j, sub))
        if not choices:
            raise ValueError("贪心组批失败：余货无可行装载模式")
        _, j, state = min(choices)
        selected.append(j)
    return tuple(selected)


def lexicographic_plan(groups: tuple[Group, ...], patterns: tuple[Pattern, ...],
                       *, second: str = "energy") -> Label:
    """完整计数状态 DP；固定首个尚未交付类别消除架次排列重复。"""
    full = tuple(len(group.boxes) for group in groups)
    by_first = _index_patterns(patterns, len(groups))

    @lru_cache(None)
    def visit(state: tuple[int, ...]) -> Label | None:
        if not any(state):
            return Label(0, 0.0, 0.0, ())
        first = next(i for i, x in enumerate(state) if x)
        best = None
        for j in by_first[first]:
            sub = _subtract(state, patterns[j])
            if sub is None:
                continue
            previous = visit(sub)
            if previous is None:
                continue
            p = patterns[j]
            candidate = Label(previous.sorties + 1, previous.energy_kwh + p.energy_kwh,
                              previous.work_s + p.work_s, (j,) + previous.witness)
            key = ((candidate.sorties, candidate.energy_kwh, candidate.work_s, candidate.witness)
                   if second == "energy" else
                   (candidate.sorties, candidate.work_s, candidate.energy_kwh, candidate.witness))
            if best is None or key < best[0]:
                best = (key, candidate)
        return None if best is None else best[1]

    solution = visit(full)
    if solution is None:
        raise ValueError("该服务区在所选返航余量下不可完成全部货箱")
    return solution


def _dominates(left: Label, right: Label) -> bool:
    return (left.sorties <= right.sorties
            and left.energy_kwh <= right.energy_kwh + ENERGY_TOL
            and left.work_s <= right.work_s + TIME_TOL)


def nondominated(labels: Iterable[Label]) -> list[Label]:
    # 同值数值标签只留一个代表，但不按架次数预先截断。
    unique = {}
    for label in labels:
        key = (label.sorties, round(label.energy_kwh, 9), round(label.work_s, 6))
        unique.setdefault(key, label)
    ordered = sorted(unique.values(), key=lambda z: (z.sorties, z.energy_kwh, z.work_s))
    front: list[Label] = []
    for label in ordered:
        if any(_dominates(other, label) for other in front):
            continue
        front = [other for other in front if not _dominates(label, other)]
        front.append(label)
    return front


def area_frontier(groups: tuple[Group, ...], patterns: tuple[Pattern, ...]) -> list[Label]:
    full = tuple(len(group.boxes) for group in groups)
    by_first = _index_patterns(patterns, len(groups))

    @lru_cache(None)
    def visit(state: tuple[int, ...]) -> tuple[Label, ...]:
        if not any(state):
            return (Label(0, 0.0, 0.0, ()),)
        first = next(i for i, x in enumerate(state) if x)
        candidates = []
        for j in by_first[first]:
            sub = _subtract(state, patterns[j])
            if sub is None:
                continue
            p = patterns[j]
            for prev in visit(sub):
                candidates.append(Label(prev.sorties + 1, prev.energy_kwh + p.energy_kwh,
                                        prev.work_s + p.work_s, (j,) + prev.witness))
        return tuple(nondominated(candidates))

    return list(visit(full))


def global_frontier(areas: list[str], fronts: dict[str, list[Label]]) -> list[Label]:
    combined = [Label(0, 0.0, 0.0, ())]
    for area in areas:
        combined = nondominated(Label(base.sorties + part.sorties,
                                      base.energy_kwh + part.energy_kwh,
                                      base.work_s + part.work_s,
                                      base.witness + ((area, part.witness),))
                                for base in combined for part in fronts[area])
    return combined


def expand_plan(area: str, groups: tuple[Group, ...], patterns: tuple[Pattern, ...],
                witness: tuple[int, ...]) -> list[dict]:
    pools = [list(group.boxes) for group in groups]
    result = []
    for j in witness:
        p = patterns[j]
        selected = []
        for i, number in enumerate(p.counts):
            selected.extend(pools[i][:number])
            del pools[i][:number]
        if len(selected) != p.n_boxes:
            raise AssertionError("装箱计数与原始编号还原不一致")
        result.append({"area": area, "type": p.type_id,
                       "boxes": [b.id for b in selected], "mass_kg": p.mass_kg,
                       "volume_m3": p.volume_m3, "flight_s": p.flight_s,
                       "work_s": p.work_s, "energy_kwh": p.energy_kwh, "soc": p.soc})
    if any(pools):
        raise AssertionError("仍有未分配货箱")
    return result


def summarise(sorties: list[dict]) -> dict:
    return {"sorties": len(sorties),
            "energy_kwh": sum(s["energy_kwh"] for s in sorties),
            "work_s": sum(s["work_s"] for s in sorties),
            "flight_s": sum(s["flight_s"] for s in sorties),
            "min_soc": min(s["soc"] for s in sorties)}


def solve_case(case: Case, *, rho: float | None = None, basis: str = "full",
               handover: str = "base_plus_n", raster_mode: str = "cells",
               distance_mode: str = "vincenty", with_frontier: bool = False) -> dict:
    qmat = payload_matrix(case, rho=rho, basis=basis, raster_mode=raster_mode,
                          distance_mode=distance_mode)
    structures = {}
    baseline, chosen, time_first = [], [], []
    area_fronts = {}
    for area in case.areas:
        groups, patterns = make_patterns(case, area, qmat, rho=rho, basis=basis,
                                         handover=handover, raster_mode=raster_mode,
                                         distance_mode=distance_mode)
        structures[area] = (groups, patterns)
        if not patterns:
            raise ValueError(f"{area} 没有可行的运输架次")
        baseline += expand_plan(area, groups, patterns, greedy_baseline(groups, patterns))
        chosen += expand_plan(area, groups, patterns,
                              lexicographic_plan(groups, patterns, second="energy").witness)
        if with_frontier:
            time_first += expand_plan(area, groups, patterns,
                                      lexicographic_plan(groups, patterns, second="time").witness)
            area_fronts[area] = area_frontier(groups, patterns)
    result = {"qmat": qmat, "baseline": baseline, "chosen": chosen,
              "baseline_summary": summarise(baseline), "chosen_summary": summarise(chosen)}
    if with_frontier:
        front = global_frontier(case.areas, area_fronts)
        result["frontier"] = front
        result["time_first"] = time_first
        result["time_first_summary"] = summarise(time_first)
        selected = min(front, key=lambda p: (p.sorties, p.energy_kwh, p.work_s))
        if (selected.sorties != len(chosen)
            or abs(selected.energy_kwh - result["chosen_summary"]["energy_kwh"]) > 1e-7
            or abs(selected.work_s - result["chosen_summary"]["work_s"]) > 1e-4):
            raise AssertionError("逐区字典序 DP 与全域帕累托回溯结果不一致")
    return result
