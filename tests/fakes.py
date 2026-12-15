"""In-memory stand-ins for GitHub, the workspace and the agent runner."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from dstack.agent import AgentRun
from dstack.github import LABELS, CiResult, GitHubError, Issue, PullRequest
from dstack.workspace import SpecBranch


def make_issue(number: int = 7, title: str = "Add CSV export", **fields: Any) -> Issue:
    defaults: dict[str, Any] = {
        "body": "Export the table as CSV.",
        "author": "dk2la",
        "labels": ("ready-for-agent",),
        "created_at": f"2026-01-{number:02d}T00:00:00Z",
        "url": f"https://github.com/dk2la/demo/issues/{number}",
    }
    return Issue(number=number, title=title, **{**defaults, **fields})


@dataclass
class FakePr:
    number: int
    head: str
    base: str
    title: str
    body: str
    state: str = "open"
    comments: list[str] = field(default_factory=list)
    repo: str = "dk2la/demo"
    created_at: str = "2026-02-01T00:00:00Z"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/pull/{self.number}"

    def record(self) -> PullRequest:
        return PullRequest(self.number, self.url, self.body, self.title, self.created_at, self.head)


class FakeGitHub:
    def __init__(self, *issues: Issue) -> None:
        self.issues: dict[tuple[str, int], Issue] = {}
        self.comments: dict[int, list[str]] = {}
        self.prs: list[FakePr] = []
        self.ci: CiResult = "none"
        self.down = False
        self.down_repos: set[str] = set()
        self.stranger_comments: list[tuple[str, str]] = []
        self.fail_on: set[str] = set()
        self.parents: dict[tuple[str, int], int] = {}  # a sub-issue's parent, by repo and number
        self.ci_limits: list[float] = []
        for issue in issues:
            self.add("dk2la/demo", issue)

    def add(self, repo: str, issue: Issue) -> None:
        self.issues[(repo, issue.number)] = issue

    def link(self, repo: str, parent: int, *children: int) -> None:
        """Make `children` sub-issues of `parent`, in that order."""
        for child in children:
            self.parents[(repo, child)] = parent

    # -- helpers for assertions -------------------------------------------
    def labels(self, number: int, repo: str = "dk2la/demo") -> tuple[str, ...]:
        return self.issues[(repo, number)].labels

    def pr(self, head: str) -> FakePr:
        return next(pr for pr in self.prs if pr.head == head)

    # -- the GitHub interface ---------------------------------------------
    def _check(self, name: str, repo: str = "") -> None:
        if self.down or repo in self.down_repos or name in self.fail_on:
            raise GitHubError(f"{name}: network is unreachable")

    def list_issues(self, repo: str, label: str, state: str = "open") -> list[Issue]:
        self._check("list_issues", repo)
        return [
            issue
            for (owner, _), issue in self.issues.items()
            if owner == repo and label in issue.labels and state in (issue.state, "all")
        ]

    def get_issue(self, repo: str, number: int) -> Issue | None:
        self._check("get_issue", repo)
        return self.issues.get((repo, number))

    def sub_issues(self, repo: str, number: int) -> list[Issue]:
        self._check("sub_issues", repo)
        return [
            self.issues[(owner, child)]
            for (owner, child), parent in self.parents.items()
            if (owner, parent) == (repo, number) and self.issues[(owner, child)].state == "open"
        ]

    def parent(self, repo: str, number: int) -> Issue | None:
        self._check("parent", repo)
        found = self.parents.get((repo, number))
        return None if found is None else self.issues.get((repo, found))

    def issue_comments(self, repo: str, number: int) -> list[tuple[str, str]]:
        self._check("issue_comments")
        return [
            *[("dk2la", body) for body in self.comments.get(number, [])],
            *self.stranger_comments,
        ]

    def set_state(self, repo: str, number: int, label: str) -> None:
        self._check("set_state")
        issue = self.issues[(repo, number)]
        kept = tuple(name for name in issue.labels if name not in LABELS)
        self.issues[(repo, number)] = replace(issue, labels=(*kept, label))

    def comment(self, repo: str, number: int, body: str) -> None:
        self._check("comment")
        self.comments.setdefault(number, []).append(body)

    def find_pr(self, repo: str, head: str, base: str) -> PullRequest | None:
        self._check("find_pr", repo)
        for pr in self.prs:
            if (pr.repo, pr.head, pr.base, pr.state) == (repo, head, base, "open"):
                return pr.record()
        return None

    def list_prs(self, repo: str, base: str) -> list[PullRequest]:
        self._check("list_prs", repo)
        return [
            pr.record() for pr in self.prs if (pr.repo, pr.base, pr.state) == (repo, base, "open")
        ]

    def create_pr(self, repo: str, head: str, base: str, title: str, body: str) -> PullRequest:
        self._check("create_pr")
        pr = FakePr(100 + len(self.prs), head, base, title, body, repo=repo)
        self.prs.append(pr)
        return pr.record()

    def pr_numbered(self, number: int) -> FakePr:
        return next(pr for pr in self.prs if pr.number == number)

    def edit_pr_body(self, repo: str, number: int, body: str) -> None:
        self._check("edit_pr_body")
        self.pr_numbered(number).body = body

    def comment_pr(self, repo: str, number: int, body: str) -> None:
        self._check("comment_pr")
        self.pr_numbered(number).comments.append(body)

    def merge_pr(self, repo: str, number: int) -> None:
        self._check("merge_pr")
        self.pr_numbered(number).state = "merged"

    def wait_for_ci(self, repo: str, number: int, timeout_seconds: float) -> CiResult:
        self._check("wait_for_ci")
        self.ci_limits.append(timeout_seconds)
        return self.ci


class FakeWorkspace:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.commits = 1
        self.pushed: list[str] = []
        self.active: set[Path] = set()
        self.created: list[tuple[str, str, str]] = []
        self.cleared = 0
        self.fail_create = False
        self.fail_push = False
        self.kept_branches: list[str] = []
        self.spec_branches: list[str] = []
        self.remote_branches: set[str] = set()  # branches pushed to the remote
        self.reused: list[str] = []  # spec branches a run continued from the remote

    def create_worktree(self, repo: str, branch: str, base: str) -> Path:
        if self.fail_create:
            from dstack.workspace import WorkspaceError

            raise WorkspaceError("could not clone")
        path = self.root / branch
        path.mkdir(parents=True, exist_ok=True)
        self.active.add(path)
        self.created.append((repo, branch, base))
        return path

    def open_spec_branch(self, repo: str, branch: str, base: str) -> SpecBranch:
        self.spec_branches.append(branch)
        reused = branch in self.remote_branches
        if reused:
            self.reused.append(branch)
        return SpecBranch(self.create_worktree(repo, branch, base), reused)

    def commits_ahead(self, worktree: Path, base: str) -> int:
        return self.commits

    def push(self, worktree: Path, branch: str) -> None:
        if self.fail_push:
            from dstack.workspace import WorkspaceError

            raise WorkspaceError("network is unreachable")
        self.pushed.append(branch)
        self.remote_branches.add(branch)

    def remove_worktree(
        self, repo: str, worktree: Path, branch: str, keep_branch: bool = False
    ) -> None:
        self.active.discard(worktree)
        if keep_branch:
            self.kept_branches.append(branch)

    def clear_worktrees(self) -> None:
        self.cleared += 1
        self.active.clear()


def done(summary: str = "Implemented it.", decisions: list[str] | None = None) -> AgentRun:
    """A finished implement session, which reviewed its own change inside."""
    return AgentRun(
        ok=True,
        output={
            "status": "done",
            "summary": summary,
            "questions": "",
            "decisions": decisions or [],
        },
    )


def spec_done(
    *merged: int,
    failed: tuple[int, ...] = (),
    summary: str = "Built the spec.",
    decisions: list[str] | None = None,
    status: str = "done",
) -> AgentRun:
    """A spec session's final answer: which tickets it merged into the spec branch."""
    tickets = [{"number": n, "merged": True} for n in merged]
    tickets += [{"number": n, "merged": False, "note": "tests fail"} for n in failed]
    return AgentRun(
        ok=True,
        output={
            "status": status,
            "summary": summary,
            "questions": "",
            "decisions": decisions or [],
            "tickets": tickets,
        },
    )


def findings(critical: list[str] | None = None, other: list[str] | None = None) -> AgentRun:
    """The PR review's answer."""
    return AgentRun(ok=True, output={"critical": critical or [], "other": other or []})


def fixed(critical: list[str] | None = None) -> AgentRun:
    """The fix session's answer: the critical findings it left."""
    return AgentRun(ok=True, output={"unresolved_critical": critical or []})


class FakeAgent:
    """Answers each session by its phase: implement, review (of the PR) or fix."""

    def __init__(self, clock: FakeClock | None = None) -> None:
        self.implement: AgentRun = done()
        self.spec: AgentRun = spec_done()
        self.review: AgentRun = findings()
        self.fix: AgentRun = fixed()
        self.sessions: list[Session] = []
        self.clock = clock
        self.minutes_per_session = 0.0
        self.stopped = False

    def run(
        self,
        prompt: str,
        cwd: Path,
        schema: dict[str, Any],
        model: str,
        log_path: Path,
        agents: dict[str, dict[str, str]] | None = None,
        system_prompt: str = "",
    ) -> AgentRun:
        properties = schema["properties"]
        if "tickets" in properties:
            phase, answer = "implement", self.spec
        elif "status" in properties:
            phase, answer = "implement", self.implement
        elif "critical" in properties:
            phase, answer = "review", self.review
        else:
            phase, answer = "fix", self.fix
        self.sessions.append(
            Session(phase, prompt, cwd, model, log_path, schema, agents or {}, system_prompt)
        )
        if self.clock:
            self.clock.now += self.minutes_per_session * 60
        return answer

    def stop_all(self) -> None:
        self.stopped = True

    def phases(self) -> list[str]:
        return [session.phase for session in self.sessions]

    def models(self) -> list[tuple[str, str]]:
        return [(session.phase, session.model) for session in self.sessions]

    def session(self, phase: str) -> Session:
        return next(session for session in self.sessions if session.phase == phase)


@dataclass
class Session:
    phase: str
    prompt: str
    cwd: Path
    model: str
    log_path: Path
    schema: dict[str, Any]
    agents: dict[str, dict[str, str]] = field(default_factory=dict)
    system_prompt: str = ""


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class FakeNotifier:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.outcomes: list[Any] = []

    def line(self, text: str) -> None:
        self.lines.append(text)

    def outcome(self, outcome: Any) -> None:
        self.outcomes.append(outcome)
