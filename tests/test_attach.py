"""The terminal's side of a supervised run, on a real pseudo-terminal."""

import contextlib
import errno
import fcntl
import json
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import click
import pytest

from localghost import attach, runner, sessions, statusbar, supervisor


class _Terminal:
    """Stands in for the user's terminal, with sys.stdin and stdout on it."""

    def __init__(self, monkeypatch) -> None:
        self.user, self.program = os.openpty()
        self.resize(30, 120)
        self.stdin = os.fdopen(os.dup(self.program), "r")
        self.stdout = os.fdopen(os.dup(self.program), "w")
        # Not on `sys` itself, whose streams pytest's capture swaps between a
        # fixture and its test.
        stand_in = SimpleNamespace(
            stdin=self.stdin,
            stdout=self.stdout,
            stderr=self.stdout,
            executable=sys.executable,
        )
        monkeypatch.setattr(attach, "sys", stand_in)
        monkeypatch.setattr(runner, "sys", stand_in)

    def resize(self, rows: int, cols: int) -> None:
        fcntl.ioctl(
            self.user, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0)
        )

    def press(self, data: bytes) -> None:
        os.write(self.user, data)

    def shown(self, seconds: float = 0.2) -> bytes:
        output = b""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if select.select([self.user], [], [], 0.02)[0]:
                output += os.read(self.user, 65536)
        return output

    def modes(self) -> list:
        return termios.tcgetattr(self.program)

    def close(self) -> None:
        self.stdin.close()
        self.stdout.close()
        os.close(self.user)
        os.close(self.program)


@pytest.fixture
def terminal(monkeypatch):
    opened = _Terminal(monkeypatch)
    yield opened
    opened.close()


class _FakeSupervisor(threading.Thread):
    """Records frames from the client; `script` says what to do on each."""

    def __init__(self, connection: socket.socket, script) -> None:
        super().__init__(daemon=True)
        self.connection = connection
        self.script = script
        self.frames: list[tuple[bytes, bytes]] = []

    def run(self) -> None:
        reader = supervisor.FrameReader()
        while True:
            try:
                data = self.connection.recv(65536)
            except OSError:
                return
            if not data:
                return
            for kind, payload in reader.feed(data):
                self.frames.append((kind, payload))
                self.script(self.connection, kind, payload)

    def kinds(self, kind: bytes) -> list[bytes]:
        return [payload for seen, payload in self.frames if seen == kind]


def _pair(script=lambda *a: None) -> tuple[socket.socket, _FakeSupervisor]:
    client, server = socket.socketpair()
    fake = _FakeSupervisor(server, script)
    fake.start()
    return client, fake


def _relay_in_background(client, session=None, bar=None) -> dict:
    """Run the relay on a thread; handlers are stubbed as only main can set them."""
    result: dict = {}

    def run() -> None:
        result["outcome"] = attach._relay(client, session, bar=bar)

    thread = threading.Thread(target=run, daemon=True)
    result["thread"] = thread
    thread.start()
    return result


def _bar(terminal) -> statusbar._Bar:
    return statusbar._Bar("http://demo.localhost", terminal.stdout, None)


@pytest.fixture
def no_signal_handlers(monkeypatch):
    monkeypatch.setattr(attach.signal, "signal", lambda signum, handler: None)


def _eventually(check, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.01)
    assert check()


def _finished(result: dict) -> attach.Outcome:
    result["thread"].join(5)
    assert not result["thread"].is_alive()
    return result["outcome"]


@pytest.fixture
def running(tmp_path):
    """The record of a run whose supervisor is still listening."""
    path = str(tmp_path / "running.sock")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path)
        listener.listen()
        yield _session(tmp_path, socket=path)


def test_ctrl_z_leaves_and_restores_the_terminal(
    terminal, no_signal_handlers, running
) -> None:
    before = terminal.modes()
    client, fake = _pair()
    result = _relay_in_background(client, running)
    _eventually(lambda: fake.kinds(supervisor.HELLO))

    terminal.press(b"\x1a")

    assert _finished(result).status is None
    assert terminal.modes() == before


def test_hello_says_the_version_and_a_row_short_of_the_terminal_under_a_bar(
    terminal, no_signal_handlers, running
) -> None:
    client, fake = _pair()
    result = _relay_in_background(client, running, bar=_bar(terminal))
    _eventually(lambda: fake.kinds(supervisor.HELLO))

    hello = json.loads(fake.kinds(supervisor.HELLO)[0])

    assert hello == {
        "version": supervisor.PROTOCOL_VERSION, "rows": 29, "cols": 120,
    }  # fmt: skip
    terminal.press(b"\x1a")
    _finished(result)


def test_typing_reaches_the_application_except_the_two_keys(
    terminal, no_signal_handlers, running
) -> None:
    client, fake = _pair()
    result = _relay_in_background(client, running)
    _eventually(lambda: fake.kinds(supervisor.HELLO))

    terminal.press(b"a\x03b")

    _eventually(lambda: fake.kinds(supervisor.SIGNAL))
    assert b"".join(fake.kinds(supervisor.INPUT)) == b"ab"
    assert json.loads(fake.kinds(supervisor.SIGNAL)[0]) == {"signal": "SIGINT"}
    terminal.press(b"\x1a")
    _finished(result)


def test_what_came_before_ctrl_z_is_passed_on(
    terminal, no_signal_handlers, running
) -> None:
    client, fake = _pair()
    result = _relay_in_background(client, running)
    _eventually(lambda: fake.kinds(supervisor.HELLO))

    terminal.press(b"ab\x03\x1a")

    assert _finished(result).status is None
    _eventually(lambda: fake.kinds(supervisor.SIGNAL))
    assert b"".join(fake.kinds(supervisor.INPUT)) == b"ab"


def test_a_resize_is_passed_on(terminal, no_signal_handlers, running) -> None:
    client, fake = _pair()
    result = _relay_in_background(client, running)
    _eventually(lambda: fake.kinds(supervisor.HELLO))

    terminal.resize(20, 90)

    _eventually(lambda: fake.kinds(supervisor.RESIZE))
    assert json.loads(fake.kinds(supervisor.RESIZE)[0]) == {"rows": 20, "cols": 90}
    terminal.press(b"\x1a")
    _finished(result)


def test_output_is_shown_and_an_exit_ends_with_its_status(
    terminal, no_signal_handlers
) -> None:
    def script(connection, kind, payload) -> None:
        if kind == supervisor.HELLO:
            connection.sendall(supervisor.frame(supervisor.OUTPUT, b"from the app"))
            connection.sendall(
                supervisor.control(supervisor.EXIT, status=3, message="why")
            )

    client, fake = _pair(script)

    outcome = _finished(_relay_in_background(client))

    assert outcome == attach.Outcome(3, "why")
    assert b"from the app" in terminal.shown()
    # Which lets the supervisor forget the run.
    _eventually(lambda: fake.kinds(supervisor.SHOWN))


# A line of output, in parts that something else can be written between.
_PARTS = [
    part.encode()
    for part in (
        *("\x1b[38;2;120;200;80m", "c", "a", "f", "é", "\x1b[0m", " ", "🙂"),
        *("\x1b]8;;http://demo.localhost/a/longer/path\x1b\\", "a", "\x1b]8;;\x07"),
        *("\x1b(B", "\x1b=", "→", "\r", "\n"),
    )
]
_LINE = b"".join(_PARTS)
_BETWEEN_PARTS = {len(b"".join(_PARTS[:count])) for count in range(len(_PARTS) + 1)}


def test_what_ends_part_way_through_a_sequence_or_a_character_is_known() -> None:
    begun = b""
    for end in range(1, len(_LINE) + 1):
        # The same whether it came all at once or byte by byte.
        begun = attach._unfinished(begun + _LINE[end - 1 : end])
        for start in (begun, attach._unfinished(_LINE + _LINE[:end])):
            assert bool(start) == (end not in _BETWEEN_PARTS), _LINE[:end]


@pytest.mark.parametrize("line", [_LINE, "é→🙂".encode()], ids=["both", "characters"])
@pytest.mark.parametrize("at_once", [5000, 101])
def test_the_bar_is_not_drawn_in_the_middle_of_a_sequence_or_a_character(
    terminal, no_signal_handlers, running, line, at_once
) -> None:
    """A terminal that can't keep up takes only a part of what is written to it. The
    bar was drawn right there, which showed the rest of a colour as text."""
    printed = line * (at_once * 100 // len(line))

    def print_a_lot(connection, kind, payload) -> None:
        if kind == supervisor.HELLO:
            for start in range(0, len(printed), at_once):
                part = printed[start : start + at_once]
                connection.sendall(supervisor.frame(supervisor.OUTPUT, part))
                time.sleep(0.001)
            connection.sendall(
                supervisor.control(supervisor.EXIT, status=0, message=None)
            )

    bar = _bar(terminal)
    client, _ = _pair(print_a_lot)
    result = _relay_in_background(client, running, bar=bar)

    def draw() -> None:
        while result["thread"].is_alive():
            bar.draw()

    threading.Thread(target=draw, daemon=True).start()
    shown = _resumed(terminal, result)

    assert _finished(result) == attach.Outcome(0)
    output, *rest = re.split(rb"\x1b7.*?\x1b8", shown, flags=re.DOTALL)
    drawn_inside = []
    for part in rest:
        if attach._unfinished(output[-2 * len(_LINE) :]):
            drawn_inside.append(output[-20:])
        output += part
    assert output == printed
    assert len(rest) > 20 and not drawn_inside


def test_a_sequence_that_never_ends_does_not_hold_up_the_bar(
    terminal, no_signal_handlers, running
) -> None:
    def script(connection, kind, payload) -> None:
        if kind == supervisor.HELLO:
            connection.sendall(supervisor.frame(supervisor.OUTPUT, b"\x1b[3"))

    bar = _bar(terminal)
    client, _ = _pair(script)
    result = _relay_in_background(client, running, bar=bar)
    shown = b""
    while not shown:
        shown = terminal.shown(0.02)

    drawing = threading.Thread(target=bar.draw, daemon=True)
    drawing.start()
    drawing.join(5)

    assert not drawing.is_alive()
    assert shown == b"\x1b[3" and b"demo.localhost" in terminal.shown()
    terminal.press(b"\x1a")
    _finished(result)


def test_a_string_that_never_ends_does_not_hold_up_the_bar(
    terminal, no_signal_handlers, running, monkeypatch
) -> None:
    """Binary output can begin one. A terminal then shows nothing of what follows,
    until the bar is drawn."""
    monkeypatch.setattr(attach, "_STRING_SECONDS", 0.2)
    over = threading.Event()

    def print_on(connection, kind, payload) -> None:
        if kind == supervisor.HELLO:
            connection.sendall(supervisor.frame(supervisor.OUTPUT, b"\x1b]"))
            while not over.wait(0.01):
                connection.sendall(supervisor.frame(supervisor.OUTPUT, b"a line\r\n"))

    bar = _bar(terminal)
    client, _ = _pair(print_on)
    result = _relay_in_background(client, running, bar=bar)
    while not terminal.shown(0.02):
        pass

    drawing = threading.Thread(target=bar.draw, daemon=True)
    drawing.start()
    drawing.join(5)
    over.set()

    assert not drawing.is_alive()
    assert b"demo.localhost" in terminal.shown()
    terminal.press(b"\x1a")
    _finished(result)


def test_a_long_string_is_not_broken_by_the_bar_after_a_pause(
    terminal, no_signal_handlers, running, monkeypatch
) -> None:
    monkeypatch.setattr(attach, "_STRING_SECONDS", 0.1)
    image = b"\x1b]1337;File=:" + b"A" * 200_000 + b"\x07"

    def print_it(connection, kind, payload) -> None:
        if kind == supervisor.HELLO:
            connection.sendall(supervisor.frame(supervisor.OUTPUT, image))
            connection.sendall(
                supervisor.control(supervisor.EXIT, status=0, message=None)
            )

    bar = _bar(terminal)
    client, _ = _pair(print_it)
    result = _relay_in_background(client, running, bar=bar)
    _eventually(lambda: select.select([terminal.user], [], [], 0)[0])
    threading.Thread(target=bar.draw, daemon=True).start()
    time.sleep(0.3)

    assert image in _resumed(terminal, result)
    assert _finished(result) == attach.Outcome(0)


def test_a_refusal_is_reported(terminal, no_signal_handlers) -> None:
    def script(connection, kind, payload) -> None:
        connection.sendall(supervisor.control(supervisor.REFUSED, message="too old"))

    client, _ = _pair(script)

    assert _finished(_relay_in_background(client)) == attach.Outcome(1, "too old")


_ENDED = (
    "this run of demo has ended; read its output with: localghost sessions logs demo"
)


def test_losing_the_supervisor_means_the_run_has_ended(
    terminal, no_signal_handlers, tmp_path
) -> None:
    def script(connection, kind, payload) -> None:
        connection.sendall(supervisor.frame(supervisor.OUTPUT, b"part of a li"))
        connection.shutdown(socket.SHUT_RDWR)

    client, _ = _pair(script)
    session = _session(tmp_path, socket=str(tmp_path / "gone.sock"))

    outcome = _finished(_relay_in_background(client, session))

    assert outcome == attach.Outcome(1, _ENDED)
    # What is said about it starts a line of its own.
    assert terminal.shown().endswith(b"part of a li\r\n")


@pytest.fixture
def printing(tmp_path):
    """A supervisor's socket, and the terminal that its application prints to."""
    path = str(tmp_path / "demo.sock")
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()
    master, application = os.openpty()
    server = supervisor._Server(
        master, application, listener, tmp_path / "demo.log", "id", "demo"
    )
    server.start()
    yield path, application, server
    server.finish(0, None)
    server.join()
    listener.close()
    os.close(master)
    os.close(application)


def _connected(path: str) -> socket.socket:
    client = socket.socket(socket.AF_UNIX)
    client.connect(path)
    return client


def _resumed(terminal, result: dict) -> bytes:
    """What a terminal that was paused shows once it is read again."""
    shown = b""
    while result["thread"].is_alive():
        shown += terminal.shown(0.05)
    return shown + terminal.shown()


_FELL_BEHIND = "This terminal fell too far behind the application's output."


@pytest.mark.parametrize("key", [b"", b"x", b"\x03"], ids=["no key", "x", "Ctrl+C"])
def test_a_terminal_too_far_behind_is_told_why_it_was_detached(
    terminal, no_signal_handlers, printing, tmp_path, key
) -> None:
    """It was told what Ctrl+Z is answered with, and left to guess."""
    path, application, _ = printing
    result = _relay_in_background(_connected(path), _session(tmp_path, socket=path))

    # More than is held for it, and nothing reads the terminal yet.
    for _ in range(2 * attach._BEHIND_BYTES // 4096):
        os.write(application, b"x" * 4096)
    terminal.press(key)
    _resumed(terminal, result)

    assert _finished(result) == attach.Outcome(None, _FELL_BEHIND)


@pytest.mark.parametrize(
    "act",
    [
        lambda terminal: terminal.press(b"\x1a"),
        lambda terminal: terminal.press(b"x"),
        lambda terminal: terminal.press(b"\x03"),
        lambda terminal: terminal.resize(20, 90),
    ],
    ids=["Ctrl+Z", "x", "Ctrl+C", "resizing"],
)
def test_nothing_done_after_the_end_hides_it(
    terminal, no_signal_handlers, tmp_path, act
) -> None:
    """How a run ended was still to be read, behind what a paused terminal had
    yet to show. Ctrl+Z said that it was still running, and the rest that it had
    ended, with no more of its output."""
    session = _session(tmp_path, socket=str(tmp_path / "gone.sock"), pid=None)
    client, server = socket.socketpair()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
    result = _relay_in_background(client, session)
    server.recv(65536)
    # More than the terminal takes and the relay reads in two goes.
    for _ in range(45):
        server.sendall(supervisor.frame(supervisor.OUTPUT, b"x" * 4096))
    server.sendall(supervisor.frame(supervisor.OUTPUT, b"the reason"))
    server.sendall(supervisor.control(supervisor.EXIT, status=3, message=None))
    server.close()

    act(terminal)
    shown = _resumed(terminal, result)

    assert _finished(result) == attach.Outcome(3)
    assert shown.endswith(b"the reason")


def test_a_paused_terminal_loses_nothing_that_came_line_by_line(
    terminal, no_signal_handlers, tmp_path
) -> None:
    """The connection holds only 13 kB of that on Linux, and a supervisor whose
    run has ended waits two seconds for the rest to be taken."""
    session = _session(tmp_path, socket=str(tmp_path / "gone.sock"), pid=None)
    client, server = socket.socketpair()
    server.settimeout(2)
    result = _relay_in_background(client, session)
    server.recv(65536)
    lines = [b"line %05d\r\n" % number for number in range(30_000)]
    for line in lines:
        server.sendall(supervisor.frame(supervisor.OUTPUT, line))
    server.sendall(supervisor.control(supervisor.EXIT, status=3, message=None))
    server.close()

    shown = _resumed(terminal, result)

    assert _finished(result) == attach.Outcome(3)
    assert shown == b"".join(lines)


def test_ctrl_c_is_passed_on_while_the_terminal_is_paused(
    terminal, no_signal_handlers, running
) -> None:
    """It waited until the terminal had taken what was printed before it."""

    def print_a_lot(connection, kind, payload) -> None:
        if kind == supervisor.HELLO:
            connection.sendall(supervisor.frame(supervisor.OUTPUT, b"x" * 100_000))

    client, fake = _pair(print_a_lot)
    result = _relay_in_background(client, running)
    _eventually(lambda: select.select([terminal.user], [], [], 0)[0])

    terminal.press(b"\x03")

    _eventually(lambda: fake.kinds(supervisor.SIGNAL))
    # Nor does the shell get its terminal back in another state.
    assert os.get_blocking(terminal.program)
    terminal.press(b"\x1a")
    _resumed(terminal, result)
    assert _finished(result) == attach.Outcome(None)


def test_a_terminal_that_cannot_be_opened_again_is_written_to_all_the_same(
    terminal, no_signal_handlers, tmp_path, monkeypatch
) -> None:
    """It can be another user's after `su`, or out of reach in a container."""

    def unknown(descriptor):
        raise OSError(errno.ENODEV, "No such device")

    monkeypatch.setattr(attach.os, "ttyname", unknown)
    session = _session(tmp_path, socket=str(tmp_path / "gone.sock"), pid=None)
    client, server = socket.socketpair()
    result = _relay_in_background(client, session)
    server.sendall(supervisor.frame(supervisor.OUTPUT, b"x" * 50_000))
    server.sendall(supervisor.control(supervisor.EXIT, status=3, message=None))

    shown = _resumed(terminal, result)

    server.close()
    assert _finished(result) == attach.Outcome(3)
    assert shown == b"x" * 50_000


def test_ctrl_z_waits_for_an_end_that_is_on_its_way(
    terminal, no_signal_handlers, printing, tmp_path
) -> None:
    """A supervisor waits for a paused terminal, with nothing left to go back to."""
    path, application, server = printing
    session = _session(tmp_path, socket=path)
    result = _relay_in_background(_connected(path), session)
    server.greeted.wait(5)
    for _ in range(30):
        os.write(application, b"x" * 4096)
    server.finish(3, None)
    _eventually(lambda: not attach._listening(session))

    terminal.press(b"\x1a")
    _resumed(terminal, result)

    assert _finished(result) == attach.Outcome(3)


@pytest.mark.parametrize("settle", [sessions.mark_ended, sessions.discard_by_id])
def test_ctrl_z_finds_the_end_while_the_supervisor_is_still_going(
    terminal, no_signal_handlers, tmp_path, settle
) -> None:
    """It settles the record, deletes its socket, and only then exits."""
    session = _session(tmp_path, socket=str(tmp_path / "gone.sock"))
    client, server = socket.socketpair()
    result = _relay_in_background(client, session)
    server.recv(65536)
    settle(session.id)

    terminal.press(b"\x1a")
    time.sleep(0.3)
    with contextlib.suppress(OSError):
        server.sendall(supervisor.control(supervisor.EXIT, status=3, message=None))
    server.close()

    assert _finished(result) == attach.Outcome(3)


def test_ctrl_z_leaves_a_run_at_once_however_much_is_unread(
    terminal, no_signal_handlers, printing, tmp_path
) -> None:
    path, application, server = printing
    result = _relay_in_background(_connected(path), _session(tmp_path, socket=path))
    server.greeted.wait(5)
    for _ in range(100):
        os.write(application, b"x" * 4096)

    terminal.press(b"\x1a")
    shown = _resumed(terminal, result)

    assert _finished(result) == attach.Outcome(None)
    assert len(shown) < 50 * 4096


def test_ctrl_z_leaves_a_run_whose_socket_was_deleted(
    terminal, no_signal_handlers, running
) -> None:
    """As it is by logging out, when tmux and what runs in it stay."""

    def print_without_a_pause(connection, kind, payload) -> None:
        with contextlib.suppress(OSError):
            while True:
                connection.sendall(supervisor.frame(supervisor.OUTPUT, b"."))
                time.sleep(0.01)

    Path(running.socket).unlink()
    client, fake = _pair(print_without_a_pause)
    result = _relay_in_background(client, running)
    _eventually(lambda: fake.kinds(supervisor.HELLO))

    terminal.press(b"\x1a")

    assert _finished(result) == attach.Outcome(None)
    fake.join(5)


def test_a_key_that_finds_the_connection_closed_is_told_why_as_well(
    terminal, no_signal_handlers, tmp_path
) -> None:
    """Sending fails before the end of the output has been read."""
    path = str(tmp_path / "demo.sock")
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()
    client = _connected(path)
    listener.accept()[0].close()

    outcome = attach._relay(client, _session(tmp_path, socket=path), bar=None)

    connected_again = select.select([listener], [], [], 0)[0]
    listener.close()
    assert outcome == attach.Outcome(None, _FELL_BEHIND)
    assert not connected_again


def test_a_supervisor_that_is_gone_is_not_blamed_on_the_terminal(
    terminal, no_signal_handlers, tmp_path
) -> None:
    path = str(tmp_path / "demo.sock")
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()
    client = _connected(path)
    connection, _ = listener.accept()
    listener.close()
    connection.close()

    outcome = attach._relay(client, _session(tmp_path, socket=path), bar=None)

    assert outcome == attach.Outcome(1, _ENDED)


def test_a_supervisor_that_is_going_is_not_blamed_on_the_terminal_either(
    terminal, no_signal_handlers, tmp_path, monkeypatch
) -> None:
    """One that is killed hangs up a moment before it stops listening."""
    path = str(tmp_path / "demo.sock")
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()
    client = _connected(path)
    listener.accept()[0].close()
    monkeypatch.setattr(attach.time, "sleep", lambda seconds: listener.close())

    outcome = attach._relay(client, _session(tmp_path, socket=path), bar=None)

    listener.close()
    assert outcome == attach.Outcome(1, _ENDED)


def test_a_signal_to_the_client_is_passed_on(terminal) -> None:
    def script(connection, kind, payload) -> None:
        if kind == supervisor.HELLO:
            os.kill(os.getpid(), signal.SIGTERM)
        elif kind == supervisor.SIGNAL:
            connection.sendall(
                supervisor.control(supervisor.EXIT, status=143, message=None)
            )

    client, fake = _pair(script)

    # On the main thread, where a signal handler can be installed.
    outcome = attach._relay(client, None, bar=None)

    assert outcome.status == 143
    assert json.loads(fake.kinds(supervisor.SIGNAL)[0]) == {"signal": "SIGTERM"}


def test_connecting_reports_a_supervisor_that_failed_to_start(tmp_path) -> None:
    log = tmp_path / "demo.log"
    log.write_text("ImportError: nope")
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait()

    with pytest.raises(click.ClickException, match="ImportError: nope"):
        attach._connect(str(tmp_path / "missing.sock"), process, log)


def test_connecting_waits_for_the_socket(tmp_path) -> None:
    path = tmp_path / "s.sock"
    listener = socket.socket(socket.AF_UNIX)
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])

    def bind_later() -> None:
        time.sleep(0.1)
        listener.bind(str(path))
        listener.listen()

    threading.Thread(target=bind_later, daemon=True).start()
    try:
        attach._connect(str(path), process, tmp_path / "log").close()
    finally:
        process.kill()
        process.wait()
        listener.close()


def _plan(tmp_path: Path) -> runner.RunPlan:
    return runner.RunPlan("demo", "custom", ("serve",), 1, "p", "", tmp_path)


@pytest.mark.parametrize("status_bar", [False, True])
def test_running_supervised_starts_records_and_relays(
    terminal, tmp_path, monkeypatch, status_bar
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    started: dict = {}

    class Process:
        pid = os.getpid()
        stdin = None

        def __init__(self, command, **kwargs) -> None:
            started["command"] = command
            read, write = os.pipe()
            self.stdin = os.fdopen(write, "wb")
            started["read"] = read

        def poll(self):
            return None

    monkeypatch.setattr(attach.subprocess, "Popen", Process)
    monkeypatch.setattr(attach, "_connect", lambda path, process, log: "connection")

    def relay(connection, session, *, bar):
        started["session"] = session
        started["spec"] = json.loads(os.read(started["read"], 65536))
        started["relayed"] = connection
        return attach.Outcome(None)

    monkeypatch.setattr(attach, "_relay", relay)
    proxy = []

    outcome = attach.run_supervised(
        _plan(tmp_path),
        lambda: proxy.append(True),
        cwd=tmp_path,
        log=tmp_path / "demo.log",
        public_origin="http://demo.localhost",
        secondary_origin=None,
        status_bar=status_bar,
    )

    assert outcome.status is None and proxy == [True]
    assert started["command"][-1] == "localghost.supervisor"
    assert started["relayed"] == "connection"
    record = sessions.sessions()[0]
    assert started["session"].id == record.id
    assert (record.pid, record.detached) == (os.getpid(), False)
    assert record.socket and started["spec"]["session"] == record.id
    assert started["spec"]["socket"] == record.socket
    # All of it, as there is no bar where the test's own output goes.
    assert (started["spec"]["rows"], started["spec"]["cols"]) == (30, 120)


def test_interrupting_the_hub_starts_nothing(
    terminal, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        attach.subprocess, "Popen", lambda *a, **k: pytest.fail("started")
    )

    def interrupted() -> None:
        raise runner._TerminationSignal(signal.SIGINT)

    outcome = attach.run_supervised(
        _plan(tmp_path),
        interrupted,
        cwd=tmp_path,
        log=tmp_path / "demo.log",
        public_origin="http://demo.localhost",
        secondary_origin=None,
        status_bar=False,
    )

    assert outcome.status == 130
    assert sessions.sessions() == []


def test_probes_ask_an_isolated_run_for_an_http_answer(monkeypatch) -> None:
    monkeypatch.setattr(statusbar, "http_probe", lambda url: ("http", url))
    monkeypatch.setattr(statusbar, "tcp_probe", lambda port: ("tcp", port))

    assert attach._readiness_probe(80, True) == ("http", "http://127.0.0.1:80/")
    assert attach._readiness_probe(80, False) == ("tcp", 80)


def _session(tmp_path: Path, **overrides) -> sessions.Session:
    values = {
        "mode": "host", "name": "demo", "port": 1, "cwd": tmp_path,
        "command": (), "log": tmp_path / "demo.log", "pid": os.getpid(),
    }  # fmt: skip
    values.update(overrides)
    return sessions.create(**values)


def test_attaching_to_a_supervised_run_relays(
    terminal, tmp_path, monkeypatch
) -> None:
    path = tmp_path / "s.sock"
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    listener.listen()
    monkeypatch.setattr(
        attach, "_relay", lambda connection, session, *, bar: attach.Outcome(7)
    )

    outcome = attach.attach(
        _session(tmp_path, socket=str(path)),
        public_origin="http://demo.localhost",
        secondary_origin=None,
    )

    listener.close()
    assert outcome.status == 7


def test_attaching_goes_by_the_bar_that_is_drawn(
    terminal, no_signal_handlers, tmp_path, monkeypatch
) -> None:
    """The window can have become too small for one since it was looked at."""
    monkeypatch.setenv("TERM", "xterm")
    path = str(tmp_path / "s.sock")
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()

    def end(connection, kind, payload) -> None:
        if kind == supervisor.HELLO:
            connection.sendall(
                supervisor.control(supervisor.EXIT, status=3, message=None)
            )

    fakes = []

    def serve() -> None:
        fakes.append(_FakeSupervisor(listener.accept()[0], end))
        fakes[0].start()

    threading.Thread(target=serve, daemon=True).start()

    # Where the test's own output goes there is no bar, whatever `terminal` has.
    outcome = attach.attach(
        _session(tmp_path, socket=path),
        public_origin="http://demo.localhost",
        secondary_origin=None,
    )

    listener.close()
    assert outcome.status == 3
    assert json.loads(fakes[0].kinds(supervisor.HELLO)[0])["rows"] == 30


@pytest.mark.parametrize("on_record", [True, False])
def test_a_run_that_goes_without_a_word_is_said_to_have_ended(
    terminal, tmp_path, monkeypatch, on_record
) -> None:
    """It was said to be still running, with how to attach to it and stop it."""
    from click.testing import CliRunner

    from localghost import cli

    (tmp_path / "demo.log").write_text("from the app\n")
    path = str(tmp_path / "demo.sock")
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen()
    session = _session(tmp_path, socket=path)

    def go() -> None:
        connection, _ = listener.accept()
        connection.recv(65536)
        if not on_record:
            sessions.discard(session)  # as `sessions stop` does
        listener.close()
        connection.close()

    threading.Thread(target=go, daemon=True).start()
    monkeypatch.setattr(cli, "supervised_run_available", lambda: True)

    result = CliRunner().invoke(cli.cli, ["sessions", "attach", "demo"])
    logs = CliRunner().invoke(cli.cli, ["sessions", "logs", "demo"])

    told = "Error: this run of demo has ended"
    if on_record:
        told += "; read its output with: localghost sessions logs demo"
    assert (result.output, result.exit_code) == (told + "\n", 1)
    # It only names a command that has something to show.
    assert (logs.exit_code == 0) is on_record


def test_attaching_to_a_dead_socket_says_so(terminal, tmp_path) -> None:
    with pytest.raises(click.ClickException, match="could not reach demo"):
        attach.attach(
            _session(tmp_path, socket=str(tmp_path / "gone.sock")),
            public_origin="http://demo.localhost",
            secondary_origin=None,
        )


def test_attaching_to_a_run_that_has_just_ended_says_so(terminal, tmp_path) -> None:
    """Its supervisor stops listening before it goes."""
    path = str(tmp_path / "demo.sock")
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path)
        listener.listen()

    with pytest.raises(click.ClickException) as told:
        attach.attach(
            _session(tmp_path, socket=path),
            public_origin="http://demo.localhost",
            secondary_origin=None,
        )

    assert told.value.message == _ENDED


def test_attaching_to_a_run_whose_log_is_gone_says_so(terminal, tmp_path) -> None:
    with pytest.raises(click.ClickException, match="could not read the log of demo"):
        attach.attach(
            _session(tmp_path, log=tmp_path / "gone.log"),
            public_origin="http://demo.localhost",
            secondary_origin=None,
        )


def test_following_a_detached_log_shows_it_and_ends_with_the_application(
    terminal, tmp_path, monkeypatch
) -> None:
    (tmp_path / "demo.log").write_bytes(b"old line\n")
    monkeypatch.setattr(attach, "alive", lambda session: False)

    outcome = attach.attach(
        _session(tmp_path),
        public_origin="http://demo.localhost",
        secondary_origin=None,
    )

    assert outcome.status == 0
    assert b"old line" in terminal.shown()


def test_ctrl_z_leaves_a_detached_log_with_the_application_running(
    terminal, tmp_path, monkeypatch
) -> None:
    (tmp_path / "demo.log").write_bytes(b"")
    # This is not the test's controlling terminal, so it would not be offered.
    monkeypatch.setattr(runner, "detach_key_available", lambda: True)
    # Once the terminal is claimed: before that the key would be a signal.
    threading.Timer(0.3, terminal.press, [b"\x1a"]).start()

    outcome = attach._follow_log(_session(tmp_path))

    assert outcome.status is None


def test_ctrl_c_stops_a_detached_application(
    terminal, tmp_path, monkeypatch
) -> None:
    (tmp_path / "demo.log").write_bytes(b"")
    stopped = []
    monkeypatch.setattr(attach, "stop_session", stopped.append)

    def interrupted(key):
        raise runner._TerminationSignal(signal.SIGINT)

    monkeypatch.setattr(attach, "_detach_key_pressed", interrupted)

    outcome = attach._follow_log(_session(tmp_path))

    assert outcome.status == 130
    assert [item.name for item in stopped] == ["demo"]


@pytest.fixture
def stubborn(tmp_path, monkeypatch):
    """A `run --detach` application that ignores SIGTERM."""
    monkeypatch.setattr(runner, "_FORCE_QUIT_DELAY", 0.3)
    log = tmp_path / "demo.log"
    with log.open("wb") as output:
        application = subprocess.Popen(
            ["sh", "-c", "trap '' TERM; echo ready; while :; do sleep 0.05; done"],
            stdout=output,
            start_new_session=True,
        )
    _eventually(lambda: log.read_bytes())
    yield _session(tmp_path, pid=application.pid)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(application.pid, signal.SIGKILL)
    application.wait()


def _signal_later(*timed: tuple[float, signal.Signals]) -> None:
    """Send these to this process, each so many seconds from now."""
    for seconds, signum in timed:
        threading.Timer(seconds, os.kill, [os.getpid(), signum]).start()


def test_ctrl_c_again_force_quits_a_detached_application(
    terminal, stubborn, capsys
) -> None:
    """It ended in a traceback, and left the application running."""
    _signal_later((0.2, signal.SIGINT), (0.8, signal.SIGINT))
    began = time.monotonic()

    outcome = attach._follow_log(stubborn)

    assert outcome.status == 130
    assert time.monotonic() - began < 4
    assert not sessions.alive(stubborn)
    assert sessions.read(stubborn.id) is None
    assert "Force quitting." in capsys.readouterr().out


@pytest.mark.parametrize(
    "then",
    [(0.3, signal.SIGINT), (0.7, signal.SIGHUP)],
    ids=["pressed twice by accident", "the terminal closes"],
)
def test_nothing_else_cuts_short_or_calls_off_a_stop(
    terminal, stubborn, monkeypatch, capsys, then
) -> None:
    monkeypatch.setattr(sessions, "_STOP_GRACE_SECONDS", 1)
    _signal_later((0.2, signal.SIGINT), then)
    began = time.monotonic()

    outcome = attach._follow_log(stubborn)

    assert outcome.status == 130
    assert time.monotonic() - began > 1.1
    assert not sessions.alive(stubborn)
    assert "Force quitting." not in capsys.readouterr().out


def test_ctrl_c_again_leaves_a_slow_route_to_the_next_command(
    terminal, tmp_path, monkeypatch, capsys
) -> None:
    (tmp_path / "docker").write_text("#!/bin/sh\nexec sleep 30\n")
    (tmp_path / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setattr(runner, "_FORCE_QUIT_DELAY", 0.3)
    (tmp_path / "demo.log").write_bytes(b"")
    with subprocess.Popen(["sleep", "30"], start_new_session=True) as application:
        session = _session(tmp_path, pid=application.pid, bridge_project="demo-bridge")
        _signal_later((0.2, signal.SIGINT), (0.8, signal.SIGINT))

        outcome = attach._follow_log(session)

    assert outcome.status == 130
    assert "Bridge cleanup interrupted." in capsys.readouterr().out
    assert sessions.read(session.id).bridge_project == "demo-bridge"


def test_a_terminal_that_reports_no_size_falls_back(terminal, monkeypatch) -> None:
    terminal.resize(0, 0)
    monkeypatch.setattr(statusbar, "_terminal_size", lambda: (100, 40))

    assert attach._terminal_rows_cols(bar=True) == (39, 100)


def test_a_closed_terminal_counts_as_leaving(terminal, no_signal_handlers) -> None:
    client, fake = _pair()
    reads = []
    real_read = os.read

    def read(descriptor, size):
        if descriptor == terminal.stdin.fileno():
            reads.append(descriptor)
            return b""
        return real_read(descriptor, size)

    terminal.press(b"x")
    result = None
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(attach.os, "read", read)
        result = attach._relay(client, None, bar=None)

    assert result.status is None and reads


@contextlib.contextmanager
def _unwritable(terminal):
    real_write = os.write
    name = os.ttyname(terminal.program)

    def write(descriptor, data):
        # However it was opened.
        if os.isatty(descriptor) and os.ttyname(descriptor) == name:
            raise OSError(errno.EIO, "Input/output error")
        return real_write(descriptor, data)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(attach.os, "write", write)
        yield


def test_a_terminal_that_cannot_be_written_to_counts_as_leaving(
    terminal, no_signal_handlers
) -> None:
    """The run goes on without it, unlike one whose supervisor can't be reached."""

    def script(connection, kind, payload) -> None:
        connection.sendall(supervisor.frame(supervisor.OUTPUT, b"from the app"))

    client, _ = _pair(script)

    with _unwritable(terminal):
        outcome = attach._relay(client, None, bar=None)

    assert outcome == attach.Outcome(None)


@pytest.mark.parametrize("found_by", ["sending", "reading"])
def test_a_run_that_ended_is_reported_even_when_its_terminal_went_too(
    terminal, no_signal_handlers, tmp_path, found_by
) -> None:
    """Breaking the line fails then, which is no reason to say anything else."""
    client, other = socket.socketpair()
    if found_by == "sending":
        other.close()
    else:
        other.shutdown(socket.SHUT_WR)
    session = _session(tmp_path, socket=str(tmp_path / "gone.sock"))

    with _unwritable(terminal):
        outcome = attach._relay(client, session, bar=None)

    other.close()
    assert outcome == attach.Outcome(1, _ENDED)


# A forward: a background leader with only a log, under a bar that reads the
# session record's `route`.


@pytest.fixture
def forward_state(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "state"))


def _forward(tmp_path: Path, **overrides) -> sessions.Session:
    from localghost import registry

    registry.record_forward("api", 5173, detached=True)
    values = {
        "mode": "forward", "name": "api", "port": 5173, "cwd": None,
        "command": (), "log": tmp_path / "api.log", "pid": os.getpid(),
        "detached": True,
    }  # fmt: skip
    values.update(overrides)
    (tmp_path / "api.log").write_bytes(b"forwarding api.localhost\n")
    return sessions.create(**values)


class _FakeBar:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.stopped = False

    def ready(self, note=None) -> None:
        self.calls.append(("ready", note))

    def status(self, message, *, waiting=False) -> None:
        self.calls.append(("status", message, waiting))


@pytest.fixture
def fake_bar(monkeypatch):
    import contextlib

    opened: dict = {}

    @contextlib.contextmanager
    def pinned(url, **kwargs):
        bar = _FakeBar()
        opened.update(url=url, kwargs=kwargs, bar=bar)
        try:
            yield bar
        finally:
            bar.stopped = True

    monkeypatch.setattr(attach.statusbar, "pinned", pinned)
    return opened


def _set_route(session: sessions.Session, route: str) -> None:
    sessions.set_route(session.id, route, bridge_project=None, bridge_yaml="")


def _follow(session: sessions.Session, *, bar: bool = True) -> attach.Outcome:
    return attach.follow_forward(
        session,
        bar=bar,
        public_origin="http://api.localhost",
        secondary_origin=None,
    )


def test_follow_forward_marks_attached_then_detached(
    terminal, forward_state, fake_bar, tmp_path, monkeypatch
) -> None:
    from localghost import registry

    session = _forward(tmp_path)
    seen = []

    def alive(item):
        record = sessions.read(session.id)
        entry = next(e for e in registry.entries() if e.name == "api")
        seen.append((record.detached, entry.detached))
        return False

    monkeypatch.setattr(attach, "alive", alive)

    _follow(session)

    assert seen == [(False, False)]
    assert sessions.read(session.id).detached is True
    assert next(e for e in registry.entries() if e.name == "api").detached is True


def test_follow_forward_marks_detached_when_the_terminal_closes(
    terminal, forward_state, fake_bar, tmp_path, monkeypatch
) -> None:
    """The leader carries on, so its record must not go on naming a terminal:
    only a detached forward is brought back after a reboot."""
    from localghost import registry

    session = _forward(tmp_path)
    monkeypatch.setattr(
        attach, "alive", lambda item: os.kill(os.getpid(), signal.SIGHUP) or True
    )
    previous = signal.getsignal(signal.SIGHUP)
    try:
        outcome = _follow(session)
    finally:
        signal.signal(signal.SIGHUP, previous)

    assert outcome.status is None
    assert sessions.read(session.id).detached is True
    assert next(e for e in registry.entries() if e.name == "api").detached is True


def test_follow_forward_bar_tracks_route_changes(
    terminal, forward_state, fake_bar, tmp_path, monkeypatch
) -> None:
    session = _forward(tmp_path)
    routes = [
        "",
        "up: ~/dev/lab/gulch",
        "up: ~/dev/lab/gulch",
        "waiting: nothing listening on 5173",
        "failing: no relay possible",
        "up",
    ]
    polls = iter(routes[1:])

    def alive(item):
        following = next(polls, None)
        if following is None:
            _set_route(session, sessions.STOPPED_ROUTE)  # asked to stop
            return False
        _set_route(session, following)
        return True

    monkeypatch.setattr(attach, "alive", alive)
    monkeypatch.setattr(attach, "_FOLLOW_SECONDS", 0.0)
    monkeypatch.setattr(attach, "_detach_key_pressed", lambda key: (False, key))

    outcome = _follow(session)

    assert outcome.status == 0
    assert fake_bar["url"] == "http://api.localhost"
    assert fake_bar["kwargs"]["probe"] is None
    assert fake_bar["kwargs"]["detachable"] is True
    assert fake_bar["bar"].calls == [
        ("status", "starting", True),
        ("ready", "→ 5173 (~/dev/lab/gulch)"),
        ("status", "nothing listening on 5173", True),
        ("status", "no relay possible", True),
        ("ready", "→ 5173"),
    ]


def test_follow_forward_returns_when_leader_dies(
    terminal, forward_state, tmp_path, monkeypatch
) -> None:
    # The real bar, on the test's terminal: the scroll region must be released.
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(statusbar, "_terminal_size", lambda: (120, 30))
    session = _forward(tmp_path)
    _set_route(session, "up: ~/dev/lab/gulch")
    polls = []

    def alive(item):
        polls.append(item)
        return len(polls) < 3

    monkeypatch.setattr(attach, "alive", alive)

    outcome = _follow(session)
    shown = terminal.shown()

    # It died on its own, with its last route still on record.
    assert outcome.status == 1
    assert outcome.message == (
        "the forward for api ended unexpectedly; see why with: "
        "localghost sessions logs api"
    )
    assert len(polls) == 3
    assert b"\x1b[1;29r" in shown  # the region was taken
    assert shown.rindex(b"\x1b[r") > shown.rindex(b"\x1b[1;29r")  # and released
    assert "→ 5173 (~/dev/lab/gulch)".encode() in shown


@pytest.mark.parametrize("removed", [False, True])
def test_follow_forward_reports_a_requested_stop_as_stopped(
    terminal, forward_state, fake_bar, tmp_path, monkeypatch, removed
) -> None:
    session = _forward(tmp_path)

    def alive(item):
        if removed:
            sessions.discard(session)  # `sessions stop` from elsewhere
        else:
            _set_route(session, sessions.STOPPED_ROUTE)  # a leader told to stop
        return False

    monkeypatch.setattr(attach, "alive", alive)

    outcome = _follow(session)

    assert outcome == attach.Outcome(0)


def test_follow_forward_without_bar_still_follows(
    terminal, forward_state, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(statusbar, "_terminal_size", lambda: (120, 30))
    session = _forward(tmp_path)
    _set_route(session, "up")
    monkeypatch.setattr(attach, "alive", lambda item: False)
    # Stopped from elsewhere: `sessions stop` removes the record.
    monkeypatch.setattr(attach, "_forward_was_stopped", lambda item: True)

    outcome = _follow(session, bar=False)
    shown = terminal.shown()

    assert outcome.status == 0
    assert b"forwarding api.localhost" in shown
    assert b"\x1b[1;29r" not in shown


def test_sessions_attach_follows_a_forward(
    forward_state, tmp_path, monkeypatch
) -> None:
    from click.testing import CliRunner

    from localghost import cli

    # Attached in another terminal: a forward has no socket, but is followable.
    _forward(tmp_path, detached=False)
    followed = []

    def follow_forward(session, *, bar, public_origin, secondary_origin):
        followed.append((session.name, bar, public_origin, secondary_origin))
        return attach.Outcome(None)

    monkeypatch.setattr(cli, "session_alive", lambda item: True)
    monkeypatch.setattr(sessions, "alive", lambda item: True)
    monkeypatch.setattr(cli, "supervised_run_available", lambda: True)
    monkeypatch.setattr(cli, "follow_forward", follow_forward)
    monkeypatch.setattr(cli, "_proxy_origin", lambda name: f"http://{name}.localhost")
    monkeypatch.setattr(cli, "_tailnet_origin", lambda *a: None)

    result = CliRunner().invoke(cli.cli, ["sessions", "attach", "api"])

    assert result.exit_code == 0, result.output
    assert followed == [("api", True, "http://api.localhost", None)]
