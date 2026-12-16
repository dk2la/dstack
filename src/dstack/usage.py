"""The Claude account's Limit windows: how much of each is used, read without spending tokens.

The first source is `claude -p /usage`: its answer has one line per Limit window,
`Current <window>: N% used · … resets <when>`. Nothing else in that text is read,
since its wording is not a stable API. When that call fails, or none of its lines
can be read, the latest `rate_limit_event` in the run logs stands in: it gives the
five-hour and weekly windows as they were when it was written. When neither has
anything, the limits are unknown.

The overage status only ever comes from a `rate_limit_event`. dstack only shows the
limits: it never stops or delays a run because of them.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

USAGE_TIMEOUT_SECONDS = 60
WARNING_PERCENT = 90
Source = Literal["usage", "log", "unknown"]
Level = Literal["normal", "warning", "exhausted"]

_LINE = re.compile(
    r"^\s*Current\s+(?P<name>[^:]+?)\s*:\s*(?P<percent>\d+(?:\.\d+)?)\s*%\s*used\b(?P<rest>.*)$",
    re.IGNORECASE,
)
_RESETS = re.compile(r"\bresets\s+(?P<when>.+?)\s*$", re.IGNORECASE)
# "Dec 16 at 3:20am (Europe/Paris)", "Dec 21 at 1am", "3:20am (Europe/Paris)", "15:00"
_WHEN = re.compile(
    r"^(?:(?P<month>[A-Za-z]{3})[A-Za-z]*\.?\s+(?P<day>\d{1,2})(?:,?\s+(?P<year>\d{4}))?"
    r"(?:\s+at|,)?\s+)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>am|pm)?"
    r"\s*(?:\((?P<zone>[^)]+)\))?$",
    re.IGNORECASE,
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
# The windows a `rate_limit_event` names, as `/usage` names them.
_LOG_WINDOWS = (("five_hour", "session"), ("seven_day", "week (all models)"))


@dataclass(frozen=True)
class Window:
    """One Limit window of the account."""

    name: str  # as Claude names it: "session", "week (all models)", "week (Fable)"
    percent: float  # how much of it is used
    resets_at: float | None = None  # seconds since the epoch
    status: str | None = None  # Claude's word for it, when it gave one: "allowed_warning"…

    @property
    def short(self) -> str:
        """The window's name in a few characters: "5h", "week", "week Fable"."""
        name = " ".join(self.name.split())
        lowered = name.lower()
        if lowered in ("session", "5-hour session", "five_hour"):
            return "5h"
        if lowered.startswith("week"):
            scope = re.fullmatch(r"week\s*\((.+)\)", name, re.IGNORECASE)
            if scope is None or scope.group(1).strip().lower() in ("all models", "all"):
                return "week"
            return f"week {scope.group(1).strip()}"
        return name

    @property
    def level(self) -> Level:
        if self.status == "rejected" or self.percent >= 100:
            return "exhausted"
        if self.status == "allowed_warning" or self.percent >= WARNING_PERCENT:
            return "warning"
        return "normal"


@dataclass(frozen=True)
class Overage:
    """Whether usage may go past an exhausted window, and why not."""

    status: str | None  # "allowed" or "rejected"
    reason: str | None  # why not: "out_of_credits", "org_level_disabled"…
    using: bool  # whether usage is past a window right now


@dataclass(frozen=True)
class Limits:
    """The account's Limit windows, when they were read and where from."""

    windows: tuple[Window, ...] = ()
    overage: Overage | None = None
    read_at: float | None = None  # when the data is from, in seconds since the epoch
    source: Source = "unknown"

    @property
    def level(self) -> Level | None:
        """The worst of the windows, or None when there are none."""
        levels = [window.level for window in self.windows]
        for level in ("exhausted", "warning", "normal"):
            if level in levels:
                return level
        return None

    def to_json(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "read_at": _iso(self.read_at),
            "level": self.level,
            "windows": [
                {
                    "name": window.name,
                    "short": window.short,
                    "percent": window.percent,
                    "resets_at": _iso(window.resets_at),
                    "status": window.status,
                    "level": window.level,
                }
                for window in self.windows
            ],
            "overage": None
            if self.overage is None
            else {
                "status": self.overage.status,
                "reason": self.overage.reason,
                "using": self.overage.using,
            },
        }


def read_limits(
    ask: Callable[[], str | None],
    runs_dir: Path | None,
    clock: Callable[[], float] = time.time,
) -> Limits:
    """The account's limits now: from `ask()`, the text `/usage` answers with, or the
    run logs in `runs_dir` when that gives nothing. Never raises."""
    now = clock()
    try:
        text = ask()
    except Exception:  # noqa: BLE001 - a broken source is an unread one
        text = None
    windows = parse_usage(text, now) if text else ()
    event, written = latest_rate_limit(runs_dir) if runs_dir is not None else (None, None)
    overage = _overage(event) if event is not None else None
    if windows:
        return Limits(windows, overage, now, "usage")
    logged = _log_windows(event) if event is not None else ()
    if logged:
        return Limits(logged, overage, written, "log")
    return Limits(overage=overage, read_at=now, source="unknown")


def ask_claude(
    command: Sequence[str] = ("claude",), timeout: float = USAGE_TIMEOUT_SECONDS
) -> str | None:
    """The text `claude -p /usage` answers with, or None when it could not be had."""
    try:
        done = subprocess.run(
            [*command, "-p", "/usage", "--output-format", "json"],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if done.returncode != 0:
        return None
    output = done.stdout.decode(errors="replace")
    try:
        answer = json.loads(output)
    except ValueError:
        return output  # an answer in plain text is read as it is
    if not isinstance(answer, dict) or answer.get("is_error"):
        return None
    result = answer.get("result")
    return result if isinstance(result, str) else None


def parse_usage(text: str, now: float) -> tuple[Window, ...]:
    """Every `Current …: N% used · … resets …` line of a `/usage` answer, in order.
    Any other line is not read."""
    windows: list[Window] = []
    for line in text.splitlines():
        found = _LINE.match(line)
        if found is None:
            continue
        try:
            percent = float(found["percent"])
        except ValueError:
            continue
        # A window's line always says when it resets: one that does not is other text.
        resets = [_RESETS.search(part) for part in found["rest"].split("·")]
        when = next((match for match in resets if match is not None), None)
        if when is None:
            continue
        resets_at = parse_reset(when["when"], now)
        windows.append(Window(" ".join(found["name"].split()), percent, resets_at))
    return tuple(windows)


def parse_reset(text: str, now: float) -> float | None:
    """When a window resets, from Claude's words for it: "Dec 21 at 1am (Europe/Paris)".

    A date without a year is the one nearest `now`; a time without a date is its next
    occurrence. Times are in the zone named, or in local time when none is.
    """
    text = text.strip()
    found = _WHEN.match(text) or _WHEN.match(text + " 0:00")  # a date alone: its midnight
    if found is None:
        return None
    hour, minute = int(found["hour"]), int(found["minute"] or 0)
    meridiem = (found["meridiem"] or "").lower()
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridiem == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    zone: tzinfo | None = None
    if found["zone"]:
        try:
            zone = ZoneInfo(found["zone"].strip())
        except (ZoneInfoNotFoundError, ValueError):
            zone = None
    today = datetime.fromtimestamp(now, zone)
    try:
        if found["month"]:
            month = _MONTHS.index(found["month"].lower()) + 1
            years = [int(found["year"])] if found["year"] else [today.year - 1, today.year, today.year + 1]
            candidates = [
                today.replace(year=year, month=month, day=int(found["day"]), hour=hour,
                              minute=minute, second=0, microsecond=0)
                for year in years
            ]  # fmt: skip
            return min(candidates, key=lambda when: abs(when.timestamp() - now)).timestamp()
        reset = today.replace(hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError:  # a month or a day no calendar has
        return None
    if reset.timestamp() < now - 60:
        reset += timedelta(days=1)
    return reset.timestamp()


def latest_rate_limit(runs_dir: Path) -> tuple[dict[str, Any] | None, float | None]:
    """The latest `rate_limit_event` in the run logs that says anything, and when it
    was written: the newest log that has one, its last one."""
    try:
        logs = [
            (log.stat().st_mtime, log)
            for folder in runs_dir.iterdir()
            if folder.is_dir()
            for log in folder.glob("issue-*.log")
        ]
    except OSError:
        return None, None
    for modified, log in sorted(logs, key=lambda pair: pair[0], reverse=True):
        try:
            data = log.read_bytes()
        except OSError:
            continue
        end = len(data)
        while (at := data.rfind(b"rate_limit_event", 0, end)) >= 0:
            start = data.rfind(b"\n", 0, at) + 1
            stop = data.find(b"\n", at)
            end = start
            try:
                event = json.loads(data[start : len(data) if stop < 0 else stop])
            except (ValueError, RecursionError):
                continue
            if (
                isinstance(event, dict)
                and event.get("type") == "rate_limit_event"
                and isinstance(event.get("rate_limit_info"), dict)
            ):
                return event, _written(event) or modified
            if end == 0:
                break
    return None, None


def _log_windows(event: dict[str, Any]) -> tuple[Window, ...]:
    info = event.get("rate_limit_info")
    windows = info.get("unifiedWindows") if isinstance(info, dict) else None
    if not isinstance(windows, dict):
        return ()
    found: list[Window] = []
    for key, name in _LOG_WINDOWS:
        window = windows.get(key)
        if not isinstance(window, dict):
            continue
        used = window.get("utilization")
        if not isinstance(used, int | float) or isinstance(used, bool):
            continue
        resets = window.get("resetsAt")
        status = window.get("status")
        found.append(
            Window(
                name,
                round(float(used) * 100, 1),
                float(resets) if isinstance(resets, int | float) and not isinstance(resets, bool) else None,
                status if isinstance(status, str) else None,
            )
        )
    return tuple(found)


def _overage(event: dict[str, Any]) -> Overage | None:
    info = event.get("rate_limit_info")
    if not isinstance(info, dict) or "overageStatus" not in info:
        return None
    status, reason = info.get("overageStatus"), info.get("overageDisabledReason")
    return Overage(
        status if isinstance(status, str) else None,
        reason if isinstance(reason, str) else None,
        info.get("isUsingOverage") is True,
    )


def _written(event: dict[str, Any]) -> float | None:
    stamp = event.get("written_at") or event.get("timestamp")
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _iso(moment: float | None) -> str | None:
    if moment is None:
        return None
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def limits_line(limits: Limits, zone: tzinfo | None = None) -> str:
    """The limits in one line, for `dstack status`:
    `Claude limits: 5h 33% (resets 03:20) · week 14% (resets Dec 21) · week Fable 17%`.

    A window that resets when the one before it does says so only once. Data from a
    run log says when it is from; with no data the limits are unknown, never 0%.
    """
    if not limits.windows:
        return "Claude limits: unknown"
    parts: list[str] = []
    shown: float | None = None
    for window in limits.windows:
        part = f"{window.short} {_percent(window.percent)}"
        if window.level == "exhausted":
            part += " (limit reached)"
        if window.resets_at is not None and window.resets_at != shown:
            part += f" (resets {_reset(window, zone)})"
            shown = window.resets_at
        parts.append(part)
    if limits.source == "log" and limits.read_at is not None:
        parts.append(f"data from {datetime.fromtimestamp(limits.read_at, zone):%H:%M}")
    return "Claude limits: " + " · ".join(parts)


def _percent(value: float) -> str:
    return f"{round(value)}%" if abs(value - round(value)) < 0.05 else f"{value:.1f}%"


def _reset(window: Window, zone: tzinfo | None) -> str:
    assert window.resets_at is not None
    when = datetime.fromtimestamp(window.resets_at, zone)
    if window.short == "5h":
        return f"{when:%H:%M}"
    return f"{when:%b} {when.day}"
