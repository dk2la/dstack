# dstack v1 — the agreed plan

## What it is

A Python CLI (run with `uv`) living in the `dstack` home repo. It watches GitHub issues in the repos you register, runs Claude agents to implement them, reviews the result, merges into `develop`, and notifies you. It holds no knowledge about the target projects; they stay plain code and READMEs.

## Commands

| Command | What it does |
|---|---|
| `dstack add owner/repo` | Registers the repo, clones it privately, creates missing labels and `develop`, tries to protect `master` |
| `dstack watch` | Polls every 60s and works the queue; `--once` does a single pass; `--ui` also serves a local web page, `--port N` chooses its port |
| `dstack status` | Read-only view of each repo's queue, running task and recent results |

## Which issues it picks up

- Open issues labelled `ready-for-agent`.
- Authored by an allowlisted user (default: `dk2la`).
- Oldest first.
- Skipped while the body says `Blocked by #N` and #N is neither `agent-done` nor closed.
- One task at a time per repo; different repos run in parallel.
- Only one watcher can run at a time (lock file).

## What happens to one issue

1. The label changes to `agent-in-progress`.
2. A worktree and branch `issue-<n>-<slug>` are created from `develop`, in the watcher's private clone.
3. Headless Claude runs in auto mode with the configured implement skill.
4. A separate, fresh Claude session reviews the work, followed by one fix pass.
5. The branch is pushed and a PR into `develop` is opened.
6. The watcher merges the PR if there are no blocking findings and CI (if any) is green. Minor findings are merged anyway and recorded as a PR comment.
7. The rolling `develop` → `master` PR is created or updated with the list of included issues. Only you merge it.
8. The label changes to `agent-done`, the worktree is deleted, and you get a terminal line, a macOS notification and an issue comment with the PR link.

Issues stay open as `agent-done` until your merge to `master` closes them.

## When things go wrong

| Situation | What the watcher does |
|---|---|
| Issue too vague | Agent comments its questions, label becomes `needs-info`, run stops |
| Run fails or exceeds 90 minutes | Commits are pushed, label becomes `agent-failed`, issue comment gives the reason and log path, worktree is deleted |
| Blocking review findings or red CI | PR stays open, label becomes `agent-failed`, queue moves on |
| Watcher interrupted (crash, Ctrl-C, power loss) | On next start, stale `agent-in-progress` issues become `agent-failed` |
| Network down | Polls are retried until it returns |

There are no automatic retries. Re-adding `ready-for-agent` retries a task.

## Safety rules

- Agents run in Claude Code's auto mode.
- Only allowlisted authors' issues trigger runs.
- The watcher never pushes or merges to `master`; `dstack add` tries to enable branch protection there and warns if GitHub refuses.
- Your own project checkouts are never touched.

## Layout

```
dstack/
├── README.md               # description, install, commands, label and branch flow, config reference
├── CLAUDE.md               # empty for now
├── .gitignore              # runs/, .venv/, caches
├── pyproject.toml          # uv project, exposes the `dstack` command
├── dstack.toml             # config: repos, allowlist, skills, intervals
├── skills/                 # yours to fill; empty in v1
├── runs/                   # run logs, git-ignored
├── src/dstack/
│   ├── cli.py              # add / watch / status commands
│   ├── config.py           # read and write dstack.toml
│   ├── github.py           # all gh calls: issues, labels, PRs, checks, protection
│   ├── workspace.py        # private clones and worktrees
│   ├── agent.py            # start headless Claude, timeout, log capture
│   ├── pipeline.py         # one issue, start to finish
│   ├── watcher.py          # poll loop, per-repo queue, lock file, crash recovery
│   ├── notify.py           # terminal line, macOS notification
│   ├── board.py            # the board snapshot, rebuilt once per watcher pass
│   ├── runlog.py           # the log parser: one run log into a run diagram
│   ├── runs.py             # runs: the log files in runs/, found and read by run id
│   ├── ui.py               # the local page's read-only HTTP server (`watch --ui`)
│   └── ui.html             # the page itself: one file, no build step
└── tests/

~/.dstack/
├── repos/<owner>/<repo>/   # private clone of each target repo
├── worktrees/              # one per running task, deleted when the run ends
└── watch.lock              # prevents a second watcher
```

No `LICENSE` file for now.

## Config defaults

| Setting | Default |
|---|---|
| Poll interval | 60s |
| Run timeout | 90 min |
| Allowlist | `dk2la` |
| Integration branch | `develop` |
| Implement skill | `mattpocock-skills:implement` |
| Review skill | `mattpocock-skills:code-review` |

## Verified already

Headless Claude (`claude -p`) accepts auto mode, can invoke the `implement` skill, and can return a structured result (`--json-schema`) that the watcher can parse.

## Build order

1. Project skeleton, README, empty `CLAUDE.md`, config, and `dstack add`.
2. Issue selection, with unit tests.
3. Single-issue pipeline, including the `needs-info`, failure and timeout paths.
4. Rolling release PR.
5. Watcher loop, written as "eligible issues up to a limit" with the limit at 1.
6. Notifications and logs.
7. End-to-end check on a throwaway test repo with two small issues; ask before creating it, since it spends tokens and creates a repo under `dk2la`.

## Not in v1

- Per-repo skill pipelines (the "factory").
- Parallel tasks within one repo.
- Auto-resume after power or network loss.
- The watcher reviewing `develop` → `master`.
