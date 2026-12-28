from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from crossbench_eval.gateway import GatewayClient

SKILL_NAMES = {"robodojo": "robodojo", "robotwin": "robotwin-benchmark", "libero": "libero"}
TOOL_PREFIX = {"robodojo": "robodojo", "robotwin": "robotwin", "libero": "libero"}
PORTS = {"robodojo": 19011, "robotwin": 19132, "libero": 19003}
LIBERO_SUITES = ["libero_10", "libero_spatial", "libero_object", "libero_goal"]


def _tool_specs(benchmark: str, *, with_policy: bool = True) -> list[dict[str, Any]]:
    prefix = TOOL_PREFIX[benchmark]
    specs = [
        {
            "tool_id": f"{prefix}.benchmark.describe",
            "endpoint_id": "benchmark.controller",
            "operation": "describe",
            "semantics": "query",
            "input_schema": {"type": "object"},
        },
        {
            "tool_id": f"{prefix}.benchmark.run",
            "endpoint_id": "benchmark.controller",
            "operation": "run",
            "semantics": "session",
            "input_schema": {"type": "object"},
        },
    ]
    if with_policy:
        specs.append(
            {
                "tool_id": f"{prefix}.policy",
                "endpoint_id": "policy.runner",
                "operation": "serve",
                "semantics": "session",
                "input_schema": {"type": "object"},
            }
        )
    return specs


def write_skill_tree(root: Path, benchmark: str) -> Path:
    """建一个和真实制品同构的最小 skill 目录（skill.yaml + profiles + gateway/dataflow）。"""
    root.mkdir(parents=True, exist_ok=True)
    prefix = TOOL_PREFIX[benchmark]
    name = SKILL_NAMES[benchmark]
    port = PORTS[benchmark]
    profiles: dict[str, Any] = {}
    standard = root / "profiles" / "smolvla"
    standard.mkdir(parents=True, exist_ok=True)
    (standard / "gateway.yaml").write_text(
        yaml.safe_dump(
            {
                "host": "127.0.0.1",
                "port": port,
                "tools": {"enabled": True, "specs": _tool_specs(benchmark, with_policy=True)},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (standard / "dataflow.yaml").write_text(
        yaml.safe_dump(
            {"nodes": [{"id": "gateway"}, {"id": f"{benchmark}_benchmark"}, {"id": "policy"}]},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    profiles["smolvla"] = {
        "dataflow": "profiles/smolvla/dataflow.yaml",
        "required_tools": [
            f"{prefix}.benchmark.describe",
            f"{prefix}.benchmark.run",
            f"{prefix}.policy",
        ],
    }

    vlm = root / "profiles" / "vlm"
    vlm.mkdir(parents=True, exist_ok=True)
    (vlm / "gateway.yaml").write_text(
        yaml.safe_dump(
            {
                "host": "127.0.0.1",
                "port": port,
                "tools": {"enabled": True, "specs": _tool_specs(benchmark, with_policy=False)},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (vlm / "dataflow.yaml").write_text(
        yaml.safe_dump(
            {
                "nodes": [
                    {"id": "gateway"},
                    {"id": f"{benchmark}_benchmark"},
                    {"id": "operator-vlm-action-policy"},
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    profiles["vlm"] = {
        "dataflow": "profiles/vlm/dataflow.yaml",
        "required_tools": [f"{prefix}.benchmark.describe", f"{prefix}.benchmark.run"],
    }

    if benchmark == "libero":
        # 多工具 VLM checkpoint 范式（7 工具）：本框架应明确拒绝
        checkpoint = root / "profiles" / "vlm_act"
        checkpoint.mkdir(parents=True, exist_ok=True)
        (checkpoint / "gateway.yaml").write_text(
            yaml.safe_dump(
                {
                    "host": "127.0.0.1",
                    "port": port,
                    "tools": {
                        "enabled": True,
                        "specs": [
                            *_tool_specs(benchmark, with_policy=False),
                            {
                                "tool_id": "vla.set_mode",
                                "endpoint_id": "vla",
                                "operation": "set_mode",
                                "semantics": "query",
                            },
                            {
                                "tool_id": "vision.get_frame",
                                "endpoint_id": "vision",
                                "operation": "get_frame",
                                "semantics": "query",
                            },
                        ],
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (checkpoint / "dataflow.yaml").write_text(
            yaml.safe_dump({"nodes": [{"id": "gateway"}, {"id": "libero_benchmark"}]}),
            encoding="utf-8",
        )
        profiles["vlm_act"] = {
            "dataflow": "profiles/vlm_act/dataflow.yaml",
            "required_tools": [
                f"{prefix}.benchmark.describe",
                f"{prefix}.benchmark.run",
                "vla.set_mode",
                "vision.get_frame",
            ],
        }

    manifest = {
        "manifest_version": 2,
        "name": name,
        "version": "0.4.99-test",
        "gateway_url": f"http://127.0.0.1:{port}",
        "required_tools": [
            f"{prefix}.benchmark.describe",
            f"{prefix}.benchmark.run",
            f"{prefix}.policy",
        ],
        "profiles": profiles,
    }
    (root / "skill.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return root


class FakeGateway:
    """内存假 Gateway：模拟 Forge Gateway Tool API 的 Query / Session 生命周期。"""

    def __init__(
        self, benchmark: str, *, fail_describe: bool = False, fail_policy: bool = False
    ) -> None:
        self.benchmark = benchmark
        self.prefix = TOOL_PREFIX[benchmark]
        self.fail_describe = fail_describe
        self.fail_policy = fail_policy
        # 设置后，run 调用会等所有参与线程到齐（用来验证三节点同时被拉取）
        self.run_barrier: Any = None
        self.describe_calls: list[dict[str, Any]] = []
        self.run_calls: list[dict[str, Any]] = []
        self.policy_starts = 0
        self.policy_stops = 0
        self.invocations: dict[str, dict[str, Any]] = {}
        self._counter = 0
        self._run_complete_after_polls = 2
        self.success_rate = 1.0

    # ---- capabilities ----
    def _tasks(self) -> list[dict[str, Any]]:
        return [
            {"task_id": 0, "num_init_states": 50, "name": "task_a"},
            {"task_id": 1, "num_init_states": 50, "name": "task_b"},
        ]

    def _capabilities(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.benchmark == "libero":
            suite = arguments.get("suite") or "libero_10"
            return {
                "benchmark": "libero",
                "suite": suite,
                "suites": list(LIBERO_SUITES),
                "policy_id": "smolvla_libero",
                "num_tasks": 2,
                "tasks": self._tasks(),
                "defaults": {"num_runs": 1, "seed": 0, "max_steps": 520},
                "limits": {"max_total_episodes": 0, "max_max_steps": 1000},
            }
        if self.benchmark == "robotwin":
            return {
                "benchmark": "robotwin",
                "suite": "robotwin",
                "policy_id": "smolvla_robotwin",
                "num_tasks": 2,
                "tasks": self._tasks(),
                "defaults": {"num_runs": 1, "seed": 0, "max_steps": 1800},
                "limits": {"max_total_episodes": 1000, "max_max_steps": 1800},
            }
        return {
            "benchmark": "robodojo",
            "suite": "put_bottles_into_dustbin",
            "policy_id": "smolvla_robodojo",
            "action_dim": 14,
            "num_tasks": 2,
            "tasks": self._tasks(),
            "defaults": {"num_runs": 1, "seed": 0, "max_steps": 700},
            "limits": {"max_total_episodes": 50, "max_max_steps": 2000},
        }

    # ---- tool specs ----
    def _session_spec(self, tool_id: str) -> dict[str, Any] | None:
        if tool_id == f"{self.prefix}.benchmark.run":
            return {
                "tool_id": tool_id,
                "endpoint_id": "benchmark.controller",
                "operation": "run",
                "semantics": "session",
            }
        if tool_id == f"{self.prefix}.policy":
            return {
                "tool_id": tool_id,
                "endpoint_id": "policy.runner",
                "operation": "serve",
                "semantics": "session",
            }
        return None

    # ---- HTTP ----
    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        body = json.loads(request.content) if request.content else None

        if method == "GET" and path.startswith("/tools/"):
            rest = path[len("/tools/") :]
            if rest.endswith("/context"):
                return httpx.Response(200, json={"ok": True, "data": {"ready": True}})
            tool_id = rest
            if tool_id == f"{self.prefix}.benchmark.describe":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "data": {
                            "tool_id": tool_id,
                            "endpoint_id": "benchmark.controller",
                            "operation": "describe",
                            "semantics": "query",
                        },
                    },
                )
            spec = self._session_spec(tool_id)
            if spec is not None:
                return httpx.Response(200, json={"ok": True, "data": spec})
            return httpx.Response(404, json={"ok": False, "msg": "ToolSpec not found"})

        if method == "POST" and path == "/tools/benchmark.controller/describe:invoke":
            arguments = (body or {}).get("arguments") or {}
            self.describe_calls.append(arguments)
            if self.fail_describe:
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
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "endpoint_id": "benchmark.controller",
                        "operation": "describe",
                        "response": self._capabilities(arguments),
                    },
                },
            )

        if method == "POST" and path.startswith("/tools/") and path.endswith(":invoke"):
            tool_id = path[len("/tools/") : -len(":invoke")]
            arguments = (body or {}).get("arguments") or {}
            if tool_id == f"{self.prefix}.policy":
                if self.fail_policy:
                    return httpx.Response(
                        503,
                        json={
                            "ok": False,
                            "msg": "policy endpoint unavailable",
                            "error": {
                                "code": "FORGE_TOOL_ENDPOINT_UNAVAILABLE",
                                "message": "policy endpoint unavailable",
                                "retryable": True,
                            },
                        },
                    )
                self.policy_starts += 1
                inv_id = self._new_invocation("policy")
                self.invocations[inv_id] = {
                    "kind": "policy",
                    "tool_id": tool_id,
                    "arguments": arguments,
                    "polls": 0,
                    "phase": "dispatching",
                    "stop_requested": False,
                    "result": None,
                }
                return httpx.Response(
                    202,
                    json={"ok": True, "data": {"invocation_id": inv_id, "phase": "dispatching"}},
                )
            if tool_id == f"{self.prefix}.benchmark.run":
                self.run_calls.append(arguments)
                if self.run_barrier is not None:
                    self.run_barrier.wait(timeout=3.0)
                inv_id = self._new_invocation("run")
                self.invocations[inv_id] = {
                    "kind": "run",
                    "tool_id": tool_id,
                    "arguments": arguments,
                    "polls": 0,
                    "phase": "running",
                    "stop_requested": False,
                    "result": None,
                }
                return httpx.Response(
                    202,
                    json={"ok": True, "data": {"invocation_id": inv_id, "phase": "running"}},
                )
            return httpx.Response(404, json={"ok": False, "msg": "ToolSpec not found"})

        match = re.fullmatch(r"/invocations/([^/]+)/result", path)
        if method == "GET" and match:
            inv_id = match.group(1)
            state = self.invocations.get(inv_id)
            if state is None:
                return httpx.Response(404, json={"ok": False, "msg": "invocation not found"})
            if state["result"] is None:
                return httpx.Response(202, json={"ok": True, "data": {"status": "pending"}})
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {"status": "available", "result": state["result"]},
                },
            )

        match = re.fullmatch(r"/invocations/([^/]+)/stop", path)
        if method == "POST" and match:
            inv_id = match.group(1)
            state = self.invocations.get(inv_id)
            if state is None:
                return httpx.Response(404, json={"ok": False, "msg": "invocation not found"})
            state["stop_requested"] = True
            if state["kind"] == "policy":
                self.policy_stops += 1
            return httpx.Response(
                202,
                json={
                    "ok": True,
                    "data": {"invocation_id": inv_id, "stop_status": "requested"},
                },
            )

        match = re.fullmatch(r"/invocations/([^/]+)", path)
        if method == "GET" and match:
            inv_id = match.group(1)
            state = self.invocations.get(inv_id)
            if state is None:
                return httpx.Response(404, json={"ok": False, "msg": "invocation not found"})
            state["polls"] += 1
            if state["kind"] == "policy":
                if state["stop_requested"]:
                    state["phase"] = "stopped"
                    state["result"] = {"status": "stopped", "outputs": {}}
                elif state["polls"] >= 1:
                    state["phase"] = "running"
            else:
                if state["stop_requested"]:
                    state["phase"] = "stopped"
                    args = state["arguments"]
                    total = (
                        len(args["task_ids"]) * len(args["init_state_ids"]) * args["num_runs"]
                    )
                    state["result"] = {
                        "status": "stopped",
                        "outputs": {
                            "run_id": inv_id,
                            "status": "stopped",
                            "completed_episodes": 0,
                            "total_episodes": total,
                            "success_rate": 0.0,
                            "result_file": f"/remote/{self.benchmark}/{inv_id}.json",
                            "failure_summary": "stopped by client",
                        },
                    }
                elif state["polls"] >= self._run_complete_after_polls:
                    state["phase"] = "completed"
                    args = state["arguments"]
                    total = (
                        len(args["task_ids"]) * len(args["init_state_ids"]) * args["num_runs"]
                    )
                    state["result"] = {
                        "status": "succeeded",
                        "outputs": {
                            "run_id": inv_id,
                            "status": "succeeded",
                            "completed_episodes": total,
                            "total_episodes": total,
                            "success_rate": self.success_rate,
                            "result_file": f"/remote/{self.benchmark}/{inv_id}.json",
                            "failure_summary": None,
                        },
                    }
            return httpx.Response(
                200,
                json={"ok": True, "data": {"invocation_id": inv_id, "phase": state["phase"]}},
            )

        return httpx.Response(404, json={"ok": False, "msg": f"unhandled {method} {path}"})

    def _new_invocation(self, kind: str) -> str:
        self._counter += 1
        return f"{self.benchmark}-{kind}-{self._counter}"


@pytest.fixture
def skill_trees(tmp_path: Path) -> dict[str, Path]:
    return {
        benchmark: write_skill_tree(tmp_path / "skills" / benchmark, benchmark)
        for benchmark in ("robodojo", "robotwin", "libero")
    }


@pytest.fixture
def fake_gateways() -> dict[str, FakeGateway]:
    return {benchmark: FakeGateway(benchmark) for benchmark in ("robodojo", "robotwin", "libero")}


@pytest.fixture
def gateway_factory(fake_gateways: dict[str, FakeGateway]):
    by_host_port = {("127.0.0.1", PORTS[b]): gw for b, gw in fake_gateways.items()}

    def handler(request: httpx.Request) -> httpx.Response:
        gw = by_host_port.get((request.url.host, request.url.port))
        if gw is None:
            return httpx.Response(
                503,
                json={"ok": False, "msg": f"no fake gateway at {request.url.host}:{request.url.port}"},
            )
        return gw.handle(request)

    transport = httpx.MockTransport(handler)

    def factory(base_url: str) -> GatewayClient:
        return GatewayClient(base_url, timeout_s=2.0, transport=transport)

    return factory


def default_case(case_id: str = "case_001") -> dict[str, Any]:
    return {
        "id": case_id,
        "robodojo": {"task_ids": [0], "init_state_ids": [0]},
        "robotwin": {"suite": "robotwin", "task_ids": [0], "init_state_ids": [0]},
        "libero": {"suite": "libero_10", "task_ids": [0], "init_state_ids": [0]},
    }


def write_config(
    path: Path,
    skill_trees: dict[str, Path],
    *,
    cases: list[dict[str, Any]] | None = None,
    profiles: dict[str, str] | None = None,
    defaults: dict[str, dict[str, Any]] | None = None,
    run: dict[str, Any] | None = None,
) -> Path:
    benchmarks: dict[str, Any] = {}
    for benchmark in ("robodojo", "robotwin", "libero"):
        entry: dict[str, Any] = {
            "skill_root": str(skill_trees[benchmark]),
            "profile": (profiles or {}).get(benchmark, "smolvla"),
        }
        if defaults and benchmark in defaults:
            entry["defaults"] = defaults[benchmark]
        else:
            entry["defaults"] = {"num_runs": 1, "max_steps": 100, "seed": 0}
        benchmarks[benchmark] = entry
    payload: dict[str, Any] = {
        "schema_version": "0.1",
        "benchmarks": benchmarks,
        "run": {
            "output_dir": str(path.parent / "out"),
            "poll_interval_s": 0.01,
            "http_timeout_s": 2.0,
            "policy_ready_timeout_s": 2.0,
            "case_timeout_s": None,
            "stop_grace_s": 0.5,
            "result_wait_s": 0.5,
            **(run or {}),
        },
        "cases": cases if cases is not None else [default_case()],
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return path
