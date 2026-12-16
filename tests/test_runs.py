"""Runs, read the way the page reads them: over HTTP, from a temporary runs folder."""

import json
import os
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from dstack.board import Board
from dstack.config import Config
from dstack.ui import UiServer
from dstack.workspace import branch_name

from .fakes import FakeGitHub, make_issue

DEMO, OTHER = "dk2la/demo", "dk2la/other"
RECORDED = Path(__file__).parent / "fixtures" / "logs"


class Page:
    """A served board and runs folder whose GitHub data and logs the test controls."""

    def __init__(self, folder: Path) -> None:
        self.github = FakeGitHub()
        self.runs = folder / "runs"
        self.runs.mkdir()
        self.board = Board(Config(repos=[DEMO, OTHER]), self.github, self.runs)
        self.server = UiServer(self.board, port=0, runs_dir=self.runs)
        self.server.start()

    def log(self, repo: str, issue: int, stamp: str, recording: str = "implement-review") -> str:
        """Put a recorded log where the pipeline would have written it; its run id."""
        folder = self.runs / repo.replace("/", "--")
        folder.mkdir(exist_ok=True)
        name = f"issue-{issue}-{stamp}.log"
        (folder / name).write_bytes((RECORDED / f"{recording}.log").read_bytes())
        return f"{folder.name}/{name}"

    def get(self, path: str) -> Any:
        with urllib.request.urlopen(self.server.url.rstrip("/") + path, timeout=5) as response:
            assert response.headers["Cache-Control"] == "no-store"
            return json.loads(response.read())

    def status(self, path: str) -> int:
        try:
            with urllib.request.urlopen(self.server.url.rstrip("/") + path, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as error:
            with error:
                return error.code

    def run(self, run_id: str) -> dict[str, Any]:
        return self.get("/api/runs/" + run_id)

    def cards(self, column: str) -> list[dict[str, Any]]:
        self.board.refresh()
        return self.get("/api/board")["columns"][column]


@pytest.fixture
def page(tmp_path: Path) -> Iterator[Page]:
    page = Page(tmp_path)
    yield page
    page.server.close()


SESSIONS = ("implement", "review", "fix")


def statuses(run: dict[str, Any]) -> dict[str, str]:
    """The statuses of the run's sessions."""
    return {stage["name"]: stage["status"] for stage in run["stages"] if stage["name"] in SESSIONS}


def after(run: dict[str, Any]) -> dict[str, str]:
    """The statuses of what follows the sessions."""
    return {stage["name"]: stage["status"] for stage in run["stages"] if stage["name"] not in SESSIONS}


def tool_lines(node: dict[str, Any]) -> list[str]:
    return [
        f"{step['tool']}: {step['target']}" if step["target"] else step["tool"]
        for step in node["steps"]
        if step["kind"] == "tool"
    ]


def test_a_run_is_returned_by_its_id_with_its_diagram(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000")

    run = page.run(run_id)

    assert run_id == "dk2la--demo/issue-7-20261212-100000.log"
    assert run["id"] == run_id
    assert statuses(run) == {"implement": "done", "review": "done", "fix": "skipped"}
    assert [node["label"] for node in run["nodes"] if node["kind"] == "skill"] == [
        "mattpocock-skills:tdd",
        "mattpocock-skills:code-review",
    ]
    assert {"from": "implement", "to": "implement-1"} in run["arrows"]


def test_a_run_lists_the_commands_of_each_node_in_order(page: Page):
    run = page.run(page.log(DEMO, 7, "20261212-100000", "implement-review-fix"))

    assert {node["id"]: tool_lines(node) for node in run["nodes"]} == {
        "implement": ["Bash: git status"],
        "implement-1": ["Read: /work/src/app.py"],
        "implement-2": ["StructuredOutput"],
        "implement-3": ["Bash: git diff develop"],
        "implement-4": ["Bash: gh issue view 7"],
        "review": [],
        "review-1": ["Bash: git diff"],
        "fix": ["Bash: uv run pytest"],
    }


def test_a_sub_agent_the_log_records_nothing_inside_has_no_commands(page: Page):
    run = page.run(page.log(DEMO, 7, "20261212-100000", "failed-agent"))

    agents = [node for node in run["nodes"] if node["kind"] == "agent"]
    assert [tool_lines(node) for node in agents] == [[], []]
    assert [arrow["from"] for arrow in run["arrows"]] == ["implement", "implement"]


def test_a_runs_repo_issue_and_start_time_come_from_its_log_file(page: Page):
    run = page.run(page.log(OTHER, 31, "20261130-235901"))

    assert run["repo"] == OTHER
    assert run["issue"] == 31
    started = datetime.fromisoformat(run["started_at"])
    assert started.utcoffset() is not None
    assert started.replace(tzinfo=None) == datetime(2026, 11, 30, 23, 59, 1)


def test_an_ended_run_says_how_it_ended_and_how_long_it_took(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000", "failed-session")
    last_written = datetime(2026, 12, 12, 10, 6, 52).timestamp()
    os.utime(page.runs / run_id, (last_written, last_written))

    run = page.run(run_id)

    assert run["outcome"] == "failed"
    assert run["live"] is False
    assert run["duration_seconds"] == 412


def test_a_run_that_asked_a_question_ended_as_needs_info(page: Page):
    assert page.run(page.log(DEMO, 7, "20261212-100000", "needs-info"))["outcome"] == "needs-info"


def test_a_damaged_log_still_gives_a_diagram(page: Page):
    run = page.run(page.log(DEMO, 7, "20261212-100000", "truncated"))

    assert statuses(run) == {"implement": "done", "review": "failed", "fix": "skipped"}


def test_an_empty_log_gives_a_diagram_with_no_work_in_it(page: Page):
    run = page.run(page.log(DEMO, 7, "20261212-100000", "empty"))

    assert run["outcome"] == "unknown"
    assert [node["kind"] for node in run["nodes"]] == ["session", "session", "session"]
    assert run["arrows"] == []


def test_an_unknown_run_is_not_found(page: Page):
    page.log(DEMO, 7, "20261212-100000")

    assert page.status("/api/runs/dk2la--demo/issue-7-20261212-100001.log") == 404
    assert page.status("/api/runs/dk2la--other/issue-7-20261212-100000.log") == 404
    assert page.status("/api/runs/") == 404
    assert page.status("/api/runs") == 404


def test_only_a_log_directly_inside_a_repo_folder_is_a_run(page: Page, tmp_path: Path):
    log = "issue-7-20261212-100000.log"
    recording = (RECORDED / "implement-only.log").read_bytes()
    page.log(DEMO, 7, "20261212-100000")
    folder = page.runs / "dk2la--demo"
    (tmp_path / log).write_bytes(recording)  # beside the runs folder
    (page.runs / log).write_bytes(recording)  # in the runs folder, in no repo folder
    (folder / "deeper").mkdir()
    (folder / "deeper" / log).write_bytes(recording)
    (folder / "notes.txt").write_text("not a log")
    (folder / "issue-8-20261212-100000.log").mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / log).write_bytes(recording)
    (page.runs / "linked").symlink_to(outside, target_is_directory=True)

    assert page.status(f"/api/runs/dk2la--demo/{log}") == 200
    for run_id in [
        log,
        f"../{log}",
        f"%2e%2e/{log}",
        f"./{log}",
        f"dk2la--demo/../{log}",
        f"dk2la--demo/../../{log}",
        f"dk2la--demo/..%2F..%2F{log}",
        f"dk2la--demo/deeper/{log}",
        f"dk2la--demo%2Fdeeper/{log}",
        f"dk2la--demo/deeper%2F{log}",
        f"dk2la--demo//{log}",
        f"/dk2la--demo/{log}",
        f"dk2la--demo/{log}/",
        f"dk2la--demo/{log}%00",
        "dk2la--demo/notes.txt",
        "dk2la--demo/issue-8-20261212-100000.log",
        "dk2la--demo/issue-7-99999999-999999.log",
        "dk2la--demo",
        f"linked/{log}",
        f"..%5Cdk2la--demo/{log}",
    ]:
        assert page.status("/api/runs/" + run_id) == 404, run_id


def test_a_card_carries_the_latest_run_of_its_issue(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-done",)))
    page.log(DEMO, 7, "20261211-090000", "failed-session")
    latest = page.log(DEMO, 7, "20261212-100000")
    page.log(DEMO, 70, "20261213-100000")
    page.log(OTHER, 7, "20261214-100000")

    [card] = page.cards("done")

    assert card["run_id"] == latest
    assert page.run(card["run_id"])["issue"] == 7


def test_a_card_whose_issue_has_no_log_has_no_run(page: Page):
    page.github.add(DEMO, make_issue(7))
    page.log(DEMO, 8, "20261212-100000")

    [card] = page.cards("queued")

    assert card["run_id"] is None


def test_the_pull_request_a_failed_run_left_open_carries_that_run(page: Page):
    issue = make_issue(7, labels=("agent-failed",))
    page.github.add(DEMO, issue)
    page.github.create_pr(DEMO, branch_name(7, issue.title), "develop", "Add CSV export", "")
    page.github.create_pr(DEMO, "develop", "master", "Release", "- Closes #7: x")
    run_id = page.log(DEMO, 7, "20261212-100000", "failed-session")

    release, left_open = page.cards("needs_you")

    assert release["run_id"] is None
    assert left_open["kind"] == "pull_request"
    assert left_open["run_id"] == run_id


def test_a_run_is_live_while_the_board_shows_its_issue_being_worked(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    run_id = page.log(DEMO, 7, "20261212-100000", "interrupted")
    page.board.refresh()

    run = page.run(run_id)

    assert run["live"] is True
    assert run["outcome"] == "running"
    assert run["duration_seconds"] is None
    assert statuses(run) == {"implement": "running", "review": "pending", "fix": "pending"}


def test_an_unfinished_stage_of_a_run_that_is_not_live_was_interrupted(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-failed",)))
    run_id = page.log(DEMO, 7, "20261212-100000", "interrupted")
    page.board.refresh()

    run = page.run(run_id)

    assert run["live"] is False
    assert statuses(run) == {"implement": "failed", "review": "skipped", "fix": "skipped"}


def test_an_earlier_attempt_is_not_live_while_the_issue_is_worked_again(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    earlier = page.log(DEMO, 7, "20261211-090000", "interrupted")
    page.log(DEMO, 7, "20261212-100000", "interrupted")
    page.board.refresh()

    assert page.run(earlier)["live"] is False


def test_a_server_without_a_runs_folder_finds_no_run(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000")
    server = UiServer(page.board, port=0)
    server.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(f"{server.url}api/runs/{run_id}", timeout=5)
        refused.value.close()
        assert refused.value.code == 404
    finally:
        server.close()


def test_a_log_that_grows_between_two_requests_returns_the_longer_diagram(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    recording = (RECORDED / "implement-review-fix.log").read_bytes()
    lines = recording.splitlines(keepends=True)
    run_id = page.log(DEMO, 7, "20261212-100000", "empty")
    log = page.runs / run_id
    page.board.refresh()
    seen = []

    for upto in (8, 20, len(lines)):
        log.write_bytes(b"".join(lines[:upto]))
        seen.append(page.run(run_id))

    assert len(seen[0]["nodes"]) < len(seen[1]["nodes"]) < len(seen[2]["nodes"])
    page.github.set_state(DEMO, 7, "agent-done")
    page.board.refresh()
    whole = page.log(DEMO, 8, "20261212-110000", "implement-review-fix")
    grown, at_once = page.run(run_id), page.run(whole)
    assert [grown[key] for key in ("outcome", "nodes", "arrows")] == [
        at_once[key] for key in ("outcome", "nodes", "arrows")
    ]
    assert grown["stages"][:3] == at_once["stages"][:3]  # issue 8 has no card: nothing after


def test_a_line_half_written_when_the_run_was_asked_for_is_read_once_it_is_whole(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    recording = (RECORDED / "interrupted.log").read_bytes()
    run_id = page.log(DEMO, 7, "20261212-100000", "empty")
    log = page.runs / run_id
    page.board.refresh()

    log.write_bytes(recording[:-40])
    before = page.run(run_id)
    log.write_bytes(recording)
    after = page.run(run_id)

    assert page.run(run_id) == after  # asking again reads nothing twice
    assert sum(len(tool_lines(node)) for node in after["nodes"]) == 1 + sum(
        len(tool_lines(node)) for node in before["nodes"]
    )


def test_a_log_that_was_replaced_by_a_shorter_one_is_read_from_its_start(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000", "implement-review-fix")
    assert statuses(page.run(run_id))["fix"] == "done"

    (page.runs / run_id).write_bytes((RECORDED / "implement-only.log").read_bytes())

    assert statuses(page.run(run_id)) == {"implement": "done", "review": "skipped", "fix": "skipped"}


def test_a_live_run_names_its_active_node_and_what_it_is_doing_now(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    run_id = page.log(DEMO, 7, "20261212-100000", "interrupted")
    page.board.refresh()

    run = page.run(run_id)

    active = next(node for node in run["nodes"] if node["id"] == run["active"]["node"])
    assert active["kind"] == "agent"
    assert run["active"]["command"] == tool_lines(active)[-1] == "Bash: ls"
    assert active["steps"][run["active"]["step"]]["current"] is True


def test_a_run_that_is_not_live_has_no_active_node(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-failed",)))
    run_id = page.log(DEMO, 7, "20261212-100000", "interrupted")
    page.board.refresh()

    assert page.run(run_id)["active"] is None


def test_a_working_card_carries_the_stage_its_run_has_got_to_and_when_it_started(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    recording = (RECORDED / "implement-review.log").read_bytes()
    run_id = page.log(DEMO, 7, "20261212-100000", "empty")
    (page.runs / run_id).write_bytes(b"".join(recording.splitlines(keepends=True)[:8]))

    [card] = page.cards("working")

    assert card["run_id"] == run_id
    assert card["stage"] == "implement"
    assert card["started_at"] == page.run(run_id)["started_at"]
    (page.runs / run_id).write_bytes(recording)
    assert page.cards("working")[0]["stage"] == "review"


def test_a_card_without_a_run_has_no_stage_and_no_start_time(page: Page):
    page.github.add(DEMO, make_issue(7))

    [card] = page.cards("queued")

    assert (card["run_id"], card["stage"], card["started_at"]) == (None, None, None)


def test_a_card_whose_run_log_holds_nothing_yet_has_no_stage(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    run_id = page.log(DEMO, 7, "20261212-100000", "empty")

    [card] = page.cards("working")

    assert (card["run_id"], card["stage"]) == (run_id, None)
    assert card["started_at"]


def test_a_finished_card_carries_the_last_stage_its_run_reached(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-done",)))
    page.log(DEMO, 7, "20261212-100000", "implement-review")

    assert page.cards("done")[0]["stage"] == "review"


def test_a_log_that_was_replaced_by_a_longer_one_is_read_from_its_start(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000", "implement-only")
    assert statuses(page.run(run_id))["review"] == "skipped"
    replacement = page.runs / "replacement"
    replacement.write_bytes((RECORDED / "implement-review-fix.log").read_bytes())

    os.replace(replacement, page.runs / run_id)

    whole = page.run(page.log(DEMO, 8, "20261212-100000", "implement-review-fix"))
    assert page.run(run_id)["nodes"] == whole["nodes"]


# ---- The whole run: what follows the sessions, from what the watcher knows. ----


def test_a_run_lists_every_stage_from_implement_to_the_release(page: Page):
    run = page.run(page.log(DEMO, 7, "20261212-100000"))

    assert [(stage["name"], stage["title"]) for stage in run["stages"]] == [
        ("implement", "implement"),
        ("review", "PR review"),
        ("fix", "fix"),
        ("push", "push + PR"),
        ("ci", "CI"),
        ("merge", "merge"),
        ("release", "release PR"),
    ]


def test_what_nothing_is_known_of_is_pending_while_live_and_skipped_once_ended(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    run_id = page.log(DEMO, 7, "20261212-100000", "interrupted")
    page.board.refresh()

    assert set(after(page.run(run_id)).values()) == {"pending"}
    page.github.set_state(DEMO, 7, "agent-failed")
    page.board.refresh()
    assert set(after(page.run(run_id)).values()) == {"skipped"}


def test_a_live_run_with_its_pull_request_open_and_its_sessions_ended_waits_for_ci(page: Page):
    issue = make_issue(7, labels=("agent-in-progress",))
    page.github.add(DEMO, issue)
    pr = page.github.create_pr(DEMO, branch_name(7, issue.title), "develop", "Add CSV export", "")
    run_id = page.log(DEMO, 7, "20261212-100000", "implement-review")
    page.board.refresh()

    run = page.run(run_id)

    assert after(run) == {"push": "done", "ci": "running", "merge": "pending", "release": "pending"}
    assert run["stages"][3]["url"] == pr.url


def test_a_done_issue_was_merged_and_waits_in_the_release_that_lists_it(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-done",)))
    release = page.github.create_pr(DEMO, "develop", "master", "Release", "- Closes #7: x")
    run_id = page.log(DEMO, 7, "20261212-100000")
    page.board.refresh()

    run = page.run(run_id)

    assert after(run) == {"push": "done", "ci": "done", "merge": "done", "release": "done"}
    assert run["stages"][-1]["url"] == release.url


def test_a_done_issue_no_release_lists_skips_the_release(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-done",)))
    run_id = page.log(DEMO, 7, "20261212-100000")
    page.board.refresh()

    assert after(page.run(run_id)) == {"push": "done", "ci": "done", "merge": "done", "release": "skipped"}


def test_a_failed_run_that_left_its_pull_request_open_pushed_and_knows_nothing_more(page: Page):
    issue = make_issue(7, labels=("agent-failed",))
    page.github.add(DEMO, issue)
    page.github.create_pr(DEMO, branch_name(7, issue.title), "develop", "Add CSV export", "")
    run_id = page.log(DEMO, 7, "20261212-100000", "implement-review")
    page.board.refresh()

    assert after(page.run(run_id)) == {"push": "done", "ci": "skipped", "merge": "skipped", "release": "skipped"}


def test_an_earlier_attempt_knows_nothing_of_the_issues_pull_request(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-done",)))
    earlier = page.log(DEMO, 7, "20261211-090000", "failed-session")
    page.log(DEMO, 7, "20261212-100000")
    page.board.refresh()

    assert set(after(page.run(earlier)).values()) == {"skipped"}


def test_a_run_carries_its_spend_and_the_api_equivalent_cost(page: Page):
    run = page.run(page.log(DEMO, 7, "20261212-100000", "spec-run"))

    assert run["cost_usd"] == pytest.approx(2.72504155)
    assert run["spend"]["steps"] == sum(node["spend"]["steps"] for node in run["nodes"])
    assert run["spend"]["output_tokens"] > 0


def test_a_working_card_carries_its_main_sessions_context_fill_as_the_log_grows(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    run_id = page.log(DEMO, 7, "20261212-100000", "empty")
    message = {
        "type": "assistant", "session_id": "s",
        "message": {"id": "m1", "content": [], "usage": {"input_tokens": 100_000}},
    }  # fmt: skip
    [card] = page.cards("working")
    assert card["context"] is None

    (page.runs / run_id).write_text(json.dumps(message) + "\n")

    [card] = page.get("/api/board")["columns"]["working"]
    assert card["context"] == {"tokens": 100_000, "window": 1_000_000, "percent": 10.0}
