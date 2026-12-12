"""The board: GitHub state as columns of cards, rebuilt once per watcher pass."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from dstack.config import Config
from dstack.github import IN_PROGRESS, READY, GitHubError, Issue, IssueReader
from dstack.watcher import oldest_first, queue_note, resolver

COLUMNS = ("queued", "working", "needs_you", "done")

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
        resolved = resolver(self._github, repo)
        # The note is the one `dstack status` prints beside the issue.
        queued = [
            _card(repo, issue, note=queue_note(issue, self._config.allowlist, resolved))
            for issue in oldest_first(self._github.list_issues(repo, READY))
        ]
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
                    "reachable": repo not in self._errors,
                    "error": self._errors.get(repo),
                    "refreshed_at": self._repo_refreshed_at.get(repo),
                }
                for repo in self._repos
            ],
            "refreshed_at": self._refreshed_at,
            "columns": columns,
        }


def _card(repo: str, issue: Issue, *, note: str = "") -> Card:
    return {
        "repo": repo,
        "number": issue.number,
        "title": issue.title,
        "url": issue.url,
        "author": issue.author,
        "note": note,
        "created_at": issue.created_at,
    }
