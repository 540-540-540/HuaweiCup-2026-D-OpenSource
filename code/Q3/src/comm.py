"""问题三通信链路模型与中继数据。

只依赖原始附件（通信链路参数.xlsx、中继无人机数据.xlsx）与 common.py 的 DEM。
链路门限由附件收发参数双向计算，并断言与手算一致；地形遮挡逐 DEM 剖面判定。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from openpyxl import load_workbook

from common import Case, haversine_m, vincenty_m

F_MHZ = 2400.0
L_SYS_DB = 3.0
L_OBS_DB = 10.0
P_SENS_DBM = -98.0
MARGIN_DB = 8.0
GATEWAY_AGL_M = 20.0


@dataclass(frozen=True)
class RelayModel:
    """中继机型 R 的物理参数（来自 中继无人机数据.xlsx）。"""
    empty_kg: float          # 含能源组件空载总质量
    module_kg: float         # 中继通信模块质量
    takeoff_kg: float        # 计划起飞总质量
    cruise_mps: float
    cruise_kw: float
    energy_kwh: float        # 能源组件可用能量
    reserve: float           # 返航电量下限
    prep_s: float
    link_s: float            # 建链时间
    turn_s: float            # 架次周转时间
    climb_mps: float
    descent_mps: float
    climb_eff: float
    hover_kw: float          # 悬停功率
    comm_kw: float           # 通信附加功率
    max_agl_m: float         # 最大悬停离地高度
    n_units: int             # 中继机数量
    n_modules: int           # 能源组件数量
    full_charge_s: float


def load_relay(data_root: Path) -> RelayModel:
    path = data_root / "数据" / "无人机应急物资运输基础数据" / "中继无人机数据.xlsx"
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb["数据"]
    rows = list(ws.values)
    # 机型 R 参数行（r[0]=='R' 且 r[1] 为机型名称字符串）；
    # 共享组件库存行（r[0]=='R' 且 r[1] 为数值，含组件总数与等效完全充电时间）。
    p = next(r for r in rows if r[0] == "R" and isinstance(r[1], str))
    inv = next(r for r in rows if r[0] == "R" and isinstance(r[1], (int, float)))
    n_units = sum(1 for r in rows if r[0] in {"R01", "R02"})
    n_modules = int(inv[1])
    full_charge = float(inv[2])
    # 参数行：p[2..14] 依次为 空载质量/通信模块质量/起飞质量/巡航速度/巡航功率/
    # 可用能量/返航下限(%)/准备/建链/周转/爬升/下降/爬升效率；p[15] 为下降效率(未用)；
    # p[16..18] 为 悬停功率/通信附加功率/最大悬停离地高度。
    return RelayModel(
        float(p[2]), float(p[3]), float(p[4]), float(p[5]), float(p[6]),
        float(p[7]), float(p[8]) / 100.0, float(p[9]), float(p[10]), float(p[11]),
        float(p[12]), float(p[13]), float(p[14]), float(p[16]), float(p[17]),
        float(p[18]), n_units, n_modules, full_charge)


@dataclass(frozen=True)
class CommParams:
    """各通信端口的收发参数与双向链路门限（dB）。"""
    f_mhz: float
    l_sys_db: float
    l_obs_db: float
    p_th_dbm: float
    tx: dict[str, tuple[float, float]]     # 端口 -> (Pt dBm, G dBi)
    rx: dict[str, tuple[float, float]]     # 端口 -> (Pt dBm, G dBi)
    gateway_agl_m: float
    limits_db: dict[str, float]            # kind -> 双向门限


def load_comm(data_root: Path) -> CommParams:
    path = data_root / "数据" / "无人机应急物资运输基础数据" / "通信链路参数.xlsx"
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb["数据"]
    p_th = P_SENS_DBM + MARGIN_DB
    # 以「参数类别 + 参数名称」定位每个端口/系统参数。
    port_param = {}
    for row in ws.values:
        if row[0] is None or row[1] is None or row[4] is None:
            continue
        if row[1] == "参数名称" or not isinstance(row[4], (int, float)):
            continue
        key = (str(row[0]), str(row[1]))
        port_param[key] = float(row[4])
    f = port_param[("传播参数", "载波频率（MHz）")]
    tx_gain = {
        "transport": (port_param[("运输无人机", "发射功率（dBm）")], port_param[("运输无人机", "天线增益（dBi）")]),
        "access": (port_param[("中继接入端", "发射功率（dBm）")], port_param[("中继接入端", "天线增益（dBi）")]),
        "backhaul": (port_param[("中继回传端", "发射功率（dBm）")], port_param[("中继回传端", "天线增益（dBi）")]),
        "gateway": (port_param[("固定网关 G01", "发射功率（dBm）")], port_param[("固定网关 G01", "天线增益（dBi）")]),
    }

    def lmax(a: str, b: str) -> float:
        return min(tx_gain[a][0] + tx_gain[a][1] + tx_gain[b][1] - L_SYS_DB - p_th,
                   tx_gain[b][0] + tx_gain[b][1] + tx_gain[a][1] - L_SYS_DB - p_th)

    limits = {
        "direct": lmax("transport", "gateway"),
        "access": lmax("transport", "access"),
        "backhaul": lmax("backhaul", "gateway"),
    }
    # 与手算一致：direct=122, access=116, backhaul=126。
    assert abs(limits["direct"] - 122.0) < 1e-9, limits
    assert abs(limits["access"] - 116.0) < 1e-9, limits
    assert abs(limits["backhaul"] - 126.0) < 1e-9, limits
    return CommParams(f, L_SYS_DB, L_OBS_DB, p_th, tx_gain, tx_gain,
                      GATEWAY_AGL_M, limits)


class Links:
    """固定端点至一组移动端点的双向链路可用性判定（含地形遮挡）。"""

    def __init__(self, case: Case, comm: CommParams):
        dem = case.dem
        self.dem = np.asarray(dem.image, dtype=np.float32)
        self.lon0, self.lat0 = dem.lon0, dem.lat0
        self.dx, self.dy = dem.dx, dem.dy
        self.nodata = dem.nodata
        self.gateway = (case.nodes["O01"].lon, case.nodes["O01"].lat,
                        case.nodes["O01"].ground_m + comm.gateway_agl_m)
        self.comm = comm

    def elevation(self, lon, lat):
        col = np.rint((np.asarray(lon, dtype=float) - self.lon0) / self.dx).astype(int)
        row = np.rint((np.asarray(lat, dtype=float) - self.lat0) / self.dy).astype(int)
        if np.any((row < 0) | (row >= self.dem.shape[0]) |
                  (col < 0) | (col >= self.dem.shape[1])):
            raise ValueError("点位超出 DEM 覆盖范围")
        z = self.dem[row, col]
        if np.any(~np.isfinite(z) | (z == self.nodata)):
            raise ValueError("点位落在 DEM 无效像元")
        return z

    def _reach_m(self, limit_db: float, obstructed: bool) -> float:
        return 1000.0 * 10 ** ((limit_db - 32.45 - 20 * math.log10(self.comm.f_mhz)
                                - (self.comm.l_obs_db if obstructed else 0)) / 20.0)

    def available(self, points, endpoint, kind, profile_step_m=15.0):
        """判定固定端点与一组移动端点间双向链路；必要时逐 DEM 剖面判遮挡。

        points: (N,3) 经度、纬度、海拔；endpoint: (lon, lat, alt)；kind: direct/access/backhaul。
        返回布尔数组。遮挡仅当距离落在 (有遮挡可达, 无遮挡可达] 之间时逐剖面检查。
        """
        p = np.asarray(points, dtype=float)
        lon2, lat2, alt2 = endpoint
        horizontal = haversine_vec(p[:, 0], p[:, 1], lon2, lat2)
        d = np.hypot(horizontal, p[:, 2] - alt2)
        lim = self.comm.limits_db[kind]
        low, high = self._reach_m(lim, True), self._reach_m(lim, False)
        ok = d <= low
        middle = np.flatnonzero((d > low) & (d <= high))
        if len(middle):
            for first in range(0, len(middle), 128):
                ids = middle[first:first + 128]
                n = int(math.ceil(float(np.max(horizontal[ids])) / profile_step_m)) + 1
                u = np.linspace(0.0, 1.0, max(3, n))[1:-1]
                lo = p[ids, 0, None] + (lon2 - p[ids, 0, None]) * u
                la = p[ids, 1, None] + (lat2 - p[ids, 1, None]) * u
                zline = p[ids, 2, None] + (alt2 - p[ids, 2, None]) * u
                zdem = self.elevation(lo, la)
                blocked = np.any(zdem > zline, axis=1)
                ok[ids] = ~blocked
        return ok


def haversine_vec(lon1, lat1, lon2, lat2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dl = np.radians(lon2 - lon1)
    a = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 12742017.6 * np.arcsin(np.sqrt(np.clip(a, 0, 1)))
