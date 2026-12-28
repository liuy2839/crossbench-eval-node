"""Dora 对接入口：CLI、离线自检与事件循环（``python -m crossbench_eval dora``）。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Callable, Sequence

from ..config import load_config
from ..errors import CrossBenchError
from ..server import _NodeService
from .config import DEFAULT_CONFIG, TOOL_OPERATIONS, DoraNodeConfig
from .messages import TOOL_ENDPOINT_PROTOCOL, ToolProtocolError, encode_envelope
from .runtime import CrossbenchToolRuntime


def _print_log(message: str) -> None:
    print(message, flush=True)


def build_service(
    config: DoraNodeConfig,
    *,
    client_factory: Any = None,
    log: Callable[[str], None] = _print_log,
) -> _NodeService:
    """用同一份 YAML 的核心配置构造与 HTTP 服务共享的节点服务层。"""
    core_config = load_config(config.core_config)
    log(
        f"[crossbench-dora] core config: benchmarks={list(core_config.benchmarks)} "
        f"cases={len(core_config.cases)} output_dir={core_config.run.output_dir}"
    )
    return _NodeService(core_config, client_factory=client_factory, log=log)


def check_config(config: DoraNodeConfig) -> dict[str, Any]:
    """离线自检：校验 Dora 配置 + 核心配置结构，不连接评测节点/不访问网络。

    核心配置的 skill 根目录可能只在部署机上存在，因此这里用
    ``check_skill_roots=False`` 做结构校验；目录缺失只在 ``warnings`` 中提示，
    真正 run 时仍由核心加载器严格校验。
    """
    core = load_config(config.core_config, check_skill_roots=False)
    benchmarks: dict[str, Any] = {}
    warnings: list[str] = []
    for name, bench in core.benchmarks.items():
        present = bench.skill_root.is_dir()
        benchmarks[name] = {
            "profile": bench.profile,
            "skill_root": str(bench.skill_root),
            "skill_root_exists": present,
            "gateway_url": bench.gateway_url,
        }
        if not present:
            warnings.append(
                f"benchmarks.{name}.skill_root 目录不存在: {bench.skill_root} "
                "（运行前需解包对应评测 skill 制品或修改配置）"
            )
    operations = [
        config.operations[name].as_descriptor() for name in TOOL_OPERATIONS
    ]
    return {
        "node": "crossbench-eval-node",
        "endpoint_id": config.endpoint_id,
        "valid": True,
        "core_config": str(config.core_config),
        "core_config_valid": True,
        "tool_protocol": TOOL_ENDPOINT_PROTOCOL,
        "operations": operations,
        "inputs": {
            "tick": config.inputs.tick,
            "tool_in": config.inputs.tool_in,
        },
        "outputs": {
            "tool_out": config.outputs.tool_out,
        },
        "runtime": {
            "registration_interval_ms": config.runtime.registration_interval_ms,
            "max_retained_invocations": config.runtime.max_retained_invocations,
        },
        "benchmarks": benchmarks,
        "cases": [case.case_id for case in core.cases],
        "output_dir": str(core.run.output_dir),
        "warnings": warnings,
    }


def run_node(
    config: DoraNodeConfig,
    *,
    node: Any = None,
    service: Any = None,
    log: Callable[[str], None] = _print_log,
    clock: Callable[[], float] | None = None,
    client_factory: Any = None,
) -> int:
    """运行 Dora 事件循环；``node`` / ``service`` 可注入以便单测。"""
    if service is None:
        service = build_service(config, client_factory=client_factory, log=log)
    if node is None:
        from dora import Node

        node = Node()

    output_port = config.outputs.tool_out

    def emit_envelope(envelope: Any) -> None:
        node.send_output(output_port, encode_envelope(envelope), {})

    runtime_kwargs: dict[str, Any] = {"log": log}
    if clock is not None:
        runtime_kwargs["clock"] = clock
    runtime = CrossbenchToolRuntime(config, service, emit=emit_envelope, **runtime_kwargs)

    rc = 0
    try:
        for event in node:
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "STOP":
                break
            if kind == "ERROR":
                log("[crossbench-dora] Dora transport reported an error")
                rc = 1
                break
            if kind != "INPUT":
                continue
            port = event.get("id")
            if port == config.inputs.tool_in:
                try:
                    runtime.handle_input(event.get("value"))
                except Exception as exc:  # noqa: BLE001 - 单条非法载荷载不能打死事件循环
                    log(
                        "[crossbench-dora] input handling failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
            elif port != config.inputs.tick:
                log(f"[crossbench-dora] ignore input port={port}")
            runtime.tick()
            try:
                runtime.flush()
            except Exception as exc:  # noqa: BLE001 - 发送失败按传输错误退出
                log(
                    "[crossbench-dora] failed to send output: "
                    f"{type(exc).__name__}: {exc}"
                )
                rc = 1
                break
    finally:
        runtime.close()
    return rc


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="crossbench-eval dora",
        description="跨基准评测节点的 Dora / PAOS Forge ToolEndpoint provider",
    )
    parser.add_argument(
        "--config",
        "-c",
        default=os.environ.get("CROSSBENCH_CONFIG") or str(DEFAULT_CONFIG),
        help=(
            "跨基准评测 YAML（默认 configs/crossbench.yaml，Dora 选项在其中的 dora: 段）"
        ),
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="离线校验配置，不连接 Dora / 不访问评测节点",
    )
    args = parser.parse_args(argv)
    try:
        config = DoraNodeConfig.load(args.config)
        if args.check_config:
            print(json.dumps(check_config(config), ensure_ascii=False, indent=2))
            return 0
        return run_node(config, log=_print_log)
    except (ValueError, OSError, ImportError, ToolProtocolError, CrossBenchError) as exc:
        print(
            f"Crossbench Dora startup failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
