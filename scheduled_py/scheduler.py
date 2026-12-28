from __future__ import annotations

import locale
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from .config import APP_ROOT, TASK_FOLDER, app_task_action


TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
ET.register_namespace("", TASK_NS)

DAY_NAMES = {
    "MON": "Monday",
    "TUE": "Tuesday",
    "WED": "Wednesday",
    "THU": "Thursday",
    "FRI": "Friday",
    "SAT": "Saturday",
    "SUN": "Sunday",
}


def task_name_for_job(job_id: str) -> str:
    return f"{TASK_FOLDER}\\{job_id}"


def _node(parent: ET.Element, tag: str, text: str | None = None) -> ET.Element:
    child = ET.SubElement(parent, f"{{{TASK_NS}}}{tag}")
    if text is not None:
        child.text = text
    return child


def _start_boundary(job: dict) -> str:
    date_value = job.get("schedule_date") or ""
    if not date_value:
        from datetime import date

        date_value = date.today().isoformat()
    return f"{date_value}T{job['schedule_time']}:00"


def _hourly_start_boundary(job: dict) -> str:
    date_value = job.get("schedule_date") or ""
    if not date_value:
        from datetime import date

        date_value = date.today().isoformat()
    minute = (job.get("schedule_time") or "00:00").split(":")[1].zfill(2)
    return f"{date_value}T00:{minute}:00"


def build_task_xml(job: dict) -> ET.ElementTree:
    task = ET.Element(f"{{{TASK_NS}}}Task", {"version": "1.4"})
    registration = _node(task, "RegistrationInfo")
    _node(registration, "Description", f"ScheduledPy job: {job['name']}")

    triggers = _node(task, "Triggers")
    schedule_type = job["schedule_type"]
    if schedule_type == "once":
        trigger = _node(triggers, "TimeTrigger")
        _node(trigger, "StartBoundary", _start_boundary(job))
        _node(trigger, "Enabled", "true")
    elif schedule_type == "daily":
        trigger = _node(triggers, "CalendarTrigger")
        _node(trigger, "StartBoundary", _start_boundary(job))
        _node(trigger, "Enabled", "true")
        by_day = _node(trigger, "ScheduleByDay")
        _node(by_day, "DaysInterval", "1")
    elif schedule_type == "weekly":
        trigger = _node(triggers, "CalendarTrigger")
        _node(trigger, "StartBoundary", _start_boundary(job))
        _node(trigger, "Enabled", "true")
        by_week = _node(trigger, "ScheduleByWeek")
        _node(by_week, "WeeksInterval", "1")
        days = _node(by_week, "DaysOfWeek")
        for day in (job.get("weekdays") or "MON").split(","):
            day_name = DAY_NAMES.get(day.strip().upper())
            if day_name:
                _node(days, day_name)
    elif schedule_type == "hourly":
        trigger = _node(triggers, "CalendarTrigger")
        _node(trigger, "StartBoundary", _hourly_start_boundary(job))
        _node(trigger, "Enabled", "true")
        selected = [day.strip().upper() for day in (job.get("weekdays") or "").split(",") if day.strip()]
        if not selected or len(selected) == 7:
            by_day = _node(trigger, "ScheduleByDay")
            _node(by_day, "DaysInterval", "1")
        else:
            by_week = _node(trigger, "ScheduleByWeek")
            _node(by_week, "WeeksInterval", "1")
            days = _node(by_week, "DaysOfWeek")
            for day in selected:
                day_name = DAY_NAMES.get(day)
                if day_name:
                    _node(days, day_name)
        repetition = _node(trigger, "Repetition")
        _node(repetition, "Interval", "PT1H")
        _node(repetition, "StopAtDurationEnd", "false")
    else:
        raise ValueError(f"Unsupported schedule type: {schedule_type}")

    principals = _node(task, "Principals")
    principal = _node(principals, "Principal")
    principal.set("id", "Author")
    _node(principal, "LogonType", "InteractiveToken")
    _node(principal, "RunLevel", "LeastPrivilege")

    settings = _node(task, "Settings")
    _node(settings, "MultipleInstancesPolicy", "IgnoreNew")
    _node(settings, "DisallowStartIfOnBatteries", "false")
    _node(settings, "StopIfGoingOnBatteries", "false")
    _node(settings, "AllowHardTerminate", "true")
    _node(settings, "StartWhenAvailable", "false")
    _node(settings, "RunOnlyIfNetworkAvailable", "false")
    _node(settings, "WakeToRun", "true")
    _node(settings, "Enabled", "true")
    _node(settings, "AllowStartOnDemand", "true")
    _node(settings, "ExecutionTimeLimit", "P7D")
    _node(settings, "Priority", "7")

    actions = _node(task, "Actions")
    actions.set("Context", "Author")
    exec_node = _node(actions, "Exec")
    command, arguments = app_task_action(job["id"])
    _node(exec_node, "Command", command)
    _node(exec_node, "Arguments", arguments)
    _node(exec_node, "WorkingDirectory", str(APP_ROOT))
    return ET.ElementTree(task)


def _run_schtasks(args: list[str]) -> subprocess.CompletedProcess[str]:
    encoding = locale.getpreferredencoding(False)
    return subprocess.run(
        ["schtasks.exe", *args],
        capture_output=True,
        text=True,
        encoding=encoding,
        errors="replace",
        check=False,
    )


def create_or_update_task(job: dict) -> None:
    tree = build_task_xml(job)
    with tempfile.NamedTemporaryFile("wb", suffix=".xml", delete=False) as tmp:
        xml_path = Path(tmp.name)
        tree.write(tmp, encoding="utf-16", xml_declaration=True)
    try:
        result = _run_schtasks(["/Create", "/TN", job["task_name"], "/XML", str(xml_path), "/F"])
        if result.returncode != 0:
            output = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(output or f"schtasks exited with {result.returncode}")
    finally:
        xml_path.unlink(missing_ok=True)


def delete_task(task_name: str) -> None:
    result = _run_schtasks(["/Delete", "/TN", task_name, "/F"])
    if result.returncode != 0:
        output = (result.stderr or result.stdout or "").strip()
        if "cannot find" not in output.lower() and "找不到" not in output:
            raise RuntimeError(output or f"schtasks exited with {result.returncode}")
