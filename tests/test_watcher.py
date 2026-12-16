import io
import time
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from dstack.config import Config
from dstack.github import Issue
from dstack.notify import Notifier, outcome_line
from dstack.pipeline import Outcome, Pipeline
from dstack.tasks import Task
from dstack.usage import UNKNOWN, LimitWindow, Limits
from dstack.watcher import AlreadyRunning, Watcher, watcher_lock

from dstack.agent import AgentRun

from .fakes import FakeAgent, FakeClock, FakeGitHub, FakeNotifier, FakeWorkspace, done, make_issue, spec_done

DEMO, OTHER = "dk2la/demo", "dk2la/other"


class World:
    def __init__(self, tmp_path: Path, repos: list[str]) -> None:
        self.config = Config(repos=repos)
        self.github = FakeGitHub()
        self.workspace = FakeWorkspace(tmp_path / "worktrees")
        self.agent = FakeAgent()
        self.notifier = FakeNotifier()
        self.pipeline = Pipeline(
            self.config, self.github, self.workspace, self.agent, tmp_path / "runs"
        )
        self.naps: list[float] = []
        self.clock = FakeClock()
        self.pause_file = tmp_path / "home" / "paused-until"
        self.watcher = self.build(self.pipeline.run)

    def build(self, run_task, on_sleep=None, on_pass_end=None, read_limits=None) -> Watcher:
        def nap(seconds: float) -> None:
            self.naps.append(seconds)
            if on_sleep:
                on_sleep()

        return Watcher(
            self.config, self.github, self.workspace, self.agent, run_task,
            self.notifier, sleep=nap, on_pass_end=on_pass_end,
            clock=self.clock, pause_file=self.pause_file, read_limits=read_limits,
        )  # fmt: skip


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path, [DEMO])


def test_a_pass_works_the_oldest_ready_issue(world: World):
    world.github.add(DEMO, make_issue(2))
    world.github.add(DEMO, make_issue(1))

    world.watcher.run(once=True)

    assert world.github.labels(1) == ("agent-done",)
    assert world.github.labels(2) == ("ready-for-agent",)
    assert [outcome.issue.number for outcome in world.notifier.outcomes] == [1]


def test_issues_from_strangers_are_left_alone(world: World):
    world.github.add(DEMO, make_issue(1, author="stranger"))

    world.watcher.run(once=True)

    assert world.github.labels(1) == ("ready-for-agent",)
    assert world.agent.sessions == []


def test_a_blocked_issue_waits_for_its_blocker(world: World):
    world.github.add(DEMO, make_issue(1, body="Blocked by #5"))
    world.github.add(DEMO, make_issue(5, labels=("bug",), created_at="2025-01-01T00:00:00Z"))

    world.watcher.run(once=True)
    assert world.github.labels(1) == ("ready-for-agent",)

    world.github.add(DEMO, replace(world.github.issues[(DEMO, 5)], labels=("agent-done",)))
    world.watcher.run(once=True)
    assert world.github.labels(1) == ("agent-done",)


def test_a_closed_blocker_no_longer_blocks(world: World):
    world.github.add(DEMO, make_issue(1, body="Blocked by #5"))
    world.github.add(DEMO, make_issue(5, labels=(), state="closed"))

    world.watcher.run(once=True)

    assert world.github.labels(1) == ("agent-done",)


def test_a_blocker_that_does_not_exist_keeps_blocking(world: World):
    world.github.add(DEMO, make_issue(1, body="Blocked by #999"))

    world.watcher.run(once=True)

    assert world.github.labels(1) == ("ready-for-agent",)


def test_one_task_per_repo_and_repos_in_parallel(tmp_path: Path):
    world = World(tmp_path, [DEMO, OTHER])
    for repo in (DEMO, OTHER):
        world.github.add(repo, make_issue(1))
        world.github.add(repo, make_issue(2))
    release = threading.Event()
    both_started = threading.Barrier(3, timeout=10)
    started: list[tuple[str, int]] = []

    def run_task(repo: str, task: Task) -> Outcome:
        issue = task.issue
        started.append((repo, issue.number))
        both_started.wait()
        release.wait(timeout=10)
        return Outcome(repo, issue, "done", "ok", tmp_path / "log")

    watcher = world.build(run_task)
    watcher.poll()
    both_started.wait()  # both repos' first tasks are running at once
    watcher.poll()  # both repos are busy: nothing new may start

    assert sorted(started) == [(DEMO, 1), (OTHER, 1)]
    release.set()
    watcher.wait()
    assert len(world.notifier.outcomes) == 2


def test_stale_in_progress_issues_become_failed_at_start(world: World):
    world.github.add(DEMO, make_issue(3, labels=("agent-in-progress",)))
    world.workspace.active.add(Path("leftover"))

    world.watcher.run(once=True)

    assert world.github.labels(3) == ("agent-failed",)
    assert "interrupted" in world.github.comments[3][-1]
    assert world.workspace.active == set()
    assert world.agent.sessions == []


def test_recovery_points_a_specs_tickets_at_the_spec(world: World):
    world.github.add(DEMO, make_issue(6, labels=("agent-in-progress",)))
    world.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    world.github.link(DEMO, 6, 7)

    world.watcher.run(once=True)

    assert world.github.labels(7) == ("agent-failed",)
    ticket = world.github.comments[7][-1]
    assert "Re-add `ready-for-agent` to spec #6 to retry" in ticket
    assert "Re-add `ready-for-agent` to retry" in world.github.comments[6][-1]


def test_recovery_happens_once_not_on_every_pass(world: World):
    world.watcher.run(once=True)
    world.github.add(DEMO, make_issue(3, labels=("agent-in-progress",)))

    world.watcher.poll()
    world.watcher.wait()

    assert world.github.labels(3) == ("agent-in-progress",)


def test_a_poll_survives_the_network_being_down_and_recovers_later(world: World):
    world.github.add(DEMO, make_issue(1))
    world.github.add(DEMO, make_issue(3, labels=("agent-in-progress",)))
    world.github.down = True

    world.watcher.poll()
    world.watcher.wait()

    assert world.github.labels(1) == ("ready-for-agent",)
    assert any("retry" in line for line in world.notifier.lines)

    world.github.down = False
    world.watcher.poll()
    world.watcher.wait()

    assert world.github.labels(3) == ("agent-failed",)
    assert world.github.labels(1) == ("agent-done",)


def test_a_failure_that_could_not_be_labelled_is_relabelled_once_github_is_back(world: World):
    from dstack.agent import AgentRun

    world.github.add(DEMO, make_issue(1))
    world.agent.implement = AgentRun(ok=False, error="boom")
    original = world.agent.run

    def lose_network(*args, **kwargs):
        world.github.fail_on = {"set_state", "comment"}
        return original(*args, **kwargs)

    world.agent.run = lose_network  # type: ignore[method-assign]
    world.watcher.run(once=True)
    assert world.github.labels(1) == ("agent-in-progress",)

    world.github.fail_on = set()
    world.watcher.run(once=True)

    assert world.github.labels(1) == ("agent-failed",)


def test_watching_polls_at_the_configured_interval_until_interrupted(world: World):
    world.github.add(DEMO, make_issue(1))
    naps = 0

    def on_sleep() -> None:
        nonlocal naps
        naps += 1
        if naps == 3:
            raise KeyboardInterrupt

    watcher = world.build(world.pipeline.run, on_sleep)
    watcher.run()

    assert world.naps == [60, 60, 60]
    assert world.agent.stopped
    assert world.github.labels(1) == ("agent-done",)


def test_only_one_watcher_can_hold_the_lock(tmp_path: Path):
    lock = tmp_path / "home" / "watch.lock"

    with watcher_lock(lock):
        with pytest.raises(AlreadyRunning):
            with watcher_lock(lock):
                pass

    with watcher_lock(lock):
        pass


def test_outcome_line_names_the_issue_result_and_pr(tmp_path: Path):
    outcome = Outcome(
        DEMO, make_issue(7), "done", "merged into develop", tmp_path / "x.log",
        pr_url="https://github.com/dk2la/demo/pull/9",
    )  # fmt: skip

    line = outcome_line(outcome)

    assert "dk2la/demo#7" in line
    assert "done" in line
    assert "https://github.com/dk2la/demo/pull/9" in line


def test_a_failed_outcome_line_points_at_the_log(tmp_path: Path):
    outcome = Outcome(DEMO, make_issue(7), "failed", "CI failed", tmp_path / "x.log")

    assert str(tmp_path / "x.log") in outcome_line(outcome)


def test_notifier_writes_a_terminal_line(tmp_path: Path):
    stream = io.StringIO()
    notifier = Notifier(stream=stream, desktop=False)

    notifier.outcome(Outcome(DEMO, make_issue(7), "done", "merged", tmp_path / "x.log"))

    assert "dk2la/demo#7" in stream.getvalue()


def test_the_end_of_pass_hook_is_called_once_per_pass(tmp_path: Path):
    world = World(tmp_path, [DEMO, OTHER])
    passes: list[int] = []
    watcher = world.build(world.pipeline.run, on_pass_end=lambda: passes.append(len(passes)))

    watcher.poll()
    assert passes == [0]

    watcher.poll()
    assert passes == [0, 1]


def test_the_hook_runs_after_the_repos_have_been_polled(world: World):
    world.github.add(DEMO, make_issue(3, labels=("agent-in-progress",)))
    seen: list[tuple[str, ...]] = []
    watcher = world.build(world.pipeline.run, on_pass_end=lambda: seen.append(world.github.labels(3)))

    watcher.poll()

    assert seen == [("agent-failed",)]


def test_the_limits_are_read_once_per_pass_before_the_hook(world: World):
    reads: list[int] = []
    seen: list[Limits] = []

    def read_limits() -> Limits:
        reads.append(len(reads))
        return Limits((LimitWindow("5h", 33, None, "allowed"),), None, 0, "/usage")

    watcher = world.build(world.pipeline.run, on_pass_end=lambda: seen.append(watcher.limits), read_limits=read_limits)
    assert watcher.limits == UNKNOWN

    watcher.poll()
    watcher.poll()

    assert reads == [0, 1]
    assert [limits.source for limits in seen] == ["/usage", "/usage"]


def test_a_failing_limits_reading_does_not_stop_the_pass(world: World):
    world.github.add(DEMO, make_issue(1))

    def read_limits() -> Limits:
        raise RuntimeError("no claude")

    watcher = world.build(world.pipeline.run, read_limits=read_limits)
    watcher.run(once=True)

    assert watcher.limits == UNKNOWN
    assert world.github.labels(1) == ("agent-done",)


def test_a_hook_that_raises_does_not_stop_the_watcher(world: World):
    world.github.add(DEMO, make_issue(1))
    naps = 0

    def broken() -> None:
        raise RuntimeError("board fell over")

    def on_sleep() -> None:
        nonlocal naps
        naps += 1
        if naps == 2:
            raise KeyboardInterrupt

    watcher = world.build(world.pipeline.run, on_sleep, on_pass_end=broken)
    watcher.run()

    assert world.naps == [60, 60]
    assert world.github.labels(1) == ("agent-done",)
    assert any("board fell over" in line for line in world.notifier.lines)


def hit_the_usage_limit(world: World, resets_at: float) -> None:
    world.agent.implement = AgentRun(
        ok=False, error="the subscription usage limit was hit", usage_limit_resets_at=resets_at
    )


def test_a_usage_limit_pauses_every_repo_until_the_window_resets(tmp_path: Path):
    world = World(tmp_path, [DEMO, OTHER])
    world.github.add(DEMO, make_issue(1))
    hit_the_usage_limit(world, resets_at=3600)

    world.watcher.run(once=True)
    assert world.github.labels(1) == ("agent-failed",)

    world.agent.implement = done()
    world.github.add(DEMO, make_issue(2))
    world.github.add(OTHER, make_issue(3))
    world.clock.now = 3599
    world.watcher.poll()
    world.watcher.wait()

    assert world.github.labels(2) == ("ready-for-agent",)
    assert world.github.labels(3, OTHER) == ("ready-for-agent",)
    assert len(world.agent.sessions) == 1


def test_after_the_reset_the_watcher_starts_the_next_tasks_in_new_sessions(tmp_path: Path):
    world = World(tmp_path, [DEMO, OTHER])
    world.github.add(DEMO, make_issue(1))
    hit_the_usage_limit(world, resets_at=3600)
    world.watcher.run(once=True)

    world.agent.implement = done()
    world.github.add(DEMO, make_issue(2))
    world.github.add(OTHER, make_issue(3))
    world.clock.now = 3600
    world.watcher.poll()
    world.watcher.wait()

    assert world.github.labels(2) == ("agent-done",)
    assert world.github.labels(3, OTHER) == ("agent-done",)
    assert world.agent.phases().count("implement") == 3
    assert any("resuming" in line for line in world.notifier.lines)


def test_the_watcher_says_it_is_paused_and_until_when(
    world: World, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    world.github.add(DEMO, make_issue(1))
    hit_the_usage_limit(world, resets_at=1800003600)

    world.watcher.run(once=True)

    assert any(
        "paused until 2027-01-15 09:00 UTC" in line and "usage limit" in line
        for line in world.notifier.lines
    )


def test_a_restarted_watcher_stays_paused(world: World):
    world.github.add(DEMO, make_issue(1))
    hit_the_usage_limit(world, resets_at=3600)
    world.watcher.run(once=True)

    world.agent.implement = done()
    world.github.add(DEMO, make_issue(2))
    restarted = world.build(world.pipeline.run)
    restarted.run(once=True)

    assert world.github.labels(2) == ("ready-for-agent",)


def test_a_ticket_of_a_spec_is_never_started_on_its_own(world: World):
    world.github.add(DEMO, make_issue(1, labels=()))
    world.github.add(DEMO, make_issue(2))
    world.github.link(DEMO, 1, 2)

    world.watcher.run(once=True)

    assert world.github.labels(2) == ("ready-for-agent",)
    assert world.agent.sessions == []


def test_an_eligible_spec_is_run_with_its_tickets(world: World):
    world.github.add(DEMO, make_issue(1))
    world.github.add(DEMO, make_issue(2, labels=()))
    world.github.link(DEMO, 1, 2)
    world.github.add(DEMO, make_issue(3))
    world.agent.spec = spec_done(2)

    world.watcher.run(once=True)

    assert world.github.labels(1) == ("agent-done",)
    assert world.github.labels(2) == ("agent-done",)
    assert world.github.labels(3) == ("ready-for-agent",)  # one task per repo at a time
    assert [outcome.issue.number for outcome in world.notifier.outcomes] == [1]


def test_a_spec_and_its_tickets_left_in_progress_become_failed_at_start(world: World):
    world.github.add(DEMO, make_issue(1, labels=("agent-in-progress",)))
    world.github.add(DEMO, make_issue(2, labels=("agent-in-progress",)))
    world.github.link(DEMO, 1, 2)

    world.watcher.run(once=True)

    assert world.github.labels(1) == ("agent-failed",)
    assert world.github.labels(2) == ("agent-failed",)
    assert world.agent.sessions == []


def test_a_sub_issue_of_a_closed_parent_is_worked_as_a_single_issue(world: World):
    world.github.add(DEMO, make_issue(1, labels=(), state="closed"))
    world.github.add(DEMO, make_issue(2))
    world.github.link(DEMO, 1, 2)

    world.watcher.run(once=True)

    assert world.github.labels(2) == ("agent-done",)
