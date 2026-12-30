"""Whether an application answers at its own URL, asked through the hub."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime

from . import processes
from .paths import hub_http_port, hub_https_port
from .routes import Route

# What the hub, or the bridge behind it, answers when nothing is serving.
_GATEWAY_STATUSES = frozenset({502, 503, 504})
_TIMEOUT = 2.0
# How long a silent application is taken to be starting rather than stuck.
STARTING_SECONDS = 30.0
# A hub that an older localghost started takes in what changes in Docker every two
# seconds at most.
_DROPPED_SECONDS = 3.0
# This usually takes a few tenths of a second. A slow machine may need longer.
_ROUTED_SECONDS = 5.0

RESPONDING = "responding"
STARTING = "starting"
SLOW = "slow to respond"
SILENT = "not responding"


def ask(hostname: str, *, secure: bool) -> str | None:
    """Does `hostname` get an answer from its application? None: no hub to ask.

    Any answer but a gateway's error will do, a redirect or a 404 included.
    The hub is asked on loopback by address, so neither name resolution nor
    trust in its certificate can get in the way: this only asks whether
    something answers, never who.
    """
    import http.client
    import ssl

    port = hub_https_port() if secure else hub_http_port()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=_TIMEOUT)
    expired = threading.Event()

    def give_up() -> None:
        # The socket's own timeout starts again with every byte that arrives.
        expired.set()
        with suppress(OSError, AttributeError):
            connection.sock.shutdown(socket.SHUT_RDWR)

    timer = threading.Timer(_TIMEOUT, give_up)
    timer.daemon = True
    timer.start()
    try:
        connection.connect()
        if secure:
            connection.sock = ssl._create_unverified_context().wrap_socket(
                connection.sock, server_hostname=hostname
            )
        connection.request("GET", "/", headers={"Host": hostname})
        status = connection.getresponse().status
    except ConnectionRefusedError:
        return None
    except TimeoutError:
        # A development server may build its first page only when asked for it.
        return SLOW
    except (OSError, http.client.HTTPException):
        return SLOW if expired.is_set() else SILENT
    finally:
        timer.cancel()
        connection.close()
    if expired.is_set():
        # Cut off part way, however well it had begun.
        return SLOW
    return SILENT if status in _GATEWAY_STATUSES else RESPONDING


def check(started: dict[str, float], *, secure: bool) -> dict[str, str | None]:
    """How each hostname is doing, given when its application started."""

    def one(hostname: str) -> str | None:
        found = ask(hostname, secure=secure)
        recent = time.time() - started[hostname] < STARTING_SECONDS
        return STARTING if found == SILENT and recent else found

    return _together(one, list(started))


def wait(
    hostnames: list[str],
    *,
    secure: bool,
    stopped: Callable[[str], bool],
    seconds: float = STARTING_SECONDS,
) -> dict[str, bool]:
    """Wait for each to answer, all at once; False for one that hasn't.

    One whose application has `stopped` is not waited for any longer.
    """
    deadline = time.monotonic() + seconds

    def one(hostname: str) -> bool:
        while ask(hostname, secure=secure) != RESPONDING:
            if time.monotonic() >= deadline or stopped(hostname):
                return False
            time.sleep(0.5)
        return True

    return _together(one, hostnames)


def wait_until_dropped(hostnames: list[str]) -> None:
    """Wait for the hub to notice that what served these has just been stopped.

    Until it does, it passes requests on to an address where nothing is left to
    refuse them, and they hang until it gives up. The other services of a Compose
    project have names under its own.
    """
    names = [f"{before}{hostname}`" for hostname in hostnames for before in "`."]
    deadline = time.monotonic() + _DROPPED_SECONDS
    while time.monotonic() < deadline:
        routes = _hub_routes()
        if not any(name in routes for name in names):
            return
        time.sleep(0.05)


def wait_until_routed() -> None:
    """Wait for a hub that has just come up to have routes.

    Traefik leaves out a container until it is healthy, and the hub's own is one. The
    middleware that every route passes is defined there, so no name works before.
    """
    deadline = time.monotonic() + _ROUTED_SECONDS
    while _hub_routes() == "404 page not found\n" and time.monotonic() < deadline:
        time.sleep(0.02)


def _hub_routes() -> str:
    """The routes the hub has right now, in its API's JSON; empty without a hub."""
    import http.client

    connection = http.client.HTTPConnection(
        "127.0.0.1", hub_http_port(), timeout=_TIMEOUT
    )
    try:
        connection.request(
            "GET",
            "/api/http/routers?per_page=10000",
            headers={"Host": "traefik.localhost"},
        )
        # Without a hub, something else may be on its port.
        return connection.getresponse().read().decode(errors="replace")
    except (OSError, http.client.HTTPException):
        return ""
    finally:
        connection.close()


def _together(one: Callable[[str], object], hostnames: list[str]) -> dict:
    from concurrent.futures import ThreadPoolExecutor

    if not hostnames:
        return {}
    with ThreadPoolExecutor(max_workers=16) as pool:
        return dict(zip(hostnames, pool.map(one, hostnames), strict=True))


def started_at(stamp: object) -> float:
    """When an application last came up, from its registry entry.

    One that Docker's restart policy brought back came up with the machine.
    """
    try:
        recorded = datetime.fromisoformat(str(stamp)).timestamp()
    except ValueError:
        return processes.boot_time()
    return max(recorded, processes.boot_time())


def uptime(started: float) -> str:
    """ "up 3 hours", in the largest unit that fits."""
    minutes = max(int((time.time() - started) // 60), 0)
    if minutes < 1:
        return "just started"
    for size, unit in ((24 * 60, "day"), (60, "hour"), (1, "minute")):
        if minutes >= size:
            count = minutes // size
            return f"up {count} {unit}{'' if count == 1 else 's'}"
    raise AssertionError


def project_hostname(project: str, routes: list[Route]) -> str:
    """The hostname to judge a Compose project by: its own, if it routes one."""
    own = f"{project}.localhost"
    routed = [r.hostname for r in routes if r.location.startswith(f"{project} / ")]
    return own if own in routed or not routed else routed[0]
