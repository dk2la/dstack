import json
import socket
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.client import HTTPResponse

import pytest

from dstack.ui import PortTaken, UiServer

DEMO, OTHER = "dk2la/demo", "dk2la/other"


@pytest.fixture
def server() -> Iterator[UiServer]:
    server = UiServer([DEMO, OTHER], port=0)
    server.start()
    yield server
    server.close()


def get(server: UiServer, path: str) -> HTTPResponse:
    return urllib.request.urlopen(server.url.rstrip("/") + path, timeout=5)


def status_of(server: UiServer, path: str, method: str = "GET") -> int:
    request = urllib.request.Request(server.url.rstrip("/") + path, method=method)
    try:
        return urllib.request.urlopen(request, timeout=5).status
    except urllib.error.HTTPError as error:
        return error.code


def test_the_page_route_returns_the_html_page(server: UiServer):
    response = get(server, "/")

    assert response.status == 200
    assert response.headers.get_content_type() == "text/html"
    assert "<title>dstack</title>" in response.read().decode()


def test_the_page_loads_nothing_from_the_network(server: UiServer):
    page = get(server, "/").read().decode()

    assert "http://" not in page
    assert "https://" not in page


def test_the_board_lists_the_watched_repos(server: UiServer):
    response = get(server, "/api/board")

    assert response.headers.get_content_type() == "application/json"
    board = json.loads(response.read())
    assert [repo["name"] for repo in board["repos"]] == [DEMO, OTHER]
    assert board["columns"] == {"queued": [], "working": [], "needs_you": [], "done": []}


def test_json_is_sent_with_caching_disabled(server: UiServer):
    assert get(server, "/api/board").headers["Cache-Control"] == "no-store"


def test_a_query_string_does_not_change_the_route(server: UiServer):
    assert status_of(server, "/api/board?t=1") == 200


@pytest.mark.parametrize("path", ["/nope", "/api", "/api/board/", "/api/board/x", "/ui.html"])
def test_any_other_route_is_not_found(server: UiServer, path: str):
    assert status_of(server, path) == 404


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_only_get_is_served(server: UiServer, method: str):
    assert status_of(server, "/api/board", method) >= 400


def test_the_server_listens_on_the_loopback_address_only(server: UiServer):
    assert server.url.startswith("http://localhost:")
    assert server.address[0] == "127.0.0.1"


def test_requests_are_not_logged_to_the_terminal(
    server: UiServer, capfd: pytest.CaptureFixture[str]
):
    get(server, "/").read()
    status_of(server, "/nope")

    captured = capfd.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_a_taken_port_is_reported_by_number(server: UiServer):
    port = server.address[1]

    with pytest.raises(PortTaken, match=str(port)):
        UiServer([DEMO], port=port)


@pytest.mark.parametrize("family, host", [(socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::1")])
def test_a_port_taken_on_another_local_address_is_reported(family: int, host: str):
    try:
        other = socket.socket(family)
        other.bind((host, 0))
    except OSError:
        pytest.skip(f"cannot listen on {host} here")
    with other:
        other.listen()
        port = other.getsockname()[1]

        with pytest.raises(PortTaken, match=str(port)):
            UiServer([DEMO], port=port)


def test_a_closed_server_no_longer_answers():
    server = UiServer([DEMO], port=0)
    server.start()
    port = server.address[1]

    server.close()

    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2).close()


def test_a_server_that_never_started_can_be_closed():
    UiServer([DEMO], port=0).close()
