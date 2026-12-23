# crossbench-eval-node

用于 RSI 研究的**跨基准评测节点**：评测对象是**一个 RSI skill / 一个策略**，
支持在 RoboDojo / RoboTwin / LIBERO 中按组选择评测平台。每组可绑定一到三个平台。
各平台并行处理各自的任务，原始结果原样落盘，**按 Case 组汇总各平台原生结果**。调用方式支持 CLI（`plan/describe/run`）
与 HTTP 服务（`serve`：对外暴露 PAOS Forge Tool API，与拉取普通单个评测节点的
方式一致）。

本仓库**不包含**三个基准评测节点的源码、二进制或权重。三个基准节点各自是一个
PAOS Skill 制品（`robodojo-0.4.14` / `robotwin-benchmark-0.4.16` / `libero-0.5.16`）；
本仓库只读取它们的元数据（`skill.yaml` / `profiles/<profile>/gateway.yaml` /
`dataflow.yaml`）来定位各自的 Gateway 地址和 Tool API 契约，然后直接调用：

| 基准评测节点 | Skill 制品（本机解包目录） | Gateway 默认地址 | Skill 内 profile |
| --- | --- | --- | --- |
| RoboDojo | `robodojo-0.4.14` | `http://127.0.0.1:19011` | `smolvla` 等 |
| RoboTwin | `robotwin-benchmark-0.4.16` | `http://127.0.0.1:19132` | `smolvla` 等 |
| LIBERO | `libero-0.5.16` | `http://127.0.0.1:19003` | `smolvla` 等 |

## 节点边界

- **只负责拉取评测**：启动/停止三个基准 Skill（`paos skill start/stop`）不在此仓库；
  被评测那一个策略的权重、仿真环境、场景资产都在三个基准 Skill/节点侧。
- **不改范式**：不同基准节点的参数 schema、调用顺序条件不同，全部**写死**在
  [`paradigms.py`](src/crossbench_eval/paradigms.py) 的 benchmark 分支里。
- **按组派发**：在 `benchmarks` 声明可用平台，在每个 case 下写入参与评测的平台及其任务。
  例如示例配置中 `case_001` 绑定三个平台，`case_002` 只绑定 RoboTwin、LIBERO。
  两组一起运行时，汇总应有 3 + 2 = 5 条记录。仅运行第二组时不会向 RoboDojo 发请求。
- **统一结果格式**：每个 (case, benchmark) 的终端返回原样保存；`summary.json`
  按 Case 组展示各平台结果，保留原生分数。

```text
              config.yaml（已配置平台的元数据 + cases；同一被测策略）
                                │
              ┌─────────────────┼─────────────────┐
              ▼                 ▼                 ▼
        robodojo lane     robotwin lane      libero lane      最多 3 条 lane 并行
              │                 │                 │
  skills.py：读所选基准节点制品的 skill.yaml + profiles/<profile>/gateway.yaml
  paradigms.py：按 benchmark 硬编码 describe/run 参数与条件校验
              │                 │                 │
              ▼                 ▼                 ▼
   Forge Gateway HTTP   Forge Gateway HTTP  Forge Gateway HTTP
        :19011               :19132              :19003
   ┌──────────────┐    ┌──────────────┐    ┌──────────────┐
   │ robodojo.*   │    │ robotwin.*   │    │ libero.*     │
   │ benchmark    │    │ benchmark    │    │ benchmark    │
   │ policy       │    │ policy       │    │ policy       │
   └──────────────┘    └──────────────┘    └──────────────┘
              │                 │                 │
              └─────────────────┼─────────────────┘
              ▼                 ▼                 ▼
        runs/crossbench/<run_id>/cases/<case_id>/<benchmark>.json
                    （保留原始返回，另写 summary.json）
```

## 内部适配与拉取（全部在节点内部）

外部（CLI 或 HTTP）只需要提交 case（或直接发一次跨基准 run）；**怎么读所选基准
节点的 Toolspec/元数据、怎么按不同节点范式适配、怎么并行拉取，全部在节点内部**：

1. `config.py`：检查每组至少绑定一个已配置的平台。
2. `runner.py`：按平台分配任务，只为有任务的平台创建 lane（线程），各自依次执行所绑定的 case。
3. `skills.py`：读所选基准节点制品的 `skill.yaml` + `profiles/<profile>/gateway.yaml`
   + `profiles/<profile>/dataflow.yaml`，得到 `gateway_url`、实际 ToolSpec
   （`*.benchmark.describe` / `*.benchmark.run` / `*.policy`）以及是标准三工具
   （需启停 policy Session）还是常驻 `vlm` 两工具。
4. `paradigms.py`：按基准节点的硬编码分支生成 describe/run 参数并校验
   （RoboDojo 无 suite 且不能切 suite；RoboTwin 必填 suite=robotwin / num_runs=1 /
   max_steps≤1800；LIBERO suite 可选并按 suite 缓存 describe；+ describe 的
   task / init_state / limits 越界检查）。
5. `gateway.py`：直接调各自 Forge Gateway HTTP Tool API（Query / Session / 结果）。
6. `runner.py`：轮询 Session 到终态，原始返回原样写入
   `cases/<case_id>/<benchmark>.json`。
7. `results.py` 提取原生字段并按 Case 组汇总，由 `runner.py` 写入 `summary.json`。

## 目录

```text
src/crossbench_eval/
├── gateway.py      Forge Gateway Tool API 同步 HTTP 客户端（Query / Session / 结果）
├── skills.py       读基准节点制品元数据：gateway_url、ToolSpec、dataflow 节点
├── paradigms.py    三个评测节点的硬编码范式适配（参数、suite、上限、校验）
├── config.py       配置/case 校验：每个 case 至少绑定一个已配置平台
├── runner.py       按平台并行拉取、轮询终态、原始结果落盘
├── results.py      提取七个原生字段、按 Case 组汇总
├── server.py       PAOS Forge Tool API（describe/run/status/result/stop）+ /v1 便捷接口
└── cli.py          plan / describe / run / serve 四个命令
config.example.yaml 配置模板（skill_root 为相对配置文件的 skills/...）
tests/              单测（fake gateway，不连真实节点）
scripts/check.sh    纯逻辑自检
```

## 安装（任意机器，Windows / Linux / macOS）

要求 Python ≥ 3.10。

```bash
git clone <本仓库地址> crossbench-eval-node
cd crossbench-eval-node
python -m venv .venv
# Linux/macOS: source .venv/bin/activate      Windows: .venv\Scripts\activate
pip install -e .              # 或 pip install .；自检需 pip install -e ".[dev]"
crossbench-eval --version     # 也可以用 python -m crossbench_eval --version
```

以下示例用 `python -m crossbench_eval`，安装后等价于 `crossbench-eval` 命令。

## 使用

### 1) 准备所需基准节点和配置

仓库不附带三个基准 Skill 制品（`robodojo-0.4.14` / `robotwin-benchmark-0.4.16` /
`libero-0.5.16`），按需从 PAOS 制品提供方获取并解包到配置同目录的 `skills/`：

```bash
mkdir -p skills
tar -xf robodojo-0.4.14.tar -C skills
tar -xf robotwin-benchmark-0.4.16.tar -C skills
tar -xf libero-0.5.16.tar -C skills
cp config.example.yaml config.yaml
```

- `config.example.yaml` 的 `skill_root` 默认是相对配置文件目录的
  `skills/robodojo-0.4.14` 等；解包位置不同就改成自己的绝对/相对路径。
- `profile` 填三个基准 Skill 里承载被测策略的 profile（如 `smolvla`）。
- 参与评测的基准 Skill 需先在能访问其 Gateway 的机器上由 PAOS 启动好
  （`paos skill start ... --profile ...`，Gateway Tool API 可用）。
- 如果三个 Gateway 不在本机，在 `config.yaml` 对应 benchmark 下加
  `gateway_url: http://<host>:19011`（另两个默认端口 19132 / 19003），
  或用 `ssh -L 19011:127.0.0.1:19011 <host>` 之类转发到本地。

### 2) 运行

```bash
# 离线预览：读已配置平台的元数据 + 生成每个 case 的派发参数（不连节点）
python -m crossbench_eval plan -c config.yaml

# 预检：查已配置节点的 tool context 与默认 describe 原始快照
python -m crossbench_eval describe -c config.yaml -o describe_report.json

# 执行：按平台并行，每个 case 只发给绑定的平台；原始结果落盘
python -m crossbench_eval run -c config.yaml

# 只跑部分 case（按组内绑定派发）
python -m crossbench_eval run -c config.yaml --case case_001
```

`run` 退出码：所有选中的 (case, benchmark) 绑定都取得通过校验的终态结果为 `0`，否则 `1`。

### HTTP 服务：PAOS Forge Tool API（与拉取普通评测节点相同）

```bash
python -m crossbench_eval serve -c config.yaml --host 127.0.0.1 --port 8090
```

默认只监听 `127.0.0.1`、无鉴权（与 Forge Gateway 一致）。本机 agent 直接用
`http://127.0.0.1:8090`；允许同一可信网络内其他机器访问时加 `--host 0.0.0.0`，
跨网/公网请走 SSH 隧道、反代或防火墙限制，不要直接裸露端口。

`serve` 对外暴露与普通评测节点（benchmark Skill 的 Gateway）相同的 Forge Tool API：
PAOS 侧用 `ForgeToolClient`（或 `forge_tool_context` / `forge_tool_query` /
`forge_tool_start_session` / `forge_tool_session_status` /
`forge_tool_session_result` / `forge_tool_stop_session`）按拉取任意单个评测节点的
同一套顺序调用本节点即可。三个基准 Skill 的 dora dataflow、节点进程和 policy
Session 仍由各自基准 Skill 管理，本节点内部按它们的节点元数据调用 Gateway。

节点自己的 Tool 与普通 benchmark 的 `<skill>.benchmark.describe` / `.run` 同构：

| tool_id | 语义 | 说明 |
| --- | --- | --- |
| `crossbench.benchmark.describe` | query | 已配置评测节点实时 describe 原始能力 + 各自节点元数据；只读，不启动评测 |
| `crossbench.benchmark.run` | session | 对一个被测策略发起一次跨基准评测（参数可全部省略 = 跑配置里的 cases）；返回 `invocation_id`，轮询 status/result，支持 stop |

短名别名 `benchmark.describe` / `benchmark.run` 也可解析（每次返回 canonical id）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/tools` | Tool 列表（`tool_id`、`endpoint_id`、`operation`、`semantics`、`available`） |
| `GET` | `/tools/{tool_id}` | ToolSpec |
| `GET` | `/tools/{tool_id}/context` | ToolContext（`ready: true`、`binding_error: null`） |
| `POST` | `/tools/benchmark.controller/{operation}:invoke` | Query 调用：`describe` → 200，`response` 为已配置平台快照 |
| `POST` | `/tools/{tool_id}:invoke` | Session 调用：`run` → 202 `{"invocation_id", "phase": "running"}` |
| `GET` | `/invocations/{invocation_id}` | `phase`：`running` / `completed` / `failed` / `stopped` |
| `GET` | `/invocations/{invocation_id}/result` | `202 {"status": "pending"}` → `200 {"status": "available", "result": {"status", "outputs"}}` |
| `POST` | `/invocations/{invocation_id}/stop` | 请求 stop（case/episode 边界生效）；`stop_status` 为 `accepted` 或 `terminal` |

`crossbench.benchmark.run` 的 `arguments`（全部可选，`{}` 即可跑配置的 cases）：

```json
{
  "profiles": {"libero": "vlm"},
  "cases": [
    {
      "id": "dynamic_001",
      "robodojo": {"task_ids": [0], "init_state_ids": [0]},
      "robotwin": {"suite": "robotwin", "task_ids": [0], "init_state_ids": [0]},
      "libero": {"suite": "libero_10", "task_ids": [0], "init_state_ids": [0]}
    }
  ],
  "output_dir": "runs/crossbench"
}
```

- `profiles`：按基准覆盖本次读取的基准 Skill profile（默认用 config）；例如把
  LIBERO 指到两工具常驻 `vlm` profile，本节点就按 `mode=resident_vlm` 适配、
  不启停 policy Session。
- `cases`（内联）与 `case_ids`（选 config 里的）互斥；例如只选配置中的第二组时传 `{"case_ids":["case_002"]}`。
- 一次 run 内按平台并行：每组只派发到绑定的平台；`result.outputs`
  含 `run_id`、`status`、`complete`、`counts`、`summary`（含按组汇总的 by_case）与
  `run_dir`；主动停止返回 `stopped`，其他 `complete=false` 的情况 `result.status` 为 `failed` 并带 error。

**RSI skill / 策略如何接进这个节点评测**：

- 评测对象是一个 RSI skill / 策略：它的权重与推理节点由三个基准 Skill 各自的
  profile 承载；本节点不加载权重、不改它们的 dataflow 或范式，只读所选基准节点
  制品的 `skill.yaml` + `profiles/<profile>/gateway.yaml` + `dataflow.yaml`
  定位各自 Gateway 地址和 Tool API，按组向绑定的平台发起请求。
- RSI skill/策略作为调用方时，用 PAOS 的 `ForgeToolClient`（或 `forge_tool_*`
  桥接工具）把 base URL 指向本节点（如 `http://127.0.0.1:8090`），按
  `describe → run session → 轮询 status/result（→ stop）` 的同一套评测流程调用；
  `arguments.profiles` 用于指定三个基准 Skill 当前各跑的 profile（决定读取的
  Tool 面和是否启 policy Session）。
- 节点内部依旧执行全部适配：读基准节点元数据、按 `paradigms.py` 硬编码条件生成
  run 参数并校验、并发调用所选基准节点、保留原始返回并按 Case 组汇总。

Python 调用示例（PAOS 同一套 `ForgeToolClient`）：

```python
import asyncio
from PhyAgentOS.forge.tool_client import ForgeToolClient


async def main():
    async with ForgeToolClient("http://127.0.0.1:8090", timeout_s=30.0) as client:
        tools = await client.list_tools()
        print([t["tool_id"] for t in tools["data"]["tools"]])

        await client.get_tool_context("crossbench.benchmark.describe")
        described = await client.invoke_query_tool("crossbench.benchmark.describe", {})
        print(described["data"]["response"]["benchmarks"].keys())

        started = await client.start_session("crossbench.benchmark.run", {})
        invocation_id = started["data"]["invocation_id"]
        while True:
            status = await client.invocation_status(invocation_id)
            phase = status["data"]["phase"]
            if phase not in {"dispatching", "accepted", "running"}:
                break
            await asyncio.sleep(2)

        result = await client.invocation_result(invocation_id)
        print(result["data"]["result"]["outputs"]["counts"])


asyncio.run(main())
```

PowerShell 直接发 HTTP 示例：

```powershell
$base = "http://127.0.0.1:8090"
$body = @{ arguments = @{} } | ConvertTo-Json -Depth 6
$started = Invoke-RestMethod -Method Post -Uri "$base/tools/crossbench.benchmark.run:invoke" -ContentType "application/json" -Body $body
$inv = $started.data.invocation_id
do {
  Start-Sleep -Seconds 2
  $status = Invoke-RestMethod -Uri "$base/invocations/$inv"
} while ($status.data.phase -eq "running")
Invoke-RestMethod -Uri "$base/invocations/$inv/result" | ConvertTo-Json -Depth 8
```

便捷历史接口仍保留：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/health` | 健康检查 + 已配置节点的 skill/profile 信息 |
| `GET` | `/v1/plan?case=<id>` | 离线派发计划（不连节点） |
| `POST` | `/v1/describe` | 预检：返回已配置节点 tool context 与 describe 原始快照 |
| `POST` | `/v1/runs` | 发起一次跨基准评测（202 返回 `run_id`，请求体可带 `profiles`） |
| `GET` | `/v1/runs` | 已提交 run 列表 |
| `GET` | `/v1/runs/{run_id}` | run 状态：`running` / `completed` / `failed` / `stopped` |
| `GET` | `/v1/runs/{run_id}/result` | 结果：`202 pending` → `200 available`（含完整 summary） |

所有路径统一信封：成功 `{"ok": true, "data": ...}`；失败
`{"ok": false, "error": {"type", "code", "message", "retryable"}}`。

Python 接口：

```python
from crossbench_eval.config import load_config
from crossbench_eval.runner import CrossBenchRunner

runner = CrossBenchRunner(load_config("config.yaml"))
plan = runner.plan()              # 离线派发计划
report = runner.describe()        # 预检（连节点）
outcome = runner.run()            # 执行
print(outcome.summary["complete"], outcome.run_dir)
```

## 配置

见 [`config.example.yaml`](config.example.yaml)（复制为 `config.yaml` 后修改）。要点：

- 未安装的平台请从 `benchmarks` 和各组绑定中一起移除。加载配置时检查声明的所有目录。独立的 `describe` 预检查询全部已配置平台，`plan` 和 `run` 只处理选中组涉及的平台。
- `benchmarks.<name>.skill_root`：指向解包后的基准节点 skill 制品目录（只读取其中的
  YAML 元数据，不复制源码）；`profile` 指定该基准 Skill 当前承载被测策略的 profile
  （如 `smolvla`、`vlm`），本节点据此读取对应的 Tool 面。
- `gateway_url` 缺省从 `skill.yaml` 的 `gateway_url` 读取；可在配置中覆盖。
- `benchmarks.<name>.defaults`：`num_runs` / `max_steps` / `seed` 的缺省值。
- `cases`：每个 case 至少绑定一个已配置的平台；
  `task_ids` / `init_state_ids` 必须显式写出（int 列表或 `"0-2,5"` 范围串），
  不允许省略、`null` 或 `all`（避免漏配变成整库全量评测）。
- `run.poll_interval_s` / `case_timeout_s` 等控制轮询与超时；超时会发 Session
  `stop` 并在 `stop_grace_s` 内收终态。

## 各评测节点的硬编码范式条件

| 节点 | 工具（从 skill `gateway.yaml` 读取并校验） | describe 参数 | run 参数与条件 | 流程 |
| --- | --- | --- | --- | --- |
| RoboDojo | `robodojo.benchmark.describe`(query)、`robodojo.benchmark.run`(session)、`robodojo.policy`(session) | 无参数 | `task_ids, init_state_ids, num_runs, max_steps, seed`；**无 `suite`**，且不能在 run 时切换 suite（case 写了 suite 只做一致性校验，不一致报错）；`max_steps ≤ 2000` | 启动 policy Session 等到 `running` → 逐 case describe → run Session → 轮询 `completed/failed/stopped/cancelled/unknown` → 取 result → 最后 stop policy |
| RoboTwin | `robotwin.benchmark.describe`(query)、`robotwin.benchmark.run`(session)、`robotwin.policy`(session) | 无参数 | `suite` **必填**且只能 `robotwin`；`num_runs` 只能 `1`；`max_steps ≤ 1800`；`task_ids, init_state_ids, seed` | 同上 |
| LIBERO | `libero.benchmark.describe`(query)、`libero.benchmark.run`(session)、`libero.policy`(session) | 可选 `{"suite": ...}` | 可选 `suite`（白名单来自 describe 的 `suites` 或 `libero_10/spatial/object/goal`；省略用节点默认 suite）；`task_ids, init_state_ids, num_runs, max_steps, seed` | 同上，describe 按 suite 缓存 |

所有节点都会用 describe 返回的 `tasks[].num_init_states` 与 `limits`
（`max_total_episodes`、`max_max_steps`）做越界前校验。

**profile 范式支持**：

- 标准三工具 profile（如 `smolvla` / `pi05` / `g05` / `act` / `lingbot_va` ……）：
  启动 `*.policy` Session。
- 独立 `vlm` profile（两工具，只有 describe/run）：读取 skill 信息后识别为
  `mode=resident_vlm`，不启动/停止 policy Session。
- LIBERO 的 `vlm_*` 等 7 工具 checkpoint 监督范式（`vla.*` / `vision.*`）：
  **明确拒绝**（`UnsupportedParadigmError`），本框架不改写它的范式；如要接，
  需另写该范式的驱动。
- skill 制品目录、skill 名、profile、ToolSpec 或 dataflow 节点对不上时，在
  对应 lane 直接报错并落盘。

## 输出与结果读取

Forge 调用完成后，从 `GET /invocations/{id}/result` 的 JSON 响应中读取：

```python
summary = response["data"]["result"]["outputs"]["summary"]
entry = summary["by_case"]["case_001"]["libero"]
print(entry["status"], entry["batch_status"], entry["success_rate"])
```

磁盘上的 `summary.json` 与上述 `summary` 内容相同。原有 `results` 列表保留。
`by_case` 按 Case ID 和平台名索引同一份明细，只列本次选中的组合。

| 明细字段 | 含义 |
|---|---|
| `batch_run_id` | 平台返回的 run_id。顶层 run_id 标识整个跨平台批次 |
| `batch_status` | 平台返回的 status，例如 succeeded、partial、failed、stopped |
| `completed_episodes`、`total_episodes` | 平台已完成和计划执行的回合数 |
| `success_rate` | 原生成功率，保留 0 和 null 的区别。零回合时不能据此判定机器人失败 |
| `result_file` | 平台提供的详细结果路径，可能位于远端。本节点不读取该文件 |
| `failure_summary` | 平台返回的异常摘要，可为空 |

明细的 `raw_file` 相对于本次运行目录，指向调度节点保存的调用记录。
Skill 加载失败时也会保存对应的错误记录。`timed_out` 表示调度到达执行时限后发起停止，
用户主动停止时为 `false`。停止后等待超出宽限期会单独记录在 `error` 中。

每条原生结果必须包含上述七个字段。平台编号须为非空字符串，批次状态须为
`succeeded`、`failed`、`partial` 或 `stopped`。回合数须为整数，计划数至少为 1，
完成数介于 0 和计划数之间。统一接口接受 0 到 1 的成功率或 `null`，结果路径和失败摘要
接受字符串或 `null`。字段缺失或非法时，明细 `status` 为 `error`，问题字段在汇总中为
`null`，原始记录保留原值。已有的调用异常优先显示。

`counts` 和 `complete` 统计是否收齐通过校验的记录。平台返回合法的 `failed`、`partial`
或 `stopped` 批次也可能计为 `ok`，即使完成回合数为零。判断实验完成情况时还需查看
`batch_status`、`completed_episodes` 和 `total_episodes`。
单个平台调用出错导致结果不齐时，Forge 返回 `failed`，其余平台的结果仍可从
`outputs.summary.by_case` 读取。主动停止沿用 `stopped`。本版不计算跨平台综合成功率。


```text
<output_dir>/<run_id>/
├── manifest.json                        本次 run 的配置与 cases 快照
├── capabilities/<bench>/<key>.json      describe 原始返回（default / suite-<name>）
├── cases/<case_id>/<benchmark>.json     该节点 run 的原始记录
├── lanes/<benchmark>.json               该 lane 的基准节点元数据、错误与文件索引
└── summary.json                         按 Case 组汇总和调度记录
```

`cases/<case_id>/<benchmark>.json` 关键字段：

```json
{
  "schema_version": "0.1",
  "case_id": "case_001",
  "benchmark": "robodojo",
  "skill": {"name": "robodojo", "version": "0.4.14", "profile": "smolvla",
            "gateway_url": "http://127.0.0.1:19011"},
  "describe_arguments": {},
  "run_arguments": {"task_ids": [0], "init_state_ids": [0], "num_runs": 1,
                    "max_steps": 700, "seed": 0},
  "invocation_id": "...",
  "start_response": {"invocation_id": "...", "phase": "running"},
  "terminal_phase": "completed",
  "terminal_result": {"status": "available", "result": {"status": "succeeded",
                      "outputs": {"run_id": "...", "status": "succeeded",
                                  "completed_episodes": 1, "total_episodes": 1,
                                  "success_rate": 1.0, "result_file": "...",
                                  "failure_summary": null}}},
  "timed_out": false,
  "error": null
}
```

- `terminal_result` 是 Gateway `GET /invocations/{id}/result` 的 `data` 原样；
  三个节点的结果格式不同也不做换算。
- 单个平台未取得终态结果时，记录该 (case, benchmark) 的
  `error`，其它节点/其它 case 继续；`summary.json` 的 `complete` 为 `false`
  并列出错误项。
- 本节点不计算跨基准统一分数、不把单批结果当官方完整榜单成绩。

## 自检

```bash
bash scripts/check.sh
# 使用模拟 Gateway 覆盖单平台、双平台和三平台任务组
```

其中包含并发测试：用 `threading.Barrier(3)` 要求三个评测节点的 `run` 调用同时
到达，验证三平台任务组的并发派发；以及 PAOS Forge Tool API 测试：
`/tools`、`/tools/{id}`、`/tools/{id}/context`、`describe:invoke`、`run` session、
`/invocations/{id}` / `/result` / `/stop`、`profiles` 覆盖（常驻 `vlm` 不启 policy）。

另外注意：`tests/conftest.py` 里的 `FakeGateway` 支持 `fail_describe` /
`fail_policy` / `run_barrier` 钩子，可复用来验证错误路径和并发行为。
