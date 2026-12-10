"""Tell the user what happened: a terminal line and a macOS notification."""

from __future__ import annotations

import subprocess
import sys
import threading
from datetime import datetime
from typing import TextIO

from dstack.pipeline import Outcome

_NOTIFY_SCRIPT = (
    "on run argv\n"
    "  display notification (item 2 of argv) with title (item 1 of argv)\n"
    "end run"
)
_MARKS = {"done": "✓", "needs-info": "?", "failed": "✗"}


def outcome_line(outcome: Outcome) -> str:
    line = (
        f"{_MARKS[outcome.status]} {outcome.repo}#{outcome.issue.number} "
        f"{outcome.issue.title}: {outcome.status}, {outcome.detail}"
    )
    if outcome.pr_url:
        line += f" ({outcome.pr_url})"
    if outcome.status == "failed":
        line += f" [log: {outcome.log_path}]"
    return line


class Notifier:
    def __init__(self, stream: TextIO | None = None, desktop: bool | None = None) -> None:
        self._stream = stream
        self._desktop = sys.platform == "darwin" if desktop is None else desktop
        self._lock = threading.Lock()

    def line(self, text: str) -> None:
        with self._lock:
            stream = self._stream or sys.stdout
            print(f"{datetime.now():%H:%M:%S} {text}", file=stream, flush=True)

    def outcome(self, outcome: Outcome) -> None:
        self.line(outcome_line(outcome))
        if self._desktop:
            self._desktop_notification(
                f"dstack: {outcome.repo}#{outcome.issue.number} {outcome.status}",
                f"{outcome.issue.title}: {outcome.detail}",
            )

    def _desktop_notification(self, title: str, message: str) -> None:
        # The texts travel as arguments, never as AppleScript source, so an
        # issue title cannot inject script.
        try:
            subprocess.run(
                ["osascript", "-e", _NOTIFY_SCRIPT, title, message],
                capture_output=True, timeout=10,
            )  # fmt: skip
        except (OSError, subprocess.TimeoutExpired):
            pass
