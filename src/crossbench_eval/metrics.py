"""自进化经验跨任务泛化评估：结果处理指标。

依据《具身智能体自进化经验的跨任务泛化评估》：

- 目标任务 B 上的三条学习曲线（横轴为目标预算 t ∈ [0, T]）：
  P_0(t) 冷启动、P_A(t) 逻辑匹配源 A、P_C(t) 逻辑错配源 C，主性能量为成功率 SR ∈ [0, 1]。
- D(t) = P_A(t) - P_0(t)
- ZTG  = D(0)
- ΔAUC = (1/T) ∫_0^T D(t) dt                    （在检查点上按预算间距作梯形积分）
- FPG  = D(T)
- FT   = ΔAUC / (1 - P̄_0), P̄_0 = (1/T) ∫_0^T P_0(t) dt；P̄_0 = 1 时记为缺失
- T_τ(P) = inf { t ∈ [0, T] | P(t) ≥ τ }        （离散检查点上取首次达标的检查点预算）
- EEG_τ = 1 - T_τ(P_A) / T_τ(P_0)               （两组都达标且冷启动达标耗时 > 0 时）
- L_{l,h}(P) = T_h(P) - T_l(P)
  Acceleration_{l,h} = 1 - L_{l,h}(P_A) / L_{l,h}(P_0)
- LTG = ΔAUC_{A→B} - ΔAUC_{C→B} = (1/T) ∫_0^T [P_A(t) - P_C(t)] dt
- LTG_matrix = (1/K) Σ_i M_ii - (1/(K(K-1))) Σ_{i≠j} M_ij，M_ij = ΔAUC_{A_i→B_j}
- S_logic(A, B) = 2 m(A, B) / (|C_A| + |C_B|)，
  m(A, B) = max_π |π(C_A) ∩ C_B|，π 为保持功能角色（角色类型）的一致映射。

评估的输入是带分支标注的观测（observations），每条观测对应一个
(target, benchmark, role, source, t) 上的 success_rate。本模块只做结果处理，
不调用任何评测节点。
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Iterable, Sequence

from .errors import EvaluationError

SCHEMA_VERSION = "0.1"
METRIC_SYSTEM = "experience-transfer-generalization-v1"
DEFAULT_THRESHOLDS = (0.5,)
DEFAULT_DIAGNOSTIC_EPSILON = 0.01
_EPS = 1e-9

ROLES = ("cold", "matched", "mismatch", "source")
OBSERVATION_KEYS = frozenset(
    (
        "target",
        "benchmark",
        "role",
        "source",
        "t",
        "source_budget",
        "success_rate",
        "subgoal_completion",
        "mismatch_source",
        "run_id",
        "invocation_id",
        "raw_file",
        "point_id",
        "recorded_at",
        "completed_episodes",
        "total_episodes",
        "batch_run_id",
    )
)
DESIGN_KEYS = frozenset(
    ("T", "thresholds", "speed_interval", "diagnostic_epsilon", "matrix", "logic")
)
_LOGIC_SPEC_KEYS = frozenset(("roles", "constraints"))


# --------------------------------------------------------------------------- numbers


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _number(value: Any, what: str) -> float:
    if not _is_number(value):
        raise EvaluationError(f"{what} 必须是有限数值，收到 {value!r}")
    return float(value)


def _clean(value: float) -> float:
    return 0.0 if value == 0 else float(value)


def _sign(value: float | None, epsilon: float) -> str | None:
    if value is None:
        return None
    if value > epsilon:
        return "positive"
    if value < -epsilon:
        return "negative"
    return "near_zero"


def _threshold_key(threshold: float) -> str:
    return f"{threshold:g}"


# --------------------------------------------------------------------------- design


def _normalize_matrix_spec(raw: Any) -> dict[str, list[str]]:
    if isinstance(raw, dict):
        unknown = sorted(set(raw) - {"sources", "targets", "pairs"})
        if unknown:
            raise EvaluationError(
                f"design.matrix 含不支持的键 {unknown}；只允许 ['pairs', 'sources', 'targets']"
            )
        if "sources" in raw or "targets" in raw:
            sources = raw.get("sources")
            targets = raw.get("targets")
            if "pairs" in raw:
                raise EvaluationError("design.matrix 不能同时提供 sources/targets 与 pairs")
            if not isinstance(sources, list) or not isinstance(targets, list):
                raise EvaluationError("design.matrix.sources 与 targets 必须是字符串列表")
            if not sources or len(sources) != len(targets):
                raise EvaluationError(
                    "design.matrix.sources 与 targets 必须非空且等长（按位置一一配对）"
                )
            if not all(isinstance(s, str) and s.strip() for s in sources):
                raise EvaluationError("design.matrix.sources 元素必须是非空字符串")
            if not all(isinstance(t, str) and t.strip() for t in targets):
                raise EvaluationError("design.matrix.targets 元素必须是非空字符串")
            return {"sources": list(sources), "targets": list(targets)}
        raw_pairs = raw.get("pairs")
    else:
        raw_pairs = raw
    if not isinstance(raw_pairs, list) or not raw_pairs:
        raise EvaluationError(
            "design.matrix 必须是 {sources, targets} 或非空的 [{source, target}] 配对列表"
        )
    sources: list[str] = []
    targets: list[str] = []
    for index, pair in enumerate(raw_pairs):
        if not isinstance(pair, dict) or set(pair) != {"source", "target"}:
            raise EvaluationError(
                f"design.matrix[{index}] 必须是只含 source/target 的 object"
            )
        source, target = pair["source"], pair["target"]
        if not isinstance(source, str) or not source.strip():
            raise EvaluationError(f"design.matrix[{index}].source 必须是非空字符串")
        if not isinstance(target, str) or not target.strip():
            raise EvaluationError(f"design.matrix[{index}].target 必须是非空字符串")
        sources.append(source)
        targets.append(target)
    return {"sources": sources, "targets": targets}


def _normalize_logic_spec(spec: Any, case_id: str) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise EvaluationError(f"design.logic.{case_id} 必须是 object")
    unknown = sorted(set(spec) - _LOGIC_SPEC_KEYS)
    if unknown:
        raise EvaluationError(
            f"design.logic.{case_id} 含不支持的键 {unknown}；只允许 ['constraints', 'roles']"
        )
    roles = spec.get("roles")
    if not isinstance(roles, dict) or not roles:
        raise EvaluationError(f"design.logic.{case_id}.roles 必须是非空映射（角色→功能类型）")
    normalized_roles: dict[str, str] = {}
    for role, role_type in roles.items():
        if not isinstance(role, str) or not role.strip():
            raise EvaluationError(f"design.logic.{case_id}.roles 的角色名必须是非空字符串")
        if not isinstance(role_type, str) or not role_type.strip():
            raise EvaluationError(
                f"design.logic.{case_id}.roles.{role} 的功能类型必须是非空字符串"
            )
        normalized_roles[role] = role_type
    constraints = spec.get("constraints")
    if not isinstance(constraints, list) or not constraints:
        raise EvaluationError(f"design.logic.{case_id}.constraints 必须是非空列表")
    normalized_constraints: list[dict[str, Any]] = []
    for index, item in enumerate(constraints):
        where = f"design.logic.{case_id}.constraints[{index}]"
        if not isinstance(item, dict) or set(item) != {"relation", "args"}:
            raise EvaluationError(f"{where} 必须是只含 relation/args 的 object")
        relation = item["relation"]
        args = item["args"]
        if not isinstance(relation, str) or not relation.strip():
            raise EvaluationError(f"{where}.relation 必须是非空字符串")
        if not isinstance(args, list) or not args:
            raise EvaluationError(f"{where}.args 必须是非空角色名列表")
        for arg in args:
            if not isinstance(arg, str) or arg not in normalized_roles:
                raise EvaluationError(f"{where}.args 引用了未在 roles 中声明的角色 {arg!r}")
        normalized_constraints.append({"relation": relation, "args": list(args)})
    return {"roles": normalized_roles, "constraints": normalized_constraints}


def normalize_design(design: Any = None) -> dict[str, Any]:
    """校验并规范化评估设计参数。"""
    if design is None:
        design = {}
    if not isinstance(design, dict):
        raise EvaluationError("design 必须是 object")
    unknown = sorted(set(design) - DESIGN_KEYS)
    if unknown:
        raise EvaluationError(f"design 含不支持的键 {unknown}；只允许 {sorted(DESIGN_KEYS)}")
    normalized: dict[str, Any] = {}

    total_budget = design.get("T")
    if total_budget is not None:
        total_budget = _number(total_budget, "design.T")
        if total_budget <= 0:
            raise EvaluationError(f"design.T 必须大于 0，收到 {total_budget!r}")
        normalized["T"] = total_budget

    raw_thresholds = design.get("thresholds")
    if raw_thresholds is None:
        thresholds = list(DEFAULT_THRESHOLDS)
        thresholds_defaulted = True
    else:
        if not isinstance(raw_thresholds, list) or not raw_thresholds:
            raise EvaluationError("design.thresholds 必须是非空数值列表（每个阈值在 (0, 1]）")
        thresholds = []
        for value in raw_thresholds:
            threshold = _number(value, "design.thresholds 元素")
            if not 0 < threshold <= 1:
                raise EvaluationError(f"design.thresholds 元素必须在 (0, 1]，收到 {threshold!r}")
            if threshold not in thresholds:
                thresholds.append(threshold)
        thresholds.sort()
        thresholds_defaulted = False
    normalized["thresholds"] = thresholds
    normalized["thresholds_defaulted"] = thresholds_defaulted

    raw_interval = design.get("speed_interval")
    if raw_interval is not None:
        if not isinstance(raw_interval, list) or len(raw_interval) != 2:
            raise EvaluationError("design.speed_interval 必须是 [l, h] 两个数值")
        lower = _number(raw_interval[0], "design.speed_interval[0]")
        upper = _number(raw_interval[1], "design.speed_interval[1]")
        if not 0 <= lower < upper <= 1:
            raise EvaluationError(
                f"design.speed_interval 必须满足 0 ≤ l < h ≤ 1，收到 [{lower}, {upper}]"
            )
        normalized["speed_interval"] = [lower, upper]

    epsilon = design.get("diagnostic_epsilon")
    if epsilon is None:
        epsilon = DEFAULT_DIAGNOSTIC_EPSILON
    else:
        epsilon = _number(epsilon, "design.diagnostic_epsilon")
        if epsilon < 0:
            raise EvaluationError("design.diagnostic_epsilon 必须 ≥ 0")
    normalized["diagnostic_epsilon"] = epsilon

    if design.get("matrix") is not None:
        normalized["matrix"] = _normalize_matrix_spec(design["matrix"])

    raw_logic = design.get("logic")
    if raw_logic is not None:
        if not isinstance(raw_logic, dict) or not raw_logic:
            raise EvaluationError("design.logic 必须是非空映射 {case_id: {roles, constraints}}")
        normalized["logic"] = {
            case_id: _normalize_logic_spec(spec, case_id)
            for case_id, spec in raw_logic.items()
            if isinstance(case_id, str) and case_id.strip()
        }
        if len(normalized["logic"]) != len(raw_logic):
            raise EvaluationError("design.logic 的 case_id 必须是非空字符串")
    return normalized


# --------------------------------------------------------------------------- logic similarity


def _logic_set(spec: Any, what: str) -> tuple[dict[str, str], frozenset[tuple[str, tuple[str, ...]]]]:
    normalized = _normalize_logic_spec(spec, what)
    constraints = frozenset(
        (item["relation"], tuple(item["args"])) for item in normalized["constraints"]
    )
    return normalized["roles"], constraints


def _partial_injections(
    left: Sequence[str], right: Sequence[str]
) -> Iterable[dict[str, str]]:
    """枚举 left 中部分角色到 right 的单射（同功能类型内的部分一致映射）。"""

    def recurse(index: int, used: set[str], mapping: dict[str, str]):
        if index == len(left):
            yield dict(mapping)
            return
        role = left[index]
        yield from recurse(index + 1, used, mapping)
        for candidate in right:
            if candidate in used:
                continue
            used.add(candidate)
            mapping[role] = candidate
            yield from recurse(index + 1, used, mapping)
            del mapping[role]
            used.remove(candidate)

    yield from recurse(0, set(), {})


def symmetric_similarity(source_logic: dict[str, Any], target_logic: dict[str, Any]) -> dict[str, Any]:
    """按操作逻辑形式化计算对称相似度 S_logic 与两个方向的有向覆盖率。

    roles：角色名 → 功能类型；只有功能类型相同的角色可以相互映射。
    constraints：[{relation, args:[角色名...]}, ...]。
    """
    roles_a, constraints_a = _logic_set(source_logic, "source")
    roles_b, constraints_b = _logic_set(target_logic, "target")

    types_a: dict[str, list[str]] = {}
    for role in sorted(roles_a):
        types_a.setdefault(roles_a[role], []).append(role)
    types_b: dict[str, list[str]] = {}
    for role in sorted(roles_b):
        types_b.setdefault(roles_b[role], []).append(role)

    type_order = sorted(set(types_a) & set(types_b))
    partials_by_type = {
        role_type: list(_partial_injections(types_a[role_type], types_b[role_type]))
        for role_type in type_order
    }

    def combine(position: int, mapping: dict[str, str]):
        if position == len(type_order):
            yield mapping
            return
        role_type = type_order[position]
        for partial in partials_by_type[role_type]:
            merged = dict(mapping)
            merged.update(partial)
            yield from combine(position + 1, merged)

    best_shared = -1
    best_mapping: dict[str, str] = {}
    for mapping in combine(0, {}):
        translated: set[tuple[str, tuple[str, ...]]] = set()
        for relation, args in constraints_a:
            if all(arg in mapping for arg in args):
                translated.add((relation, tuple(mapping[arg] for arg in args)))
        shared = len(translated & constraints_b)
        if shared > best_shared:
            best_shared = shared
            best_mapping = mapping

    count_a = len(constraints_a)
    count_b = len(constraints_b)
    shared = max(best_shared, 0)
    return {
        "symmetric_similarity": _clean(2.0 * shared / (count_a + count_b)),
        "shared_constraints": shared,
        "source_constraint_count": count_a,
        "target_constraint_count": count_b,
        "source_covers_target": _clean(shared / count_b),
        "target_covers_source": _clean(shared / count_a),
        "role_mapping": dict(sorted(best_mapping.items())),
    }


# --------------------------------------------------------------------------- curve math


def _coerce_curve(points: Any, what: str) -> list[tuple[float, float]]:
    if not isinstance(points, (list, tuple)):
        raise EvaluationError(f"{what} 必须是检查点列表")
    curve: list[tuple[float, float]] = []
    for index, point in enumerate(points):
        if isinstance(point, dict):
            if "t" not in point or "success_rate" not in point:
                raise EvaluationError(f"{what}[{index}] 缺少 t 或 success_rate")
            t_value, rate_value = point["t"], point["success_rate"]
        elif isinstance(point, (list, tuple)) and len(point) == 2:
            t_value, rate_value = point
        else:
            raise EvaluationError(f"{what}[{index}] 必须是 {{t, success_rate}} 或 (t, success_rate)")
        t = _number(t_value, f"{what}[{index}].t")
        rate = _number(rate_value, f"{what}[{index}].success_rate")
        if t < 0:
            raise EvaluationError(f"{what}[{index}].t 不能为负数，收到 {t!r}")
        if not 0 <= rate <= 1:
            raise EvaluationError(f"{what}[{index}].success_rate 必须在 [0, 1]，收到 {rate!r}")
        curve.append((t, rate))
    curve.sort(key=lambda item: item[0])
    for index in range(1, len(curve)):
        if abs(curve[index][0] - curve[index - 1][0]) <= _EPS:
            raise EvaluationError(f"{what} 在 t={curve[index][0]} 存在重复检查点")
    return curve


def _check_grid(curve: list[tuple[float, float]], what: str) -> list[float]:
    if len(curve) < 2:
        raise EvaluationError(f"{what} 至少需要 2 个检查点（t=0 与 T>0）")
    if abs(curve[0][0]) > _EPS:
        raise EvaluationError(f"{what} 的首个检查点必须为 t=0，收到 t={curve[0][0]}")
    if curve[-1][0] <= _EPS:
        raise EvaluationError(f"{what} 的末端检查点 T 必须大于 0")
    return [t for t, _ in curve]


def _same_grid(left: Sequence[float], right: Sequence[float]) -> bool:
    return len(left) == len(right) and all(
        abs(a - b) <= _EPS for a, b in zip(left, right)
    )


def _trapezoid(times: Sequence[float], values: Sequence[float]) -> float:
    total = 0.0
    for index in range(len(times) - 1):
        total += (values[index] + values[index + 1]) / 2.0 * (times[index + 1] - times[index])
    return total


def _first_reach(curve: Sequence[tuple[float, float]], level: float) -> float | None:
    for t, rate in curve:
        if rate >= level - 1e-12:
            return float(t)
    return None


def _speed_metrics(
    cold: list[tuple[float, float]],
    matched: list[tuple[float, float]],
    *,
    interval: Sequence[float] | None,
) -> dict[str, Any]:
    if interval is not None:
        lower, upper = float(interval[0]), float(interval[1])
        source = "design"
    else:
        lower = max(cold[0][1], matched[0][1])
        upper = min(max(rate for _, rate in cold), max(rate for _, rate in matched))
        source = "default"
    result: dict[str, Any] = {
        "interval": [_clean(lower), _clean(upper)],
        "interval_source": source,
        "cold_budget": None,
        "matched_budget": None,
        "acceleration": None,
        "reason": None,
    }
    if upper <= lower + _EPS:
        result["reason"] = "两条曲线在 [0, T] 内没有共同可观测的提升区间 [l, h]（h ≤ l）"
        return result
    lower_cold = _first_reach(cold, lower)
    upper_cold = _first_reach(cold, upper)
    lower_matched = _first_reach(matched, lower)
    upper_matched = _first_reach(matched, upper)
    if lower_cold is None or upper_cold is None:
        result["reason"] = f"冷启动曲线未覆盖共同区间 [{lower:g}, {upper:g}]"
        return result
    if lower_matched is None or upper_matched is None:
        result["reason"] = f"逻辑匹配曲线未覆盖共同区间 [{lower:g}, {upper:g}]"
        return result
    cold_budget = upper_cold - lower_cold
    matched_budget = upper_matched - lower_matched
    result["cold_budget"] = _clean(cold_budget)
    result["matched_budget"] = _clean(matched_budget)
    if cold_budget <= _EPS:
        result["reason"] = "冷启动基线在共同区间内耗时为 0，无法计算加速比"
        return result
    result["acceleration"] = _clean(1.0 - matched_budget / cold_budget)
    return result


def _diagnostic(matched_gain: float, ltg: float | None, epsilon: float) -> dict[str, Any]:
    matched_sign = _sign(matched_gain, epsilon)
    ltg_sign = _sign(ltg, epsilon) if ltg is not None else None
    basis = f"按符号划分（diagnostic_epsilon={epsilon:g}），未做显著性检验"
    if ltg_sign is None:
        return {
            "code": "ltg_unavailable",
            "label": "缺少错配对照，无法判断共享逻辑的额外收益",
            "matched_gain_sign": matched_sign,
            "ltg_sign": None,
            "basis": basis,
        }
    table = {
        ("positive", "positive"): ("real_gain_with_logic_attribution", "有实际收益，逻辑匹配进一步提高收益"),
        ("positive", "near_zero"): ("generic_gain", "不同来源的通用经验都能发挥作用"),
        ("near_zero", "positive"): ("mismatch_interference", "主要差异可能来自错配经验的干扰"),
        ("negative", "negative"): ("negative_transfer", "匹配组低于冷启动，也低于错配组"),
    }
    code, label = table.get(
        (matched_sign, ltg_sign),
        ("other", "其他情形（匹配组与错配对照的收益方向组合不在既定四类中）"),
    )
    return {
        "code": code,
        "label": label,
        "matched_gain_sign": matched_sign,
        "ltg_sign": ltg_sign,
        "basis": basis,
    }


def evaluate_pair(
    cold_points: Any,
    matched_points: Any,
    *,
    mismatch_points: Any = None,
    T: float | None = None,
    thresholds: Sequence[float] = DEFAULT_THRESHOLDS,
    speed_interval: Sequence[float] | None = None,
    diagnostic_epsilon: float = DEFAULT_DIAGNOSTIC_EPSILON,
    ltg_unavailable_reason: str | None = None,
) -> dict[str, Any]:
    """对一个任务对（匹配源 A → 目标 B）计算学习曲线指标。

    cold_points / matched_points / mismatch_points 为 [{t, success_rate}, ...]
    或 [(t, success_rate), ...]；三条曲线必须共享同一组检查点网格
    0 = t_0 < ... < t_K = T。
    """
    cold = _coerce_curve(cold_points, "cold_points")
    matched = _coerce_curve(matched_points, "matched_points")
    cold_grid = _check_grid(cold, "冷启动曲线")
    matched_grid = _check_grid(matched, "逻辑匹配曲线")
    if not _same_grid(cold_grid, matched_grid):
        raise EvaluationError(
            f"逻辑匹配曲线检查点 {matched_grid} 与冷启动曲线检查点 {cold_grid} 不一致"
        )
    grid = cold_grid
    grid_T = grid[-1]
    if T is not None:
        T_value = _number(T, "T")
        if abs(grid_T - T_value) > _EPS:
            raise EvaluationError(
                f"曲线末端检查点 T={grid_T:g} 与设计 T={T_value:g} 不一致"
            )
    else:
        T_value = grid_T

    p0 = [rate for _, rate in cold]
    pa = [rate for _, rate in matched]
    deviation = [a - b for a, b in zip(pa, p0)]

    ztg = deviation[0]
    delta_auc = _trapezoid(grid, deviation) / T_value
    fpg = deviation[-1]
    cold_mean = _trapezoid(grid, p0) / T_value
    if 1.0 - cold_mean <= _EPS:
        ft = None
        ft_reason = "冷启动基线的平均成功率等于 1，FT 记为缺失"
    else:
        ft = delta_auc / (1.0 - cold_mean)
        ft_reason = None

    eeg: dict[str, dict[str, Any]] = {}
    for threshold in thresholds:
        t_cold = _first_reach(cold, float(threshold))
        t_matched = _first_reach(matched, float(threshold))
        entry: dict[str, Any] = {
            "threshold": float(threshold),
            "cold_budget": t_cold,
            "matched_budget": t_matched,
            "cold_reached": t_cold is not None,
            "matched_reached": t_matched is not None,
            "eeg": None,
            "reason": None,
        }
        if t_cold is None and t_matched is None:
            entry["reason"] = "两组在预算 T 内都未达到该阈值"
        elif t_cold is None:
            entry["reason"] = "冷启动组在预算 T 内未达到该阈值"
        elif t_matched is None:
            entry["reason"] = "逻辑匹配组在预算 T 内未达到该阈值"
        elif t_cold <= _EPS:
            entry["reason"] = "冷启动组在 t=0 已达标，节省率分母为 0"
        else:
            entry["eeg"] = _clean(1.0 - t_matched / t_cold)
        eeg[_threshold_key(float(threshold))] = entry

    speed = _speed_metrics(cold, matched, interval=speed_interval)

    mismatch_metrics: dict[str, Any] | None = None
    ltg: float | None = None
    ltg_reason: str | None = ltg_unavailable_reason or "未提供逻辑错配分支（P_C）的曲线"
    if mismatch_points is not None:
        mismatch = _coerce_curve(mismatch_points, "mismatch_points")
        mismatch_grid = _check_grid(mismatch, "逻辑错配曲线")
        if not _same_grid(cold_grid, mismatch_grid):
            raise EvaluationError(
                f"逻辑错配曲线检查点 {mismatch_grid} 与冷启动曲线检查点 {cold_grid} 不一致"
            )
        pc = [rate for _, rate in mismatch]
        mismatch_deviation = [c - b for c, b in zip(pc, p0)]
        delta_c = _trapezoid(grid, mismatch_deviation) / T_value
        if 1.0 - cold_mean <= _EPS:
            ft_c = None
        else:
            ft_c = delta_c / (1.0 - cold_mean)
        mismatch_metrics = {
            "ztg": _clean(mismatch_deviation[0]),
            "delta_auc": _clean(delta_c),
            "fpg": _clean(mismatch_deviation[-1]),
            "ft": None if ft_c is None else _clean(ft_c),
        }
        ltg = _clean(delta_auc - delta_c)
        ltg_reason = None

    return {
        "T": T_value,
        "checkpoints": [_clean(t) for t in grid],
        "cold_mean_success_rate": _clean(cold_mean),
        "ztg": _clean(ztg),
        "delta_auc": _clean(delta_auc),
        "fpg": _clean(fpg),
        "ft": None if ft is None else _clean(ft),
        "ft_unavailable_reason": ft_reason,
        "eeg": eeg,
        "speed": speed,
        "mismatch": None if mismatch_metrics is None else mismatch_metrics,
        "ltg": ltg,
        "ltg_unavailable_reason": ltg_reason,
        "diagnostic": _diagnostic(delta_auc, ltg, diagnostic_epsilon),
    }


# --------------------------------------------------------------------------- observations


def _validate_observation(obs: Any, index: int) -> dict[str, Any]:
    where = f"observations[{index}]"
    if not isinstance(obs, dict):
        raise EvaluationError(f"{where} 必须是 object")
    unknown = sorted(set(obs) - OBSERVATION_KEYS)
    if unknown:
        raise EvaluationError(
            f"{where} 含不支持的键 {unknown}；只允许 {sorted(OBSERVATION_KEYS)}"
        )
    target = obs.get("target")
    if not isinstance(target, str) or not target.strip():
        raise EvaluationError(f"{where}.target 必须是非空字符串")
    role = obs.get("role")
    if role not in ROLES:
        raise EvaluationError(f"{where}.role 必须是 {list(ROLES)} 之一，收到 {role!r}")
    if "success_rate" not in obs:
        raise EvaluationError(f"{where} 缺少 success_rate")
    success_rate = _number(obs["success_rate"], f"{where}.success_rate")
    if not 0 <= success_rate <= 1:
        raise EvaluationError(f"{where}.success_rate 必须在 [0, 1]，收到 {success_rate!r}")

    benchmark = obs.get("benchmark")
    if benchmark is not None and (not isinstance(benchmark, str) or not benchmark.strip()):
        raise EvaluationError(f"{where}.benchmark 必须是非空字符串或 null")

    source = obs.get("source")
    if role in ("matched", "mismatch"):
        if not isinstance(source, str) or not source.strip():
            raise EvaluationError(f"{where}.source 在 role={role} 时必须是非空字符串")
    elif source is not None:
        raise EvaluationError(f"{where}.source 只对 role=matched/mismatch 有效")

    normalized: dict[str, Any] = {
        "target": target.strip(),
        "benchmark": benchmark.strip() if isinstance(benchmark, str) else None,
        "role": role,
        "source": source.strip() if isinstance(source, str) else None,
        "success_rate": success_rate,
    }

    if role == "source":
        if obs.get("t") is not None:
            raise EvaluationError(f"{where}.t 对 role=source 无意义，请不要填写")
    else:
        if "t" not in obs or obs.get("t") is None:
            raise EvaluationError(f"{where} 缺少 t（目标预算）")
        t_value = _number(obs["t"], f"{where}.t")
        if t_value < 0:
            raise EvaluationError(f"{where}.t 不能为负数，收到 {t_value!r}")
        normalized["t"] = t_value

    if obs.get("source_budget") is not None:
        source_budget = _number(obs["source_budget"], f"{where}.source_budget")
        if source_budget < 0:
            raise EvaluationError(f"{where}.source_budget 不能为负数，收到 {source_budget!r}")
        normalized["source_budget"] = source_budget

    mismatch_source = obs.get("mismatch_source")
    if mismatch_source is not None:
        if role != "matched":
            raise EvaluationError(f"{where}.mismatch_source 只在 role=matched 时有效")
        if not isinstance(mismatch_source, str) or not mismatch_source.strip():
            raise EvaluationError(f"{where}.mismatch_source 必须是非空字符串")
        normalized["mismatch_source"] = mismatch_source.strip()

    if obs.get("subgoal_completion") is not None:
        subgoal = _number(obs["subgoal_completion"], f"{where}.subgoal_completion")
        if not 0 <= subgoal <= 1:
            raise EvaluationError(f"{where}.subgoal_completion 必须在 [0, 1]")
        normalized["subgoal_completion"] = subgoal

    for key in (
        "run_id",
        "invocation_id",
        "raw_file",
        "point_id",
        "recorded_at",
        "batch_run_id",
    ):
        value = obs.get(key)
        if value is not None and not isinstance(value, str):
            raise EvaluationError(f"{where}.{key} 必须是字符串或 null")
        if value is not None:
            normalized[key] = value
    for key in ("completed_episodes", "total_episodes"):
        value = obs.get(key)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise EvaluationError(f"{where}.{key} 必须是非负整数或 null")
            normalized[key] = value
    return normalized


def _new_curve() -> dict[str, Any]:
    return {"points": [], "meta": {}, "error": None, "warnings": []}


def _append_point(curve: dict[str, Any], obs: dict[str, Any]) -> None:
    point = {"t": obs["t"], "success_rate": obs["success_rate"]}
    for key in ("subgoal_completion", "completed_episodes", "total_episodes"):
        if key in obs:
            point[key] = obs[key]
    for existing in curve["points"]:
        if abs(existing["t"] - point["t"]) <= _EPS:
            if curve["error"] is None:
                curve["error"] = f"在目标预算 t={point['t']:g} 存在重复观测"
            return
    curve["points"].append(point)
    if obs.get("source_budget") is not None:
        budget = obs["source_budget"]
        if "source_budget" in curve["meta"] and abs(curve["meta"]["source_budget"] - budget) > _EPS:
            curve["warnings"].append(
                f"同一曲线内 source_budget 不一致（{curve['meta']['source_budget']:g} 与 {budget:g}）"
            )
        else:
            curve["meta"]["source_budget"] = budget
    if obs.get("mismatch_source") is not None:
        current = curve["meta"].get("mismatch_source")
        if current is not None and current != obs["mismatch_source"]:
            curve["warnings"].append(
                f"同一曲线内 mismatch_source 不一致（{current!r} 与 {obs['mismatch_source']!r}）"
            )
        else:
            curve["meta"]["mismatch_source"] = obs["mismatch_source"]


def _prepare_curve(
    raw: dict[str, Any] | None,
    *,
    role: str,
    target_key: str,
    source: str | None,
    errors: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    def fail(message: str) -> None:
        errors.append(
            {
                "type": "curve_unavailable",
                "target": target_key,
                "benchmark": _benchmark_of(target_key),
                "role": role,
                "source": source,
                "error": message,
            }
        )

    if raw is None:
        fail(f"缺少 {role} 分支的曲线")
        return None
    if raw["error"]:
        fail(raw["error"])
        return None
    if not raw["points"]:
        fail("曲线没有任何观测点")
        return None
    points = sorted(raw["points"], key=lambda item: item["t"])
    if len(points) < 2:
        fail("曲线至少需要 2 个检查点（t=0 与 T>0）")
        return None
    if abs(points[0]["t"]) > _EPS:
        fail(f"首个检查点必须为 t=0，收到 t={points[0]['t']:g}")
        return None
    if points[-1]["t"] <= _EPS:
        fail("末端检查点 T 必须大于 0")
        return None
    for index in range(1, len(points)):
        if abs(points[index]["t"] - points[index - 1]["t"]) <= _EPS:
            fail(f"在 t={points[index]['t']:g} 存在重复检查点")
            return None
    return points


def _benchmark_of(target_key: str) -> str | None:
    if "@" in target_key:
        return target_key.split("@", 1)[1]
    return None


def _target_of(target_key: str) -> str:
    return target_key.split("@", 1)[0]


def _resolve_target_key(spec: str, target_keys: Sequence[str]) -> tuple[str | None, str | None]:
    if spec in target_keys:
        return spec, None
    candidates = [key for key in target_keys if _target_of(key) == spec]
    if len(candidates) == 1:
        return candidates[0], None
    if not candidates:
        return None, f"矩阵目标 {spec!r} 没有对应的观测曲线"
    return None, f"矩阵目标 {spec!r} 对应多个平台曲线 {sorted(candidates)}，请在矩阵中写成 case@benchmark"


def _aggregate(values: Sequence[float], epsilon: float) -> dict[str, Any] | None:
    if not values:
        return None
    positives = sum(1 for value in values if value > epsilon)
    negatives = sum(1 for value in values if value < -epsilon)
    zeros = len(values) - positives - negatives
    return {
        "n": len(values),
        "mean": _clean(statistics.fmean(values)),
        "median": _clean(statistics.median(values)),
        "min": _clean(min(values)),
        "max": _clean(max(values)),
        "positive_count": positives,
        "negative_count": negatives,
        "near_zero_count": zeros,
        "positive_rate": _clean(positives / len(values)),
        "negative_rate": _clean(negatives / len(values)),
        "near_zero_rate": _clean(zeros / len(values)),
    }


def _fmt_pp(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:+.2f} pp"


def _build_overall(
    pairs: list[dict[str, Any]],
    matrix: dict[str, Any] | None,
    epsilon: float,
    threshold_keys: Sequence[str],
) -> dict[str, Any]:
    def collect(subset: Sequence[dict[str, Any]]) -> dict[str, Any]:
        flat: dict[str, list[float]] = {
            "ztg": [],
            "delta_auc": [],
            "fpg": [],
            "ft": [],
            "ltg": [],
            "acceleration": [],
        }
        eeg: dict[str, list[float]] = {key: [] for key in threshold_keys}
        for pair in subset:
            flat["ztg"].append(pair["ztg"])
            flat["delta_auc"].append(pair["delta_auc"])
            flat["fpg"].append(pair["fpg"])
            if pair["ft"] is not None:
                flat["ft"].append(pair["ft"])
            if pair["ltg"] is not None:
                flat["ltg"].append(pair["ltg"])
            acceleration = pair["speed"]["acceleration"]
            if acceleration is not None:
                flat["acceleration"].append(acceleration)
            for key in threshold_keys:
                entry = pair["eeg"].get(key)
                if entry is not None and entry["eeg"] is not None:
                    eeg[key].append(entry["eeg"])
        metrics = {name: _aggregate(values, epsilon) for name, values in flat.items()}
        eeg_stats = {key: _aggregate(values, epsilon) for key, values in eeg.items()}
        return {"metrics": metrics, "eeg": eeg_stats}

    overall_pool = collect(pairs)
    by_benchmark: dict[str, Any] = {}
    for benchmark in sorted({pair["benchmark"] or "unspecified" for pair in pairs}):
        subset = [pair for pair in pairs if (pair["benchmark"] or "unspecified") == benchmark]
        by_benchmark[benchmark] = {"pair_count": len(subset), **collect(subset)}

    diagnostics: dict[str, int] = {}
    for pair in pairs:
        code = pair["diagnostic"]["code"]
        diagnostics[code] = diagnostics.get(code, 0) + 1

    metrics = overall_pool["metrics"]
    ltg_stats = metrics.get("ltg")
    delta_stats = metrics.get("delta_auc")
    matrix_ltg = matrix.get("ltg_matrix") if isinstance(matrix, dict) else None

    if not pairs:
        verdict_label = "数据不足：没有可评估完成的任务对"
        delta_direction = ltg_direction = "unavailable"
    else:
        delta_direction = _sign(delta_stats["mean"], epsilon) if delta_stats else "unavailable"
        ltg_direction = _sign(ltg_stats["mean"], epsilon) if ltg_stats else "unavailable"
        if delta_direction == "positive" and ltg_direction == "positive":
            verdict_label = "经验带来正向迁移，且逻辑匹配相对错配对照有额外收益"
        elif delta_direction == "positive":
            verdict_label = "经验带来正向迁移（逻辑匹配相对错配对照的额外收益不明确）"
        elif delta_direction == "negative":
            verdict_label = "经验带来负向迁移：匹配组低于冷启动基线"
        elif delta_direction == "near_zero" and ltg_direction == "positive":
            verdict_label = "匹配组相对冷启动的平均收益接近零，但优于错配对照"
        else:
            verdict_label = "经验迁移效果不明确（平均收益接近零）"

    findings = {
        "whether_experience_useful": {
            "question": "经验是否有用（冷启动对照）",
            "delta_auc": delta_stats,
            "ztg": metrics.get("ztg"),
            "fpg": metrics.get("fpg"),
        },
        "whether_shared_logic_brings_extra_gain": {
            "question": "共享操作逻辑是否带来额外收益（错配对照）",
            "ltg": ltg_stats,
            "ltg_matrix": matrix_ltg,
        },
        "whether_accelerates_evolution": {
            "question": "经验是否加速后续自进化（达标预算与共同成功率区间耗时）",
            "acceleration": metrics.get("acceleration"),
            "eeg": overall_pool["eeg"],
            "ft": metrics.get("ft"),
        },
    }

    parts: list[str] = [f"共 {len(pairs)} 个任务对完成评估"]
    if delta_stats:
        parts.append(
            f"ΔAUC 均值 {_fmt_pp(delta_stats['mean'])}"
            f"（{delta_stats['positive_count']}/{delta_stats['n']} 为正）"
        )
    if metrics.get("ztg"):
        parts.append(f"ZTG 均值 {_fmt_pp(metrics['ztg']['mean'])}")
    if metrics.get("fpg"):
        parts.append(f"FPG 均值 {_fmt_pp(metrics['fpg']['mean'])}")
    if ltg_stats:
        parts.append(
            f"LTG 均值 {_fmt_pp(ltg_stats['mean'])}"
            f"（{ltg_stats['positive_count']}/{ltg_stats['n']} 为正）"
        )
    if matrix_ltg is not None:
        parts.append(f"交叉矩阵 LTG_matrix = {_fmt_pp(matrix_ltg)}")
    if metrics.get("acceleration"):
        acc = metrics["acceleration"]
        parts.append(
            f"共同区间加速均值 {acc['mean'] * 100:+.2f}%"
            f"（{acc['n']} 对可计算）"
        )
    for key, stats in overall_pool["eeg"].items():
        if stats:
            parts.append(f"EEG_τ={key} 均值 {stats['mean'] * 100:+.2f}%")
    parts.append(f"判定：{verdict_label}")
    summary_zh = "；".join(parts) + "。"

    return {
        "pair_count": len(pairs),
        "sign_epsilon": epsilon,
        **overall_pool,
        "by_benchmark": by_benchmark,
        "diagnostics": diagnostics,
        "findings": findings,
        "verdict": {
            "label": verdict_label,
            "delta_auc_direction": delta_direction,
            "ltg_direction": ltg_direction,
            "basis": f"方向按均值与 diagnostic_epsilon={epsilon:g} 判定，未做显著性检验",
        },
        "summary_zh": summary_zh,
    }


# --------------------------------------------------------------------------- report


def evaluate_observations(
    observations: Any, design: Any = None
) -> dict[str, Any]:
    """按评估体系处理观测，返回逐任务对指标与总的效果评估结果。"""
    if not isinstance(observations, list):
        raise EvaluationError("observations 必须是观测对象列表")
    normalized_design = normalize_design(design)
    thresholds = list(normalized_design["thresholds"])
    threshold_keys = [_threshold_key(float(t)) for t in thresholds]
    epsilon = normalized_design["diagnostic_epsilon"]
    speed_interval = normalized_design.get("speed_interval")
    design_T = normalized_design.get("T")
    logic_specs: dict[str, Any] = normalized_design.get("logic", {})

    obs_list = [_validate_observation(obs, index) for index, obs in enumerate(observations)]

    curves: dict[str, dict[str, Any]] = {}
    source_evaluations: dict[str, list[dict[str, Any]]] = {}

    for obs in obs_list:
        role = obs["role"]
        if role == "source":
            source_evaluations.setdefault(obs["target"], []).append(
                {
                    "benchmark": obs["benchmark"],
                    "source_budget": obs.get("source_budget"),
                    "success_rate": obs["success_rate"],
                    "run_id": obs.get("run_id"),
                    "invocation_id": obs.get("invocation_id"),
                }
            )
            continue
        benchmark = obs["benchmark"]
        target_key = f"{obs['target']}@{benchmark}" if benchmark else obs["target"]
        entry = curves.setdefault(
            target_key,
            {
                "target": obs["target"],
                "benchmark": benchmark,
                "cold": None,
                "matched": {},
                "mismatch": {},
            },
        )
        if role == "cold":
            if entry["cold"] is None:
                entry["cold"] = _new_curve()
            curve = entry["cold"]
        elif role == "matched":
            curve = entry["matched"].setdefault(obs["source"], _new_curve())
        else:
            curve = entry["mismatch"].setdefault(obs["source"], _new_curve())
        _append_point(curve, obs)

    errors: list[dict[str, Any]] = []
    pairs: list[dict[str, Any]] = []
    all_delta: dict[tuple[str, str], float] = {}
    curves_out: dict[str, Any] = {}
    logic_cache: dict[tuple[str, str], dict[str, Any]] = {}

    for target_key in sorted(curves):
        entry = curves[target_key]
        target_id = entry["target"]
        benchmark = entry["benchmark"]
        target_output: dict[str, Any] = {
            "target": target_id,
            "benchmark": benchmark,
            "cold": None,
            "matched": {},
            "mismatch": {},
        }
        curves_out[target_key] = target_output

        for collection in ("matched", "mismatch"):
            for source in sorted(entry[collection]):
                raw = entry[collection][source]
                prepared = _prepare_curve(
                    raw,
                    role=collection,
                    target_key=target_key,
                    source=source,
                    errors=errors,
                )
                if prepared is not None:
                    target_output[collection][source] = prepared

        cold_points = _prepare_curve(
            entry["cold"],
            role="cold",
            target_key=target_key,
            source=None,
            errors=errors,
        )
        if cold_points is None:
            continue
        target_output["cold"] = cold_points
        cold_grid = [point["t"] for point in cold_points]

        valid_mismatch: dict[str, list[dict[str, Any]]] = {}
        for source, points in target_output["mismatch"].items():
            grid = [point["t"] for point in points]
            if not _same_grid(cold_grid, grid):
                errors.append(
                    {
                        "type": "curve_unavailable",
                        "target": target_key,
                        "benchmark": benchmark,
                        "role": "mismatch",
                        "source": source,
                        "error": f"检查点网格 {grid} 与冷启动曲线 {cold_grid} 不一致",
                    }
                )
                continue
            valid_mismatch[source] = points
            try:
                mismatch_metrics = evaluate_pair(
                    cold_points,
                    points,
                    T=design_T,
                    thresholds=thresholds,
                    speed_interval=speed_interval,
                    diagnostic_epsilon=epsilon,
                )
                all_delta[(target_key, source)] = mismatch_metrics["delta_auc"]
            except EvaluationError as exc:
                errors.append(
                    {
                        "type": "curve_unavailable",
                        "target": target_key,
                        "benchmark": benchmark,
                        "role": "mismatch",
                        "source": source,
                        "error": str(exc),
                    }
                )

        for source in sorted(entry["matched"]):
            matched_points = target_output["matched"].get(source)
            if matched_points is None:
                continue
            matched_grid = [point["t"] for point in matched_points]
            if not _same_grid(cold_grid, matched_grid):
                errors.append(
                    {
                        "type": "pair_unavailable",
                        "target": target_key,
                        "benchmark": benchmark,
                        "source": source,
                        "error": f"逻辑匹配曲线检查点 {matched_grid} 与冷启动曲线 {cold_grid} 不一致",
                    }
                )
                continue
            matched_curve_raw = entry["matched"][source]
            requested_mismatch = matched_curve_raw["meta"].get("mismatch_source")
            mismatch_source: str | None = None
            mismatch_points: list[dict[str, Any]] | None = None
            ltg_reason: str | None = None
            if requested_mismatch is not None:
                if requested_mismatch in valid_mismatch:
                    mismatch_source = requested_mismatch
                    mismatch_points = valid_mismatch[requested_mismatch]
                elif requested_mismatch in target_output["mismatch"]:
                    ltg_reason = f"指定的错配来源 {requested_mismatch!r} 的曲线不可用"
                else:
                    ltg_reason = f"指定的错配来源 {requested_mismatch!r} 没有观测曲线"
            elif len(valid_mismatch) == 1:
                mismatch_source = next(iter(valid_mismatch))
                mismatch_points = valid_mismatch[mismatch_source]
            elif not valid_mismatch:
                ltg_reason = "缺少逻辑错配分支（role=mismatch）的曲线"
            else:
                ltg_reason = (
                    "存在多个逻辑错配来源，需在 matched 观测中用 mismatch_source 指定对照"
                )
            try:
                pair = evaluate_pair(
                    cold_points,
                    matched_points,
                    mismatch_points=mismatch_points,
                    T=design_T,
                    thresholds=thresholds,
                    speed_interval=speed_interval,
                    diagnostic_epsilon=epsilon,
                    ltg_unavailable_reason=ltg_reason,
                )
            except EvaluationError as exc:
                errors.append(
                    {
                        "type": "pair_unavailable",
                        "target": target_key,
                        "benchmark": benchmark,
                        "source": source,
                        "error": str(exc),
                    }
                )
                continue
            pair["pair_id"] = f"{source}->{target_key}"
            pair["source"] = source
            pair["target"] = target_id
            pair["target_key"] = target_key
            pair["benchmark"] = benchmark
            pair["mismatch_source"] = mismatch_source
            matched_meta = matched_curve_raw["meta"]
            pair["source_budget"] = matched_meta.get("source_budget")
            pair["warnings"] = list(matched_curve_raw["warnings"])
            if mismatch_points is not None and mismatch_source is not None:
                pair["mismatch"]["source"] = mismatch_source
                mismatch_meta = entry["mismatch"][mismatch_source]["meta"]
                mismatch_budget = mismatch_meta.get("source_budget")
                if (
                    pair["source_budget"] is not None
                    and mismatch_budget is not None
                ):
                    pair["source_budget_match"] = (
                        abs(pair["source_budget"] - mismatch_budget) <= _EPS
                    )
                    if not pair["source_budget_match"]:
                        pair["warnings"].append(
                            f"匹配源与错配源的 source_budget 不一致（{pair['source_budget']:g} vs {mismatch_budget:g}）"
                        )
                else:
                    pair["source_budget_match"] = None
            else:
                pair["source_budget_match"] = None
            pair["source_sr"] = _pick_source_sr(
                source_evaluations.get(source, []),
                pair["source_budget"],
            )
            pair["logic"] = None
            if source in logic_specs and target_id in logic_specs:
                cache_key = (source, target_id)
                if cache_key not in logic_cache:
                    logic_cache[cache_key] = symmetric_similarity(
                        logic_specs[source], logic_specs[target_id]
                    )
                pair["logic"] = logic_cache[cache_key]
            pairs.append(pair)
            all_delta[(target_key, source)] = pair["delta_auc"]

    matrix_report: dict[str, Any] | None = None
    if "matrix" in normalized_design:
        matrix_report = _evaluate_matrix(
            normalized_design["matrix"],
            curves_out,
            all_delta,
        )

    overall = _build_overall(pairs, matrix_report, epsilon, threshold_keys)
    return {
        "schema_version": SCHEMA_VERSION,
        "metric_system": METRIC_SYSTEM,
        "design": normalized_design,
        "observation_count": len(obs_list),
        "curves": curves_out,
        "source_evaluations": {
            source: sorted(
                evaluations,
                key=lambda item: (
                    -1.0 if item["source_budget"] is None else item["source_budget"],
                    item["benchmark"] or "",
                ),
            )
            for source, evaluations in sorted(source_evaluations.items())
        },
        "pairs": pairs,
        "matrix": matrix_report,
        "overall": overall,
        "errors": errors,
        "notes": [
            "ΔAUC 与 LTG 在 0=t_0<...<t_K=T 的检查点上按实际预算间距作梯形积分。",
            "T_τ(P) 取首次达到阈值 τ 的检查点预算；EEG_τ 在冷启动 t=0 已达标或任一组未达标时记为 null。",
            "共同区间 [l,h] 未在 design.speed_interval 指定时，默认取 [max(P_A(0), P_0(0)), min(max P_A, max P_0)]。",
            "diagnostic 与 overall.verdict 按符号方向（diagnostic_epsilon）划分，未做统计显著性检验。",
        ],
    }


def _pick_source_sr(
    evaluations: Sequence[dict[str, Any]], source_budget: float | None
) -> float | None:
    if not evaluations:
        return None
    candidates = list(evaluations)
    if source_budget is not None:
        matched = [
            item
            for item in candidates
            if item["source_budget"] is not None
            and abs(item["source_budget"] - source_budget) <= _EPS
        ]
        if len(matched) == 1:
            return matched[0]["success_rate"]
        if matched:
            candidates = matched
        else:
            return None
    elif len(candidates) == 1:
        return candidates[0]["success_rate"]
    if len(candidates) == 1:
        return candidates[0]["success_rate"]
    return None


def _evaluate_matrix(
    matrix_spec: dict[str, list[str]],
    curves_out: dict[str, Any],
    all_delta: dict[tuple[str, str], float],
) -> dict[str, Any]:
    sources = list(matrix_spec["sources"])
    targets = list(matrix_spec["targets"])
    target_keys = sorted(curves_out)
    resolved: list[str | None] = []
    resolution_errors: list[str] = []
    for target in targets:
        key, error = _resolve_target_key(target, target_keys)
        resolved.append(key)
        if error is not None:
            resolution_errors.append(error)

    values: list[list[float | None]] = []
    cells: list[list[dict[str, Any] | None]] = []
    for source in sources:
        value_row: list[float | None] = []
        cell_row: list[dict[str, Any] | None] = []
        for target, target_key in zip(targets, resolved):
            if target_key is None:
                value_row.append(None)
                cell_row.append(None)
                continue
            value = all_delta.get((target_key, source))
            value_row.append(value)
            cell_row.append(
                {
                    "source": source,
                    "target": target,
                    "target_key": target_key,
                    "delta_auc": value,
                    "available": value is not None,
                }
            )
        values.append(value_row)
        cells.append(cell_row)

    k = len(sources)
    complete = all(
        values[i][j] is not None for i in range(k) for j in range(k)
    )
    report: dict[str, Any] = {
        "sources": sources,
        "targets": targets,
        "resolved_target_keys": resolved,
        "matrix_values": values,
        "cells": cells,
        "complete": complete,
        "diagonal_mean": None,
        "off_diagonal_mean": None,
        "ltg_matrix": None,
        "reason": None,
        "unit": "success_rate_fraction",
    }
    if resolution_errors:
        report["reason"] = "；".join(resolution_errors)
        return report
    if not complete:
        missing = [
            f"{sources[i]}->{targets[j]}"
            for i in range(k)
            for j in range(k)
            if values[i][j] is None
        ]
        report["reason"] = f"交叉矩阵不完整，缺少 {len(missing)} 个 ΔAUC 单元：{missing}"
        return report
    if k < 2:
        report["reason"] = "K=1 时没有非对角单元，LTG_matrix 无定义"
        return report
    diagonal = [values[i][i] for i in range(k)]
    off_diagonal = [
        values[i][j] for i in range(k) for j in range(k) if i != j
    ]
    diagonal_mean = statistics.fmean(diagonal)  # type: ignore[arg-type]
    off_mean = statistics.fmean(off_diagonal)  # type: ignore[arg-type]
    report["diagonal_mean"] = _clean(diagonal_mean)
    report["off_diagonal_mean"] = _clean(off_mean)
    report["ltg_matrix"] = _clean(diagonal_mean - off_mean)
    return report


__all__ = [
    "DEFAULT_DIAGNOSTIC_EPSILON",
    "DEFAULT_THRESHOLDS",
    "METRIC_SYSTEM",
    "OBSERVATION_KEYS",
    "SCHEMA_VERSION",
    "evaluate_observations",
    "evaluate_pair",
    "normalize_design",
    "symmetric_similarity",
]
