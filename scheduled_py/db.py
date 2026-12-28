from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from .config import DB_PATH, JOBS_DIR
from .utils import now_iso


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    job_dir TEXT NOT NULL,
    source_dir TEXT NOT NULL,
    original_project_dir TEXT NOT NULL DEFAULT '',
    entry_script TEXT NOT NULL,
    python_exe TEXT NOT NULL,
    args TEXT NOT NULL DEFAULT '',
    schedule_type TEXT NOT NULL,
    schedule_date TEXT NOT NULL DEFAULT '',
    schedule_time TEXT NOT NULL,
    weekdays TEXT NOT NULL DEFAULT '',
    use_venv INTEGER NOT NULL DEFAULT 1,
    notification_type TEXT NOT NULL DEFAULT 'none',
    notification_target TEXT NOT NULL DEFAULT '',
    email_enabled INTEGER NOT NULL DEFAULT 1,
    task_name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    source_updated_at TEXT NOT NULL DEFAULT '',
    last_status TEXT NOT NULL DEFAULT 'never',
    last_exit_code INTEGER,
    last_started_at TEXT,
    last_finished_at TEXT,
    last_log_path TEXT,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    exit_code INTEGER,
    log_path TEXT NOT NULL,
    error TEXT,
    FOREIGN KEY(job_id) REFERENCES jobs(id)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
"""

JOB_SCHEMA_MIGRATIONS = {
    "original_project_dir": "TEXT NOT NULL DEFAULT ''",
    "source_updated_at": "TEXT NOT NULL DEFAULT ''",
    "email_enabled": "INTEGER NOT NULL DEFAULT 1",
}


def connect() -> sqlite3.Connection:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        for column, definition in JOB_SCHEMA_MIGRATIONS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {definition}")


def get_setting(key: str, default: str = "") -> str:
    """读取全局设置；不存在时返回默认值。"""
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    """写入全局设置（不存在则插入）。"""
    stamp = now_iso()
    with connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, stamp),
        )


def get_settings(keys: tuple[str, ...] | list[str]) -> dict[str, str]:
    """一次读取多个全局设置；不存在的键不出现在结果里。"""
    keys = list(keys)
    if not keys:
        return {}
    placeholders = ", ".join("?" for _ in keys)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
            tuple(keys),
        ).fetchall()
    return {row["key"]: row["value"] for row in rows}


def set_settings(values: dict[str, str]) -> None:
    """一次写入多个全局设置（不存在则插入）。"""
    if not values:
        return
    stamp = now_iso()
    with connect() as conn:
        conn.executemany(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            [(key, value, stamp) for key, value in values.items()],
        )


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def create_job(job: dict[str, Any]) -> None:
    stamp = now_iso()
    job = {
        **job,
        "created_at": job.get("created_at") or stamp,
        "updated_at": job.get("updated_at") or stamp,
        "source_updated_at": job.get("source_updated_at") or stamp,
        "last_status": job.get("last_status") or "never",
    }
    columns = [
        "id",
        "name",
        "job_dir",
        "source_dir",
        "original_project_dir",
        "entry_script",
        "python_exe",
        "args",
        "schedule_type",
        "schedule_date",
        "schedule_time",
        "weekdays",
        "use_venv",
        "notification_type",
        "notification_target",
        "email_enabled",
        "task_name",
        "enabled",
        "created_at",
        "updated_at",
        "source_updated_at",
        "last_status",
    ]
    defaults = {"email_enabled": 1}
    values = [job.get(column, defaults.get(column, "")) for column in columns]
    placeholders = ", ".join("?" for _ in columns)
    with connect() as conn:
        conn.execute(
            f"INSERT INTO jobs ({', '.join(columns)}) VALUES ({placeholders})",
            values,
        )


def list_jobs() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC"
        ).fetchall()
    return [dict(row) for row in rows]


def get_job(job_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return row_to_dict(row)


def delete_job(job_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))


def update_job_settings(job_id: str, updates: dict[str, Any]) -> None:
    allowed = {
        "name",
        "python_exe",
        "args",
        "schedule_type",
        "schedule_date",
        "schedule_time",
        "weekdays",
        "use_venv",
        "notification_type",
        "notification_target",
        "email_enabled",
        "enabled",
    }
    filtered = {key: value for key, value in updates.items() if key in allowed}
    if not filtered:
        return
    filtered["updated_at"] = now_iso()
    assignments = ", ".join(f"{column} = ?" for column in filtered)
    values = list(filtered.values())
    values.append(job_id)
    with connect() as conn:
        conn.execute(
            f"UPDATE jobs SET {assignments} WHERE id = ?",
            values,
        )


def update_job_source(job_id: str, original_project_dir: str, entry_script: str) -> None:
    stamp = now_iso()
    with connect() as conn:
        conn.execute(
            """
            UPDATE jobs
            SET original_project_dir = ?, entry_script = ?,
                source_updated_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (original_project_dir, entry_script, stamp, stamp, job_id),
        )


def begin_run(job_id: str, log_path: Path) -> int:
    started_at = now_iso()
    with connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO runs (job_id, started_at, status, log_path)
            VALUES (?, ?, ?, ?)
            """,
            (job_id, started_at, "running", str(log_path)),
        )
        conn.execute(
            """
            UPDATE jobs
            SET last_status = ?, last_started_at = ?, last_log_path = ?, updated_at = ?
            WHERE id = ?
            """,
            ("running", started_at, str(log_path), started_at, job_id),
        )
        return int(cur.lastrowid)


def finish_run(
    run_id: int,
    job_id: str,
    status: str,
    exit_code: int | None,
    error: str | None = None,
) -> None:
    finished_at = now_iso()
    with connect() as conn:
        conn.execute(
            """
            UPDATE runs
            SET finished_at = ?, status = ?, exit_code = ?, error = ?
            WHERE id = ?
            """,
            (finished_at, status, exit_code, error, run_id),
        )
        conn.execute(
            """
            UPDATE jobs
            SET last_status = ?, last_exit_code = ?, last_finished_at = ?,
                last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, exit_code, finished_at, error, finished_at, job_id),
        )
