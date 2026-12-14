"""运输架次三维轨迹重建：爬升/巡航/下降/投送四阶段。

口径与问题二一致：爬升与下降在端点原地完成，巡航覆盖水平距离；
投送阶段停在服务区作业高度（地面+30m）。返回逐点三维坐标、阶段、时刻与所属架次。
"""
from __future__ import annotations

import math

import numpy as np

from common import Case, vincenty_m


def make_trajectory(case: Case, schedule: dict, dt: float = 5.0):
    """把已审计运输排程展开为采样轨迹点。

    返回 dict：points (N,3)、phases、times、owners、max_time_discrepancy_s。
    """
    points, phases, times, owners = [], [], [], []
    geometry = {}
    discrepancy = []
    for sid, sortie in enumerate(schedule["sorties"]):
        g = case.drones[sortie["type"]]
        nbox = sum(len(x["boxes"]) for x in sortie["stops"])
        t = float(sortie["start_s"]) + g.prep_s + g.load_per_box_s * nbox
        last = "O01"
        stops = list(sortie["stops"]) + [{"area": "O01", "boxes": []}]
        for k, stop in enumerate(stops):
            nxt = stop["area"]
            key = (last, nxt)
            if key not in geometry:
                a, b = case.nodes[last], case.nodes[nxt]
                d = vincenty_m(a.lon, a.lat, b.lon, b.lat)
                peak, _ = case.dem.terrain_max(a, b)
                geometry[key] = (d, peak + 50.0)
            d, hcr = geometry[key]
            a, b = case.nodes[last], case.nodes[nxt]
            up = (hcr - a.work_m) / g.climb_mps
            cruise = d / g.cruise_mps
            down = (hcr - b.work_m) / g.descent_mps
            for phase, duration in (("爬升", up), ("巡航", cruise), ("下降", down)):
                n = max(1, math.ceil(duration / dt))
                for j in range(n + 1):
                    frac = j / n
                    if phase == "爬升":
                        pos = (a.lon, a.lat, a.work_m + frac * (hcr - a.work_m))
                    elif phase == "巡航":
                        pos = (a.lon + frac * (b.lon - a.lon),
                               a.lat + frac * (b.lat - a.lat), hcr)
                    else:
                        pos = (b.lon, b.lat, hcr + frac * (b.work_m - hcr))
                    points.append(pos)
                    phases.append(phase)
                    times.append(t + frac * duration)
                    owners.append(sid)
                t += duration
            if nxt != "O01":
                discrepancy.append(abs(t - sortie["arrival_s"][k]))
                duration = g.handover_base_s + g.handover_per_box_s * len(stop["boxes"])
                n = max(1, math.ceil(duration / dt))
                for j in range(n + 1):
                    points.append((b.lon, b.lat, b.work_m))
                    phases.append("投送")
                    times.append(t + j * duration / n)
                    owners.append(sid)
                t += duration
            last = nxt
        discrepancy.append(abs(t - sortie["return_s"]))
    return {"points": np.asarray(points, dtype=float), "phases": phases,
            "times": np.asarray(times, dtype=float), "owners": np.asarray(owners),
            "max_time_discrepancy_s": max(discrepancy) if discrepancy else 0.0}
