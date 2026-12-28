"""Dora / PAOS 对接配置：读取跨基准评测 YAML 中的 ``dora:`` 段。

核心节点配置（benchmarks / run / cases）与 Dora 配置共用同一份 YAML，核心
``load_config`` 忽略 ``dora:`` 段。本节点作为 Forge ToolEndpoint provider 接入
PAOS Gateway：一个逻辑 endpoint 暴露 describe / run / report 三个操作，
经 ``tool_in`` / ``tool_out`` 两个 Dora 端口交换 ToolMessage。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CONFIG = REPO_ROOT / "configs" / "crossbench.yaml"

TOOL_OPERATIONS: dict[str, str] = {
    "describe": "query",
    "run": "session",
    "report": "query",
}
DEFAULT_MAX_CONCURRENCY: dict[str, int] = {
    "describe": 4,
    "run": 1,
    "report": 4,
}
DEFAULT_ENDPOINT_ID = "crossbench.controller"
DEFAULT_REGISTRATION_INTERVAL_MS = 1000
DEFAULT_MAX_RETAINED_INVOCATIONS = 64


def _mapping(raw: Any, key: str) -> dict[str, Any]:
    value = raw.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{key} 必须是 mapping")
    return value


def _check_unknown(data: Mapping[str, Any], allowed: tuple[str, ...], where: str) -> None:
    extra = sorted(set(data) - set(allowed))
    if extra:
        raise ValueError(f"{where} 含未知字段: {extra}")


def _nonempty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串")
    return value


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} 必须是正整数，收到 {value!r}")
    return value


@dataclass(frozen=True)
class OperationConfig:
    """一个 ToolEndpoint operation 的描述（语义与能力标记按协议由操作名固定）。"""

    name: str
    semantics: str
    max_concurrency: int = 1
    cancellable: bool = False
    stoppable: bool = False
    status_supported: bool = False

    def __post_init__(self) -> None:
        if self.name not in TOOL_OPERATIONS:
            raise ValueError(f"不支持的 operation: {self.name!r}")
        expected_semantics = TOOL_OPERATIONS[self.name]
        if self.semantics != expected_semantics:
            raise ValueError(
                f"operation {self.name!r} 的 semantics 必须是 {expected_semantics!r}"
            )
        expected_flags = {
            "describe": (False, False, False),
            "report": (False, False, False),
            "run": (False, True, True),
        }[self.name]
        actual_flags = (self.cancellable, self.stoppable, self.status_supported)
        if actual_flags != expected_flags:
            raise ValueError(
                f"operation {self.name!r} 的能力标记必须是 "
                f"cancellable/stoppable/status_supported={expected_flags}"
            )
        _positive_int(self.max_concurrency, f"operations.{self.name}.max_concurrency")

    def as_descriptor(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "semantics": self.semantics,
            "cancellable": self.cancellable,
            "stoppable": self.stoppable,
            "status_supported": self.status_supported,
            "max_concurrency": self.max_concurrency,
        }


def build_operations(overrides: Mapping[str, Any] | None = None) -> dict[str, OperationConfig]:
    raw = overrides or {}
    if not isinstance(raw, Mapping):
        raise ValueError("operations 必须是 mapping")
    _check_unknown(raw, tuple(TOOL_OPERATIONS), "operations")
    operations: dict[str, OperationConfig] = {}
    for name, semantics in TOOL_OPERATIONS.items():
        entry = raw.get(name)
        if entry is None:
            entry = {}
        if not isinstance(entry, Mapping):
            raise ValueError(f"operations.{name} 必须是 mapping")
        _check_unknown(entry, ("max_concurrency",), f"operations.{name}")
        max_concurrency = _positive_int(
            entry.get("max_concurrency", DEFAULT_MAX_CONCURRENCY[name]),
            f"operations.{name}.max_concurrency",
        )
        operations[name] = OperationConfig(
            name=name,
            semantics=semantics,
            max_concurrency=max_concurrency,
            cancellable=False,
            stoppable=semantics == "session",
            status_supported=semantics == "session",
        )
    return operations


@dataclass(frozen=True)
class InputsConfig:
    tick: str = "tick"
    tool_in: str = "tool_in"

    def __post_init__(self) -> None:
        _nonempty_str(self.tick, "inputs.tick")
        _nonempty_str(self.tool_in, "inputs.tool_in")
        if self.tick == self.tool_in:
            raise ValueError(f"输入端口名重复: {self.tick!r}")


@dataclass(frozen=True)
class OutputsConfig:
    tool_out: str = "tool_out"

    def __post_init__(self) -> None:
        _nonempty_str(self.tool_out, "outputs.tool_out")


@dataclass(frozen=True)
class RuntimeConfig:
    registration_interval_ms: int = DEFAULT_REGISTRATION_INTERVAL_MS
    max_retained_invocations: int = DEFAULT_MAX_RETAINED_INVOCATIONS

    def __post_init__(self) -> None:
        _positive_int(self.registration_interval_ms, "runtime.registration_interval_ms")
        _positive_int(self.max_retained_invocations, "runtime.max_retained_invocations")


@dataclass(frozen=True)
class DoraNodeConfig:
    endpoint_id: str = DEFAULT_ENDPOINT_ID
    operations: dict[str, OperationConfig] = field(
        default_factory=lambda: build_operations()
    )
    inputs: InputsConfig = field(default_factory=InputsConfig)
    outputs: OutputsConfig = field(default_factory=OutputsConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    core_config: Path = field(default_factory=lambda: DEFAULT_CONFIG)
    source_path: Path | None = None

    def __post_init__(self) -> None:
        _nonempty_str(self.endpoint_id, "node.endpoint_id")
        if not isinstance(self.operations, dict):
            raise ValueError("operations 必须是 mapping")
        if set(self.operations) != set(TOOL_OPERATIONS):
            raise ValueError(
                f"operations 必须且只能包含 {sorted(TOOL_OPERATIONS)}，"
                f"收到 {sorted(self.operations)}"
            )
        for name, operation in self.operations.items():
            if not isinstance(operation, OperationConfig):
                raise ValueError(f"operations.{name} 必须是 OperationConfig")
            if operation.name != name or operation.semantics != TOOL_OPERATIONS[name]:
                raise ValueError(f"operations.{name} 与操作名不匹配")
        object.__setattr__(self, "core_config", Path(self.core_config).expanduser())

    def descriptor_payload(self) -> dict[str, Any]:
        from .messages import TOOL_ENDPOINT_PROTOCOL

        return {
            "descriptor": {
                "protocol_version": TOOL_ENDPOINT_PROTOCOL,
                "endpoint_id": self.endpoint_id,
                "operations": [
                    self.operations[name].as_descriptor() for name in TOOL_OPERATIONS
                ],
            }
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Any,
        *,
        base_dir: Path | str = REPO_ROOT,
        core_config: str | Path | None = None,
        source_path: Path | None = None,
    ) -> "DoraNodeConfig":
        if not isinstance(raw, dict):
            raise ValueError("dora 配置必须是 mapping")
        _check_unknown(raw, ("node", "operations", "inputs", "outputs", "runtime"), "dora")
        node_raw = _mapping(raw, "node")
        _check_unknown(node_raw, ("endpoint_id",), "dora.node")
        inputs_raw = _mapping(raw, "inputs")
        _check_unknown(inputs_raw, ("tick", "tool_in"), "inputs")
        outputs_raw = _mapping(raw, "outputs")
        _check_unknown(outputs_raw, ("tool_out",), "outputs")
        runtime_raw = _mapping(raw, "runtime")
        _check_unknown(
            runtime_raw,
            ("registration_interval_ms", "max_retained_invocations"),
            "runtime",
        )

        if core_config is not None:
            core_path = Path(core_config).expanduser()
            if not core_path.is_absolute():
                core_path = (Path(base_dir) / core_path).resolve()
        else:
            core_path = DEFAULT_CONFIG

        return cls(
            endpoint_id=_nonempty_str(
                node_raw.get("endpoint_id", DEFAULT_ENDPOINT_ID), "dora.node.endpoint_id"
            ),
            operations=build_operations(raw.get("operations")),
            inputs=InputsConfig(
                tick=_nonempty_str(
                    inputs_raw.get("tick", InputsConfig.tick), "inputs.tick"
                ),
                tool_in=_nonempty_str(
                    inputs_raw.get("tool_in", InputsConfig.tool_in), "inputs.tool_in"
                ),
            ),
            outputs=OutputsConfig(
                tool_out=_nonempty_str(
                    outputs_raw.get("tool_out", OutputsConfig.tool_out), "outputs.tool_out"
                )
            ),
            runtime=RuntimeConfig(
                registration_interval_ms=_positive_int(
                    runtime_raw.get(
                        "registration_interval_ms", DEFAULT_REGISTRATION_INTERVAL_MS
                    ),
                    "runtime.registration_interval_ms",
                ),
                max_retained_invocations=_positive_int(
                    runtime_raw.get(
                        "max_retained_invocations", DEFAULT_MAX_RETAINED_INVOCATIONS
                    ),
                    "runtime.max_retained_invocations",
                ),
            ),
            core_config=core_path,
            source_path=source_path,
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> "DoraNodeConfig":
        """从跨基准评测 YAML（默认 ``configs/crossbench.yaml``）读取 ``dora:`` 段。"""
        config_path = Path(
            path or os.environ.get("CROSSBENCH_CONFIG") or DEFAULT_CONFIG
        ).expanduser().resolve()
        if not config_path.is_file():
            raise FileNotFoundError(f"配置文件不存在：{config_path}")
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError(f"{config_path}: 顶层必须是 mapping")
        dora_raw = data.get("dora") or {}
        if not isinstance(dora_raw, dict):
            raise ValueError(f"{config_path}: dora 必须是 mapping")
        config = cls.from_mapping(
            dora_raw,
            base_dir=config_path.parent,
            core_config=config_path,
            source_path=config_path,
        )
        return config

    def summary(self) -> str:
        return (
            f"endpoint={self.endpoint_id} core_config={self.core_config.name} "
            f"inputs={self.inputs.tick}+{self.inputs.tool_in} "
            f"outputs={self.outputs.tool_out}"
        )


__all__ = [
    "DEFAULT_CONFIG",
    "DEFAULT_ENDPOINT_ID",
    "DEFAULT_MAX_CONCURRENCY",
    "DEFAULT_MAX_RETAINED_INVOCATIONS",
    "DEFAULT_REGISTRATION_INTERVAL_MS",
    "DoraNodeConfig",
    "InputsConfig",
    "OperationConfig",
    "OutputsConfig",
    "RuntimeConfig",
    "TOOL_OPERATIONS",
    "build_operations",
]
