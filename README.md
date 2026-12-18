# crossbench-eval-node

用于 RSI 研究的**跨基准评测节点**：评测对象是**一个 RSI skill / 一个策略**，
把同一个策略同时放到 RoboDojo / RoboTwin / LIBERO 三个基准上评测。节点并行
拉取三个基准评测节点的评测 API，每个 case 同时进三个基准节点；三个节点返回的
原始结果原样落盘，**不做跨基准口径统一**。调用方式支持 CLI（`plan/describe/run`）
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
- **每个 case 三个基准节点都跑**：配置校验要求每个 case 同时具备
  `robodojo` / `robotwin` / `libero` 三个绑定，缺一个直接报错。
- **不统一结果**：每个 (case, benchmark) 的终端返回原样保存；`summary.json`
  只做拉取状态索引，不合并分数、不重新判分、不跨节点聚合。

```text
              config.yaml（三个基准节点元数据 + cases；同一被测策略）
                                │
              ┌─────────────────┼─────────────────┐
              ▼                 ▼                 ▼
        robodojo lane     robotwin lane      libero lane      3 条 lane 并行
              │                 │                 │
  skills.py：读三个基准节点制品的 skill.yaml + profiles/<profile>/gateway.yaml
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
                    （原始返回，不做统一）
```

## 内部适配与拉取（全部在节点内部）

外部（CLI 或 HTTP）只需要提交 case（或直接发一次跨基准 run）；**怎么读三个基准
节点的 Toolspec/元数据、怎么按不同节点范式适配、怎么并行拉取，全部在节点内部**：

1. `config.py`：校验每个 case 必须同时带 `robodojo` / `robotwin` / `libero` 绑定。
2. `runner.py`：为三个基准节点各起一条 lane（线程），**同一个 case 同时送进三个
   基准评测节点**。
3. `skills.py`：读三个基准节点制品的 `skill.yaml` + `profiles/<profile>/gateway.yaml`
   + `profiles/<profile>/dataflow.yaml`，得到 `gateway_url`、实际 ToolSpec
   （`*.benchmark.describe` / `*.benchmark.run` / `*.policy`）以及是标准三工具
   （需启停 policy Session）还是常驻 `vlm` 两工具。
4. `paradigms.py`：按基准节点的硬编码分支生成 describe/run 参数并校验
   （RoboDojo 无 suite 且不能切 suite；RoboTwin 必填 suite=robotwin / num_runs=1 /
   max_steps≤1800；LIBERO suite 可选并按 suite 缓存 describe；+ describe 的
   task / init_state / limits 越界检查）。
5. `gateway.py`：直接调各自 Forge Gateway HTTP Tool API（Query / Session / 结果）。
6. `runner.py`：轮询 Session 到终态，原始返回原样写入
   `cases/<case_id>/<benchmark>.json`；`summary.json` 只做拉取状态索引。

## 目录

```text
src/crossbench_eval/
├── gateway.py      Forge Gateway Tool API 同步 HTTP 客户端（Query / Session / 结果）
├── skills.py       读基准节点制品元数据：gateway_url、ToolSpec、dataflow 节点
├── paradigms.py    三个评测节点的硬编码范式适配（参数、suite、上限、校验）
├── config.py       配置/case 校验：三个节点都必须配置，每个 case 必须三绑定
├── runner.py       三条 lane 并行拉取、轮询终态、原始结果落盘、summary 索引
├── server.py       PAOS Forge Tool API（describe/run/status/result/stop）+ /v1 便捷接口
└── cli.py          plan / describe / run / serve 四个命令
config.example.yaml 配置模板（skill_root 为相对配置文件的 skills/...）
tests/              49 个单测（fake gateway，不连真实节点）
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

### 1) 准备三个基准节点和配置

仓库不附带三个基准 Skill 制品（`robodojo-0.4.14` / `robotwin-benchmark-0.4.16` /
`libero-0.5.16`），需要从 PAOS 制品提供方获取并解包到配置同目录的 `skills/`：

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
- 三个基准 Skill 需先在能访问其 Gateway 的机器上由 PAOS 启动好
  （`paos skill start ... --profile ...`，Gateway Tool API 可用）。
- 如果三个 Gateway 不在本机，在 `config.yaml` 对应 benchmark 下加
  `gateway_url: http://<host>:19011`（另两个默认端口 19132 / 19003），
  或用 `ssh -L 19011:127.0.0.1:19011 <host>` 之类转发到本地。

### 2) 运行

```bash
# 离线预览：读三个基准节点元数据 + 生成每个 case 的派发参数（不连节点）
python -m crossbench_eval plan -c config.yaml

# 预检：查三个节点的 tool context 与默认 describe 原始快照
python -m crossbench_eval describe -c config.yaml -o describe_report.json

# 执行：三条 lane 并行，每个 case 同时进三个评测节点；原始结果落盘
python -m crossbench_eval run -c config.yaml

# 只跑部分 case（仍然进三个评测节点）
python -m crossbench_eval run -c config.yaml --case case_001
```

`run` 退出码：全部 (case × benchmark) 都拉到终态结果为 `0`，否则 `1`。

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
| `crossbench.benchmark.describe` | query | 三个基准评测节点实时 describe 原始能力 + 各自节点元数据；只读，不启动评测 |
| `crossbench.benchmark.run` | session | 对一个被测策略发起一次跨基准评测（参数可全部省略 = 跑配置里的 cases）；返回 `invocation_id`，轮询 status/result，支持 stop |

短名别名 `benchmark.describe` / `benchmark.run` 也可解析（每次返回 canonical id）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/tools` | Tool 列表（`tool_id`、`endpoint_id`、`operation`、`semantics`、`available`） |
| `GET` | `/tools/{tool_id}` | ToolSpec |
| `GET` | `/tools/{tool_id}/context` | ToolContext（`ready: true`、`binding_error: null`） |
| `POST` | `/tools/benchmark.controller/{operation}:invoke` | Query 调用：`describe` → 200，`response` 为三节点快照 |
| `POST` | `/tools/{tool_id}:invoke` | Session 调用：`run` → 202 `{"invocation_id", "phase": "running"}` |
| `GET` | `/invocations/{invocation_id}` | `phase`：`running` / `completed` / `failed` / `stopped` |
| `GET` | `/invocations/{invocation_id}/result` | `202 {"status": "pending"}` → `200 {"status": "available", "result": {"status", "outputs"}}` |
| `POST` | `/invocations/{invocation_id}/stop` | 请求 stop（case/episode 边界生效）；`stop_status` 为 `accepted` 或 `terminal` |

`crossbench.benchmark.run` 的 `arguments`（全部可选，`{}` 即可跑配置的 cases）：

```json
{
  "profiles": {"libero": "vlm"},
  "case_ids": ["case_001"],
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
- `cases`（内联）与 `case_ids`（选 config 里的）互斥；每个 case 仍必须同时带
  `robodojo` / `robotwin` / `libero` 三个绑定。
- 一次 run 内三条 lane 并行：每个选中 case 同时送进三个评测节点；`result.outputs`
  含 `run_id`、`status`、`complete`、`counts`、`summary`（原始结果索引）与
  `run_dir`；`complete=false` 时 `result.status` 为 `failed` 并带 error。

**RSI skill / 策略如何接进这个节点评测**：

- 评测对象是一个 RSI skill / 策略：它的权重与推理节点由三个基准 Skill 各自的
  profile 承载；本节点不加载权重、不改它们的 dataflow 或范式，只读三个基准节点
  制品的 `skill.yaml` + `profiles/<profile>/gateway.yaml` + `dataflow.yaml`
  定位各自 Gateway 地址和 Tool API，把同一批 case 同时送进三个基准节点。
- RSI skill/策略作为调用方时，用 PAOS 的 `ForgeToolClient`（或 `forge_tool_*`
  桥接工具）把 base URL 指向本节点（如 `http://127.0.0.1:8090`），按
  `describe → run session → 轮询 status/result（→ stop）` 的同一套评测流程调用；
  `arguments.profiles` 用于指定三个基准 Skill 当前各跑的 profile（决定读取的
  Tool 面和是否启 policy Session）。
- 节点内部依旧执行全部适配：读基准节点元数据、按 `paradigms.py` 硬编码条件生成
  run 参数并校验、并发拉取三个基准节点、原始返回原样落盘（不做口径统一）。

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
| `GET` | `/health` | 健康检查 + 三个节点的 skill/profile 信息 |
| `GET` | `/v1/plan?case=<id>` | 离线派发计划（不连节点） |
| `POST` | `/v1/describe` | 预检：返回三个节点 tool context 与 describe 原始快照 |
| `POST` | `/v1/runs` | 发起一次跨基准评测（202 返回 `run_id`，请求体可带 `profiles`） |
| `GET` | `/v1/runs` | 已提交 run 列表 |
| `GET` | `/v1/runs/{run_id}` | run 状态：`running` / `completed` / `failed` / `stopped` |
| `GET` | `/v1/runs/{run_id}/result` | 结果：`202 pending` → `200 available`（含原始 summary） |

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

- `benchmarks.<name>.skill_root`：指向解包后的基准节点 skill 制品目录（只读取其中的
  YAML 元数据，不复制源码）；`profile` 指定该基准 Skill 当前承载被测策略的 profile
  （如 `smolvla`、`vlm`），本节点据此读取对应的 Tool 面。
- `gateway_url` 缺省从 `skill.yaml` 的 `gateway_url` 读取；可在配置中覆盖。
- `benchmarks.<name>.defaults`：`num_runs` / `max_steps` / `seed` 的缺省值。
- `cases`：每个 case 必须有 `robodojo` / `robotwin` / `libero` 三个绑定；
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

## 输出（原始结果，不做统一）

```text
<output_dir>/<run_id>/
├── manifest.json                        本次 run 的配置与 cases 快照
├── capabilities/<bench>/<key>.json      describe 原始返回（default / suite-<name>）
├── cases/<case_id>/<benchmark>.json     该节点 run 的原始记录
├── lanes/<benchmark>.json               该 lane 的基准节点元数据、错误与文件索引
└── summary.json                         逐 (case, benchmark) 拉取状态索引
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
- 单个 case 失败（参数被节点拒绝、超时等）只记录该 (case, benchmark) 的
  `error`，其它节点/其它 case 继续；`summary.json` 的 `complete` 为 `false`
  并列出错误项。
- 本节点不计算跨基准统一分数、不把单批结果当官方完整榜单成绩。

## 自检

```bash
bash scripts/check.sh
# 49 passed（fake gateway 模拟三个节点的 Gateway Tool API）
```

其中包含并发测试：用 `threading.Barrier(3)` 要求三个评测节点的 `run` 调用同时
到达，证明一次 case 调用会让三个节点并发开始评测；以及 PAOS Forge Tool API 测试：
`/tools`、`/tools/{id}`、`/tools/{id}/context`、`describe:invoke`、`run` session、
`/invocations/{id}` / `/result` / `/stop`、`profiles` 覆盖（常驻 `vlm` 不启 policy）。

另外注意：`tests/conftest.py` 里的 `FakeGateway` 支持 `fail_describe` /
`fail_policy` / `run_barrier` 钩子，可复用来验证错误路径和并发行为。
