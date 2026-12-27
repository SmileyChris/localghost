"""Bringing back what a restart of the machine took down."""

import json
import os
from pathlib import Path
from subprocess import CompletedProcess

import click
import pytest
from click.testing import CliRunner

from localghost import cli as cli_module
from localghost import health, processes, registry
from localghost import sessions as store
from localghost.cli import cli
from localghost.routes import Route

GONE = 2**22 + 1  # above any pid Linux hands out


@pytest.fixture
def reboot(monkeypatch):
    """Move on to another boot, in which no earlier process lives."""
    boots = iter(f"boot-{number}" for number in range(2, 9))
    monkeypatch.setattr(processes, "boot_id", lambda: "boot-1")

    def restart() -> None:
        boot = next(boots)
        monkeypatch.setattr(processes, "boot_id", lambda: boot)

    return restart


def _record(tmp_path: Path, name: str, **overrides) -> store.Session:
    directory = tmp_path / name
    directory.mkdir(exist_ok=True)
    values = {
        "mode": "host",
        "name": name,
        "port": 8000,
        "cwd": directory,
        "command": ("serve",),
        "log": directory / "log",
        "pid": os.getpid(),
    }
    values.update(overrides)
    if values["mode"] == "forward":
        registry.record_forward(name, 8000, detached=True)
    else:
        registry.record(name, directory, values["mode"], detached=True)
    return store.create(**values)


@pytest.fixture
def docker(monkeypatch) -> dict[str, list[str]]:
    """Each Compose project's containers, as rows of `docker ps`."""
    projects: dict[str, list[str]] = {}

    def run(command, **options):
        if command[:3] == ["docker", "ps", "--all"]:
            project = command[4].rpartition("=")[2]
            return CompletedProcess(command, 0, "\n".join(projects[project]), "")
        if command[:2] == ["docker", "compose"] and "ps" in command:
            rows = projects[command[3]]
            up = [row for row in rows if row.startswith("running")]
            return CompletedProcess(command, 0, "\n".join(up), "")
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(store.subprocess, "run", run)
    return projects


def _names() -> list[str]:
    return [item.name for item in store.restorable()]


# --- which process a record means


def test_a_reused_pid_is_not_taken_for_the_application(tmp_path) -> None:
    session = _record(tmp_path, "shop")
    assert store.alive(session)

    store.update(session.id, identity="this-boot:1")

    assert not store.alive(store.read(session.id))


def test_stopping_never_signals_a_process_that_took_the_pid(
    tmp_path, monkeypatch
) -> None:
    session = _record(tmp_path, "shop")
    store.update(session.id, identity="an-earlier-boot:1")
    signalled = []
    monkeypatch.setattr(store.os, "killpg", lambda *call: signalled.append(call))

    store.stop(store.read(session.id))

    assert signalled == []
    assert store.sessions() == []


def test_a_record_from_an_older_version_is_trusted_only_within_its_boot(
    tmp_path, monkeypatch
) -> None:
    session = _record(tmp_path, "shop")
    path = store._path(session.id)
    payload = json.loads(path.read_text())
    for field in ("identity", "boot", "noticed"):
        del payload[field]
    path.write_text(json.dumps(payload))
    old = store.read(session.id)

    monkeypatch.setattr(processes, "boot_time", lambda: path.stat().st_mtime - 60)
    assert store.alive(old)
    monkeypatch.setattr(processes, "boot_time", lambda: path.stat().st_mtime + 60)
    assert not store.alive(old)


def test_a_record_from_a_later_version_still_loads(tmp_path) -> None:
    session = _record(tmp_path, "shop")
    path = store._path(session.id)
    path.write_text(json.dumps({**json.loads(path.read_text()), "mood": "spooky"}))

    assert [item.id for item in store.sessions()] == [session.id]


def test_an_older_running_record_learns_who_it_is(tmp_path, reboot) -> None:
    session = _record(tmp_path, "shop")
    store.update(session.id, identity="", boot="")

    store.reap()

    found = store.read(session.id)
    assert found.identity == processes.identity(os.getpid())
    assert found.boot == "boot-1"


# --- what a restart took down


def test_a_restart_is_pointed_out_once_and_remembered(tmp_path, reboot, capsys) -> None:
    _record(tmp_path, "shop")
    _record(tmp_path, "blog")
    store.reap()
    assert _names() == []

    reboot()
    store.reap()
    store.reap()

    assert _names() == ["blog", "shop"]
    assert capsys.readouterr().err == (
        "blog and shop were running before this machine restarted. "
        "Bring them back with: localghost sessions restore\n"
    )


def test_a_long_list_is_cut_short(tmp_path, reboot, capsys) -> None:
    for name in ("a", "b", "c", "d", "e"):
        _record(tmp_path, name)
    reboot()

    store.reap()

    assert "a, b, c and 2 more were running" in capsys.readouterr().err


def test_what_is_starting_already_is_not_pointed_out(tmp_path, reboot, capsys) -> None:
    _record(tmp_path, "shop")
    reboot()

    store.reap("shop")

    assert capsys.readouterr().err == ""


def test_what_stopped_before_the_restart_stays_stopped(tmp_path, reboot) -> None:
    crashed = _record(tmp_path, "crashed", pid=GONE)
    ended = _record(tmp_path, "ended")
    killed = _record(tmp_path, "killed")
    store.reap()
    store.mark_ended(ended.id)
    # How a machine going down ends a supervised run.
    store.mark_ended(killed.id, terminated=True)

    reboot()

    assert _names() == ["killed"]
    assert store.read(crashed.id).noticed == "boot-1"


def test_a_foreground_run_is_not_brought_back(tmp_path, reboot) -> None:
    _record(tmp_path, "shop", detached=False)
    reboot()

    assert _names() == []


def test_only_the_last_restart_counts(tmp_path, reboot) -> None:
    _record(tmp_path, "shop")
    reboot()
    store.reap()
    assert _names() == ["shop"]

    reboot()

    assert _names() == []


def test_nothing_is_offered_where_boots_cannot_be_told_apart(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(processes, "boot_id", lambda: "")
    _record(tmp_path, "shop", pid=GONE)

    store.reap()

    assert _names() == []


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        (["running\ttrue\tFalse", "running\t\tFalse"], "running"),
        # A finished job the hub doesn't route to is no loss.
        (["running\ttrue\tFalse", "exited\t\tFalse"], "running"),
        (["exited\ttrue\tFalse", "running\t\tFalse"], "partly running"),
        (["exited\ttrue\tFalse", "exited\t\tFalse"], "stopped"),
        (["exited\ttrue\tFalse", "running\t\tTrue"], "stopped"),
        ([], "stopped"),
    ],
)
def test_a_compose_project_runs_only_if_what_it_routes_does(
    docker, rows, expected
) -> None:
    docker["shop"] = rows

    assert store.compose_state("shop") == expected


def test_a_restart_policy_decides_whether_a_project_needs_restoring(
    tmp_path, reboot, docker
) -> None:
    for name in ("back", "partly", "down"):
        _record(tmp_path, name, mode="compose", project=name, pid=None)
    docker["back"] = ["running\ttrue\tFalse"]
    docker["partly"] = ["exited\ttrue\tFalse", "running\t\tFalse"]
    docker["down"] = ["exited\ttrue\tFalse"]
    reboot()

    store.reap()

    assert _names() == ["down", "partly"]


# --- the command


@pytest.fixture
def started(monkeypatch) -> dict:
    """Record each `restart` a command would run, failing those in `fails`."""
    calls: dict = {"names": [], "commands": [], "hub": 0, "fails": {}}

    def run(command, **options):
        if command[:4] != [cli_module.sys.executable, "-I", "-m", "localghost"]:
            return CompletedProcess(command, 0, "", "")
        name = command[-1]
        calls["names"].append(name)
        calls["commands"].append(command[4:])
        if name in calls["fails"]:
            store.clean(name)
            return CompletedProcess(command, 1, calls["fails"][name])
        entry = next(item for item in registry.entries() if item.name == name)
        store.clean(name)
        store.create(
            mode="forward" if registry.is_forward(entry) else entry.type,
            name=name, port=8000, cwd=None, command=(), log=None,
            pid=calls.get("pid", os.getpid()),
        )  # fmt: skip
        return CompletedProcess(command, 0, "")

    monkeypatch.setattr(cli_module.subprocess, "run", run)
    monkeypatch.setattr(
        cli_module, "_run_proxy", lambda *a, **k: calls.update(hub=calls["hub"] + 1)
    )
    monkeypatch.setattr(health, "ask", lambda hostname, *, secure: "responding")
    monkeypatch.setattr(health, "STARTING_SECONDS", 0.0)
    return calls


def test_restore_starts_each_and_says_how_it_went(tmp_path, reboot, started) -> None:
    _record(tmp_path, "shop")
    _record(tmp_path, "api", mode="forward", cwd=None)
    reboot()

    result = CliRunner().invoke(cli, ["sessions", "restore"])

    assert result.exit_code == 0, result.output
    assert started["hub"] == 1
    assert started["commands"] == [
        ["restart", "--detach", "--keep-running", "--", "api"],
        ["restart", "--detach", "--keep-running", "--", "shop"],
    ]
    assert result.stdout.splitlines() == [
        "api   forwarding to port 8000  http://api.localhost",
        "shop  responding  http://shop.localhost",
    ]
    assert _names() == []


def test_restore_carries_on_past_a_failure_and_can_be_tried_again(
    tmp_path, reboot, started
) -> None:
    _record(tmp_path, "blog")
    _record(tmp_path, "shop")
    reboot()
    started["fails"]["blog"] = "Running blog\nError: port 8000 is taken\n  by pid 4\n"

    result = CliRunner().invoke(cli, ["sessions", "restore"])

    assert result.exit_code == 1
    assert started["names"] == ["blog", "shop"]
    assert "shop  responding" in result.stdout
    assert "blog: port 8000 is taken\n  by pid 4" in result.stderr
    assert _names() == ["blog"]


def test_restore_reports_one_that_crashes_as_it_starts(
    tmp_path, reboot, started
) -> None:
    _record(tmp_path, "shop")
    reboot()
    started["pid"] = GONE

    result = CliRunner().invoke(cli, ["sessions", "restore"])

    assert result.exit_code == 1
    assert (
        "shop: stopped soon after it started; see: localghost sessions logs shop"
        in result.stderr
    )


def test_restore_says_when_one_is_slow_without_failing(
    tmp_path, reboot, started, monkeypatch
) -> None:
    _record(tmp_path, "shop")
    reboot()
    monkeypatch.setattr(health, "ask", lambda hostname, *, secure: "not responding")
    waited = health.wait
    monkeypatch.setattr(
        health, "wait", lambda names, **options: waited(names, seconds=0, **options)
    )

    result = CliRunner().invoke(cli, ["sessions", "restore"])

    assert result.exit_code == 0, result.output
    assert "shop  not responding yet  http://shop.localhost" in result.stdout


def test_restore_dry_run_starts_nothing(tmp_path, reboot, started) -> None:
    _record(tmp_path, "shop")
    _record(tmp_path, "blog")
    reboot()

    result = CliRunner().invoke(cli, ["sessions", "restore", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == ["blog", "shop"]
    assert started["names"] == [] and started["hub"] == 0
    assert _names() == ["blog", "shop"]


def test_restore_with_nothing_to_do(tmp_path, started) -> None:
    _record(tmp_path, "shop")

    result = CliRunner().invoke(cli, ["sessions", "restore"])

    assert result.exit_code == 0, result.output
    assert "Nothing to bring back" in result.output
    assert started["hub"] == 0


def test_restore_stops_before_starting_anything_without_docker(
    tmp_path, reboot, started, monkeypatch
) -> None:
    _record(tmp_path, "shop")
    reboot()

    def fail(*arguments, **options):
        raise click.ClickException("Docker is not running")

    monkeypatch.setattr(cli_module, "_run_proxy", fail)

    result = CliRunner().invoke(cli, ["sessions", "restore"])

    assert result.exit_code == 1
    assert started["names"] == []
    assert _names() == ["shop"]


@pytest.mark.parametrize("command", ["stop", "forget"])
def test_stopping_or_forgetting_one_ends_the_reminder(
    tmp_path, reboot, command
) -> None:
    _record(tmp_path, "shop")
    reboot()

    result = CliRunner().invoke(cli, ["sessions", command, "shop"])

    assert result.exit_code == 0, result.output
    assert _names() == []


def test_status_keeps_saying_what_is_missing(tmp_path, reboot, monkeypatch) -> None:
    monkeypatch.setattr(cli_module, "proxy_is_running", lambda: False)
    _record(tmp_path, "shop")
    reboot()

    CliRunner().invoke(cli, ["status"])
    result = CliRunner().invoke(cli, ["status"])

    assert (
        f"Running before the restart\nshop.localhost: {tmp_path / 'shop'}\n"
        "Bring them back: localghost sessions restore\n"
    ) in result.stdout
    assert "Recent projects" not in result.stdout
    assert "List all projects" not in result.stdout


def test_json_says_what_can_be_restored_and_hides_bookkeeping(
    tmp_path, reboot, monkeypatch
) -> None:
    _record(tmp_path, "shop")
    reboot()

    result = CliRunner().invoke(cli, ["sessions", "list", "--json"])

    (project,) = json.loads(result.stdout)
    assert project["restorable"] is True
    assert project["health"] is None and project["up_since"] is None
    assert not {"identity", "boot", "noticed", "bridge_yaml"} & set(project["session"])


# --- how each is doing


def test_lists_show_how_a_running_project_is_doing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cli_module, "proxy_is_running", lambda: True)
    monkeypatch.setattr(
        cli_module, "active_routes", lambda: [Route("shop.localhost", "/src/shop")]
    )
    monkeypatch.setattr(health, "ask", lambda hostname, *, secure: "responding")
    monkeypatch.setattr(health, "uptime", lambda started: "up 2 hours")
    _record(tmp_path, "shop")

    status = CliRunner().invoke(cli, ["status"]).stdout
    listed = CliRunner().invoke(cli, ["sessions"]).stdout

    assert "shop.localhost: /src/shop  (responding, up 2 hours)" in status
    assert "shop.localhost  running  detached  responding, up 2 hours  " in listed


def test_a_partly_running_project_is_shown_as_one(
    tmp_path, docker, monkeypatch
) -> None:
    _record(tmp_path, "shop", mode="compose", project="shop", pid=None)
    docker["shop"] = ["exited\ttrue\tFalse", "running\t\tFalse"]

    result = CliRunner().invoke(cli, ["sessions", "list", "--json"])

    (project,) = json.loads(result.stdout)
    assert project["state"] == "running"
    assert project["health"] == "partly running"


# --- several at once


def test_restart_takes_several_names_once_each(tmp_path, started) -> None:
    _record(tmp_path, "shop")
    _record(tmp_path, "blog")

    result = CliRunner().invoke(cli, ["restart", "shop", "blog", "shop"])

    assert result.exit_code == 0, result.output
    assert started["commands"] == [
        ["restart", "--detach", "--", "shop"],
        ["restart", "--detach", "--", "blog"],
    ]


def test_restart_of_several_checks_them_all_before_stopping_any(
    tmp_path, started
) -> None:
    _record(tmp_path, "shop")
    _record(tmp_path, "blog")
    (tmp_path / "blog").rmdir()

    unknown = CliRunner().invoke(cli, ["restart", "shop", "nope"])
    missing = CliRunner().invoke(cli, ["restart", "shop", "blog"])

    assert "no remembered project 'nope'" in unknown.output
    assert "no longer exists" in missing.output
    assert started["names"] == []


def test_restart_of_several_leaves_a_foreground_one_alone(tmp_path, started) -> None:
    _record(tmp_path, "shop")
    _record(tmp_path, "blog", detached=False)

    result = CliRunner().invoke(cli, ["restart", "shop", "blog"])

    assert result.exit_code == 1
    assert "blog is running in the foreground" in result.output
    assert started["names"] == []


@pytest.mark.parametrize(
    "option",
    [["--port", "9000"], ["--name", "x"], ["--type", "html"], ["--foreground"]],
)
def test_restart_of_several_refuses_what_only_suits_one(
    tmp_path, started, option
) -> None:
    _record(tmp_path, "shop")
    _record(tmp_path, "blog")

    result = CliRunner().invoke(cli, ["restart", "shop", "blog", *option])

    assert result.exit_code == 2
    assert f"{option[0]} applies to one project at a time" in result.output


def test_restart_dry_run_plans_each_of_several(tmp_path, monkeypatch) -> None:
    planned = []
    monkeypatch.setattr(
        cli_module.run,
        "callback",
        lambda **options: planned.append((options["name"], options["dry_run"])),
    )
    _record(tmp_path, "shop")
    _record(tmp_path, "blog")

    result = CliRunner().invoke(cli, ["restart", "shop", "blog", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert planned == [("shop", True), ("blog", True)]


def test_stop_takes_several_names_and_checks_them_first(tmp_path, monkeypatch) -> None:
    stopped = []
    monkeypatch.setattr(
        cli_module, "stop_session", lambda session: stopped.append(session.name)
    )
    _record(tmp_path, "shop")
    _record(tmp_path, "blog")

    refused = CliRunner().invoke(cli, ["sessions", "stop", "shop", "nope"])
    assert refused.exit_code == 1 and stopped == []

    result = CliRunner().invoke(cli, ["sessions", "stop", "shop", "blog", "shop"])

    assert result.exit_code == 0, result.output
    assert stopped == ["shop", "blog"]
    assert "Stopped 2 session(s)." in result.output


# --- running what is missing


def test_run_starts_the_rest_of_a_partly_running_project(
    tmp_path, docker, monkeypatch
) -> None:
    old = _record(tmp_path, "shop", mode="compose", project="shop", pid=None)
    docker["shop"] = ["exited\ttrue\tFalse", "running\t\tFalse"]
    (tmp_path / "shop" / "compose.yaml").write_text("services: {}\n")
    monkeypatch.setattr(cli_module, "resolve_compose", lambda files, cwd: {})
    monkeypatch.setattr(cli_module, "_check_compose_routing", lambda *a: None)
    ran = []
    monkeypatch.setattr(
        cli_module,
        "_run_compose",
        lambda cwd, project, detach, **options: ran.append((project, detach)),
    )

    result = CliRunner().invoke(cli, ["restart", "shop", "--detach", "--keep-running"])

    assert result.exit_code == 0, result.output
    assert ran == [("shop", True)]
    assert "only partly running" in result.output
    # The new record replaces it, so stopping either can't leave one behind.
    assert store.read(old.id) is None
