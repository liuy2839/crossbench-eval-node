from __future__ import annotations

from typing import Any

from crossbench_eval.dora.messages import ToolEnvelope

TOOL_MAP = {
    "describe": ("crossbench.benchmark.describe", "crossbench.benchmark"),
    "run": ("crossbench.benchmark.run", "crossbench.benchmark"),
    "report": ("crossbench.evaluation.report", "crossbench.evaluation"),
}


def invoke_request(
    *,
    endpoint_id: str,
    instance_id: str | None,
    operation: str,
    invocation_id: str,
    attempt_id: str,
    request_id: str,
    arguments: dict[str, Any] | None = None,
    tool_id: str | None = None,
    implementation_id: str | None = None,
) -> ToolEnvelope:
    default_tool, default_impl = TOOL_MAP.get(operation, ("crossbench.unknown", "crossbench.unknown"))
    return ToolEnvelope(
        message_type="tool.invoke.request",
        endpoint_id=endpoint_id,
        endpoint_instance_id=instance_id,
        request_id=request_id,
        invocation_id=invocation_id,
        attempt_id=attempt_id,
        operation=operation,
        payload={
            "arguments": {} if arguments is None else arguments,
            "context": {
                "tool_id": tool_id or default_tool,
                "implementation_id": implementation_id or default_impl,
                "metadata": {},
            },
        },
    )


def _action_request(
    message_type: str,
    *,
    endpoint_id: str,
    instance_id: str,
    operation: str,
    invocation_id: str,
    attempt_id: str,
    request_id: str,
    payload: dict[str, Any] | None = None,
) -> ToolEnvelope:
    return ToolEnvelope(
        message_type=message_type,
        endpoint_id=endpoint_id,
        endpoint_instance_id=instance_id,
        request_id=request_id,
        invocation_id=invocation_id,
        attempt_id=attempt_id,
        operation=operation,
        payload={} if payload is None else payload,
    )


def status_request(**kwargs: Any) -> ToolEnvelope:
    return _action_request("tool.status.request", **kwargs)


def result_request(**kwargs: Any) -> ToolEnvelope:
    return _action_request("tool.result.request", **kwargs)


def control_request(command: str = "stop", reason: str | None = None, **kwargs: Any) -> ToolEnvelope:
    payload: dict[str, Any] = {"command": command}
    if reason is not None:
        payload["reason"] = reason
    return _action_request("tool.control.request", payload=payload, **kwargs)
