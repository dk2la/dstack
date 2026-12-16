import json
import os
import stat
import sys
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from dstack.usage import UNKNOWN, Limits, LimitWindow, Overage, UsageReader, parse_usage, run_usage, status_line

PARIS = ZoneInfo("Europe/Paris")
# 23:50 on Dec 15 2026 in Paris: the session window resets three and a half hours later.
NOW = datetime(2026, 12, 15, 23, 50, tzinfo=PARIS).timestamp()
LOGS = Path(__file__).parent / "fixtures" / "logs"

# What `claude -p /usage` answered, trimmed: the per-model window is the last one.
USAGE_TEXT = """You are currently using your subscription to power your Claude Code usage

Current session: 33% used · 3h 29m of 5h · resets Dec 16 at 3:20am (Europe/Paris)
Current week (all models): 14% used · day 3 of 7 · resets Dec 21 at 1am (Europe/Paris)
Current week (Fable): 17% used · resets Dec 21 at 1am (Europe/Paris)

What's contributing to your usage?
Approximate · sessions on this machine only · shares overlap

Last 24h · 1277 requests · 21 sessions
  31%  Review the "mattpocock-skills" plugin
  Top skills: /mattpocock-skills:implement 8%
"""


def fake_claude(tmp_path: Path, body: str) -> partial[str]:
    """`run_usage` on a stand-in for the `claude` executable, built from a Python body."""
    script = tmp_path / "fake-claude"
    script.write_text(f"#!{sys.executable}\nimport json, sys\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return partial(run_usage, [str(script)])


def answering(tmp_path: Path, text: str) -> partial[str]:
    """A fake `claude` whose `/usage` answer is `text`."""
    answer = {"type": "result", "subtype": "success", "is_error": False, "result": text}
    return fake_claude(tmp_path, f"assert sys.argv[1:3] == ['-p', '/usage']\nprint(json.dumps({answer!r}))")


def failing(tmp_path: Path) -> partial[str]:
    return fake_claude(tmp_path, "print('not signed in', file=sys.stderr)\nsys.exit(1)")


def reader(runs: Path | None, usage) -> UsageReader:
    return UsageReader(runs, usage=usage, clock=lambda: NOW)


def write_log(runs: Path, name: str, *events: dict, modified: float = NOW) -> Path:
    path = runs / "dk2la--demo" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(event) + "\n" for event in events) + "not json\n")
    os.utime(path, (modified, modified))
    return path


def rate_limit_event(five_hour: float, written_at: str | None = None, **info: object) -> dict:
    event: dict = {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": "allowed",
            "overageStatus": "rejected",
            "overageDisabledReason": "out_of_credits",
            "isUsingOverage": False,
            "unifiedWindows": {
                "seven_day": {"utilization": 0.12, "resetsAt": 1797811200, "status": "allowed"},
                "five_hour": {"utilization": five_hour, "resetsAt": 1797387600, "status": "allowed_warning"},
            },
            **info,
        },
    }
    if written_at:
        event["written_at"] = written_at
    return event


def test_reads_every_window_of_the_usage_answer_including_the_per_model_one(tmp_path: Path):
    limits = reader(tmp_path / "runs", answering(tmp_path, USAGE_TEXT)).read()

    assert limits.source == "/usage"
    assert limits.read_at == NOW
    # `/usage` reports no status: none is made up from the percentage.
    assert [(w.name, w.utilization, w.status) for w in limits.windows] == [
        ("5h", 33, None),
        ("week", 14, None),
        ("week Fable", 17, None),
    ]
    assert limits.windows[0].resets_at == datetime(2026, 12, 16, 3, 20, tzinfo=PARIS).timestamp()
    assert limits.windows[2].resets_at == datetime(2026, 12, 21, 1, 0, tzinfo=PARIS).timestamp()


def test_the_status_line_reads_like_the_usage_answer(tmp_path: Path):
    limits = reader(None, answering(tmp_path, USAGE_TEXT)).read()

    assert status_line(limits, NOW, PARIS) == (
        "Claude limits: 5h 33% (resets 03:20) · week 14% (resets Dec 21) · week Fable 17%"
    )


def next_local(hour: int, month: int | None = None, day: int | None = None) -> float:
    """The next local time after NOW at `hour`, on `month`/`day` when given."""
    today = datetime.fromtimestamp(NOW)
    if month is None:
        reset = today.replace(hour=hour, minute=0, second=0, microsecond=0)
        return (reset if reset.timestamp() > NOW else reset + timedelta(days=1)).timestamp()
    reset = today.replace(month=month, day=day or 1, hour=hour, minute=0, second=0, microsecond=0)
    return (reset if reset.timestamp() > NOW - 86400 else reset.replace(year=today.year + 1)).timestamp()


@pytest.mark.parametrize(
    ("line", "window"),
    [
        ("Current session: 100% used · resets 3pm", LimitWindow("5h", 100, next_local(15), None)),
        ("  Current week (Opus):  92.5% used", LimitWindow("week Opus", 92.5, None, None)),
        ("Current week: 5% used · resets Jan 2 (Nowhere/Land)", LimitWindow("week", 5, next_local(0, 1, 2), None)),
        ("Current week: 5% used · resets Feb 30 at 1am (Europe/Paris)", LimitWindow("week", 5, None, None)),
        ("Current week: 5% used · resets soon", LimitWindow("week", 5, None, None)),
        ("Current week: 5% used · resets 25:00", LimitWindow("week", 5, None, None)),
        ("Current week: 5% used · resets 13pm", LimitWindow("week", 5, None, None)),
    ],
)
def test_odd_window_lines_are_read_as_far_as_they_go(line: str, window: LimitWindow):
    """No zone, or one that is not known, is local time; a date long past is next year's."""
    assert parse_usage(line, NOW) == (window,)


@pytest.mark.parametrize(
    "text",
    ["", "Usage is unavailable right now", "Current week: lots used", "Current: % used", "\x00�" * 10],
)
def test_text_that_cannot_be_read_gives_no_windows(text: str):
    assert parse_usage(text, NOW) == ()


@pytest.mark.parametrize(
    "body",
    [
        "print('this is not json')",
        "print(json.dumps(['a', 'list']))",
        "print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Current week: 5% used'}))",
        "print(json.dumps({'type': 'result', 'result': 'Nothing to see here'}))",
        "sys.exit(1)",
    ],
)
def test_a_usage_answer_that_cannot_be_read_never_raises_and_falls_back(tmp_path: Path, body: str):
    runs = tmp_path / "runs"
    write_log(runs, "issue-7-20261215-224800.log", rate_limit_event(0.16, "2026-12-15T22:48:33Z"))

    limits = reader(runs, fake_claude(tmp_path, body)).read()

    assert limits.source == "log"
    assert [w.name for w in limits.windows] == ["5h", "week"]


def test_the_fallback_is_the_latest_rate_limit_event_across_the_run_logs(tmp_path: Path):
    runs = tmp_path / "runs"
    write_log(runs, "issue-7-20261215-224800.log",
              rate_limit_event(0.15, "2026-12-15T22:40:00Z"),
              rate_limit_event(0.16, "2026-12-15T22:48:33Z"),
              {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
              modified=NOW - 60)  # fmt: skip
    write_log(runs, "issue-6-20261214-100000.log", rate_limit_event(0.9), modified=NOW - 86400)

    limits = reader(runs, failing(tmp_path)).read()

    assert limits == Limits(
        windows=(
            LimitWindow("5h", 16, 1797387600, "allowed_warning"),
            LimitWindow("week", 12, 1797811200, "allowed"),
        ),
        overage=Overage(
            "rejected", "out_of_credits", in_use=False,
            read_at=datetime(2026, 12, 15, 22, 48, 33, tzinfo=ZoneInfo("UTC")).timestamp(),
        ),
        read_at=datetime(2026, 12, 15, 22, 48, 33, tzinfo=ZoneInfo("UTC")).timestamp(),
        source="log",
    )
    assert status_line(limits, NOW, PARIS).endswith("(data from 23:48)")


def test_a_rate_limit_event_without_a_time_is_from_when_its_log_was_written(tmp_path: Path):
    runs = tmp_path / "runs"
    write_log(runs, "issue-7-20261215-224800.log", rate_limit_event(0.16), modified=NOW - 600)

    limits = reader(runs, failing(tmp_path)).read()

    assert limits.read_at == NOW - 600


def test_the_fallback_reads_a_recorded_run_log(tmp_path: Path):
    runs = tmp_path / "runs" / "dk2la--demo"
    runs.mkdir(parents=True)
    (runs / "issue-38-20261215-224800.log").write_bytes((LOGS / "parallel-foreground.log").read_bytes())

    limits = reader(tmp_path / "runs", failing(tmp_path)).read()

    assert limits.source == "log"
    assert [w.name for w in limits.windows] == ["5h", "week"]
    assert limits.overage is not None and limits.overage.disabled_reason == "org_level_disabled"


def test_usage_text_without_window_lines_falls_back_to_the_logs(tmp_path: Path):
    runs = tmp_path / "runs"
    write_log(runs, "issue-7-20261215-224800.log", rate_limit_event(0.16))

    limits = reader(runs, answering(tmp_path, "What's contributing to your usage?")).read()

    assert limits.source == "log"


def test_a_usage_reading_takes_the_overage_from_the_logs_with_the_time_it_was_logged(tmp_path: Path):
    """`/usage` says nothing of overage: the latest log's is shown, as of when it was logged."""
    runs = tmp_path / "runs"
    days_ago = NOW - 3 * 86400
    write_log(runs, "issue-7-20261215-224800.log", rate_limit_event(0.16), modified=days_ago)

    limits = reader(runs, answering(tmp_path, USAGE_TEXT)).read()

    assert (limits.source, limits.read_at) == ("/usage", NOW)
    assert limits.overage == Overage("rejected", "out_of_credits", read_at=days_ago)


def test_a_logged_window_without_a_status_has_none_made_up(tmp_path: Path):
    runs = tmp_path / "runs"
    event = rate_limit_event(0.95)
    del event["rate_limit_info"]["unifiedWindows"]["five_hour"]["status"]
    write_log(runs, "issue-7-20261215-224800.log", event)

    window = reader(runs, failing(tmp_path)).read().windows[0]

    assert (window.status, window.level) == (None, "warning")


@pytest.mark.parametrize(
    ("utilization", "status", "level"),
    [
        (33, None, "normal"),
        (90, None, "warning"),
        (100, None, "exhausted"),
        (10, "allowed_warning", "warning"),
        (10, "rejected", "exhausted"),
        (95, "allowed", "warning"),
    ],
)
def test_a_windows_level_comes_from_its_reported_status_or_its_percentage(utilization, status, level):
    assert LimitWindow("5h", utilization, None, status).level == level


def test_with_neither_source_the_limits_are_unknown(tmp_path: Path):
    runs = tmp_path / "runs"
    write_log(runs, "issue-7-20261215-224800.log", {"type": "rate_limit_event", "rate_limit_info": {}})

    for runs_dir in (runs, tmp_path / "no-runs", None):
        limits = reader(runs_dir, failing(tmp_path)).read()
        assert limits == UNKNOWN and not limits.known
        assert status_line(limits, NOW) == "Claude limits unknown"


def test_a_missing_claude_executable_is_unknown_not_an_error(tmp_path: Path):
    limits = reader(None, partial(run_usage, [str(tmp_path / "no-such-claude")])).read()

    assert limits == UNKNOWN
