"""Export a certified Q3 solution into auditable Chinese CSV tables.

The saved Q3 transport schedule is unshifted. Always apply transport_shifts_s
before reporting deliveries, returns, deadlines or resource occupancy.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import Counter
from pathlib import Path

import numpy as np

import audit
import solve
from audit import q2_model
from comm import Links, load_comm, load_relay
from common import Case
from trajectory import make_trajectory


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def number(value, digits=6):
    return "" if value is None else round(float(value), digits)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("solution", type=Path)
    ap.add_argument("--prefix", type=Path, required=True,
                    help="Files are saved as PREFIX_逐箱交付.csv etc.")
    args = ap.parse_args()
    result_path = args.solution.resolve()
    prefix = args.prefix.resolve()
    prefix.parent.mkdir(parents=True, exist_ok=True)
    result = json.loads(result_path.read_text(encoding="utf-8"))
    q2_file = solve.checked_q2_path(
        Path(result["input"]["q2_file"]), result["input"]["q2_sha256"])
    data_root = solve.DATA_ROOT
    case = Case(data_root)
    links = Links(case, load_comm(data_root))
    rm = load_relay(data_root)
    base = result.get("transport_schedule") or json.loads(q2_file.read_text(encoding="utf-8"))
    schedule = audit.moved_schedule(base, result.get("transport_shifts_s", {}))
    transport_issues, ts = audit.audit_transport(case, schedule)
    relay_issues, relay_replay = audit.audit_relays(
        case, links, rm, result["relay_sorties"])
    communication = audit.audit_communication(
        case, links, schedule, result["relay_sorties"], 1.0)
    cert_path = result_path.with_name(result_path.stem + "_continuous_cert.json")
    cert = json.loads(cert_path.read_text(encoding="utf-8"))
    if (transport_issues or relay_issues or communication["n_uncovered_failure_points"]
            or not cert["pass"]):
        raise RuntimeError("Only audited and continuously certified solutions can be exported")

    owners = {}
    transport_rows = []
    resource_rows = []
    for i, row in enumerate(schedule["sorties"]):
        ids = [bid for stop in row["stops"] for bid in stop["boxes"]]
        owners.update({bid: i for bid in ids})
        transport_rows.append({
            "架次序号": i + 1, "原始索引": i, "机型": row["type"],
            "运输机": row["uav"], "电池": row["battery"],
            "服务区顺序": "→".join(stop["area"] for stop in row["stops"]),
            "货箱编号": ";".join(ids), "箱数": len(ids),
            "错峰秒": number(result["transport_shifts_s"].get(str(i), 0)),
            "起飞秒": number(row["start_s"]),
            "到站秒": ";".join(str(number(x)) for x in row["arrival_s"]),
            "返航O01秒": number(row["return_s"]),
            "电池充满秒": number(row["battery_ready_s"]),
            "能耗kWh": number(row["energy_kwh"], 9),
            "返航SOC百分比": number(100 * row["soc_end"]),
        })
        for kind, name, finish in (
                ("运输机", row["uav"], row["return_s"]),
                ("运输电池", row["battery"], row["battery_ready_s"])):
            resource_rows.append({"资源类别": kind, "资源编号": name,
                                  "架次": f"T{i+1}",
                                  "占用开始秒": number(row["start_s"]),
                                  "可再次使用秒": number(finish)})
    write_csv(prefix.with_name(prefix.name + "_运输架次.csv"),
              list(transport_rows[0]), transport_rows)

    box_rows = []
    for bid in sorted(case.boxes):
        box = case.boxes[bid]
        delivered = float(schedule["deliveries"][bid])
        hard_due = q2_model.hard_due(box)
        hard = math.isfinite(hard_due)
        box_rows.append({
            "货箱编号": bid, "服务区": box.area, "类别": box.category,
            "首批": "是" if box.first_batch else "否",
            "硬时限箱": "是" if hard else "否",
            "首批截止秒": number(box.first_deadline_s),
            "期望送达秒": number(box.expected_s),
            "实际硬截止秒": number(hard_due) if hard else "",
            "优先级权重": number(box.priority),
            "运输架次": owners[bid] + 1,
            "实际交付秒": number(delivered),
            "硬时限余量秒": number(hard_due - delivered) if hard else "",
            "软迟到秒": "" if hard else number(max(0.0, delivered - box.expected_s)),
            "质量kg": number(box.mass_kg), "体积m3": number(box.volume_m3, 9),
        })
    write_csv(prefix.with_name(prefix.name + "_逐箱交付.csv"),
              list(box_rows[0]), box_rows)

    relay_rows = []
    for row in result["relay_sorties"]:
        site = row["site"]
        ground = float(case.dem.elevation_single(site["lon"], site["lat"]))
        if (not math.isclose(site["alt_m"], ground + site["agl_m"], abs_tol=1e-5)
                or not (0 < site["agl_m"] <= rm.max_agl_m)):
            raise RuntimeError("Relay hover site is outside the DEM/height model")
        relay_rows.append({
            "中继架次": row["relay_sortie_id"], "中继机": row["drone"],
            "能源模块": row["module"], "悬停点": row["site"]["name"],
            "经度": number(row["site"]["lon"], 9),
            "纬度": number(row["site"]["lat"], 9),
            "离地高度m": number(row["site"]["agl_m"]),
            "悬停海拔m": number(row["site"]["alt_m"]),
            "机身占用开始秒": number(row["occupy_start_s"]),
            "服务开始秒": number(row["service_start_s"]),
            "服务结束秒": number(row["service_end_s"]),
            "服务时长秒": number(row["service_end_s"] - row["service_start_s"]),
            "返航O01秒": number(row["return_s"]),
            "机身可再使用秒": number(row["release_s"]),
            "模块充满秒": number(row["component_ready_s"]),
            "能耗kWh": number(row["energy_kwh"], 9),
            "返航SOC百分比": number(row["soc_end_pct"]),
        })
        for kind, name, finish in (
                ("中继机", row["drone"], row["release_s"]),
                ("中继模块", row["module"], row["component_ready_s"])):
            resource_rows.append({"资源类别": kind, "资源编号": name,
                                  "架次": f"R{row['relay_sortie_id']}",
                                  "占用开始秒": number(row["occupy_start_s"]),
                                  "可再次使用秒": number(finish)})
    write_csv(prefix.with_name(prefix.name + "_中继架次.csv"),
              list(relay_rows[0]), relay_rows)
    write_csv(prefix.with_name(prefix.name + "_资源占用.csv"),
              list(resource_rows[0]), resource_rows)

    traj = make_trajectory(case, schedule, dt=1.0)
    direct = links.available(traj["points"], links.gateway, "direct")
    failed = np.flatnonzero(~direct)
    covered = np.zeros(len(failed), dtype=bool)
    fail_times = traj["times"][failed]
    fail_points = traj["points"][failed]
    for row in result["relay_sorties"]:
        active = np.flatnonzero(
            (fail_times >= row["service_start_s"] - 1e-8) &
            (fail_times <= row["service_end_s"] + 1e-8) & ~covered)
        if len(active):
            ep = (row["site"]["lon"], row["site"]["lat"], row["site"]["alt_m"])
            covered[active] |= links.available(fail_points[active], ep, "access")
    if int((~covered).sum()) != 0 or len(failed) != communication["n_direct_failure_points"]:
        raise RuntimeError("Per-sortie communication tally differs from independent audit")
    communication_rows = []
    for i, row in enumerate(schedule["sorties"]):
        points = int(np.count_nonzero(traj["owners"] == i))
        ids = np.flatnonzero(traj["owners"][failed] == i)
        communication_rows.append({
            "运输架次": i + 1, "运输机": row["uav"],
            "轨迹采样点数": points, "直连失效点数": len(ids),
            "中继覆盖失效点数": int(np.count_nonzero(covered[ids])),
            "未覆盖点数": int(np.count_nonzero(~covered[ids])),
            "首个直连失效秒": number(float(fail_times[ids].min())) if len(ids) else "",
            "最后直连失效秒": number(float(fail_times[ids].max())) if len(ids) else "",
        })
    write_csv(prefix.with_name(prefix.name + "_通信逐架次.csv"),
              list(communication_rows[0]), communication_rows)

    # The submission template asks for phase-level intervals and the relay
    # sortie furnishing each link. These endpoints are 1 s sampled reporting
    # values; the separate certificate establishes continuous coverage.
    provider = np.full(len(traj["times"]), 0, dtype=int)
    provider[failed] = -1
    for relay_row in result["relay_sorties"]:
        pending = np.flatnonzero(provider == -1)
        if not len(pending):
            break
        active = pending[(traj["times"][pending] >= relay_row["service_start_s"] - 1e-8)
                         & (traj["times"][pending] <= relay_row["service_end_s"] + 1e-8)]
        if len(active):
            site = relay_row["site"]
            ep = (site["lon"], site["lat"], site["alt_m"])
            available = links.available(traj["points"][active], ep, "access")
            provider[active[available]] = int(relay_row["relay_sortie_id"])
    if np.any(provider < 0):
        raise RuntimeError("Cannot assign a relay to every direct-link failure")
    phase_rows = []
    for i in range(len(schedule["sorties"])):
        indices = np.flatnonzero(traj["owners"] == i)
        run_start = 0
        while run_start < len(indices):
            first = indices[run_start]
            run_end = run_start
            while (run_end + 1 < len(indices)
                   and traj["phases"][indices[run_end + 1]] == traj["phases"][first]
                   and provider[indices[run_end + 1]] == provider[first]):
                run_end += 1
            last = indices[run_end]
            relay_id = int(provider[first])
            phase_rows.append({
                "运输架次": i + 1,
                "通信阶段": traj["phases"][first],
                "采样段开始秒": number(traj["times"][first]),
                "采样段结束秒": number(traj["times"][last]),
                "保障方式": "网关直连" if relay_id == 0 else "空中中继",
                "中继架次": "" if relay_id == 0 else relay_id,
                "采样点数": run_end - run_start + 1,
            })
            run_start = run_end + 1
    write_csv(prefix.with_name(prefix.name + "_通信阶段明细_1秒采样.csv"),
              list(phase_rows[0]), phase_rows)

    area_rows = []
    for area in case.areas:
        selected = [r for r in box_rows if r["服务区"] == area]
        area_rows.append({
            "服务区": area, "交付箱数": len(selected),
            "硬时限箱数": sum(r["硬时限箱"] == "是" for r in selected),
            "软时限箱数": sum(r["硬时限箱"] == "否" for r in selected),
            "首箱交付秒": min(r["实际交付秒"] for r in selected),
            "末箱交付秒": max(r["实际交付秒"] for r in selected),
            "硬时限违约箱数": sum(r["硬时限余量秒"] != "" and
                              r["硬时限余量秒"] < -1e-7 for r in selected),
            "软迟到箱数": sum(r["软迟到秒"] != "" and
                          r["软迟到秒"] > 1e-7 for r in selected),
        })
    write_csv(prefix.with_name(prefix.name + "_服务区汇总.csv"),
              list(area_rows[0]), area_rows)

    base_dir = data_root / "数据" / "无人机应急物资运输基础数据"
    extra_paths = [base_dir / "通信链路参数.xlsx", base_dir / "中继无人机数据.xlsx"]
    full_hashes = dict(case.hashes)
    full_hashes.update({p.name: solve.digest(p) for p in extra_paths})
    checks = {
        "box_rows_80_unique": len(box_rows) == 80 and len(owners) == 80,
        "transport_rows_match_boxes": len(transport_rows) == len(schedule["sorties"])
                                    and sum(x["箱数"] for x in transport_rows) == 80,
        "relay_rows_match_solution": len(relay_rows) == len(result["relay_sorties"]),
        "resource_rows_complete": len(resource_rows) ==
                                  2 * (len(transport_rows) + len(relay_rows)),
        "communication_rows_match_transport": len(communication_rows) == len(transport_rows),
        "communication_phase_points_complete":
            sum(x["采样点数"] for x in phase_rows) == len(traj["points"]),
        "all_relay_backhauls_certified": all(cert["backhaul_certified"].values()),
        "source_data_six_hashes": len(full_hashes) == 6,
    }
    if not all(checks.values()):
        raise RuntimeError(f"Detailed export completeness check failed: {checks}")
    raw_summary = {
        "source_solution": result_path.name,
        "source_solution_sha256": solve.digest(result_path),
        "q2_file": q2_file.name, "q2_sha256": solve.digest(q2_file),
        "raw_input_hashes_all_six": full_hashes,
        "L": ts["L_soft_weighted_tardiness"],
        "M_joint_s": max(ts["transport_makespan_s"],
                         *(x["return_s"] for x in relay_replay)),
        "E_transport_kwh": ts["transport_energy_kwh"],
        "E_relay_kwh": sum(x["energy_kwh"] for x in relay_replay),
        "E_total_kwh": ts["transport_energy_kwh"] +
                       sum(x["energy_kwh"] for x in relay_replay),
        "K_T": len(schedule["sorties"]), "K_R": len(result["relay_sorties"]),
        "transport_uavs_used": sorted(set(x["uav"] for x in schedule["sorties"])),
        "transport_batteries_used": sorted(set(x["battery"] for x in schedule["sorties"])),
        "relay_uavs_used": sorted(set(x["drone"] for x in result["relay_sorties"])),
        "relay_modules_used": sorted(set(x["module"] for x in result["relay_sorties"])),
        "n_boxes": len(box_rows), "n_hard_boxes": sum(x["硬时限箱"] == "是" for x in box_rows),
        "n_soft_boxes": sum(x["硬时限箱"] == "否" for x in box_rows),
        "n_service_areas": len(area_rows),
        "min_hard_slack_s": ts["min_hard_slack_s"],
        "min_transport_soc_pct": ts["min_transport_soc_pct"],
        "min_relay_soc_pct": min(x["soc_end_pct"] for x in result["relay_sorties"]),
        "n_trajectory_samples_1s": len(traj["points"]),
        "n_direct_failure_samples_1s": len(failed),
        "n_uncovered_failure_samples_1s": int((~covered).sum()),
        "n_communication_phase_runs_1s": len(phase_rows),
        "continuous_cert_pass": cert["pass"],
        "continuous_unresolved_count": cert["unresolved_count"],
        "solver_status": result["solver"]["status"],
        "solver_objective": result["solver"]["objective"],
        "solver_best_bound": result["solver"]["best_bound"],
        "solver_scope": result["solver"]["scope"],
        "data_completeness_checks": checks,
    }
    output = prefix.with_name(prefix.name + "_核验摘要.json")
    output.write_text(json.dumps(raw_summary, ensure_ascii=False, indent=2),
                      encoding="utf-8")
    print(json.dumps({"output_prefix": str(prefix), "n_boxes": len(box_rows),
                      "n_transport_sorties": len(transport_rows),
                      "n_relay_sorties": len(relay_rows),
                      "n_communication_rows": len(communication_rows),
                      "M": raw_summary["M_joint_s"],
                      "E": raw_summary["E_total_kwh"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
