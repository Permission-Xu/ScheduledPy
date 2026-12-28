from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import db
from .config import APP_ROOT, JOBS_DIR, app_command_args, is_frozen_app
from .notifications import (
    email_config_problem,
    is_enabled,
    load_email_config,
    save_email_config,
    send_email,
)
from .scheduler import create_or_update_task, delete_task, task_name_for_job
from .utils import parse_date, parse_hhmm, safe_slug


SCHEDULE_LABELS = {
    "once": "一次",
    "daily": "每天",
    "weekly": "每周",
    "hourly": "每小时",
}
SCHEDULE_VALUES = {value: key for key, value in SCHEDULE_LABELS.items()}

NOTIFICATION_LABELS = {
    "none": "不推送",
    "wecom": "企业微信机器人 Webhook",
    "pushplus": "PushPlus Token",
    "serverchan": "Server酱 SendKey",
    "json_webhook": "通用 JSON Webhook",
}
NOTIFICATION_VALUES = {value: key for key, value in NOTIFICATION_LABELS.items()}

# 邮箱推送是独立功能：SMTP 配置存在 settings 表（全局共用），每个任务只存一个开关。
EMAIL_SECURITY_LABELS = {
    "ssl": "SSL（端口 465）",
    "starttls": "STARTTLS（端口 587）",
}
EMAIL_SECURITY_VALUES = {value: key for key, value in EMAIL_SECURITY_LABELS.items()}
EMAIL_PRESETS = {
    "163 邮箱": ("smtp.163.com", "465", "ssl"),
    "QQ 邮箱": ("smtp.qq.com", "465", "ssl"),
    "腾讯企业邮箱": ("smtp.exmail.qq.com", "465", "ssl"),
    "阿里企业邮箱": ("smtp.qiye.aliyun.com", "465", "ssl"),
}

WEEKDAYS = [
    ("MON", "周一"),
    ("TUE", "周二"),
    ("WED", "周三"),
    ("THU", "周四"),
    ("FRI", "周五"),
    ("SAT", "周六"),
    ("SUN", "周日"),
]

EXCLUDED_PROJECT_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".idea",
    ".vscode",
    "build",
    "dist",
    "node_modules",
    "venv",
    ".venv",
    "env",
    ".env",
}

# 浏览器运行产生的缓存目录。这些目录里会出现很深的 UUID/哈希子路径，
# 整体复制到任务目录后常常超过 Windows 的 260 字符路径上限，导致"创建任务失败"。
# 只排除纯缓存，保留 Cookies、Login Data 等登录态文件与项目代码。
EXCLUDED_CACHE_DIR_NAMES = {
    "Cache",
    "CacheStorage",
    "Code Cache",
    "GPUCache",
    "GPUPersistentCache",
    "GrShaderCache",
    "GraphiteDawnCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "ShaderCache",
    "Service Worker",
    "BrowserMetrics",
    "Crashpad",
    "component_crx_cache",
    "extensions_crx_cache",
}

EXCLUDED_PROJECT_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".tmp",
}


def discover_python_exe() -> str:
    if not is_frozen_app() and Path(sys.executable).exists():
        return sys.executable

    for name in ("python.exe", "python", "py.exe", "py"):
        path = shutil.which(name)
        if path:
            return path
    return ""


def is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def project_ignore(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        path = Path(directory) / name
        if path.is_dir() and (name in EXCLUDED_PROJECT_DIRS or name in EXCLUDED_CACHE_DIR_NAMES):
            ignored.add(name)
        elif path.is_file() and path.suffix.lower() in EXCLUDED_PROJECT_SUFFIXES:
            ignored.add(name)
    return ignored


def copy_project(project_dir: Path, source_dir: Path) -> None:
    """把原项目整体复制到任务的 source 目录，跳过缓存和构建产物。"""
    shutil.copytree(project_dir, source_dir, ignore=project_ignore)


def ensure_managed_source_dir(source_dir: Path) -> None:
    job_dir = source_dir.parent
    resolved_source = source_dir.resolve()
    resolved_job = job_dir.resolve()
    if source_dir.name != "source" or resolved_source.parent != resolved_job:
        raise ValueError(f"拒绝同步到非任务 source 目录: {source_dir}")
    if resolved_job == JOBS_DIR.resolve() or not is_relative_to(job_dir, JOBS_DIR):
        raise ValueError(f"任务目录不在 ScheduledPy jobs 目录下: {job_dir}")


def sync_project_source(project_dir: Path, source_dir: Path, entry_script: str) -> None:
    ensure_managed_source_dir(source_dir)
    job_dir = source_dir.parent
    lock_path = job_dir / ".running.lock"
    if lock_path.exists():
        raise ValueError("这个任务正在运行，请等运行结束后再同步源码。")

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + secrets.token_hex(4)
    tmp_source = job_dir / f".source_sync_{stamp}"
    backup_source = job_dir / f".source_backup_{stamp}"

    copy_project(project_dir, tmp_source)
    target_script = tmp_source / entry_script
    if not target_script.exists():
        shutil.rmtree(tmp_source, ignore_errors=True)
        raise FileNotFoundError(f"同步后的 source 中找不到入口脚本: {target_script}")

    try:
        if source_dir.exists():
            source_dir.rename(backup_source)
        tmp_source.rename(source_dir)
    except Exception:
        if not source_dir.exists() and backup_source.exists():
            backup_source.rename(source_dir)
        raise
    finally:
        if tmp_source.exists():
            shutil.rmtree(tmp_source, ignore_errors=True)
        if backup_source.exists():
            shutil.rmtree(backup_source, ignore_errors=True)


def parse_hourly_minute(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("“每小时”的分钟不能为空，填 0-59，如 15 表示每小时第 15 分。")
    if ":" in text:
        minute = parse_hhmm(text).minute
    else:
        try:
            minute = int(text)
        except ValueError as exc:
            raise ValueError("“每小时”的分钟必须是 0-59 的整数，如 15 表示每小时第 15 分。") from exc
    if not 0 <= minute <= 59:
        raise ValueError("“每小时”的分钟必须在 0-59 之间。")
    return f"00:{minute:02d}"


class ScheduledPyApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        db.init_db()
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        self.title("ScheduledPy - Windows 定时跑 Python")
        self.geometry("1080x720")
        self.minsize(980, 620)
        self.weekday_vars: dict[str, tk.BooleanVar] = {}
        self.log_manager: RunLogManager | None = None
        self.loaded_job_id: str | None = None
        self._build_form()
        self._build_table()
        self.refresh_jobs()

    def _build_form(self) -> None:
        container = ttk.Frame(self, padding=12)
        container.pack(fill=tk.X)
        container.columnconfigure(1, weight=1)
        container.columnconfigure(4, weight=1)

        self.name_var = tk.StringVar()
        self.script_var = tk.StringVar()
        self.project_var = tk.StringVar()
        self.python_var = tk.StringVar(value=discover_python_exe())
        self.args_var = tk.StringVar()
        tomorrow = dt.date.today() + dt.timedelta(days=1)
        self.date_var = tk.StringVar(value=tomorrow.isoformat())
        self.time_var = tk.StringVar(value="09:00")
        self.time_hint_var = tk.StringVar(value="HH:MM")
        self.schedule_var = tk.StringVar(value=SCHEDULE_LABELS["once"])
        self.date_label_var = tk.StringVar(value="执行日期")
        self.date_hint_var = tk.StringVar(value="只执行这一天")
        self.use_venv_var = tk.BooleanVar(value=False)
        self.notification_var = tk.StringVar(value=NOTIFICATION_LABELS["none"])
        self.notification_target_var = tk.StringVar()
        # 全局 @ 手机号：存在 settings 表，所有任务共用
        self.mention_var = tk.StringVar(value=db.get_setting("mention_mobiles", ""))
        # 邮件推送：独立于上面的“推送”通道，配置全局共用，这里只是这个任务的开关
        self.email_enabled_var = tk.BooleanVar(value=True)
        self.email_status_var = tk.StringVar()

        ttk.Label(container, text="任务名").grid(row=0, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(container, textvariable=self.name_var).grid(row=0, column=1, sticky=tk.EW, pady=4)

        ttk.Label(container, text="脚本").grid(row=1, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(container, textvariable=self.script_var).grid(row=1, column=1, sticky=tk.EW, pady=4)
        ttk.Button(container, text="选择 .py", command=self.choose_script).grid(row=1, column=2, padx=8, pady=4)

        ttk.Label(container, text="项目目录(整体复制)").grid(row=2, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(container, textvariable=self.project_var).grid(row=2, column=1, sticky=tk.EW, pady=4)
        ttk.Button(container, text="选择文件夹", command=self.choose_project).grid(row=2, column=2, padx=8, pady=4)

        ttk.Label(container, text="Python").grid(row=3, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(container, textvariable=self.python_var).grid(row=3, column=1, sticky=tk.EW, pady=4)
        ttk.Button(container, text="选择解释器", command=self.choose_python).grid(row=3, column=2, padx=8, pady=4)

        ttk.Label(container, text="参数").grid(row=4, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Entry(container, textvariable=self.args_var).grid(row=4, column=1, sticky=tk.EW, pady=4)
        ttk.Checkbutton(container, text="独立 venv", variable=self.use_venv_var).grid(row=4, column=2, sticky=tk.W)

        ttk.Label(container, text="计划").grid(row=0, column=3, sticky=tk.W, padx=(20, 8), pady=4)
        self.schedule_combo = ttk.Combobox(
            container,
            textvariable=self.schedule_var,
            values=list(SCHEDULE_VALUES.keys()),
            state="readonly",
            width=12,
        )
        self.schedule_combo.grid(row=0, column=4, sticky=tk.W, pady=4)
        self.schedule_combo.bind("<<ComboboxSelected>>", self.on_schedule_changed)

        ttk.Label(container, textvariable=self.date_label_var).grid(row=1, column=3, sticky=tk.W, padx=(20, 8), pady=4)
        ttk.Entry(container, textvariable=self.date_var, width=16).grid(row=1, column=4, sticky=tk.W, pady=4)
        ttk.Label(container, textvariable=self.date_hint_var).grid(row=1, column=4, sticky=tk.W, padx=(130, 0))

        ttk.Label(container, text="时间").grid(row=2, column=3, sticky=tk.W, padx=(20, 8), pady=4)
        ttk.Entry(container, textvariable=self.time_var, width=16).grid(row=2, column=4, sticky=tk.W, pady=4)
        ttk.Label(container, textvariable=self.time_hint_var).grid(row=2, column=4, sticky=tk.W, padx=(130, 0))

        weekdays_frame = ttk.Frame(container)
        weekdays_frame.grid(row=3, column=4, sticky=tk.W, pady=4)
        for index, (key, label) in enumerate(WEEKDAYS):
            var = tk.BooleanVar(value=True)
            self.weekday_vars[key] = var
            ttk.Checkbutton(weekdays_frame, text=label, variable=var).grid(row=0, column=index, padx=(0, 6))
        ttk.Label(container, text="周几").grid(row=3, column=3, sticky=tk.W, padx=(20, 8), pady=4)

        ttk.Label(container, text="推送").grid(row=5, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Combobox(
            container,
            textvariable=self.notification_var,
            values=list(NOTIFICATION_VALUES.keys()),
            state="readonly",
            width=24,
        ).grid(row=5, column=1, sticky=tk.W, pady=4)
        ttk.Entry(container, textvariable=self.notification_target_var).grid(
            row=5, column=2, columnspan=3, sticky=tk.EW, padx=(8, 0), pady=4
        )

        # 全局 @ 手机号：改完离开输入框即保存，所有任务共用
        ttk.Label(container, text="推送@手机号").grid(row=6, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        self.mention_entry = ttk.Entry(container, textvariable=self.mention_var)
        self.mention_entry.grid(row=6, column=1, columnspan=3, sticky=tk.EW, pady=4)
        self.mention_entry.bind("<FocusOut>", self.save_mention_setting)
        ttk.Label(container, text="多个用逗号分隔").grid(row=6, column=4, sticky=tk.W, padx=(20, 8), pady=4)

        ttk.Label(container, text="邮件推送").grid(row=7, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        email_frame = ttk.Frame(container)
        email_frame.grid(row=7, column=1, columnspan=4, sticky=tk.EW, pady=4)
        ttk.Checkbutton(email_frame, text="本任务成功/失败都发邮件", variable=self.email_enabled_var).pack(side=tk.LEFT)
        ttk.Button(email_frame, text="邮箱推送设置", command=self.open_email_settings).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Label(email_frame, textvariable=self.email_status_var).pack(side=tk.LEFT, padx=(12, 0))
        self.refresh_email_status()

        buttons = ttk.Frame(container)
        buttons.grid(row=8, column=0, columnspan=5, sticky=tk.EW, pady=(10, 0))
        self.add_button = ttk.Button(buttons, text="添加并创建计划任务", command=self.add_job)
        self.add_button.pack(side=tk.LEFT)
        ttk.Button(buttons, text="载入选中配置", command=self.load_selected_job_settings).pack(side=tk.LEFT, padx=(8, 0))
        self.update_button = ttk.Button(buttons, text="更新选中设置", command=self.update_selected_job)
        self.update_button.pack(side=tk.LEFT, padx=8)
        self.sync_button = ttk.Button(buttons, text="同步选中源码", command=self.sync_selected_source)
        self.sync_button.pack(side=tk.LEFT)
        ttk.Button(buttons, text="刷新", command=self.refresh_jobs).pack(side=tk.LEFT, padx=8)
        ttk.Button(buttons, text="立即运行选中任务", command=self.run_selected_now).pack(side=tk.LEFT)
        ttk.Button(buttons, text="打开日志", command=self.open_selected_log).pack(side=tk.LEFT, padx=8)
        ttk.Button(buttons, text="打开任务文件夹", command=self.open_selected_folder).pack(side=tk.LEFT)
        ttk.Button(buttons, text="删除选中任务", command=self.delete_selected_job).pack(side=tk.RIGHT)

    def _build_table(self) -> None:
        frame = ttk.Frame(self, padding=(12, 0, 12, 12))
        frame.pack(fill=tk.BOTH, expand=True)
        # #0 树形列显示任务名（可展开子任务），其余列保持原表头
        columns = ("schedule", "last_status", "exit", "finished", "log")
        self.tree = ttk.Treeview(frame, columns=columns, show="tree headings", height=16)
        self.tree.heading("#0", text="任务名")
        self.tree.column("#0", width=210, anchor=tk.W)
        headings = {
            "schedule": "计划",
            "last_status": "状态",
            "exit": "退出码",
            "finished": "完成时间",
            "log": "日志",
        }
        widths = {"schedule": 250, "last_status": 80, "exit": 60, "finished": 150, "log": 320}
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(column, width=widths[column], anchor=tk.W)
        scrollbar = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        # 展开任务时懒加载子任务；双击子任务直接只跑这一项
        self.tree.bind("<<TreeviewOpen>>", self.on_subtask_expand)
        self.tree.bind("<Double-1>", self.on_tree_double_click)

        self.status_var = tk.StringVar(value=f"数据目录: {JOBS_DIR}")
        ttk.Label(self, textvariable=self.status_var, anchor=tk.W, padding=(12, 0, 12, 8)).pack(fill=tk.X)

    def choose_script(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("Python scripts", "*.py"), ("All files", "*.*")])
        if path:
            self.script_var.set(path)
            if not self.project_var.get().strip():
                self.project_var.set(str(Path(path).parent))
            if not self.name_var.get().strip():
                self.name_var.set(Path(path).stem)

    def choose_project(self) -> None:
        path = filedialog.askdirectory()
        if path:
            self.project_var.set(path)

    def choose_python(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("Python executable", "python.exe"), ("All files", "*.*")])
        if path:
            self.python_var.set(path)

    def on_schedule_changed(self, _event: object | None = None) -> None:
        schedule_type = SCHEDULE_VALUES.get(self.schedule_var.get(), "once")
        if schedule_type == "once":
            self.date_label_var.set("执行日期")
            self.date_hint_var.set("只执行这一天")
            self.time_hint_var.set("HH:MM")
        elif schedule_type == "daily":
            self.date_label_var.set("开始日期")
            self.date_hint_var.set("之后每天自动跑")
            self.time_hint_var.set("HH:MM")
        elif schedule_type == "weekly":
            self.date_label_var.set("开始日期")
            self.date_hint_var.set("之后按周几自动跑")
            self.time_hint_var.set("HH:MM")
        else:
            self.date_label_var.set("开始日期")
            self.date_hint_var.set("之后每天每小时自动跑")
            self.time_hint_var.set("每小时第 X 分钟，只填分钟 0-59，如 15 → 每小时 15 分")

    def selected_job_id(self) -> str | None:
        selection = self.tree.selection()
        if not selection:
            return None
        # 子任务节点的 iid 形如 "<job_id>::<序号>"，统一回退到父任务
        return str(selection[0]).partition("::")[0] or None

    def selected_job(self) -> dict | None:
        job_id = self.selected_job_id()
        return db.get_job(job_id) if job_id else None

    def selected_weekdays(self) -> str:
        return ",".join(key for key, var in self.weekday_vars.items() if var.get())

    def set_weekdays(self, weekdays: str) -> None:
        selected = {day.strip() for day in weekdays.split(",") if day.strip()}
        if not selected:
            selected = {key for key, _label in WEEKDAYS}
        for key, var in self.weekday_vars.items():
            var.set(key in selected)

    def validate_schedule_settings(self) -> dict:
        python_exe = Path(self.python_var.get().strip())
        if not python_exe.exists():
            raise ValueError("Python 解释器路径不存在。请安装 Python，或手动选择 python.exe。")

        schedule_type = SCHEDULE_VALUES[self.schedule_var.get()]
        schedule_date = self.date_var.get().strip()
        schedule_time = self.time_var.get().strip()
        if schedule_type == "hourly":
            schedule_time = parse_hourly_minute(schedule_time)
        else:
            parsed_time = parse_hhmm(schedule_time)
        if schedule_type == "once":
            run_date = parse_date(schedule_date)
            run_dt = dt.datetime.combine(run_date, parsed_time)
            if run_dt <= dt.datetime.now():
                raise ValueError("一次性任务的运行时间必须晚于当前时间。")
        elif schedule_date:
            parse_date(schedule_date)

        weekdays = self.selected_weekdays()
        if schedule_type == "weekly" and not weekdays:
            raise ValueError("每周任务至少选择一天。")

        return {
            "name": self.name_var.get().strip(),
            "python_exe": str(python_exe),
            "args": self.args_var.get().strip(),
            "schedule_type": schedule_type,
            "schedule_date": schedule_date,
            "schedule_time": schedule_time,
            "weekdays": weekdays,
            "use_venv": 1 if self.use_venv_var.get() else 0,
            "notification_type": NOTIFICATION_VALUES[self.notification_var.get()],
            "notification_target": self.notification_target_var.get().strip(),
            "email_enabled": 1 if self.email_enabled_var.get() else 0,
        }

    def validate_form(self) -> dict:
        script = Path(self.script_var.get().strip())
        project_dir = Path(self.project_var.get().strip() or script.parent)
        if not script.exists() or script.suffix.lower() != ".py":
            raise ValueError("请选择一个存在的 .py 脚本。")
        if not project_dir.exists() or not project_dir.is_dir():
            raise ValueError("请选择一个存在的项目目录。")
        if not is_relative_to(script, project_dir):
            raise ValueError("入口脚本必须位于项目目录里面。请把项目目录选为脚本所在目录或上层项目根目录。")
        if project_dir.resolve() == APP_ROOT.resolve() or is_relative_to(project_dir, JOBS_DIR):
            raise ValueError("项目目录不能选择 ScheduledPy 程序目录或 jobs 任务目录。")

        settings = self.validate_schedule_settings()
        name = self.name_var.get().strip() or script.stem
        entry_script = script.resolve().relative_to(project_dir.resolve())
        return {
            **settings,
            "name": name,
            "script": script,
            "project_dir": project_dir,
            "entry_script": str(entry_script),
        }

    def add_job(self) -> None:
        try:
            data = self.validate_form()
        except Exception as exc:
            messagebox.showerror("创建失败", str(exc))
            return

        self.add_button.configure(state=tk.DISABLED)
        self.status_var.set("正在复制项目并创建计划任务，请稍等...")
        threading.Thread(target=self._add_job_worker, args=(data,), daemon=True).start()

    def _add_job_worker(self, data: dict) -> None:
        try:
            job_id = dt.datetime.now().strftime("%Y%m%d%H%M%S") + "_" + secrets.token_hex(4)
            folder_name = f"{job_id}_{safe_slug(data['name'])}"
            job_dir = JOBS_DIR / folder_name
            source_dir = job_dir / "source"
            logs_dir = job_dir / "logs"
            job_dir.mkdir(parents=True, exist_ok=False)
            logs_dir.mkdir(parents=True, exist_ok=True)

            copy_project(data["project_dir"], source_dir)
            target_script = source_dir / data["entry_script"]
            if not target_script.exists():
                raise FileNotFoundError(f"项目复制后找不到入口脚本: {target_script}")

            job = {
                "id": job_id,
                "name": data["name"],
                "job_dir": str(job_dir),
                "source_dir": str(source_dir),
                "original_project_dir": str(data["project_dir"]),
                "entry_script": data["entry_script"],
                "python_exe": data["python_exe"],
                "args": data["args"],
                "schedule_type": data["schedule_type"],
                "schedule_date": data["schedule_date"],
                "schedule_time": data["schedule_time"],
                "weekdays": data["weekdays"],
                "use_venv": data["use_venv"],
                "notification_type": data["notification_type"],
                "notification_target": data["notification_target"],
                "email_enabled": data["email_enabled"],
                "task_name": task_name_for_job(job_id),
                "enabled": 1,
            }
            db.create_job(job)
            try:
                create_or_update_task(job)
            except Exception:
                db.delete_job(job_id)
                raise
            self.after(0, lambda: self._add_job_done(data["name"], None))
        except Exception as exc:
            self.after(0, lambda exc=exc: self._add_job_done(data["name"], exc))

    def _add_job_done(self, name: str, error: Exception | None) -> None:
        self.add_button.configure(state=tk.NORMAL)
        if error:
            self.status_var.set("创建任务失败。")
            messagebox.showerror("创建失败", str(error))
            return
        self.status_var.set(f"已创建任务: {name}")
        self.refresh_jobs()

    def refresh_jobs(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        for job in db.list_jobs():
            self.tree.insert(
                "",
                tk.END,
                iid=job["id"],
                text=job["name"],
                values=(
                    self.schedule_summary(job),
                    job.get("last_status") or "",
                    "" if job.get("last_exit_code") is None else job.get("last_exit_code"),
                    job.get("last_finished_at") or "",
                    job.get("last_log_path") or "",
                ),
            )
            if Path(job.get("entry_script") or "").name.startswith("run_all_"):
                # 汇总任务先放占位节点，展开时再真正读取子任务
                self.tree.insert(
                    job["id"],
                    tk.END,
                    iid=f"{job['id']}::__placeholder__",
                    text="  （展开加载子任务…）",
                    values=("", "", "", "", ""),
                )

    def load_selected_job_settings(self) -> None:
        job = self.selected_job()
        if not job:
            messagebox.showinfo("未选择", "请先选择一个任务。")
            return

        self.name_var.set(job["name"])
        source_dir = Path(job["source_dir"])
        original_project_dir = Path(job["original_project_dir"]) if job.get("original_project_dir") else None
        if original_project_dir and original_project_dir.exists():
            project_dir = original_project_dir
            entry_script = project_dir / job["entry_script"]
            source_note = "已载入原项目目录，可修改计划，或点击“同步选中源码”替换任务代码。"
        else:
            project_dir = None
            entry_script = source_dir / job["entry_script"]
            source_note = "这个任务还没有记录原项目目录；如需同步源码，请重新选择原项目目录和入口 .py。"
        self.script_var.set(str(entry_script))
        self.project_var.set(str(project_dir) if project_dir else "")
        self.python_var.set(job["python_exe"])
        self.args_var.set(job.get("args") or "")
        self.schedule_var.set(SCHEDULE_LABELS.get(job["schedule_type"], SCHEDULE_LABELS["once"]))
        self.date_var.set(job.get("schedule_date") or dt.date.today().isoformat())
        if job["schedule_type"] == "hourly":
            self.time_var.set((job.get("schedule_time") or "00:00").split(":")[1].zfill(2))
        else:
            self.time_var.set(job["schedule_time"])
        self.set_weekdays(job.get("weekdays") or "")
        self.use_venv_var.set(bool(int(job.get("use_venv", 0))))
        self.notification_var.set(NOTIFICATION_LABELS.get(job.get("notification_type") or "none", NOTIFICATION_LABELS["none"]))
        self.notification_target_var.set(job.get("notification_target") or "")
        self.email_enabled_var.set(is_enabled(job.get("email_enabled"), default=True))
        self.on_schedule_changed()
        self.mention_var.set(db.get_setting("mention_mobiles", ""))
        self.loaded_job_id = job["id"]
        self.status_var.set(f"已载入任务配置: {job['name']}。{source_note}")

    def save_mention_setting(self, _event=None) -> None:
        """离开输入框时保存全局 @ 手机号（所有任务共用）。"""
        db.set_setting("mention_mobiles", self.mention_var.get().strip())

    def refresh_email_status(self) -> None:
        """刷新“邮件推送”那一行右侧的状态提示。"""
        config = load_email_config()
        problem = email_config_problem(config)
        if problem:
            if "授权码" in problem and config.get("email_to") and config.get("smtp_user"):
                self.email_status_var.set("当前：还差授权码，点“邮箱推送设置”填写")
            else:
                self.email_status_var.set("当前：未配置，点“邮箱推送设置”填写")
            return
        self.email_status_var.set(f"当前：发往 {config['email_to']}（发件 {config['smtp_user']}）")

    def open_email_settings(self) -> None:
        EmailSettingsDialog(self)

    def on_subtask_expand(self, _event=None) -> None:
        """展开任务节点时加载子任务列表（仅 run_all_*.py 汇总任务有）。"""
        job_id = str(self.tree.focus())
        if not job_id or "::" in job_id:
            return
        children = self.tree.get_children(job_id)
        if children and not any(str(child).endswith("__placeholder__") for child in children):
            return  # 已经加载过，不重复跑 --list
        job = db.get_job(job_id)
        if not job:
            return
        self.status_var.set(f"正在加载「{job['name']}」的子任务…")
        self.update_idletasks()
        for child in children:
            self.tree.delete(child)
        rows = self.load_subtask_rows(job)
        if not rows:
            self.tree.insert(
                job_id, tk.END, iid=f"{job_id}::__none__",
                text="  （无子任务）", values=("", "", "", "", ""),
            )
            return
        for display, number in rows:
            self.tree.insert(
                job_id, tk.END, iid=f"{job_id}::{number}",
                text=f"  {display}", values=("", "", "", "", ""),
            )
        self.tree.item(job_id, open=True)
        self.status_var.set(f"「{job['name']}」共 {len(rows)} 个子任务；双击某一项可直接只跑它。")

    def load_subtask_rows(self, job: dict) -> list[tuple[str, str]]:
        """读取汇总任务的子任务，返回 [(显示文本, 传给 --only 的序号)]。"""
        entry_name = Path(job.get("entry_script") or "").name
        script = Path(job.get("source_dir") or "") / (job.get("entry_script") or "")
        if not entry_name.startswith("run_all_") or not script.exists():
            return []
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        try:
            completed = subprocess.run(
                [job["python_exe"], "-u", str(script), "--list"],
                cwd=str(script.parent),
                capture_output=True,
                timeout=60,
                creationflags=flags,
                env=env,
            )
        except Exception:
            return []
        if completed.returncode != 0:
            return []
        # 子进程已强制 UTF-8；仍失败时回退 GBK，避免中文任务名变成方块
        try:
            output = completed.stdout.decode("utf-8")
        except UnicodeDecodeError:
            output = completed.stdout.decode("gbk", errors="replace")
        status_map = self.latest_subtask_status(job)
        rows: list[tuple[str, str]] = []
        for line in output.splitlines():
            match = re.match(r"^(\d+)\. (.+?) \| ", line.strip())
            if not match:
                continue
            number, name = match.group(1), match.group(2)
            state = status_map.get(name, "")
            suffix = {"success": "  ✓ 成功", "failed": "  ✗ 失败", "skipped": "  - 跳过"}.get(state, "")
            # 显示两位序号，但传给 --only 的用不带前导零的数字，避免匹配失败
            rows.append((f"{int(number):02d}. {name}{suffix}", str(int(number))))
        return rows

    def on_tree_double_click(self, _event=None) -> None:
        """双击子任务节点时直接只跑该子任务。"""
        selection = self.tree.selection()
        if not selection:
            return
        iid = str(selection[0])
        if "::" not in iid:
            return
        number = iid.split("::", 1)[1]
        if number.startswith("__"):
            return
        self.run_selected_now()

    def latest_subtask_status(self, job: dict) -> dict[str, str]:
        """从最近一次运行目录的 progress.json 读出子任务状态。"""
        base = JOBS_DIR / "outputs"
        if not base.exists():
            return {}
        candidates = []
        for progress in base.rglob("progress.json"):
            try:
                candidates.append((progress.stat().st_mtime, progress))
            except OSError:
                continue
        if not candidates:
            return {}
        candidates.sort(key=lambda item: item[0], reverse=True)
        # 优先取与当前任务同项目（入口脚本名去掉 run_all_ 前缀）的最近一次运行
        project = Path(job.get("entry_script") or "").stem.replace("run_all_", "")
        filtered = [item for item in candidates if project and project in item[1].parent.parent.name]
        target = (filtered or candidates)[0][1]
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(data, list):
            return {}
        return {
            str(item.get("name", "")): str(item.get("status", ""))
            for item in data
            if isinstance(item, dict)
        }

    def validate_source_selection(self, job: dict) -> dict:
        source_dir = Path(job["source_dir"])
        stored_project_text = job.get("original_project_dir") or ""
        form_project_text = self.project_var.get().strip()
        loaded_current_job = self.loaded_job_id == job["id"]

        if loaded_current_job and form_project_text:
            project_text = form_project_text
        else:
            project_text = stored_project_text or form_project_text
        if not project_text:
            raise ValueError("这个任务没有记录原项目目录。请先点击“载入选中配置”，再选择原项目目录和入口 .py。")

        project_dir = Path(project_text)
        if not project_dir.exists() or not project_dir.is_dir():
            raise ValueError(f"原项目目录不存在: {project_dir}")
        if project_dir.resolve() == source_dir.resolve() or project_dir.resolve() == APP_ROOT.resolve() or is_relative_to(project_dir, JOBS_DIR):
            raise ValueError("同步源码必须选择你的原始项目目录，不能选择 ScheduledPy 程序目录或 jobs/source 任务目录。")

        script_text = self.script_var.get().strip() if loaded_current_job else ""
        script = Path(script_text) if script_text else project_dir / job["entry_script"]
        if not script.exists() or not is_relative_to(script, project_dir):
            fallback_script = project_dir / job["entry_script"]
            if fallback_script.exists():
                script = fallback_script
            else:
                raise ValueError("入口脚本不在原项目目录里。请点击“选择 .py”，选择原项目目录里的入口脚本。")
        if not script.is_file() or script.suffix.lower() != ".py":
            raise ValueError("入口脚本必须是一个存在的 .py 文件。")

        entry_script = str(script.resolve().relative_to(project_dir.resolve()))
        return {
            "project_dir": project_dir,
            "entry_script": entry_script,
        }

    def sync_selected_source(self) -> None:
        job = self.selected_job()
        if not job:
            messagebox.showinfo("未选择", "请先选择一个任务。")
            return
        try:
            source = self.validate_source_selection(job)
        except Exception as exc:
            messagebox.showerror("同步失败", str(exc))
            return

        confirmed = messagebox.askyesno(
            "同步源码",
            "将用下面项目目录覆盖这个任务的 source 代码。\n\n"
            f"任务: {job['name']}\n"
            f"原项目目录: {source['project_dir']}\n"
            f"入口脚本: {source['entry_script']}\n\n"
            "日志、venv、计划时间和推送配置会保留。继续？",
        )
        if not confirmed:
            return

        self.sync_button.configure(state=tk.DISABLED)
        self.status_var.set("正在同步源码到选中任务，请稍等...")
        threading.Thread(target=self._sync_source_worker, args=(job, source), daemon=True).start()

    def _sync_source_worker(self, job: dict, source: dict) -> None:
        try:
            sync_project_source(source["project_dir"], Path(job["source_dir"]), source["entry_script"])
            db.update_job_source(job["id"], str(source["project_dir"]), source["entry_script"])
            self.after(0, lambda: self._sync_source_done(job["name"], source, None))
        except Exception as exc:
            self.after(0, lambda exc=exc: self._sync_source_done(job["name"], source, exc))

    def _sync_source_done(self, name: str, source: dict, error: Exception | None) -> None:
        self.sync_button.configure(state=tk.NORMAL)
        if error:
            self.status_var.set("同步源码失败。")
            messagebox.showerror("同步失败", str(error))
            return
        self.project_var.set(str(source["project_dir"]))
        self.script_var.set(str(source["project_dir"] / source["entry_script"]))
        self.status_var.set(f"已同步源码: {name}。下次运行会使用新版代码。")
        self.refresh_jobs()

    def update_selected_job(self) -> None:
        job = self.selected_job()
        if not job:
            messagebox.showinfo("未选择", "请先选择一个任务。")
            return
        try:
            settings = self.validate_schedule_settings()
            settings["name"] = settings["name"] or job["name"]
        except Exception as exc:
            messagebox.showerror("更新失败", str(exc))
            return

        self.update_button.configure(state=tk.DISABLED)
        self.status_var.set("正在更新任务配置和 Windows 计划任务，请稍等...")
        threading.Thread(target=self._update_job_worker, args=(job, settings), daemon=True).start()

    def _update_job_worker(self, job: dict, settings: dict) -> None:
        try:
            updated_job = {**job, **settings}
            create_or_update_task(updated_job)
            db.update_job_settings(job["id"], settings)
            self.after(0, lambda: self._update_job_done(settings["name"], None))
        except Exception as exc:
            self.after(0, lambda exc=exc: self._update_job_done(job["name"], exc))

    def _update_job_done(self, name: str, error: Exception | None) -> None:
        self.update_button.configure(state=tk.NORMAL)
        if error:
            self.status_var.set("更新任务失败。")
            messagebox.showerror("更新失败", str(error))
            return
        self.status_var.set(f"已更新任务设置: {name}")
        self.refresh_jobs()

    def schedule_summary(self, job: dict) -> str:
        label = SCHEDULE_LABELS.get(job["schedule_type"], job["schedule_type"])
        start_date = job.get("schedule_date") or "今天"
        if job["schedule_type"] == "once":
            return f"{label} {job['schedule_date']} {job['schedule_time']}"
        if job["schedule_type"] == "daily":
            return f"{label} {job['schedule_time']}，自 {start_date} 起"
        if job["schedule_type"] == "hourly":
            minute = (job.get("schedule_time") or "00:00").split(":")[1].zfill(2)
            selected = [day.strip().upper() for day in (job.get("weekdays") or "").split(",") if day.strip()]
            mapping = dict(WEEKDAYS)
            when = "每天" if not selected or len(selected) == 7 else " ".join(mapping.get(day, day) for day in selected)
            return f"每小时第 {minute} 分（{when}），自 {start_date} 起"
        days = []
        mapping = dict(WEEKDAYS)
        for day in (job.get("weekdays") or "").split(","):
            if day:
                days.append(mapping.get(day, day))
        return f"{label} {' '.join(days)} {job['schedule_time']}，自 {start_date} 起"

    def run_selected_now(self) -> None:
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("未选择", "请先选择一个任务。")
            return
        iid = str(selection[0])
        job_id, _, number = iid.partition("::")
        if number.startswith("__"):
            messagebox.showinfo("提示", "请选择具体的子任务，或选中任务本身运行整个任务。")
            return
        job = db.get_job(job_id)
        if not job:
            messagebox.showerror("运行失败", "任务记录不存在。")
            return
        self.open_log_manager().add_run(job, only=number or None)
        if number:
            self.status_var.set(f"只重跑子任务（第 {number} 项）；已在实时日志中心打开新标签。")
        else:
            self.status_var.set("已在实时日志中心打开新标签。")

    def open_log_manager(self) -> "RunLogManager":
        if self.log_manager is None or not self.log_manager.winfo_exists():
            self.log_manager = RunLogManager(self)
        else:
            self.log_manager.deiconify()
            self.log_manager.lift()
        return self.log_manager

    def open_selected_log(self) -> None:
        job_id = self.selected_job_id()
        if not job_id:
            messagebox.showinfo("未选择", "请先选择一个任务。")
            return
        job = db.get_job(job_id)
        if not job:
            return
        log = job.get("last_log_path")
        target = Path(log) if log else Path(job["job_dir"]) / "logs"
        if target.exists():
            os.startfile(target)
        else:
            messagebox.showinfo("暂无日志", "这个任务还没有日志。")

    def open_selected_folder(self) -> None:
        job_id = self.selected_job_id()
        if not job_id:
            messagebox.showinfo("未选择", "请先选择一个任务。")
            return
        job = db.get_job(job_id)
        if job and Path(job["job_dir"]).exists():
            os.startfile(job["job_dir"])

    def delete_selected_job(self) -> None:
        job_id = self.selected_job_id()
        if not job_id:
            messagebox.showinfo("未选择", "请先选择一个任务。")
            return
        job = db.get_job(job_id)
        if not job:
            return
        confirmed = messagebox.askyesno("确认删除", "将删除 Windows 计划任务和列表记录，任务文件夹会保留。继续？")
        if not confirmed:
            return
        try:
            delete_task(job["task_name"])
            db.delete_job(job_id)
            self.refresh_jobs()
            self.status_var.set(f"已删除任务: {job['name']}")
        except Exception as exc:
            messagebox.showerror("删除失败", str(exc))


class RunLogManager(tk.Toplevel):
    def __init__(self, master: ScheduledPyApp) -> None:
        super().__init__(master)
        self.master_app = master
        self.tabs: list[RunLogTab] = []

        self.title("实时日志中心")
        self.geometry("1120x700")
        self.minsize(860, 520)

        toolbar = ttk.Frame(self, padding=(10, 8))
        toolbar.pack(fill=tk.X)
        ttk.Button(toolbar, text="关闭当前标签", command=self.close_current_tab).pack(side=tk.LEFT)
        ttk.Button(toolbar, text="关闭已完成标签", command=self.close_finished_tabs).pack(side=tk.LEFT, padx=8)
        ttk.Button(toolbar, text="隐藏窗口", command=self.hide).pack(side=tk.RIGHT)

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

        self.protocol("WM_DELETE_WINDOW", self.hide)

    def add_run(self, job: dict, only: str | None = None) -> None:
        if only:
            job = {**job, "_only": only}  # 仅内存传递，不写回数据库
        tab = RunLogTab(self.notebook, self, job)
        self.tabs.append(tab)
        title = self.tab_title(job["name"], len(self.tabs))
        self.notebook.add(tab, text=title)
        self.notebook.select(tab)
        self.deiconify()
        self.lift()
        tab.start()

    def tab_title(self, name: str, number: int) -> str:
        clean = name.strip() or "任务"
        if len(clean) > 16:
            clean = clean[:15] + "..."
        return f"{number}. {clean}"

    def close_current_tab(self) -> None:
        selected = self.notebook.select()
        if not selected:
            return
        tab = self.nametowidget(selected)
        if isinstance(tab, RunLogTab):
            self.close_tab(tab)

    def close_finished_tabs(self) -> None:
        for tab in list(self.tabs):
            if tab.is_finished():
                self.close_tab(tab)

    def close_tab(self, tab: "RunLogTab") -> None:
        tab.close()
        if tab in self.tabs:
            self.tabs.remove(tab)
        if str(tab) in self.notebook.tabs():
            self.notebook.forget(tab)
        tab.destroy()

    def hide(self) -> None:
        self.withdraw()

    def destroy(self) -> None:
        for tab in list(self.tabs):
            tab.close()
        self.tabs.clear()
        if self.master_app.log_manager is self:
            self.master_app.log_manager = None
        super().destroy()


class RunLogTab(ttk.Frame):
    def __init__(self, parent: ttk.Notebook, manager: RunLogManager, job: dict) -> None:
        super().__init__(parent)
        self.manager = manager
        self.master_app = manager.master_app
        self.job = job
        self.process: subprocess.Popen | None = None
        self.log_path: Path | None = None
        self.log_position = 0
        self.previous_log_path = job.get("last_log_path") or ""
        self.closed = False
        self.start_failed = False
        self.finished = False

        self.status_var = tk.StringVar(value="正在启动任务...")
        ttk.Label(self, textvariable=self.status_var, anchor=tk.W, padding=(10, 8)).pack(fill=tk.X)

        frame = ttk.Frame(self, padding=(10, 0, 10, 8))
        frame.pack(fill=tk.BOTH, expand=True)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        self.text = tk.Text(
            frame,
            wrap=tk.NONE,
            font=("Consolas", 10),
            bg="#101820",
            fg="#E8EEF2",
            insertbackground="#E8EEF2",
            padx=10,
            pady=10,
        )
        y_scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=self.text.yview)
        x_scroll = ttk.Scrollbar(frame, orient=tk.HORIZONTAL, command=self.text.xview)
        self.text.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.text.grid(row=0, column=0, sticky=tk.NSEW)
        y_scroll.grid(row=0, column=1, sticky=tk.NS)
        x_scroll.grid(row=1, column=0, sticky=tk.EW)

        buttons = ttk.Frame(self, padding=(10, 0, 10, 10))
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="打开日志文件", command=self.open_log_file).pack(side=tk.LEFT)
        ttk.Button(buttons, text="打开任务文件夹", command=self.open_job_folder).pack(side=tk.LEFT, padx=8)
        ttk.Button(buttons, text="关闭本标签", command=lambda: self.manager.close_tab(self)).pack(side=tk.RIGHT)

        self.append_line("正在启动任务，等待日志文件创建...")

    def start(self) -> None:
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW
        command_args = ["--run-job", self.job["id"]]
        only = self.job.get("_only") or ""
        if only:
            command_args += ["--only", only]
        try:
            self.process = subprocess.Popen(app_command_args(*command_args), cwd=str(APP_ROOT), creationflags=flags)
        except Exception as exc:
            self.start_failed = True
            self.finished = True
            self.status_var.set("启动失败。")
            self.append_line(f"启动失败: {exc}")
            return
        self.after(300, self.poll)

    def is_finished(self) -> bool:
        return self.finished or self.start_failed or (self.process is not None and self.process.poll() is not None)

    def append_text(self, value: str) -> None:
        if self.closed:
            return
        self.text.insert(tk.END, value)
        self.text.see(tk.END)

    def append_line(self, value: str) -> None:
        self.append_text(value + "\n")

    def refresh_log_path(self) -> None:
        if self.log_path and self.log_path.exists():
            return
        latest_job = db.get_job(self.job["id"])
        if not latest_job:
            return
        latest_log = latest_job.get("last_log_path") or ""
        if latest_log and latest_log != self.previous_log_path:
            path = Path(latest_log)
            if path.exists():
                self.log_path = path
                self.log_position = 0
                self.status_var.set(f"正在运行，日志: {path}")
                self.append_line(f"已连接日志文件: {path}")

    def read_new_log(self) -> None:
        if not self.log_path or not self.log_path.exists():
            return
        with self.log_path.open("r", encoding="utf-8", errors="replace") as handle:
            handle.seek(self.log_position)
            chunk = handle.read()
            self.log_position = handle.tell()
        if chunk:
            self.append_text(chunk)

    def poll(self) -> None:
        if self.closed:
            return
        self.refresh_log_path()
        self.read_new_log()
        if self.start_failed:
            return
        if self.process and self.process.poll() is not None:
            self.refresh_log_path()
            self.read_new_log()
            exit_code = self.process.returncode
            self.finished = True
            self.status_var.set(f"任务已结束，退出码: {exit_code}")
            self.master_app.refresh_jobs()
            return
        self.after(400, self.poll)

    def open_log_file(self) -> None:
        if self.log_path and self.log_path.exists():
            os.startfile(self.log_path)
            return
        messagebox.showinfo("日志未生成", "任务还没有生成日志文件。")

    def open_job_folder(self) -> None:
        job_dir = Path(self.job["job_dir"])
        if job_dir.exists():
            os.startfile(job_dir)

    def close(self) -> None:
        self.closed = True


class EmailSettingsDialog(tk.Toplevel):
    """邮箱推送设置：全局 SMTP 配置 + 发送测试邮件。"""

    def __init__(self, master: ScheduledPyApp) -> None:
        super().__init__(master)
        self.app = master
        self.title("邮箱推送设置")
        self.transient(master)
        self.resizable(False, False)
        self.test_button: ttk.Button | None = None

        config = load_email_config()
        self.enabled_var = tk.BooleanVar(value=is_enabled(config.get("email_enabled"), default=True))
        self.to_var = tk.StringVar(value=config.get("email_to", ""))
        self.user_var = tk.StringVar(value=config.get("smtp_user", ""))
        self.password_var = tk.StringVar(value=config.get("smtp_password", ""))
        self.host_var = tk.StringVar(value=config.get("smtp_host", ""))
        self.port_var = tk.StringVar(value=config.get("smtp_port", "") or "465")
        security = (config.get("smtp_security") or "ssl").strip().lower()
        self.security_var = tk.StringVar(value=EMAIL_SECURITY_LABELS.get(security, EMAIL_SECURITY_LABELS["ssl"]))
        self.preset_var = tk.StringVar()
        self.result_var = tk.StringVar()

        container = ttk.Frame(self, padding=12)
        container.pack(fill=tk.BOTH, expand=True)
        container.columnconfigure(1, weight=1)

        ttk.Checkbutton(container, text="启用邮箱推送（所有任务共用下面的配置）", variable=self.enabled_var).grid(
            row=0, column=0, columnspan=3, sticky=tk.W, pady=(0, 8)
        )

        ttk.Label(container, text="常见邮箱预设").grid(row=1, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        preset = ttk.Combobox(
            container,
            textvariable=self.preset_var,
            values=list(EMAIL_PRESETS),
            state="readonly",
            width=22,
        )
        preset.grid(row=1, column=1, sticky=tk.W, pady=4)
        preset.bind("<<ComboboxSelected>>", self.on_preset_selected)
        ttk.Label(container, text="选中后自动填服务器和端口").grid(row=1, column=2, sticky=tk.W, padx=(8, 0), pady=4)

        fields = [
            ("收件邮箱", self.to_var, ""),
            ("发件账号", self.user_var, ""),
            ("授权码", self.password_var, "*"),
            ("SMTP 服务器", self.host_var, ""),
            ("端口", self.port_var, ""),
        ]
        for row, (label, var, show) in enumerate(fields, start=2):
            ttk.Label(container, text=label).grid(row=row, column=0, sticky=tk.W, padx=(0, 8), pady=4)
            ttk.Entry(container, textvariable=var, width=34, show=show).grid(
                row=row, column=1, columnspan=2, sticky=tk.EW, pady=4
            )

        ttk.Label(container, text="加密方式").grid(row=7, column=0, sticky=tk.W, padx=(0, 8), pady=4)
        ttk.Combobox(
            container,
            textvariable=self.security_var,
            values=list(EMAIL_SECURITY_VALUES),
            state="readonly",
            width=22,
        ).grid(row=7, column=1, sticky=tk.W, pady=4)

        ttk.Label(
            container,
            text="授权码只保存在本机 exe 旁边的 scheduled_py.sqlite3 里（明文），不要外传。",
            foreground="#666666",
        ).grid(row=8, column=0, columnspan=3, sticky=tk.W, pady=(8, 0))

        buttons = ttk.Frame(container)
        buttons.grid(row=9, column=0, columnspan=3, sticky=tk.EW, pady=(12, 0))
        ttk.Button(buttons, text="保存", command=self.save).pack(side=tk.LEFT)
        self.test_button = ttk.Button(buttons, text="发送测试邮件", command=self.send_test)
        self.test_button.pack(side=tk.LEFT, padx=8)
        ttk.Button(buttons, text="关闭", command=self.destroy).pack(side=tk.RIGHT)

        ttk.Label(container, textvariable=self.result_var, wraplength=460, justify=tk.LEFT).grid(
            row=10, column=0, columnspan=3, sticky=tk.W, pady=(8, 0)
        )
        self.grab_set()

    def on_preset_selected(self, _event: object | None = None) -> None:
        preset = EMAIL_PRESETS.get(self.preset_var.get())
        if not preset:
            return
        host, port, security = preset
        self.host_var.set(host)
        self.port_var.set(port)
        self.security_var.set(EMAIL_SECURITY_LABELS[security])

    def collect(self) -> dict[str, str]:
        return {
            "email_enabled": "1" if self.enabled_var.get() else "0",
            "email_to": self.to_var.get().strip(),
            "smtp_host": self.host_var.get().strip(),
            "smtp_port": self.port_var.get().strip(),
            "smtp_security": EMAIL_SECURITY_VALUES.get(self.security_var.get(), "ssl"),
            "smtp_user": self.user_var.get().strip(),
            "smtp_password": self.password_var.get().strip(),
        }

    def validate(self, config: dict[str, str]) -> None:
        port = config.get("smtp_port") or ""
        if port and not (port.isdigit() and 1 <= int(port) <= 65535):
            raise ValueError("端口必须是 1-65535 之间的数字。")

    def save(self) -> bool:
        config = self.collect()
        try:
            self.validate(config)
        except ValueError as exc:
            messagebox.showerror("保存失败", str(exc), parent=self)
            return False
        save_email_config(config)
        self.app.refresh_email_status()
        self.result_var.set("已保存。")
        return True

    def send_test(self) -> None:
        config = self.collect()
        try:
            self.validate(config)
        except ValueError as exc:
            messagebox.showerror("发送失败", str(exc), parent=self)
            return
        problem = email_config_problem(config)
        if problem:
            messagebox.showwarning("发送失败", problem, parent=self)
            return
        # 先保存再测试，保证测试用的就是任务运行时用的那份配置。
        save_email_config(config)
        self.app.refresh_email_status()
        if self.test_button:
            self.test_button.configure(state=tk.DISABLED)
        self.result_var.set("正在发送测试邮件...")
        threading.Thread(target=self._send_test_worker, args=(config,), daemon=True).start()

    def _send_test_worker(self, config: dict[str, str]) -> None:
        try:
            now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            response = send_email(
                config,
                "ScheduledPy 邮件推送测试",
                "\n".join(
                    [
                        "这是一封 ScheduledPy 测试邮件。",
                        "",
                        f"发送时间：{now}",
                        f"发件账号：{config['smtp_user']}",
                        f"收件邮箱：{config['email_to']}",
                        "",
                        "如果你收到这封邮件，说明邮箱推送配置可用。",
                    ]
                ),
            )
            message = f"发送成功：{response}。请到 {config['email_to']} 的收件箱（和垃圾箱）确认。"
            error = None
        except Exception as exc:
            message = f"发送失败：{exc}"
            error = exc
        try:
            self.after(0, lambda: self._send_test_done(message, error))
        except Exception:
            pass  # 对话框已关闭

    def _send_test_done(self, message: str, error: Exception | None) -> None:
        if self.test_button:
            self.test_button.configure(state=tk.NORMAL)
        self.result_var.set(message)
        if error:
            messagebox.showerror("发送失败", message, parent=self)


def main() -> None:
    app = ScheduledPyApp()
    app.mainloop()


if __name__ == "__main__":
    main()
