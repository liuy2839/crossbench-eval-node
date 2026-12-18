"""命令行入口：plan / describe / run。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .config import load_config
from .errors import CrossBenchError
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
            "跨基准评测节点：按三个 skill 的信息流同时拉取 RoboDojo / RoboTwin / "
            "LIBERO 三个评测节点的 Tool API。每个 case 同时进三个节点，原始结果落盘，"
            "不做口径统一。"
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

    p_describe = sub.add_parser("describe", help="预检：查询三个节点的 tool context 与 describe 快照")
    _add_common(p_describe)
    p_describe.add_argument(
        "-o",
        "--output",
        default=None,
        help="可选：把原始 describe 报告写到该 JSON 文件",
    )

    p_run = sub.add_parser("run", help="执行跨基准拉取：三个节点并行，每个 case 都进三个节点")
    _add_common(p_run)
    p_run.add_argument(
        "--case",
        action="append",
        default=None,
        dest="case_ids",
        metavar="CASE_ID",
        help="只运行指定 case（可重复）；缺省全部 case。仍然会同时进三个评测节点",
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


def cmd_run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    runner = CrossBenchRunner(config, log=_print_log)
    outcome = runner.run(case_ids=args.case_ids)
    _json_dump(outcome.summary)
    return 0 if outcome.summary["complete"] else 1


def cmd_serve(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    serve(config, host=args.host, port=args.port, log=_print_log)
    return 0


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
    handlers = {"plan": cmd_plan, "describe": cmd_describe, "run": cmd_run, "serve": cmd_serve}
    try:
        return handlers[args.command](args)
    except CrossBenchError as exc:
        print(f"[crossbench-eval] ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("[crossbench-eval] interrupted", file=sys.stderr)
        return 130


__all__ = ["build_parser", "main"]
