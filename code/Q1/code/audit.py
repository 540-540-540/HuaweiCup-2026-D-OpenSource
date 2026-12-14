"""独立复核：重新读取原始 Excel/TIFF，以矩形相交法重算航线和架次。

本文件不导入 common.py 或 q1_solver.py，避免求解器与审计器共用同一地形
遍历、能耗或时间实现，从而把同一错误同时带入两端。
"""

from __future__ import annotations

import math
from collections import Counter
from pathlib import Path

from openpyxl import load_workbook
from PIL import Image


def _line_touches_rect(x0, y0, x1, y1, left, right, top, bottom) -> bool:
    """Liang–Barsky 参数裁剪，边界相切也视为经过该像元。"""
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - left), (dx, right - x0),
                 (-dy, y0 - top), (dy, bottom - y0)):
        if abs(p) < 1e-14:
            if q < -1e-12:
                return False
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1 + 1e-12:
            return False
    return True


def _distance_wgs84(a: tuple[float, float], b: tuple[float, float]) -> float:
    """独立 WGS84 椭球逆解。"""
    lon1, lat1 = a
    lon2, lat2 = b
    if a == b:
        return 0.0
    major, f = 6378137.0, 1.0 / 298.257223563
    minor = major * (1.0 - f)
    u1 = math.atan((1.0 - f) * math.tan(math.radians(lat1)))
    u2 = math.atan((1.0 - f) * math.tan(math.radians(lat2)))
    delta_lon = math.radians(lon2 - lon1)
    lam = delta_lon
    for _ in range(100):
        s = math.hypot(math.cos(u2) * math.sin(lam),
                       math.cos(u1) * math.sin(u2) - math.sin(u1) * math.cos(u2) * math.cos(lam))
        c = math.sin(u1) * math.sin(u2) + math.cos(u1) * math.cos(u2) * math.cos(lam)
        sigma = math.atan2(s, c)
        sin_alpha = math.cos(u1) * math.cos(u2) * math.sin(lam) / s
        cos2_alpha = 1.0 - sin_alpha * sin_alpha
        cos2sm = c - 2.0 * math.sin(u1) * math.sin(u2) / cos2_alpha if cos2_alpha else 0.0
        factor = f / 16.0 * cos2_alpha * (4.0 + f * (4.0 - 3.0 * cos2_alpha))
        next_lam = delta_lon + (1.0 - factor) * f * sin_alpha * (
            sigma + factor * s * (cos2sm + factor * c * (-1.0 + 2.0 * cos2sm**2)))
        if abs(next_lam - lam) < 1e-13:
            lam = next_lam
            break
        lam = next_lam
    else:
        raise ArithmeticError("距离逆解未收敛")
    z = cos2_alpha * (major * major - minor * minor) / (minor * minor)
    aa = 1.0 + z / 16384.0 * (4096.0 + z * (-768.0 + z * (320.0 - 175.0 * z)))
    bb = z / 1024.0 * (256.0 + z * (-128.0 + z * (74.0 - 47.0 * z)))
    corr = bb * s * (cos2sm + bb / 4.0 * (c * (-1.0 + 2.0 * cos2sm**2)
            - bb / 6.0 * cos2sm * (-3.0 + 4.0 * s * s) * (-3.0 + 4.0 * cos2sm**2)))
    return minor * aa * (sigma - corr)


def audit(data_root: Path, sorties: list[dict], qmat: dict[str, dict] | None = None,
          *, reserve: float = 0.20, basis: str = "full", handover: str = "base_plus_n") -> dict:
    basic = data_root / "数据" / "无人机应急物资运输基础数据"
    node_sheet = load_workbook(basic / "调度中心与服务区.xlsx", read_only=True, data_only=True).active
    nodes = {}
    for row in node_sheet.values:
        id_ = row[0]
        if id_ == "O01" or (isinstance(id_, str) and id_.startswith("S0") and id_[1:].isdigit()):
            nodes[id_] = (float(row[2]), float(row[3]), float(row[4]) + (0 if id_ == "O01" else 30))
    type_sheet = load_workbook(basic / "运输无人机数据.xlsx", read_only=True, data_only=True).active
    types = {r[0]: r for r in type_sheet.values if r[0] in {"A", "B", "C"} and r[3] is not None}
    cargo = load_workbook(basic / "物资需求与配送时限.xlsx", read_only=True, data_only=True)
    boxes = {r[0]: r for r in list(cargo["逐箱货箱清单"].values)[1:] if r[0]}
    path = (data_root / "数据" / "镇龙乡地理空间数据" / "镇龙乡及周边地理数据" /
            "数字高程模型数据（DEM）" / "镇龙乡及周边30米DEM.tif")
    image = Image.open(path)
    pixels = image.load()
    tie = image.tag_v2[33922]
    scale = image.tag_v2[33550]
    origin_x, origin_y, step_x, step_y = float(tie[3]), float(tie[4]), float(scale[0]), -float(scale[1])
    rows, cols = image.height, image.width
    errors = []
    seen = Counter(b for s in sorties for b in s["boxes"])
    if set(seen) != set(boxes) or any(count != 1 for count in seen.values()):
        errors.append("货箱未恰好一次全部交付")
    route_cache = {}

    def geometry(area: str):
        if area in route_cache:
            return route_cache[area]
        a, b = nodes["O01"], nodes[area]
        x0, x1 = (a[0] - origin_x) / step_x, (b[0] - origin_x) / step_x
        y0, y1 = (a[1] - origin_y) / step_y, (b[1] - origin_y) / step_y
        c0, c1 = max(0, math.floor(min(x0, x1) - 0.5)), min(cols - 1, math.ceil(max(x0, x1) + 0.5))
        r0, r1 = max(0, math.floor(min(y0, y1) - 0.5)), min(rows - 1, math.ceil(max(y0, y1) + 0.5))
        maximum = -math.inf
        count = 0
        for row in range(r0, r1 + 1):
            for col in range(c0, c1 + 1):
                if _line_touches_rect(x0, y0, x1, y1,
                                      col - 0.5, col + 0.5, row - 0.5, row + 0.5):
                    height = float(pixels[col, row])
                    if not math.isfinite(height) or height == -32767.0:
                        raise ValueError(f"航线 {area} 经过无效 DEM 像元")
                    maximum = max(maximum, height)
                    count += 1
        if count == 0:
            raise ValueError(f"航线 {area} 未穿过 DEM")
        distance = _distance_wgs84(a[:2], b[:2])
        result = (distance, maximum + 50.0, count)
        route_cache[area] = result
        return result

    def recompute(type_id: str, area: str, mass: float, number: int):
        g = types[type_id]
        distance, cruise, _ = geometry(area)
        out_up = cruise - nodes["O01"][2]
        back_up = cruise - nodes[area][2]
        if min(out_up, back_up) < -1e-9:
            raise ValueError("巡航高度低于端点作业高度")
        rated = float(g[3])
        effective_range = float(g[6]) - (float(g[6]) - float(g[7])) * (mass / rated) ** 1.5
        horizontal_basis = float(g[8]) if basis == "full" else float(g[8]) * (1.0 - float(g[9]) / 100.0)
        energy = (horizontal_basis * distance / effective_range
                  + horizontal_basis * distance / float(g[6])
                  + ((float(g[2]) + mass) * out_up + float(g[2]) * back_up)
                  * 9.80665 / (float(g[16]) * 3_600_000.0))
        flight = (2.0 * distance / float(g[5])
                  + (out_up + back_up) / float(g[14])
                  + (out_up + back_up) / float(g[15]))
        extras = number if handover == "base_plus_n" else number - 1
        work = float(g[10]) + number * float(g[11]) + flight + float(g[12]) + extras * float(g[13])
        return energy, flight, work, 1.0 - energy / float(g[8])

    energy_sum = work_sum = 0.0
    min_margin = math.inf
    max_energy_residual = max_work_residual = 0.0
    by_type = Counter()
    for j, sortie in enumerate(sorties, 1):
        area, type_id = sortie["area"], sortie["type"]
        if area not in nodes or area == "O01" or type_id not in types:
            errors.append(f"架次{j}的服务区或机型编号无效")
            continue
        original_boxes = [boxes[b] for b in sortie["boxes"] if b in boxes]
        if len(original_boxes) != len(sortie["boxes"]) or any(b[1] != area for b in original_boxes):
            errors.append(f"架次{j}包含未知箱或跨区货箱")
            continue
        mass = sum(float(b[3]) for b in original_boxes)
        volume = sum(float(b[4]) for b in original_boxes)
        if abs(mass - sortie["mass_kg"]) > 1e-8 or abs(volume - sortie["volume_m3"]) > 1e-10:
            errors.append(f"架次{j}的质量/体积汇总错误")
        g = types[type_id]
        if mass > float(g[3]) + 1e-8 or volume > float(g[4]) + 1e-10:
            errors.append(f"架次{j}超额定质量或装载体积")
        energy, flight, work, soc = recompute(type_id, area, mass, len(original_boxes))
        budget = (1.0 - reserve) * float(g[8])
        margin = budget - energy
        min_margin = min(min_margin, margin)
        if margin < -1e-8 or soc < reserve - 1e-9:
            errors.append(f"架次{j}返航能量/SOC不合格")
        max_energy_residual = max(max_energy_residual, abs(energy - sortie["energy_kwh"]))
        max_work_residual = max(max_work_residual, abs(work - sortie["work_s"]))
        if abs(energy - sortie["energy_kwh"]) > 2e-6 or abs(work - sortie["work_s"]) > 0.002:
            errors.append(f"架次{j}与原始附件独立复算不一致")
        energy_sum += energy
        work_sum += work
        by_type[type_id] += 1

    if qmat is not None:
        for key, record in qmat.items():
            type_id, area = key.split("|")
            qstar = record["safe_payload_kg"]
            if qstar is None:
                if recompute(type_id, area, 0.0, 1)[0] <= (1.0 - reserve) * float(types[type_id][8]):
                    errors.append(f"安全载荷{key}误判空载不可达")
                continue
            budget = (1.0 - reserve) * float(types[type_id][8])
            if recompute(type_id, area, qstar, 1)[0] > budget + 1e-6:
                errors.append(f"安全载荷{key}本身能量超限")
            rated = float(types[type_id][3])
            if qstar < rated - 0.01 and recompute(type_id, area, qstar + 0.01, 1)[0] <= budget:
                errors.append(f"安全载荷{key}未达最大可行值")
    return {"passed": not errors, "errors": errors, "n_sorties": len(sorties),
            "n_boxes": len(seen), "n_unique_boxes": len(set(seen)),
            "type_counts": dict(by_type), "energy_kwh": energy_sum,
            "work_s": work_sum, "min_energy_margin_kwh": min_margin,
            "max_energy_residual_kwh": max_energy_residual,
            "max_work_residual_s": max_work_residual,
            "geometries_recomputed": len(route_cache)}
