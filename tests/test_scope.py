"""Background processes get a systemd scope of their own where one exists."""

from __future__ import annotations

import pytest

from localghost import scope

# The conftest swaps `scope._available` out for every test; keep the real one.
PROBE = scope._available.__wrapped__


def test_command_is_left_alone_without_a_user_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scope, "_available", lambda: False)

    assert scope.own_scope(["app", "--flag"], "web") == ["app", "--flag"]


def test_command_runs_in_its_own_scope_with_a_unique_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scope, "_available", lambda: True)

    first = scope.own_scope(["app", "--flag"], "web")
    second = scope.own_scope(["app", "--flag"], "web")

    assert first[:5] == ["systemd-run", "--user", "--scope", "--quiet", "--collect"]
    assert first[-3:] == ["--", "app", "--flag"]
    unit = next(arg for arg in first if arg.startswith("--unit="))
    assert unit.startswith("--unit=localghost-web-")
    # A restart must not collide with the scope of the run it replaces.
    assert unit != next(arg for arg in second if arg.startswith("--unit="))


def test_unit_name_is_made_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scope, "_available", lambda: True)

    command = scope.own_scope(["app"], "my app/v2!")

    assert next(a for a in command if a.startswith("--unit=")).startswith(
        "--unit=localghost-my-app-v2-"
    )


def test_needs_a_runtime_directory_with_a_manager_socket(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    probe = PROBE
    monkeypatch.setattr(scope.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    assert probe() is False
    (tmp_path / "systemd").mkdir()
    (tmp_path / "systemd" / "private").touch()
    assert probe() is True
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert probe() is False
