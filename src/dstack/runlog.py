"""The log parser: one run log, as the agent runner captured it, into a run graph.

The graph is the run's stages, its nodes (sessions, skills, sub-agents) and the
arrows that say which node started which. Each node carries its steps (the tool
calls it made and what the agent said, in order), its Spend and, for sessions and
sub-agents, its Context fill."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal, TypeGuard, TypedDict

from dstack.spec_progress import TICKET_DESCRIPTION, reported_tickets

STAGES = ("implement", "review", "fix")  # the sessions of a run, in the order they are appended
# What the diagram calls each stage: the review is of the pull request, after implementation.
STAGE_TITLES = {"implement": "implement", "review": "PR review", "fix": "fix"}
SKILL_TOOL = "Skill"
AGENT_TOOLS = frozenset({"Agent", "Task"})  # the sub-agent tool, under its current and old name
LABEL_LIMIT = 80
COMMAND_LIMIT = 160
# The argument that says what a command did, the first one a call has: the shell
# command, the file, the search pattern.
SUMMARY_ARGUMENTS = ("command", "file_path", "notebook_path", "pattern", "path", "query", "url")

# What a step keeps of a tool's output or of the agent's words; the rest is marked trimmed.
OUTPUT_LIMIT = 20_000
# The context window a model is given until a session's result names its own: what
# Claude's current models have.
DEFAULT_CONTEXT_WINDOW = 1_000_000

Diagram = dict[str, Any]
Status = Literal["pending", "running", "done", "failed", "skipped"]
Kind = Literal["session", "skill", "agent"]
Step = dict[str, Any]


class Spend(TypedDict):
    """What a node, or the whole run, used: the tokens of its messages, how long it took
    and how many steps it has."""

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    duration_ms: int | None
    steps: int


class ContextFill(TypedDict):
    """How full an agent's context was at its last message."""

    tokens: int
    window: int
    percent: float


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
        self._events = 0  # events read so far
        self._drawn: dict[bool, tuple[int, Diagram]] = {}  # the last diagram, live and not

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
        self._events += 1
        return True

    def diagram(self, *, live: bool = False) -> Diagram:
        """The run as far as it has been read. Treat it as read-only: until another event
        is read, the same diagram is given again."""
        drawn = self._drawn.get(live)
        if drawn is None or drawn[0] != self._events:
            drawn = self._drawn[live] = self._events, self._run.diagram(live)
        return drawn[1]


class _Node:
    """A session, skill or sub-agent, and what the log has said about it so far."""

    def __init__(
        self, id: str, stage: str, kind: Kind, label: str, status: Status, at: float | None
    ) -> None:
        self.id, self.stage, self.kind, self.label = id, stage, kind, label
        self.status: Status = status
        self.steps: list[Step] = []  # its tool calls and messages, in order
        self.ticket: int | None = None  # the spec's ticket a sub-agent built or merged
        # Sub-agents started together by one caller and at work at the same time share a
        # group, named after its first one, and are shown side by side. Only sub-agents
        # have one.
        self.group: str | None = None
        self.tokens = [0, 0, 0]  # input, output and cache-read tokens of its messages
        self.start = self.end = at  # the first and last time it was seen at work
        # The context of its last message: its tokens and the model's name. Only the
        # nodes that have a context of their own, sessions and sub-agents, keep one.
        self.context: tuple[int, str | None] | None = None
        self.cost_usd: float | None = None  # a session's, as its last result gave it

    def seen(self, at: float | None) -> None:
        if at is None:
            return
        self.start = at if self.start is None else min(self.start, at)
        self.end = at if self.end is None else max(self.end, at)

    def span_ms(self) -> int | None:
        if self.start is None or self.end is None:
            return None
        return max(0, round((self.end - self.start) * 1000))


class _Stage:
    def __init__(self, name: str) -> None:
        self.name = name
        self.status: Status = "pending"
        self.duration_ms: int | None = None
        self.answer: Any = None  # the session's structured result
        self.root = _Node(name, name, "session", name, "pending", None)
        self.nodes = [self.root]
        self.by_call: dict[str, _Node] = {}  # the node each call created
        self.agents: dict[str, _Node] = {}  # the sub-agent each call started
        # The step each ordinary call made, the node it belongs to and when it was made.
        self.calls: dict[str, tuple[Step, _Node, float | None]] = {}
        # Sub-agents run in the background: their call is answered at once, and they are
        # done only when their task's notification arrives.
        self.background: set[str] = set()
        self.latest_skill: dict[str | None, _Node] = {}  # per context
        self.groups: dict[str, list[_Node]] = {}  # the latest group of sub-agents, per caller
        self.active: _Node | None = None  # the node that last received a step


class _Run:
    def __init__(self) -> None:
        self.stages = [_Stage(name) for name in STAGES]
        self.sessions_seen = 0  # sessions seen so far; any beyond the stages there are is ignored
        self.session: str | None = None  # the name of the session being read, if it gave one
        self.arrows: list[dict[str, str]] = []
        # A message is logged once per content block, each time with the message's usage:
        # what each message was counted as so far, and on which node.
        self.charged: dict[str, tuple[_Node, tuple[int, int, int]]] = {}
        self.windows: dict[str, int] = {}  # each model's context window, as results name it

    @property
    def stage(self) -> _Stage | None:
        """The stage of the session being read."""
        return self.stages[self.sessions_seen - 1] if 0 < self.sessions_seen <= len(self.stages) else None

    def read(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        self._follow_session(event)
        stage = self.stage
        if stage is None:
            return
        at = _time(event)
        if kind in ("assistant", "user", "result"):
            stage.root.seen(at)
        if kind == "assistant":
            parent = event.get("parent_tool_use_id")
            context = parent if isinstance(parent, str) else None
            self._usage(stage, context, event.get("message"))
            for block in _blocks(event):
                if block.get("type") == "tool_use":
                    self._call(stage, block, context, at)
                elif block.get("type") == "text":
                    self._message(stage, block, context, at)
        elif kind == "user":
            for block in _blocks(event):
                if block.get("type") == "tool_result":
                    self._result(stage, block, at)
        elif kind == "system":
            self._task(stage, event, at)
        elif kind == "result":
            self._session_result(stage, event)

    def _session_result(self, stage: _Stage, event: dict[str, Any]) -> None:
        # The end of a turn. A session that left sub-agents at work in the background
        # starts another turn when one of them is done; its last turn ends it. What
        # is still running when a session has ended is shown with the session's end.
        failed = bool(event.get("is_error")) or event.get("subtype") != "success"
        self._set(stage, "failed" if failed else "done")
        duration = event.get("duration_ms")
        if _count(duration):
            stage.duration_ms = (stage.duration_ms or 0) + duration  # the turns' time
        # A session answers once per turn; the pipeline reads the last answer given.
        answer = event.get("structured_output")
        if isinstance(answer, dict):
            stage.answer = answer
        # Each turn's result gives the session's cost so far.
        cost = event.get("total_cost_usd")
        if isinstance(cost, int | float) and not isinstance(cost, bool) and cost >= 0:
            stage.root.cost_usd = float(cost)
        models = event.get("modelUsage")
        for model, used in models.items() if isinstance(models, dict) else ():
            window = used.get("contextWindow") if isinstance(used, dict) else None
            if isinstance(model, str) and _count(window) and window > 0:
                self.windows[model] = window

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
        self.sessions_seen = min(self.sessions_seen + 1, len(self.stages) + 1)
        if self.stage is not None:
            self._set(self.stage, "running")

    @staticmethod
    def _caller(stage: _Stage, context: str | None) -> _Node:
        """Where work done in `context` belongs: the skill last triggered there; before
        any skill, the sub-agent the context is, or the session itself."""
        return stage.latest_skill.get(context) or stage.agents.get(context or "", stage.root)

    def _usage(self, stage: _Stage, context: str | None, message: Any) -> None:
        """Count a message's tokens to the node at work, and keep how full the context
        it was written in is: the session's, or a sub-agent's own."""
        if not isinstance(message, dict):
            return
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return
        tokens = [
            value if _count(value) else 0
            for value in (
                usage.get("input_tokens"),
                usage.get("output_tokens"),
                usage.get("cache_read_input_tokens"),
                usage.get("cache_creation_input_tokens"),
            )
        ]
        spent = (tokens[0], tokens[1], tokens[2])
        message_id = message.get("id")
        node = self._caller(stage, context)
        if isinstance(message_id, str):
            if message_id in self.charged:
                node, before = self.charged[message_id]
                node.tokens = [now - then for now, then in zip(node.tokens, before)]
            self.charged[message_id] = node, spent
        node.tokens = [now + more for now, more in zip(node.tokens, spent)]
        owner = stage.root if context is None else stage.agents.get(context)
        if owner is not None:
            model = message.get("model")
            owner.context = tokens[0] + tokens[2] + tokens[3], model if isinstance(model, str) else None

    def _call(self, stage: _Stage, block: dict[str, Any], context: str | None, at: float | None) -> None:
        """A tool call. A skill or a sub-agent becomes a node; any other call is a
        step of the node that made it."""
        name, call_id, arguments = block.get("name"), block.get("id"), block.get("input")
        arguments = arguments if isinstance(arguments, dict) else {}
        caller = self._caller(stage, context)
        kind: Kind
        if name == SKILL_TOOL:
            kind, label = "skill", arguments.get("skill")
        elif isinstance(name, str) and name in AGENT_TOOLS:
            kind, label = "agent", arguments.get("description") or arguments.get("subagent_type")
        else:
            if isinstance(name, str) and name.strip():
                step: Step = {
                    "kind": "tool",
                    "id": call_id if isinstance(call_id, str) else None,
                    "tool": _cut(_one_line(name), LABEL_LIMIT),
                    "target": _target(arguments),
                    "status": "running",
                    "duration_ms": None,
                    "output": None,
                    "output_trimmed": False,
                }
                self._step(stage, caller, step, at)
                if isinstance(call_id, str):
                    stage.calls[call_id] = step, caller, at
            return
        if not isinstance(label, str) or not label.strip():
            label = "skill" if kind == "skill" else "sub-agent"
        label = _one_line(label)[:LABEL_LIMIT]
        node = _Node(f"{stage.name}-{len(stage.nodes)}", stage.name, kind, label, "running", at)
        caller.seen(at)
        ticket = TICKET_DESCRIPTION.match(label) if kind == "agent" else None
        node.ticket = int(ticket.group(1)) if ticket else None
        if kind == "agent":
            self._group(stage, caller, node)
        stage.nodes.append(node)
        self.arrows.append({"from": caller.id, "to": node.id})
        if isinstance(call_id, str):
            stage.by_call[call_id] = node
            if kind == "agent":
                stage.agents[call_id] = node
        if kind == "skill":
            stage.latest_skill[context] = node

    def _message(self, stage: _Stage, block: dict[str, Any], context: str | None, at: float | None) -> None:
        """What the agent said: a step of the node at work where it said it."""
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            text, trimmed = _trim(text.strip())
            step: Step = {"kind": "message", "text": text, "trimmed": trimmed}
            self._step(stage, self._caller(stage, context), step, at)

    @staticmethod
    def _step(stage: _Stage, node: _Node, step: Step, at: float | None) -> None:
        node.steps.append(step)
        node.seen(at)
        stage.active = node

    def _group(self, stage: _Stage, caller: _Node, node: _Node) -> None:
        """Put a new sub-agent beside its caller's latest ones while all of them are still
        at work; once any of them is done, it starts a group of its own."""
        group = stage.groups.get(caller.id)
        if group and all(member.status == "running" for member in group):
            group.append(node)
        else:
            group = stage.groups[caller.id] = [node]
        node.group = group[0].id

    def _result(self, stage: _Stage, block: dict[str, Any], at: float | None) -> None:
        call_id = block.get("tool_use_id")
        if not isinstance(call_id, str):
            return
        failed = bool(block.get("is_error"))
        node = stage.by_call.get(call_id)
        if node is not None and call_id not in stage.background:
            node.status = "failed" if failed else "done"
            node.seen(at)
        found = stage.calls.get(call_id)
        if found is None:
            return
        step, caller, started = found
        step["status"] = "failed" if failed else "done"
        step["output"], step["output_trimmed"] = _trim(_output(block.get("content")))
        if at is not None and started is not None:
            step["duration_ms"] = max(0, round((at - started) * 1000))
        caller.seen(at)

    def _task(self, stage: _Stage, event: dict[str, Any], at: float | None) -> None:
        """A sub-agent's task started or ended: what decides a background sub-agent's status."""
        call_id = event.get("tool_use_id")
        node = stage.agents.get(call_id) if isinstance(call_id, str) else None
        if node is None or not isinstance(call_id, str):
            return
        subtype = event.get("subtype")
        if subtype == "task_started" and event.get("is_backgrounded") is True:
            stage.background.add(call_id)
            node.status = "running"  # even if the launch was acknowledged first
        elif subtype == "task_notification":
            stage.background.add(call_id)  # its call's answer, if any is still to come, says less
            node.status = "done" if event.get("status") == "completed" else "failed"
            node.seen(at)

    def _set(self, stage: _Stage, status: Status) -> None:
        stage.status = stage.root.status = status

    def diagram(self, live: bool) -> Diagram:
        """The run as read so far. What `live` decides is worked out for this diagram
        only, so a log can be read on after a diagram of it was asked for."""
        stages: list[dict[str, Any]] = []
        nodes: list[dict[str, Any]] = []
        active: dict[str, Any] | None = None
        for stage in self.stages:
            status: Status = stage.status
            if not live and status == "running":
                status = "failed"  # interrupted
            elif not live and status == "pending":
                status = "skipped"
            current = stage.active if status == "running" and stage.active else None
            for node in stage.nodes:
                waiting = node is stage.root or node.status == "running"
                shown: Status = status if waiting else node.status
                steps = [self._shown_step(step, status) for step in node.steps]
                if node is current:
                    steps[-1]["current"] = True
                    active = {"node": node.id, "step": len(steps) - 1, "command": _summary(steps[-1])}
                nodes.append(self._node(node, shown, steps, stage))
            stages.append(
                {
                    "name": stage.name,
                    "title": STAGE_TITLES[stage.name],
                    "status": status,
                    "root": stage.root.id,
                    "duration_ms": stage.duration_ms,
                }
            )
        costs = [node["cost_usd"] for node in nodes if node["cost_usd"] is not None]
        durations = [stage["duration_ms"] for stage in stages if stage["duration_ms"] is not None]
        spend: Spend = {
            "input_tokens": sum(node["spend"]["input_tokens"] for node in nodes),
            "output_tokens": sum(node["spend"]["output_tokens"] for node in nodes),
            "cache_read_tokens": sum(node["spend"]["cache_read_tokens"] for node in nodes),
            "duration_ms": sum(durations) if durations else None,
            "steps": sum(node["spend"]["steps"] for node in nodes),
        }
        return {
            "outcome": self._outcome(live, [stage["status"] for stage in stages]),
            "stages": stages,
            # The node at work in the stage still running, and its current step.
            "active": active,
            "nodes": nodes,
            "arrows": list(self.arrows),
            "spend": spend,
            # What the sessions would have cost on the API, as Claude reported it.
            "cost_usd": round(sum(costs), 6) if costs else None,
        }

    @staticmethod
    def _shown_step(step: Step, stage_status: Status) -> Step:
        """A step as shown: a call still waiting for its answer in a stage that is no
        longer running ended with its stage."""
        shown = dict(step)
        if shown.get("status") == "running" and stage_status != "running":
            shown["status"] = "failed" if stage_status == "failed" else "done"
        return shown

    def _node(self, node: _Node, status: Status, steps: list[Step], stage: _Stage) -> dict[str, Any]:
        duration = stage.duration_ms if node is stage.root and stage.duration_ms is not None else node.span_ms()
        spend: Spend = {
            "input_tokens": node.tokens[0],
            "output_tokens": node.tokens[1],
            "cache_read_tokens": node.tokens[2],
            "duration_ms": duration,
            "steps": len(steps),
        }
        return {
            "id": node.id,
            "stage": node.stage,
            "kind": node.kind,
            "label": node.label,
            "status": status,
            "steps": steps,
            "ticket": node.ticket,
            "group": node.group,
            "spend": spend,
            "context": self._context(node),
            "cost_usd": node.cost_usd if node.kind == "session" else None,
        }

    def _outcome(self, live: bool, statuses: list[str]) -> str:
        """How the run ended, as far as its log can tell: what followed the sessions
        (the pull request, its checks, the merge) is not in the log.

        The sessions' answers are read the way the pipeline reads them: an implement
        session that did not finish, critical PR review findings that no fix session
        took up, or a fix session that left critical findings failed the run even though
        every session ended well. Logs from before the PR review (an implement session
        that reviewed its own change alone, or `blocking` findings) are read as they
        were then.
        """
        if live:
            return "running"
        if "failed" in statuses:
            return "failed"
        if "done" not in statuses:
            return "unknown"
        implement, review, fix = (stage.answer for stage in self.stages)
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

    def _context(self, node: _Node) -> ContextFill | None:
        if node.context is None or node.kind == "skill":
            return None
        tokens, model = node.context
        window = self.windows.get(model or "", DEFAULT_CONTEXT_WINDOW)
        return {"tokens": tokens, "window": window, "percent": round(100 * tokens / window, 1)}


def _any(findings: Any) -> bool:
    """Whether a findings list from a session holds any finding."""
    return isinstance(findings, list) and any(str(item).strip() for item in findings)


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


def _count(value: Any) -> TypeGuard[int]:
    """Whether a value from the log is a whole number of something."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _time(event: dict[str, Any]) -> float | None:
    """When an event was written, in seconds since the epoch, if it says."""
    stamp = event.get("timestamp") or event.get("written_at")
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _target(arguments: dict[str, Any]) -> str:
    """One short line on what a call was pointed at: its first summary argument."""
    for key in SUMMARY_ARGUMENTS:
        value = arguments.get(key)
        summary = _one_line(value) if isinstance(value, str) else ""
        if summary:
            return _cut(summary, COMMAND_LIMIT)
    return ""


def _summary(step: Step) -> str:
    """A step in one short line: the tool and its target, or the start of a message."""
    if step["kind"] == "tool":
        return f"{step['tool']}: {step['target']}" if step["target"] else step["tool"]
    return _cut(_one_line(step["text"]), COMMAND_LIMIT)


def _output(content: Any) -> str:
    """The text of a tool's answer, whichever shape it was logged in."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif isinstance(block, dict) and block.get("type") == "image":
            parts.append("[image]")
    return "\n".join(parts)


def _trim(text: str) -> tuple[str, bool]:
    """`text` in at most OUTPUT_LIMIT characters, and whether it was cut."""
    return (text, False) if len(text) <= OUTPUT_LIMIT else (text[:OUTPUT_LIMIT], True)
