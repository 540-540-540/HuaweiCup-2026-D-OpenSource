# 山区洪涝灾害下无人机运输与通信协同优化

**Joint UAV Delivery and Communication Scheduling for Mountain Flood Relief**

“华为杯”第二十三届中国研究生数学建模竞赛（2026）D 题 · 国家二等奖

[阅读匿名论文（PDF，96 页）](paper/HuaweiCup2026-D.pdf)　·　[查看排程与交付记录](code/Q3/results/)　·　[核验入口](code/verify.py)　·　[分区求解器](code/Q4/code/q4_solver.py)

镇龙乡的 15 个服务区需要接收 80 箱不可拆分的物资。运输机要在山地安全飞行，按时交付，还要在地形遮挡直连信号时保持通信。联合调度方案安排了 **23 个运输架次和 4 个中继架次**。在题设模型下，80 箱都按时交付，最紧的硬时限仍有 **182.006 秒**余量。

## 四个问题如何衔接

```mermaid
flowchart TD
    A["服务区、货箱、机型与数字高程模型"] --> B["航段几何、时间与载荷能耗"]
    B --> C["Q1 单点整箱组批"]
    B --> D["Q2 多点串飞与共享电池排程"]
    D --> E["Q3 运输路线与中继服务窗口"]
    F["地形遮挡与双向链路预算"] --> E
    E --> G["连续区间核验"]
    G --> H["Q4 任务簇分区与资源配置"]
```

| 问题 | 求解与校验 | 主要结果 |
| --- | --- | --- |
| [Q1 单点运输](code/Q1/code/q1_solver.py) | 对最大载荷做二分搜索，以剩余整箱数为动态规划状态，按架次、能耗和时间合并非支配标签 | 18 架次达到该设定的下界，耗电 59.130 kWh |
| [Q2 多点运输](code/Q2/code/optimize_energy.py) | 邻域搜索与模拟退火调整货箱和路线，内层按机体、电池分别释放的时间排程，逐箱回算交接时刻 | 23 架次，6221.69 秒，70.849 kWh。相对 24 架次加权基线，完工时间缩短 13.35%，能耗增加 1.20% |
| [Q3 通信保障](code/Q3/src/solve.py) | 外层改变运输结构，内层用 OR-Tools CP-SAT 在候选位置和时间网格上安排中继，再按 DEM 像元穿越与双向链路门限做[连续核验](code/Q3/src/continuous_cert.py) | 联合完工时间 7692.63 秒，耗电 73.886 kWh。197 个轨迹阶段共 538 次区间判定，未决区间为 0 |
| [Q4 任务分区](code/Q4/code/q4_solver.py) | 固定 Q3 排程，将同架次访问的服务区归并为 7 簇，枚举 364 个合法分区。扫描占用区间计算并发峰值，按工作量和资源缺口筛选 Pareto 前沿 | 两组方案各 40 箱，三项工作量变异系数的均值为 0.005413，需增配 8 件资源 |

四问采用的约束不同。Q2 的基线比较限于多点运输场景。Q3 的结论依赖题设装备参数、最近邻高程模型和传播模型，时间网格上的可行性还需经过连续核验。Q2 和 Q3 均未证明全局最优。

## 复现

### 仅用仓库中的文件重算 Q4

在仓库根目录执行以下命令。Python 3.11 的标准库即可读取 Q3 存档中的运输、中继、逐箱交付、通信阶段四张 CSV 表。

```bash
python -X utf8 code/Q4/code/q4_solver.py
```

程序将分别枚举 63 个两组分区和 301 个三组分区，在 `code/Q4/5_结果数据/` 输出 JSON 与 Markdown。可与[存档的逐组配置](results/问题四_主推_逐组资源.json)对照。若另行提供 `code/D题/结果提交模板.xlsx`，程序还会用 openpyxl 填写问题四工作表。

### 使用赛题数据核验四问

原始工作簿和地形栅格未随仓库分发。请从获准使用的 D 题附件中保留下列目录结构。表名和文件名需与原附件一致。

```text
code/D题/数据/
├── 无人机应急物资运输基础数据/
│   ├── 调度中心与服务区.xlsx
│   ├── 运输无人机数据.xlsx
│   ├── 物资需求与配送时限.xlsx
│   ├── 中继无人机数据.xlsx
│   └── 通信链路参数.xlsx
└── 镇龙乡地理空间数据/镇龙乡及周边地理数据/数字高程模型数据（DEM）/
    └── 镇龙乡及周边30米DEM.tif
```

在独立 Python 环境中执行以下命令。

```bash
python -m pip install -r code/requirements.txt
python -X utf8 code/verify.py
```

核验使用 Python 3.11.16、NumPy 2.4.6、openpyxl 3.1.5、Pillow 12.3.0、OR-Tools 9.15.6755 和 Shapely 2.1.2。程序依次进行以下检查，失败时以非零状态退出。

1. 从原始附件重算 Q1，并独立核对[货箱唯一性与能耗](results/Q1_独立核验.json)。
2. 回算 [33 份 Q2 存档](code/Q2/5_结果数据/)，检查载重、时限、设备占用和交付时间。[论文采用方案](code/Q2/5_结果数据/最终方案_优化_最快M6222_K23.json)和[加权基线](code/Q2/5_结果数据/最终方案_时间加权_K24_soc20.json)可直接比较。
3. 对 Q3 采用方案进行[物理约束与一秒采样回放](results/主推方案_最终复核_A_K23_7692_632_audit.json)和[连续区间核验](results/主推方案_最终复核_A_K23_7692_632_continuous_cert.json)。本地回放检查了 35,175 个轨迹采样点，未发现未覆盖点，四条中继回传链路均通过区间检查。
4. 重算 Q4，用存档比对两组和三组的配置明细。成功时末行输出 `Q1 to Q4 verified.`。

Q2 与 Q3 的回放检验已有方案。若要探索新的候选，可从 [Q2 能耗搜索](code/Q2/code/optimize_energy.py)和 [Q3 联合搜索](code/Q3/src/joint_search.py)开始。下例会分别执行一次迭代和一次限时的固定运输结构排程。不同种子、时间上限和并发数会影响新方案，限时求解也可能没有可行解。

```bash
python -X utf8 code/Q2/code/optimize_energy.py --mode lam --lam 0 --iters 1 --seed 1
python -X utf8 code/Q3/src/solve.py --base a_k23 --sites legacy --allow-shift --seconds 35 --workers 4
```

## 论文与代码

- [论文 PDF](paper/HuaweiCup2026-D.pdf)保留参赛稿的标题页、正文、附录和工具使用说明，已移除含个人信息的单独封面。正文页码从 1 开始。
- [LaTeX 入口](paper/main.tex)引用 20 个章节文件和 34 个图件。附录 B 的 16 段代码直接读取相邻 `code/` 目录中的对应行。请保留这两个目录的相对位置。
- [核验存档](results/)单独保留。公开版统一了数据路径，Q3 直接复用 Q2 的运输方案，Q4 直接读取 Q3 表格。保留原始求解和回放逻辑，去掉了依赖赛中临时目录的入口。

在 Windows 与 TeX Live 2026 下可用 XeLaTeX 编译。不同系统的中文字体可能影响分页。

```bash
cd paper
latexmk -xelatex -interaction=nonstopmode -halt-on-error main.tex
```

## 使用范围

[MIT 许可](LICENSE)仅适用于 `code/` 下由本项目作者有权授权的原创 Python 代码。论文、图件、结果数据及第三方资源不在此许可范围内。`paper/gmcmthesis.cls` 保留了原模板关于 LaTeXStudio、andy123t 与字体适配代码来源的说明。引用研究结论时请注明竞赛届次、题号与论文题目。
