import json
import threading
from pathlib import Path
from subprocess import CompletedProcess

import pytest
from click.testing import CliRunner

from localghost import cli as cli_module
from localghost import registry
from localghost.cli import cli


def test_record_writes_entry_file(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path / "blog", "django")
    payload = json.loads((tmp_path / "registry" / "blog.json").read_text())
    assert payload["hostname"] == "blog.localhost"
    assert payload["name"] == "blog"
    assert payload["directory"] == str(tmp_path / "blog")
    assert payload["type"] == "django"
    # ISO-8601 with offset, parseable by Go's RFC3339.
    assert "T" in payload["last_started"]


def test_record_overwrites_and_refreshes(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path / "old", "django")
    registry.record("blog", tmp_path / "new", "compose")
    entries = registry.entries()
    assert len(entries) == 1
    assert entries[0].directory == str(tmp_path / "new")
    assert entries[0].type == "compose"


def test_record_keeps_the_full_path_of_a_relative_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "app").mkdir()
    monkeypatch.chdir(tmp_path)

    registry.record("app", Path("app"), "html")

    assert registry.entries()[0].directory == str((tmp_path / "app").resolve())


def test_entries_skips_unreadable_files(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("good", tmp_path, "vite")
    (tmp_path / "registry" / "bad.json").write_text("{not json")
    entries = registry.entries()
    assert [e.name for e in entries] == ["good"]


def _damage(entry, values):
    path = registry.registry_dir() / f"{entry}.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **values}))


@pytest.mark.parametrize("damage", [{"name": 5}, {"directory": 5}], ids=str)
def test_entries_skips_values_of_the_wrong_type(tmp_path, monkeypatch, damage):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("bad", tmp_path, "vite")
    registry.record("good", tmp_path, "vite")
    _damage("bad", damage)

    assert [e.name for e in registry.entries()] == ["good"]


@pytest.mark.parametrize("flags", ["x", {"root": 5}, {"command": [5]}], ids=str)
def test_flags_of_the_wrong_type_count_as_none(tmp_path, monkeypatch, flags):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path, "vite", flags=registry.RunFlags(root="app"))
    _damage("blog", {"flags": flags})

    assert [e.flags for e in registry.entries()] == [registry.RunFlags()]


@pytest.mark.parametrize("port", [-1, 0, 65536, True, "80", 80.5])
def test_what_can_not_be_a_port_counts_as_none(tmp_path, monkeypatch, port):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path, "vite")
    _damage("blog", {"flags": {"root": "app", "port": port}})

    assert [e.flags for e in registry.entries()] == [registry.RunFlags(root="app")]


def test_an_entry_outlives_a_start_time_that_is_none(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path, "vite")
    _damage("blog", {"last_started": None})

    assert [e.name for e in registry.entries()] == ["blog"]


def test_entries_empty_when_directory_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    assert registry.entries() == []


def test_forget_removes_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path, "django")
    assert registry.forget("blog") is True
    assert registry.forget("blog") is False
    assert registry.entries() == []


def test_forget_rejects_path_traversal(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    escape_target = tmp_path / "escape.json"
    escape_target.write_text("not a registry entry")
    assert registry.forget("../escape") is False
    assert escape_target.exists()


def test_forget_all(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("a", tmp_path, "django")
    registry.record("b", tmp_path, "vite")
    assert registry.forget_all() == 2
    assert registry.entries() == []


def test_each_write_uses_its_own_temp_file(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    sources = []
    real = Path.replace

    def spy(self, target):
        sources.append(self.name)
        return real(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    registry.record("blog", tmp_path, "django")
    registry.record("blog", tmp_path, "django")

    assert len(sources) == 2 and len(set(sources)) == 2
    assert "blog.tmp" not in sources
    assert [p.name for p in (tmp_path / "registry").iterdir()] == ["blog.json"]


def _in_the_middle_of(change, other, monkeypatch):
    """Make `other` once `change` has read the entry, before it writes it back."""
    others = []
    real = Path.replace

    def replace(self, target):
        if not others:
            others.append(threading.Thread(target=other))
            others[0].start()
            # It may well have to wait until `change` is done.
            others[0].join(0.2)
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    change()
    others[0].join(5)


def _detach():
    registry.update("blog", detached=True)


def _stop_forward():
    registry.set_forward_state("blog", "stopped")


@pytest.mark.parametrize("detached_first", [True, False])
def test_changes_made_at_once_to_a_forward_are_both_kept(monkeypatch, detached_first):
    # As `sessions stop` and the terminal that follows the forward make them.
    registry.record_forward("blog", 4000, detached=False)
    pair = (_detach, _stop_forward) if detached_first else (_stop_forward, _detach)

    _in_the_middle_of(*pair, monkeypatch)

    [entry] = registry.entries()
    assert (entry.detached, entry.forward_state) == (True, "stopped")


@pytest.mark.parametrize("detached_first", [True, False])
def test_a_save_at_once_with_a_detach_keeps_both(tmp_path, monkeypatch, detached_first):
    registry.record("blog", tmp_path, "vite", detached=False)

    def save():
        registry.record("blog", tmp_path, "custom")

    pair = (_detach, save) if detached_first else (save, _detach)
    _in_the_middle_of(*pair, monkeypatch)

    [entry] = registry.entries()
    assert (entry.detached, entry.type) == (True, "custom")


def test_a_forward_started_anew_is_not_undone_by_a_change_to_the_old(monkeypatch):
    registry.record_forward("blog", 4000, detached=True)

    def start():
        registry.record_forward("blog", 5000, detached=True)

    _in_the_middle_of(_stop_forward, start, monkeypatch)

    [entry] = registry.entries()
    assert entry.flags.port == 5000


def test_a_forgotten_entry_is_not_written_back_by_a_late_change(monkeypatch):
    registry.record_forward("blog", 4000, detached=False)

    _in_the_middle_of(_detach, lambda: registry.forget("blog"), monkeypatch)

    assert list(registry.registry_dir().iterdir()) == []


def test_nothing_is_made_for_a_name_that_is_not_remembered():
    _detach()
    _stop_forward()
    assert registry.forget("blog") is False

    assert not registry.registry_dir().exists()


def test_record_warns_instead_of_raising(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    (tmp_path / "registry").write_text("a file, not a directory")
    registry.record("blog", tmp_path, "django")  # must not raise


def test_forget_command_removes_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path, "django")
    result = CliRunner().invoke(cli, ["forget", "blog"])
    assert result.exit_code == 0
    assert "blog" in result.output
    assert registry.entries() == []


def test_forget_unknown_name_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    result = CliRunner().invoke(cli, ["forget", "nothing"])
    assert result.exit_code != 0
    assert "no remembered project 'nothing'" in result.output
    assert "List them with: localghost sessions" in result.output


def test_forget_all_command(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("a", tmp_path, "django")
    registry.record("b", tmp_path, "vite")
    result = CliRunner().invoke(cli, ["forget", "--all"])
    assert result.exit_code == 0
    assert registry.entries() == []


def test_forget_requires_name_missing_or_all(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path, "django")
    result = CliRunner().invoke(cli, ["forget"])
    assert result.exit_code != 0
    assert "give a project name, --missing, or --all" in result.output
    assert "blog" not in result.output


def test_project_name_completion_filters_by_prefix(tmp_path):
    registry.record("blog", tmp_path, "django")
    registry.record("shop", tmp_path, "compose")

    assert cli_module._complete_project_name(None, None, "bl") == ["blog"]
    assert sorted(cli_module._complete_project_name(None, None, "")) == [
        "blog",
        "shop",
    ]


def test_project_name_completion_survives_a_broken_registry(monkeypatch):
    def explode():
        raise OSError("registry unreadable")

    monkeypatch.setattr("localghost.cli.registry.entries", explode)

    assert cli_module._complete_project_name(None, None, "") == []


# -- recording wiring: `save` and `run` -------------------------------------


def test_save_host_type_records_registry_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("localghost.runner.shutil.which", lambda _: "/usr/bin/php")
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("index.php").touch()
        result = runner.invoke(
            cli,
            ["save", "--no-input", "--type", "php", "--port", "3000"],
            env={"COMPOSE_PROJECT_NAME": "sample-project"},
        )
        assert result.exit_code == 0, result.output
    saved = registry.entries()
    assert len(saved) == 1
    assert saved[0].type == "php"


def test_save_dry_run_records_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("localghost.runner.shutil.which", lambda _: "/usr/bin/php")
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("index.php").touch()
        result = runner.invoke(
            cli,
            [
                "save",
                "--no-input",
                "--dry-run",
                "--type",
                "php",
                "--port",
                "3000",
            ],
            env={"COMPOSE_PROJECT_NAME": "sample-project"},
        )
        assert result.exit_code == 0, result.output
    assert registry.entries() == []


def test_save_compose_via_files_records_registry_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(
        "localghost.cli.resolve_compose",
        lambda files: {
            "name": "sample-project",
            "networks": {"default": {"name": "sample-project_default"}},
            "services": {"web": {"expose": [8000], "networks": {"default": None}}},
        },
    )
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("compose.yaml").write_text("services: {}\n", encoding="utf-8")
        result = runner.invoke(
            cli,
            ["save", "--type", "compose", "--no-input", "--file", "compose.yaml"],
            env={"COMPOSE_PROJECT_NAME": "sample-project"},
        )
        assert result.exit_code == 0, result.output
    saved = registry.entries()
    assert len(saved) == 1
    assert saved[0].name == "sample-project"
    assert saved[0].type == "compose"


def test_save_dockerfile_records_registry_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        result = runner.invoke(
            cli,
            ["save", "--type", "dockerfile", "--no-input", "--port", "8000"],
            env={"COMPOSE_PROJECT_NAME": "sample-project"},
        )
        assert result.exit_code == 0, result.output
    saved = registry.entries()
    assert len(saved) == 1
    assert saved[0].type == "dockerfile"


def test_run_host_type_records_registry_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("localghost.cli.find_route_collision", lambda name: None)
    monkeypatch.setattr("localghost.cli.execute", lambda *args, **kwargs: 0)
    result = CliRunner().invoke(
        cli, ["run", "--name", "demo", "--port", "3000", "--", "echo"]
    )
    assert result.exit_code == 0, result.output
    saved = registry.entries()
    assert len(saved) == 1
    assert saved[0].name == "demo"
    assert saved[0].type == "custom"


def test_run_dry_run_records_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(
        "localghost.cli.find_route_collision",
        lambda name: (_ for _ in ()).throw(AssertionError("inspected Docker")),
    )
    monkeypatch.setattr(
        "localghost.cli.execute",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("ran")),
    )
    result = CliRunner().invoke(
        cli, ["run", "--dry-run", "--name", "demo", "--port", "3000", "--", "echo"]
    )
    assert result.exit_code == 0, result.output
    assert registry.entries() == []


def test_run_compose_records_registry_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    (tmp_path / "compose.yaml").write_text("services: {}\n")
    monkeypatch.setattr(
        "localghost.cli.resolve_compose",
        lambda files, **kwargs: {
            "name": "demo",
            "networks": {"localghost": {"external": True}},
            "services": {
                "web": {
                    "labels": {"traefik.enable": "true"},
                    "networks": {"localghost": None},
                }
            },
        },
    )
    monkeypatch.setattr("localghost.cli._run_proxy", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "localghost.cli.subprocess.run",
        lambda command, **kwargs: CompletedProcess(command, 0),
    )
    result = CliRunner().invoke(
        cli, ["run", "-C", str(tmp_path), "--type", "compose", "--name", "demo"]
    )
    assert result.exit_code == 0, result.output
    saved = registry.entries()
    assert len(saved) == 1
    assert saved[0].name == "demo"
    assert saved[0].type == "compose"


def test_summon_lists_remembered_projects(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path / "blog", "django")
    result = CliRunner().invoke(cli, ["summon"])
    assert result.exit_code == 0
    assert "blog.localhost" in result.output
    assert "django" in result.output


def test_summon_with_nothing_remembered(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    result = CliRunner().invoke(cli, ["summon"])
    assert result.exit_code == 0
    assert "Nothing remembered" in result.output


def test_summon_unknown_name_fails_and_hints(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path / "blog", "django")
    result = CliRunner().invoke(cli, ["summon", "blgo"])
    assert result.exit_code != 0
    assert "no remembered project 'blgo'; did you mean blog?" in result.output


def test_summon_missing_directory_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("gone", tmp_path / "nope", "vite")
    result = CliRunner().invoke(cli, ["summon", "gone"])
    assert result.exit_code != 0
    assert "no longer exists" in result.output
    assert "localghost sessions forget gone" in result.output


def test_summon_runs_project_from_remembered_directory(tmp_path, monkeypatch):
    from localghost import cli as cli_module

    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    project = tmp_path / "blog"
    project.mkdir()
    registry.record("blog", project, "django")
    captured = {}
    monkeypatch.setattr(
        cli_module.run, "callback", lambda **kwargs: captured.update(kwargs)
    )
    result = CliRunner().invoke(cli, ["summon", "blog"])
    assert result.exit_code == 0, result.output
    assert captured["working_directory"] == project


def test_summon_forwards_flags_to_run(tmp_path, monkeypatch):
    from localghost import cli as cli_module

    project = tmp_path / "blog"
    project.mkdir()
    registry.record("blog", project, "django")
    captured = {}
    monkeypatch.setattr(
        cli_module.run, "callback", lambda **kwargs: captured.update(kwargs)
    )

    result = CliRunner().invoke(
        cli, ["summon", "blog", "--detach", "-p", "9000"]
    )

    assert result.exit_code == 0, result.output
    assert captured["working_directory"] == project
    assert captured["detach"] is True
    assert captured["port"] == 9000


def test_summon_rejects_directory_override(tmp_path):
    registry.record("blog", tmp_path, "django")

    result = CliRunner().invoke(cli, ["summon", "blog", "-C", str(tmp_path)])

    assert result.exit_code != 0
    assert "no such option" in result.output.lower()


def test_summon_bare_uses_picker_on_tty(tmp_path, monkeypatch):
    from localghost import cli as cli_module

    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    project = tmp_path / "blog"
    project.mkdir()
    registry.record("blog", project, "django")
    entry = registry.entries()[0]
    monkeypatch.setattr(cli_module, "_restart_interactive", lambda: True)
    picked = {}
    monkeypatch.setattr(
        cli_module.picker,
        "pick",
        lambda entries, **callbacks: picked.setdefault("entries", entries) and entry
        or entry,
    )
    captured = {}
    monkeypatch.setattr(
        cli_module.run, "callback", lambda **kwargs: captured.update(kwargs)
    )
    result = CliRunner().invoke(cli, ["summon", "--detach"])
    assert result.exit_code == 0, result.output
    assert captured["working_directory"] == project
    assert captured["detach"] is True


def test_summon_bare_picker_cancelled_runs_nothing(tmp_path, monkeypatch):
    from localghost import cli as cli_module

    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path / "blog", "django")
    monkeypatch.setattr(cli_module, "_restart_interactive", lambda: True)
    monkeypatch.setattr(cli_module.picker, "pick", lambda entries, **callbacks: None)
    captured = {}
    monkeypatch.setattr(
        cli_module.run, "callback", lambda **kwargs: captured.update(kwargs)
    )
    result = CliRunner().invoke(cli, ["summon"])
    assert result.exit_code == 0, result.output
    assert captured == {}


def test_restore_preserves_original_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path / "blog", "django")
    original = registry.entries()[0]
    assert registry.forget("blog")
    registry.restore(original)
    assert registry.entries() == [original]


def test_record_keeps_isolation_across_a_save(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    registry.record("blog", tmp_path, "django", detached=False, isolated=True)
    # A save says nothing about how the project runs, so the hub page should
    # keep showing how it last did.
    registry.record("blog", tmp_path, "django")

    [entry] = registry.entries()
    assert entry.isolated is True
