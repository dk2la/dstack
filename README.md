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

Each card shows its repo and title and links to GitHub. A Working card also shows the stage its run has got to (implement, review or fix) and how long the run has been going. The links are: an issue card to the issue, a pull request card to the pull request. An issue card also links to its pull request when it has one: a queued, working or `needs-info` issue to the open pull request of its branch, a done issue to the release pull request that lists it. The **Project** filter shows one repo or all of them; the choice is remembered by your browser and only changes what you see, never what the watcher works.

Clicking a card opens a large panel with the flow diagram of the issue's latest run, read from its log in `runs/`:

- three columns for the pipeline's stages (implement, PR review, fix), each marked done, failed, running, not started or skipped. A finished run whose pull request review found nothing critical shows fix as skipped;
- one node for the session of each stage, one for every skill it triggered and one for every sub-agent it started. Ordinary tool calls (file reads, edits, shell commands) are not nodes;
- arrows meaning "this triggered that", also from a sub-agent to what it started itself;
- every node coloured by its status, and above the diagram how the run ended and how long it took;
- under the diagram, the commands of the node you open (click it, or focus it and press Enter or Space): every other tool call it made, in order, one line each with the tool's name and what it was pointed at (the shell command, the file path, the search pattern). A command belongs to the skill last triggered where it ran (the main session or a sub-agent), or before any skill to that sub-agent or to the stage's session. A sub-agent's own tool calls are in the log, so a sub-agent lists its commands like any other node. A node with no recorded commands says so.

A run that is still going is followed live: the panel reads the log again every 2 seconds, the node at work pulses and shows one "doing now" line with its latest command, and the heading counts how long the run has been going. The node at work is the last one to have run a command in the stage that is running. If your system asks for reduced motion, the pulse is a static highlight. Once the run ends the panel stops asking.

A card whose issue has no run yet says so. A damaged or cut-off log gives the part of the diagram that could be read; a stage that never reported a result in a run that is over is shown as failed. Close the panel (the button, Esc or a click outside it) to return to the board where you left it. While a run is open the address ends in `#run=<run id>`, so a run can be bookmarked or opened directly.

**History**, next to **Board** in the header, lists every run found in `runs/`, newest first: how it ended (done, needs info, failed, running or unknown), its repo and issue, and when it started. It is built from the log files alone, so it includes runs of issues that are now closed and runs made before the page existed. Each attempt at an issue is its own entry and opens the same panel with its own diagram. When an issue was tried more than once, the panel has a picker for its attempts; a card opens the latest. The Project filter applies to History too. A failed run that left no pull request is on no column of the board, so History is where to find it.

| Data | Source | Refresh |
|---|---|---|
| Diagram and "doing now" line | Local run logs | Every 2 seconds while the run is live |
| History | Local run logs | Every 5 seconds |
| Issue and pull request states, and the stage on a card | GitHub, through the watcher | The 60-second poll |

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
| `agent-failed` | The run failed, timed out, was interrupted, or was left with critical review findings after the fix, or red CI | Read the issue comment, then re-add `ready-for-agent` to retry |

There are no automatic retries. A retry starts fresh from `develop` and replaces the earlier attempt's branch.

## Branch flow

```
issue-<n>-<slug> ──PR, merged by dstack──> develop ──rolling PR, merged by you──> master
```

1. A worktree on `issue-<n>-<slug>` is created from `develop`, in dstack's private clone.
2. Claude implements the issue with the implement skill, in auto mode.
3. The same session reviews its finished change once, with one reviewing sub-agent, and fixes what the review finds. It decides open questions itself and lists those decisions; `needs-info` is only for an issue where it is truly unclear what to do.
4. The branch is pushed and a pull request into `develop` is opened. Its description is the session's summary and the decisions it made on its own.
5. A separate, fresh Claude session that never saw the code being written reviews the pull request with the review skill and changes nothing. Its findings are split into critical (a bug, broken tests, an unmet requirement, a security problem, data loss) and the rest, and all of them are posted on the pull request in one comment.
6. If any finding is critical, one more session fixes only those, and dstack pushes the fixes to the same pull request. No review follows it.
7. dstack merges the pull request if no critical finding is left and CI, if the repo has any, is green. Otherwise the pull request stays open and the issue becomes `agent-failed`.
8. The rolling `develop` → `master` pull request is created or updated. It lists the included issues as `Closes #N`, so merging it closes them. Only you merge it.

dstack never pushes or merges to `master`, and never touches your own checkouts.

## Configuration

`dstack.toml`, in this directory:

| Setting | Default | Meaning |
|---|---|---|
| `repos` | `[]` | Repos to watch; `dstack add` appends here |
| `allowlist` | `["dk2la"]` | Only these users' issues trigger runs |
| `poll_interval_seconds` | `60` | Seconds between polls |
| `integration_branch` | `"develop"` | Agents branch from and merge into it |
| `release_branch` | `"master"` | Target of the rolling release pull request |
| `implement_skill` | `"mattpocock-skills:implement"` | Skill the session that implements a single issue starts with |
| `implement_spec_skill` | `"mattpocock-skills:implement-spec"` | Skill the main session of a spec starts with |
| `review_skill` | `"mattpocock-skills:code-review"` | Skill the pull request review session starts with |
| `model` | `"claude-opus-5-5"` | Model of the main session, which implements a single issue or drives a spec |
| `implement_model` | `"claude-opus-5-5"` | Model of the subagents that build a spec's tickets |
| `review_model` | `"claude-opus-5-5"` | Model of every review session: the one inside implementation and the pull request review |
| `fix_model` | `"claude-opus-5-5"` | Model of every fix session, including the fix of critical pull request findings |

Agent sessions have no time limit: a session that hangs shows in the UI by how long it has been running, and Ctrl-C on the watcher stops it. Waiting for CI gives up after 30 minutes, leaving the pull request open and the issue `agent-failed`.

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
