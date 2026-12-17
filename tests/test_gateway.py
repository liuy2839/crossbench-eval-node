from __future__ import annotations

import httpx
import pytest

from crossbench_eval.gateway import GatewayClient, GatewayError


def _client(handler, base_url: str = "http://127.0.0.1:19011") -> GatewayClient:
    return GatewayClient(base_url, timeout_s=2.0, transport=httpx.MockTransport(handler))


def test_query_uses_endpoint_operation_path() -> None:
    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content))
        if request.method == "GET" and request.url.path == "/tools/robodojo.benchmark.describe":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "tool_id": "robodojo.benchmark.describe",
                        "endpoint_id": "benchmark.controller",
                        "operation": "describe",
                        "semantics": "query",
                    },
                },
            )
        assert request.url.path == "/tools/benchmark.controller/describe:invoke"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": {
                    "endpoint_id": "benchmark.controller",
                    "operation": "describe",
                    "response": {"benchmark": "robodojo"},
                },
            },
        )

    client = _client(handler)
    try:
        response = client.invoke_query_tool("robodojo.benchmark.describe", {})
    finally:
        client.close()
    assert response == {"benchmark": "robodojo"}
    assert seen[1][0] == "POST"
    assert seen[1][2] == b'{"arguments":{}}'


def test_session_lifecycle_and_result_pending_available() -> None:
    state = {"phase": "running", "result": None}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/tools/libero.benchmark.run":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "tool_id": "libero.benchmark.run",
                        "endpoint_id": "benchmark.controller",
                        "operation": "run",
                        "semantics": "session",
                    },
                },
            )
        if request.method == "POST" and path == "/tools/libero.benchmark.run:invoke":
            return httpx.Response(202, json={"ok": True, "data": {"invocation_id": "inv-1"}})
        if path == "/invocations/inv-1":
            return httpx.Response(200, json={"ok": True, "data": {"phase": state["phase"]}})
        if path == "/invocations/inv-1/result":
            if state["result"] is None:
                return httpx.Response(202, json={"ok": True, "data": {"status": "pending"}})
            return httpx.Response(
                200, json={"ok": True, "data": {"status": "available", "result": state["result"]}}
            )
        if path == "/invocations/inv-1/stop":
            return httpx.Response(202, json={"ok": True, "data": {"stop_status": "requested"}})
        raise AssertionError(path)

    client = _client(handler, base_url="http://127.0.0.1:19003")
    try:
        assert client.start_session("libero.benchmark.run", {"suite": "libero_10"}) == {
            "invocation_id": "inv-1"
        }
        assert client.invocation_status("inv-1")["phase"] == "running"
        code, data = client.invocation_result("inv-1")
        assert (code, data["status"]) == (202, "pending")
        state.update(phase="completed", result={"status": "succeeded", "outputs": {}})
        assert client.invocation_status("inv-1")["phase"] == "completed"
        code, data = client.invocation_result("inv-1")
        assert (code, data["status"]) == (200, "available")
        assert client.stop_session("inv-1")["stop_status"] == "requested"
    finally:
        client.close()


def test_rejects_query_for_session_tool_and_surfaces_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tools/x.policy":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "tool_id": "x.policy",
                        "endpoint_id": "policy.runner",
                        "operation": "serve",
                        "semantics": "session",
                    },
                },
            )
        return httpx.Response(
            503,
            json={
                "ok": False,
                "msg": "endpoint unavailable",
                "error": {
                    "code": "FORGE_TOOL_ENDPOINT_UNAVAILABLE",
                    "message": "endpoint unavailable",
                    "retryable": True,
                },
            },
        )

    client = _client(handler)
    try:
        with pytest.raises(GatewayError, match="不是 Query"):
            client.invoke_query_tool("x.policy", {})
        with pytest.raises(GatewayError) as caught:
            client.get_tool("anything")
        assert caught.value.status_code == 503
        assert caught.value.error_code == "FORGE_TOOL_ENDPOINT_UNAVAILABLE"
        assert caught.value.retryable is True
    finally:
        client.close()
