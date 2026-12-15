"""One issue, start to finish: implement, review, fix, merge, report.

Where the review happens is the `review` setting: inside the implementing session, or
in a separate session followed by a fix session.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from dstack.agent import AgentRun
from dstack.config import Config
from dstack.github import DONE, FAILED, IN_PROGRESS, NEEDS_INFO, CiResult, Issue, PullRequest
from dstack.pause import format_reset
from dstack.workspace import branch_name

IMPLEMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["done", "needs_info", "failed"]},
        "summary": {"type": "string"},
        "questions": {"type": "string"},
    },
    "required": ["status", "summary", "questions"],
}
# The implement session's result when it also reviews its own change (`review = "inside"`).
IMPLEMENT_AND_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        **IMPLEMENT_SCHEMA["properties"],
        "unresolved_blocking": {"type": "array", "items": {"type": "string"}},
        "unresolved_minor": {"type": "array", "items": {"type": "string"}},
    },
    "required": [*IMPLEMENT_SCHEMA["required"], "unresolved_blocking", "unresolved_minor"],
}
REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "blocking": {"type": "array", "items": {"type": "string"}},
        "minor": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["blocking", "minor"],
}
FIX_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "unresolved_blocking": {"type": "array", "items": {"type": "string"}},
        "unresolved_minor": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["unresolved_blocking", "unresolved_minor"],
}

RELEASE_HEADER = (
    "Rolling release maintained by dstack. Merging it is your call; "
    "the watcher never does.\n\n## Included issues\n"
)


class GitHubPort(Protocol):
    def issue_comments(self, repo: str, number: int) -> list[tuple[str, str]]: ...
    def set_state(self, repo: str, number: int, label: str) -> None: ...
    def comment(self, repo: str, number: int, body: str) -> None: ...
    def find_pr(self, repo: str, head: str, base: str) -> PullRequest | None: ...
    def create_pr(
        self, repo: str, head: str, base: str, title: str, body: str
    ) -> PullRequest: ...
    def edit_pr_body(self, repo: str, number: int, body: str) -> None: ...
    def comment_pr(self, repo: str, number: int, body: str) -> None: ...
    def merge_pr(self, repo: str, number: int) -> None: ...
    def wait_for_ci(self, repo: str, number: int, timeout_seconds: float) -> CiResult: ...


class WorkspacePort(Protocol):
    def create_worktree(self, repo: str, branch: str, base: str) -> Path: ...
    def commits_ahead(self, worktree: Path, base: str) -> int: ...
    def push(self, worktree: Path, branch: str) -> None: ...
    def remove_worktree(
        self, repo: str, worktree: Path, branch: str, keep_branch: bool = False
    ) -> None: ...


class AgentPort(Protocol):
    def run(
        self,
        prompt: str,
        cwd: Path,
        schema: dict[str, Any],
        timeout_seconds: float,
        log_path: Path,
    ) -> AgentRun: ...


@dataclass
class Outcome:
    repo: str
    issue: Issue
    status: Literal["done", "needs-info", "failed"]
    detail: str
    log_path: Path
    pr_url: str = ""
    label_set: bool = True  # False when a failure could not be labelled on GitHub
    # When the subscription usage limit stopped the task: when its window resets.
    paused_until: float | None = None


class _Failed(Exception):
    def __init__(
        self, reason: str, pr: PullRequest | None = None, paused_until: float | None = None
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.pr = pr
        self.paused_until = paused_until


def release_body(existing: str, issue: Issue) -> str:
    """The release pull request's body with `issue` in its list of included issues."""
    if re.search(rf"Closes #{issue.number}\b", existing):
        return existing
    base = existing.rstrip() if existing.strip() else RELEASE_HEADER.rstrip()
    return f"{base}\n- Closes #{issue.number}: {issue.title}"


class Pipeline:
    def __init__(
        self,
        config: Config,
        github: GitHubPort,
        workspace: WorkspacePort,
        agent: AgentPort,
        runs_dir: Path,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.github = github
        self.workspace = workspace
        self.agent = agent
        self.runs_dir = runs_dir
        self.clock = clock

    def run(self, repo: str, issue: Issue) -> Outcome:
        """Take one issue from `ready-for-agent` to done, needs-info or failed.

        Never raises: whatever goes wrong becomes a failed outcome.
        """
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        log_path = self.runs_dir / repo.replace("/", "--") / f"issue-{issue.number}-{stamp}.log"
        branch = branch_name(issue.number, issue.title)
        run = _Run(self, repo, issue, branch, log_path)
        try:
            return run.work()
        except _Failed as failure:
            outcome = run.fail(failure.reason, failure.pr)
            outcome.paused_until = failure.paused_until
            return outcome
        except Exception as error:  # noqa: BLE001 - one bad run must not stop the watcher
            return run.fail(f"unexpected error: {error}", run.pr)
        finally:
            run.cleanup()


class _Run:
    def __init__(
        self, pipeline: Pipeline, repo: str, issue: Issue, branch: str, log_path: Path
    ) -> None:
        self.p = pipeline
        self.repo = repo
        self.issue = issue
        self.branch = branch
        self.log_path = log_path
        self.base = pipeline.config.integration_branch
        self.deadline = pipeline.clock() + pipeline.config.run_timeout_minutes * 60
        self.worktree: Path | None = None
        self.pr: PullRequest | None = None
        self.unpushed = False

    # -- the happy path -----------------------------------------------------
    def work(self) -> Outcome:
        github, workspace, number = self.p.github, self.p.workspace, self.issue.number
        github.set_state(self.repo, number, IN_PROGRESS)
        worktree = self.worktree = workspace.create_worktree(self.repo, self.branch, self.base)

        inside = self.p.config.review == "inside"
        implemented = self._session(
            self._implement_prompt(), IMPLEMENT_AND_REVIEW_SCHEMA if inside else IMPLEMENT_SCHEMA
        ).output
        status = implemented.get("status")
        if status == "needs_info":
            questions = str(implemented.get("questions") or implemented.get("summary") or "")
            github.comment(
                self.repo, number,
                "The agent needs more information before it can start:\n\n"
                f"{questions}\n\nAnswer here, then re-add `ready-for-agent`.",
            )  # fmt: skip
            github.set_state(self.repo, number, NEEDS_INFO)
            return self._outcome("needs-info", "the agent asked for more information")
        if status != "done":
            summary = implemented.get("summary") or "no explanation given"
            raise _Failed(f"the agent could not finish: {summary}")
        if workspace.commits_ahead(worktree, self.base) == 0:
            raise _Failed("the agent reported success but committed nothing")

        if inside:
            blocking = _strings(implemented.get("unresolved_blocking"))
            minor = _strings(implemented.get("unresolved_minor"))
        else:
            review = self._session(self._review_prompt(), REVIEW_SCHEMA).output
            blocking, minor = _strings(review.get("blocking")), _strings(review.get("minor"))
            if blocking or minor:
                fix = self._session(self._fix_prompt(blocking, minor), FIX_SCHEMA).output
                blocking = _strings(fix.get("unresolved_blocking"))
                minor = _strings(fix.get("unresolved_minor"))

        workspace.push(worktree, self.branch)
        pr = self.pr = github.find_pr(self.repo, self.branch, self.base) or github.create_pr(
            self.repo, self.branch, self.base,
            f"{self.issue.title} (#{number})",
            f"Implements #{number}.\n\n{implemented.get('summary', '')}".strip(),
        )  # fmt: skip

        if blocking:
            github.comment_pr(
                self.repo, pr.number,
                _findings(
                    "Blocking review findings the implementing session left"
                    if inside
                    else "Blocking review findings left after the fix pass",
                    blocking,
                )
                + (_findings("\n\nMinor findings", minor) if minor else ""),
            )  # fmt: skip
            raise _Failed("the review left blocking findings; see the pull request", pr)

        ci = github.wait_for_ci(self.repo, pr.number, self._remaining())
        if ci == "red":
            raise _Failed("CI failed on the pull request", pr)
        if ci == "timeout":
            raise _Failed("CI did not finish within the run's time limit", pr)

        github.merge_pr(self.repo, pr.number)
        return self.finish([], minor)

    def finish(self, warnings: list[str], minor: list[str] | None = None) -> Outcome:
        """Everything after the merge. The work is in, so each step is best-effort."""
        github, number = self.p.github, self.issue.number
        pr = self.pr
        assert pr is not None
        if minor:
            self._attempt(
                warnings, "record the minor findings",
                lambda: github.comment_pr(
                    self.repo, pr.number,
                    _findings("Merged with minor review findings", minor),
                ),
            )  # fmt: skip
        self._attempt(warnings, "update the release pull request", self._update_release_pr)
        self._attempt(
            warnings, f"set the `{DONE}` label",
            lambda: github.set_state(self.repo, number, DONE),
        )  # fmt: skip
        note = f"Merged into `{self.base}`: {pr.url}"
        if warnings:
            note += "\n\nBut dstack could not " + "; could not ".join(warnings) + "."
        try:
            github.comment(self.repo, number, note)
        except Exception:  # noqa: BLE001
            pass
        detail = f"merged into {self.base}"
        if warnings:
            detail += f" (could not {'; could not '.join(warnings)})"
        return self._outcome("done", detail)

    def _update_release_pr(self) -> None:
        github, config = self.p.github, self.p.config
        head, base = config.integration_branch, config.release_branch
        release = github.find_pr(self.repo, head, base)
        if release is None:
            github.create_pr(
                self.repo, head, base, f"Release: {head} → {base}", release_body("", self.issue)
            )
        else:
            body = release_body(release.body, self.issue)
            if body != release.body:
                github.edit_pr_body(self.repo, release.number, body)

    # -- the failure path -----------------------------------------------------
    def fail(self, reason: str, pr: PullRequest | None) -> Outcome:
        """Save what there is, label the issue and say why. Never raises."""
        github, workspace, number = self.p.github, self.p.workspace, self.issue.number
        pushed = False
        if self.worktree is not None:
            try:
                if workspace.commits_ahead(self.worktree, self.base) > 0:
                    self.unpushed = True
                    workspace.push(self.worktree, self.branch)
                    self.unpushed, pushed = False, True
            except Exception:  # noqa: BLE001 - the commits stay in dstack's clone
                pass
        lines = [f"The agent run failed: {reason}", "", f"Log: `{self.log_path}`"]
        if pr is not None:
            lines.append(f"Pull request (left open): {pr.url}")
        elif pushed:
            lines.append(f"Commits so far are on branch `{self.branch}`.")
        elif self.unpushed:
            lines.append(
f"Commits so far could not be pushed; they are kept on branch "
                f"`unpushed/{self.branch}` in dstack's private clone."
            )
        lines += ["", "Re-add `ready-for-agent` to retry."]
        outcome = self._outcome("failed", reason)
        try:
            github.set_state(self.repo, number, FAILED)
        except Exception:  # noqa: BLE001 - the watcher relabels once GitHub is back
            outcome.label_set = False
        try:
            github.comment(self.repo, number, "\n".join(lines))
        except Exception:  # noqa: BLE001
            pass
        return outcome

    def cleanup(self) -> None:
        if self.worktree is not None:
            try:
                self.p.workspace.remove_worktree(
                    self.repo, self.worktree, self.branch, keep_branch=self.unpushed
                )
            except Exception:  # noqa: BLE001 - start-up clears leftovers
                pass

    # -- helpers ------------------------------------------------------------
    def _session(self, prompt: str, schema: dict[str, Any]) -> AgentRun:
        assert self.worktree is not None
        run = self.p.agent.run(prompt, self.worktree, schema, self._remaining(), self.log_path)
        if run.usage_limit_resets_at is not None:
            resets = run.usage_limit_resets_at
            raise _Failed(
                "the subscription usage limit was hit; the usage window resets at "
                f"{format_reset(resets)}, and dstack starts nothing until then",
                paused_until=resets,
            )
        if run.timed_out:
            limit = self.p.config.run_timeout_minutes
            raise _Failed(f"the run exceeded its limit of {limit} minutes")
        if not run.ok:
            raise _Failed(run.error or "the agent session failed")
        return run

    def _remaining(self) -> float:
        return max(0.0, self.deadline - self.p.clock())

    def _attempt(self, warnings: list[str], what: str, step: Callable[[], None]) -> None:
        try:
            step()
        except Exception as error:  # noqa: BLE001
            warnings.append(f"{what} ({error})")

    def _outcome(self, status: Literal["done", "needs-info", "failed"], detail: str) -> Outcome:
        return Outcome(
            repo=self.repo,
            issue=self.issue,
            status=status,
            detail=detail,
            log_path=self.log_path,
            pr_url=self.pr.url if self.pr else "",
        )

    def _issue_text(self) -> str:
        issue = self.issue
        text = f"# {issue.title} (#{issue.number})\n\n{issue.body.strip() or '(no description)'}"
        allowed = {name.lower() for name in self.p.config.allowlist}
        comments = [
            (author, body)
            for author, body in self.p.github.issue_comments(self.repo, issue.number)
            if author.lower() in allowed
        ]
        if comments:
            text += "\n\n## Discussion on the issue\n"
            for author, body in comments:
                text += f"\n**{author}:**\n{body.strip()}\n"
        return text

    def _implement_prompt(self) -> str:
        prompt = f"""/{self.p.config.implement_skill} Implement GitHub issue #{self.issue.number} of {self.repo}.

<issue>
{self._issue_text()}
</issue>

You are running unattended; nobody can answer questions during this session.

- Your working directory is a git worktree on branch `{self.branch}`, created from `{self.base}`. Work only inside it.
- Commit your work to this branch. Do not push, do not open a pull request, do not switch branches, and do not change the issue's labels: the caller does all of that.
- If the issue is too vague to implement responsibly, change nothing and finish with status `needs_info`, putting your questions in `questions`.
- If you cannot finish for another reason, finish with status `failed` and explain why in `summary`.
- Otherwise finish with status `done` and a short `summary` of what you changed; it becomes the pull request description."""
        if self.p.config.review != "inside":
            return prompt
        return f"""{prompt}

No separate review follows this session, so review the finished change here, exactly once:

- When the change is complete and committed, start one reviewing sub-agent, and only one, on the changes since `origin/{self.base}`. Give it the issue and ask for the findings that are real. This is the only review: do not run a review skill or other reviewers as well, and do not review a second time after fixing.
- Sort every finding into blocking (the change must not be merged as it is: a bug, broken or failing tests, a requirement of the issue that is missing, a security problem, data loss) or minor (worth noting, but fine to merge).
- Fix the blocking findings, and the minor ones where the fix is cheap and safe. If a finding is wrong, leave the code alone and treat it as resolved. Run the project's tests and commit the fixes to this branch.
- Finish by listing the findings that are still true of the code in `unresolved_blocking` and `unresolved_minor`, each one self-contained sentence naming the file and the problem. Return empty lists if nothing is left, and with any status other than `done`."""

    def _review_prompt(self) -> str:
        return f"""/{self.p.config.review_skill} Review the changes on branch `{self.branch}` since `origin/{self.base}`. They implement GitHub issue #{self.issue.number} of {self.repo}.

<issue>
{self._issue_text()}
</issue>

You are running unattended. Report only: do not change, commit or push anything.

Sort every finding into one of two lists:
- `blocking`: the change must not be merged as it is. A bug, broken or failing tests, a requirement of the issue that is missing, a security problem, data loss.
- `minor`: worth noting, but fine to merge.

Make each finding one self-contained sentence naming the file and the problem. Return empty lists if there is nothing to report."""

    def _fix_prompt(self, blocking: list[str], minor: list[str]) -> str:
        return f"""A reviewer examined the changes on branch `{self.branch}` (since `origin/{self.base}`), which implement GitHub issue #{self.issue.number} of {self.repo}.

<issue>
{self._issue_text()}
</issue>

{_findings("Blocking findings", blocking) if blocking else "Blocking findings: none."}

{_findings("Minor findings", minor) if minor else "Minor findings: none."}

You are running unattended. Fix the blocking findings, and the minor ones where the fix is cheap and safe. If a finding is wrong, leave the code alone and treat it as resolved. Run the project's tests. Commit your work to this branch; do not push.

Finish by listing, in the reviewer's wording, the findings that are still true of the code: `unresolved_blocking` and `unresolved_minor`."""


def _strings(value: Any) -> list[str]:
    """A findings list from a session. Anything else must not read as "no findings"."""
    if not isinstance(value, list):
        raise _Failed("a review session returned a malformed list of findings")
    return [str(item) for item in value if str(item).strip()]


def _findings(heading: str, items: list[str]) -> str:
    return f"{heading}:\n" + "\n".join(f"- {item}" for item in items)
