"""跨基准评测节点（CrossBench Eval Node）。

把每个 case 发给该组绑定的评测节点（RoboDojo / RoboTwin / LIBERO）的 Gateway Tool API，
拉回原始评测结果并落盘，按 Case 组汇总原生评测结果；并可按自进化经验跨任务泛化评估
体系处理观测（S_logic / ZTG / ΔAUC / FPG / FT / EEG / 共同区间加速 / LTG 及矩阵），
返回逐任务对指标与总的效果评估。不包含三个节点源码。

也提供 Dora / PAOS 对接层（``crossbench_eval.dora``）：作为 Forge ToolEndpoint
provider 注册到 PAOS Gateway，一个 ``crossbench.controller`` endpoint 暴露
describe / run / report 三个操作（``python -m crossbench_eval dora``）。
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
