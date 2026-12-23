"""按 Case 组整理 Gateway 返回，保留平台原生分数和调度状态。"""

from __future__ import annotations

from typing import Any

from .config import CaseConfig


_REQUIRED = (
    "run_id", "status", "completed_episodes", "total_episodes",
    "success_rate", "result_file", "failure_summary",
)


def _checked_outputs(terminal: Any) -> tuple[dict[str, Any], str | None]:
    """只校验接口数据，不根据批次状态或成功率重新判分。"""
    result = terminal.get("result") if isinstance(terminal, dict) else None
    raw = result.get("outputs") if isinstance(result, dict) else None
    if not isinstance(raw, dict):
        return {}, "终态结果缺少有效的 result.outputs 对象"

    # 仅清理汇总副本，原始响应保留用于追溯。
    outputs = {key: raw.get(key) for key in _REQUIRED}
    errors = [f"缺少 {key}" for key in _REQUIRED if key not in raw]

    def reject(key: str) -> None:
        if key in raw:
            errors.append(f"{key} 无效")
            outputs[key] = None

    if not isinstance(outputs["run_id"], str) or not outputs["run_id"].strip():
        reject("run_id")
    if outputs["status"] not in ("succeeded", "failed", "partial", "stopped"):
        reject("status")
    completed, total = outputs["completed_episodes"], outputs["total_episodes"]
    if type(total) is not int or total < 1:
        reject("total_episodes")
    if type(completed) is not int or completed < 0:
        reject("completed_episodes")
    elif outputs["total_episodes"] is not None and completed > total:
        reject("completed_episodes")

    rate = outputs["success_rate"]
    if rate is not None and (type(rate) not in (int, float) or not 0 <= rate <= 1):
        reject("success_rate")
    for key in ("result_file", "failure_summary"):
        if outputs[key] is not None and not isinstance(outputs[key], str):
            reject(key)
    return outputs, "，".join(errors) or None


def summary_entry(case_id: str, benchmark: str, record: dict[str, Any]) -> dict[str, Any]:
    outputs, validation_error = _checked_outputs(record.get("terminal_result"))
    error = record.get("error")
    if error is None:
        error = validation_error
    return {
        "case_id": case_id,
        "benchmark": benchmark,
        "status": "ok" if error is None else "error",
        "invocation_id": record.get("invocation_id"),
        "terminal_phase": record.get("terminal_phase"),
        "batch_run_id": outputs.get("run_id"),
        "batch_status": outputs.get("status"),
        "completed_episodes": outputs.get("completed_episodes"),
        "total_episodes": outputs.get("total_episodes"),
        "success_rate": outputs.get("success_rate"),
        "result_file": outputs.get("result_file"),
        "failure_summary": outputs.get("failure_summary"),
        "timed_out": bool(record.get("timed_out")),
        "raw_file": record.get("raw_file"),
        "error": error,
    }


def summarize_cases(
    cases: list[CaseConfig], entries: list[dict[str, Any]]
) -> dict[str, Any]:
    """同一组内按平台索引，计数单位为 (case, benchmark)，不按回合计数。"""
    by_case: dict[str, dict[str, Any]] = {case.case_id: {} for case in cases}
    for entry in entries:
        by_case[entry["case_id"]][entry["benchmark"]] = entry

    expected = {(case.case_id, name) for case in cases for name in case.bindings}
    received = {(entry["case_id"], entry["benchmark"]) for entry in entries}
    missing = sorted(expected - received)
    ok_count = sum(entry["status"] == "ok" for entry in entries)
    return {
        "complete": bool(entries) and ok_count == len(expected) and not missing,
        "counts": {"total": len(expected), "ok": ok_count, "error": len(expected) - ok_count},
        "missing": [{"case_id": c, "benchmark": b} for c, b in missing],
        "results": entries,
        "by_case": by_case,
        "note": "按 Case 组保留各平台原生评测结果。counts 统计调度记录，不计算跨平台综合成功率。",
    }
