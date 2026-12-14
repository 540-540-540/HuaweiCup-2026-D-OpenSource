"""从 D 题原始附件一键生成问题一全部结果与独立核验报告。"""

from __future__ import annotations

import argparse
import csv
import json
import math
from collections import Counter
from pathlib import Path

from audit import audit
from common import Case, sortie_metrics
from q1_solver import solve_case, summarise


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA = ROOT.parent / "D题"
DEFAULT_REFERENCE = None
RHO_GRID = (0.10, 0.15, 0.20, 0.25, 0.30, 0.35)


def write_csv(path: Path, rows: list[dict], fields: list[str]):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def normalise_sorties(sorties: list[dict]) -> list[dict]:
    return [{"架次编号": f"Q1-{j:03d}", "服务区编号": s["area"],
             "机型编号": s["type"], "货箱编号列表": ";".join(s["boxes"]),
             "总质量（kg）": s["mass_kg"], "总体积（m³）": s["volume_m3"],
             "往返时间（s）": s["work_s"], "架次能耗（kWh）": s["energy_kwh"],
             "返航SOC（%）": 100.0 * s["soc"], "纯飞行时间（s）": s["flight_s"]}
            for j, s in enumerate(sorties, 1)]


def lower_bound(case: Case, qmat: dict) -> tuple[int, dict[str, int]]:
    by_area = {}
    for area in case.areas:
        total_mass = sum(b.mass_kg for b in case.boxes_by_area[area])
        total_volume = sum(b.volume_m3 for b in case.boxes_by_area[area])
        largest_safe = max((rec["safe_payload_kg"] or 0.0)
                           for (type_id, a), rec in qmat.items() if a == area)
        largest_volume = max(g.volume_m3 for g in case.drones.values())
        if largest_safe <= 0:
            raise ValueError(f"{area} 所有机型均不可达")
        by_area[area] = max(1, math.ceil(total_mass / largest_safe - 1e-12),
                            math.ceil(total_volume / largest_volume - 1e-12))
    return sum(by_area.values()), by_area


def score_reference(case: Case, path: Path) -> dict | None:
    if not path.is_file():
        return None
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    sorties = []
    for row in rows:
        area, type_id = row["服务区编号"], row["机型编号"]
        box_ids = row["货箱编号列表"].split(";")
        mass = sum(case.boxes[b].mass_kg for b in box_ids)
        vol = sum(case.boxes[b].volume_m3 for b in box_ids)
        metric = sortie_metrics(case.drones[type_id], case.geometry(area), mass, len(box_ids),
                                handover="base_plus_n")
        sorties.append({"area": area, "type": type_id, "boxes": box_ids,
                        "mass_kg": mass, "volume_m3": vol,
                        "flight_s": metric["flight_s"], "work_s": metric["work_s"],
                        "energy_kwh": metric["energy_kwh"], "soc": metric["soc"]})
    checked = audit(case.data_root, sorties,
                    reserve=0.20, basis="full", handover="base_plus_n")
    return {"source": path.name, "summary_under_our_physics": summarise(sorties),
            "audit_under_our_physics": checked}


def run(data_root: Path, reference_root: Path | None = None) -> dict:
    out = ROOT / "output"
    out.mkdir(parents=True, exist_ok=True)
    case = Case(data_root)
    main = solve_case(case, with_frontier=True)
    qmat_json = {f"{g}|{a}": rec for (g, a), rec in main["qmat"].items()}
    main_audit = audit(data_root, main["chosen"], qmat_json)
    baseline_audit = audit(data_root, main["baseline"])
    if not main_audit["passed"] or not baseline_audit["passed"]:
        raise AssertionError(f"主方案或基线方案独立审计失败：{main_audit['errors']}, {baseline_audit['errors']}")
    bound, per_area_bound = lower_bound(case, main["qmat"])
    if main["chosen_summary"]["sorties"] != bound:
        raise AssertionError("最少架次数未达到由原始数据推得的下界")

    geometry_rows = []
    for area in case.areas:
        exact = case.geometry(area)
        sample = case.geometry(area, raster_mode="sample15", distance_mode="haversine")
        geometry_rows.append({"服务区": area, "WGS84距离m": exact.distance_m,
                              "球面距离m": sample.distance_m,
                              "逐像元最高高程m": exact.terrain_max_m,
                              "15m采样最高高程m": sample.terrain_max_m,
                              "漏采高程m": exact.terrain_max_m - sample.terrain_max_m,
                              "巡航海拔m": exact.cruise_alt_m,
                              "去程爬升m": exact.outbound_climb_m,
                              "去程下降m": exact.outbound_descent_m,
                              "回程爬升m": exact.return_climb_m,
                              "回程下降m": exact.return_descent_m,
                              "相交DEM像元数": exact.crossed_cells})
    write_csv(out / "Q1_航段几何.csv", geometry_rows, list(geometry_rows[0]))
    payload_rows = [{"机型": g, "服务区": a, "最大安全载荷kg": rec["safe_payload_kg"],
                     "限制来源": rec["limit"], "边界能量余量kWh": rec["boundary_margin_kwh"]}
                    for (g, a), rec in sorted(main["qmat"].items())]
    write_csv(out / "Q1_最大安全载荷.csv", payload_rows, list(payload_rows[0]))

    template_fields = ["架次编号", "服务区编号", "机型编号", "货箱编号列表", "总质量（kg）",
                       "总体积（m³）", "往返时间（s）", "架次能耗（kWh）", "返航SOC（%）"]
    for name, sorties in (("Q1_初始可行组批.csv", main["baseline"]),
                          ("Q1_单点组批.csv", main["chosen"]),
                          ("Q1_最短时间对照.csv", main["time_first"])):
        write_csv(out / name, normalise_sorties(sorties), template_fields + ["纯飞行时间（s）"])
    # 模板导入所用 CSV 严格保持九列；额外的飞行时间仍保存在其他对照文件中。
    write_csv(out / "Q1_提交模板九列.csv", normalise_sorties(main["chosen"]), template_fields)

    # 论文正文用两张紧凑表；逐箱编号和 SOC 仍保存在完整九列模板中。
    area_summary = []
    for area in case.areas:
        local = [s for s in main["chosen"] if s["area"] == area]
        area_summary.append({
            "服务区": area, "单程距离km": case.geometry(area).distance_m / 1000.0,
            "A安全载荷kg": main["qmat"][("A", area)]["safe_payload_kg"],
            "B安全载荷kg": main["qmat"][("B", area)]["safe_payload_kg"],
            "C安全载荷kg": main["qmat"][("C", area)]["safe_payload_kg"],
            "本区货物总质量kg": sum(b.mass_kg for b in case.boxes_by_area[area]),
            "最优架次数": len(local),
            "最优总能耗kWh": sum(s["energy_kwh"] for s in local),
            "最优累计作业时间s": sum(s["work_s"] for s in local),
        })
    write_csv(out / "Q1_分区汇总.csv", area_summary, list(area_summary[0]))

    categories = {"医疗物资": "MED", "饮用水": "WAT", "应急食品": "FOD", "生活卫生用品": "HYG"}
    count_rows = []
    for seq, s in enumerate(main["chosen"], 1):
        counts = Counter(categories[case.boxes[box_id].category] for box_id in s["boxes"])
        count_rows.append({"架次编号": f"Q1-{seq:03d}", "服务区": s["area"], "机型": s["type"],
                           "箱数MED/WAT/FOD/HYG": "/".join(str(counts.get(k, 0)) for k in ("MED", "WAT", "FOD", "HYG")),
                           "质量kg": s["mass_kg"], "体积m3": s["volume_m3"],
                           "能耗kWh": s["energy_kwh"], "作业时间s": s["work_s"],
                           "返航SOC%": 100.0 * s["soc"]})
    write_csv(out / "Q1_箱型计数组批.csv", count_rows, list(count_rows[0]))

    threshold_rows = [{"架次编号": f"Q1-{j:03d}", "服务区": s["area"], "机型": s["type"],
                       "质量kg": s["mass_kg"], "现有方案失效临界余量%": 100.0 * s["soc"]}
                      for j, s in enumerate(main["chosen"], 1)]
    write_csv(out / "Q1_当前方案余量阈值.csv", threshold_rows, list(threshold_rows[0]))

    frontier_rows = [{"架次数": p.sorties, "总能耗kWh": p.energy_kwh,
                      "累计作业时间s": p.work_s} for p in main["frontier"]]
    write_csv(out / "Q1_帕累托前沿.csv", frontier_rows, list(frontier_rows[0]))

    sensitivity = []
    for rho in RHO_GRID:
        result = main if abs(rho - 0.20) < 1e-12 else solve_case(case, rho=rho)
        q_for_check = {f"{g}|{a}": rec for (g, a), rec in result["qmat"].items()}
        checked = audit(data_root, result["chosen"], q_for_check, reserve=rho)
        if not checked["passed"]:
            raise AssertionError(f"rho={rho} 独立审计失败：{checked['errors']}")
        mix = {g: sum(s["type"] == g for s in result["chosen"]) for g in sorted(case.drones)}
        sensitivity.append({"返航余量": rho, "架次数": result["chosen_summary"]["sorties"],
                            "总能耗kWh": result["chosen_summary"]["energy_kwh"],
                            "累计作业时间s": result["chosen_summary"]["work_s"],
                            "最小返航SOC": result["chosen_summary"]["min_soc"],
                            "A架次": mix["A"], "B架次": mix["B"], "C架次": mix["C"],
                            "能量限制组合数": sum(rec["limit"] == "能量限制" for rec in result["qmat"].values()),
                            "组批方案": result["chosen"]})
    write_csv(out / "Q1_返航余量敏感性.csv", sensitivity,
              [k for k in sensitivity[0] if k != "组批方案"])

    alternative_basis = solve_case(case, basis="reserve_calibrated")
    alternative_basis_audit = audit(data_root, alternative_basis["chosen"],
                                    {f"{g}|{a}": rec for (g, a), rec in alternative_basis["qmat"].items()},
                                    basis="reserve_calibrated")
    if not alternative_basis_audit["passed"]:
        raise AssertionError(f"标准航程替代口径审计失败：{alternative_basis_audit['errors']}")
    alternative_handover = solve_case(case, handover="base_plus_n_minus_1")
    alternative_handover_audit = audit(data_root, alternative_handover["chosen"],
                                       handover="base_plus_n_minus_1")
    if not alternative_handover_audit["passed"]:
        raise AssertionError(f"交接时间替代口径审计失败：{alternative_handover_audit['errors']}")

    # 只为证明与参考代码的求解器口径一致；论文主结果仍采用原始数据与逐像元 DEM。
    replay = solve_case(case, handover="base_plus_n_minus_1", raster_mode="sample15",
                        distance_mode="haversine", with_frontier=True)
    reference = None
    if reference_root is not None:
        result_path = reference_root / "workspace" / "output" / "problem_1_results.json"
        csv_path = reference_root / "workspace" / "output" / "Q1_单点组批.csv"
        if result_path.is_file():
            ref = json.loads(result_path.read_text(encoding="utf-8"))
            reference = {"reference_reported_final": ref["single_type_strategy"][ref["report_sortie_table"]["type"]],
                         "reference_pareto": ref["pareto_front"],
                         "our_replay_frontier": [
                             {"sorties": p.sorties, "energy_kwh": p.energy_kwh, "work_s": p.work_s}
                             for p in replay["frontier"]],
                         "reference_plan_rescored": score_reference(case, csv_path)}

    result = {
        "model": {"data": "原始Excel+GeoTIFF", "distance": "WGS84 Vincenty 椭球逆解",
                  "dem": "所有相交像元最高值+50m", "horizontal_energy_basis": "全部可用电池能量",
                  "climb_efficiency": "势能除以效率", "handover": "基础时间+每箱时间×箱数",
                  "reserve_base": 0.20},
        "source_sha256": case.hashes,
        "data_checks": {"nodes": len(case.nodes), "areas": len(case.areas),
                        "drone_types": len(case.drones), "boxes": len(case.boxes),
                        "cargo_mass_kg": sum(b.mass_kg for b in case.boxes.values()),
                        "cargo_volume_m3": sum(b.volume_m3 for b in case.boxes.values()),
                        "first_batch_boxes": sum(b.first_batch for b in case.boxes.values())},
        "geometry": geometry_rows, "safe_payload": qmat_json,
        "area_summary": area_summary, "count_vector_sorties": count_rows,
        "current_plan_reserve_thresholds": threshold_rows,
        "lower_bound_sorties": bound, "lower_bound_by_area": per_area_bound,
        "baseline": main["baseline_summary"], "chosen": main["chosen_summary"],
        "time_first": main["time_first_summary"], "frontier": frontier_rows,
        "chosen_sorties": main["chosen"], "baseline_sorties": main["baseline"],
        "sensitivity": sensitivity,
        "alternative_range_energy": {"summary": alternative_basis["chosen_summary"],
                                     "C_S008_safe_payload_kg": alternative_basis["qmat"][("C", "S008")]["safe_payload_kg"],
                                     "audit": alternative_basis_audit},
        "alternative_handover": {"summary": alternative_handover["chosen_summary"],
                                  "audit": alternative_handover_audit},
        "reference_comparison": reference,
        "audit": main_audit, "baseline_audit": baseline_audit,
    }
    (out / "Q1_完整结果.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "Q1_独立核验.json").write_text(json.dumps(main_audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"基准可行组批：{main['baseline_summary']}")
    print(f"最终组批：{main['chosen_summary']}；架次下界={bound}")
    print(f"独立核验：{main_audit['passed']}；参考同口径前沿复现："
          f"{[(p.sorties, round(p.energy_kwh, 4)) for p in replay['frontier']]}")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="D题问题一：原始数据驱动的独立精确求解")
    parser.add_argument("--data-root", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--reference-root", type=Path, default=DEFAULT_REFERENCE)
    args = parser.parse_args()
    run(args.data_root, args.reference_root)
