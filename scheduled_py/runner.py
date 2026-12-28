from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import hashlib
import json
import os
import shlex
import subprocess
import sys
import traceback
from pathlib import Path

from . import db
from .notifications import send_email_notification, send_notification


def split_args(value: str) -> list[str]:
    if not value.strip():
        return []
    if os.name != "nt":
        return shlex.split(value)

    command_line_to_argv = ctypes.windll.shell32.CommandLineToArgvW
    command_line_to_argv.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    command_line_to_argv.restype = ctypes.POINTER(ctypes.c_wchar_p)
    argc = ctypes.c_int()
    argv = command_line_to_argv(value, ctypes.byref(argc))
    if not argv:
        raise ValueError(f"Cannot parse args: {value}")
    try:
        return [argv[i] for i in range(argc.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(argv)


def venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    env.setdefault("PYTHONUNBUFFERED", "1")
    if extra:
        env.update(extra)
    return env


def run_checked(cmd: list[str], log_handle, cwd: Path | None = None) -> None:
    log_handle.write(f"$ {subprocess.list2cmdline(cmd)}\n")
    log_handle.flush()
    process = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        env=child_env(),
        text=True,
    )
    exit_code = process.wait()
    log_handle.flush()
    if exit_code != 0:
        raise RuntimeError(f"Command failed with exit code {exit_code}: {cmd[0]}")


def requirement_files(source_dir: Path, script: Path) -> list[Path]:
    candidates = [source_dir / "requirements.txt", script.parent / "requirements.txt"]
    seen: set[Path] = set()
    result: list[Path] = []
    for path in candidates:
        resolved = path.resolve()
        if path.exists() and resolved not in seen:
            seen.add(resolved)
            result.append(path)
    return result


def prepare_python(job: dict, log_handle, script: Path) -> Path:
    if not int(job.get("use_venv", 1)):
        return Path(job["python_exe"])

    job_dir = Path(job["job_dir"])
    source_dir = Path(job["source_dir"])
    venv_dir = job_dir / "venv"
    py = venv_python(venv_dir)

    if not py.exists():
        log_handle.write(f"Creating venv: {venv_dir}\n")
        log_handle.flush()
        run_checked([job["python_exe"], "-m", "venv", str(venv_dir)], log_handle)

    for requirements in requirement_files(source_dir, script):
        req_hash = sha256_file(requirements)
        marker_name = hashlib.sha256(str(requirements.relative_to(source_dir)).encode("utf-8")).hexdigest()[:12]
        marker = job_dir / f".requirements-{marker_name}.sha256"
        previous_hash = marker.read_text(encoding="utf-8").strip() if marker.exists() else ""
        if previous_hash != req_hash:
            log_handle.write(f"Installing requirements: {requirements}\n")
            log_handle.flush()
            run_checked([str(py), "-m", "pip", "install", "-r", str(requirements)], log_handle)
            marker.write_text(req_hash, encoding="utf-8")

    return py


def missing_script_message(source_dir: Path, script: Path, job: dict) -> str:
    lines = [
        f"Entry script not found: {script}",
        "",
        "可能原因:",
        "1. 这个任务目录里的 source 文件夹被删除或移动了。",
        "2. 创建任务时只复制了单个 py，没有复制它依赖的项目目录。",
        "3. 入口脚本路径和项目目录不匹配。",
        "",
        f"Job: {job['name']}",
        f"Source dir: {source_dir}",
        f"Entry script: {job['entry_script']}",
    ]
    if source_dir.exists():
        entries = sorted(path.relative_to(source_dir) for path in source_dir.rglob("*"))
        preview = [str(path) for path in entries[:30]]
        lines.append("")
        lines.append("source 目录当前内容预览:")
        lines.extend(preview or ["<empty>"])
        if len(entries) > len(preview):
            lines.append(f"... and {len(entries) - len(preview)} more")
    else:
        lines.append("")
        lines.append("source 目录不存在。请删除这个任务后重新创建，并选择完整项目目录。")
    return "\n".join(lines)


def acquire_lock(lock_path: Path) -> int | None:
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
    except FileExistsError:
        return None
    os.write(fd, str(os.getpid()).encode("ascii"))
    return fd


def release_lock(fd: int | None, lock_path: Path) -> None:
    if fd is not None:
        os.close(fd)
    lock_path.unlink(missing_ok=True)


def read_result_file(result_path: Path, log_handle) -> dict:
    if not result_path.exists():
        return {}
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except Exception as exc:
        log_handle.write(f"\nResult file read error: {exc}\n")
        return {}
    if not isinstance(data, dict):
        log_handle.write("\nResult file ignored: root value is not a JSON object.\n")
        return {}
    log_handle.write(f"\nResult file loaded: {result_path}\n")
    return data


def first_value(data: dict, *keys: str, default: object = "") -> object:
    for key in keys:
        value = data.get(key)
        if value not in (None, ""):
            return value
    return default


def format_count(value: object) -> str:
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float) and value.is_integer():
        return f"{int(value):,}"
    return str(value)


def build_notification(
    job: dict,
    status: str,
    exit_code: int | None,
    log_path: Path,
    result: dict | None = None,
) -> tuple[str, str]:
    result = result or {}
    data_name = str(first_value(result, "data_name", "name", "title", default=job["name"]))
    fetch_date = str(first_value(result, "fetch_date", "date", "biz_date", "business_date", default=dt.date.today().isoformat()))
    row_count = first_value(result, "row_count", "count", "rows", "total", default="")
    message = str(first_value(result, "message", "summary", default=""))
    finished_at = dt.datetime.now().replace(microsecond=0)
    finished_time = str(first_value(result, "fetch_time", "time", default=finished_at.strftime("%H:%M")))

    ok = status == "success"
    if result:
        if ok:
            title = f"{data_name}获取成功"
            lines = [
                f"{data_name}于 {finished_time} 获取成功",
                f"获取日期：{fetch_date}",
            ]
            if row_count != "":
                lines.append(f"获取条数：{format_count(row_count)}")
            if message:
                lines.append(f"备注：{message}")
            return title, "\n".join(lines)

        title = f"{data_name}获取失败"
        lines = [
            f"{data_name}于 {finished_time} 获取失败",
            f"获取日期：{fetch_date}",
            f"退出码：{exit_code}",
        ]
        if message:
            lines.append(f"备注：{message}")
        lines.append(f"日志：{log_path}")
        return title, "\n".join(lines)

    icon = "SUCCESS" if ok else "FAILED"
    title = f"{icon}: {job['name']}"
    content = "\n".join(
        [
            f"Job: {job['name']}",
            f"Status: {status}",
            f"Exit code: {exit_code}",
            f"Finished at: {finished_at.isoformat(sep=' ')}",
            f"Log: {log_path}",
        ]
    )
    return title, content


def run_job(job_id: str, only: str | None = None) -> int:
    db.init_db()
    job = db.get_job(job_id)
    if not job:
        print(f"Job not found: {job_id}", file=sys.stderr)
        return 2
    if not int(job.get("enabled", 1)):
        print(f"Job disabled: {job_id}", file=sys.stderr)
        return 2

    job_dir = Path(job["job_dir"])
    source_dir = Path(job["source_dir"])
    logs_dir = job_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = logs_dir / f"{stamp}.log"
    result_path = logs_dir / f"{stamp}.result.json"
    run_id = db.begin_run(job_id, log_path)
    lock_path = job_dir / ".running.lock"
    lock_fd: int | None = None
    status = "failed"
    exit_code: int | None = None
    error: str | None = None

    with log_path.open("a", encoding="utf-8", errors="replace") as log:
        log.write(f"ScheduledPy run started: {dt.datetime.now().isoformat(sep=' ', timespec='seconds')}\n")
        log.write(f"Job id: {job_id}\n")
        log.write(f"Job dir: {job_dir}\n")
        log.write(f"Source dir: {source_dir}\n\n")
        log.write(f"Result file: {result_path}\n\n")
        log.flush()

        lock_fd = acquire_lock(lock_path)
        if lock_fd is None:
            status = "skipped"
            exit_code = 3
            error = "The same job is already running."
            log.write(error + "\n")
            db.finish_run(run_id, job_id, status, exit_code, error)
            return exit_code

        try:
            script = source_dir / job["entry_script"]
            if not script.exists():
                raise FileNotFoundError(missing_script_message(source_dir, script, job))

            py = prepare_python(job, log, script)
            args = split_args(job.get("args") or "")
            if only:
                # 只重跑指定子任务：把 --only 透传给入口脚本（如 run_all_xxx.py）。
                if "--only" not in args:
                    args = [*args, "--only", only]
                log.write(f"\nSubtask only: {only}\n")
            cmd = [str(py), "-u", str(script), *args]
            env = child_env(
                {
                    "SCHEDULED_PY_JOB_ID": job_id,
                    "SCHEDULED_PY_JOB_NAME": job["name"],
                    "SCHEDULED_PY_JOB_DIR": str(job_dir),
                    "SCHEDULED_PY_SOURCE_DIR": str(source_dir),
                    "SCHEDULED_PY_LOG_FILE": str(log_path),
                    "SCHEDULED_PY_RESULT_FILE": str(result_path),
                }
            )

            log.write(f"\nRunning: {subprocess.list2cmdline(cmd)}\n")
            log.write(f"Working directory: {source_dir}\n\n")
            log.flush()
            process = subprocess.Popen(
                cmd,
                cwd=str(source_dir),
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
            )
            exit_code = process.wait()
            status = "success" if exit_code == 0 else "failed"
            log.write(f"\nScheduledPy run finished with exit code {exit_code}\n")
        except Exception as exc:
            exit_code = 1
            status = "failed"
            error = str(exc)
            log.write("\nScheduledPy internal error:\n")
            log.write(traceback.format_exc())
        finally:
            release_lock(lock_fd, lock_path)

        db.finish_run(run_id, job_id, status, exit_code, error)

        try:
            result = read_result_file(result_path, log)
            title, content = build_notification(job, status, exit_code, log_path, result)
        except Exception:
            log.write("\nNotification build error:\n")
            log.write(traceback.format_exc())
            title = f"{'SUCCESS' if status == 'success' else 'FAILED'}: {job['name']}"
            content = "\n".join(
                [
                    f"Job: {job['name']}",
                    f"Status: {status}",
                    f"Exit code: {exit_code}",
                    f"Log: {log_path}",
                ]
            )

        try:
            # 全局 @ 手机号：设置里按逗号分隔，兼容中文逗号与分号。
            raw_mentions = db.get_setting("mention_mobiles", "")
            for separator in ("，", "；", ";"):
                raw_mentions = raw_mentions.replace(separator, ",")
            mention_mobiles = [part.strip() for part in raw_mentions.split(",") if part.strip()]
            response = send_notification(job, title, content, mention_mobiles=mention_mobiles)
            log.write(f"\nNotification result: {response}\n")
        except Exception:
            log.write("\nNotification error:\n")
            log.write(traceback.format_exc())

        try:
            # 邮箱推送是独立通道：成功和失败都发，失败时附带日志末尾。
            email_response = send_email_notification(job, title, content, status, log_path)
            log.write(f"\nEmail result: {email_response}\n")
        except Exception:
            log.write("\nEmail error:\n")
            log.write(traceback.format_exc())

    return int(exit_code or 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one ScheduledPy job.")
    parser.add_argument("job_id", help="Job id to run")
    args = parser.parse_args(argv)
    return run_job(args.job_id)


if __name__ == "__main__":
    raise SystemExit(main())
