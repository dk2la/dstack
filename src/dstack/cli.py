"""The `dstack` command: add, watch and status."""

from __future__ import annotations

import argparse
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from dstack import config as cfg
from dstack.agent import Agent
from dstack.board import Board
from dstack.config import Config, ConfigError
from dstack.github import DONE, FAILED, IN_PROGRESS, NEEDS_INFO, READY, GitHub, GitHubError, GitHubReader, Issue
from dstack.notify import Notifier
from dstack.pause import format_reset, read_pause
from dstack.pipeline import Pipeline
from dstack.tasks import queued_tasks
from dstack.ui import DEFAULT_PORT, BoardSource, PortUnavailable, UiServer
from dstack.usage import Limits, ask_claude, limits_line, read_limits
from dstack.watcher import (
    AlreadyRunning,
    Reporter,
    Watcher,
    oldest_first,
    queue_note,
    resolver,
    watcher_lock,
)
from dstack.workspace import Workspace, WorkspaceError

RECENT_RESULTS = 5
PAUSE_FILE = "paused-until"  # in the state directory, next to the watcher lock


class SetupGitHub(Protocol):
    def default_branch(self, repo: str) -> str: ...
    def ensure_labels(self, repo: str) -> list[str]: ...
    def branch_exists(self, repo: str, branch: str) -> bool: ...
    def create_branch(self, repo: str, branch: str, from_branch: str) -> None: ...
    def protect_branch(self, repo: str, branch: str) -> str | None: ...


class Cloner(Protocol):
    def ensure_clone(self, repo: str) -> Path: ...


def add_repo_command(
    repo: str,
    config_path: Path,
    github: SetupGitHub,
    workspace: Cloner,
    say: Callable[[str], Any] = print,
) -> int:
    """Set a repo up for the watcher, then register it. Safe to repeat."""
    if not cfg.REPO_PATTERN.match(repo):
        say(f"error: {repo!r} is not an owner/repo name")
        return 2
    try:
        config = cfg.load_config(config_path)
        develop, release = config.integration_branch, config.release_branch

        default = github.default_branch(repo)
        if not default:
            say(f"error: {repo} has no commits yet; push an initial commit first")
            return 1
        clone = workspace.ensure_clone(repo)
        say(f"cloned to {clone}")

        created = github.ensure_labels(repo)
        say(f"labels created: {', '.join(created)}" if created else "labels already present")

        has_release = github.branch_exists(repo, release)
        if github.branch_exists(repo, develop):
            say(f"branch {develop} already exists")
        else:
            source = release if has_release else default
            github.create_branch(repo, develop, source)
            say(f"branch {develop} created from {source}")

        if not has_release:
            say(
                f"warning: {repo} has no `{release}` branch (its default is `{default}`), "
                f"so nothing was protected and no release pull request can be opened. "
                f"Set release_branch in {config_path.name} if that is your release branch."
            )
        else:
            refusal = github.protect_branch(repo, release)
            if refusal is None:
                say(f"branch {release} protected: changes need a pull request")
            else:
                say(
                    f"warning: GitHub refused to protect `{release}`: {refusal}\n"
                    f"         dstack itself never pushes or merges there, "
                    f"but nothing else enforces it."
                )

        if cfg.add_repo(config_path, repo):
            say(f"registered {repo} in {config_path}")
        else:
            say(f"{repo} was already registered")
        return 0
    except (GitHubError, WorkspaceError, ConfigError) as error:
        say(f"error: {error}")
        return 1


def status_report(
    config: Config,
    github: GitHubReader,
    *,
    pause_file: Path | None = None,
    clock: Callable[[], float] = time.time,
    limits: Limits | None = None,
) -> str:
    """Each repo's queue, running task and recent results.

    Opens with the Claude account's `limits` in one line, when they were read, then
    the watcher's pause, if `pause_file` records one that has not ended.
    """
    head = [limits_line(limits)] if limits is not None else []
    if not config.repos:
        return "\n".join([*head, "No repos registered. Add one with: dstack add owner/repo"])
    lines: list[str] = [*head]
    paused_until = read_pause(pause_file) if pause_file is not None else None
    if paused_until is not None and clock() < paused_until:
        lines += [
            f"Watcher paused until {format_reset(paused_until)}: the subscription usage "
            "limit was hit; no repo starts a task until then",
            "",
        ]
    for repo in config.repos:
        lines.append(repo)
        try:
            lines += _repo_status(repo, config.allowlist, github)
        except GitHubError as error:
            lines.append(f"  unreachable: {error}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _repo_status(repo: str, allowlist: Sequence[str], github: GitHubReader) -> list[str]:
    queue = queued_tasks(github, repo, oldest_first(github.list_issues(repo, READY)))
    running = github.list_issues(repo, IN_PROGRESS)
    results = [
        (label, issue)
        for label, state in ((DONE, "all"), (FAILED, "open"), (NEEDS_INFO, "open"))
        for issue in github.list_issues(repo, label, state)
    ]
    results.sort(key=lambda pair: pair[1].updated_at, reverse=True)

    resolved = resolver(github, repo)
    lines = ["  Queue"]
    for task in queue:
        note = queue_note(task, allowlist, resolved)
        count = len(task.tickets)
        kind = f"  [spec, {count} ticket{'' if count == 1 else 's'}]" if task.is_spec else ""
        line = f"    #{task.number} {task.issue.title}{kind}"
        lines.append(line + (f"  ({note})" if note else ""))
    if not queue:
        lines.append("    (empty)")
    lines.append("  Running")
    lines += [f"    #{issue.number} {issue.title}" for issue in running] or ["    (nothing)"]
    lines.append("  Recent results")
    lines += [
        f"    #{issue.number} {issue.title}  [{label}]"
        for label, issue in results[:RECENT_RESULTS]
    ] or ["    (none)"]
    return lines


class PollLoop(Protocol):
    def run(self, once: bool = False) -> None: ...


def _open_quietly(open_browser: Callable[[str], Any], url: str) -> None:
    try:
        open_browser(url)
    except Exception:  # noqa: BLE001 - the address is printed; the page is optional
        pass


def run_watch(
    config: Config,
    watcher: PollLoop,
    notifier: Reporter,
    home: Path,
    *,
    once: bool = False,
    ui_port: int | None = None,
    board: BoardSource | None = None,
    runs_dir: Path | None = None,
    open_browser: Callable[[str], Any] = webbrowser.open,
) -> int:
    """Run the watcher under its lock; with `ui_port`, serve `board` for as long as it runs.

    The page's run diagrams are read from the logs in `runs_dir`.
    """
    server: UiServer | None = None
    if ui_port is not None:
        if board is None:
            raise ValueError("the page needs a board to serve")
        # Bound before the lock and before any polling: no watcher without its page.
        try:
            server = UiServer(board, ui_port, runs_dir)
        except PortUnavailable as error:
            notifier.line(f"error: {error}. Choose another one with --port N.")
            return 1
    try:
        with watcher_lock(home / "watch.lock"):
            every = "one pass" if once else f"every {config.poll_interval_seconds}s"
            notifier.line(f"watching {', '.join(config.repos)} ({every})")
            if server is not None:
                server.start()
                notifier.line(f"page: {server.url}")
                # On its own thread: a browser that blocks must not hold up polling.
                threading.Thread(
                    target=_open_quietly,
                    args=(open_browser, server.url),
                    name="dstack-open-browser",
                    daemon=True,
                ).start()
            watcher.run(once=once)
    except AlreadyRunning as error:
        notifier.line(f"error: {error}")
        return 1
    finally:
        if server is not None:
            server.close()
    return 0


def watch_command(once: bool, ui_port: int | None = None) -> int:
    config = cfg.load_config(cfg.config_path())
    notifier = Notifier()
    if not config.repos:
        notifier.line("no repos registered; add one with: dstack add owner/repo")
        return 1
    home = cfg.state_dir()
    github, workspace, agent = GitHub(), Workspace(home), Agent()
    runs_dir = cfg.runs_dir()
    pipeline = Pipeline(config, github, workspace, agent, runs_dir)
    # Only the page needs the board: without --ui nothing refreshes it and GitHub is not asked.
    # The page shows the Claude account's limits, read once per pass with the board.
    board = (
        Board(config, github, runs_dir, limits=lambda: read_limits(ask_claude, runs_dir))
        if ui_port is not None
        else None
    )
    watcher = Watcher(
        config, github, workspace, agent, pipeline.run, notifier,
        on_pass_end=board.refresh if board else None, pause_file=home / PAUSE_FILE,
    )  # fmt: skip

    def interrupt(*_: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    return run_watch(
        config, watcher, notifier, home,
        once=once, ui_port=ui_port, board=board, runs_dir=runs_dir,
    )  # fmt: skip


def missing_tools(command: str, which: Callable[[str], Any] = shutil.which) -> list[str]:
    """What must be installed before `command` can work, as messages for the user."""
    problems = []
    if not which("git"):
        problems.append("git is not installed")
    if not which("gh"):
        problems.append("the GitHub CLI (gh) is not installed: https://cli.github.com")
    if command == "watch" and not which("claude"):
        problems.append("Claude Code (claude) is not installed: https://claude.com/claude-code")
    return problems


def _signed_out_of_github() -> bool:
    try:
        done = subprocess.run(["gh", "auth", "status"], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False  # let the real call report what is wrong
    return done.returncode != 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="dstack",
        description="Watch GitHub issues and run Claude agents to implement them.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="register a repo and set it up for the watcher")
    add.add_argument("repo", metavar="owner/repo")
    watch = commands.add_parser("watch", help="poll the registered repos and work their queues")
    watch.add_argument("--once", action="store_true", help="do a single pass, then exit")
    watch.add_argument(
        "--ui", action="store_true",
        help="also serve a local web page while the watcher runs, and open it in the browser",
    )  # fmt: skip
    watch.add_argument(
        "--port", type=int, metavar="N",
        help=f"the page's port, with --ui (default {DEFAULT_PORT})",
    )  # fmt: skip
    commands.add_parser("status", help="show each repo's queue, running task and recent results")
    args = parser.parse_args(argv)
    if args.command == "watch":
        if args.port is not None and not args.ui:
            watch.error("--port needs --ui")
        args.ui_port = (DEFAULT_PORT if args.port is None else args.port) if args.ui else None
    return args


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)

    problems = missing_tools(args.command)
    if not problems and _signed_out_of_github():
        problems = ["the GitHub CLI is not signed in: run `gh auth login`"]
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        sys.exit(1)

    try:
        if args.command == "add":
            code = add_repo_command(
                args.repo, cfg.config_path(), GitHub(), Workspace(cfg.state_dir())
            )
        elif args.command == "watch":
            code = watch_command(args.once, args.ui_port)
        else:
            config = cfg.load_config(cfg.config_path())
            pause_file = cfg.state_dir() / PAUSE_FILE
            limits = read_limits(ask_claude, cfg.runs_dir())
            print(status_report(config, GitHub(), pause_file=pause_file, limits=limits))
            code = 0
    except ConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        code = 1
    sys.exit(code)
