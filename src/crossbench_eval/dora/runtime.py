"""Forge ToolEndpoint provider 运行时（Port 层，不直接依赖 dora.Node）。

一个 ``crossbench.controller`` endpoint 暴露三个操作：

- ``describe`` / ``report``（query）：在工作线程执行，完成后经 ``outbox`` 以
  ``tool.invoke.response(outcome=completed)`` 返回终态 ToolResult；
- ``run``（session）：调用共享节点服务启动后台跨基准评测，立即返回
  ``outcome=accepted``；后续 ``status`` / ``result`` / ``control(stop)`` 按
  PAOS Gateway 的轮询与停止协议映射到内部 run 状态。

所有出站消息先进线程安全 ``outbox``，由 Dora 主循环调用 ``flush()`` 在
主线程统一发送（避免在工作线程里调用 ``Node.send_output``）。
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import Counter
from queue import Empty, Queue
from typing import Any, Callable, Mapping

from ..errors import ConfigError
from .config import DoraNodeConfig, TOOL_OPERATIONS
from .messages import (
    TOOL_RESULT_STATUSES,
    ToolEnvelope,
    make_available_result_response_envelope,
    make_control_response_envelope,
    make_invoke_accepted_envelope,
    make_invoke_rejected_envelope,
    make_invoke_result_envelope,
    make_not_found_result_response_envelope,
    make_pending_result_response_envelope,
    make_registration_envelope,
    make_status_response_envelope,
    make_tool_error,
    parse_control_request,
    parse_envelope,
    parse_invoke_request,
    parse_registry_response,
)

_TERMINAL_PHASES = frozenset(("completed", "failed", "cancelled", "stopped", "unknown"))
_QUERY_OPERATIONS = frozenset(("describe", "report"))


class CrossbenchToolRuntime:
    """跨基准评测节点的 ToolEndpoint 协议状态机与出站队列。"""

    def __init__(
        self,
        config: DoraNodeConfig,
        service: Any,
        *,
        emit: Callable[[ToolEnvelope], None],
        log: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        endpoint_instance_id: str | None = None,
    ) -> None:
        if not isinstance(config, DoraNodeConfig):
            raise TypeError("config must be a DoraNodeConfig")
        if not callable(emit):
            raise TypeError("emit must be callable")
        self.config = config
        self.service = service
        self._emit = emit
        self._log = log or (lambda _m: None)
        self._clock = clock
        self.endpoint_id = config.endpoint_id
        self.endpoint_instance_id = (
            endpoint_instance_id or f"{config.endpoint_id}-{uuid.uuid4().hex[:12]}"
        )
        self._descriptor = config.descriptor_payload()["descriptor"]
        self._outbox: Queue[ToolEnvelope] = Queue()
        self._lock = threading.RLock()
        self._records: dict[tuple[str, str], dict[str, Any]] = {}
        self._active_queries: Counter[str] = Counter()
        self._next_register_at: float | None = None
        self._closed = False
        self.registry_status: str | None = None
        self.lease_ttl_ms: int | None = None
        self._log(
            f"[crossbench-dora] runtime endpoint={self.endpoint_id} "
            f"instance={self.endpoint_instance_id} "
            f"operations={list(TOOL_OPERATIONS)}"
        )

    # ------------------------------------------------------------- lifecycle

    def tick(self) -> None:
        """周期心跳：到点就把 ``endpoint.register`` 放进 outbox 续租约。"""
        if self._closed:
            return
        now = self._clock()
        if self._next_register_at is not None and now < self._next_register_at:
            return
        envelope = make_registration_envelope(
            self._descriptor,
            endpoint_instance_id=self.endpoint_instance_id,
            request_id=f"register-{uuid.uuid4().hex}",
        )
        self._outbox.put(envelope)
        interval_s = self.config.runtime.registration_interval_ms / 1000.0
        self._next_register_at = now + interval_s
        self._log(
            f"[crossbench-dora] register endpoint={self.endpoint_id} "
            f"instance={self.endpoint_instance_id}"
        )

    def flush(self) -> None:
        """在主线程把 outbox 中所有待发出站信封交给 ``emit``。"""
        while True:
            try:
                envelope = self._outbox.get_nowait()
            except Empty:
                return
            self._emit(envelope)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._log(f"[crossbench-dora] runtime closed instance={self.endpoint_instance_id}")

    # --------------------------------------------------------------- inbound

    def handle_input(self, value: Any) -> None:
        """解析一条 Dora ``tool_in`` 消息并按协议分发。"""
        if self._closed:
            return
        envelope = parse_envelope(value)
        message_type = envelope.message_type
        if message_type == "endpoint.registry.response":
            self._handle_registry_response(envelope)
            return
        if message_type == "tool.invoke.request":
            if not self._addressed_to_us(envelope):
                self._log(
                    f"[crossbench-dora] ignore invoke for other route "
                    f"endpoint={envelope.endpoint_id} instance={envelope.endpoint_instance_id}"
                )
                return
            self._handle_invoke(envelope)
            return
        if message_type in ("tool.status.request", "tool.result.request", "tool.control.request"):
            if not self._addressed_to_us(envelope):
                self._log(
                    f"[crossbench-dora] ignore {message_type} for other route "
                    f"endpoint={envelope.endpoint_id} instance={envelope.endpoint_instance_id}"
                )
                return
            if message_type == "tool.status.request":
                self._handle_status(envelope)
            elif message_type == "tool.result.request":
                self._handle_result(envelope)
            else:
                self._handle_control(envelope)
            return
        self._log(f"[crossbench-dora] ignore message_type={message_type}")

    def _addressed_to_us(self, envelope: ToolEnvelope) -> bool:
        return (
            envelope.endpoint_id == self.endpoint_id
            and envelope.endpoint_instance_id == self.endpoint_instance_id
        )

    def _handle_registry_response(self, envelope: ToolEnvelope) -> None:
        if not self._addressed_to_us(envelope):
            self._log("[crossbench-dora] ignore registry response for other instance")
            return
        payload = parse_registry_response(envelope)
        status = payload.get("status")
        self.registry_status = status if isinstance(status, str) else None
        lease = payload.get("lease_ttl_ms")
        self.lease_ttl_ms = lease if isinstance(lease, int) else None
        if status == "accepted":
            self._log(
                f"[crossbench-dora] registry accepted lease_ttl_ms={self.lease_ttl_ms} "
                f"revision={payload.get('registry_revision')}"
            )
        else:
            error = payload.get("error")
            if isinstance(error, Mapping):
                self._log(
                    f"[crossbench-dora] registry rejected code={error.get('code')} "
                    f"message={error.get('message')}"
                )
            else:
                self._log("[crossbench-dora] registry rejected")

    # --------------------------------------------------------------- invoke

    def _handle_invoke(self, request: ToolEnvelope) -> None:
        operation = request.operation
        if operation not in self.config.operations:
            self._outbox.put(
                make_invoke_rejected_envelope(
                    request,
                    make_tool_error(
                        "CROSSBENCH_UNKNOWN_OPERATION",
                        f"unsupported operation: {operation}",
                        details={"operation": operation},
                    ),
                )
            )
            return
        arguments, _context = parse_invoke_request(request)
        if operation == "run":
            self._start_run(request, arguments)
        else:
            self._start_query(request, operation, arguments)

    def _start_query(
        self, request: ToolEnvelope, operation: str, arguments: dict[str, Any]
    ) -> None:
        limit = self.config.operations[operation].max_concurrency
        with self._lock:
            active = self._active_queries.get(operation, 0)
            if active >= limit:
                self._outbox.put(
                    make_invoke_rejected_envelope(
                        request,
                        make_tool_error(
                            "CROSSBENCH_ENDPOINT_BUSY",
                            f"operation {operation} is busy (max_concurrency={limit})",
                            retryable=True,
                            details={"operation": operation, "max_concurrency": limit},
                        ),
                    )
                )
                return
            self._active_queries[operation] = active + 1
        thread = threading.Thread(
            target=self._run_query_worker,
            args=(request, operation, arguments),
            name=f"crossbench-dora-{operation}",
            daemon=True,
        )
        try:
            thread.start()
        except Exception as exc:  # noqa: BLE001 - 线程资源异常也要给网关终态响应
            with self._lock:
                self._release_query_slot_locked(operation)
            self._log(
                f"[crossbench-dora] {operation} worker start failed: "
                f"{type(exc).__name__}: {exc}"
            )
            self._outbox.put(
                make_invoke_result_envelope(
                    request,
                    status="failed",
                    outputs={},
                    error=make_tool_error(
                        "CROSSBENCH_OPERATION_FAILED",
                        f"{type(exc).__name__}: {exc}",
                        details={"operation": operation},
                    ),
                )
            )

    def _release_query_slot_locked(self, operation: str) -> None:
        remaining = self._active_queries.get(operation, 1) - 1
        if remaining > 0:
            self._active_queries[operation] = remaining
        else:
            self._active_queries.pop(operation, None)

    def _run_query_worker(
        self, request: ToolEnvelope, operation: str, arguments: dict[str, Any]
    ) -> None:
        response: ToolEnvelope | None = None
        try:
            if operation == "describe":
                report = self.service.describe_crossbench(arguments)
            else:
                report = self.service.evaluation_report(arguments)
            response = make_invoke_result_envelope(
                request, status="succeeded", outputs=report
            )
        except ConfigError as exc:
            self._log(f"[crossbench-dora] {operation} invalid arguments: {exc}")
            response = make_invoke_result_envelope(
                request,
                status="failed",
                outputs={},
                error=make_tool_error(
                    "CROSSBENCH_INVALID_ARGUMENT",
                    str(exc),
                    details={"operation": operation},
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 任何内部失败都必须在 invoke 响应里闭环
            self._log(
                f"[crossbench-dora] {operation} failed: {type(exc).__name__}: {exc}"
            )
            response = make_invoke_result_envelope(
                request,
                status="failed",
                outputs={},
                error=make_tool_error(
                    "CROSSBENCH_OPERATION_FAILED",
                    f"{type(exc).__name__}: {exc}",
                    details={"operation": operation},
                ),
            )
        finally:
            with self._lock:
                self._release_query_slot_locked(operation)
        if response is not None:
            self._outbox.put(response)

    def _start_run(self, request: ToolEnvelope, arguments: dict[str, Any]) -> None:
        key = (request.invocation_id or "", request.attempt_id or "")
        limit = self.config.operations["run"].max_concurrency
        with self._lock:
            if key in self._records:
                self._outbox.put(
                    make_invoke_rejected_envelope(
                        request,
                        make_tool_error(
                            "CROSSBENCH_REQUEST_CONFLICT",
                            "an invocation with the same correlation identity is already retained",
                            details={"invocation_id": request.invocation_id},
                        ),
                    )
                )
                return
            active = self._active_run_count_locked()
            if active >= limit:
                self._outbox.put(
                    make_invoke_rejected_envelope(
                        request,
                        make_tool_error(
                            "CROSSBENCH_ENDPOINT_BUSY",
                            f"operation run is busy (max_concurrency={limit})",
                            retryable=True,
                            details={"operation": "run", "max_concurrency": limit},
                        ),
                    )
                )
                return
            try:
                snapshot = self.service.start_run_from_arguments(arguments)
            except ConfigError as exc:
                self._log(f"[crossbench-dora] run invalid arguments: {exc}")
                self._outbox.put(
                    make_invoke_rejected_envelope(
                        request,
                        make_tool_error("CROSSBENCH_INVALID_ARGUMENT", str(exc)),
                    )
                )
                return
            except Exception as exc:  # noqa: BLE001
                self._log(f"[crossbench-dora] run start failed: {type(exc).__name__}: {exc}")
                self._outbox.put(
                    make_invoke_rejected_envelope(
                        request,
                        make_tool_error(
                            "CROSSBENCH_OPERATION_FAILED",
                            f"{type(exc).__name__}: {exc}",
                            details={"operation": "run"},
                        ),
                    )
                )
                return
            run_id = snapshot.get("run_id") if isinstance(snapshot, Mapping) else None
            if not isinstance(run_id, str) or not run_id.strip():
                self._outbox.put(
                    make_invoke_rejected_envelope(
                        request,
                        make_tool_error(
                            "CROSSBENCH_OPERATION_FAILED",
                            "start_run_from_arguments did not return a run_id",
                            details={"operation": "run"},
                        ),
                    )
                )
                return
            self._records[key] = {
                "operation": "run",
                "run_id": run_id,
                "invocation_id": request.invocation_id,
                "attempt_id": request.attempt_id,
                "stopping": False,
            }
            self._prune_records_locked()
        self._log(
            f"[crossbench-dora] run accepted invocation={request.invocation_id} run_id={run_id}"
        )
        self._outbox.put(
            make_invoke_accepted_envelope(request, details={"run_id": run_id})
        )

    def _active_run_count_locked(self) -> int:
        count = 0
        for record in self._records.values():
            if record.get("operation") != "run":
                continue
            try:
                snapshot = self.service.invocation_snapshot(record["run_id"])
            except Exception as exc:  # noqa: BLE001 - 无法查询时保守计入占用
                self._log(
                    f"[crossbench-dora] snapshot failed while counting active runs: "
                    f"{type(exc).__name__}: {exc}"
                )
                count += 1
                continue
            if snapshot is None:
                continue
            if snapshot.get("phase") not in _TERMINAL_PHASES:
                count += 1
        return count

    def _record_is_terminal_locked(self, record: Mapping[str, Any]) -> bool:
        try:
            snapshot = self.service.invocation_snapshot(record["run_id"])
        except Exception:  # noqa: BLE001 - 保守保留
            return False
        return snapshot is None or snapshot.get("phase") in _TERMINAL_PHASES

    def _prune_records_locked(self) -> None:
        limit = self.config.runtime.max_retained_invocations
        overflow = len(self._records) - limit
        if overflow <= 0:
            return
        terminal_keys = [
            key
            for key, record in self._records.items()
            if self._record_is_terminal_locked(record)
        ]
        for key in terminal_keys[:overflow]:
            self._records.pop(key, None)

    def _record_for(self, envelope: ToolEnvelope) -> dict[str, Any] | None:
        key = (envelope.invocation_id or "", envelope.attempt_id or "")
        with self._lock:
            record = self._records.get(key)
            if record is None or record.get("operation") != envelope.operation:
                return None
            return dict(record)

    # -------------------------------------------------------- status/result/control

    def _handle_status(self, request: ToolEnvelope) -> None:
        record = self._record_for(request)
        if record is None:
            self._outbox.put(
                make_status_response_envelope(
                    request,
                    "unknown",
                    details={},
                    error=make_tool_error(
                        "CROSSBENCH_RUN_NOT_FOUND",
                        f"run not found for invocation {request.invocation_id}",
                        details={"invocation_id": request.invocation_id},
                    ),
                )
            )
            return
        run_id = record["run_id"]
        details = {"run_id": run_id}
        try:
            snapshot = self.service.invocation_snapshot(run_id)
        except Exception as exc:  # noqa: BLE001
            self._log(
                f"[crossbench-dora] status lookup failed run_id={run_id}: "
                f"{type(exc).__name__}: {exc}"
            )
            self._outbox.put(
                make_status_response_envelope(
                    request,
                    "unknown",
                    details=details,
                    error=make_tool_error(
                        "CROSSBENCH_STATUS_UNAVAILABLE",
                        f"{type(exc).__name__}: {exc}",
                        retryable=True,
                        details=details,
                    ),
                )
            )
            return
        if snapshot is None:
            self._outbox.put(
                make_status_response_envelope(
                    request,
                    "unknown",
                    details=details,
                    error=make_tool_error(
                        "CROSSBENCH_RUN_NOT_FOUND",
                        f"run not found: {run_id}",
                        details=details,
                    ),
                )
            )
            return
        phase = snapshot.get("phase")
        if phase == "running":
            reported = "stopping" if record.get("stopping") else "running"
            self._outbox.put(
                make_status_response_envelope(request, reported, details=details)
            )
            return
        if phase in ("accepted", "stopping", "completed", "stopped", "cancelled"):
            self._outbox.put(
                make_status_response_envelope(request, str(phase), details=details)
            )
            return
        if phase == "failed":
            error = self._normalize_error(
                (snapshot.get("result") or {}).get("error")
                if isinstance(snapshot.get("result"), Mapping)
                else None,
                default_code="CROSSBENCH_RUN_FAILED",
                default_message="crossbench run failed",
            )
            self._outbox.put(
                make_status_response_envelope(
                    request, "failed", details=details, error=error
                )
            )
            return
        self._outbox.put(
            make_status_response_envelope(
                request,
                "unknown",
                details=details,
                error=make_tool_error(
                    "CROSSBENCH_RUN_STATE_UNKNOWN",
                    f"unexpected run phase: {phase!r}",
                    details=details,
                ),
            )
        )

    def _handle_result(self, request: ToolEnvelope) -> None:
        record = self._record_for(request)
        if record is None:
            self._outbox.put(make_not_found_result_response_envelope(request))
            return
        run_id = record["run_id"]
        try:
            outcome = self.service.invocation_result(run_id)
        except Exception as exc:  # noqa: BLE001
            self._log(
                f"[crossbench-dora] result lookup failed run_id={run_id}: "
                f"{type(exc).__name__}: {exc}"
            )
            self._outbox.put(
                make_available_result_response_envelope(
                    request,
                    status="unknown",
                    outputs={},
                    error=make_tool_error(
                        "CROSSBENCH_RESULT_UNAVAILABLE",
                        f"{type(exc).__name__}: {exc}",
                        retryable=True,
                        details={"run_id": run_id},
                    ),
                )
            )
            return
        if outcome is None:
            self._outbox.put(make_not_found_result_response_envelope(request))
            return
        try:
            http_status, data = outcome
        except (TypeError, ValueError):
            self._outbox.put(
                make_available_result_response_envelope(
                    request,
                    status="unknown",
                    outputs={},
                    error=make_tool_error(
                        "CROSSBENCH_RESULT_INVALID",
                        "invocation_result returned a malformed outcome",
                        details={"run_id": run_id},
                    ),
                )
            )
            return
        if not isinstance(data, Mapping):
            self._outbox.put(
                make_available_result_response_envelope(
                    request,
                    status="unknown",
                    outputs={},
                    error=make_tool_error(
                        "CROSSBENCH_RESULT_INVALID",
                        "invocation_result returned a non-object payload",
                        details={"run_id": run_id},
                    ),
                )
            )
            return
        if http_status == 202 or data.get("status") == "pending":
            self._outbox.put(make_pending_result_response_envelope(request))
            return
        raw_result = data.get("result")
        if not isinstance(raw_result, Mapping):
            self._outbox.put(
                make_available_result_response_envelope(
                    request,
                    status="unknown",
                    outputs={},
                    error=make_tool_error(
                        "CROSSBENCH_RESULT_INVALID",
                        "terminal result payload is missing",
                        details={"run_id": run_id},
                    ),
                )
            )
            return
        status = raw_result.get("status")
        outputs = raw_result.get("outputs")
        outputs = outputs if isinstance(outputs, Mapping) else {}
        if status not in TOOL_RESULT_STATUSES:
            self._outbox.put(
                make_available_result_response_envelope(
                    request,
                    status="unknown",
                    outputs=outputs,
                    error=make_tool_error(
                        "CROSSBENCH_RESULT_INVALID",
                        f"unexpected run result status: {status!r}",
                        details={"run_id": run_id},
                    ),
                )
            )
            return
        if status in ("failed", "unknown"):
            error = self._normalize_error(
                raw_result.get("error"),
                default_code="CROSSBENCH_RUN_FAILED",
                default_message="crossbench run failed",
            )
            self._outbox.put(
                make_available_result_response_envelope(
                    request, status=status, outputs=outputs, error=error
                )
            )
            return
        self._outbox.put(
            make_available_result_response_envelope(
                request, status=status, outputs=outputs
            )
        )

    def _handle_control(self, request: ToolEnvelope) -> None:
        command, _reason = parse_control_request(request)
        record = self._record_for(request)
        if command == "cancel":
            details = {"run_id": record["run_id"]} if record is not None else {}
            self._outbox.put(
                make_control_response_envelope(
                    request,
                    command="cancel",
                    status="unsupported",
                    details=details,
                )
            )
            return
        if record is None:
            self._outbox.put(
                make_control_response_envelope(
                    request,
                    command="stop",
                    status="rejected",
                    details={},
                    error=make_tool_error(
                        "CROSSBENCH_RUN_NOT_FOUND",
                        f"run not found for invocation {request.invocation_id}",
                        details={"invocation_id": request.invocation_id},
                    ),
                )
            )
            return
        run_id = record["run_id"]
        details = {"run_id": run_id}
        try:
            stop_status = self.service.stop_run(run_id)
        except Exception as exc:  # noqa: BLE001
            self._log(
                f"[crossbench-dora] stop failed run_id={run_id}: "
                f"{type(exc).__name__}: {exc}"
            )
            self._outbox.put(
                make_control_response_envelope(
                    request,
                    command="stop",
                    status="rejected",
                    details=details,
                    error=make_tool_error(
                        "CROSSBENCH_CONTROL_FAILED",
                        f"{type(exc).__name__}: {exc}",
                        retryable=True,
                        details=details,
                    ),
                )
            )
            return
        if stop_status is None:
            self._outbox.put(
                make_control_response_envelope(
                    request,
                    command="stop",
                    status="rejected",
                    details=details,
                    error=make_tool_error(
                        "CROSSBENCH_RUN_NOT_FOUND",
                        f"run not found: {run_id}",
                        details=details,
                    ),
                )
            )
            return
        if stop_status == "accepted":
            with self._lock:
                current = self._records.get(
                    (request.invocation_id or "", request.attempt_id or "")
                )
                if current is not None:
                    current["stopping"] = True
            self._outbox.put(
                make_control_response_envelope(
                    request, command="stop", status="accepted", details=details
                )
            )
            return
        if stop_status == "terminal":
            self._outbox.put(
                make_control_response_envelope(
                    request, command="stop", status="terminal", details=details
                )
            )
            return
        self._outbox.put(
            make_control_response_envelope(
                request,
                command="stop",
                status="rejected",
                details=details,
                error=make_tool_error(
                    "CROSSBENCH_CONTROL_FAILED",
                    f"unexpected stop status: {stop_status!r}",
                    retryable=True,
                    details=details,
                ),
            )
        )

    @staticmethod
    def _normalize_error(
        raw: Any, *, default_code: str, default_message: str
    ) -> dict[str, Any]:
        if isinstance(raw, Mapping):
            code = raw.get("code")
            message = raw.get("message")
            retryable = raw.get("retryable")
            details = raw.get("details")
            return make_tool_error(
                code if isinstance(code, str) and code.strip() else default_code,
                message if isinstance(message, str) and message.strip() else default_message,
                retryable=retryable if type(retryable) is bool else False,
                details=details if isinstance(details, Mapping) else {},
            )
        return make_tool_error(default_code, default_message)


__all__ = ["CrossbenchToolRuntime"]
