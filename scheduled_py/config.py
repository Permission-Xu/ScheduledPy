from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def is_frozen_app() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    if is_frozen_app():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def app_command_args(*args: str) -> list[str]:
    if is_frozen_app():
        return [str(Path(sys.executable).resolve()), *args]
    return [sys.executable, "-m", "scheduled_py", *args]


def app_task_action(job_id: str) -> tuple[str, str]:
    command_args = app_command_args("--run-job", job_id)
    return command_args[0], subprocess.list2cmdline(command_args[1:])


APP_ROOT = app_root()
JOBS_DIR = APP_ROOT / "jobs"
DB_PATH = APP_ROOT / "scheduled_py.sqlite3"
TASK_FOLDER = r"\ScheduledPy"
