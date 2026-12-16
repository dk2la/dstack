"""The Claude account's Limit windows, read the way dstack shows them: in the board's
snapshot and in the first line of `dstack status`, with a fake `claude` command."""

import json
import os
import stat
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from dstack.board import Board
from dstack.cli import status_report
from dstack.config import Config
from dstack.usage import ask_claude, read_limits

from .fakes import FakeGitHub

DEMO = "dk2la/demo"
NOW = datetime(2026, 12, 16, 0, 12, tzinfo=UTC).timestamp()

USAGE = """You are currently using your subscription to power your Claude Code usage

Current session: 35% used · 3h 8m of 5h · resets Dec 16 at 3:20am (Europe/Paris)
Current week (all models): 14% used · day 3 of 7 · resets Dec 21 at 1am (Europe/Paris)
Current week (Fable): 17% used · resets Dec 21 at 1am (Europe/Paris)

What's contributing to your usage?
Approximate · sessions on this machine only · shares overlap

Last 24h · 1226 requests · 20 sessions
  29%  Start fresh when you switch tasks · run /clear
  Current favourite: 99% used of nothing that is a window
"""


@pytest.fixture(autouse=True)
def utc() -> Iterator[None]:
    """Times are shown in local time: make that UTC for the test."""
    before = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    yield
    if before is None:
        del os.environ["TZ"]
    else:
        os.environ["TZ"] = before
    time.tzset()


def fake_claude(folder: Path, answer: dict[str, Any] | str | None, code: int = 0) -> list[str]:
    """A `claude` command that answers `-p /usage` with `answer`, as JSON when it is a dict."""
    script = folder / "claude"
    printed = json.dumps(answer) if isinstance(answer, dict) else (answer or "")
    (folder / "answer").write_text(printed)
    script.write_text(f"#!/bin/sh\ncat '{folder / 'answer'}'\nexit {code}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return [str(script)]


def usage_answer(text: str) -> dict[str, Any]:
    return {"type": "result", "subtype": "success", "is_error": False, "result": text}


def rate_limit_event(five_hour: float, seven_day: float, written_at: str, **info: Any) -> str:
    return json.dumps(
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "status": "allowed",
                "overageStatus": "rejected",
                "overageDisabledReason": "out_of_credits",
                "isUsingOverage": False,
                "unifiedWindows": {
                    "five_hour": {"utilization": five_hour, "resetsAt": 1797387600, "status": "allowed"},
                    "seven_day": {"utilization": seven_day, "resetsAt": 1797811200, "status": "allowed_warning"},
                },
                **info,
            },
            "written_at": written_at,
        }
    )


def runs_with(folder: Path, *lines: str, name: str = "issue-7-20261215-100000.log") -> Path:
    runs = folder / "runs"
    (runs / "dk2la--demo").mkdir(parents=True, exist_ok=True)
    (runs / "dk2la--demo" / name).write_text("\n".join(lines) + "\n")
    return runs


def board_limits(folder: Path, command: list[str], runs: Path | None = None) -> dict[str, Any]:
    board = Board(
        Config(repos=[DEMO]), FakeGitHub(), runs,
        limits=lambda: read_limits(lambda: ask_claude(command), runs, clock=lambda: NOW),
    )  # fmt: skip
    assert board.snapshot()["limits"] is None  # nothing read before the first pass
    board.refresh()
    return board.snapshot()["limits"]


def status_line(command: list[str], runs: Path | None = None) -> str:
    limits = read_limits(lambda: ask_claude(command), runs, clock=lambda: NOW)
    return status_report(Config(repos=[DEMO]), FakeGitHub(), limits=limits).splitlines()[0]


def test_every_current_line_of_usage_is_a_limit_window(tmp_path: Path):
    limits = board_limits(tmp_path, fake_claude(tmp_path, usage_answer(USAGE)))

    assert limits["source"] == "usage"
    assert limits["read_at"] == "2026-12-16T00:12:00Z"
    assert [(w["name"], w["short"], w["percent"], w["resets_at"]) for w in limits["windows"]] == [
        ("session", "5h", 35.0, "2026-12-16T02:20:00Z"),
        ("week (all models)", "week", 14.0, "2026-12-21T00:00:00Z"),
        ("week (Fable)", "week Fable", 17.0, "2026-12-21T00:00:00Z"),
    ]
    assert {w["level"] for w in limits["windows"]} == {"normal"}


def test_dstack_status_starts_with_the_limits(tmp_path: Path):
    assert status_line(fake_claude(tmp_path, usage_answer(USAGE))) == (
        "Claude limits: 5h 35% (resets 02:20) · week 14% (resets Dec 21) · week Fable 17%"
    )


def test_a_window_nearly_full_or_full_is_a_warning_or_exhausted(tmp_path: Path):
    text = "Current session: 92% used · resets 3am (UTC)\nCurrent week (all models): 100% used · resets Dec 21\n"

    limits = board_limits(tmp_path, fake_claude(tmp_path, usage_answer(text)))

    assert [w["level"] for w in limits["windows"]] == ["warning", "exhausted"]
    assert limits["level"] == "exhausted"
    assert limits["windows"][0]["resets_at"] == "2026-12-16T03:00:00Z"
    assert limits["windows"][1]["resets_at"] == "2026-12-21T00:00:00Z"


@pytest.mark.parametrize(
    "answer, code",
    [
        (None, 1),  # the call fails
        ({"type": "result", "is_error": True, "result": "Not logged in"}, 0),
        (usage_answer("What's contributing to your usage?\nNothing to see"), 0),  # no line read
        ("not json and no window either", 0),
    ],
)
def test_without_usage_the_latest_rate_limit_event_in_the_logs_stands_in(
    tmp_path: Path, answer: Any, code: int
):
    runs = runs_with(tmp_path, rate_limit_event(0.18, 0.95, "2026-12-15T22:51:29.774Z"))
    runs_with(tmp_path, rate_limit_event(0.5, 0.5, "2026-12-14T08:00:00Z"), name="issue-6-20261214-080000.log")
    os.utime(runs / "dk2la--demo" / "issue-6-20261214-080000.log", (NOW - 86_400, NOW - 86_400))

    limits = board_limits(tmp_path, fake_claude(tmp_path, answer, code), runs)

    assert limits["source"] == "log"
    assert limits["read_at"] == "2026-12-15T22:51:29Z"
    assert [(w["short"], w["percent"], w["status"], w["level"]) for w in limits["windows"]] == [
        ("5h", 18.0, "allowed", "normal"),
        ("week", 95.0, "allowed_warning", "warning"),
    ]
    assert limits["overage"] == {"status": "rejected", "reason": "out_of_credits", "using": False}
    assert status_line(fake_claude(tmp_path, answer, code), runs).endswith(" · data from 22:51")


def test_with_usage_the_overage_still_comes_from_the_logs(tmp_path: Path):
    runs = runs_with(tmp_path, rate_limit_event(0.18, 0.12, "2026-12-15T22:51:29Z"))

    limits = board_limits(tmp_path, fake_claude(tmp_path, usage_answer(USAGE)), runs)

    assert limits["source"] == "usage"
    assert limits["overage"]["reason"] == "out_of_credits"


def test_a_rate_limit_event_that_names_no_window_is_not_a_reading(tmp_path: Path):
    runs = runs_with(tmp_path, json.dumps({"type": "rate_limit_event", "session_id": "s"}), "{not json")

    limits = board_limits(tmp_path, fake_claude(tmp_path, None, 1), runs)

    assert (limits["source"], limits["windows"], limits["level"]) == ("unknown", [], None)


def test_with_nothing_to_read_the_limits_are_unknown_never_zero(tmp_path: Path):
    command = fake_claude(tmp_path, None, 1)

    assert board_limits(tmp_path, command)["source"] == "unknown"
    assert status_line(command) == "Claude limits: unknown"
    assert status_line([str(tmp_path / "no-such-claude")]) == "Claude limits: unknown"


def test_a_board_that_reads_no_limits_says_none():
    assert Board(Config(repos=[DEMO]), FakeGitHub()).snapshot()["limits"] is None
