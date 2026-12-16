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

from dstack.board import COLUMNS, Board
from dstack.config import Config
from dstack.github import Issue
from dstack.pipeline import Outcome
from dstack.tasks import Task
from dstack.ui import UiServer
from dstack.usage import LimitWindow, Limits, Overage, UsageReader
from dstack.watcher import Watcher
from dstack.workspace import branch_name

from .fakes import FakeAgent, FakeGitHub, FakeNotifier, FakePr, FakeWorkspace, make_issue

DEMO, OTHER = "dk2la/demo", "dk2la/other"
RECORDED = Path(__file__).parent / "fixtures" / "logs"


class Page:
    """A served board whose GitHub data and clock the test controls."""

    def __init__(self, folder: Path) -> None:
        self.github = FakeGitHub()
        self.time = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)
        self.runs = folder / "runs"
        # The Limit windows the watcher last read; the board shows whatever they are.
        self.limits = Limits()
        self.board = Board(
            Config(repos=[DEMO, OTHER]), self.github, lambda: self.limits, self.runs,
            now=lambda: self.time,
        )  # fmt: skip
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

    def open_release(self, repo: str, closes: int, created_at: str) -> FakePr:
        """An open pull request from the integration branch into the release branch."""
        body = "Release\n" + "".join(f"- Closes #{n}: something\n" for n in range(50, 50 + closes))
        return self.open_pr(repo, "develop", "master", "Release", body, created_at)

    def open_issue_pr(
        self, repo: str, number: int, created_at: str = "2026-02-01T00:00:00Z"
    ) -> FakePr:
        """The open pull request of an issue's own branch."""
        issue = self.github.issues[(repo, number)]
        head = branch_name(issue.number, issue.title)
        return self.open_pr(repo, head, "develop", f"{issue.title} (#{number})", "", created_at)

    def open_pr(
        self, repo: str, head: str, base: str, title: str, body: str, created_at: str
    ) -> FakePr:
        """An open pull request, as the fake GitHub holds it, created at the given time."""
        pr = self.github.pr_numbered(self.github.create_pr(repo, head, base, title, body).number)
        pr.created_at = created_at
        return pr


    def spec(self, repo: str, label: str, spec: int, *tickets: int) -> None:
        """A spec and its tickets, all carrying the label, as a spec run leaves them."""
        for number in (spec, *tickets):
            self.github.add(repo, make_issue(number, labels=(label,)))
        self.github.link(repo, spec, *tickets)

    def log(self, repo: str, issue: int, recording: str, lines: int | None = None) -> Path:
        """A recorded log, or its first `lines` lines, where the pipeline would write it."""
        folder = self.runs / repo.replace("/", "--")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"issue-{issue}-20261212-100000.log"
        recorded = (RECORDED / f"{recording}.log").read_bytes().splitlines(keepends=True)
        path.write_bytes(b"".join(recorded[:lines]))
        return path


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    page = Page(tmp_path)
    yield page
    page.server.close()


def cards(column: list[dict[str, Any]]) -> list[tuple[str, int]]:
    return [(card["repo"], card["number"]) for card in column]


def kinds(column: list[dict[str, Any]]) -> list[tuple[str, str, int]]:
    return [(card["kind"], card["repo"], card["number"]) for card in column]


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


def test_a_spec_is_queued_without_cards_for_its_tickets(page: Page):
    page.github.add(DEMO, make_issue(1))
    page.github.add(DEMO, make_issue(2))
    page.github.add(DEMO, make_issue(3, labels=()))
    page.github.link(DEMO, 1, 2, 3)

    assert cards(page.column("queued")) == [(DEMO, 1)]


def test_a_spec_with_a_stranger_on_a_ticket_names_the_ticket_and_author(page: Page):
    page.github.add(DEMO, make_issue(1))
    page.github.add(DEMO, make_issue(2, labels=(), author="stranger"))
    page.github.link(DEMO, 1, 2)

    [card] = page.column("queued")

    assert card["note"] == "skipped: stranger (ticket #2) is not on the allowlist"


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

    def run_task(repo: str, task: Task) -> Outcome:
        released.wait(timeout=10)
        return Outcome(repo, task.issue, "done", "ok", tmp_path / "log")

    watcher = Watcher(
        config, page.github, FakeWorkspace(tmp_path), FakeAgent(), run_task, FakeNotifier(),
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


def test_needs_you_lists_release_prs_then_failed_runs_prs_then_needs_info_issues(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("needs-info",)))
    page.github.add(DEMO, make_issue(2, labels=("agent-failed",)))
    page.github.add(DEMO, make_issue(3, labels=("agent-done",)))
    failed = page.open_issue_pr(DEMO, 2, created_at="2026-01-01T00:00:00Z")
    release = page.open_release(DEMO, closes=1, created_at="2026-03-01T00:00:00Z")

    assert kinds(page.column("needs_you")) == [
        ("pull_request", DEMO, release.number),
        ("pull_request", DEMO, failed.number),
        ("issue", DEMO, 1),
    ]


def test_the_release_pr_closing_the_most_issues_comes_first_across_repos(page: Page):
    small = page.open_release(DEMO, closes=1, created_at="2026-01-01T00:00:00Z")
    large = page.open_release(OTHER, closes=3, created_at="2026-03-01T00:00:00Z")

    assert cards(page.column("needs_you")) == [(OTHER, large.number), (DEMO, small.number)]


def test_release_prs_closing_equally_many_issues_are_listed_oldest_first(page: Page):
    newer = page.open_release(DEMO, closes=2, created_at="2026-03-01T00:00:00Z")
    older = page.open_release(OTHER, closes=2, created_at="2026-01-01T00:00:00Z")

    assert cards(page.column("needs_you")) == [(OTHER, older.number), (DEMO, newer.number)]


def test_an_issue_closed_twice_in_a_release_body_counts_once(page: Page):
    twice = page.open_release(DEMO, closes=1, created_at="2026-01-01T00:00:00Z")
    twice.body += "- Closes #50: something\n"
    two = page.open_release(OTHER, closes=2, created_at="2026-03-01T00:00:00Z")

    assert cards(page.column("needs_you")) == [(OTHER, two.number), (DEMO, twice.number)]


def test_the_needs_you_groups_hold_their_order_across_repos(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("needs-info",)))
    page.github.add(OTHER, make_issue(2, labels=("agent-failed",)))
    page.github.add(DEMO, make_issue(4, labels=("agent-failed",)))
    page.github.add(OTHER, make_issue(3, labels=("needs-info",)))
    late = page.open_issue_pr(DEMO, 4, created_at="2026-02-02T00:00:00Z")
    early = page.open_issue_pr(OTHER, 2, created_at="2026-02-01T00:00:00Z")
    release = page.open_release(OTHER, closes=0, created_at="2026-05-01T00:00:00Z")

    assert kinds(page.column("needs_you")) == [
        ("pull_request", OTHER, release.number),
        ("pull_request", OTHER, early.number),
        ("pull_request", DEMO, late.number),
        ("issue", DEMO, 1),
        ("issue", OTHER, 3),
    ]


def test_only_open_prs_of_open_failed_issues_need_you(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("agent-failed",)))
    page.github.add(DEMO, make_issue(2, labels=("agent-failed",), state="closed"))
    page.github.add(DEMO, make_issue(3, labels=("agent-failed",)))
    page.github.add(DEMO, make_issue(4, labels=("agent-failed",)))
    page.open_issue_pr(DEMO, 2)
    page.open_issue_pr(DEMO, 3).state = "closed"
    kept = page.open_issue_pr(DEMO, 4)
    page.open_pr(DEMO, "someone-elses-branch", "develop", "Unrelated", "", "2026-01-01T00:00:00Z")

    board = page.refreshed()

    assert cards(board["columns"]["needs_you"]) == [(DEMO, kept.number)]
    assert all(cards(board["columns"][name]) == [] for name in ("queued", "working", "done"))


def test_a_pull_request_card_carries_its_title_and_links_to_the_pull_request(page: Page):
    page.github.add(DEMO, make_issue(2, "Add CSV export", labels=("agent-failed",)))
    failed = page.open_issue_pr(DEMO, 2)
    release = page.open_release(DEMO, closes=2, created_at="2026-03-01T00:00:00Z")

    first, second = page.column("needs_you")

    assert (first["title"], first["url"], first["pr_url"]) == ("Release", release.url, release.url)
    assert first["note"] == "release with 2 issues"
    assert (second["title"], second["url"]) == ("Add CSV export (#2)", failed.url)
    assert second["pr_url"] == failed.url == f"https://github.com/dk2la/demo/pull/{failed.number}"
    assert second["note"] == "left open by the failed run of #2"


def test_failed_runs_prs_opened_at_the_same_moment_are_ordered_by_number(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("agent-failed",)))
    page.github.add(OTHER, make_issue(2, labels=("agent-failed",)))
    page.open_release(OTHER, closes=0, created_at="2026-01-01T00:00:00Z").state = "closed"
    second = page.open_issue_pr(DEMO, 1)
    first = page.open_issue_pr(OTHER, 2)
    first.number, second.number = 200, 201

    assert cards(page.column("needs_you")) == [(OTHER, 200), (DEMO, 201)]


def test_a_retitled_issue_keeps_the_pull_request_of_its_branch(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("agent-failed",)))
    page.github.add(DEMO, make_issue(2, labels=("agent-in-progress",)))
    page.github.add(DEMO, make_issue(12, labels=("agent-in-progress",)))
    failed, working = page.open_issue_pr(DEMO, 1), page.open_issue_pr(DEMO, 2)
    for number in (1, 2):
        issue = page.github.issues[(DEMO, number)]
        page.github.add(DEMO, replace(issue, title="Export as spreadsheet"))

    board = page.refreshed()

    assert cards(board["columns"]["needs_you"]) == [(DEMO, failed.number)]
    links = {card["number"]: card["pr_url"] for card in board["columns"]["working"]}
    assert links == {2: working.url, 12: None}


def test_an_issue_waiting_again_after_a_failed_run_links_to_its_pull_request(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("needs-info",)))
    page.github.add(DEMO, make_issue(2, labels=("ready-for-agent",)))
    asked, queued = page.open_issue_pr(DEMO, 1), page.open_issue_pr(DEMO, 2)

    board = page.refreshed()

    [question] = board["columns"]["needs_you"]
    assert (question["kind"], question["number"], question["pr_url"]) == ("issue", 1, asked.url)
    assert board["columns"]["queued"][0]["pr_url"] == queued.url


def test_a_needs_info_card_is_an_issue_card_without_a_pull_request(page: Page):
    page.github.add(DEMO, make_issue(1, "Which format?", labels=("needs-info",)))

    [card] = page.column("needs_you")

    assert (card["kind"], card["title"]) == ("issue", "Which format?")
    assert card["url"] == "https://github.com/dk2la/demo/issues/1"
    assert card["pr_url"] is None


def test_done_shows_open_done_issues_until_they_close(page: Page):
    page.github.add(DEMO, make_issue(3, labels=("agent-done",)))
    page.github.add(OTHER, make_issue(2, labels=("agent-done",)))
    page.github.add(DEMO, make_issue(1, labels=("agent-done",), state="closed"))

    assert kinds(page.column("done")) == [("issue", OTHER, 2), ("issue", DEMO, 3)]

    page.github.add(OTHER, replace(page.github.issues[(OTHER, 2)], state="closed"))

    assert cards(page.column("done")) == [(DEMO, 3)]


def test_a_done_card_links_to_the_release_pr_that_carries_it(page: Page):
    page.github.add(DEMO, make_issue(50, labels=("agent-done",)))
    page.github.add(DEMO, make_issue(60, labels=("agent-done",)))
    page.github.add(OTHER, make_issue(50, labels=("agent-done",)))
    release = page.open_release(DEMO, closes=1, created_at="2026-03-01T00:00:00Z")

    done = {(card["repo"], card["number"]): card["pr_url"] for card in page.column("done")}

    assert done == {(DEMO, 50): release.url, (DEMO, 60): None, (OTHER, 50): None}


def test_a_working_card_links_to_its_open_pull_request_once_it_has_one(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("agent-in-progress",)))
    page.github.add(DEMO, make_issue(2, labels=("agent-in-progress",)))
    pr = page.open_issue_pr(DEMO, 2)

    first, second = page.column("working")

    assert (first["kind"], first["pr_url"]) == ("issue", None)
    assert (second["url"], second["pr_url"]) == ("https://github.com/dk2la/demo/issues/2", pr.url)


def test_an_unreachable_repo_keeps_its_needs_you_and_done_cards(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("needs-info",)))
    page.github.add(DEMO, make_issue(2, labels=("agent-done",)))
    release = page.open_release(DEMO, closes=1, created_at="2026-03-01T00:00:00Z")
    page.refreshed()

    page.github.fail_on = {"find_pr"}
    release.state = "merged"
    page.github.add(DEMO, replace(page.github.issues[(DEMO, 2)], state="closed"))
    board = page.refreshed()

    assert reachable(board)[DEMO] is False
    assert cards(board["columns"]["needs_you"]) == [(DEMO, release.number), (DEMO, 1)]
    assert cards(board["columns"]["done"]) == [(DEMO, 2)]


def spec_cards(column: list[dict[str, Any]]) -> list[tuple[int, int | None, int | None]]:
    return [(card["number"], card["tickets"], card["merged"]) for card in column]


@pytest.mark.parametrize(
    "label", ["ready-for-agent", "agent-in-progress", "needs-info", "agent-done"]
)
def test_a_spec_is_one_card_with_its_ticket_count_in_every_column(page: Page, label: str):
    page.spec(DEMO, label, 6, 7, 8, 9, 10)
    page.github.add(DEMO, make_issue(11, labels=(label,)))
    column = {"ready-for-agent": "queued", "agent-in-progress": "working",
              "needs-info": "needs_you", "agent-done": "done"}[label]  # fmt: skip

    board = page.refreshed()

    assert spec_cards(board["columns"][column]) == [(6, 4, None), (11, None, None)]
    assert all(cards(board["columns"][name]) == [] for name in COLUMNS if name != column)


def test_a_working_spec_shows_how_many_tickets_have_landed_as_they_land(page: Page):
    page.spec(DEMO, "agent-in-progress", 6, 7, 8, 9, 10)
    page.log(DEMO, 6, "spec-run", lines=600)
    assert spec_cards(page.column("working")) == [(6, 4, 1)]

    page.log(DEMO, 6, "spec-run", lines=700)
    assert spec_cards(page.column("working")) == [(6, 4, 2)]

    page.log(DEMO, 6, "spec-run")
    assert spec_cards(page.column("working")) == [(6, 4, 4)]


def test_the_sessions_last_report_of_what_is_merged_wins_over_the_merges_before_it(page: Page):
    page.spec(DEMO, "agent-done", 6, 7, 8, 9, 10)
    log = page.log(DEMO, 6, "spec-run")
    # The session's final answer: #10 did not land after all.
    final = log.read_text().replace('"number":10,"merged":true', '"number":10,"merged":false')
    log.write_text(final)

    assert spec_cards(page.column("done")) == [(6, 4, 3)]


def test_merges_after_an_early_answer_still_count(page: Page):
    page.spec(DEMO, "agent-in-progress", 6, 7, 8, 9, 10)
    page.log(DEMO, 6, "spec-run-early-result")

    assert spec_cards(page.column("working")) == [(6, 4, 4)]


def test_a_log_with_no_merges_in_it_shows_none_landed(page: Page):
    page.spec(DEMO, "agent-in-progress", 6, 7, 8)
    page.log(DEMO, 6, "parallel-background")

    assert spec_cards(page.column("working")) == [(6, 2, 0)]


def test_a_failed_specs_pull_request_carries_its_progress(page: Page):
    page.spec(DEMO, "agent-failed", 6, 7, 8, 9, 10)
    page.log(DEMO, 6, "spec-run", lines=700)
    head, created = "spec/6-more-text-helpers", "2026-02-01T00:00:00Z"
    pr = page.open_pr(DEMO, head, "develop", "Spec (#6)", "", created)

    board = page.refreshed()

    [card] = board["columns"]["needs_you"]
    assert (card["kind"], card["number"], card["tickets"], card["merged"]) == (
        "pull_request", pr.number, 4, 2,
    )  # fmt: skip
    assert card["note"] == "left open by the failed run of #6"


def test_a_failed_spec_without_a_pull_request_is_one_card_with_its_progress(page: Page):
    page.spec(DEMO, "agent-failed", 6, 7, 8, 9, 10)
    page.log(DEMO, 6, "spec-run", lines=700)
    page.github.add(DEMO, make_issue(2, labels=("needs-info",)))
    release = page.open_release(DEMO, 1, "2026-01-01T00:00:00Z")

    board = page.refreshed()

    assert kinds(board["columns"]["needs_you"]) == [
        ("pull_request", DEMO, release.number), ("issue", DEMO, 6), ("issue", DEMO, 2),
    ]  # fmt: skip
    card = board["columns"]["needs_you"][1]
    assert (card["tickets"], card["merged"], card["pr_url"]) == (4, 2, None)
    assert card["note"] == "the run of #6 failed"
    assert all(cards(board["columns"][name]) == [] for name in ("queued", "working", "done"))


def test_a_single_issue_card_has_no_ticket_count(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("agent-in-progress",)))
    page.log(DEMO, 1, "implement-review")

    [card] = page.column("working")

    assert (card["tickets"], card["merged"]) == (None, None)


# What `claude -p /usage` answers, trimmed.
USAGE_TEXT = """Current session: 33% used · resets 3:20am (UTC)
Current week (all models): 92% used · resets Dec 21 at 1am (UTC)

What's contributing to your usage?
"""
NOW = datetime(2026, 12, 15, 23, 50, tzinfo=UTC).timestamp()


def test_a_watcher_pass_puts_the_limits_it_read_on_the_board(page: Page, tmp_path: Path):
    def fake_claude() -> str:  # the `/usage` answer, without running Claude
        return USAGE_TEXT

    reader = UsageReader(page.runs, usage=fake_claude, clock=lambda: NOW)
    config = Config(repos=[DEMO, OTHER])
    board = Board(config, page.github, lambda: watcher.limits, page.runs)
    watcher = Watcher(
        config, page.github, FakeWorkspace(tmp_path), FakeAgent(),
        lambda repo, task: Outcome(repo, task.issue, "done", "ok", tmp_path / "log"),
        FakeNotifier(), on_pass_end=board.refresh, read_limits=reader.read,
    )  # fmt: skip

    watcher.poll()
    limits = board.snapshot()["limits"]

    assert limits["source"] == "/usage"
    assert limits["read_at"] == "2026-12-15T23:50:00Z"
    assert limits["windows"] == [
        {"name": "5h", "utilization": 33.0, "resets_at": "2026-12-16T03:20:00Z",
         "status": None, "level": "normal"},
        {"name": "week", "utilization": 92.0, "resets_at": "2026-12-21T01:00:00Z",
         "status": None, "level": "warning"},
    ]  # fmt: skip
    assert limits["level"] == "warning"
    assert limits["overage"] is None


def test_before_any_reading_the_limits_are_unknown(page: Page):
    for board in (page.read(), page.refreshed()):
        assert board["limits"] == {
            "source": "unknown", "read_at": None, "level": "normal", "windows": [], "overage": None,
        }  # fmt: skip


def test_limits_from_a_log_say_when_they_are_from_and_carry_the_overage(page: Page):
    page.limits = Limits(
        (LimitWindow("5h", 100.0, None, "allowed"), LimitWindow("week", 40.0, None, "rejected")),
        Overage("rejected", "out_of_credits", False, datetime(2026, 12, 12, 9, 0, tzinfo=UTC).timestamp()),
        datetime(2026, 12, 15, 21, 5, tzinfo=UTC).timestamp(),
        "log",
    )

    limits = page.refreshed()["limits"]

    assert (limits["source"], limits["read_at"]) == ("log", "2026-12-15T21:05:00Z")
    assert [window["level"] for window in limits["windows"]] == ["exhausted", "exhausted"]
    assert limits["level"] == "exhausted"
    # Overage has its own time: only a run log reports it, and maybe long before the windows.
    assert limits["overage"] == {
        "status": "rejected", "disabled_reason": "out_of_credits", "in_use": False,
        "source": "log", "read_at": "2026-12-12T09:00:00Z",
    }  # fmt: skip


def test_a_working_card_carries_its_main_sessions_context_fill(page: Page):
    page.github.add(DEMO, make_issue(17, labels=("agent-in-progress",)))
    page.log(DEMO, 17, "real-run-whole")

    [card] = page.column("working")

    # The fix session's last message, over the window its result reports.
    assert card["context"] == {"tokens": 58067, "context_window": 1_000_000, "fill": 0.058067}


def test_a_working_cards_context_fill_follows_its_log_as_it_grows(page: Page):
    page.github.add(DEMO, make_issue(17, labels=("agent-in-progress",)))
    page.log(DEMO, 17, "real-run-whole", lines=40)
    [early] = page.column("working")

    page.log(DEMO, 17, "real-run-whole")
    [late] = page.column("working")

    assert early["context"] != late["context"]
    assert late["context"] == {"tokens": 58067, "context_window": 1_000_000, "fill": 0.058067}


def test_a_working_cards_stage_and_context_fill_follow_its_log_between_refreshes(page: Page):
    """GitHub is asked once a pass, but a run moves on in seconds: a working card reads
    its run again whenever the page asks for the board."""
    page.github.add(DEMO, make_issue(17, labels=("agent-in-progress",)))
    page.log(DEMO, 17, "real-run-whole", lines=3)
    [early] = page.column("working")

    page.log(DEMO, 17, "real-run-whole")
    [late] = page.read()["columns"]["working"]

    assert (early["stage"], early["context"]) == ("implement", None)
    assert late["stage"] == "fix"
    assert late["context"] == {"tokens": 58067, "context_window": 1_000_000, "fill": 0.058067}


def test_a_working_card_without_a_run_has_no_context_fill(page: Page):
    page.github.add(DEMO, make_issue(1, labels=("agent-in-progress",)))

    [card] = page.column("working")

    assert card["context"] is None


def test_only_working_cards_carry_a_context_fill(page: Page):
    page.github.add(DEMO, make_issue(17, labels=("agent-done",)))
    page.log(DEMO, 17, "real-run-whole")

    [card] = page.column("done")

    assert card["run_id"] is not None and card["context"] is None
