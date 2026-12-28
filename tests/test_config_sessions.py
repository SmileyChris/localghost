import json
from pathlib import Path
from subprocess import CompletedProcess

import click
import pytest

from localghost import cli as cli_module
from localghost import sessions as session_store
from localghost.config import (
    RunConfig,
    load_config,
    render_run_config,
    write_run_config,
)
from localghost.sessions import create, sessions


def test_config_loads_argv_and_preserves_other_tables(tmp_path: Path):
    path = tmp_path / ".localghost.toml"
    path.write_text(
        '[project]\nlabel = "keep"\n\n[run]\nport = 8080\n'
        'command = ["./server", "--port", "{port}"]\n'
    )
    config = load_config(path)
    assert config.port == 8080
    assert config.command == ("./server", "--port", "{port}")
    rendered = render_run_config(RunConfig(type="compose", port=9000), path.read_text())
    assert 'label = "keep"' in rendered
    assert "port = 9000" in rendered


def test_config_update_requires_extend_noninteractive_and_backups(tmp_path: Path):
    path = tmp_path / ".localghost.toml"
    path.write_text('[other]\nvalue = "keep"\n')
    with pytest.raises(click.ClickException, match="--extend"):
        write_run_config(path, RunConfig(type="compose"))
    backup = write_run_config(path, RunConfig(type="compose"), extend=True)
    assert backup and backup.read_text() == '[other]\nvalue = "keep"\n'
    assert load_config(path).type == "compose"


def test_config_that_is_not_utf8_is_named(tmp_path: Path):
    path = tmp_path / ".localghost.toml"
    path.write_bytes(b'[run]\nname = "caf\xe9"\n')

    with pytest.raises(click.ClickException, match="could not read .*localghost.toml"):
        load_config(path)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('[run]\nmode = "other"\n', "mode"),
        ('[run]\nframework = "django"\n', "rename it to \\[run\\].type"),
        ('[run]\ntype = "other"\n', "must be"),
        ('[run]\nport = true\n', "port"),
        ('[run]\ncommand = "server --port 80"\n', "argv array"),
        ('[run]\nprot = 8000\n', "unknown"),
    ],
)
def test_config_rejects_invalid_or_misspelled_values(tmp_path, content, message):
    path = tmp_path / ".localghost.toml"
    path.write_text(content)

    with pytest.raises(click.ClickException, match=message):
        load_config(path)


@pytest.mark.parametrize(
    "run_type", ["django", "vite", "astro", "cakephp", "laravel"]
)
def test_config_accepts_every_type_the_runner_supports(tmp_path, run_type):
    path = tmp_path / ".localghost.toml"
    path.write_text(f'[run]\ntype = "{run_type}"\n')

    assert load_config(path).type == run_type


@pytest.mark.parametrize("value", ["compose", "django", "cakephp", "php"])
def test_config_accepts_every_supported_type(tmp_path, value):
    path = tmp_path / ".localghost.toml"
    path.write_text(f'[run]\ntype = "{value}"\n')

    assert load_config(path).type == value


def test_config_rejects_dockerfile_as_a_run_type(tmp_path):
    """dockerfile is save-only: `run` never runs it directly. Before the
    fix, [run].type was validated against every type save knows about
    (including dockerfile), so a bad value passed config load only to fail
    later, mid-`run`, inside build_plan's pinned branch with a confusing
    "detected nothing there" -- naming a directory that does hold a
    Dockerfile, and suggesting --root when none was ever passed."""
    path = tmp_path / ".localghost.toml"
    path.write_text('[run]\ntype = "dockerfile"\n')

    with pytest.raises(click.ClickException, match="must be"):
        load_config(path)


def test_config_rejects_mode_with_the_migration(tmp_path):
    path = tmp_path / ".localghost.toml"
    path.write_text('[run]\nmode = "compose"\n')

    with pytest.raises(click.ClickException) as error:
        load_config(path)

    assert 'type = "compose"' in str(error.value)


def test_config_rejects_host_mode_with_the_migration(tmp_path):
    path = tmp_path / ".localghost.toml"
    path.write_text('[run]\nmode = "host"\n')

    with pytest.raises(click.ClickException, match="remove the key"):
        load_config(path)


def test_config_reads_a_root(tmp_path):
    path = tmp_path / ".localghost.toml"
    path.write_text('[run]\nroot = "backend"\n')

    assert load_config(path).root == "backend"


def test_config_rejects_a_non_string_root(tmp_path):
    path = tmp_path / ".localghost.toml"
    path.write_text("[run]\nroot = 5\n")

    with pytest.raises(click.ClickException, match="non-empty string"):
        load_config(path)


def test_config_reports_unreadable_toml(tmp_path):
    path = tmp_path / ".localghost.toml"
    path.write_text("[run\nport = 8080\n")

    with pytest.raises(click.ClickException, match="could not read"):
        load_config(path)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("run = 5\n", r"\[run\] must be a table"),
        ('[run]\nname = ""\n', "non-empty string"),
        ("[run]\nname = 5\n", "non-empty string"),
    ],
)
def test_config_rejects_a_malformed_run_table(tmp_path, content, message):
    path = tmp_path / ".localghost.toml"
    path.write_text(content)

    with pytest.raises(click.ClickException, match=message):
        load_config(path)


def test_missing_config_is_empty(tmp_path):
    assert load_config(tmp_path / "absent.toml") == RunConfig()


def test_writing_a_new_config_makes_no_backup(tmp_path):
    path = tmp_path / ".localghost.toml"

    assert write_run_config(path, RunConfig(type="compose", port=3000)) is None
    assert load_config(path).port == 3000


def test_repeated_writes_rotate_backups(tmp_path):
    path = tmp_path / ".localghost.toml"
    path.write_text('[run]\nport = 1000\n')
    write_run_config(path, RunConfig(port=2000), extend=True)

    second = write_run_config(path, RunConfig(port=3000), extend=True)

    assert second is not None and second.name == ".localghost.toml.bak.1"
    assert load_config(path).port == 3000


def test_rendered_config_escapes_control_characters(tmp_path):
    rendered = render_run_config(
        RunConfig(type="compose", command=("server", "line\nvalue"))
    )
    path = tmp_path / ".localghost.toml"
    path.write_text(rendered)

    assert load_config(path).command == ("server", "line\nvalue")


def test_session_metadata_is_filesystem_backed(tmp_path: Path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(state))
    session = create(
        mode="host",
        name="demo",
        port=8080,
        cwd=tmp_path,
        command=("server",),
        log=tmp_path / "run.log",
        pid=999999,
    )
    assert sessions()[0].id == session.id
    data = json.loads(next((state / "sessions").glob("*.json")).read_text())
    assert data["command"] == ["server"]


def test_unreadable_session_metadata_is_reported_not_silently_dropped(
    tmp_path, monkeypatch, capsys
):
    """A corrupt record must not make a running application invisible."""
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "state"))
    good = create(
        mode="host",
        name="good",
        port=8080,
        cwd=tmp_path,
        command=("server",),
        log=tmp_path / "good.log",
        pid=None,
    )
    (session_store.state_dir() / "broken.json").write_text("{not json")

    listed = sessions()

    assert [item.id for item in listed] == [good.id]
    assert "broken.json" in capsys.readouterr().err


@pytest.mark.parametrize(
    "damage",
    [{"pid": "8000"}, {"name": None}, {"cwd": None}, {"log": 5}],
    ids=str,
)
def test_a_record_with_a_value_of_the_wrong_type_is_reported(
    tmp_path, monkeypatch, capsys, damage
):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "state"))
    session = create(
        mode="host",
        name="shop",
        port=8080,
        cwd=tmp_path,
        command=("server",),
        log=None,
        pid=None,
    )
    path = session_store.state_dir() / f"{session.id}.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **damage}))

    assert sessions() == []

    (field, value), *_ = damage.items()
    assert f"{path.name}: {field} can't be {json.dumps(value)}" in " ".join(
        capsys.readouterr().err.split()
    )


def test_what_a_record_can_do_without_need_not_be_of_the_right_type(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "state"))
    session = create(
        mode="host",
        name="shop",
        port=8080,
        cwd=tmp_path,
        command=("server",),
        log=None,
        pid=None,
    )
    path = session_store.state_dir() / f"{session.id}.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "routed": [5]}))

    assert [item.routed for item in sessions()] == [()]


def test_stop_keeps_the_record_when_the_process_survives(tmp_path, monkeypatch):
    """Unlinking a surviving session would orphan the process beyond recovery."""
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "state"))
    session = create(
        mode="host",
        name="stubborn",
        port=8080,
        cwd=tmp_path,
        command=("server",),
        log=tmp_path / "run.log",
        pid=4321,
    )
    clock = iter(range(0, 1000))
    monkeypatch.setattr(session_store, "alive", lambda item: True)
    monkeypatch.setattr(session_store.os, "killpg", lambda pid, signum: None)
    monkeypatch.setattr(session_store.time, "monotonic", lambda: float(next(clock)))
    monkeypatch.setattr(session_store.time, "sleep", lambda seconds: None)

    with pytest.raises(click.ClickException, match="did not stop"):
        session_store.stop(session)

    assert [item.id for item in sessions()] == [session.id]


def test_session_state_follows_xdg_state_home(tmp_path, monkeypatch):
    """Sessions must share the state directory documented in operations.md."""
    monkeypatch.delenv("LOCALGHOST_STATE_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))

    assert session_store.state_dir() == tmp_path / "xdg" / "localghost" / "sessions"
    assert cli_module._state_directory() == tmp_path / "xdg" / "localghost"


def test_localghost_state_dir_overrides_xdg_state_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "explicit"))

    assert session_store.state_dir() == tmp_path / "explicit" / "sessions"
    assert cli_module._state_directory() == tmp_path / "explicit"


def test_detached_bridge_cleanup_reuses_stored_compose_yaml(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "state"))
    session = create(
        mode="host",
        name="demo",
        port=8080,
        cwd=tmp_path,
        command=("server",),
        log=tmp_path / "run.log",
        pid=None,
        bridge_project="bridge-project",
        bridge_yaml="services:\n  bridge: {}\n",
    )
    calls = []
    monkeypatch.setattr(
        session_store.subprocess,
        "run",
        lambda command, **kwargs: (
            calls.append((command, kwargs)) or CompletedProcess(command, 0, "", "")
        ),
    )

    session_store.stop(session)

    command, kwargs = calls[0]
    assert command == [
        "docker",
        "compose",
        "--project-name",
        "bridge-project",
        "--file",
        "-",
        "down",
        "--remove-orphans",
    ]
    assert kwargs["input"] == "services:\n  bridge: {}\n"
    assert not sessions()


def test_isolate_round_trips_and_must_be_a_boolean(tmp_path):
    path = tmp_path / ".localghost.toml"
    path.write_text(render_run_config(RunConfig(port=8000, isolate=True)))
    assert load_config(path).isolate is True

    path.write_text('[run]\nisolate = "yes"\n')
    with pytest.raises(click.ClickException, match="isolate"):
        load_config(path)


def test_local_config_overrides_shared_keys(tmp_path: Path):
    (tmp_path / ".localghost.toml").write_text('[run]\nname = "app"\nport = 8080\n')
    (tmp_path / ".localghost.local.toml").write_text("[run]\nport = 9090\n")
    config = load_config(tmp_path / ".localghost.toml")
    assert (config.name, config.port) == ("app", 9090)
    (tmp_path / ".localghost.toml").unlink()
    assert load_config(tmp_path / ".localghost.toml").port == 9090
