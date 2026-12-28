from __future__ import annotations

import argparse

from . import runner


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ScheduledPy desktop app and job runner.")
    parser.add_argument("--run-job", metavar="JOB_ID", help="Run one ScheduledPy job and exit.")
    parser.add_argument(
        "--only",
        metavar="SUBTASK",
        help="只执行入口脚本的指定子任务：名称或 1 起的序号，多个用逗号分隔。",
    )
    args = parser.parse_args(argv)

    if args.run_job:
        return runner.run_job(args.run_job, only=args.only)

    from .app import main as app_main

    app_main()
    return 0

