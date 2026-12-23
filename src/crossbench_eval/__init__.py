"""跨基准评测节点（CrossBench Eval Node）。

只做一件事：把每个 case 发给该组绑定的评测节点的 Gateway Tool API，拉回原始评测结果并落盘。不包含三个节点源码，
按 Case 组汇总原生评测结果。
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
