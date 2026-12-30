"""Bringing back what a restart of the machine took down."""

import json
import os
import subprocess
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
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


class _Docker(dict[str, list[str]]):
    """Each Compose project's containers, as rows of `docker ps`."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    def run(self, command, **options):
        if command[:3] != ["docker", "ps", "--all"]:
            return CompletedProcess(command, 0, "", "")
        self.asked.append(command)
        label = "label=com.docker.compose.project"
        about = command[command.index("--filter") + 1].removeprefix(label)
        assert about == "" or about[1:] in self
        rows = [
            f"{row}\t{project}\n"
            for project, containers in self.items()
            for row in containers
            if about in ("", f"={project}")
        ]
        return CompletedProcess(command, 0, "".join(rows), "")


@pytest.fixture
def docker(monkeypatch) -> _Docker:
    projects = _Docker()
    monkeypatch.setattr(store.subprocess, "run", projects.run)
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

    monkeypatch.setattr(processes, "started_after", lambda pid, moment: False)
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
        (["running\ttrue\tFalse\tweb", "running\t\tFalse\tdb"], "running"),
        # A finished job the hub doesn't route to is no loss.
        (["running\ttrue\tFalse\tweb", "exited\t\tFalse\tdb"], "running"),
        (["exited\ttrue\tFalse\tweb", "running\t\tFalse\tdb"], "partly running"),
        (["exited\ttrue\tFalse\tweb", "exited\t\tFalse\tdb"], "stopped"),
        (["exited\ttrue\tFalse\tweb", "running\t\tTrue\tweb"], "stopped"),
        ([], "stopped"),
    ],
)
def test_a_compose_project_runs_only_if_what_it_routes_does(
    docker, rows, expected
) -> None:
    docker["shop"] = rows
    docker["blog"] = ["running\ttrue\tFalse\tweb"]

    assert store.compose_state("shop") == expected
    with store.docker_asked_once():
        assert store.compose_state("shop") == expected


def test_a_restart_policy_decides_whether_a_project_needs_restoring(
    tmp_path, reboot, docker
) -> None:
    for name in ("back", "partly", "down"):
        _record(tmp_path, name, mode="compose", project=name, pid=None)
    docker["back"] = ["running\ttrue\tFalse\tweb"]
    docker["partly"] = ["exited\ttrue\tFalse\tweb", "running\t\tFalse\tdb"]
    docker["down"] = ["exited\ttrue\tFalse\tweb"]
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
        ["restart", "--detach", "--by-name", "--keep-running", "--", "api"],
        ["restart", "--detach", "--by-name", "--keep-running", "--", "shop"],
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
    assert _names() == ["shop"], "it is still one to bring back"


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
    docker["shop"] = ["exited\ttrue\tFalse\tweb", "running\t\tFalse\tdb"]

    result = CliRunner().invoke(cli, ["sessions", "list", "--json"])

    (project,) = json.loads(result.stdout)
    assert project["state"] == "running"
    assert project["health"] == "partly running"


def test_a_list_asks_docker_once_about_every_project(tmp_path, docker) -> None:
    for name in ("blog", "shop", "wiki"):
        _record(tmp_path, name, mode="compose", project=name, pid=None)
    docker["blog"] = ["running\ttrue\tFalse\tweb"]
    docker["shop"] = ["exited\ttrue\tFalse\tweb", "running\t\tFalse\tdb"]
    docker["wiki"] = ["exited\ttrue\tFalse\tweb"]

    result = CliRunner().invoke(cli, ["sessions", "list", "--json"])

    listed = {project["name"]: project for project in json.loads(result.stdout)}
    assert [listed[name]["state"] for name in ("blog", "shop", "wiki")] == [
        "running", "running", "stopped",
    ]  # fmt: skip
    assert listed["shop"]["health"] == "partly running" != listed["blog"]["health"]
    # To clear away what has ended, and then for the list itself.
    assert len(docker.asked) == 2


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_status_asks_for_the_hubs_routes_once(
    tmp_path, docker, monkeypatch, flags
) -> None:
    asked = []
    monkeypatch.setattr(cli_module, "proxy_is_running", lambda: True)
    monkeypatch.setattr(
        cli_module,
        "active_routes",
        lambda: asked.append(1) or [Route("web.shop.localhost", "shop / web")],
    )
    monkeypatch.setattr(
        health, "ask", lambda hostname, *, secure: f"{hostname} responding"
    )
    _record(tmp_path, "shop", mode="compose", project="shop", pid=None)
    docker["shop"] = ["running\ttrue\tFalse\tweb"]

    result = CliRunner().invoke(cli, ["status", *flags])

    assert result.exit_code == 0, result.output
    assert asked == [1]
    # Which tells it both what to list and where to ask how the project is doing.
    assert "shop / web" in result.stdout
    if flags:
        (project,) = json.loads(result.stdout)["remembered"]
        assert project["health"] == "web.shop.localhost responding"


def test_docker_is_asked_again_each_time_outside_a_list(tmp_path, docker) -> None:
    """What waits for a project to stop must see it happen."""
    session = _record(tmp_path, "shop", mode="compose", project="shop", pid=None)
    docker["shop"] = ["running\ttrue\tFalse\tweb"]
    assert store.alive(session)
    docker["shop"] = []

    assert not store.alive(session)


# --- several at once


def test_restart_takes_several_names_once_each(tmp_path, started) -> None:
    _record(tmp_path, "shop")
    _record(tmp_path, "blog")

    result = CliRunner().invoke(cli, ["restart", "shop", "blog", "shop"])

    assert result.exit_code == 0, result.output
    assert started["commands"] == [
        ["restart", "--detach", "--by-name", "--", "shop"],
        ["restart", "--detach", "--by-name", "--", "blog"],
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


@pytest.fixture
def partial(tmp_path, monkeypatch) -> dict:
    """A Compose project with its database up and its web service down."""
    old = _record(
        tmp_path, "shop", mode="compose", project="shop", pid=None, routed=("web",)
    )
    (tmp_path / "shop" / "compose.yaml").write_text("services: {}\n")
    model = {
        "services": {"web": {"labels": {"traefik.enable": "true"}}, "db": {}},
        "networks": {"localghost": {}},
    }
    monkeypatch.setattr(cli_module, "resolve_compose", lambda files, cwd: model)
    monkeypatch.setattr(cli_module, "_check_compose_routing", lambda *a: None)
    monkeypatch.setattr(cli_module, "_run_proxy", lambda *a, **k: None)
    found = {
        "old": old,
        "model": model,
        "rows": ["exited\ttrue\tFalse\tweb", "running\t\tFalse\tdb"],
        "ups": [],
    }

    def run(command, **options):
        if command[:4] == ["docker", "ps", "--all", "--quiet"]:
            return CompletedProcess(command, 0, "", "")
        if command[:3] == ["docker", "ps", "--all"]:
            rows = "".join(f"{row}\tshop\n" for row in found["rows"])
            return CompletedProcess(command, 0, rows, "")
        if "up" in command:
            found["ups"].append(command)
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(store.subprocess, "run", run)
    return found


def _restart_shop():
    return CliRunner().invoke(cli, ["restart", "shop", "--detach", "--keep-running"])


def test_run_starts_the_rest_of_a_partly_running_project(partial) -> None:
    result = _restart_shop()

    assert result.exit_code == 0, result.output
    assert "only partly running" in result.output
    # What is up stays up, even if its configuration has changed since.
    assert partial["ups"] == [
        ["docker", "compose", "--project-name", "shop", "up", "--no-recreate",
         "--detach"]
    ]  # fmt: skip
    # The new record replaces it, so stopping either can't leave one behind.
    (record,) = store.sessions()
    assert record.id != partial["old"].id
    assert record.routed == ["web"]


def test_what_runs_of_a_project_stays_on_record_if_the_rest_cannot_start(
    partial, monkeypatch
) -> None:
    def no_hub(*args, **options):
        raise click.ClickException("Docker is not running")

    monkeypatch.setattr(cli_module, "_run_proxy", no_hub)

    result = _restart_shop()

    assert result.exit_code == 1
    assert [item.id for item in store.sessions()] == [partial["old"].id]


def _shared(*rows: tuple[str, bool], folder: str = "") -> list[store.Shared]:
    return [
        store.Shared(f"shop-{name}-1", name, running, folder=folder)
        for name, running in rows
    ]


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize(
    "labels", [{"traefik.enable": "true", "io.localghost.tailnet": "false"}, {}]
)
def test_a_project_is_not_completed_around_what_would_stay_shared(
    partial, monkeypatch, labels, running
) -> None:
    """Up or down: completing starts a stopped container as it was made."""
    partial["model"]["services"]["api"] = {"labels": labels}
    monkeypatch.setattr(
        store, "shared_containers", lambda _: _shared(("api", running), ("web", False))
    )

    result = _restart_shop()

    assert result.exit_code == 1
    assert "api would still be shared with your tailnet" in result.output
    assert "replace what runs with: localghost restart shop" in result.output
    assert partial["ups"] == []
    assert [item.id for item in store.sessions()] == [partial["old"].id]


def test_a_shared_container_of_a_removed_service_is_pointed_out(
    partial, monkeypatch
) -> None:
    folder = Path(partial["old"].cwd)
    monkeypatch.setattr(
        store, "shared_containers", lambda _: _shared(("old", True), folder=str(folder))
    )
    monkeypatch.setattr(cli_module, "_check_kept_off_tailnet", lambda model: None)
    monkeypatch.setattr(cli_module, "stop_session", lambda _: pytest.fail("stopped"))
    (folder / ".localghost.toml").write_text("[run]\ntailnet = false\n")

    for command in (["run", "-C", str(folder)], ["restart", "shop", "--detach"]):
        result = CliRunner().invoke(cli, command)

        assert result.exit_code == 1
        assert "remove with: docker rm --force shop-old-1" in result.output
    assert partial["ups"] == []


def test_what_docker_is_restarting_counts_as_up(monkeypatch) -> None:
    compose = "com.docker.compose"
    _inspected(
        monkeypatch,
        ("a", "restarting", {f"{compose}.service": "web"}),
        (
            "b",
            "exited",
            {f"{compose}.oneoff": "True", f"{compose}.project.working_dir": "/shop"},
        ),
    )

    assert store.shared_containers("shop") == [
        store.Shared("a", "web", True),
        store.Shared("b", "", False, one_off=True, folder="/shop"),
    ]


@pytest.mark.parametrize("where", ["here", "deploy", "another", ""])
def test_removal_is_only_suggested_for_what_was_made_here(
    partial, monkeypatch, where
) -> None:
    """COMPOSE_FILE can put the project's folder below the one it is run from."""
    mine = partial["old"].cwd
    folder = {"here": mine, "deploy": f"{mine}/deploy", "another": "/another/shop"}.get(
        where, ""
    )
    monkeypatch.setattr(
        store,
        "shared_containers",
        lambda _: [store.Shared("shop-old-1", "old", True, folder=folder)],
    )

    result = _restart_shop()

    assert result.exit_code == 1
    assert partial["ups"] == []
    assert "shop-old-1 would stay shared with your tailnet" in result.output
    if where == "here":
        assert "remove with: docker rm --force shop-old-1" in result.output
    else:
        origin = folder or "an unknown folder"
        assert f"shop-old-1 was made from {origin}. " in result.output
        assert "docker rm" not in result.output


@pytest.mark.parametrize("up", [True, False])
def test_a_one_off_is_in_the_way_only_while_it_runs(partial, monkeypatch, up) -> None:
    partial["model"]["services"]["api"] = {"labels": {}}
    monkeypatch.setattr(
        store,
        "shared_containers",
        lambda _: [
            store.Shared(
                "shop-api-run-1", "api", up, one_off=True, folder=partial["old"].cwd
            )
        ],
    )

    result = _restart_shop()

    assert (result.exit_code == 1) is up, result.output
    assert ("docker rm --force shop-api-run-1" in result.output) is up


def test_another_checkouts_containers_are_never_offered_for_removal(
    partial, tmp_path, monkeypatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "compose.yaml").write_text("services: {}\n")
    (other / ".localghost.toml").write_text('[run]\nname = "shop"\ntailnet = false\n')
    monkeypatch.setattr(store, "shared_containers", lambda _: _shared(("old", True)))
    monkeypatch.setattr(cli_module, "_check_kept_off_tailnet", lambda model: None)

    result = CliRunner().invoke(cli, ["run", "-C", str(other)])

    assert result.exit_code == 1
    assert "already served from" in result.output
    assert "docker rm" not in result.output


def test_a_hub_that_fails_leaves_no_foreground_session(partial, monkeypatch) -> None:
    def no_hub(*args, **options):
        raise click.ClickException("Docker is not running")

    monkeypatch.setattr(cli_module, "_run_proxy", no_hub)

    result = CliRunner().invoke(cli, ["run", "-C", partial["old"].cwd])

    assert result.exit_code == 1
    assert [item.id for item in store.sessions()] == [partial["old"].id]


def test_a_project_is_not_completed_if_docker_cannot_say_what_is_shared(
    partial, monkeypatch
) -> None:
    run = store.subprocess.run

    def fail(command, **options):
        if command[:4] == ["docker", "ps", "--all", "--quiet"]:
            return CompletedProcess(command, 1, "", "timed out")
        return run(command, **options)

    monkeypatch.setattr(store.subprocess, "run", fail)

    result = _restart_shop()

    assert result.exit_code == 1
    assert "Docker could not say which containers of shop are shared" in result.output
    assert partial["ups"] == []
    assert [item.id for item in store.sessions()] == [partial["old"].id]


def _inspected(monkeypatch, *containers: tuple[str, str, dict]) -> None:
    """Have Docker list and inspect these, each a name, a state and its labels."""
    details = [
        {"Name": f"/{name}", "State": {"Status": state}, "Config": {"Labels": labels}}
        for name, state, labels in containers
    ]

    def run(command, **options):
        output = json.dumps(details) if command[1] == "inspect" else "id\n"
        return CompletedProcess(command, 0, output, "")

    monkeypatch.setattr(store.subprocess, "run", run)


@pytest.mark.parametrize(
    ("label", "shared"),
    [
        (None, True), ("true", True), (" TRUE", True), ("1", True), ("\vtrue", True),
        ("", False), ("false", False), ("\tfalse", False), ("no", False),
    ],
)  # fmt: skip
def test_a_running_service_is_shared_unless_its_label_says_not(
    monkeypatch, label, shared
) -> None:
    labels = {} if label is None else {"io.localghost.tailnet": label}
    _inspected(monkeypatch, ("web-1", "running", labels))

    assert bool(store.shared_containers("shop")) is shared


def test_losing_docker_does_not_lose_track_of_what_was_running(
    partial, monkeypatch
) -> None:
    states = iter(["partly running"])
    monkeypatch.setattr(store, "compose_state", lambda *a: next(states, None))
    monkeypatch.setattr(cli_module, "attached_compose_up", lambda *a, **k: 1)

    result = CliRunner().invoke(
        cli, ["run", "-C", partial["old"].cwd, "--type", "compose"]
    )

    assert result.exit_code == 1, result.output
    assert [item.id for item in store.sessions()] == [partial["old"].id]


def test_a_routed_service_whose_container_was_removed_is_missing(partial) -> None:
    partial["rows"] = ["running\t\tFalse\tdb"]

    assert store.compose_state("shop") == "running"
    assert store.compose_state("shop", ["web"]) == "partly running"
    assert _restart_shop().exit_code == 0
    assert len(partial["ups"]) == 1


def test_restore_leaves_alone_what_came_back_by_itself_meanwhile(partial) -> None:
    partial["rows"] = ["running\ttrue\tFalse\tweb", "running\t\tFalse\tdb"]

    result = _restart_shop()

    assert result.exit_code == 0, result.output
    assert "shop is already running." in result.output
    assert partial["ups"] == []


def test_restore_reports_a_project_only_partly_brought_back(
    tmp_path, reboot, started, monkeypatch
) -> None:
    _record(tmp_path, "shop", mode="compose", project="shop", pid=None)
    reboot()
    states = iter(["stopped"] * 2)
    monkeypatch.setattr(
        store, "compose_state", lambda *a: next(states, "partly running")
    )
    monkeypatch.setattr(store, "alive", lambda item: True)
    run = cli_module.subprocess.run

    def start(command, **options):
        result = run(command, **options)
        for item in store.sessions():
            store.update(item.id, project="shop")
        return result

    monkeypatch.setattr(cli_module.subprocess, "run", start)

    result = CliRunner().invoke(cli, ["sessions", "restore"])

    assert result.exit_code == 1, result.output
    assert "shop: only partly running; see: localghost sessions logs" in result.stderr
    assert _names() == ["shop"]


# --- names, records and processes that could be mistaken for others


def test_starting_several_goes_by_name_even_if_it_is_a_session_id(
    tmp_path, monkeypatch
) -> None:
    other = _record(tmp_path, "other")
    _record(tmp_path, other.id, pid=GONE)
    chosen = []
    monkeypatch.setattr(
        cli_module, "_restart_entry", lambda ctx, entry, **k: chosen.append(entry.name)
    )

    CliRunner().invoke(cli, ["restart", other.id])
    CliRunner().invoke(cli, ["restart", "--by-name", other.id])

    assert chosen == ["other", other.id]


def test_a_process_younger_than_an_older_record_is_not_its_own(tmp_path) -> None:
    session = _record(tmp_path, "shop")
    store.update(session.id, identity="")
    path = store._path(session.id)
    assert store.alive(store.read(session.id))

    # Written hours before this process began, though in the same boot.
    began = processes.boot_time() + 1
    os.utime(path, (began, began))
    if not processes.started_after(os.getpid(), began):
        pytest.skip("this process began with the machine, or can't be dated")
    assert not store.alive(store.read(session.id))


def test_stopping_leaves_alone_a_process_it_cannot_identify(
    tmp_path, monkeypatch
) -> None:
    session = _record(tmp_path, "shop")
    monkeypatch.setattr(processes, "identity", lambda pid: "")
    for kill in ("kill", "killpg"):
        monkeypatch.setattr(
            store.os, kill, lambda pid, number: number and pytest.fail("signalled")
        )

    with pytest.raises(click.ClickException, match="can't tell whether process"):
        store.stop(session)

    assert store.read(session.id) is not None


def test_stopping_does_not_refuse_an_application_that_is_just_ending(
    tmp_path, monkeypatch
) -> None:
    """Gone between two looks at it, it seemed to be one that can't be identified."""
    application = subprocess.Popen(["sleep", "30"], start_new_session=True)
    session = _record(tmp_path, "shop", pid=application.pid)
    look = store.alive

    def look_as_it_ends(session) -> bool:
        found = look(session)
        application.kill()
        application.wait()
        return found

    monkeypatch.setattr(store, "alive", look_as_it_ends)

    store.stop(session)

    assert store.read(session.id) is None


@pytest.mark.parametrize("pid", [1, -1])
def test_stopping_never_signals_every_process(tmp_path, monkeypatch, pid) -> None:
    """killpg(1) and kill(-1) reach all that this user may signal."""
    session = _record(tmp_path, "shop", pid=pid)
    for kill in ("kill", "killpg"):
        monkeypatch.setattr(
            store.os, kill, lambda pid, number: number and pytest.fail("signalled")
        )

    with pytest.raises(click.ClickException, match="can't tell whether process"):
        store.stop(session)

    assert store.read(session.id) is not None


def test_an_older_mac_record_is_not_taken_for_a_younger_process(monkeypatch) -> None:
    monkeypatch.setattr(processes.sys, "platform", "darwin")
    monkeypatch.setattr(
        processes.subprocess,
        "run",
        lambda command, **o: CompletedProcess(
            command, 0, "Mon Dec 28 01:00:00 2026\n", ""
        ),
    )
    began = datetime(2026, 12, 28, 1, tzinfo=UTC).timestamp()

    assert processes.started_after(4321, began - 3600)
    assert not processes.started_after(4321, began + 1)


def test_a_mac_process_is_dated_whatever_the_time_zone(monkeypatch) -> None:
    given = []

    def run(command, **options):
        given.append(options["env"])
        return CompletedProcess(command, 0, "Mon Dec 28 01:00:00 2026\n", "")

    monkeypatch.setattr(processes.sys, "platform", "darwin")
    monkeypatch.setattr(processes.subprocess, "run", run)
    monkeypatch.setenv("TZ", "Pacific/Auckland")

    assert processes.identity(4321).endswith(":Mon Dec 28 01:00:00 2026")
    assert given[0]["TZ"] == "UTC0"


def test_a_removed_record_is_not_written_back_by_a_late_update(tmp_path) -> None:
    session = _record(tmp_path, "shop")
    waiting = threading.Event()

    def remove() -> None:
        waiting.set()
        store.discard_by_id(session.id)

    with store._locked(session.id):
        remover = threading.Thread(target=remove)
        remover.start()
        assert waiting.wait(5)
        time.sleep(0.1)
        # As a writer that read the record just before it was to go.
        assert store.read(session.id) is not None
        store.save(session)
    remover.join(5)

    assert store.read(session.id) is None
    assert store.update(session.id, route="up") is None
    assert list(store.state_dir().glob(f"{session.id}*")) == []


def test_an_update_keeps_what_a_later_version_recorded(tmp_path) -> None:
    session = _record(tmp_path, "shop")
    path = store._path(session.id)
    path.write_text(json.dumps({**json.loads(path.read_text()), "colour": "lime"}))

    store.update(session.id, route="up")

    payload = json.loads(path.read_text())
    assert (payload["colour"], payload["route"]) == ("lime", "up")


# --- when Docker doesn't do as it is told


@pytest.fixture
def broken_docker(monkeypatch) -> None:
    monkeypatch.setattr(
        store.subprocess,
        "run",
        lambda command, **options: CompletedProcess(
            command, 0 if "ps" in command and "--all" not in command else 1,
            "id", "no daemon",
        ),
    )  # fmt: skip


def test_a_project_docker_could_not_stop_keeps_its_session(
    tmp_path, broken_docker
) -> None:
    session = _record(tmp_path, "shop", mode="compose", project="shop", pid=None)

    with pytest.raises(click.ClickException, match="so its session is kept"):
        store.stop(session)

    assert store.read(session.id) is not None
    assert store.clean() == 0, "nor is it cleared while Docker can't say"


def test_a_bridge_docker_could_not_remove_is_tried_again(
    tmp_path, broken_docker, monkeypatch, capsys
) -> None:
    session = _record(
        tmp_path, "shop", pid=GONE, bridge_project="bridge", bridge_yaml="x"
    )

    assert store.reap() == 0
    assert store.read(session.id).bridge_project == "bridge"
    assert capsys.readouterr().err == ""

    with pytest.raises(click.ClickException, match="its route could not be removed"):
        store.stop(session)
    monkeypatch.setattr(
        store.subprocess, "run", lambda command, **o: CompletedProcess(command, 0)
    )
    assert store.reap() == 1
    assert store.read(session.id).bridge_project is None


@pytest.mark.parametrize("act", [store.reap, store.clean, None])
def test_an_old_record_never_takes_down_the_bridge_of_a_new_run(
    tmp_path, monkeypatch, act
) -> None:
    old = _record(tmp_path, "shop", pid=GONE, bridge_project="bridge", bridge_yaml="x")
    new = _record(tmp_path, "shop", bridge_project="bridge", bridge_yaml="x")
    monkeypatch.setattr(
        store.subprocess, "run", lambda command, **o: pytest.fail("taken down")
    )

    act() if act else store.stop(old)

    assert store.read(new.id).bridge_project == "bridge"


# --- a forward whose leader is still coming up


def test_a_starting_forward_is_neither_cleaned_nor_restarted(tmp_path) -> None:
    session = _record(tmp_path, "api", mode="forward", cwd=None, pid=None)

    store.reap()
    assert store.clean() == 0
    assert store.read(session.id) is not None
    assert registry.entries()[0].forward_state is None
    result = CliRunner().invoke(cli, ["restart", "api"])
    assert result.exit_code == 1
    assert "api is still starting" in result.output


def test_two_commands_at_once_start_a_name_only_once(tmp_path) -> None:
    """The second waits for the first, then finds the name taken."""
    holding, release = threading.Event(), threading.Event()

    def first() -> None:
        with cli_module._claimed("api"):
            holding.set()
            release.wait(5)
            _record(tmp_path, "api", mode="forward", cwd=None, pid=None)

    thread = threading.Thread(target=first)
    thread.start()
    assert holding.wait(5)
    threading.Timer(0.1, release.set).start()

    with (
        pytest.raises(click.ClickException, match="just been started by another"),
        cli_module._claimed("api"),
    ):
        pytest.fail("started twice")
    thread.join()
    assert list(store.state_dir().glob("*.launch")) == []


def test_a_bridge_is_left_alone_while_its_name_is_being_started(
    tmp_path, monkeypatch
) -> None:
    old = _record(tmp_path, "api", mode="forward", cwd=None, pid=GONE,
                  bridge_project="localghost-forward-api", bridge_yaml="x")  # fmt: skip
    downs = []
    monkeypatch.setattr(
        store.subprocess,
        "run",
        lambda command, **o: downs.append(command) or CompletedProcess(command, 0),
    )
    with store._launch_lock("api"):
        # As another command holds it: neither waits, and neither forgets.
        assert store.reap() == 0
        assert store.clean() == 0
    assert (downs, store.read(old.id).bridge_project) == ([], old.bridge_project)

    # On record, but not yet with the bridge it has already brought up.
    _record(tmp_path, "api", mode="forward", cwd=None)
    store.reap()
    assert downs == []

    # A command starting the name itself may clear what was left behind.
    store.update(store.live("api").id, pid=GONE, identity="other")
    with store.launching("api"):
        store.reap()
    assert len(downs) == 1


def test_a_forward_that_never_started_is_not_brought_back(tmp_path, reboot) -> None:
    _record(tmp_path, "api", mode="forward", cwd=None, pid=None)
    reboot()

    assert _names() == []


# --- status


def test_status_lists_a_lost_session_with_no_registry_entry(
    tmp_path, reboot, monkeypatch
) -> None:
    _record(tmp_path, "shop", pid=GONE)
    registry.forget("shop")
    reboot()
    monkeypatch.setattr(cli_module, "proxy_is_running", lambda: False)

    result = CliRunner().invoke(cli, ["status"])

    assert "Running before the restart\nshop.localhost: " in result.stdout


@pytest.mark.parametrize("flags", [(), ("--json",)])
def test_status_tells_what_it_can_without_docker(
    tmp_path, reboot, monkeypatch, flags
) -> None:
    def no_docker():
        raise click.ClickException("Cannot connect to the Docker daemon")

    _record(tmp_path, "shop", pid=GONE)
    reboot()
    monkeypatch.setattr(cli_module, "proxy_is_running", no_docker)

    result = CliRunner().invoke(cli, ["status", *flags])

    assert result.exit_code == 1
    assert "Cannot connect to the Docker daemon" in result.stderr
    if flags:
        payload = json.loads(result.stdout)
        assert payload["hub"] == "unknown"
        assert payload["remembered"][0]["restorable"] is True
    else:
        assert "Hub: unknown" in result.stdout
        assert "Running before the restart" in result.stdout


def test_status_copes_with_a_compose_session_and_no_docker_at_all(
    tmp_path, monkeypatch
) -> None:
    def missing(command, **options):
        raise FileNotFoundError(command[0])

    _record(tmp_path, "shop", mode="compose", project="shop", pid=None)
    monkeypatch.setattr(store.subprocess, "run", missing)

    result = CliRunner().invoke(cli, ["status", "--json"])

    assert result.exit_code == 1
    assert "docker is required" in result.stderr
    assert json.loads(result.stdout)["remembered"][0]["name"] == "shop"


def test_status_lists_a_running_application_the_hub_has_dropped(
    tmp_path, monkeypatch
) -> None:
    for name in ("blog", "shop"):
        _record(tmp_path, name)
    monkeypatch.setattr(cli_module, "proxy_is_running", lambda: True)
    monkeypatch.setattr(
        cli_module, "active_routes", lambda: [Route("blog.localhost", "port 8000")]
    )
    monkeypatch.setattr(health, "ask", lambda hostname, *, secure: "not responding")
    monkeypatch.setattr(health, "STARTING_SECONDS", 0.0)

    result = CliRunner().invoke(cli, ["status"])

    dropped = result.stdout.partition("Running without a route\n")[2]
    assert dropped.startswith(f"shop.localhost: {tmp_path / 'shop'}  (not responding")
    assert "blog.localhost" not in dropped


def test_status_says_when_a_forward_has_no_route_because_it_waits(
    tmp_path, monkeypatch
) -> None:
    session = _record(tmp_path, "api", mode="forward", cwd=None)
    store.update(session.id, route="waiting: nothing is listening")
    monkeypatch.setattr(cli_module, "proxy_is_running", lambda: True)
    monkeypatch.setattr(cli_module, "active_routes", lambda: [])

    result = CliRunner().invoke(cli, ["status"])

    assert "api.localhost: → port 8000  (waiting)" in result.stdout


def test_saving_does_not_change_when_a_project_last_started(tmp_path) -> None:
    _record(tmp_path, "shop")
    (entry,) = registry.entries()
    registry.restore(replace(entry, last_started="2026-12-01T09:00:00+13:00"))

    registry.record("shop", tmp_path / "shop", "host")

    assert registry.entries()[0].last_started == "2026-12-01T09:00:00+13:00"
