from __future__ import annotations

from pathlib import Path

import pytest

from crossbench_eval.errors import SkillInfoError, UnsupportedParadigmError
from crossbench_eval.skills import load_skill_flow


@pytest.mark.parametrize(
    ("benchmark", "prefix", "port"),
    [
        ("robodojo", "robodojo", 19011),
        ("robotwin", "robotwin", 19132),
        ("libero", "libero", 19003),
    ],
)
def test_standard_profile_reads_three_tool_flow(
    skill_trees: dict[str, Path], benchmark: str, prefix: str, port: int
) -> None:
    flow = load_skill_flow(benchmark, skill_root=skill_trees[benchmark], profile="smolvla")
    assert flow.describe_tool == f"{prefix}.benchmark.describe"
    assert flow.run_tool == f"{prefix}.benchmark.run"
    assert flow.policy_tool == f"{prefix}.policy"
    assert flow.mode == "policy_session"
    assert flow.gateway_url == f"http://127.0.0.1:{port}"
    assert "policy" in flow.dataflow_nodes
    assert flow.skill_version == "0.4.99-test"


@pytest.mark.parametrize("benchmark", ["robodojo", "robotwin", "libero"])
def test_vlm_profile_reads_two_tool_flow_without_policy(
    skill_trees: dict[str, Path], benchmark: str
) -> None:
    flow = load_skill_flow(benchmark, skill_root=skill_trees[benchmark], profile="vlm")
    assert flow.policy_tool is None
    assert flow.mode == "resident_vlm"
    assert "operator-vlm-action-policy" in flow.dataflow_nodes


def test_unsupported_checkpoint_tool_surface_rejected(skill_trees: dict[str, Path]) -> None:
    with pytest.raises(UnsupportedParadigmError, match="vla.set_mode"):
        load_skill_flow("libero", skill_root=skill_trees["libero"], profile="vlm_act")


def test_wrong_benchmark_artifact_rejected(skill_trees: dict[str, Path]) -> None:
    with pytest.raises(SkillInfoError, match="skill 名"):
        load_skill_flow("robodojo", skill_root=skill_trees["libero"], profile="smolvla")


def test_missing_profile_rejected(skill_trees: dict[str, Path]) -> None:
    with pytest.raises(SkillInfoError, match="没有 profile"):
        load_skill_flow("libero", skill_root=skill_trees["libero"], profile="does_not_exist")


def test_gateway_url_override(skill_trees: dict[str, Path]) -> None:
    flow = load_skill_flow(
        "robotwin",
        skill_root=skill_trees["robotwin"],
        profile="smolvla",
        gateway_url="http://10.0.0.5:19999/",
    )
    assert flow.gateway_url == "http://10.0.0.5:19999"


def _real_artifact_path(benchmark: str) -> Path | None:
    root = Path(__file__).resolve().parents[2]
    mapping = {
        "robodojo": root / "robodojo-0.4.14.tar" / "robodojo-0.4.14",
        "robotwin": root / "robotwin-benchmark-0.4.16.tar" / "robotwin-benchmark-0.4.16",
        "libero": root / "libero-0.5.16.tar" / "libero-0.5.16",
    }
    path = mapping[benchmark]
    return path if path.is_dir() else None


def test_real_artifacts_flow_metadata() -> None:
    expected = {"robodojo": 19011, "robotwin": 19132, "libero": 19003}
    for benchmark, port in expected.items():
        root = _real_artifact_path(benchmark)
        if root is None:
            pytest.skip(f"本地没有 {benchmark} 制品目录")
        flow = load_skill_flow(benchmark, skill_root=root, profile="smolvla")
        assert flow.gateway_url == f"http://127.0.0.1:{port}"
        assert flow.describe_tool == f"{benchmark}.benchmark.describe"
        assert flow.run_tool == f"{benchmark}.benchmark.run"
        assert flow.policy_tool == f"{benchmark}.policy"

        vlm = load_skill_flow(benchmark, skill_root=root, profile="vlm")
        assert vlm.policy_tool is None
        assert vlm.mode == "resident_vlm"

    libero_root = _real_artifact_path("libero")
    if libero_root is not None:
        with pytest.raises(UnsupportedParadigmError):
            load_skill_flow("libero", skill_root=libero_root, profile="vlm_smolvla")
