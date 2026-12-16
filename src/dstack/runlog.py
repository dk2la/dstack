"""The log parser: one run log, as the agent runner captured it, into a run diagram."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal, TypedDict, cast

from dstack.spec_progress import TICKET_DESCRIPTION, reported_tickets

STAGES = ("implement", "review", "fix")  # the sessions of a run, in the order they are appended
# What dstack does once the sessions are over, in this order: push the branch and open its
# pull request, wait for CI, merge, and list the issue in the release pull request. The
# pipeline writes each step into the run's log as a `PIPELINE_EVENT` line.
AFTER_AGENT = ("pr", "ci", "merge", "release")
PIPELINE_EVENT = "dstack"
# What the diagram calls each stage: the review is of the pull request, after implementation.
STAGE_TITLES = {
    "implement": "implement",
    "review": "PR review",
    "fix": "fix",
    "pr": "push + PR",
    "ci": "CI",
    "merge": "merge",
    "release": "release PR",
}
STATUSES: frozenset[str] = frozenset({"pending", "running", "done", "failed", "skipped"})
SKILL_TOOL = "Skill"
AGENT_TOOLS = frozenset({"Agent", "Task"})  # the sub-agent tool, under its current and old name
LABEL_LIMIT = 80
TARGET_LIMIT = 160
# How much of a tool's output a step keeps; past it, the output is cut and marked trimmed.
OUTPUT_LIMIT = 20_000
# The argument that says what a command did, the first one a call has: the shell
# command, the file, the search pattern.
SUMMARY_ARGUMENTS = ("command", "file_path", "notebook_path", "pattern", "path", "query", "url")

Diagram = dict[str, Any]
Status = Literal["pending", "running", "done", "failed", "skipped"]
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
    stage: str
    kind: Kind
    label: str
    status: Status
    steps: list[Step]  # what it did, in order
    ticket: int | None  # the spec's ticket a sub-agent built or merged
    # Sub-agents started together by one caller and at work at the same time share a
    # group, named after its first one, and are shown side by side. Only sub-agents
    # have one.
    group: str | None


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


class _Stage:
    def __init__(self, name: str) -> None:
        self.name = name
        self.status: Status = "pending"
        self.duration_ms: int | None = None
        self.answer: Any = None  # the session's structured result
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


def _node(id: str, stage: str, kind: Kind, label: str, status: Status) -> Node:
    return {
        "id": id,
        "stage": stage,
        "kind": kind,
        "label": label,
        "status": status,
        "steps": [],
        "ticket": None,
        "group": None,
    }


class _Run:
    def __init__(self) -> None:
        self.stages = [_Stage(name) for name in STAGES]
        self.sessions_seen = 0  # sessions seen so far; any beyond the stages there are is ignored
        self.session: str | None = None  # the name of the session being read, if it gave one
        # "Started" edges: the caller that started a skill or sub-agent, to that node.
        self.edges: list[dict[str, str]] = []
        # What the pipeline did after the sessions, per stage: its status, and the pull
        # request it is about, when it names one.
        self.after: dict[str, tuple[Status, str | None]] = {
            name: ("pending", None) for name in AFTER_AGENT
        }

    @property
    def stage(self) -> _Stage | None:
        """The stage of the session being read."""
        return self.stages[self.sessions_seen - 1] if 0 < self.sessions_seen <= len(self.stages) else None

    def read(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == PIPELINE_EVENT:
            self._pipeline_step(event)
            return
        self._follow_session(event)
        stage = self.stage
        if stage is None:
            return
        if kind == "assistant":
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
        self.sessions_seen = min(self.sessions_seen + 1, len(self.stages) + 1)
        if self.stage is not None:
            self._set(self.stage, "running")

    def _caller(self, stage: _Stage, event: dict[str, Any]) -> tuple[str | None, Node]:
        """Where `event` happened (the sub-agent's call id, or None for the main session)
        and the node it belongs to: the skill last triggered there; before any skill, the
        sub-agent it happened in, or the session itself."""
        parent = event.get("parent_tool_use_id")
        context = parent if isinstance(parent, str) else None
        return context, stage.latest_skill.get(context) or stage.agents.get(context or "", stage.root)

    def _call(self, stage: _Stage, block: dict[str, Any], event: dict[str, Any]) -> None:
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
                    stage.waiting[call_id] = (step, _time(event))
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
        self.edges.append({"from": caller["id"], "to": node["id"]})
        if isinstance(call_id, str):
            stage.by_call[call_id] = node
            if kind == "agent":
                stage.agents[call_id] = node
        if kind == "skill":
            stage.latest_skill[context] = node

    def _message(self, stage: _Stage, block: dict[str, Any], event: dict[str, Any]) -> None:
        """What the agent said: a step of the node it was said in."""
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            _, node = self._caller(stage, event)
            node["steps"].append({"type": "message", "text": text.strip()})
            stage.active = node

    def _group(self, stage: _Stage, caller: Node, node: Node) -> None:
        """Put a new sub-agent beside its caller's latest ones while all of them are still
        at work; once any of them is done, it starts a group of its own."""
        group = stage.groups.get(caller["id"])
        if group and all(member["status"] == "running" for member in group):
            group.append(node)
        else:
            group = stage.groups[caller["id"]] = [node]
        node["group"] = group[0]["id"]

    def _result(self, stage: _Stage, block: dict[str, Any], event: dict[str, Any]) -> None:
        call_id = block.get("tool_use_id")
        waiting = stage.waiting.pop(call_id, None) if isinstance(call_id, str) else None
        if waiting is not None:
            step, called = waiting
            step["status"] = "failed" if block.get("is_error") else "done"
            answered = _time(event)
            if called is not None and answered is not None:
                step["duration_ms"] = max(0, round((answered - called).total_seconds() * 1000))
            output = _text(block.get("content"))
            step["output"], step["trimmed"] = output[:OUTPUT_LIMIT], len(output) > OUTPUT_LIMIT
        node = stage.by_call.get(call_id) if isinstance(call_id, str) else None
        if node is not None and call_id not in stage.background:
            node["status"] = "failed" if block.get("is_error") else "done"

    def _task(self, stage: _Stage, event: dict[str, Any]) -> None:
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

    def _pipeline_step(self, event: dict[str, Any]) -> None:
        """A step the pipeline took after the sessions: which stage, and how it went."""
        name, status, url = event.get("stage"), event.get("status"), event.get("url")
        if name not in self.after or status not in STATUSES:
            return
        known = self.after[name][1]
        self.after[name] = (cast(Status, status), url if isinstance(url, str) and url else known)

    def _set(self, stage: _Stage, status: Status) -> None:
        stage.status = stage.root["status"] = status

    def diagram(self, live: bool) -> Diagram:
        """The run as read so far. What `live` decides is worked out for this diagram
        only, so a log can be read on after a diagram of it was asked for."""
        recorded: list[tuple[str, Status, str | None]] = [
            (stage.name, stage.status, None) for stage in self.stages
        ]
        for name, (status, url) in self.after.items():
            recorded.append((name, status, url))
        shown = _shown([status for _, status, _ in recorded], live)
        stages: list[dict[str, Any]] = []
        nodes: list[Node] = []
        active: dict[str, Any] | None = None
        for stage, status in zip(self.stages, shown):
            for node in stage.nodes:
                waiting = node is stage.root or node["status"] == "running"
                node_status: Status = status if waiting else node["status"]
                steps = [_step_shown(step, status) for step in node["steps"]]
                nodes.append({**node, "status": node_status, "steps": steps})
            if status == "running" and stage.active is not None:
                active = {"node": stage.active["id"], "step": len(stage.active["steps"]) - 1}
        roots = {stage.name: stage.root["id"] for stage in self.stages}
        durations = {stage.name: stage.duration_ms for stage in self.stages}
        for (name, _, url), status in zip(recorded, shown):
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
            "outcome": self._outcome(live, [stage["status"] for stage in stages]),
            "stages": stages,
            # The node at work in the stage still running, and what it is doing now.
            "active": active,
            "nodes": nodes,
            "edges": list(self.edges),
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


def _shown(statuses: list[Status], live: bool) -> list[Status]:
    """The stages' statuses as the diagram shows them.

    A stage that never started was skipped once a later one has started, or once the run
    has ended. In a run that has ended, a stage still at work was interrupted.
    """
    shown: list[Status] = []
    for index, status in enumerate(statuses):
        later = any(after not in ("pending", "skipped") for after in statuses[index + 1 :])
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


def _time(event: dict[str, Any]) -> datetime | None:
    """When `event` was written, if it says."""
    stamp = event.get("timestamp")
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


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
