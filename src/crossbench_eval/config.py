"""配置加载与校验。

一个跨基准评测配置 = 已配置节点的 skill 信息 + 一份 case 列表。
每个 case 至少绑定一个已配置的平台。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection

import yaml

from .errors import ConfigError
from .paradigms import BENCHMARKS, validate_binding_static, validate_defaults

CONFIG_SCHEMA_VERSION = "0.1"
RUN_OPTION_KEYS = frozenset(
    (
        "output_dir",
        "poll_interval_s",
        "http_timeout_s",
        "policy_ready_timeout_s",
        "case_timeout_s",
        "stop_grace_s",
        "result_wait_s",
    )
)
BENCHMARK_CONFIG_KEYS = frozenset(("skill_root", "profile", "gateway_url", "defaults"))
CASE_KEYS = frozenset(("id", "description", *BENCHMARKS))


@dataclass(frozen=True)
class RunOptions:
    output_dir: Path
    poll_interval_s: float = 2.0
    http_timeout_s: float = 30.0
    policy_ready_timeout_s: float = 900.0
    case_timeout_s: float | None = None
    stop_grace_s: float = 60.0
    result_wait_s: float = 30.0


@dataclass(frozen=True)
class BenchmarkConfig:
    name: str
    skill_root: Path
    profile: str
    gateway_url: str | None
    defaults: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CaseConfig:
    case_id: str
    bindings: dict[str, dict[str, Any]]
    description: str | None = None


@dataclass(frozen=True)
class CrossBenchConfig:
    benchmarks: dict[str, BenchmarkConfig]
    cases: list[CaseConfig]
    run: RunOptions
    source_path: Path | None = None


def _require_mapping(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{what} 必须是 mapping")
    return value


def _require_str(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{what} 必须是非空字符串")
    return value.strip()


def _require_positive_float(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
        raise ConfigError(f"{what} 必须是正数，收到 {value!r}")
    return float(value)


def _resolve_path(raw: str, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def load_config(path: str | Path, *, check_skill_roots: bool = True) -> CrossBenchConfig:
    """加载配置；``check_skill_roots=False`` 只做离线结构校验（Dora 打包自检用）。"""
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"配置文件不存在: {config_path}")
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"读取配置失败 ({config_path}): {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"配置顶层必须是 mapping: {config_path}")
    base_dir = config_path.resolve().parent

    version = raw.get("schema_version")
    if version is not None and str(version) != CONFIG_SCHEMA_VERSION:
        raise ConfigError(
            f"schema_version={version!r} 不受支持；本版本支持 {CONFIG_SCHEMA_VERSION!r}"
        )

    # ---- benchmarks：按需声明平台 ----
    raw_benchmarks = _require_mapping(raw.get("benchmarks"), "benchmarks")
    unknown_bench = sorted(set(raw_benchmarks) - set(BENCHMARKS))
    if unknown_bench:
        raise ConfigError(f"benchmarks 含未知节点 {unknown_bench}；只支持 {list(BENCHMARKS)}")
    if not raw_benchmarks:
        raise ConfigError("benchmarks 至少需要一个节点配置")

    benchmarks: dict[str, BenchmarkConfig] = {}
    for name in raw_benchmarks:
        entry = _require_mapping(raw_benchmarks[name], f"benchmarks.{name}")
        unknown = sorted(set(entry) - BENCHMARK_CONFIG_KEYS)
        if unknown:
            raise ConfigError(
                f"benchmarks.{name} 含不支持的键 {unknown}；只允许 {sorted(BENCHMARK_CONFIG_KEYS)}"
            )
        skill_root = _resolve_path(
            _require_str(entry.get("skill_root"), f"benchmarks.{name}.skill_root"), base_dir
        )
        if check_skill_roots and not skill_root.is_dir():
            raise ConfigError(f"benchmarks.{name}.skill_root 目录不存在: {skill_root}")
        profile = _require_str(entry.get("profile"), f"benchmarks.{name}.profile")
        gateway_url = entry.get("gateway_url")
        if gateway_url is not None:
            gateway_url = _require_str(gateway_url, f"benchmarks.{name}.gateway_url").rstrip("/")
        defaults = validate_defaults(name, entry.get("defaults"))
        benchmarks[name] = BenchmarkConfig(
            name=name,
            skill_root=skill_root,
            profile=profile,
            gateway_url=gateway_url,
            defaults=defaults,
        )

    # ---- run options ----
    raw_run = raw.get("run")
    if raw_run is None:
        raw_run = {}
    raw_run = _require_mapping(raw_run, "run")
    unknown_run = sorted(set(raw_run) - RUN_OPTION_KEYS)
    if unknown_run:
        raise ConfigError(f"run 含不支持的键 {unknown_run}；只允许 {sorted(RUN_OPTION_KEYS)}")
    output_dir = _resolve_path(
        _require_str(raw_run.get("output_dir", "runs/crossbench"), "run.output_dir"), base_dir
    )
    case_timeout = raw_run.get("case_timeout_s")
    if case_timeout is not None:
        case_timeout = _require_positive_float(case_timeout, "run.case_timeout_s")
    run_options = RunOptions(
        output_dir=output_dir,
        poll_interval_s=_require_positive_float(
            raw_run.get("poll_interval_s", 2.0), "run.poll_interval_s"
        ),
        http_timeout_s=_require_positive_float(
            raw_run.get("http_timeout_s", 30.0), "run.http_timeout_s"
        ),
        policy_ready_timeout_s=_require_positive_float(
            raw_run.get("policy_ready_timeout_s", 900.0), "run.policy_ready_timeout_s"
        ),
        case_timeout_s=case_timeout,
        stop_grace_s=_require_positive_float(
            raw_run.get("stop_grace_s", 60.0), "run.stop_grace_s"
        ),
        result_wait_s=_require_positive_float(
            raw_run.get("result_wait_s", 30.0), "run.result_wait_s"
        ),
    )

    # ---- cases：仅校验实际绑定的平台 ----
    cases = parse_cases(raw.get("cases"), available=benchmarks)

    return CrossBenchConfig(
        benchmarks=benchmarks, cases=cases, run=run_options, source_path=config_path
    )


def parse_cases(
    raw_cases: Any, *, available: Collection[str] = BENCHMARKS, where: str = "cases"
) -> list[CaseConfig]:
    """校验 case 列表：每组至少绑定一个已配置的平台。"""
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ConfigError(f"{where} 必须是非空列表")
    cases: list[CaseConfig] = []
    seen_ids: set[str] = set()
    for index, raw_case in enumerate(raw_cases):
        slot = f"{where}[{index}]"
        case = _require_mapping(raw_case, slot)
        unknown = sorted(set(case) - CASE_KEYS)
        if unknown:
            raise ConfigError(f"{slot} 含不支持的键 {unknown}；只允许 {sorted(CASE_KEYS)}")
        case_id = _require_str(case.get("id"), f"{slot}.id")
        if case_id in seen_ids:
            raise ConfigError(f"case id 重复: {case_id!r}")
        if any(sep in case_id for sep in ("/", "\\", "..")):
            raise ConfigError(f"case id 含路径字符: {case_id!r}")
        seen_ids.add(case_id)
        description = case.get("description")
        if description is not None and not isinstance(description, str):
            raise ConfigError(f"{slot}.description 必须是字符串")

        selected = [name for name in BENCHMARKS if name in case]
        if not selected:
            raise ConfigError(f"case {case_id!r} 缺少评测节点绑定，至少选择一个平台")
        missing = [name for name in selected if name not in available]
        if missing:
            raise ConfigError(f"case {case_id!r} 缺少节点配置: {missing}")
        bindings: dict[str, dict[str, Any]] = {}
        for bench in selected:
            try:
                bindings[bench] = validate_binding_static(bench, case[bench])
            except ConfigError as exc:
                raise ConfigError(f"case {case_id!r} 的 {bench} 绑定非法: {exc}") from exc
        cases.append(CaseConfig(case_id=case_id, bindings=bindings, description=description))
    return cases


__all__ = [
    "CONFIG_SCHEMA_VERSION",
    "BenchmarkConfig",
    "CaseConfig",
    "CrossBenchConfig",
    "RunOptions",
    "load_config",
    "parse_cases",
]
