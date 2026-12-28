"""Forge ToolEndpoint 消息编解码与严格校验测试。"""

from __future__ import annotations

import json

import pytest

from crossbench_eval.dora.config import DoraNodeConfig
from crossbench_eval.dora.messages import (
    TOOL_ENDPOINT_PROTOCOL,
    ToolEnvelope,
    ToolProtocolError,
    encode_envelope,
    make_available_result_response_envelope,
    make_control_response_envelope,
    make_error_envelope,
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
from dora_helpers import control_request, invoke_request, result_request, status_request

ENDPOINT = "crossbench.controller"
INSTANCE = "inst-test"
REGISTER_DESCRIPTOR = DoraNodeConfig().descriptor_payload()["descriptor"]


def test_registration_roundtrip_all_carriers():
    registration = make_registration_envelope(
        REGISTER_DESCRIPTOR, endpoint_instance_id=INSTANCE, request_id="register-1"
    )
    wire = encode_envelope(registration)
    assert parse_envelope(wire) == registration
    assert parse_envelope(registration) is registration
    as_dict = registration.to_dict()
    assert as_dict["protocol"] == TOOL_ENDPOINT_PROTOCOL
    assert parse_envelope(as_dict) == registration
    assert parse_envelope(json.dumps(as_dict)) == registration
    assert parse_envelope(json.dumps(as_dict).encode("utf-8")) == registration

    operation_names = [
        op["name"] for op in registration.payload["descriptor"]["operations"]
    ]
    assert operation_names == ["describe", "run", "report"]


def test_arrow_carrier_layout_and_struct_array():
    pa = pytest.importorskip("pyarrow")
    registration = make_registration_envelope(
        REGISTER_DESCRIPTOR, endpoint_instance_id=INSTANCE, request_id="register-1"
    )
    batch = encode_envelope(registration)
    assert isinstance(batch, pa.RecordBatch)
    assert batch.schema.names == [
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
    ]
    assert parse_envelope(batch) == registration

    columns = [batch[name] for name in batch.schema.names]
    struct = pa.StructArray.from_arrays(columns, names=batch.schema.names)
    assert parse_envelope(struct) == registration
    table = pa.Table.from_batches([batch])
    assert parse_envelope(table) == registration

    bad = pa.RecordBatch.from_arrays(
        [pa.array(["x"]) for _ in batch.schema.names], names=batch.schema.names
    )
    with pytest.raises(ToolProtocolError):
        parse_envelope(bad)


def test_forge_msgs_tool_message_roundtrip_if_installed():
    forge_msgs = pytest.importorskip("forge_msgs")
    registration = make_registration_envelope(
        REGISTER_DESCRIPTOR, endpoint_instance_id=INSTANCE, request_id="register-1"
    )
    wire = encode_envelope(registration)
    if not hasattr(wire, "schema"):
        pytest.skip("pyarrow 不可用，encode_envelope 返回 dict 回退")
    message = forge_msgs.ToolMessage.from_arrow(wire)
    assert parse_envelope(message) == registration


def test_query_invoke_and_response_envelopes():
    request = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="describe",
        invocation_id="inv-1",
        attempt_id="att-1",
        request_id="req-1",
        arguments={"profiles": {"robodojo": "smolvla"}},
    )
    arguments, context = parse_invoke_request(request)
    assert arguments == {"profiles": {"robodojo": "smolvla"}}
    assert context["tool_id"] == "crossbench.benchmark.describe"
    assert context["metadata"] == {}

    completed = make_invoke_result_envelope(
        request, status="succeeded", outputs={"benchmarks": {}}
    )
    payload = completed.payload
    assert payload["outcome"] == "completed"
    assert payload["result"]["status"] == "succeeded"
    assert payload["result"]["outputs"] == {"benchmarks": {}}
    for field in (
        "request_id",
        "invocation_id",
        "attempt_id",
        "endpoint_id",
        "endpoint_instance_id",
        "operation",
    ):
        assert getattr(completed, field) == getattr(request, field)
    assert parse_envelope(encode_envelope(completed)) == completed

    failed = make_invoke_result_envelope(
        request,
        status="failed",
        outputs={},
        error=make_tool_error("CROSSBENCH_INVALID_ARGUMENT", "bad"),
    )
    assert failed.payload["result"]["error"]["details"] == {}
    assert parse_envelope(encode_envelope(failed)) == failed

    rejected = make_invoke_rejected_envelope(
        request, make_tool_error("CROSSBENCH_ENDPOINT_BUSY", "busy", retryable=True)
    )
    assert rejected.payload["outcome"] == "rejected"
    assert rejected.payload["error"]["retryable"] is True

    error_env = make_error_envelope(request, make_tool_error("E", "internal"))
    assert error_env.message_type == "tool.error"
    assert error_env.request_id == request.request_id
    assert parse_envelope(encode_envelope(error_env)) == error_env


def test_session_lifecycle_envelopes():
    run_invoke = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-run",
        attempt_id="att-run",
        request_id="req-run",
        arguments={"case_ids": ["case_001"]},
    )
    accepted = make_invoke_accepted_envelope(run_invoke, details={"run_id": "run-1"})
    assert accepted.payload == {
        "outcome": "accepted",
        "accepted": {"details": {"run_id": "run-1"}},
    }
    assert parse_envelope(encode_envelope(accepted)) == accepted

    status_req = status_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-run",
        attempt_id="att-run",
        request_id="req-status",
    )
    for phase in ("running", "stopping", "completed", "stopped"):
        response = make_status_response_envelope(
            status_req, phase, details={"run_id": "run-1"}
        )
        assert response.payload["status"]["phase"] == phase
        assert parse_envelope(encode_envelope(response)) == response
    failed_status = make_status_response_envelope(
        status_req,
        "failed",
        details={"run_id": "run-1"},
        error=make_tool_error("CROSSBENCH_RUN_INCOMPLETE", "missing"),
    )
    assert failed_status.payload["status"]["error"]["code"] == "CROSSBENCH_RUN_INCOMPLETE"

    result_req = result_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-run",
        attempt_id="att-run",
        request_id="req-result",
    )
    pending = make_pending_result_response_envelope(result_req)
    assert pending.payload == {"status": "pending"}
    not_found = make_not_found_result_response_envelope(result_req)
    assert not_found.payload == {"status": "not_found"}
    available = make_available_result_response_envelope(
        result_req,
        status="failed",
        outputs={"run_id": "run-1"},
        error=make_tool_error("CROSSBENCH_RUN_INCOMPLETE", "missing"),
    )
    assert available.payload["status"] == "available"
    assert available.payload["result"]["error"]["details"] == {}
    assert parse_envelope(encode_envelope(available)) == available

    stop_req = control_request(
        "stop",
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="run",
        invocation_id="inv-run",
        attempt_id="att-run",
        request_id="req-stop",
    )
    assert parse_control_request(stop_req) == ("stop", None)
    control_resp = make_control_response_envelope(
        stop_req, command="stop", status="accepted", details={"run_id": "run-1"}
    )
    assert control_resp.payload["response"]["status"] == "accepted"
    assert parse_envelope(encode_envelope(control_resp)) == control_resp
    with pytest.raises(ValueError, match="command"):
        make_control_response_envelope(
            stop_req, command="cancel", status="unsupported"
        )


def test_registry_response_parse():
    envelope = ToolEnvelope(
        message_type="endpoint.registry.response",
        endpoint_id=ENDPOINT,
        endpoint_instance_id=INSTANCE,
        request_id="register-1",
        payload={
            "operation": "register",
            "status": "accepted",
            "registry_revision": 3,
            "lease_ttl_ms": 15000,
        },
    )
    assert parse_registry_response(envelope)["registry_revision"] == 3
    assert parse_envelope(encode_envelope(envelope)) == envelope


def test_strict_payload_and_header_validation():
    def bad_envelope(**overrides):
        kwargs = dict(
            message_type="tool.status.request",
            endpoint_id=ENDPOINT,
            endpoint_instance_id=INSTANCE,
            request_id="req",
            invocation_id="inv",
            attempt_id="att",
            operation="run",
            payload={},
        )
        kwargs.update(overrides)
        return ToolEnvelope(**kwargs)

    with pytest.raises(ToolProtocolError) as excinfo:
        bad_envelope(message_type="tool.unknown")
    assert excinfo.value.code == "FORGE_PROTOCOL_UNKNOWN_MESSAGE_TYPE"
    with pytest.raises(ToolProtocolError) as excinfo:
        bad_envelope(protocol="forge.tool.endpoint/v0")
    assert excinfo.value.code == "FORGE_PROTOCOL_UNSUPPORTED_VERSION"
    with pytest.raises(ToolProtocolError, match="endpoint_instance_id"):
        ToolEnvelope(
            message_type="endpoint.register",
            endpoint_id=ENDPOINT,
            request_id="r",
            payload={"descriptor": REGISTER_DESCRIPTOR},
        )
    with pytest.raises(ToolProtocolError, match="request_id"):
        bad_envelope(message_type="tool.invoke.request", request_id=None)
    with pytest.raises(ToolProtocolError, match="sequence"):
        bad_envelope(sequence=1)
    with pytest.raises(ToolProtocolError, match="非|non-empty"):
        bad_envelope(invocation_id=" ")
    with pytest.raises(ToolProtocolError, match="unknown fields"):
        bad_envelope(payload={"extra": 1})

    invoke = invoke_request(
        endpoint_id=ENDPOINT,
        instance_id=INSTANCE,
        operation="describe",
        invocation_id="inv",
        attempt_id="att",
        request_id="req",
    )
    with pytest.raises(ToolProtocolError, match="must contain an error"):
        make_invoke_result_envelope(invoke, status="failed", outputs={})
    with pytest.raises(ToolProtocolError, match="must not contain an error"):
        make_invoke_result_envelope(
            invoke,
            status="succeeded",
            outputs={},
            error=make_tool_error("E", "x"),
        )
    with pytest.raises(ToolProtocolError, match="must contain an error"):
        make_status_response_envelope(
            status_request(
                endpoint_id=ENDPOINT,
                instance_id=INSTANCE,
                operation="run",
                invocation_id="inv",
                attempt_id="att",
                request_id="req",
            ),
            "failed",
        )
    with pytest.raises(ToolProtocolError, match="may contain an error"):
        make_status_response_envelope(
            status_request(
                endpoint_id=ENDPOINT,
                instance_id=INSTANCE,
                operation="run",
                invocation_id="inv",
                attempt_id="att",
                request_id="req",
            ),
            "running",
            error=make_tool_error("E", "x"),
        )
    with pytest.raises(ToolProtocolError, match="unknown fields"):
        ToolEnvelope(
            message_type="tool.invoke.request",
            endpoint_id=ENDPOINT,
            endpoint_instance_id=INSTANCE,
            request_id="req",
            invocation_id="inv",
            attempt_id="att",
            operation="describe",
            payload={
                "arguments": {},
                "context": {
                    "tool_id": "t",
                    "implementation_id": "m",
                    "metadata": {},
                    "extra": 1,
                },
            },
        )
    with pytest.raises(ToolProtocolError, match="cancel or stop"):
        ToolEnvelope(
            message_type="tool.control.request",
            endpoint_id=ENDPOINT,
            endpoint_instance_id=INSTANCE,
            request_id="req",
            invocation_id="inv",
            attempt_id="att",
            operation="run",
            payload={"command": "pause"},
        )
    with pytest.raises(ToolProtocolError, match="available"):
        ToolEnvelope(
            message_type="tool.result.response",
            endpoint_id=ENDPOINT,
            endpoint_instance_id=INSTANCE,
            request_id="req",
            invocation_id="inv",
            attempt_id="att",
            operation="run",
            payload={"status": "available"},
        )
    with pytest.raises(ToolProtocolError, match="may contain a result"):
        ToolEnvelope(
            message_type="tool.result.response",
            endpoint_id=ENDPOINT,
            endpoint_instance_id=INSTANCE,
            request_id="req",
            invocation_id="inv",
            attempt_id="att",
            operation="run",
            payload={"status": "pending", "result": {"status": "succeeded", "outputs": {}}},
        )
    with pytest.raises(ToolProtocolError, match="query operations"):
        descriptor = json.loads(json.dumps(REGISTER_DESCRIPTOR))
        descriptor["operations"][0]["stoppable"] = True
        make_registration_envelope(
            descriptor, endpoint_instance_id=INSTANCE, request_id="r"
        )
    with pytest.raises(ToolProtocolError, match="operations"):
        descriptor = json.loads(json.dumps(REGISTER_DESCRIPTOR))
        descriptor["operations"] = []
        make_registration_envelope(
            descriptor, endpoint_instance_id=INSTANCE, request_id="r"
        )

    with pytest.raises(ToolProtocolError, match="finite"):
        ToolEnvelope(
            message_type="tool.invoke.request",
            endpoint_id=ENDPOINT,
            endpoint_instance_id=INSTANCE,
            request_id="req",
            invocation_id="inv",
            attempt_id="att",
            operation="describe",
            payload={
                "arguments": {"value": float("nan")},
                "context": {
                    "tool_id": "t",
                    "implementation_id": "m",
                    "metadata": {},
                },
            },
        )
    with pytest.raises(ToolProtocolError, match="integer"):
        ToolEnvelope(
            message_type="tool.invoke.request",
            endpoint_id=ENDPOINT,
            endpoint_instance_id=INSTANCE,
            request_id="req",
            invocation_id="inv",
            attempt_id="att",
            operation="describe",
            payload={
                "arguments": {"value": 10**30},
                "context": {
                    "tool_id": "t",
                    "implementation_id": "m",
                    "metadata": {},
                },
            },
        )
    with pytest.raises(ToolProtocolError, match="unknown envelope field"):
        parse_envelope(
            {
                "protocol": TOOL_ENDPOINT_PROTOCOL,
                "message_type": "tool.status.request",
                "endpoint_id": ENDPOINT,
                "endpoint_instance_id": INSTANCE,
                "request_id": "req",
                "invocation_id": "inv",
                "attempt_id": "att",
                "operation": "run",
                "payload": {},
                "bogus": 1,
            }
        )
    with pytest.raises(ToolProtocolError, match="invalid JSON"):
        parse_envelope("{not json")
    with pytest.raises(ToolProtocolError, match="unsupported carrier"):
        parse_envelope(123)
