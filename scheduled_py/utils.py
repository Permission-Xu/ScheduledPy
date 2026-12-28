from __future__ import annotations

import datetime as dt
import re
import unicodedata


def now_iso() -> str:
    return dt.datetime.now().replace(microsecond=0).isoformat(sep=" ")


def safe_slug(value: str, fallback: str = "job") -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", normalized).strip("-._")
    return slug[:48] or fallback


def parse_hhmm(value: str) -> dt.time:
    return dt.datetime.strptime(value.strip(), "%H:%M").time()


def parse_date(value: str) -> dt.date:
    return dt.datetime.strptime(value.strip(), "%Y-%m-%d").date()

