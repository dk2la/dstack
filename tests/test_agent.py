import json
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from dstack.agent import Agent

SCHEMA = {"type": "object", "properties": {"status": {"type": "string"}}}
MODEL = "claude-opus-5-5"


@pytest.fixture
def fake_claude(tmp_path: Path):
    """Builds a stand-in for the `claude` executable from a Python body."""

    def build(body: str) -> Agent:
        script = tmp_path / "fake-claude"
        script.write_text(f"#!{sys.executable}\nimport json, sys, time\n{body}\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        return Agent(command=[str(script)])

    return build


def result_line(**fields: object) -> str:
    line = {"type": "result", "subtype": "success", "is_error": False, **fields}
    return f"print(json.dumps({line!r}))"


def test_returns_the_structured_output_of_a_successful_session(fake_claude, tmp_path: Path):
    agent = fake_claude(
        "print(json.dumps({'type': 'assistant', 'message': 'working'}))\n"
        + result_line(structured_output={"status": "done"})
    )

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "run.log")

    assert run.ok
    assert run.output == {"status": "done"}


def test_passes_prompt_schema_model_and_auto_mode_and_runs_in_the_worktree(fake_claude, tmp_path: Path):
    agent = fake_claude(
        "import os\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,"
        " 'structured_output': {'argv': sys.argv[1:], 'cwd': os.getcwd()}}))"
    )
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    run = agent.run("the prompt", worktree, SCHEMA, model=MODEL, log_path=tmp_path / "l")

    argv = run.output["argv"]
    assert argv[argv.index("--model") + 1] == MODEL
    assert argv[argv.index("-p") + 1] == "the prompt"
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert json.loads(argv[argv.index("--json-schema") + 1]) == SCHEMA
    assert Path(run.output["cwd"]).resolve() == worktree.resolve()


def test_the_session_waits_for_its_background_subagents_without_a_ceiling(
    fake_claude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # `claude -p` kills background subagents 10 minutes after the last turn unless this is 0,
    # and a spec session ends its turns while its ticket subagents still work.
    monkeypatch.setenv("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "600000")
    monkeypatch.setenv("DSTACK_TEST_INHERITED", "kept")
    agent = fake_claude(
        "import os\n"
        + "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,"
        " 'structured_output': {'ceiling': os.environ.get('CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS'),"
        " 'inherited': os.environ.get('DSTACK_TEST_INHERITED')}}))"
    )

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "run.log")

    assert run.output == {"ceiling": "0", "inherited": "kept"}


def test_the_log_keeps_everything_the_session_printed(fake_claude, tmp_path: Path):
    agent = fake_claude(
        "print('{\"type\": \"assistant\"}')\n"
        "print('a warning', file=sys.stderr)\n" + result_line(structured_output={})
    )
    log = tmp_path / "runs" / "deep" / "run.log"

    agent.run("first", tmp_path, SCHEMA, model=MODEL, log_path=log)
    agent.run("second", tmp_path, SCHEMA, model=MODEL, log_path=log)

    text = log.read_text()
    assert text.count('"type": "assistant"') == 2
    assert "a warning" in text


def test_a_session_that_reports_an_error_is_not_ok(fake_claude, tmp_path: Path):
    agent = fake_claude(result_line(is_error=True, result="Credit balance is too low"))

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "l")

    assert not run.ok
    assert "Credit balance is too low" in run.error


def test_a_session_that_dies_without_a_result_is_not_ok(fake_claude, tmp_path: Path):
    agent = fake_claude("print('boom', file=sys.stderr)\nsys.exit(3)")

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "l")

    assert not run.ok
    assert "3" in run.error


def test_a_result_without_structured_output_is_not_ok(fake_claude, tmp_path: Path):
    agent = fake_claude(result_line(result="I did things"))

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "l")

    assert not run.ok


def test_stop_all_ends_running_sessions(fake_claude, tmp_path: Path):
    agent = fake_claude("time.sleep(60)")
    runs = []
    thread = threading.Thread(
        target=lambda: runs.append(
            agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "l")
        )
    )
    thread.start()
    time.sleep(0.5)

    agent.stop_all()
    thread.join(timeout=20)

    assert not thread.is_alive()
    assert not runs[0].ok
    assert runs[0].interrupted


def test_a_missing_claude_executable_is_reported(tmp_path: Path):
    agent = Agent(command=[str(tmp_path / "no-such-claude")])

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "l")

    assert not run.ok
    assert "no-such-claude" in run.error


USAGE_LIMIT_LOG = Path(__file__).parent / "fixtures" / "logs" / "real-usage-limit.log"


def test_recognises_the_recorded_usage_limit_result(fake_claude, tmp_path: Path):
    agent = fake_claude(f"sys.stdout.write(open({str(USAGE_LIMIT_LOG)!r}).read())")
    before = time.time()

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "run.log")

    assert not run.ok
    assert run.usage_limit_resets_at is not None
    # The recorded log names no reset time: dstack waits an hour, then tries again.
    assert before + 3600 <= run.usage_limit_resets_at <= time.time() + 3600
    assert "usage limit" in run.error


def test_takes_the_reset_time_from_the_rate_limit_event(fake_claude, tmp_path: Path):
    agent = fake_claude(
        "print(json.dumps({'type': 'rate_limit_event', 'rate_limit_info':"
        " {'status': 'rejected', 'resetsAt': 1800000000}}))\n"
        + result_line(is_error=True, api_error="usage_limit_reached")
    )

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "run.log")

    assert run.usage_limit_resets_at == 1800000000


def test_takes_the_reset_time_from_the_result_text(fake_claude, tmp_path: Path):
    agent = fake_claude(result_line(is_error=True, result="Claude AI usage limit reached|1800000000"))

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "run.log")

    assert run.usage_limit_resets_at == 1800000000


@pytest.mark.parametrize(
    ("text", "utc_time_of_day"),
    [
        ("You've hit your limit · resets 3pm (Asia/Tokyo)", 6 * 3600),
        ("You've hit your limit · resets 3:30pm (UTC)", 15 * 3600 + 30 * 60),
        ("You've hit your limit · resets 9am", 9 * 3600),  # local time, here UTC
    ],
)
def test_takes_the_reset_time_from_the_hit_your_limit_wording(
    fake_claude, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, utc_time_of_day: int
):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    agent = fake_claude(result_line(is_error=True, result=text))
    before = time.time()

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "run.log")

    resets = run.usage_limit_resets_at
    assert resets is not None
    assert before < resets <= before + 24 * 3600  # the next such time, not a past one
    assert resets % (24 * 3600) == utc_time_of_day


def test_an_allowed_rate_limit_event_is_not_a_usage_limit(fake_claude, tmp_path: Path):
    agent = fake_claude(
        "print(json.dumps({'type': 'rate_limit_event', 'rate_limit_info':"
        " {'status': 'allowed', 'resetsAt': 1800000000}}))\n"
        + result_line(structured_output={"status": "done"})
    )

    run = agent.run("do it", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "run.log")

    assert run.ok
    assert run.usage_limit_resets_at is None


LOGS = Path(__file__).parent / "fixtures" / "logs"


def replay(fake_claude, log: Path):
    return fake_claude(f"sys.stdout.write(open({str(log)!r}).read())")


def test_a_spec_session_is_read_from_its_last_structured_result(fake_claude, tmp_path: Path):
    agent = replay(fake_claude, LOGS / "spec-run.log")

    run = agent.run("spec", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "run.log")

    assert run.ok
    assert run.output["status"] == "done"
    assert [t["merged"] for t in run.output["tickets"]] == [True, True, True, True]


def test_results_without_structured_output_after_the_last_one_are_ignored(
    fake_claude, tmp_path: Path
):
    agent = replay(fake_claude, LOGS / "parallel-background.log")

    run = agent.run("spec", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "run.log")

    assert run.ok
    assert run.output == {"phase": "final", "completed": 4}


def test_an_error_after_the_last_structured_result_is_still_an_error(fake_claude, tmp_path: Path):
    agent = fake_claude(
        result_line(structured_output={"status": "in_progress"})
        + "\n"
        + "print(json.dumps({'type': 'result', 'subtype': 'error_during_execution', 'is_error': True, 'result': 'overloaded'}))"
    )

    run = agent.run("spec", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "run.log")

    assert not run.ok
    assert "overloaded" in run.error


def test_passes_subagent_types_and_tracker_rules_when_given(fake_claude, tmp_path: Path):
    agent = fake_claude(
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,"
        " 'structured_output': {'argv': sys.argv[1:]}}))"
    )
    agents = {"ticket-implementer": {"description": "d", "prompt": "p", "model": "claude-haiku-5"}}

    run = agent.run(
        "spec", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "l",
        agents=agents, system_prompt="tracker rules",
    )  # fmt: skip

    argv = run.output["argv"]
    assert json.loads(argv[argv.index("--agents") + 1]) == agents
    assert argv[argv.index("--append-system-prompt") + 1] == "tracker rules"


def test_passes_no_subagent_types_or_extra_rules_by_default(fake_claude, tmp_path: Path):
    agent = fake_claude(
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,"
        " 'structured_output': {'argv': sys.argv[1:]}}))"
    )

    run = agent.run("p", tmp_path, SCHEMA, model=MODEL, log_path=tmp_path / "l")

    assert "--agents" not in run.output["argv"]
    assert "--append-system-prompt" not in run.output["argv"]
