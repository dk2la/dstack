import json
import socket
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dstack.board import Board
from dstack.cli import add_repo_command, parse_args, run_watch, status_report
from dstack.config import Config, load_config
from dstack.usage import UNKNOWN, LimitWindow, Limits

from dstack.watcher import watcher_lock

from .fakes import FakeGitHub, FakeNotifier, FakeWorkspace, make_issue

DEMO = "dk2la/demo"


class SetupGitHub(FakeGitHub):
    def __init__(self) -> None:
        super().__init__()
        self.default = "master"
        self.branches = {"master"}
        self.created_labels = ["ready-for-agent"]
        self.protected: list[str] = []
        self.refusal: str | None = None

    def default_branch(self, repo: str) -> str:
        return self.default

    def ensure_labels(self, repo: str) -> list[str]:
        return self.created_labels

    def branch_exists(self, repo: str, branch: str) -> bool:
        return branch in self.branches

    def create_branch(self, repo: str, branch: str, from_branch: str) -> None:
        assert from_branch in self.branches
        self.branches.add(branch)

    def protect_branch(self, repo: str, branch: str) -> str | None:
        if self.refusal is None:
            self.protected.append(branch)
        return self.refusal


class Cloner(FakeWorkspace):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.cloned: list[str] = []

    def ensure_clone(self, repo: str) -> Path:
        self.cloned.append(repo)
        return self.root / repo


def add(tmp_path: Path, github: SetupGitHub, repo: str = DEMO):
    lines: list[str] = []
    workspace = Cloner(tmp_path / "home")
    path = tmp_path / "dstack.toml"
    code = add_repo_command(repo, path, github, workspace, lines.append)
    return code, lines, workspace, path


def test_add_sets_the_repo_up_and_registers_it(tmp_path: Path):
    github = SetupGitHub()

    code, lines, workspace, path = add(tmp_path, github)

    assert code == 0
    assert workspace.cloned == [DEMO]
    assert "develop" in github.branches
    assert github.protected == ["master"]
    assert load_config(path).repos == [DEMO]


def test_add_warns_when_github_refuses_branch_protection(tmp_path: Path):
    github = SetupGitHub()
    github.refusal = "Upgrade to GitHub Pro (HTTP 403)"

    code, lines, _, path = add(tmp_path, github)

    assert code == 0
    assert load_config(path).repos == [DEMO]
    assert any("warning" in line.lower() and "HTTP 403" in line for line in lines)


def test_add_warns_when_the_repo_has_no_release_branch(tmp_path: Path):
    github = SetupGitHub()
    github.default = "main"
    github.branches = {"main"}

    code, lines, _, _ = add(tmp_path, github)

    assert code == 0
    assert github.protected == []
    assert "develop" in github.branches
    assert any("warning" in line.lower() and "master" in line for line in lines)


def test_add_rejects_a_malformed_repo_name(tmp_path: Path):
    code, lines, workspace, path = add(tmp_path, SetupGitHub(), "not a repo")

    assert code != 0
    assert workspace.cloned == []
    assert not path.exists()


def test_add_twice_is_harmless(tmp_path: Path):
    github = SetupGitHub()
    add(tmp_path, github)

    code, _, _, path = add(tmp_path, github)

    assert code == 0
    assert load_config(path).repos == [DEMO]


def test_status_shows_queue_running_and_recent_results():
    github = FakeGitHub(
        make_issue(1, "First in line"),
        make_issue(2, "Waiting on another", body="Blocked by #9"),
        make_issue(3, "From a stranger", author="stranger"),
        make_issue(4, "Being worked on", labels=("agent-in-progress",)),
        make_issue(5, "Finished", labels=("agent-done",), updated_at="2026-02-02T00:00:00Z"),
        make_issue(6, "Broke", labels=("agent-failed",), updated_at="2026-02-03T00:00:00Z"),
    )

    report = status_report(Config(repos=[DEMO]), github)

    queue, running, recent = (
        report.split("Running")[0],
        report.split("Running")[1].split("Recent")[0],
        report.split("Recent")[1],
    )
    assert "#1 First in line" in queue
    assert "#2 Waiting on another" in queue and "blocked by #9" in queue
    assert "#3 From a stranger" in queue and "not on the allowlist" in queue
    assert "#4 Being worked on" in running
    assert recent.index("#6 Broke") < recent.index("#5 Finished")
    assert "agent-failed" in recent


def test_status_shows_a_spec_with_its_ticket_count_and_not_its_tickets():
    github = FakeGitHub(
        make_issue(1, "Spec runs"),
        make_issue(2, "First ticket"),
        make_issue(3, "Second ticket", labels=(), author="stranger"),
    )
    github.link(DEMO, 1, 2, 3)

    report = status_report(Config(repos=[DEMO]), github)

    queue = report.split("Running")[0]
    assert "#1 Spec runs  [spec, 2 tickets]" in queue
    assert "stranger (ticket #3) is not on the allowlist" in queue
    assert "#2 First ticket" not in queue


def test_status_with_no_repos_says_how_to_add_one():
    assert "dstack add" in status_report(Config(), FakeGitHub())


def test_status_reports_an_unreachable_repo_without_failing():
    github = FakeGitHub()
    github.down = True

    report = status_report(Config(repos=[DEMO]), github)

    assert DEMO in report
    assert "unreachable" in report


def test_missing_tools_are_named_for_the_command_that_needs_them():
    from dstack.cli import missing_tools

    def nothing_installed(_: str) -> None:
        return None

    def only_git_and_gh(name: str) -> str | None:
        return name if name in ("git", "gh") else None

    assert len(missing_tools("status", nothing_installed)) == 2
    assert missing_tools("status", only_git_and_gh) == []
    assert "claude" in missing_tools("watch", only_git_and_gh)[0]


@pytest.mark.parametrize("argv", [["--help"], ["watch", "--help"]])
def test_help_is_available(argv: list[str], capsys: pytest.CaptureFixture[str]):
    from dstack.cli import main

    with pytest.raises(SystemExit) as exit_info:
        main(argv)

    assert exit_info.value.code == 0
    assert "watch" in capsys.readouterr().out


# -- watch --ui ------------------------------------------------------------


class StubWatcher:
    """Stands in for the watcher: records that it ran and what it saw meanwhile."""

    def __init__(self, during: Callable[[], Any] | None = None) -> None:
        self.runs: list[bool] = []
        self.during = during
        self.seen: Any = None

    def run(self, once: bool = False) -> None:
        self.runs.append(once)
        if self.during:
            self.seen = self.during()


def empty_board() -> Board:
    return Board(Config(repos=[DEMO]), FakeGitHub(), lambda: UNKNOWN)


def page_url(notifier: FakeNotifier) -> str:
    return next(line.split("page: ")[1] for line in notifier.lines if "page: " in line)


def is_listening(url: str) -> bool:
    try:
        urllib.request.urlopen(url, timeout=2).close()
    except OSError:
        return False
    return True


def test_watch_parses_ui_and_port():
    assert parse_args(["watch"]).ui_port is None
    assert parse_args(["watch", "--ui"]).ui_port == 4747
    assert parse_args(["watch", "--once", "--ui", "--port", "5005"]).ui_port == 5005


def test_port_without_ui_is_a_usage_error(capsys: pytest.CaptureFixture[str]):
    with pytest.raises(SystemExit) as exit_info:
        parse_args(["watch", "--port", "5005"])

    assert exit_info.value.code == 2
    assert "--ui" in capsys.readouterr().err


@pytest.mark.parametrize("once", [True, False])
def test_watch_with_ui_serves_the_page_while_the_watcher_runs(tmp_path: Path, once: bool):
    notifier = FakeNotifier()
    opened: list[str] = []

    def read_board() -> Any:
        deadline = time.monotonic() + 5
        while not opened and time.monotonic() < deadline:  # the browser opens on its own thread
            time.sleep(0.01)
        with urllib.request.urlopen(page_url(notifier) + "api/board", timeout=5) as response:
            return json.loads(response.read())

    watcher = StubWatcher(during=read_board)

    code = run_watch(
        Config(repos=[DEMO]), watcher, notifier, tmp_path,
        once=once, ui_port=0, board=empty_board(), open_browser=opened.append,
    )  # fmt: skip

    assert code == 0
    assert watcher.runs == [once]
    assert [repo["name"] for repo in watcher.seen["repos"]] == [DEMO]
    assert opened == [page_url(notifier)]
    assert not is_listening(page_url(notifier))


def test_a_browser_that_will_not_open_is_not_an_error(tmp_path: Path):
    def no_browser(url: str) -> None:
        raise RuntimeError("no display")

    notifier, watcher = FakeNotifier(), StubWatcher()

    code = run_watch(
        Config(repos=[DEMO]), watcher, notifier, tmp_path,
        ui_port=0, board=empty_board(), open_browser=no_browser,
    )

    assert code == 0
    assert watcher.runs == [False]
    assert page_url(notifier).startswith("http://localhost:")


def test_the_page_stops_when_the_watcher_is_interrupted(tmp_path: Path):
    def interrupt() -> None:
        raise KeyboardInterrupt

    notifier = FakeNotifier()

    with pytest.raises(KeyboardInterrupt):
        run_watch(
            Config(repos=[DEMO]), StubWatcher(during=interrupt), notifier, tmp_path,
            ui_port=0, board=empty_board(), open_browser=lambda url: None,
        )  # fmt: skip

    assert not is_listening(page_url(notifier))


def test_a_taken_port_stops_the_command_before_the_watcher_starts(tmp_path: Path):
    notifier, watcher = FakeNotifier(), StubWatcher()
    opened: list[str] = []
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]

        code = run_watch(
            Config(repos=[DEMO]), watcher, notifier, tmp_path,
            ui_port=port, board=empty_board(), open_browser=opened.append,
        )  # fmt: skip

    assert code == 1
    assert str(port) in notifier.lines[-1] and "--port" in notifier.lines[-1]
    assert watcher.runs == []
    assert opened == []
    assert not (tmp_path / "watch.lock").exists()


def test_the_page_does_not_outlive_a_watcher_that_could_not_take_the_lock(tmp_path: Path):
    notifier, watcher = FakeNotifier(), StubWatcher()
    opened: list[str] = []
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]

    with watcher_lock(tmp_path / "watch.lock"):
        code = run_watch(
            Config(repos=[DEMO]), watcher, notifier, tmp_path,
            ui_port=port, board=empty_board(), open_browser=opened.append,
        )  # fmt: skip

    assert code == 1
    assert watcher.runs == []
    assert opened == []
    with socket.socket() as again:  # the page's port was given back
        again.bind(("127.0.0.1", port))


def test_watch_without_ui_starts_no_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def no_server(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a server was started without --ui")

    monkeypatch.setattr("dstack.cli.UiServer", no_server)
    notifier, watcher = FakeNotifier(), StubWatcher()
    opened: list[str] = []

    code = run_watch(Config(repos=[DEMO]), watcher, notifier, tmp_path, open_browser=opened.append)

    assert code == 0
    assert watcher.runs == [False]
    assert opened == []
    assert notifier.lines == [f"watching {DEMO} (every 60s)"]


def test_status_says_the_watcher_is_paused_and_until_when(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    pause_file = tmp_path / "paused-until"
    pause_file.write_text("1800003600\n")

    report = status_report(
        Config(repos=[DEMO]), FakeGitHub(), pause_file=pause_file, clock=lambda: 1800000000
    )

    assert "paused until 2027-01-15 09:00 UTC" in report
    assert "usage limit" in report


def test_status_says_nothing_of_a_pause_that_has_ended(tmp_path: Path):
    pause_file = tmp_path / "paused-until"
    pause_file.write_text("1800003600\n")

    report = status_report(
        Config(repos=[DEMO]), FakeGitHub(), pause_file=pause_file, clock=lambda: 1800003600
    )

    assert "paused" not in report


def test_status_opens_with_the_claude_limits_line():
    limits = Limits(
        (LimitWindow("5h", 33, 1800000000 + 3600, "allowed"),), None, 1800000000, "/usage"
    )

    report = status_report(
        Config(repos=[DEMO]), FakeGitHub(), clock=lambda: 1800000000, limits=limits
    )

    first, blank, repo = report.splitlines()[:3]
    assert first.startswith("Claude limits: 5h 33% (resets ")
    assert (blank, repo) == ("", DEMO)


def test_status_says_the_limits_are_unknown_when_there_is_no_data():
    for config in (Config(repos=[DEMO]), Config()):
        report = status_report(config, FakeGitHub(), limits=UNKNOWN)

        assert report.splitlines()[0] == "Claude limits unknown"
