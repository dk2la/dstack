"""Private clones of the target repos, and one worktree per running task.

Everything lives under the dstack state directory (~/.dstack), so the
user's own checkouts are never touched.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

ISSUE_BRANCH_PREFIX = "issue-"
SPEC_BRANCH_PREFIX = "spec/"
UNPUSHED_PREFIX = "unpushed/"


class WorkspaceError(Exception):
    """A git operation failed."""


def branch_name(number: int, title: str, prefix: str = ISSUE_BRANCH_PREFIX) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].rstrip("-")
    return f"{prefix}{number}-{slug}" if slug else f"{prefix}{number}"


def spec_branch_name(number: int, title: str) -> str:
    """The spec branch, named from the spec's parent issue."""
    return branch_name(number, title, SPEC_BRANCH_PREFIX)


def branch_issue(branch: str) -> int | None:
    """The issue (or spec) a branch named by `branch_name` belongs to, whatever its
    title was then."""
    match = re.fullmatch(rf"(?:{ISSUE_BRANCH_PREFIX}|{SPEC_BRANCH_PREFIX})(\d+)(-.*)?", branch)
    return int(match.group(1)) if match else None


def _gh_clone(repo: str, target: Path) -> None:
    done = subprocess.run(
        ["gh", "repo", "clone", repo, str(target)], capture_output=True, text=True
    )
    if done.returncode != 0:
        raise WorkspaceError(done.stderr.strip() or f"could not clone {repo}")


class Workspace:
    def __init__(self, home: Path, clone: Callable[[str, Path], None] = _gh_clone) -> None:
        self.home = home
        self._clone = clone

    def clone_path(self, repo: str) -> Path:
        return self.home / "repos" / repo

    def ensure_clone(self, repo: str) -> Path:
        """Clone the repo if needed and bring its remote branches up to date."""
        path = self.clone_path(repo)
        if not (path / ".git").exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            self._clone(repo, path)
        else:
            _git(path, "fetch", "origin", "--prune")
        return path

    def create_worktree(self, repo: str, branch: str, base: str) -> Path:
        """A fresh worktree on `branch`, started from the remote `base`.

        A retried issue starts over too: an earlier attempt's branch on the
        remote is ignored here and replaced when this run pushes.
        """
        clone = self.ensure_clone(repo)
        path = self.home / "worktrees" / f"{repo.replace('/', '--')}--{branch.replace('/', '--')}"
        self._discard(clone, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(clone, "worktree", "add", "--no-track", "-B", branch, str(path), f"origin/{base}")
        return path

    def open_spec_branch(self, repo: str, branch: str, base: str) -> Path:
        """A worktree on the spec branch, where the spec's main session runs.

        For now the branch always starts fresh from the remote `base`, like an
        issue branch. This is the seam where a rerun will reuse the remote spec
        branch instead, keeping the tickets already merged into it.
        """
        return self.create_worktree(repo, branch, base)

    def commits_ahead(self, worktree: Path, base: str) -> int:
        return int(_git(worktree, "rev-list", "--count", f"origin/{base}..HEAD"))

    def push(self, worktree: Path, branch: str) -> None:
        if not branch.startswith((ISSUE_BRANCH_PREFIX, SPEC_BRANCH_PREFIX)):
            raise WorkspaceError(
                f"refusing to push {branch}: dstack only pushes issue and spec branches"
            )
        # Forced, because a retry replaces the earlier attempt's branch.
        _git(worktree, "push", "--force", "origin", f"HEAD:refs/heads/{branch}")

    def remove_worktree(
        self, repo: str, worktree: Path, branch: str, keep_branch: bool = False
    ) -> None:
        """Delete the worktree and its local branch.

        `keep_branch` saves the branch in the clone as `unpushed/<branch>`,
        for commits that could not be pushed, so a retry cannot overwrite them.
        """
        clone = self.clone_path(repo)
        self._discard(clone, worktree)
        action = ["-M", branch, f"{UNPUSHED_PREFIX}{branch}"] if keep_branch else ["-D", branch]
        subprocess.run(["git", "branch", *action], cwd=clone, capture_output=True)

    def clear_worktrees(self) -> None:
        """Delete every worktree; used at start-up, when none can be in use."""
        shutil.rmtree(self.home / "worktrees", ignore_errors=True)
        repos = self.home / "repos"
        for git_dir in repos.glob("*/*/.git"):
            subprocess.run(["git", "worktree", "prune"], cwd=git_dir.parent, capture_output=True)

    def _discard(self, clone: Path, worktree: Path) -> None:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree)],
            cwd=clone, capture_output=True,
        )  # fmt: skip
        shutil.rmtree(worktree, ignore_errors=True)
        subprocess.run(["git", "worktree", "prune"], cwd=clone, capture_output=True)


def _git(cwd: Path, *args: str) -> str:
    try:
        done = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=600
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceError(f"git {args[0]}: {error}") from error
    if done.returncode != 0:
        raise WorkspaceError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout.strip()
