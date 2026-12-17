# crossbench-eval-node

用于 RSI 研究的**跨基准评测节点**：按三个 skill 制品的信息流，**同时**拉取
RoboDojo / RoboTwin / LIBERO 三个评测节点的评测 API。每个 case 都会同时放进
三个评测节点评测；三个节点返回的原始结果原样落盘，**不做跨基准口径统一**。

本仓库**不包含**三个评测节点的源码、二进制或权重，只读取三个 Skill 制品里的
元数据（`skill.yaml` / `profiles/<profile>/gateway.yaml` / `dataflow.yaml`），
然后直接通过各自的 **Forge Gateway HTTP Tool API** 发起评测：

| 评测节点 | Skill 制品（本机解包目录） | Gateway 默认地址 | Skill 内 profile |
| --- | --- | --- | --- |
| RoboDojo | `robodojo-0.4.14` | `http://127.0.0.1:19011` | `smolvla` 等 |
| RoboTwin | `robotwin-benchmark-0.4.16` | `http://127.0.0.1:19132` | `smolvla` 等 |
| LIBERO | `libero-0.5.16` | `http://127.0.0.1:19003` | `smolvla` 等 |

## 节点边界

- **只负责拉取评测**：启动/停止三个 Skill（`paos skill start/stop`）不在此仓库；
  评测仿真环境、策略、权重、场景资产都在三个 Skill/节点侧。
- **不改范式**：不同节点参数 schema、调用顺序条件不同，全部**写死**在
  [`paradigms.py`](src/crossbench_eval/paradigms.py) 的 benchmark 分支里。
- **每个 case 三个节点都跑**：配置校验要求每个 case 同时具备
  `robodojo` / `robotwin` / `libero` 三个绑定，缺一个直接报错。
- **不统一结果**：每个 (case, benchmark) 的终端返回原样保存；`summary.json`
  只做拉取状态索引，不合并分数、不重新判分、不跨节点聚合。

```text
                   config.yaml（三个 skill 信息 + cases）
                                │
              ┌─────────────────┼─────────────────┐
              ▼                 ▼                 ▼
        robodojo lane     robotwin lane      libero lane      3 条 lane 并行
              │                 │                 │
  skills.py：读三个 skill 制品的 skill.yaml + profiles/<profile>/gateway.yaml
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
                                ▼
        runs/crossbench/<run_id>/cases/<case_id>/<benchmark>.json
                    （原始返回，不做统一）
```

## 目录

```text
src/crossbench_eval/
├── gateway.py      Forge Gateway Tool API 同步 HTTP 客户端（Query / Session / 结果）
├── skills.py       读 skill 制品的信息流：gateway_url、ToolSpec、dataflow 节点
├── paradigms.py    三个评测节点的硬编码范式适配（参数、suite、上限、校验）
├── config.py       配置/case 校验：三个节点都必须配置，每个 case 必须三绑定
├── runner.py       三条 lane 并行拉取、轮询终态、原始结果落盘、summary 索引
└── cli.py          plan / describe / run 三个命令
config.example.yaml 配置模板（已指向本机三个制品解包目录）
tests/              37 个单测（fake gateway，不连真实节点）
scripts/check.sh    纯逻辑自检
```

## 安装

```bash
pip install -e .          # 或者直接 PYTHONPATH=src python -m crossbench_eval ...
```

依赖：Python ≥ 3.10、`httpx`、`PyYAML`。

## 使用

三个 Skill 需要先在能访问其 Gateway 的机器上启动好（Gateway Tool API 可用）。
如果节点跑在远端服务器，可通过 SSH 端口转发或把配置里的 `gateway_url` 改成可达地址。

```bash
# 1) 离线预览：读三个 skill 信息流 + 生成每个 case 的派发参数（不连节点）
python -m crossbench_eval plan -c config.example.yaml

# 2) 预检：查三个节点的 tool context 与默认 describe 原始快照
python -m crossbench_eval describe -c config.example.yaml -o describe_report.json

# 3) 执行：三条 lane 并行，每个 case 同时进三个评测节点；原始结果落盘
python -m crossbench_eval run -c config.example.yaml

# 只跑部分 case（仍然进三个评测节点）
python -m crossbench_eval run -c config.example.yaml --case case_001
```

`run` 退出码：全部 (case × benchmark) 都拉到终态结果为 `0`，否则 `1`。

Python 接口：

```python
from crossbench_eval.config import load_config
from crossbench_eval.runner import CrossBenchRunner

runner = CrossBenchRunner(load_config("config.example.yaml"))
plan = runner.plan()              # 离线派发计划
report = runner.describe()        # 预检（连节点）
outcome = runner.run()            # 执行
print(outcome.summary["complete"], outcome.run_dir)
```

## 配置

见 [`config.example.yaml`](config.example.yaml)。要点：

- `benchmarks.<name>.skill_root`：指向解包后的 skill 制品目录（只读取其中的 YAML
  元数据，不复制源码）；`profile` 选择该 Skill 的 profile（如 `smolvla`、`vlm`）。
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
├── lanes/<benchmark>.json               该 lane 的 skill 信息流、错误与文件索引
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
# 37 passed（fake gateway 模拟三个节点的 Gateway Tool API）
```
