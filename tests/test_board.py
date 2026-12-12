"""The board, read the way the page reads it: over HTTP from a running server."""

import json
import threading
import urllib.request
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from dstack.board import Board
from dstack.config import Config
from dstack.github import Issue
from dstack.pipeline import Outcome
from dstack.ui import UiServer
from dstack.watcher import Watcher

from .fakes import FakeAgent, FakeGitHub, FakeNotifier, FakeWorkspace, make_issue

DEMO, OTHER = "dk2la/demo", "dk2la/other"


class Page:
    """A served board whose GitHub data and clock the test controls."""

    def __init__(self) -> None:
        self.github = FakeGitHub()
        self.time = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
        self.board = Board(Config(repos=[DEMO, OTHER]), self.github, now=lambda: self.time)
        self.server = UiServer(self.board, port=0)
        self.server.start()

    def read(self) -> dict[str, Any]:
        with urllib.request.urlopen(self.server.url + "api/board", timeout=5) as response:
            return json.loads(response.read())

    def refreshed(self) -> dict[str, Any]:
        self.board.refresh()
        return self.read()

    def column(self, name: str) -> list[dict[str, Any]]:
        return self.refreshed()["columns"][name]


@pytest.fixture
def page() -> Iterator[Page]:
    page = Page()
    yield page
    page.server.close()


def cards(column: list[dict[str, Any]]) -> list[tuple[str, int]]:
    return [(card["repo"], card["number"]) for card in column]


def reachable(board: dict[str, Any]) -> dict[str, bool]:
    return {repo["name"]: repo["reachable"] for repo in board["repos"]}


def test_before_the_first_refresh_the_board_is_empty_and_says_so(page: Page):
    board = page.read()

    assert board["refreshed_at"] is None
    assert reachable(board) == {DEMO: True, OTHER: True}
    assert board["columns"] == {"queued": [], "working": [], "needs_you": [], "done": []}


def test_queued_shows_every_open_ready_issue_oldest_first_across_repos(page: Page):
    page.github.add(DEMO, make_issue(3))
    page.github.add(OTHER, make_issue(2))
    page.github.add(DEMO, make_issue(1))
    page.github.add(DEMO, make_issue(4, state="closed"))
    page.github.add(DEMO, make_issue(5, labels=("bug",)))

    assert cards(page.column("queued")) == [(DEMO, 1), (OTHER, 2), (DEMO, 3)]


def test_issues_created_at_the_same_moment_are_ordered_by_number(page: Page):
    for number in (9, 2, 5):
        page.github.add(DEMO, make_issue(number, created_at="2026-01-01T00:00:00Z"))

    assert cards(page.column("queued")) == [(DEMO, 2), (DEMO, 5), (DEMO, 9)]


def test_a_card_carries_its_repo_title_and_link(page: Page):
    page.github.add(DEMO, make_issue(7, "Add CSV export"))

    [card] = page.column("queued")

    assert card["repo"] == DEMO
    assert card["number"] == 7
    assert card["title"] == "Add CSV export"
    assert card["url"] == "https://github.com/dk2la/demo/issues/7"
    assert card["note"] == ""


def test_a_queued_issue_names_its_open_blockers_only(page: Page):
    page.github.add(DEMO, make_issue(1, body="Blocked by #5, #6 and #999"))
    page.github.add(DEMO, make_issue(5, labels=("bug",)))
    page.github.add(DEMO, make_issue(6, labels=("agent-done",)))

    [card] = page.column("queued")

    assert card["note"] == "blocked by #5, #999"


def test_a_blocker_is_looked_up_in_the_cards_own_repo(page: Page):
    page.github.add(OTHER, make_issue(1, body="Blocked by #5"))
    page.github.add(DEMO, make_issue(5, labels=(), state="closed"))

    [card] = page.column("queued")

    assert card["note"] == "blocked by #5"


def test_a_queued_issue_from_a_stranger_says_so(page: Page):
    page.github.add(DEMO, make_issue(1, author="stranger", body="Blocked by #5"))

    [card] = page.column("queued")

    assert card["author"] == "stranger"
    assert card["note"] == "skipped: stranger is not on the allowlist"


def test_working_shows_every_open_in_progress_issue(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("agent-in-progress",)))
    page.github.add(OTHER, make_issue(2, labels=("agent-in-progress",)))
    page.github.add(DEMO, make_issue(3))

    board = page.refreshed()

    assert cards(board["columns"]["working"]) == [(DEMO, 1), (OTHER, 2)]
    assert cards(board["columns"]["queued"]) == [(DEMO, 3)]
    assert board["columns"]["needs_you"] == []
    assert board["columns"]["done"] == []


def test_the_board_changes_only_after_a_refresh(page: Page):
    page.github.add(DEMO, make_issue(1))
    assert cards(page.column("queued")) == [(DEMO, 1)]

    page.github.add(DEMO, make_issue(2))
    page.github.set_state(DEMO, 1, "agent-in-progress")

    assert cards(page.read()["columns"]["queued"]) == [(DEMO, 1)]
    board = page.refreshed()
    assert cards(board["columns"]["queued"]) == [(DEMO, 2)]
    assert cards(board["columns"]["working"]) == [(DEMO, 1)]


def test_the_board_says_when_it_was_last_refreshed(page: Page):
    assert page.refreshed()["refreshed_at"] == "2026-12-12T10:00:00Z"

    page.time = page.time.replace(minute=1)

    assert page.read()["refreshed_at"] == "2026-12-12T10:00:00Z"
    assert page.refreshed()["refreshed_at"] == "2026-12-12T10:01:00Z"


def test_an_unreachable_repo_keeps_its_cards_and_is_marked(page: Page):
    page.github.add(DEMO, make_issue(1))
    page.github.add(OTHER, make_issue(2))
    page.github.add(OTHER, make_issue(3, labels=("agent-in-progress",)))
    page.refreshed()

    page.github.down_repos = {OTHER}
    page.github.add(DEMO, make_issue(4))
    page.github.add(OTHER, replace(page.github.issues[(OTHER, 2)], state="closed"))
    page.time = page.time.replace(minute=1)
    board = page.refreshed()

    assert reachable(board) == {DEMO: True, OTHER: False}
    assert cards(board["columns"]["queued"]) == [(DEMO, 1), (OTHER, 2), (DEMO, 4)]
    assert {repo["name"]: bool(repo["error"]) for repo in board["repos"]} == {DEMO: False, OTHER: True}
    assert cards(board["columns"]["working"]) == [(OTHER, 3)]
    assert board["refreshed_at"] == "2026-12-12T10:01:00Z"
    assert {repo["name"]: repo["refreshed_at"] for repo in board["repos"]} == {
        DEMO: "2026-12-12T10:01:00Z",
        OTHER: "2026-12-12T10:00:00Z",
    }

    page.github.down_repos = set()
    board = page.refreshed()

    assert reachable(board) == {DEMO: True, OTHER: True}
    assert cards(board["columns"]["queued"]) == [(DEMO, 1), (DEMO, 4)]


def test_a_repo_that_fails_half_way_through_its_refresh_keeps_all_its_cards(page: Page):
    page.github.add(DEMO, make_issue(1, body="Blocked by #5"))
    page.github.add(DEMO, make_issue(5, labels=("agent-in-progress",)))
    page.refreshed()

    page.github.fail_on = {"get_issue"}
    page.github.set_state(DEMO, 5, "agent-done")
    board = page.refreshed()

    assert reachable(board)[DEMO] is False
    assert cards(board["columns"]["working"]) == [(DEMO, 5)]
    assert board["columns"]["queued"][0]["note"] == "blocked by #5"


def test_a_bug_while_refreshing_one_repo_is_raised_after_the_others_are_refreshed(page: Page):
    page.github.add(OTHER, make_issue(2))
    listed = page.github.list_issues

    def broken(repo: str, label: str, state: str = "open") -> list[Issue]:
        if repo == DEMO:
            raise TypeError("a bug, not the network")
        return listed(repo, label, state)

    page.github.list_issues = broken  # type: ignore[method-assign]

    with pytest.raises(TypeError):
        page.board.refresh()

    board = page.read()
    assert reachable(board) == {DEMO: False, OTHER: True}
    assert board["repos"][0]["error"] == "a bug, not the network"
    assert cards(board["columns"]["queued"]) == [(OTHER, 2)]


def test_with_github_down_the_refresh_time_stays_at_the_last_success(page: Page):
    page.refreshed()
    page.github.down = True
    page.time = page.time.replace(minute=5)

    board = page.refreshed()

    assert reachable(board) == {DEMO: False, OTHER: False}
    assert board["refreshed_at"] == "2026-12-12T10:00:00Z"


def test_a_watcher_pass_refreshes_the_board_through_its_hook(page: Page, tmp_path: Path):
    config = Config(repos=[DEMO, OTHER])
    page.github.add(DEMO, make_issue(1))
    page.github.add(DEMO, make_issue(2))
    page.github.add(OTHER, make_issue(3, author="stranger"))
    released = threading.Event()

    def run_issue(repo: str, issue: Issue) -> Outcome:
        released.wait(timeout=10)
        return Outcome(repo, issue, "done", "ok", tmp_path / "log")

    watcher = Watcher(
        config, page.github, FakeWorkspace(tmp_path), FakeAgent(), run_issue, FakeNotifier(),
        on_pass_end=page.board.refresh,
    )  # fmt: skip

    watcher.poll()
    try:
        board = page.read()
    finally:
        released.set()
        watcher.wait()

    assert cards(board["columns"]["queued"]) == [(DEMO, 1), (DEMO, 2), (OTHER, 3)]
    assert board["refreshed_at"] == "2026-12-12T10:00:00Z"
