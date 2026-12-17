"""Forge Gateway Tool API 的同步 HTTP 客户端。

三个评测节点都经各自的 Forge Gateway 暴露 Tool API（见 skill 包
`profiles/<profile>/gateway.yaml`）：

- Query:  `POST /tools/{endpoint_id}/{operation}:invoke`（用 GET /tools/{tool_id} 解析绑定）
- Session: `POST /tools/{tool_id}:invoke` → invocation_id
- `GET /invocations/{id}` → phase；`GET /invocations/{id}/result` → 终态结果

这里不依赖 dora / forge_tool / PAOS，只走 HTTP。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from .errors import CrossBenchError


class GatewayError(CrossBenchError):
    """Gateway Tool API 传输、HTTP 或返回契约错误。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
        retryable: bool | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.retryable = retryable
        self.payload = payload


class GatewayTimeoutError(GatewayError):
    """HTTP 请求超时；远端执行状态未知。"""


def _path_component(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串")
    return quote(value, safe="")


def _decode_object(response: httpx.Response, path: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        raise GatewayError(
            f"Gateway Tool API {path} 返回非 JSON 响应", status_code=response.status_code
        ) from exc
    if not isinstance(data, dict):
        raise GatewayError(
            f"Gateway Tool API {path} 返回非对象载荷", status_code=response.status_code
        )
    return data


class GatewayClient:
    """单个评测节点 Gateway 的 Tool API 客户端。"""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url 必须是非空字符串")
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=max(0.1, float(timeout_s)),
            transport=transport,
            trust_env=False,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "GatewayClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    # ---- discovery ----

    def list_tools(self) -> dict[str, Any]:
        return self._request("GET", "/tools", expected_statuses={200})

    def get_tool(self, tool_id: str) -> dict[str, Any]:
        return self._request(
            "GET", f"/tools/{_path_component(tool_id, 'tool_id')}", expected_statuses={200}
        )

    def get_tool_context(self, tool_id: str) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/tools/{_path_component(tool_id, 'tool_id')}/context",
            expected_statuses={200},
        )

    # ---- Query ----

    def invoke_query_tool(
        self,
        tool_id: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """调用 Query 语义的 Tool，返回 `data.response` 原始对象。"""
        spec = self.get_tool(tool_id)
        if spec.get("semantics") != "query":
            raise GatewayError(f"Forge Tool {tool_id!r} 不是 Query 语义", payload=spec)
        endpoint_id = spec.get("endpoint_id")
        operation = spec.get("operation")
        if not isinstance(endpoint_id, str) or not isinstance(operation, str):
            raise GatewayError(f"Forge Tool {tool_id!r} 的 Query 绑定非法", payload=spec)
        payload: dict[str, Any] = {"arguments": dict(arguments or {})}
        if timeout_ms is not None:
            payload["timeout_ms"] = int(timeout_ms)
        data = self._request(
            "POST",
            f"/tools/{_path_component(endpoint_id, 'endpoint_id')}/"
            f"{_path_component(operation, 'operation')}:invoke",
            payload=payload,
            expected_statuses={200},
        )
        response = data.get("response")
        if not isinstance(response, dict):
            raise GatewayError(f"Forge Tool {tool_id!r} 的 Query 响应不是对象", payload=data)
        return response

    # ---- Session ----

    def start_session(
        self, tool_id: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """启动 Session，返回 `data`（含 invocation_id）。受理不等于完成。"""
        spec = self.get_tool(tool_id)
        if spec.get("semantics") != "session":
            raise GatewayError(f"Forge Tool {tool_id!r} 不是 Session 语义", payload=spec)
        return self._request(
            "POST",
            f"/tools/{_path_component(tool_id, 'tool_id')}:invoke",
            payload={"arguments": dict(arguments or {})},
            expected_statuses={202},
        )

    def invocation_status(self, invocation_id: str) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/invocations/{_path_component(invocation_id, 'invocation_id')}",
            expected_statuses={200},
        )

    def invocation_result(self, invocation_id: str) -> tuple[int, dict[str, Any]]:
        """返回 `(http_status, data)`；pending 时为 202 + status=pending。"""
        return self._request_with_status(
            "GET",
            f"/invocations/{_path_component(invocation_id, 'invocation_id')}/result",
            expected_statuses={200, 202},
        )

    def stop_session(self, invocation_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/invocations/{_path_component(invocation_id, 'invocation_id')}/stop",
            expected_statuses={200, 202},
        )

    # ---- transport ----

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        expected_statuses: set[int],
    ) -> dict[str, Any]:
        _, data = self._request_with_status(
            method, path, payload=payload, expected_statuses=expected_statuses
        )
        return data

    def _request_with_status(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        expected_statuses: set[int],
    ) -> tuple[int, dict[str, Any]]:
        try:
            response = self._client.request(method, path, json=payload)
        except httpx.TimeoutException as exc:
            raise GatewayTimeoutError(
                f"Gateway Tool API {method} {path} 超时；远端执行状态未知"
            ) from exc
        except httpx.HTTPError as exc:
            raise GatewayError(f"Gateway Tool API {method} {path} 传输失败: {exc}") from exc

        data = _decode_object(response, path)
        if response.status_code not in expected_statuses or data.get("ok") is not True:
            error = data.get("error")
            error_data = error if isinstance(error, dict) else {}
            message = (
                error_data.get("message")
                or data.get("msg")
                or data.get("message")
                or f"unexpected HTTP {response.status_code}"
            )
            raise GatewayError(
                f"Gateway Tool API {path} 拒绝请求: {message}",
                status_code=response.status_code,
                error_code=(
                    error_data.get("code") if isinstance(error_data.get("code"), str) else None
                ),
                retryable=(
                    error_data.get("retryable")
                    if isinstance(error_data.get("retryable"), bool)
                    else None
                ),
                payload=data,
            )
        result = data.get("data")
        if not isinstance(result, dict):
            raise GatewayError(
                f"Gateway Tool API {path} 返回的 data 不是对象",
                status_code=response.status_code,
                payload=data,
            )
        return response.status_code, result


__all__ = ["GatewayClient", "GatewayError", "GatewayTimeoutError"]
