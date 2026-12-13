"""History, read the way the page reads it: over HTTP, from a temporary runs folder."""

import json
import urllib.request
from typing import Any

from dstack.github import Issue
from dstack.ui import UiServer

from .fakes import make_issue
from .test_runs import DEMO, OTHER, Page, page

__all__ = ["page"]  # the fixture


def history(page: Page) -> list[dict[str, Any]]:
    page.board.refresh()
    return page.get("/api/history")["runs"]


def make_working(number: int) -> Issue:
    return make_issue(number, labels=("agent-in-progress",))


def test_history_lists_every_run_newest_first_across_repos(page: Page):
    oldest = page.log(DEMO, 7, "20261210-090000")
    newest = page.log(DEMO, 9, "20261212-100000")
    middle = page.log(OTHER, 3, "20261211-235959")

    assert [run["id"] for run in history(page)] == [newest, middle, oldest]


def test_a_history_entry_says_which_run_it_is_and_how_it_ended(page: Page):
    run_id = page.log(OTHER, 31, "20261130-235901")

    [entry] = history(page)

    assert entry == {
        "id": run_id,
        "repo": OTHER,
        "issue": 31,
        "started_at": page.run(run_id)["started_at"],
        "outcome": "done",
    }


def test_two_attempts_at_one_issue_are_two_entries(page: Page):
    first = page.log(DEMO, 7, "20261211-090000", "failed-session")
    second = page.log(DEMO, 7, "20261212-100000")

    runs = history(page)

    assert [(run["id"], run["issue"], run["outcome"]) for run in runs] == [
        (second, 7, "done"),
        (first, 7, "failed"),
    ]


def test_runs_of_issues_github_no_longer_shows_are_listed(page: Page):
    """A closed issue is on no column of the board; its runs are still history."""
    run_id = page.log(DEMO, 7, "20261212-100000")

    assert page.cards("done") == []
    assert [run["id"] for run in history(page)] == [run_id]


def test_history_says_how_each_run_ended(page: Page):
    page.github.add(DEMO, make_working(5))
    page.log(DEMO, 1, "20261212-100001", "implement-review-fix")
    page.log(DEMO, 2, "20261212-100002", "needs-info")
    page.log(DEMO, 3, "20261212-100003", "failed-session")
    page.log(DEMO, 4, "20261212-100004", "interrupted")
    page.log(DEMO, 5, "20261212-100005", "interrupted")
    page.log(DEMO, 6, "20261212-100006", "empty")

    assert {run["issue"]: run["outcome"] for run in history(page)} == {
        1: "done",
        2: "needs-info",
        3: "failed",
        4: "failed",  # cut off, and nothing is working on it
        5: "running",
        6: "unknown",
    }


def test_only_the_latest_attempt_of_an_issue_being_worked_is_running(page: Page):
    page.github.add(DEMO, make_working(7))
    page.log(DEMO, 7, "20261211-090000", "interrupted")
    page.log(DEMO, 7, "20261212-100000", "interrupted")

    assert [run["outcome"] for run in history(page)] == ["running", "failed"]


def test_only_log_files_directly_inside_a_repo_folder_are_history(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000")
    folder = page.runs / "dk2la--demo"
    (folder / "notes.txt").write_text("not a run")
    (folder / "issue-7-20269999-999999.log").write_text("not a date")
    (folder / "deeper").mkdir()
    (folder / "deeper" / "issue-8-20261212-100000.log").write_text("{}")
    (page.runs / "issue-9-20261212-100000.log").write_text("{}")

    assert [run["id"] for run in history(page)] == [run_id]


def test_history_stores_nothing(page: Page):
    page.log(DEMO, 7, "20261212-100000")
    before = sorted(path for path in page.runs.rglob("*"))

    history(page)

    assert sorted(path for path in page.runs.rglob("*")) == before


def test_history_is_empty_before_any_run(page: Page):
    assert history(page) == []


def test_a_damaged_log_is_still_listed(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000", "noisy")

    assert [run["id"] for run in history(page)] == [run_id]


def test_a_server_without_a_runs_folder_has_an_empty_history(page: Page):
    page.log(DEMO, 7, "20261212-100000")
    server = UiServer(page.board, port=0)
    server.start()
    try:
        with urllib.request.urlopen(f"{server.url}api/history", timeout=5) as response:
            assert json.loads(response.read()) == {"runs": []}
    finally:
        server.close()


def test_a_log_named_for_a_date_no_clock_can_place_does_not_cost_the_others_their_entries(
    page: Page,
):
    run_id = page.log(DEMO, 7, "20261212-100000")
    page.log(DEMO, 8, "00010101-000000")
    page.log(DEMO, 9, "99991231-235959")

    assert run_id in [run["id"] for run in history(page)]
