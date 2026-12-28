"""Forge ToolEndpoint provider 运行时状态机测试（FakeService，不走真实 dora）。"""

from __future__ import annotations

import copy
import threading
import time
from typing import Any

import pytest

from crossbench_eval.dora.config import DoraNodeConfig, RuntimeConfig, build_operations
from crossbench_eval.dora.messages import ToolEnvelope, ToolProtocolError, encode_envelope, make_tool_error
from crossbench_eval.dora.runtime import CrossbenchToolRuntime
from crossbench_eval.errors import ConfigError
from dora_helpers import control_request, invoke_request, result_request, status_request

ENDPOINT = "crossbench.controller"
INSTANCE = "inst-test"


class FakeService:
    """实现 runtime 依赖的 _NodeService 公开接口，run 状态可由测试推进。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.describe_calls: list[dict[str, Any]] = []
        self.report_calls: list[dict[str, Any]] = []
        self.start_calls: list[dict[str, Any]] = []
        self.stop_calls: list[str] = []
        self.runs: dict[str, dict[str, Any]] = {}
        self._run_counter = 0

    def describe_crossbench(self, arguments: Any = None) -> dict[str, Any]:
        arguments = {} if arguments is None else arguments
        self.describe_calls.append(arguments)
        if arguments.get("bad"):
            raise ConfigError("bad describe arguments")
        if arguments.get("boom"):
            raise RuntimeError("describe exploded")
        return {"benchmarks": {"robodojo": {"capabilities": {"benchmark": "robodojo"}}}}

    def evaluation_report(self, arguments: Any = None) -> dict[str, Any]:
        arguments = {} if arguments is None else arguments
        self.report_calls.append(arguments)
        if arguments.get("bad"):
            raise ConfigError("bad report arguments")
        if arguments.get("boom"):
            raise RuntimeError("report exploded")
        return {"overall": {"pair_count": len(arguments.get("observations", []))}}

    def start_run_from_arguments(self, arguments: Any = None) -> dict[str, Any]:
        arguments = {} if arguments is None else arguments
        self.start_calls.append(arguments)
        if arguments.get("bad"):
            raise ConfigError("bad run arguments")
        if arguments.get("boom"):
            raise RuntimeError("start exploded")
        with self.lock:
            run_id = arguments.get("run_id")
            if not isinstance(run_id, str):
                self._run_counter += 1
                run_id = f"run-{self._run_counter}"
            self.runs[run_id] = {"phase": "running", "result": None}
        return {"run_id": run_id, "status": "running"}

    def finish_run(
        self,
        run_id: str,
        *,
        complete: bool = True,
        stopped: bool = False,
        failed: bool = False,
        error_message: str | None = None,
    ) -> None:
        with self.lock:
            run = self.runs[run_id]
            if stopped:
                run["phase"] = "stopped"
                run["result"] = {
                    "status": "stopped",
                    "outputs": {
                        "run_id": run_id,
                        "status": "stopped",
                        "complete": complete,
                    },
                }
            elif failed or not complete:
                run["phase"] = "failed"
                run["result"] = {
                    "status": "failed",
                    "outputs": {"run_id": run_id, "status": "failed", "complete": False},
                    "error": {
                        "code": "CROSSBENCH_RUN_INCOMPLETE",
                        "message": error_message
                        or "部分 case/benchmark 未取得有效的终态结果",
                        "retryable": False,
                    },
                }
            else:
                run["phase"] = "completed"
                run["result"] = {
                    "status": "succeeded",
                    "outputs": {
                        "run_id": run_id,
                        "status": "succeeded",
                        "complete": True,
                        "counts": {"total": 3, "ok": 3, "error": 0},
                    },
                }

    def invocation_snapshot(self, run_id: str) -> dict[str, Any] | None:
        with self.lock:
            run = self.runs.get(run_id)
            if run is None:
                return None
            snapshot: dict[str, Any] = {
                "invocation_id": run_id,
                "attempt_id": "attempt-1",
                "phase": run["phase"],
            }
            if run["phase"] != "running":
                snapshot["result"] = copy.deepcopy(run["result"])
            return snapshot

    def invocation_result(self, run_id: str) -> tuple[int, dict[str, Any]] | None:
        with self.lock:
            run = self.runs.get(run_id)
            if run is None:
                return None
            if run["phase"] == "running":
                return 202, {"status": "pending"}
            return 200, {"status": "available", "result": copy.deepcopy(run["result"])}

    def stop_run(self, run_id: str) -> str | None:
        with self.lock:
            self.stop_calls.append(run_id)
            run = self.runs.get(run_id)
            if run is None:
                return None
            if run["phase"] != "running":
                return "terminal"
            return "accepted"


def _runtime(
    service: Any,
    *,
    config: DoraNodeConfig | None = None,
    clock: Any = None,
) -> tuple[CrossbenchToolRuntime, list[ToolEnvelope], list[str]]:
    outputs: list[ToolEnvelope] = []
    logs: list[str] = []
    runtime = CrossbenchToolRuntime(
        config or DoraNodeConfig(),
        service,
        emit=outputs.append,
        log=logs.append,
        clock=clock or (lambda: 0.0),
        endpoint_instance_id=INSTANCE,
    )
    return runtime, outputs, logs


def _wait_output(
    runtime: CrossbenchToolRuntime,
    outputs: list[ToolEnvelope],
    predicate: Any = None,
    *,
    timeout: float = 2.0,
) -> ToolEnvelope:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runtime.flush()
        for envelope in outputs:
            if predicate is None or predicate(envelope):
                return envelope
        time.sleep(0.005)
    raise AssertionError(f"timed out waiting for output; got {[e.message_type for e in outputs]}")


def test_registration_tick_and_registry_response():
    now = [10.0]
    service = FakeService()
    runtime, outputs, logs = _runtime(service, clock=lambda: now[0])

    runtime.tick()
    runtime.flush()
    assert len(outputs) == 1
    registration = outputs[0]
    assert registration.message_type == "endpoint.register"
    assert registration.endpoint_id == ENDPOINT
    assert registration.endpoint_instance_id == INSTANCE
    assert registration.payload == DoraNodeConfig().descriptor_payload()

    runtime.tick()
    runtime.flush()
    assert len(outputs) == 1  # 未到下一个注册周期

    now[0] += 1.0
    runtime.tick()
    runtime.flush()
    assert len(outputs) == 2
    assert outputs[1].request_id != registration.request_id

    accepted = ToolEnvelope(
        message_type="endpoint.registry.response",
        endpoint_id=ENDPOINT,
        endpoint_instance_id=INSTANCE,
        request_id=registration.request_id,
        payload={
            "operation": "register",
            "status": "accepted",
            "registry_revision": 4,
            "lease_ttl_ms": 15000,
        },
    )
    runtime.handle_input(encode_envelope(accepted))
    assert runtime.registry_status == "accepted"
    assert runtime.lease_ttl_ms == 15000
    assert any("registry accepted" in line for line in logs)

    rejected = ToolEnvelope(
        message_type="endpoint.registry.response",
        endpoint_id=ENDPOINT,
        endpoint_instance_id=INSTANCE,
        request_id="register-rejected",
        payload={
            "operation": "register",
            "status": "rejected",
            "registry_revision": 5,
            "error": make_tool_error("FORGE_ENDPOINT_REJECTED", "stale route"),
        },
    )
    runtime.handle_input(encode_envelope(rejected))
    assert runtime.registry_status == "rejected"
    assert any("registry rejected" in line for line in logs)

    other = ToolEnvelope(
        message_type="endpoint.registry.response",
        endpoint_id=ENDPOINT,
        endpoint_instance_id="other-instance",
        request_id="register-other",
        payload={
            "operation": "register",
            "status": "accepted",
            "registry_revision": 6,
            "lease_ttl_ms": 15000,
        },
    )
    runtime.handle_input(other)
    assert any("other instance" in line for line in logs)


def test_query_describe_report_and_errors():
    service = FakeService()
    runtime, outputs, _logs = _runtime(service)

    describe_req = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="describe",
        invocation_id="inv-desc",
        attempt_id="att-desc",
        request_id="req-desc",
        arguments={"profiles": {"robodojo": "smolvla"}},
    )
    outputs.clear()
    runtime.handle_input(describe_req)
    response = _wait_output(
        runtime, outputs, lambda env: env.request_id == "req-desc"
    )
    assert response.message_type == "tool.invoke.response"
    assert response.payload["outcome"] == "completed"
    result = response.payload["result"]
    assert result["status"] == "succeeded"
    assert result["outputs"] == {
        "benchmarks": {"robodojo": {"capabilities": {"benchmark": "robodojo"}}}
    }
    assert service.describe_calls == [{"profiles": {"robodojo": "smolvla"}}]
    assert response.invocation_id == "inv-desc"
    assert response.attempt_id == "att-desc"
    assert response.operation == "describe"
    assert response.endpoint_instance_id == INSTANCE

    report_req = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="report",
        invocation_id="inv-report",
        attempt_id="att-report",
        request_id="req-report",
        arguments={"observations": [{"target": "B1"}]},
    )
    outputs.clear()
    runtime.handle_input(report_req)
    report_resp = _wait_output(
        runtime, outputs, lambda env: env.request_id == "req-report"
    )
    assert report_resp.payload["result"]["status"] == "succeeded"
    assert report_resp.payload["result"]["outputs"] == {"overall": {"pair_count": 1}}

    bad_report = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="report",
        invocation_id="inv-bad",
        attempt_id="att-bad",
        request_id="req-bad",
        arguments={"bad": True},
    )
    outputs.clear()
    runtime.handle_input(bad_report)
    bad_resp = _wait_output(runtime, outputs, lambda env: env.request_id == "req-bad")
    bad_result = bad_resp.payload["result"]
    assert bad_result["status"] == "failed"
    assert bad_result["error"]["code"] == "CROSSBENCH_INVALID_ARGUMENT"
    assert bad_result["error"]["message"] == "bad report arguments"
    assert bad_result["error"]["retryable"] is False
    assert bad_result["error"]["details"] == {"operation": "report"}

    boom_describe = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="describe",
        invocation_id="inv-boom",
        attempt_id="att-boom",
        request_id="req-boom",
        arguments={"boom": True},
    )
    outputs.clear()
    runtime.handle_input(boom_describe)
    boom_resp = _wait_output(runtime, outputs, lambda env: env.request_id == "req-boom")
    boom_result = boom_resp.payload["result"]
    assert boom_result["status"] == "failed"
    assert boom_result["error"]["code"] == "CROSSBENCH_OPERATION_FAILED"
    assert "RuntimeError" in boom_result["error"]["message"]


def test_query_concurrency_rejects_when_busy():
    class SlowService(FakeService):
        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def describe_crossbench(self, arguments: Any = None) -> dict[str, Any]:
            self.entered.set()
            assert self.release.wait(3.0)
            return {"slow": True}

    service = SlowService()
    config = DoraNodeConfig(operations=build_operations({"describe": {"max_concurrency": 1}}))
    runtime, outputs, _logs = _runtime(service, config=config)

    first = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="describe",
        invocation_id="inv-slow-1",
        attempt_id="att-1",
        request_id="req-slow-1",
    )
    outputs.clear()
    runtime.handle_input(first)
    assert service.entered.wait(2.0)
    runtime.flush()
    assert outputs == []

    second = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="describe",
        invocation_id="inv-slow-2",
        attempt_id="att-2",
        request_id="req-slow-2",
    )
    runtime.handle_input(second)
    busy = _wait_output(runtime, outputs, lambda env: env.request_id == "req-slow-2")
    assert busy.payload["outcome"] == "rejected"
    assert busy.payload["error"]["code"] == "CROSSBENCH_ENDPOINT_BUSY"
    assert busy.payload["error"]["retryable"] is True
    assert busy.payload["error"]["details"] == {
        "operation": "describe",
        "max_concurrency": 1,
    }

    service.release.set()
    done = _wait_output(runtime, outputs, lambda env: env.request_id == "req-slow-1")
    assert done.payload["outcome"] == "completed"
    assert done.payload["result"]["status"] == "succeeded"
    assert done.payload["result"]["outputs"] == {"slow": True}


def test_session_run_status_result_stop_and_terminal():
    service = FakeService()
    runtime, outputs, _logs = _runtime(service)

    run_req = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-run",
        attempt_id="att-run",
        request_id="req-run",
        arguments={"case_ids": ["case_001"]},
    )
    outputs.clear()
    runtime.handle_input(run_req)
    runtime.flush()
    assert len(outputs) == 1
    accepted = outputs[0]
    assert accepted.payload == {
        "outcome": "accepted",
        "accepted": {"details": {"run_id": "run-1"}},
    }
    assert service.start_calls == [{"case_ids": ["case_001"]}]

    def request_status(request_id: str) -> ToolEnvelope:
        envelope = status_request(
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-run",
            attempt_id="att-run",
            request_id=request_id,
        )
        outputs.clear()
        runtime.handle_input(envelope)
        runtime.flush()
        assert len(outputs) == 1
        return outputs[0]

    running = request_status("req-status-running")
    assert running.message_type == "tool.status.response"
    assert running.payload["status"] == {
        "phase": "running",
        "details": {"run_id": "run-1"},
    }

    outputs.clear()
    runtime.handle_input(
        result_request(
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-run",
            attempt_id="att-run",
            request_id="req-result-pending",
        )
    )
    runtime.flush()
    assert outputs[0].payload == {"status": "pending"}

    # max_concurrency=1：活跃 run 期间再提交被拒
    second_run = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-run-2",
        attempt_id="att-run-2",
        request_id="req-run-2",
        arguments={"case_ids": ["case_001"]},
    )
    outputs.clear()
    runtime.handle_input(second_run)
    runtime.flush()
    busy = outputs[0]
    assert busy.payload["outcome"] == "rejected"
    assert busy.payload["error"]["code"] == "CROSSBENCH_ENDPOINT_BUSY"
    assert busy.payload["error"]["retryable"] is True

    # 同一 execution key 重复 invoke 被拒
    outputs.clear()
    runtime.handle_input(run_req)
    runtime.flush()
    conflict = outputs[0]
    assert conflict.payload["outcome"] == "rejected"
    assert conflict.payload["error"]["code"] == "CROSSBENCH_REQUEST_CONFLICT"

    stop_req = control_request(
        "stop",
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-run",
        attempt_id="att-run",
        request_id="req-stop",
    )
    outputs.clear()
    runtime.handle_input(stop_req)
    runtime.flush()
    control = outputs[0]
    assert control.payload == {
        "response": {
            "command": "stop",
            "status": "accepted",
            "details": {"run_id": "run-1"},
        }
    }
    assert service.stop_calls == ["run-1"]

    stopping = request_status("req-status-stopping")
    assert stopping.payload["status"] == {
        "phase": "stopping",
        "details": {"run_id": "run-1"},
    }

    service.finish_run("run-1", stopped=True)
    stopped = request_status("req-status-stopped")
    assert stopped.payload["status"] == {
        "phase": "stopped",
        "details": {"run_id": "run-1"},
    }

    outputs.clear()
    runtime.handle_input(
        result_request(
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-run",
            attempt_id="att-run",
            request_id="req-result-stopped",
        )
    )
    runtime.flush()
    stopped_result = outputs[0]
    assert stopped_result.payload["status"] == "available"
    assert stopped_result.payload["result"]["status"] == "stopped"
    assert stopped_result.payload["result"]["outputs"]["run_id"] == "run-1"
    assert "error" not in stopped_result.payload["result"]

    # 已终态后再 stop → terminal
    outputs.clear()
    runtime.handle_input(
        control_request(
            "stop",
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-run",
            attempt_id="att-run",
            request_id="req-stop-again",
        )
    )
    runtime.flush()
    assert outputs[0].payload["response"]["status"] == "terminal"

    # cancel 不支持 → unsupported（无 error）
    outputs.clear()
    runtime.handle_input(
        control_request(
            "cancel",
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-run",
            attempt_id="att-run",
            request_id="req-cancel",
        )
    )
    runtime.flush()
    cancel = outputs[0]
    assert cancel.payload["response"]["status"] == "unsupported"
    assert "error" not in cancel.payload["response"]

    # 终态后允许新 run；成功终态的 status/result 映射
    third_run = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-run-3",
        attempt_id="att-run-3",
        request_id="req-run-3",
        arguments={"run_id": "run-2"},
    )
    outputs.clear()
    runtime.handle_input(third_run)
    runtime.flush()
    assert outputs[0].payload["accepted"]["details"] == {"run_id": "run-2"}
    service.finish_run("run-2", complete=True)

    outputs.clear()
    runtime.handle_input(
        status_request(
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-run-3",
            attempt_id="att-run-3",
            request_id="req-status-3",
        )
    )
    runtime.flush()
    assert outputs[0].payload["status"] == {
        "phase": "completed",
        "details": {"run_id": "run-2"},
    }
    outputs.clear()
    runtime.handle_input(
        result_request(
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-run-3",
            attempt_id="att-run-3",
            request_id="req-result-3",
        )
    )
    runtime.flush()
    successful = outputs[0]
    assert successful.payload["status"] == "available"
    result = successful.payload["result"]
    assert result["status"] == "succeeded"
    assert result["outputs"]["complete"] is True
    assert result["outputs"]["counts"] == {"total": 3, "ok": 3, "error": 0}
    assert "error" not in result

    # 失败终态：HTTP 风格缺 details 的 error 被规范化成协议严格结构
    fourth_run = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-run-4",
        attempt_id="att-run-4",
        request_id="req-run-4",
        arguments={"run_id": "run-3"},
    )
    outputs.clear()
    runtime.handle_input(fourth_run)
    runtime.flush()
    service.finish_run("run-3", failed=True, error_message="boom")
    outputs.clear()
    runtime.handle_input(
        status_request(
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-run-4",
            attempt_id="att-run-4",
            request_id="req-status-4",
        )
    )
    runtime.flush()
    failed_status = outputs[0].payload["status"]
    assert failed_status["phase"] == "failed"
    assert failed_status["error"] == {
        "code": "CROSSBENCH_RUN_INCOMPLETE",
        "message": "boom",
        "retryable": False,
        "details": {},
    }
    outputs.clear()
    runtime.handle_input(
        result_request(
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-run-4",
            attempt_id="att-run-4",
            request_id="req-result-4",
        )
    )
    runtime.flush()
    failed_result = outputs[0].payload["result"]
    assert failed_result["status"] == "failed"
    assert failed_result["error"]["code"] == "CROSSBENCH_RUN_INCOMPLETE"
    assert failed_result["error"]["details"] == {}


def test_session_rejections_unknown_route_and_invalid_input():
    service = FakeService()
    runtime, outputs, logs = _runtime(service)

    bad_run = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-bad-run",
        attempt_id="att-bad-run",
        request_id="req-bad-run",
        arguments={"bad": True},
    )
    outputs.clear()
    runtime.handle_input(bad_run)
    runtime.flush()
    rejected = outputs[0]
    assert rejected.payload["outcome"] == "rejected"
    assert rejected.payload["error"]["code"] == "CROSSBENCH_INVALID_ARGUMENT"
    assert rejected.payload["error"]["message"] == "bad run arguments"

    boom_run = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-boom-run",
        attempt_id="att-boom-run",
        request_id="req-boom-run",
        arguments={"boom": True},
    )
    outputs.clear()
    runtime.handle_input(boom_run)
    runtime.flush()
    boom = outputs[0]
    assert boom.payload["outcome"] == "rejected"
    assert boom.payload["error"]["code"] == "CROSSBENCH_OPERATION_FAILED"
    assert "RuntimeError" in boom.payload["error"]["message"]

    unknown_op = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="bogus",
        invocation_id="inv-bogus",
        attempt_id="att-bogus",
        request_id="req-bogus",
    )
    outputs.clear()
    runtime.handle_input(unknown_op)
    runtime.flush()
    assert outputs[0].payload["outcome"] == "rejected"
    assert outputs[0].payload["error"]["code"] == "CROSSBENCH_UNKNOWN_OPERATION"
    assert outputs[0].payload["error"]["details"] == {"operation": "bogus"}

    missing_status = status_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="missing",
        attempt_id="attempt",
        request_id="req-missing-status",
    )
    outputs.clear()
    runtime.handle_input(missing_status)
    runtime.flush()
    unknown_status = outputs[0].payload["status"]
    assert unknown_status["phase"] == "unknown"
    assert unknown_status["error"]["code"] == "CROSSBENCH_RUN_NOT_FOUND"

    missing_result = result_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="missing",
        attempt_id="attempt",
        request_id="req-missing-result",
    )
    outputs.clear()
    runtime.handle_input(missing_result)
    runtime.flush()
    assert outputs[0].payload == {"status": "not_found"}

    missing_stop = control_request(
        "stop",
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="missing",
        attempt_id="attempt",
        request_id="req-missing-stop",
    )
    outputs.clear()
    runtime.handle_input(missing_stop)
    runtime.flush()
    rejected_stop = outputs[0].payload["response"]
    assert rejected_stop["status"] == "rejected"
    assert rejected_stop["error"]["code"] == "CROSSBENCH_RUN_NOT_FOUND"

    wrong_route = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id="other-instance",
        operation="describe",
        invocation_id="inv-wrong",
        attempt_id="att-wrong",
        request_id="req-wrong",
    )
    outputs.clear()
    runtime.handle_input(wrong_route)
    runtime.flush()
    assert outputs == []
    assert any("ignore invoke for other route" in line for line in logs)

    unexpected = ToolEnvelope(
        message_type="tool.status.response",
        endpoint_id=ENDPOINT,
        endpoint_instance_id=INSTANCE,
        request_id="req-unexpected",
        invocation_id="inv-x",
        attempt_id="att-x",
        operation="run",
        payload={"status": {"phase": "running", "details": {}}},
    )
    runtime.handle_input(unexpected)
    assert any("ignore message_type=tool.status.response" in line for line in logs)

    with pytest.raises(ToolProtocolError):
        runtime.handle_input({"bogus": 1})


def test_retention_prunes_terminal_records_only():
    service = FakeService()
    config = DoraNodeConfig(runtime=RuntimeConfig(max_retained_invocations=1))
    runtime, outputs, _logs = _runtime(service, config=config)

    first = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-1",
        attempt_id="att-1",
        request_id="req-run-1",
        arguments={"run_id": "run-1"},
    )
    outputs.clear()
    runtime.handle_input(first)
    runtime.flush()
    assert outputs[0].payload["outcome"] == "accepted"
    service.finish_run("run-1", complete=True)

    second = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-2",
        attempt_id="att-2",
        request_id="req-run-2",
        arguments={"run_id": "run-2"},
    )
    outputs.clear()
    runtime.handle_input(second)
    runtime.flush()
    assert outputs[0].payload["outcome"] == "accepted"

    # run-1 已终态且超出保留上限 → 记录被淘汰
    outputs.clear()
    runtime.handle_input(
        status_request(
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-1",
            attempt_id="att-1",
            request_id="req-old-status",
        )
    )
    runtime.flush()
    assert outputs[0].payload["status"]["phase"] == "unknown"
    assert outputs[0].payload["status"]["error"]["code"] == "CROSSBENCH_RUN_NOT_FOUND"

    outputs.clear()
    runtime.handle_input(
        result_request(
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-1",
            attempt_id="att-1",
            request_id="req-old-result",
        )
    )
    runtime.flush()
    assert outputs[0].payload == {"status": "not_found"}

    outputs.clear()
    runtime.handle_input(
        status_request(
            endpoint_id=ENDPOINT,
            instance_id=INSTANCE,
            operation="run",
            invocation_id="inv-2",
            attempt_id="att-2",
            request_id="req-new-status",
        )
    )
    runtime.flush()
    assert outputs[0].payload["status"]["phase"] == "running"
