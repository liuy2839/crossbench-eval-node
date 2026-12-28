# Dora / PAOS 接入与 Node 打包

本仓库按 `ReKep-policy-node` 的接入方式对接 PAOS：

- 仓库内的 `src/crossbench_eval/dora/` 子包是 Dora 对接层；
- 共享 YAML 的 `dora:` 段描述端口与 provider 行为，**核心 `load_config` 忽略该段**；
- 节点由一个 PAOS Gateway（`configs/gateway.yaml`）和一个 ToolEndpoint provider
  （`python -m crossbench_eval dora`）组成，provider 通过 `tool_in` / `tool_out`
  两个 Dora 端口交换 `forge.tool.endpoint/v1alpha1` 的 `ToolMessage`；
- 仓库根目录的 `node.json` 与 `scripts/build_bundle.sh` / `scripts/verify_bundle.py`
  用于打 `directory_tar_gz` 的 Linux x86_64 PAOS Node 制品。

三个基准评测节点（RoboDojo / RoboTwin / LIBERO）仍由 PAOS 作为各自 Skill 启动，
本节点只通过它们的 Gateway HTTP Tool API 拉取评测，**不包含、不复制**基准节点源码、
二进制或权重。

## 1. 组件与数据流

```text
agent / ForgeToolClient / forge_tool_*
        │  HTTP Tool API（/tools, /tools/{id}:invoke, /invocations/{id}, ...）
        ▼
PAOS Gateway（configs/gateway.yaml，默认 127.0.0.1:19040）
        │  Dora: 输出 crossbench_tool_out（发往 provider）
        │       输入 crossbench_tool_in （来自 provider）
        ▼
crossbench provider（python -m crossbench_eval dora 或 operator-crossbench-eval）
        │  输入端口：tick（dora/timer/millis/50）、tool_in
        │  输出端口：tool_out
        ▼
三个基准 Gateway HTTP 调用（gateway_url 来自 configs/crossbench.yaml 的 benchmarks.*）
```

对应文件：

| 文件 | 作用 |
| --- | --- |
| `configs/crossbench.yaml` | 节点配置（`benchmarks` / `run` / `cases`）+ `dora:` 段；`skill_root` 相对 `configs/` 写成 `../skills/...` |
| `config.example.yaml` | 同一配置的模板示例（适合复制为 `config.yaml`，含 `dora:` 段） |
| `configs/gateway.yaml` | 本节点 Gateway 的 Tool specs（3 个 Tool）与 provider 路由（`crossbench.controller`） |
| `examples/dora_dataflow.yaml` | `gateway` + `crossbench` 两节点的示例 Dora 数据流 |
| `src/crossbench_eval/dora/config.py` | `dora:` 段解析与校验 |
| `src/crossbench_eval/dora/messages.py` | ToolMessage 编解码（Arrow / `forge_msgs` 优先，纯 Python dict 回退）与载荷严格校验 |
| `src/crossbench_eval/dora/runtime.py` | ToolEndpoint provider 状态机与 outbox |
| `src/crossbench_eval/dora/main.py` | 事件循环、`--check-config`、CLI 入口 |

## 2. 配置

### 2.1 `dora:` 段（`configs/crossbench.yaml`）

```yaml
dora:
  node:
    endpoint_id: crossbench.controller
  operations:
    describe: {max_concurrency: 4}
    run: {max_concurrency: 1}
    report: {max_concurrency: 4}
  inputs: {tick: tick, tool_in: tool_in}
  outputs: {tool_out: tool_out}
  runtime:
    registration_interval_ms: 1000
    max_retained_invocations: 64
```

- `describe` / `report` 注册为 `query`（`cancellable=false`、`stoppable=false`、
  `status_supported=false`）；`run` 注册为 `session`（`cancellable=false`、
  `stoppable=true`、`status_supported=true`）。
- `max_concurrency` 允许按操作配置：describe / report 的并发 query 各自在工作线程
  执行；`run` 默认 1，活跃 run 期间新的 run 会收到 `CROSSBENCH_ENDPOINT_BUSY`。
- `registration_interval_ms` 是 provider 周期发送 `endpoint.register` 续租约的周期，
  必须明显小于 `gateway.yaml` 的 `tools.lease_ttl_ms`。
- `max_retained_invocations` 控制终态 session invocation 记录保留条数（供网关补查
  status / result）；超出时优先淘汰最旧的终态记录。
- 未写 `dora:` 段时全部使用默认值；额外键会被拒绝。

### 2.2 `gateway.yaml`

`configs/gateway.yaml` 可直接通过 Gateway 的 `forge_gateway.config.load_config`
校验，要点：

- `host` / `port` 默认 `127.0.0.1:19040`（避开三个评测节点的 19011 / 19132 / 19003）。
- `tools.specs` 定义三个 Tool：

| tool_id | semantics | endpoint_id | operation |
| --- | --- | --- | --- |
| `crossbench.benchmark.describe` | `query` | `crossbench.controller` | `describe` |
| `crossbench.benchmark.run` | `session` | `crossbench.controller` | `run` |
| `crossbench.evaluation.report` | `query` | `crossbench.controller` | `report` |

  三个 Tool 的入参 schema / 返回语义与 `serve` 的 Forge Tool API 完全一致；
  `crossbench.benchmark.run` 额外接受可选 `evaluation` 对象把本次 run 记入评估台账。
- `tools.providers` 只有一条路由：

```yaml
  providers:
    - endpoint_id: crossbench.controller
      input_id: crossbench_tool_in
      output_id: crossbench_tool_out
```

- `lease_ttl_ms: 15000`、`invoke_timeout_ms: 300000`、`retention_sec: 3600`。
  `invoke_timeout_ms` 约束 query 调用、session 的 invoke 握手和 status / result /
  control 交换；session run 本身没有墙钟上限，由轮询推进，超时由节点配置里的
  `run.case_timeout_s` 或外部 stop 控制。

### 2.3 数据流

`examples/dora_dataflow.yaml` 中的连接关系（与 `gateway.yaml` 的 provider 对应）：

| 方向 | 连接 | 说明 |
| --- | --- | --- |
| 网关入 | `gateway.crossbench_tool_in ← crossbench.tool_out` | provider 发出的 register / invoke response / status/result/control response |
| 网关出 | `gateway.crossbench_tool_out → crossbench.tool_in` | 网关发给 provider 的 invoke/status/result/control request 与 registry response |
| 心跳 | 两节点 `tick: dora/timer/millis/50` | provider 借 tick 续租约并把 outbox 中待发消息刷新到 `tool_out` |

部署时把示例里 `<CROSSBENCH_ENV>` / `<NODE_ROOT>` 与 `--config` 路径替换为实际位置；
若按 PAOS Skill profile 目录布局运行，可把两个 YAML 放到工作目录，再把
`args` 改成 `--config gateway.yaml` / `--config crossbench.yaml`。

## 3. 运行与 CLI

```bash
pip install -e ".[dora]"

# 离线校验（不连 Dora、不访问评测节点）
python -m crossbench_eval dora -c configs/crossbench.yaml --check-config
python -m crossbench_eval.dora -c configs/crossbench.yaml --check-config

# 由数据流拉起（等价命令，CLI 与包入口都可用）
python -m crossbench_eval dora -c configs/crossbench.yaml
crossbench-eval dora -c configs/crossbench.yaml

# 示例数据流启动（gateway 路径依赖 FORGE_RUNTIME_BIN）
dora run examples/dora_dataflow.yaml
```

`--config` 缺省取环境变量 `CROSSBENCH_CONFIG`，再缺省为
`configs/crossbench.yaml`（源码仓库与打包后的 Node 根目录下均可定位）。

`--check-config` 调用 `load_config(..., check_skill_roots=False)` 校验核心配置结构
与 `dora` 配置；三个基准 skill 根目录在当前机器不存在时只写入 `warnings`，
`valid` 仍为 true（实际 `run` 时由核心加载器严格检查目录存在）。输出包含：

- `endpoint_id`、`tool_protocol`、`operations`（含语义与能力标记）、`inputs` / `outputs`、
  `runtime`；
- `benchmarks.<name>`（`profile` / `skill_root` / `skill_root_exists` / `gateway_url`）；
- `cases`、`output_dir`、`warnings`。

## 4. ToolEndpoint 协议映射

provider 内部复用 `server.py` 的 `_NodeService`（与 HTTP 服务同一套 run 注册表、
`stop_event` 与结果 payload），因此 Dora 与 HTTP 两条入口的行为一致。

### 4.1 Query：`describe` / `report`

1. 收到 `tool.invoke.request`（`operation` 为 `describe` 或 `report`）后校验路由
   `endpoint_id` / `endpoint_instance_id` 与自身匹配；
2. 在后台工作线程执行 `describe_crossbench(arguments)` 或
   `evaluation_report(arguments)`，主循环继续处理 tick / 续租约；
3. 完成后经 `tool_out` 发一条关联的 `tool.invoke.response`：

```json
{
  "outcome": "completed",
  "result": {"status": "succeeded", "outputs": {"...": "与 HTTP Tool API 相同的 report"}}
}
```

参数校验失败（`ConfigError`）→ `result.status=failed`、`error.code=CROSSBENCH_INVALID_ARGUMENT`；
其他内部异常 → `failed` + `CROSSBENCH_OPERATION_FAILED`；超过该操作 `max_concurrency` →
`outcome=rejected` + `CROSSBENCH_ENDPOINT_BUSY`（`retryable=true`）。

### 4.2 Session：`run`

| 阶段 | 网关发给 provider | provider 回复 / 行为 |
| --- | --- | --- |
| 启动 | `tool.invoke.request(operation=run)` | 调用 `start_run_from_arguments(arguments)`；成功立即回 `tool.invoke.response(outcome=accepted, details={"run_id": ...})`；参数错误回 `rejected` + `CROSSBENCH_INVALID_ARGUMENT`；活跃 run 已达 `max_concurrency` 回 `rejected` + `CROSSBENCH_ENDPOINT_BUSY` |
| 状态 | `tool.status.request` | 映射内部 run：`running` (或已请求 stop 时的 `stopping`)、`completed`、`failed`、`stopped`；`failed` 带关联 `tool.error`（来自结果 error），未知 invocation 回 `unknown` + `CROSSBENCH_RUN_NOT_FOUND` |
| 结果 | `tool.result.request` | 未终态回 `{"status":"pending"}`；终态回 `{"status":"available","result": ToolResult}`，内容即 HTTP Tool API 的 `run_id` / `complete` / `counts` / `summary` / `run_dir`；未知 invocation 回 `{"status":"not_found"}` |
| 停止 | `tool.control.request(command=stop)` | 调用 `stop_run(run_id)`：运行中回 `accepted` 并进入 `stopping`，已终态回 `terminal`，找不到回 `rejected` + `CROSSBENCH_RUN_NOT_FOUND`；`cancel` 回 `unsupported`（descriptor `cancellable=false`） |
| 错误 | 内部异常 | 统一包成严格 ToolError（补齐 `details`），`failed`/`unknown` 终态跟随 `CROSSBENCH_*` 错误码 |

说明：

- provider 当前不主动发 `tool.event`；session 完成通过网关对 status / result 的轮询
  （或节点自身 `GET /invocations/{id}` 触发的刷新）观察。
- 网关下发的 `tool.status.request` / `tool.result.request` / `tool.control.request`
  与 provider 回复逐字段关联（`request_id`、`invocation_id`、`attempt_id`、
  `endpoint_id`、`endpoint_instance_id`、`operation`）。
- 所有出站消息先进入线程安全 outbox，由主循环在 tick/输入事件后统一 `send_output`，
  避免工作线程直接调用 Dora `Node.send_output`。
- 网关可能送来非本轮实例的路由消息；provider 校验 `endpoint_id` +
  `endpoint_instance_id` 精确匹配，不匹配只记日志并忽略。
- 单条格式错误的 Dora 输入只记录 `input handling failed` 日志，不终止事件循环。

## 5. 经 Gateway HTTP API 调用

外部调用方式与 `serve` 一致，只是基地址指向 `configs/gateway.yaml` 的地址（默认
`http://127.0.0.1:19040`）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/tools` / `/tools/{tool_id}` / `/tools/{tool_id}/context` | 发现 Tool 与就绪状态（provider 完成 register 后 ready） |
| `POST` | `/tools/{tool_id}:invoke` 或 `/tools/{endpoint_id}/{operation}:invoke` | query 工具直接返回终态 result；session `crossbench.benchmark.run` 返回 202 + `invocation_id` |
| `GET` | `/invocations/{invocation_id}` | session 状态（网关按需向 provider 发送 `tool.status.request`） |
| `GET` | `/invocations/{invocation_id}/result` | `202 pending` → `200 available`（网关按需发送 `tool.result.request`） |
| `POST` | `/invocations/{invocation_id}/stop` | 请求 stop（网关发送 `tool.control.request`，由节点在 case/episode 边界生效） |

示例（PowerShell）：

```powershell
$base = "http://127.0.0.1:19040"
$body = @{ arguments = @{ case_ids = @("case_001") } } | ConvertTo-Json -Depth 6
$started = Invoke-RestMethod -Method Post -Uri "$base/tools/crossbench.benchmark.run:invoke" -ContentType "application/json" -Body $body
$inv = $started.data.invocation_id
do {
  Start-Sleep -Seconds 2
  $status = Invoke-RestMethod -Uri "$base/invocations/$inv"
} while ($status.data.phase -in @("dispatching", "accepted", "running", "stopping"))
Invoke-RestMethod -Uri "$base/invocations/$inv/result" | ConvertTo-Json -Depth 8
```

## 6. PAOS Node 打包与注册

### 6.1 `node.json`

```json
{
  "kind": "node",
  "name": "operator-crossbench-eval",
  "version": "0.1.0",
  "bundle": "./dist/release/operator-crossbench-eval-0.1.0-linux-x86_64.tar.gz",
  "metadata": {
    "artifact_id": "operator-crossbench-eval-0.1.0-linux-x86_64",
    "node_type": "operator",
    "repository": "operator-crossbench-eval",
    "github_url": "https://github.com/liuy2839/crossbench-eval-node",
    "platform": "linux",
    "arch": "x86_64",
    "artifact_type": "directory_tar_gz",
    "entrypoint": "operator-crossbench-eval"
  }
}
```

`node.json` 的 `version` 必须与 `pyproject.toml` 的 `project.version` 一致；升级版本时
两处及 `bundle` 文件名一并修改。

### 6.2 构建（Linux x86_64）

```bash
# 在 Linux x86_64 主机或 WSL Ubuntu 中，仓库根目录：
python3 -m venv .venv
.venv/bin/pip install -e ".[dora]" pyinstaller
bash scripts/build_bundle.sh
```

`scripts/build_bundle.sh` 的流程（与 `ReKep-policy-node` 对应脚本一致）：

1. 检查 Linux + x86_64、Python 环境中 `PyInstaller / dora / forge_msgs / pyarrow /
   httpx / yaml` 齐全；可用 `CROSSBENCH_NODE_PYTHON` 指定其他解释器。
2. 从 `pyproject.toml` 读取版本，拒绝覆盖已有 archive；默认输出到
   `dist/release/operator-crossbench-eval-<version>-linux-x86_64.tar.gz`（可用
   `CROSSBENCH_NODE_BUNDLE_OUTPUT_DIR` 改输出目录）。
3. 在临时目录用 PyInstaller `--onedir` 构建 `operator-crossbench-eval`：
   `--paths src`、`--hidden-import crossbench_eval.dora.main`、
   `--hidden-import pyarrow`、`--collect-all dora`、`--collect-all forge_msgs`。
4. 复制 `configs/`（`crossbench.yaml`、`gateway.yaml`）、`config.example.yaml`、
   `README.md` 及存在的 `LICENSE` / `NOTICE` 到包根目录；入口改为可执行。
5. 扫描包内所有 ELF 的 GLIBC 符号版本；默认上限 `GLIBC_2.35`，可用
   `CROSSBENCH_NODE_GLIBC_MAX` 调整。发现超限即构建失败。
6. 在仓库源码目录之外运行冻结包自检：
   - `operator-crossbench-eval dora --config <pkg>/configs/crossbench.yaml --check-config`
   - `CROSSBENCH_CONFIG=<pkg>/configs/crossbench.yaml operator-crossbench-eval --bundle-selfcheck`
     （校验 `pyarrow` / `forge_msgs` 导入、核心配置结构、`endpoint.register` 的
     Arrow ToolMessage 编解码往返）
7. 打包为 `directory_tar_gz`，调用 `scripts/verify_bundle.py` 检查目录布局、可执行
   入口、`configs/crossbench.yaml` / `configs/gateway.yaml` 与 `_internal/pyarrow/`
   运行时依赖，并生成 `.sha256`。

注意：`scripts/build_bundle.sh` 只能在 Linux x86_64 环境执行；Windows 上可做
`bash -n scripts/build_bundle.sh` 语法检查与 `scripts/check.sh` 单测，真正产出 bundle
需在 Linux/WSL 上运行上面的命令。

### 6.3 bundle 内的运行

bundle 根目录结构（节选）：

```text
operator-crossbench-eval/
├── operator-crossbench-eval      # 可执行入口（0755）
├── configs/
│   ├── crossbench.yaml           # 部署时按机器修改 skill_root / gateway_url / cases
│   └── gateway.yaml              # 端口、Tool specs、provider 路由
├── config.example.yaml
├── README.md
└── _internal/                    # PyInstaller 运行时（dora / forge_msgs / pyarrow / ...）
```

部署时在 bundle 根目录（或把 `crossbench.yaml` 放到 `--config` / `CROSSBENCH_CONFIG`
指向的位置）：

1. 把三个基准 Skill 制品解包到 `operator-crossbench-eval/skills/`（对应
   `configs/crossbench.yaml` 中 `../skills/robodojo-0.4.14` 等），或直接修改
   `skill_root` 为绝对路径；跨机部署时同时配置 `gateway_url`。
2. 按需修改 `configs/gateway.yaml` 的 `host` / `port`。
3. 在数据流中把 provider 节点写成：

```yaml
  - id: crossbench
    path: <NODE_ROOT>/operator-crossbench-eval
    args: dora --config configs/crossbench.yaml
    inputs:
      tick: dora/timer/millis/50
      tool_in:
        source: gateway/crossbench_tool_out
        queue_size: 32
    outputs:
      - tool_out
```

4. gateway 节点仍用同一份 `configs/gateway.yaml`，并按 `node.json` 的方式注册/分发
   PAOS Node 制品。

## 7. 部署检查清单

- [ ] 三个基准 Skill 已由 PAOS 启动，Gateway HTTP 地址可达（默认 19011 / 19132 / 19003）
- [ ] `configs/crossbench.yaml` 的 `skill_root`（或绝对路径）与 `profile` 正确，`cases` 至少一组
- [ ] `python -m crossbench_eval dora -c configs/crossbench.yaml --check-config` 返回 `valid: true`；
      `warnings` 中不应再有运行环境里真实缺失的 skill 目录
- [ ] `configs/gateway.yaml` 的 `endpoint_id` 与 `dora.node.endpoint_id` 一致，
      `lease_ttl_ms > registration_interval_ms`
- [ ] 数据流中 `gateway.crossbench_tool_out` / `gateway.crossbench_tool_in` 与 provider
      的 `tool_in` / `tool_out` 按示例连通，两个节点都有 `tick` 定时器
- [ ] 调用 `GET /tools/{tool_id}/context` 确认 `ready: true` 后再发起 invoke
- [ ] 长时间 run 通过 `GET /invocations/{id}` 与 `/result` 轮询；需要中止时用
      `POST /invocations/{id}/stop` 并等到 `stopped` 终态

## 8. 测试覆盖

`bash scripts/check.sh` 中的 Dora 相关测试：

- `tests/test_dora_config.py`：默认/自定义 `dora:` 配置与错误校验、`gateway.yaml`
  与 `server.TOOL_SPECS` / 示例数据流一致性、`node.json` 与打包脚本一致性、
  `verify_bundle.py` 对合成 `directory_tar_gz` 的布局校验；
- `tests/test_dora_messages.py`：所有协议消息的构造/解析与严格校验，Arrow
  RecordBatch / StructArray / Table 载体与（若安装）`forge_msgs.ToolMessage` 往返；
- `tests/test_dora_runtime.py`：query 与并发繁忙、session accepted/status/result/
  stop/cancel、失败终态 error 规范化、未知/错路由消息忽略、终态记录淘汰；
- `tests/test_dora_main.py`：`FakeNode` 驱动的完整事件循环：注册、describe、report、
  run（真实 `_NodeService` + fake Gateway）、stop 终态、非法输入与传输/发送错误处理。

另外在开发阶段已用真实 `forge_tool.wire` 校验器与真实 `forge_gateway` 的
`ToolGatewayConfig` / `ToolGatewayService` 在内存中验证过注册、query、session、
status/result 与 stop 全链路（该依赖不在本仓库测试依赖内）。
