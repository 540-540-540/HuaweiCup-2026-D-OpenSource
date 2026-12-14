"""Transport-neighborhood search with a relay CP-SAT subproblem.

This searches a finite neighborhood of Q2 route decisions. It deliberately
does not claim global optimality over all routes or continuous hover sites.
"""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

from common import Case
from comm import Links, load_comm, load_relay
from relay_physics import relay_from_model
import solve

import q2_model


def to_specs(schedule):
    return tuple(q2_model.Spec(row["type"], tuple(
        (stop["area"], tuple(stop["boxes"])) for stop in row["stops"]))
        for row in schedule["sorties"])


def _pick_sortie(items, choices, rng, hot, hot_p=0.6):
    """Pick a sortie index from `choices`, biased toward `hot` (relay-shifted)."""
    if hot and rng.random() < hot_p:
        hc = [i for i in choices if i in hot]
        if hc:
            return rng.choice(hc)
    return rng.choice(choices)


def mutate(specs, rng, hot=None):
    items = list(specs)
    op = rng.choice(["stop_order", "box_order", "transfer", "split", "merge", "type"])
    if op == "stop_order":
        choices = [i for i, s in enumerate(items) if len(s.stops) >= 2]
        if not choices:
            return None, op
        i = _pick_sortie(items, choices, rng, hot)
        stops = list(items[i].stops)
        a, b = rng.sample(range(len(stops)), 2)
        stops[a], stops[b] = stops[b], stops[a]
        items[i] = q2_model.Spec(items[i].type, tuple(stops))
    elif op == "box_order":
        choices = [(i, k) for i, s in enumerate(items)
                   for k, (_, ids) in enumerate(s.stops) if len(ids) >= 2]
        if not choices:
            return None, op
        if hot and rng.random() < 0.6:
            hc = [c for c in choices if c[0] in hot]
            if hc:
                i, k = rng.choice(hc)
            else:
                i, k = rng.choice(choices)
        else:
            i, k = rng.choice(choices)
        stops = list(items[i].stops)
        area, ids = stops[k]
        ids = list(ids)
        a, b = rng.sample(range(len(ids)), 2)
        ids[a], ids[b] = ids[b], ids[a]
        stops[k] = (area, tuple(ids))
        items[i] = q2_model.Spec(items[i].type, tuple(stops))
    elif op == "transfer":
        choices = [i for i, s in enumerate(items) if len(s.ids) >= 2]
        if not choices:
            return None, op
        src = _pick_sortie(items, choices, rng, hot)
        dst = rng.choice([i for i in range(len(items)) if i != src])
        s0 = list(items[src].stops)
        k = rng.randrange(len(s0))
        area, ids = s0[k]
        ids = list(ids)
        bid = rng.choice(ids)
        ids.remove(bid)
        if ids:
            s0[k] = (area, tuple(ids))
        else:
            s0.pop(k)
        s1 = list(items[dst].stops)
        same = next((j for j, (a, _) in enumerate(s1) if a == area), None)
        if same is None:
            s1.append((area, (bid,)))
        else:
            a, target = s1[same]
            target = list(target)
            target.insert(rng.randrange(len(target) + 1), bid)
            s1[same] = (a, tuple(target))
        items[src] = q2_model.Spec(items[src].type, tuple(s0))
        items[dst] = q2_model.Spec(items[dst].type, tuple(s1))
    elif op == "split":
        choices = [i for i, s in enumerate(items) if len(s.ids) >= 2]
        if not choices:
            return None, op
        i = _pick_sortie(items, choices, rng, hot)
        s = items[i]
        if len(s.stops) >= 2:
            k = rng.randrange(len(s.stops))
            left = tuple(v for j, v in enumerate(s.stops) if j != k)
            right = (s.stops[k],)
        else:
            area, ids = s.stops[0]
            cut = rng.randrange(1, len(ids))
            left, right = ((area, ids[:cut]),), ((area, ids[cut:]),)
        items[i] = q2_model.Spec(s.type, left)
        items.append(q2_model.Spec(s.type, right))
    elif op == "merge":
        if len(items) < 2:
            return None, op
        a, b = sorted(rng.sample(range(len(items)), 2))
        stops = list(items[a].stops)
        for area, ids in items[b].stops:
            j = next((k for k, (name, _) in enumerate(stops) if name == area), None)
            if j is None:
                stops.append((area, ids))
            else:
                stops[j] = (area, stops[j][1] + ids)
        kind = rng.choice([items[a].type, items[b].type, "C"])
        items[a] = q2_model.Spec(kind, tuple(stops))
        items.pop(b)
    else:
        i = rng.randrange(len(items))
        kinds = [g for g in ("A", "B", "C") if g != items[i].type]
        items[i] = q2_model.Spec(rng.choice(kinds), items[i].stops)
    return tuple(items), op


def q2_schedule(case, specs, seed):
    evaluator = q2_model.Evaluator(case)
    tasks = q2_model.build_tasks(case, evaluator, specs)
    if tasks is None:
        return None
    scheduled = q2_model.order_search(
        case, tasks,
        [tuple(range(len(tasks))), q2_model.mix_order(case, tasks)],
        "L", seed, 400)
    summ = scheduled["summary"]
    if summ["hard_violations"] or summ["min_soc_pct"] < 20 - 1e-7:
        return None
    return scheduled


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", choices=list(solve.Q2_FILES), default="k19")
    ap.add_argument("--q2-file", type=Path, default=None, help="Exact Q2 final JSON; overrides --base")
    ap.add_argument("--candidates", type=int, default=20)
    ap.add_argument("--attempts", type=int, default=400)
    ap.add_argument("--relay-seconds", type=float, default=30)
    ap.add_argument("--sites", choices=["legacy", "expanded", "height"], default="legacy")
    ap.add_argument("--dt", type=float, default=10)
    ap.add_argument("--guard", type=int, default=10)
    ap.add_argument("--slots", type=int, default=6)
    ap.add_argument("--objective", choices=["k-m-e", "lateness"], default="lateness")
    ap.add_argument("--allow-shift", action="store_true")
    ap.add_argument("--max-shift", type=int, default=3600)
    ap.add_argument("--shift-step", type=int, default=60)
    ap.add_argument("--require-zero-soft", action="store_true")
    ap.add_argument("--seed", type=int, default=20260925)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--output-dir", type=Path,
                    default=solve.PROJECT / "results" / "soc20" / "joint_search")
    args = ap.parse_args()
    if (args.candidates < 1 or args.attempts < 1 or args.relay_seconds <= 0
            or args.shift_step < 1 or args.max_shift < 0 or args.workers < 1):
        ap.error("positive candidates, attempts, relay-seconds, shift-step and workers required")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)
    case = Case(solve.DATA_ROOT)
    links = Links(case, load_comm(solve.DATA_ROOT))
    rm = load_relay(solve.DATA_ROOT)
    solve.CASE = case
    solve.RELAY = relay_from_model(rm)
    q2_path = solve.checked_q2_path(
        args.q2_file if args.q2_file else solve.Q2 / solve.Q2_FILES[args.base])
    initial = json.loads(q2_path.read_text(encoding="utf-8"))
    base_specs = to_specs(initial)
    seen = {base_specs}
    examined = []
    successful = 0
    for attempt in range(args.attempts):
        if successful >= args.candidates:
            break
        # Recenter the neighborhood occasionally around the best transport
        # route found so far, while keeping the confirmed Q2 seed available.
        source = base_specs
        hot = None
        if examined and rng.random() < 0.5:
            source = examined[0]["specs"]
        # Bias the next mutation toward the sorties that carry the largest
        # relay-induced shift in the best solution found so far.
        if examined and examined[0].get("shifts"):
            sh = examined[0]["shifts"]
            hot = [int(i) for i, v in sh.items() if v > 60]
        specs, op = mutate(source, rng, hot)
        if specs is None or specs in seen:
            continue
        seen.add(specs)
        schedule = q2_schedule(case, specs, args.seed + attempt)
        if schedule is None:
            continue
        if (args.require_zero_soft and
                schedule["summary"]["L_soft_weighted_tardiness"] > 1e-8):
            continue
        try:
            traj, fail, times, owners, sites, access = solve.prepare(
                case, links, schedule, rm, args.sites, args.dt)
        except RuntimeError:
            continue
        successful += 1
        summary, relays, shifts = solve.optimize(
            times, owners, sites, access, schedule, rm, args.slots, args.guard,
            args.relay_seconds, args.workers, False, args.allow_shift,
            args.max_shift, args.objective, 0, args.require_zero_soft,
            args.shift_step)
        row = {
            "attempt": attempt, "operator": op, "transport_summary": schedule["summary"],
            "solver": summary, "shifts": shifts, "relay_sorties": relays,
            "specs": specs,
        }
        examined.append(row)
        if relays:
            out = args.output_dir / f"joint_trial_{successful:03d}.json"
            result = {
                "input": {"q2_file": q2_path.name, "q2_sha256": solve.digest(q2_path),
                          "raw_data_hashes": case.hashes},
                "transport_base": args.base,
                "transport_unchanged": False,
                "transport_schedule": schedule,
                "transport_shifts_s": shifts,
                "model": {"sites": args.sites, "sample_dt_s": args.dt,
                          "slots": args.slots, "guard_s": args.guard,
                          "allow_shift": args.allow_shift,
                          "max_shift_s": args.max_shift,
                          "shift_step_s": args.shift_step},
                "solver": summary,
                "relay_sorties": relays,
                "outer": {"operator": op, "attempt": attempt, "seed": args.seed},
            }
            out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            row["file"] = out.name
        print(json.dumps({"candidate": successful, "op": op,
                          "transport_L": schedule["summary"]["L_soft_weighted_tardiness"],
                          "joint_L_integer_s": summary.get("soft_weighted_lateness_integer_s"),
                          "transport_M": schedule["summary"]["M_makespan_s"],
                          "status": summary["status"],
                          "joint_M": summary.get("joint_makespan_s"),
                          "relay_K": summary.get("n_relay_sorties"),
                          "file": row.get("file")}, ensure_ascii=False), flush=True)
        examined.sort(key=lambda x: (
            not bool(x["relay_sorties"]),
            x["solver"].get("soft_weighted_lateness_integer_s", float("inf")),
            x["solver"].get("joint_makespan_s", float("inf")),
            x["solver"].get("n_relay_sorties", float("inf"))))
    overview = [{k: v for k, v in r.items() if k not in ("specs", "relay_sorties")}
                for r in examined]
    out = args.output_dir / "joint_search_overview.json"
    out.write_text(json.dumps(overview, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Examined {successful} candidates. Overview: {out}")


if __name__ == "__main__":
    main()
