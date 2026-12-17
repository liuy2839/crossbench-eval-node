"""读取三个 skill 制品里的信息流元数据（不复制节点源码）。

每个制品都是一个 PAOS Skill 包，节点 API 的信息写在：

- `skill.yaml`：skill 名/版本、`gateway_url`、profile 选择、`required_tools`、dataflow 路径
- `profiles/<profile>/gateway.yaml`：Gateway Tool API 的 `tools.specs`（tool_id / semantics）
- `profiles/<profile>/dataflow.yaml`：节点拓扑（判断是否有 `policy` 节点）

本模块从这些文件读出该 profile 实际暴露的 `*.benchmark.describe` /
`*.benchmark.run` / `*.policy` 工具和网关地址，再交给 `paradigms.py` 的硬编码分支。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .errors import SkillInfoError, UnsupportedParadigmError

EXPECTED_SKILL_NAMES = {
    "robodojo": "robodojo",
    "robotwin": "robotwin-benchmark",
    "libero": "libero",
}

DEFAULT_GATEWAY_PORTS = {"robodojo": 19011, "robotwin": 19132, "libero": 19003}


@dataclass(frozen=True)
class ToolSpecInfo:
    tool_id: str
    semantics: str
    operation: str
    endpoint_id: str
    description: str = ""
    input_schema: dict[str, Any] | None = None


@dataclass(frozen=True)
class SkillFlow:
    benchmark: str
    skill_name: str
    skill_version: str
    skill_root: Path
    profile: str
    gateway_url: str
    dataflow_path: str
    dataflow_nodes: tuple[str, ...]
    tools: tuple[ToolSpecInfo, ...]
    describe_tool: str
    run_tool: str
    policy_tool: str | None
    mode: str  # "policy_session" | "resident_vlm"

    def tool(self, tool_id: str) -> ToolSpecInfo:
        for item in self.tools:
            if item.tool_id == tool_id:
                return item
        raise KeyError(tool_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "benchmark": self.benchmark,
            "skill_name": self.skill_name,
            "skill_version": self.skill_version,
            "skill_root": str(self.skill_root),
            "profile": self.profile,
            "gateway_url": self.gateway_url,
            "dataflow": self.dataflow_path,
            "dataflow_nodes": list(self.dataflow_nodes),
            "mode": self.mode,
            "describe_tool": self.describe_tool,
            "run_tool": self.run_tool,
            "policy_tool": self.policy_tool,
            "tools": [
                {"tool_id": t.tool_id, "semantics": t.semantics, "operation": t.operation}
                for t in self.tools
            ],
        }


def _read_yaml(path: Path, *, what: str) -> dict[str, Any]:
    if not path.is_file():
        raise SkillInfoError(f"{what}不存在: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SkillInfoError(f"读取 {what} 失败 ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise SkillInfoError(f"{what}不是 mapping: {path}")
    return data


def load_skill_flow(
    benchmark: str,
    *,
    skill_root: str | Path,
    profile: str,
    gateway_url: str | None = None,
) -> SkillFlow:
    root = Path(skill_root)
    manifest = _read_yaml(root / "skill.yaml", what="skill.yaml")

    expected_name = EXPECTED_SKILL_NAMES.get(benchmark)
    if expected_name is None:
        raise SkillInfoError(f"未知 benchmark: {benchmark!r}")
    actual_name = str(manifest.get("name") or "")
    if actual_name != expected_name:
        raise SkillInfoError(
            f"skill_root 指向的 skill 名是 {actual_name!r}，{benchmark} 期望 "
            f"{expected_name!r}: {root}"
        )

    profiles = manifest.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise SkillInfoError(f"skill.yaml 缺少 profiles: {root}")
    if profile not in profiles:
        raise SkillInfoError(
            f"skill {actual_name!r} 没有 profile {profile!r}；可选: {sorted(profiles)}"
        )
    profile_entry = profiles.get(profile)
    if not isinstance(profile_entry, dict):
        profile_entry = {}

    profile_dir = root / "profiles" / profile
    gateway = _read_yaml(profile_dir / "gateway.yaml", what="profile gateway.yaml")
    tools_block = gateway.get("tools")
    if not isinstance(tools_block, dict) or tools_block.get("enabled") is not True:
        raise SkillInfoError(f"profile {profile!r} 的 gateway.yaml 未启用 tools: {profile_dir}")

    raw_specs = tools_block.get("specs")
    if not isinstance(raw_specs, list) or not raw_specs:
        raise SkillInfoError(f"profile {profile!r} 的 gateway.yaml 没有 tools.specs")
    tools: list[ToolSpecInfo] = []
    for raw in raw_specs:
        if not isinstance(raw, dict):
            raise SkillInfoError(f"profile {profile!r} 的 tools.specs 含非对象条目")
        tool_id = raw.get("tool_id")
        semantics = raw.get("semantics")
        operation = raw.get("operation")
        endpoint_id = raw.get("endpoint_id")
        if not all(isinstance(x, str) and x for x in (tool_id, semantics, operation, endpoint_id)):
            raise SkillInfoError(
                f"profile {profile!r} 的 ToolSpec 缺少 tool_id/semantics/operation/endpoint_id: {raw!r}"
            )
        schema = raw.get("input_schema")
        tools.append(
            ToolSpecInfo(
                tool_id=tool_id,
                semantics=semantics,
                operation=operation,
                endpoint_id=endpoint_id,
                description=str(raw.get("description") or ""),
                input_schema=schema if isinstance(schema, dict) else None,
            )
        )

    describes = [
        t for t in tools if t.semantics == "query" and t.tool_id.endswith(".benchmark.describe")
    ]
    runs = [
        t for t in tools if t.semantics == "session" and t.tool_id.endswith(".benchmark.run")
    ]
    policies = [t for t in tools if t.semantics == "session" and t.tool_id.endswith(".policy")]
    allowed = {t.tool_id for t in (*describes, *runs, *policies)}
    extras = [t.tool_id for t in tools if t.tool_id not in allowed]
    if extras:
        raise UnsupportedParadigmError(
            f"{benchmark} profile {profile!r} 暴露了本拉取框架不支持的工具: {extras}。"
            " 该 profile 属于 VLM checkpoint 监督范式（vla.*/vision.* 多工具），"
            " 跨基准拉取只支持标准三工具（describe/run/policy）或独立 vlm 两工具范式。"
        )
    if len(describes) != 1 or len(runs) != 1:
        raise SkillInfoError(
            f"{benchmark} profile {profile!r} 的 describe/run 工具不唯一: "
            f"describe={[t.tool_id for t in describes]}, run={[t.tool_id for t in runs]}"
        )
    if len(policies) > 1:
        raise SkillInfoError(
            f"{benchmark} profile {profile!r} 有多个 policy 工具: {[t.tool_id for t in policies]}"
        )

    describe_tool = describes[0].tool_id
    run_tool = runs[0].tool_id
    policy_tool = policies[0].tool_id if policies else None

    declared_required = profile_entry.get("required_tools")
    if declared_required is None:
        declared_required = manifest.get("required_tools") or []
    if not isinstance(declared_required, list):
        raise SkillInfoError(f"skill.yaml 的 required_tools 不是列表: {root}")
    exposed_ids = {t.tool_id for t in tools}
    missing = [str(x) for x in declared_required if x not in exposed_ids]
    if missing:
        raise SkillInfoError(
            f"{benchmark} profile {profile!r} 的 required_tools 在 gateway.yaml 中不存在: {missing}"
        )

    dataflow_rel = str(profile_entry.get("dataflow") or f"profiles/{profile}/dataflow.yaml")
    dataflow = _read_yaml(root / dataflow_rel, what="profile dataflow.yaml")
    nodes_raw = dataflow.get("nodes")
    node_ids: list[str] = []
    if isinstance(nodes_raw, list):
        for node in nodes_raw:
            if isinstance(node, dict) and node.get("id") is not None:
                node_ids.append(str(node["id"]))
    has_policy_node = "policy" in node_ids
    if policy_tool is not None and not has_policy_node:
        raise SkillInfoError(
            f"{benchmark} profile {profile!r} 暴露 {policy_tool!r} 但 dataflow 里没有 policy 节点: "
            f"{sorted(node_ids)}"
        )
    if policy_tool is None and has_policy_node:
        raise SkillInfoError(
            f"{benchmark} profile {profile!r} 的 dataflow 有 policy 节点但没有暴露政策 Tool"
        )

    if gateway_url is None:
        declared_url = manifest.get("gateway_url")
        if isinstance(declared_url, str) and declared_url.strip():
            gateway_url = declared_url.strip()
        else:
            host = str(gateway.get("host") or "127.0.0.1")
            port = gateway.get("port") or DEFAULT_GATEWAY_PORTS[benchmark]
            gateway_url = f"http://{host}:{port}"
    gateway_url = gateway_url.rstrip("/")

    return SkillFlow(
        benchmark=benchmark,
        skill_name=actual_name,
        skill_version=str(manifest.get("version") or ""),
        skill_root=root,
        profile=profile,
        gateway_url=gateway_url,
        dataflow_path=dataflow_rel,
        dataflow_nodes=tuple(node_ids),
        tools=tuple(tools),
        describe_tool=describe_tool,
        run_tool=run_tool,
        policy_tool=policy_tool,
        mode="policy_session" if policy_tool else "resident_vlm",
    )


__all__ = [
    "DEFAULT_GATEWAY_PORTS",
    "EXPECTED_SKILL_NAMES",
    "SkillFlow",
    "ToolSpecInfo",
    "load_skill_flow",
]
