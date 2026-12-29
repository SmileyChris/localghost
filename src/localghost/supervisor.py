"""The background process that keeps a terminal's host run alive without it.

An application whose output goes straight to a terminal cannot be moved off it
later. So a run started from a terminal lives here instead: this process runs
`runner.execute`, with the application on a pseudo-terminal it owns, and the
terminal is only a client connected over a Unix socket. Detaching, or the
terminal closing, just drops that connection; the application never notices.

Runs without a terminal stay in-process, where losing the caller should end
them, and `run --detach` writes to a file as it always has.

Usage: python -I -m localghost.supervisor, with a JSON spec on stdin.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import traceback
from dataclasses import asdict
from pathlib import Path

import click

from . import registry, sessions
from .runner import RunPlan, execute

PROTOCOL_VERSION = 1

# Frame types, client to supervisor.
HELLO = b"h"  # {"version", "rows", "cols"}
INPUT = b"i"  # raw bytes for the application
RESIZE = b"w"  # {"rows", "cols"}
SIGNAL = b"s"  # {"signal": "SIGINT" or "SIGTERM"}, as if sent to the run
SHOWN = b"d"  # {}, once it has shown all output and how the run ended
# Frame types, supervisor to client.
OUTPUT = b"o"  # raw bytes from the application
EXIT = b"x"  # {"status", "message"}
REFUSED = b"e"  # {"message"}

_HEADER = struct.Struct(">cI")
_MAXIMUM_FRAME = 1 << 24
_REPLAY_BYTES = 1 << 16
_READ_BYTES = 1 << 16
# A client this far behind is dropped rather than left to stall the application.
_CLIENT_BACKLOG = 1 << 20
_LOG_LIMIT = 16 << 20
_DRAIN_SECONDS = 0.05
# How many reads such a pause is waited for, as what the application left behind can
# print on. It takes about six to empty a terminal, which holds some 20 kB.
_LAST_READS = 32
_FLUSH_SECONDS = 2.0
# How much later than its application this may hear that the machine is going down.
_SHUTDOWN_NOTICE_SECONDS = 1.0
_FIRST_CLIENT_SECONDS = 15.0


def frame(kind: bytes, payload: bytes = b"") -> bytes:
    return _HEADER.pack(kind, len(payload)) + payload


def control(kind: bytes, **fields: object) -> bytes:
    return frame(kind, json.dumps(fields).encode())


class FrameReader:
    """Reassembles frames from whatever chunks a stream socket delivers."""

    def __init__(self) -> None:
        self._buffer = bytearray()

    def feed(self, data: bytes) -> list[tuple[bytes, bytes]]:
        self._buffer += data
        frames = []
        while len(self._buffer) >= _HEADER.size:
            kind, length = _HEADER.unpack_from(self._buffer)
            if length > _MAXIMUM_FRAME:
                raise ValueError(f"oversized frame of {length} bytes")
            end = _HEADER.size + length
            if len(self._buffer) < end:
                break
            frames.append((kind, bytes(self._buffer[_HEADER.size : end])))
            del self._buffer[:end]
        return frames


def rotate_log(log: Path) -> None:
    """Keep the previous log, which may hold the crash being investigated."""
    if log.exists() and log.stat().st_size:
        log.replace(log.with_name(log.name + ".1"))


def spec_for(
    plan: RunPlan, *, session_id: str, cwd: Path, socket_path: str, log: Path,
    rows: int, cols: int,
) -> dict[str, object]:  # fmt: skip
    return {
        "plan": {
            key: str(value) if isinstance(value, Path) else value
            for key, value in asdict(plan).items()
        },
        "session": session_id,
        "cwd": str(cwd),
        "socket": socket_path,
        "log": str(log),
        "rows": rows,
        "cols": cols,
    }


def plan_from(spec: dict[str, object]) -> RunPlan:
    fields = dict(spec)
    fields["command"] = tuple(fields["command"])
    for key in ("project_root", "working_directory"):
        if fields[key] is not None:
            fields[key] = Path(fields[key])
    return RunPlan(**fields)


def _set_size(descriptor: int, rows: int, cols: int) -> None:
    # On the master, this also delivers SIGWINCH to the application.
    fcntl.ioctl(
        descriptor, termios.TIOCSWINSZ, struct.pack("HHHH", max(rows, 1), cols, 0, 0)
    )


def _let_go(terminal: int) -> None:
    """Undo Ctrl+S, which holds up everything that is written to `terminal`."""
    # Linux only starts again what was stopped in the same way.
    termios.tcflow(terminal, termios.TCOOFF)
    termios.tcflow(terminal, termios.TCOON)


class _Client:
    def __init__(self, connection: socket.socket) -> None:
        self.connection = connection
        self.reader = FrameReader()
        self.backlog = bytearray()
        self.greeted = False


class _Server:
    """Moves bytes between the pseudo-terminal, the log, and any clients."""

    def __init__(
        self,
        master: int,
        terminal: int,
        listener: socket.socket,
        log: Path,
        session_id: str,
        name: str,
    ) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._master = master
        self._terminal = terminal
        self._listener = listener
        self._log_path = log
        self._log = log.open("ab")
        self._session_id = session_id
        self._name = name
        self._clients: dict[socket.socket, _Client] = {}
        self._replay = bytearray()
        # What the application's terminal has no room for until it reads.
        self._typed = bytearray()
        os.set_blocking(master, False)
        self._ended = False
        self._result: dict[str, object] | None = None
        self._wake_read, self._wake_write = os.pipe()
        self.attached_at_exit = False
        self.ending_shown = False
        self.greeted = threading.Event()

    def application_ended(self) -> None:
        """Stop listening: there is no run to join any more, nor to leave going."""
        self._ended = True
        os.write(self._wake_write, b".")

    def finish(self, status: int, message: str | None) -> None:
        self._result = {"status": status, "message": message}
        os.write(self._wake_write, b".")

    def start(self) -> None:
        self._thread.start()

    def join(self) -> None:
        self._thread.join()

    def _run(self) -> None:
        try:
            self._loop()
        except Exception:
            # Nothing else can read the application's output or a client's keys,
            # so a run that lost this thread would hang with nobody told. Its
            # stderr is the pseudo-terminal this thread was reading.
            self._write_log(traceback.format_exc().encode())
            os.kill(os.getpid(), signal.SIGTERM)

    def _loop(self) -> None:
        last_reads = 0
        while True:
            readers = [self._master, self._wake_read, *self._clients]
            if self._ended:
                self._listener.close()
            else:
                readers.append(self._listener)
            writers = [c for c, item in self._clients.items() if item.backlog]
            if self._typed:
                writers.append(self._master)
            timeout = _DRAIN_SECONDS if self._result else None
            readable, writable, _ = select.select(readers, writers, [], timeout)
            for source in readable:
                if source == self._master:
                    self._read_application()
                elif source == self._listener:
                    self._accept()
                elif source == self._wake_read:
                    os.read(self._wake_read, 64)
                elif source in self._clients:
                    # Not one that was dropped above, too far behind the output.
                    self._read_client(source)
            for target in writable:
                if target == self._master:
                    self._type()
                elif target in self._clients:
                    self._flush(self._clients[target])
            if self._result:
                last_reads += 1
                if self._master not in readable or last_reads == _LAST_READS:
                    self._say_goodbye()
                    return

    def _read_application(self) -> None:
        try:
            data = os.read(self._master, _READ_BYTES)
        except OSError:
            return
        self._write_log(data)
        self._replay += data
        del self._replay[: -_REPLAY_BYTES]
        for client in list(self._clients.values()):
            self._send(client, frame(OUTPUT, data))

    def _write_log(self, data: bytes) -> None:
        # A full disk may cost the log, but not this thread: the application
        # would block once nothing read its output.
        with contextlib.suppress(OSError):
            self._log.write(data)
            self._log.flush()
            if self._log.tell() > _LOG_LIMIT:
                rotate_log(self._log_path)
                full, self._log = self._log, self._log_path.open("ab")
                full.close()

    def _accept(self) -> None:
        connection, _ = self._listener.accept()
        connection.setblocking(False)
        self._clients[connection] = _Client(connection)

    def _read_client(self, connection: socket.socket) -> None:
        client = self._clients[connection]
        try:
            data = connection.recv(_READ_BYTES)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._drop(client)
            return
        try:
            frames = client.reader.feed(data)
        except ValueError:
            self._drop(client)
            return
        for kind, payload in frames:
            self._handle(client, kind, payload)

    def _handle(self, client: _Client, kind: bytes, payload: bytes) -> None:
        if kind == INPUT:
            self._typed += payload
            self._type()
            return
        fields = json.loads(payload)
        if kind == HELLO:
            if fields.get("version") != PROTOCOL_VERSION:
                self._send(
                    client,
                    control(
                        REFUSED,
                        message=(
                            f"{self._name} was started by a different version of "
                            "localghost, so it cannot be attached to; restart it."
                        ),
                    ),
                )
                return
            _set_size(self._master, fields["rows"], fields["cols"])
            self._send(client, frame(OUTPUT, self._replayable()))
            self._mark_detached(False)
            client.greeted = True
            self.greeted.set()
        elif kind == RESIZE:
            _set_size(self._master, fields["rows"], fields["cols"])
        elif kind == SIGNAL and fields.get("signal") in ("SIGINT", "SIGTERM"):
            # The application may not have started yet, and won't be waited for.
            _let_go(self._terminal)
            # To this process, not the application: `execute` owns stopping it,
            # including the grace period before a repeat force-quits.
            os.kill(os.getpid(), getattr(signal, fields["signal"]))

    def _type(self) -> None:
        """Pass on what there is room for, as waiting here would stop all else."""
        try:
            typed = os.write(self._master, self._typed)
        except BlockingIOError:
            return
        except OSError:
            typed = len(self._typed)
        del self._typed[:typed]

    def _replayable(self) -> bytes:
        replay = bytes(self._replay)
        if len(replay) < _REPLAY_BYTES:
            return replay
        # Cut off mid-line, and perhaps mid escape sequence; start at a clean one.
        return replay[replay.find(b"\n") + 1 :]

    def _send(self, client: _Client, data: bytes) -> None:
        client.backlog += data
        if len(client.backlog) > _CLIENT_BACKLOG:
            self._drop(client)
            return
        self._flush(client)

    def _flush(self, client: _Client) -> None:
        try:
            sent = client.connection.send(client.backlog)
        except BlockingIOError:
            return
        except ConnectionError:
            # It has gone, but what it sent before that is still to be read.
            sent = len(client.backlog)
        except OSError:
            self._drop(client)
            return
        del client.backlog[:sent]

    def _drop(self, client: _Client) -> None:
        self._clients.pop(client.connection, None)
        client.connection.close()
        if not self._clients and self._result is None:
            self._mark_detached(True)
            # Nobody is there to press Ctrl+Q.
            _let_go(self._terminal)

    def _mark_detached(self, detached: bool) -> None:
        sessions.mark_detached(self._session_id, detached)
        registry.update(self._name, detached=detached)

    def _say_goodbye(self) -> None:
        """Tell each client how the run ended, and wait for one to have shown it.

        Having sent it isn't enough: all of it can sit unread in the socket of a
        terminal that is paused, and is lost if that is closed. Nor is a client that
        hangs up, as only Linux tells whether it had read everything.
        """
        # Still open if the application never started.
        self._listener.close()
        self.attached_at_exit = bool(self._clients)
        assert self._result is not None
        for client in list(self._clients.values()):
            self._send(client, control(EXIT, **self._result))
        deadline = time.monotonic() + _FLUSH_SECONDS
        while self._clients and time.monotonic() < deadline:
            waiting = [c for c, item in self._clients.items() if item.backlog]
            if self.ending_shown and not waiting:
                return
            readable, writable, _ = select.select(
                list(self._clients), waiting, [], _DRAIN_SECONDS
            )
            for connection in writable:
                if connection in self._clients:
                    self._flush(self._clients[connection])
            for connection in readable:
                if connection in self._clients:
                    self._see_off(self._clients[connection])

    def _see_off(self, client: _Client) -> None:
        """Hear whether a client has shown the end; the rest comes too late."""
        try:
            data = client.connection.recv(_READ_BYTES)
            frames = client.reader.feed(data)
        except BlockingIOError:
            return
        except (OSError, ValueError):
            data = b""
        if not data:
            self._drop(client)
        elif client.greeted:
            self.ending_shown |= any(kind == SHOWN for kind, _ in frames)


def _take_terminal() -> None:
    """Runs in the child: make its pseudo-terminal its controlling terminal.

    Without one it has no /dev/tty, so a password prompt has nowhere to go.
    """
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def serve(spec: dict[str, object]) -> int:
    plan = plan_from(spec["plan"])
    # Replaced before any application could be started, and only ever a no-op
    # function, not SIG_IGN, which the application would inherit.
    signal.signal(signal.SIGHUP, lambda *_: None)
    os.environ.pop("LINES", None)
    os.environ.pop("COLUMNS", None)
    master, terminal = os.openpty()
    _set_size(master, spec["rows"], spec["cols"])
    listener = socket.socket(socket.AF_UNIX)
    socket_path = Path(spec["socket"])
    try:
        listener.bind(str(socket_path))
    except OSError as exc:
        # Its output is still the log, which the terminal shows if this ends.
        print(f"localghost: could not listen on {socket_path}: {exc}", flush=True)
        return 1
    os.chmod(socket_path, 0o600)
    listener.listen()
    server = _Server(
        master, terminal, listener, Path(spec["log"]), spec["session"], plan.name
    )
    # Everything this process says goes where the application's output goes, so
    # hub and bridge progress reach the terminal and the log the same way.
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    os.dup2(terminal, 1)
    os.dup2(terminal, 2)
    server.start()
    # A failure to start has only the first client to tell; don't outrun it.
    server.greeted.wait(_FIRST_CLIENT_SECONDS)

    class Application(subprocess.Popen):
        def wait(self, timeout: float | None = None) -> int:
            try:
                status = super().wait(timeout)
            finally:
                # It has ended or is asked to. What is said about that goes to
                # the same terminal, and must not wait for Ctrl+Q.
                _let_go(terminal)
            server.application_ended()
            return status

    def spawn(
        launch: list[str], *, cwd: Path, env: dict[str, str]
    ) -> subprocess.Popen[bytes]:
        return Application(
            launch,
            cwd=cwd,
            env=env,
            stdin=terminal,
            stdout=terminal,
            stderr=terminal,
            start_new_session=True,
            preexec_fn=_take_terminal,
        )

    # Notes every signal, whichever handler deals with it. A machine going down
    # tells the application too, which may quit before this process hears of it.
    heard, note = os.pipe()
    os.set_blocking(heard, False)
    os.set_blocking(note, False)
    signal.set_wakeup_fd(note, warn_on_full_buffer=False)
    message = None
    try:
        status = execute(
            plan,
            lambda: None,
            cwd=Path(spec["cwd"]),
            status_bar=False,
            spawn=spawn,
        )
    except click.ClickException as exc:
        status, message = exc.exit_code, exc.format_message()
    except click.exceptions.Exit as exc:
        status = exc.exit_code
    except Exception:
        traceback.print_exc()
        status = 1
    # `execute` has put the handlers back; a late signal must not lose the rest.
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: None)
    sys.stdout.flush()
    sys.stderr.flush()
    server.finish(status, message)
    server.join()
    listener.close()
    try:
        if server.ending_shown:
            sessions.discard_by_id(spec["session"])
        else:
            # Nobody saw how it ended, so the record stays to find its log by. One
            # that was attached to a terminal is still not one to restore.
            terminated = not server.attached_at_exit and _was_terminated(heard)
            sessions.mark_ended(spec["session"], terminated=terminated)
    finally:
        # Last, as a run without a socket is taken to go on if its record says so.
        socket_path.unlink(missing_ok=True)
    return status


def _was_terminated(heard: int) -> bool:
    """Whether this process was told to stop, waiting a moment to hear of it."""
    deadline = time.monotonic() + _SHUTDOWN_NOTICE_SECONDS
    while (left := deadline - time.monotonic()) > 0:
        ready, _, _ = select.select([heard], [], [], left)
        if ready and signal.SIGTERM in os.read(heard, 65536):
            return True
    return False


def main() -> int:
    return serve(json.load(sys.stdin))


if __name__ == "__main__":
    sys.exit(main())
