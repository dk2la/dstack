"""One issue, start to finish: implement, open a PR, review it, fix, merge, report.

The implementing session reviews its own change inside. Once the pull request is open,
a fresh session that never saw the code being written reviews it and changes nothing;
its findings are posted on the PR, and only critical ones get one fix session. No
review follows the fix.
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
        # Open questions the session settled itself; they go into the PR description.
        "decisions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "summary", "questions", "decisions"],
}
# The PR review. Critical: a bug, broken tests, an unmet requirement, a security
# problem or data loss. Only critical findings block the merge.
REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "critical": {"type": "array", "items": {"type": "string"}},
        "other": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["critical", "other"],
}
FIX_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"unresolved_critical": {"type": "array", "items": {"type": "string"}}},
    "required": ["unresolved_critical"],
}

# Agent sessions have no time limit; waiting for CI is the only wait that gives up.
CI_TIMEOUT_MINUTES = 30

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
        model: str,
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
        self.worktree: Path | None = None
        self.pr: PullRequest | None = None
        self.unpushed = False

    # -- the happy path -----------------------------------------------------
    def work(self) -> Outcome:
        github, workspace, number = self.p.github, self.p.workspace, self.issue.number
        github.set_state(self.repo, number, IN_PROGRESS)
        self.worktree = workspace.create_worktree(self.repo, self.branch, self.base)

        implemented = self._session(
            self._implement_prompt(), IMPLEMENT_SCHEMA, self.p.config.model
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

        pr = self.open_pr(_pr_body(number, implemented))
        self.review_and_fix(pr)
        return self.merge(pr)

    # The post-implementation stage: PR, PR review, critical-only fix, CI, merge.
    # Each step is its own method so a spec run can drive the same steps.
    def open_pr(self, body: str) -> PullRequest:
        """Push the branch and open its pull request into the integration branch."""
        github, workspace = self.p.github, self.p.workspace
        assert self.worktree is not None
        if workspace.commits_ahead(self.worktree, self.base) == 0:
            raise _Failed("the agent reported success but committed nothing")
        workspace.push(self.worktree, self.branch)
        self.pr = github.find_pr(self.repo, self.branch, self.base) or github.create_pr(
            self.repo, self.branch, self.base, f"{self.issue.title} (#{self.issue.number})", body
        )
        return self.pr

    def review_and_fix(self, pr: PullRequest) -> None:
        """One fresh review of the PR, all its findings posted on it, and one fix session
        when any are critical. Raises when critical findings are left after the fix."""
        github, config = self.p.github, self.p.config
        review = self._session(self._review_prompt(pr), REVIEW_SCHEMA, config.review_model).output
        critical, other = _strings(review.get("critical")), _strings(review.get("other"))
        github.comment_pr(self.repo, pr.number, _review_comment(critical, other))
        if not critical:
            return
        fix = self._session(self._fix_prompt(critical), FIX_SCHEMA, config.fix_model).output
        left = _strings(fix.get("unresolved_critical"))
        assert self.worktree is not None
        self.p.workspace.push(self.worktree, self.branch)
        if left:
            github.comment_pr(
                self.repo, pr.number, _findings("Critical findings left after the fix", left)
            )
            raise _Failed("critical review findings are left after the fix; see the pull request", pr)

    def merge(self, pr: PullRequest) -> Outcome:
        """Wait for CI, merge when it is green or absent, and report."""
        github = self.p.github
        ci = github.wait_for_ci(self.repo, pr.number, CI_TIMEOUT_MINUTES * 60)
        if ci == "red":
            raise _Failed("CI failed on the pull request", pr)
        if ci == "timeout":
            raise _Failed(f"CI did not finish within {CI_TIMEOUT_MINUTES} minutes", pr)
        github.merge_pr(self.repo, pr.number)
        return self.finish([])

    def finish(self, warnings: list[str]) -> Outcome:
        """Everything after the merge. The work is in, so each step is best-effort."""
        github, number = self.p.github, self.issue.number
        pr = self.pr
        assert pr is not None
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
    def _session(self, prompt: str, schema: dict[str, Any], model: str) -> AgentRun:
        assert self.worktree is not None
        run = self.p.agent.run(prompt, self.worktree, schema, model, self.log_path)
        if run.usage_limit_resets_at is not None:
            resets = run.usage_limit_resets_at
            raise _Failed(
                "the subscription usage limit was hit; the usage window resets at "
                f"{format_reset(resets)}, and dstack starts nothing until then",
                paused_until=resets,
            )
        if not run.ok:
            raise _Failed(run.error or "the agent session failed")
        return run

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
        return f"""/{self.p.config.implement_skill} Implement GitHub issue #{self.issue.number} of {self.repo}.

<issue>
{self._issue_text()}
</issue>

You are running unattended; nobody can answer questions during this session.

- Your working directory is a git worktree on branch `{self.branch}`, created from `{self.base}`. Work only inside it.
- Commit your work to this branch. Do not push, do not open a pull request, do not switch branches, and do not change the issue's labels: the caller does all of that.
- Decide open questions yourself, as a reasonable engineer on this project would, and list each decision you made on your own in `decisions`, one sentence each.
- Only if it is truly unclear what the issue asks for, change nothing and finish with status `needs_info`, putting your questions in `questions`.
- If you cannot finish for another reason, finish with status `failed` and explain why in `summary`.
- Otherwise finish with status `done` and a short `summary` of what you changed; it becomes the pull request description, with your decisions under it.

Review the finished change here, exactly once, before you finish:

- When the change is complete and committed, start one reviewing sub-agent, and only one, on the changes since `origin/{self.base}`. Give it the issue and ask for the findings that are real. Do not run a review skill or other reviewers as well, and do not review a second time after fixing.
- Fix what must not be merged as it is (a bug, broken or failing tests, a requirement of the issue that is missing, a security problem, data loss), and the smaller findings where the fix is cheap and safe. If a finding is wrong, leave the code alone. Run the project's tests and commit the fixes to this branch.
- A separate review of the pull request follows this session."""

    def _review_prompt(self, pr: PullRequest) -> str:
        return f"""/{self.p.config.review_skill} Review pull request {pr.url}: the changes on branch `{self.branch}` since `origin/{self.base}`. They implement GitHub issue #{self.issue.number} of {self.repo}.

<issue>
{self._issue_text()}
</issue>

You are running unattended. Report only: do not change, commit or push anything.

Sort every finding into one of two lists:
- `critical`: the change must not be merged as it is. A bug, broken or failing tests, a requirement of the issue that is missing, a security problem, data loss.
- `other`: worth noting, but fine to merge.

Make each finding one self-contained sentence naming the file and the problem. Return empty lists if there is nothing to report."""

    def _fix_prompt(self, critical: list[str]) -> str:
        return f"""A reviewer examined pull request {self.pr.url if self.pr else ""}: the changes on branch `{self.branch}` (since `origin/{self.base}`), which implement GitHub issue #{self.issue.number} of {self.repo}.

<issue>
{self._issue_text()}
</issue>

{_findings("Critical findings", critical)}

You are running unattended. Fix these critical findings and nothing else: leave every other part of the change as it is. If a finding is wrong, leave the code alone and treat it as resolved. Run the project's tests. Commit your work to this branch; do not push. No review follows this session.

Finish by listing, in the reviewer's wording, the critical findings that are still true of the code in `unresolved_critical`; an empty list if none are."""


def _strings(value: Any) -> list[str]:
    """A findings list from a session. Anything else must not read as "no findings"."""
    if not isinstance(value, list):
        raise _Failed("a review session returned a malformed list of findings")
    return [str(item) for item in value if str(item).strip()]


def _pr_body(number: int, implemented: dict[str, Any]) -> str:
    """The PR description: the session's summary and the decisions it made on its own."""
    body = f"Implements #{number}.\n\n{implemented.get('summary') or ''}".strip()
    decisions = implemented.get("decisions")
    if isinstance(decisions, list):
        lines = [str(item) for item in decisions if str(item).strip()]
        if lines:
            body += "\n\n" + _findings("Decisions the agent made on its own", lines)
    return body


def _review_comment(critical: list[str], other: list[str]) -> str:
    """Every finding of the PR review, in one comment."""
    if not critical and not other:
        return "PR review: no findings."
    parts = ["PR review findings."]
    if critical:
        parts.append(_findings("Critical (to be fixed before merging)", critical))
    if other:
        parts.append(_findings("Other (not fixed by dstack)", other))
    return "\n\n".join(parts)


def _findings(heading: str, items: list[str]) -> str:
    return f"{heading}:\n" + "\n".join(f"- {item}" for item in items)
