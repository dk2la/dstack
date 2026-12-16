"""The board: GitHub state as columns of cards, rebuilt once per watcher pass."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum
from pathlib import Path
from typing import Any

from dstack.config import Config
from dstack.github import (
    DONE,
    FAILED,
    IN_PROGRESS,
    NEEDS_INFO,
    READY,
    GitHubError,
    Issue,
    GitHubReader,
    PullRequest,
    closed_issues,
)
from dstack.runs import Runs, current_stage
from dstack.spec_progress import SpecProgress
from dstack.tasks import Task, queued_tasks
from dstack.usage import UNKNOWN, Limits
from dstack.watcher import oldest_first, queue_note, resolver
from dstack.workspace import branch_issue, branch_name

COLUMNS = ("queued", "working", "needs_you", "done")


class Group(IntEnum):
    """Needs you, top to bottom."""

    RELEASE = 0  # what is ready to ship
    FAILED_RUN = 1  # what a failed run left behind
    QUESTION = 2  # what was asked


Card = dict[str, Any]
# A run's id, the stage it has got to, when it started, and its main session's Context fill.
_Run = tuple[str, str | None, str, dict[str, Any] | None]
_Placed = tuple[tuple[Any, ...], Card]  # a card and where it sorts in its column


@dataclass(frozen=True)
class _Spec:
    """A spec card's progress."""

    tickets: int  # the spec's open tickets
    merged: int | None  # how many of them its latest run has merged, when it has a log


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Board:
    """Holds the latest snapshot of the board.

    `refresh()` runs on the watcher's thread and is the only place GitHub is asked
    anything. `snapshot()` returns a finished snapshot that is never changed afterwards,
    so reading one takes no lock and can never hold up a pass; `current()`, what the
    page's server serves, is that snapshot with its working cards' runs read again.
    """

    def __init__(
        self,
        config: Config,
        github: GitHubReader,
        runs_dir: Path | None = None,
        now: Callable[[], datetime] = _utc_now,
        limits: Callable[[], Limits] = lambda: UNKNOWN,
    ) -> None:
        """`limits` gives the Claude account's Limit windows as the watcher last read them."""
        self._config = config
        self._github = github
        # Where the run logs are; without it no card has a run.
        self._runs = Runs(runs_dir) if runs_dir else None
        self._runs_dir = runs_dir
        self._progress = SpecProgress()
        self._now = now
        self._repos = list(config.repos)
        self._cards: dict[str, dict[str, list[_Placed]]] = {}
        self._errors: dict[str, str] = {}  # the repos that could not be refreshed, and why
        self._repo_refreshed_at: dict[str, str] = {}
        self._refreshed_at: str | None = None
        self._read_limits = limits
        self._limits = UNKNOWN  # as of the last refresh
        self._snapshot = self._build()

    def snapshot(self) -> dict[str, Any]:
        """The board as of the last refresh. Treat it as read-only."""
        return self._snapshot

    def current(self) -> dict[str, Any]:
        """The board as of the last refresh, with each working card's stage and Context
        fill read again from its run's log: GitHub is asked once a pass, but a run moves
        on in seconds. The snapshot itself is left as it was."""
        board = self._snapshot
        working = board.get("columns", {}).get("working", [])
        if self._runs is None or not any(card["run_id"] for card in working):
            return board
        cards = []
        for card in working:
            run = self._runs.read(card["run_id"], live=True) if card["run_id"] else None
            if run is not None:
                card = {**card, "stage": current_stage(run), "context": run["context"]}
            cards.append(card)
        return {**board, "columns": {**board["columns"], "working": cards}}

    def refresh(self) -> None:
        """Ask GitHub for every repo's cards. A repo that fails keeps the ones it had.

        Every repo is tried and the snapshot is always rebuilt. An error that is not
        GitHub's is a bug here: its repo is marked like an outage, and it is raised
        once the snapshot is in place, for the watcher's hook to report.
        """
        bug: Exception | None = None
        try:
            self._limits = self._read_limits()
        except Exception:  # noqa: BLE001 - the limits are only shown
            self._limits = UNKNOWN
        for repo in self._repos:
            try:
                cards = self._repo_cards(repo)
            except Exception as error:  # noqa: BLE001 - one repo must not cost the others theirs
                self._errors[repo] = str(error) or type(error).__name__
                if not isinstance(error, GitHubError):
                    bug = bug or error
                continue
            stamp = self._now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._cards[repo] = cards
            self._errors.pop(repo, None)
            self._repo_refreshed_at[repo] = self._refreshed_at = stamp
        self._snapshot = self._build()  # one assignment: readers see the old or the new
        if bug is not None:
            raise bug

    def _repo_cards(self, repo: str) -> dict[str, list[_Placed]]:
        github, integration = self._github, self._config.integration_branch
        resolved = resolver(github, repo)

        def tasks(label: str) -> list[Task]:
            """The label's specs and single issues. A spec's tickets carry its labels, but
            only the spec gets a card: a ticket has none of its own in any column."""
            return queued_tasks(github, repo, oldest_first(github.list_issues(repo, label)))

        # One call finds every issue's pull request. A branch is matched by its issue number,
        # so retitling the issue after its run does not lose the pull request; the branch the
        # issue would get today wins if it has left more than one open.
        by_issue: dict[int, list[PullRequest]] = {}
        for pr in github.list_prs(repo, integration):
            if (number := branch_issue(pr.head)) is not None:
                by_issue.setdefault(number, []).append(pr)

        def own_pr(issue: Issue) -> PullRequest | None:
            found = by_issue.get(issue.number, [])
            current = branch_name(issue.number, issue.title)
            return next((pr for pr in found if pr.head == current), found[0] if found else None)

        # A card opens the latest run of its issue, when a log of one exists.
        runs = self._runs.latest(repo) if self._runs else {}

        def run_of(issue: Issue, live: bool = False) -> _Run | None:
            """The issue's latest run: its id, the stage it has got to, when it started, and
            (only for a live run, a working card's) its main session's Context fill."""
            run_id = runs.get(issue.number)
            run = self._runs.read(run_id, live=live) if self._runs and run_id else None
            if run is None:
                return None
            return (run["id"], current_stage(run), run["started_at"],
                    run["context"] if live else None)  # fmt: skip

        def spec_of(task: Task) -> _Spec | None:
            """A spec's ticket count, and how many its latest run has merged so far."""
            if not task.is_spec:
                return None
            run_id, merged = runs.get(task.number), None
            if self._runs_dir and run_id:
                merged = self._progress.merged(self._runs_dir / run_id)
            numbers = {ticket.number for ticket in task.tickets}
            return _Spec(len(numbers), None if merged is None else len(merged & numbers))

        def card(task: Task, live: bool = False, **shown: Any) -> _Placed:
            run = run_of(task.issue, live)
            return _card(repo, task.issue, run=run, spec=spec_of(task), **shown)

        # The note is the one `dstack status` prints beside the issue.
        queued = [
            card(task, note=queue_note(task, self._config.allowlist, resolved),
                 pr=own_pr(task.issue))
            for task in tasks(READY)
        ]  # fmt: skip
        working = [card(task, live=True, pr=own_pr(task.issue)) for task in tasks(IN_PROGRESS)]

        release = github.find_pr(repo, integration, self._config.release_branch)
        releasing = closed_issues(release.body) if release else set()
        needs_you: list[_Placed] = []
        if release:
            count = len(releasing)
            note = f"release with {count} issue{'' if count == 1 else 's'}"
            # The release carrying the most issues first, then the oldest.
            order = (Group.RELEASE, -count, release.created_at)
            needs_you.append(_pr_card(repo, release, note, order))
        for task in tasks(FAILED):
            if pr := own_pr(task.issue):
                note = f"left open by the failed run of #{task.number}"
                order = (Group.FAILED_RUN, pr.created_at, pr.number)
                run = run_of(task.issue)
                needs_you.append(_pr_card(repo, pr, note, order, run=run, spec=spec_of(task)))
            elif task.is_spec:
                # A failed spec is still one card, with how far its run got.
                order = (Group.FAILED_RUN, task.issue.created_at, task.number)
                needs_you.append(card(task, note=f"the run of #{task.number} failed", order=order))
        needs_you += [
            card(task, pr=own_pr(task.issue), order=(Group.QUESTION, task.issue.created_at))
            for task in tasks(NEEDS_INFO)
        ]

        # A finished issue waits in the release pull request that lists it.
        done = [
            card(task, pr=release if task.number in releasing else None) for task in tasks(DONE)
        ]
        return {"queued": queued, "working": working, "needs_you": needs_you, "done": done}

    def _build(self) -> dict[str, Any]:
        placed: dict[str, list[_Placed]] = {column: [] for column in COLUMNS}
        for repo in self._repos:
            for column, cards in self._cards.get(repo, {}).items():
                placed[column] += cards
        # Each card says where it sorts in its column. The sort is stable, so cards that tie
        # keep the order of the repos, and within a repo the order GitHub's issues came in.
        columns = {
            column: [card for _, card in sorted(cards, key=lambda pair: pair[0])]
            for column, cards in placed.items()
        }
        return {
            "repos": [
                {
                    "name": repo,
                    "reachable": repo not in self._errors,
                    "error": self._errors.get(repo),
                    "refreshed_at": self._repo_refreshed_at.get(repo),
                }
                for repo in self._repos
            ],
            "refreshed_at": self._refreshed_at,
            "columns": columns,
            "limits": _limits(self._limits),
        }


def _stamp(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _limits(limits: Limits) -> dict[str, Any]:
    """The Limit windows as the page shows them: in the header indicator and its popover."""
    overage = limits.overage
    return {
        "source": limits.source,  # "/usage", "log" or "unknown"
        "read_at": _stamp(limits.read_at),
        "level": limits.level,  # the worst window's: "normal", "warning" or "exhausted"
        "windows": [
            {
                "name": window.name,
                "utilization": window.utilization,
                "resets_at": _stamp(window.resets_at),
                "status": window.status,
                "level": window.level,
            }
            for window in limits.windows
        ],
        "overage": None if overage is None else {
            "status": overage.status,
            "disabled_reason": overage.disabled_reason,
            "in_use": overage.in_use,
        },
    }  # fmt: skip


def _card(
    repo: str,
    issue: Issue,
    *,
    note: str = "",
    pr: PullRequest | None = None,
    order: tuple[Any, ...] | None = None,
    run: _Run | None = None,
    spec: _Spec | None = None,
) -> _Placed:
    """An issue's card, oldest first unless `order` says otherwise.

    It links to the issue, and to `pr` when the issue has one.
    """
    card = _face(repo, "issue", issue, pr, issue.author, note, run, spec)
    return order or (issue.created_at,), card


def _pr_card(
    repo: str,
    pr: PullRequest,
    note: str,
    order: tuple[Any, ...],
    run: _Run | None = None,
    spec: _Spec | None = None,
) -> _Placed:
    """A pull request's own card: its number, title and link are the pull request's.

    Its run, if it has one, is the run that opened it, and its spec the one that run worked.
    """
    return order, _face(repo, "pull_request", pr, pr, "", note, run, spec)


def _face(
    repo: str,
    kind: str,
    of: Issue | PullRequest,
    pr: PullRequest | None,
    author: str,
    note: str,
    run: _Run | None,
    spec: _Spec | None = None,
) -> Card:
    """What every card carries, whichever kind it is, so the page reads them all alike."""
    run_id, stage, started_at, context = run or (None, None, None, None)
    return {
        "repo": repo,
        "kind": kind,
        "number": of.number,
        "title": of.title,
        "url": of.url,
        "pr_url": pr.url if pr else None,
        "author": author,
        "note": note,
        "created_at": of.created_at,
        # The card's run, when it has one. The page works out the elapsed time itself.
        "run_id": run_id,
        "stage": stage,
        "started_at": started_at,
        # A working card's run: how full its main session's context is, as the run read
        # gives it ({tokens, window, fill}), or None. Read again on every refresh.
        "context": context,
        # A spec's card: how many tickets it has, and how many its run has merged so far
        # (None when no run of it has a log). A single issue's card has neither.
        "tickets": spec.tickets if spec else None,
        "merged": spec.merged if spec else None,
    }
