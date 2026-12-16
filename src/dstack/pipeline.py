"""One task, start to finish: implement, open a PR, review it, fix, merge, report.

A task is a single issue or a spec. A single issue is built by one session with
`implement_skill`; a spec by one main session with `implement_spec_skill`, whose
subagents build its tickets in parallel and merge them into the spec branch.
Everything after that is the same for both: one PR into the integration branch.

The implementing session reviews its own change inside. Once the pull request is open,
a fresh session that never saw the code being written reviews it and changes nothing;
its findings are posted on the PR, and only critical ones get one fix session. No
review follows the fix.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from dstack.agent import AgentRun
from dstack.config import Config
from dstack.github import DONE, FAILED, IN_PROGRESS, NEEDS_INFO, CiResult, Issue, PullRequest
from dstack.pause import format_reset
from dstack.runlog import PIPELINE_EVENT, AfterAgentStage, Status
from dstack.spec_progress import MERGE_PREFIX, TICKET_PREFIX, reported_tickets
from dstack.tasks import Task
from dstack.workspace import SpecBranch, branch_name, spec_branch_name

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
# The spec's main session. With background subagents Claude Code asks for the
# structured result at every turn end, so the session answers `in_progress` until
# it is finished; the agent port reads the last answer, and `in_progress` there
# means the session stopped before it finished.
SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        **IMPLEMENT_SCHEMA["properties"],
        "status": {"type": "string", "enum": ["in_progress", "done", "failed", "needs_info"]},
        "tickets": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "number": {"type": "integer"},
                    "merged": {"type": "boolean"},
                    "note": {"type": "string"},
                },
                "required": ["number", "merged"],
            },
        },
    },
    "required": [*IMPLEMENT_SCHEMA["required"], "tickets"],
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

# What a spec's failure comment lists as landed when the session reported no tickets.
_UNKNOWN = "unknown"

# How a CI result shows on the run's CI stage: no checks at all means there was no CI to run.
_CI_STAGE: dict[CiResult, Status] = {
    "green": "done", "none": "skipped", "red": "failed", "timeout": "failed"
}  # fmt: skip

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
    def open_spec_branch(self, repo: str, branch: str, base: str) -> SpecBranch: ...


class AgentPort(Protocol):
    def run(
        self,
        prompt: str,
        cwd: Path,
        schema: dict[str, Any],
        model: str,
        log_path: Path,
        agents: dict[str, dict[str, str]] | None = None,
        system_prompt: str = "",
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
    ) -> None:
        self.config = config
        self.github = github
        self.workspace = workspace
        self.agent = agent
        self.runs_dir = runs_dir

    def run(self, repo: str, task: Task) -> Outcome:
        """Take one task from `ready-for-agent` to done, needs-info or failed.

        Never raises: whatever goes wrong becomes a failed outcome.
        """
        issue = task.issue
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        log_path = self.runs_dir / repo.replace("/", "--") / f"issue-{issue.number}-{stamp}.log"
        name = spec_branch_name if task.is_spec else branch_name
        run = _Run(self, repo, task, name(issue.number, issue.title), log_path)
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
        self, pipeline: Pipeline, repo: str, task: Task, branch: str, log_path: Path
    ) -> None:
        self.p = pipeline
        self.repo = repo
        self.task = task
        self.issue = task.issue
        # Every issue the task labels and closes: the spec first, then its tickets.
        self.issues = (task.issue, *task.tickets)
        self.branch = branch
        self.log_path = log_path
        self.base = pipeline.config.integration_branch
        self.worktree: Path | None = None
        self.pr: PullRequest | None = None
        self.unpushed = False
        self._text: str | None = None
        # A spec's tickets merged into the spec branch, and why others were not.
        self.landed: set[int] = set()
        self.notes: dict[int, str] = {}
        # Whether the spec session reported its tickets; when it did not (it crashed
        # or hit the usage limit), which tickets landed is not known.
        self.reported = False
        # On a rerun that continues an earlier run's spec branch: the tickets that
        # run left on it, or None when they are not known.
        self.kept: set[int] | None = None
        self.reused = False
        self._comments: dict[int, list[tuple[str, str]]] = {}

    # -- the happy path -----------------------------------------------------
    def work(self) -> Outcome:
        github, number = self.p.github, self.issue.number
        for issue in self.issues:
            github.set_state(self.repo, issue.number, IN_PROGRESS)
        implemented = self._spec_session() if self.task.is_spec else self._issue_session()
        status = implemented.get("status")
        if status == "needs_info":
            questions = str(implemented.get("questions") or implemented.get("summary") or "")
            github.comment(
                self.repo, number,
                "The agent needs more information before it can start:\n\n"
                f"{questions}\n\nAnswer here, then re-add `ready-for-agent`.",
            )  # fmt: skip
            for issue in self.issues:
                github.set_state(self.repo, issue.number, NEEDS_INFO)
            return self._outcome("needs-info", "the agent asked for more information")
        summary = implemented.get("summary") or "no explanation given"
        if self.task.is_spec:
            self._read_tickets(implemented)
        if status == "in_progress":
            raise _Failed(f"the session ended before it finished: {summary}")
        if status != "done":
            raise _Failed(f"the agent could not finish: {summary}")
        if self.task.is_spec:
            self._check_merged()

        pr = self._open_pr(_pr_body(self.task, implemented))
        self._review_and_fix(pr)
        return self._merge(pr)

    def _issue_session(self) -> dict[str, Any]:
        """A single issue: one session with the implement skill on a fresh branch."""
        config = self.p.config
        self.worktree = self.p.workspace.create_worktree(self.repo, self.branch, self.base)
        return self._session(
            self._implement_prompt(), IMPLEMENT_SCHEMA, config.model,
            agents=_issue_subagent_types(config),
        ).output  # fmt: skip

    def _spec_session(self) -> dict[str, Any]:
        """A spec: one main session with implement-spec on the spec branch; its
        subagents run on the models of their roles."""
        config = self.p.config
        self.worktree, self.reused = self.p.workspace.open_spec_branch(
            self.repo, self.branch, self.base
        )
        if self.reused:
            self.kept = self._landed_last_time()
            self.landed |= self.kept or set()
        return self._session(
            self._spec_prompt(), SPEC_SCHEMA, config.model,
            agents=_subagent_types(config), system_prompt=_tracker_rules(self.repo),
        ).output  # fmt: skip

    def _landed_last_time(self) -> set[int] | None:
        """The tickets an earlier run left on the spec branch, from the newest
        failure comment that lists them."""
        line = re.compile(rf"^Landed on `{re.escape(self.branch)}`: (.*)$", re.MULTILINE)
        tickets = {ticket.number for ticket in self.task.tickets}
        for _, body in reversed(self._allowed_comments(self.issue)):
            found = line.search(body)
            if found and found.group(1).startswith(_UNKNOWN):
                return None
            if found:
                return {int(n) for n in re.findall(r"#(\d+)", found.group(1))} & tickets
        return None

    def _read_tickets(self, implemented: dict[str, Any]) -> None:
        """Which tickets the spec session merged into the spec branch."""
        tickets = reported_tickets(implemented)
        if tickets is None:
            return
        self.reported = True
        for number, (merged, note) in tickets.items():
            if merged:
                self.landed.add(number)
            elif note:
                self.notes[number] = note

    def _not_landed(self) -> list[int]:
        return [ticket.number for ticket in self.task.tickets if ticket.number not in self.landed]

    def _listed(self, numbers: list[int]) -> str:
        return ", ".join(
            f"#{n} ({self.notes[n]})" if n in self.notes else f"#{n}" for n in numbers
        )

    def _check_merged(self) -> None:
        """A finished spec has every ticket merged into the spec branch."""
        missing = self._not_landed()
        if missing:
            raise _Failed(f"tickets not merged into the spec branch: {self._listed(missing)}")

    # The post-implementation stage, the same for a single issue and a spec: PR,
    # PR review, critical-only fix, CI, merge.
    def _open_pr(self, body: str) -> PullRequest:
        """Push the branch and open its pull request into the integration branch."""
        github, workspace = self.p.github, self.p.workspace
        assert self.worktree is not None
        if workspace.commits_ahead(self.worktree, self.base) == 0:
            raise _Failed("the agent reported success but committed nothing")
        self._record("pr", "running")
        workspace.push(self.worktree, self.branch)
        self.pr = github.find_pr(self.repo, self.branch, self.base)
        if self.pr is None:
            title = f"{self.issue.title} (#{self.issue.number})"
            self.pr = github.create_pr(self.repo, self.branch, self.base, title, body)
        elif self.pr.body != body:
            # An earlier run's PR: it now describes this run's session.
            github.edit_pr_body(self.repo, self.pr.number, body)
        self._record("pr", "done", self.pr.url)
        return self.pr

    def _review_and_fix(self, pr: PullRequest) -> None:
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

    def _merge(self, pr: PullRequest) -> Outcome:
        """Wait for CI, merge when it is green or absent, and report."""
        github = self.p.github
        self._record("ci", "running", pr.url)
        ci = github.wait_for_ci(self.repo, pr.number, CI_TIMEOUT_MINUTES * 60)
        self._record("ci", _CI_STAGE[ci], pr.url)
        if ci == "red":
            raise _Failed("CI failed on the pull request", pr)
        if ci == "timeout":
            raise _Failed(f"CI did not finish within {CI_TIMEOUT_MINUTES} minutes", pr)
        self._record("merge", "running", pr.url)
        github.merge_pr(self.repo, pr.number)
        self._record("merge", "done", pr.url)
        return self.finish([])

    def finish(self, warnings: list[str]) -> Outcome:
        """Everything after the merge. The work is in, so each step is best-effort."""
        github, number = self.p.github, self.issue.number
        pr = self.pr
        assert pr is not None
        self._attempt(warnings, "update the release pull request", self._update_release_pr)
        for issue in self.issues:
            self._attempt(
                warnings, f"set the `{DONE}` label on #{issue.number}",
                lambda n=issue.number: github.set_state(self.repo, n, DONE),
            )  # fmt: skip
        note = f"Merged into `{self.base}`: {pr.url}"
        if warnings:
            note += "\n\nBut dstack could not " + "; could not ".join(warnings) + "."
        try:
            github.comment(self.repo, number, note)
        except Exception:  # noqa: BLE001
            pass
        for ticket in self.task.tickets:
            try:
                github.comment(
                    self.repo, ticket.number,
                    f"Merged into `{self.base}` with spec #{number}: {pr.url}",
                )  # fmt: skip
            except Exception:  # noqa: BLE001
                pass
        detail = f"merged into {self.base}"
        if warnings:
            detail += f" (could not {'; could not '.join(warnings)})"
        return self._outcome("done", detail)

    def _update_release_pr(self) -> None:
        self._record("release", "running")
        try:
            url = self._list_in_release_pr()
        except Exception:
            self._record("release", "failed")
            raise
        self._record("release", "done", url)

    def _list_in_release_pr(self) -> str:
        """List the issues in the release pull request, opening it if need be; its address."""
        github, config = self.p.github, self.p.config
        head, base = config.integration_branch, config.release_branch
        release = github.find_pr(self.repo, head, base)
        existing = release.body if release is not None else ""
        body = existing
        for issue in self.issues:
            body = release_body(body, issue)
        if release is None:
            return github.create_pr(self.repo, head, base, f"Release: {head} → {base}", body).url
        if body != release.body:
            github.edit_pr_body(self.repo, release.number, body)
        return release.url

    # -- the failure path -----------------------------------------------------
    def fail(self, reason: str, pr: PullRequest | None) -> Outcome:
        """Save what there is, label the issue and say why. Never raises."""
        github, workspace, number = self.p.github, self.p.workspace, self.issue.number
        pr = pr or self.pr  # a session failing after the PR was opened leaves it open
        pushed = False
        if self.worktree is not None:
            try:
                if workspace.commits_ahead(self.worktree, self.base) > 0:
                    self.unpushed = True
                    workspace.push(self.worktree, self.branch)
                    self.unpushed, pushed = False, True
            except Exception:  # noqa: BLE001 - the commits stay in dstack's clone
                pass
        if pr is None and self.task.is_spec:
            # The spec branch outlives a failed run, and so does its PR: name it.
            try:
                pr = github.find_pr(self.repo, self.branch, self.base)
            except Exception:  # noqa: BLE001
                pass
            self.pr = self.pr or pr
        lines = [f"The agent run failed: {reason}", ""]
        if self.task.is_spec and not self.reported:
            lines += [
                f"Landed on `{self.branch}`: {_UNKNOWN}, the session ended without reporting "
                "its tickets; a rerun checks the branch history.",
                "",
            ]
        elif self.task.is_spec:
            landed = [t.number for t in self.task.tickets if t.number in self.landed]
            lines.append(f"Landed on `{self.branch}`: {self._listed(landed) or 'none'}")
            if missing := self._not_landed():
                lines.append(f"Not landed: {self._listed(missing)}")
            lines.append("")
        lines.append(f"Log: `{self.log_path}`")
        if pr is not None:
            lines.append(f"Pull request (left open): {pr.url}")
        elif pushed:
            lines.append(f"Commits so far are on branch `{self.branch}`.")
        elif self.unpushed:
            lines.append(
f"Commits so far could not be pushed; they are kept on branch "
                f"`unpushed/{self.branch}` in dstack's private clone."
            )
        if self.task.is_spec:
            retry = (
                f"Re-add `ready-for-agent` to the spec to continue on `{self.branch}`: "
                "the tickets that landed are kept and only the others are redone."
            )
        else:
            retry = "Re-add `ready-for-agent` to retry."
        lines += ["", retry]
        outcome = self._outcome("failed", reason)
        for issue in self.issues:
            try:
                github.set_state(self.repo, issue.number, FAILED)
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
    def _record(self, stage: AfterAgentStage, status: Status, url: str | None = None) -> None:
        """Write a step taken after the sessions into the run's log, where the run read
        finds it. Best-effort: the log is for reading the run, never a reason to fail it."""
        event = {"type": PIPELINE_EVENT, "stage": stage, "status": status, "url": url}
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as log:
                log.write(json.dumps(event) + "\n")
        except OSError:
            pass

    def _session(
        self,
        prompt: str,
        schema: dict[str, Any],
        model: str,
        agents: dict[str, dict[str, str]] | None = None,
        system_prompt: str = "",
    ) -> AgentRun:
        assert self.worktree is not None
        run = self.p.agent.run(
            prompt, self.worktree, schema, model, self.log_path,
            agents=agents, system_prompt=system_prompt,
        )  # fmt: skip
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
        """The issue, or the spec and every ticket, each with its allowlisted discussion."""
        if self._text is None:
            parts = [self._one_issue_text(self.issue, f"# {self.issue.title} (#{self.issue.number})")]
            parts += [
                self._one_issue_text(ticket, f"## Ticket #{ticket.number}: {ticket.title}")
                for ticket in self.task.tickets
            ]
            self._text = "\n\n".join(parts)
        return self._text

    def _one_issue_text(self, issue: Issue, heading: str) -> str:
        """The issue under `heading`, with its allowlisted discussion."""
        text = f"{heading}\n\n{issue.body.strip() or '(no description)'}"
        comments = self._allowed_comments(issue)
        if comments:
            text += f"\n\n### Discussion on #{issue.number}\n"
            for author, body in comments:
                text += f"\n**{author}:**\n{body.strip()}\n"
        return text

    def _allowed_comments(self, issue: Issue) -> list[tuple[str, str]]:
        """The issue's comments by allowlisted authors, read once per run."""
        if issue.number not in self._comments:
            allowed = {name.lower() for name in self.p.config.allowlist}
            self._comments[issue.number] = [
                (author, body)
                for author, body in self.p.github.issue_comments(self.repo, issue.number)
                if author.lower() in allowed
            ]
        return self._comments[issue.number]

    def _branch_note(self) -> str:
        """Where the spec session starts: a fresh branch, or an earlier run's."""
        if not self.reused:
            return f"The integration branch is `{self.branch}`, created from `{self.base}`; your working directory is a git worktree on it, in dstack's private clone."
        note = f"The integration branch `{self.branch}` already exists from an earlier run of this spec; your working directory is a git worktree on it as that run pushed it, in dstack's private clone."
        if self.kept is None:
            return note + " Before you start, check its history to see which tickets are already merged into it; keep those, report them as merged, and build only the unfinished ones."
        kept = ", ".join(f"#{n}" for n in sorted(self.kept)) or "none"
        todo = ", ".join(f"#{n}" for n in self._not_landed()) or "none"
        return note + f" Tickets already merged into it: {kept}. Keep them, do not redo them, and report them as merged. Build only the unfinished tickets: {todo}."

    def _what(self) -> str:
        """What the change implements, for the review and fix prompts."""
        if self.task.is_spec:
            tickets = ", ".join(f"#{ticket.number}" for ticket in self.task.tickets)
            return f"spec #{self.issue.number} of {self.repo} and its tickets {tickets}"
        return f"GitHub issue #{self.issue.number} of {self.repo}"

    def _spec_prompt(self) -> str:
        tickets = ", ".join(f"#{ticket.number}" for ticket in self.task.tickets)
        return f"""/{self.p.config.implement_spec_skill} Implement spec #{self.issue.number} of {self.repo} ("{self.issue.title}") and its tickets {tickets}.

<spec>
{self._issue_text()}
</spec>

You are running unattended; nobody can answer questions during this session.

- {self._branch_note()} Merge every ticket into it. Do not push, do not open a pull request, and do not change any issue's labels: dstack does all of that.
- Decide open questions yourself, as a reasonable engineer on this project would, and list each decision you made on your own in `decisions`, one sentence each.
- Only if it is truly unclear what the spec asks for, change nothing and finish with status `needs_info`, putting your questions in `questions`.
- If you cannot finish, finish with status `failed` and explain why in `summary`.
- Otherwise finish with status `done` and a short `summary` of what the spec changed; it becomes the pull request description, with your decisions under it.
- In `tickets`, report every ticket with whether it was merged into `{self.branch}`, and a short `note` for one that was not.

Subagents, roles and models (dstack sets these; follow them exactly):
- Every implementer subagent: Agent tool with subagent_type "ticket-implementer", run_in_background true, isolation "worktree", and a description that starts with "{TICKET_PREFIX}<number>: ".
- Every merger subagent: subagent_type "ticket-merger", description starting with "{MERGE_PREFIX}<number>: ".
- When the code-review skill launches its reviewer subagents: subagent_type "spec-reviewer", description starting with "Review: ".
- The one subagent that fixes the review findings: subagent_type "spec-fixer", description starting with "Fix: ".
Do not pass a `model` parameter to the Agent tool; the subagent types carry their models.

Your structured result: each time your turn ends while background subagents are still running, you may be asked for it. Until every ticket is merged (or has failed), the code review and the fix are done and the worktrees are cleaned up, answer with status "in_progress". When everything is finished, call the StructuredOutput tool once more with the final status, summary, decisions and tickets; dstack reads only that last one.

A separate review of the pull request follows this session."""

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

- When the change is complete and committed, start one reviewing sub-agent, and only one, with subagent_type "issue-reviewer", on the changes since `origin/{self.base}`. Give it the issue and ask for the findings that are real. Do not run a review skill or other reviewers as well, and do not review a second time after fixing.
- Have what must not be merged as it is fixed (a bug, broken or failing tests, a requirement of the issue that is missing, a security problem, data loss), and the smaller findings where the fix is cheap and safe: if there is anything to fix, start one sub-agent with subagent_type "issue-fixer", give it the findings to fix, and have it run the project's tests and commit the fixes to this branch. If a finding is wrong, leave the code alone.
- Do not pass a `model` parameter to the Agent tool; the subagent types carry their models.
- A separate review of the pull request follows this session."""

    def _review_prompt(self, pr: PullRequest) -> str:
        return f"""/{self.p.config.review_skill} Review pull request {pr.url}: the changes on branch `{self.branch}` since `origin/{self.base}`. They implement {self._what()}.

<issue>
{self._issue_text()}
</issue>

You are running unattended. Report only: do not change, commit or push anything.

Sort every finding into one of two lists:
- `critical`: the change must not be merged as it is. A bug, broken or failing tests, a requirement of the issue that is missing, a security problem, data loss.
- `other`: worth noting, but fine to merge.

Make each finding one self-contained sentence naming the file and the problem. Return empty lists if there is nothing to report."""

    def _fix_prompt(self, critical: list[str]) -> str:
        return f"""A reviewer examined pull request {self.pr.url if self.pr else ""}: the changes on branch `{self.branch}` (since `origin/{self.base}`), which implement {self._what()}.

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


def _pr_body(task: Task, implemented: dict[str, Any]) -> str:
    """The PR description: what it implements, the session's summary and the
    decisions it made on its own."""
    if task.is_spec:
        lines = [f"- #{ticket.number}: {ticket.title}" for ticket in task.tickets]
        head = f"Implements spec #{task.number} and its tickets:\n" + "\n".join(lines)
    else:
        head = f"Implements #{task.number}."
    body = f"{head}\n\n{implemented.get('summary') or ''}".strip()
    decisions = implemented.get("decisions")
    if isinstance(decisions, list):
        lines = [str(item) for item in decisions if str(item).strip()]
        if lines:
            body += "\n\n" + _findings("Decisions the agent made on its own", lines)
    return body


def _issue_subagent_types(config: Config) -> dict[str, dict[str, str]]:
    """A single issue's implementing session's subagent types: the review inside it
    and the fixes of that review's findings, each on its role's model."""
    return {
        "issue-reviewer": {
            "description": "Reviews the issue's finished change before the session ends. Report only, change nothing.",
            "prompt": "You are the reviewing sub-agent of an implementing session. Review exactly the change you are asked to review against its issue and report the findings that are real. Change nothing.",
            "model": config.review_model,
        },
        "issue-fixer": {
            "description": "Fixes the findings of the review inside implementation on the issue's branch.",
            "prompt": "You are the fixing sub-agent of an implementing session. Fix the review findings you are given on the current branch and nothing else, keep the tests green, commit. Never push.",
            "model": config.fix_model,
        },
    }


def _subagent_types(config: Config) -> dict[str, dict[str, str]]:
    """The spec session's subagent types, one per role, each on its role's model.

    The Agent tool's own `model` parameter takes only aliases, so a configured
    model id reaches a subagent through its type."""
    return {
        "ticket-implementer": {
            "description": "Implements one ticket of a spec in its own worktree and branch (implement-spec implementer subagent).",
            "prompt": "You are an implementer subagent of the implement-spec skill. Do exactly the task you are given: one ticket, in your own worktree on your own branch, test-first with the tdd skill. Commit your work. Never push.",
            "model": config.implement_model,
        },
        "ticket-merger": {
            "description": "Merges one finished ticket branch into the spec's integration branch (implement-spec merger subagent).",
            "prompt": "You are a merger subagent of the implement-spec skill. Merge the ticket branch you are given into the integration branch, resolve conflicts, make sure the tests pass, commit. Never push.",
            "model": config.implement_model,
        },
        "spec-reviewer": {
            "description": "Reviews the integration branch along one axis for the code-review skill. Report only, change nothing.",
            "prompt": "You are a reviewer subagent of the code-review skill. Review exactly what you are asked to review and report findings. Change nothing.",
            "model": config.review_model,
        },
        "spec-fixer": {
            "description": "Fixes the findings of the spec's code review on the integration branch.",
            "prompt": "You are the fixing subagent of the implement-spec skill. Fix the review findings you are given on the integration branch, keep the tests green, commit. Never push.",
            "model": config.fix_model,
        },
    }


def _tracker_rules(repo: str) -> str:
    """How the skills reach the issue tracker, for repos that never ran
    /setup-matt-pocock-skills; appended to the spec session's system prompt."""
    return f"""## Agent skills (provided by dstack)

### Issue tracker

Issues and specs for this repo live as GitHub issues in {repo}. Use the `gh` CLI, read-only: read an issue with `gh issue view <number> --json number,title,body,labels,comments`; a spec's tickets are its sub-issues (`gh api repos/{repo}/issues/<spec>/sub_issues`). A ticket lists its blockers in its `## Blocked by` section.

Work is closed through a pull request that dstack opens after this session ends. So: do not open, mark ready or merge any PR, do not push, do not comment on, label or close issues. "Resolve each ticket the way the issue tracker closes work" means: have it merged into the integration branch and report it in your final result.

### Triage labels

Defaults: needs-triage, needs-info, ready-for-agent, ready-for-human, wontfix. Not used in this session.

### Domain docs

Single-context: read GLOSSARY.md and docs/adr/ if the repo has them."""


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
