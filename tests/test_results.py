import pytest

from crossbench_eval.results import summary_entry


@pytest.mark.parametrize(
    "status,completed,rate,reason",
    [
        ("succeeded", 2, 0.0, None),
        ("partial", 1, 1.0, "only one episode completed"),
        ("stopped", 0, 0.0, "stopped by client"),
        ("failed", 0, None, "simulator unavailable"),
    ],
)
def test_native_batch_is_distinct_from_dispatch(status, completed, rate, reason):
    outputs = {
        "run_id": "platform-123",
        "status": status,
        "completed_episodes": completed,
        "total_episodes": 2,
        "success_rate": rate,
        "result_file": "/remote/native.json",
        "failure_summary": reason,
    }
    record = {
        "run_id": "crossbench-456",
        "raw_file": "cases/case_001/libero.json",
        "terminal_result": {"result": {"outputs": outputs}},
    }
    entry = summary_entry("case_001", "libero", record)
    assert entry["status"] == "ok"
    assert entry["batch_run_id"] == "platform-123"
    assert entry["batch_status"] == status
    assert entry["raw_file"] == record["raw_file"]
    for key in ("completed_episodes", "total_episodes", "success_rate", "result_file", "failure_summary"):
        assert entry[key] == outputs[key]


@pytest.fixture
def valid_outputs():
    return {
        "run_id": "batch-1", "status": "succeeded",
        "completed_episodes": 1, "total_episodes": 1,
        "success_rate": 0.0, "result_file": None, "failure_summary": None,
    }


def _entry(outputs):
    terminal = {"result": {"outputs": outputs}}
    return summary_entry("case_001", "libero", {"terminal_result": terminal})


@pytest.mark.parametrize("key", [
    "run_id", "status", "completed_episodes", "total_episodes",
    "success_rate", "result_file", "failure_summary",
])
def test_missing_field_differs_from_null(valid_outputs, key):
    assert _entry(valid_outputs)["status"] == "ok"
    del valid_outputs[key]
    entry = _entry(valid_outputs)
    assert entry["status"] == "error"
    assert key in entry["error"]


@pytest.mark.parametrize("key,value", [
    ("run_id", " "), ("status", "completed"), ("status", []),
    ("completed_episodes", -1), ("completed_episodes", 2), ("completed_episodes", False),
    ("total_episodes", 0), ("total_episodes", 1.5), ("total_episodes", True),
    ("success_rate", 1.7), ("success_rate", -0.1), ("success_rate", True),
    ("success_rate", "0.8"), ("success_rate", float("nan")),
    ("failure_summary", {}), ("result_file", 123),
])
def test_invalid_field_not_published_as_valid(valid_outputs, key, value):
    valid_outputs[key] = value
    entry = _entry(valid_outputs)
    assert entry["status"] == "error"
    assert key in entry["error"]
    field = {"run_id": "batch_run_id", "status": "batch_status"}.get(key, key)
    assert entry[field] is None
    assert valid_outputs[key] is value


@pytest.mark.parametrize("terminal", [None, {}, {"result": {"status": "failed"}},
                                     {"result": {"outputs": []}}, {"result": {"outputs": {}}}])
def test_missing_or_malformed_result(terminal):
    record = {"terminal_result": terminal}
    assert summary_entry("c", "libero", record)["status"] == "error"
    record["error"] = "gateway offline"
    assert summary_entry("c", "libero", record)["error"] == "gateway offline"
