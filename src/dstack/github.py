"""Every call to GitHub, made through the `gh` CLI."""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

READY = "ready-for-agent"
IN_PROGRESS = "agent-in-progress"
DONE = "agent-done"
FAILED = "agent-failed"
NEEDS_INFO = "needs-info"

LABELS: dict[str, tuple[str, str]] = {
    READY: ("0e8a16", "Queued for a dstack agent"),
    IN_PROGRESS: ("fbca04", "A dstack agent is working on this"),
    DONE: ("5319e7", "Merged into the integration branch by dstack"),
    FAILED: ("d93f0b", "The dstack run failed; re-add ready-for-agent to retry"),
    NEEDS_INFO: ("d876e3", "The dstack agent needs answers before it can start"),
}

CiStatus = Literal["none", "pending", "green", "red"]
CiResult = Literal["none", "green", "red", "timeout"]

_ISSUE_FIELDS = "number,title,body,author,labels,createdAt,updatedAt,state,url"


class GitHubError(Exception):
    """A `gh` call failed."""


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str = ""
    author: str = ""
    labels: tuple[str, ...] = ()
    created_at: str = ""
    updated_at: str = ""
    state: str = "open"
    url: str = ""


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str
    body: str = ""
    title: str = ""
    created_at: str = ""
    head: str = ""  # the branch it comes from


def closed_issues(body: str) -> set[int]:
    """The issues a pull request's body says it closes, as `Closes #N`."""
    return {int(number) for number in re.findall(r"Closes #(\d+)", body)}


def wait_for_ci(
    status: Callable[[], CiStatus],
    *,
    expect_checks: bool,
    timeout_seconds: float,
    appear_seconds: float = 90,
    poll_seconds: float = 15,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> CiResult:
    """Wait for a pull request's checks to settle.

    Checks take a moment to be registered after a push, so when the repo has
    workflows we give them `appear_seconds` to show up before deciding there
    is no CI for this pull request. For the same reason green only counts
    once two readings in a row agree: a slower workflow may still register.
    """
    started = clock()
    was_green = False
    while True:
        current = status()
        if current == "red":
            return "red"
        if current == "green" and was_green:
            return "green"
        was_green = current == "green"
        elapsed = clock() - started
        if current == "none" and (not expect_checks or elapsed >= appear_seconds):
            return "none"
        if elapsed >= timeout_seconds:
            return "timeout"
        sleep(poll_seconds)


class GitHubReader(Protocol):
    """The read-only part of GitHub that `dstack status` and the board need."""

    def list_issues(self, repo: str, label: str, state: str = "open") -> list[Issue]: ...
    def get_issue(self, repo: str, number: int) -> Issue | None: ...
    def find_pr(self, repo: str, head: str, base: str) -> PullRequest | None: ...
    def list_prs(self, repo: str, base: str) -> list[PullRequest]: ...
    def sub_issues(self, repo: str, number: int) -> list[Issue]: ...
    def parent(self, repo: str, number: int) -> Issue | None: ...


_PR_FIELDS = "number,url,body,title,createdAt,headRefName"


def _pr_record(found: dict[str, Any]) -> PullRequest:
    return PullRequest(
        number=found["number"],
        url=found["url"],
        body=found["body"] or "",
        title=found["title"] or "",
        created_at=found["createdAt"] or "",
        head=found["headRefName"] or "",
    )


class GitHub:
    def list_issues(self, repo: str, label: str, state: str = "open") -> list[Issue]:
        out = self._gh(
            "issue", "list", "-R", repo, "--label", label, "--state", state,
            "--limit", "1000", "--json", _ISSUE_FIELDS,
        )  # fmt: skip
        return [_issue(item) for item in json.loads(out)]

    def get_issue(self, repo: str, number: int) -> Issue | None:
        done = self._run("issue", "view", str(number), "-R", repo, "--json", _ISSUE_FIELDS)
        if done.returncode != 0:
            if "Could not resolve" in done.stderr:
                return None
            raise GitHubError(done.stderr.strip())
        return _issue(json.loads(done.stdout))

    def sub_issues(self, repo: str, number: int) -> list[Issue]:
        """The issue's open sub-issues, in the order GitHub keeps them."""
        out = self._gh(
            "api", "--paginate", f"repos/{repo}/issues/{number}/sub_issues?per_page=100",
            "--jq", '.[] | select(.state == "open")',
        )  # fmt: skip
        return [_rest_issue(json.loads(line)) for line in out.splitlines() if line.strip()]

    def parent(self, repo: str, number: int) -> Issue | None:
        """The issue's parent, if it is a sub-issue."""
        done = self._run("api", f"repos/{repo}/issues/{number}/parent")
        if done.returncode != 0:
            if "HTTP 404" in done.stderr:
                return None
            raise GitHubError(done.stderr.strip())
        return _rest_issue(json.loads(done.stdout))

    def issue_comments(self, repo: str, number: int) -> list[tuple[str, str]]:
        """The issue's discussion as (author, body) pairs, oldest first."""
        out = self._gh("issue", "view", str(number), "-R", repo, "--json", "comments")
        return [
            ((item.get("author") or {}).get("login", ""), item.get("body") or "")
            for item in json.loads(out)["comments"]
        ]

    def set_state(self, repo: str, number: int, label: str) -> None:
        """Give the issue one dstack label, removing the others."""
        others = ",".join(name for name in LABELS if name != label)
        self._gh(
            "issue", "edit", str(number), "-R", repo,
            "--add-label", label, "--remove-label", others,
        )  # fmt: skip

    def comment(self, repo: str, number: int, body: str) -> None:
        self._gh("issue", "comment", str(number), "-R", repo, "--body-file", "-", stdin=body)

    def ensure_labels(self, repo: str) -> list[str]:
        """Create the dstack labels the repo lacks; returns the ones created."""
        out = self._gh("label", "list", "-R", repo, "--limit", "500", "--json", "name")
        existing = {item["name"] for item in json.loads(out)}
        created = []
        for name, (color, description) in LABELS.items():
            if name not in existing:
                self._gh(
                    "label", "create", name, "-R", repo,
                    "--color", color, "--description", description,
                )  # fmt: skip
                created.append(name)
        return created

    def default_branch(self, repo: str) -> str:
        out = self._gh(
            "repo", "view", repo, "--json", "defaultBranchRef",
            "--jq", ".defaultBranchRef.name",
        )  # fmt: skip
        return out.strip()

    def branch_exists(self, repo: str, branch: str) -> bool:
        done = self._run("api", f"repos/{repo}/branches/{branch}", "--silent")
        if done.returncode == 0:
            return True
        if "HTTP 404" in done.stderr:
            return False
        raise GitHubError(done.stderr.strip())

    def create_branch(self, repo: str, branch: str, from_branch: str) -> None:
        sha = self._gh(
            "api", f"repos/{repo}/git/ref/heads/{from_branch}", "--jq", ".object.sha"
        ).strip()
        self._gh(
            "api", "-X", "POST", f"repos/{repo}/git/refs",
            "-f", f"ref=refs/heads/{branch}", "-f", f"sha={sha}", "--silent",
        )  # fmt: skip

    def protect_branch(self, repo: str, branch: str) -> str | None:
        """Require pull requests on the branch. Returns GitHub's refusal, if any."""
        rules = {
            "required_status_checks": None,
            "enforce_admins": True,
            "required_pull_request_reviews": {"required_approving_review_count": 0},
            "restrictions": None,
        }
        done = self._run(
            "api", "-X", "PUT", f"repos/{repo}/branches/{branch}/protection",
            "--input", "-", "--silent", stdin=json.dumps(rules),
        )  # fmt: skip
        return None if done.returncode == 0 else done.stderr.strip()

    def find_pr(self, repo: str, head: str, base: str) -> PullRequest | None:
        out = self._gh(
            "pr", "list", "-R", repo, "--head", head, "--base", base,
            "--state", "open", "--limit", "1", "--json", _PR_FIELDS,
        )  # fmt: skip
        found = json.loads(out)
        return _pr_record(found[0]) if found else None

    def list_prs(self, repo: str, base: str) -> list[PullRequest]:
        """Every open pull request into `base`, in one call."""
        out = self._gh(
            "pr", "list", "-R", repo, "--base", base,
            "--state", "open", "--limit", "1000", "--json", _PR_FIELDS,
        )  # fmt: skip
        return [_pr_record(found) for found in json.loads(out)]

    def create_pr(self, repo: str, head: str, base: str, title: str, body: str) -> PullRequest:
        out = self._gh(
            "pr", "create", "-R", repo, "--head", head, "--base", base,
            "--title", title, "--body-file", "-", stdin=body,
        )  # fmt: skip
        url = out.strip().splitlines()[-1]
        # `gh pr create` prints only the URL, so the creation time is left empty here.
        return PullRequest(int(url.rstrip("/").rsplit("/", 1)[-1]), url, body, title, head=head)

    def edit_pr_body(self, repo: str, number: int, body: str) -> None:
        self._gh("pr", "edit", str(number), "-R", repo, "--body-file", "-", stdin=body)

    def comment_pr(self, repo: str, number: int, body: str) -> None:
        self._gh("pr", "comment", str(number), "-R", repo, "--body-file", "-", stdin=body)

    def merge_pr(self, repo: str, number: int) -> None:
        self._gh("pr", "merge", str(number), "-R", repo, "--merge", "--delete-branch")

    def ci_status(self, repo: str, number: int) -> CiStatus:
        # `gh pr checks` exits non-zero for pending and failed checks too, so
        # the exit code alone says nothing; the JSON does.
        done = self._run("pr", "checks", str(number), "-R", repo, "--json", "bucket")
        if not done.stdout.strip():
            if "no checks reported" in done.stderr:
                return "none"
            raise GitHubError(done.stderr.strip() or "gh pr checks gave no output")
        buckets = {item["bucket"] for item in json.loads(done.stdout)}
        if not buckets:
            return "none"
        if buckets & {"fail", "cancel"}:
            return "red"
        if "pending" in buckets:
            return "pending"
        return "green"

    def has_workflows(self, repo: str) -> bool:
        out = self._gh("api", f"repos/{repo}/actions/workflows", "--jq", ".total_count")
        return int(out.strip() or 0) > 0

    def wait_for_ci(self, repo: str, number: int, timeout_seconds: float) -> CiResult:
        return wait_for_ci(
            lambda: self.ci_status(repo, number),
            expect_checks=self.has_workflows(repo),
            timeout_seconds=timeout_seconds,
        )

    def _gh(self, *args: str, stdin: str | None = None) -> str:
        done = self._run(*args, stdin=stdin)
        if done.returncode != 0:
            raise GitHubError(done.stderr.strip() or f"gh {' '.join(args[:2])} failed")
        return done.stdout

    def _run(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["gh", *args], input=stdin, capture_output=True, text=True, timeout=120
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise GitHubError(f"gh {' '.join(args[:2])}: {error}") from error


def _issue(item: dict[str, Any]) -> Issue:
    return Issue(
        number=item["number"],
        title=item["title"],
        body=item.get("body") or "",
        author=(item.get("author") or {}).get("login", ""),
        labels=tuple(label["name"] for label in item.get("labels") or []),
        created_at=item.get("createdAt", ""),
        updated_at=item.get("updatedAt", ""),
        state=str(item.get("state", "open")).lower(),
        url=item.get("url", ""),
    )


def _rest_issue(item: dict[str, Any]) -> Issue:
    """An issue as GitHub's REST API gives it, which the sub-issues endpoints use."""
    return Issue(
        number=item["number"],
        title=item["title"],
        body=item.get("body") or "",
        author=(item.get("user") or {}).get("login", ""),
        labels=tuple(label["name"] for label in item.get("labels") or []),
        created_at=item.get("created_at") or "",
        updated_at=item.get("updated_at") or "",
        state=str(item.get("state", "open")).lower(),
        url=item.get("html_url") or "",
    )
