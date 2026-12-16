# dstack

A CLI that watches GitHub issues in the repos you register, runs headless Claude agents to implement them, reviews the result, merges it into `develop`, and tells you. It works a single issue, or a whole spec (a parent issue with sub-issues) in one run whose subagents build the tickets in parallel. It holds no knowledge about the target projects: they stay plain code and READMEs.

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
| `dstack status` | Read-only view of each repo's queue, running task and recent results, after one line with the Claude account's limits (see below). A spec is listed once, as `[spec, K tickets]`. While the watcher is paused for the usage limit, it says until when. |

Stop the watcher with Ctrl-C. Running agent sessions are ended and their issues become `agent-failed`.

### Claude limits

`dstack status` starts with the account's Limit windows, for example:

```
Claude limits: 5h 33% (resets 03:20) · week 14% (resets Dec 21) · week Fable 17%
```

Each window shows how much of it is used and when it resets: a time when that is within a day, a date otherwise, and nothing when it resets with the window before it. The windows cover the whole account, your own interactive sessions included.

The numbers come from `claude -p /usage`, which spends no tokens; every `Current …: N% used · … resets …` line of its answer is one window, the per-model weekly windows included, and the rest of the text is ignored. When that call fails or none of its lines can be read, dstack uses the latest `rate_limit_event` in the run logs under `runs/` instead (the 5-hour and weekly windows) and ends the line with `(data from HH:MM)`, since that may be stale. With neither, the line says `Claude limits unknown`.

`/usage` reports neither a status for its windows nor overage. A window's status (`allowed`, `allowed_warning`, `rejected`) is shown only when a log's event reported it, and overage always comes from the latest event, shown with when it was logged, which can be older than the windows.

The watcher reads the limits the same way once per pass. They are only shown: dstack never stops or delays a run because of them.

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
  2. pull requests left open by failed runs, that is, from the branches of open `agent-failed` issues, and failed specs whose run left no pull request open;
  3. open `needs-info` issues.
- **Done**: every open `agent-done` issue. It leaves the column when its release is merged and the issue closes.

A spec is one card in every column, never one per ticket, whatever the tickets' labels. It shows "N of M tickets merged": M is the spec's open tickets, N how many its latest run has merged into the spec branch so far, and in the Working column N grows as the run goes (once per watcher pass). A spec with no run yet shows "M tickets".

The header shows the Claude account's limits on every view (Board, History and a run), for example `5h ▓▓▓░░░░░░░ 33% · wk ▓░░░░░░░░░ 14%`, read by the watcher once per pass as described under [Claude limits](#claude-limits). It turns yellow when a window is near its limit (Claude says `allowed_warning`, or 90% and up) and red when one is used up (`rejected`, or 100%). Limits taken from a run log end with "data from HH:MM"; with no data at all it says "limits unknown". Click it for every Limit window with its reset time and a countdown, whether overage is on (and why not, for example `out_of_credits`, with when the run log reported it), the agents working right now with their repo, issue, stage and Context fill (click one to open its run), and when and from where the limits were read. Esc or a click outside closes it.

Each card shows its repo and title and links to GitHub. A Working card also shows the stage its run has got to (implement, review, fix, pr, ci, merge or release), how long the run has been going, and the Context fill of its main session (for example `ctx 15%`). The stage and the Context fill are read again from the run's log every time the page refreshes the board, every 5 seconds, so they keep up with the run between watcher passes. Agent sessions have no time limit, so this is how you spot one that hangs, or one nearing a full context. A card with no run log yet shows none of these. The links are: an issue card to the issue, a pull request card to the pull request. An issue card also links to its pull request when it has one: a queued, working or `needs-info` issue to the open pull request of its branch, a done issue to the release pull request that lists it. The **Project** filter shows one repo or all of them; the choice is remembered by your browser and only changes what you see, never what the watcher works.

Clicking a card (or its **Open run** button) opens the issue's latest run in a full-screen run view, read from its log in `runs/`. While a run is open the address ends in `#run=<run id>`, so a run can be bookmarked or opened directly. **← Board**, or Esc when no node panel is open, takes you back to the board scrolled where you left it, with the focus back on the card's **Open run** button (or the History entry) you opened it from.

The top of the view shows the issue, its repo, how the run ended (as far as the log shows), how long it took or has been going, when it started, the run's Spend (its steps and tokens), its cost as the API equivalent, and the Context fill of its main session (the one last at work). When the issue was tried more than once, a picker there switches between its attempts; a card opens the latest.

Below is the run's graph, laid out left to right like a CI pipeline:

- the whole path of the run in order, `implement → PR review → fix → push + PR → CI → merge → release PR`, each stage headed by its name and marked done, failed, running, pending or skipped, joined by a line from one stage to the next. Stages that have not happened are grey and dashed, and a stage at work pulses (a static highlight under reduced motion). A stage that never started is skipped once one the pipeline takes after it has started, or once the run has ended: a run whose pull request review found nothing critical shows fix as skipped. The pipeline pushes and opens the pull request before the PR review, so while push + PR is done the PR review and fix are still pending, not skipped;
- the stages after the agent's sessions come from what dstack itself did, which the pipeline writes into the run's log as it goes: push + PR is done once the branch is pushed and its pull request open; CI is done when the checks pass, failed when they fail or do not finish in 30 minutes, and skipped when the repo has no checks; merge is done once the pull request is merged; release PR is done once the issue is listed in the release pull request. Opening one of these stages names its pull request. A stage dstack has no record of is pending while the run is live and skipped once it has ended (so are all four in logs from before this was recorded), and one that started but never finished in an ended run is failed. The page asks GitHub for none of this;
- in each stage, one node for its session, one for every skill it ran and one for every sub-agent it started, each to the right of what started it, with smooth curved edges meaning "this started that", also from a sub-agent to what it started itself. Nodes started by the same caller are stacked as a column of parallel nodes, so a spec run's ticket sub-agents (each labelled with its ticket number) sit side by side in one column. Ordinary tool calls (file reads, edits, shell commands) are not nodes;
- each node is a card with a status stripe on the left, an icon for its kind (a square for a session, a diamond for a skill, a circle for a sub-agent), its kind and status, its name, and a monospace line with its Spend and Context fill, such as `12 steps · 3m 20s · 48k tok · ctx 15%`.

**Spend** is what a node consumed: its steps (the tool calls it made and the messages it wrote, as listed in its panel), how long it was at work, and its tokens (input, output and cache read, added up on the card; the run's header and the open node's panel show the split). A node's tokens are those of the messages it sent itself, so the nodes add up to the run. A session lasts the time its results report, a sub-agent the time its task's notification reports, and a skill from its start until the next skill takes over where it ran. Claude Code logs a message while it streams, with only the first few of its output tokens; each session's result reports all of its own, and what its messages lacked is added to the session's node. So a session's and the run's output tokens are complete, while a skill's and a sub-agent's undercount. Each session card also shows `total_cost_usd` from the session's result, and the run's header shows the sum across sessions, both labelled as the **API equivalent**: what those tokens would cost on the Claude API. Under a subscription this is not money you paid, and the run's header and the node panel say so on screen (the card keeps the short `API eq.`). Skills and sub-agents get no dollar figure, because Claude only reports cost per session.

**Context fill** is how full an agent's context is: the input, cache-read and cache-creation tokens of the last message a session or sub-agent sent, over the model's context window from the session's result (1,000,000 tokens until the result arrives). A sub-agent's messages are told apart by the call that started it, so its Context fill is its own, not its caller's. A finished node keeps its last value. Skills share their caller's context and have none of their own.

Drag the canvas to pan it; zoom with the wheel, a trackpad or touch pinch, or the `+`, `−` and `fit` buttons. A finished run opens fitted to the screen.

Click a node, or focus it and press Enter or Space, to open the steps panel on the right while the graph stays in view and the node stays highlighted. It lists the node's steps in the order they happened:

- a tool call (every call other than starting a skill or a sub-agent): its status icon (✓ done, ✗ failed, ● running), the tool and what it was pointed at, for example `Bash · uv run pytest`, and how long it took. Click it, or press Enter or Space on it, to see the first 40 lines of what the tool printed, with a "show all" button when there is more. Very long output is cut when the log is read, and the panel then says "output trimmed";
- a message: what the agent said, in full. Its thinking is left out.

A step belongs to the skill last triggered where it happened (the main session or a sub-agent), or before any skill to that sub-agent or to the stage's session. In the panel, ↑ and ↓ move between steps. Esc closes the panel, and a second Esc goes back to the board. On the graph, ← and → move to the neighbouring node along the edges (→ into what a node started, and on to the next stage at the end of a branch), and ↑ and ↓ to the node above or below in the same column.

A run that is still going is followed live: the view reads the log again every 2 seconds, the node at work pulses and shows one "doing now" line with its latest step, its last step is marked "now" in the panel, and the canvas keeps that node centred until you pan or zoom it yourself. The node at work is the last one to have taken a step in the stage that is running. Steps you expanded stay expanded as the run is redrawn. If your system asks for reduced motion, the pulse is a static highlight. Once the run ends the view stops asking.

A card whose issue has no run yet says so. A damaged or cut-off log gives the part of the graph that could be read; a stage that never reported a result in a run that is over is shown as failed.

**History**, next to **Board** in the header, lists every run found in `runs/`, newest first: how it ended (done, needs info, failed, running or unknown), its repo and issue, and when it started. It is built from the log files alone, so it includes runs of issues that are now closed and runs made before the page existed. Each attempt at an issue is its own entry and opens the run view on that attempt. The Project filter applies to History too. A failed single issue whose run left no pull request is on no column of the board, so History is where to find it.

| Data | Source | Refresh |
|---|---|---|
| Diagram, whole path and "doing now" line | Local run logs | Every 2 seconds while the run is live |
| History | Local run logs | Every 5 seconds |
| A Working card's stage and Context fill | Local run logs | Every 5 seconds |
| Issue and pull request states | GitHub, through the watcher | The 60-second poll |

The board is rebuilt once per watcher pass, so the page makes no GitHub calls of its own and the header says when the data was last refreshed. A repo that could not be reached keeps its last known cards and is marked unreachable.

The page has a neutral, flat look: grey surfaces with 1px borders and small corners, no shadows, small uppercase labels, and the system's sans font for text. Numbers, ids, times, percentages and token counts are in a monospace font so they line up. It follows your system's light or dark setting. One orange accent marks only the focused element and the active tab (**Board** or **History**), and each status keeps one colour everywhere: blue for working, green for done, yellow for needs you, red for failed, grey for queued. If your system asks for reduced motion, nothing on the page moves.

## Which issues are picked up

dstack works **tasks**. An open issue labelled `ready-for-agent` is:

- a **spec** if it has open sub-issues. Those are its **tickets**, and they are all worked in the spec's run, whatever their own labels;
- a **ticket** if its parent issue is open. A ticket is never a task of its own, so it is never built twice;
- a **single issue** otherwise (no open sub-issues, and no parent or a closed one).

A task is started when all of these hold:

- its issue is open and labelled `ready-for-agent`;
- its author is on the allowlist, and for a spec so is the author of every ticket. Otherwise the spec does not start, and `dstack status` and the board name the stranger and the ticket;
- every issue its body names as `Blocked by #N` is closed or `agent-done`. For a spec only the spec's own `Blocked by` lines count; the order between its tickets is left to the session;
- no other task is running in that repo.

The oldest eligible task goes first. Different repos run in parallel. Only one watcher can run at a time.

## Label flow

```
ready-for-agent ──> agent-in-progress ──┬──> agent-done      merged into develop
                                        ├──> needs-info      the agent commented its questions
                                        └──> agent-failed    the issue comment says why
```

A spec's tickets get every label along with the spec. The comments (questions, why a run failed) go on the spec.

| Label | Meaning | What you do |
|---|---|---|
| `ready-for-agent` | Queued | Add it to queue an issue or a spec (not its tickets) |
| `agent-in-progress` | An agent is on it | Wait |
| `agent-done` | Merged into `develop`; the issue stays open until the release is merged | Merge the release pull request when ready |
| `needs-info` | The issue was too vague | Answer in a comment, re-add `ready-for-agent` |
| `agent-failed` | The run failed; see the table below | Read the issue comment, then re-add `ready-for-agent` to retry |

There are no automatic retries.

### When a run fails

Every failure labels the task `agent-failed` and comments on the issue (for a spec, on the spec) with the reason, the log path, and the pull request or branch where the work is; for a spec, also which tickets landed on the spec branch and which did not. Commits made so far are pushed to the task's branch first.

| What happened | The pull request | What else |
|---|---|---|
| The implementing session failed, ended without a result, or committed nothing | None is opened | |
| The PR review or fix session failed | Left open | |
| A spec's ticket was not merged into the spec branch, or the spec session ended before it finished | None is opened for a partial spec; one left open by an earlier run stays open | The comment lists the tickets that landed on the spec branch and those that did not, with why |
| Critical findings are left after the fix | Left open, with the findings in a comment | |
| CI is red, or has not finished after 30 minutes | Left open | |
| A session hit the subscription usage limit | Left open if one was opened already | The whole watcher, every repo, starts nothing until the usage window resets (the time Claude reports, or one hour if it names none), then picks up tasks again in fresh sessions. The pause survives a restart, and `dstack status` shows it. The task that hit the limit stays `agent-failed` |
| You pressed Ctrl-C, or the watcher died | Left open if one was opened already | A watcher that died relabels the leftover `agent-in-progress` issues when it starts again |

Retrying a single issue starts fresh from `develop` and replaces the earlier attempt's branch. Retrying a spec (re-add `ready-for-agent` to the spec) continues on its existing `spec/…` branch: the tickets that landed there are kept and only the others are built. A spec branch is never force-pushed. A spec whose branch was merged, or that was renamed in between, starts fresh.

## Branch flow

```
issue-<n>-<slug> or spec/<n>-<slug> ──PR, merged by dstack──> develop ──rolling PR, merged by you──> master
```

1. A worktree is opened in dstack's private clone: for a single issue on `issue-<n>-<slug>`, created from `develop`; for a spec on `spec/<n>-<slug>`, created from `develop`, or the existing branch when an earlier run of the spec left one.
2. One Claude session implements the task, in auto mode, with no time limit:
   - **A single issue**: the session uses the implement skill. When the change is done it reviews it once, with one reviewing sub-agent on `review_model`, and one fixing sub-agent on `fix_model` fixes what the review finds.
   - **A spec**: the main session uses the implement-spec skill and reads the spec and every ticket. Its subagents build the unblocked tickets in parallel, each in its own worktree and branch, and merge them into the spec branch; a ticket starts as soon as the tickets it is blocked by have landed. dstack imposes no cap on how many run at once. Once every ticket is in, the session runs one code review of the whole spec (standards and spec) and one subagent fixes its findings.

   Either way the session decides open questions itself and lists those decisions; `needs-info` is only for a task where it is truly unclear what to do.
3. The branch is pushed and a pull request into `develop` is opened, one per task. Its description is the session's summary (for a spec, after the list of tickets) and the decisions it made on its own.
4. A separate, fresh Claude session that never saw the code being written reviews the pull request with the review skill and changes nothing. Its findings are split into critical (a bug, broken tests, an unmet requirement, a security problem, data loss) and the rest, and all of them are posted on the pull request in one comment.
5. If any finding is critical, one more session fixes only those, and dstack pushes the fixes to the same pull request. No review follows it.
6. dstack merges the pull request if no critical finding is left and CI, if the repo has any, is green. Waiting for CI gives up after 30 minutes. If the pull request is not merged, it stays open and the task becomes `agent-failed`.
7. The task's issues are labelled `agent-done`: the issue, or the spec and every ticket. The rolling `develop` → `master` pull request is created or updated. It lists each of them as `Closes #N`, so merging it closes them. Only you merge it.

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
| `implement_model` | `"claude-opus-5-5"` | Model of the subagents that build a spec's tickets and merge them into the spec branch |
| `review_model` | `"claude-opus-5-5"` | Model of the pull request review session, and of the review subagents inside implementation (a single issue's reviewer, a spec's code review subagents) |
| `fix_model` | `"claude-opus-5-5"` | Model of the session that fixes critical pull request findings, and of the subagent that fixes the findings of the review inside implementation |

The review inside implementation runs as sub-agents of the implementing session, on `review_model`, and its findings are fixed by a sub-agent on `fix_model`. Every session's log records the model each session and subagent actually ran on.

Agent sessions have no time limit: a session that hangs shows in the UI by how long it has been running, and Ctrl-C on the watcher stops it. Waiting for CI gives up after 30 minutes, leaving the pull request open and the issue `agent-failed`.

Environment variables: `DSTACK_HOME` moves the state directory (default `~/.dstack`); `DSTACK_ROOT` moves where `dstack.toml` and `runs/` are looked for (default: this repo).

## Where things live

| Path | Contents |
|---|---|
| `runs/<owner>--<repo>/issue-<n>-<time>.log` | Full output of every Claude session of one run; for a spec, `<n>` is the spec's number |
| `~/.dstack/repos/<owner>/<repo>/` | Private clone of each target repo |
| `~/.dstack/worktrees/` | One worktree per running task, deleted when the run ends |
| `~/.dstack/watch.lock` | Prevents a second watcher |
| `~/.dstack/paused-until` | When the usage-limit pause ends, while there is one |

## Development

```sh
uv run pytest
uv run pyright
```

GitHub Actions runs both on every pull request. The repo follows git flow; see `CLAUDE.md` for the branch, pull request and release rules.
