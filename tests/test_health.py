"""How an application is doing, as asked of the hub."""

import contextlib
import json
import socket
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from localghost import health, processes
from localghost.routes import Route

# Before conftest puts stand-ins there for every test.
ASK = health.ask
WAIT_UNTIL_DROPPED = health.wait_until_dropped
WAIT_UNTIL_ROUTED = health.wait_until_routed


@pytest.fixture
def hub(monkeypatch):
    """A stand-in hub answering each hostname with the status it is given."""
    answers: dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            status = answers.get(self.headers["Host"], 503)
            if status == 0:
                time.sleep(0.5)
                status = 200
            self.send_response(status)
            self.end_headers()

        def log_message(self, *arguments) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("LOCALGHOST_HTTP_PORT", str(server.server_port))
    monkeypatch.setattr(health, "ask", ASK)
    yield answers
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("status", [200, 302, 404, 500])
def test_any_answer_of_its_own_counts_as_responding(hub, status) -> None:
    hub["shop.localhost"] = status

    assert health.check({"shop.localhost": 0.0}, secure=False) == {
        "shop.localhost": "responding"
    }


@pytest.mark.parametrize("status", [502, 503, 504])
def test_silence_is_starting_at_first_and_a_problem_later(hub, status) -> None:
    hub["new.localhost"] = hub["old.localhost"] = status

    found = health.check(
        {"new.localhost": time.time(), "old.localhost": time.time() - 60},
        secure=False,
    )

    assert found == {"new.localhost": "starting", "old.localhost": "not responding"}


def test_an_answer_that_takes_too_long_is_not_called_silence(hub, monkeypatch) -> None:
    monkeypatch.setattr(health, "_TIMEOUT", 0.1)
    hub["slow.localhost"] = 0

    assert health.check({"slow.localhost": 0.0}, secure=False) == {
        "slow.localhost": "slow to respond"
    }


def test_nothing_is_said_without_a_hub_to_ask(hub, monkeypatch) -> None:
    monkeypatch.setenv("LOCALGHOST_HTTP_PORT", "1")

    assert health.check({"shop.localhost": 0.0}, secure=False) == {
        "shop.localhost": None
    }


def test_waiting_ends_for_one_that_stopped_and_one_that_answers(hub) -> None:
    hub["up.localhost"] = 200
    began = time.monotonic()

    found = health.wait(
        ["up.localhost", "crashed.localhost"],
        secure=False,
        stopped=lambda hostname: hostname == "crashed.localhost",
    )

    assert found == {"up.localhost": True, "crashed.localhost": False}
    assert time.monotonic() - began < 5


@pytest.fixture
def hub_routes(monkeypatch):
    """What a stand-in hub's API lists, the last of it from then on.

    Without a route, there is no API either.
    """
    answers: list[list[str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            assert self.headers["Host"] == "traefik.localhost"
            assert self.path.startswith("/api/http/routers?")
            hostnames = answers.pop(0) if len(answers) > 1 else answers[0]
            rules = [{"rule": f"Host(`{hostname}`)"} for hostname in hostnames]
            self.send_response(200 if rules else 404)
            self.end_headers()
            page = json.dumps(rules) if rules else "404 page not found\n"
            self.wfile.write(page.encode())

        def log_message(self, *arguments) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("LOCALGHOST_HTTP_PORT", str(server.server_port))
    yield answers
    server.shutdown()
    server.server_close()


def test_it_waits_until_the_hub_has_dropped_every_route(hub_routes) -> None:
    others = ["my-shop.localhost", "traefik.localhost"]
    hub_routes += [
        ["shop.localhost", "blog.localhost", *others],
        ["blog.localhost", *others],
        # Another service of the same Compose project.
        ["mail.shop.localhost", *others],
        others,
        ["not asked for again"],
    ]

    WAIT_UNTIL_DROPPED(["shop.localhost", "blog.localhost"])

    assert hub_routes == [["not asked for again"]]


def test_a_route_that_stays_is_not_waited_for_forever(hub_routes, monkeypatch) -> None:
    monkeypatch.setattr(health, "_DROPPED_SECONDS", 0.2)
    hub_routes.append(["shop.localhost"])

    WAIT_UNTIL_DROPPED(["shop.localhost"])


def test_it_waits_until_a_new_hub_has_routes(hub_routes) -> None:
    hub_routes += [[], [], ["traefik.localhost"], ["not asked for again"]]

    WAIT_UNTIL_ROUTED()

    assert hub_routes == [["not asked for again"]]


def test_a_hub_that_gets_no_routes_is_not_waited_for_forever(
    hub_routes, monkeypatch
) -> None:
    monkeypatch.setattr(health, "_ROUTED_SECONDS", 0.2)
    hub_routes.append([])

    WAIT_UNTIL_ROUTED()


# Neither can get an answer that it waits for.
for_both_waits = pytest.mark.parametrize(
    "wait",
    [lambda: WAIT_UNTIL_DROPPED(["shop.localhost"]), WAIT_UNTIL_ROUTED],
    ids=["dropped", "routed"],
)


@for_both_waits
def test_another_server_in_the_hubs_place_has_no_route_to_wait_for(
    monkeypatch, wait
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        monkeypatch.setenv("LOCALGHOST_HTTP_PORT", str(server.getsockname()[1]))

        def answer() -> None:
            connection, _ = server.accept()
            with connection:
                connection.recv(4096)
                page = "Nicht gefunden: für diese Seite".encode("latin-1")
                connection.sendall(b"HTTP/1.1 404 Not Found\r\n\r\n" + page)

        threading.Thread(target=answer, daemon=True).start()

        wait()


@for_both_waits
def test_without_a_hub_there_is_no_route_to_wait_for(monkeypatch, wait) -> None:
    monkeypatch.setenv("LOCALGHOST_HTTP_PORT", "1")
    began = time.monotonic()

    wait()

    assert time.monotonic() - began < 1


@pytest.mark.parametrize(
    ("ago", "expected"),
    [
        (timedelta(seconds=5), "just started"),
        (timedelta(minutes=1), "up 1 minute"),
        (timedelta(minutes=59), "up 59 minutes"),
        (timedelta(hours=1), "up 1 hour"),
        (timedelta(hours=30), "up 1 day"),
        (timedelta(days=9), "up 9 days"),
    ],
)
def test_uptime_is_told_in_its_largest_unit(ago, expected) -> None:
    assert health.uptime(time.time() - ago.total_seconds() - 1) == expected


def test_an_application_has_not_been_up_longer_than_the_machine(monkeypatch) -> None:
    monkeypatch.setattr(processes, "boot_time", lambda: 5_000.0)

    assert health.started_at(datetime.fromtimestamp(1_000).isoformat()) == 5_000
    assert health.started_at(datetime.fromtimestamp(9_000).isoformat()) == 9_000
    assert health.started_at(None) == 5_000


def test_a_compose_project_is_judged_by_a_hostname_it_routes() -> None:
    routes = [
        Route("api.localhost", "shop / api"),
        Route("blog.localhost", "blog / web"),
        Route("www.localhost", "shop / web"),
    ]

    assert health.project_hostname("blog", routes) == "blog.localhost"
    assert health.project_hostname("shop", routes) == "api.localhost"
    assert health.project_hostname("other", routes) == "other.localhost"


def test_an_answer_that_trickles_in_does_not_hold_up_the_rest(monkeypatch) -> None:
    listener = socket.create_server(("127.0.0.1", 0))

    def trickle() -> None:
        connection, _ = listener.accept()
        with connection, contextlib.suppress(OSError):
            connection.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            for _ in range(100):
                connection.sendall(b"x")
                time.sleep(0.05)

    threading.Thread(target=trickle, daemon=True).start()
    monkeypatch.setenv("LOCALGHOST_HTTP_PORT", str(listener.getsockname()[1]))
    monkeypatch.setattr(health, "_TIMEOUT", 0.2)
    began = time.monotonic()

    assert ASK("shop.localhost", secure=False) == "slow to respond"
    assert time.monotonic() - began < 2
    listener.close()
