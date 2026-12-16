"""Runs: the log files the pipeline has written, found and read without changing them."""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from dstack.runlog import STAGES, ContextFill, Diagram, LogReader

# A run is one log file, `<runs folder>/<repo folder>/issue-<number>-<start>.log`, and its
# id is the last two parts of that path. Each attempt at an issue writes a new file.
_FOLDER = re.compile(r"[A-Za-z0-9._-]+")
_LOG = re.compile(r"issue-(\d+)-(\d{8}-\d{6})\.log")


def _folder(repo: str) -> str:
    return repo.replace("/", "--")


def _parse_name(name: str) -> tuple[int, datetime] | None:
    """The issue number and start time in a log file's name, if it is one."""
    match = _LOG.fullmatch(name)
    if match is None:
        return None
    try:
        return int(match[1]), datetime.strptime(match[2], "%Y%m%d-%H%M%S")
    except ValueError:  # digits that are not a date
        return None


def _entries(folder: Path) -> list[Path]:
    """What a folder holds, or nothing when it cannot be listed."""
    try:
        return list(folder.iterdir())
    except OSError:
        return []


def latest_runs(runs_dir: Path, repo: str) -> dict[int, str]:
    """The id of the latest run of each issue of `repo` that has a log."""
    folder = _folder(repo)
    try:
        names = [path.name for path in (runs_dir / folder).iterdir() if path.is_file()]
    except OSError:  # no run of this repo yet
        return {}
    latest: dict[int, tuple[datetime, str]] = {}
    for name in names:
        if (parsed := _parse_name(name)) is not None:
            issue, started = parsed
            if issue not in latest or (started, name) > latest[issue]:
                latest[issue] = (started, name)
    return {issue: f"{folder}/{name}" for issue, (_, name) in latest.items()}


# What follows the agent's sessions, in the order the run reaches it, and what the page
# calls each part. The log holds none of it: it is what the watcher knows of the issue.
AFTER_AGENT = (("push", "push + PR"), ("ci", "CI"), ("merge", "merge"), ("release", "release PR"))


@dataclass(frozen=True)
class Known:
    """What the watcher knows of a run's issue beyond its log, from its last look at GitHub."""

    pr_url: str | None = None  # the pull request the run opened, while it is open
    merged: bool = False  # the issue is done: its pull request passed CI and was merged
    release_url: str | None = None  # the release pull request that lists the issue


def after_agent(diagram: Diagram, live: bool, known: Known | None) -> list[dict[str, Any]]:
    """The stages after the agent's sessions: push + PR, CI, merge and release PR.

    A stage the watcher knows nothing of is pending while the run is live and skipped
    once it has ended, so missing data never shows as a failure. While the run is live
    and its pull request is open with every session ended, CI is what it waits for.
    """
    known = known or Known()
    sessions = [stage["status"] for stage in diagram.get("stages", ()) if stage["name"] in STAGES]
    ended = "running" not in sessions and any(status == "done" for status in sessions)
    unknown = "pending" if live else "skipped"
    pushed = known.pr_url is not None or known.merged
    statuses = {
        "push": "done" if pushed else unknown,
        "ci": "done" if known.merged else "running" if live and pushed and ended else unknown,
        "merge": "done" if known.merged else unknown,
        "release": "done" if known.release_url else unknown,
    }
    urls = {"push": known.pr_url, "release": known.release_url}
    return [
        {
            "name": name,
            "title": title,
            "status": statuses[name],
            "root": None,
            "duration_ms": None,
            "url": urls.get(name),
        }
        for name, title in AFTER_AGENT
    ]


def main_context(diagram: Diagram) -> ContextFill | None:
    """The Context fill of the run's main session: the session of the latest stage that started."""
    stage = current_stage(diagram)
    roots = {s["name"]: s["root"] for s in diagram.get("stages", ())}
    for node in diagram.get("nodes", ()):
        if stage is not None and node["id"] == roots.get(stage):
            return node.get("context")
    return None


def current_stage(diagram: Diagram) -> str | None:
    """The stage a run has got to: the last one that started, if any did."""
    started = [
        stage["name"]
        for stage in diagram.get("stages", ())
        if stage["status"] not in ("pending", "skipped") and stage["name"] in STAGES
    ]
    return started[-1] if started else None


class Runs:
    """The runs in one runs folder, each log read only as far as it has grown.

    Per log it keeps how many bytes it has consumed and the reader holding the diagram so
    far, so following a live run costs what the run has written since the last look.
    Nothing is kept on disk. Safe to ask from several threads at once.
    """

    def __init__(self, runs_dir: Path) -> None:
        self._dir = runs_dir
        self._lock = threading.Lock()
        # Per log: its reader, the bytes consumed, and which file on disk that was.
        self._read: dict[Path, tuple[LogReader, int, int]] = {}

    def latest(self, repo: str) -> dict[int, str]:
        """The id of the latest run of each issue of `repo` that has a log."""
        return latest_runs(self._dir, repo)

    def read(
        self, run_id: str, *, live: bool = False, known: Known | None = None
    ) -> dict[str, Any] | None:
        """The whole run with this id, or None when the id names no run: its sessions'
        graph from the log, and the stages after them from what is `known` of its issue.

        Only a log file directly inside a repo folder of the runs folder is a run: an id
        cannot reach any other file, inside the runs folder or outside it.
        """
        folder, _, name = run_id.partition("/")
        parsed = _parse_name(name)
        if parsed is None or not _FOLDER.fullmatch(folder) or folder in (".", ".."):
            return None
        path = self._dir / folder / name
        try:
            if not path.is_file() or path.resolve().parent.parent != self._dir.resolve():
                return None
            diagram, ended = self._diagram(path, live), path.stat().st_mtime
        except OSError:
            return None
        issue, started = parsed
        try:
            # The pipeline names the file in this machine's local time.
            start = started.astimezone()
        except (ValueError, OverflowError):  # a date no clock can place, so not a run's
            return None
        return {
            "id": run_id,
            "repo": folder.replace("--", "/", 1),
            "issue": issue,
            "started_at": start.isoformat(),
            "live": live,
            # An ended run took until its log was last written to.
            "duration_seconds": None if live else max(0, round(ended - start.timestamp())),
            **diagram,
            "stages": [*diagram["stages"], *after_agent(diagram, live, known)],
        }

    def history(self, live: Collection[str] = ()) -> list[dict[str, Any]]:
        """Every run found in the runs folder, newest first, and how each ended.

        Each log is its own entry, so every attempt at an issue is listed. The runs
        whose ids are in `live` are still going. Nothing is asked of GitHub: a run is
        listed whether or not its issue is still open.
        """
        found: list[tuple[datetime, str]] = []
        for folder in _entries(self._dir):
            if not _FOLDER.fullmatch(folder.name):
                continue
            for path in _entries(folder):
                if (parsed := _parse_name(path.name)) is not None:
                    found.append((parsed[1], f"{folder.name}/{path.name}"))
        runs = (self.read(run_id, live=run_id in live) for _, run_id in sorted(found, reverse=True))
        return [
            {key: run[key] for key in ("id", "repo", "issue", "started_at", "outcome")}
            for run in runs
            if run is not None
        ]

    def _diagram(self, path: Path, live: bool) -> Diagram:
        with self._lock:
            reader, consumed, file = self._read.get(path, (LogReader(), 0, None))
            with path.open("rb") as log:
                opened = os.fstat(log.fileno()).st_ino
                if opened != file or log.seek(0, 2) < consumed:
                    reader, consumed = LogReader(), 0  # not the log that was read: start over
                log.seek(consumed)
                consumed += reader.feed(log.read())
            self._read[path] = reader, consumed, opened
            return reader.diagram(live=live)

