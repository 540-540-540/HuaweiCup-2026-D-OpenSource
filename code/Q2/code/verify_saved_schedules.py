"""按存档机、电池、时间表从原始附件独立重放本交付包最终 JSON。"""
from __future__ import annotations

import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

from openpyxl import load_workbook

HERE = Path(__file__).resolve().parent
from project_paths import PACKAGE, WORKSPACE, RESULTS  # noqa: E402
ROOT = PACKAGE
sys.path.insert(0, str(HERE))
from common import Case, G0, J_PER_KWH, vincenty_m  # noqa: E402


def hard_due(box) -> float:
    due = []
    if box.first_batch:
        due.append(box.first_deadline_s)
    if box.category == "医疗物资":
        due.append(box.expected_s)
    return min(due) if due else math.inf


def charge_time(full: float, soc: float) -> float:
    return (full * (0.65 * (0.9 - soc) / 0.9 + 0.35) if soc < 0.9
            else full * 0.35 * (1 - soc) / 0.1)


def close(a: float, b: float, tolerance: float = 1e-6) -> bool:
    return math.isfinite(a) and math.isfinite(b) and abs(a - b) <= tolerance


def audit(path: Path, case: Case, uav_types: dict, battery_counts: dict,
          full_charge: dict) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    issues = []
    seen = Counter()
    deliveries = {}
    used_uav = defaultdict(list)
    used_battery = defaultdict(list)
    energy_sum = 0.0
    makespan = 0.0
    min_soc = math.inf
    for index, trip in enumerate(data["sorties"], 1):
        typ, uav, battery = trip["type"], trip["uav"], trip["battery"]
        if uav_types.get(uav) != typ:
            issues.append(f"{index}: UAV ID/type mismatch")
        if battery not in {f"{typ}-BAT-{i:02d}" for i in range(1, battery_counts[typ] + 1)}:
            issues.append(f"{index}: battery ID/type mismatch")
        g = case.drones[typ]
        stops = trip["stops"]
        if len(stops) != len({s["area"] for s in stops}):
            issues.append(f"{index}: repeated service area in a sortie")
        ids = [bid for stop in stops for bid in stop["boxes"]]
        if not ids or any(bid not in case.boxes for bid in ids):
            issues.append(f"{index}: unknown or empty box")
            continue
        seen.update(ids)
        mass = sum(case.boxes[bid].mass_kg for bid in ids)
        volume = sum(case.boxes[bid].volume_m3 for bid in ids)
        if mass > g.max_payload_kg + 1e-8 or volume > g.volume_m3 + 1e-8:
            issues.append(f"{index}: mass/volume capacity violation")
        start = trip["start_s"]
        if start < -1e-8:
            issues.append(f"{index}: negative start")
        t = start + g.prep_s + len(ids) * g.load_per_box_s
        remaining = mass
        energy = 0.0
        prev = "O01"
        arrivals = []
        for stop in [*stops, {"area": "O01", "boxes": []}]:
            area = stop["area"]
            a, b = case.nodes[prev], case.nodes[area]
            distance = vincenty_m(a.lon, a.lat, b.lon, b.lat)
            peak, _ = case.dem.terrain_max(a, b, "cells")
            altitude = peak + 50.0
            if altitude < max(a.work_m, b.work_m) - 1e-8:
                issues.append(f"{index}: cruise below endpoint")
            up, down = altitude - a.work_m, altitude - b.work_m
            equivalent_range = g.range_empty_m - (g.range_empty_m - g.range_full_m) * (
                remaining / g.max_payload_kg) ** 1.5
            energy += g.energy_kwh * distance / equivalent_range
            energy += (g.empty_kg + remaining) * G0 * up / (g.climb_eff * J_PER_KWH)
            t += distance / g.cruise_mps + up / g.climb_mps + down / g.descent_mps
            if area != "O01":
                arrivals.append(t)
                t += g.handover_base_s
                for bid in stop["boxes"]:
                    if case.boxes[bid].area != area or bid in deliveries:
                        issues.append(f"{index}: wrong-area/duplicate box {bid}")
                    t += g.handover_per_box_s
                    deliveries[bid] = t
                    remaining -= case.boxes[bid].mass_kg
            prev = area
        if abs(remaining) > 1e-7:
            issues.append(f"{index}: remaining mass")
        soc = 1 - energy / g.energy_kwh
        if soc < g.reserve - 1e-8:
            issues.append(f"{index}: SOC reserve violation")
        ready = t + charge_time(full_charge[typ], soc)
        for label, actual, stated in (("return", t, trip["return_s"]),
                                      ("energy", energy, trip["energy_kwh"]),
                                      ("SOC", soc, trip["soc_end"]),
                                      ("battery ready", ready, trip["battery_ready_s"])):
            if not close(actual, stated):
                issues.append(f"{index}: {label} mismatch")
        if len(arrivals) != len(trip["arrival_s"]) or any(
            not close(a, b) for a, b in zip(arrivals, trip["arrival_s"])):
            issues.append(f"{index}: arrival mismatch")
        used_uav[uav].append((start, t))
        used_battery[battery].append((start, ready))
        energy_sum += energy
        makespan = max(makespan, t)
        min_soc = min(min_soc, 100 * soc)
    if seen != Counter({bid: 1 for bid in case.boxes}):
        issues.append("box coverage mismatch")
    reported = data.get("deliveries", {})
    if set(reported) != set(deliveries) or any(not close(t, reported.get(bid, math.inf))
                                                    for bid, t in deliveries.items()):
        issues.append("saved delivery times mismatch")
    for label, resources in (("UAV", used_uav), ("battery", used_battery)):
        for resource, intervals in resources.items():
            intervals.sort()
            for left, right in zip(intervals[:-1], intervals[1:]):
                if right[0] < left[1] - 1e-8:
                    issues.append(f"{label} {resource}: interval overlap")
    hard_slacks = [(hard_due(case.boxes[bid]) - t, bid) for bid, t in deliveries.items()
                   if math.isfinite(hard_due(case.boxes[bid]))]
    late = sum(case.boxes[bid].priority * max(0.0, t - case.boxes[bid].expected_s)
               for bid, t in deliveries.items()
               if not math.isfinite(hard_due(case.boxes[bid])))
    if any(slack < -1e-8 for slack, _ in hard_slacks):
        issues.append("hard deadline violation")
    summary = data["summary"]
    expected = {"n_boxes": len(deliveries), "n_sorties": len(data["sorties"]),
                "n_hard_boxes": len(hard_slacks), "L_soft_weighted_tardiness": late,
                "M_makespan_s": makespan, "E_energy_kwh": energy_sum,
                "K_sorties": len(data["sorties"]), "min_soc_pct": min_soc,
                "min_hard_slack_s": min(hard_slacks)[0]}
    for key, actual in expected.items():
        if not close(actual, summary[key]):
            issues.append(f"summary {key} mismatch")
    return {"file": str(path.relative_to(ROOT)), "pass": not issues,
            "issues": issues, "summary": expected,
            "last_delivery_s": max(deliveries.values()) if deliveries else None,
            "mean_delivery_s": sum(deliveries.values()) / len(deliveries) if deliveries else None,
            "source_hashes": case.hashes}


def main() -> None:
    case = Case(WORKSPACE / "D题")
    sheet = load_workbook(case.drone_path, read_only=True, data_only=True).active
    uav_types = {str(r[0]): str(r[1]) for r in sheet.iter_rows(min_row=9, max_row=16, values_only=True)}
    battery_counts = {str(r[0]): int(r[1]) for r in sheet.iter_rows(min_row=20, max_row=22, values_only=True)}
    full_charge = {str(r[0]): float(r[2]) for r in sheet.iter_rows(min_row=20, max_row=22, values_only=True)}
    groups = {"最终交付": RESULTS}
    reports = {}
    for label, directory in groups.items():
        paths = sorted(p for p in directory.glob("最终方案_*.json") if not p.stem.endswith("_audit"))
        if not paths:
            raise FileNotFoundError(f"No archived solutions in {directory}")
        reports[label] = [audit(p, case, uav_types, battery_counts, full_charge) for p in paths]
    report = {"source_hashes": case.hashes, "groups": reports}
    out = PACKAGE / "8_提交与数据" / "逐文件独立复核.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({label: {"count": len(rows), "pass": sum(r["pass"] for r in rows),
                              "failed": [r["file"] for r in rows if not r["pass"]]}
                      for label, rows in reports.items()}, ensure_ascii=False))
    if any(not r["pass"] for rows in reports.values() for r in rows):
        raise SystemExit(3)


if __name__ == "__main__":
    main()
