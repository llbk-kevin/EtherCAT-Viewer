"""仓库专项实验。无显式 load --live 时只处理本地材料、模型或测试进程。"""
import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys

from . import evidence, faults, milestones, trace
from .compare import compare
from .recording import summarize


def parser():
    cli = argparse.ArgumentParser(description=__doc__, prog="python -m tests.experiments")
    commands = cli.add_subparsers(dest="name", required=True)

    def offline(name, help_text):
        item = commands.add_parser(name, help=help_text, description=help_text)
        item.add_argument("--output", type=Path, help="另存为全新的 UTF-8 JSON 文件，默认只打印")
        return item

    offline("verify", "核对仓库的精选实验与里程碑断言")
    data = offline("trace", "分析本地 ECVT v1/v2 时序，缺失统计与通信异常分列")
    data.add_argument("file", type=Path)
    data.add_argument("--expected-wkc", type=int, required=True, help="本次主站映射给出的实际预期 WKC")
    csv = offline("csv", "核对同名 CSV 和 JSON，汇总整个录制的主机时间、质量和回执")
    csv.add_argument("file", type=Path)
    select = offline("extract", "提取试次摘要供人工审阅。只生成本地候选文件，不操作 Git")
    select.add_argument("source", type=Path, help="新工具的 report.json 或历史 N1 探针目录")
    select.add_argument("--inventory", type=Path, help="历史 N1 试次对应的网卡只读清单")
    difference = offline("compare", "对照两份摘要的实际更新率、长尾、异常、软件与设备条件")
    difference.add_argument("before", type=Path)
    difference.add_argument("after", type=Path)
    cases = offline("faults", "仅运行指定的离线故障组，详细日志和 JUnit 结果写入 logs/experiments")
    cases.add_argument("--group", choices=("all", "native", *faults.SUITES), default="all")
    test_exe = commands.add_parser("package", help="显式运行当前提交本地构建的单文件，两次离线启动与退出")
    test_exe.add_argument("--run-local-exe", action="store_true", required=True,
                          help="仅在信任当前构建和独占 8765 端口时使用，禁止连接实机")
    live = commands.add_parser("load", help="仅实机，启动锁零联合负载。须先关闭占用目标网卡的应用")
    live.add_argument("--live", action="store_true", required=True, help="明确启动所选总线的实机通信")
    live.add_argument("--adapter-guid", required=True)
    live.add_argument("--bus-id", required=True)
    live.add_argument("--period-ms", type=int, default=10)
    live.add_argument("--receive-timeout-us", type=int, help="默认沿用已保存值")
    live.add_argument("--warmup", type=int, default=30, help="联合预热，单位秒，0–300")
    live.add_argument("--seconds", type=int, default=180, help="测量秒数，1–28800")
    live.add_argument("--legacy-port", type=int, default=15600)
    live.add_argument("--extended-port", type=int, default=15700)
    live.add_argument("--max-mib", type=int, default=12288, help="CSV 停止阈值，16–65536 MiB，每秒检查")
    return cli


def execute(args):
    if args.name == "verify":
        return milestones.verify()
    if args.name == "compare":
        return compare(evidence.read_record(args.before), evidence.read_record(args.after))
    if args.name == "trace":
        return trace.analyze(args.file, args.expected_wkc)
    if args.name == "csv":
        return summarize(args.file)
    if args.name == "extract":
        if args.source.is_dir():
            record = evidence.extract(args.source, args.inventory)
            evidence.verify_probe(record)
            return record
        if args.inventory:
            raise ValueError("--inventory 仅用于历史 N1 试次目录")
        return evidence.extract_current(args.source)
    if args.name == "faults":
        return faults.run(args.group)
    if args.name == "load" and args.live:
        from .load import run
        return asyncio.run(run(args))
    if args.name == "package" and args.run_local_exe:
        from .package import run
        return run()
    raise ValueError("未选择有效实验")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = execute(args)
        text = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=1)
        if getattr(args, "output", None):
            with args.output.open("x", encoding="utf-8", newline="\n") as file:
                file.write(text + "\n")
            print("已写入", args.output)
        else:
            print(text)
        return 1 if args.name in ("load", "faults") and not result["passed"] else 0
    except (OSError, ValueError, TypeError, RuntimeError, KeyError, OverflowError, subprocess.SubprocessError) as exc:
        print("实验未完成。", str(exc) or type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
