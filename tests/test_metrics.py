from __future__ import annotations

import math

import pytest

from crossbench_eval.errors import EvaluationError
from crossbench_eval.metrics import (
    evaluate_observations,
    evaluate_pair,
    symmetric_similarity,
)


def _curve(rates, times=None):
    if times is None:
        times = list(range(len(rates)))
    return [{"t": float(t), "success_rate": float(rate)} for t, rate in zip(times, rates)]


def test_symmetric_similarity_doc_example_7_4_4():
    source = {
        "roles": {"o": "movable_object", "c": "container", "t": "support"},
        "constraints": [
            {"relation": "In", "args": ["o", "c"]},
            {"relation": "At", "args": ["o", "t"]},
            {"relation": "Open", "args": ["c"]},
            {"relation": "Close", "args": ["c"]},
            {"relation": "Grasped", "args": ["o"]},
            {"relation": "Near", "args": ["o", "t"]},
            {"relation": "Before", "args": ["o", "c"]},
        ],
    }
    target = {
        "roles": {"x": "movable_object", "y": "container"},
        "constraints": [
            {"relation": "In", "args": ["x", "y"]},
            {"relation": "Open", "args": ["y"]},
            {"relation": "Close", "args": ["y"]},
            {"relation": "Grasped", "args": ["x"]},
        ],
    }
    result = symmetric_similarity(source, target)
    assert result["shared_constraints"] == 4
    assert result["source_constraint_count"] == 7
    assert result["target_constraint_count"] == 4
    assert result["symmetric_similarity"] == pytest.approx(8 / 11)
    assert result["source_covers_target"] == pytest.approx(1.0)
    assert result["target_covers_source"] == pytest.approx(4 / 7)
    assert result["role_mapping"] == {"c": "y", "o": "x"}


def test_symmetric_similarity_table5_subset_example():
    # 4 条约束的源任务 vs 2 条约束、且只保留共享逻辑的目标任务
    source = {
        "roles": {"o": "movable_object", "c": "container", "p": "entrance"},
        "constraints": [
            {"relation": "In", "args": ["o", "c"]},
            {"relation": "Clearance", "args": ["o", "p"]},
            {"relation": "Close", "args": ["c"]},
            {"relation": "Before", "args": ["c", "o"]},
        ],
    }
    target = {
        "roles": {"item": "movable_object", "drawer": "container", "gap": "entrance"},
        "constraints": [
            {"relation": "In", "args": ["item", "drawer"]},
            {"relation": "Clearance", "args": ["item", "gap"]},
        ],
    }
    result = symmetric_similarity(source, target)
    assert result["shared_constraints"] == 2
    assert result["symmetric_similarity"] == pytest.approx(2 / 3)
    assert result["source_covers_target"] == pytest.approx(1.0)
    assert result["target_covers_source"] == pytest.approx(0.5)


def test_symmetric_similarity_respects_functional_role_types():
    source = {
        "roles": {"o": "movable_object"},
        "constraints": [{"relation": "In", "args": ["o"]}],
    }
    target = {
        "roles": {"c": "container"},
        "constraints": [{"relation": "In", "args": ["c"]}],
    }
    result = symmetric_similarity(source, target)
    assert result["shared_constraints"] == 0
    assert result["symmetric_similarity"] == 0.0
    assert result["role_mapping"] == {}


def test_evaluate_pair_hand_computed_metrics():
    result = evaluate_pair(
        _curve([0.0, 0.2, 0.4, 0.6]),
        _curve([0.2, 0.5, 0.7, 0.8]),
        mismatch_points=_curve([0.0, 0.1, 0.2, 0.3]),
        thresholds=[0.2, 0.5, 0.8],
        speed_interval=[0.2, 0.6],
    )
    assert result["T"] == 3.0
    assert result["ztg"] == pytest.approx(0.2)
    assert result["delta_auc"] == pytest.approx(0.8 / 3)
    assert result["fpg"] == pytest.approx(0.2)
    assert result["cold_mean_success_rate"] == pytest.approx(0.3)
    assert result["ft"] == pytest.approx((0.8 / 3) / 0.7)
    assert result["ft_unavailable_reason"] is None

    eeg = result["eeg"]
    assert eeg["0.2"]["eeg"] == pytest.approx(1.0)
    assert eeg["0.2"]["matched_budget"] == 0.0
    assert eeg["0.2"]["cold_budget"] == 1.0
    assert eeg["0.5"]["eeg"] == pytest.approx(2 / 3)
    assert eeg["0.5"]["matched_budget"] == 1.0
    assert eeg["0.5"]["cold_budget"] == 3.0
    assert eeg["0.8"]["eeg"] is None
    assert eeg["0.8"]["cold_reached"] is False
    assert eeg["0.8"]["matched_reached"] is True
    assert "冷启动" in eeg["0.8"]["reason"]

    speed = result["speed"]
    assert speed["interval"] == [0.2, 0.6]
    assert speed["interval_source"] == "design"
    assert speed["cold_budget"] == pytest.approx(2.0)
    assert speed["matched_budget"] == pytest.approx(2.0)
    assert speed["acceleration"] == pytest.approx(0.0)

    mismatch = result["mismatch"]
    assert mismatch["ztg"] == pytest.approx(0.0)
    assert mismatch["delta_auc"] == pytest.approx(-0.15)
    assert mismatch["fpg"] == pytest.approx(-0.3)
    assert result["ltg"] == pytest.approx(0.8 / 3 - (-0.15))
    assert result["ltg"] == pytest.approx((0.8 + 0.45) / 3)
    assert result["ltg_unavailable_reason"] is None
    assert result["diagnostic"]["code"] == "real_gain_with_logic_attribution"


def test_evaluate_pair_uses_default_speed_interval():
    result = evaluate_pair(
        _curve([0.0, 0.2, 0.4, 0.6]),
        _curve([0.2, 0.5, 0.7, 0.8]),
        thresholds=[0.5],
    )
    speed = result["speed"]
    assert speed["interval"] == [0.2, 0.6]
    assert speed["interval_source"] == "default"
    assert speed["acceleration"] == pytest.approx(0.0)
    # 没有错配曲线时 LTG 缺失，但其余指标照常计算
    assert result["ltg"] is None
    assert result["mismatch"] is None
    assert "未提供" in result["ltg_unavailable_reason"]
    assert result["diagnostic"]["code"] == "ltg_unavailable"


def test_evaluate_pair_marks_ft_and_eeg_missing_when_cold_baseline_is_one():
    result = evaluate_pair(
        _curve([1.0, 1.0]),
        _curve([0.8, 0.8]),
        thresholds=[0.5],
    )
    assert result["ft"] is None
    assert "1" in result["ft_unavailable_reason"]
    entry = result["eeg"]["0.5"]
    assert entry["eeg"] is None
    assert entry["cold_budget"] == 0.0
    assert "分母为 0" in entry["reason"]
    assert result["speed"]["acceleration"] is None
    assert "没有共同可观测的提升区间" in result["speed"]["reason"]


def test_evaluate_pair_speed_acceleration_can_be_negative():
    result = evaluate_pair(
        _curve([0.0, 0.0, 0.5, 1.0]),
        _curve([0.5, 0.5, 0.75, 1.0]),
        thresholds=[0.5],
        speed_interval=[0.5, 1.0],
    )
    # 冷启动从 t=2 到 t=3 用 1 单位预算，匹配组从 t=0 到 t=3 用 3 单位
    assert result["speed"]["cold_budget"] == pytest.approx(1.0)
    assert result["speed"]["matched_budget"] == pytest.approx(3.0)
    assert result["speed"]["acceleration"] == pytest.approx(-2.0)


@pytest.mark.parametrize(
    "cold,matched",
    [
        (_curve([0.2, 0.4], times=[1, 2]), _curve([0.3, 0.5])),  # 首点不是 t=0
        (_curve([0.0]), _curve([0.1])),  # 只有一个检查点
        (
            _curve([0.0, 0.5], times=[0, 1]),
            _curve([0.0, 0.5], times=[0, 2]),
        ),  # 检查点网格不一致
    ],
)
def test_evaluate_pair_rejects_bad_curves(cold, matched):
    with pytest.raises(EvaluationError):
        evaluate_pair(cold, matched, thresholds=[0.5])


def test_evaluate_pair_rejects_duplicate_checkpoints_and_bad_rates():
    with pytest.raises(EvaluationError):
        evaluate_pair(_curve([0.0, 0.5], times=[0, 0.0]), _curve([0.0, 0.5]))
    with pytest.raises(EvaluationError):
        evaluate_pair(_curve([0.0, 1.5]), _curve([0.0, 0.5]))
    with pytest.raises(EvaluationError):
        evaluate_pair(_curve([0.0, -0.1]), _curve([0.0, 0.5]))


def test_evaluate_pair_rejects_design_T_mismatch():
    with pytest.raises(EvaluationError):
        evaluate_pair(_curve([0.0, 0.5]), _curve([0.0, 0.5]), T=5.0)


def _branch_observations(
    *,
    target="B1",
    benchmark=None,
    cold_rates,
    matched_rates,
    mismatch_rates=None,
    source="A1",
    mismatch_source="C1",
    times=None,
    source_budget=10,
):
    observations = []

    def add(role, rates, src=None, extra=None):
        for point in _curve(rates, times):
            obs = {
                "target": target,
                "role": role,
                "success_rate": point["success_rate"],
                "t": point["t"],
                "source_budget": source_budget,
            }
            if benchmark:
                obs["benchmark"] = benchmark
            if src is not None:
                obs["source"] = src
            if extra:
                obs.update(extra)
            observations.append(obs)

    add("cold", cold_rates)
    add("matched", matched_rates, source)
    if mismatch_rates is not None:
        add("mismatch", mismatch_rates, mismatch_source)
    return observations


def test_evaluate_observations_single_pair_and_logic():
    observations = _branch_observations(
        cold_rates=[0.0, 0.2],
        matched_rates=[0.1, 0.5],
        mismatch_rates=[0.0, 0.0],
    )
    observations.append(
        {
            "target": "A1",
            "role": "source",
            "source_budget": 10,
            "success_rate": 0.9,
            "benchmark": "libero",
        }
    )
    design = {
        "thresholds": [0.2],
        "speed_interval": [0.0, 0.2],
        "logic": {
            "A1": {
                "roles": {"o": "movable_object", "c": "container"},
                "constraints": [
                    {"relation": "In", "args": ["o", "c"]},
                    {"relation": "Close", "args": ["c"]},
                ],
            },
            "B1": {
                "roles": {"o": "movable_object", "c": "container"},
                "constraints": [
                    {"relation": "In", "args": ["o", "c"]},
                    {"relation": "Close", "args": ["c"]},
                ],
            },
        },
    }
    report = evaluate_observations(observations, design)
    assert report["errors"] == []
    assert len(report["pairs"]) == 1
    pair = report["pairs"][0]
    assert pair["pair_id"] == "A1->B1"
    assert pair["ztg"] == pytest.approx(0.1)
    assert pair["delta_auc"] == pytest.approx(0.2)
    assert pair["fpg"] == pytest.approx(0.3)
    assert pair["ft"] == pytest.approx(0.2 / 0.9)
    # ΔAUC_C = mean(0 - 0, 0 - 0.2) = -0.1，故 LTG = 0.2 - (-0.1) = 0.3
    assert pair["ltg"] == pytest.approx(0.3)
    assert pair["mismatch"]["delta_auc"] == pytest.approx(-0.1)
    assert pair["mismatch_source"] == "C1"
    assert pair["source_budget_match"] is True
    assert pair["source_sr"] == pytest.approx(0.9)
    assert pair["logic"]["symmetric_similarity"] == pytest.approx(1.0)
    assert pair["diagnostic"]["code"] == "real_gain_with_logic_attribution"
    overall = report["overall"]
    assert overall["pair_count"] == 1
    assert overall["metrics"]["delta_auc"]["mean"] == pytest.approx(0.2)
    assert overall["metrics"]["ltg"]["mean"] == pytest.approx(0.3)
    assert overall["metrics"]["ztg"]["mean"] == pytest.approx(0.1)
    assert overall["diagnostics"] == {"real_gain_with_logic_attribution": 1}
    assert "正向迁移" in overall["verdict"]["label"]
    assert "共 1 个任务对完成评估" in overall["summary_zh"]
    assert overall["findings"]["whether_shared_logic_brings_extra_gain"]["ltg"]["mean"] == pytest.approx(0.3)


def test_evaluate_observations_ltg_matrix_doc_example():
    table_pp = {
        ("A1", "B1"): 25, ("A1", "B2"): 4, ("A1", "B3"): 3, ("A1", "B4"): 2,
        ("A2", "B1"): 5, ("A2", "B2"): 21, ("A2", "B3"): 4, ("A2", "B4"): 1,
        ("A3", "B1"): 2, ("A3", "B2"): 3, ("A3", "B3"): 28, ("A3", "B4"): 5,
        ("A4", "B1"): 1, ("A4", "B2"): 2, ("A4", "B3"): 3, ("A4", "B4"): 24,
    }
    sources = ["A1", "A2", "A3", "A4"]
    targets = ["B1", "B2", "B3", "B4"]
    observations = []
    for target in targets:
        for t in (0.0, 1.0):
            observations.append(
                {"target": target, "role": "cold", "t": t, "success_rate": 0.5}
            )
        for source in sources:
            delta = table_pp[(source, target)] / 100.0
            role = "matched" if source == "A" + target[1] else "mismatch"
            for t in (0.0, 1.0):
                observations.append(
                    {
                        "target": target,
                        "role": role,
                        "source": source,
                        "t": t,
                        "success_rate": 0.5 + delta,
                    }
                )
    design = {
        "thresholds": [0.5],
        "matrix": {"sources": sources, "targets": targets},
    }
    report = evaluate_observations(observations, design)
    matrix = report["matrix"]
    assert matrix["complete"] is True
    assert matrix["diagonal_mean"] == pytest.approx(0.245)
    assert matrix["off_diagonal_mean"] == pytest.approx(0.35 / 12)
    assert matrix["ltg_matrix"] == pytest.approx(0.245 - 0.35 / 12)
    assert matrix["ltg_matrix"] == pytest.approx(0.2158333333, abs=1e-9)
    assert len(report["pairs"]) == 4
    # 每个目标有 3 条错配曲线且未指定 mismatch_source：单对 LTG 缺失但矩阵 LTG 可用
    assert all(pair["ltg"] is None for pair in report["pairs"])
    assert all("mismatch_source" in pair["ltg_unavailable_reason"] for pair in report["pairs"])
    assert report["overall"]["findings"]["whether_shared_logic_brings_extra_gain"]["ltg_matrix"] == pytest.approx(
        matrix["ltg_matrix"]
    )


def test_mismatch_source_selection_with_multiple_candidates():
    observations = _branch_observations(
        cold_rates=[0.0, 0.2],
        matched_rates=[0.1, 0.5],
        mismatch_rates=[0.0, 0.0],
        mismatch_source="C1",
    )
    # 再加一条 C2 错配曲线
    for point in _curve([0.1, 0.4]):
        observations.append(
            {
                "target": "B1",
                "role": "mismatch",
                "source": "C2",
                "t": point["t"],
                "success_rate": point["success_rate"],
            }
        )
    report = evaluate_observations(observations)
    pair = report["pairs"][0]
    assert pair["ltg"] is None
    assert "mismatch_source" in pair["ltg_unavailable_reason"]

    observations_with_choice = [
        {**obs, **({"mismatch_source": "C2"} if obs["role"] == "matched" else {})}
        for obs in observations
    ]
    report = evaluate_observations(observations_with_choice)
    pair = report["pairs"][0]
    assert pair["mismatch_source"] == "C2"
    # C2 的 ΔAUC = mean(0.1, 0.4) - mean(0.0, 0.2) = 0.25 - 0.1 = 0.15
    assert pair["ltg"] == pytest.approx(0.2 - 0.15)


def test_missing_or_broken_curves_are_reported_not_raised():
    observations = [
        {"target": "B1", "role": "cold", "t": 0.0, "success_rate": 0.0},
        {"target": "B1", "role": "cold", "t": 1.0, "success_rate": 0.2},
        {"target": "B1", "role": "matched", "source": "A1", "t": 0.0, "success_rate": 0.1},
        {"target": "B1", "role": "matched", "source": "A1", "t": 1.0, "success_rate": 0.5},
        {"target": "B1", "role": "matched", "source": "A1", "t": 1.0, "success_rate": 0.4},
        {"target": "B2", "role": "cold", "t": 0.0, "success_rate": 0.0},
    ]
    report = evaluate_observations(observations)
    assert report["pairs"] == []
    assert any("重复观测" in error["error"] for error in report["errors"])
    assert any(error["target"] == "B2" for error in report["errors"])
    assert report["overall"]["pair_count"] == 0
    assert "数据不足" in report["overall"]["verdict"]["label"]


@pytest.mark.parametrize(
    "bad_observation",
    [
        {"target": "B1", "role": "cold", "t": 0.0, "success_rate": 1.2},
        {"target": "B1", "role": "cold", "t": -1.0, "success_rate": 0.5},
        {"target": "B1", "role": "matched", "t": 0.0, "success_rate": 0.5},
        {"target": "B1", "role": "cold", "source": "A1", "t": 0.0, "success_rate": 0.5},
        {"target": "B1", "role": "unknown", "t": 0.0, "success_rate": 0.5},
        {"target": "B1", "role": "cold", "t": 0.0, "success_rate": 0.5, "typo": 1},
    ],
)
def test_invalid_observation_raises(bad_observation):
    with pytest.raises(EvaluationError):
        evaluate_observations([bad_observation])


def test_design_validation():
    with pytest.raises(EvaluationError):
        evaluate_observations([], {"unknown": 1})
    with pytest.raises(EvaluationError):
        evaluate_observations([], {"thresholds": []})
    with pytest.raises(EvaluationError):
        evaluate_observations([], {"speed_interval": [0.5, 0.5]})
    with pytest.raises(EvaluationError):
        evaluate_observations([], {"T": 0})
    with pytest.raises(EvaluationError):
        evaluate_observations(
            [],
            {
                "logic": {
                    "A": {
                        "roles": {"o": "movable"},
                        "constraints": [{"relation": "In", "args": ["missing"]}],
                    }
                }
            },
        )


def test_nan_success_rate_rejected():
    with pytest.raises(EvaluationError):
        evaluate_observations(
            [{"target": "B1", "role": "cold", "t": 0.0, "success_rate": math.nan}]
        )
