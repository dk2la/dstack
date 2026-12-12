"""Runs: the log files the pipeline has written, found and read without changing them."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any

from dstack.runlog import parse_log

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


def read_run(runs_dir: Path, run_id: str, *, live: bool = False) -> dict[str, Any] | None:
    """The run with this id and its diagram, or None when the id names no run.

    Only a log file directly inside a repo folder of the runs folder is a run: an id
    cannot reach any other file, inside the runs folder or outside it.
    """
    folder, _, name = run_id.partition("/")
    parsed = _parse_name(name)
    if parsed is None or not _FOLDER.fullmatch(folder) or folder in (".", ".."):
        return None
    path = runs_dir / folder / name
    try:
        if not path.is_file() or path.resolve().parent.parent != runs_dir.resolve():
            return None
        data, ended = path.read_bytes(), path.stat().st_mtime
    except OSError:
        return None
    issue, started = parsed
    # The pipeline names the file in this machine's local time.
    start = started.astimezone()
    return {
        "id": run_id,
        "repo": folder.replace("--", "/", 1),
        "issue": issue,
        "started_at": start.isoformat(),
        "live": live,
        # An ended run took until its log was last written to.
        "duration_seconds": None if live else max(0, round(ended - start.timestamp())),
        **parse_log(data, live=live),
    }
