"""连续时间通信的保守区间证书（基于 PixelIsPoint 最近邻 DEM）。

对每段仿射三维轨迹递归划分时间区间。链路证书满足以下充分条件之一：
1. 整段距离均不超过"有遮挡"链路可达距离；
2. 整段距离均不超过"无遮挡"可达距离，且 DEM 所有可能被视线扫过的像元
   都严格低于该区间视线的最低高度。
未通过是"未证实"，不等于实际失联。
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
from shapely.geometry import LineString, Polygon, box

from common import Case
from comm import Links, load_comm, haversine_vec
from trajectory import make_trajectory
from audit import moved_schedule
from solve import DATA_ROOT, checked_q2_path


def coords(geom):
    if geom.is_empty:
        return []
    if geom.geom_type == "Point":
        return [tuple(geom.coords[0])]
    if geom.geom_type in {"LineString", "LinearRing"}:
        return list(geom.coords)
    if geom.geom_type == "Polygon":
        return list(geom.exterior.coords)
    return [p for part in geom.geoms for p in coords(part)]


class Certifier:
    def __init__(self, case):
        self.dem = case.dem
        self.links = Links(case, load_comm(DATA_ROOT))
        self.pixel_checks = 0
        self.interval_checks = 0
        self.distance_only = 0
        self.clear_los = 0
        self.refinements = 0
        self.cache = {}

    def xy(self, p):
        return ((p[0] - self.dem.lon0) / self.dem.dx,
                (p[1] - self.dem.lat0) / self.dem.dy)

    def elevation(self, row, col):
        if not (0 <= row < self.dem.height and 0 <= col < self.dem.width):
            raise ValueError("视线扫出 DEM 范围")
        return float(self.dem.pixels[col, row])

    def _line_clear(self, q, p):
        # 固定线段与每个接触像元求交，精确计算该像元内视线最低高度。
        qxy, pxy = self.xy(q), self.xy(p)
        if math.dist(qxy, pxy) < 1e-10:
            return min(q[2], p[2]) >= float(self.links.elevation(q[0], q[1])) - 1e-8
        line = LineString([qxy, pxy])
        vx, vy = pxy[0] - qxy[0], pxy[1] - qxy[1]
        denom = vx * vx + vy * vy
        cmin, cmax = math.floor(min(qxy[0], pxy[0]) - 0.5), math.ceil(max(qxy[0], pxy[0]) + 0.5)
        rmin, rmax = math.floor(min(qxy[1], pxy[1]) - 0.5), math.ceil(max(qxy[1], pxy[1]) + 0.5)
        for row in range(rmin, rmax + 1):
            for col in range(cmin, cmax + 1):
                square = box(col - 0.5, row - 0.5, col + 0.5, row + 0.5)
                if not line.intersects(square):
                    continue
                self.pixel_checks += 1
                section = line.intersection(square)
                points = coords(section)
                if not points:
                    continue
                zmin = min(q[2] + ((x - qxy[0]) * vx + (y - qxy[1]) * vy)
                           / denom * (p[2] - q[2]) for x, y in points)
                if self.elevation(row, col) > zmin + 1e-9:
                    return False
        return True

    @staticmethod
    def _strip_xrange(vertices, low, high):
        pts = []
        for x, y in vertices:
            if low - 1e-12 <= y <= high + 1e-12:
                pts.append(x)
        for (x0, y0), (x1, y1) in zip(vertices, vertices[1:] + vertices[:1]):
            if abs(y1 - y0) < 1e-15:
                continue
            for bound in (low, high):
                frac = (bound - y0) / (y1 - y0)
                if -1e-12 <= frac <= 1 + 1e-12:
                    pts.append(x0 + frac * (x1 - x0))
        return (min(pts), max(pts)) if pts else None

    def los_clear(self, q, pa, pb):
        qx, qy = self.xy(q)
        ax, ay = self.xy(pa)
        bx, by = self.xy(pb)
        determinant = (ax - qx) * (by - qy) - (ay - qy) * (bx - qx)
        # 垂直运动及共线投影：对两个端点视线逐像元核查。
        if abs(determinant) < 1e-7:
            if abs(ax - bx) < 1e-9 and abs(ay - by) < 1e-9:
                worst = pa if pa[2] <= pb[2] else pb
                return self._line_clear(q, worst)
            return self._line_clear(q, pa) and self._line_clear(q, pb)
        mat = np.array([[qx, qy, 1], [ax, ay, 1], [bx, by, 1]], dtype=float)
        slope_x, slope_y, intercept = np.linalg.solve(mat, [q[2], pa[2], pb[2]])
        triangle = Polygon([(qx, qy), (ax, ay), (bx, by)])
        vertices = [(qx, qy), (ax, ay), (bx, by)]
        rmin = math.floor(min(qy, ay, by) - 0.5)
        rmax = math.ceil(max(qy, ay, by) + 0.5)
        for row in range(rmin, rmax + 1):
            span = self._strip_xrange(vertices, row - 0.5, row + 0.5)
            if span is None:
                continue
            cmin = math.floor(span[0] - 0.5)
            cmax = math.ceil(span[1] + 0.5)
            for col in range(cmin, cmax + 1):
                ground = self.elevation(row, col)
                # 先用整像元高度下界。失败时才精确裁剪三角形与像元。
                lower = (slope_x * col + slope_y * row + intercept
                         - 0.5 * (abs(slope_x) + abs(slope_y)))
                self.pixel_checks += 1
                if ground <= lower + 1e-9:
                    continue
                square = box(col - 0.5, row - 0.5, col + 0.5, row + 0.5)
                if not triangle.intersects(square):
                    continue
                points = coords(triangle.intersection(square))
                if points and ground > min(slope_x * x + slope_y * y + intercept
                                           for x, y in points) + 1e-9:
                    return False
        return True

    def link_certified(self, pa, pb, q, kind):
        self.interval_checks += 1
        lim = self.links.comm.limits_db[kind]
        low, high = self.links._reach_m(lim, True), self.links._reach_m(lim, False)
        pm = tuple((a + b) * 0.5 for a, b in zip(pa, pb))
        horizontal = float(haversine_vec(pm[0], pm[1], q[0], q[1]))
        dmid = math.hypot(horizontal, pm[2] - q[2])
        dlat = math.radians(pb[1] - pa[1])
        dlon = math.radians(pb[0] - pa[0])
        # 经纬度线性轨迹的球面弧长上界：沿途 cos(latitude) 不超过端点最大值。
        cosmax = max(math.cos(math.radians(pa[1])), math.cos(math.radians(pb[1])))
        path_upper = math.hypot(6371008.8 * math.hypot(dlat, cosmax * dlon),
                                pb[2] - pa[2])
        # 三角不等式保证任意时刻到固定端点的距离不超过中点距离+半段路径长度。
        dupper = dmid + 0.5 * path_upper + 1e-8
        if dupper <= low - 1e-8:
            self.distance_only += 1
            return True
        if dupper <= high - 1e-8 and self.los_clear(q, pa, pb):
            self.clear_los += 1
            return True
        return False

    def certify_piece(self, t0, t1, p0, p1, active_relays, depth=0):
        if self.link_certified(p0, p1, self.links.gateway, "direct"):
            return []
        for r in active_relays:
            q = (r["site"]["lon"], r["site"]["lat"], r["site"]["alt_m"])
            if self.link_certified(p0, p1, q, "access"):
                return []
        if depth >= 20 or t1 - t0 < 0.002:
            return [{"start_s": t0, "end_s": t1, "duration_s": t1 - t0}]
        self.refinements += 1
        mid = (t0 + t1) * 0.5
        pm = tuple((a + b) * 0.5 for a, b in zip(p0, p1))
        return (self.certify_piece(t0, mid, p0, pm, active_relays, depth + 1)
                + self.certify_piece(mid, t1, pm, p1, active_relays, depth + 1))


def phase_segments(trajectory):
    out = []
    owner = trajectory["owners"]
    phases = trajectory["phases"]
    times = trajectory["times"]
    points = trajectory["points"]
    start = 0
    for i in range(1, len(times) + 1):
        if i == len(times) or owner[i] != owner[start] or phases[i] != phases[start]:
            if times[i - 1] > times[start] + 1e-10:
                out.append((int(owner[start]), phases[start], float(times[start]),
                            float(times[i - 1]), tuple(points[start]), tuple(points[i - 1])))
            start = i
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("solution", type=Path)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    result = json.loads(args.solution.read_text(encoding="utf-8"))
    path = checked_q2_path(Path(result["input"]["q2_file"]),
                           result["input"]["q2_sha256"])
    base = json.loads(path.read_text(encoding="utf-8"))
    transport = result.get("transport_schedule", base)
    schedule = moved_schedule(transport, result.get("transport_shifts_s", {}))
    case = Case(DATA_ROOT)
    cert = Certifier(case)
    relays = result["relay_sorties"]
    backhaul = {}
    for r in relays:
        q = (r["site"]["lon"], r["site"]["lat"], r["site"]["alt_m"])
        backhaul[r["relay_sortie_id"]] = cert.link_certified(q, q,
            cert.links.gateway, "backhaul")
    traj = make_trajectory(case, schedule, 5.0)
    unresolved = []
    segments = phase_segments(traj)
    for sid, phase, start, end, pstart, pend in segments:
        cuts = sorted(set([start, end] +
            [v for r in relays for v in (r["service_start_s"], r["service_end_s"])
             if start < v < end]))
        for a, b in zip(cuts[:-1], cuts[1:]):
            u0, u1 = (a - start) / (end - start), (b - start) / (end - start)
            pa = tuple(x + u0 * (y - x) for x, y in zip(pstart, pend))
            pb = tuple(x + u1 * (y - x) for x, y in zip(pstart, pend))
            active = [r for r in relays if r["service_start_s"] <= a + 1e-8
                      and r["service_end_s"] >= b - 1e-8
                      and backhaul[r["relay_sortie_id"]]]
            pending = cert.certify_piece(a, b, pa, pb, active)
            for item in pending:
                item.update({"transport_sortie_index": sid, "phase": phase,
                             "available_relays": [r["relay_sortie_id"] for r in active]})
            unresolved.extend(pending)
    report = {"pass": not unresolved and all(backhaul.values()),
              "interpretation": "pass certifies continuous coverage under the specified nearest-neighbor DEM model; unresolved is not necessarily an actual outage",
              "backhaul_certified": backhaul,
              "transport_phase_segments": len(segments),
              "interval_checks": cert.interval_checks,
              "distance_only_certificates": cert.distance_only,
              "clear_los_certificates": cert.clear_los,
              "refinements": cert.refinements,
              "pixel_checks": cert.pixel_checks,
              "unresolved_count": len(unresolved),
              "unresolved_total_s": sum(x["duration_s"] for x in unresolved),
              "unresolved_examples": unresolved[:25]}
    output = args.output or args.solution.with_name(args.solution.stem + "_continuous_cert.json")
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["pass"]:
        raise SystemExit(3)


if __name__ == "__main__":
    main()
