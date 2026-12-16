"""The local web page: a read-only HTTP server that lives inside the watcher process."""

from __future__ import annotations

import json
import socket
import sys
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote

from dstack.runs import Known, Runs, main_context

DEFAULT_PORT = 4747
LOOPBACK = "127.0.0.1"
LOCAL_NAMES = frozenset({"localhost", LOOPBACK})
RUN_ROUTE = "/api/runs/"  # followed by a run id


class BoardSource(Protocol):
    def snapshot(self) -> Mapping[str, Any]: ...


class PortUnavailable(Exception):
    """The page's port could not be bound: taken, not permitted or out of range."""


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        # A browser dropping a connection must not print into the watcher's output;
        # anything else is a bug in the handler and is reported as usual.
        if not isinstance(sys.exception(), (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


def _is_local_name(host: str | None) -> bool:
    """Whether a request's Host header names this machine.

    A web page elsewhere can point its own domain at 127.0.0.1 and read the answers;
    its requests carry that domain here, so they are refused.
    """
    name = (host or "").strip()
    if ":" in name:
        name = name.rsplit(":", 1)[0]
    return name.lower() in LOCAL_NAMES


def _answers_on_localhost(port: int) -> bool:
    """Whether something already listens where `localhost:port` leads.

    Binding alone misses a program on the wildcard or the IPv6 loopback address,
    and the browser would then open that program's page instead of ours.
    """
    try:
        found = socket.getaddrinfo("localhost", port, type=socket.SOCK_STREAM)
    except (OSError, OverflowError):
        found = []
    targets = {(family, address[:2]) for family, _, _, _, address in found}
    targets.add((socket.AF_INET, (LOOPBACK, port)))
    for family, address in targets:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                probe.connect(address)
        except (OSError, OverflowError):
            continue
        return True
    return False


class UiServer:
    """Serves the page and its JSON. Binds on creation; answers after `start()`.

    It only ever hands out the board's latest snapshot and asks GitHub nothing itself.
    Run diagrams are read from the logs in `runs_dir`; without one, no run is found.
    """

    def __init__(
        self, board: BoardSource, port: int = DEFAULT_PORT, runs_dir: Path | None = None
    ) -> None:
        self._page = resources.files("dstack").joinpath("ui.html").read_bytes()
        self._board = board
        self._runs = Runs(runs_dir) if runs_dir else None
        if port and _answers_on_localhost(port):
            raise PortUnavailable(f"port {port} is already in use by another program")
        try:
            self._http = _QuietServer((LOOPBACK, port), self._handler())
        except (OSError, OverflowError) as error:
            raise PortUnavailable(f"port {port} cannot be used for the page: {error}") from error
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._http.server_address[:2]
        return str(host), int(port)

    @property
    def url(self) -> str:
        return f"http://localhost:{self.address[1]}/"

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._http.serve_forever, args=(0.05,), name="dstack-ui", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        if self._thread is not None:
            self._http.shutdown()
            self._thread.join()
            self._thread = None
        self._http.server_close()

    def _run(self, run_id: str) -> dict[str, Any] | None:
        """A whole run, or None when the id names no run."""
        if self._runs is None:
            return None
        return self._runs.read(run_id, live=run_id in self._live(), known=self._known(run_id))

    def _known(self, run_id: str) -> Known | None:
        """What the board knows of the issue whose latest run this is. An earlier attempt
        at the issue gets nothing: the issue's pull request is its latest run's."""
        columns = self._board.snapshot().get("columns") or {}
        for column, cards in columns.items():
            for card in cards:
                if card.get("run_id") != run_id:
                    continue
                if column == "done":
                    # A finished issue's card links the release pull request that lists it.
                    return Known(merged=True, release_url=card.get("pr_url"))
                if card.get("kind") == "pull_request":
                    return Known(pr_url=card.get("url"))
                return Known(pr_url=card.get("pr_url"))
        return None

    def _board_now(self) -> Mapping[str, Any]:
        """The board's snapshot, its Working cards with their runs' Context fill as it is
        now: a run's log grows between two passes of the watcher."""
        snapshot = self._board.snapshot()
        columns = snapshot.get("columns") or {}
        working = columns.get("working")
        if self._runs is None or not working:
            return snapshot
        cards: list[dict[str, Any]] = []
        for card in working:
            run = self._runs.read(card["run_id"], live=True) if card.get("run_id") else None
            cards.append({**card, "context": main_context(run) if run else card.get("context")})
        return {**snapshot, "columns": {**columns, "working": cards}}

    def _history(self) -> dict[str, Any]:
        """Every past run, newest first."""
        return {"runs": self._runs.history(self._live()) if self._runs else []}

    def _live(self) -> set[str]:
        """The runs still going: those the board shows as the run of an issue being worked."""
        columns = self._board.snapshot().get("columns") or {}
        return {card["run_id"] for card in columns.get("working", ()) if card.get("run_id")}

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        ui = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the name http.server looks up
                route = self.path.split("?", 1)[0]
                if not _is_local_name(self.headers.get("Host")):
                    self.send_error(403)
                elif route == "/":
                    self._send("text/html; charset=utf-8", ui._page)
                elif route == "/api/board":
                    self._send_json(ui._board_now())
                elif route == "/api/history":
                    self._send_json(ui._history())
                elif route.startswith(RUN_ROUTE):
                    run = ui._run(unquote(route[len(RUN_ROUTE) :]))
                    if run is None:
                        self.send_error(404)
                    else:
                        self._send_json(run)
                else:
                    self.send_error(404)

            def _not_found(self) -> None:
                self.send_error(404)

            do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _not_found  # noqa: N815

            def _send_json(self, content: Any) -> None:
                self._send("application/json", json.dumps(content).encode())

            def _send(self, content_type: str, body: bytes) -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass  # the terminal belongs to the watcher's own lines

        return Handler
