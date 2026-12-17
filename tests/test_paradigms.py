from __future__ import annotations

import pytest

from crossbench_eval.errors import ConfigError
from crossbench_eval.paradigms import (
    LIBERO_SUITES,
    build_describe_arguments,
    build_run_arguments,
    normalize_id_list,
    validate_binding_static,
)


def _caps(benchmark: str, suites: list[str] | None = None) -> dict:
    if benchmark == "robodojo":
        return {
            "benchmark": "robodojo",
            "suite": "put_bottles_into_dustbin",
            "tasks": [{"task_id": 0, "num_init_states": 50}, {"task_id": 1, "num_init_states": 20}],
            "defaults": {"num_runs": 1, "seed": 0, "max_steps": 700},
            "limits": {"max_total_episodes": 50, "max_max_steps": 2000},
        }
    if benchmark == "robotwin":
        return {
            "benchmark": "robotwin",
            "suite": "robotwin",
            "tasks": [{"task_id": 0, "num_init_states": 50}, {"task_id": 1, "num_init_states": 50}],
            "defaults": {"num_runs": 1, "seed": 0, "max_steps": 1800},
            "limits": {"max_total_episodes": 1000, "max_max_steps": 1800},
        }
    return {
        "benchmark": "libero",
        "suite": "libero_10",
        "suites": suites or list(LIBERO_SUITES),
        "tasks": [{"task_id": 0, "num_init_states": 50}, {"task_id": 1, "num_init_states": 50}],
        "defaults": {"num_runs": 1, "seed": 0, "max_steps": 520},
        "limits": {"max_total_episodes": 0, "max_max_steps": 1000},
    }


def test_normalize_id_list_forms() -> None:
    assert normalize_id_list(3, field="task_ids", benchmark="libero") == [3]
    assert normalize_id_list([0, 2], field="task_ids", benchmark="libero") == [0, 2]
    assert normalize_id_list("0-2,5", field="task_ids", benchmark="libero") == [0, 1, 2, 5]
    for bad in (None, [], "all", "", -1, [0, True], "2-1", ["x"]):
        with pytest.raises(ConfigError):
            normalize_id_list(bad, field="task_ids", benchmark="libero")


def test_robodojo_args_have_no_suite_and_reject_suite_switch() -> None:
    binding = {"task_ids": [0], "init_state_ids": [0], "suite": "put_bottles_into_dustbin"}
    args = build_run_arguments("robodojo", binding, caps=_caps("robodojo"))
    assert args == {
        "task_ids": [0],
        "init_state_ids": [0],
        "num_runs": 1,
        "max_steps": 700,
        "seed": 0,
    }
    assert "suite" not in args

    with pytest.raises(ConfigError, match="不能.*切换 suite"):
        build_run_arguments(
            "robodojo",
            {"task_ids": [0], "init_state_ids": [0], "suite": "other_task"},
            caps=_caps("robodojo"),
        )


def test_robodojo_limits() -> None:
    with pytest.raises(ConfigError, match="max_steps 上限"):
        build_run_arguments(
            "robodojo",
            {"task_ids": [0], "init_state_ids": [0], "max_steps": 2001},
            caps=_caps("robodojo"),
        )
    # 逐 task 校验 init_state 数：task 1 只有 20 个 init state
    with pytest.raises(ConfigError, match="init state"):
        build_run_arguments(
            "robodojo",
            {"task_ids": [1], "init_state_ids": [25]},
            caps=_caps("robodojo"),
        )
    # max_total_episodes=50
    with pytest.raises(ConfigError, match="max_total_episodes"):
        build_run_arguments(
            "robodojo",
            {"task_ids": [0], "init_state_ids": "0-49", "num_runs": 2},
            caps=_caps("robodojo"),
        )


def test_robotwin_requires_suite_robotwin_and_bounded_runs() -> None:
    base = {"suite": "robotwin", "task_ids": [0], "init_state_ids": [0]}
    args = build_run_arguments("robotwin", base, caps=_caps("robotwin"))
    assert args == {
        "suite": "robotwin",
        "task_ids": [0],
        "init_state_ids": [0],
        "num_runs": 1,
        "max_steps": 1800,
        "seed": 0,
    }
    with pytest.raises(ConfigError, match="必须显式给出 suite"):
        validate_binding_static("robotwin", {"task_ids": [0], "init_state_ids": [0]})
    with pytest.raises(ConfigError, match="suite"):
        validate_binding_static("robotwin", {**base, "suite": "libero_10"})
    with pytest.raises(ConfigError, match="num_runs 上限为 1"):
        build_run_arguments("robotwin", {**base, "num_runs": 2}, caps=_caps("robotwin"))
    with pytest.raises(ConfigError, match="max_steps 上限"):
        build_run_arguments("robotwin", {**base, "max_steps": 1801}, caps=_caps("robotwin"))


def test_libero_optional_suite_and_whitelists() -> None:
    caps = _caps("libero")
    args = build_run_arguments(
        "libero", {"suite": "libero_spatial", "task_ids": [0], "init_state_ids": [0]}, caps=caps
    )
    assert args["suite"] == "libero_spatial"
    assert "suite" not in {}  # sanity

    # 省略 suite → 跟随 describe 给出的默认 suite
    args_default = build_run_arguments(
        "libero", {"task_ids": [0], "init_state_ids": [0]}, caps=caps
    )
    assert args_default["suite"] == "libero_10"

    with pytest.raises(ConfigError, match="suite"):
        validate_binding_static(
            "libero", {"suite": "nope", "task_ids": [0], "init_state_ids": [0]}
        )
    with pytest.raises(ConfigError, match="不在允许列表"):
        build_run_arguments(
            "libero",
            {"suite": "libero_object", "task_ids": [0], "init_state_ids": [0]},
            caps=_caps("libero", suites=["libero_10"]),
        )
    with pytest.raises(ConfigError, match="越界"):
        build_run_arguments(
            "libero", {"task_ids": [9], "init_state_ids": [0]}, caps=caps
        )


def test_describe_arguments_per_benchmark() -> None:
    assert build_describe_arguments(
        "libero", {"suite": "libero_goal", "task_ids": [0], "init_state_ids": [0]}
    ) == {"suite": "libero_goal"}
    assert build_describe_arguments(
        "libero", {"task_ids": [0], "init_state_ids": [0]}
    ) == {}
    assert build_describe_arguments(
        "robotwin", {"suite": "robotwin", "task_ids": [0], "init_state_ids": [0]}
    ) == {}
    assert build_describe_arguments(
        "robodojo", {"task_ids": [0], "init_state_ids": [0]}
    ) == {}


def test_explicit_ids_required() -> None:
    with pytest.raises(ConfigError, match="缺少必填 task_ids"):
        validate_binding_static("robodojo", {"init_state_ids": [0]})
    with pytest.raises(ConfigError, match="缺少必填 init_state_ids"):
        validate_binding_static("robodojo", {"task_ids": [0]})
    with pytest.raises(ConfigError, match="不支持的键"):
        validate_binding_static("robodojo", {"task_ids": [0], "init_state_ids": [0], "x": 1})


def test_offline_preview_caps_none() -> None:
    args = build_run_arguments(
        "robodojo",
        {"task_ids": "0-1", "init_state_ids": [0]},
        caps=None,
        defaults={"max_steps": 123},
    )
    assert args["task_ids"] == [0, 1]
    assert args["max_steps"] == 123
