"""命令行入口：plan / describe / run / serve / evaluate / dora。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .config import load_config
from .errors import ConfigError, CrossBenchError
from .evaluation import build_report, load_design
from .metrics import evaluate_observations
from .runner import CrossBenchRunner
from .server import DEFAULT_HTTP_PORT, serve


def _json_dump(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-c",
        "--config",
        required=True,
        help="跨基准评测配置文件路径（YAML）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crossbench-eval",
        description=(
            "跨基准评测节点：支持 RoboDojo / RoboTwin / "
            "LIBERO 三个评测节点的 Tool API。每组只派发到绑定的平台，原始结果落盘，"
            "按 Case 组汇总原生评测结果，并按自进化经验跨任务泛化评估体系输出总的效果评估。"
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="离线预览：读 skill 信息流并生成每个 case 的派发参数")
    _add_common(p_plan)
    p_plan.add_argument(
        "--case",
        action="append",
        default=None,
        dest="case_ids",
        metavar="CASE_ID",
        help="只预览指定 case（可重复）；缺省全部 case",
    )

    p_describe = sub.add_parser("describe", help="预检：查询已配置节点的 tool context 与 describe 快照")
    _add_common(p_describe)
    p_describe.add_argument(
        "-o",
        "--output",
        default=None,
        help="可选：把原始 describe 报告写到该 JSON 文件",
    )

    p_run = sub.add_parser("run", help="执行跨基准拉取：仅并行调用各组绑定的平台")
    _add_common(p_run)
    p_run.add_argument(
        "--case",
        action="append",
        default=None,
        dest="case_ids",
        metavar="CASE_ID",
        help="只运行指定 case（可重复）；缺省全部 case",
    )
    p_run.add_argument(
        "--evaluation",
        default=None,
        metavar="FILE",
        help="可选：评估观测标注 JSON 文件；run 完成后把原生结果记入 evaluation 台账",
    )

    p_eval = sub.add_parser(
        "evaluate",
        help="按自进化经验跨任务泛化评估体系处理观测，输出逐任务对指标与总的效果评估",
    )
    p_eval.add_argument(
        "-c", "--config", default=None, help="可选：配置文件（用 --study 读台账时需要）"
    )
    p_eval.add_argument(
        "--study", default=None, metavar="STUDY_ID", help="评估 study_id（读取台账观测）"
    )
    p_eval.add_argument(
        "--observations",
        default=None,
        metavar="FILE",
        help="观测 JSON 文件（列表，或 {observations, design} 对象）",
    )
    p_eval.add_argument(
        "--design", default=None, metavar="FILE", help="可选：评估设计 JSON 文件"
    )
    p_eval.add_argument(
        "-o", "--output", default=None, metavar="FILE", help="可选：把评估报告写到该 JSON 文件"
    )

    p_serve = sub.add_parser(
        "serve", help="启动 HTTP 节点接口，供 agent/编排层直接调用（后台 run + 轮询结果）"
    )
    _add_common(p_serve)
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_serve.add_argument(
        "--port",
        type=int,
        default=DEFAULT_HTTP_PORT,
        help=f"监听端口（默认 {DEFAULT_HTTP_PORT}）",
    )

    p_dora = sub.add_parser(
        "dora",
        help="作为 Dora / PAOS Forge ToolEndpoint provider 运行（配置在 YAML 的 dora: 段）",
    )
    p_dora.add_argument(
        "-c",
        "--config",
        default=None,
        help="跨基准评测 YAML（默认 configs/crossbench.yaml 或环境变量 CROSSBENCH_CONFIG）",
    )
    p_dora.add_argument(
        "--check-config",
        action="store_true",
        help="离线校验 Dora 与核心配置结构，不连接 Dora / 不访问评测节点",
    )

    return parser


def _print_log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def cmd_plan(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    runner = CrossBenchRunner(config, log=None)
    _json_dump(runner.plan(case_ids=args.case_ids))
    return 0


def cmd_describe(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    runner = CrossBenchRunner(config, log=None)
    report = runner.describe()
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _json_dump(report)
    return 0


def _load_json_file(path: str, what: str) -> Any:
    target = Path(path)
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"读取{what}失败 ({target}): {exc}") from exc


def cmd_run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    runner = CrossBenchRunner(config, log=_print_log)
    evaluation = None
    if args.evaluation:
        evaluation = _load_json_file(args.evaluation, " evaluation 标注")
    outcome = runner.run(case_ids=args.case_ids, evaluation=evaluation)
    _json_dump(outcome.summary)
    return 0 if outcome.summary["complete"] else 1


def cmd_evaluate(args: argparse.Namespace) -> int:
    observations: Any = None
    design: Any = None
    if args.observations:
        raw = _load_json_file(args.observations, "观测文件")
        if isinstance(raw, dict) and "observations" in raw:
            unknown = sorted(set(raw) - {"observations", "design"})
            if unknown:
                raise ConfigError(
                    f"观测文件含不支持的键 {unknown}；只允许 ['design', 'observations']"
                )
            observations = raw["observations"]
            if design is None:
                design = raw.get("design")
        else:
            observations = raw
    if args.design:
        design = _load_json_file(args.design, "评估设计文件")
    if observations is None and args.study is None:
        raise ConfigError("evaluate 需要 --study 或 --observations")
    if observations is not None:
        if design is None and args.study is not None and args.config:
            output_dir = load_config(args.config).run.output_dir
            design = load_design(output_dir, args.study)
        report = evaluate_observations(observations, design)
    else:
        if not args.config:
            raise ConfigError("读取 --study 台账需要同时提供 -c/--config 以定位 output_dir")
        output_dir = load_config(args.config).run.output_dir
        if design is None:
            design = load_design(output_dir, args.study)
        report = build_report(
            output_dir, study_id=args.study, observations=None, design=design
        )
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    _json_dump(report)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    serve(config, host=args.host, port=args.port, log=_print_log)
    return 0


def cmd_dora(args: argparse.Namespace) -> int:
    import importlib

    dora_main = importlib.import_module("crossbench_eval.dora.main").main
    argv: list[str] = []
    if args.config:
        argv.extend(["--config", args.config])
    if args.check_config:
        argv.append("--check-config")
    return int(dora_main(argv))


def _force_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8")
            except Exception:  # noqa: BLE001 - 某些流不支持 reconfigure
                pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "plan": cmd_plan,
        "describe": cmd_describe,
        "run": cmd_run,
        "serve": cmd_serve,
        "evaluate": cmd_evaluate,
        "dora": cmd_dora,
    }
    try:
        return handlers[args.command](args)
    except CrossBenchError as exc:
        print(f"[crossbench-eval] ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("[crossbench-eval] interrupted", file=sys.stderr)
        return 130


__all__ = ["build_parser", "main"]
