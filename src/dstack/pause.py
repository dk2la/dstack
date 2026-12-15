"""The watcher's pause after a session hits the subscription usage limit.

The pause is kept in a file under dstack's state directory, so that `dstack status`
can show it and a restarted watcher keeps waiting.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path


def format_reset(when: float) -> str:
    """A reset time as the user reads it: local date, time and zone."""
    return datetime.fromtimestamp(when).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def read_pause(path: Path) -> float | None:
    """When the recorded pause ends, or None if there is none (or it is unreadable)."""
    try:
        return float(path.read_text().strip())
    except (OSError, ValueError):
        return None


def write_pause(path: Path, until: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{until}\n")


def clear_pause(path: Path) -> None:
    path.unlink(missing_ok=True)
