"""Forge ToolEndpoint Wire Protocol 消息（``forge.tool.endpoint/v1alpha1``）。

本模块只依赖标准库；安装 ``pyarrow`` 时按 ``forge_msgs.ToolMessage`` 的 Arrow
布局编解码（有 ``forge_msgs`` 时直接用它的 ``from_payload`` / ``to_arrow``），
未安装时回退为同构 dict，便于在普通 Python 环境做纯逻辑单测。

工厂函数（``make_*_envelope``）在构造时即执行完整的 envelope + payload 严格
校验，保证 emitted 消息能满足 PAOS Gateway 的协议校验；``parse_envelope`` 对
inbound 的 Arrow / forge_msgs.ToolMessage / dict / JSON 文本做同样的严格校验。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Mapping

TOOL_ENDPOINT_PROTOCOL = "forge.tool.endpoint/v1alpha1"
MAX_SAFE_JSON_INTEGER = 9_007_199_254_740_991
MAX_JSON_DEPTH = 64

TOOL_MESSAGE_TYPES = frozenset(
    (
        "endpoint.register",
        "endpoint.unregister",
        "endpoint.registry.response",
        "endpoint.status",
        "tool.invoke.request",
        "tool.invoke.response",
        "tool.status.request",
        "tool.status.response",
        "tool.result.request",
        "tool.result.response",
        "tool.control.request",
        "tool.control.response",
        "tool.event",
        "tool.error",
    )
)
_MANAGEMENT_MESSAGES = frozenset(
    ("endpoint.register", "endpoint.unregister", "endpoint.registry.response", "endpoint.status")
)
_MANAGEMENT_REQUIRING_REQUEST_ID = frozenset(
    ("endpoint.register", "endpoint.unregister", "endpoint.registry.response")
)
_TOOL_MESSAGES = TOOL_MESSAGE_TYPES - _MANAGEMENT_MESSAGES

TOOL_SEMANTICS = frozenset(("query", "action", "session"))
TOOL_RESULT_STATUSES = frozenset(("succeeded", "failed", "cancelled", "stopped", "unknown"))
TOOL_RESULT_RESPONSE_STATUSES = frozenset(("pending", "available", "not_found"))
EXECUTION_PHASES = frozenset(
    (
        "accepted",
        "running",
        "stopping",
        "completed",
        "failed",
        "cancelled",
        "stopped",
        "unknown",
    )
)
TOOL_CONTROL_COMMANDS = frozenset(("cancel", "stop"))
TOOL_CONTROL_STATUSES = frozenset(("accepted", "rejected", "terminal", "unsupported"))
TOOL_EVENT_TYPES = frozenset(
    ("progress", "heartbeat", "executor_completed", "executor_failed", "cancelled", "stopped")
)
ENDPOINT_STATES = frozenset(("ready", "busy", "degraded", "unavailable"))

_ENVELOPE_KEYS = frozenset(
    (
        "protocol",
        "message_type",
        "payload",
        "request_id",
        "invocation_id",
        "attempt_id",
        "endpoint_id",
        "endpoint_instance_id",
        "operation",
        "sequence",
    )
)
_ARROW_COLUMNS = (
    "protocol",
    "message_type",
    "request_id",
    "invocation_id",
    "attempt_id",
    "endpoint_id",
    "endpoint_instance_id",
    "operation",
    "sequence",
    "payload_json",
)


class ToolProtocolError(ValueError):
    """带稳定错误码与文档路径的 ToolEndpoint 协议错误。"""

    def __init__(self, code: str, message: str, *, path: str | None = None) -> None:
        self.code = code
        self.message = message
        self.path = path
        location = f" at {path}" if path is not None else ""
        super().__init__(f"{code}{location}: {message}")


def _invalid_payload(message: str, path: str) -> ToolProtocolError:
    return ToolProtocolError("FORGE_PROTOCOL_INVALID_PAYLOAD", message, path=path)


def _invalid_message(message: str, path: str) -> ToolProtocolError:
    return ToolProtocolError("FORGE_PROTOCOL_INVALID_MESSAGE", message, path=path)


def _is_blank(value: str) -> bool:
    return not value or not value.strip()


def _check_text(value: Any, path: str, *, payload: bool) -> str:
    if not isinstance(value, str) or _is_blank(value):
        raise _invalid_payload("must be a non-empty string", path) if payload else _invalid_message(
            "must be a non-empty string", path
        )
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        raise (
            _invalid_payload("must contain valid Unicode scalar values", path)
            if payload
            else _invalid_message("must contain valid Unicode scalar values", path)
        )
    return value


def _json_copy(value: Any, path: str, depth: int = 0) -> Any:
    if depth > MAX_JSON_DEPTH:
        raise _invalid_payload(f"JSON nesting exceeds {MAX_JSON_DEPTH}", path)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            raise _invalid_payload("must contain valid Unicode scalar values", path)
        return value
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_JSON_INTEGER:
            raise _invalid_payload(
                f"integer exceeds interoperable range ±{MAX_SAFE_JSON_INTEGER}", path
            )
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _invalid_payload("floating-point values must be finite", path)
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                raise _invalid_payload("object keys must be strings", path)
            if any(0xD800 <= ord(ch) <= 0xDFFF for ch in key):
                raise _invalid_payload("keys must contain valid Unicode scalar values", path)
            result[key] = _json_copy(nested, f"{path}.{key}", depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [
            _json_copy(nested, f"{path}[{index}]", depth + 1)
            for index, nested in enumerate(value)
        ]
    raise _invalid_payload(f"unsupported JSON value: {type(value).__name__}", path)


# ------------------------------------------------------------------ payload helpers


def _obj(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _invalid_payload("must be an object", path)
    return value


def _fields(
    value: Mapping[str, Any],
    *,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
    path: str,
) -> None:
    expected = required | optional
    unknown = sorted(set(value) - expected)
    missing = sorted(required - set(value))
    if unknown or missing:
        details = []
        if unknown:
            details.append(f"unknown fields: {', '.join(unknown)}")
        if missing:
            details.append(f"missing fields: {', '.join(missing)}")
        raise _invalid_payload("; ".join(details), path)


def _text_field(value: Any, path: str) -> str:
    return _check_text(value, path, payload=True)


def _bool_field(value: Any, path: str) -> bool:
    if type(value) is not bool:
        raise _invalid_payload("must be a bool", path)
    return value


def _int_field(value: Any, path: str, *, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise _invalid_payload(f"must be an integer in [{minimum}, {maximum}]", path)
    return value


def _validate_tool_error_obj(value: Any, path: str) -> Mapping[str, Any]:
    item = _obj(value, path)
    _fields(item, required=frozenset(("code", "message", "retryable", "details")), path=path)
    _text_field(item["code"], f"{path}.code")
    _text_field(item["message"], f"{path}.message")
    _bool_field(item["retryable"], f"{path}.retryable")
    _obj(item["details"], f"{path}.details")
    return item


def _validate_tool_result_obj(value: Any, path: str) -> Mapping[str, Any]:
    item = _obj(value, path)
    _fields(
        item,
        required=frozenset(("status", "outputs")),
        optional=frozenset(("error",)),
        path=path,
    )
    status = item["status"]
    if not isinstance(status, str) or status not in TOOL_RESULT_STATUSES:
        raise _invalid_payload(f"unsupported tool result status: {status!r}", f"{path}.status")
    _obj(item["outputs"], f"{path}.outputs")
    requires_error = status in ("failed", "unknown")
    has_error = "error" in item
    if requires_error and not has_error:
        raise _invalid_payload(f"a {status} tool result must contain an error", path)
    if not requires_error and has_error:
        raise _invalid_payload(f"a {status} tool result must not contain an error", path)
    if has_error:
        _validate_tool_error_obj(item["error"], f"{path}.error")
    return item


def _validate_descriptor(payload: Mapping[str, Any], endpoint_id: str) -> None:
    _fields(payload, required=frozenset(("descriptor",)), path="payload")
    desc = _obj(payload["descriptor"], "payload.descriptor")
    _fields(
        desc,
        required=frozenset(("protocol_version", "endpoint_id", "operations")),
        path="payload.descriptor",
    )
    if desc["protocol_version"] != TOOL_ENDPOINT_PROTOCOL:
        raise ToolProtocolError(
            "FORGE_PROTOCOL_UNSUPPORTED_VERSION",
            f"expected {TOOL_ENDPOINT_PROTOCOL!r}, found {desc['protocol_version']!r}",
            path="payload.descriptor.protocol_version",
        )
    desc_endpoint = _text_field(desc["endpoint_id"], "payload.descriptor.endpoint_id")
    if desc_endpoint != endpoint_id:
        raise _invalid_payload(
            "descriptor endpoint_id must match envelope endpoint_id",
            "payload.descriptor.endpoint_id",
        )
    raw_operations = desc["operations"]
    if not isinstance(raw_operations, list) or not raw_operations:
        raise _invalid_payload("must be a non-empty array", "payload.descriptor.operations")
    names: set[str] = set()
    for index, raw_op in enumerate(raw_operations):
        path = f"payload.descriptor.operations[{index}]"
        op = _obj(raw_op, path)
        _fields(
            op,
            required=frozenset(
                (
                    "name",
                    "semantics",
                    "cancellable",
                    "stoppable",
                    "status_supported",
                    "max_concurrency",
                )
            ),
            path=path,
        )
        name = _text_field(op["name"], f"{path}.name")
        if name in names:
            raise _invalid_payload("operation names must be unique within an endpoint", f"{path}.name")
        names.add(name)
        semantics = op["semantics"]
        if not isinstance(semantics, str) or semantics not in TOOL_SEMANTICS:
            raise _invalid_payload(f"unsupported tool semantics: {semantics!r}", f"{path}.semantics")
        cancellable = _bool_field(op["cancellable"], f"{path}.cancellable")
        stoppable = _bool_field(op["stoppable"], f"{path}.stoppable")
        status_supported = _bool_field(op["status_supported"], f"{path}.status_supported")
        _int_field(
            op["max_concurrency"],
            f"{path}.max_concurrency",
            minimum=1,
            maximum=MAX_SAFE_JSON_INTEGER,
        )
        if semantics == "query" and (cancellable or stoppable or status_supported):
            raise _invalid_payload("query operations do not support control or status", path)
        if semantics == "action":
            if stoppable:
                raise _invalid_payload("action operations must not be stoppable", path)
            if not status_supported:
                raise _invalid_payload("action operations must support status", path)
        if semantics == "session":
            if cancellable:
                raise _invalid_payload("session operations must not be cancellable", path)
            if not status_supported:
                raise _invalid_payload("session operations must support status", path)


def _validate_payload(message_type: str, payload: Mapping[str, Any], *, endpoint_id: str) -> None:
    if message_type == "endpoint.register":
        _validate_descriptor(payload, endpoint_id)
    elif message_type in ("endpoint.unregister", "tool.status.request", "tool.result.request"):
        _fields(payload, required=frozenset(), path="payload")
    elif message_type == "endpoint.status":
        _fields(payload, required=frozenset(("status",)), path="payload")
        status = _obj(payload["status"], "payload.status")
        _fields(
            status,
            required=frozenset(("state", "active_invocations", "details")),
            path="payload.status",
        )
        if not isinstance(status["state"], str) or status["state"] not in ENDPOINT_STATES:
            raise _invalid_payload(f"unsupported endpoint state: {status['state']!r}", "payload.status.state")
        _int_field(
            status["active_invocations"],
            "payload.status.active_invocations",
            minimum=0,
            maximum=MAX_SAFE_JSON_INTEGER,
        )
        _obj(status["details"], "payload.status.details")
    elif message_type == "endpoint.registry.response":
        _fields(
            payload,
            required=frozenset(("operation", "status", "registry_revision")),
            optional=frozenset(("lease_ttl_ms", "error")),
            path="payload",
        )
        operation = payload["operation"]
        if operation not in ("register", "unregister"):
            raise _invalid_payload(
                f"unsupported endpoint registry operation: {operation!r}", "payload.operation"
            )
        status = payload["status"]
        if status not in ("accepted", "rejected"):
            raise _invalid_payload(
                f"unsupported endpoint registry response status: {status!r}", "payload.status"
            )
        _int_field(
            payload["registry_revision"],
            "payload.registry_revision",
            minimum=0,
            maximum=MAX_SAFE_JSON_INTEGER,
        )
        if "lease_ttl_ms" in payload:
            _int_field(
                payload["lease_ttl_ms"],
                "payload.lease_ttl_ms",
                minimum=1,
                maximum=MAX_SAFE_JSON_INTEGER,
            )
        if "error" in payload:
            _validate_tool_error_obj(payload["error"], "payload.error")
        if status == "rejected":
            if "lease_ttl_ms" in payload:
                raise _invalid_payload(
                    "a rejected registry response must not contain lease_ttl_ms",
                    "payload.lease_ttl_ms",
                )
            if "error" not in payload:
                raise _invalid_payload(
                    "a rejected registry response must contain an error", "payload.error"
                )
        else:
            if "error" in payload:
                raise _invalid_payload(
                    "an accepted registry response must not contain an error", "payload.error"
                )
            if operation == "register" and "lease_ttl_ms" not in payload:
                raise _invalid_payload(
                    "an accepted register response must contain lease_ttl_ms",
                    "payload.lease_ttl_ms",
                )
            if operation == "unregister" and "lease_ttl_ms" in payload:
                raise _invalid_payload(
                    "an accepted unregister response must not contain lease_ttl_ms",
                    "payload.lease_ttl_ms",
                )
    elif message_type == "tool.invoke.request":
        _fields(payload, required=frozenset(("arguments", "context")), path="payload")
        _obj(payload["arguments"], "payload.arguments")
        context = _obj(payload["context"], "payload.context")
        _fields(
            context,
            required=frozenset(("tool_id", "implementation_id", "metadata")),
            optional=frozenset(("caller_id", "deadline_ms")),
            path="payload.context",
        )
        _text_field(context["tool_id"], "payload.context.tool_id")
        _text_field(context["implementation_id"], "payload.context.implementation_id")
        _obj(context["metadata"], "payload.context.metadata")
        if "caller_id" in context:
            _text_field(context["caller_id"], "payload.context.caller_id")
        if "deadline_ms" in context:
            _int_field(
                context["deadline_ms"],
                "payload.context.deadline_ms",
                minimum=0,
                maximum=MAX_SAFE_JSON_INTEGER,
            )
    elif message_type == "tool.invoke.response":
        outcome = payload.get("outcome")
        if outcome == "completed":
            _fields(payload, required=frozenset(("outcome", "result")), path="payload")
            _validate_tool_result_obj(payload["result"], "payload.result")
        elif outcome == "accepted":
            _fields(payload, required=frozenset(("outcome", "accepted")), path="payload")
            accepted = _obj(payload["accepted"], "payload.accepted")
            _fields(accepted, required=frozenset(("details",)), path="payload.accepted")
            _obj(accepted["details"], "payload.accepted.details")
        elif outcome == "rejected":
            _fields(payload, required=frozenset(("outcome", "error")), path="payload")
            _validate_tool_error_obj(payload["error"], "payload.error")
        else:
            raise _invalid_payload(
                "outcome must be completed, accepted, or rejected", "payload.outcome"
            )
    elif message_type == "tool.status.response":
        _fields(payload, required=frozenset(("status",)), path="payload")
        status = _obj(payload["status"], "payload.status")
        _fields(
            status,
            required=frozenset(("phase", "details")),
            optional=frozenset(("error",)),
            path="payload.status",
        )
        phase = status["phase"]
        if not isinstance(phase, str) or phase not in EXECUTION_PHASES:
            raise _invalid_payload(f"unsupported execution phase: {phase!r}", "payload.status.phase")
        _obj(status["details"], "payload.status.details")
        requires_error = phase in ("failed", "unknown")
        has_error = "error" in status
        if requires_error and not has_error:
            raise _invalid_payload(
                f"a {phase} execution status must contain an error", "payload.status"
            )
        if not requires_error and has_error:
            raise _invalid_payload(
                "only a failed or unknown execution status may contain an error", "payload.status"
            )
        if has_error:
            _validate_tool_error_obj(status["error"], "payload.status.error")
    elif message_type == "tool.result.response":
        _fields(payload, required=frozenset(("status",)), optional=frozenset(("result",)), path="payload")
        status = payload["status"]
        if not isinstance(status, str) or status not in TOOL_RESULT_RESPONSE_STATUSES:
            raise _invalid_payload(
                f"unsupported result response status: {status!r}", "payload.status"
            )
        if status == "available":
            if "result" not in payload:
                raise _invalid_payload(
                    "an available result response must contain a result", "payload.result"
                )
            _validate_tool_result_obj(payload["result"], "payload.result")
        elif "result" in payload:
            raise _invalid_payload(
                "only an available result response may contain a result", "payload.result"
            )
    elif message_type == "tool.control.request":
        _fields(payload, required=frozenset(("command",)), optional=frozenset(("reason",)), path="payload")
        command = payload["command"]
        if command not in TOOL_CONTROL_COMMANDS:
            raise _invalid_payload("command must be cancel or stop", "payload.command")
        if "reason" in payload:
            _text_field(payload["reason"], "payload.reason")
    elif message_type == "tool.control.response":
        _fields(payload, required=frozenset(("response",)), path="payload")
        response = _obj(payload["response"], "payload.response")
        _fields(
            response,
            required=frozenset(("command", "status", "details")),
            optional=frozenset(("error",)),
            path="payload.response",
        )
        command = response["command"]
        if command not in TOOL_CONTROL_COMMANDS:
            raise _invalid_payload(
                f"unsupported tool control command: {command!r}", "payload.response.command"
            )
        status = response["status"]
        if not isinstance(status, str) or status not in TOOL_CONTROL_STATUSES:
            raise _invalid_payload(
                f"unsupported tool control status: {status!r}", "payload.response.status"
            )
        _obj(response["details"], "payload.response.details")
        has_error = "error" in response
        if status == "rejected":
            if not has_error:
                raise _invalid_payload(
                    "a rejected control response must contain an error", "payload.response.error"
                )
        elif has_error:
            raise _invalid_payload(
                "only a rejected control response may contain an error", "payload.response.error"
            )
        if has_error:
            _validate_tool_error_obj(response["error"], "payload.response.error")
    elif message_type == "tool.event":
        _fields(payload, required=frozenset(("type", "data")), path="payload")
        event_type = payload["type"]
        if not isinstance(event_type, str) or event_type not in TOOL_EVENT_TYPES:
            raise _invalid_payload(f"unsupported tool event type: {event_type!r}", "payload.type")
        _obj(payload["data"], "payload.data")
    elif message_type == "tool.error":
        _fields(payload, required=frozenset(("error",)), path="payload")
        _validate_tool_error_obj(payload["error"], "payload.error")


@dataclass(frozen=True)
class ToolEnvelope:
    """经严格校验、JSON 兼容的 ToolEndpoint 协议信封。"""

    message_type: str
    endpoint_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    protocol: str = TOOL_ENDPOINT_PROTOCOL
    request_id: str | None = None
    invocation_id: str | None = None
    attempt_id: str | None = None
    endpoint_instance_id: str | None = None
    operation: str | None = None
    sequence: int | None = None

    def __post_init__(self) -> None:
        if self.protocol != TOOL_ENDPOINT_PROTOCOL:
            raise ToolProtocolError(
                "FORGE_PROTOCOL_UNSUPPORTED_VERSION",
                f"expected {TOOL_ENDPOINT_PROTOCOL!r}, found {self.protocol!r}",
                path="protocol",
            )
        if not isinstance(self.message_type, str) or self.message_type not in TOOL_MESSAGE_TYPES:
            raise ToolProtocolError(
                "FORGE_PROTOCOL_UNKNOWN_MESSAGE_TYPE",
                f"unsupported message type: {self.message_type!r}",
                path="message_type",
            )
        if not isinstance(self.payload, Mapping):
            raise _invalid_payload("must be a JSON object", "payload")

        _check_text(self.endpoint_id, "endpoint_id", payload=False)
        if self.endpoint_instance_id is None:
            if self.message_type in _MANAGEMENT_MESSAGES:
                raise _invalid_message(
                    "must be present for endpoint management messages",
                    "endpoint_instance_id",
                )
        else:
            _check_text(self.endpoint_instance_id, "endpoint_instance_id", payload=False)

        if self.message_type in _TOOL_MESSAGES:
            _check_text(self.invocation_id, "invocation_id", payload=False)
            _check_text(self.attempt_id, "attempt_id", payload=False)
            _check_text(self.operation, "operation", payload=False)
            if self.message_type == "tool.event":
                if self.request_id is not None:
                    raise _invalid_message("must be omitted for tool.event", "request_id")
                if (
                    type(self.sequence) is not int
                    or not 0 <= self.sequence <= MAX_SAFE_JSON_INTEGER
                ):
                    raise _invalid_message(
                        f"must be an integer in [0, {MAX_SAFE_JSON_INTEGER}]", "sequence"
                    )
            else:
                _check_text(self.request_id, "request_id", payload=False)
                if self.sequence is not None:
                    raise _invalid_message("must be omitted for non-event messages", "sequence")
        else:
            if self.message_type in _MANAGEMENT_REQUIRING_REQUEST_ID:
                _check_text(self.request_id, "request_id", payload=False)
            elif self.message_type == "endpoint.status":
                if self.request_id is not None:
                    raise _invalid_message(
                        "must be omitted for unsolicited endpoint.status", "request_id"
                    )
            for field_name in ("invocation_id", "attempt_id", "operation", "sequence"):
                if getattr(self, field_name) is not None:
                    raise _invalid_message(
                        "must be omitted for endpoint management messages", field_name
                    )

        normalized = _json_copy(self.payload, "payload")
        if not isinstance(normalized, Mapping):
            raise _invalid_payload("must be a JSON object", "payload")
        object.__setattr__(self, "payload", normalized)
        _validate_payload(self.message_type, self.payload, endpoint_id=self.endpoint_id)

    def to_dict(self) -> dict[str, Any]:
        """返回 JSON 兼容 object（缺省的可选字段不出现）。"""
        value: dict[str, Any] = {
            "protocol": self.protocol,
            "message_type": self.message_type,
            "endpoint_id": self.endpoint_id,
            "payload": dict(self.payload),
        }
        for field_name in (
            "request_id",
            "endpoint_instance_id",
            "invocation_id",
            "attempt_id",
            "operation",
            "sequence",
        ):
            field_value = getattr(self, field_name)
            if field_value is not None:
                value[field_name] = field_value
        return value


# ------------------------------------------------------------------------ builders


def make_tool_error(
    code: str,
    message: str,
    *,
    retryable: bool = False,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构造严格的 ToolError payload 片段。"""
    return {
        "code": code,
        "message": message,
        "retryable": bool(retryable),
        "details": dict(details or {}),
    }


def make_registration_envelope(
    descriptor: Mapping[str, Any],
    *,
    endpoint_instance_id: str,
    request_id: str,
) -> ToolEnvelope:
    """构造 ``endpoint.register``（周期性发送以续租约）。"""
    if not isinstance(descriptor, Mapping):
        raise TypeError("descriptor must be a mapping")
    endpoint_id = descriptor.get("endpoint_id")
    if not isinstance(endpoint_id, str) or not endpoint_id.strip():
        raise _invalid_payload(
            "descriptor.endpoint_id must be a non-empty string",
            "payload.descriptor.endpoint_id",
        )
    return ToolEnvelope(
        protocol=TOOL_ENDPOINT_PROTOCOL,
        message_type="endpoint.register",
        request_id=request_id,
        endpoint_id=endpoint_id,
        endpoint_instance_id=endpoint_instance_id,
        payload={"descriptor": descriptor},
    )


_RESPONSE_REQUEST_TYPES = {
    "tool.invoke.response": "tool.invoke.request",
    "tool.status.response": "tool.status.request",
    "tool.result.response": "tool.result.request",
    "tool.control.response": "tool.control.request",
}
_REQUEST_TYPES_FOR_ERROR = frozenset(_RESPONSE_REQUEST_TYPES.values())


def _response_envelope(
    request: ToolEnvelope, message_type: str, payload: Mapping[str, Any]
) -> ToolEnvelope:
    if not isinstance(request, ToolEnvelope):
        raise TypeError("request must be a ToolEnvelope")
    expected = _RESPONSE_REQUEST_TYPES.get(message_type)
    if expected != request.message_type:
        raise ValueError(f"{message_type} requires a {expected} envelope")
    return ToolEnvelope(
        protocol=TOOL_ENDPOINT_PROTOCOL,
        message_type=message_type,
        request_id=request.request_id,
        invocation_id=request.invocation_id,
        attempt_id=request.attempt_id,
        endpoint_id=request.endpoint_id,
        endpoint_instance_id=request.endpoint_instance_id,
        operation=request.operation,
        payload=payload,
    )


def make_invoke_result_envelope(
    request: ToolEnvelope,
    *,
    status: str = "succeeded",
    outputs: Any = None,
    error: Mapping[str, Any] | None = None,
) -> ToolEnvelope:
    """Query 终态响应（``outcome=completed`` + ToolResult）。"""
    result: dict[str, Any] = {
        "status": status,
        "outputs": {} if outputs is None else outputs,
    }
    if error is not None:
        result["error"] = error
    return _response_envelope(
        request,
        "tool.invoke.response",
        {"outcome": "completed", "result": result},
    )


def make_invoke_accepted_envelope(
    request: ToolEnvelope, *, details: Mapping[str, Any] | None = None
) -> ToolEnvelope:
    """Session 受理响应（``outcome=accepted``）。"""
    return _response_envelope(
        request,
        "tool.invoke.response",
        {"outcome": "accepted", "accepted": {"details": dict(details or {})}},
    )


def make_invoke_rejected_envelope(
    request: ToolEnvelope, error: Mapping[str, Any]
) -> ToolEnvelope:
    """Session/Query 受理前拒绝（``outcome=rejected`` + ToolError）。"""
    return _response_envelope(
        request,
        "tool.invoke.response",
        {"outcome": "rejected", "error": error},
    )


def make_status_response_envelope(
    request: ToolEnvelope,
    phase: str,
    *,
    details: Mapping[str, Any] | None = None,
    error: Mapping[str, Any] | None = None,
) -> ToolEnvelope:
    status: dict[str, Any] = {"phase": phase, "details": dict(details or {})}
    if error is not None:
        status["error"] = error
    return _response_envelope(request, "tool.status.response", {"status": status})


def make_pending_result_response_envelope(request: ToolEnvelope) -> ToolEnvelope:
    return _response_envelope(request, "tool.result.response", {"status": "pending"})


def make_not_found_result_response_envelope(request: ToolEnvelope) -> ToolEnvelope:
    return _response_envelope(request, "tool.result.response", {"status": "not_found"})


def make_available_result_response_envelope(
    request: ToolEnvelope,
    *,
    status: str,
    outputs: Any,
    error: Mapping[str, Any] | None = None,
) -> ToolEnvelope:
    result: dict[str, Any] = {"status": status, "outputs": outputs}
    if error is not None:
        result["error"] = error
    return _response_envelope(
        request, "tool.result.response", {"status": "available", "result": result}
    )


def make_control_response_envelope(
    request: ToolEnvelope,
    *,
    command: str,
    status: str,
    details: Mapping[str, Any] | None = None,
    error: Mapping[str, Any] | None = None,
) -> ToolEnvelope:
    if request.message_type != "tool.control.request":
        raise ValueError("control response requires a tool.control.request envelope")
    request_command = request.payload.get("command")
    if command != request_command:
        raise ValueError("control response command must match request command")
    response: dict[str, Any] = {
        "command": command,
        "status": status,
        "details": dict(details or {}),
    }
    if error is not None:
        response["error"] = error
    return _response_envelope(request, "tool.control.response", {"response": response})


def make_error_envelope(request: ToolEnvelope, error: Mapping[str, Any]) -> ToolEnvelope:
    """与执行请求关联的 ``tool.error`` 响应。"""
    if not isinstance(request, ToolEnvelope):
        raise TypeError("request must be a ToolEnvelope")
    if request.message_type not in _REQUEST_TYPES_FOR_ERROR:
        raise ValueError("tool.error requires an execution request envelope")
    return ToolEnvelope(
        protocol=TOOL_ENDPOINT_PROTOCOL,
        message_type="tool.error",
        request_id=request.request_id,
        invocation_id=request.invocation_id,
        attempt_id=request.attempt_id,
        endpoint_id=request.endpoint_id,
        endpoint_instance_id=request.endpoint_instance_id,
        operation=request.operation,
        payload={"error": error},
    )


# -------------------------------------------------------------------------- parsers


def parse_invoke_request(envelope: ToolEnvelope) -> tuple[dict[str, Any], dict[str, Any]]:
    if envelope.message_type != "tool.invoke.request":
        raise ValueError("envelope must be tool.invoke.request")
    return (
        dict(envelope.payload["arguments"]),
        dict(envelope.payload["context"]),
    )


def parse_control_request(envelope: ToolEnvelope) -> tuple[str, str | None]:
    if envelope.message_type != "tool.control.request":
        raise ValueError("envelope must be tool.control.request")
    return envelope.payload["command"], envelope.payload.get("reason")


def parse_registry_response(envelope: ToolEnvelope) -> dict[str, Any]:
    if envelope.message_type != "endpoint.registry.response":
        raise ValueError("envelope must be endpoint.registry.response")
    return dict(envelope.payload)


def _from_mapping(data: Mapping[str, Any]) -> ToolEnvelope:
    unknown = sorted(set(data) - _ENVELOPE_KEYS)
    if unknown:
        raise _invalid_message(f"unknown envelope field(s): {unknown}", "envelope")
    for required in ("protocol", "message_type", "endpoint_id", "payload"):
        if required not in data:
            raise _invalid_message(f"missing envelope field: {required}", required)
    payload = data["payload"]
    if not isinstance(payload, Mapping):
        raise _invalid_payload("must be a JSON object", "payload")
    return ToolEnvelope(
        protocol=data["protocol"],
        message_type=data["message_type"],
        endpoint_id=data["endpoint_id"],
        payload=payload,
        request_id=data.get("request_id"),
        invocation_id=data.get("invocation_id"),
        attempt_id=data.get("attempt_id"),
        endpoint_instance_id=data.get("endpoint_instance_id"),
        operation=data.get("operation"),
        sequence=data.get("sequence"),
    )


def _from_tool_message(message: Any) -> ToolEnvelope:
    try:
        payload = message.payload()
    except Exception as exc:  # noqa: BLE001 - forge_msgs 反序列化错误统一成协议错误
        raise _invalid_payload(f"cannot decode ToolMessage payload: {exc}", "payload") from exc
    if not isinstance(payload, Mapping):
        raise _invalid_payload("must be a JSON object", "payload")
    return ToolEnvelope(
        protocol=message.protocol,
        message_type=message.message_type,
        endpoint_id=message.endpoint_id,
        payload=payload,
        request_id=message.request_id,
        invocation_id=message.invocation_id,
        attempt_id=message.attempt_id,
        endpoint_instance_id=message.endpoint_instance_id,
        operation=message.operation,
        sequence=message.sequence,
    )


def _from_arrow(value: Any) -> ToolEnvelope:
    try:
        import pyarrow as pa
    except ImportError as exc:
        raise _invalid_message(
            "pyarrow is required to decode Arrow ToolMessage carriers", "payload"
        ) from exc
    try:
        if isinstance(value, pa.RecordBatch):
            batch = value
        elif isinstance(value, pa.Table):
            if value.num_rows != 1:
                raise _invalid_message(
                    f"Arrow message must have 1 row, found {value.num_rows}", "payload"
                )
            table = value.combine_chunks()
            batches = table.to_batches()
            if len(batches) != 1:
                raise _invalid_message("Arrow message must be a single batch", "payload")
            batch = batches[0]
        elif isinstance(value, pa.StructArray):
            struct_type = value.type
            batch = pa.RecordBatch.from_arrays(
                [value.field(i) for i in range(struct_type.num_fields)],
                names=[struct_type.field(i).name for i in range(struct_type.num_fields)],
            )
        elif isinstance(value, (bytes, bytearray, memoryview)):
            batch = pa.ipc.open_stream(bytes(value)).read_next_batch()
        else:
            raise _invalid_message(
                f"unsupported Arrow carrier: {type(value).__name__}", "payload"
            )
    except ToolProtocolError:
        raise
    except Exception as exc:  # noqa: BLE001 - pyarrow 解码错误统一成协议错误
        raise _invalid_message(f"cannot decode Arrow ToolMessage: {exc}", "payload") from exc
    if batch.num_rows != 1:
        raise _invalid_message(
            f"Arrow message must have 1 row, found {batch.num_rows}", "payload"
        )
    names = list(batch.schema.names)
    missing = [name for name in _ARROW_COLUMNS if name not in names]
    extra = [name for name in names if name not in _ARROW_COLUMNS]
    if missing or extra:
        raise _invalid_message(
            f"unexpected ToolMessage schema columns: missing={missing} extra={extra}",
            "payload",
        )
    row = {name: batch[name][0].as_py() for name in _ARROW_COLUMNS}
    payload_json = row.pop("payload_json")
    if not isinstance(payload_json, str):
        raise _invalid_payload("payload_json must be a string", "payload")
    try:
        payload = json.loads(payload_json)
    except json.JSONDecodeError as exc:
        raise _invalid_payload(f"payload_json is not valid JSON: {exc}", "payload") from exc
    if not isinstance(payload, Mapping):
        raise _invalid_payload("must be a JSON object", "payload")
    return ToolEnvelope(
        protocol=row["protocol"],
        message_type=row["message_type"],
        endpoint_id=row["endpoint_id"],
        payload=payload,
        request_id=row["request_id"],
        invocation_id=row["invocation_id"],
        attempt_id=row["attempt_id"],
        endpoint_instance_id=row["endpoint_instance_id"],
        operation=row["operation"],
        sequence=row["sequence"],
    )


def _is_arrow_value(value: Any) -> bool:
    try:
        import pyarrow as pa
    except ImportError:
        return False
    return isinstance(value, (pa.RecordBatch, pa.Table, pa.StructArray))


def parse_envelope(value: Any) -> ToolEnvelope:
    """把 Dora 输入负载（Arrow / ToolMessage / dict / JSON）解析成 ToolEnvelope。"""
    if isinstance(value, ToolEnvelope):
        return value
    if isinstance(value, Mapping):
        return _from_mapping(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _from_arrow(raw)
        if not isinstance(data, Mapping):
            raise _invalid_payload("envelope JSON must be an object", "payload")
        return _from_mapping(data)
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except json.JSONDecodeError as exc:
            raise _invalid_message(f"invalid JSON envelope: {exc}", "payload") from exc
        if not isinstance(data, Mapping):
            raise _invalid_payload("envelope JSON must be an object", "payload")
        return _from_mapping(data)
    try:
        from forge_msgs import ToolMessage
    except ImportError:
        ToolMessage = None  # type: ignore[assignment]
    if ToolMessage is not None and isinstance(value, ToolMessage):
        return _from_tool_message(value)
    if _is_arrow_value(value):
        return _from_arrow(value)
    raise _invalid_message(
        f"unsupported carrier type: {type(value).__name__}", "payload"
    )


# ------------------------------------------------------------------------- encoders


def _record_batch_from_envelope(envelope: ToolEnvelope, pa: Any) -> Any:
    payload_json = json.dumps(
        envelope.payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    columns: dict[str, Any] = {
        "protocol": pa.array([envelope.protocol], type=pa.string()),
        "message_type": pa.array([envelope.message_type], type=pa.string()),
        "request_id": pa.array([envelope.request_id], type=pa.string()),
        "invocation_id": pa.array([envelope.invocation_id], type=pa.string()),
        "attempt_id": pa.array([envelope.attempt_id], type=pa.string()),
        "endpoint_id": pa.array([envelope.endpoint_id], type=pa.string()),
        "endpoint_instance_id": pa.array([envelope.endpoint_instance_id], type=pa.string()),
        "operation": pa.array([envelope.operation], type=pa.string()),
        "sequence": pa.array([envelope.sequence], type=pa.int64()),
        "payload_json": pa.array([payload_json], type=pa.string()),
    }
    return pa.RecordBatch.from_arrays(
        [columns[name] for name in _ARROW_COLUMNS], names=list(_ARROW_COLUMNS)
    )


def encode_envelope(envelope: ToolEnvelope) -> Any:
    """把 ToolEnvelope 编成 Dora 可发送的 Arrow ToolMessage（无 pyarrow 时回退 dict）。"""
    if not isinstance(envelope, ToolEnvelope):
        raise TypeError("envelope must be a ToolEnvelope")
    try:
        import pyarrow as pa
    except ImportError:
        return envelope.to_dict()
    try:
        from forge_msgs import ToolMessage
    except ImportError:
        return _record_batch_from_envelope(envelope, pa)
    try:
        message = ToolMessage.from_payload(
            message_type=envelope.message_type,
            request_id=envelope.request_id,
            invocation_id=envelope.invocation_id,
            attempt_id=envelope.attempt_id,
            endpoint_id=envelope.endpoint_id,
            endpoint_instance_id=envelope.endpoint_instance_id,
            operation=envelope.operation,
            sequence=envelope.sequence,
            payload=envelope.payload,
        )
        return message.to_arrow()
    except (TypeError, ValueError) as exc:
        raise _invalid_payload(f"forge_msgs encode failed: {exc}", "payload") from exc


__all__ = [
    "ENDPOINT_STATES",
    "EXECUTION_PHASES",
    "MAX_SAFE_JSON_INTEGER",
    "TOOL_CONTROL_COMMANDS",
    "TOOL_CONTROL_STATUSES",
    "TOOL_ENDPOINT_PROTOCOL",
    "TOOL_EVENT_TYPES",
    "TOOL_MESSAGE_TYPES",
    "TOOL_RESULT_RESPONSE_STATUSES",
    "TOOL_RESULT_STATUSES",
    "TOOL_SEMANTICS",
    "ToolEnvelope",
    "ToolProtocolError",
    "encode_envelope",
    "make_available_result_response_envelope",
    "make_control_response_envelope",
    "make_error_envelope",
    "make_invoke_accepted_envelope",
    "make_invoke_rejected_envelope",
    "make_invoke_result_envelope",
    "make_not_found_result_response_envelope",
    "make_pending_result_response_envelope",
    "make_registration_envelope",
    "make_status_response_envelope",
    "make_tool_error",
    "parse_control_request",
    "parse_envelope",
    "parse_invoke_request",
    "parse_registry_response",
]
