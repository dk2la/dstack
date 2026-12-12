"""The log parser: one run log, as the agent runner captured it, into a run diagram."""

from __future__ import annotations

import json
from typing import Any

STAGES = ("implement", "review", "fix")  # the sessions of a run, in the order they are appended
SKILL_TOOL = "Skill"
AGENT_TOOLS = frozenset({"Agent", "Task"})  # the sub-agent tool, under its current and old name
LABEL_LIMIT = 80

Diagram = dict[str, Any]


def parse_log(data: bytes, *, live: bool = False) -> Diagram:
    """The diagram of the run whose log holds `data`. Never raises on what the log holds.

    Lines that are not JSON objects and events of unknown types are skipped, so a damaged
    log gives the part of the diagram that could be read.

    Whether the run is `live` is the caller's knowledge, not the log's. In a run that has
    ended, a stage that never started was skipped, and a stage or node still waiting for
    its result was interrupted and is shown as failed.
    """
    run = _Run()
    for line in data.split(b"\n"):
        line = line.strip()
        if not line.startswith(b"{"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):  # not JSON, not text, or a last line cut short
            continue
        if isinstance(event, dict):
            run.read(event)
    return run.diagram(live)


class _Stage:
    def __init__(self, name: str) -> None:
        self.name = name
        self.status = "pending"
        self.duration_ms: int | None = None
        self.answer: Any = None  # the session's structured result
        self.root = _node(name, name, "session", name, "pending")
        self.nodes = [self.root]
        self.by_call: dict[str, dict[str, Any]] = {}  # the node each call created
        self.latest_skill: dict[str | None, dict[str, Any]] = {}  # per context


def _node(id: str, stage: str, kind: str, label: str, status: str) -> dict[str, Any]:
    return {"id": id, "stage": stage, "kind": kind, "label": label, "status": status}


class _Run:
    def __init__(self) -> None:
        self.stages = [_Stage(name) for name in STAGES]
        self.opened = 0  # sessions seen so far; any beyond the stages there are is ignored
        self.session: str | None = None  # the name of the session being read, if it gave one
        self.arrows: list[dict[str, str]] = []

    @property
    def stage(self) -> _Stage | None:
        """The stage of the session being read."""
        return self.stages[self.opened - 1] if 0 < self.opened <= len(self.stages) else None

    def read(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        self._follow_session(event)
        stage = self.stage
        if stage is None:
            return
        if kind == "assistant":
            for block in _blocks(event):
                if block.get("type") == "tool_use":
                    self._call(stage, block, event.get("parent_tool_use_id"))
        elif kind == "user":
            for block in _blocks(event):
                if block.get("type") == "tool_result":
                    self._result(stage, block)
        elif kind == "result":
            failed = bool(event.get("is_error")) or event.get("subtype") != "success"
            self._end(stage, "failed" if failed else "done")
            duration = event.get("duration_ms")
            stage.duration_ms = duration if isinstance(duration, int) else None
            stage.answer = event.get("structured_output")

    def _follow_session(self, event: dict[str, Any]) -> None:
        """Open the next stage when `event` belongs to a session not seen before.

        Every event names its session, so the first one of a new session opens the stage
        even when the session's start event itself was lost.
        """
        session = event.get("session_id")
        session = session if isinstance(session, str) and session else None
        kind = event.get("type")
        started = kind == "system" and event.get("subtype") == "init"
        if self.opened == 0:
            new = session is not None or started or kind in ("assistant", "user", "result")
        elif session is None:
            new = started
        elif self.session is None and self.stage and self.stage.status == "running":
            new = False  # the session at work had lost its name; this is it
        else:
            new = session != self.session
        self.session = session or self.session
        if not new:
            return
        self.session = session
        self.opened = min(self.opened + 1, len(self.stages) + 1)
        if self.stage is not None:
            self._set(self.stage, "running")

    def _call(self, stage: _Stage, block: dict[str, Any], parent: Any) -> None:
        """A tool call. Only a skill or a sub-agent becomes a node."""
        name, call, given = block.get("name"), block.get("id"), block.get("input")
        given = given if isinstance(given, dict) else {}
        if name == SKILL_TOOL:
            kind, label = "skill", given.get("skill")
        elif isinstance(name, str) and name in AGENT_TOOLS:
            kind, label = "agent", given.get("description") or given.get("subagent_type")
        else:
            return
        if not isinstance(label, str) or not label.strip():
            label = "skill" if kind == "skill" else "sub-agent"
        context = parent if isinstance(parent, str) else None
        # The caller is the skill last triggered where the call was made; before any
        # skill, it is the sub-agent the call was made in, or the session itself.
        caller = stage.latest_skill.get(context) or stage.by_call.get(context or "", stage.root)
        label = " ".join(label.split())[:LABEL_LIMIT]
        node = _node(f"{stage.name}-{len(stage.nodes)}", stage.name, kind, label, "running")
        stage.nodes.append(node)
        self.arrows.append({"from": caller["id"], "to": node["id"]})
        if isinstance(call, str):
            stage.by_call[call] = node
        if kind == "skill":
            stage.latest_skill[context] = node

    def _result(self, stage: _Stage, block: dict[str, Any]) -> None:
        call = block.get("tool_use_id")
        node = stage.by_call.get(call) if isinstance(call, str) else None
        if node is not None:
            node["status"] = "failed" if block.get("is_error") else "done"

    def _set(self, stage: _Stage, status: str) -> None:
        stage.status = stage.root["status"] = status

    def _end(self, stage: _Stage, status: str) -> None:
        """The session is over: nothing in its stage is still running."""
        self._set(stage, status)
        for node in stage.nodes:
            if node["status"] == "running":
                node["status"] = status

    def diagram(self, live: bool) -> Diagram:
        if not live:
            for stage in self.stages:
                if stage.status == "running":
                    self._end(stage, "failed")
                elif stage.status == "pending":
                    self._set(stage, "skipped")
        return {
            "outcome": self._outcome(live),
            "stages": [
                {
                    "name": stage.name,
                    "status": stage.status,
                    "root": stage.root["id"],
                    "duration_ms": stage.duration_ms,
                }
                for stage in self.stages
            ],
            "nodes": [node for stage in self.stages for node in stage.nodes],
            "arrows": self.arrows,
        }

    def _outcome(self, live: bool) -> str:
        """How the run ended, as far as its log can tell: what followed the sessions
        (the pull request, its checks, the merge) is not in the log."""
        if live:
            return "running"
        statuses = [stage.status for stage in self.stages]
        if "failed" in statuses:
            return "failed"
        if "done" not in statuses:
            return "unknown"
        answer = self.stages[0].answer
        said = answer.get("status") if isinstance(answer, dict) else None
        return {"needs_info": "needs-info", "failed": "failed"}.get(str(said), "done")


def _blocks(event: dict[str, Any]) -> list[dict[str, Any]]:
    """The content blocks of a message event, whatever shape the event really has."""
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
