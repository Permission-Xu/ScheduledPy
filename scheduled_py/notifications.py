from __future__ import annotations

import json
import smtplib
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

from . import db


def _post_json(url: str, payload: dict, timeout: int = 15) -> str:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def _post_form(url: str, payload: dict, timeout: int = 15) -> str:
    data = urllib.parse.urlencode(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def send_notification(job: dict, title: str, content: str, mention_mobiles: list[str] | None = None) -> str:
    channel = (job.get("notification_type") or "none").strip()
    target = (job.get("notification_target") or "").strip()
    if channel == "none" or not target:
        return "notification skipped"

    if channel == "wecom":
        text = {"content": f"{title}\n\n{content}"}
        # 企业微信群机器人用手机号 @ 成员：手机号必须在该企业通讯录内，且机器人在同一群。
        mobiles = [mobile.strip() for mobile in (mention_mobiles or []) if mobile and mobile.strip()]
        if mobiles:
            text["mentioned_mobile_list"] = mobiles
        return _post_json(target, {"msgtype": "text", "text": text})

    if channel == "pushplus":
        payload = {"token": target, "title": title, "content": content, "template": "txt"}
        return _post_json("https://www.pushplus.plus/send", payload)

    if channel == "serverchan":
        url = f"https://sctapi.ftqq.com/{target}.send"
        return _post_form(url, {"title": title, "desp": content})

    if channel == "json_webhook":
        payload = {"title": title, "content": content, "job_id": job["id"], "job_name": job["name"]}
        return _post_json(target, payload)

    raise ValueError(f"Unknown notification channel: {channel}")


# ---------------------------------------------------------------------------
# 邮箱推送：独立于上面的原有推送通道。SMTP 配置存在 settings 表（全局共用），
# 每个任务只在 jobs.email_enabled 里存一个开关。
# ---------------------------------------------------------------------------

EMAIL_SETTING_KEYS = (
    "email_enabled",
    "email_to",
    "smtp_host",
    "smtp_port",
    "smtp_security",
    "smtp_user",
    "smtp_password",
)

EMAIL_TIMEOUT = 20
EMAIL_LOG_TAIL_LINES = 60
EMAIL_LOG_TAIL_CHARS = 12000


def is_enabled(value: object, default: bool = True) -> bool:
    """把数据库里的开关值（1 / 0 / '' / None）转成布尔值。"""
    if value is None or value == "":
        return default
    try:
        return bool(int(value))
    except (TypeError, ValueError):
        return str(value).strip().lower() in ("1", "true", "yes", "on")


def load_email_config() -> dict[str, str]:
    """读取全局邮箱推送配置，缺省项补空字符串。"""
    config = {key: "" for key in EMAIL_SETTING_KEYS}
    config.update(db.get_settings(EMAIL_SETTING_KEYS))
    return config


def save_email_config(config: dict[str, str]) -> None:
    db.set_settings({key: str(config.get(key, "") or "").strip() for key in EMAIL_SETTING_KEYS})


def email_config_problem(config: dict[str, str]) -> str:
    """返回空字符串表示配置可用，否则返回不能发信的原因。"""
    if not is_enabled(config.get("email_enabled"), default=True):
        return "邮箱推送未启用"
    required = (
        ("email_to", "收件邮箱"),
        ("smtp_host", "SMTP 服务器"),
        ("smtp_user", "发件账号"),
        ("smtp_password", "授权码"),
    )
    missing = [label for key, label in required if not (config.get(key) or "").strip()]
    if missing:
        return "邮箱推送未配置完整，缺少：" + "、".join(missing)
    return ""


def log_tail(path: Path | None, max_lines: int = EMAIL_LOG_TAIL_LINES, max_chars: int = EMAIL_LOG_TAIL_CHARS) -> str:
    """读取日志最后若干行，读不到时返回空字符串。"""
    if not path:
        return ""
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        return ""
    tail = "".join(lines[-max_lines:]).rstrip()
    if len(tail) > max_chars:
        tail = "…" + tail[-max_chars:]
    return tail


def build_email_body(content: str, status: str, log_path: Path | None = None) -> str:
    parts = [(content or "").strip()]
    if status != "success":
        tail = log_tail(log_path)
        if tail:
            parts.append(f"---- 日志末尾（最多 {EMAIL_LOG_TAIL_LINES} 行）----")
            parts.append(tail)
    return "\n\n".join(part for part in parts if part)


def send_email(config: dict[str, str], subject: str, body: str) -> str:
    """按配置发一封纯文本邮件：成功返回一句结果说明，失败抛异常。"""
    host = (config.get("smtp_host") or "").strip()
    port = int(str(config.get("smtp_port") or 465).strip())
    security = (config.get("smtp_security") or "ssl").strip().lower()
    user = (config.get("smtp_user") or "").strip()
    password = config.get("smtp_password") or ""
    recipient = (config.get("email_to") or "").strip()

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = formataddr(("ScheduledPy", user))
    message["To"] = recipient
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=user.rpartition("@")[2] or None)
    # quoted-printable：中文和超长日志行都能安全编码，不会被对端判为格式错误。
    message.set_content(body, subtype="plain", charset="utf-8", cte="quoted-printable")

    if security == "starttls":
        with smtplib.SMTP(host, port, timeout=EMAIL_TIMEOUT) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(user, password)
            server.send_message(message)
    else:
        with smtplib.SMTP_SSL(host, port, timeout=EMAIL_TIMEOUT) as server:
            server.login(user, password)
            server.send_message(message)
    return f"email sent to {recipient} via {host}:{port} ({security})"


def send_email_notification(
    job: dict,
    title: str,
    content: str,
    status: str,
    log_path: Path | None = None,
) -> str:
    """任务结束后的邮件入口：成功和失败都发，失败时附带日志末尾。"""
    if not is_enabled(job.get("email_enabled"), default=True):
        return "email skipped: 这个任务没有勾选邮件推送"
    config = load_email_config()
    problem = email_config_problem(config)
    if problem:
        return f"email skipped: {problem}"
    return send_email(config, title, build_email_body(content, status, log_path))
