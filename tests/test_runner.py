from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from conftest import default_case, write_config
from crossbench_eval.config import load_config
from crossbench_eval.runner import CrossBenchRunner


def test_plan_offline_shows_hardcoded_paradigm_arguments(
    tmp_path: Path, skill_trees: dict[str, Path]
) -> None:
    cases = [
        default_case("case_a"),
        {
            "id": "case_b",
            "robodojo": {"task_ids": "0-1", "init_state_ids": [0]},
            "robotwin": {"suite": "robotwin", "task_ids": [0, 1], "init_state_ids": "0-1"},
            "libero": {"suite": "libero_spatial", "task_ids": [1], "init_state_ids": [0]},
        },
    ]
    path = write_config(tmp_path / "cb.yaml", skill_trees, cases=cases)
    runner = CrossBenchRunner(load_config(path), log=None)
    plan = runner.plan()

    assert plan["schema_version"] == "0.1"
    assert set(plan["benchmarks"]) == {"robodojo", "robotwin", "libero"}
    assert plan["benchmarks"]["libero"]["policy_tool"] == "libero.policy"
    assert plan["benchmarks"]["libero"]["mode"] == "policy_session"

    first = plan["cases"][0]["benchmarks"]
    assert first["robodojo"]["skill_flow"] == [
        "session:robodojo.policy",
        "query:robodojo.benchmark.describe",
        "session:robodojo.benchmark.run",
    ]
    assert "suite" not in first["robodojo"]["run_arguments"]
    assert first["robodojo"]["run_arguments"]["max_steps"] == 100  # 来自 defaults
    assert first["robotwin"]["run_arguments"]["suite"] == "robotwin"
    assert first["robotwin"]["run_arguments"]["num_runs"] == 1
    assert first["libero"]["run_arguments"]["suite"] == "libero_10"
    assert first["libero"]["describe_arguments"] == {"suite": "libero_10"}

    second = plan["cases"][1]["benchmarks"]
    assert second["robodojo"]["run_arguments"]["task_ids"] == [0, 1]
    assert second["robotwin"]["run_arguments"]["init_state_ids"] == [0, 1]
    assert second["libero"]["describe_arguments"] == {"suite": "libero_spatial"}
    assert second["libero"]["run_arguments"]["suite"] == "libero_spatial"


def test_run_dispatches_every_case_to_all_three_and_keeps_raw_results(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    cases = [
        default_case("case_001"),
        {
            "id": "case_002",
            "robodojo": {"task_ids": [1], "init_state_ids": [0]},
            "robotwin": {"suite": "robotwin", "task_ids": [1], "init_state_ids": [0]},
            "libero": {"suite": "libero_spatial", "task_ids": [1], "init_state_ids": [0]},
        },
    ]
    path = write_config(tmp_path / "cb.yaml", skill_trees, cases=cases)
    logs: list[str] = []
    runner = CrossBenchRunner(
        load_config(path), client_factory=gateway_factory, log=logs.append
    )
    outcome = runner.run()

    assert outcome.summary["complete"] is True
    assert outcome.summary["counts"] == {"total": 6, "ok": 6, "error": 0}
    assert outcome.summary["missing"] == []
    assert len(outcome.summary["results"]) == 6

    # 每个评测节点都收到了两条 case
    for benchmark in ("robodojo", "robotwin", "libero"):
        gw = fake_gateways[benchmark]
        assert len(gw.run_calls) == 2, benchmark
        assert gw.policy_starts == 1
        assert gw.policy_stops == 1

    # 三个节点各自的硬编码参数
    robo_args = fake_gateways["robodojo"].run_calls
    assert robo_args[0] == {
        "task_ids": [0],
        "init_state_ids": [0],
        "num_runs": 1,
        "max_steps": 100,
        "seed": 0,
    }
    assert "suite" not in robo_args[0]
    assert fake_gateways["robotwin"].run_calls[0]["suite"] == "robotwin"
    assert fake_gateways["libero"].run_calls[0]["suite"] == "libero_10"
    assert fake_gateways["libero"].run_calls[1]["suite"] == "libero_spatial"

    # LIBERO 按 suite 分别 describe；RoboDojo/RoboTwin describe 无参数且缓存
    assert fake_gateways["libero"].describe_calls == [
        {"suite": "libero_10"},
        {"suite": "libero_spatial"},
    ]
    assert fake_gateways["robodojo"].describe_calls == [{}]
    assert fake_gateways["robotwin"].describe_calls == [{}]

    run_dir = outcome.run_dir
    assert (run_dir / "manifest.json").is_file()
    summary_disk = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary_disk["complete"] is True

    for case in cases:
        for benchmark in ("robodojo", "robotwin", "libero"):
            raw_path = run_dir / "cases" / case["id"] / f"{benchmark}.json"
            assert raw_path.is_file(), raw_path
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
            assert raw["case_id"] == case["id"]
            assert raw["benchmark"] == benchmark
            assert raw["terminal_phase"] == "completed"
            assert raw["error"] is None
            # 原始返回原样落盘
            assert raw["terminal_result"]["status"] == "available"
            assert raw["terminal_result"]["result"]["outputs"]["status"] == "succeeded"
            assert raw["run_arguments"]["task_ids"] == case[benchmark]["task_ids"]

    assert (run_dir / "capabilities" / "libero" / "suite-libero_10.json").is_file()
    assert (run_dir / "capabilities" / "libero" / "suite-libero_spatial.json").is_file()
    assert (run_dir / "capabilities" / "robodojo" / "default.json").is_file()
    for benchmark in ("robodojo", "robotwin", "libero"):
        lane = json.loads((run_dir / "lanes" / f"{benchmark}.json").read_text(encoding="utf-8"))
        assert lane["lane_error"] is None
        assert lane["skill_flow"]["profile"] == "smolvla"


def test_vlm_profile_skips_policy_session(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    path = write_config(
        tmp_path / "cb.yaml",
        skill_trees,
        profiles={"robodojo": "vlm", "robotwin": "vlm", "libero": "vlm"},
    )
    runner = CrossBenchRunner(load_config(path), client_factory=gateway_factory, log=None)
    outcome = runner.run()
    assert outcome.summary["complete"] is True
    for gw in fake_gateways.values():
        assert gw.policy_starts == 0
        assert len(gw.run_calls) == 1


def test_lane_failure_marks_incomplete_without_blocking_other_benchmarks(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    fake_gateways["robotwin"].fail_describe = True
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    runner = CrossBenchRunner(load_config(path), client_factory=gateway_factory, log=None)
    outcome = runner.run()
    summary = outcome.summary
    assert summary["complete"] is False
    assert summary["counts"] == {"total": 3, "ok": 2, "error": 1}
    by_bench = {e["benchmark"]: e for e in summary["results"]}
    assert by_bench["robodojo"]["status"] == "ok"
    assert by_bench["libero"]["status"] == "ok"
    assert by_bench["robotwin"]["status"] == "error"
    assert "endpoint unavailable" in by_bench["robotwin"]["error"]

    raw_file = outcome.run_dir / by_bench["robotwin"]["raw_file"]
    raw = json.loads(raw_file.read_text(encoding="utf-8"))
    assert raw["terminal_result"] is None
    assert "endpoint unavailable" in raw["error"]
    # 其它两个基准照常跑完并落盘
    assert len(fake_gateways["robodojo"].run_calls) == 1
    assert len(fake_gateways["libero"].run_calls) == 1


def test_unsupported_checkpoint_profile_reported_as_lane_error(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees, profiles={"libero": "vlm_act"})
    runner = CrossBenchRunner(load_config(path), client_factory=gateway_factory, log=None)
    outcome = runner.run()
    assert outcome.summary["complete"] is False
    libero_entry = [e for e in outcome.summary["results"] if e["benchmark"] == "libero"][0]
    assert libero_entry["status"] == "error"
    assert "UnsupportedParadigmError" in libero_entry["error"]
    raw = json.loads((outcome.run_dir / libero_entry["raw_file"]).read_text(encoding="utf-8"))
    assert raw["error"] == libero_entry["error"]
    assert raw["terminal_result"] is None
    lane = json.loads((outcome.run_dir / "lanes/libero.json").read_text(encoding="utf-8"))
    assert lane["cases"][0]["raw_file"] == libero_entry["raw_file"]
    assert fake_gateways["robodojo"].run_calls


def test_policy_session_failure_aborts_only_that_lane(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    fake_gateways["robotwin"].fail_policy = True
    cases = [default_case("case_001"), default_case("case_002")]
    path = write_config(tmp_path / "cb.yaml", skill_trees, cases=cases)
    runner = CrossBenchRunner(load_config(path), client_factory=gateway_factory, log=None)
    outcome = runner.run()
    assert outcome.summary["complete"] is False
    assert outcome.summary["counts"] == {"total": 6, "ok": 4, "error": 2}
    assert outcome.lanes["robotwin"].lane_error is not None
    assert "policy" in outcome.lanes["robotwin"].lane_error
    assert fake_gateways["robotwin"].run_calls == []
    assert len(fake_gateways["robodojo"].run_calls) == 2
    assert len(fake_gateways["libero"].run_calls) == 2


def test_case_timeout_requests_stop_and_keeps_stopped_result(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    fake_gateways["robodojo"]._run_complete_after_polls = 10**9
    path = write_config(tmp_path / "cb.yaml", skill_trees, run={"case_timeout_s": 0.05})
    runner = CrossBenchRunner(load_config(path), client_factory=gateway_factory, log=None)
    outcome = runner.run()
    assert outcome.summary["complete"] is True
    robo_entry = [e for e in outcome.summary["results"] if e["benchmark"] == "robodojo"][0]
    assert robo_entry["timed_out"] is True
    assert robo_entry["batch_status"] == "stopped"
    raw = json.loads(
        (outcome.run_dir / robo_entry["raw_file"]).read_text(encoding="utf-8")
    )
    assert raw["timed_out"] is True
    assert raw["terminal_phase"] == "stopped"


def test_single_case_reaches_all_three_benchmarks_concurrently(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    barrier = threading.Barrier(3)
    for gw in fake_gateways.values():
        gw.run_barrier = barrier
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    runner = CrossBenchRunner(load_config(path), client_factory=gateway_factory, log=None)
    outcome = runner.run()
    assert outcome.summary["complete"] is True
    # 三条 benchmark lane 必须同时到达 run 调用，否则 Barrier 会 BrokenBarrierError
    assert barrier.n_waiting == 0
    for benchmark in ("robodojo", "robotwin", "libero"):
        assert len(fake_gateways[benchmark].run_calls) == 1


def test_case_filter_still_dispatches_to_three_benchmarks(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    cases = [default_case("case_001"), default_case("case_002")]
    cases[1]["robodojo"]["task_ids"] = [1]
    path = write_config(tmp_path / "cb.yaml", skill_trees, cases=cases)
    runner = CrossBenchRunner(load_config(path), client_factory=gateway_factory, log=None)
    outcome = runner.run(case_ids=["case_002"])
    assert outcome.summary["counts"] == {"total": 3, "ok": 3, "error": 0}
    for benchmark in ("robodojo", "robotwin", "libero"):
        assert len(fake_gateways[benchmark].run_calls) == 1
    assert fake_gateways["robodojo"].run_calls[0]["task_ids"] == [1]


def test_dispatch_only_bound_pairs(tmp_path, skill_trees, gateway_factory, fake_gateways):
    first = default_case("pair")
    del first["robodojo"]
    second = {"id": "single", "libero": first["libero"]}
    path = write_config(tmp_path / "cb.yaml", skill_trees, cases=[first, second])
    runner = CrossBenchRunner(load_config(path), client_factory=gateway_factory)
    assert set(runner.plan(["single"])["benchmarks"]) == {"libero"}
    outcome = runner.run()
    assert outcome.summary["complete"]
    assert outcome.summary["counts"] == {"total": 3, "ok": 3, "error": 0}
    groups = outcome.summary["by_case"]
    assert set(groups["single"]) == {"libero"}
    assert set(groups["pair"]) == {"libero", "robotwin"}
    assert "success_rate" not in outcome.summary
    for entry in outcome.summary["results"]:
        assert groups[entry["case_id"]][entry["benchmark"]] == entry
    assert set(outcome.lanes) == {"libero", "robotwin"}
    assert not fake_gateways["robodojo"].run_calls
    assert len(fake_gateways["robotwin"].run_calls) == 1
    assert len(fake_gateways["libero"].run_calls) == 2
    assert not (outcome.run_dir / "cases/single/robotwin.json").exists()
