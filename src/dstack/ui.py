"""The local web page: a read-only HTTP server that lives inside the watcher process."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any

DEFAULT_PORT = 4747
LOOPBACK = "127.0.0.1"
COLUMNS = ("queued", "working", "needs_you", "done")


class PortTaken(Exception):
    """The page's port could not be bound."""


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # a browser dropping a connection must not print into the watcher's output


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
    """Serves the page and its JSON. Binds on creation; answers after `start()`."""

    def __init__(self, repos: Sequence[str], port: int = DEFAULT_PORT) -> None:
        self._page = resources.files("dstack").joinpath("ui.html").read_bytes()
        self._board: dict[str, Any] = {
            "repos": [{"name": repo, "reachable": True} for repo in repos],
            "refreshed_at": None,
            "columns": {column: [] for column in COLUMNS},
        }
        if port and _answers_on_localhost(port):
            raise PortTaken(f"port {port} is already in use by another program")
        try:
            self._http = _QuietServer((LOOPBACK, port), self._handler())
        except (OSError, OverflowError) as error:
            raise PortTaken(f"port {port} cannot be used for the page: {error}") from error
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

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        ui = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the name http.server looks up
                route = self.path.split("?", 1)[0]
                if route == "/":
                    self._send("text/html; charset=utf-8", ui._page)
                elif route == "/api/board":
                    self._send("application/json", json.dumps(ui._board).encode())
                else:
                    self.send_error(404)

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
