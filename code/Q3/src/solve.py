"""Fixed-transport relay optimization for Q3.

The CP-SAT claim is limited to the sampled event set and the chosen hover
sites. A separate audit evaluates the unrounded physical times and links.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path

import numpy as np
from ortools.sat.python import cp_model

from common import Case
from comm import Links, load_comm, load_relay
from relay_physics import relay_from_model, relay_sortie, charge_time_s
from trajectory import make_trajectory

PROJECT = Path(__file__).resolve().parents[1]
# Use the shared D inputs and the submitted Q2 schedules directly.
DATA_ROOT = PROJECT.parent / "D题"
Q2 = PROJECT.parent / "Q2" / "5_结果数据"
Q2_ALLOWED = (Q2.resolve(),)
Q2_FILES = {
    "k18": "最终方案_A_K18_soc20.json",
    "k19": "最终方案_能耗最低_K19_soc20.json",
    "a_k19": "最终方案_A_K19_soc20.json",
    "a_k20": "最终方案_A_K20_soc20.json",
    "a_k21": "最终方案_A_K21_soc20.json",
    "a_k22": "最终方案_A_K22_soc20.json",
    "a_k23": "最终方案_A_K23_soc20.json",
    "a_k24": "最终方案_A_K24_soc20.json",
    "b_me": "最终方案_B_ME_soc20.json",
    "b_mek": "最终方案_B_MEK_soc20.json",
    "k23": "最终方案_时间优先_K23.json",
    "k24_balanced": "最终方案_时间能耗均衡_K24.json",
    "k24_fast": "最终方案_最快_K24.json",
    # 问题二终稿（20260925）新增的“时间加权”系列，为最新最优种子。
    "tw_k18": "最终方案_时间加权_K18_soc20.json",
    "tw_k19": "最终方案_时间加权_K19_soc20.json",
    "tw_k20": "最终方案_时间加权_K20_soc20.json",
    "tw_k21": "最终方案_时间加权_K21_soc20.json",
    "tw_k22": "最终方案_时间加权_K22_soc20.json",
    "tw_k23": "最终方案_时间加权_K23_soc20.json",
    "tw_k24": "最终方案_时间加权_K24_soc20.json",
}


def checked_q2_path(path: Path, sha256: str | None = None) -> Path:
    # Archived solutions retain their original absolute Q2 path.  Rebind only
    # to the bundled file with the same basename and verify its SHA-256 below.
    if path.parent.resolve() not in Q2_ALLOWED:
        path = Q2 / path.name
    path = path.resolve()
    if (path.parent not in Q2_ALLOWED or path.suffix.lower() != ".json"
            or not path.name.startswith("最终方案_") or path.stem.endswith("_audit")):
        raise ValueError("Q2 input must be a top-level final JSON in Q2/5_结果数据")
    if sha256 is not None and digest(path) != sha256:
        raise ValueError("Q2 input SHA-256 changed")
    return path
LEGACY_SITES = [
    ("east", 109.2710, 23.0144, 300.0),
    ("west_central", 109.2024, 23.0495, 300.0),
    ("north", 109.2486, 23.0603, 300.0),
    ("west", 109.1789, 23.0303, 300.0),
]


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def candidate_sites(case: Case, mode: str) -> list[tuple[str, float, float, float]]:
    sites = list(LEGACY_SITES)
    if mode == "expanded":
        for name, a, b in (("east_west_mid", 0, 1), ("north_west_mid", 2, 3),
                           ("east_north_mid", 0, 2), ("west_north_mid", 1, 2)):
            _, x0, y0, _ = sites[a]
            _, x1, y1, _ = sites[b]
            sites.append((name, (x0 + x1) / 2, (y0 + y1) / 2, 300.0))
        for area in ("S003", "S007", "S010", "S013"):
            p = case.nodes[area]
            sites.append((area + "_300", p.lon, p.lat, 300.0))
    if mode == "height":
        sites += [(name + "_225", lon, lat, 225.0)
                  for name, lon, lat, _ in LEGACY_SITES]
    return sites


def prepare(case, links, schedule, rm, mode, dt):
    traj = make_trajectory(case, schedule, dt=dt)
    direct = links.available(traj["points"], links.gateway, "direct")
    fail = np.flatnonzero(~direct)
    points = traj["points"][fail]
    times = traj["times"][fail]
    owners = traj["owners"][fail]
    relay = relay_from_model(rm)
    sites = []
    access = []
    for name, lon, lat, agl in candidate_sites(case, mode):
        if agl > rm.max_agl_m + 1e-9 or agl <= 0:
            continue
        try:
            ground = float(case.dem.elevation_single(lon, lat))
            ep = (lon, lat, ground + agl)
            if not bool(links.available(np.asarray([ep]), links.gateway, "backhaul")[0]):
                continue
            mask = links.available(points, ep, "access")
            if not np.any(mask):
                continue
            phy = relay_sortie(case, relay, lon, lat, agl, 0.0, 0.0)
            fixed = phy["e_out_kwh"] + phy["e_back_kwh"]
            if fixed > (1 - rm.reserve) * rm.energy_kwh:
                continue
            sites.append({
                "name": name, "lon": lon, "lat": lat, "agl_m": agl,
                "alt_m": ep[2], "ground_m": ground,
                "lead_s": phy["lead_s"] + rm.prep_s,
                "back_s": phy["back_s"],
                "fixed_energy_kwh": fixed,
            })
            access.append(mask)
        except ValueError:
            continue
    if not sites:
        raise RuntimeError("No feasible hover sites")
    a = np.asarray(access, dtype=bool)
    not_spatially_covered = np.flatnonzero(~np.any(a, axis=0))
    if len(not_spatially_covered):
        raise RuntimeError(
            f"{len(not_spatially_covered)} direct-failure samples cannot be "
            f"covered by any site; try --sites expanded")
    return traj, fail, times, owners, sites, a


def optimize(times, owners, sites, access, schedule, rm, slots, guard, seconds,
             workers, log, allow_shift, max_shift, objective, max_relays,
             require_zero_soft=False, shift_step=60):
    """Exact CP-SAT for fixed sites, integer-second service windows and events."""
    model = cp_model.CpModel()
    horizon = max(15000, int(math.ceil(max(times, default=0))) + max_shift + 4000)
    transport_return = max(row["return_s"] for row in schedule["sorties"])
    capacity = int(math.floor(rm.energy_kwh * 1_000_000 + 1e-7))
    budget = int(math.floor((1 - rm.reserve) * capacity + 1e-7))
    hover_rate = int(math.ceil((rm.hover_kw + rm.comm_kw) / 3600 * 1_000_000))
    lead = [math.ceil(s["lead_s"] - 1e-10) for s in sites]
    back = [math.ceil(s["back_s"] - 1e-10) for s in sites]
    fixed = [math.ceil(s["fixed_energy_kwh"] * 1_000_000 - 1e-7) for s in sites]
    if any(x >= budget for x in fixed):
        raise ValueError("Site fixed energy exceeds battery budget")

    # Equivalent failure samples at the same integer second and with the same
    # set of usable sites form one coverage event.
    events = {}
    for k, t in enumerate(times):
        usable = tuple(int(j) for j in np.flatnonzero(access[:, k]))
        lo = math.floor(float(t) + 1e-8) - guard
        hi = math.ceil(float(t) - 1e-8) + guard
        owner = int(owners[k])
        events[(lo, hi, usable, owner)] = events.get((lo, hi, usable, owner), 0) + 1
    events = list(events)

    shifts = []
    for i, row in enumerate(schedule["sorties"]):
        if allow_shift:
            units = model.NewIntVar(0, max_shift // shift_step, f"transport_shift_units_{i}")
            shifts.append(shift_step * units)
        else:
            shifts.append(0)
    if allow_shift:
        # Preserve the saved physical route and each resource's sortie order.
        for key, ready_key in (("uav", "return_s"), ("battery", "battery_ready_s")):
            by_resource = {}
            for i, row in enumerate(schedule["sorties"]):
                by_resource.setdefault(row[key], []).append(i)
            for ids in by_resource.values():
                ids.sort(key=lambda i: schedule["sorties"][i]["start_s"])
                for a, b in zip(ids, ids[1:]):
                    model.Add(math.floor(schedule["sorties"][b]["start_s"])
                              + shifts[b] >=
                              math.ceil(schedule["sorties"][a][ready_key] - 1e-9)
                              + shifts[a])
        for i, row in enumerate(schedule["sorties"]):
            for stop in row["stops"]:
                for bid in stop["boxes"]:
                    box = CASE.boxes[bid]
                    due = []
                    if box.first_batch:
                        due.append(box.first_deadline_s)
                    if box.category == "医疗物资":
                        due.append(box.expected_s)
                    if due:
                        model.Add(shifts[i] <=
                                  math.floor(min(due) - schedule["deliveries"][bid] + 1e-9))

    entries = []
    intervals_by_drone = [[] for _ in range(rm.n_units)]
    intervals_by_module = [[] for _ in range(rm.n_modules)]
    for i in range(slots):
        p = model.NewBoolVar(f"present_{i}")
        y = [model.NewBoolVar(f"site_{i}_{j}") for j in range(len(sites))]
        model.Add(sum(y) == p)
        s = model.NewIntVar(0, horizon, f"service_start_{i}")
        e = model.NewIntVar(0, horizon, f"service_end_{i}")
        d = model.NewIntVar(0, horizon, f"service_duration_{i}")
        model.Add(d == e - s)
        model.Add(d >= p)
        model.Add(s <= horizon * p)
        model.Add(e <= horizon * p)
        model.Add(s >= sum(y[j] * lead[j] for j in range(len(sites))))
        energy = model.NewIntVar(0, budget, f"energy_mWh_{i}")
        model.Add(energy == sum(y[j] * fixed[j] for j in range(len(sites)))
                  + hover_rate * d)
        model.Add(energy <= budget * p)
        ret = model.NewIntVar(0, horizon + 2000, f"return_{i}")
        model.Add(ret == e + sum(y[j] * back[j] for j in range(len(sites))))
        occ_start = model.NewIntVar(0, horizon, f"occupy_start_{i}")
        model.Add(occ_start == s - sum(y[j] * lead[j]
                                        for j in range(len(sites))))
        release = model.NewIntVar(0, horizon + 2500, f"release_{i}")
        model.Add(release == ret + int(math.ceil(rm.turn_s)) * p)
        charge = model.NewIntVar(0, math.ceil(rm.full_charge_s), f"charge_{i}")
        model.Add(charge == 0).OnlyEnforceIf(p.Not())
        first = model.NewBoolVar(f"high_soc_charge_{i}")
        second = model.NewBoolVar(f"low_soc_charge_{i}")
        model.Add(first + second == p)
        threshold = capacity // 10
        model.Add(energy <= threshold).OnlyEnforceIf(first)
        model.Add(energy >= threshold + 1).OnlyEnforceIf(second)
        full = int(round(rm.full_charge_s))
        # Ceiling of the annex's two affine charging branches, in seconds.
        model.Add(2 * charge * capacity >= 7 * full * energy).OnlyEnforceIf(first)
        model.Add(2 * charge * capacity <= 7 * full * energy + 2 * capacity - 1).OnlyEnforceIf(first)
        model.Add(18 * capacity * charge >=
                  5 * full * capacity + 13 * full * energy).OnlyEnforceIf(second)
        model.Add(18 * capacity * charge <=
                  5 * full * capacity + 13 * full * energy + 18 * capacity - 1
                  ).OnlyEnforceIf(second)
        module_end = model.NewIntVar(0, horizon + 4000, f"module_ready_{i}")
        model.Add(module_end == ret + charge)

        drones = [model.NewBoolVar(f"drone_{i}_{k}") for k in range(rm.n_units)]
        modules = [model.NewBoolVar(f"module_{i}_{k}") for k in range(rm.n_modules)]
        model.Add(sum(drones) == p)
        model.Add(sum(modules) == p)
        drone_size = model.NewIntVar(0, horizon + 2500, f"drone_size_{i}")
        module_size = model.NewIntVar(0, horizon + 4000, f"module_size_{i}")
        model.Add(drone_size == release - occ_start)
        model.Add(module_size == module_end - occ_start)
        for k, choose in enumerate(drones):
            intervals_by_drone[k].append(
                model.NewOptionalIntervalVar(occ_start, drone_size, release,
                                             choose, f"drone_iv_{i}_{k}"))
        for k, choose in enumerate(modules):
            intervals_by_module[k].append(
                model.NewOptionalIntervalVar(occ_start, module_size, module_end,
                                             choose, f"module_iv_{i}_{k}"))
        entries.append(dict(p=p, y=y, s=s, e=e, d=d, energy=energy, ret=ret,
                            occ_start=occ_start, release=release,
                            charge=charge, module_end=module_end,
                            drones=drones, modules=modules))
    for iv in intervals_by_drone + intervals_by_module:
        model.AddNoOverlap(iv)
    for i in range(slots - 1):
        model.Add(entries[i]["p"] >= entries[i + 1]["p"])
        # Relay slots have no identity; sort active slots by service start.
        model.Add(entries[i]["s"] <= entries[i + 1]["s"]).OnlyEnforceIf(
            entries[i + 1]["p"])

    for k, (lo, hi, usable, owner) in enumerate(events):
        covers = []
        for i, row in enumerate(entries):
            c = model.NewBoolVar(f"covers_{k}_{i}")
            model.Add(row["s"] <= lo + shifts[owner]).OnlyEnforceIf(c)
            model.Add(row["e"] >= hi + shifts[owner]).OnlyEnforceIf(c)
            model.AddBoolOr([c.Not()] + [row["y"][j] for j in usable])
            covers.append(c)
        model.AddBoolOr(covers)

    n = model.NewIntVar(0, slots, "number_of_relay_sorties")
    model.Add(n == sum(x["p"] for x in entries))
    if max_relays:
        model.Add(n <= max_relays)
    makespan = model.NewIntVar(0, horizon + 2000, "joint_makespan")
    model.AddMaxEquality(makespan,
                         [math.ceil(row["return_s"] - 1e-9) + shifts[i]
                          for i, row in enumerate(schedule["sorties"])]
                         + [x["ret"] for x in entries])
    total_energy = model.NewIntVar(0, budget * slots, "relay_energy_mWh")
    model.Add(total_energy == sum(x["energy"] for x in entries))
    energy_wh = model.NewIntVar(0, budget * slots // 1000, "relay_energy_Wh")
    model.AddDivisionEquality(energy_wh, total_energy, 1000)
    soft_terms = []
    box_owner = {bid: i for i, row in enumerate(schedule["sorties"])
                 for stop in row["stops"] for bid in stop["boxes"]}
    for bid, box in CASE.boxes.items():
        hard = box.first_batch or box.category == "医疗物资"
        if hard:
            continue
        initial = math.ceil(schedule["deliveries"][bid] - box.expected_s - 1e-9)
        tard = model.NewIntVar(0, max_shift + max(0, initial), "soft_tard_" + bid)
        model.AddMaxEquality(tard, [0, initial + shifts[box_owner[bid]]])
        soft_terms.append((int(round(box.priority)), tard))
    soft_loss = model.NewIntVar(0, 10_000_000, "soft_weighted_lateness_integer_s")
    model.Add(soft_loss == sum(w * tard for w, tard in soft_terms))
    if require_zero_soft:
        model.Add(soft_loss == 0)
    if objective == "lateness":
        # Integer-second approximation to L first, then M, K_R and E.
        model.Minimize(10_000_000_000 * soft_loss + 100_000 * makespan
                       + 10_000 * n + energy_wh)
    else:
        # Lexicographic for bounded M and E: K_R, then M, then E (Wh).
        model.Minimize(10_000_000_000 * n + 100_000 * makespan + energy_wh)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = seconds
    solver.parameters.num_search_workers = workers
    solver.parameters.log_search_progress = log
    solver.parameters.random_seed = 20260925
    status = solver.Solve(model)
    summary = {
        "status": solver.StatusName(status),
        "objective": solver.ObjectiveValue() if status in (cp_model.OPTIMAL, cp_model.FEASIBLE) else None,
        "best_bound": solver.BestObjectiveBound(),
        "wall_time_s": solver.WallTime(),
        "n_coverage_events": len(events),
        "n_direct_failure_samples": len(times),
        "n_sites": len(sites),
        "n_slots": slots,
        "guard_s": guard,
        "time_grid_s": 1,
        "scope": ("fixed transport routes, saved resource order, optional "
                  f"{shift_step}-second sortie shifts, fixed hover-site candidates, "
                  "sampled coverage events, integer-second relay service windows"),
        "allow_transport_shifts": allow_shift,
        "objective_mode": objective,
        "require_zero_soft": require_zero_soft,
        "max_relay_sorties": max_relays,
    }
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return summary, [], {}
    rows = []
    for i, x in enumerate(entries):
        if not solver.Value(x["p"]):
            continue
        j = next(j for j, v in enumerate(x["y"]) if solver.Value(v))
        site = sites[j]
        start = solver.Value(x["s"])
        end = solver.Value(x["e"])
        phy = relay_sortie(CASE, RELAY, site["lon"], site["lat"], site["agl_m"],
                           start, end)
        rows.append({
            "relay_sortie_id": len(rows) + 1,
            "drone": f"R0{next(k for k,v in enumerate(x['drones']) if solver.Value(v))+1}",
            "module": f"M0{next(k for k,v in enumerate(x['modules']) if solver.Value(v))+1}",
            "site": site,
            "service_start_s": start,
            "service_end_s": end,
            "occupy_start_s": phy["occupy_start_s"],
            "return_s": phy["return_s"],
            "release_s": phy["release_s"],
            "component_ready_s": phy["component_ready_s"],
            "energy_kwh": phy["energy_kwh"],
            "soc_end_pct": phy["soc_end_pct"],
            "cp_energy_mWh": solver.Value(x["energy"]),
        })
    shift_values = {str(i): solver.Value(shifts[i]) for i in range(len(shifts))}
    summary.update({
        "n_relay_sorties": len(rows),
        "joint_makespan_s": max(
            *(schedule["sorties"][i]["return_s"] + shift_values[str(i)]
              for i in range(len(shifts))), *(r["return_s"] for r in rows)),
        "relay_energy_kwh": sum(r["energy_kwh"] for r in rows),
        "min_relay_soc_pct": min(r["soc_end_pct"] for r in rows),
        "n_shifted_transport_sorties": sum(x > 0 for x in shift_values.values()),
        "soft_weighted_lateness_integer_s": solver.Value(soft_loss),
    })
    return summary, rows, shift_values


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", choices=list(Q2_FILES), default="k19")
    ap.add_argument("--q2-file", type=Path, default=None, help="Exact Q2 final JSON; overrides --base")
    ap.add_argument("--sites", choices=["legacy", "expanded", "height"], default="legacy")
    ap.add_argument("--dt", type=float, default=10.0, help="Initial coverage sampling in seconds")
    ap.add_argument("--slots", type=int, default=6)
    ap.add_argument("--guard", type=int, default=10)
    ap.add_argument("--seconds", type=float, default=90.0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--log", action="store_true")
    ap.add_argument("--allow-shift", action="store_true")
    ap.add_argument("--max-shift", type=int, default=3600)
    ap.add_argument("--shift-step", type=int, default=60)
    ap.add_argument("--objective", choices=["k-m-e", "lateness"], default="k-m-e")
    ap.add_argument("--max-relays", type=int, default=0)
    ap.add_argument("--require-zero-soft", action="store_true",
                    help="Constrain every soft-deadline box to arrive on time")
    ap.add_argument("--output", type=Path, default=None)
    args = ap.parse_args()
    if (args.dt <= 0 or args.slots < 1 or args.guard < 0
            or args.shift_step <= 0 or args.max_shift < 0
            or args.seconds <= 0 or args.workers < 1):
        ap.error("dt, slots, shift-step, seconds and workers must be positive; guard and max-shift must be nonnegative")
    global CASE, RELAY
    CASE = Case(DATA_ROOT)
    rm = load_relay(DATA_ROOT)
    RELAY = relay_from_model(rm)
    links = Links(CASE, load_comm(DATA_ROOT))
    path = checked_q2_path(args.q2_file if args.q2_file else Q2 / Q2_FILES[args.base])
    schedule = json.loads(path.read_text(encoding="utf-8"))
    traj, fail, times, owners, sites, access = prepare(
        CASE, links, schedule, rm, args.sites, args.dt)
    print(json.dumps({"base": args.base, "transport_sorties": len(schedule["sorties"]),
                      "failure_samples": len(fail), "sites": [x["name"] for x in sites],
                      "transport_trajectory_discrepancy_s":
                      traj["max_time_discrepancy_s"]}, ensure_ascii=False), flush=True)
    summary, rows, shifts = optimize(times, owners, sites, access, schedule,
                                     rm, args.slots, args.guard, args.seconds,
                                     args.workers, args.log, args.allow_shift,
                                     args.max_shift, args.objective, args.max_relays,
                                     args.require_zero_soft, args.shift_step)
    report = {
        "input": {"q2_file": path.name, "q2_sha256": digest(path),
                  "raw_data_hashes": CASE.hashes},
        "transport_base": args.base,
        "transport_unchanged": not any(shifts.values()),
        "transport_summary": schedule["summary"],
        "transport_shifts_s": shifts,
        "model": {"sites": args.sites, "sample_dt_s": args.dt,
                  "slots": args.slots, "guard_s": args.guard,
                  "allow_shift": args.allow_shift, "max_shift_s": args.max_shift,
                  "shift_step_s": args.shift_step},
        "solver": summary,
        "relay_sorties": rows,
    }
    out = args.output or PROJECT / "results" / f"fixed_{args.base}_{args.sites}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    print(f"Output: {out}", flush=True)
    return 0 if rows else 2


if __name__ == "__main__":
    sys.exit(main())
