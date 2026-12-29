"""Behaviour of the pinned status bar drawn during foreground runs."""

import io
import re
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from localghost import statusbar

URL = "http://demo.localhost"
HOST = "demo.localhost"

# CSI sequences the bar relies on, matched loosely so styling can change.
SET_REGION = re.compile(r"\x1b\[(\d+);(\d+)r")
RESET_REGION = "\x1b[r"


class Stream:
    """A stand-in tty that records everything written to it."""

    def __init__(self, *, tty: bool = True):
        self.chunks: list[str] = []
        self._tty = tty

    def write(self, text: str) -> int:
        self.chunks.append(text)
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return self._tty

    @property
    def text(self) -> str:
        return "".join(self.chunks)


@pytest.fixture(autouse=True)
def terminal(monkeypatch):
    """Give every test a predictable 80x24 terminal with a usable TERM."""
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(statusbar, "_terminal_size", lambda: (80, 24))
    # The repaint thread is timing-dependent; tests drive redraws directly.
    monkeypatch.setattr(statusbar, "_REPAINT_SECONDS", 0)


def visible(text: str) -> str:
    """Strip CSI/charset/hyperlink escapes, leaving the cells a user would see."""
    without_links = re.sub(r"\x1b\]8;;[^\x1b]*\x1b\\", "", text)
    without_csi = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", without_links)
    return re.sub(r"\x1b[78]", "", without_csi)


def test_reserves_the_last_row_and_releases_it_on_exit():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream):
        during = stream.text

    match = SET_REGION.search(during)
    assert match, "expected DECSTBM to reserve a scrolling region"
    # Row 24 is the bar; the region must stop one row short of it.
    assert match.group(2) == "23"
    assert RESET_REGION in stream.text


def test_region_top_margin_is_row_one_so_scrollback_survives():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream):
        pass

    # A top margin below row 1 makes terminals discard scrolled-off lines
    # instead of saving them to scrollback -- the whole reason the bar sits
    # at the bottom rather than the top.
    match = SET_REGION.search(stream.text)
    assert match and match.group(1) == "1"


def test_releases_the_region_when_the_body_raises():
    stream = Stream()

    with pytest.raises(RuntimeError), statusbar.pinned(URL, stream=stream):
        raise RuntimeError("child exploded")

    assert RESET_REGION in stream.text


def test_bar_shows_the_url():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream):
        pass

    assert HOST in visible(stream.text)


def test_bar_never_writes_the_final_column():
    drawn = statusbar._bar_line(URL, 80)

    # Filling column 80 can trigger auto-wrap, which on the last row scrolls
    # the screen -- exactly what the pin exists to prevent.
    assert len(visible(drawn)) <= 79


def test_long_url_is_truncated_to_fit():
    long_url = "http://" + "a" * 200 + ".localhost"

    drawn = statusbar._bar_line(long_url, 80)

    assert len(visible(drawn)) <= 79


def test_does_nothing_when_the_stream_is_not_a_terminal():
    stream = Stream(tty=False)

    with statusbar.pinned(URL, stream=stream):
        pass

    assert stream.text == ""


def test_does_nothing_on_a_dumb_terminal(monkeypatch):
    monkeypatch.setenv("TERM", "dumb")
    stream = Stream()

    with statusbar.pinned(URL, stream=stream):
        pass

    assert stream.text == ""


def test_does_nothing_when_disabled():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream, enabled=False):
        pass

    assert stream.text == ""


def test_does_nothing_when_the_window_is_too_narrow(monkeypatch):
    monkeypatch.setattr(statusbar, "_terminal_size", lambda: (20, 24))
    stream = Stream()

    with statusbar.pinned(URL, stream=stream):
        pass

    assert stream.text == ""


def test_resize_reissues_the_region_for_the_new_height(monkeypatch):
    stream = Stream()
    size = [80, 24]
    monkeypatch.setattr(statusbar, "_terminal_size", lambda: tuple(size))

    with statusbar.pinned(URL, stream=stream) as bar:
        size[1] = 40
        bar.resize()
        after = stream.text

    assert "\x1b[1;39r" in after, "resize must recompute the bottom margin"


def test_restores_the_previous_winch_handler():
    original = signal.getsignal(signal.SIGWINCH)
    stream = Stream()

    with statusbar.pinned(URL, stream=stream):
        assert signal.getsignal(signal.SIGWINCH) is not original

    assert signal.getsignal(signal.SIGWINCH) is original


def test_bar_shows_a_starting_state_before_the_app_is_up():
    drawn = visible(statusbar._bar_line(URL, 80, spinner="⠋"))

    assert "⠋" in drawn
    assert "starting" in drawn


def test_ready_bar_drops_the_starting_state():
    drawn = visible(statusbar._bar_line(URL, 80))

    assert "starting" not in drawn
    assert HOST in drawn


def test_starting_state_still_respects_the_width_budget():
    long_url = "http://" + "a" * 200 + ".localhost"

    drawn = statusbar._bar_line(long_url, 80, spinner="⠋")

    assert len(visible(drawn)) <= 79


def test_poll_until_ready_returns_true_once_the_probe_succeeds():
    attempts = []

    def probe():
        attempts.append(1)
        return len(attempts) >= 3

    stop = threading.Event()

    assert statusbar._poll_until_ready(probe, stop, interval=0) is True
    assert len(attempts) == 3


def test_poll_until_ready_gives_up_when_stopped():
    stop = threading.Event()
    stop.set()

    assert statusbar._poll_until_ready(lambda: False, stop, interval=0) is False


def test_tcp_probe_detects_a_listening_port():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        assert statusbar.tcp_probe(port)() is True
    finally:
        listener.close()

    # Once the listener is gone the same probe must report the app as down.
    assert statusbar.tcp_probe(port)() is False


def test_bar_starts_in_the_loading_state_when_a_probe_is_given():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream, probe=lambda: False):
        drawn = stream.text

    assert "starting" in visible(drawn)


def test_bar_without_a_probe_is_ready_immediately():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream):
        drawn = stream.text

    assert "starting" not in visible(drawn)


def test_probe_success_flips_the_bar_to_ready():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream, probe=lambda: True) as bar:
        assert bar.ready_event.wait(2), "probe never marked the bar ready"
        # It is drawn right after that.
        assert wait_until(lambda: "starting" not in visible(stream.chunks[-1]))
        latest = stream.chunks[-1]

    assert HOST in visible(latest)


def test_a_probe_that_never_succeeds_leaves_the_bar_loading():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream, probe=lambda: False) as bar:
        assert bar.ready_event.wait(0.2) is False

    assert "starting" in visible(stream.text)


class _Server:
    """A real local HTTP server answering with one fixed status."""

    def __init__(self, status: int, location: str = ""):
        handler_status = status
        asked = self.asked = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.path)
                self.send_response(handler_status)
                if location:
                    self.send_header("Location", location)
                self.end_headers()

            def log_message(self, *args):
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_http_probe_treats_a_served_response_as_ready():
    server = _Server(200)
    try:
        assert statusbar.http_probe(server.url)() is True
    finally:
        server.close()


def test_http_probe_treats_a_bad_gateway_as_not_ready():
    # Traefik answers 502 while the route exists but the backend is still
    # booting -- the exact window the loading state covers.
    server = _Server(502)
    try:
        assert statusbar.http_probe(server.url)() is False
    finally:
        server.close()


def test_http_probe_treats_a_client_error_as_ready():
    # A 404 still proves the application is answering; only the gateway
    # statuses mean nothing is behind the route yet.
    server = _Server(404)
    try:
        assert statusbar.http_probe(server.url)() is True
    finally:
        server.close()


def test_http_probe_treats_a_refused_connection_as_not_ready():
    server = _Server(200)
    url = server.url
    server.close()

    assert statusbar.http_probe(url)() is False


@pytest.fixture
def proxy(monkeypatch):
    """A proxy that answers everything, for this machine's programs to use."""
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    server = _Server(200)
    monkeypatch.setenv("http_proxy", server.url)
    yield server
    server.close()


@pytest.mark.parametrize("host", ["127.0.0.1", "demo.localhost"])
def test_http_probe_does_not_ask_a_proxy_about_this_machine(proxy, host):
    # The proxy would look for the application where the proxy runs.
    server = _Server(502)
    try:
        assert statusbar.http_probe(f"http://{host}:{server.port}/")() is False
    finally:
        server.close()

    assert proxy.asked == []


def test_http_probe_follows_a_redirect_elsewhere_through_the_proxy(proxy):
    server = _Server(302, "http://login.example/")
    try:
        assert statusbar.http_probe(server.url)() is True
    finally:
        server.close()

    assert server.asked == ["/"]
    assert proxy.asked == ["http://login.example/"]


def test_http_probe_treats_an_answer_that_is_not_http_as_not_ready():
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        connection, _ = listener.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(b"220 mail.example\r\n")

    threading.Thread(target=serve, daemon=True).start()
    with listener:
        port = listener.getsockname()[1]
        assert statusbar.http_probe(f"http://127.0.0.1:{port}/")() is False


def test_bar_renders_the_step_it_is_waiting_on():
    drawn = visible(statusbar._bar_line(URL, 80, spinner="⠋", message="starting hub"))

    assert "starting hub" in drawn


def test_ready_bar_drops_the_step_message():
    drawn = visible(statusbar._bar_line(URL, 80, message="starting hub"))

    assert "starting hub" not in drawn


def test_a_long_step_message_still_respects_the_width_budget():
    drawn = statusbar._bar_line(
        URL, 80, spinner="⠋", message="waiting for something with a very long name"
    )

    assert len(visible(drawn)) <= 79


def test_status_updates_the_step_without_ending_the_loading_state():
    stream = Stream()

    with statusbar.pinned(
        URL, stream=stream, probe=lambda: False, message="starting hub"
    ) as bar:
        bar.status("starting app")
        latest = stream.chunks[-1]

    assert "starting app" in visible(latest)
    assert not bar.ready_event.is_set()


def test_disabled_bar_accepts_status_updates():
    stream = Stream(tty=False)

    with statusbar.pinned(URL, stream=stream) as bar:
        bar.status("starting app")

    assert stream.text == ""


TAILNET_URL = "https://demo.tail1234"
TAILNET_HOST = "demo.tail1234"


def test_bar_shows_a_secondary_url_beside_the_primary():
    drawn = visible(statusbar._bar_line(URL, 80, secondary=TAILNET_URL))

    assert HOST in drawn
    assert TAILNET_HOST in drawn
    assert "Ctrl+C" in drawn
    assert len(drawn) <= 79


# The bar's fixed cost: the wordmark, plus the cell it never writes.
_FIXED = len(" localghost  ") + 1
_BOTH = len(HOST) + len("  ·  ") + len(TAILNET_HOST)


def test_hint_is_dropped_before_the_secondary_url():
    # One cell short of the stop hint and its spacing.
    width = _FIXED + _BOTH + len("  Ctrl+C to stop ") - 1
    drawn = visible(statusbar._bar_line(URL, width, secondary=TAILNET_URL))

    assert TAILNET_HOST in drawn
    assert "Ctrl+C" not in drawn
    assert len(drawn) <= width - 1


def test_secondary_url_is_dropped_before_the_primary():
    width = _FIXED + _BOTH - 1
    drawn = visible(statusbar._bar_line(URL, width, secondary=TAILNET_URL))

    assert HOST in drawn
    assert TAILNET_HOST not in drawn
    assert len(drawn) <= width - 1


def test_bar_shows_hosts_linked_to_their_full_urls():
    drawn = statusbar._bar_line(URL, 100, secondary=TAILNET_URL)

    assert "http://" not in visible(drawn)
    assert f"\x1b]8;;{URL}\x1b\\{HOST}\x1b]8;;\x1b\\" in drawn
    assert f"\x1b]8;;{TAILNET_URL}\x1b\\{TAILNET_HOST}\x1b]8;;\x1b\\" in drawn


def test_a_truncated_host_still_links_to_the_full_url():
    long_url = "http://" + "a" * 200 + ".localhost"

    drawn = statusbar._bar_line(long_url, 80)

    assert f"\x1b]8;;{long_url}\x1b\\" in drawn
    assert len(visible(drawn)) <= 79


def test_pinned_shows_the_secondary_url():
    stream = Stream()

    with statusbar.pinned(URL, secondary_url=TAILNET_URL, stream=stream):
        pass

    assert TAILNET_HOST in visible(stream.text)


def test_fg_and_terminal_size_read_the_real_environment(monkeypatch):
    assert statusbar._fg("#ff0080") == "\x1b[38;2;255;0;128m"
    monkeypatch.undo()  # drop the fixture's stub and read the real size
    columns, lines = statusbar._terminal_size()
    assert columns > 0 and lines > 0


def test_poll_until_ready_swallows_connection_errors_until_success():
    answers = iter([OSError("refused"), True])

    def probe() -> bool:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert statusbar._poll_until_ready(probe, threading.Event(), interval=0) is True


def wait_until(condition) -> bool:
    deadline = time.monotonic() + 10
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


def test_a_window_signal_resizes_the_region(monkeypatch):
    # Only the signal can wake the painter in time.
    monkeypatch.setattr(statusbar, "_REPAINT_SECONDS", 60)
    stream = Stream()
    size = [80, 24]
    monkeypatch.setattr(statusbar, "_terminal_size", lambda: tuple(size))

    def written_at(height: int) -> list[str]:
        size[1] = height
        before = len(stream.chunks)
        signal.raise_signal(signal.SIGWINCH)
        assert wait_until(lambda: len(stream.chunks) == before + 2)
        return stream.chunks[before:]

    with statusbar.pinned(URL, stream=stream) as bar:
        # At the first height again too: a terminal forgets its region each time.
        for height in (30, 24):
            region, drawn = written_at(height)
            assert f"\x1b[1;{height - 1}r" in region
            assert f"\x1b[{height};1H" in drawn and HOST in visible(drawn)

    bar._painter.join(1)
    assert not bar._painter.is_alive()


class _Dragged(io.RawIOBase):
    """A terminal whose window changes size halfway through each write to it."""

    def __init__(self) -> None:
        super().__init__()
        self.text = ""

    def isatty(self) -> bool:
        return True

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:
        if threading.current_thread() is threading.main_thread():
            signal.raise_signal(signal.SIGWINCH)
        self.text += bytes(data).decode()
        return len(data)


@pytest.mark.parametrize(
    "write",
    [
        lambda bar, stream: print("application output", file=stream, flush=True),
        lambda bar, stream: bar.status("starting app"),
    ],
    ids=["by the program", "by the bar"],
)
def test_a_resize_during_a_write_neither_fails_nor_hangs(monkeypatch, write):
    def hung(signum, frame):
        raise AssertionError("the handler waits for what it interrupted")

    monkeypatch.setattr(statusbar, "_REPAINT_SECONDS", 60)
    terminal = _Dragged()
    stream = io.TextIOWrapper(io.BufferedWriter(terminal), encoding="utf-8")
    previous = signal.signal(signal.SIGALRM, hung)
    signal.setitimer(signal.ITIMER_REAL, 20)
    try:
        with statusbar.pinned(URL, stream=stream) as bar:
            drawn = len(terminal.text)
            write(bar, stream)
            assert wait_until(lambda: "\x1b[1;23r" in terminal.text[drawn:])
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def test_nothing_is_drawn_once_the_region_is_released():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream) as bar:
        pass

    released = stream.text
    # Another thread can be on its way to these as the run ends, and a region
    # set now would stay behind for the user's shell.
    bar.resize()
    bar.ready()
    assert stream.text == released


def test_repaint_thread_ticks_the_spinner_then_stops(monkeypatch):
    monkeypatch.setattr(statusbar, "_REPAINT_SECONDS", 0.01)
    monkeypatch.setattr(statusbar, "_SPINNER_SECONDS", 0.01)
    stream = Stream()

    with statusbar.pinned(URL, stream=stream, probe=lambda: False) as bar:
        threading.Event().wait(0.1)
        ticked = bar._frame
        bar.ready()
        threading.Event().wait(0.05)
        painter = bar._painter

    assert ticked > 0, "the spinner should advance while loading"
    painter.join(1)
    assert not painter.is_alive()


def emitted_with(stream: Stream, needle: str) -> str:
    """The single write that carried `needle`, so ordering within it is testable."""
    for chunk in stream.chunks:
        if needle in chunk:
            return chunk
    raise AssertionError(f"no write contained {needle!r}")


def test_reserving_the_region_puts_the_cursor_back():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream):
        pass

    # DECSTBM homes the cursor as a side effect. Left homed, everything the
    # application prints next overwrites the screen from the top -- including
    # the run configuration block printed moments earlier.
    chunk = emitted_with(stream, "\x1b[1;23r")
    assert chunk.index(statusbar._SAVE_CURSOR) < chunk.index("\x1b[1;23r")
    assert chunk.index("\x1b[1;23r") < chunk.index(statusbar._RESTORE_CURSOR)


def test_reserving_the_region_frees_the_last_row_first():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream):
        pass

    # When the screen is already full the cursor sits on the last row, which
    # the bar is about to claim. Scrolling one line up first (and stepping
    # back onto it) keeps the application's output inside the region instead
    # of piling onto the reserved row.
    chunk = emitted_with(stream, "\x1b[1;23r")
    assert chunk.startswith("\n\x1b[A")


def test_resizing_the_region_puts_the_cursor_back(monkeypatch):
    stream = Stream()
    size = [80, 24]
    monkeypatch.setattr(statusbar, "_terminal_size", lambda: tuple(size))

    with statusbar.pinned(URL, stream=stream) as bar:
        size[1] = 40
        bar.resize()

    chunk = emitted_with(stream, "\x1b[1;39r")
    assert chunk.index(statusbar._SAVE_CURSOR) < chunk.index("\x1b[1;39r")
    assert chunk.index("\x1b[1;39r") < chunk.index(statusbar._RESTORE_CURSOR)


def test_releasing_the_region_puts_the_cursor_back():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream):
        pass

    # Resetting the region homes the cursor too, so the save has to happen
    # before the reset -- otherwise the shell prompt lands back at row 1.
    chunk = emitted_with(stream, RESET_REGION)
    assert chunk.index(statusbar._SAVE_CURSOR) < chunk.index(RESET_REGION)


def test_tcp_probe_sees_an_application_bound_only_over_ipv6():
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    sock.bind(("::1", 0))
    sock.listen(5)
    port = sock.getsockname()[1]

    try:
        # Node dev servers bind the IPv6 loopback by default. Dialling only
        # 127.0.0.1 never sees them, and the bar spins for an application
        # that came up seconds ago.
        assert statusbar.tcp_probe(port)()
    finally:
        sock.close()


def test_poll_until_ready_gives_up_when_the_abort_check_fires():
    probed = []

    def probe():
        probed.append(1)
        return False

    ready = statusbar._poll_until_ready(
        probe, threading.Event(), interval=0, abort=lambda: True
    )

    # Something has decided this run cannot work, so the poll ends without
    # asking the probe whose answer could only mislead.
    assert not ready
    assert not probed


def test_poll_until_ready_ends_a_hopeless_wait_the_probe_would_call_ready():
    ready = statusbar._poll_until_ready(
        lambda: True, threading.Event(), interval=0, abort=lambda: True
    )

    # An application bound to loopback answers this process while staying
    # unreachable by the hub, so a probe that succeeds is not on its own
    # evidence that the run can work.
    assert not ready


def test_poll_until_ready_asks_again_once_the_probe_succeeds():
    verdicts = iter([False, True])

    ready = statusbar._poll_until_ready(
        lambda: True, threading.Event(), interval=0, abort=lambda: next(verdicts)
    )

    # The application can bind between the check and the probe. A probe that
    # then succeeds must not settle the matter on its own, or the very state
    # the check exists to catch slips through in the gap.
    assert not ready


def test_poll_until_ready_is_ready_when_nothing_objects():
    assert statusbar._poll_until_ready(
        lambda: True, threading.Event(), interval=0, abort=lambda: False
    )


def test_pinned_passes_its_diagnosis_through_to_the_watcher(monkeypatch):
    seen = {}

    def fake_poll(probe, stop, interval=0.0, abort=None):
        seen["abort"] = abort
        return False

    monkeypatch.setattr(statusbar, "_poll_until_ready", fake_poll)
    stream = Stream()
    marker = lambda: None  # noqa: E731

    with statusbar.pinned(
        URL, stream=stream, probe=lambda: False, diagnose=marker
    ) as bar:
        bar._watcher.join(1)

    assert seen["abort"] is marker


def test_a_disabled_bar_still_watches_for_an_unreachable_application():
    """Reachability is not a decoration; it has to be judged either way."""
    asked = threading.Event()
    stream = Stream(tty=False)

    with statusbar.pinned(
        URL,
        stream=stream,
        probe=lambda: False,
        diagnose=lambda: asked.set() or False,
    ):
        # Piped output, a dumb terminal or --no-status-bar all land here.
        # Without a watcher the run hangs with nothing to explain it.
        assert asked.wait(2), "the diagnosis must run without a bar to draw"


def test_a_disabled_bar_draws_nothing():
    stream = Stream(tty=False)

    with statusbar.pinned(URL, stream=stream, probe=lambda: False):
        pass

    assert stream.text == ""


def test_a_ready_bar_shows_its_note():
    drawn = visible(statusbar._bar_line(URL, 100, note="→ 5173 (~/dev/lab/gulch)"))

    assert "→ 5173 (~/dev/lab/gulch)" in drawn
    assert len(drawn) <= 99


def test_waiting_again_brings_back_the_spinner_and_drops_the_note():
    stream = Stream()

    with statusbar.pinned(URL, stream=stream) as bar:
        bar.ready("→ 5173")
        assert "→ 5173" in visible(stream.chunks[-1])
        bar.status("nothing listening on 5173", waiting=True)
        latest = visible(stream.chunks[-1])
        assert not bar.ready_event.is_set()

    assert "nothing listening on 5173" in latest
    assert "→ 5173" not in latest
