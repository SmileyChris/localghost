"""The supervisor: a real pseudo-terminal, socket, and application, no Docker."""

import errno
import hashlib
import io
import itertools
import json
import os
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import coverage
import pytest
from click.testing import CliRunner

from localghost import attach, processes, registry, runner, sessions, supervisor
from localghost import cli as cli_module
from localghost.cli import cli

# Reports what it can see of its terminal, echoes a line, and reports signals.
_APP = r"""
import os, select, signal, sys, time, fcntl, termios, struct
def report(signum, frame):
    # A print would fail inside the one that this may have interrupted.
    os.write(1, f"SIGNAL {signal.Signals(signum).name}\n".encode())
    if signum != signal.SIGWINCH:
        sys.exit(128 + signum)
for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGWINCH):
    signal.signal(signum, report)
size = struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))
os.close(os.open("/dev/tty", os.O_RDWR))
print("TTY", sys.stdout.isatty(), "SIZE", size[0], size[1], "CTTY ok", flush=True)
# Python sleeps through a signal that comes just before a wait without an end.
while not select.select([0], [], [], 0.1)[0]:
    pass
print("GOT", sys.stdin.readline().strip(), flush=True)
time.sleep(30)
"""

# Says which process it is, and ignores all that asks it to stop.
_STUBBORN = """
import os, signal, time
for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, signal.SIG_IGN)
print(os.getpid(), "READY", flush=True)
time.sleep(30)
"""


def _save_coverage() -> None:
    """`os._exit` skips what would save a forked child's coverage."""
    measuring = coverage.Coverage.current()
    if measuring is not None:
        measuring.stop()
        measuring.save()


def _stop_child(pid: int) -> None:
    """End it the way a run is really stopped, so it gets to save its coverage."""
    try:
        if os.waitpid(pid, os.WNOHANG)[0]:
            return
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if os.waitpid(pid, os.WNOHANG)[0]:
                return
            time.sleep(0.01)
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    except (ChildProcessError, ProcessLookupError):
        return


def _plan(tmp_path: Path, command=None) -> runner.RunPlan:
    return runner.RunPlan(
        "demo", "custom", command or (sys.executable, "-c", _APP), 1, "p", "",
        tmp_path,
    )  # fmt: skip


@pytest.fixture
def supervised(tmp_path, monkeypatch):
    """Fork a supervisor for a plan, with Docker and the port check stubbed."""
    children = []

    def start(
        plan=None, *, setup=lambda: None, teardown=lambda: None
    ) -> tuple[str, sessions.Session]:
        plan = plan or _plan(tmp_path)
        path = str(tmp_path / f"{len(children)}.sock")
        log = tmp_path / "demo.log"
        session = sessions.create(
            mode="host", name="demo", port=1, cwd=tmp_path, command=plan.command,
            log=log, pid=None, detached=False, socket=path,
        )  # fmt: skip
        spec = supervisor.spec_for(
            plan, session_id=session.id, cwd=tmp_path, socket_path=path, log=log,
            rows=24, cols=80,
        )  # fmt: skip
        spec = json.loads(json.dumps(spec))
        pid = os.fork()
        if pid == 0:
            status = 1
            try:
                os.setsid()
                monkeypatch.setattr(runner, "start_bridge", lambda plan: setup())
                monkeypatch.setattr(runner, "stop_bridge", lambda plan: teardown())
                monkeypatch.setattr(runner.ports, "port_available", lambda port: True)
                monkeypatch.setattr(runner.ports, "loopback_only", lambda *a: None)
                monkeypatch.setattr(runner.ports, "listeners", lambda *a: [])
                status = supervisor.serve(spec)
            finally:
                _save_coverage()
                os._exit(status)
        children.append(pid)
        session.pid = pid
        sessions.save(session)
        return path, session

    yield start
    for pid in children:
        _stop_child(pid)


class _Connection:
    def __init__(self, path: str, rows: int = 24, cols: int = 80) -> None:
        deadline = time.monotonic() + 10
        self.socket = socket.socket(socket.AF_UNIX)
        while True:
            try:
                self.socket.connect(path)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.01)
        self.reader = supervisor.FrameReader()
        self.output = b""
        self.exit = None
        self.refused = None
        self.send_hello(rows, cols)

    def send_hello(self, rows, cols, version=supervisor.PROTOCOL_VERSION) -> None:
        self.socket.sendall(
            supervisor.control(supervisor.HELLO, version=version, rows=rows, cols=cols)
        )

    def wait_for(self, wanted, timeout: float = 10) -> bytes:
        self.socket.settimeout(0.1)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if wanted(self):
                return self.output
            try:
                data = self.socket.recv(65536)
            except TimeoutError:
                continue
            if not data:
                break
            for kind, payload in self.reader.feed(data):
                if kind == supervisor.OUTPUT:
                    self.output += payload
                elif kind == supervisor.EXIT:
                    self.exit = json.loads(payload)
                elif kind == supervisor.REFUSED:
                    self.refused = json.loads(payload)
        assert wanted(self), self.output
        return self.output

    def wait_for_output(self, text: bytes) -> bytes:
        return self.wait_for(lambda c: text in c.output)

    def wait_for_exit(self) -> dict:
        self.wait_for(lambda c: c.exit is not None)
        self.socket.sendall(supervisor.control(supervisor.SHOWN))
        self.close()
        return self.exit

    def leave_the_end_unread(self) -> None:
        """Wait until it is there to be read, as one that is paused would."""

        def sent() -> bool:
            unread = self.socket.recv(65536, socket.MSG_PEEK)
            frames = supervisor.FrameReader().feed(unread)
            return any(kind == supervisor.EXIT for kind, _ in frames)

        self.socket.settimeout(10)
        _eventually(sent)

    def send_signal(self, name: str) -> None:
        self.socket.sendall(supervisor.control(supervisor.SIGNAL, signal=name))

    def close(self) -> None:
        self.socket.close()


def _eventually(check, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.02)
    assert check()


def test_the_application_gets_a_real_controlling_terminal(supervised) -> None:
    path, _ = supervised()
    client = _Connection(path, rows=29, cols=100)

    # Sized before the application starts, or by hello as it does.
    client.wait_for_output(b"CTTY ok")
    assert b"TTY True" in client.output


def test_input_reaches_the_application(supervised) -> None:
    path, _ = supervised()
    client = _Connection(path)
    client.wait_for_output(b"CTTY ok")

    client.socket.sendall(supervisor.frame(supervisor.INPUT, b"hello\n"))

    client.wait_for_output(b"GOT hello")


def test_a_paste_waits_for_an_application_that_is_not_reading(
    supervised, tmp_path
) -> None:
    """More than its terminal has room for held up everything else, such as its
    output and Ctrl+C."""
    pasted = b"".join(b"%06d " % number for number in range(20_000))
    app = (
        "import hashlib, os, sys, time, tty\n"
        "tty.setraw(0); print('READY', flush=True)\n"
        "while not os.path.exists(sys.argv[1]):\n"
        "    print('.', flush=True); time.sleep(0.01)\n"
        "got = b''\n"
        "while len(got) < int(sys.argv[2]): got += os.read(0, 65536)\n"
        "print(hashlib.sha256(got).hexdigest(), flush=True)"
    )
    enough = tmp_path / "enough"
    command = (sys.executable, "-c", app, str(enough), str(len(pasted)))
    path, _ = supervised(_plan(tmp_path, command))
    client = _Connection(path)
    client.wait_for_output(b"READY")

    client.socket.sendall(supervisor.frame(supervisor.INPUT, pasted))

    printed = client.output.count(b".")
    client.wait_for(lambda c: c.output.count(b".") > printed + 50)
    enough.touch()
    client.wait_for_output(hashlib.sha256(pasted).hexdigest().encode())


def test_resizing_reaches_the_application(supervised) -> None:
    path, _ = supervised()
    client = _Connection(path)
    client.wait_for_output(b"CTTY ok")

    client.socket.sendall(supervisor.control(supervisor.RESIZE, rows=10, cols=50))

    client.wait_for_output(b"SIGNAL SIGWINCH")


def test_a_stop_signals_the_application_and_reports_its_status(supervised) -> None:
    path, session = supervised()
    client = _Connection(path)
    client.wait_for_output(b"CTTY ok")

    client.send_signal("SIGINT")

    assert client.wait_for_exit()["status"] == 130
    assert b"SIGNAL SIGINT" in client.output
    _eventually(lambda: sessions.read(session.id) is None)


def test_leaving_keeps_the_application_and_marks_it_detached(
    supervised, tmp_path
) -> None:
    registry.record("demo", tmp_path, "custom", detached=False)
    path, session = supervised()
    first = _Connection(path)
    first.wait_for_output(b"CTTY ok")

    first.close()

    # The registry is the last to be told.
    _eventually(lambda: registry.entries()[0].detached)
    assert sessions.read(session.id).detached is True
    assert sessions.alive(session)

    second = _Connection(path)
    # What it missed is replayed, and input still works.
    second.wait_for_output(b"CTTY ok")
    _eventually(lambda: not registry.entries()[0].detached)
    assert sessions.read(session.id).detached is False
    second.socket.sendall(supervisor.frame(supervisor.INPUT, b"back\n"))
    second.wait_for_output(b"GOT back")


def test_output_goes_to_the_log_with_or_without_a_terminal(
    supervised, tmp_path
) -> None:
    path, session = supervised()
    client = _Connection(path)
    client.wait_for_output(b"CTTY ok")
    client.close()

    _eventually(lambda: b"CTTY ok" in (tmp_path / "demo.log").read_bytes())


def test_two_terminals_both_see_output_and_the_end(supervised) -> None:
    path, _ = supervised()
    first = _Connection(path)
    second = _Connection(path)
    first.wait_for_output(b"CTTY ok")
    second.wait_for_output(b"CTTY ok")

    second.send_signal("SIGTERM")

    assert first.wait_for_exit()["status"] == 128 + signal.SIGTERM
    assert second.wait_for_exit()["status"] == 128 + signal.SIGTERM


def test_a_different_protocol_version_is_refused(supervised) -> None:
    path, _ = supervised()
    good = _Connection(path)
    good.wait_for_output(b"CTTY ok")
    other = socket.socket(socket.AF_UNIX)
    other.connect(path)
    other.sendall(
        supervisor.control(supervisor.HELLO, version=0, rows=24, cols=80)
    )
    other.settimeout(5)

    kind, payload = supervisor.FrameReader().feed(other.recv(65536))[0]

    assert kind == supervisor.REFUSED
    assert "different version" in json.loads(payload)["message"]


def test_an_application_ending_unattended_leaves_its_record_and_log(
    supervised, tmp_path
) -> None:
    plan = _plan(
        tmp_path, (sys.executable, "-c", "import time; time.sleep(0.5); print('bye')")
    )
    path, session = supervised(plan)
    _Connection(path).close()

    def ended() -> bool:
        record = sessions.read(session.id)
        return record is not None and record.pid is None

    _eventually(ended)
    assert not sessions.alive(sessions.read(session.id))
    assert b"bye" in (tmp_path / "demo.log").read_bytes()


@pytest.mark.parametrize("then", ["closed", "closed on macOS", "still paused"])
def test_an_end_that_no_terminal_showed_leaves_the_record_and_log(
    supervised, tmp_path, monkeypatch, then
) -> None:
    """A socket holds a good deal, so one that is paused can have been sent all
    of it and show none. `sessions logs` then found nothing to say why it ended."""
    monkeypatch.setattr(supervisor, "_FLUSH_SECONDS", 0.5)
    path, session = supervised(_plan(tmp_path, (sys.executable, "-c", "print('why')")))
    client = _Connection(path)
    client.leave_the_end_unread()

    if then == "closed on macOS":
        # Which doesn't say that anything was left unread.
        client.wait_for(lambda c: c.exit is not None)
    if then != "still paused":
        client.close()

    _eventually(lambda: not sessions.alive(session))
    logs = CliRunner().invoke(cli, ["sessions", "logs", "demo"])
    assert logs.exit_code == 0, logs.output
    assert logs.output == "why\n"


def test_one_terminal_that_showed_the_end_is_enough(supervised, monkeypatch) -> None:
    # Nothing here waits as long as this for the terminal that is paused.
    monkeypatch.setattr(supervisor, "_FLUSH_SECONDS", 60)
    path, session = supervised()
    paused = _Connection(path)
    reading = _Connection(path)
    paused.wait_for_output(b"CTTY ok")

    reading.send_signal("SIGINT")
    reading.wait_for_exit()

    _eventually(lambda: not sessions.alive(session))
    assert sessions.read(session.id) is None


def test_keys_typed_as_a_run_ends_are_not_taken_for_leaving(
    supervised, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(supervisor, "_FLUSH_SECONDS", 60)
    path, session = supervised(_plan(tmp_path, (sys.executable, "-c", "print('why')")))
    client = _Connection(path)
    client.leave_the_end_unread()

    client.socket.sendall(supervisor.frame(supervisor.INPUT, b"too late"))
    client.wait_for_exit()

    _eventually(lambda: not sessions.alive(session))
    assert sessions.read(session.id) is None


def test_a_run_is_over_before_its_route_is_removed(supervised, tmp_path) -> None:
    """Until then it could be joined, and was said to be still running."""
    removed = tmp_path / "removed"
    path, session = supervised(
        _plan(tmp_path, (sys.executable, "-c", "print('bye')")),
        teardown=lambda: _eventually(removed.exists),
    )
    client = _Connection(path)
    client.wait_for_output(b"bye")

    _eventually(lambda: not attach._still_going(session), timeout=3)

    assert client.exit is None
    removed.touch()
    assert client.wait_for_exit()["status"] == 0


def test_a_run_is_over_once_its_application_is_force_quit(
    supervised, tmp_path, quick_to_insist
) -> None:
    """The wait for the application had been given up, so its end went unheard."""
    removed = tmp_path / "removed"
    path, session = supervised(
        _plan(tmp_path, (sys.executable, "-c", _STUBBORN)),
        teardown=lambda: _eventually(removed.exists),
    )
    client = _Connection(path)
    client.wait_for_output(b"READY")

    client.send_signal("SIGINT")
    time.sleep(0.2)
    assert attach._still_going(session)
    client.send_signal("SIGINT")

    _eventually(lambda: not attach._still_going(session), timeout=3)

    assert client.exit is None
    removed.touch()
    assert client.wait_for_exit()["status"] == 128 + signal.SIGINT


def test_its_record_is_settled_before_its_socket_goes(supervised, tmp_path) -> None:
    """Between the two, a run that was over looked like one that goes on."""
    path, session = supervised(_plan(tmp_path, (sys.executable, "-c", "print('bye')")))
    _Connection(path).close()

    _eventually(lambda: not os.path.exists(path))

    assert sessions.read(session.id).pid is None


def _hold_up(client: _Connection, log: Path) -> None:
    """Press Ctrl+S, and wait until nothing more is printed."""
    client.socket.sendall(supervisor.frame(supervisor.INPUT, b"\x13"))
    before = None
    while before != (now := log.stat().st_size):
        before = now
        time.sleep(0.3)


@pytest.mark.parametrize("ending", ["asked to", "by itself"])
def test_ctrl_s_does_not_hold_up_the_end_of_a_run(
    supervised, tmp_path, ending
) -> None:
    """What is said about removing the route goes to the application's terminal."""
    enough = tmp_path / "enough"
    app = (
        "import os, sys, time; print('READY', flush=True)\n"
        "while not os.path.exists(sys.argv[1]): time.sleep(0.01)"
    )
    path, session = supervised(
        _plan(tmp_path, (sys.executable, "-c", app, str(enough))),
        teardown=lambda: os.write(1, b"Removed\n"),
    )
    client = _Connection(path)
    # The end of the line comes on its own. Ctrl+S before that would hold up the
    # application too, in its print, as it should.
    client.wait_for_output(b"READY\r\n")
    _hold_up(client, tmp_path / "demo.log")

    if ending == "asked to":
        client.send_signal("SIGINT")
    else:
        enough.touch()

    client.wait_for_exit()


def test_ctrl_s_does_not_hold_up_ctrl_c_before_the_application_starts(
    supervised, tmp_path
) -> None:
    def say_what_docker_does() -> None:
        while True:
            os.write(1, b"Pulling\n")
            time.sleep(0.01)

    path, _ = supervised(
        setup=say_what_docker_does, teardown=lambda: os.write(1, b"Removed\n")
    )
    client = _Connection(path)
    client.wait_for_output(b"Pulling\r\n")
    _hold_up(client, tmp_path / "demo.log")

    client.send_signal("SIGINT")

    assert client.wait_for_exit()["status"] == 128 + signal.SIGINT


def test_ctrl_s_does_not_outlast_the_terminal_it_was_pressed_in(
    supervised, tmp_path
) -> None:
    """The application stopped at the next thing it printed, with nobody there
    to press Ctrl+Q."""
    app = "import time\nwhile True: print('.', flush=True); time.sleep(0.01)"
    path, session = supervised(_plan(tmp_path, (sys.executable, "-c", app)))
    log = tmp_path / "demo.log"
    client = _Connection(path)
    client.wait_for_output(b".")
    _hold_up(client, log)
    held = log.stat().st_size

    client.close()

    _eventually(lambda: log.stat().st_size > held + 100)


@pytest.mark.parametrize("told", [False, True])
def test_only_one_that_was_told_to_stop_can_be_restored(
    supervised, tmp_path, monkeypatch, told
) -> None:
    # Told or not, it exits cleanly, as many servers do. The process that owns it
    # hears of the shutdown only afterwards, while taking the bridge down.
    path, session = supervised(
        _plan(tmp_path, (sys.executable, "-c", "print('bye')")),
        teardown=lambda: told and os.kill(os.getpid(), signal.SIGTERM),
    )
    _Connection(path).close()

    _eventually(lambda: sessions.read(session.id).pid is None)
    monkeypatch.setattr(processes, "boot_id", lambda: "the next boot")

    assert [item.name for item in sessions.restorable()] == ["demo"] * told


def test_one_still_attached_when_it_was_told_to_stop_is_not_restored(
    supervised, monkeypatch
) -> None:
    """Its record is only kept because the terminal never showed the end."""
    monkeypatch.setattr(supervisor, "_FLUSH_SECONDS", 0.1)
    path, session = supervised()
    paused = _Connection(path)
    paused.wait_for_output(b"CTTY ok")

    os.kill(session.pid, signal.SIGTERM)

    _eventually(lambda: not sessions.alive(session))
    assert sessions.read(session.id) is not None
    monkeypatch.setattr(processes, "boot_id", lambda: "the next boot")
    assert sessions.restorable() == []


def test_a_start_failure_reaches_the_terminal_as_a_message(
    supervised, tmp_path
) -> None:
    path, _ = supervised(_plan(tmp_path, ("/no/such/program",)))
    client = _Connection(path)

    ended = client.wait_for_exit()

    assert ended["status"] == 1
    assert "could not start application command" in ended["message"]


def test_stop_ends_a_supervised_run_through_its_process(supervised) -> None:
    path, session = supervised()
    client = _Connection(path)
    client.wait_for_output(b"CTTY ok")
    client.close()
    _eventually(lambda: sessions.read(session.id).detached)

    stopping = sessions.read(session.id)
    pid = stopping.pid
    deadline = time.monotonic() + 15
    os.kill(pid, signal.SIGTERM)
    while time.monotonic() < deadline:
        if os.waitpid(pid, os.WNOHANG)[0]:
            break
        time.sleep(0.02)
    else:
        pytest.fail("the supervisor did not exit on SIGTERM")


def test_stop_signals_a_supervised_pid_not_its_group(tmp_path, monkeypatch) -> None:
    session = sessions.create(
        mode="host", name="demo", port=1, cwd=tmp_path, command=(), log=None,
        pid=4321, detached=True, socket="/nowhere",
    )  # fmt: skip
    killed = []
    monkeypatch.setattr(sessions.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(sessions.os, "killpg", lambda pid, sig: pytest.fail("group"))
    monkeypatch.setattr(sessions, "alive", lambda item: not killed)

    sessions.stop(session)

    assert killed == [4321]


@pytest.fixture
def quick_to_insist(monkeypatch) -> None:
    """`stop` asks a second time after a second, and every repeat force-quits."""
    monkeypatch.setattr(sessions, "_STOP_GRACE_SECONDS", 1)
    monkeypatch.setattr(runner, "_FORCE_QUIT_DELAY", 0)


def test_stop_force_quits_an_application_that_ignores_it(
    supervised, tmp_path, quick_to_insist
) -> None:
    """Only the process that owns it was killed, so it went on with its port
    taken and no record of it left."""
    path, session = supervised(_plan(tmp_path, (sys.executable, "-c", _STUBBORN)))
    application = int(_Connection(path).wait_for_output(b"READY").split()[0])

    sessions.stop(session)

    _eventually(
        lambda: processes.exited(application) or not processes.identity(application)
    )
    assert sessions.sessions() == []


def test_stop_removes_a_route_that_the_run_gave_up_on(
    supervised, tmp_path, monkeypatch, quick_to_insist
) -> None:
    """Being asked again can also find a run waiting for Docker to remove it."""
    removed = []
    monkeypatch.setattr(
        sessions, "_take_bridge_down", lambda item: removed.append(item.bridge_project)
    )
    path, session = supervised(teardown=lambda: time.sleep(30))
    session.bridge_project = "localghost-demo"
    sessions.save(session)
    _Connection(path).wait_for_output(b"CTTY ok")

    sessions.stop(session)

    ended = os.waitstatus_to_exitcode(os.waitpid(session.pid, 0)[1])
    assert ended == 128 + signal.SIGTERM, "by itself, not killed"
    assert removed == ["localghost-demo"]
    assert sessions.sessions() == []


def test_marking_a_removed_record_does_not_bring_it_back(tmp_path) -> None:
    session = sessions.create(
        mode="host", name="demo", port=1, cwd=tmp_path, command=(), log=None, pid=1
    )
    sessions.discard_by_id(session.id)

    sessions.mark_detached(session.id, True)

    assert sessions.sessions() == []


def test_cleaning_a_dead_supervisors_record_removes_its_socket(tmp_path) -> None:
    left_behind = tmp_path / "left.sock"
    left_behind.touch()
    sessions.create(
        mode="host", name="demo", port=1, cwd=tmp_path, command=(), log=None,
        pid=None, socket=str(left_behind),
    )  # fmt: skip

    assert sessions.clean("demo") == 1

    assert not left_behind.exists()


def test_rotating_keeps_the_previous_log(tmp_path) -> None:
    log = tmp_path / "demo.log"
    log.write_text("crash")

    supervisor.rotate_log(log)

    assert not log.exists()
    assert (tmp_path / "demo.log.1").read_text() == "crash"


def test_frames_survive_arbitrary_chunking() -> None:
    data = supervisor.frame(supervisor.OUTPUT, b"abc") + supervisor.frame(
        supervisor.INPUT, b"de"
    )
    reader = supervisor.FrameReader()

    frames = [item for byte in data for item in reader.feed(bytes([byte]))]

    assert frames == [(supervisor.OUTPUT, b"abc"), (supervisor.INPUT, b"de")]


def test_an_oversized_frame_is_rejected() -> None:
    reader = supervisor.FrameReader()

    with pytest.raises(ValueError):
        reader.feed(supervisor._HEADER.pack(b"o", 1 << 30))


def test_a_plan_survives_the_trip_to_the_supervisor(tmp_path) -> None:
    plan = _plan(tmp_path, ("a", "b"))
    spec = supervisor.spec_for(
        plan, session_id="x", cwd=tmp_path, socket_path="s", log=tmp_path / "l",
        rows=1, cols=1,
    )  # fmt: skip

    assert supervisor.plan_from(json.loads(json.dumps(spec))["plan"]) == plan


def test_runs_without_a_terminal_stay_in_process() -> None:
    assert attach.supervised_run_available() is False


def test_the_legacy_setting_keeps_runs_in_process(monkeypatch) -> None:
    monkeypatch.setattr(attach, "detach_key_available", lambda: True)
    assert attach.supervised_run_available() is True

    monkeypatch.setenv("LOCALGHOST_LEGACY_RUN", "1")

    assert attach.supervised_run_available() is False


def test_attach_refuses_a_compose_project(tmp_path, monkeypatch) -> None:
    sessions.create(
        mode="compose", name="demo", port=0, cwd=tmp_path, command=(), log=None,
        pid=None, project="demo",
    )  # fmt: skip
    monkeypatch.setattr("localghost.cli.session_alive", lambda item: True)
    monkeypatch.setattr(sessions, "alive", lambda item: True)

    result = CliRunner().invoke(cli, ["sessions", "attach", "demo"])

    assert result.exit_code != 0
    assert "Compose project" in result.output


def test_attach_refuses_without_a_terminal(tmp_path, monkeypatch) -> None:
    sessions.create(
        mode="host", name="demo", port=1, cwd=tmp_path, command=(), log=None,
        pid=os.getpid(),
    )  # fmt: skip

    result = CliRunner().invoke(cli, ["sessions", "attach", "demo"])

    assert result.exit_code != 0
    assert "needs a terminal" in result.output


def test_run_on_a_fixed_port_held_by_its_own_session_is_not_a_conflict(
    tmp_path, monkeypatch
) -> None:
    (tmp_path / ".localghost.toml").write_text(
        '[run]\nname = "demo"\nport = 4567\ncommand = ["serve"]\n'
    )
    sessions.create(
        mode="host", name="demo", port=4567, cwd=tmp_path, command=("serve",),
        log=None, pid=os.getpid(),
    )  # fmt: skip
    monkeypatch.setattr(runner.ports, "port_available", lambda port: False)

    result = CliRunner().invoke(cli, ["run", "-C", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "already running" in result.output


def test_a_port_held_by_something_else_is_still_a_conflict(
    tmp_path, monkeypatch
) -> None:
    (tmp_path / ".localghost.toml").write_text(
        '[run]\nname = "demo"\nport = 4567\ncommand = ["serve"]\n'
    )
    monkeypatch.setattr(runner.ports, "port_available", lambda port: False)

    result = CliRunner().invoke(cli, ["run", "-C", str(tmp_path)])

    assert result.exit_code != 0
    assert "already running" not in result.output


def test_detaching_offers_plain_run_where_it_would_attach(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    registry.record("demo", tmp_path, "html", detached=True)

    cli_module._report_detached("demo", attachable=True)

    output = capsys.readouterr().out
    assert "Bring it back: localghost run, or from anywhere" in output
    assert "sessions attach demo" in output


def test_a_terminal_detached_without_asking_is_told_why_first(capsys) -> None:
    cli_module._finish_attached("demo", attach.Outcome(None, "It fell behind."))

    output = capsys.readouterr().out
    assert output.startswith("It fell behind.\nDetached from demo; it's still running")


def test_detaching_offers_only_attach_after_explicit_flags(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.chdir(tmp_path)
    registry.record(
        "demo", tmp_path, "custom", detached=True,
        flags=registry.RunFlags(port=4567, command=("serve",)),
    )  # fmt: skip

    cli_module._report_detached("demo", attachable=True)

    output = capsys.readouterr().out
    assert "Bring it back: localghost sessions attach demo" in output


def test_detaching_offers_only_attach_from_another_directory(
    tmp_path, monkeypatch, capsys
) -> None:
    project = tmp_path / "demo"
    project.mkdir()
    monkeypatch.chdir(tmp_path)
    registry.record("demo", project, "html", detached=True)

    cli_module._report_detached("demo", attachable=True)

    output = capsys.readouterr().out
    assert "Bring it back: localghost sessions attach demo" in output


@pytest.mark.parametrize("args", [[], ["--detach"]])
def test_only_a_plain_run_attaches_to_a_project_running_in_the_background(
    tmp_path, monkeypatch, args
) -> None:
    project = tmp_path / "blog"
    project.mkdir()
    (project / "index.html").write_text("hi")
    monkeypatch.chdir(project)
    session = sessions.create(
        mode="host", name="blog", port=4567, cwd=project, command=("serve",),
        log=None, pid=os.getpid(), detached=True, socket="/nowhere",
    )  # fmt: skip
    monkeypatch.setattr(cli_module, "supervised_run_available", lambda: True)
    attached = []
    monkeypatch.setattr(cli_module, "_attach_session", attached.append)

    result = CliRunner().invoke(cli, ["run", *args])

    assert result.exit_code == 0, result.output
    assert [item.id for item in attached] == ([] if args else [session.id])
    assert ("already running" in result.output) is bool(args)


def test_logs_keep_colour_but_not_cursor_movement() -> None:
    from localghost.cli import _readable_log

    raw = "\x1b[2J\x1b[H\x1b[32mgreen\x1b[0m\r\n\x1b[?25lnext\x1b]0;title\x07\n"

    assert _readable_log(raw) == "\x1b[32mgreen\x1b[0m\nnext\n"


@pytest.fixture
def server(tmp_path):
    """A server that nothing is driving, so each path can be taken directly."""
    master, terminal = os.openpty()
    listener = socket.socket(socket.AF_UNIX)
    built = supervisor._Server(
        master, terminal, listener, tmp_path / "demo.log", "id", "demo"
    )
    yield built
    listener.close()
    os.close(master)
    os.close(terminal)


def _client_of(server) -> tuple[socket.socket, supervisor._Client]:
    theirs, ours = socket.socketpair()
    ours.setblocking(False)
    client = supervisor._Client(ours)
    server._clients[ours] = client
    return theirs, client


def test_losing_the_server_thread_is_logged_and_ends_the_run(
    server, tmp_path, monkeypatch
) -> None:
    def broken() -> None:
        raise RuntimeError("the server broke")

    killed = []
    monkeypatch.setattr(server, "_loop", broken)
    monkeypatch.setattr(supervisor.os, "kill", lambda pid, sig: killed.append(sig))

    server.start()
    server.join()

    assert killed == [signal.SIGTERM]
    assert b"the server broke" in (tmp_path / "demo.log").read_bytes()


def test_the_log_rotates_at_its_limit(server, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(supervisor, "_LOG_LIMIT", 4)

    server._write_log(b"first")
    server._write_log(b"x")

    assert (tmp_path / "demo.log.1").read_bytes() == b"first"
    assert (tmp_path / "demo.log").read_bytes() == b"x"


def _full(*_args) -> None:
    raise OSError(28, "No space left on device")


def test_a_full_disk_costs_the_log_and_not_the_run(server, monkeypatch) -> None:
    """The write failed in the only thread that reads the application's output,
    so the application froze once the terminal's buffer was full."""
    monkeypatch.setattr(server, "_log", SimpleNamespace(write=_full))

    server._write_log(b"lost")


def test_a_log_that_cannot_be_rotated_is_still_written(
    server, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(supervisor, "_LOG_LIMIT", 4)
    monkeypatch.setattr(supervisor, "rotate_log", _full)

    server._write_log(b"first")
    server._write_log(b" second")

    assert (tmp_path / "demo.log").read_bytes() == b"first second"


def test_leaving_outlives_a_record_that_cannot_be_written(
    server, tmp_path, monkeypatch
) -> None:
    """Failing to note that nobody was attached ended the run just left."""
    session = sessions.create(
        mode="host", name="demo", port=1, cwd=tmp_path, command=(), log=None,
        pid=1, detached=False,
    )  # fmt: skip
    server._session_id = session.id
    theirs, client = _client_of(server)
    monkeypatch.setattr(sessions, "_write", _full)

    server._drop(client)

    assert client.connection not in server._clients
    theirs.close()


def test_a_client_too_far_behind_is_dropped_not_waited_for(
    server, monkeypatch
) -> None:
    monkeypatch.setattr(supervisor, "_CLIENT_BACKLOG", 8)
    theirs, client = _client_of(server)
    # Nothing reads it, and it can't take any more.
    client.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1)
    while True:
        try:
            client.connection.send(b"x" * 65536)
        except BlockingIOError:
            break

    server._send(client, b"y" * 64)

    assert client.connection not in server._clients
    theirs.close()


def test_a_client_leaving_as_the_application_prints_does_not_end_the_run(
    server, tmp_path
) -> None:
    """Sending it the output found it gone, and reading from it next failed, so
    about every other time an application that prints a lot was stopped by leaving."""
    server._listener.bind(str(tmp_path / "demo.sock"))
    server._listener.listen()
    server._master, application = pipe = os.pipe()
    os.write(application, b"working")
    theirs, client = _client_of(server)
    theirs.close()
    server.finish(0, None)

    server._loop()

    assert (tmp_path / "demo.log").read_bytes() == b"working"
    assert client.connection not in server._clients
    for descriptor in pipe:
        os.close(descriptor)


def test_what_is_typed_before_leaving_arrives_even_as_the_application_prints(
    server, tmp_path
) -> None:
    """Sending it the output found it gone, so what it had sent was never read."""
    server._listener.bind(str(tmp_path / "demo.sock"))
    server._listener.listen()
    os.write(server._terminal, b"working")
    theirs, client = _client_of(server)
    theirs.sendall(supervisor.frame(supervisor.INPUT, b"yes\n"))
    theirs.close()
    server.finish(0, None)

    server._loop()

    assert select.select([server._terminal], [], [], 0)[0]
    assert os.read(server._terminal, 100) == b"yes\n"


def test_what_an_application_leaves_behind_does_not_hold_up_the_end(
    server, monkeypatch
) -> None:
    """It printed without a pause, and the end was only told after one. Until
    then no key got a terminal away."""
    os.write(server._terminal, b"still printing")
    monkeypatch.setattr(server, "_read_application", lambda: None)
    server.application_ended()
    server.finish(0, None)
    ending = threading.Thread(target=server._loop, daemon=True)

    ending.start()
    ending.join(5)

    assert not ending.is_alive()


def test_the_last_output_is_not_given_up_on_for_a_slow_disk(
    server, tmp_path, monkeypatch
) -> None:
    """The log is written in between, and here that takes a second each time."""
    clock = itertools.count()
    monkeypatch.setattr(supervisor, "time", SimpleNamespace(monotonic=clock.__next__))
    monkeypatch.setattr(supervisor, "_READ_BYTES", 100)
    os.write(server._terminal, b"x" * 2000 + b"the end")
    server.application_ended()
    server.finish(0, None)

    server._loop()

    assert (tmp_path / "demo.log").read_bytes().endswith(b"the end")


def test_a_full_socket_keeps_output_for_later(server) -> None:
    theirs, client = _client_of(server)
    while True:
        try:
            client.connection.send(b"x" * 65536)
        except BlockingIOError:
            break

    server._send(client, b"later")

    assert bytes(client.backlog) == b"later"
    theirs.close()


def test_a_client_that_misses_some_of_the_output_is_dropped(server) -> None:
    """It says then that it was detached, where a gap would go unnoticed."""

    class OutOfMemory(socket.socket):
        def send(self, *_: object) -> int:
            raise OSError(errno.ENOBUFS, "No buffer space available")

    theirs, ours = socket.socketpair()
    connection = OutOfMemory(fileno=ours.detach())
    server._clients[connection] = client = supervisor._Client(connection)

    server._send(client, b"output")

    assert connection not in server._clients
    assert theirs.recv(1) == b""
    theirs.close()


def test_a_client_sending_nonsense_is_dropped(server) -> None:
    theirs, client = _client_of(server)
    theirs.sendall(supervisor._HEADER.pack(b"o", 1 << 30))
    _eventually(lambda: select.select([client.connection], [], [], 0)[0])

    server._read_client(client.connection)

    assert client.connection not in server._clients
    theirs.close()


def test_the_last_client_leaving_marks_the_run_detached(server, tmp_path) -> None:
    session = sessions.create(
        mode="host", name="demo", port=1, cwd=tmp_path, command=(), log=None,
        pid=1, detached=False,
    )  # fmt: skip
    server._session_id = session.id
    first, one = _client_of(server)
    second, other = _client_of(server)

    server._drop(one)
    assert sessions.read(session.id).detached is False
    server._drop(other)

    assert sessions.read(session.id).detached is True
    first.close()
    second.close()


def test_leaving_as_the_run_ends_is_not_detaching(server, tmp_path) -> None:
    session = sessions.create(
        mode="host", name="demo", port=1, cwd=tmp_path, command=(), log=None,
        pid=1, detached=False,
    )  # fmt: skip
    server._session_id = session.id
    theirs, client = _client_of(server)
    server.finish(0, None)

    server._drop(client)

    assert sessions.read(session.id).detached is False
    theirs.close()


def test_replay_starts_at_a_clean_line_once_it_has_been_cut(server) -> None:
    server._replay = bytearray(
        b"partial\x1b[3" + b"\n" + b"x" * supervisor._REPLAY_BYTES
    )

    assert server._replayable().startswith(b"xxx")


def test_the_replay_is_whole_until_then(server) -> None:
    server._replay = bytearray(b"line one\nline two")

    assert server._replayable() == b"line one\nline two"


def test_saying_goodbye_flushes_what_a_slow_client_is_owed(
    server, monkeypatch
) -> None:
    # It never hangs up, so this is waited out.
    monkeypatch.setattr(supervisor, "_FLUSH_SECONDS", 0.1)
    theirs, client = _client_of(server)
    client.backlog += b"owed"
    server.finish(5, "why")

    server._say_goodbye()

    assert server.attached_at_exit is True
    received = theirs.recv(65536)
    assert received.startswith(b"owed")
    frames = supervisor.FrameReader().feed(received[len(b"owed") :])
    assert frames[-1][0] == supervisor.EXIT
    assert json.loads(frames[-1][1]) == {"status": 5, "message": "why"}
    theirs.close()


@pytest.mark.parametrize("greeted", [True, False])
def test_the_status_alone_is_not_the_whole_end(server, greeted) -> None:
    """One that connected too late to be sent any output only hears that."""
    theirs, client = _client_of(server)
    client.greeted = greeted
    server.finish(0, None)
    goodbye = threading.Thread(target=server._say_goodbye)
    goodbye.start()

    assert supervisor.FrameReader().feed(theirs.recv(65536))[0][0] == supervisor.EXIT
    theirs.sendall(supervisor.control(supervisor.SHOWN))
    theirs.close()

    goodbye.join(10)
    assert server.ending_shown is greeted


def test_main_reads_its_spec_from_stdin(monkeypatch) -> None:
    served = []
    monkeypatch.setattr(supervisor, "serve", lambda spec: served.append(spec) or 4)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"plan": {}}'))

    assert supervisor.main() == 4
    assert served == [{"plan": {}}]


def test_a_socket_it_cannot_make_is_said_in_a_line(tmp_path) -> None:
    path = tmp_path / ("deep" * 30) / "demo.sock"
    spec = supervisor.spec_for(
        _plan(tmp_path), session_id="1", cwd=tmp_path, socket_path=str(path),
        log=tmp_path / "log", rows=24, cols=80,
    )  # fmt: skip

    result = subprocess.run(
        [sys.executable, "-m", "localghost.supervisor"],
        input=json.dumps(spec), capture_output=True, text=True,
    )  # fmt: skip

    assert result.returncode == 1
    assert result.stderr == ""
    assert result.stdout == (
        f"localghost: could not listen on {path}: AF_UNIX path too long\n"
    )


def test_an_unreadable_record_is_left_alone(tmp_path) -> None:
    sessions.state_dir().mkdir(parents=True, exist_ok=True)
    (sessions.state_dir() / "bad.json").write_text("not json")

    sessions.mark_detached("bad", True)
    sessions.mark_ended("bad")

    assert (sessions.state_dir() / "bad.json").read_text() == "not json"


def test_a_socket_prefers_the_runtime_directory(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("LOCALGHOST_STATE_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    path = Path(sessions.socket_path_for("demo"))

    assert path.parent == tmp_path / "localghost"
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_an_explicit_state_directory_keeps_the_socket_with_it(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))

    assert Path(sessions.socket_path_for("demo")).parent == tmp_path / "sessions"


def test_a_shutdown_heard_of_after_the_application_quit_still_counts(
    monkeypatch,
) -> None:
    heard, note = os.pipe()
    timer = threading.Timer(0.1, os.write, (note, bytes([signal.SIGTERM])))
    os.write(note, bytes([signal.SIGCHLD]))
    timer.start()
    assert supervisor._was_terminated(heard)

    monkeypatch.setattr(supervisor, "_SHUTDOWN_NOTICE_SECONDS", 0.05)
    os.write(note, bytes([signal.SIGCHLD]))
    assert not supervisor._was_terminated(heard)
    os.close(heard)
    os.close(note)
