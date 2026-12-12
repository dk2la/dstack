"""The board: GitHub state as columns of cards, rebuilt once per watcher pass."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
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
    IssueReader,
    PullRequest,
)
from dstack.pipeline import closed_issues
from dstack.watcher import oldest_first, queue_note, resolver
from dstack.workspace import branch_name

COLUMNS = ("queued", "working", "needs_you", "done")
# Needs you, top to bottom: what is ready to ship, what a failed run left behind, what was asked.
NEEDS_YOU_ORDER = ("release", "failed_run", "needs_info")

Card = dict[str, Any]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Board:
    """Holds the latest snapshot of the board.

    `refresh()` runs on the watcher's thread and is the only place GitHub is asked
    anything. `snapshot()` is what the page's server reads: it returns a finished
    snapshot that is never changed afterwards, so reading one takes no lock and can
    never hold up a pass.
    """

    def __init__(
        self,
        config: Config,
        github: IssueReader,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._config = config
        self._github = github
        self._now = now
        self._repos = list(config.repos)
        self._cards: dict[str, dict[str, list[Card]]] = {}
        self._errors: dict[str, str] = {}  # the repos that could not be refreshed, and why
        self._repo_refreshed_at: dict[str, str] = {}
        self._refreshed_at: str | None = None
        self._snapshot = self._build()

    def snapshot(self) -> dict[str, Any]:
        """The board as of the last refresh. Treat it as read-only."""
        return self._snapshot

    def refresh(self) -> None:
        """Ask GitHub for every repo's cards. A repo that fails keeps the ones it had.

        Every repo is tried and the snapshot is always rebuilt. An error that is not
        GitHub's is a bug here: its repo is marked like an outage, and it is raised
        once the snapshot is in place, for the watcher's hook to report.
        """
        bug: Exception | None = None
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

    def _repo_cards(self, repo: str) -> dict[str, list[Card]]:
        github, develop = self._github, self._config.integration_branch
        resolved = resolver(github, repo)

        def issues(label: str) -> list[Issue]:
            return oldest_first(github.list_issues(repo, label))

        def own_pr(issue: Issue) -> PullRequest | None:
            return github.find_pr(repo, branch_name(issue.number, issue.title), develop)

        # The note is the one `dstack status` prints beside the issue.
        queued = [
            _card(repo, issue, note=queue_note(issue, self._config.allowlist, resolved))
            for issue in issues(READY)
        ]
        working = [_card(repo, issue, pr=own_pr(issue)) for issue in issues(IN_PROGRESS)]

        release = github.find_pr(repo, develop, self._config.release_branch)
        releasing = closed_issues(release.body) if release else set()
        needs_you: list[Card] = []
        if release:
            count = len(releasing)
            note = f"release with {count} issue{'' if count == 1 else 's'}"
            needs_you.append(_pr_card(repo, release, "release", note, closes=count))
        left_open = [(issue, own_pr(issue)) for issue in issues(FAILED)]
        needs_you += sorted(
            (
                _pr_card(repo, pr, "failed_run", f"left open by the failed run of #{issue.number}")
                for issue, pr in left_open
                if pr
            ),
            key=lambda card: (card["created_at"], card["number"]),
        )
        needs_you += [_card(repo, issue, group="needs_info") for issue in issues(NEEDS_INFO)]

        # A finished issue waits in the release pull request that lists it.
        done = [
            _card(repo, issue, pr=release if issue.number in releasing else None)
            for issue in issues(DONE)
        ]
        return {"queued": queued, "working": working, "needs_you": needs_you, "done": done}

    def _build(self) -> dict[str, Any]:
        columns: dict[str, list[Card]] = {column: [] for column in COLUMNS}
        for repo in self._repos:
            for column, cards in self._cards.get(repo, {}).items():
                columns[column] += cards
        # Each repo's cards are already oldest first; this stable sort only interleaves the repos.
        for name in ("queued", "working", "done"):
            columns[name].sort(key=lambda card: card["created_at"])
        # Stable again: within a repo a group is already oldest first, and two release pull
        # requests that tie on both counts stay in the order of the repos.
        columns["needs_you"].sort(
            key=lambda card: (
                NEEDS_YOU_ORDER.index(card["group"]),
                -card["closes"],
                card["created_at"],
            )
        )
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
        }


def _card(
    repo: str, issue: Issue, *, note: str = "", pr: PullRequest | None = None, group: str = ""
) -> Card:
    """An issue's card. It links to the issue, and to `pr` when the issue has one."""
    return {
        "repo": repo,
        "kind": "issue",
        "number": issue.number,
        "title": issue.title,
        "url": issue.url,
        "pr_url": pr.url if pr else None,
        "author": issue.author,
        "note": note,
        "created_at": issue.created_at,
        "group": group,
        "closes": 0,
    }


def _pr_card(repo: str, pr: PullRequest, group: str, note: str, *, closes: int = 0) -> Card:
    """A pull request's own card: its number, title and link are the pull request's."""
    return {
        "repo": repo,
        "kind": "pull_request",
        "number": pr.number,
        "title": pr.title,
        "url": pr.url,
        "pr_url": pr.url,
        "author": "",
        "note": note,
        "created_at": pr.created_at,
        "group": group,
        "closes": closes,
    }
