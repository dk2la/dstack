# dstack

A CLI that watches GitHub issues in the repos you register, runs headless Claude agents to implement them, reviews the result, merges it into `develop`, and tells you. It holds no knowledge about the target projects: they stay plain code and READMEs.

## Install

Requirements: [uv](https://docs.astral.sh/uv/), the [GitHub CLI](https://cli.github.com/) logged in (`gh auth login`, with the `repo` scope), and [Claude Code](https://claude.com/claude-code) logged in, with the skills named in `dstack.toml` installed.

```sh
git clone <this repo> && cd dstack
uv sync
uv run dstack --help
```

Run every command from this directory with `uv run dstack …`.

## Commands

| Command | What it does |
|---|---|
| `dstack add owner/repo` | Registers the repo, clones it privately, creates missing labels and `develop`, tries to protect `master`. Safe to repeat. |
| `dstack watch` | Polls every 60s and works the queue. `--once` does a single pass and exits when its tasks finish. `--ui` also serves a local page (see below); `--port N` chooses its port. |
| `dstack status` | Read-only view of each repo's queue, running task and recent results. |

Stop the watcher with Ctrl-C. Running agent sessions are ended and their issues become `agent-failed`.

### The page

`dstack watch --ui` runs the watcher as usual and also serves a read-only web page at `http://localhost:4747` for as long as the watcher runs. The address is printed in the terminal and the page opens in your browser.

- `--port N` serves it on another port. It needs `--ui`.
- If the port is taken, the command says so and exits before the watcher starts.
- The page listens on this machine only, so there is no login.
- It stops when the watcher stops; with `--once`, when the pass finishes. A page that has lost the watcher says "Watcher not reachable" and keeps showing the last data it received.

The page is a board with four columns across every watched repo:

- **Queued**: every open `ready-for-agent` issue, oldest first, with the same notes `dstack status` gives: the open issues that block it, or that its author is not on the allowlist.
- **Working**: every open `agent-in-progress` issue.
- **Needs you**: everything waiting on your decision, in this order across all repos:
  1. open release pull requests (integration branch into release branch), the one whose body lists the most `Closes #N` issues first, then the oldest;
  2. pull requests left open by failed runs, that is, from the branches of open `agent-failed` issues;
  3. open `needs-info` issues.
- **Done**: every open `agent-done` issue. It leaves the column when its release is merged and the issue closes.

Each card shows its repo and title and links to GitHub: an issue card to the issue, a pull request card to the pull request. An issue card also links to its pull request when it has one: a queued, working or `needs-info` issue to the open pull request of its branch, a done issue to the release pull request that lists it. The **Project** filter shows one repo or all of them; the choice is remembered by your browser and only changes what you see, never what the watcher works.

The board is rebuilt once per watcher pass, so the page makes no GitHub calls of its own and the header says when the data was last refreshed. A repo that could not be reached keeps its last known cards and is marked unreachable.

The page follows your system's light or dark setting.

## Which issues are picked up

An issue is started when all of these hold:

- it is open and labelled `ready-for-agent`;
- its author is on the allowlist;
- every issue its body names as `Blocked by #N` is closed or `agent-done`;
- no other task is running in that repo.

The oldest eligible issue goes first. Different repos run in parallel. Only one watcher can run at a time.

## Label flow

```
ready-for-agent ──> agent-in-progress ──┬──> agent-done      merged into develop
                                        ├──> needs-info      the agent commented its questions
                                        └──> agent-failed    the issue comment says why
```

| Label | Meaning | What you do |
|---|---|---|
| `ready-for-agent` | Queued | Add it to queue an issue |
| `agent-in-progress` | An agent is on it | Wait |
| `agent-done` | Merged into `develop`; the issue stays open until the release is merged | Merge the release pull request when ready |
| `needs-info` | The issue was too vague | Answer in a comment, re-add `ready-for-agent` |
| `agent-failed` | The run failed, timed out, was interrupted, or was left with blocking review findings or red CI | Read the issue comment, then re-add `ready-for-agent` to retry |

There are no automatic retries. A retry starts fresh from `develop` and replaces the earlier attempt's branch.

## Branch flow

```
issue-<n>-<slug> ──PR, merged by dstack──> develop ──rolling PR, merged by you──> master
```

1. A worktree on `issue-<n>-<slug>` is created from `develop`, in dstack's private clone.
2. Claude implements the issue with the implement skill, in auto mode.
3. A separate, fresh Claude session reviews the change with the review skill. If it finds anything, one more session fixes it and reports what is still unresolved.
4. The branch is pushed and a pull request into `develop` is opened.
5. dstack merges it if no blocking finding is left and CI, if the repo has any, is green. Minor findings are merged anyway and recorded as a pull request comment. Otherwise the pull request stays open and the issue becomes `agent-failed`.
6. The rolling `develop` → `master` pull request is created or updated. It lists the included issues as `Closes #N`, so merging it closes them. Only you merge it.

dstack never pushes or merges to `master`, and never touches your own checkouts.

## Configuration

`dstack.toml`, in this directory:

| Setting | Default | Meaning |
|---|---|---|
| `repos` | `[]` | Repos to watch; `dstack add` appends here |
| `allowlist` | `["dk2la"]` | Only these users' issues trigger runs |
| `poll_interval_seconds` | `60` | Seconds between polls |
| `run_timeout_minutes` | `90` | Limit for one issue's whole run, CI wait included |
| `integration_branch` | `"develop"` | Agents branch from and merge into it |
| `release_branch` | `"master"` | Target of the rolling release pull request |
| `implement_skill` | `"mattpocock-skills:implement"` | Skill the implementing session starts with |
| `review_skill` | `"mattpocock-skills:code-review"` | Skill the reviewing session starts with |

Environment variables: `DSTACK_HOME` moves the state directory (default `~/.dstack`); `DSTACK_ROOT` moves where `dstack.toml` and `runs/` are looked for (default: this repo).

## Where things live

| Path | Contents |
|---|---|
| `runs/<owner>--<repo>/issue-<n>-<time>.log` | Full output of every Claude session of one run |
| `~/.dstack/repos/<owner>/<repo>/` | Private clone of each target repo |
| `~/.dstack/worktrees/` | One worktree per running task, deleted when the run ends |
| `~/.dstack/watch.lock` | Prevents a second watcher |

## Development

```sh
uv run pytest
uv run pyright
```

GitHub Actions runs both on every pull request. The repo follows git flow; see `CLAUDE.md` for the branch, pull request and release rules.
