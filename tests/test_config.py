from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from conftest import default_case, write_config
from crossbench_eval.config import load_config
from crossbench_eval.errors import ConfigError


def _raw_config(path: Path, skill_trees: dict[str, Path]) -> dict:
    from conftest import write_config as _write

    _write(path, skill_trees)
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_load_valid_config_normalizes_bindings(tmp_path: Path, skill_trees: dict[str, Path]) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    config = load_config(path)
    assert set(config.benchmarks) == {"robodojo", "robotwin", "libero"}
    assert config.benchmarks["robodojo"].profile == "smolvla"
    assert len(config.cases) == 1
    binding = config.cases[0].bindings["robodojo"]
    assert binding["task_ids"] == [0]
    assert binding["init_state_ids"] == [0]


def test_every_case_must_bind_all_three_benchmarks(
    tmp_path: Path, skill_trees: dict[str, Path]
) -> None:
    bad = default_case()
    del bad["libero"]
    path = write_config(tmp_path / "cb.yaml", skill_trees, cases=[bad])
    with pytest.raises(ConfigError, match="缺少评测节点绑定"):
        load_config(path)


def test_case_missing_task_ids_rejected(tmp_path: Path, skill_trees: dict[str, Path]) -> None:
    bad = default_case()
    bad["robodojo"] = {"init_state_ids": [0]}
    path = write_config(tmp_path / "cb.yaml", skill_trees, cases=[bad])
    with pytest.raises(ConfigError, match="缺少必填 task_ids"):
        load_config(path)


def test_duplicate_case_ids_and_unknown_keys(tmp_path: Path, skill_trees: dict[str, Path]) -> None:
    path = write_config(
        tmp_path / "cb.yaml", skill_trees, cases=[default_case(), default_case()]
    )
    with pytest.raises(ConfigError, match="重复"):
        load_config(path)

    case = default_case()
    case["extra"] = 1
    path = write_config(tmp_path / "cb2.yaml", skill_trees, cases=[case])
    with pytest.raises(ConfigError, match="不支持的键"):
        load_config(path)


def test_missing_benchmark_section_and_unknown_benchmark(
    tmp_path: Path, skill_trees: dict[str, Path]
) -> None:
    raw = _raw_config(tmp_path / "cb.yaml", skill_trees)
    del raw["benchmarks"]["robotwin"]
    (tmp_path / "cb.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ConfigError, match="缺少节点配置"):
        load_config(tmp_path / "cb.yaml")

    raw = _raw_config(tmp_path / "cb2.yaml", skill_trees)
    raw["benchmarks"]["extra"] = raw["benchmarks"]["libero"]
    (tmp_path / "cb2.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ConfigError, match="未知节点"):
        load_config(tmp_path / "cb2.yaml")


def test_skill_root_must_exist(tmp_path: Path, skill_trees: dict[str, Path]) -> None:
    raw = _raw_config(tmp_path / "cb.yaml", skill_trees)
    raw["benchmarks"]["libero"]["skill_root"] = str(tmp_path / "missing")
    (tmp_path / "cb.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ConfigError, match="skill_root 目录不存在"):
        load_config(tmp_path / "cb.yaml")


def test_unknown_run_option_rejected(tmp_path: Path, skill_trees: dict[str, Path]) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees, run={"nope": 1})
    with pytest.raises(ConfigError, match="run 含不支持的键"):
        load_config(path)


def test_relative_skill_root_resolves_from_config_directory(
    tmp_path: Path, skill_trees: dict[str, Path]
) -> None:
    project = tmp_path / "somewhere" / "project"
    project.mkdir(parents=True)
    for benchmark, root in skill_trees.items():
        target = project / "skills" / root.name
        target.mkdir(parents=True)
        for item in root.rglob("*"):
            if item.is_file():
                dest = target / item.relative_to(root)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(item.read_bytes())
    raw = {
        "schema_version": "0.1",
        "benchmarks": {
            benchmark: {
                "skill_root": f"skills/{skill_trees[benchmark].name}",
                "profile": "smolvla",
                "defaults": {"num_runs": 1, "max_steps": 100, "seed": 0},
            }
            for benchmark in ("robodojo", "robotwin", "libero")
        },
        "run": {"output_dir": "runs/out"},
        "cases": [default_case()],
    }
    config_path = project / "config.yaml"
    import yaml

    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    loaded = load_config(config_path)
    for benchmark, root in skill_trees.items():
        assert loaded.benchmarks[benchmark].skill_root == (project / "skills" / root.name).resolve()
    assert loaded.run.output_dir == (project / "runs/out").resolve()
