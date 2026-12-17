"""三个评测节点的硬编码范式适配（condition branches）。

三个节点虽然都走 Forge Gateway Tool API，但各自的参数 schema / 流程条件不同。
这里**把条件写死**，按 benchmark 分支决定怎么进行评测：

- RoboDojo：三工具 describe/run/policy；run 参数为
  `task_ids, init_state_ids, num_runs, max_steps, seed`。**没有 suite 参数**，
  且 suite 不能在 run 时切换（节点启动时按 profile 的 benchmark.yaml 固定）。
- RoboTwin：三工具 describe/run/policy；run **必须**带 `suite`（gateway schema
  枚举只有 `robotwin`），`num_runs` 上限 1，`max_steps` 上限 1800。
- LIBERO：三工具 describe/run/policy；describe/run 接受可选 `suite`
  （白名单 `libero_10/spatial/object/goal`，以 describe 的 `suites` 为准），
  不传时用 profile 默认 suite。

独立 `vlm` profile 只暴露 describe/run 两工具，没有 policy Session 可启停；
这由 `skills.py` 读出的 flow 决定，本模块的 run 参数适配逻辑不变。
"""

from __future__ import annotations

from typing import Any, Mapping

from .errors import ConfigError

BENCHMARKS = ("robodojo", "robotwin", "libero")

RUN_ARGUMENT_KEYS = frozenset(("suite", "task_ids", "init_state_ids", "num_runs", "max_steps", "seed"))
DEFAULT_KEYS = frozenset(("num_runs", "max_steps", "seed"))

LIBERO_SUITES = ("libero_10", "libero_spatial", "libero_object", "libero_goal")
ROBOTWIN_SUITES = ("robotwin",)

# 各 benchmark 的硬编码兜底默认值（Binding → benchmark defaults → describe defaults 都缺时使用）
FALLBACK_DEFAULTS: dict[str, dict[str, int]] = {
    "robodojo": {"num_runs": 1, "max_steps": 700, "seed": 0},
    "robotwin": {"num_runs": 1, "max_steps": 1800, "seed": 0},
    "libero": {"num_runs": 1, "max_steps": 520, "seed": 0},
}

# gateway.yaml input_schema 写死的上限（动态 limits 再叠一层）
ROBOTWIN_MAX_NUM_RUNS = 1
ROBOTWIN_MAX_STEPS = 1800
ROBODOJO_MAX_STEPS = 2000


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_int(value: Any, field: str, *, minimum: int) -> int:
    if not _is_int(value):
        raise ConfigError(f"{field} 必须是整数，收到 {value!r}")
    if value < minimum:
        raise ConfigError(f"{field} 必须 ≥ {minimum}，收到 {value}")
    return value


def normalize_id_list(value: Any, *, field: str, benchmark: str) -> list[int]:
    """解析 task_ids / init_state_ids：int / int 列表 / "0-2,5" 范围串。

    显式禁止 `all` / null / 空列表：避免漏配变成整库全量评测。
    """
    if value is None:
        raise ConfigError(
            f"{benchmark}.{field} 必须显式给出（int / int 列表 / '0-2,5'），不允许省略或 null"
        )
    if isinstance(value, bool):
        raise ConfigError(f"{benchmark}.{field} 不能是布尔值")
    if _is_int(value):
        out = [value]
    elif isinstance(value, (list, tuple)):
        out = []
        for item in value:
            if not _is_int(item):
                raise ConfigError(f"{benchmark}.{field} 列表元素必须是整数，收到 {item!r}")
            out.append(item)
    elif isinstance(value, str):
        text = value.strip()
        if not text or text.lower() == "all":
            raise ConfigError(
                f"{benchmark}.{field} 不允许 'all'/空串；请显式给出范围串（例如 '0-2,5'）"
            )
        out = []
        for part in text.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                lo_s, sep, hi_s = part.partition("-")
                try:
                    lo, hi = int(lo_s), int(hi_s)
                except ValueError as exc:
                    raise ConfigError(f"{benchmark}.{field} 范围非法: {part!r}") from exc
                if lo > hi:
                    raise ConfigError(f"{benchmark}.{field} 范围 lo>hi: {part!r}")
                out.extend(range(lo, hi + 1))
            else:
                try:
                    out.append(int(part))
                except ValueError as exc:
                    raise ConfigError(f"{benchmark}.{field} 元素非法: {part!r}") from exc
    else:
        raise ConfigError(
            f"{benchmark}.{field} 必须是 int / int 列表 / 范围串，收到 {type(value).__name__}"
        )
    if not out:
        raise ConfigError(f"{benchmark}.{field} 不能为空列表；要跑全部请显式列出 id")
    if any(i < 0 for i in out):
        raise ConfigError(f"{benchmark}.{field} 不能含负数: {out}")
    return out


def validate_defaults(benchmark: str, defaults: Mapping[str, Any] | None) -> dict[str, Any]:
    if benchmark not in BENCHMARKS:
        raise ConfigError(f"未知 benchmark: {benchmark!r}")
    if defaults is None:
        return {}
    if not isinstance(defaults, Mapping):
        raise ConfigError(f"benchmarks.{benchmark}.defaults 必须是 mapping")
    unknown = sorted(set(defaults) - DEFAULT_KEYS)
    if unknown:
        raise ConfigError(
            f"benchmarks.{benchmark}.defaults 含不支持的键 {unknown}；只允许 {sorted(DEFAULT_KEYS)}"
        )
    clean = dict(defaults)
    if "num_runs" in clean:
        _require_int(clean["num_runs"], f"{benchmark}.defaults.num_runs", minimum=1)
        if benchmark == "robotwin" and clean["num_runs"] != ROBOTWIN_MAX_NUM_RUNS:
            raise ConfigError(
                f"RoboTwin gateway 的 num_runs 上限为 {ROBOTWIN_MAX_NUM_RUNS}，收到 {clean['num_runs']}"
            )
    if "max_steps" in clean:
        _require_int(clean["max_steps"], f"{benchmark}.defaults.max_steps", minimum=1)
        if benchmark == "robodojo" and clean["max_steps"] > ROBODOJO_MAX_STEPS:
            raise ConfigError(f"RoboDojo max_steps 上限 {ROBODOJO_MAX_STEPS}，收到 {clean['max_steps']}")
        if benchmark == "robotwin" and clean["max_steps"] > ROBOTWIN_MAX_STEPS:
            raise ConfigError(f"RoboTwin max_steps 上限 {ROBOTWIN_MAX_STEPS}，收到 {clean['max_steps']}")
    if "seed" in clean:
        _require_int(clean["seed"], f"{benchmark}.defaults.seed", minimum=0)
    return clean


def validate_binding_static(benchmark: str, binding: Mapping[str, Any]) -> dict[str, Any]:
    """按 benchmark 硬编码条件做不依赖节点能力的静态校验，返回归一化副本。"""
    if benchmark not in BENCHMARKS:
        raise ConfigError(f"未知 benchmark: {benchmark!r}")
    if not isinstance(binding, Mapping):
        raise ConfigError(f"case.{benchmark} 必须是 mapping")
    unknown = sorted(set(binding) - RUN_ARGUMENT_KEYS)
    if unknown:
        raise ConfigError(
            f"case.{benchmark} 含不支持的键 {unknown}；gateway run schema 只接受 "
            f"{sorted(RUN_ARGUMENT_KEYS)}"
        )
    if "task_ids" not in binding:
        raise ConfigError(f"case.{benchmark} 缺少必填 task_ids")
    if "init_state_ids" not in binding:
        raise ConfigError(f"case.{benchmark} 缺少必填 init_state_ids")

    out: dict[str, Any] = {
        "task_ids": normalize_id_list(binding["task_ids"], field="task_ids", benchmark=benchmark),
        "init_state_ids": normalize_id_list(
            binding["init_state_ids"], field="init_state_ids", benchmark=benchmark
        ),
    }
    for key in ("num_runs", "max_steps", "seed"):
        if key in binding and binding[key] is not None:
            minimum = 0 if key == "seed" else 1
            out[key] = _require_int(binding[key], f"{benchmark}.{key}", minimum=minimum)

    suite = binding.get("suite")
    if suite is not None:
        if not isinstance(suite, str) or not suite.strip():
            raise ConfigError(f"case.{benchmark}.suite 必须是非空字符串")
        suite = suite.strip()
    # ---- 硬编码 suite 条件 ----
    if benchmark == "robodojo":
        # RoboDojo 的 run 没有 suite 参数；写 suite 只用于和节点当前 suite 做一致性校验
        if suite is not None:
            out["suite"] = suite
    elif benchmark == "robotwin":
        # RoboTwin gateway run schema: suite 必填，枚举只有 robotwin
        if suite is None:
            raise ConfigError("case.robotwin 必须显式给出 suite（RoboTwin gateway 必填，取值为 'robotwin'）")
        if suite not in ROBOTWIN_SUITES:
            raise ConfigError(f"case.robotwin.suite={suite!r} 非法；只允许 {list(ROBOTWIN_SUITES)}")
        out["suite"] = suite
        num_runs = out.get("num_runs")
        if num_runs is not None and num_runs != ROBOTWIN_MAX_NUM_RUNS:
            raise ConfigError(
                f"RoboTwin gateway 的 num_runs 上限为 {ROBOTWIN_MAX_NUM_RUNS}，收到 {num_runs}"
            )
        max_steps = out.get("max_steps")
        if max_steps is not None and max_steps > ROBOTWIN_MAX_STEPS:
            raise ConfigError(f"RoboTwin max_steps 上限 {ROBOTWIN_MAX_STEPS}，收到 {max_steps}")
    elif benchmark == "libero":
        # LIBERO 的 suite 可选；白名单以 describe.suites 为准（离线先用静态白名单）
        if suite is not None:
            if suite not in LIBERO_SUITES:
                raise ConfigError(f"case.libero.suite={suite!r} 非法；可选 {list(LIBERO_SUITES)}")
            out["suite"] = suite
    return out


def build_describe_arguments(benchmark: str, binding: Mapping[str, Any]) -> dict[str, Any]:
    """describe Query 的参数：只有 LIBERO 接受可选 suite，其余节点 describe 无参数。"""
    static = validate_binding_static(benchmark, binding)
    if benchmark == "libero":
        suite = static.get("suite")
        return {"suite": suite} if suite else {}
    if benchmark in ("robodojo", "robotwin"):
        return {}
    raise ConfigError(f"未知 benchmark: {benchmark!r}")


def _pick(
    key: str,
    binding: Mapping[str, Any],
    defaults: Mapping[str, Any],
    caps: Mapping[str, Any],
    fallback: int,
) -> int:
    if key in binding and binding[key] is not None:
        return binding[key]
    if key in defaults and defaults[key] is not None:
        return defaults[key]
    caps_defaults = caps.get("defaults")
    if isinstance(caps_defaults, Mapping) and caps_defaults.get(key) is not None:
        return caps_defaults[key]
    return fallback


def _validate_against_capabilities(
    benchmark: str, args: Mapping[str, Any], caps: Mapping[str, Any]
) -> None:
    tasks = caps.get("tasks")
    if isinstance(tasks, list) and tasks:
        counts: dict[int, int | None] = {}
        for entry in tasks:
            if not isinstance(entry, Mapping):
                continue
            task_id = entry.get("task_id")
            if not _is_int(task_id):
                continue
            num_init = entry.get("num_init_states")
            counts[task_id] = num_init if _is_int(num_init) else None
        if counts:
            task_ids = list(args["task_ids"])
            bad = [t for t in task_ids if t not in counts]
            if bad:
                raise ConfigError(
                    f"{benchmark} describe 的可用 task_id 为 {sorted(counts)}，越界: {bad}"
                )
            bad_pairs: list[str] = []
            for task_id in task_ids:
                n = counts[task_id]
                if n is None:
                    continue
                bad_init = [i for i in args["init_state_ids"] if not (0 <= i < n)]
                if bad_init:
                    bad_pairs.append(f"task {task_id} 只有 {n} 个 init state，越界: {bad_init}")
            if bad_pairs:
                raise ConfigError(f"{benchmark} " + "；".join(bad_pairs))

    limits = caps.get("limits")
    if isinstance(limits, Mapping):
        max_total = limits.get("max_total_episodes")
        if _is_int(max_total) and max_total > 0:
            total = len(args["task_ids"]) * len(args["init_state_ids"]) * int(args["num_runs"])
            if total > max_total:
                raise ConfigError(
                    f"{benchmark} 本次将跑 {total} episode，超过节点上限 max_total_episodes={max_total}"
                )
        max_max_steps = limits.get("max_max_steps")
        if _is_int(max_max_steps) and max_max_steps > 0 and int(args["max_steps"]) > max_max_steps:
            raise ConfigError(
                f"{benchmark} max_steps={args['max_steps']} 超过节点上限 max_max_steps={max_max_steps}"
            )


def build_run_arguments(
    benchmark: str,
    binding: Mapping[str, Any],
    *,
    caps: Mapping[str, Any] | None = None,
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """把 case 绑定翻译成该 benchmark 节点 run 工具接受的参数并校验。

    `caps` 为 describe 返回的能力快照（可为 None 用于离线 plan 预览）。
    不同节点的差异全部写死在本函数的 benchmark 分支里。
    """
    caps_map: Mapping[str, Any] = caps or {}
    static = validate_binding_static(benchmark, binding)
    defaults_map = validate_defaults(benchmark, defaults)
    fallback = FALLBACK_DEFAULTS[benchmark]

    task_ids: list[int] = static["task_ids"]
    init_state_ids: list[int] = static["init_state_ids"]
    num_runs = _require_int(
        _pick("num_runs", static, defaults_map, caps_map, fallback["num_runs"]),
        f"{benchmark}.num_runs",
        minimum=1,
    )
    max_steps = _require_int(
        _pick("max_steps", static, defaults_map, caps_map, fallback["max_steps"]),
        f"{benchmark}.max_steps",
        minimum=1,
    )
    seed = _require_int(
        _pick("seed", static, defaults_map, caps_map, fallback["seed"]),
        f"{benchmark}.seed",
        minimum=0,
    )

    node_suite = caps_map.get("suite")
    node_suite_s = str(node_suite) if node_suite is not None else None

    if benchmark == "robodojo":
        # ---- RoboDojo：无 suite 入参；run 时不能切 suite ----
        requested_suite = static.get("suite")
        if requested_suite is not None and node_suite_s is not None and requested_suite != node_suite_s:
            raise ConfigError(
                f"RoboDojo 不能在 run 时切换 suite：节点当前 suite={node_suite_s!r}，"
                f"case 请求 {requested_suite!r}。请改 profiles/<profile>/benchmark.yaml 后重启 Skill。"
            )
        if max_steps > ROBODOJO_MAX_STEPS:
            raise ConfigError(
                f"RoboDojo gateway 的 max_steps 上限为 {ROBODOJO_MAX_STEPS}，收到 {max_steps}"
            )
        args: dict[str, Any] = {
            "task_ids": task_ids,
            "init_state_ids": init_state_ids,
            "num_runs": num_runs,
            "max_steps": max_steps,
            "seed": seed,
        }
    elif benchmark == "robotwin":
        # ---- RoboTwin：suite 必填且只能 robotwin；num_runs ≤ 1；max_steps ≤ 1800 ----
        suite = str(static["suite"])
        if node_suite_s is not None and node_suite_s != suite:
            raise ConfigError(
                f"RoboTwin 节点当前 suite={node_suite_s!r}，与 case 请求 suite={suite!r} 不一致"
            )
        if num_runs != ROBOTWIN_MAX_NUM_RUNS:
            raise ConfigError(
                f"RoboTwin gateway 的 num_runs 上限为 {ROBOTWIN_MAX_NUM_RUNS}，收到 {num_runs}"
            )
        if max_steps > ROBOTWIN_MAX_STEPS:
            raise ConfigError(
                f"RoboTwin gateway 的 max_steps 上限为 {ROBOTWIN_MAX_STEPS}，收到 {max_steps}"
            )
        args = {
            "suite": suite,
            "task_ids": task_ids,
            "init_state_ids": init_state_ids,
            "num_runs": num_runs,
            "max_steps": max_steps,
            "seed": seed,
        }
    elif benchmark == "libero":
        # ---- LIBERO：suite 可选，白名单以 describe.suites 为准 ----
        raw_suites = caps_map.get("suites")
        if isinstance(raw_suites, list) and raw_suites:
            allowed_suites = tuple(str(s) for s in raw_suites)
        else:
            allowed_suites = LIBERO_SUITES
        suite = static.get("suite") or node_suite_s
        if suite is not None:
            if suite not in allowed_suites:
                raise ConfigError(
                    f"LIBERO suite={suite!r} 不在允许列表 {list(allowed_suites)}"
                    + ("（来自 describe.suites）" if caps_map.get("suites") else "")
                )
        args = {}
        if suite is not None:
            args["suite"] = suite
        args.update(
            {
                "task_ids": task_ids,
                "init_state_ids": init_state_ids,
                "num_runs": num_runs,
                "max_steps": max_steps,
                "seed": seed,
            }
        )
    else:
        raise ConfigError(f"未知 benchmark: {benchmark!r}")

    _validate_against_capabilities(benchmark, args, caps_map)
    return args


__all__ = [
    "BENCHMARKS",
    "DEFAULT_KEYS",
    "FALLBACK_DEFAULTS",
    "LIBERO_SUITES",
    "ROBOTWIN_SUITES",
    "RUN_ARGUMENT_KEYS",
    "build_describe_arguments",
    "build_run_arguments",
    "normalize_id_list",
    "validate_binding_static",
    "validate_defaults",
]
