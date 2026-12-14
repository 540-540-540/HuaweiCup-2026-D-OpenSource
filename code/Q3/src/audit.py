"""Independent replay of a proposed Q3 fixed-route or staggered schedule."""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np

from common import Case
from comm import Links, load_comm, load_relay
from relay_physics import relay_from_model, relay_sortie
from trajectory import make_trajectory
from solve import DATA_ROOT, checked_q2_path
import q2_model


def moved_schedule(base: dict, shifts: dict) -> dict:
    result = json.loads(json.dumps(base))
    box_owner = {}
    for i, row in enumerate(result["sorties"]):
        d = float(shifts.get(str(i), 0))
        for name in ("start_s", "return_s", "battery_ready_s"):
            row[name] += d
        row["arrival_s"] = [x + d for x in row["arrival_s"]]
        for stop in row["stops"]:
            for bid in stop["boxes"]:
                box_owner[bid] = i
    result["deliveries"] = {
        bid: t + float(shifts.get(str(box_owner[bid]), 0))
        for bid, t in result["deliveries"].items()}
    return result


def audit_transport(case: Case, schedule: dict) -> tuple[list[str], dict]:
    issues = []
    ev = q2_model.Evaluator(case)
    assigned = []
    hard_late = []
    soft_late = []
    weighted = 0.0
    hard_slack = []
    soc_values = []
    for i, row in enumerate(schedule["sorties"]):
        spec = q2_model.Spec(row["type"], tuple(
            (stop["area"], tuple(stop["boxes"])) for stop in row["stops"]))
        assigned.extend(spec.ids)
        metric = ev.evaluate(spec)
        if metric is None:
            issues.append(f"transport sortie {i}: route infeasible")
            continue
        if abs(metric["energy_kwh"] - row["energy_kwh"]) > 1e-6:
            issues.append(f"transport sortie {i}: energy mismatch")
        if abs(metric["soc_end"] - row["soc_end"]) > 1e-7:
            issues.append(f"transport sortie {i}: SOC mismatch")
        if metric["soc_end"] < 0.20 - 1e-8:
            issues.append(f"transport sortie {i}: SOC below 20 percent")
        soc_values.append(metric["soc_end"])
        if abs(metric["duration_s"] - (row["return_s"] - row["start_s"])) > 1e-6:
            issues.append(f"transport sortie {i}: duration mismatch")
        for bid, offset in metric["box_offsets"].items():
            if abs(schedule["deliveries"][bid] - row["start_s"] - offset) > 1e-6:
                issues.append(f"box {bid}: delivery timestamp mismatch")
        for stop in row["stops"]:
            for bid in stop["boxes"]:
                if case.boxes[bid].area != stop["area"]:
                    issues.append(f"box {bid}: wrong destination")
    if len(assigned) != 80 or set(assigned) != set(case.boxes) or len(set(assigned)) != 80:
        issues.append("transport: box allocation is not exactly once")
    for bid, t in schedule["deliveries"].items():
        box = case.boxes[bid]
        due = q2_model.hard_due(box)
        if math.isfinite(due):
            hard_slack.append((due - t, bid))
            if t > due + 1e-7:
                hard_late.append((bid, t - due))
        else:
            late = max(0.0, t - box.expected_s)
            weighted += box.priority * late
            if late > 1e-7:
                soft_late.append((bid, late))
    if hard_late:
        issues.append(f"transport: {len(hard_late)} hard deadline violations")

    for field, ready_field in (("uav", "return_s"), ("battery", "battery_ready_s")):
        by_resource = {}
        for row in schedule["sorties"]:
            by_resource.setdefault(row[field], []).append(row)
        for name, rows in by_resource.items():
            rows.sort(key=lambda r: r["start_s"])
            for a, b in zip(rows, rows[1:]):
                if b["start_s"] + 1e-7 < a[ready_field]:
                    issues.append(f"transport resource overlap: {field} {name}")
    summary = {
        "n_boxes": len(assigned),
        "n_transport_sorties": len(schedule["sorties"]),
        "n_hard_violations": len(hard_late),
        "min_hard_slack_s": min(hard_slack)[0],
        "L_soft_weighted_tardiness": weighted,
        "n_soft_late_boxes": len(soft_late),
        "soft_late_examples": soft_late[:10],
        "transport_makespan_s": max(x["return_s"] for x in schedule["sorties"]),
        "transport_energy_kwh": sum(x["energy_kwh"] for x in schedule["sorties"]),
        "min_transport_soc_pct": 100 * min(soc_values) if soc_values else None,
    }
    return issues, summary


def audit_relays(case, links, rm, rows):
    issues = []
    relay = relay_from_model(rm)
    by_drone = {}
    by_module = {}
    replay = []
    for row in rows:
        p = row["site"]
        phy = relay_sortie(case, relay, p["lon"], p["lat"], p["agl_m"],
                           row["service_start_s"], row["service_end_s"])
        if p["agl_m"] > rm.max_agl_m + 1e-9 or p["agl_m"] <= 0:
            issues.append(f"relay {row['relay_sortie_id']}: AGL out of range")
        ep = (p["lon"], p["lat"], phy["hover_alt_m"])
        if not bool(links.available(np.asarray([ep]), links.gateway, "backhaul")[0]):
            issues.append(f"relay {row['relay_sortie_id']}: backhaul unavailable")
        if phy["soc_end"] < rm.reserve - 1e-7:
            issues.append(f"relay {row['relay_sortie_id']}: SOC below reserve")
        if phy["occupy_start_s"] < -1e-7:
            issues.append(f"relay {row['relay_sortie_id']}: launched before t=0")
        if abs(row["return_s"] - phy["return_s"]) > 1e-6:
            issues.append(f"relay {row['relay_sortie_id']}: return mismatch")
        by_drone.setdefault(row["drone"], []).append(phy)
        by_module.setdefault(row["module"], []).append(phy)
        replay.append(phy)
    if len(by_drone) > rm.n_units or len(by_module) > rm.n_modules:
        issues.append("relay physical inventory exceeded")
    for group, end_key, label in ((by_drone, "release_s", "drone"),
                                  (by_module, "component_ready_s", "module")):
        for name, jobs in group.items():
            jobs.sort(key=lambda r: r["occupy_start_s"])
            for a, b in zip(jobs, jobs[1:]):
                if b["occupy_start_s"] + 1e-7 < a[end_key]:
                    issues.append(f"relay {label} overlap: {name}")
    return issues, replay


def audit_communication(case, links, schedule, rows, dt):
    traj = make_trajectory(case, schedule, dt=dt)
    direct = links.available(traj["points"], links.gateway, "direct")
    fail = np.flatnonzero(~direct)
    covered = np.zeros(len(fail), dtype=bool)
    times = traj["times"][fail]
    pts = traj["points"][fail]
    for row in rows:
        p = row["site"]
        active = ((times >= row["service_start_s"] - 1e-8)
                  & (times <= row["service_end_s"] + 1e-8))
        ids = np.flatnonzero(active & ~covered)
        if len(ids):
            ep = (p["lon"], p["lat"], p["alt_m"])
            covered[ids] |= links.available(pts[ids], ep, "access")
    missing = np.flatnonzero(~covered)
    return {
        "sample_dt_s": dt,
        "n_trajectory_points": len(traj["points"]),
        "n_direct_failure_points": len(fail),
        "n_uncovered_failure_points": len(missing),
        "uncovered_examples": [
            {"sortie": int(traj["owners"][fail[k]]),
             "time_s": float(times[k]), "phase": traj["phases"][fail[k]]}
            for k in missing[:20]],
        "max_trajectory_discrepancy_s": traj["max_time_discrepancy_s"],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("solution", type=Path)
    ap.add_argument("--dt", type=float, default=1.0)
    args = ap.parse_args()
    report = json.loads(args.solution.read_text(encoding="utf-8"))
    path = checked_q2_path(Path(report["input"]["q2_file"]),
                           report["input"]["q2_sha256"])
    case = Case(DATA_ROOT)
    links = Links(case, load_comm(DATA_ROOT))
    rm = load_relay(DATA_ROOT)
    base = json.loads(path.read_text(encoding="utf-8"))
    transport = report.get("transport_schedule", base)
    schedule = moved_schedule(transport, report.get("transport_shifts_s", {}))
    transport_issues, ts = audit_transport(case, schedule)
    relay_issues, replay = audit_relays(case, links, rm, report["relay_sorties"])
    comm = audit_communication(case, links, schedule, report["relay_sorties"], args.dt)
    issues = transport_issues + relay_issues
    if comm["n_uncovered_failure_points"]:
        issues.append(f"{comm['n_uncovered_failure_points']} sampled communication outages")
    joint_m = max(ts["transport_makespan_s"],
                  *(p["return_s"] for p in replay)) if replay else ts["transport_makespan_s"]
    audit = {
        "pass_sampled": not issues,
        "continuous_time_certification": "see separate _continuous_cert.json file",
        "issues": issues,
        "transport": ts,
        "relay": {"n_sorties": len(replay),
                  "energy_kwh": sum(p["energy_kwh"] for p in replay),
                  "min_soc_pct": min((p["soc_end_pct"] for p in replay), default=None)},
        "communication": comm,
        "joint_makespan_s": joint_m,
        "total_energy_kwh": ts["transport_energy_kwh"] + sum(p["energy_kwh"] for p in replay),
    }
    out = args.solution.with_name(args.solution.stem + "_audit.json")
    out.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(audit, ensure_ascii=False, indent=2))
    print(f"Audit output: {out}")
    return 0 if audit["pass_sampled"] else 3


if __name__ == "__main__":
    sys.exit(main())
