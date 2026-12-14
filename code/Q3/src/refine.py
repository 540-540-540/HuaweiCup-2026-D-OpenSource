"""Re-optimize the relay layer and transport shifts of a saved Q3 route."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from common import Case
from comm import Links, load_comm, load_relay
from relay_physics import relay_from_model
import solve


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("solution", type=Path, help="Saved Q3 JSON containing a transport schedule")
    ap.add_argument("--sites", choices=["legacy", "expanded", "height"], default="expanded")
    ap.add_argument("--dt", type=float, default=10.0)
    ap.add_argument("--guard", type=int, default=10)
    ap.add_argument("--slots", type=int, default=6)
    ap.add_argument("--seconds", type=float, default=600.0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--max-shift", type=int, default=3600)
    ap.add_argument("--shift-step", type=int, default=1)
    ap.add_argument("--max-relays", type=int, default=0)
    ap.add_argument("--objective", choices=["k-m-e", "lateness"], default="lateness")
    ap.add_argument("--require-zero-soft", action="store_true")
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    if (args.dt <= 0 or args.guard < 0 or args.slots < 1 or
            args.seconds <= 0 or args.shift_step < 1 or args.max_shift < 0):
        ap.error("dt, slots, seconds and shift-step must be positive; guard and max-shift must be nonnegative")

    prior = json.loads(args.solution.read_text(encoding="utf-8"))
    q2_path = solve.checked_q2_path(Path(prior["input"]["q2_file"]),
                                    prior["input"]["q2_sha256"])
    schedule = prior.get("transport_schedule")
    if schedule is None:
        schedule = json.loads(q2_path.read_text(encoding="utf-8"))
    case = Case(solve.DATA_ROOT)
    rm = load_relay(solve.DATA_ROOT)
    links = Links(case, load_comm(solve.DATA_ROOT))
    solve.CASE = case
    solve.RELAY = relay_from_model(rm)
    traj, fail, times, owners, sites, access = solve.prepare(
        case, links, schedule, rm, args.sites, args.dt)
    print(json.dumps({"transport_sorties": len(schedule["sorties"]),
                      "failure_samples": len(fail),
                      "sites": [s["name"] for s in sites],
                      "trajectory_discrepancy_s": traj["max_time_discrepancy_s"]},
                     ensure_ascii=False), flush=True)
    summary, rows, shifts = solve.optimize(
        times, owners, sites, access, schedule, rm, args.slots, args.guard,
        args.seconds, args.workers, False, True, args.max_shift,
        args.objective, args.max_relays, args.require_zero_soft,
        args.shift_step)
    report = {
        "input": prior["input"],
        "transport_base": prior.get("transport_base"),
        "transport_unchanged": False,
        "transport_schedule": schedule,
        "transport_shifts_s": shifts,
        "model": {"sites": args.sites, "sample_dt_s": args.dt,
                  "slots": args.slots, "guard_s": args.guard,
                  "allow_shift": True, "max_shift_s": args.max_shift,
                  "shift_step_s": args.shift_step},
        "solver": summary,
        "relay_sorties": rows,
        "refined_from": args.solution.name,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    print(f"Output: {args.output}", flush=True)
    return 0 if rows else 2


if __name__ == "__main__":
    raise SystemExit(main())
