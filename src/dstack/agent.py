"""Start a headless Claude session on a given model and capture its log.

Sessions have no time limit: only `stop_all` (the watcher's Ctrl-C) ends one early.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass
class AgentRun:
    ok: bool
    output: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    interrupted: bool = False
    # Set when the subscription usage limit stopped the session: when the window
    # resets, in seconds since the epoch.
    usage_limit_resets_at: float | None = None


# Set on every session. `claude -p` kills background subagents 10 minutes after the last turn
# by default; a spec session ends its turns while its ticket subagents still work, so it must
# wait for them however long they take. `stop_all` still ends a session when the watcher stops.
_SESSION_ENV = {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"}

# How long to wait when a usage-limit result names no reset time.
UNREPORTED_RESET_SECONDS = 60 * 60
_LIMIT_TEXT = re.compile(r"usage limit reached(?:\|(\d+))?|hit your limit", re.IGNORECASE)
# "You've hit your limit · resets 3pm (Europe/Berlin)": a time of day, the zone optional.
_RESETS_AT = re.compile(
    r"resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([^)]+)\))?", re.IGNORECASE
)


class Agent:
    def __init__(self, command: Sequence[str] = ("claude",)) -> None:
        self._command = list(command)
        self._running: set[subprocess.Popen[bytes]] = set()
        self._lock = threading.Lock()
        self._stopping = False

    def run(
        self,
        prompt: str,
        cwd: Path,
        schema: dict[str, Any],
        model: str,
        log_path: Path,
        agents: dict[str, dict[str, str]] | None = None,
        system_prompt: str = "",
    ) -> AgentRun:
        """Run one session on `model` in `cwd` and return its structured result.

        `agents` defines the subagent types the session may start, each on its own
        model; `system_prompt` is appended to Claude Code's system prompt. The
        session's whole output stream is appended to `log_path`.
        """
        argv = [
            *self._command, "-p", prompt,
            "--model", model,
            "--permission-mode", "auto",
            "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(schema),
        ]  # fmt: skip
        if agents:
            argv += ["--agents", json.dumps(agents)]
        if system_prompt:
            argv += ["--append-system-prompt", system_prompt]
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as log:
            start = log.tell()
            try:
                with self._lock:
                    if self._stopping:
                        return AgentRun(ok=False, error="the watcher is stopping", interrupted=True)
                    process = subprocess.Popen(
                        argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log,
                        stderr=subprocess.STDOUT, start_new_session=True,
                        env={**os.environ, **_SESSION_ENV},
                    )  # fmt: skip
                    self._running.add(process)
            except OSError as error:
                return AgentRun(ok=False, error=f"could not start {self._command[0]}: {error}")
            try:
                process.wait()
            finally:
                with self._lock:
                    self._running.discard(process)

        if self._stopping:
            return AgentRun(ok=False, error="the watcher was interrupted", interrupted=True)
        return _read_result(log_path, start, process.returncode)

    def stop_all(self) -> None:
        """End every running session and refuse new ones; for watcher shutdown."""
        with self._lock:
            self._stopping = True
            running = list(self._running)
        for process in running:
            _kill(process)


def _kill(process: subprocess.Popen[bytes]) -> None:
    """Stop the session and anything it started (it leads its own process group)."""
    for sig, grace in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue


def _read_result(log_path: Path, start: int, returncode: int | None) -> AgentRun:
    """The session's result: the last structured output it gave.

    A session with background subagents ends a turn, and writes a result, each time
    one of them finishes; only some of those results carry structured output, and
    the last one that does is the session's answer. An error in the very last result
    still fails the session.
    """
    result: dict[str, Any] | None = None
    structured: dict[str, Any] | None = None
    rejected_until: float | None = None
    with log_path.open("rb") as log:
        log.seek(start)
        for raw in log:
            line = raw.strip()
            if not line.startswith(b"{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "result":
                result = event
                if isinstance(event.get("structured_output"), dict):
                    structured = event["structured_output"]
            elif event.get("type") == "rate_limit_event":
                info = event.get("rate_limit_info")
                if isinstance(info, dict) and info.get("status") == "rejected":
                    resets = info.get("resetsAt")
                    if isinstance(resets, int | float):
                        rejected_until = float(resets)

    if result is None:
        return AgentRun(ok=False, error=f"the session ended without a result (exit code {returncode})")
    limited = _usage_limit(result, rejected_until)
    if limited is not None:
        return AgentRun(
            ok=False, error="the subscription usage limit was hit", usage_limit_resets_at=limited
        )
    if result.get("is_error") or result.get("subtype") != "success":
        detail = result.get("result") or result.get("subtype") or "unknown error"
        return AgentRun(ok=False, error=f"the session reported an error: {detail}")
    if structured is None:
        return AgentRun(ok=False, error="the session returned no structured result")
    return AgentRun(ok=True, output=structured)


def _usage_limit(result: dict[str, Any], rejected_until: float | None) -> float | None:
    """When the usage window resets, if the session was stopped by the usage limit."""
    if not result.get("is_error"):
        return None
    match = _LIMIT_TEXT.search(str(result.get("result") or ""))
    if result.get("api_error") != "usage_limit_reached" and match is None:
        return None
    if match is not None and match.group(1):
        return float(match.group(1))
    if rejected_until is not None:
        return rejected_until
    named = _named_reset(str(result.get("result") or ""), time.time())
    if named is not None:
        return named
    return time.time() + UNREPORTED_RESET_SECONDS


def _named_reset(text: str, now: float) -> float | None:
    """The first time after `now` at the time of day the limit message names ("resets
    3pm (Europe/Berlin)"), in that zone or, when it names none, in local time."""
    found = _RESETS_AT.search(text)
    if found is None:
        return None
    hour, minute = int(found[1]), int(found[2] or 0)
    meridiem = (found[3] or "").lower()
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridiem == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    zone: tzinfo | None = None
    if found[4]:
        try:
            zone = ZoneInfo(found[4].strip())
        except (ZoneInfoNotFoundError, ValueError):
            zone = None
    # Naive when no zone is named: naive datetimes are local time, DST included.
    reset = datetime.fromtimestamp(now, zone).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if reset.timestamp() <= now:
        reset += timedelta(days=1)
    return reset.timestamp()
