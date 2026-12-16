"""The Claude account's Limit windows: read from `claude -p /usage`, else from the run logs.

`/usage` spends no tokens. Its text is not a stable API, so only its
`Current …: N% used · … resets …` lines are read and the rest is ignored. When it
fails, or none of its lines can be read, the latest `rate_limit_event` in the run
logs stands in, marked with when it was written. With neither, the limits are unknown.

`/usage` reports no status and no overage: a window's status is kept only when a log's
event reported it, and overage always comes from the latest event, with its own time.

Nothing here acts on the limits: they are only shown.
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

Source = Literal["/usage", "log", "unknown"]
# What Claude reports of a Limit window, or of overage, in a `rate_limit_event`.
ReportedStatus = Literal["allowed", "allowed_warning", "rejected"]
_REPORTED: tuple[ReportedStatus, ...] = ("allowed", "allowed_warning", "rejected")
# How a Limit window is shown: normal, warning (`allowed_warning` or 90% and up) or
# exhausted (`rejected` or 100%).
Level = Literal["normal", "warning", "exhausted"]
_LEVELS: tuple[Level, ...] = ("normal", "warning", "exhausted")
WARNING_PERCENT = 90

USAGE_TIMEOUT_SECONDS = 30

# "Current week (Fable): 17% used · resets Dec 21 at 1am (Europe/Paris)"
_WINDOW_LINE = re.compile(r"^\s*Current\s+(?P<name>[^:]+?)\s*:\s*(?P<used>\d+(?:\.\d+)?)\s*%\s*used\b(?P<rest>.*)$")
_RESETS = re.compile(
    r"resets\s+"
    r"(?:(?P<month>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:,?\s+(?P<year>\d{4}))?)?"
    r"\s*(?:at\s+)?"
    r"(?:(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>am|pm)?)?"
    r"\s*(?:\((?P<zone>[^)]+)\))?",
    re.IGNORECASE,
)
_MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1
)}  # fmt: skip
# The rate_limit_event's windows, by the names `/usage` gives them on the status line.
_LOG_WINDOWS = {"five_hour": "5h", "seven_day": "week"}


@dataclass(frozen=True)
class LimitWindow:
    """One Limit window: how full it is (0–100%), when it resets, and its status."""

    name: str  # as the status line shows it: "5h", "week", "week Fable"
    utilization: float  # percent used
    resets_at: float | None  # seconds since the epoch, when it could be read
    # The status Claude reported, when it reported one: a log's event does, `/usage` does not.
    status: ReportedStatus | None

    @property
    def level(self) -> Level:
        """From the reported status, or the percentage when that says worse."""
        if self.status == "rejected" or self.utilization >= 100:
            return "exhausted"
        if self.status == "allowed_warning" or self.utilization >= WARNING_PERCENT:
            return "warning"
        return "normal"


@dataclass(frozen=True)
class Overage:
    """Whether usage may go past an exhausted window, and why not.

    Only a run log's `rate_limit_event` reports it, so it is as of when that event was
    logged, which can be older than the windows it is shown with.
    """

    status: ReportedStatus
    disabled_reason: str | None = None  # e.g. "out_of_credits"
    in_use: bool = False
    read_at: float | None = None  # when the event that reported it was logged


@dataclass(frozen=True)
class Limits:
    """The account's Limit windows as last read, and where they came from."""

    windows: tuple[LimitWindow, ...] = ()
    overage: Overage | None = None
    read_at: float | None = None  # when the windows are from: now for `/usage`, the event's time for a log
    source: Source = "unknown"

    @property
    def known(self) -> bool:
        return self.source != "unknown"

    @property
    def level(self) -> Level:
        """The worst of the windows' levels: what the indicator's colour says."""
        return _LEVELS[max((_LEVELS.index(window.level) for window in self.windows), default=0)]

    def as_json(self) -> dict[str, Any]:
        """The limits as the page shows them, in the header indicator and its popover.
        Times are UTC ISO stamps."""
        overage = self.overage
        return {
            "source": self.source,
            "read_at": _stamp(self.read_at),
            "level": self.level,
            "windows": [
                {
                    "name": window.name,
                    "utilization": window.utilization,
                    "resets_at": _stamp(window.resets_at),
                    "status": window.status,  # None unless Claude reported one
                    "level": window.level,
                }
                for window in self.windows
            ],
            # Only a run log reports overage, so it says when it was logged.
            "overage": None if overage is None else {
                "status": overage.status,
                "disabled_reason": overage.disabled_reason,
                "in_use": overage.in_use,
                "source": "log",
                "read_at": _stamp(overage.read_at),
            },
        }  # fmt: skip


UNKNOWN = Limits()


def _stamp(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_usage(command: Sequence[str] = ("claude",)) -> str:
    """The `result` text of `claude -p /usage`. Raises when there is none."""
    done = subprocess.run(
        [*command, "-p", "/usage", "--output-format", "json"],
        capture_output=True, stdin=subprocess.DEVNULL, timeout=USAGE_TIMEOUT_SECONDS,
    )  # fmt: skip
    if done.returncode != 0:
        raise RuntimeError(f"claude -p /usage exited with {done.returncode}")
    answer = json.loads(done.stdout)
    if not isinstance(answer, dict) or answer.get("is_error") or not isinstance(answer.get("result"), str):
        raise RuntimeError("claude -p /usage gave no result")
    return answer["result"]


class UsageReader:
    """Reads the Limit windows. `read()` never raises."""

    def __init__(
        self,
        runs_dir: Path | None,
        usage: Callable[[], str] = run_usage,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """`usage` returns the `/usage` result text; `runs_dir` holds the run logs."""
        self._runs_dir = runs_dir
        self._usage = usage
        self._clock = clock

    def read(self) -> Limits:
        now = self._clock()
        logged = _latest_event(self._runs_dir) if self._runs_dir else None
        try:
            windows = parse_usage(self._usage(), now)
        except Exception:  # noqa: BLE001 - a missing or broken claude: fall back to the logs
            windows = ()
        if windows:
            return Limits(windows, logged.overage if logged else None, now, "/usage")
        return logged or UNKNOWN


def parse_usage(text: str, now: float) -> tuple[LimitWindow, ...]:
    """Every `Current …: N% used · … resets …` line of the `/usage` text, as a window."""
    windows: list[LimitWindow] = []
    for line in text.splitlines():
        match = _WINDOW_LINE.match(line)
        if match is None:
            continue
        used = float(match["used"])
        resets = _RESETS.search(match["rest"])
        windows.append(
            LimitWindow(
                name=_label(match["name"]),
                utilization=used,
                resets_at=_reset_time(resets, now) if resets else None,
                status=None,
            )
        )
    return tuple(windows)


def _label(name: str) -> str:
    """`/usage`'s window name as the status line shows it: "week (Fable)" is "week Fable"."""
    name = " ".join(name.split())
    if name.lower() == "session":
        return "5h"
    found = re.fullmatch(r"(.*?)\s*\((.*)\)", name)
    if found is None:
        return name
    base, scope = found[1], found[2].strip()
    return base if scope.lower() == "all models" else f"{base} {scope}".strip()


def _reported(status: Any) -> ReportedStatus | None:
    return next((known for known in _REPORTED if known == status), None)


def _reset_time(found: re.Match[str], now: float) -> float | None:
    """The reset `/usage` names ("Dec 16 at 3:20am (Europe/Paris)"), as seconds since the epoch.

    A date without a year is the next one that is not long past; a time without a date
    is the next one after `now`. A zone that is not named, or not known, is local time.
    """
    month = _MONTHS.get((found["month"] or "").lower()[:3]) if found["month"] else None
    if found["month"] and month is None:
        return None
    if month is None and found["hour"] is None:
        return None
    hour, minute = int(found["hour"] or 0), int(found["minute"] or 0)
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
        if month is None:
            reset = today.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if reset.timestamp() <= now:
                reset += timedelta(days=1)
            return reset.timestamp()
        year = int(found["year"]) if found["year"] else today.year
        reset = today.replace(year=year, month=month, day=int(found["day"]), hour=hour,
                              minute=minute, second=0, microsecond=0)  # fmt: skip
        if not found["year"] and reset.timestamp() < now - 86400:
            reset = reset.replace(year=year + 1)
        return reset.timestamp()
    except ValueError:  # a day the month does not have
        return None


def _latest_event(runs_dir: Path) -> Limits | None:
    """The limits in the latest `rate_limit_event` with windows, across the run logs."""
    try:
        logs = sorted(
            ((path.stat().st_mtime, path) for path in runs_dir.rglob("*.log") if path.is_file()),
            reverse=True,
        )
    except OSError:
        return None
    for modified, path in logs:
        try:
            lines = path.read_bytes().splitlines()
        except OSError:
            continue
        for raw in reversed(lines):
            if b"rate_limit_event" not in raw or b"unifiedWindows" not in raw:
                continue
            limits = _from_event(raw, modified)
            if limits is not None:
                return limits
    return None


def _from_event(raw: bytes, modified: float) -> Limits | None:
    try:
        event = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
        return None
    info: Any = event.get("rate_limit_info")
    if not isinstance(info, dict):
        return None
    unified: Any = info.get("unifiedWindows")
    if not isinstance(unified, dict):
        return None
    windows: list[LimitWindow] = []
    for key, window in unified.items():
        if not isinstance(window, dict):
            continue
        utilization = window.get("utilization")
        if not isinstance(utilization, int | float) or isinstance(utilization, bool):
            continue
        resets = window.get("resetsAt")
        windows.append(
            LimitWindow(
                name=_LOG_WINDOWS.get(str(key), str(key).replace("_", " ")),
                utilization=float(utilization) * 100,
                resets_at=float(resets) if isinstance(resets, int | float) else None,
                status=_reported(window.get("status")),
            )
        )
    if not windows:
        return None
    # The status line's order: the 5-hour window, then the week, then the rest.
    order = list(_LOG_WINDOWS.values())
    windows.sort(key=lambda w: order.index(w.name) if w.name in order else len(order))
    written = _written_at(event) or modified
    overage = None
    if (overage_status := _reported(info.get("overageStatus"))) is not None:
        reason = info.get("overageDisabledReason")
        overage = Overage(
            overage_status,
            reason if isinstance(reason, str) else None,
            info.get("isUsingOverage") is True,
            written,
        )
    return Limits(tuple(windows), overage, written, "log")


def _written_at(event: dict[str, Any]) -> float | None:
    stamp = event.get("written_at")
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def status_line(limits: Limits, now: float, zone: tzinfo | None = None) -> str:
    """The line `dstack status` opens with, times in `zone` (local time when None):

    `Claude limits: 5h 33% (resets 03:20) · week 14% (resets Dec 21) · week Fable 17%`

    A reset within a day shows its time, a later one its date; a reset the window
    before already named is left out. Data from a log says when it is from.
    """
    if not limits.windows:
        return "Claude limits unknown"
    parts: list[str] = []
    shown: str | None = None
    for window in limits.windows:
        part = f"{window.name} {round(window.utilization)}%"
        if window.resets_at is not None:
            reset = datetime.fromtimestamp(window.resets_at, zone)
            when = f"{reset:%H:%M}" if window.resets_at - now < 86400 else f"{reset:%b} {reset.day}"
            if when != shown:
                part += f" (resets {when})"
            shown = when
        parts.append(part)
    line = "Claude limits: " + " · ".join(parts)
    if limits.source == "log" and limits.read_at is not None:
        line += f" (data from {datetime.fromtimestamp(limits.read_at, zone):%H:%M})"
    return line
