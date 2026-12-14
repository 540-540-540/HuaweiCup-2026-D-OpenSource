"""问题一及后续问题可复用的原始数据、航段几何和运输物理计算。

原始表和 GeoTIFF 是唯一输入。所有距离、能量和时间均使用未舍入值计算。
航线在 DEM 的经纬度网格内按端点线性插值；主口径遍历线段相交的全部像元。
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from openpyxl import load_workbook
from PIL import Image


G0 = 9.80665
J_PER_KWH = 3_600_000.0
WGS84_A = 6_378_137.0
WGS84_F = 1.0 / 298.257223563
SPHERE_R = 6_371_008.8


@dataclass(frozen=True)
class Node:
    id: str
    lon: float
    lat: float
    ground_m: float
    work_m: float


@dataclass(frozen=True)
class Drone:
    id: str
    empty_kg: float
    max_payload_kg: float
    volume_m3: float
    cruise_mps: float
    range_empty_m: float
    range_full_m: float
    energy_kwh: float
    reserve: float
    prep_s: float
    load_per_box_s: float
    handover_base_s: float
    handover_per_box_s: float
    climb_mps: float
    descent_mps: float
    climb_eff: float


@dataclass(frozen=True)
class Box:
    id: str
    area: str
    category: str
    mass_kg: float
    volume_m3: float
    first_batch: bool
    first_deadline_s: float | None
    expected_s: float
    priority: float


@dataclass(frozen=True)
class RouteGeometry:
    area: str
    distance_m: float
    terrain_max_m: float
    cruise_alt_m: float
    outbound_climb_m: float
    outbound_descent_m: float
    return_climb_m: float
    return_descent_m: float
    crossed_cells: int


class Raster:
    """以 GeoTIFF 像元中心坐标为依据的 DEM 访问器。"""

    def __init__(self, path: Path):
        self.path = path
        self.image = Image.open(path)
        if self.image.mode != "F":
            raise ValueError(f"DEM 应为浮点高程栅格，实际模式 {self.image.mode}")
        self.width, self.height = self.image.size
        pixel_scale = self.image.tag_v2.get(33550)
        tie = self.image.tag_v2.get(33922)
        geo_keys = self.image.tag_v2.get(34735)
        if not pixel_scale or not tie or not geo_keys:
            raise ValueError("GeoTIFF 缺少像元比例、tiepoint 或地理参考标记")
        keys = {geo_keys[k]: geo_keys[k + 3] for k in range(4, len(geo_keys), 4)}
        if keys.get(2048) != 4326 or keys.get(1025) != 2:
            raise ValueError("需要 EPSG:4326、PixelIsPoint 的原始 DEM")
        self.lon0 = float(tie[3])
        self.lat0 = float(tie[4])
        self.dx = float(pixel_scale[0])
        self.dy = -float(pixel_scale[1])
        self.nodata = float(self.image.tag_v2.get(42113, -32767))
        self.pixels = self.image.load()

    def _pixel_xy(self, lon: float, lat: float) -> tuple[float, float]:
        return (lon - self.lon0) / self.dx, (lat - self.lat0) / self.dy

    @staticmethod
    def _crossings(v0: float, v1: float) -> list[float]:
        if abs(v1 - v0) < 1e-15:
            return []
        low = math.floor(min(v0, v1) - 0.5)
        high = math.ceil(max(v0, v1) - 0.5)
        return [t for k in range(low, high + 1)
                if 0.0 < (t := (k + 0.5 - v0) / (v1 - v0)) < 1.0]

    def _check_cell(self, row: int, col: int) -> tuple[int, int]:
        if not (0 <= row < self.height and 0 <= col < self.width):
            raise ValueError(f"航线越出 DEM 覆盖范围：row={row}, col={col}")
        if not math.isfinite(float(self.pixels[col, row])) or float(self.pixels[col, row]) == self.nodata:
            raise ValueError(f"航线经过 DEM 无效像元：row={row}, col={col}")
        return row, col

    def elevation_single(self, lon: float, lat: float) -> float:
        """Return the nearest DEM pixel elevation at a candidate hover point."""
        x, y = self._pixel_xy(lon, lat)
        col, row = round(x), round(y)
        self._check_cell(row, col)
        return float(self.pixels[col, row])

    def crossed_cells(self, a: Node, b: Node) -> set[tuple[int, int]]:
        """逐网格边界分段，取每段内部像元，边界相切时保守纳入相邻像元。"""
        x0, y0 = self._pixel_xy(a.lon, a.lat)
        x1, y1 = self._pixel_xy(b.lon, b.lat)
        cuts = sorted(set([0.0, 1.0] + self._crossings(x0, x1) + self._crossings(y0, y1)))
        cells: set[tuple[int, int]] = set()
        for left, right in zip(cuts[:-1], cuts[1:]):
            t = (left + right) / 2.0
            x, y = x0 + t * (x1 - x0), y0 + t * (y1 - y0)
            cells.add(self._check_cell(math.floor(y + 0.5), math.floor(x + 0.5)))
        # 若航线恰经过像元角/边，所有接触像元也计入，以免低估净空。
        for t in cuts:
            x, y = x0 + t * (x1 - x0), y0 + t * (y1 - y0)
            xc = [math.floor(x + 0.5)]
            yc = [math.floor(y + 0.5)]
            if abs(x - (math.floor(x) + 0.5)) < 1e-10:
                xc = [math.floor(x), math.floor(x) + 1]
            if abs(y - (math.floor(y) + 0.5)) < 1e-10:
                yc = [math.floor(y), math.floor(y) + 1]
            for col in xc:
                for row in yc:
                    if 0 <= row < self.height and 0 <= col < self.width:
                        cells.add(self._check_cell(row, col))
        return cells

    def terrain_max(self, a: Node, b: Node, method: Literal["cells", "sample15"] = "cells") -> tuple[float, int]:
        if method == "cells":
            cells = self.crossed_cells(a, b)
        elif method == "sample15":
            d = haversine_m(a.lon, a.lat, b.lon, b.lat)
            n = max(2, math.ceil(d / 15.0) + 1)
            cells = set()
            for k in range(n):
                t = k / (n - 1)
                x, y = self._pixel_xy(a.lon + t * (b.lon - a.lon), a.lat + t * (b.lat - a.lat))
                cells.add(self._check_cell(round(y), round(x)))
        else:
            raise ValueError(f"未知 DEM 航线处理方式：{method}")
        return max(float(self.pixels[c, r]) for r, c in cells), len(cells)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    x = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * SPHERE_R * math.asin(math.sqrt(min(1.0, max(0.0, x))))


def vincenty_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """WGS84 椭球逆解；此题所有节点相距不足 10 km。"""
    if lon1 == lon2 and lat1 == lat2:
        return 0.0
    b = WGS84_A * (1.0 - WGS84_F)
    u1 = math.atan((1.0 - WGS84_F) * math.tan(math.radians(lat1)))
    u2 = math.atan((1.0 - WGS84_F) * math.tan(math.radians(lat2)))
    l = math.radians(lon2 - lon1)
    lam = l
    for _ in range(100):
        sin_lam, cos_lam = math.sin(lam), math.cos(lam)
        sin_sigma = math.hypot(math.cos(u2) * sin_lam,
                               math.cos(u1) * math.sin(u2) - math.sin(u1) * math.cos(u2) * cos_lam)
        cos_sigma = math.sin(u1) * math.sin(u2) + math.cos(u1) * math.cos(u2) * cos_lam
        sigma = math.atan2(sin_sigma, cos_sigma)
        sin_alpha = math.cos(u1) * math.cos(u2) * sin_lam / sin_sigma
        cos2_alpha = 1.0 - sin_alpha * sin_alpha
        cos2_sigma_m = cos_sigma - 2.0 * math.sin(u1) * math.sin(u2) / cos2_alpha if cos2_alpha else 0.0
        c = WGS84_F / 16.0 * cos2_alpha * (4.0 + WGS84_F * (4.0 - 3.0 * cos2_alpha))
        nxt = l + (1.0 - c) * WGS84_F * sin_alpha * (
            sigma + c * sin_sigma * (cos2_sigma_m + c * cos_sigma * (-1.0 + 2.0 * cos2_sigma_m**2)))
        if abs(nxt - lam) < 1e-13:
            lam = nxt
            break
        lam = nxt
    else:
        raise ArithmeticError("Vincenty 逆解未收敛")
    u2sq = cos2_alpha * (WGS84_A**2 - b**2) / b**2
    a_cap = 1.0 + u2sq / 16384.0 * (4096.0 + u2sq * (-768.0 + u2sq * (320.0 - 175.0 * u2sq)))
    b_cap = u2sq / 1024.0 * (256.0 + u2sq * (-128.0 + u2sq * (74.0 - 47.0 * u2sq)))
    delta_sigma = b_cap * sin_sigma * (cos2_sigma_m + b_cap / 4.0 * (
        cos_sigma * (-1.0 + 2.0 * cos2_sigma_m**2)
        - b_cap / 6.0 * cos2_sigma_m * (-3.0 + 4.0 * sin_sigma**2)
        * (-3.0 + 4.0 * cos2_sigma_m**2)))
    return b * a_cap * (sigma - delta_sigma)


class Case:
    def __init__(self, data_root: Path):
        self.data_root = data_root
        self.base_dir = data_root / "数据" / "无人机应急物资运输基础数据"
        self.dem_path = (data_root / "数据" / "镇龙乡地理空间数据" /
                         "镇龙乡及周边地理数据" / "数字高程模型数据（DEM）" / "镇龙乡及周边30米DEM.tif")
        self.node_path = self.base_dir / "调度中心与服务区.xlsx"
        self.drone_path = self.base_dir / "运输无人机数据.xlsx"
        self.cargo_path = self.base_dir / "物资需求与配送时限.xlsx"
        self.paths = [self.node_path, self.drone_path, self.cargo_path, self.dem_path]
        for path in self.paths:
            if not path.is_file():
                raise FileNotFoundError(path)
        self.hashes = {p.name: sha256(p) for p in self.paths}
        self.nodes = self._load_nodes()
        self.drones = self._load_drones()
        self.boxes = self._load_boxes()
        self.boxes_by_area: dict[str, list[Box]] = defaultdict(list)
        for box in self.boxes.values():
            self.boxes_by_area[box.area].append(box)
        self.areas = sorted(a for a in self.nodes if a != "O01")
        if len(self.areas) != 15 or len(self.boxes) != 80 or len(self.drones) != 3:
            raise ValueError("原始附件的服务区、货箱或机型数量异常")
        self.dem = Raster(self.dem_path)
        self._geometries: dict[tuple[str, str, str], RouteGeometry] = {}

    def _load_nodes(self) -> dict[str, Node]:
        sheet = load_workbook(self.node_path, read_only=True, data_only=True).active
        nodes = {}
        for row in sheet.values:
            name = row[0]
            if name == "O01" or (isinstance(name, str) and name.startswith("S0") and name[1:].isdigit()):
                if name in nodes:
                    raise ValueError(f"重复节点：{name}")
                z = float(row[4])
                nodes[name] = Node(name, float(row[2]), float(row[3]), z,
                                   z if name == "O01" else z + 30.0)
        return nodes

    def _load_drones(self) -> dict[str, Drone]:
        sheet = load_workbook(self.drone_path, read_only=True, data_only=True).active
        drones = {}
        for row in sheet.values:
            if row[0] not in {"A", "B", "C"} or row[3] is None:
                continue
            g = Drone(str(row[0]), float(row[2]), float(row[3]), float(row[4]),
                      float(row[5]), float(row[6]), float(row[7]), float(row[8]),
                      float(row[9]) / 100.0, float(row[10]), float(row[11]),
                      float(row[12]), float(row[13]), float(row[14]), float(row[15]),
                      float(row[16]))
            if not (0 < g.range_full_m < g.range_empty_m and 0 < g.climb_eff <= 1):
                raise ValueError(f"异常机型参数：{g.id}")
            drones[g.id] = g
        return drones

    def _load_boxes(self) -> dict[str, Box]:
        book = load_workbook(self.cargo_path, read_only=True, data_only=True)
        if "逐箱货箱清单" not in book or "数据" not in book:
            raise ValueError("物资文件缺少逐箱清单或按区汇总表")
        boxes = {}
        for row in list(book["逐箱货箱清单"].values)[1:]:
            if not row[0]:
                continue
            box = Box(str(row[0]), str(row[1]), str(row[2]), float(row[3]), float(row[4]),
                      row[5] == "是", None if row[6] is None else float(row[6]),
                      float(row[7]), float(row[8]))
            if box.id in boxes or box.mass_kg <= 0 or box.volume_m3 <= 0:
                raise ValueError(f"货箱编号重复或质量体积异常：{box.id}")
            boxes[box.id] = box
        actual = defaultdict(list)
        for b in boxes.values():
            actual[(b.area, b.category)].append(b)
        expected_keys = set()
        for row in list(book["数据"].values)[1:]:
            if not row[0]:
                continue
            key = (str(row[0]), str(row[1]))
            expected_keys.add(key)
            group = actual.get(key, [])
            if len(group) != int(row[2]) or sum(b.first_batch for b in group) != int(row[3]):
                raise ValueError(f"汇总与逐箱箱数/首批数不符：{key}")
            for b in group:
                if (abs(b.mass_kg - float(row[4])) > 1e-10
                    or abs(b.volume_m3 - float(row[5])) > 1e-10
                    or abs(b.priority - float(row[6])) > 1e-10
                    or (b.first_batch and b.first_deadline_s != float(row[7]))
                    or b.expected_s != float(row[8])):
                    raise ValueError(f"逐箱参数与汇总不符：{b.id}")
        if set(actual) != expected_keys or any(b.area not in self.nodes for b in boxes.values()):
            raise ValueError("逐箱服务区/类别与汇总表或节点表不一致")
        return boxes

    def geometry(self, area: str, *, raster_mode: str = "cells", distance_mode: str = "vincenty") -> RouteGeometry:
        key = area, raster_mode, distance_mode
        if key in self._geometries:
            return self._geometries[key]
        depot, dest = self.nodes["O01"], self.nodes[area]
        terrain_max, n_cells = self.dem.terrain_max(depot, dest, raster_mode)
        h = terrain_max + 50.0
        if h < max(depot.work_m, dest.work_m) - 1e-9:
            raise ValueError(f"{area} 巡航海拔低于端点作业高度；需核对节点海拔与 DEM")
        if distance_mode == "vincenty":
            d = vincenty_m(depot.lon, depot.lat, dest.lon, dest.lat)
        elif distance_mode == "haversine":
            d = haversine_m(depot.lon, depot.lat, dest.lon, dest.lat)
        else:
            raise ValueError(distance_mode)
        geo = RouteGeometry(area, d, terrain_max, h, h - depot.work_m,
                            h - dest.work_m, h - dest.work_m, h - depot.work_m, n_cells)
        self._geometries[key] = geo
        return geo


def equivalent_range_m(g: Drone, payload_kg: float) -> float:
    if not 0.0 <= payload_kg <= g.max_payload_kg + 1e-9:
        raise ValueError(f"{g.id} 载荷越界：{payload_kg}")
    q = min(payload_kg, g.max_payload_kg)
    return g.range_empty_m - (g.range_empty_m - g.range_full_m) * (q / g.max_payload_kg) ** 1.5


def sortie_metrics(g: Drone, geo: RouteGeometry, payload_kg: float, n_boxes: int,
                   *, reserve: float | None = None, basis: Literal["full", "reserve_calibrated"] = "full",
                   handover: Literal["base_plus_n", "base_plus_n_minus_1"] = "base_plus_n") -> dict:
    if n_boxes < 1:
        raise ValueError("架次不允许零货箱")
    rho = g.reserve if reserve is None else reserve
    if not 0 <= rho < 1:
        raise ValueError("返航余量必须位于 [0,1) 内")
    basis_kwh = g.energy_kwh if basis == "full" else g.energy_kwh * (1.0 - g.reserve)
    e_out = (basis_kwh * geo.distance_m / equivalent_range_m(g, payload_kg)
             + (g.empty_kg + payload_kg) * G0 * geo.outbound_climb_m / (g.climb_eff * J_PER_KWH))
    e_back = (basis_kwh * geo.distance_m / equivalent_range_m(g, 0.0)
              + g.empty_kg * G0 * geo.return_climb_m / (g.climb_eff * J_PER_KWH))
    fly_s = (2.0 * geo.distance_m / g.cruise_mps
             + (geo.outbound_climb_m + geo.return_climb_m) / g.climb_mps
             + (geo.outbound_descent_m + geo.return_descent_m) / g.descent_mps)
    n_extra = n_boxes if handover == "base_plus_n" else n_boxes - 1
    work_s = g.prep_s + g.load_per_box_s * n_boxes + fly_s + g.handover_base_s + g.handover_per_box_s * n_extra
    total_e = e_out + e_back
    return {"energy_kwh": total_e, "flight_s": fly_s, "work_s": work_s,
            "soc": 1.0 - total_e / g.energy_kwh,
            "budget_kwh": (1.0 - rho) * g.energy_kwh,
            "energy_margin_kwh": (1.0 - rho) * g.energy_kwh - total_e}
