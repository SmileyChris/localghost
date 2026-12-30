"""Behaviour of `localghost sessions` and the session store it drives."""

import json
import os
import subprocess
import threading
from pathlib import Path
from subprocess import CompletedProcess

import click
import pytest
from click.testing import CliRunner

from localghost import registry, runner
from localghost import sessions as session_store
from localghost.cli import cli
from localghost.runner import RunPlan
from localghost.sessions import Session, clean, create, find, sessions, stop


def _session(tmp_path: Path, **overrides) -> Session:
    values = {
        "mode": "host",
        "name": "demo",
        "port": 8080,
        "cwd": tmp_path,
        "command": ("server",),
        "log": tmp_path / "demo.log",
        "pid": None,
    }
    values.update(overrides)
    return create(**values)


def test_sessions_list_reports_no_sessions() -> None:
    result = CliRunner().invoke(cli, ["sessions", "list"])

    assert result.exit_code == 0, result.output
    assert "Nothing remembered yet" in result.output


def test_bare_sessions_lists_sessions(tmp_path) -> None:
    _session(tmp_path, pid=os.getpid())

    result = CliRunner().invoke(cli, ["sessions"])

    assert result.exit_code == 0, result.output
    assert "demo.localhost" in result.output
    assert "running" in result.output


def test_sessions_list_marks_a_dead_session_stopped(tmp_path) -> None:
    registry.record("demo", tmp_path, "django")
    _session(tmp_path, pid=None)

    result = CliRunner().invoke(cli, ["sessions", "list"])

    assert result.exit_code == 0, result.output
    assert "stopped" in result.output


@pytest.mark.parametrize("command", [["sessions", "list"], ["status"]])
def test_json_leaves_out_the_bridge_definition(tmp_path, monkeypatch, command) -> None:
    monkeypatch.setattr("localghost.cli.proxy_is_running", lambda: False)
    _session(tmp_path, pid=os.getpid(), bridge_yaml="services: {}\n")

    result = CliRunner().invoke(cli, [*command, "--json"])

    assert result.exit_code == 0, result.output
    assert "bridge_yaml" not in result.output
    assert '"session": {' in result.output


def _unwritable(session: Session) -> Path:
    """Stands in for a folder without write permission, which root ignores."""
    lock = session_store.state_dir() / f"{session.id}.lock"
    lock.mkdir()
    return lock


@pytest.mark.parametrize("command", [["sessions", "list"], ["status"]])
def test_listing_outlives_records_that_cannot_be_written(
    tmp_path, monkeypatch, command
) -> None:
    monkeypatch.setattr("localghost.cli.proxy_is_running", lambda: False)
    monkeypatch.setattr(session_store.processes, "boot_id", lambda: "this boot")
    registry.record("demo", tmp_path, "django")
    lock = _unwritable(_session(tmp_path, pid=None))

    result = CliRunner().invoke(cli, command)

    assert result.exit_code == 0, result.output
    assert "demo" in result.stdout
    assert f"Could not update session records: [Errno 21] Is a directory: '{lock}'" in (
        result.stderr
    )


def test_a_command_names_the_state_file_it_could_not_write(tmp_path) -> None:
    lock = _unwritable(_session(tmp_path, pid=None))

    result = CliRunner().invoke(cli, ["sessions", "stop", "demo"])

    assert result.exit_code == 1
    assert f"Error: [Errno 21] Is a directory: '{lock}'" in result.output


def test_stopping_all_carries_on_past_a_record_it_cannot_remove(tmp_path) -> None:
    lock = _unwritable(_session(tmp_path, pid=None))
    _session(tmp_path, name="other", pid=None)

    result = CliRunner().invoke(cli, ["sessions", "stop", "--all"])

    assert result.exit_code == 1
    assert str(lock) in result.output
    assert [item.name for item in sessions()] == ["demo"]


def test_sessions_list_json_is_machine_readable(tmp_path) -> None:
    session = _session(tmp_path, pid=os.getpid())

    result = CliRunner().invoke(cli, ["sessions", "list", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [item["name"] for item in payload] == ["demo"]
    assert payload[0]["state"] == "running"
    assert payload[0]["session"]["id"] == session.id


def test_sessions_logs_rejects_an_unknown_session() -> None:
    result = CliRunner().invoke(cli, ["sessions", "logs", "nope"])

    assert result.exit_code != 0
    assert "no logged project 'nope'" in result.output
    assert "localghost sessions" in result.output


def test_sessions_logs_prints_the_log(tmp_path) -> None:
    log = tmp_path / "demo.log"
    log.write_text("first line\n")
    session = _session(tmp_path, log=log)

    result = CliRunner().invoke(cli, ["sessions", "logs", session.id])

    assert result.exit_code == 0, result.output
    assert "first line" in result.output


def test_sessions_logs_reports_a_missing_log(tmp_path) -> None:
    session = _session(tmp_path, log=tmp_path / "absent.log")

    result = CliRunner().invoke(cli, ["sessions", "logs", session.id])

    assert result.exit_code == 0, result.output
    assert "has no log yet" in result.output


def test_sessions_logs_reports_a_record_without_a_log(tmp_path) -> None:
    session = _session(tmp_path, log=None)

    result = CliRunner().invoke(cli, ["sessions", "logs", session.id])

    assert result.exit_code == 0, result.output
    assert "has no log yet" in result.output


def test_sessions_logs_reports_a_log_it_cannot_read(tmp_path) -> None:
    session = _session(tmp_path, log=tmp_path)

    result = CliRunner().invoke(cli, ["sessions", "logs", session.id])

    assert result.exit_code == 1
    assert "could not read the log of demo" in result.output


def test_sessions_logs_defers_to_compose_for_compose_sessions(
    tmp_path, monkeypatch
) -> None:
    session = _session(tmp_path, mode="compose", project="blog")
    calls = []
    monkeypatch.setattr(
        "localghost.cli.subprocess.run",
        lambda command, **kwargs: calls.append((command, kwargs))
        or CompletedProcess(command, 0),
    )

    result = CliRunner().invoke(cli, ["sessions", "logs", session.id, "-f"])

    assert result.exit_code == 0, result.output
    assert calls[0][0] == [
        "docker",
        "compose",
        "--project-name",
        "blog",
        "logs",
        "--follow",
    ]
    assert calls[0][1]["cwd"] == str(tmp_path)


def test_manage_group_and_attach_command_are_gone() -> None:
    for arguments in (
        ["manage"],
        ["manage", "list"],
    ):
        result = CliRunner().invoke(cli, arguments)

        assert result.exit_code != 0, arguments
        assert "no such command" in result.output.lower()


@pytest.mark.parametrize("arguments", [[], ["one", "--all"]])
def test_sessions_stop_requires_names_or_all(arguments) -> None:
    result = CliRunner().invoke(cli, ["sessions", "stop", *arguments])

    assert result.exit_code != 0
    assert "give project names, session IDs, or --all" in result.output


def test_sessions_stop_reports_no_match() -> None:
    result = CliRunner().invoke(cli, ["sessions", "stop", "missing"])

    assert result.exit_code != 0
    assert "no running project 'missing'" in result.output


def test_sessions_stop_suggests_only_running_projects(tmp_path) -> None:
    _session(tmp_path, name="invoicing", pid=os.getpid())
    _session(tmp_path, name="invoiced", pid=None)

    result = CliRunner().invoke(cli, ["sessions", "stop", "invocing"])

    assert result.exit_code != 0
    assert "did you mean invoicing?" in result.output
    assert "invoiced" not in result.output


def test_sessions_stop_removes_the_named_session(tmp_path) -> None:
    session = _session(tmp_path)
    other = _session(tmp_path, name="other")

    result = CliRunner().invoke(cli, ["sessions", "stop", session.id])

    assert result.exit_code == 0, result.output
    assert "Stopped 1 session(s)." in result.output
    assert [item.id for item in sessions()] == [other.id]


def test_sessions_stop_all_removes_every_session(tmp_path) -> None:
    _session(tmp_path)
    _session(tmp_path, name="other")

    result = CliRunner().invoke(cli, ["sessions", "stop", "--all"])

    assert result.exit_code == 0, result.output
    assert "Stopped 2 session(s)." in result.output
    assert sessions() == []


def test_sessions_stop_all_continues_past_a_session_that_will_not_die(
    tmp_path, monkeypatch
) -> None:
    stubborn = _session(tmp_path, name="stubborn")
    other = _session(tmp_path, name="other")
    stopped = []

    def _stop(session):
        if session.id == stubborn.id:
            raise click.ClickException(f"session {session.id} did not stop")
        stopped.append(session.id)

    # Pin the order so the failing session is always attempted first.
    monkeypatch.setattr("localghost.cli.sessions", lambda: [stubborn, other])
    monkeypatch.setattr("localghost.cli.stop_session", _stop)
    dropped = []
    monkeypatch.setattr("localghost.health.wait_until_dropped", dropped.extend)

    result = CliRunner().invoke(cli, ["sessions", "stop", "--all"])

    assert stopped == [other.id], "a failure must not strand the other sessions"
    assert dropped == ["other.localhost"], "the stubborn one keeps its route"
    assert result.exit_code != 0
    assert "did not stop" in result.output


def test_sessions_clean_removes_only_dead_sessions(tmp_path) -> None:
    live = _session(tmp_path, name="live", pid=os.getpid())
    _session(tmp_path, name="dead", pid=None)

    result = CliRunner().invoke(cli, ["sessions", "clean"])

    assert result.exit_code == 0, result.output
    assert "Removed 1 stale session(s)." in result.output
    assert [item.id for item in sessions()] == [live.id]


def test_clean_tears_down_the_bridge_of_a_dead_session(tmp_path, monkeypatch) -> None:
    _session(tmp_path, pid=None, bridge_project="bridge", bridge_yaml="services: {}\n")
    calls = []
    monkeypatch.setattr(
        session_store.subprocess,
        "run",
        lambda command, **kwargs: (
            calls.append(command) or CompletedProcess(command, 0, "", "")
        ),
    )

    assert clean() == 1
    assert calls[0][:4] == ["docker", "compose", "--project-name", "bridge"]
    assert calls[0][-2:] == ["down", "--remove-orphans"]


def test_reap_takes_down_only_bridges_whose_application_exited(
    tmp_path, monkeypatch
) -> None:
    dead = _session(
        tmp_path, pid=None, bridge_project="dead", bridge_yaml="services: {}\n"
    )
    _session(
        tmp_path,
        name="live",
        pid=os.getpid(),
        bridge_project="live",
        bridge_yaml="services: {}\n",
    )
    calls = []
    monkeypatch.setattr(
        session_store.subprocess,
        "run",
        lambda command, **kwargs: (
            calls.append(command) or CompletedProcess(command, 0, "", "")
        ),
    )

    assert session_store.reap() == 1
    assert [command[3] for command in calls] == ["dead"]
    kept = {item.id: item for item in sessions()}
    assert kept[dead.id].bridge_project is None, "the record stays, unbridged"
    assert session_store.reap() == 0, "a reaped bridge is not taken down twice"


def test_sessions_list_reaps_bridges_left_by_exited_applications(
    tmp_path, monkeypatch
) -> None:
    _session(tmp_path, pid=None, bridge_project="dead", bridge_yaml="services: {}\n")
    calls = []
    monkeypatch.setattr(
        session_store.subprocess,
        "run",
        lambda command, **kwargs: (
            calls.append(command) or CompletedProcess(command, 0, "", "")
        ),
    )

    result = CliRunner().invoke(cli, ["sessions", "list", "--json"])

    assert result.exit_code == 0, result.output
    assert [command[3] for command in calls] == ["dead"]
    assert (
        "Removed route for demo, which is no longer running."
        in result.stderr
    )
    assert "Its log is kept: localghost sessions logs demo" in result.stderr
    json.loads(result.stdout)


def test_reap_names_every_project_once_when_there_are_several(
    tmp_path, monkeypatch, capsys
) -> None:
    for name, bridge in [("demo", "a"), ("demo", "b"), ("shop", "c")]:
        _session(
            tmp_path, name=name, pid=None, bridge_project=bridge, bridge_yaml="x"
        )
    calls = []
    monkeypatch.setattr(
        session_store.subprocess,
        "run",
        lambda command, **kwargs: (
            calls.append(command) or CompletedProcess(command, 0, "", "")
        ),
    )

    assert session_store.reap() == 3

    assert sorted(command[3] for command in calls) == ["a", "b", "c"]
    err = capsys.readouterr().err
    assert "Removed routes for demo and shop, which are no longer running" in err
    assert "Their logs are kept" in err


@pytest.mark.parametrize(
    ("rows", "up"),
    [
        (["running\t\tFalse\tweb"], True),
        (["paused\t\tFalse\tweb"], True),
        (["exited\t\tFalse\tweb", "restarting\t\tFalse\tdb"], True),
        (["created\t\tFalse\tweb", "exited\t\tFalse\tdb"], False),
        # What `docker compose run` started isn't the application.
        (["running\t\tTrue\tweb"], False),
        ([], False),
    ],
)
def test_a_compose_project_is_alive_while_docker_keeps_a_service_up(
    tmp_path, monkeypatch, rows, up
) -> None:
    session = _session(tmp_path, mode="compose", project="demo")
    asked = []

    def run(command, **kwargs):
        asked.append(command)
        said = "".join(f"{row}\tdemo\n" for row in rows)
        return CompletedProcess(command, 0, said, "")

    monkeypatch.setattr(session_store.subprocess, "run", run)

    assert session_store.alive(session) is up
    (command,) = asked
    assert command[:5] == [
        "docker", "ps", "--all",
        "--filter", "label=com.docker.compose.project=demo",
    ]  # fmt: skip


def test_a_compose_project_without_its_folder_is_not_alive(
    tmp_path, monkeypatch
) -> None:
    session = _session(
        tmp_path, mode="compose", project="demo", cwd=tmp_path / "removed"
    )
    monkeypatch.setattr(
        session_store.subprocess,
        "run",
        lambda command, **kwargs: CompletedProcess(
            command, 0, "running\t\tFalse\tweb\tdemo\n", ""
        ),
    )

    assert session_store.alive(session) is False
    assert session_store.state(session) == "running"


def test_alive_treats_an_unknown_pid_as_stopped(tmp_path) -> None:
    session = _session(tmp_path, pid=2**22)

    assert session_store.alive(session) is False


def test_stop_takes_a_compose_project_down(tmp_path, monkeypatch) -> None:
    session = _session(tmp_path, mode="compose", project="demo", pid=None)
    calls = []
    monkeypatch.setattr(
        session_store.subprocess,
        "run",
        lambda command, **kwargs: (
            calls.append(command) or CompletedProcess(command, 0, "", "")
        ),
    )

    stop(session)

    assert calls[0] == ["docker", "compose", "--project-name", "demo", "down"]
    assert sessions() == []


def test_stop_escalates_to_sigkill_when_sigterm_is_ignored(
    tmp_path, monkeypatch
) -> None:
    session = _session(tmp_path, pid=4321)
    signals = []
    clock = iter(float(tick) for tick in range(0, 1000))
    # Alive through SIGTERM and the grace period, dead once SIGKILL lands.
    monkeypatch.setattr(
        session_store, "alive", lambda item: len(signals) < 2
    )
    monkeypatch.setattr(
        session_store.os, "killpg", lambda pid, signum: signals.append(signum)
    )
    monkeypatch.setattr(session_store.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(session_store.time, "sleep", lambda seconds: None)

    stop(session)

    import signal as signal_module

    assert signals == [signal_module.SIGTERM, signal_module.SIGKILL]
    assert sessions() == []


@pytest.mark.parametrize(
    "owner",
    [
        {"detached": False},
        {"detached": False, "socket": "/nowhere"},
        {"detached": True, "socket": "/nowhere"},
    ],
    ids=["no terminal", "in a terminal", "left by its terminal"],
)
def test_stop_asks_the_owner_of_an_application_again_before_killing_it(
    tmp_path, monkeypatch, owner
) -> None:
    """Asked again, it force-quits the application. Killed, it leaves it running."""
    session = _session(tmp_path, pid=4321, **owner)
    signals = []
    clock = iter(float(tick) for tick in range(0, 1000))
    monkeypatch.setattr(session_store, "alive", lambda item: len(signals) < 3)
    monkeypatch.setattr(
        session_store.os, "kill", lambda pid, signum: signals.append(signum)
    )
    monkeypatch.setattr(session_store.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(session_store.time, "sleep", lambda seconds: None)

    stop(session)

    ask, kill = session_store.signal.SIGTERM, session_store.signal.SIGKILL
    assert signals == [ask, ask, kill]
    assert sessions() == []


@pytest.mark.parametrize("mode", ["host", "forward"])
def test_stop_waits_for_a_killed_process_to_go(tmp_path, monkeypatch, mode) -> None:
    """`stop` used to look again right after SIGKILL and say of a process on
    its way out that it did not stop."""
    session = _session(tmp_path, mode=mode, pid=4321)
    signals = []
    going = iter([True, True, True])
    clock = iter(range(1000))
    monkeypatch.setattr(
        session_store, "alive", lambda item: len(signals) < 2 or next(going, False)
    )
    for kill in ("kill", "killpg"):
        monkeypatch.setattr(
            session_store.os, kill, lambda pid, signum: signals.append(signum)
        )
    monkeypatch.setattr(session_store.time, "monotonic", lambda: float(next(clock)))
    monkeypatch.setattr(session_store.time, "sleep", lambda seconds: None)

    stop(session)

    assert len(signals) == 2
    assert sessions() == []


@pytest.mark.parametrize(
    "remove",
    [
        lambda folder: stop(_session(folder, pid=None, bridge_project="demo-bridge")),
        lambda folder: runner.stop_bridge(RunPlan("demo", "custom", (), 1, "p", "")),
    ],
    ids=["a session's", "a run's"],
)
def test_docker_removes_a_route_out_of_reach_of_ctrl_c(
    tmp_path, monkeypatch, remove
) -> None:
    """Pressed twice by accident, it reached Docker too, which then gave up."""
    asked = tmp_path / "asked"
    (tmp_path / "docker").write_text(f"#!/bin/sh\nps -o sid= -p $$ >> {asked}\n")
    (tmp_path / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)

    remove(tmp_path)

    assert int(asked.read_text()) != os.getsid(0)


def test_stop_ignores_a_process_that_disappeared(tmp_path, monkeypatch) -> None:
    session = _session(tmp_path, pid=4321)
    monkeypatch.setattr(session_store, "alive", lambda item: True)

    def _killpg(pid, signum):
        raise ProcessLookupError

    monkeypatch.setattr(session_store.os, "killpg", _killpg)
    clock = iter(float(tick) for tick in range(0, 1000))
    monkeypatch.setattr(session_store.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(session_store.time, "sleep", lambda seconds: None)

    with pytest.raises(click.ClickException, match="did not stop"):
        stop(session)


def test_sessions_logs_follow_tails_until_the_session_exits(
    tmp_path, monkeypatch
) -> None:
    log = tmp_path / "demo.log"
    log.write_text("first line\n")
    session = _session(tmp_path, log=log)
    polls = iter([True, False])

    def alive(_session):
        # Append a line while the follower thinks the session is alive, so
        # the tail loop has to pick it up before noticing the exit.
        if next(polls):
            with log.open("a") as handle:
                handle.write("second line\n")
            return True
        return False

    monkeypatch.setattr("localghost.cli.session_alive", alive)
    monkeypatch.setattr("localghost.cli.time.sleep", lambda _seconds: None)

    result = CliRunner().invoke(cli, ["sessions", "logs", session.id, "--follow"])

    assert result.exit_code == 0, result.output
    assert result.output == "first line\nsecond line\n"


def test_sessions_logs_follow_waits_for_the_rest_of_a_character(
    tmp_path, monkeypatch
) -> None:
    """Each poll used to be decoded by itself, so a character written in two
    pieces came out as replacement marks."""
    log = tmp_path / "demo.log"
    log.write_bytes(b"caf\xc3")
    session = _session(tmp_path, log=log)
    pieces = [b"\xa9 \xf0\x9f", b"\x98\x80 done\n"]

    def alive(_session):
        if not pieces:
            return False
        with log.open("ab") as handle:
            handle.write(pieces.pop(0))
        return True

    monkeypatch.setattr("localghost.cli.session_alive", alive)
    monkeypatch.setattr("localghost.cli.time.sleep", lambda _seconds: None)

    result = CliRunner().invoke(cli, ["sessions", "logs", session.id, "--follow"])

    assert result.exit_code == 0, result.output
    assert result.output == "café 😀 done\n"


def test_find_prefers_an_exact_id_then_the_running_record(tmp_path) -> None:
    stale = _session(tmp_path, pid=None)
    live = _session(tmp_path, pid=os.getpid())
    named_like_an_id = _session(tmp_path, name=stale.id, pid=os.getpid())

    assert find(stale.id).id == stale.id
    assert find("demo").id == live.id
    assert find(named_like_an_id.name).id == stale.id
    assert find("missing") is None


def test_sessions_stop_and_logs_accept_a_project_name(tmp_path) -> None:
    session = _session(tmp_path, pid=None)
    Path(session.log).write_text("hello\n", encoding="utf-8")

    logs = CliRunner().invoke(cli, ["sessions", "logs", "demo"])
    stopped = CliRunner().invoke(cli, ["sessions", "stop", "demo"])

    assert logs.exit_code == 0 and "hello" in logs.output
    assert stopped.exit_code == 0, stopped.output
    assert sessions() == []


def test_sessions_logs_of_a_foreground_run_points_at_its_terminal(tmp_path) -> None:
    _session(tmp_path, pid=os.getpid(), detached=False, log=None)

    result = CliRunner().invoke(cli, ["sessions", "logs", "demo"])

    assert result.exit_code == 0, result.output
    assert "foreground in another terminal" in result.output


def test_old_records_without_a_detached_field_still_load(tmp_path) -> None:
    _session(tmp_path)
    path = next(session_store.state_dir().glob("*.json"))
    payload = json.loads(path.read_text())
    del payload["detached"]
    path.write_text(json.dumps(payload))

    assert sessions()[0].detached is True


def test_stopping_a_foreground_run_signals_only_its_process(tmp_path) -> None:
    # Not a process-group leader, as a foreground localghost often isn't;
    # signalling a group by its pid would miss it.
    child = subprocess.Popen(["sleep", "30"])
    threading.Thread(target=child.wait, daemon=True).start()
    session = _session(tmp_path, pid=child.pid, detached=False)

    stop(session)

    assert child.wait(timeout=5) == -15
    assert sessions() == []


def test_stopping_does_not_wait_for_a_process_to_be_collected(tmp_path) -> None:
    """Its parent is the terminal that started it, which may be stuck."""
    child = subprocess.Popen(["sleep", "30"])
    session = _session(tmp_path, pid=child.pid, detached=False)

    stop(session)

    assert sessions() == []
    assert child.wait(timeout=5) == -15


@pytest.fixture
def host_plan(monkeypatch, tmp_path) -> RunPlan:
    project = tmp_path / "demo"
    project.mkdir()
    (project / ".git").mkdir()
    (project / "manage.py").touch()
    plan = RunPlan(
        "demo",
        "django",
        ("run",),
        3000,
        "session",
        "services: {}\n",
        project_root=project,
        working_directory=project,
    )
    monkeypatch.setattr("localghost.cli.build_plan", lambda *args, **kwargs: plan)
    monkeypatch.setattr("localghost.cli.find_route_collision", lambda name: None)
    monkeypatch.setattr(
        "localghost.cli.django_settings_warnings", lambda *args, **kwargs: []
    )
    monkeypatch.setattr("localghost.cli._print_run_plan", lambda *args, **kwargs: None)
    monkeypatch.setattr("localghost.cli._tailnet_origin", lambda *a: None)
    return plan


def test_foreground_run_is_recorded_while_it_runs(host_plan, monkeypatch) -> None:
    project = host_plan.project_root
    _session(project, pid=None)
    seen = []

    def _execute(*args, **kwargs):
        seen.extend(sessions())
        return 0

    monkeypatch.setattr("localghost.cli.execute", _execute)

    result = CliRunner().invoke(cli, ["run", "-C", str(project)])

    assert result.exit_code == 0, result.output
    assert [(item.detached, item.pid) for item in seen] == [(False, os.getpid())]
    assert sessions() == [], "the record goes when the run ends; stale ones too"
    assert registry.entries()[0].detached is False


def test_run_refuses_a_name_served_from_another_directory(
    tmp_path, host_plan, monkeypatch
) -> None:
    worktree = tmp_path / "demo-feature"
    worktree.mkdir()
    _session(worktree, pid=os.getpid(), detached=False)
    monkeypatch.setattr(
        "localghost.cli.execute", lambda *args, **kwargs: pytest.fail("ran")
    )

    result = CliRunner().invoke(cli, ["run", "-C", str(host_plan.project_root)])

    assert result.exit_code == 1
    assert f"already served from {worktree}" in result.output
    assert "--name" in result.output


@pytest.mark.parametrize(
    "command, said",
    [
        (["run"], "demo.localhost is already served from None"),
        (["restart", "demo"], "remembered directory 'None' no longer exists"),
    ],
    ids=str,
)
def test_a_run_with_no_folder_on_record_is_still_known(
    host_plan, monkeypatch, command, said
) -> None:
    # localghost writes none like it, but the application may well be running.
    _session(host_plan.project_root, pid=os.getpid(), cwd=None)
    monkeypatch.chdir(host_plan.project_root)

    result = CliRunner().invoke(cli, command)

    assert result.exit_code == 1
    assert said in result.output
    assert [item.name for item in sessions()] == ["demo"]


def test_sessions_list_joins_projects_with_their_sessions(tmp_path) -> None:
    registry.record("demo", tmp_path / "demo", "django", detached=True)
    registry.record("shop", tmp_path / "shop", "vite")
    _session(tmp_path / "demo", pid=os.getpid())
    _session(tmp_path / "api", name="api", pid=os.getpid(), detached=False)
    _session(tmp_path / "gone", name="gone", pid=None)

    table = CliRunner().invoke(cli, ["sessions"])
    payload = json.loads(CliRunner().invoke(cli, ["sessions", "list", "--json"]).output)

    rows = {line.split()[0]: line.split()[1:] for line in table.output.splitlines()}
    assert rows["demo.localhost"][:2] == ["running", "detached"]
    assert rows["shop.localhost"][0] == "stopped"
    assert rows["api.localhost"][:2] == ["running", "foreground"]
    assert "gone.localhost" not in rows
    by_name = {item["name"]: item for item in payload}
    assert by_name["shop"]["session"] is None
    assert by_name["demo"]["session"]["detached"] is True
    assert by_name["api"]["last_started"] is None


def test_sessions_list_filters_by_state_and_drops_the_state_column(
    tmp_path,
) -> None:
    registry.record("demo", tmp_path / "demo", "django", detached=True)
    registry.record("shop", tmp_path / "shop", "vite")
    _session(tmp_path / "demo", pid=os.getpid())

    running = CliRunner().invoke(cli, ["sessions", "list", "--running"]).output
    stopped = CliRunner().invoke(cli, ["sessions", "list", "--stopped"]).output
    payload = json.loads(
        CliRunner().invoke(cli, ["sessions", "list", "--json", "--stopped"]).output
    )

    assert running.split()[:2] == ["demo.localhost", "detached"]
    assert "shop.localhost" not in running
    assert stopped.split()[0] == "shop.localhost"
    assert "stopped" not in stopped
    assert "demo.localhost" not in stopped
    assert [item["name"] for item in payload] == ["shop"]


def test_sessions_list_refuses_both_state_filters() -> None:
    result = CliRunner().invoke(cli, ["sessions", "list", "--running", "--stopped"])

    assert result.exit_code == 2
    assert "not both" in result.output


def test_sessions_list_flags_a_project_whose_directory_is_gone(tmp_path) -> None:
    kept = tmp_path / "kept"
    kept.mkdir()
    registry.record("demo", kept, "django")
    registry.record("gone", tmp_path / "gone", "vite")

    table = CliRunner().invoke(cli, ["sessions"]).output
    payload = json.loads(CliRunner().invoke(cli, ["sessions", "list", "--json"]).output)

    assert f"{tmp_path / 'gone'} (missing)" in table
    assert f"{kept} (missing)" not in table
    assert {item["name"]: item["directory_exists"] for item in payload} == {
        "demo": True,
        "gone": False,
    }
    assert registry.entries(), "a missing directory is flagged, never forgotten"


@pytest.mark.skipif(os.geteuid() == 0, reason="root may look anywhere")
def test_sessions_list_outlives_a_directory_nobody_may_look_into(tmp_path) -> None:
    closed = tmp_path / "closed"
    (closed / "shop").mkdir(parents=True)
    registry.record("demo", tmp_path, "django")
    registry.record("shop", closed / "shop", "vite")
    closed.chmod(0)

    listed = CliRunner().invoke(cli, ["sessions"])
    restarted = CliRunner().invoke(cli, ["restart", "shop"])

    closed.chmod(0o700)
    assert listed.exit_code == 0, listed.output
    assert "demo.localhost" in listed.output
    assert "shop.localhost" in listed.output
    assert restarted.exit_code == 1
    assert "localghost sessions forget shop" in restarted.output


def test_sessions_forget_removes_the_entry_and_stopped_records(tmp_path) -> None:
    registry.record("demo", tmp_path, "django")
    _session(tmp_path, pid=None)

    result = CliRunner().invoke(cli, ["sessions", "forget", "demo"])

    assert result.exit_code == 0, result.output
    assert registry.entries() == [] and sessions() == []


def test_sessions_forget_refuses_a_running_project(tmp_path) -> None:
    registry.record("demo", tmp_path, "django")
    _session(tmp_path, pid=os.getpid())

    result = CliRunner().invoke(cli, ["sessions", "forget", "demo"])

    assert result.exit_code == 1
    assert "localghost sessions stop demo" in result.output
    assert len(registry.entries()) == 1


def test_sessions_forget_all_keeps_running_projects(tmp_path) -> None:
    registry.record("demo", tmp_path, "django")
    registry.record("shop", tmp_path, "vite")
    _session(tmp_path, pid=os.getpid())

    result = CliRunner().invoke(cli, ["sessions", "forget", "--all"])

    assert result.exit_code == 0, result.output
    assert [entry.name for entry in registry.entries()] == ["demo"]


def test_top_level_forget_is_a_deprecated_alias(tmp_path) -> None:
    registry.record("demo", tmp_path, "django")

    result = CliRunner().invoke(cli, ["forget", "demo"])

    assert result.exit_code == 0, result.output
    assert "localghost sessions forget" in result.output
    assert registry.entries() == []


def test_sessions_list_marks_an_isolated_session(tmp_path) -> None:
    registry.record("demo", tmp_path, "django")
    _session(tmp_path, pid=os.getpid(), isolated=True)

    result = CliRunner().invoke(cli, ["sessions", "list"])
    as_json = CliRunner().invoke(cli, ["sessions", "list", "--json"])

    # Its port is only the host side, so the list says why it is not 8000.
    assert "running  detached isolated" in result.output
    assert json.loads(as_json.output)[0]["session"]["isolated"] is True


def test_forget_missing_drops_only_stopped_projects_whose_directory_is_gone(
    tmp_path,
) -> None:
    kept = tmp_path / "kept"
    kept.mkdir()
    registry.record("kept", kept, "django")
    registry.record("gone", tmp_path / "gone", "vite")
    registry.record("live", tmp_path / "live", "vite")
    _session(tmp_path / "live", name="live", pid=os.getpid())
    _session(tmp_path / "gone", name="gone", pid=None)

    result = CliRunner().invoke(cli, ["sessions", "forget", "--missing"])

    assert result.exit_code == 0, result.output
    assert "Forgot 1 project(s): gone" in result.output
    assert sorted(entry.name for entry in registry.entries()) == ["kept", "live"]
    assert [item.name for item in sessions()] == ["live"]


def test_forget_missing_refuses_a_name_too() -> None:
    result = CliRunner().invoke(cli, ["sessions", "forget", "demo", "--missing"])

    assert result.exit_code == 2
    assert "give a project name, --missing, or --all" in result.output
