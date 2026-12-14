"""Replay archived Q2/Q3 plans and recompute Q1/Q4 from the contest inputs."""
from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
Q3 = Path("Q3/results/主推方案_最终复核_A_K23_7692_632.json")


def load(path):
    return (HERE / path).read_text(encoding="utf-8-sig")


def check(name, condition):
    if not condition:
        raise SystemExit(f"Failed check: {name}")
    print(f"OK  {name}", flush=True)


def run(*args):
    subprocess.run([sys.executable, "-X", "utf8", *args], cwd=HERE, check=True)


def main():
    if not (HERE / "D题/数据").is_dir():
        sys.exit("请按 README 放置 D 题原始数据。若只复现分区，可直接运行 Q4/code/q4_solver.py。")
    run("Q1/code/run_q1.py")
    q1 = json.loads(load("Q1/output/Q1_独立核验.json"))
    check("Q1", q1["passed"] and q1["n_sorties"] == 18 and q1["n_unique_boxes"] == 80
          and math.isclose(q1["energy_kwh"], 59.13042327, abs_tol=1e-6))

    run("Q2/code/verify_saved_schedules.py")
    rows = json.loads(load("Q2/8_提交与数据/逐文件独立复核.json"))["groups"]["最终交付"]
    check("Q2 archives", len(rows) == 33 and all(row["pass"] for row in rows))
    adopted = next(r["summary"] for r in rows if r["file"].endswith("最终方案_优化_最快M6222_K23.json"))
    check("Q2 adopted plan", adopted["n_boxes"] == 80 and adopted["K_sorties"] == 23
          and adopted["L_soft_weighted_tardiness"] == 0
          and math.isclose(adopted["M_makespan_s"], 6221.693105, abs_tol=1e-5)
          and math.isclose(adopted["E_energy_kwh"], 70.849140, abs_tol=1e-5))

    run("Q3/src/audit.py", Q3)
    run("Q3/src/continuous_cert.py", Q3)
    audit = json.loads(load(Q3.with_name(Q3.stem + "_audit.json")))
    cert = json.loads(load(Q3.with_name(Q3.stem + "_continuous_cert.json")))
    check("Q3 transport and relay", audit["pass_sampled"] and audit["transport"]["n_boxes"] == 80
          and audit["transport"]["n_transport_sorties"] == 23 and audit["relay"]["n_sorties"] == 4
          and math.isclose(audit["joint_makespan_s"], 7692.631786, abs_tol=1e-5)
          and math.isclose(audit["total_energy_kwh"], 73.885905, abs_tol=1e-5))
    check("Q3 continuous coverage", cert["pass"] and cert["unresolved_count"] == 0
          and cert["transport_phase_segments"] == 197 and cert["interval_checks"] == 538)

    run("Q4/code/q4_solver.py")
    q4 = json.loads(load("Q4/5_结果数据/问题四_主推_逐组资源.json"))
    check("Q4 allocations", q4 == json.loads(load("../results/问题四_主推_逐组资源.json")))
    print("Q1 to Q4 verified.")


if __name__ == "__main__":
    main()
