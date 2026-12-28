from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import default_case, write_config
from crossbench_eval import cli
from crossbench_eval.config import load_config
from crossbench_eval.errors import ConfigError, EvaluationError
from crossbench_eval.evaluation import (
    build_report,
    design_path,
    load_design,
    load_observations,
    observations_path,
    record_run_evaluation,
)
from crossbench_eval.runner import CrossBenchRunner


def _entry(rate, *, status="ok", batch_status="succeeded", error=None):
    return {
        "status": status,
        "batch_status": batch_status,
        "completed_episodes": 4,
        "total_episodes": 4,
        "success_rate": rate,
        "invocation_id": "inv-1",
        "raw_file": "cases/B1/libero.json",
        "batch_run_id": "native-1",
        "error": error,
    }


def test_record_run_evaluation_extracts_valid_native_results(tmp_path: Path):
    summary = {
        "run_id": "cb-1",
        "by_case": {
            "B1": {
                "libero": _entry(0.25),
                "robotwin": _entry(0.0, batch_status="failed"),
                "robodojo": _entry(None, status="error", error="gateway offline"),
            }
        },
    }
    spec = {
        "study_id": "exp1",
        "design": {"thresholds": [0.5]},
        "points": [
            {"target": "B1", "role": "cold", "t": 0},
            {"target": "missing", "role": "cold", "t": 0},
        ],
    }
    run_dir = tmp_path / "run1"
    result = record_run_evaluation(run_dir, summary, spec, tmp_path)
    assert result["study_id"] == "exp1"
    assert result["recorded_count"] == 1
    assert result["skipped_count"] == 3  # B1 的 robotwin/robodojo + 未评测的 missing
    assert result["observations"][0]["target"] == "B1"
    assert result["observations"][0]["benchmark"] == "libero"
    assert result["observations"][0]["role"] == "cold"
    assert result["observations"][0]["t"] == 0.0
    assert result["observations"][0]["success_rate"] == pytest.approx(0.25)
    assert result["observations"][0]["run_id"] == "cb-1"
    assert result["observations"][0]["invocation_id"] == "inv-1"
    assert result["observations"][0]["raw_file"] == "cases/B1/libero.json"
    reasons = " ".join(item["reason"] for item in result["skipped"])
    assert "batch_status" in reasons
    assert "gateway offline" in reasons
    assert "未评测 target case" in reasons

    saved = json.loads((run_dir / "evaluation.json").read_text(encoding="utf-8"))
    assert saved == result
    assert load_observations(tmp_path, "exp1") == result["observations"]
    assert load_design(tmp_path, "exp1") == {"thresholds": [0.5]}
    assert design_path(tmp_path, "exp1").is_file()
    assert observations_path(tmp_path, "exp1").is_file()

    # 第二次 run 追加同一 study 的观测，不覆盖已有台账
    summary2 = {"run_id": "cb-2", "by_case": {"B1": {"libero": _entry(0.5)}}}
    spec2 = {"study_id": "exp1", "points": [{"target": "B1", "role": "cold", "t": 1}]}
    record_run_evaluation(tmp_path / "run2", summary2, spec2, tmp_path)
    assert len(load_observations(tmp_path, "exp1")) == 2


def test_record_run_evaluation_validates_spec_and_study_id(tmp_path: Path):
    with pytest.raises(ConfigError):
        record_run_evaluation(tmp_path, {}, {"study_id": "../evil", "points": []}, tmp_path)
    with pytest.raises(ConfigError):
        record_run_evaluation(tmp_path, {}, {"study_id": "s", "points": []}, tmp_path)
    with pytest.raises(ConfigError):
        record_run_evaluation(
            tmp_path,
            {},
            {"study_id": "s", "points": [{"target": "B", "role": "matched", "t": 0}]},
            tmp_path,
        )
    with pytest.raises(ConfigError):
        record_run_evaluation(
            tmp_path,
            {},
            {"study_id": "s", "points": [{"target": "B", "role": "cold", "t": 0}], "design": {"bad": 1}},
            tmp_path,
        )
    with pytest.raises(EvaluationError):
        load_observations(tmp_path, "does-not-exist")
    with pytest.raises(ConfigError):
        build_report(tmp_path)


def test_runner_records_evaluation_observations_and_builds_report(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
):
    path = write_config(tmp_path / "cb.yaml", skill_trees, cases=[default_case("B1")])
    config = load_config(path)
    runner = CrossBenchRunner(config, client_factory=gateway_factory)

    def run_point(rate, role, *, t=None, source=None, source_budget=None):
        for gateway in fake_gateways.values():
            gateway.success_rate = rate
        point = {"target": "B1", "role": role}
        if t is not None:
            point["t"] = t
        if source is not None:
            point["source"] = source
        if source_budget is not None:
            point["source_budget"] = source_budget
        outcome = runner.run(evaluation={"study_id": "exp1", "points": [point]})
        recorded = outcome.summary["evaluation"]
        assert recorded["study_id"] == "exp1"
        assert recorded["recorded_count"] == 3
        assert recorded["skipped_count"] == 0
        return outcome

    run_point(0.0, "cold", t=0)
    run_point(0.2, "cold", t=1)
    run_point(0.1, "matched", t=0, source="A1", source_budget=10)
    run_point(0.5, "matched", t=1, source="A1", source_budget=10)

    observations = load_observations(config.run.output_dir, "exp1")
    assert len(observations) == 12
    assert {obs["benchmark"] for obs in observations} == {"robodojo", "robotwin", "libero"}

    report = build_report(config.run.output_dir, study_id="exp1")
    assert report["errors"] == []
    assert len(report["pairs"]) == 3
    for pair in report["pairs"]:
        assert pair["ztg"] == pytest.approx(0.1)
        assert pair["delta_auc"] == pytest.approx(0.2)
        assert pair["fpg"] == pytest.approx(0.3)
        assert pair["ltg"] is None
        assert "错配" in pair["ltg_unavailable_reason"]
    overall = report["overall"]
    assert overall["pair_count"] == 3
    assert overall["metrics"]["delta_auc"]["mean"] == pytest.approx(0.2)
    assert set(overall["by_benchmark"]) == {"libero", "robodojo", "robotwin"}
    assert overall["verdict"]["delta_auc_direction"] == "positive"


def test_runner_rejects_invalid_evaluation_spec_before_running(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
):
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    config = load_config(path)
    runner = CrossBenchRunner(config, client_factory=gateway_factory)
    with pytest.raises(ConfigError):
        runner.run(evaluation={"study_id": "exp1", "points": []})
    for gateway in fake_gateways.values():
        assert gateway.run_calls == []
    assert not config.run.output_dir.exists()


def test_cli_evaluate_from_observations_file(tmp_path: Path, capsys):
    observations = [
        {"target": "B1", "role": "cold", "t": 0.0, "success_rate": 0.0},
        {"target": "B1", "role": "cold", "t": 1.0, "success_rate": 0.25},
        {"target": "B1", "role": "matched", "source": "A1", "t": 0.0, "success_rate": 0.15},
        {"target": "B1", "role": "matched", "source": "A1", "t": 1.0, "success_rate": 0.5},
    ]
    obs_file = tmp_path / "obs.json"
    obs_file.write_text(json.dumps(observations), encoding="utf-8")
    out_file = tmp_path / "report.json"
    code = cli.main(["evaluate", "--observations", str(obs_file), "-o", str(out_file)])
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved == printed
    assert printed["overall"]["pair_count"] == 1
    assert printed["pairs"][0]["delta_auc"] == pytest.approx(0.2)

    combined = tmp_path / "obs_design.json"
    combined.write_text(
        json.dumps({"observations": observations, "design": {"thresholds": [0.25, 0.5]}}),
        encoding="utf-8",
    )
    code = cli.main(["evaluate", "--observations", str(combined)])
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert set(printed["pairs"][0]["eeg"]) == {"0.25", "0.5"}

    assert cli.main(["evaluate"]) == 2
    assert cli.main(["evaluate", "--study", "exp1"]) == 2
