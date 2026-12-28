from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
import yaml

from conftest import default_case, write_config
from crossbench_eval.config import load_config
from crossbench_eval.server import create_server


@contextmanager
def running_server(config, gateway_factory):
    logs: list[str] = []
    server = create_server(
        config, host="127.0.0.1", port=0, client_factory=gateway_factory, log=logs.append
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with httpx.Client(base_url=base, timeout=5.0) as client:
            yield client, logs
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _wait_run(client: httpx.Client, run_id: str, *, timeout_s: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        response = client.get(f"/v1/runs/{run_id}")
        assert response.status_code == 200
        data = response.json()["data"]
        if data["status"] != "running":
            return data
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} did not finish in {timeout_s}s")


def test_health_and_plan(tmp_path: Path, skill_trees: dict[str, Path], gateway_factory) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["ok"] is True
        assert body["data"]["status"] == "ok"
        assert [b["name"] for b in body["data"]["benchmarks"]] == ["robodojo", "robotwin", "libero"]
        assert body["data"]["configured_cases"] == ["case_001"]

        plan = client.get("/v1/plan", params={"case": "case_001"})
        assert plan.status_code == 200
        plan_data = plan.json()["data"]
        assert [c["case_id"] for c in plan_data["cases"]] == ["case_001"]
        assert set(plan_data["cases"][0]["benchmarks"]) == {"robodojo", "robotwin", "libero"}

        bad = client.get("/v1/plan", params={"case": "missing"})
        assert bad.status_code == 400
        assert bad.json()["error"]["type"] == "invalid_request"


def test_describe_returns_raw_capabilities(
    tmp_path: Path, skill_trees: dict[str, Path], gateway_factory
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        response = client.post("/v1/describe", json={})
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["robodojo"]["capabilities"]["benchmark"] == "robodojo"
        assert data["robotwin"]["capabilities"]["benchmark"] == "robotwin"
        assert data["libero"]["capabilities"]["benchmark"] == "libero"
        assert data["robodojo"]["gateway_url"] == "http://127.0.0.1:19011"


def test_one_http_call_runs_one_case_on_all_three_nodes(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        created = client.post("/v1/runs", json={"case_ids": ["case_001"]})
        assert created.status_code == 202
        created_data = created.json()["data"]
        assert created_data["status"] == "running"
        run_id = created_data["run_id"]

        snapshot = _wait_run(client, run_id)
        assert snapshot["status"] == "completed"
        assert snapshot["complete"] is True
        assert snapshot["counts"] == {"total": 3, "ok": 3, "error": 0}

        result = client.get(f"/v1/runs/{run_id}/result")
        assert result.status_code == 200
        result_data = result.json()["data"]
        assert result_data["status"] == "available"
        assert result_data["complete"] is True
        assert result_data["summary"]["counts"] == {"total": 3, "ok": 3, "error": 0}

        # 一次 HTTP 调用 → 三个评测节点都收到同一个 case 的 run
        for benchmark in ("robodojo", "robotwin", "libero"):
            gw = fake_gateways[benchmark]
            assert len(gw.run_calls) == 1, benchmark
            assert gw.run_calls[0]["task_ids"] == [0]
        assert "suite" not in fake_gateways["robodojo"].run_calls[0]
        assert fake_gateways["robotwin"].run_calls[0]["suite"] == "robotwin"
        assert fake_gateways["libero"].run_calls[0]["suite"] == "libero_10"

        listed = client.get("/v1/runs").json()["data"]["runs"]
        assert [r["run_id"] for r in listed] == [run_id]


def test_inline_case_in_request_body_runs_on_all_three_nodes(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees, cases=[default_case("case_cfg")])
    inline_case = {
        "id": "dynamic_001",
        "robodojo": {"task_ids": [1], "init_state_ids": [0]},
        "robotwin": {"suite": "robotwin", "task_ids": [1], "init_state_ids": [0]},
        "libero": {"suite": "libero_spatial", "task_ids": [1], "init_state_ids": [0]},
    }
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        created = client.post("/v1/runs", json={"cases": [inline_case]})
        assert created.status_code == 202
        run_id = created.json()["data"]["run_id"]
        snapshot = _wait_run(client, run_id)
        assert snapshot["status"] == "completed"
        assert snapshot["complete"] is True
        result = client.get(f"/v1/runs/{run_id}/result").json()["data"]
        assert result["summary"]["results"][0]["case_id"] == "dynamic_001"
        assert len(result["summary"]["results"]) == 3
        for benchmark in ("robodojo", "robotwin", "libero"):
            gw = fake_gateways[benchmark]
            assert len(gw.run_calls) == 1
            assert gw.run_calls[0]["task_ids"] == [1]
        assert fake_gateways["libero"].run_calls[0]["suite"] == "libero_spatial"
        # 动态 case 落了原始文件
        assert (Path(snapshot["run_dir"]) / "cases" / "dynamic_001" / "robodojo.json").is_file()


def test_inline_case_missing_benchmark_binding_is_400(
    tmp_path: Path, skill_trees: dict[str, Path], gateway_factory
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    bad_case = {"id": "bad_001"}
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        response = client.post("/v1/runs", json={"cases": [bad_case]})
        assert response.status_code == 400
        payload = response.json()
        assert payload["ok"] is False
        assert payload["error"]["type"] == "invalid_request"
        assert "缺少评测节点绑定" in payload["error"]["message"]


def test_bad_bodies_unknown_fields_and_unknown_runs(
    tmp_path: Path, skill_trees: dict[str, Path], gateway_factory
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        assert client.get("/v1/runs/nope").status_code == 404
        assert client.get("/v1/runs/nope/result").status_code == 404
        assert client.get("/v1/unknown").status_code == 404
        assert client.post("/v1/unknown", json={}).status_code == 404

        bad_json = client.post(
            "/v1/runs", content=b"not-json", headers={"Content-Type": "application/json"}
        )
        assert bad_json.status_code == 400
        assert bad_json.json()["error"]["type"] == "invalid_request"

        unknown_field = client.post("/v1/runs", json={"benchmark": "robodojo"})
        assert unknown_field.status_code == 400
        assert "不支持" in unknown_field.json()["error"]["message"]

        both = client.post(
            "/v1/runs", json={"case_ids": ["case_001"], "cases": [default_case()]}
        )
        assert both.status_code == 400


def test_failed_background_run_is_reported(
    tmp_path: Path, skill_trees: dict[str, Path], gateway_factory
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    blocker = tmp_path / "blocker"
    blocker.write_text("file", encoding="utf-8")
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        created = client.post(
            "/v1/runs", json={"case_ids": ["case_001"], "output_dir": str(blocker / "sub")}
        )
        assert created.status_code == 202
        run_id = created.json()["data"]["run_id"]
        snapshot = _wait_run(client, run_id)
        assert snapshot["status"] == "failed"
        assert snapshot["error"]
        result = client.get(f"/v1/runs/{run_id}/result")
        assert result.status_code == 500
        payload = result.json()
        assert payload["ok"] is False
        assert payload["error"]["type"] == "run_failed"


def _wait_invocation(client: httpx.Client, inv_id: str, *, timeout_s: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        response = client.get(f"/invocations/{inv_id}")
        assert response.status_code == 200
        data = response.json()["data"]
        if data["phase"] not in {"running", "stopping"}:
            return data
        time.sleep(0.02)
    raise AssertionError(f"invocation {inv_id} did not reach terminal phase in {timeout_s}s")


def test_paos_tool_api_describe_and_run_session(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        tools = client.get("/tools")
        assert tools.status_code == 200
        listed = tools.json()["data"]["tools"]
        assert [t["tool_id"] for t in listed] == [
            "crossbench.benchmark.describe",
            "crossbench.benchmark.run",
            "crossbench.evaluation.report",
        ]
        assert [t["semantics"] for t in listed] == ["query", "session", "query"]
        assert all(t["available"] is True for t in listed)

        spec = client.get("/tools/crossbench.benchmark.run").json()["data"]
        assert spec["endpoint_id"] == "benchmark.controller"
        assert spec["operation"] == "run"
        # skill 里的短 tool_id 别名同样可解析
        alias = client.get("/tools/benchmark.run").json()["data"]
        assert alias["tool_id"] == "crossbench.benchmark.run"

        context = client.get("/tools/crossbench.benchmark.describe/context").json()["data"]
        assert context["ready"] is True
        assert context["binding_error"] is None
        assert [b["name"] for b in context["benchmarks"]] == ["robodojo", "robotwin", "libero"]

        described = client.post(
            "/tools/benchmark.controller/describe:invoke", json={"arguments": {}}
        )
        assert described.status_code == 200
        described_data = described.json()["data"]
        assert described_data["endpoint_id"] == "benchmark.controller"
        report = described_data["response"]
        assert set(report["benchmarks"]) == {"robodojo", "robotwin", "libero"}
        for benchmark in ("robodojo", "robotwin", "libero"):
            entry = report["benchmarks"][benchmark]
            assert entry["capabilities"]["benchmark"] == benchmark
            assert entry["profile"] == "smolvla"
            assert entry["mode"] == "policy_session"
            assert entry["skill"]["profile"] == "smolvla"
            assert entry["skill"]["describe_tool"].endswith(".benchmark.describe")
            assert entry["skill"]["run_tool"].endswith(".benchmark.run")
        # describe 只读能力，不启动任何评测
        for gw in fake_gateways.values():
            assert gw.run_calls == []
            assert gw.policy_starts == 0

        started = client.post("/tools/crossbench.benchmark.run:invoke", json={"arguments": {}})
        assert started.status_code == 202
        invocation_id = started.json()["data"]["invocation_id"]
        assert invocation_id

        phase = _wait_invocation(client, invocation_id)
        assert phase["phase"] == "completed"
        assert phase["result"]["status"] == "succeeded"

        result = client.get(f"/invocations/{invocation_id}/result")
        assert result.status_code == 200
        result_data = result.json()["data"]
        assert result_data["status"] == "available"
        assert result_data["result"]["status"] == "succeeded"
        outputs = result_data["result"]["outputs"]
        assert outputs["status"] == "succeeded"
        assert outputs["complete"] is True
        assert outputs["counts"] == {"total": 3, "ok": 3, "error": 0}
        assert len(outputs["summary"]["results"]) == 3
        run_dir = Path(outputs["run_dir"])
        on_disk = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
        assert on_disk == outputs["summary"]
        group = on_disk["by_case"]["case_001"]
        assert set(group) == {"robodojo", "robotwin", "libero"}
        for entry in group.values():
            raw = json.loads((run_dir / entry["raw_file"]).read_text(encoding="utf-8"))
            native = raw["terminal_result"]["result"]["outputs"]
            assert entry["batch_run_id"] == native["run_id"]
            assert entry["success_rate"] == native["success_rate"]
            assert entry["result_file"] == native["result_file"]
        assert (run_dir / "cases" / "case_001" / "robodojo.json").is_file()
        for benchmark in ("robodojo", "robotwin", "libero"):
            if benchmark == "libero":
                # 第一次 run 之前已经因为 describe 缓存过 libero_10 能力快照
                pass
            assert len(fake_gateways[benchmark].run_calls) == 1
        assert fake_gateways["robotwin"].run_calls[0]["suite"] == "robotwin"
        assert fake_gateways["libero"].run_calls[0]["suite"] == "libero_10"


def test_paos_tool_api_profiles_override_and_aliases(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        described = client.post(
            "/tools/benchmark.controller/describe:invoke",
            json={"arguments": {"profiles": {"libero": "vlm"}}},
        )
        assert described.status_code == 200
        libero = described.json()["data"]["response"]["benchmarks"]["libero"]
        assert libero["profile"] == "vlm"
        assert libero["mode"] == "resident_vlm"
        assert "error" not in libero

        started = client.post(
            "/tools/benchmark.run:invoke",
            json={"arguments": {"profiles": {"libero": "vlm"}}},
        )
        assert started.status_code == 202
        invocation_id = started.json()["data"]["invocation_id"]
        phase = _wait_invocation(client, invocation_id)
        assert phase["phase"] == "completed"
        # libero 常驻 vlm profile 没有 policy session；另外两个仍是标准三工具
        assert fake_gateways["libero"].policy_starts == 0
        assert fake_gateways["robodojo"].policy_starts == 1
        assert fake_gateways["robotwin"].policy_starts == 1
        assert len(fake_gateways["libero"].run_calls) == 1

        bad_profile = client.post(
            "/tools/crossbench.benchmark.run:invoke",
            json={"arguments": {"profiles": {"unknown": "x"}}},
        )
        assert bad_profile.status_code == 400
        assert bad_profile.json()["error"]["type"] == "invalid_request"

        bad_tool = client.get("/tools/nope.tool")
        assert bad_tool.status_code == 404
        assert client.get("/tools/nope.tool/context").status_code == 404
        assert client.post("/tools/nope.tool:invoke", json={}).status_code == 404
        assert client.get("/invocations/does-not-exist").status_code == 404
        assert client.get("/invocations/does-not-exist/result").status_code == 404
        assert client.post("/invocations/does-not-exist/stop").status_code == 404


def test_paos_tool_api_stop_running_session(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    for gw in fake_gateways.values():
        gw._run_complete_after_polls = 10**9
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        started = client.post("/tools/crossbench.benchmark.run:invoke", json={"arguments": {}})
        assert started.status_code == 202
        invocation_id = started.json()["data"]["invocation_id"]

        # 等到三个节点都收到 run 请求，run 处于进行中
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if all(len(gw.run_calls) == 1 for gw in fake_gateways.values()):
                break
            time.sleep(0.02)
        assert all(len(gw.run_calls) == 1 for gw in fake_gateways.values())

        running = client.get(f"/invocations/{invocation_id}")
        assert running.status_code == 200
        assert running.json()["data"]["phase"] == "running"
        pending = client.get(f"/invocations/{invocation_id}/result")
        assert pending.status_code == 202
        assert pending.json()["data"]["status"] == "pending"

        stopped = client.post(f"/invocations/{invocation_id}/stop")
        assert stopped.status_code == 202
        assert stopped.json()["data"]["stop_status"] == "accepted"

        phase = _wait_invocation(client, invocation_id)
        assert phase["phase"] == "stopped"
        assert phase["result"]["status"] == "stopped"

        result = client.get(f"/invocations/{invocation_id}/result")
        assert result.status_code == 200
        result_data = result.json()["data"]
        assert result_data["status"] == "available"
        assert result_data["result"]["status"] == "stopped"
        assert result_data["result"]["outputs"]["status"] == "stopped"

        outputs = result_data["result"]["outputs"]
        for entry in outputs["summary"]["results"]:
            assert entry["timed_out"] is False
            raw = json.loads((Path(outputs["run_dir"]) / entry["raw_file"]).read_text(encoding="utf-8"))
            assert raw["timed_out"] is False

        # 已终态后再 stop 返回 terminal
        again = client.post(f"/invocations/{invocation_id}/stop")
        assert again.status_code == 202
        assert again.json()["data"]["stop_status"] == "terminal"


def test_http_only_configured_platforms(tmp_path, skill_trees, fake_gateways, gateway_factory):
    pair = default_case("pair")
    del pair["robodojo"]
    path = write_config(tmp_path / "cb.yaml", skill_trees, cases=[pair])
    raw = yaml.safe_load(path.read_text())
    del raw["benchmarks"]["robodojo"]
    path.write_text(yaml.safe_dump(raw))
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        assert set(client.post("/v1/describe", json={}).json()["data"]) == {"libero", "robotwin"}
        for body in ({"cases": [default_case()]}, {"profiles": {"robodojo": "vlm"}}):
            assert client.post("/v1/runs", json=body).status_code == 400
        created = client.post("/v1/runs", json={"cases": [pair]})
        assert created.status_code == 202
        result = _wait_run(client, created.json()["data"]["run_id"])
        assert result["counts"] == {"total": 2, "ok": 2, "error": 0}
        assert not fake_gateways["robodojo"].run_calls


def test_failed_dispatch_keeps_other_platform_results(tmp_path, skill_trees, fake_gateways, gateway_factory):
    fake_gateways["robotwin"].fail_describe = True
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        started = client.post("/tools/crossbench.benchmark.run:invoke", json={"arguments": {}})
        inv_id = started.json()["data"]["invocation_id"]
        assert _wait_invocation(client, inv_id)["phase"] == "failed"
        result = client.get(f"/invocations/{inv_id}/result").json()["data"]["result"]
        assert result["status"] == "failed"
        summary = result["outputs"]["summary"]
        assert summary["complete"] is False
        group = summary["by_case"]["case_001"]
        assert group["robotwin"]["status"] == "error"
        assert group["robotwin"]["success_rate"] is None
        assert group["libero"]["success_rate"] == 1.0
        assert group["robodojo"]["batch_status"] == "succeeded"


def test_invalid_outputs_fail_dispatch_but_keep_raw_and_peers(
    tmp_path, skill_trees, fake_gateways, gateway_factory, monkeypatch
):
    gateway = fake_gateways["libero"]
    handle = gateway.handle

    def malformed(request):
        response = handle(request)
        if request.url.path.endswith("/result") and response.status_code == 200:
            payload = response.json()
            payload["data"]["result"]["outputs"] = {}
            return httpx.Response(200, json=payload)
        return response

    monkeypatch.setattr(gateway, "handle", malformed)
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        started = client.post("/tools/crossbench.benchmark.run:invoke", json={"arguments": {}})
        inv_id = started.json()["data"]["invocation_id"]
        assert _wait_invocation(client, inv_id)["phase"] == "failed"
        result = client.get(f"/invocations/{inv_id}/result").json()["data"]["result"]
        assert result["status"] == "failed"
        outputs = result["outputs"]
        assert outputs["counts"] == {"total": 3, "ok": 2, "error": 1}
        group = outputs["summary"]["by_case"]["case_001"]
        assert group["libero"]["status"] == "error"
        assert "success_rate" in group["libero"]["error"]
        assert group["robotwin"]["success_rate"] == 1.0
        raw_path = Path(outputs["run_dir"]) / group["libero"]["raw_file"]
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        assert raw["terminal_result"]["result"]["outputs"] == {}


EVAL_OBSERVATIONS = [
    {"target": "B1", "role": "cold", "t": 0.0, "success_rate": 0.0},
    {"target": "B1", "role": "cold", "t": 1.0, "success_rate": 0.25},
    {"target": "B1", "role": "matched", "source": "A1", "t": 0.0, "success_rate": 0.15},
    {"target": "B1", "role": "matched", "source": "A1", "t": 1.0, "success_rate": 0.55},
]


def test_evaluation_report_tool_and_http_evaluate(
    tmp_path: Path, skill_trees: dict[str, Path], gateway_factory
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        spec = client.get("/tools/crossbench.evaluation.report").json()["data"]
        assert spec["endpoint_id"] == "evaluation.controller"
        assert spec["operation"] == "report"
        assert spec["semantics"] == "query"
        alias_spec = client.get("/tools/evaluation.report").json()["data"]
        assert alias_spec["tool_id"] == "crossbench.evaluation.report"

        response = client.post(
            "/tools/evaluation.controller/report:invoke",
            json={"arguments": {"observations": EVAL_OBSERVATIONS, "design": {"thresholds": [0.5]}}},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["endpoint_id"] == "evaluation.controller"
        assert data["operation"] == "report"
        report = data["response"]
        assert report["overall"]["pair_count"] == 1
        pair = report["pairs"][0]
        assert pair["delta_auc"] == pytest.approx(0.225)
        assert pair["ztg"] == pytest.approx(0.15)
        assert pair["fpg"] == pytest.approx(0.3)
        assert pair["ltg"] is None

        via_tool = client.post(
            "/tools/evaluation.report:invoke",
            json={"arguments": {"observations": EVAL_OBSERVATIONS}},
        )
        assert via_tool.status_code == 200
        tool_data = via_tool.json()["data"]
        assert tool_data["tool_id"] == "crossbench.evaluation.report"
        assert tool_data["result"]["status"] == "succeeded"
        assert tool_data["result"]["outputs"]["overall"]["pair_count"] == 1

        via_http = client.post("/v1/evaluate", json={"observations": EVAL_OBSERVATIONS})
        assert via_http.status_code == 200
        assert via_http.json()["data"]["pairs"][0]["delta_auc"] == pytest.approx(0.225)

        assert client.post("/v1/evaluate", json={}).status_code == 400
        assert client.post("/v1/evaluate", json={"bad": 1}).status_code == 400
        assert client.post(
            "/v1/evaluate", json={"observations": [{"target": "B1"}]}
        ).status_code == 400
        assert client.get("/v1/evaluations/nope/report").status_code == 404
        unknown_endpoint = client.post(
            "/tools/unknown.controller/report:invoke", json={"arguments": {}}
        )
        assert unknown_endpoint.status_code == 404
        unknown_operation = client.post(
            "/tools/evaluation.controller/describe:invoke", json={"arguments": {}}
        )
        assert unknown_operation.status_code == 404


def test_evaluation_recording_via_run_arguments_and_study_report(
    tmp_path: Path,
    skill_trees: dict[str, Path],
    fake_gateways: dict,
    gateway_factory,
) -> None:
    path = write_config(tmp_path / "cb.yaml", skill_trees)
    with running_server(load_config(path), gateway_factory) as (client, _logs):
        bad = client.post(
            "/v1/runs",
            json={"evaluation": {"study_id": "exp1", "points": []}},
        )
        assert bad.status_code == 400
        for gateway in fake_gateways.values():
            assert gateway.run_calls == []

        def run_point(rate: float, role: str, t: float, source: str | None = None) -> dict:
            for gateway in fake_gateways.values():
                gateway.success_rate = rate
            point = {"target": "case_001", "role": role, "t": t}
            if source is not None:
                point["source"] = source
            started = client.post(
                "/tools/crossbench.benchmark.run:invoke",
                json={"arguments": {"evaluation": {"study_id": "exp1", "points": [point]}}},
            )
            assert started.status_code == 202
            inv_id = started.json()["data"]["invocation_id"]
            phase = _wait_invocation(client, inv_id)
            assert phase["phase"] == "completed"
            result = client.get(f"/invocations/{inv_id}/result").json()["data"]["result"]
            assert result["status"] == "succeeded"
            evaluation = result["outputs"]["summary"]["evaluation"]
            assert evaluation["study_id"] == "exp1"
            assert evaluation["recorded_count"] == 3
            assert evaluation["skipped_count"] == 0
            return result["outputs"]

        run_point(0.0, "cold", 0)
        run_point(0.2, "cold", 1)
        run_point(0.1, "matched", 0, source="A1")
        run_point(0.5, "matched", 1, source="A1")

        report_response = client.get("/v1/evaluations/exp1/report")
        assert report_response.status_code == 200
        report = report_response.json()["data"]
        assert report["observation_count"] == 12
        assert len(report["pairs"]) == 3
        for pair in report["pairs"]:
            assert pair["delta_auc"] == pytest.approx(0.2)
        assert report["overall"]["metrics"]["delta_auc"]["mean"] == pytest.approx(0.2)
        assert set(report["overall"]["by_benchmark"]) == {"robodojo", "robotwin", "libero"}

        # 同一個 report 也可通过工具调用读取已落盘的台账
        via_tool = client.post(
            "/tools/crossbench.evaluation.report:invoke",
            json={"arguments": {"study_id": "exp1"}},
        )
        assert via_tool.status_code == 200
        tool_report = via_tool.json()["data"]["response"]
        assert tool_report["overall"]["pair_count"] == 3

        # /v1/runs 同样接受 evaluation 字段：补充两条错配分支观测
        for rate, t in ((0.0, 0), (0.0, 1)):
            for gateway in fake_gateways.values():
                gateway.success_rate = rate
            started = client.post(
                "/v1/runs",
                json={
                    "evaluation": {
                        "study_id": "exp1",
                        "points": [
                            {
                                "target": "case_001",
                                "role": "mismatch",
                                "source": "C1",
                                "t": t,
                            }
                        ],
                    }
                },
            )
            assert started.status_code == 202
            snapshot = _wait_run(client, started.json()["data"]["run_id"])
            assert snapshot["status"] == "completed"
        updated = client.get("/v1/evaluations/exp1/report").json()["data"]
        assert updated["observation_count"] == 18
        assert all(pair["ltg"] is not None for pair in updated["pairs"])
        for pair in updated["pairs"]:
            # ΔAUC_C = mean(0, -0.2) = -0.1，LTG = 0.2 - (-0.1) = 0.3
            assert pair["ltg"] == pytest.approx(0.3)
