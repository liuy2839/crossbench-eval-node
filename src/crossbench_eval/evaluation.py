"""评估观测台账：把跨基准 run 的原生结果整理成带分支/预算标注的观测并落盘。

布局（<output_dir> = config.run.output_dir）::

    <output_dir>/evaluations/<study_id>/observations.jsonl   追加式观测台账
    <output_dir>/evaluations/<study_id>/design.json          可选评估设计（T/阈值/逻辑约束等）

每次带 evaluation 标注的 run（CLI `run --evaluation` / HTTP 工具参数 `evaluation`）
结束后，把 (target, benchmark) 的原生 success_rate 按 point 标注（role/source/t/...）
追加到台账；随后用 `evaluate` 或工具 `crossbench.evaluation.report` 按指标体系
计算逐任务对指标与总的效果评估。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import ConfigError, EvaluationError
from .metrics import evaluate_observations, normalize_design

EVAL_SPEC_KEYS = frozenset(("study_id", "points", "design"))
POINT_KEYS = frozenset(
    ("target", "role", "source", "t", "source_budget", "mismatch_source", "benchmark")
)
_ROLES = ("cold", "matched", "mismatch", "source")
_WRITE_LOCK = threading.Lock()


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value == value
        and abs(float(value)) != float("inf")
    )


def validate_study_id(study_id: Any) -> str:
    if not isinstance(study_id, str) or not study_id.strip():
        raise ConfigError("study_id 必须是非空字符串")
    if any(sep in study_id for sep in ("/", "\\", "..")) or study_id.startswith("."):
        raise ConfigError(f"study_id 含路径字符: {study_id!r}")
    return study_id.strip()


def evaluations_root(output_dir: str | Path) -> Path:
    return Path(output_dir) / "evaluations"


def study_dir(output_dir: str | Path, study_id: str) -> Path:
    return evaluations_root(output_dir) / validate_study_id(study_id)


def observations_path(output_dir: str | Path, study_id: str) -> Path:
    return study_dir(output_dir, study_id) / "observations.jsonl"


def design_path(output_dir: str | Path, study_id: str) -> Path:
    return study_dir(output_dir, study_id) / "design.json"


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _validate_point(raw: Any, index: int) -> dict[str, Any]:
    where = f"evaluation.points[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} 必须是 object")
    unknown = sorted(set(raw) - POINT_KEYS)
    if unknown:
        raise ConfigError(
            f"{where} 含不支持的键 {unknown}；只允许 {sorted(POINT_KEYS)}"
        )
    target = raw.get("target")
    if not isinstance(target, str) or not target.strip():
        raise ConfigError(f"{where}.target 必须是非空字符串")
    role = raw.get("role")
    if role not in _ROLES:
        raise ConfigError(f"{where}.role 必须是 {list(_ROLES)} 之一，收到 {role!r}")
    source = raw.get("source")
    if role in ("matched", "mismatch"):
        if not isinstance(source, str) or not source.strip():
            raise ConfigError(f"{where}.source 在 role={role} 时必须是非空字符串")
        source = source.strip()
    elif source is not None:
        raise ConfigError(f"{where}.source 只对 role=matched/mismatch 有效")
    t_value = raw.get("t")
    if role == "source":
        if t_value is not None:
            raise ConfigError(f"{where}.t 对 role=source 无意义，请不要填写")
        t_value = None
    else:
        if t_value is None:
            raise ConfigError(f"{where} 缺少 t（目标预算）")
        if not _is_number(t_value) or t_value < 0:
            raise ConfigError(f"{where}.t 必须是 ≥ 0 的数值，收到 {t_value!r}")
        t_value = float(t_value)
    source_budget = raw.get("source_budget")
    if source_budget is not None:
        if not _is_number(source_budget) or source_budget < 0:
            raise ConfigError(f"{where}.source_budget 必须是 ≥ 0 的数值，收到 {source_budget!r}")
        source_budget = float(source_budget)
    mismatch_source = raw.get("mismatch_source")
    if mismatch_source is not None:
        if role != "matched":
            raise ConfigError(f"{where}.mismatch_source 只在 role=matched 时有效")
        if not isinstance(mismatch_source, str) or not mismatch_source.strip():
            raise ConfigError(f"{where}.mismatch_source 必须是非空字符串")
        mismatch_source = mismatch_source.strip()
    benchmark = raw.get("benchmark")
    if benchmark is not None and (not isinstance(benchmark, str) or not benchmark.strip()):
        raise ConfigError(f"{where}.benchmark 必须是非空字符串或 null")
    return {
        "target": target.strip(),
        "role": role,
        "source": source,
        "t": t_value,
        "source_budget": source_budget,
        "mismatch_source": mismatch_source,
        "benchmark": benchmark.strip() if isinstance(benchmark, str) else None,
    }


def validate_evaluation_spec(spec: Any) -> tuple[str, list[dict[str, Any]], Any]:
    """校验 run 携带的 evaluation 标注，返回 (study_id, points, raw_design)。"""
    if not isinstance(spec, dict):
        raise ConfigError("evaluation 必须是 object")
    unknown = sorted(set(spec) - EVAL_SPEC_KEYS)
    if unknown:
        raise ConfigError(
            f"evaluation 含不支持的键 {unknown}；只允许 {sorted(EVAL_SPEC_KEYS)}"
        )
    study_id = validate_study_id(spec.get("study_id"))
    raw_points = spec.get("points")
    if not isinstance(raw_points, list) or not raw_points:
        raise ConfigError("evaluation.points 必须是非空列表")
    points = [_validate_point(point, index) for index, point in enumerate(raw_points)]
    design = spec.get("design")
    if design is not None:
        normalize_design(design)
    return study_id, points, design


def save_design(output_dir: str | Path, study_id: str, design: Any) -> Path:
    normalize_design(design)
    path = design_path(output_dir, study_id)
    _write_json_atomic(path, design)
    return path


def load_design(output_dir: str | Path, study_id: str) -> Any | None:
    path = design_path(output_dir, study_id)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationError(f"读取评估设计失败 ({path}): {exc}") from exc


def load_observations(output_dir: str | Path, study_id: str) -> list[dict[str, Any]]:
    path = observations_path(output_dir, study_id)
    if not path.is_file():
        raise EvaluationError(f"未找到 study {study_id!r} 的观测台账: {path}")
    observations: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EvaluationError(f"读取观测台账失败 ({path}): {exc}") from exc
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EvaluationError(f"{path} 第 {line_number} 行不是合法 JSON: {exc}") from exc
        if not isinstance(item, dict):
            raise EvaluationError(f"{path} 第 {line_number} 行必须是 JSON object")
        observations.append(item)
    return observations


def append_observations(
    output_dir: str | Path, study_id: str, observations: list[dict[str, Any]]
) -> Path:
    if not observations:
        return observations_path(output_dir, study_id)
    path = observations_path(output_dir, study_id)
    lines = "".join(
        json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n" for item in observations
    )
    with _WRITE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(lines)
    return path


def record_run_evaluation(
    run_dir: str | Path,
    summary: dict[str, Any],
    spec: Any,
    output_dir: str | Path,
) -> dict[str, Any]:
    """从一次 run 的 summary.by_case 提取有效原生结果，按 evaluation 标注记入台账。"""
    study_id, points, design = validate_evaluation_spec(spec)
    if design is not None:
        save_design(output_dir, study_id, design)
    by_case = summary.get("by_case")
    if not isinstance(by_case, dict):
        by_case = {}
    recorded_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    recorded: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for point in points:
        target = point["target"]
        case_entries = by_case.get(target)
        if not isinstance(case_entries, dict) or not case_entries:
            skipped.append(
                {
                    "target": target,
                    "benchmark": point["benchmark"],
                    "role": point["role"],
                    "reason": f"本次 run 未评测 target case {target!r}",
                }
            )
            continue
        for benchmark in sorted(case_entries):
            if point["benchmark"] is not None and benchmark != point["benchmark"]:
                continue
            entry = case_entries[benchmark] or {}
            skip_reason: str | None = None
            if entry.get("status") != "ok":
                skip_reason = f"调度记录 status={entry.get('status')!r}: {entry.get('error')}"
            elif entry.get("batch_status") != "succeeded":
                skip_reason = f"批次状态 batch_status={entry.get('batch_status')!r} 不是 succeeded"
            else:
                rate = entry.get("success_rate")
                if not _is_number(rate) or not 0 <= float(rate) <= 1:
                    skip_reason = f"没有有效的 success_rate: {rate!r}"
            if skip_reason is not None:
                skipped.append(
                    {
                        "target": target,
                        "benchmark": benchmark,
                        "role": point["role"],
                        "source": point["source"],
                        "reason": skip_reason,
                    }
                )
                continue
            observation: dict[str, Any] = {
                "target": target,
                "benchmark": benchmark,
                "role": point["role"],
                "source": point["source"],
                "success_rate": float(entry["success_rate"]),
                "run_id": summary.get("run_id"),
                "invocation_id": entry.get("invocation_id"),
                "raw_file": entry.get("raw_file"),
                "batch_run_id": entry.get("batch_run_id"),
                "completed_episodes": entry.get("completed_episodes"),
                "total_episodes": entry.get("total_episodes"),
                "recorded_at": recorded_at,
            }
            if point["role"] != "source":
                observation["t"] = point["t"]
            if point["source_budget"] is not None:
                observation["source_budget"] = point["source_budget"]
            if point["mismatch_source"] is not None:
                observation["mismatch_source"] = point["mismatch_source"]
            recorded.append(observation)

    if recorded:
        append_observations(output_dir, study_id, recorded)
    result = {
        "study_id": study_id,
        "recorded_count": len(recorded),
        "skipped_count": len(skipped),
        "observations": recorded,
        "skipped": skipped,
    }
    run_path = Path(run_dir) / "evaluation.json"
    try:
        _write_json_atomic(run_path, result)
    except OSError as exc:
        result["write_error"] = f"写 {run_path} 失败: {exc}"
    return result


def build_report(
    output_dir: str | Path,
    *,
    study_id: Any = None,
    observations: Any = None,
    design: Any = None,
) -> dict[str, Any]:
    """读取台账或使用内联观测，调用指标体系生成总的效果评估报告。"""
    resolved_study: str | None = None
    if study_id is not None:
        resolved_study = validate_study_id(study_id)
    if observations is None:
        if resolved_study is None:
            raise ConfigError("需要 study_id 或 observations")
        observations = load_observations(output_dir, resolved_study)
    elif not isinstance(observations, list):
        raise ConfigError("observations 必须是观测对象列表")
    if design is None and resolved_study is not None:
        design = load_design(output_dir, resolved_study)
    if design is not None and not isinstance(design, dict):
        raise ConfigError("design 必须是 object")
    return evaluate_observations(observations, design)


__all__ = [
    "append_observations",
    "build_report",
    "design_path",
    "evaluations_root",
    "load_design",
    "load_observations",
    "observations_path",
    "record_run_evaluation",
    "save_design",
    "validate_evaluation_spec",
    "validate_study_id",
]
