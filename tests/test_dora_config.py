"""Dora ``dora:`` 配置与 gateway / 示例数据流的一致性测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from crossbench_eval.cli import main as cli_main
from crossbench_eval.dora.config import (
    DEFAULT_CONFIG,
    DoraNodeConfig,
    InputsConfig,
    OperationConfig,
    build_operations,
)
from crossbench_eval.dora.main import check_config, main
from crossbench_eval.errors import ConfigError
from crossbench_eval.server import TOOL_SPECS

ROOT = Path(__file__).resolve().parents[1]


def test_default_config_loads_and_check_config(capsys):
    assert DEFAULT_CONFIG == ROOT / "configs" / "crossbench.yaml"
    config = DoraNodeConfig.load()
    assert config.endpoint_id == "crossbench.controller"
    assert config.core_config == DEFAULT_CONFIG.resolve()
    assert config.inputs == InputsConfig(tick="tick", tool_in="tool_in")
    assert config.outputs.tool_out == "tool_out"
    assert config.operations["describe"].max_concurrency == 4
    assert config.operations["run"].max_concurrency == 1
    assert config.operations["report"].max_concurrency == 4
    assert config.operations["run"].semantics == "session"
    assert config.operations["run"].stoppable is True
    assert config.operations["run"].status_supported is True
    assert config.operations["describe"].semantics == "query"
    assert config.operations["describe"].stoppable is False
    assert config.operations["describe"].status_supported is False
    assert config.runtime.registration_interval_ms == 1000
    assert "endpoint=crossbench.controller" in config.summary()

    payload = check_config(config)
    assert payload["valid"] is True
    assert payload["core_config_valid"] is True
    assert payload["endpoint_id"] == "crossbench.controller"
    assert payload["tool_protocol"] == "forge.tool.endpoint/v1alpha1"
    assert [op["name"] for op in payload["operations"]] == ["describe", "run", "report"]
    assert payload["operations"][1]["semantics"] == "session"
    assert list(payload["benchmarks"]) == ["robodojo", "robotwin", "libero"]
    assert payload["cases"] == ["case_001", "case_002"]
    assert isinstance(payload["warnings"], list)

    assert main(["--config", str(DEFAULT_CONFIG), "--check-config"]) == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["valid"] is True

    # 既有 CLI 入口：python -m crossbench_eval dora --check-config（无 --config 走到默认路径）
    assert cli_main(["dora", "--config", str(DEFAULT_CONFIG), "--check-config"]) == 0
    assert json.loads(capsys.readouterr().out)["endpoint_id"] == "crossbench.controller"


def test_core_config_loader_ignores_dora_section():
    from crossbench_eval.config import load_config

    core = load_config(DEFAULT_CONFIG, check_skill_roots=False)
    assert set(core.benchmarks) == {"robodojo", "robotwin", "libero"}
    # configs/crossbench.yaml 中 skill_root 相对 configs/ → 仓库根目录 skills/
    assert core.benchmarks["robodojo"].skill_root == (ROOT / "skills" / "robodojo-0.4.14").resolve()


def test_gateway_and_dataflow_match_dora_config():
    config = DoraNodeConfig.load()
    gateway = yaml.safe_load((ROOT / "configs" / "gateway.yaml").read_text(encoding="utf-8"))
    tools = gateway["tools"]
    assert tools["enabled"] is True
    assert tools["lease_ttl_ms"] > config.runtime.registration_interval_ms
    assert tools["request_input_id"] == "tool_request"
    assert tools["response_output_id"] == "tool_response"

    specs = {spec["tool_id"]: spec for spec in tools["specs"]}
    assert set(specs) == set(TOOL_SPECS)
    for tool_id, spec in specs.items():
        server_spec = TOOL_SPECS[tool_id]
        assert spec["endpoint_id"] == config.endpoint_id
        assert spec["operation"] == server_spec["operation"]
        assert spec["semantics"] == server_spec["semantics"]
        assert spec["implementation_id"] == server_spec["implementation_id"]
    run_schema = specs["crossbench.benchmark.run"]["input_schema"]
    assert "evaluation" in run_schema["properties"]
    assert "evaluation" in TOOL_SPECS["crossbench.benchmark.run"]["input_schema"]["properties"]

    providers = tools["providers"]
    assert len(providers) == 1
    provider = providers[0]
    assert provider["endpoint_id"] == config.endpoint_id
    assert provider["input_id"] == "crossbench_tool_in"
    assert provider["output_id"] == "crossbench_tool_out"

    dataflow = yaml.safe_load((ROOT / "examples" / "dora_dataflow.yaml").read_text(encoding="utf-8"))
    nodes = {node["id"]: node for node in dataflow["nodes"]}
    assert set(nodes) == {"gateway", "crossbench"}
    gateway_inputs = nodes["gateway"]["inputs"]
    gateway_outputs = nodes["gateway"]["outputs"]
    assert gateway_inputs[provider["input_id"]]["source"] == "crossbench/tool_out"
    assert gateway_outputs == ["tool_response", provider["output_id"]]
    crossbench_node = nodes["crossbench"]
    assert crossbench_node["outputs"] == [config.outputs.tool_out]
    assert (
        crossbench_node["inputs"]["tool_in"]["source"]
        == f"gateway/{provider['output_id']}"
    )
    assert crossbench_node["inputs"][config.inputs.tick] == "dora/timer/millis/50"
    crossbench_args = crossbench_node["args"]
    if not isinstance(crossbench_args, str):
        crossbench_args = " ".join(crossbench_args)
    gateway_args = nodes["gateway"]["args"]
    if not isinstance(gateway_args, str):
        gateway_args = " ".join(gateway_args)
    assert "configs/crossbench.yaml" in crossbench_args
    assert "configs/gateway.yaml" in gateway_args


def test_custom_dora_section_and_validation_errors(tmp_path: Path):
    config = DoraNodeConfig.from_mapping(
        {
            "node": {"endpoint_id": "custom.controller"},
            "operations": {
                "describe": {"max_concurrency": 2},
                "run": {"max_concurrency": 3},
            },
            "inputs": {"tick": "tick_x", "tool_in": "tool_x"},
            "outputs": {"tool_out": "out_x"},
            "runtime": {"registration_interval_ms": 500, "max_retained_invocations": 8},
        },
        base_dir=tmp_path,
        core_config="custom.yaml",
    )
    assert config.endpoint_id == "custom.controller"
    assert config.operations["describe"].max_concurrency == 2
    assert config.operations["run"].max_concurrency == 3
    assert config.operations["report"].max_concurrency == 4
    assert config.inputs.tool_in == "tool_x"
    assert config.outputs.tool_out == "out_x"
    assert config.runtime.max_retained_invocations == 8
    assert config.core_config == (tmp_path / "custom.yaml").resolve()

    # 缺省 dora: 段时使用默认端口与操作配置
    plain_yaml = tmp_path / "plain.yaml"
    plain_yaml.write_text("schema_version: '0.1'\n", encoding="utf-8")
    defaults = DoraNodeConfig.load(plain_yaml)
    assert defaults.endpoint_id == "crossbench.controller"
    assert defaults.inputs == InputsConfig()

    with pytest.raises(ValueError, match="未知字段"):
        DoraNodeConfig.from_mapping({"unknown": {}})
    with pytest.raises(ValueError, match="未知字段"):
        DoraNodeConfig.from_mapping({"node": {"nope": 1}})
    with pytest.raises(ValueError, match="未知字段"):
        DoraNodeConfig.from_mapping({"operations": {"bogus": {}}})
    with pytest.raises(ValueError, match="正整数"):
        DoraNodeConfig.from_mapping({"operations": {"run": {"max_concurrency": 0}}})
    with pytest.raises(ValueError, match="正整数"):
        DoraNodeConfig.from_mapping({"runtime": {"registration_interval_ms": True}})
    with pytest.raises(ValueError, match="重复"):
        InputsConfig(tick="same", tool_in="same")
    with pytest.raises(ValueError, match="非空"):
        DoraNodeConfig(endpoint_id="")
    with pytest.raises(ValueError, match="semantics"):
        OperationConfig(name="describe", semantics="session")
    with pytest.raises(ValueError, match="能力标记"):
        OperationConfig(name="run", semantics="session", max_concurrency=1)
    with pytest.raises(ValueError, match="必须且只能"):
        bad_ops = build_operations()
        bad_ops.pop("report")
        DoraNodeConfig(operations=bad_ops)
    with pytest.raises(FileNotFoundError):
        DoraNodeConfig.load(tmp_path / "missing.yaml")
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("dora: [1, 2]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="mapping"):
        DoraNodeConfig.load(bad_yaml)


def test_check_config_requires_valid_core_config(tmp_path: Path):
    bad_core = tmp_path / "bad_core.yaml"
    bad_core.write_text(
        yaml.safe_dump({"schema_version": "0.1", "benchmarks": {}}), encoding="utf-8"
    )
    config = DoraNodeConfig.load(bad_core)
    with pytest.raises(ConfigError, match="benchmarks"):
        check_config(config)


def test_node_manifest_and_bundle_script_consistency():
    manifest = json.loads((ROOT / "node.json").read_text(encoding="utf-8"))
    assert manifest["kind"] == "node"
    assert manifest["name"] == "operator-crossbench-eval"
    metadata = manifest["metadata"]
    assert metadata["node_type"] == "operator"
    assert metadata["repository"] == manifest["name"]
    assert metadata["entrypoint"] == manifest["name"]
    assert metadata["artifact_type"] == "directory_tar_gz"
    assert metadata["platform"] == "linux" and metadata["arch"] == "x86_64"
    assert manifest["bundle"] == (
        f"./dist/release/{manifest['name']}-{manifest['version']}-linux-x86_64.tar.gz"
    )
    build_script = (ROOT / "scripts" / "build_bundle.sh").read_text(encoding="utf-8")
    assert f'NODE_NAME="{manifest["name"]}"' in build_script
    assert "--config" in build_script
    assert "verify_bundle.py" in build_script
    assert f"NODE_NAME = \"{manifest['name']}\"" in (
        ROOT / "scripts" / "verify_bundle.py"
    ).read_text(encoding="utf-8")


def test_verify_bundle_accepts_directory_tar_gz_layout(tmp_path: Path):
    import importlib.util
    import tarfile

    spec = importlib.util.spec_from_file_location(
        "verify_bundle", ROOT / "scripts" / "verify_bundle.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    node_name = "operator-crossbench-eval"
    source = tmp_path / node_name
    (source / "configs").mkdir(parents=True)
    (source / "configs" / "crossbench.yaml").write_text("schema_version: '0.1'\n", encoding="utf-8")
    (source / "configs" / "gateway.yaml").write_text("host: 127.0.0.1\n", encoding="utf-8")
    (source / "_internal" / "pyarrow").mkdir(parents=True)
    (source / "_internal" / "pyarrow" / "lib.so").write_bytes(b"x")
    entry = source / node_name
    entry.write_text("#!/bin/sh\n", encoding="utf-8")
    entry.chmod(0o755)
    archive = tmp_path / "bundle.tar.gz"
    def _executable_filter(info):
        if info.name == f"{node_name}/{node_name}" and info.isfile():
            info.mode = 0o755
        return info

    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source, arcname=node_name, filter=_executable_filter)
    result = module.verify(str(archive))
    assert result["entrypoint"] == node_name
    assert result["artifact_type"] == "directory_tar_gz"

    (source / "configs" / "gateway.yaml").unlink()
    bad_archive = tmp_path / "bad.tar.gz"
    with tarfile.open(bad_archive, "w:gz") as tar:
        tar.add(source, arcname=node_name, filter=_executable_filter)
    with pytest.raises(ValueError, match="gateway.yaml"):
        module.verify(str(bad_archive))
