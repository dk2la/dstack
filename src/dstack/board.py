"""The board: GitHub state as columns of cards, rebuilt once per watcher pass."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from dstack.config import Config
from dstack.github import IN_PROGRESS, READY, GitHubError, Issue
from dstack.watcher import is_allowed, oldest_first, open_blockers, resolver

COLUMNS = ("queued", "working", "needs_you", "done")

Card = dict[str, Any]


class BoardGitHub(Protocol):
    def list_issues(self, repo: str, label: str, state: str = "open") -> list[Issue]: ...
    def get_issue(self, repo: str, number: int) -> Issue | None: ...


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
        github: BoardGitHub,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._config = config
        self._github = github
        self._now = now
        self._repos = list(config.repos)
        self._cards: dict[str, dict[str, list[Card]]] = {}
        self._unreachable: set[str] = set()
        self._repo_refreshed_at: dict[str, str] = {}
        self._refreshed_at: str | None = None
        self._snapshot = self._build()

    def snapshot(self) -> dict[str, Any]:
        """The board as of the last refresh. Treat it as read-only."""
        return self._snapshot

    def refresh(self) -> None:
        """Ask GitHub for every repo's cards. A repo that fails keeps the ones it had."""
        for repo in self._repos:
            try:
                cards = self._repo_cards(repo)
            except GitHubError:
                # Anything else is a bug here, and is left to the watcher's hook to report.
                self._unreachable.add(repo)
                continue
            stamp = self._now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._cards[repo] = cards
            self._unreachable.discard(repo)
            self._repo_refreshed_at[repo] = self._refreshed_at = stamp
        self._snapshot = self._build()  # one assignment: readers see the old or the new

    def _repo_cards(self, repo: str) -> dict[str, list[Card]]:
        resolved = resolver(self._github, repo)
        queued: list[Card] = []
        for issue in oldest_first(self._github.list_issues(repo, READY)):
            allowed = is_allowed(issue, self._config.allowlist)
            # As in `dstack status`: an issue that will never start is not asked for blockers.
            blocking = list(open_blockers(issue, resolved)) if allowed else []
            queued.append(_card(repo, issue, author_allowed=allowed, blockers=blocking))
        working = [
            _card(repo, issue) for issue in oldest_first(self._github.list_issues(repo, IN_PROGRESS))
        ]
        return {"queued": queued, "working": working}

    def _build(self) -> dict[str, Any]:
        columns: dict[str, list[Card]] = {column: [] for column in COLUMNS}
        for repo in self._repos:
            for column, cards in self._cards.get(repo, {}).items():
                columns[column] += cards
        # Each repo's cards are already oldest first; this stable sort only interleaves the repos.
        for name in ("queued", "working"):
            columns[name].sort(key=lambda card: card["created_at"])
        return {
            "repos": [
                {
                    "name": repo,
                    "reachable": repo not in self._unreachable,
                    "refreshed_at": self._repo_refreshed_at.get(repo),
                }
                for repo in self._repos
            ],
            "refreshed_at": self._refreshed_at,
            "columns": columns,
        }


def _card(
    repo: str, issue: Issue, *, author_allowed: bool = True, blockers: list[int] | None = None
) -> Card:
    return {
        "repo": repo,
        "kind": "issue",
        "number": issue.number,
        "title": issue.title,
        "url": issue.url,
        "pr_url": None,
        "author": issue.author,
        "author_allowed": author_allowed,
        "blockers": blockers or [],
        "created_at": issue.created_at,
    }
