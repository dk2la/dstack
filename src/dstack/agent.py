"""Start a headless Claude session, enforce its timeout and capture its log."""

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
from pathlib import Path
from typing import Any


@dataclass
class AgentRun:
    ok: bool
    output: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    timed_out: bool = False
    interrupted: bool = False
    # Set when the subscription usage limit stopped the session: when the window
    # resets, in seconds since the epoch.
    usage_limit_resets_at: float | None = None


# How long to wait when a usage-limit result names no reset time.
UNREPORTED_RESET_SECONDS = 60 * 60
_LIMIT_TEXT = re.compile(r"usage limit reached(?:\|(\d+))?|hit your limit", re.IGNORECASE)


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
        timeout_seconds: float,
        log_path: Path,
    ) -> AgentRun:
        """Run one session in `cwd` and return its structured result.

        The session's whole output stream is appended to `log_path`.
        """
        if timeout_seconds <= 0:
            return AgentRun(ok=False, error="no time left for this session", timed_out=True)
        argv = [
            *self._command, "-p", prompt,
            "--permission-mode", "auto",
            "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(schema),
        ]  # fmt: skip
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
                    )  # fmt: skip
                    self._running.add(process)
            except OSError as error:
                return AgentRun(ok=False, error=f"could not start {self._command[0]}: {error}")
            timed_out = False
            try:
                process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill(process)
            finally:
                with self._lock:
                    self._running.discard(process)

        if timed_out:
            return AgentRun(ok=False, error="the session exceeded its time limit", timed_out=True)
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
    result: dict[str, Any] | None = None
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
    output = result.get("structured_output")
    if not isinstance(output, dict):
        return AgentRun(ok=False, error="the session returned no structured result")
    return AgentRun(ok=True, output=output)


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
    return time.time() + UNREPORTED_RESET_SECONDS
