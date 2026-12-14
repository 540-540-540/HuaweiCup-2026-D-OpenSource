# -*- coding: utf-8 -*-
"""
问题四 · 求解与提交（最终版 · 峰值并发口径）
================================================================
数据源（唯一）：问题三主推方案（冻结）
  Q3/results/主推方案_最终复核_A_K23_7692_632_*.csv

口径（冻结）：
  [主·峰值并发] 运输机/电池/中继机/中继能源组件 = 峰值并发（可复用资源，逐组完整占用区间最大重叠数）
               —— 题目附录2：电池/能源组件「可更换、充满后可再次投入任务」、同型可周转，故组件同按峰值并发；
               中继跨组完整复制（不拆服务窗），组件占用 = 机身占用开始 → 返航 → 充至100%。
  [对照·A 固定实体身份] 全部资源 = 本组触及的不同实体编号数之和（跨组冗余复制，上界，非最小所需）
  [对照·B 峰值并发(截断)] 全部资源 = 本组服务子窗截断后取重叠（仅敏感性对照，非主口径）

目标（冻结）：
  均衡工作量 bal = 三维(作业总时长/箱数/质量)组间 CV 均值最小，缺口 gap 次之。
  分区不改变完工时刻（恒 7692.631786 s，瓶颈 T19∈C2 不可拆）。

输出：
  1) K=1 三口径自洽审计（口径仲裁）
  2) K=2/K=3 全枚举，主推(均衡端)/膝点/资源端 三代表点
  3) 提供 D题/结果提交模板.xlsx 时，填写 Q4_分区配置 工作表
  4) 逐组资源 JSON 与 Markdown 审计
分区仅需标准库。可选的表格导出需要 openpyxl。
"""
import csv, io, sys, json, math
from collections import defaultdict
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DELIV = Path(__file__).resolve().parents[1]          # 本交付包根目录
MAIN_CSV = "主推方案_最终复核_A_K23_7692_632"
BASE = ROOT / "Q3" / "results"
PREFIX = str(BASE / MAIN_CSV)
TEMPLATE = ROOT / "D题" / "结果提交模板.xlsx"
# ---------------- 库存 ----------------
INV_UAV = {"A": 4, "B": 2, "C": 2}
INV_BAT = {"A": 6, "B": 4, "C": 4}
INV_REL = 2
INV_MOD = 6

P_PREP, P_LINK, P_TURN = 180.0, 30.0, 300.0
P_HOVER_COMM = 1.1
MOD_CAP = 3.2
MOD_T_FULL = 1800.0
COMP_POP = {"C1": 2520, "C2": 628, "C3": 188, "C4": 55, "C5": 16, "C6": 12, "C7": 3}


def charge_time(soc):
    soc = max(0.0, min(1.0, soc))
    if soc >= 0.9:
        return (1.0 - soc) / 0.1 * 0.35 * MOD_T_FULL
    return (0.9 - soc) / 0.9 * 0.65 * MOD_T_FULL + 0.35 * MOD_T_FULL


def max_overlap(intervals):
    if not intervals:
        return 0
    ev = []
    for s, e in intervals:
        if e > s:
            ev.append((s, 1)); ev.append((e, -1))
    ev.sort(key=lambda x: (x[0], x[1]))
    cur = mx = 0
    for _, d in ev:
        cur += d
        mx = max(mx, cur)
    return mx


# ================= 读取运输架次 =================
transport, uf_edges = [], []
with open(PREFIX + "_运输架次.csv", encoding="utf-8-sig") as f:
    for row in csv.DictReader(f):
        areas = row["服务区顺序"].split("→")
        transport.append({
            "id": int(row["架次序号"]), "model": row["机型"], "uav": row["运输机"],
            "battery": row["电池"], "areas": areas, "boxes": int(row["箱数"]),
            "dep": float(row["起飞秒"]), "ret": float(row["返航O01秒"]),
            "full": float(row["电池充满秒"]), "energy": float(row["能耗kWh"]),
        })
        for i in range(len(areas) - 1):
            uf_edges.append((areas[i], areas[i + 1]))

relay = []
with open(PREFIX + "_中继架次.csv", encoding="utf-8-sig") as f:
    for row in csv.DictReader(f):
        r = {
            "id": int(row["中继架次"]), "uav": row["中继机"], "module": row["能源模块"],
            "occ_start": float(row["机身占用开始秒"]), "srv_start": float(row["服务开始秒"]),
            "srv_end": float(row["服务结束秒"]), "srv_dur": float(row["服务时长秒"]),
            "ret": float(row["返航O01秒"]), "energy": float(row["能耗kWh"]),
        }
        r["flight_out"] = r["srv_start"] - r["occ_start"] - P_PREP - P_LINK
        r["flight_back"] = r["ret"] - r["srv_end"]
        r["F"] = r["energy"] - P_HOVER_COMM * r["srv_dur"] / 3600.0
        relay.append(r)

relay_cov = defaultdict(lambda: defaultdict(list))
with open(PREFIX + "_通信阶段明细_1秒采样.csv", encoding="utf-8-sig") as f:
    for row in csv.DictReader(f):
        if row["保障方式"] == "空中中继" and row["中继架次"]:
            relay_cov[int(row["中继架次"])][int(row["运输架次"])].append(
                (float(row["采样段开始秒"]), float(row["采样段结束秒"])))

area_mass = defaultdict(float)
with open(PREFIX + "_逐箱交付.csv", encoding="utf-8-sig") as f:
    for row in csv.DictReader(f):
        area_mass[row["服务区"]] += float(row["质量kg"])

# ================= 并查集建簇 =================
parent = {}
def _find(x):
    parent.setdefault(x, x)
    while parent[x] != x:
        parent[x] = parent[parent[x]]; x = parent[x]
    return x
def _union(a, b):
    ra, rb = _find(a), _find(b)
    if ra != rb:
        parent[rb] = ra
for a, b in uf_edges:
    _union(a, b)

all_areas = sorted({a for t in transport for a in t["areas"]})
comp_of_area = {a: _find(a) for a in all_areas}
comp_ids = sorted(set(comp_of_area.values()), key=lambda c: min(a for a in all_areas if comp_of_area[a] == c))
comp_name = {c: f"C{i+1}" for i, c in enumerate(comp_ids)}
comp_list = [comp_name[c] for c in comp_ids]
sortie_comp = {t["id"]: comp_name[comp_of_area[t["areas"][0]]] for t in transport}
comp_areas = {n: sorted(a for a in all_areas if comp_name[comp_of_area[a]] == n) for n in comp_list}
comp_sorties = {n: [t for t in transport if sortie_comp[t["id"]] == n] for n in comp_list}
comp_mass = {n: sum(area_mass[a] for a in comp_areas[n]) for n in comp_list}
comp_boxes = {n: sum(t["boxes"] for t in comp_sorties[n]) for n in comp_list}
comp_dur = {n: round(sum(t["ret"] - t["dep"] for t in comp_sorties[n])) for n in comp_list}
comp_energy = {n: sum(t["energy"] for t in comp_sorties[n]) for n in comp_list}

# 实体 -> 簇
uav_comps, uav_model = defaultdict(set), {}
bat_comps, bat_model = defaultdict(set), {}
for t in transport:
    uav_comps[t["uav"]].add(sortie_comp[t["id"]]); uav_model[t["uav"]] = t["model"]
    bat_comps[t["battery"]].add(sortie_comp[t["id"]]); bat_model[t["battery"]] = t["model"]
relay_comps = {r["id"]: {sortie_comp[p] for p in relay_cov[r["id"]]} for r in relay}
relay_uav_comps = defaultdict(set)
for r in relay:
    relay_uav_comps[r["uav"]] |= relay_comps[r["id"]]
mod_comps = {r["module"]: set(relay_comps[r["id"]]) for r in relay}

N = len(comp_list)


def _groups_of(assign):
    K = max(assign) + 1
    groups = [[] for _ in range(K)]
    for i, k in enumerate(assign):
        groups[k].append(comp_list[i])
    return groups


def _bal(groups):
    W = {"dur": [], "boxes": [], "mass": [], "energy": [], "pop": []}
    for g in groups:
        W["dur"].append(sum(comp_dur[n] for n in g))
        W["boxes"].append(sum(comp_boxes[n] for n in g))
        W["mass"].append(sum(comp_mass[n] for n in g))
        W["energy"].append(sum(comp_energy[n] for n in g))
        W["pop"].append(sum(COMP_POP[n] for n in g))
    def _cv(v):
        m = sum(v) / len(v)
        return 0.0 if m == 0 else math.sqrt(sum((x - m) ** 2 for x in v) / len(v)) / m
    return sum(_cv(W[d]) for d in ["dur", "boxes", "mass"]) / 3, W


# ================= 口径 A：固定实体身份（对照，上界） =================
def eval_fixed(assign):
    groups = _groups_of(assign)
    gcomp = [set(g) for g in groups]
    def ng(cs):
        return sum(1 for g in gcomp if cs & g)
    N_uav = {m: 0 for m in "ABC"}
    for u, cs in uav_comps.items():
        N_uav[uav_model[u]] += ng(cs)
    N_bat = {m: 0 for m in "ABC"}
    for b, cs in bat_comps.items():
        N_bat[bat_model[b]] += ng(cs)
    N_rel = sum(ng(cs) for cs in relay_uav_comps.values())
    N_mod = sum(ng(cs) for cs in mod_comps.values())
    return _finish(groups, N_uav, N_bat, N_rel, N_mod)


# ================= 口径 B：峰值并发·截断（对照） =================
def eval_peak(assign):
    groups = _groups_of(assign)
    uav_p, bat_p = {m: 0 for m in "ABC"}, {m: 0 for m in "ABC"}
    rel_p, mod_p = 0, 0
    for g in groups:
        gs = [t for n in g for t in comp_sorties[n]]
        bym = defaultdict(list)
        for t in gs:
            bym[t["model"]].append(t)
        for m in "ABC":
            uav_p[m] += max_overlap([(t["dep"], t["ret"]) for t in bym[m]])
            bat_p[m] += max_overlap([(t["dep"], t["full"]) for t in bym[m]])
        rdiv, miv = [], []
        for r in relay:
            ps = [p for p in relay_cov[r["id"]] if sortie_comp[p] in g]
            if not ps:
                continue
            segs = [(s, e) for p in ps for (s, e) in relay_cov[r["id"]][p]]
            s_k, e_k = min(s for s, _ in segs), max(e for _, e in segs)
            occ = s_k - P_PREP - P_LINK - r["flight_out"]
            ret = e_k + r["flight_back"]
            E_k = r["F"] + P_HOVER_COMM * (e_k - s_k) / 3600.0
            full = ret + charge_time(1.0 - E_k / MOD_CAP)
            rdiv.append((occ, ret + P_TURN)); miv.append((occ, full))
        rel_p += max_overlap(rdiv); mod_p += max_overlap(miv)
    return _finish(groups, uav_p, bat_p, rel_p, mod_p)


# ================= 口径 C：峰值并发·完整区间（主口径） =================
def eval_peak_full(assign, detail=False):
    groups = _groups_of(assign)
    uav_p, bat_p = {m: 0 for m in "ABC"}, {m: 0 for m in "ABC"}
    rel_p, mod_p = 0, 0
    per = []
    for g in groups:
        gs = [t for n in g for t in comp_sorties[n]]
        bym = defaultdict(list)
        for t in gs:
            bym[t["model"]].append(t)
        u = {m: max_overlap([(t["dep"], t["ret"]) for t in bym[m]]) for m in "ABC"}
        b = {m: max_overlap([(t["dep"], t["full"]) for t in bym[m]]) for m in "ABC"}
        rs = [r for r in relay if any(sortie_comp[p] in g for p in relay_cov[r["id"]])]
        rdiv, miv = [], []
        for r in rs:
            # 完整架次复制（不拆服务窗）：整机与模块均占用完整原区间
            occ = r["occ_start"]                    # 机身占用开始秒（模块同刻装机）
            ret = r["ret"]                          # 返航O01秒
            rdiv.append((occ, ret + P_TURN))        # 中继机占用 = 起飞→返航→周转
            soc = 1.0 - r["energy"] / MOD_CAP       # 返航剩余 SOC
            full = ret + charge_time(soc)           # 模块占用 = 返航→充至100%
            miv.append((occ, full))
        rpk = max_overlap(rdiv)
        mpk = max_overlap(miv)
        for m in "ABC":
            uav_p[m] += u[m]; bat_p[m] += b[m]
        rel_p += rpk; mod_p += mpk
        if detail:
            per.append({"clusters": sorted(g), "areas": sorted(a for n in g for a in comp_areas[n]),
                        "uav": u, "bat": b, "rel": rpk, "mod": mpk})
    res = _finish(groups, uav_p, bat_p, rel_p, mod_p)
    if detail:
        res["per"] = per
    return res


def _finish(groups, N_uav, N_bat, N_rel, N_mod):
    gap_uav = {m: max(0, N_uav[m] - INV_UAV[m]) for m in "ABC"}
    gap_bat = {m: max(0, N_bat[m] - INV_BAT[m]) for m in "ABC"}
    gap_rel = max(0, N_rel - INV_REL); gap_mod = max(0, N_mod - INV_MOD)
    red_uav = {m: max(0, INV_UAV[m] - N_uav[m]) for m in "ABC"}
    red_bat = {m: max(0, INV_BAT[m] - N_bat[m]) for m in "ABC"}
    red_rel = max(0, INV_REL - N_rel); red_mod = max(0, INV_MOD - N_mod)
    bal, W = _bal(groups)
    return {
        "groups": [sorted(g) for g in groups],
        "N_uav": N_uav, "N_bat": N_bat, "N_rel": N_rel, "N_mod": N_mod,
        "uav_sum": sum(N_uav.values()), "bat_sum": sum(N_bat.values()),
        "total": sum(N_uav.values()) + sum(N_bat.values()) + N_rel + N_mod,
        "gap": {"uav": gap_uav, "bat": gap_bat, "rel": gap_rel, "mod": gap_mod},
        "gap_sum": sum(gap_uav.values()) + sum(gap_bat.values()) + gap_rel + gap_mod,
        "red_sum": sum(red_uav.values()) + sum(red_bat.values()) + red_rel + red_mod,
        "bal": bal, "W": W,
    }


def all_partitions(K):
    seen, out = set(), []
    for assign in product(range(K), repeat=N):
        if len(set(assign)) != K:
            continue
        order, canon = {}, []
        for a in assign:
            if a not in order:
                order[a] = len(order)
            canon.append(order[a])
        key = tuple(canon)
        if key in seen:
            continue
        seen.add(key); out.append(list(canon))
    return out


def _dominates(a, b):
    return (a["gap_sum"] <= b["gap_sum"] and a["bal"] <= b["bal"]
            and (a["gap_sum"] < b["gap_sum"] or a["bal"] < b["bal"]))


def pareto(rows):
    out = []
    for r in rows:
        if any(_dominates(p, r) for p in out):
            continue
        out = [p for p in out if not _dominates(r, p)] + [r]
    return out


def fmt(groups):
    return "｜".join("{" + ",".join(g) + "}" for g in groups)


def buy(mf):
    g = mf["gap"]; parts = []
    for m, lbl in (("A", "A型机"), ("B", "B型机"), ("C", "C型机")):
        if g["uav"][m]: parts.append(f"{lbl}×{g['uav'][m]}")
    for m, lbl in (("A", "A型电池"), ("B", "B型电池"), ("C", "C型电池")):
        if g["bat"][m]: parts.append(f"{lbl}×{g['bat'][m]}")
    if g["rel"]: parts.append(f"中继无人机×{g['rel']}")
    if g["mod"]: parts.append(f"能源组件×{g['mod']}")
    return "、".join(parts) if parts else "（无需加购）"


# ================= 求解 =================
def solve():
    main = {}
    for K in (2, 3):
        rows = [eval_peak_full(a) for a in all_partitions(K)]
        bmin = min(rows, key=lambda r: (r["bal"], r["gap_sum"]))   # 均衡端 = 主推
        gmin = min(rows, key=lambda r: (r["gap_sum"], r["bal"]))   # 资源端
        front = sorted(pareto(rows), key=lambda r: r["gap_sum"])
        steps = []
        for prev, curr in zip(front, front[1:]):
            rate = (prev["bal"] - curr["bal"]) / (curr["gap_sum"] - prev["gap_sum"])
            steps.append((rate, curr))
        knee = max(steps, key=lambda s: s[0])[1] if steps else front[-1]
        main[K] = {"rows": rows, "front": front, "bmin": bmin, "gmin": gmin, "knee": knee}
    return main


# ================= Q4 xlsx =================
HEADER = ["K（2或3）", "任务组编号", "服务区列表",
          "A型运输无人机数", "B型运输无人机数", "C型运输无人机数",
          "A型电池组数", "B型电池组数", "C型电池组数",
          "中继无人机数", "中继能源组件数"]


def build_xlsx(main, out_path):
    import openpyxl
    from openpyxl.styles import Alignment, Font
    wb = openpyxl.load_workbook(TEMPLATE)
    ws = wb["Q4_分区配置"]
    for c, h in enumerate(HEADER, start=1):
        ws.cell(row=1, column=c, value=h)
    rows = []
    for K, tag in ((2, "bmin"), (3, "bmin")):
        mf = eval_peak_full(_assign_of(main[K][tag]["groups"]), detail=True)
        for gi, p in enumerate(mf["per"], 1):
            rows.append((K, f"任务组{gi}", ",".join(p["areas"]),
                         p["uav"]["A"], p["uav"]["B"], p["uav"]["C"],
                         p["bat"]["A"], p["bat"]["B"], p["bat"]["C"], p["rel"], p["mod"]))
    for r, row in enumerate(rows, start=2):
        for c, v in enumerate(row, start=1):
            cell = ws.cell(row=r, column=c, value=v)
            cell.alignment = Alignment(horizontal="center", vertical="center")
    for r in range(2, len(rows) + 2):
        ws.cell(row=r, column=3).alignment = Alignment(horizontal="left", vertical="center")
    ws.column_dimensions["C"].width = 40
    # 说明表
    if "Q4_指标与说明" in wb.sheetnames:
        del wb["Q4_指标与说明"]
    ns = wb.create_sheet("Q4_指标与说明")
    ns.cell(row=1, column=1, value="项目").font = Font(bold=True)
    ns.cell(row=1, column=2, value="结果或说明").font = Font(bold=True)
    notes = _notes(main)
    for r, (k, v) in enumerate(notes, start=2):
        ns.cell(row=r, column=1, value=k).font = Font(bold=True)
        ns.cell(row=r, column=2, value=v).alignment = Alignment(wrap_text=True, vertical="top")
    ns.column_dimensions["A"].width = 18
    ns.column_dimensions["B"].width = 100
    wb.save(out_path)
    return out_path


def _assign_of(groups):
    idx = {n: i for i, n in enumerate(comp_list)}
    assign = [0] * N
    for k, g in enumerate(groups):
        for n in g:
            assign[idx[n]] = k
    return assign


def _notes(main):
    k2, k3 = main[2]["bmin"], main[3]["bmin"]
    return [
        ("用途", "问题四专用结果；按模板 Q4_分区配置 工作表填写 K=2 / K=3 两套任务分区与资源配置；其余工作表保留为空，不代替其他问题的最终提交。"),
        ("数据继承", "以问题三主推方案（M=7692.631786 s，运输架次 23，中继架次 4，总能耗 73.885905 kWh）为唯一基础，保持货箱组批、服务区访问顺序、运输与中继任务安排及通信保障关系不变。"),
        ("主口径（峰值并发）", "运输机/电池/中继机/中继能源组件 = 峰值并发（可复用资源逐组取完整占用区间最大重叠数）。题目附录2 规定电池/组件「可更换、充满后可再次投入任务」、同型可周转，故组件同按峰值并发；中继跨组完整复制（不拆服务窗），组件占用 = 机身占用开始 → 返航 → 充至100%。固定实体身份 A（=4 实际编号数）为跨组冗余复制的上界口径，非题目所求「所需数量」。"),
        ("簇划分（7 簇）", "C1=S001,S002,S009,S010,S013；C2=S003,S005,S006,S007,S011；C3=S004；C4=S008；C5=S012；C6=S014；C7=S015。"),
        ("主推 K=2", f"{fmt(k2['groups'])}；组间工作量均衡 bal={k2['bal']:.4f}；资源缺口合计 {k2['gap_sum']} 件。"),
        ("主推 K=3", f"{fmt(k3['groups'])}；组间工作量均衡 bal={k3['bal']:.4f}；资源缺口合计 {k3['gap_sum']} 件。"),
        ("现有库存", "运输机 A4/B2/C2；共享电池 A6/B4/C4；中继无人机 2；中继能源组件 6。"),
        ("K=2 缺口(加购)", buy(k2)),
        ("K=3 缺口(加购)", buy(k3)),
        ("中继缺口原因", "结构性必然下界（K=2=1、K=3=2）：两架中继机覆盖几乎全部簇，通信保障关系不可拆分，任何 K≥2 划分都迫使至少一架复制到多组，中继需求 min ≥3(K=2)/≥4(K=3) > 库存 2；主推需求 4/6、缺口 2/4，超出下界部分可权衡，与算法/口径/充电/时序无关。"),
        ("B/C 型缺口原因", "B/C 型运输机各仅 2 架却跨 3~4 簇、B/C 型电池跨簇，一旦 C1、C2 拆到不同任务组即逐组翻倍需求。"),
        ("比较结论", "K=2 在组间均衡（0.0054 vs 0.2092）与资源缺口（8 vs 16 件）上均严格优于 K=3，主推 K=2；同时给出膝点、资源端作四维权衡对照。"),
    ]


# ================= Markdown 审计 =================
def audit_md(main):
    L = []
    def log(s=""): L.append(s)
    log("# 问题四 · 提交数据审计（峰值并发口径 · 最终）")
    log()
    log("> 数据源：问题三主推方案（冻结）。主口径 = 峰值并发（机/电池/中继机/组件 全部按完整占用区间最大重叠数）。")
    log()
    log("## 1. K=1 三口径自洽审计（口径仲裁）")
    log()
    log("| 口径 | 机A/B/C | 电池A/B/C | 中继机 | 组件 | 判定 |")
    log("|---|---:|---:|---:|---:|---|")
    k1 = [0] * N
    # 冻结 K=1：机 4/2/2、电池 6/4/4、中继机 2；组件最小所需 = 峰值并发 3（实际用过 4 个不同编号，允许复用后仅需 3）
    FROZEN = {"uav": {"A": 4, "B": 2, "C": 2}, "bat": {"A": 6, "B": 4, "C": 4}, "rel": 2, "mod": 3}
    for tag, fn in (("固定实体身份(A)", eval_fixed), ("峰值并发(B·截断)", eval_peak), ("峰值并发(主口径)★", eval_peak_full)):
        r = fn(k1)
        frozen_ok = (r["N_uav"] == FROZEN["uav"] and r["N_bat"] == FROZEN["bat"]
                     and r["N_rel"] == FROZEN["rel"] and r["N_mod"] == FROZEN["mod"])
        if tag.startswith("固定"):
            verdict = "=4（实际编号数，上界）" if r["N_mod"] == 4 else "✗"
        elif "截断" in tag:
            verdict = "=3（K=1 与主口径一致）" if r["N_mod"] == 3 else "✗"
        else:
            verdict = "✓ 自洽（主口径）" if frozen_ok else "✗"
        log(f"| {tag} | {r['N_uav']['A']}/{r['N_uav']['B']}/{r['N_uav']['C']} | "
            f"{r['N_bat']['A']}/{r['N_bat']['B']}/{r['N_bat']['C']} | {r['N_rel']} | {r['N_mod']} | {verdict} |")
    log()
    log("> 题目附录2 规定电池与中继能源组件「均作为独立能源资源记录 SOC」「可更换、充满后可再次投入任务」，")
    log("> 同一资源任务占用与充电时段不得重叠、不同资源可并行充电。故组件同属可复用资源，最小所需 = 完整占用区间并发峰值 = 3；")
    log("> 冻结 Q3 实际使用 4 个不同组件编号（M02/M04/M05/M06），是「实际使用数」而非「最小所需数」，二者不矛盾。")
    log("> 固定实体身份(A) 按不同实体编号计数 = 4，是跨组冗余复制的上界，非题目所求「所需数量」。")
    log("> 主口径取全资源峰值并发，且中继跨组完整复制（不拆服务窗），组件占用区间 = 机身占用开始 → 返航 → 充至100%。")
    log()
    for K in (2, 3):
        m = main[K]
        log(f"## {K}. 主推（均衡端）K={K}　bal={m['bmin']['bal']:.4f}　总缺口={m['bmin']['gap_sum']}")
        log()
        log("| 任务组 | 簇 | 服务区列表 | 机A | 机B | 机C | 电池A | 电池B | 电池C | 中继 | 组件 |")
        log("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        mf = eval_peak_full(_assign_of(m["bmin"]["groups"]), detail=True)
        for gi, p in enumerate(mf["per"], 1):
            log(f"| G{gi} | {','.join(p['clusters'])} | {','.join(p['areas'])} | "
                f"{p['uav']['A']} | {p['uav']['B']} | {p['uav']['C']} | "
                f"{p['bat']['A']} | {p['bat']['B']} | {p['bat']['C']} | {p['rel']} | {p['mod']} |")
        log()
        log(f"**合计**：机 {mf['N_uav']['A']}/{mf['N_uav']['B']}/{mf['N_uav']['C']}，"
            f"电池 {mf['N_bat']['A']}/{mf['N_bat']['B']}/{mf['N_bat']['C']}，"
            f"中继 {mf['N_rel']}，组件 {mf['N_mod']}。")
        g = mf["gap"]
        log(f"**缺口**：机 {g['uav']['A']}/{g['uav']['B']}/{g['uav']['C']}，"
            f"电池 {g['bat']['A']}/{g['bat']['B']}/{g['bat']['C']}，中继 {g['rel']}，组件 {g['mod']}。"
            f"**总缺口 = {mf['gap_sum']}**。加购：{buy(mf)}。")
        log()
        # 四维三代表点
        log(f"### 四维对比（K={K}）")
        log()
        log("| 代表点 | 分区 | 配置规模(机+电池+中继+组件) | 冗余 | 均衡 bal | 缺口 |")
        log("|---|---|---:|---:|---:|---:|")
        for tag, r in (("资源端(缺口最小)", m["gmin"]), ("膝点(折中)", m["knee"]), ("均衡端(主推)★", m["bmin"])):
            log(f"| {tag} | `{fmt(r['groups'])}` | {r['total']} "
                f"(机{r['uav_sum']}+电{r['bat_sum']}+中{r['N_rel']}+组{r['N_mod']}) | {r['red_sum']} | {r['bal']:.4f} | {r['gap_sum']} |")
        log()
    return "\n".join(L)


def main():
    main = solve()
    out_dir = Path(__file__).resolve().parent.parent
    (out_dir / "5_结果数据").mkdir(exist_ok=True)
    if TEMPLATE.is_file():
        (out_dir / "8_提交与数据").mkdir(exist_ok=True)
        xlsx = build_xlsx(main, out_dir / "8_提交与数据" / "结果提交_问题四.xlsx")
        print("WROTE", xlsx)
    print("partitions", {k: len(v["rows"]) for k, v in main.items()})
    # JSON
    js = {}
    for K in (2, 3):
        mf = eval_peak_full(_assign_of(main[K]["bmin"]["groups"]), detail=True)
        js[f"K{K}"] = {"partition": [g for g in main[K]["bmin"]["groups"]],
                       "bal": main[K]["bmin"]["bal"], "gap_sum": main[K]["bmin"]["gap_sum"],
                       "per_group": mf["per"],
                       "total": {"uav": mf["N_uav"], "bat": mf["N_bat"], "rel": mf["N_rel"], "mod": mf["N_mod"]},
                       "gap": mf["gap"]}
    with io.open(out_dir / "5_结果数据" / "问题四_主推_逐组资源.json", "w", encoding="utf-8") as f:
        json.dump(js, f, ensure_ascii=False, indent=2)
    # 全前沿 dump（峰值并发口径，供文档复核）
    front_js = {}
    for K in (2, 3):
        fr = main[K]["front"]
        front_js[f"K{K}"] = {
            "前沿点数": len(fr),
            "膝点": {"gap": main[K]["knee"]["gap_sum"], "bal": round(main[K]["knee"]["bal"], 6),
                     "分区": fmt(main[K]["knee"]["groups"])},
            "边际率": [{"段": f"{fr[i-1]['gap_sum']}→{fr[i]['gap_sum']}",
                        "Δbal": round(fr[i]["bal"] - fr[i - 1]["bal"], 6),
                        "Δgap": fr[i]["gap_sum"] - fr[i - 1]["gap_sum"]}
                       for i in range(1, len(fr))],
            "前沿": [{"gap": r["gap_sum"], "bal": round(r["bal"], 6),
                      "分区": fmt(r["groups"]),
                      "机": f"{r['N_uav']['A']}/{r['N_uav']['B']}/{r['N_uav']['C']}",
                      "电池": f"{r['N_bat']['A']}/{r['N_bat']['B']}/{r['N_bat']['C']}",
                      "中继": r["N_rel"], "组件": r["N_mod"],
                      "total": r["total"], "red": r["red_sum"]} for r in fr],
        }
    with io.open(out_dir / "5_结果数据" / "_前沿_峰值并发.json", "w", encoding="utf-8") as f:
        json.dump(front_js, f, ensure_ascii=False, indent=2)
    # 审计 md
    with io.open(out_dir / "5_结果数据" / "问题四_提交数据审计.md", "w", encoding="utf-8-sig") as f:
        f.write(audit_md(main))
    print("WROTE", out_dir / "5_结果数据" / "问题四_主推_逐组资源.json")
    print("WROTE", out_dir / "5_结果数据" / "_前沿_峰值并发.json")
    print("WROTE", out_dir / "5_结果数据" / "问题四_提交数据审计.md")
    print(audit_md(main))


if __name__ == "__main__":
    main()
