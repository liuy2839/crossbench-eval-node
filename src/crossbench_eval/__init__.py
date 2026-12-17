"""跨基准评测节点（CrossBench Eval Node）。

只做一件事：把每个 case 按 skill 信息流同时送进 RoboDojo / RoboTwin / LIBERO
三个评测节点的 Gateway Tool API，拉回原始评测结果并落盘。不包含三个节点源码，
不做结果口径统一。
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
