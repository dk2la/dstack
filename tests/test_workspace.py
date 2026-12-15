import subprocess
from pathlib import Path

import pytest

from dstack.workspace import Workspace, WorkspaceError, branch_issue, branch_name, spec_branch_name


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def commit(cwd: Path, filename: str, message: str) -> None:
    (cwd / filename).write_text(message)
    git(cwd, "add", "-A")
    git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", message)


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    """A bare 'GitHub' repo with master and develop."""
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-b", "master")
    commit(seed, "README.md", "first")
    git(seed, "branch", "develop")
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "--bare", str(seed), str(bare))
    return bare


@pytest.fixture
def workspace(tmp_path: Path, remote: Path) -> Workspace:
    def clone(repo: str, target: Path) -> None:
        git(tmp_path, "clone", str(remote), str(target))

    return Workspace(tmp_path / "home", clone=clone)


def test_branch_name_combines_issue_number_and_title_slug():
    assert branch_name(12, "Add CSV export (v2)!") == "issue-12-add-csv-export-v2"


def test_branch_name_survives_a_title_with_no_letters():
    assert branch_name(3, "???") == "issue-3"


def test_branch_name_keeps_long_titles_short():
    name = branch_name(1, "word " * 40)

    assert len(name) <= 50
    assert not name.endswith("-")


def test_worktree_starts_from_the_integration_branch(workspace: Workspace, remote: Path):
    worktree = workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")

    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == "issue-1-x"
    assert git(worktree, "rev-parse", "HEAD") == git(remote, "rev-parse", "develop")
    assert worktree.is_relative_to(workspace.home / "worktrees")
    assert workspace.commits_ahead(worktree, "develop") == 0


def test_worktree_sees_commits_pushed_to_develop_after_the_clone(
    workspace: Workspace, remote: Path, tmp_path: Path
):
    workspace.ensure_clone("dk2la/demo")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-b", "develop", str(remote), str(other))
    commit(other, "new.txt", "later work")
    git(other, "push", "origin", "develop")

    worktree = workspace.create_worktree("dk2la/demo", "issue-2-y", "develop")

    assert (worktree / "new.txt").exists()


def test_pushed_commits_reach_the_remote(workspace: Workspace, remote: Path):
    worktree = workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")
    commit(worktree, "feature.txt", "feature")

    assert workspace.commits_ahead(worktree, "develop") == 1
    workspace.push(worktree, "issue-1-x")

    assert git(remote, "log", "-1", "--format=%s", "issue-1-x") == "feature"


def test_a_retry_starts_fresh_and_replaces_the_branch_on_the_remote(
    workspace: Workspace, remote: Path
):
    first = workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")
    commit(first, "old.txt", "first attempt")
    workspace.push(first, "issue-1-x")
    workspace.remove_worktree("dk2la/demo", first, "issue-1-x")

    second = workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")
    assert not (second / "old.txt").exists()
    commit(second, "new.txt", "second attempt")
    workspace.push(second, "issue-1-x")

    assert git(remote, "log", "--format=%s", "develop..issue-1-x") == "second attempt"


def test_unpushed_commits_are_saved_where_a_retry_cannot_overwrite_them(workspace: Workspace):
    first = workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")
    commit(first, "feature.txt", "never pushed")
    workspace.remove_worktree("dk2la/demo", first, "issue-1-x", keep_branch=True)

    workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")

    clone = workspace.clone_path("dk2la/demo")
    assert git(clone, "log", "-1", "--format=%s", "unpushed/issue-1-x") == "never pushed"


def test_removing_a_worktree_deletes_it_and_its_local_branch(workspace: Workspace):
    worktree = workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")
    (worktree / "scratch.txt").write_text("uncommitted")

    workspace.remove_worktree("dk2la/demo", worktree, "issue-1-x")

    assert not worktree.exists()
    clone = workspace.clone_path("dk2la/demo")
    assert git(clone, "branch", "--list", "issue-1-x") == ""


def test_a_leftover_worktree_from_a_crash_does_not_block_a_new_run(workspace: Workspace):
    workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")

    again = workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")

    assert again.exists()


def test_refuses_to_push_anything_but_an_issue_branch(workspace: Workspace):
    worktree = workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")

    with pytest.raises(WorkspaceError, match="master"):
        workspace.push(worktree, "master")


def test_clear_worktrees_removes_everything_left_behind(workspace: Workspace):
    worktree = workspace.create_worktree("dk2la/demo", "issue-1-x", "develop")

    workspace.clear_worktrees()

    assert not worktree.exists()
    assert workspace.create_worktree("dk2la/demo", "issue-1-x", "develop").exists()


def test_a_spec_branch_is_named_from_the_parent_issue():
    assert spec_branch_name(6, "Spec: more text helpers") == "spec/6-spec-more-text-helpers"
    assert branch_issue("spec/6-spec-more-text-helpers") == 6


def test_a_spec_branch_starts_from_develop_and_is_pushed(workspace: Workspace, remote: Path):
    worktree, reused = workspace.open_spec_branch("dk2la/demo", "spec/6-helpers", "develop")
    assert not reused
    assert git(worktree, "rev-parse", "HEAD") == git(remote, "rev-parse", "develop")
    commit(worktree, "helpers.txt", "helpers")

    workspace.push(worktree, "spec/6-helpers")

    assert git(remote, "log", "-1", "--format=%s", "spec/6-helpers") == "helpers"
    workspace.remove_worktree("dk2la/demo", worktree, "spec/6-helpers")
    assert not worktree.exists()


def test_a_rerun_continues_on_the_remote_spec_branch(workspace: Workspace, remote: Path):
    first, _ = workspace.open_spec_branch("dk2la/demo", "spec/6-helpers", "develop")
    commit(first, "word_count.txt", "Merge #7")
    workspace.push(first, "spec/6-helpers")
    workspace.remove_worktree("dk2la/demo", first, "spec/6-helpers")

    again, reused = workspace.open_spec_branch("dk2la/demo", "spec/6-helpers", "develop")
    commit(again, "initials.txt", "Merge #8")
    workspace.push(again, "spec/6-helpers")

    assert reused
    assert git(remote, "log", "--format=%s", "develop..spec/6-helpers").split("\n") == [
        "Merge #8",
        "Merge #7",
    ]
    assert workspace.commits_ahead(again, "develop") == 2


def test_a_spec_branch_is_never_force_pushed(workspace: Workspace, remote: Path):
    first, _ = workspace.open_spec_branch("dk2la/demo", "spec/6-helpers", "develop")
    commit(first, "word_count.txt", "Merge #7")
    workspace.push(first, "spec/6-helpers")
    workspace.remove_worktree("dk2la/demo", first, "spec/6-helpers")
    other = workspace.create_worktree("dk2la/demo", "spec/6-helpers", "develop")
    commit(other, "rewrite.txt", "history that drops #7")

    with pytest.raises(WorkspaceError):
        workspace.push(other, "spec/6-helpers")

    assert git(remote, "log", "-1", "--format=%s", "spec/6-helpers") == "Merge #7"
