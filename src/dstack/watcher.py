"""The poll loop: per-repo queue, watcher lock and crash recovery."""

from __future__ import annotations

import fcntl
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from dstack.config import Config
from dstack.github import DONE, FAILED, IN_PROGRESS, READY, Issue
from dstack.pause import clear_pause, format_reset, read_pause, write_pause
from dstack.pipeline import Outcome
from dstack.tasks import Task, queued_tasks
from dstack.usage import UNKNOWN, Limits

_BLOCKED_BY = re.compile(r"blocked by[\s:*_]*(?:issues?\s+)?((?:#\d+(?:\s*(?:,|and)\s*)*)+)", re.IGNORECASE)


def blockers(body: str) -> list[int]:
    """Issue numbers named in the body's `Blocked by #N` lines."""
    found: list[int] = []
    for match in _BLOCKED_BY.finditer(body):
        found.extend(int(number) for number in re.findall(r"#(\d+)", match.group(1)))
    return found


def _age(issue: Issue) -> tuple[str, int]:
    """Where an issue stands in the order a queue is worked in."""
    return issue.created_at, issue.number


def oldest_first(issues: Iterable[Issue]) -> list[Issue]:
    """The order a queue is worked in."""
    return sorted(issues, key=_age)


def is_allowed(issue: Issue, allowlist: Iterable[str]) -> bool:
    """Whether the issue's author may queue work for an agent."""
    return issue.author.lower() in {name.lower() for name in allowlist}


def strangers(task: Task, allowlist: Iterable[str]) -> list[Issue]:
    """The task's issues whose authors are not on the allowlist: the spec's own first."""
    allowed = list(allowlist)
    return [issue for issue in (task.issue, *task.tickets) if not is_allowed(issue, allowed)]


def open_blockers(issue: Issue, is_resolved: Callable[[int], bool]) -> Iterator[int]:
    """The issues named in the body's `Blocked by` lines that still block it, one at a time."""
    return (number for number in blockers(issue.body) if not is_resolved(number))


def queue_note(task: Task, allowlist: Iterable[str], is_resolved: Callable[[int], bool]) -> str:
    """Why a queued task will not start yet, or "" when nothing holds it back.

    A stranger on the spec or on any of its tickets holds back the whole spec.
    A task that will never start is not asked for its blockers; only the spec's
    own `Blocked by` lines gate it, those between its tickets are the session's.
    """
    if found := strangers(task, allowlist):
        names = [
            issue.author if issue is task.issue else f"{issue.author} (ticket #{issue.number})"
            for issue in found
        ]
        verb = "is" if len(names) == 1 else "are"
        return f"skipped: {', '.join(names)} {verb} not on the allowlist"
    blocking = list(open_blockers(task.issue, is_resolved))
    return "blocked by " + ", ".join(f"#{number}" for number in blocking) if blocking else ""


def eligible_tasks(
    tasks: Iterable[Task],
    allowlist: Iterable[str],
    is_resolved: Callable[[int], bool],
    limit: int = 1,
) -> list[Task]:
    """The tasks to start now, oldest first, up to `limit`.

    `is_resolved(n)` says whether issue #n no longer blocks others: it is
    closed or already `agent-done`.
    """
    allowed = list(allowlist)
    picked: list[Task] = []
    for task in sorted(tasks, key=lambda task: _age(task.issue)):
        if len(picked) >= limit:
            break
        issue = task.issue
        if issue.state != "open" or READY not in issue.labels:
            continue
        if queue_note(task, allowed, is_resolved):
            continue
        picked.append(task)
    return picked


class AlreadyRunning(Exception):
    """Another watcher holds the lock."""


@contextmanager
def watcher_lock(path: Path) -> Iterator[None]:
    """Hold the watcher lock. The OS releases it even if the process dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise AlreadyRunning(f"another dstack watcher is running (lock: {path})") from error
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        yield
    finally:
        handle.close()


class QueueGitHub(Protocol):
    def list_issues(self, repo: str, label: str, state: str = "open") -> list[Issue]: ...
    def get_issue(self, repo: str, number: int) -> Issue | None: ...
    def sub_issues(self, repo: str, number: int) -> list[Issue]: ...
    def parent(self, repo: str, number: int) -> Issue | None: ...
    def set_state(self, repo: str, number: int, label: str) -> None: ...
    def comment(self, repo: str, number: int, body: str) -> None: ...


class Stoppable(Protocol):
    def stop_all(self) -> None: ...


class Clearable(Protocol):
    def clear_worktrees(self) -> None: ...


class Reporter(Protocol):
    def line(self, text: str) -> None: ...
    def outcome(self, outcome: Outcome) -> None: ...


def is_resolved(issue: Issue | None) -> bool:
    """Whether an issue no longer blocks the ones that name it."""
    return issue is not None and (issue.state != "open" or DONE in issue.labels)


class IssueLookup(Protocol):
    def get_issue(self, repo: str, number: int) -> Issue | None: ...


def resolver(github: IssueLookup, repo: str) -> Callable[[int], bool]:
    """Says whether a repo's issue #n is resolved, asking GitHub once per issue."""
    seen: dict[int, bool] = {}

    def resolved(number: int) -> bool:
        if number not in seen:
            seen[number] = is_resolved(github.get_issue(repo, number))
        return seen[number]

    return resolved


class Watcher:
    def __init__(
        self,
        config: Config,
        github: QueueGitHub,
        workspace: Clearable,
        agent: Stoppable,
        run_task: Callable[[str, Task], Outcome],
        notifier: Reporter,
        *,
        tasks_per_repo: int = 1,
        sleep: Callable[[float], None] = time.sleep,
        on_pass_end: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.time,
        pause_file: Path | None = None,
        read_limits: Callable[[], Limits] | None = None,
    ) -> None:
        """`clock` is wall-clock time in seconds since the epoch: usage limits reset
        at a time of day. `pause_file` keeps a pause across restarts and shows it to
        `dstack status`. `read_limits` reads the account's Limit windows, once per pass, into
        `limits`; they are only shown, never acted on."""
        self.config = config
        self.github = github
        self.workspace = workspace
        self.agent = agent
        self.run_task = run_task
        self.notifier = notifier
        self.tasks_per_repo = tasks_per_repo
        self.sleep = sleep
        self.on_pass_end = on_pass_end
        self.read_limits = read_limits
        self.limits: Limits = UNKNOWN
        self._tasks: dict[str, list[threading.Thread]] = {}
        self._recovered: set[str] = set()
        self._cleared = False
        self.clock = clock
        self.pause_file = pause_file
        self._pause_lock = threading.Lock()
        self._paused_until = read_pause(pause_file) if pause_file is not None else None
        if self._paused_until is not None and self.clock() < self._paused_until:
            self.notifier.line(self._pause_note(self._paused_until))

    def run(self, once: bool = False) -> None:
        """Poll until interrupted; with `once`, do one pass and finish its tasks."""
        try:
            while True:
                self.poll()
                if once:
                    self.wait()
                    return
                self.sleep(self.config.poll_interval_seconds)
        except KeyboardInterrupt:
            self.notifier.line("stopping: ending running agent sessions")
            self.agent.stop_all()
            self.wait(timeout=60)

    def poll(self) -> None:
        """One pass over every repo, a reading of the limits, then the end-of-pass hook.

        A repo that cannot be reached is retried next pass.
        """
        if not self._cleared:
            self.workspace.clear_worktrees()
            self._cleared = True
        for repo in self.config.repos:
            if self._paused():
                break
            try:
                self._poll_repo(repo)
            except Exception as error:  # noqa: BLE001 - usually the network; keep watching
                self.notifier.line(f"{repo}: poll failed, will retry: {error}")
        if self.read_limits is not None:
            try:
                self.limits = self.read_limits()
            except Exception:  # noqa: BLE001 - the limits are only shown; keep watching
                self.limits = UNKNOWN
        if self.on_pass_end is not None:
            try:
                self.on_pass_end()
            except Exception as error:  # noqa: BLE001 - the hook is an extra; keep watching
                self.notifier.line(f"end-of-pass hook failed: {error}")

    def wait(self, timeout: float | None = None) -> None:
        """Block until the running tasks end."""
        deadline = None if timeout is None else time.monotonic() + timeout
        for threads in list(self._tasks.values()):
            for thread in threads:
                thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))

    def _poll_repo(self, repo: str) -> None:
        running = [thread for thread in self._tasks.get(repo, []) if thread.is_alive()]
        self._tasks[repo] = running
        if repo not in self._recovered and not running:
            self._recover(repo)
            self._recovered.add(repo)
        free = self.tasks_per_repo - len(running)
        if free <= 0:
            return
        tasks = queued_tasks(self.github, repo, self.github.list_issues(repo, READY))
        resolved = resolver(self.github, repo)
        for task in eligible_tasks(tasks, self.config.allowlist, resolved, limit=free):
            issue = task.issue
            kind = f" (spec, {len(task.tickets)} tickets)" if task.is_spec else ""
            self.notifier.line(f"{repo}#{issue.number} {issue.title}{kind}: starting")
            thread = threading.Thread(
                target=self._task, args=(repo, task), name=f"{repo}#{issue.number}", daemon=True
            )
            running.append(thread)
            thread.start()

    def _task(self, repo: str, task: Task) -> None:
        try:
            outcome = self.run_task(repo, task)
        except Exception as error:  # noqa: BLE001 - the pipeline should never raise
            self.notifier.line(f"{repo}#{task.number}: run crashed: {error}")
            return
        self.notifier.outcome(outcome)
        if outcome.paused_until is not None:
            self._pause(outcome.paused_until)
        if not outcome.label_set:
            # GitHub was unreachable; recovery relabels the issue on a later pass.
            self._recovered.discard(repo)

    def _pause(self, until: float) -> None:
        """Start nothing in any repo until `until`, the usage window's reset."""
        with self._pause_lock:
            if self._paused_until is not None and self._paused_until >= until:
                return
            self._paused_until = until
            if self.pause_file is not None:
                write_pause(self.pause_file, until)
        self.notifier.line(self._pause_note(until))

    def _paused(self) -> bool:
        """Whether the watcher is waiting for the usage window; ends the pause once it reset."""
        with self._pause_lock:
            until = self._paused_until
            if until is None:
                return False
            if self.clock() < until:
                return True
            self._paused_until = None
            if self.pause_file is not None:
                clear_pause(self.pause_file)
        self.notifier.line("the subscription usage window has reset: resuming")
        return False

    @staticmethod
    def _pause_note(until: float) -> str:
        return (
            f"subscription usage limit hit: paused until {format_reset(until)}; "
            "no repo starts a task until then"
        )

    def _recover(self, repo: str) -> None:
        """Issues left `agent-in-progress` by an interrupted watcher become failed: a
        spec's tickets carry the label along with the spec, so they are covered too."""
        for issue in self.github.list_issues(repo, IN_PROGRESS):
            self.github.set_state(repo, issue.number, FAILED)
            # A ticket is retried through its spec, like `queued_tasks` reads it.
            spec = self.github.parent(repo, issue.number)
            where = f"to spec #{spec.number} " if spec is not None and spec.state == "open" else ""
            self.github.comment(
                repo, issue.number,
                "The dstack watcher was interrupted while working on this issue. "
                f"Re-add `ready-for-agent` {where}to retry.",
            )  # fmt: skip
            self.notifier.line(f"{repo}#{issue.number}: was left in progress, marked {FAILED}")
