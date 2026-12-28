"""跨基准评测节点 HTTP 服务：对 PAOS 暴露与普通评测节点一致的 Forge Tool API。

主要接口（Forge Gateway Tool API 兼容，PAOS 的 ForgeToolClient / `forge_tool_*`
可直接按拉取普通评测节点的方式调用）：

- `GET  /tools`                          Tool 列表
- `GET  /tools/{tool_id}`                ToolSpec
- `GET  /tools/{tool_id}/context`        ToolContext（ready）
- `POST /tools/{endpoint}/{operation}:invoke`  Query 调用（describe）
- `POST /tools/{tool_id}:invoke`         Session 调用（run，返回 invocation_id）
- `GET  /invocations/{id}`               invocation phase
- `GET  /invocations/{id}/result`        pending(202) / available(200)
- `POST /invocations/{id}/stop`          请求 stop（episode/case 边界生效）

Tool：
- `crossbench.benchmark.describe`（query）→ 已配置评测节点实时能力快照 + skill 信息流
- `crossbench.benchmark.run`（session）→ 一次跨基准评测：每个 case 只发给绑定的平台，原始返回落盘，按 Case 组汇总原生评测结果；可带 evaluation 标注把结果记入评估观测台账
- `crossbench.evaluation.report`（query）→ 按自进化经验跨任务泛化评估体系处理观测，返回逐任务对指标与总的效果评估

保留的便捷接口 `/v1/*`：

- `GET  /health`             健康检查 + 已配置节点的 skill/profile 信息
- `GET  /v1/plan`            离线派发计划
- `POST /v1/describe`        预检：已配置节点 tool context 与 describe 原始快照
- `POST /v1/runs`            启动一次跨基准评测（后台执行，202 返回 run_id）
- `GET  /v1/runs`            已提交 run 列表
- `GET  /v1/runs/{run_id}`   run 状态
- `GET  /v1/runs/{run_id}/result`  run 结果
- `POST /v1/evaluate`        按指标体系处理观测（study_id 或内联 observations + design）
- `GET  /v1/evaluations/{study_id}/report`  读取台账并按指标体系返回总的效果评估
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from . import __version__
from .config import BenchmarkConfig, CrossBenchConfig, load_config, parse_cases
from .errors import ConfigError, CrossBenchError
from .evaluation import (
    build_report,
    observations_path,
    validate_evaluation_spec,
    validate_study_id,
)
from .gateway import GatewayClient, GatewayError
from .runner import CrossBenchRunner
from .skills import load_skill_flow

MAX_BODY_BYTES = 4 * 1024 * 1024
DEFAULT_HTTP_PORT = 8090
ENDPOINT_ID = "benchmark.controller"
EVALUATION_ENDPOINT_ID = "evaluation.controller"
TOOL_DESCRIBE = "crossbench.benchmark.describe"
TOOL_RUN = "crossbench.benchmark.run"
TOOL_REPORT = "crossbench.evaluation.report"
TOOL_ALIASES = {
    "benchmark.describe": TOOL_DESCRIBE,
    "benchmark.run": TOOL_RUN,
    "evaluation.report": TOOL_REPORT,
}
_PROFILES_SCHEMA = {
    "type": "object",
    "additionalProperties": {"type": "string", "minLength": 1},
}
TOOL_SPECS: dict[str, dict[str, Any]] = {
    TOOL_DESCRIBE: {
        "tool_id": TOOL_DESCRIBE,
        "implementation_id": "crossbench.benchmark",
        "endpoint_id": ENDPOINT_ID,
        "operation": "describe",
        "semantics": "query",
        "description": (
            "Read the live capability snapshot of the configured evaluation nodes "
            "(RoboDojo / RoboTwin / LIBERO) together with the skill-flow metadata "
            "the crossbench node adapts to. Query before planning a run."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"profiles": _PROFILES_SCHEMA},
        },
        "output_schema": {"type": "object", "additionalProperties": True},
        "readiness": [],
    },
    TOOL_RUN: {
        "tool_id": TOOL_RUN,
        "implementation_id": "crossbench.benchmark",
        "endpoint_id": ENDPOINT_ID,
        "operation": "run",
        "semantics": "session",
        "description": (
            "Run one cross-benchmark evaluation batch: every selected case is "
            "evaluated only on its bound platforms through "
            "each node's Gateway Tool API; summary.by_case groups native results by case and platform. "
            "Arguments may be omitted to evaluate the configured cases."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "profiles": _PROFILES_SCHEMA,
                "case_ids": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                },
                "cases": {"type": "array"},
                "output_dir": {"type": "string", "minLength": 1},
                "evaluation": {"type": "object"},
            },
        },
        "output_schema": {"type": "object", "additionalProperties": True},
        "readiness": [],
    },
    TOOL_REPORT: {
        "tool_id": TOOL_REPORT,
        "implementation_id": "crossbench.evaluation",
        "endpoint_id": EVALUATION_ENDPOINT_ID,
        "operation": "report",
        "semantics": "query",
        "description": (
            "Process recorded evaluation observations with the self-evolution "
            "cross-task generalization metric system (S_logic / ZTG / delta-AUC / FPG / "
            "FT / EEG_tau / common-interval acceleration / LTG / LTG matrix) and "
            "return per-pair metrics plus an overall effect evaluation."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "study_id": {"type": "string", "minLength": 1},
                "observations": {"type": "array"},
                "design": {"type": "object"},
            },
        },
        "output_schema": {"type": "object", "additionalProperties": True},
        "readiness": [],
    },
}


def resolve_tool_id(tool_id: str) -> str | None:
    if tool_id in TOOL_SPECS:
        return tool_id
    return TOOL_ALIASES.get(tool_id)


def _utc_iso(ts: float | None = None) -> str:
    moment = (
        datetime.fromtimestamp(ts, tz=timezone.utc) if ts is not None else datetime.now(timezone.utc)
    )
    return moment.isoformat(timespec="seconds")


class _HTTPError(Exception):
    def __init__(self, status: int, error_type: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error_type = error_type
        self.message = message


class _NodeService:
    """HTTP 接口背后的状态：配置 + 已提交 run 注册表 + 后台执行线程。"""

    def __init__(
        self,
        config: CrossBenchConfig,
        *,
        client_factory: Callable[[str], GatewayClient] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self._client_factory = client_factory
        self._log = log or (lambda _m: None)
        self._lock = threading.Lock()
        self._runs: dict[str, dict[str, Any]] = {}

    def _runner(self, config: CrossBenchConfig) -> CrossBenchRunner:
        return CrossBenchRunner(config, client_factory=self._client_factory, log=self._log)

    def _benchmarks_with_profiles(self, profiles: Any) -> dict[str, BenchmarkConfig]:
        benchmarks = dict(self.config.benchmarks)
        if profiles is None:
            return benchmarks
        if not isinstance(profiles, dict):
            raise ConfigError("profiles 必须是 {benchmark: profile} object")
        unknown = sorted(set(profiles) - set(benchmarks))
        if unknown:
            raise ConfigError(f"profiles 含未知 benchmark {unknown}；只允许 {list(benchmarks)}")
        for name, profile in profiles.items():
            if not isinstance(profile, str) or not profile.strip():
                raise ConfigError(f"profiles.{name} 必须是非空字符串")
            benchmarks[name] = replace(benchmarks[name], profile=profile.strip())
        return benchmarks

    def _client_for(self, config: CrossBenchConfig):
        factory = self._client_factory or (
            lambda url: GatewayClient(url, timeout_s=config.run.http_timeout_s)
        )
        return factory

    # ---- Forge Tool API (PAOS 拉取评测节点的同一接口) ----

    def list_tools(self) -> dict[str, Any]:
        return {
            "revision": 1,
            "tools": [
                {**spec, "available": True, "ready": True}
                for spec in TOOL_SPECS.values()
            ],
        }

    def get_tool(self, tool_id: str) -> dict[str, Any] | None:
        canonical = resolve_tool_id(tool_id)
        if canonical is None:
            return None
        return {**TOOL_SPECS[canonical], "available": True, "ready": True}

    def get_tool_context(self, tool_id: str) -> dict[str, Any] | None:
        canonical = resolve_tool_id(tool_id)
        if canonical is None:
            return None
        spec = TOOL_SPECS[canonical]
        return {
            "tool_id": canonical,
            "implementation_id": spec["implementation_id"],
            "endpoint_id": spec["endpoint_id"],
            "operation": spec["operation"],
            "semantics": spec["semantics"],
            "ready": True,
            "binding_error": None,
            "readiness": [],
            "requirements": {},
            "benchmarks": [
                {
                    "name": name,
                    "profile": self.config.benchmarks[name].profile,
                    "gateway_url": self.config.benchmarks[name].gateway_url,
                }
                for name in self.config.benchmarks
            ],
        }

    def describe_crossbench(self, arguments: Any = None) -> dict[str, Any]:
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ConfigError("arguments 必须是 object")
        unknown = sorted(set(arguments) - {"profiles"})
        if unknown:
            raise ConfigError(f"不支持的 describe 参数 {unknown}；只允许 ['profiles']")
        benchmarks = self._benchmarks_with_profiles(arguments.get("profiles"))
        config = CrossBenchConfig(
            benchmarks=benchmarks,
            cases=self.config.cases,
            run=self.config.run,
            source_path=self.config.source_path,
        )
        factory = self._client_for(config)
        report: dict[str, Any] = {
            "node": {"name": "crossbench-eval-node", "version": __version__},
            "endpoint_id": ENDPOINT_ID,
            "benchmarks": {},
        }
        for benchmark in benchmarks:
            bench_cfg = benchmarks[benchmark]
            entry: dict[str, Any] = {
                "benchmark": benchmark,
                "profile": bench_cfg.profile,
                "skill_root": str(bench_cfg.skill_root),
            }
            try:
                flow = load_skill_flow(
                    benchmark,
                    skill_root=bench_cfg.skill_root,
                    profile=bench_cfg.profile,
                    gateway_url=bench_cfg.gateway_url,
                )
                entry["gateway_url"] = flow.gateway_url
                entry["mode"] = flow.mode
                entry["skill"] = flow.to_dict()
                with factory(flow.gateway_url) as client:
                    entry["capabilities"] = client.invoke_query_tool(flow.describe_tool, {})
            except Exception as exc:  # noqa: BLE001 - 每个 benchmark 的错误单独返回
                entry["error"] = f"{type(exc).__name__}: {exc}"
            report["benchmarks"][benchmark] = entry
        return report

    def _invocation_phase(self, entry: dict[str, Any]) -> str:
        status = entry["status"]
        if status == "running":
            return "running"
        if status == "stopped":
            return "stopped"
        if status == "failed":
            return "failed"
        summary = entry.get("summary") or {}
        return "completed" if summary.get("complete") else "failed"

    @staticmethod
    def _tool_result_payload(entry: dict[str, Any]) -> dict[str, Any]:
        status = entry["status"]
        summary = entry.get("summary")
        counts = entry.get("counts")
        outputs: dict[str, Any] = {
            "run_id": entry["run_id"],
            "complete": entry.get("complete"),
            "counts": counts,
            "summary": summary,
            "run_dir": entry["run_dir"],
        }
        if status == "stopped":
            return {"status": "stopped", "outputs": {**outputs, "status": "stopped"}}
        if status == "failed" or not summary or not summary.get("complete"):
            message = entry.get("error") or "部分 case/benchmark 未取得有效的终态结果"
            return {
                "status": "failed",
                "outputs": {**outputs, "status": "failed"},
                "error": {
                    "code": "CROSSBENCH_RUN_INCOMPLETE",
                    "message": message,
                    "retryable": False,
                },
            }
        return {"status": "succeeded", "outputs": {**outputs, "status": "succeeded"}}

    def invocation_snapshot(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is None:
                return None
            entry = dict(entry)
        phase = self._invocation_phase(entry)
        snapshot: dict[str, Any] = {
            "invocation_id": run_id,
            "attempt_id": "attempt-1",
            "tool_id": TOOL_RUN,
            "endpoint_id": ENDPOINT_ID,
            "operation": "run",
            "phase": phase,
            "accepted": True,
            "occupies_concurrency": phase == "running",
            "created_at": entry["started_at"],
            "updated_at": entry["finished_at"] or entry["started_at"],
            "stop_status": entry.get("stop_status"),
        }
        if phase != "running":
            snapshot["result"] = self._tool_result_payload(entry)
        return snapshot

    def invocation_result(self, run_id: str) -> tuple[int, dict[str, Any]] | None:
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is None:
                return None
            entry = dict(entry)
        phase = self._invocation_phase(entry)
        if phase == "running":
            return 202, {"status": "pending"}
        return 200, {"status": "available", "result": self._tool_result_payload(entry)}

    def stop_run(self, run_id: str) -> str | None:
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is None:
                return None
            if entry["status"] != "running":
                entry["stop_status"] = "terminal"
                return "terminal"
            entry["stop_event"].set()
            entry["stop_status"] = "accepted"
            return "accepted"

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "benchmarks": [
                {
                    "name": name,
                    "profile": self.config.benchmarks[name].profile,
                    "skill_root": str(self.config.benchmarks[name].skill_root),
                    "gateway_url": self.config.benchmarks[name].gateway_url,
                }
                for name in self.config.benchmarks
            ],
            "configured_cases": [case.case_id for case in self.config.cases],
        }

    def plan(self, case_ids: list[str] | None) -> dict[str, Any]:
        return self._runner(self.config).plan(case_ids=case_ids)

    def describe(self) -> dict[str, Any]:
        return self._runner(self.config).describe()

    def start_run(
        self,
        *,
        case_ids: list[str] | None = None,
        inline_cases: list[Any] | None = None,
        output_dir: str | None = None,
        profiles: Any = None,
        evaluation: Any = None,
    ) -> dict[str, Any]:
        if inline_cases is not None and case_ids is not None:
            raise ConfigError("cases 和 case_ids 不能同时提供")
        if evaluation is not None:
            validate_evaluation_spec(evaluation)

        benchmarks = self._benchmarks_with_profiles(profiles)
        cases_for_cfg = self.config.cases
        selected_ids: list[str] | None = None
        if inline_cases is not None:
            if not isinstance(inline_cases, list):
                raise ConfigError("cases 必须是 case 对象列表")
            cases_for_cfg = parse_cases(inline_cases, available=benchmarks)
        elif case_ids is not None:
            if not isinstance(case_ids, list) or not case_ids:
                raise ConfigError("case_ids 必须是非空字符串列表")
            if not all(isinstance(cid, str) and cid.strip() for cid in case_ids):
                raise ConfigError("case_ids 元素必须是非空字符串")
            known = {case.case_id for case in self.config.cases}
            unknown = [cid for cid in case_ids if cid not in known]
            if unknown:
                raise ConfigError(f"未知 case id: {unknown}；配置里有 {sorted(known)}")
            selected_ids = list(case_ids)

        run_options = self.config.run
        if output_dir is not None:
            if not isinstance(output_dir, str) or not output_dir.strip():
                raise ConfigError("output_dir 必须是非空字符串")
            run_options = replace(run_options, output_dir=Path(output_dir).expanduser().resolve())

        run_config = CrossBenchConfig(
            benchmarks=benchmarks,
            cases=cases_for_cfg,
            run=run_options,
            source_path=self.config.source_path,
        )
        run_id = (
            "http-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8]
        )
        run_dir = run_options.output_dir / run_id
        stop_event = threading.Event()
        entry: dict[str, Any] = {
            "run_id": run_id,
            "status": "running",
            "started_at": _utc_iso(),
            "finished_at": None,
            "run_dir": str(run_dir),
            "case_count": len(selected_ids) if selected_ids is not None else len(cases_for_cfg),
            "complete": None,
            "counts": None,
            "error": None,
            "summary": None,
            "stop_event": stop_event,
            "stop_status": None,
        }
        with self._lock:
            self._runs[run_id] = entry
        thread = threading.Thread(
            target=self._execute,
            args=(run_config, run_id, selected_ids, stop_event, evaluation),
            name=f"crossbench-run-{run_id}",
            daemon=True,
        )
        thread.start()
        return self._snapshot(run_id)

    def start_run_from_arguments(self, arguments: Any = None) -> dict[str, Any]:
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ConfigError("arguments 必须是 object")
        unknown = sorted(
            set(arguments) - {"profiles", "cases", "case_ids", "output_dir", "evaluation"}
        )
        if unknown:
            raise ConfigError(
                f"不支持的 run 参数 {unknown}；"
                "只允许 ['profiles', 'cases', 'case_ids', 'output_dir', 'evaluation']"
            )
        return self.start_run(
            case_ids=arguments.get("case_ids"),
            inline_cases=arguments.get("cases"),
            output_dir=arguments.get("output_dir"),
            profiles=arguments.get("profiles"),
            evaluation=arguments.get("evaluation"),
        )

    def evaluation_report(self, arguments: Any = None) -> dict[str, Any]:
        """按指标体系处理观测（study 台账或内联 observations），返回总的效果评估。"""
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ConfigError("arguments 必须是 object")
        unknown = sorted(set(arguments) - {"study_id", "observations", "design"})
        if unknown:
            raise ConfigError(
                f"不支持的 report 参数 {unknown}；只允许 ['study_id', 'observations', 'design']"
            )
        return build_report(
            self.config.run.output_dir,
            study_id=arguments.get("study_id"),
            observations=arguments.get("observations"),
            design=arguments.get("design"),
        )

    def study_exists(self, study_id: str) -> bool:
        try:
            validate_study_id(study_id)
        except ConfigError:
            return False
        return observations_path(self.config.run.output_dir, study_id).is_file()

    def _execute(
        self,
        config: CrossBenchConfig,
        run_id: str,
        case_ids: list[str] | None,
        stop_event: threading.Event | None = None,
        evaluation: dict[str, Any] | None = None,
    ) -> None:
        try:
            outcome = self._runner(config).run(
                case_ids=case_ids,
                run_id=run_id,
                stop_event=stop_event,
                evaluation=evaluation,
            )
            stopped = stop_event is not None and stop_event.is_set()
            with self._lock:
                entry = self._runs[run_id]
                entry.update(
                    status="stopped" if stopped else "completed",
                    finished_at=_utc_iso(),
                    run_dir=str(outcome.run_dir),
                    complete=outcome.summary["complete"],
                    counts=outcome.summary["counts"],
                    summary=outcome.summary,
                )
        except Exception as exc:  # noqa: BLE001 - 后台线程失败要记到 run 状态里
            message = f"{type(exc).__name__}: {exc}"
            self._log(f"[run {run_id}] 后台执行失败: {message}")
            with self._lock:
                entry = self._runs[run_id]
                entry.update(status="failed", finished_at=_utc_iso(), error=message)

    def _snapshot(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is None:
                raise KeyError(run_id)
            return {
                key: entry[key]
                for key in (
                    "run_id",
                    "status",
                    "started_at",
                    "finished_at",
                    "run_dir",
                    "case_count",
                    "complete",
                    "counts",
                    "error",
                )
            }

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        try:
            return self._snapshot(run_id)
        except KeyError:
            return None

    def get_run_result(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is None:
                return None
            snapshot = {
                "run_id": entry["run_id"],
                "status": entry["status"],
                "error": entry["error"],
                "complete": entry["complete"],
                "summary": entry["summary"],
                "run_dir": entry["run_dir"],
            }
            return snapshot

    def list_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    key: entry[key]
                    for key in (
                        "run_id",
                        "status",
                        "started_at",
                        "finished_at",
                        "run_dir",
                        "case_count",
                        "complete",
                        "counts",
                        "error",
                    )
                }
                for entry in self._runs.values()
            ]


class _Handler(BaseHTTPRequestHandler):
    server: "CrossBenchHTTPServer"
    server_version = f"crossbench-eval-node/{__version__}"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        self.server.log(f"[http] {self.address_string()} {format % args}")

    # ---- response helpers ----

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _ok(self, data: Any, *, status: int = 200) -> None:
        self._send_json(status, {"ok": True, "data": data})

    def _error(self, status: int, error_type: str, message: str) -> None:
        self._send_json(
            status,
            {
                "ok": False,
                "error": {
                    "type": error_type,
                    "code": error_type.upper(),
                    "message": message,
                    "retryable": False,
                },
            },
        )

    def _read_json_body(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise _HTTPError(400, "invalid_request", "Content-Length 非法") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise _HTTPError(413, "invalid_request", f"请求体过大（上限 {MAX_BODY_BYTES} 字节）")
        raw = self.rfile.read(length) if length else b""
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _HTTPError(400, "invalid_request", f"请求体不是合法 JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise _HTTPError(400, "invalid_request", "请求体必须是 JSON object")
        return data

    def _dispatch(self, route: Callable[[], None]) -> None:
        try:
            route()
        except _HTTPError as exc:
            self._error(exc.status, exc.error_type, exc.message)
        except ConfigError as exc:
            self._error(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
        except GatewayError as exc:
            self._error(HTTPStatus.BAD_GATEWAY, "gateway_error", str(exc))
        except CrossBenchError as exc:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "node_error", str(exc))
        except Exception as exc:  # noqa: BLE001
            self.server.log(f"[http] internal error: {type(exc).__name__}: {exc}")
            self._error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal_error",
                f"{type(exc).__name__}: {exc}",
            )

    # ---- GET ----

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch(self._route_get)

    def _route_get(self) -> None:
        parsed = urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        service = self.server.service

        if parts == ["tools"]:
            self._ok(service.list_tools())
            return
        if len(parts) == 2 and parts[0] == "tools":
            spec = service.get_tool(parts[1])
            if spec is None:
                raise _HTTPError(404, "tool_not_found", f"ToolSpec not found: {parts[1]}")
            self._ok(spec)
            return
        if len(parts) == 3 and parts[0] == "tools" and parts[2] == "context":
            context = service.get_tool_context(parts[1])
            if context is None:
                raise _HTTPError(404, "tool_not_found", f"ToolSpec not found: {parts[1]}")
            self._ok(context)
            return
        if len(parts) == 2 and parts[0] == "invocations":
            snapshot = service.invocation_snapshot(parts[1])
            if snapshot is None:
                raise _HTTPError(
                    404, "invocation_not_found", f"invocation not found: {parts[1]}"
                )
            self._ok(snapshot)
            return
        if len(parts) == 3 and parts[0] == "invocations" and parts[2] == "result":
            outcome = service.invocation_result(parts[1])
            if outcome is None:
                raise _HTTPError(
                    404, "invocation_not_found", f"invocation not found: {parts[1]}"
                )
            status, data = outcome
            self._ok(data, status=status)
            return
        if parts == ["health"]:
            self._ok(service.health())
            return
        if parts == ["v1", "plan"]:
            params = parse_qs(parsed.query)
            case_ids = [value for value in params.get("case", []) if value]
            self._ok(service.plan(case_ids or None))
            return
        if parts == ["v1", "runs"]:
            self._ok({"runs": service.list_runs()})
            return
        if len(parts) == 3 and parts[:2] == ["v1", "runs"]:
            snapshot = service.get_run(parts[2])
            if snapshot is None:
                raise _HTTPError(404, "not_found", f"run not found: {parts[2]}")
            self._ok(snapshot)
            return
        if len(parts) == 4 and parts[:2] == ["v1", "runs"] and parts[3] == "result":
            run_id = parts[2]
            snapshot = service.get_run_result(run_id)
            if snapshot is None:
                raise _HTTPError(404, "not_found", f"run not found: {run_id}")
            if snapshot["status"] == "running":
                self._ok({"run_id": run_id, "status": "pending"}, status=202)
                return
            if snapshot["status"] == "failed":
                raise _HTTPError(
                    500, "run_failed", snapshot["error"] or "run failed"
                )
            self._ok(
                {
                    "run_id": run_id,
                    "status": "available",
                    "complete": snapshot["complete"],
                    "summary": snapshot["summary"],
                    "run_dir": snapshot["run_dir"],
                }
            )
            return
        if (
            len(parts) == 4
            and parts[:2] == ["v1", "evaluations"]
            and parts[3] == "report"
        ):
            study_id = parts[2]
            if not service.study_exists(study_id):
                raise _HTTPError(
                    404, "study_not_found", f"evaluation study not found: {study_id}"
                )
            self._ok(service.evaluation_report({"study_id": study_id}))
            return
        raise _HTTPError(404, "not_found", f"unknown path: {parsed.path}")

    # ---- POST ----

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch(self._route_post)

    def _invoke_arguments(self, body: dict[str, Any]) -> dict[str, Any]:
        unknown = sorted(set(body) - {"arguments", "caller_id", "timeout_ms"})
        if unknown:
            raise _HTTPError(
                400, "invalid_request", f"不支持的 invoke 字段 {unknown}；只允许 arguments/caller_id/timeout_ms"
            )
        arguments = body.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _HTTPError(400, "invalid_request", "arguments 必须是 object")
        return arguments

    def _route_post(self) -> None:
        parsed = urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        service = self.server.service

        if len(parts) == 3 and parts[0] == "tools" and parts[2].endswith(":invoke"):
            endpoint = parts[1]
            operation = parts[2][: -len(":invoke")]
            if endpoint not in (ENDPOINT_ID, EVALUATION_ENDPOINT_ID):
                raise _HTTPError(
                    404, "endpoint_not_found", f"endpoint not found: {endpoint}"
                )
            body = self._read_json_body()
            arguments = self._invoke_arguments(body)
            if endpoint == ENDPOINT_ID and operation == "describe":
                report = service.describe_crossbench(arguments)
                self._ok(
                    {"endpoint_id": ENDPOINT_ID, "operation": operation, "response": report}
                )
                return
            if endpoint == ENDPOINT_ID and operation == "run":
                snapshot = service.start_run_from_arguments(arguments)
                run_id = snapshot["run_id"]
                self._ok(
                    {
                        "invocation_id": run_id,
                        "attempt_id": "attempt-1",
                        "phase": "running",
                        "accepted": True,
                        "run_id": run_id,
                    },
                    status=202,
                )
                return
            if endpoint == EVALUATION_ENDPOINT_ID and operation == "report":
                report = service.evaluation_report(arguments)
                self._ok(
                    {
                        "endpoint_id": EVALUATION_ENDPOINT_ID,
                        "operation": "report",
                        "response": report,
                    }
                )
                return
            raise _HTTPError(
                404, "operation_not_found", f"operation not found: {operation}"
            )
        if len(parts) == 2 and parts[0] == "tools" and parts[1].endswith(":invoke"):
            tool_id = parts[1][: -len(":invoke")]
            canonical = resolve_tool_id(tool_id)
            if canonical is None:
                raise _HTTPError(404, "tool_not_found", f"ToolSpec not found: {tool_id}")
            spec = TOOL_SPECS[canonical]
            body = self._read_json_body()
            arguments = self._invoke_arguments(body)
            if spec["semantics"] == "query":
                if canonical == TOOL_DESCRIBE:
                    report = service.describe_crossbench(arguments)
                else:
                    report = service.evaluation_report(arguments)
                self._ok(
                    {
                        "tool_id": canonical,
                        "result": {"status": "succeeded", "outputs": report},
                        "response": report,
                    }
                )
                return
            snapshot = service.start_run_from_arguments(arguments)
            run_id = snapshot["run_id"]
            self._ok(
                {
                    "invocation_id": run_id,
                    "attempt_id": "attempt-1",
                    "phase": "running",
                    "accepted": True,
                    "run_id": run_id,
                },
                status=202,
            )
            return
        if len(parts) == 3 and parts[0] == "invocations" and parts[2] == "stop":
            run_id = parts[1]
            stop_status = service.stop_run(run_id)
            if stop_status is None:
                raise _HTTPError(
                    404, "invocation_not_found", f"invocation not found: {run_id}"
                )
            self._ok(
                {"invocation_id": run_id, "stop_status": stop_status}, status=202
            )
            return
        if parts == ["v1", "describe"]:
            body = self._read_json_body()
            if body:
                raise _HTTPError(400, "invalid_request", "describe 不接受参数")
            self._ok(service.describe())
            return
        if parts == ["v1", "runs"]:
            body = self._read_json_body()
            unknown = sorted(
                set(body) - {"case_ids", "cases", "output_dir", "profiles", "evaluation"}
            )
            if unknown:
                raise _HTTPError(
                    400,
                    "invalid_request",
                    f"不支持的字段 {unknown}；只允许 ['case_ids', 'cases', 'evaluation', 'output_dir', 'profiles']",
                )
            snapshot = service.start_run(
                case_ids=body.get("case_ids"),
                inline_cases=body.get("cases"),
                output_dir=body.get("output_dir"),
                profiles=body.get("profiles"),
                evaluation=body.get("evaluation"),
            )
            self._ok(snapshot, status=202)
            return
        if parts == ["v1", "evaluate"]:
            body = self._read_json_body()
            unknown = sorted(set(body) - {"study_id", "observations", "design"})
            if unknown:
                raise _HTTPError(
                    400,
                    "invalid_request",
                    f"不支持的字段 {unknown}；只允许 ['design', 'observations', 'study_id']",
                )
            self._ok(service.evaluation_report(body))
            return
        raise _HTTPError(404, "not_found", f"unknown path: {parsed.path}")


class CrossBenchHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        config: CrossBenchConfig,
        service: _NodeService,
        log: Callable[[str], None],
    ) -> None:
        self.config = config
        self.service = service
        self.log = log
        super().__init__(address, _Handler)


def create_server(
    config: CrossBenchConfig,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_HTTP_PORT,
    client_factory: Callable[[str], GatewayClient] | None = None,
    log: Callable[[str], None] | None = None,
) -> CrossBenchHTTPServer:
    log_fn = log or (lambda _m: None)
    service = _NodeService(config, client_factory=client_factory, log=log_fn)
    try:
        return CrossBenchHTTPServer((host, int(port)), config, service, log_fn)
    except OSError as exc:
        raise CrossBenchError(f"无法监听 {host}:{port}: {exc}") from exc


def serve(
    config: CrossBenchConfig,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_HTTP_PORT,
    client_factory: Callable[[str], GatewayClient] | None = None,
    log: Callable[[str], None] | None = None,
) -> None:
    log_fn = log or (lambda _m: None)
    server = create_server(
        config, host=host, port=port, client_factory=client_factory, log=log_fn
    )
    actual_host, actual_port = server.server_address[:2]
    log_fn(f"[crossbench-eval] HTTP node listening on http://{actual_host}:{actual_port}")
    try:
        server.serve_forever()
    finally:
        server.server_close()


__all__ = [
    "CrossBenchHTTPServer",
    "DEFAULT_HTTP_PORT",
    "create_server",
    "serve",
    "load_config",
]
