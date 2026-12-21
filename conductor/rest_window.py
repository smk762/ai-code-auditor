"""Rest-window scheduling helpers."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


@dataclass(slots=True)
class RestWindowConfig:
    timezone: str
    start: time
    end: time
    wrap_up_before_end_minutes: int
    inflight_grace_s: int
    max_tasks_per_session: int
    name: str = "nightly"


REST_TZ_ENV = "AI_AUDIT_REST_TZ"


def load_rest_windows(path: str | Path | None = None) -> RestWindowConfig:
    """Load the rest window. ``AI_AUDIT_REST_TZ`` (an IANA name) overrides the file's
    ``timezone`` so a host can run the window in local time while the checked-in default
    stays UTC."""
    from auditor.profile import config_path

    raw: dict[str, Any] = {}
    p = Path(path or config_path("rest_windows.yaml"))
    if p.exists():
        with p.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    windows = raw.get("windows") or [{"name": "nightly", "start": "00:30", "end": "06:00"}]
    w0 = windows[0]
    tz = (os.getenv(REST_TZ_ENV) or "").strip() or str(raw.get("timezone") or "UTC")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        source = REST_TZ_ENV if os.getenv(REST_TZ_ENV, "").strip() else f"{p} timezone"
        raise ValueError(f"{source}: unknown IANA timezone {tz!r}") from exc

    def _parse(key: str, value: Any) -> time:
        # YAML 1.1 reads an unquoted 22:30 as the base-60 integer 1350; map it back.
        if isinstance(value, int) and not isinstance(value, bool):
            h, m = divmod(value, 60)
        elif isinstance(value, str) and value.count(":") == 1:
            hh, mm = value.split(":")
            try:
                h, m = int(hh), int(mm)
            except ValueError:
                h = m = -1
        else:
            h = m = -1
        if not (0 <= h < 24 and 0 <= m < 60):
            raise ValueError(f"{p} {key}: {value!r} is not an HH:MM time (quote it, e.g. \"22:30\")")
        return time(h, m)

    return RestWindowConfig(
        timezone=tz,
        start=_parse("start", w0.get("start", "00:30")),
        end=_parse("end", w0.get("end", "06:00")),
        wrap_up_before_end_minutes=int(raw.get("wrap_up_before_end_minutes", 20)),
        inflight_grace_s=int(raw.get("inflight_grace_s", 120)),
        max_tasks_per_session=int(raw.get("max_tasks_per_session", 12)),
        name=str(w0.get("name", "nightly")),
    )


def _now(cfg: RestWindowConfig) -> datetime:
    return datetime.now(ZoneInfo(cfg.timezone))


def _local(cfg: RestWindowConfig, now: datetime | None) -> datetime:
    """*now* as wall-clock time in the window's timezone: an aware datetime is converted, a
    naive one is read as already being in that zone. None means the current time."""
    tz = ZoneInfo(cfg.timezone)
    if now is None:
        return datetime.now(tz)
    if now.tzinfo is None or now.utcoffset() is None:
        return now.replace(tzinfo=tz)
    return now.astimezone(tz)


def in_rest_window(cfg: RestWindowConfig, now: datetime | None = None) -> bool:
    now = _local(cfg, now)
    t = now.timetz().replace(tzinfo=None)
    if cfg.start <= cfg.end:
        return cfg.start <= t < cfg.end
    # wraps midnight
    return t >= cfg.start or t < cfg.end


def wrap_up_deadline(cfg: RestWindowConfig, now: datetime | None = None) -> datetime:
    now = _local(cfg, now)
    end_dt = datetime.combine(now.date(), cfg.end, tzinfo=ZoneInfo(cfg.timezone))
    # Today's end once it has passed means tomorrow's, whether or not the window wraps
    # midnight (for a wrapping one, times before the end are still in last night's window).
    if now.timetz().replace(tzinfo=None) >= cfg.end:
        end_dt = end_dt + timedelta(days=1)
    return end_dt - timedelta(minutes=cfg.wrap_up_before_end_minutes)


def should_freeze_launches(cfg: RestWindowConfig, now: datetime | None = None) -> bool:
    now = _local(cfg, now)
    if not in_rest_window(cfg, now):
        return True
    return now >= wrap_up_deadline(cfg, now)


def next_window_start_label(cfg: RestWindowConfig, now: datetime | None = None) -> str:
    now = _local(cfg, now)
    start_dt = datetime.combine(now.date(), cfg.start, tzinfo=ZoneInfo(cfg.timezone))
    if now.timetz().replace(tzinfo=None) >= cfg.start:
        start_dt = start_dt + timedelta(days=1)
    return start_dt.strftime("%Y-%m-%d %H:%M %Z")
