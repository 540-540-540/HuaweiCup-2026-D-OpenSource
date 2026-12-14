"""中继无人机架次物理：往返飞行、悬停服务、能耗、SOC 与组件充电。

中继机型 R 参数来自 中继无人机数据.xlsx。悬停点用经纬度 + 离地高度表达，
飞行海拔 = 悬停点地面高程 + 离地高度。巡航海拔按 O01↔悬停点沿线最高地形 +50m。
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from common import G0, J_PER_KWH, Node, vincenty_m


@dataclass(frozen=True)
class Relay:
    takeoff_kg: float
    cruise_mps: float
    cruise_kw: float
    energy_kwh: float
    reserve: float
    prep_s: float
    link_s: float
    turn_s: float
    climb_mps: float
    descent_mps: float
    climb_eff: float
    hover_kw: float
    comm_kw: float
    max_agl_m: float


def relay_from_model(rm) -> Relay:
    return Relay(rm.takeoff_kg, rm.cruise_mps, rm.cruise_kw, rm.energy_kwh, rm.reserve,
                 rm.prep_s, rm.link_s, rm.turn_s, rm.climb_mps, rm.descent_mps,
                 rm.climb_eff, rm.hover_kw, rm.comm_kw, rm.max_agl_m)


def hover_ground_m(case, lon, lat) -> float:
    """悬停点地面高程（最近邻 DEM 像元）。"""
    return float(case.dem.elevation_single(lon, lat))


def _node(name, lon, lat, ground_m) -> Node:
    return Node(name, lon, lat, ground_m, ground_m)


def relay_leg(case, relay, a: Node, b: Node):
    """O01↔悬停点 单程：水平距离、巡航海拔、爬升/下降高度、时间与能耗。"""
    d = vincenty_m(a.lon, a.lat, b.lon, b.lat)
    peak, _ = case.dem.terrain_max(a, b)
    hcr = peak + 50.0
    climb_h = max(0.0, hcr - a.work_m)
    descent_h = max(0.0, hcr - b.work_m)
    climb_s = climb_h / relay.climb_mps
    cruise_s = d / relay.cruise_mps
    descent_s = descent_h / relay.descent_mps
    flight_s = climb_s + cruise_s + descent_s
    e_cruise = relay.cruise_kw * cruise_s / 3600.0
    e_climb = relay.takeoff_kg * G0 * climb_h / (relay.climb_eff * J_PER_KWH)
    return {"distance_m": d, "cruise_alt_m": hcr, "climb_m": climb_h, "descent_m": descent_h,
            "flight_s": flight_s, "energy_kwh": e_cruise + e_climb}


def relay_sortie(case, relay: Relay, hover_lon, hover_lat, hover_agl_m, service_start_s, service_end_s):
    """由服务窗 [service_start_s, service_end_s]（建链完成→服务结束）反推中继架次。

    返回：出航/返航物理量、总能耗、返航 SOC、机身占用区间、组件充满时刻。
    """
    gz = hover_ground_m(case, hover_lon, hover_lat)
    hover_alt = gz + hover_agl_m
    o01 = case.nodes["O01"]
    # 去程终点/回程起点的作业高度 = 飞行海拔（原地悬停）。
    hp_a = Node("h", hover_lon, hover_lat, gz, hover_alt)
    out = relay_leg(case, relay, o01, hp_a)
    back = relay_leg(case, relay, hp_a, o01)
    service_s = service_end_s - service_start_s
    e_hover = (relay.hover_kw + relay.comm_kw) * service_s / 3600.0
    total_e = out["energy_kwh"] + back["energy_kwh"] + e_hover
    soc_end = 1.0 - total_e / relay.energy_kwh
    lead_s = relay.link_s + out["flight_s"]
    back_s = back["flight_s"]
    # 机身占用：准备开始 → 返航 + 架次周转结束。
    occupy_start = service_start_s - lead_s - relay.prep_s
    release_s = service_end_s + back_s + relay.turn_s
    # 组件充电：任务结束（返航）SOC = soc_end，充至 100%。
    charge_s = charge_time_s(soc_end, 1800.0)
    component_ready_s = service_end_s + back_s + charge_s
    return {
        "hover_lon": hover_lon, "hover_lat": hover_lat, "hover_agl_m": hover_agl_m,
        "hover_alt_m": hover_alt, "ground_m": gz,
        "service_s": service_s, "lead_s": lead_s, "back_s": back_s,
        "out": out, "back": back,
        "energy_kwh": total_e, "e_out_kwh": out["energy_kwh"], "e_back_kwh": back["energy_kwh"],
        "e_hover_kwh": e_hover,
        "soc_end": soc_end, "soc_end_pct": 100.0 * soc_end,
        "occupy_start_s": occupy_start, "release_s": release_s,
        "component_ready_s": component_ready_s,
        "link_ready_s": service_start_s, "service_end_s": service_end_s,
        "return_s": service_end_s + back_s,
    }


def charge_time_s(soc: float, t_full_s: float) -> float:
    """两阶段等效充电：SOC s 充至 100% 所需时间（题面附录 2 公式）。"""
    s = max(0.0, min(1.0, soc))
    if s < 0.90:
        return t_full_s * (0.65 * (0.90 - s) / 0.90 + 0.35)
    return t_full_s * 0.35 * (1.0 - s) / 0.10
