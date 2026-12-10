from pathlib import Path

import pytest

from dstack.cli import add_repo_command, status_report
from dstack.config import Config, load_config

from .fakes import FakeGitHub, FakeWorkspace, make_issue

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
