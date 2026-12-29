"""The terminal's side of a supervised run: the bar, the keys, the output."""

from __future__ import annotations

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
import tty
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import click

from . import registry, scope, statusbar, supervisor
from .feedback import COMMAND, info
from .runner import (
    RunPlan,
    _claim_detach_key,
    _detach_key_pressed,
    _ForceQuit,
    _Hangup,
    _install_hangup_handler,
    _install_termination_handlers,
    _restore_termination_handlers,
    _TerminationSignal,
    detach_key_available,
)
from .sessions import (
    STOPPED_ROUTE,
    Session,
    alive,
    create,
    force_quit,
    mark_detached,
    open_log,
    socket_path_for,
    state_dir,
)
from .sessions import read as read_session
from .sessions import stop as stop_session

_CTRL_C = 0x03
_CTRL_Z = 0x1a
_POLL_SECONDS = 0.1
_CONNECT_SECONDS = 15.0
_HANG_UP_SECONDS = 0.1
_CHUNK_BYTES = 1 << 16
# The most that is held for a paused terminal. One further behind is detached.
_BEHIND_BYTES = 1 << 21
# How long to wait for the bar, which is stuck half drawn on a paused terminal.
_BAR_SECONDS = 0.01
# How long the bar waits for a string to end. Binary output can begin one by chance,
# and a terminal then hides all that follows, until something else is drawn.
_STRING_SECONDS = 1.0
# A sequence that has yet to end, as for a colour, or for a title or a link. The
# groups, after its first byte, are what it takes to tell where it does.
_SEQUENCE = re.compile(rb"\x1b(?:(\[)[ -?]*|([]P^_X])[^\x07\x1b]*(\x1b?)|([ -/]*))\Z")
_CHARACTER = re.compile(
    rb"(?:[\xc2-\xdf]|[\xe0-\xef][\x80-\xbf]?|[\xf0-\xf4][\x80-\xbf]{0,2})\Z"
)
_FOLLOW_SECONDS = 0.1
_TAIL_LINES = 40


@dataclass(frozen=True)
class Outcome:
    """How an attached run ended.

    No status means it is still running; a message is then why this terminal
    was detached, if not by whoever is at it.
    """

    status: int | None
    message: str | None = None


def supervised_run_available() -> bool:
    return detach_key_available() and not os.environ.get("LOCALGHOST_LEGACY_RUN")


def _terminal_rows_cols(bar: bool) -> tuple[int, int]:
    """The size to give the application: a row short of the terminal under a bar.

    A full-screen application then draws above the bar rather than over it.
    """
    packed = fcntl.ioctl(sys.stdin.fileno(), termios.TIOCGWINSZ, b"\0" * 8)
    rows, cols, _, _ = struct.unpack("HHHH", packed)
    if not rows or not cols:
        cols, rows = statusbar._terminal_size()
    return rows - 1 if bar else rows, cols


def _readiness_probe(port: int, isolated: bool) -> Callable[[], bool]:
    # pasta accepts on the host port before the application is up, so only an
    # HTTP answer shows an isolated run is ready.
    if isolated:
        return statusbar.http_probe(f"http://127.0.0.1:{port}/")
    return statusbar.tcp_probe(port)


def _listening(session: Session) -> bool:
    """Whether the run is still going: its supervisor stops listening as it ends.

    A socket of another type finds that out without connecting, which could end
    a run started by 4.10.0 or earlier.
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as other:
        return other.connect_ex(session.socket) == errno.EPROTOTYPE


def _still_going(session: Session) -> bool:
    """Whether there is a run to leave, and not an end that is still to be read.

    Logging out deletes the socket of a run that goes on, as in tmux. A supervisor
    that is done deletes its own, but only after it has settled the record.
    """
    if os.path.exists(session.socket):
        return _listening(session)
    record = read_session(session.id)
    return record is not None and alive(record)


def _hung_up(session: Session) -> Outcome:
    """The connection was closed before it was said how the run ended.

    While the supervisor still listens, that can only be because this terminal
    fell too far behind.

    Otherwise the run is over, and nothing says how: it ended or was stopped
    since this terminal fell behind, or the supervisor was killed. An application
    that ignores SIGHUP can outlive that, so only the run is said to have ended.
    """
    # One that is killed hangs up a moment before it stops listening.
    time.sleep(_HANG_UP_SECONDS)
    if _listening(session):
        return Outcome(
            None, "This terminal fell too far behind the application's output."
        )
    # The output may have stopped part way through a line. The terminal may be gone.
    with contextlib.suppress(OSError):
        _write_all(sys.stdout.fileno(), b"\r\n")
    return Outcome(1, _ended(session))


def _ended(session: Session) -> str:
    message = f"this run of {session.name} has ended"
    # `sessions logs` needs the record, which goes when a run is stopped, or a
    # terminal shows how it ended.
    if read_session(session.id):
        message += f"; read its output with: {COMMAND} sessions logs {session.name}"
    return message


def _unfinished(shown: bytes) -> bytes:
    """What the end of `shown` has of a sequence or a character that goes on.

    Enough of it to be put before what comes next, however much that has been.
    """
    # Before the last escape, there can be the start of a string that it ends.
    before = shown.rfind(b"\x1b", 0, shown.rfind(b"\x1b"))
    if sequence := _SEQUENCE.search(shown, max(before, 0)):
        return b"\x1b" + b"".join(part or b"" for part in sequence.groups())
    character = _CHARACTER.search(shown[-3:])
    return character.group() if character else b""


def _relay(
    connection: socket.socket, session: Session, *, bar: statusbar._Bar | None
) -> Outcome:
    """Join the terminal to the supervisor until the run ends or the user leaves.

    The terminal is raw, so the application's own terminal decides what keys
    mean. Ctrl+C and Ctrl+Z are the exceptions and never reach it, as Ctrl+C
    never did: it stops the run, whose whole process group gets the signal.
    """
    stdin = sys.stdin.fileno()
    size = _terminal_rows_cols(bar is not None)
    sys.stdout.flush()
    sys.stderr.flush()
    # Signals from elsewhere mean what they did: `kill` on the run ends the run.
    requested: list[str] = []

    def request(signum: int, frame: object) -> None:
        del frame
        requested.append(signal.Signals(signum).name)

    previous = {
        signum: signal.signal(signum, request)
        for signum in (signal.SIGINT, signal.SIGTERM)
    }

    def send(data: bytes) -> None:
        # With nobody left to take it, what they sent first is still to be read.
        with contextlib.suppress(OSError):
            connection.sendall(data)

    reader = supervisor.FrameReader()
    # What the terminal has yet to take. Reading goes on while it is paused, as a
    # supervisor whose run has ended waits only briefly for that.
    unshown = bytearray()
    # A terminal that can't keep up takes only a part of what it is given. The bar
    # isn't drawn while that ends inside a sequence, which it would break.
    drawing = bar.drawing if bar else threading.Lock()
    kept_out = False
    inside = b""
    begun = 0.0
    ended: Outcome | None = None
    hung_up = False
    leaving = False
    terminal = _without_waiting(sys.stdout.fileno())
    saved = termios.tcgetattr(stdin)
    tty.setraw(stdin, termios.TCSADRAIN)
    try:
        send(
            supervisor.control(
                supervisor.HELLO,
                version=supervisor.PROTOCOL_VERSION,
                rows=size[0],
                cols=size[1],
            )
        )
        while True:
            while requested:
                send(supervisor.control(supervisor.SIGNAL, signal=requested.pop(0)))
            if leaving:
                return Outcome(None)
            if ended and not unshown:
                send(supervisor.control(supervisor.SHOWN))
                return ended
            if hung_up and not unshown:
                return _hung_up(session)
            current = _terminal_rows_cols(bar is not None)
            if current != size:
                size = current
                send(supervisor.control(supervisor.RESIZE, rows=size[0], cols=size[1]))
            readable, writable, _ = select.select(
                [stdin] if ended or hung_up else [stdin, connection],
                [terminal] if unshown else [],
                [],
                _POLL_SECONDS,
            )
            if stdin in readable:
                typed = os.read(stdin, 4096)
                if not typed:
                    return Outcome(None)
                forward = bytearray()
                for byte in typed:
                    if byte == _CTRL_Z:
                        # Or the run is over, and how it ended is still to be read.
                        leaving = _still_going(session)
                        if leaving:
                            break
                    elif byte == _CTRL_C:
                        requested.append("SIGINT")
                    else:
                        forward.append(byte)
                if forward:
                    send(supervisor.frame(supervisor.INPUT, bytes(forward)))
                if leaving:
                    continue
            if writable and not kept_out:
                kept_out = drawing.acquire(timeout=_BAR_SECONDS)
            if writable and kept_out:
                with contextlib.suppress(BlockingIOError):
                    taken = os.write(terminal, unshown[:_CHUNK_BYTES])
                    shown = unshown[:taken]
                    del unshown[:taken]
                    inside = _unfinished(inside + shown)
                    if b"\x1b" in shown:
                        begun = time.monotonic()
                    # Without one, this is still the same string. The rest of it can
                    # be in `unshown`, if the terminal was paused.
                    elif (
                        inside.startswith(b"\x1b")
                        and not unshown
                        and time.monotonic() - begun > _STRING_SECONDS
                    ):
                        inside = b""
            # One that nothing comes after may never end.
            if kept_out and not (inside and (unshown or readable or writable)):
                drawing.release()
                kept_out = False
            if connection in readable:
                try:
                    data = connection.recv(_CHUNK_BYTES)
                except ConnectionError:
                    data = b""
                hung_up = not data
                for kind, payload in reader.feed(data):
                    if kind == supervisor.OUTPUT:
                        unshown += payload
                    elif kind == supervisor.EXIT:
                        how = json.loads(payload)
                        ended = Outcome(how["status"], how["message"])
                    elif kind == supervisor.REFUSED:
                        return Outcome(1, json.loads(payload)["message"])
                if len(unshown) > _BEHIND_BYTES and not ended:
                    connection.close()
                    hung_up = True
    except OSError:
        # The terminal went away.
        return Outcome(None)
    finally:
        with contextlib.suppress(termios.error, OSError):
            termios.tcsetattr(stdin, termios.TCSADRAIN, saved)
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        if kept_out:
            drawing.release()
        os.close(terminal)
        connection.close()


def _without_waiting(terminal: int) -> int:
    """The same terminal, opened again so that writing to it doesn't wait for it.

    Setting that on the descriptor itself would set it for the shell as well.
    """
    try:
        return os.open(
            os.ttyname(terminal), os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK
        )
    except OSError:
        # Out of reach, as it can be after `su` or in a container. Then it waits.
        return os.dup(terminal)


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view) :]


def _connect(path: str, process: subprocess.Popen[bytes], log: Path) -> socket.socket:
    deadline = time.monotonic() + _CONNECT_SECONDS
    while time.monotonic() < deadline:
        connection = socket.socket(socket.AF_UNIX)
        try:
            connection.connect(path)
            return connection
        except OSError:
            connection.close()
        if process.poll() is not None:
            break
        time.sleep(0.02)
    tail = (
        log.read_text(encoding="utf-8", errors="replace")[-2000:]
        if log.exists()
        else ""
    )
    raise click.ClickException(
        "could not start the background process for this run"
        + (f":\n{tail.strip()}" if tail.strip() else "")
    )


def run_supervised(
    plan: RunPlan,
    start_proxy: Callable[[], None],
    *,
    cwd: Path,
    log: Path,
    public_origin: str,
    secondary_origin: str | None,
    status_bar: bool,
) -> Outcome:
    """Start `plan` under a supervisor and attach this terminal to it."""
    with statusbar.pinned(
        public_origin,
        secondary_url=secondary_origin,
        enabled=status_bar,
        probe=_readiness_probe(plan.port, plan.app_port is not None),
        message="starting hub",
        detachable=True,
    ) as pinned:
        bar = pinned if isinstance(pinned, statusbar._Bar) else None
        old_handlers = _install_termination_handlers()
        try:
            start_proxy()
        except _TerminationSignal as interrupted:
            return Outcome(128 + interrupted.signum)
        finally:
            _restore_termination_handlers(old_handlers)
        pinned.status("starting")
        state_dir().mkdir(parents=True, exist_ok=True)
        log.parent.mkdir(parents=True, exist_ok=True)
        supervisor.rotate_log(log)
        path = socket_path_for(plan.name)
        rows, cols = _terminal_rows_cols(bar is not None)
        with log.open("ab") as handle:
            # Its output moves to the pseudo-terminal once it is up; until then
            # a failure to start at all lands here, for `_connect` to report.
            process = subprocess.Popen(
                scope.own_scope(
                    [sys.executable, "-I", "-m", "localghost.supervisor"], plan.name
                ),
                stdin=subprocess.PIPE,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        # The record holds the supervisor: signalling it ends the run the way
        # signalling an in-process foreground run does.
        session = create(
            mode="host",
            name=plan.name,
            port=plan.port,
            cwd=plan.project_root or cwd,
            command=plan.command,
            log=log,
            pid=process.pid,
            bridge_project=plan.project,
            bridge_yaml=plan.bridge_yaml,
            detached=False,
            isolated=plan.app_port is not None,
            socket=path,
        )
        assert process.stdin is not None
        process.stdin.write(
            json.dumps(
                supervisor.spec_for(
                    plan,
                    session_id=session.id,
                    cwd=cwd,
                    socket_path=path,
                    log=log,
                    rows=rows,
                    cols=cols,
                )
            ).encode()
        )
        process.stdin.close()
        return _relay(_connect(path, process, log), session, bar=bar)


def attach(
    session: Session, *, public_origin: str, secondary_origin: str | None
) -> Outcome:
    """Bring a running session into this terminal."""
    if session.socket:
        connection = socket.socket(socket.AF_UNIX)
        try:
            connection.connect(session.socket)
        except OSError as exc:
            connection.close()
            message = f"could not reach {session.name}'s background process: {exc}"
            if isinstance(exc, ConnectionRefusedError):
                # It stops listening a moment before it goes.
                message = _ended(session)
            raise click.ClickException(message) from exc
    else:
        connection = None
    with statusbar.pinned(
        public_origin,
        secondary_url=secondary_origin,
        probe=_readiness_probe(session.port, session.isolated),
        detachable=True,
    ) as pinned:
        if connection is not None:
            bar = pinned if isinstance(pinned, statusbar._Bar) else None
            return _relay(connection, session, bar=bar)
        return _follow_log(session)


def follow_forward(
    session: Session,
    *,
    bar: bool,
    public_origin: str,
    secondary_origin: str | None,
) -> Outcome:
    """Connect this terminal to a forward's leader until it ends or is left.

    The leader writes events to the log and the state of the route to the
    session record; the bar shows the latter. Ctrl+C stops the forward,
    Ctrl+Z leaves it running.
    """
    mark_detached(session.id, False)
    registry.update(session.name, detached=False)
    try:
        with statusbar.pinned(
            public_origin,
            secondary_url=secondary_origin,
            stream=sys.stdout,
            enabled=bar,
            probe=None,
            message="starting",
            detachable=True,
        ) as pinned:
            shown: str | None = None

            def on_poll() -> None:
                # Redrawn only on a change: the record is read every poll.
                nonlocal shown
                record = read_session(session.id)
                if record is None or record.route == shown:
                    return
                shown = record.route
                _show_route(pinned, record.route, session.port)

            outcome = _follow_log(session, on_poll=on_poll)
    finally:
        mark_detached(session.id, True)
        registry.update(session.name, detached=True)
    if outcome.status == 0 and not _forward_was_stopped(session):
        return Outcome(
            1,
            f"the forward for {session.name} ended unexpectedly; see why with: "
            f"{COMMAND} sessions logs {session.name}",
        )
    return outcome


def _forward_was_stopped(session: Session) -> bool:
    """Did the leader end because something asked it to, not on its own?

    A leader that is asked to stop records so as it exits, and `sessions
    stop` removes the record once it has; a crashed one leaves its last route.
    """
    record = read_session(session.id)
    return record is None or record.route == STOPPED_ROUTE


def _show_route(bar, route: str, port: int) -> None:
    """Draw a forward's `route` field: where it leads, or why it does not yet."""
    if route == "up":
        bar.ready(f"→ {port}")
    elif route.startswith("up: "):
        bar.ready(f"→ {port} ({route.removeprefix('up: ')})")
    elif route == STOPPED_ROUTE:
        bar.status("stopping", waiting=True)
    else:
        _, _, reason = route.partition(": ")
        bar.status(reason or "starting", waiting=True)


def _stop(session: Session) -> None:
    """Stop a session as Ctrl+C asks, even if the terminal is closed meanwhile.

    Ctrl+C again does what it does in `run`: after the grace period it force-quits
    the application, or once that has gone, leaves its route to the next command.
    """
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    while True:
        try:
            stop_session(session)
            return
        except _ForceQuit:
            if not alive(session):
                info("Bridge cleanup interrupted.")
                return
            force_quit(session)
            # The terminal may have gone.
            with contextlib.suppress(OSError):
                info("Force quitting.")


def _follow_log(
    session: Session, *, on_poll: Callable[[], None] | None = None
) -> Outcome:
    """Attach to a process that only has a log to offer.

    That is a `run --detach` application or a forward's leader. Nothing can
    be typed into it. Ctrl+C stops it; Ctrl+Z, or closing the terminal, leaves
    it running. `on_poll` runs each time the log has nothing new, once per idle
    poll.
    """
    old_handlers = _install_termination_handlers()
    _install_hangup_handler(old_handlers)
    try:
        with _claim_detach_key() as key, open_log(session) as log:
            lines = log.read().splitlines(keepends=True)[-_TAIL_LINES:]
            _write_all(sys.stdout.fileno(), b"".join(lines))
            while True:
                data = log.read(1 << 16)
                if data:
                    _write_all(sys.stdout.fileno(), data)
                    continue
                if on_poll is not None:
                    on_poll()
                if not alive(session):
                    return Outcome(0)
                pressed, key = _detach_key_pressed(key)
                if pressed:
                    return Outcome(None)
                if key is None:
                    time.sleep(_FOLLOW_SECONDS)
    except _Hangup:
        return Outcome(None)
    except _TerminationSignal as interrupted:
        _stop(session)
        return Outcome(128 + interrupted.signum)
    finally:
        _restore_termination_handlers(old_handlers)
