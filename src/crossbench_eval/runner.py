"""跨基准拉取框架：三个评测节点并行，每个 case 同时送进三个节点。

执行模型
--------
- 每个 benchmark 一条 lane（线程），三条 lane 同时跑。
- 每条 lane：读 skill 信息流 → 按需启动 policy Session 并等到 running →
  逐个 case：describe（Query）→ run（Session）→ 轮询到终态 → 取原始 result 落盘。
- 每个 case 的绑定必须同时含三个节点；结果原样保存，不做跨基准统一。

保存结构（<output_dir>/<run_id>/）
- manifest.json                 本次 run 的配置/输入快照
- capabilities/<bench>/<key>.json  describe 原始返回（按 describe 参数缓存）
- cases/<case_id>/<benchmark>.json 该节点返回的 run 原始记录
- lanes/<benchmark>.json        该 lane 的 skill 信息流、状态与错误
- summary.json                  逐 (case, benchmark) 拉取状态索引（非统一结果）
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import BenchmarkConfig, CaseConfig, CrossBenchConfig, load_config
from .errors import ConfigError, CrossBenchError
from .gateway import GatewayClient, GatewayError
from .paradigms import BENCHMARKS, build_describe_arguments, build_run_arguments
from .skills import SkillFlow, load_skill_flow

TERMINAL_PHASES = frozenset(("completed", "failed", "cancelled", "stopped", "unknown"))
MAX_CONSECUTIVE_STATUS_ERRORS = 5
SCHEMA_VERSION = "0.1"


def _utc_iso(ts: float | None = None) -> str:
    moment = datetime.fromtimestamp(ts, tz=timezone.utc) if ts is not None else datetime.now(timezone.utc)
    return moment.isoformat(timespec="seconds")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _cache_key(describe_arguments: dict[str, Any]) -> str:
    if "suite" in describe_arguments:
        return f"suite-{describe_arguments['suite']}"
    return "default"


@dataclass
class LaneOutcome:
    benchmark: str
    flow: SkillFlow | None
    lane_error: str | None
    capabilities: dict[str, dict[str, Any]]
    records: list[dict[str, Any]]


class _PolicySessionError(CrossBenchError):
    """policy Session 无法进入 running：lane 级失败，后续 case 直接记错不再重试。"""


@dataclass
class RunOutcome:
    run_id: str
    run_dir: Path
    summary: dict[str, Any]
    lanes: dict[str, LaneOutcome]


class CrossBenchRunner:
    """跨基准评测节点主体。"""

    def __init__(
        self,
        config: CrossBenchConfig,
        *,
        client_factory: Callable[[str], GatewayClient] | None = None,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self._client_factory = client_factory or (
            lambda url: GatewayClient(url, timeout_s=config.run.http_timeout_s)
        )
        self._log = log
        self._log_lock = threading.Lock()

    # ------------------------------------------------------------------ helpers

    def _emit(self, message: str) -> None:
        if self._log is None:
            return
        with self._log_lock:
            self._log(message)

    def _load_flow(self, benchmark: str) -> SkillFlow:
        bench_cfg = self.config.benchmarks[benchmark]
        return load_skill_flow(
            benchmark,
            skill_root=bench_cfg.skill_root,
            profile=bench_cfg.profile,
            gateway_url=bench_cfg.gateway_url,
        )

    def _flows(self) -> dict[str, SkillFlow]:
        return {benchmark: self._load_flow(benchmark) for benchmark in BENCHMARKS}

    def _select_cases(self, case_ids: list[str] | None) -> list[CaseConfig]:
        if not case_ids:
            return list(self.config.cases)
        known = {case.case_id for case in self.config.cases}
        unknown = [cid for cid in case_ids if cid not in known]
        if unknown:
            raise ConfigError(f"未知 case id: {unknown}；配置里有 {sorted(known)}")
        wanted = set(case_ids)
        return [case for case in self.config.cases if case.case_id in wanted]

    # ------------------------------------------------------------------ offline plan

    def plan(self, case_ids: list[str] | None = None) -> dict[str, Any]:
        """离线预览：读 skill 信息流 + 按硬编码范式生成每个 case 的派发参数。"""
        flows = self._flows()
        cases = self._select_cases(case_ids)
        dispatch: list[dict[str, Any]] = []
        for case in cases:
            per_bench: dict[str, Any] = {}
            for benchmark in BENCHMARKS:
                flow = flows[benchmark]
                bench_cfg = self.config.benchmarks[benchmark]
                binding = case.bindings[benchmark]
                steps = []
                if flow.policy_tool:
                    steps.append(f"session:{flow.policy_tool}")
                steps.append(f"query:{flow.describe_tool}")
                steps.append(f"session:{flow.run_tool}")
                per_bench[benchmark] = {
                    "gateway_url": flow.gateway_url,
                    "skill_flow": steps,
                    "describe_arguments": build_describe_arguments(benchmark, binding),
                    "run_arguments": build_run_arguments(
                        benchmark, binding, caps=None, defaults=bench_cfg.defaults
                    ),
                }
            dispatch.append({"case_id": case.case_id, "benchmarks": per_bench})
        return {
            "schema_version": SCHEMA_VERSION,
            "benchmarks": {benchmark: flows[benchmark].to_dict() for benchmark in BENCHMARKS},
            "cases": dispatch,
        }

    # ------------------------------------------------------------------ describe

    def describe(self) -> dict[str, Any]:
        """预检：对三个节点查 tool context + 调一次默认 describe，返回原始结果。"""
        flows = self._flows()
        report: dict[str, Any] = {}
        for benchmark in BENCHMARKS:
            flow = flows[benchmark]
            tool_ids = [flow.describe_tool, flow.run_tool]
            if flow.policy_tool:
                tool_ids.append(flow.policy_tool)
            with self._client_factory(flow.gateway_url) as client:
                contexts: dict[str, Any] = {}
                for tool_id in tool_ids:
                    try:
                        contexts[tool_id] = client.get_tool_context(tool_id)
                    except GatewayError as exc:
                        contexts[tool_id] = {"error": str(exc)}
                capabilities = client.invoke_query_tool(flow.describe_tool, {})
            report[benchmark] = {
                "gateway_url": flow.gateway_url,
                "skill": flow.to_dict(),
                "tool_contexts": contexts,
                "capabilities": capabilities,
            }
        return report

    # ------------------------------------------------------------------ run

    def run(
        self,
        case_ids: list[str] | None = None,
        *,
        run_id: str | None = None,
        stop_event: threading.Event | None = None,
    ) -> RunOutcome:
        cases = self._select_cases(case_ids)
        if run_id is None:
            run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8]
        run_dir = self.config.run.output_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=False)
        started_at = _utc_iso()
        _write_json(
            run_dir / "manifest.json",
            {
                "schema_version": SCHEMA_VERSION,
                "run_id": run_id,
                "started_at": started_at,
                "config_path": str(self.config.source_path) if self.config.source_path else None,
                "benchmarks": {
                    name: {
                        "skill_root": str(cfg.skill_root),
                        "profile": cfg.profile,
                        "gateway_url": cfg.gateway_url,
                        "defaults": cfg.defaults,
                    }
                    for name, cfg in self.config.benchmarks.items()
                },
                "run_options": {
                    "poll_interval_s": self.config.run.poll_interval_s,
                    "http_timeout_s": self.config.run.http_timeout_s,
                    "policy_ready_timeout_s": self.config.run.policy_ready_timeout_s,
                    "case_timeout_s": self.config.run.case_timeout_s,
                    "stop_grace_s": self.config.run.stop_grace_s,
                    "result_wait_s": self.config.run.result_wait_s,
                },
                "cases": [
                    {
                        "id": case.case_id,
                        "description": case.description,
                        "bindings": case.bindings,
                    }
                    for case in cases
                ],
            },
        )
        self._emit(f"[run {run_id}] starting {len(cases)} case(s) on 3 benchmarks → {run_dir}")

        lanes: dict[str, LaneOutcome] = {}
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="crossbench") as pool:
            futures = {
                benchmark: pool.submit(
                    self._run_lane, benchmark, cases, run_dir, run_id, stop_event
                )
                for benchmark in BENCHMARKS
            }
            for benchmark in BENCHMARKS:
                lanes[benchmark] = futures[benchmark].result()

        summary = self._assemble_summary(run_id, started_at, cases, lanes)
        _write_json(run_dir / "summary.json", summary)
        self._emit(
            f"[run {run_id}] finished complete={summary['complete']} "
            f"ok={summary['counts']['ok']}/{summary['counts']['total']} → {run_dir / 'summary.json'}"
        )
        return RunOutcome(run_id=run_id, run_dir=run_dir, summary=summary, lanes=lanes)

    # ------------------------------------------------------------------ lane

    def _run_lane(
        self,
        benchmark: str,
        cases: list[CaseConfig],
        run_dir: Path,
        run_id: str,
        stop_event: threading.Event | None = None,
    ) -> LaneOutcome:
        bench_cfg = self.config.benchmarks[benchmark]
        capabilities: dict[str, dict[str, Any]] = {}
        records: list[dict[str, Any]] = []
        done_case_ids: set[str] = set()
        flow: SkillFlow | None = None
        lane_error: str | None = None

        try:
            flow = self._load_flow(benchmark)
        except Exception as exc:  # noqa: BLE001 - lane 级失败转成逐 case 错误
            lane_error = f"{type(exc).__name__}: {exc}"
            self._emit(f"[{benchmark}] skill 信息流加载失败: {lane_error}")
            for case in cases:
                records.append(self._error_record(case.case_id, benchmark, flow, lane_error))
                done_case_ids.add(case.case_id)
            self._write_lane_files(benchmark, flow, capabilities, records, lane_error, run_dir)
            return LaneOutcome(benchmark, flow, lane_error, capabilities, records)

        self._emit(
            f"[{benchmark}] skill={flow.skill_name}@{flow.skill_version} profile={flow.profile} "
            f"mode={flow.mode} gateway={flow.gateway_url} policy_tool={flow.policy_tool}"
        )

        try:
            with self._client_factory(flow.gateway_url) as client:
                policy_invocation: str | None = None

                def ensure_policy() -> str | None:
                    nonlocal policy_invocation
                    if flow.policy_tool is None:
                        return None
                    if policy_invocation is not None:
                        try:
                            snap = client.invocation_status(policy_invocation)
                            if snap.get("phase") not in TERMINAL_PHASES:
                                return policy_invocation
                            self._emit(
                                f"[{benchmark}] policy session {policy_invocation} 已终态 "
                                f"phase={snap.get('phase')}，重新启动"
                            )
                        except GatewayError as exc:
                            self._emit(
                                f"[{benchmark}] 查询 policy session 状态失败（将重启）: {exc}"
                            )
                        policy_invocation = None
                    try:
                        start = client.start_session(flow.policy_tool, {})
                        invocation_id = start.get("invocation_id")
                        if not isinstance(invocation_id, str) or not invocation_id:
                            raise CrossBenchError(
                                f"{benchmark} {flow.policy_tool} 受理响应缺少 invocation_id: {start}"
                            )
                        self._emit(
                            f"[{benchmark}] policy session started inv={invocation_id}; 等待 running"
                        )
                        self._wait_for_phase(
                            client,
                            invocation_id,
                            target="running",
                            timeout_s=self.config.run.policy_ready_timeout_s,
                            label=f"{benchmark} policy",
                            stop_event=stop_event,
                        )
                    except Exception as exc:  # noqa: BLE001 - policy 起不来是 lane 级失败
                        raise _PolicySessionError(
                            f"{type(exc).__name__}: {exc}"
                        ) from exc
                    policy_invocation = invocation_id
                    self._emit(f"[{benchmark}] policy session running inv={invocation_id}")
                    return policy_invocation

                try:
                    started = time.time()
                    for case in cases:
                        if stop_event is not None and stop_event.is_set():
                            self._emit(f"[{benchmark}] 收到 client stop，停止该 lane 的剩余 case")
                            break
                        started = time.time()
                        try:
                            record = self._run_case(
                                benchmark,
                                flow,
                                client,
                                case,
                                bench_cfg,
                                run_dir,
                                capabilities,
                                ensure_policy,
                                run_id,
                                stop_event,
                            )
                        except _PolicySessionError as exc:
                            lane_error = str(exc)
                            self._emit(f"[{benchmark}] policy session 失败，停止该 lane: {lane_error}")
                            for pending in cases:
                                if pending.case_id in done_case_ids:
                                    continue
                                record = self._error_record(
                                    pending.case_id, benchmark, flow, lane_error, started
                                )
                                self._write_raw_record(run_dir, record)
                                records.append(record)
                                done_case_ids.add(pending.case_id)
                            break
                        except Exception as exc:  # noqa: BLE001 - 单 case 失败不拖垮其它 case
                            message = f"{type(exc).__name__}: {exc}"
                            self._emit(f"[{case.case_id}][{benchmark}] 失败: {message}")
                            record = self._error_record(
                                case.case_id, benchmark, flow, message, started
                            )
                            self._write_raw_record(run_dir, record)
                        records.append(record)
                        done_case_ids.add(case.case_id)
                    remaining = [case for case in cases if case.case_id not in done_case_ids]
                    if remaining:
                        reason = (
                            "stopped by client"
                            if stop_event is not None and stop_event.is_set()
                            else lane_error or "case not run"
                        )
                        for pending in remaining:
                            record = self._error_record(
                                pending.case_id, benchmark, flow, reason, started
                            )
                            self._write_raw_record(run_dir, record)
                            records.append(record)
                            done_case_ids.add(pending.case_id)
                finally:
                    if policy_invocation is not None and flow.policy_tool is not None:
                        self._stop_policy(client, benchmark, policy_invocation)
        except Exception as exc:  # noqa: BLE001 - lane 级失败
            lane_error = f"{type(exc).__name__}: {exc}"
            self._emit(f"[{benchmark}] lane 失败: {lane_error}")
            for case in cases:
                if case.case_id in done_case_ids:
                    continue
                record = self._error_record(case.case_id, benchmark, flow, lane_error)
                self._write_raw_record(run_dir, record)
                records.append(record)
                done_case_ids.add(case.case_id)

        self._write_lane_files(benchmark, flow, capabilities, records, lane_error, run_dir)
        return LaneOutcome(benchmark, flow, lane_error, capabilities, records)

    def _run_case(
        self,
        benchmark: str,
        flow: SkillFlow,
        client: GatewayClient,
        case: CaseConfig,
        bench_cfg: BenchmarkConfig,
        run_dir: Path,
        capabilities: dict[str, dict[str, Any]],
        ensure_policy: Callable[[], str | None],
        run_id: str,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        started = time.time()
        binding = case.bindings[benchmark]
        describe_arguments = build_describe_arguments(benchmark, binding)
        key = _cache_key(describe_arguments)
        if key not in capabilities:
            capabilities[key] = client.invoke_query_tool(flow.describe_tool, describe_arguments)
        caps = capabilities[key]

        run_arguments = build_run_arguments(
            benchmark, binding, caps=caps, defaults=bench_cfg.defaults
        )
        ensure_policy()
        start = client.start_session(flow.run_tool, run_arguments)
        invocation_id = start.get("invocation_id")
        if not isinstance(invocation_id, str) or not invocation_id:
            raise CrossBenchError(
                f"{benchmark} {flow.run_tool} 受理响应缺少 invocation_id: {start}"
            )
        self._emit(
            f"[{case.case_id}][{benchmark}] run started inv={invocation_id} args="
            f"{json.dumps(run_arguments, ensure_ascii=False, sort_keys=True)}"
        )
        terminal = self._wait_for_session(
            client, invocation_id, benchmark, case.case_id, stop_event=stop_event
        )
        self._emit(
            f"[{case.case_id}][{benchmark}] terminal phase={terminal['phase']} "
            f"timed_out={terminal['timed_out']} error={terminal['error']}"
        )
        record: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "case_id": case.case_id,
            "benchmark": benchmark,
            "skill": {
                "name": flow.skill_name,
                "version": flow.skill_version,
                "profile": flow.profile,
                "gateway_url": flow.gateway_url,
            },
            "started_at": _utc_iso(started),
            "finished_at": _utc_iso(),
            "describe_arguments": describe_arguments,
            "run_arguments": run_arguments,
            "invocation_id": invocation_id,
            "start_response": start,
            "terminal_phase": terminal["phase"],
            "terminal_snapshot": terminal["snapshot"],
            "terminal_result": terminal["result_data"],
            "timed_out": terminal["timed_out"],
            "error": terminal["error"],
        }
        self._write_raw_record(run_dir, record)
        return record

    def _error_record(
        self,
        case_id: str,
        benchmark: str,
        flow: SkillFlow | None,
        error: str,
        started: float | None = None,
    ) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "case_id": case_id,
            "benchmark": benchmark,
            "skill": (
                {
                    "name": flow.skill_name,
                    "version": flow.skill_version,
                    "profile": flow.profile,
                    "gateway_url": flow.gateway_url,
                }
                if flow is not None
                else None
            ),
            "started_at": _utc_iso(started),
            "finished_at": _utc_iso(),
            "describe_arguments": None,
            "run_arguments": None,
            "invocation_id": None,
            "start_response": None,
            "terminal_phase": None,
            "terminal_snapshot": None,
            "terminal_result": None,
            "timed_out": False,
            "error": error,
        }

    def _write_raw_record(self, run_dir: Path, record: dict[str, Any]) -> None:
        path = run_dir / "cases" / record["case_id"] / f"{record['benchmark']}.json"
        record["raw_file"] = str(path.relative_to(run_dir)).replace(os.sep, "/")
        _write_json(path, record)

    def _write_lane_files(
        self,
        benchmark: str,
        flow: SkillFlow | None,
        capabilities: dict[str, dict[str, Any]],
        records: list[dict[str, Any]],
        lane_error: str | None,
        run_dir: Path,
    ) -> None:
        for key, caps in capabilities.items():
            _write_json(run_dir / "capabilities" / benchmark / f"{key}.json", caps)
        _write_json(
            run_dir / "lanes" / f"{benchmark}.json",
            {
                "benchmark": benchmark,
                "lane_error": lane_error,
                "skill_flow": flow.to_dict() if flow is not None else None,
                "capability_keys": sorted(capabilities),
                "cases": [
                    {
                        "case_id": record["case_id"],
                        "error": record.get("error"),
                        "raw_file": record.get("raw_file"),
                    }
                    for record in records
                ],
            },
        )

    # ------------------------------------------------------------------ session polling

    def _wait_for_phase(
        self,
        client: GatewayClient,
        invocation_id: str,
        *,
        target: str,
        timeout_s: float,
        label: str,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        poll_s = self.config.run.poll_interval_s
        deadline = time.monotonic() + timeout_s
        consecutive_errors = 0
        while True:
            if stop_event is not None and stop_event.is_set():
                raise CrossBenchError(f"{label} session {invocation_id} 等待期间收到 client stop")
            try:
                snapshot = client.invocation_status(invocation_id)
                consecutive_errors = 0
            except GatewayError as exc:
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_STATUS_ERRORS:
                    raise
                self._emit(f"[{label}] status 查询失败({consecutive_errors}): {exc}")
                snapshot = None
            if snapshot is not None:
                phase = snapshot.get("phase")
                if phase == target:
                    return snapshot
                if phase in TERMINAL_PHASES:
                    detail = snapshot.get("error") or snapshot.get("observation_error")
                    raise CrossBenchError(
                        f"{label} session {invocation_id} 在到达 {target!r} 前进入终态 "
                        f"phase={phase!r} detail={detail}"
                    )
            if time.monotonic() >= deadline:
                raise CrossBenchError(
                    f"{label} session {invocation_id} 在 {timeout_s}s 内未进入 {target!r}"
                )
            time.sleep(poll_s)

    def _wait_for_session(
        self,
        client: GatewayClient,
        invocation_id: str,
        benchmark: str,
        case_id: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        poll_s = self.config.run.poll_interval_s
        case_timeout = self.config.run.case_timeout_s
        stop_grace = self.config.run.stop_grace_s
        deadline = time.monotonic() + case_timeout if case_timeout else None
        stop_requested = False
        timed_out = False
        consecutive_errors = 0
        snapshot: dict[str, Any] | None = None

        while True:
            try:
                snapshot = client.invocation_status(invocation_id)
                consecutive_errors = 0
            except GatewayError as exc:
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_STATUS_ERRORS:
                    return self._terminal_payload(
                        phase="unknown",
                        snapshot=snapshot,
                        result_data=None,
                        timed_out=stop_requested,
                        error=f"status 查询连续失败: {exc}",
                    )
                self._emit(f"[{case_id}][{benchmark}] status 查询失败({consecutive_errors}): {exc}")
            phase = snapshot.get("phase") if isinstance(snapshot, dict) else None
            if phase in TERMINAL_PHASES:
                result_data, result_error = self._fetch_terminal_result(client, invocation_id)
                return self._terminal_payload(
                    phase=str(phase),
                    snapshot=snapshot,
                    result_data=result_data,
                    timed_out=stop_requested,
                    error=result_error,
                )
            now = time.monotonic()
            stop_triggered = stop_event is not None and stop_event.is_set()
            if not stop_requested and (
                stop_triggered or (deadline is not None and now >= deadline)
            ):
                reason = (
                    "收到 client stop"
                    if stop_triggered
                    else f"超过 case_timeout={case_timeout}s"
                )
                self._emit(
                    f"[{case_id}][{benchmark}] {reason}，请求 stop inv={invocation_id}"
                )
                stop_requested = True
                timed_out = True
                try:
                    client.stop_session(invocation_id)
                except GatewayError as exc:
                    self._emit(f"[{case_id}][{benchmark}] stop 请求失败: {exc}")
                deadline = now + stop_grace
            elif deadline is not None and stop_requested and now >= deadline:
                return self._terminal_payload(
                    phase=str(phase) if phase else "unknown",
                    snapshot=snapshot,
                    result_data=None,
                    timed_out=True,
                    error=f"请求 stop 后 {stop_grace}s 内未进入终态",
                )
            time.sleep(poll_s)

    def _fetch_terminal_result(
        self, client: GatewayClient, invocation_id: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        poll_s = self.config.run.poll_interval_s
        deadline = time.monotonic() + self.config.run.result_wait_s
        last_error: str | None = None
        while True:
            try:
                status_code, data = client.invocation_result(invocation_id)
                if status_code == 200 and data.get("status") == "available":
                    return data, None
                last_error = f"result status={data.get('status')!r} (HTTP {status_code})"
            except GatewayError as exc:
                last_error = str(exc)
            if time.monotonic() >= deadline:
                return None, (
                    f"session 已终态但 {self.config.run.result_wait_s}s 内取不到 result: {last_error}"
                )
            time.sleep(poll_s)

    @staticmethod
    def _terminal_payload(
        *,
        phase: str,
        snapshot: dict[str, Any] | None,
        result_data: dict[str, Any] | None,
        timed_out: bool,
        error: str | None,
    ) -> dict[str, Any]:
        return {
            "phase": phase,
            "snapshot": snapshot,
            "result_data": result_data,
            "timed_out": timed_out,
            "error": error,
        }

    def _stop_policy(self, client: GatewayClient, benchmark: str, invocation_id: str) -> None:
        try:
            client.stop_session(invocation_id)
            self._emit(f"[{benchmark}] policy session stop requested inv={invocation_id}")
        except GatewayError as exc:
            self._emit(f"[{benchmark}] policy session stop 失败: {exc}")
            return
        poll_s = self.config.run.poll_interval_s
        deadline = time.monotonic() + self.config.run.stop_grace_s
        while time.monotonic() < deadline:
            try:
                snapshot = client.invocation_status(invocation_id)
                if snapshot.get("phase") in TERMINAL_PHASES:
                    self._emit(
                        f"[{benchmark}] policy session stopped phase={snapshot.get('phase')}"
                    )
                    return
            except GatewayError:
                pass
            time.sleep(poll_s)
        self._emit(f"[{benchmark}] policy session 未在 stop_grace 内确认终态 inv={invocation_id}")

    # ------------------------------------------------------------------ summary

    def _assemble_summary(
        self,
        run_id: str,
        started_at: str,
        cases: list[CaseConfig],
        lanes: dict[str, LaneOutcome],
    ) -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        lanes_meta: dict[str, Any] = {}
        for benchmark in BENCHMARKS:
            lane = lanes[benchmark]
            lanes_meta[benchmark] = {
                "lane_error": lane.lane_error,
                "skill_flow": lane.flow.to_dict() if lane.flow is not None else None,
                "capability_keys": sorted(lane.capabilities),
            }
            by_case = {record["case_id"]: record for record in lane.records}
            for case in cases:
                record = by_case.get(case.case_id) or self._error_record(
                    case.case_id, benchmark, lane.flow, lane.lane_error or "lane 未返回该 case"
                )
                entries.append(self._summary_entry(case.case_id, benchmark, record))
        question = {(e["case_id"], e["benchmark"]) for e in entries}
        expected = {(case.case_id, benchmark) for case in cases for benchmark in BENCHMARKS}
        missing = sorted(expected - question)
        ok_count = sum(1 for entry in entries if entry["status"] == "ok")
        return {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": _utc_iso(),
            "complete": bool(entries) and ok_count == len(expected) and not missing,
            "counts": {"total": len(expected), "ok": ok_count, "error": len(expected) - ok_count},
            "missing": [{"case_id": c, "benchmark": b} for c, b in missing],
            "lanes": lanes_meta,
            "results": entries,
            "note": (
                "每条结果保留对应评测节点的原始返回（terminal_result 原样落盘），"
                "本节点不做跨基准口径统一或重新判分。"
            ),
        }

    @staticmethod
    def _summary_entry(case_id: str, benchmark: str, record: dict[str, Any]) -> dict[str, Any]:
        terminal_result = record.get("terminal_result")
        outputs: dict[str, Any] | None = None
        if isinstance(terminal_result, dict):
            result_obj = terminal_result.get("result")
            if isinstance(result_obj, dict) and isinstance(result_obj.get("outputs"), dict):
                outputs = result_obj["outputs"]
        ok = record.get("error") is None and isinstance(terminal_result, dict)
        return {
            "case_id": case_id,
            "benchmark": benchmark,
            "status": "ok" if ok else "error",
            "invocation_id": record.get("invocation_id"),
            "terminal_phase": record.get("terminal_phase"),
            "batch_status": outputs.get("status") if outputs else None,
            "completed_episodes": outputs.get("completed_episodes") if outputs else None,
            "total_episodes": outputs.get("total_episodes") if outputs else None,
            "timed_out": bool(record.get("timed_out")),
            "raw_file": record.get("raw_file"),
            "error": record.get("error"),
        }


def load_and_run(path: str | Path, *, case_ids: list[str] | None = None) -> RunOutcome:
    return CrossBenchRunner(load_config(path)).run(case_ids)


__all__ = [
    "CrossBenchRunner",
    "LaneOutcome",
    "RunOutcome",
    "TERMINAL_PHASES",
    "load_and_run",
]
