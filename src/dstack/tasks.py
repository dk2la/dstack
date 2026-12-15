"""Tasks: what one run works, either a spec with its tickets or a single issue."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from dstack.github import Issue


@dataclass(frozen=True)
class Task:
    """A spec (a parent issue with its open sub-issues, the tickets) or a single issue.

    A single issue has no tickets. The task is known by its issue: the spec's
    parent issue, or the single issue itself.
    """

    issue: Issue
    tickets: tuple[Issue, ...] = ()

    @property
    def number(self) -> int:
        return self.issue.number

    @property
    def is_spec(self) -> bool:
        return bool(self.tickets)


class SubIssues(Protocol):
    def sub_issues(self, repo: str, number: int) -> list[Issue]: ...
    def parent(self, repo: str, number: int) -> Issue | None: ...


def queued_tasks(github: SubIssues, repo: str, ready: Iterable[Issue]) -> list[Task]:
    """The tasks the repo's `ready-for-agent` issues make, in the order given.

    An issue with open sub-issues is a spec. An issue whose parent is open is a
    ticket of that spec and never a task of its own, whatever its labels. Anything
    else is a single issue.
    """
    tasks: list[Task] = []
    for issue in ready:
        parent = github.parent(repo, issue.number)
        if parent is not None and parent.state == "open":
            continue
        tickets = tuple(github.sub_issues(repo, issue.number))
        tasks.append(Task(issue, tickets))
    return tasks
