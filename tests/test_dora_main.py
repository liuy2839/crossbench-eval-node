"""Dora 入口测试：FakeNode 事件循环 + 真实 _NodeService（fake Gateway）。"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator

import pytest

from conftest import write_config
from crossbench_eval.dora.config import DoraNodeConfig
from crossbench_eval.dora.main import build_service, run_node
from crossbench_eval.dora.messages import ToolEnvelope, encode_envelope, parse_envelope
from dora_helpers import control_request, invoke_request, result_request, status_request


EVAL_OBSERVATIONS = [
    {"target": "B1", "role": "cold", "t": 0.0, "success_rate": 0.0},
    {"target": "B1", "role": "cold", "t": 1.0, "success_rate": 0.25},
    {"target": "B1", "role": "matched", "source": "A1", "t": 0.0, "success_rate": 0.15},
    {"target": "B1", "role": "matched", "source": "A1", "t": 1.0, "success_rate": 0.55},
]


class FakeNode:
    """按生成器逐个产出事件；send_output 记录 (port, ToolEnvelope)。"""

    def __init__(self, factory: Callable[["FakeNode"], Iterator[dict[str, Any]]]) -> None:
        self.outputs: list[tuple[str, ToolEnvelope]] = []
        self._factory = factory

    def __iter__(self) -> Iterator[dict[str, Any]]:
        yield from self._factory(self)

    def send_output(self, port: str, value: Any, metadata: dict[str, Any] | None = None) -> None:
        assert metadata == {}
        self.outputs.append((port, parse_envelope(value)))


def wait_for_output(
    node: FakeNode,
    predicate: Callable[[ToolEnvelope], bool],
    *,
    timeout: float = 5.0,
) -> Iterator[dict[str, Any]]:
    """在事件生成器里等待 Dora 输出：没有就持续发 tick 让主循环 flush。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for _port, envelope in node.outputs:
            if predicate(envelope):
                return envelope  # type: ignore[misc]
        yield {"type": "INPUT", "id": "tick", "value": None}
        time.sleep(0.005)
    raise AssertionError(
        f"timed out waiting for output; saw {[e.message_type for _p, e in node.outputs]}"
    )


def test_run_node_end_to_end_describe_report_and_run(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    config = DoraNodeConfig.load(path)
    state: dict[str, Any] = {}

    def events(node: FakeNode) -> Iterator[dict[str, Any]]:
        yield {"type": "INPUT", "id": "tick", "value": None}
        registration = yield from wait_for_output(
            node, lambda env: env.message_type == "endpoint.register"
        )
        state["registration"] = registration
        instance = registration.endpoint_instance_id

        describe = invoke_request(
            endpoint_id=config.endpoint_id,
            instance_id=instance,
            operation="describe",
            invocation_id="inv-desc",
            attempt_id="att-desc",
            request_id="req-desc",
            arguments={},
        )
        yield {"type": "INPUT", "id": config.inputs.tool_in, "value": encode_envelope(describe)}
        state["describe"] = yield from wait_for_output(
            node,
            lambda env: env.message_type == "tool.invoke.response"
            and env.request_id == "req-desc",
        )

        report = invoke_request(
            endpoint_id=config.endpoint_id,
            instance_id=instance,
            operation="report",
            invocation_id="inv-report",
            attempt_id="att-report",
            request_id="req-report",
            arguments={"observations": EVAL_OBSERVATIONS},
        )
        yield {"type": "INPUT", "id": config.inputs.tool_in, "value": encode_envelope(report)}
        state["report"] = yield from wait_for_output(
            node,
            lambda env: env.message_type == "tool.invoke.response"
            and env.request_id == "req-report",
        )

        run_req = invoke_request(
            endpoint_id=config.endpoint_id,
            instance_id=instance,
            operation="run",
            invocation_id="inv-run",
            attempt_id="att-run",
            request_id="req-run",
            arguments={"case_ids": ["case_001"]},
        )
        yield {"type": "INPUT", "id": config.inputs.tool_in, "value": encode_envelope(run_req)}
        state["accepted"] = yield from wait_for_output(
            node,
            lambda env: env.message_type == "tool.invoke.response"
            and env.request_id == "req-run",
        )

        status_seq = 0
        final_status = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            status_seq += 1
            request_id = f"req-status-{status_seq}"
            status_req = status_request(
                endpoint_id=config.endpoint_id,
                instance_id=instance,
                operation="run",
                invocation_id="inv-run",
                attempt_id="att-run",
                request_id=request_id,
            )
            yield {
                "type": "INPUT",
                "id": config.inputs.tool_in,
                "value": encode_envelope(status_req),
            }
            status_resp = yield from wait_for_output(
                node,
                lambda env, rid=request_id: env.message_type == "tool.status.response"
                and env.request_id == rid,
            )
            phase = status_resp.payload["status"]["phase"]
            if phase in ("completed", "failed", "stopped"):
                final_status = status_resp
                break
            yield {"type": "INPUT", "id": "tick", "value": None}
            time.sleep(0.02)
        state["status"] = final_status

        result_req = result_request(
            endpoint_id=config.endpoint_id,
            instance_id=instance,
            operation="run",
            invocation_id="inv-run",
            attempt_id="att-run",
            request_id="req-result",
        )
        yield {"type": "INPUT", "id": config.inputs.tool_in, "value": encode_envelope(result_req)}
        state["result"] = yield from wait_for_output(
            node,
            lambda env: env.message_type == "tool.result.response"
            and env.request_id == "req-result",
        )
        yield {"type": "STOP"}

    logs: list[str] = []
    node = FakeNode(events)
    rc = run_node(
        config,
        node=node,
        service=None,
        log=logs.append,
        client_factory=gateway_factory,
    )
    assert rc == 0
    assert {port for port, _env in node.outputs} == {"tool_out"}

    registration = state["registration"]
    assert registration.endpoint_id == config.endpoint_id
    descriptor = registration.payload["descriptor"]
    assert descriptor["endpoint_id"] == config.endpoint_id
    assert [op["name"] for op in descriptor["operations"]] == ["describe", "run", "report"]

    describe = state["describe"]
    assert describe.payload["outcome"] == "completed"
    describe_result = describe.payload["result"]
    assert describe_result["status"] == "succeeded"
    benchmarks = describe_result["outputs"]["benchmarks"]
    assert set(benchmarks) == {"robodojo", "robotwin", "libero"}
    assert benchmarks["robodojo"]["capabilities"]["benchmark"] == "robodojo"
    assert "error" not in benchmarks["robodojo"]

    report = state["report"].payload["result"]
    assert report["status"] == "succeeded"
    report_outputs = report["outputs"]
    assert report_outputs["overall"]["pair_count"] == 1
    assert report_outputs["pairs"][0]["delta_auc"] == pytest.approx(0.225)

    accepted = state["accepted"]
    assert accepted.payload["outcome"] == "accepted"
    run_id = accepted.payload["accepted"]["details"]["run_id"]
    assert isinstance(run_id, str) and run_id

    final_status = state["status"]
    assert final_status is not None
    assert final_status.payload["status"]["phase"] == "completed"
    assert final_status.payload["status"]["details"] == {"run_id": run_id}
    assert "error" not in final_status.payload["status"]

    result = state["result"]
    assert result.payload["status"] == "available"
    run_result = result.payload["result"]
    assert run_result["status"] == "succeeded"
    outputs = run_result["outputs"]
    assert outputs["run_id"] == run_id
    assert outputs["complete"] is True
    assert outputs["counts"] == {"total": 3, "ok": 3, "error": 0}
    assert outputs["summary"]["counts"] == {"total": 3, "ok": 3, "error": 0}
    assert Path(outputs["run_dir"]).is_dir()
    assert "error" not in run_result
    for gateway in fake_gateways.values():
        assert len(gateway.run_calls) == 1
    assert any("[crossbench-dora]" in line for line in logs)


def test_run_node_stop_session_end_to_end(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    path = write_config(
        tmp_path / "cb.yaml",
        skill_trees,
        run={
            "poll_interval_s": 0.02,
            "stop_grace_s": 2.0,
            "result_wait_s": 2.0,
        },
    )
    for gateway in fake_gateways.values():
        gateway._run_complete_after_polls = 10**6
    config = DoraNodeConfig.load(path)
    state: dict[str, Any] = {}

    def events(node: FakeNode) -> Iterator[dict[str, Any]]:
        yield {"type": "INPUT", "id": "tick", "value": None}
        registration = yield from wait_for_output(
            node, lambda env: env.message_type == "endpoint.register"
        )
        instance = registration.endpoint_instance_id
        run_req = invoke_request(
            endpoint_id=config.endpoint_id,
            instance_id=instance,
            operation="run",
            invocation_id="inv-run",
            attempt_id="att-run",
            request_id="req-run",
            arguments={"case_ids": ["case_001"]},
        )
        yield {"type": "INPUT", "id": config.inputs.tool_in, "value": encode_envelope(run_req)}
        accepted = yield from wait_for_output(
            node,
            lambda env: env.message_type == "tool.invoke.response"
            and env.request_id == "req-run",
        )
        state["accepted"] = accepted

        stop_req = control_request(
            "stop",
            endpoint_id=config.endpoint_id,
            instance_id=instance,
            operation="run",
            invocation_id="inv-run",
            attempt_id="att-run",
            request_id="req-stop",
        )
        yield {"type": "INPUT", "id": config.inputs.tool_in, "value": encode_envelope(stop_req)}
        state["control"] = yield from wait_for_output(
            node,
            lambda env: env.message_type == "tool.control.response"
            and env.request_id == "req-stop",
        )

        status_seq = 0
        final_status = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            status_seq += 1
            request_id = f"req-status-{status_seq}"
            status_req = status_request(
                endpoint_id=config.endpoint_id,
                instance_id=instance,
                operation="run",
                invocation_id="inv-run",
                attempt_id="att-run",
                request_id=request_id,
            )
            yield {"type": "INPUT", "id": config.inputs.tool_in, "value": encode_envelope(status_req)}
            status_resp = yield from wait_for_output(
                node,
                lambda env, rid=request_id: env.message_type == "tool.status.response"
                and env.request_id == rid,
            )
            phase = status_resp.payload["status"]["phase"]
            if phase in ("stopped", "failed", "completed"):
                final_status = status_resp
                break
            yield {"type": "INPUT", "id": "tick", "value": None}
            time.sleep(0.02)
        state["status"] = final_status

        result_req = result_request(
            endpoint_id=config.endpoint_id,
            instance_id=instance,
            operation="run",
            invocation_id="inv-run",
            attempt_id="att-run",
            request_id="req-result",
        )
        yield {"type": "INPUT", "id": config.inputs.tool_in, "value": encode_envelope(result_req)}
        state["result"] = yield from wait_for_output(
            node,
            lambda env: env.message_type == "tool.result.response"
            and env.request_id == "req-result",
        )
        yield {"type": "STOP"}

    logs: list[str] = []
    node = FakeNode(events)
    rc = run_node(
        config, node=node, service=None, log=logs.append, client_factory=gateway_factory
    )
    assert rc == 0
    run_id = state["accepted"].payload["accepted"]["details"]["run_id"]
    control = state["control"].payload["response"]
    assert control["command"] == "stop"
    assert control["status"] in ("accepted", "terminal")
    assert control["details"] == {"run_id": run_id}
    final_status = state["status"]
    assert final_status is not None
    assert final_status.payload["status"]["phase"] == "stopped"
    assert final_status.payload["status"]["details"] == {"run_id": run_id}
    run_result = state["result"].payload["result"]
    assert state["result"].payload["status"] == "available"
    assert run_result["status"] == "stopped"
    assert run_result["outputs"]["run_id"] == run_id
    assert run_result["outputs"]["status"] == "stopped"
    assert "error" not in run_result


def test_run_node_handles_invalid_input_and_transport_errors(tmp_path: Path, skill_trees):
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    config = DoraNodeConfig.load(path)
    logs: list[str] = []

    def bad_events(_node: FakeNode) -> Iterator[dict[str, Any]]:
        yield {"type": "INPUT", "id": "tick", "value": None}
        yield {"type": "INPUT", "id": config.inputs.tool_in, "value": {"bogus": 1}}
        yield {"type": "INPUT", "id": "unknown_port", "value": 1}
        yield {"type": "STOP"}

    node = FakeNode(bad_events)
    assert run_node(config, node=node, service=SimpleNamespace(), log=logs.append) == 0
    assert len(node.outputs) == 1
    assert node.outputs[0][1].message_type == "endpoint.register"
    assert any("input handling failed" in line for line in logs)
    assert any("ignore input port=unknown_port" in line for line in logs)

    def error_events(_node: FakeNode) -> Iterator[dict[str, Any]]:
        yield {"type": "ERROR", "error": "transport down"}

    error_logs: list[str] = []
    assert (
        run_node(
            config,
            node=FakeNode(error_events),
            service=SimpleNamespace(),
            log=error_logs.append,
        )
        == 1
    )
    assert any("transport" in line for line in error_logs)


def test_run_node_reports_send_failure(tmp_path: Path, skill_trees):
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    config = DoraNodeConfig.load(path)
    logs: list[str] = []

    class BrokenNode(FakeNode):
        def send_output(self, port, value, metadata=None):
            raise RuntimeError("dora channel closed")

    def events(_node: FakeNode) -> Iterator[dict[str, Any]]:
        yield {"type": "INPUT", "id": "tick", "value": None}
        yield {"type": "STOP"}

    assert (
        run_node(
            config,
            node=BrokenNode(events),
            service=SimpleNamespace(),
            log=logs.append,
        )
        == 1
    )
    assert any("failed to send output" in line for line in logs)


def test_build_service_loads_core_config_and_reports_benchmarks(
    tmp_path: Path, skill_trees: dict[str, Path], gateway_factory
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    config = DoraNodeConfig.load(path)
    logs: list[str] = []
    service = build_service(config, client_factory=gateway_factory, log=logs.append)
    assert set(service.config.benchmarks) == {"robodojo", "robotwin", "libero"}
    assert service.config.cases[0].case_id == "case_001"
    assert any("core config" in line for line in logs)
