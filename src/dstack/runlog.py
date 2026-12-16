"""The log parser: one run log, as the agent runner captured it, into a run diagram."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal, TypedDict, TypeVar, cast, get_args

from dstack.spec_progress import TICKET_DESCRIPTION, reported_tickets

# The sessions of a run, in the order they are appended.
SessionStage = Literal["implement", "review", "fix"]
# What dstack does once the sessions are over, in this order: push the branch and open its
# pull request, wait for CI, merge, and list the issue in the release pull request. The
# pipeline writes each step into the run's log as a `PIPELINE_EVENT` line.
AfterAgentStage = Literal["pr", "ci", "merge", "release"]
Stage = SessionStage | AfterAgentStage
Status = Literal["pending", "running", "done", "failed", "skipped"]

STAGES: tuple[SessionStage, ...] = get_args(SessionStage)
AFTER_AGENT: tuple[AfterAgentStage, ...] = get_args(AfterAgentStage)
STATUSES: frozenset[Status] = frozenset(get_args(Status))
_AFTER_AGENT_NAMED: dict[str, AfterAgentStage] = {name: name for name in AFTER_AGENT}
_STATUS_NAMED: dict[str, Status] = {name: name for name in STATUSES}
PIPELINE_EVENT = "dstack"
# The stages after the merge: the work is in, so their failing does not fail the run.
BEST_EFFORT: frozenset[Stage] = frozenset({"release"})
# The order the pipeline takes the stages in: it pushes and opens the pull request before
# the PR review. The diagram lists them as `STAGES + AFTER_AGENT`.
PIPELINE_ORDER: tuple[Stage, ...] = ("implement", "pr", "review", "fix", "ci", "merge", "release")
# What the diagram calls each stage: the review is of the pull request, after implementation.
STAGE_TITLES: dict[Stage, str] = {
    "implement": "implement",
    "review": "PR review",
    "fix": "fix",
    "pr": "push + PR",
    "ci": "CI",
    "merge": "merge",
    "release": "release PR",
}
SKILL_TOOL = "Skill"
AGENT_TOOLS = frozenset({"Agent", "Task"})  # the sub-agent tool, under its current and old name
# The context window of a model the session's result has not named yet: every model's
# window today.
DEFAULT_CONTEXT_WINDOW = 1_000_000
SYNTHETIC_MODEL = "<synthetic>"  # what Claude Code names a message it made up itself
LABEL_LIMIT = 80
TARGET_LIMIT = 160
# How much of a tool's output a step keeps; past it, the output is cut and marked trimmed.
OUTPUT_LIMIT = 20_000
# The argument that says what a command did, the first one a call has: the shell
# command, the file, the search pattern.
SUMMARY_ARGUMENTS = ("command", "file_path", "notebook_path", "pattern", "path", "query", "url")

Diagram = dict[str, Any]
Kind = Literal["session", "skill", "agent"]
StepStatus = Literal["running", "done", "failed"]


class ToolStep(TypedDict):
    """A tool call a node made, other than starting a skill or a sub-agent."""

    type: Literal["tool"]
    tool: str
    target: str | None  # what the call was pointed at, one line: the command, the file
    status: StepStatus  # running until the call is answered
    duration_ms: int | None  # from the call to its answer, when the log has both times
    output: str | None  # what the tool answered, None until it has
    trimmed: bool  # whether `output` was cut at OUTPUT_LIMIT


class MessageStep(TypedDict):
    """What the agent said. Its thinking is not a step."""

    type: Literal["message"]
    text: str


Step = ToolStep | MessageStep


class Node(TypedDict):
    id: str
    stage: SessionStage
    kind: Kind
    label: str
    status: Status
    steps: list[Step]  # what it did, in order
    ticket: int | None  # the spec's ticket a sub-agent built or merged
    # Sub-agents started together by one caller and at work at the same time share a
    # group, named after its first one, and are shown side by side. Only sub-agents
    # have one.
    group: str | None
    spend: Spend
    # How full its context is: only sessions and sub-agents have a context of their own,
    # and only once they have sent a message.
    context: ContextFill | None


class Spend(TypedDict):
    """What a node consumed. Tokens are those of the messages it sent itself, so the
    nodes' tokens add up to the run's. The cost is Claude's API-equivalent figure for a
    whole session, so only a session has one."""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    duration_ms: int | None
    steps: int
    cost_usd: float | None


class ContextFill(TypedDict):
    """The input, cache-read and cache-creation tokens of the last message sent in a
    context, over the model's context window; `fill` is the share, from 0 to 1."""

    tokens: int
    context_window: int
    fill: float


def parse_log(data: bytes, *, live: bool = False) -> Diagram:
    """The diagram of the run whose log holds `data`. Never raises on what the log holds.

    Lines that are not JSON objects and events of unknown types are skipped, so a damaged
    log gives the part of the diagram that could be read.

    Whether the run is `live` is the caller's knowledge, not the log's. In a run that has
    ended, a stage that never started was skipped, and a stage or node still waiting for
    its result was interrupted and is shown as failed.
    """
    reader = LogReader()
    reader.feed(data)
    return reader.diagram(live=live)


class LogReader:
    """Reads one run's log a piece at a time, so following a growing log stays cheap.

    Give `feed` the bytes that follow the ones it has consumed; `diagram` is the run as
    far as it has been read, the same one `parse_log` gives for the whole log.
    """

    def __init__(self) -> None:
        self._run = _Run()

    def feed(self, data: bytes) -> int:
        """Read the complete lines of `data`; how many bytes that was.

        A last line still being written is left for the next read: `data` must then start
        with it again. A last line that is a whole event lacking only its line end is read.
        """
        end = data.rfind(b"\n") + 1
        for line in data[:end].split(b"\n"):
            self._line(line)
        if self._line(data[end:]):
            end = len(data)
        return end

    def _line(self, line: bytes) -> bool:
        """Read one line; whether it held an event."""
        line = line.strip()
        if not (line.startswith(b"{") and line.endswith(b"}")):
            return False
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):  # not JSON, not text, or a line cut short
            return False
        if not isinstance(event, dict):
            return False
        self._run.read(event)
        return True

    def diagram(self, *, live: bool = False) -> Diagram:
        return self._run.diagram(live)


class _Session:
    """One session stage of the run, as read so far."""

    def __init__(self, name: SessionStage) -> None:
        self.name: SessionStage = name
        self.status: Status = "pending"
        self.duration_ms: int | None = None
        self.answer: Any = None  # the session's structured result
        self.cost_usd: float | None = None  # the API-equivalent cost its last result reported
        self.context_windows: dict[str, int] = {}  # each model's context window, from its last result
        self.root = _node(name, name, "session", name, "pending")
        self.nodes = [self.root]
        self.by_call: dict[str, Node] = {}  # the node each call created
        self.agents: dict[str, Node] = {}  # the sub-agent each call started
        # Sub-agents run in the background: their call is answered at once, and they are
        # done only when their task's notification arrives.
        self.background: set[str] = set()
        self.latest_skill: dict[str | None, Node] = {}  # per context
        self.groups: dict[str, list[Node]] = {}  # the latest group of sub-agents, per caller
        # The tool calls waiting for their answer, with the time each was made.
        self.waiting: dict[str, tuple[ToolStep, datetime | None]] = {}
        self.active: Node | None = None  # the node that last received a step
        self.tallies: dict[str, _Tally] = {self.root["id"]: _Tally()}  # per node id
        # The output tokens the session's messages of this turn carried, per message:
        # streamed messages carry only their first few. Each turn's result reports the
        # session's own (sub-agents aside); the root takes what the messages lacked.
        self.turn_output: dict[str, int] = {}
        self.unstreamed_output = 0
        self.senders: dict[str, _Tally] = {}  # the tally of each message's sender


class _Tally:
    """What a node consumed so far, as read; its Spend is worked out from it."""

    def __init__(self) -> None:
        # Spend per message: input, output and cache-read tokens. A message is logged
        # once per content block; the copies carry the same token counts, so a message
        # counts once, with the counts it was last logged with.
        self.messages: dict[str, tuple[int, int, int]] = {}
        self.tokens = (0, 0, 0)  # the sum over its messages
        # When it was first and last at work, in milliseconds, from the events' times.
        self.start: float | None = None
        self.end: float | None = None
        self.reported_ms: int | None = None  # the duration Claude reported, if it did
        # The context of the last message sent in its context: tokens, and the model.
        self.context: tuple[int, str] | None = None

    def touch(self, at: float | None) -> None:
        if at is not None:
            self.start = at if self.start is None else min(self.start, at)
            self.end = at if self.end is None else max(self.end, at)

    def span_ms(self) -> int | None:
        return None if self.start is None or self.end is None else round(self.end - self.start)

    def count(self, message_id: Any, tokens: tuple[int, int, int]) -> None:
        before = (0, 0, 0)
        if isinstance(message_id, str) and message_id:
            before = self.messages.get(message_id, before)
            self.messages[message_id] = tokens
        self.tokens = (
            self.tokens[0] + tokens[0] - before[0],
            self.tokens[1] + tokens[1] - before[1],
            self.tokens[2] + tokens[2] - before[2],
        )


def _node(id: str, stage: SessionStage, kind: Kind, label: str, status: Status) -> Node:
    return {
        "id": id,
        "stage": stage,
        "kind": kind,
        "label": label,
        "status": status,
        "steps": [],
        "ticket": None,
        "group": None,
        "spend": _no_spend(),
        "context": None,
    }


def _no_spend() -> Spend:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "duration_ms": None,
        "steps": 0,
        "cost_usd": None,
    }


class _Run:
    def __init__(self) -> None:
        self.sessions = [_Session(name) for name in STAGES]
        self.sessions_seen = 0  # sessions seen so far; any beyond the stages there are is ignored
        self.session: str | None = None  # the name of the session being read, if it gave one
        # "Started" edges: the caller that started a skill or sub-agent, to that node.
        self.edges: list[dict[str, str]] = []
        # What the pipeline did after the sessions, per stage: its status, and the pull
        # request it is about, when it names one.
        self.after_agent: dict[AfterAgentStage, tuple[Status, str | None]] = {
            name: ("pending", None) for name in AFTER_AGENT
        }

    @property
    def stage(self) -> _Session | None:
        """The stage of the session being read."""
        return self.sessions[self.sessions_seen - 1] if 0 < self.sessions_seen <= len(self.sessions) else None

    def read(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == PIPELINE_EVENT:
            self._pipeline_step(event)
            return
        self._follow_session(event)
        stage = self.stage
        if stage is None:
            return
        self._touch(stage, event)
        if kind == "assistant":
            self._count_spend(stage, event)
            for block in _blocks(event):
                if block.get("type") == "tool_use":
                    self._call(stage, block, event)
                elif block.get("type") == "text":
                    self._message(stage, block, event)
        elif kind == "user":
            for block in _blocks(event):
                if block.get("type") == "tool_result":
                    self._result(stage, block, event)
        elif kind == "system":
            self._task(stage, event)
        elif kind == "result":
            # The end of a turn. A session that left sub-agents at work in the background
            # starts another turn when one of them is done; its last turn ends it. What
            # is still running when a session has ended is shown with the session's end.
            failed = bool(event.get("is_error")) or event.get("subtype") != "success"
            self._set(stage, "failed" if failed else "done")
            duration = event.get("duration_ms")
            if isinstance(duration, int) and not isinstance(duration, bool):
                stage.duration_ms = (stage.duration_ms or 0) + duration  # the turns' time
            # Each result reports the session's whole cost so far.
            cost = event.get("total_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
                stage.cost_usd = float(cost)
            stage.context_windows.update(_context_windows(event.get("modelUsage")))
            usage = event.get("usage")
            if isinstance(usage, dict):
                streamed = sum(stage.turn_output.values())
                stage.unstreamed_output += max(0, _tokens(usage, "output_tokens") - streamed)
            stage.turn_output = {}
            # A session answers once per turn; the pipeline reads the last answer given.
            answer = event.get("structured_output")
            if isinstance(answer, dict):
                stage.answer = answer

    def _follow_session(self, event: dict[str, Any]) -> None:
        """Open the next stage when `event` belongs to a session not seen before.

        Every event names its session, so the first one of a new session opens the stage
        even when the session's start event itself was lost.
        """
        session = event.get("session_id")
        session = session if isinstance(session, str) and session else None
        kind = event.get("type")
        started = kind == "system" and event.get("subtype") == "init"
        if self.sessions_seen == 0:
            new = session is not None or started or kind in ("assistant", "user", "result")
        elif session is None:
            new = started
        elif self.session is None and self.stage and self.stage.status == "running":
            new = False  # the session at work had lost its name; this is it
        else:
            new = session != self.session
        self.session = session or self.session
        if not new:
            if started and self.stage is not None and self.stage.status in ("done", "failed"):
                self._set(self.stage, "running")  # the session's next turn
            return
        self.session = session
        self.sessions_seen = min(self.sessions_seen + 1, len(self.sessions) + 1)
        if self.stage is not None:
            self._set(self.stage, "running")

    def _caller(self, stage: _Session, event: dict[str, Any]) -> tuple[str | None, Node]:
        """Where `event` happened (the sub-agent's call id, or None for the main session)
        and the node it belongs to: the skill last triggered there; before any skill, the
        sub-agent it happened in, or the session itself."""
        parent = event.get("parent_tool_use_id")
        context = parent if isinstance(parent, str) else None
        return context, stage.latest_skill.get(context) or stage.agents.get(context or "", stage.root)

    def _touch(self, stage: _Session, event: dict[str, Any]) -> None:
        """Note the event's time on the nodes at work where it happened: the session, the
        sub-agent it came from, and the node whose step or message it is."""
        at = _event_ms(event)
        if at is None:
            return
        stage.tallies[stage.root["id"]].touch(at)
        if event.get("type") not in ("assistant", "user"):
            return
        context, node = self._caller(stage, event)
        agent = stage.agents.get(context) if context is not None else None
        if agent is not None:
            stage.tallies[agent["id"]].touch(at)
        stage.tallies[node["id"]].touch(at)

    def _count_spend(self, stage: _Session, event: dict[str, Any]) -> None:
        """Count an assistant message's tokens for the node that sent it, the one its
        steps belong to, and note how full its context is."""
        message = event.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(message, dict) or not isinstance(usage, dict):
            return
        message_id = message.get("id")
        # A message stays with the node that sent its first block, even when that block
        # started a skill that takes over.
        tally = stage.senders.get(message_id) if isinstance(message_id, str) else None
        if tally is None:
            tally = stage.tallies[self._caller(stage, event)[1]["id"]]
            if isinstance(message_id, str):
                stage.senders[message_id] = tally
        input_tokens, cache_read = _tokens(usage, "input_tokens"), _tokens(usage, "cache_read_input_tokens")
        output_tokens = _tokens(usage, "output_tokens")
        tally.count(message_id, (input_tokens, output_tokens, cache_read))
        if event.get("parent_tool_use_id") is None and isinstance(message_id, str):
            stage.turn_output[message_id] = output_tokens
        # The context the message was sent in belongs to its sub-agent, or the session.
        model = message.get("model")
        if isinstance(model, str) and model != SYNTHETIC_MODEL:
            parent = event.get("parent_tool_use_id")
            owner = stage.agents.get(parent, stage.root) if isinstance(parent, str) else stage.root
            filled = input_tokens + cache_read + _tokens(usage, "cache_creation_input_tokens")
            stage.tallies[owner["id"]].context = (filled, model)

    def _call(self, stage: _Session, block: dict[str, Any], event: dict[str, Any]) -> None:
        """A tool call. A skill or a sub-agent becomes a node; any other call is a
        step of the node that made it."""
        name, call_id, arguments = block.get("name"), block.get("id"), block.get("input")
        arguments = arguments if isinstance(arguments, dict) else {}
        context, caller = self._caller(stage, event)
        kind: Kind
        if name == SKILL_TOOL:
            kind, label = "skill", arguments.get("skill")
        elif isinstance(name, str) and name in AGENT_TOOLS:
            kind, label = "agent", arguments.get("description") or arguments.get("subagent_type")
        else:
            if isinstance(name, str) and name.strip():
                step = _tool_step(name, arguments)
                caller["steps"].append(step)
                stage.active = caller
                if isinstance(call_id, str):
                    stage.waiting[call_id] = (step, stamp_time(event.get("timestamp")))
            return
        if not isinstance(label, str) or not label.strip():
            label = "skill" if kind == "skill" else "sub-agent"
        label = _one_line(label)[:LABEL_LIMIT]
        node = _node(f"{stage.name}-{len(stage.nodes)}", stage.name, kind, label, "running")
        ticket = TICKET_DESCRIPTION.match(label) if kind == "agent" else None
        node["ticket"] = int(ticket.group(1)) if ticket else None
        if kind == "agent":
            self._group(stage, caller, node)
        stage.nodes.append(node)
        stage.tallies[node["id"]] = _Tally()
        stage.tallies[node["id"]].touch(_event_ms(event))
        self.edges.append({"from": caller["id"], "to": node["id"]})
        if isinstance(call_id, str):
            stage.by_call[call_id] = node
            if kind == "agent":
                stage.agents[call_id] = node
        if kind == "skill":
            stage.latest_skill[context] = node

    def _message(self, stage: _Session, block: dict[str, Any], event: dict[str, Any]) -> None:
        """What the agent said: a step of the node it was said in."""
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            _, node = self._caller(stage, event)
            node["steps"].append({"type": "message", "text": text.strip()})
            stage.active = node

    def _group(self, stage: _Session, caller: Node, node: Node) -> None:
        """Put a new sub-agent beside its caller's latest ones while all of them are still
        at work; once any of them is done, it starts a group of its own."""
        group = stage.groups.get(caller["id"])
        if group and all(member["status"] == "running" for member in group):
            group.append(node)
        else:
            group = stage.groups[caller["id"]] = [node]
        node["group"] = group[0]["id"]

    def _result(self, stage: _Session, block: dict[str, Any], event: dict[str, Any]) -> None:
        call_id = block.get("tool_use_id")
        waiting = stage.waiting.pop(call_id, None) if isinstance(call_id, str) else None
        if waiting is not None:
            step, called = waiting
            step["status"] = "failed" if block.get("is_error") else "done"
            answered = stamp_time(event.get("timestamp"))
            if called is not None and answered is not None:
                step["duration_ms"] = max(0, round((answered - called).total_seconds() * 1000))
            output = _text(block.get("content"))
            step["output"], step["trimmed"] = output[:OUTPUT_LIMIT], len(output) > OUTPUT_LIMIT
        node = stage.by_call.get(call_id) if isinstance(call_id, str) else None
        if node is not None and call_id not in stage.background:
            node["status"] = "failed" if block.get("is_error") else "done"

    def _task(self, stage: _Session, event: dict[str, Any]) -> None:
        """A sub-agent's task started or ended: what decides a background sub-agent's status."""
        call_id = event.get("tool_use_id")
        node = stage.agents.get(call_id) if isinstance(call_id, str) else None
        if node is None or not isinstance(call_id, str):
            return
        subtype = event.get("subtype")
        if subtype == "task_started" and event.get("is_backgrounded") is True:
            stage.background.add(call_id)
            node["status"] = "running"  # even if the launch was acknowledged first
        elif subtype == "task_notification":
            stage.background.add(call_id)  # its call's answer, if any is still to come, says less
            node["status"] = "done" if event.get("status") == "completed" else "failed"
            usage = event.get("usage")
            reported = usage.get("duration_ms") if isinstance(usage, dict) else None
            if isinstance(reported, int) and not isinstance(reported, bool) and reported >= 0:
                stage.tallies[node["id"]].reported_ms = reported

    def _pipeline_step(self, event: dict[str, Any]) -> None:
        """A step the pipeline took after the sessions: which stage, and how it went."""
        name, status, url = event.get("stage"), event.get("status"), event.get("url")
        # Only names the log may hold are looked up: anything else is not a step.
        stage = _AFTER_AGENT_NAMED.get(name) if isinstance(name, str) else None
        status = _STATUS_NAMED.get(status) if isinstance(status, str) else None
        if stage is None or status is None:
            return
        url_before = self.after_agent[stage][1]
        self.after_agent[stage] = (status, url if isinstance(url, str) and url else url_before)

    def _set(self, stage: _Session, status: Status) -> None:
        stage.status = stage.root["status"] = status

    def diagram(self, live: bool) -> Diagram:
        """The run as read so far. What `live` decides is worked out for this diagram
        only, so a log can be read on after a diagram of it was asked for."""
        # Every stage as read: its name, status, and the pull request it names.
        as_read: list[tuple[Stage, Status, str | None]] = [
            (session.name, session.status, None) for session in self.sessions
        ]
        for name, (status, url) in self.after_agent.items():
            as_read.append((name, status, url))
        statuses = _statuses_shown([(name, status) for name, status, _ in as_read], live)
        stages: list[dict[str, Any]] = []
        nodes: list[Node] = []
        active: dict[str, Any] | None = None
        for stage, status in zip(self.sessions, statuses):
            for node in stage.nodes:
                waiting = node is stage.root or node["status"] == "running"
                node_status: Status = status if waiting else node["status"]
                steps = [_step_shown(step, status) for step in node["steps"]]
                nodes.append(
                    {
                        **node,
                        "status": node_status,
                        "steps": steps,
                        "spend": self._spend(stage, node),
                        "context": _context(stage, stage.tallies[node["id"]]),
                    }
                )
            if status == "running" and stage.active is not None:
                active = {"node": stage.active["id"], "step": len(stage.active["steps"]) - 1}
        roots = {stage.name: stage.root["id"] for stage in self.sessions}
        durations = {stage.name: stage.duration_ms for stage in self.sessions}
        for (name, _, url), status in zip(as_read, statuses):
            stages.append(
                {
                    "name": name,
                    "title": STAGE_TITLES[name],
                    "status": status,
                    # The stages after the sessions have no node of their own.
                    "root": roots.get(name),
                    "duration_ms": durations.get(name),
                    "url": url,  # the pull request the stage is about, when it names one
                }
            )
        return {
            "outcome": self._outcome(live, statuses),
            # What the whole run consumed: the sum of its nodes' Spend.
            "spend": _total(nodes),
            # The Context fill of the main session last at work.
            "context": self._main_context(),
            "stages": stages,
            # The node at work in the stage still running, and what it is doing now.
            "active": active,
            "nodes": nodes,
            "edges": list(self.edges),
        }

    def _spend(self, stage: _Session, node: Node) -> Spend:
        tally = stage.tallies[node["id"]]
        input_tokens, output_tokens, cache_read = tally.tokens
        duration = tally.reported_ms
        if node is stage.root and stage.status != "running":
            duration = stage.duration_ms  # the time of the session's turns
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens + (stage.unstreamed_output if node is stage.root else 0),
            "cache_read_tokens": cache_read,
            "duration_ms": tally.span_ms() if duration is None else duration,
            "steps": len(node["steps"]),
            "cost_usd": stage.cost_usd if node is stage.root else None,
        }

    def _main_context(self) -> ContextFill | None:
        stage = self.stage or (self.sessions[-1] if self.sessions_seen else None)
        return None if stage is None else _context(stage, stage.tallies[stage.root["id"]])

    def _outcome(self, live: bool, statuses: list[Status]) -> str:
        """How the run ended, as the pipeline decided it.

        A failed stage fails the run, except a best-effort one: once the work is merged,
        a release pull request that could not be updated leaves its stage failed and the
        run done.

        The sessions' answers are read the way the pipeline reads them: an implement
        session that did not finish, critical PR review findings that no fix session
        took up, or a fix session that left critical findings failed the run even though
        every session ended well. Logs from before the PR review (an implement session
        that reviewed its own change alone, or `blocking` findings) are read as they
        were then.
        """
        if live:
            return "running"
        stages = STAGES + AFTER_AGENT
        if any(status == "failed" and name not in BEST_EFFORT for name, status in zip(stages, statuses)):
            return "failed"
        if "done" not in statuses:
            return "unknown"
        implement, review, fix = (stage.answer for stage in self.sessions)
        reported = implement.get("status") if isinstance(implement, dict) else None
        if reported == "needs_info":
            return "needs-info"
        if isinstance(reported, str) and reported != "done":
            return "failed"
        # A spec done with a ticket that did not land fails, as in the pipeline.
        tickets = reported_tickets(implement)
        if tickets is not None and not all(merged for merged, _ in tickets.values()):
            return "failed"
        critical = review.get("critical") if isinstance(review, dict) else None
        if _any(critical):
            left = fix.get("unresolved_critical") if isinstance(fix, dict) else None
            if statuses[2] != "done" or _any(left):
                return "failed"
        # An implement session's findings count only when it was the run's one session:
        # with a separate review the pipeline does not read them.
        alone = statuses[1] == "skipped"
        for answer in ((implement, fix) if alone else (fix,)):
            left_blocking = answer.get("unresolved_blocking") if isinstance(answer, dict) else None
            if _any(left_blocking):
                return "failed"
        return "done"


def _statuses_shown(statuses: list[tuple[Stage, Status]], live: bool) -> list[Status]:
    """The stages' statuses as the diagram shows them.

    A stage that never started was skipped once one the pipeline takes after it has
    started, or once the run has ended. In a run that has ended, a stage still at work
    was interrupted.
    """
    shown: list[Status] = []
    for name, status in statuses:
        later = any(
            after not in ("pending", "skipped")
            for other, after in statuses
            if PIPELINE_ORDER.index(other) > PIPELINE_ORDER.index(name)
        )
        if status == "pending" and (later or not live):
            status = "skipped"
        elif status == "running" and not live:
            status = "failed"
        shown.append(status)
    return shown


def _step_shown(step: Step, stage_status: Status) -> Step:
    """A copy of `step` as of now: a call still waiting for its answer once its session
    is no longer at work was interrupted."""
    if step["type"] == "tool" and step["status"] == "running" and stage_status != "running":
        return {**step, "status": "failed"}
    return cast(Step, dict(step))


def _any(findings: Any) -> bool:
    """Whether a findings list from a session holds any finding."""
    return isinstance(findings, list) and any(str(item).strip() for item in findings)


def _tool_step(tool: str, arguments: dict[str, Any]) -> ToolStep:
    """A call to `tool`, waiting for its answer: the tool's name and what it was pointed at."""
    target = None
    for key in SUMMARY_ARGUMENTS:
        value = arguments.get(key)
        summary = _one_line(value) if isinstance(value, str) else ""
        if summary:
            target = _cut(summary, TARGET_LIMIT)
            break
    return {
        "type": "tool",
        "tool": _cut(_one_line(tool), LABEL_LIMIT),
        "target": target,
        "status": "running",
        "duration_ms": None,
        "output": None,
        "trimmed": False,
    }


def _text(content: Any) -> str:
    """A tool's answer as text: a string, or the text of a list of content blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [block.get("text") for block in content if isinstance(block, dict)]
        return "\n".join(part for part in parts if isinstance(part, str))
    return ""


def _total(nodes: list[Node]) -> Spend:
    """What the run consumed: its nodes' tokens, steps and costs added up, and its
    sessions' durations, since the work inside a session falls within its time. A
    duration or cost that no node has stays None."""
    total = _no_spend()
    for node in nodes:
        spent = node["spend"]
        total["input_tokens"] += spent["input_tokens"]
        total["output_tokens"] += spent["output_tokens"]
        total["cache_read_tokens"] += spent["cache_read_tokens"]
        total["steps"] += spent["steps"]
        total["cost_usd"] = _sum_known(total["cost_usd"], spent["cost_usd"])
        if node["kind"] == "session":
            total["duration_ms"] = _sum_known(total["duration_ms"], spent["duration_ms"])
    return total


_Amount = TypeVar("_Amount", int, float)  # a duration in milliseconds, or a cost in dollars


def _sum_known(total: _Amount | None, more: _Amount | None) -> _Amount | None:
    """The sum of two amounts, either of which may be unknown; None only when both are."""
    return total if more is None else more if total is None else total + more


def _context(stage: _Session, tally: _Tally) -> ContextFill | None:
    if tally.context is None:
        return None
    tokens, model = tally.context
    context_window = _context_window(stage.context_windows, model)
    return {"tokens": tokens, "context_window": context_window, "fill": round(tokens / context_window, 6)}


def _context_window(context_windows: dict[str, int], model: str) -> int:
    """A model's context window, as its session's result reported it. The result may
    name the model without the date its messages carry."""
    if model in context_windows:
        return context_windows[model]
    named = [name for name in context_windows if model.startswith(name)]
    return context_windows[max(named, key=len)] if named else DEFAULT_CONTEXT_WINDOW


def _context_windows(model_usage: Any) -> dict[str, int]:
    """The context window of each model in a result's `modelUsage`."""
    if not isinstance(model_usage, dict):
        return {}
    found: dict[str, int] = {}
    for model, used in model_usage.items():
        size = used.get("contextWindow") if isinstance(used, dict) else None
        if isinstance(model, str) and isinstance(size, int) and not isinstance(size, bool) and size > 0:
            found[model] = size
    return found


def stamp_time(stamp: Any) -> datetime | None:
    """An ISO 8601 time from a log, such as `2026-12-15T22:51:29.755Z`; None when it is
    not one, or names no zone."""
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _event_ms(event: dict[str, Any]) -> float | None:
    """When an event was logged, in milliseconds since the epoch, if it says: a message
    by its `timestamp`, any other event by the time the agent runner wrote it."""
    for key in ("timestamp", "written_at"):
        moment = stamp_time(event.get(key))
        if moment is not None:
            return moment.timestamp() * 1000
    return None


def _tokens(usage: dict[str, Any], key: str) -> int:
    """A token count from a usage record; 0 when it is missing or not a count."""
    value = usage.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _cut(text: str, limit: int) -> str:
    """`text` in at most `limit` characters, the cut marked with an ellipsis."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _blocks(event: dict[str, Any]) -> list[dict[str, Any]]:
    """The content blocks of a message event, whatever shape the event really has."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
