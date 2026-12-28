"""节点自身异常类型。"""

from __future__ import annotations


class CrossBenchError(RuntimeError):
    """跨基准评测节点错误基类。"""


class ConfigError(CrossBenchError):
    """配置文件不合法。"""


class EvaluationError(ConfigError):
    """评估观测或评估设计不合法。"""


class SkillInfoError(CrossBenchError):
    """skill 制品元数据缺失或与硬编码范式不一致。"""


class UnsupportedParadigmError(CrossBenchError):
    """skill profile 的 Tool 面不是本框架直接拉取所支持的范式。"""
