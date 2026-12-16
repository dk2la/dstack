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
from dstack.usage import UNKNOWN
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
        self.board = Board(Config(repos=[DEMO, OTHER]), self.github, lambda: UNKNOWN, self.runs)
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


def statuses(run: dict[str, Any]) -> dict[str, str]:
    """The statuses of the agent's sessions' stages."""
    return {stage["name"]: stage["status"] for stage in run["stages"][:3]}


def after_agent(run: dict[str, Any]) -> list[str]:
    """The statuses of the stages that follow the sessions: push + PR, CI, merge, release PR."""
    return [stage["status"] for stage in run["stages"][3:]]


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
    assert {"from": "implement", "to": "implement-1"} in run["edges"]


def step_lines(node: dict[str, Any]) -> list[str]:
    """A node's steps, one line each: what the agent said, or the tool and its target."""
    return [
        step["text"] if step["type"] == "message" else " ".join(filter(None, (step["tool"], step["target"])))
        for step in node["steps"]
    ]


def test_a_run_lists_the_steps_of_each_node_in_order(page: Page):
    run = page.run(page.log(DEMO, 7, "20261212-100000", "implement-review-fix"))

    assert {node["id"]: step_lines(node) for node in run["nodes"]} == {
        "implement": ["Reading the issue.", "Bash git status"],
        "implement-1": ["Read /work/src/app.py"],
        "implement-2": ["StructuredOutput"],
        "implement-3": ["Bash git diff develop"],
        "implement-4": ["Bash gh issue view 7"],
        "review": [],
        "review-1": ["Bash git diff"],
        "fix": ["Bash uv run pytest"],
    }


def test_a_sub_agent_the_log_records_nothing_inside_has_no_steps(page: Page):
    run = page.run(page.log(DEMO, 7, "20261212-100000", "failed-agent"))

    agents = [node for node in run["nodes"] if node["kind"] == "agent"]
    assert [node["steps"] for node in agents] == [[], []]
    assert [edge["from"] for edge in run["edges"]] == ["implement", "implement"]


def test_a_run_carries_its_spend_and_its_main_sessions_context_fill(page: Page):
    run = page.run(page.log(DEMO, 17, "20261212-224353", "real-run-whole"))

    assert run["spend"]["cost_usd"] == pytest.approx(3.878229 + 2.3002896 + 1.416779)
    assert run["context"] == {"tokens": 58067, "context_window": 1_000_000, "fill": 0.058067}
    sessions = [node for node in run["nodes"] if node["kind"] == "session"]
    assert [node["spend"]["duration_ms"] for node in sessions] == [654307, 217003, 255950]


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
    assert run["edges"] == []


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
    assert [grown[key] for key in ("outcome", "stages", "nodes", "edges")] == [
        at_once[key] for key in ("outcome", "stages", "nodes", "edges")
    ]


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
    assert sum(len(node["steps"]) for node in after["nodes"]) == 1 + sum(
        len(node["steps"]) for node in before["nodes"]
    )


def test_a_log_that_was_replaced_by_a_shorter_one_is_read_from_its_start(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000", "implement-review-fix")
    assert statuses(page.run(run_id))["fix"] == "done"

    (page.runs / run_id).write_bytes((RECORDED / "implement-only.log").read_bytes())

    assert statuses(page.run(run_id)) == {"implement": "done", "review": "skipped", "fix": "skipped"}


def test_a_live_run_names_its_active_node_and_its_current_step(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    run_id = page.log(DEMO, 7, "20261212-100000", "interrupted")
    page.board.refresh()

    run = page.run(run_id)

    active = next(node for node in run["nodes"] if node["id"] == run["active"]["node"])
    assert active["kind"] == "agent"
    assert run["active"]["step"] == len(active["steps"]) - 1
    assert step_lines(active)[-1] == "Bash ls"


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


def test_a_working_cards_stage_is_the_pr_review_while_it_runs_after_the_pull_request_opened(page: Page):
    """The pipeline opens the pull request before the PR review, so the review is where a
    run has got to although push + PR is listed after it."""
    page.github.add(DEMO, make_issue(11, labels=("agent-in-progress",)))
    recording = (RECORDED / "real-run-merged.log").read_bytes().splitlines(keepends=True)
    review_at_work = next(i for i, line in enumerate(recording) if b"git rev-parse origin/develop" in line)
    run_id = page.log(DEMO, 11, "20261216-033251", "empty")
    (page.runs / run_id).write_bytes(b"".join(recording[: review_at_work + 1]))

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


# -- the whole path: what follows the agent's sessions --------------------------


def test_a_run_has_every_stage_of_the_whole_path_in_order(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000")

    run = page.run(run_id)

    assert [stage["title"] for stage in run["stages"]] == [
        "implement", "PR review", "fix", "push + PR", "CI", "merge", "release PR"
    ]  # fmt: skip


def test_what_follows_the_agent_is_pending_while_a_run_with_nothing_known_of_it_is_live(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    run_id = page.log(DEMO, 7, "20261212-100000", "interrupted")
    page.board.refresh()

    run = page.run(run_id)

    assert after_agent(run) == ["pending"] * 4


def test_what_follows_the_agent_is_skipped_once_a_run_with_nothing_known_of_it_has_ended(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000")

    run = page.run(run_id)

    assert after_agent(run) == ["skipped"] * 4


def after_the_sessions(page: Page, run_id: str, *steps: tuple[str, str, Any]) -> None:
    """Append what the pipeline writes into a run's log once the sessions are over."""
    with (page.runs / run_id).open("a") as log:
        for stage, status, url in steps:
            log.write(json.dumps({"type": "dstack", "stage": stage, "status": status, "url": url}) + "\n")


PR_URL = "https://github.com/dk2la/demo/pull/12"
RELEASE_URL = "https://github.com/dk2la/demo/pull/3"


def test_a_merged_run_shows_its_pr_ci_merge_and_release_done_with_their_pull_requests(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000")
    after_the_sessions(
        page, run_id,
        ("pr", "running", None), ("pr", "done", PR_URL),
        ("ci", "running", PR_URL), ("ci", "done", PR_URL),
        ("merge", "running", PR_URL), ("merge", "done", PR_URL),
        ("release", "running", None), ("release", "done", RELEASE_URL),
    )  # fmt: skip

    run = page.run(run_id)

    assert [(stage["status"], stage["url"]) for stage in run["stages"][3:]] == [
        ("done", PR_URL), ("done", PR_URL), ("done", PR_URL), ("done", RELEASE_URL)
    ]  # fmt: skip
    assert run["outcome"] == "done"


def test_a_live_run_waiting_for_ci_shows_ci_running_and_the_fix_it_never_needed_skipped(page: Page):
    page.github.add(DEMO, make_issue(7, labels=("agent-in-progress",)))
    run_id = page.log(DEMO, 7, "20261212-100000")
    after_the_sessions(page, run_id, ("pr", "done", PR_URL), ("ci", "running", PR_URL))
    page.board.refresh()

    run = page.run(run_id)

    assert statuses(run)["fix"] == "skipped"
    assert after_agent(run) == ["done", "running", "pending", "pending"]


def test_a_run_whose_ci_failed_failed_and_was_never_merged(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000")
    after_the_sessions(page, run_id, ("pr", "done", PR_URL), ("ci", "running", PR_URL), ("ci", "failed", PR_URL))

    run = page.run(run_id)

    assert after_agent(run) == ["done", "failed", "skipped", "skipped"]
    assert run["outcome"] == "failed"


def test_a_step_after_the_sessions_that_never_finished_in_an_ended_run_failed(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000")
    after_the_sessions(page, run_id, ("pr", "done", PR_URL), ("ci", "done", PR_URL), ("merge", "running", PR_URL))

    run = page.run(run_id)

    assert after_agent(run) == ["done", "done", "failed", "skipped"]
    assert run["outcome"] == "failed"


def test_a_step_the_log_cannot_read_is_left_out(page: Page):
    run_id = page.log(DEMO, 7, "20261212-100000")
    after_the_sessions(page, run_id, ("deploy", "done", None), ("pr", "exploded", None), ("pr", "done", 12))

    run = page.run(run_id)

    assert [(stage["status"], stage["url"]) for stage in run["stages"][3:]][0] == ("done", None)
