"""How many of a spec's tickets have landed on its spec branch, read from the run's log.

The spec session's stream-json log says it two ways, and the later one wins:

- a merger subagent finishing: a `task_notification` with status "completed" whose
  description starts "Merge #N:" (the prefix dstack's spec prompt imposes) lands #N;
- the session's own structured answer, a `StructuredOutput` call of the main session:
  its `tickets[].merged` replaces whatever was counted before it.

The `result` events are not read: they repeat the structured answers, but the session
writes them all at its very end, after the merges they came before.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

_MERGE = re.compile(r"Merge #(\d+):")


class MergedTickets:
    """The tickets a spec run's log says are merged, read as the log grows."""

    def __init__(self) -> None:
        self.merged: set[int] = set()

    def feed(self, data: bytes) -> int:
        """Read the complete lines in `data`; how many bytes they took."""
        end = data.rfind(b"\n") + 1
        for line in data[:end].splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                self._read(event)
        return end

    def _read(self, event: dict[str, Any]) -> None:
        if event.get("type") == "system" and event.get("subtype") == "task_notification":
            match = _MERGE.match(str(event.get("description") or ""))
            if match and event.get("status") == "completed":
                self.merged.add(int(match[1]))
        elif event.get("type") == "assistant" and event.get("parent_tool_use_id") is None:
            content = (event.get("message") or {}).get("content") or []
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("name") == "StructuredOutput":
                    tickets = (block.get("input") or {}).get("tickets")
                    if isinstance(tickets, list):
                        self.merged = {
                            ticket["number"]
                            for ticket in tickets
                            if isinstance(ticket, dict)
                            and isinstance(ticket.get("number"), int)
                            and ticket.get("merged") is True
                        }


class SpecProgress:
    """Each log's merged tickets, every log read only as far as it has grown."""

    def __init__(self) -> None:
        self._read: dict[Path, tuple[MergedTickets, int, int]] = {}

    def merged(self, log: Path) -> frozenset[int] | None:
        """The tickets the log says are merged, or None when it cannot be read."""
        try:
            with log.open("rb") as file:
                inode = os.fstat(file.fileno()).st_ino
                reader, consumed, known = self._read.get(log, (MergedTickets(), 0, inode))
                if inode != known or file.seek(0, 2) < consumed:
                    reader, consumed = MergedTickets(), 0  # not the log that was read
                file.seek(consumed)
                consumed += reader.feed(file.read())
        except OSError:
            return None
        self._read[log] = reader, consumed, inode
        return frozenset(reader.merged)
