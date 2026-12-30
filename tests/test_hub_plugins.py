"""The hub has its plugins in its container, so it starts without this package."""

import json
import shutil
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

import localghost.cli as cli_module
from localghost import hub_plugins

PACKAGED = Path(cli_module.__file__).with_name("traefik_plugin")
MODULES = "src/github.com/SmileyChris"


@pytest.fixture
def package(tmp_path) -> Path:
    folder = tmp_path / "package" / "traefik_plugin"
    (folder / "src" / "demo").mkdir(parents=True)
    (folder / "bootstrap.sh").write_text('#!/bin/sh\nexec "$@" # ünïcode\n')
    (folder / "src" / "demo" / "demo.go").write_text("package demo\n")
    (folder / "src" / "demo" / "demo_test.go").write_text("package demo\n")
    return folder


def in_the_container(said: str, service: str = "traefik") -> dict[str, str]:
    """What Compose makes of the file: the path of each plugin file, and its text."""
    file = json.loads(said)
    assert set(file["services"]) == {service}
    return {
        config["target"]: file["configs"][config["source"]]["content"].replace(
            "$$", "$"
        )
        for config in file["services"][service]["configs"]
    }


def label(package: Path) -> str:
    file = json.loads(hub_plugins.compose_file(package, "traefik"))
    (value,) = file["services"]["traefik"]["labels"].values()
    return value


def test_the_hub_gets_all_that_traefik_and_the_bootstrap_need() -> None:
    files = in_the_container(hub_plugins.compose_file(PACKAGED, "traefik"))

    assert files == {
        f"/plugins-local/{path.relative_to(PACKAGED).as_posix()}": path.read_text()
        for name in ("*.go", ".traefik.yml", "bootstrap.sh")
        for path in PACKAGED.rglob(name)
        if not path.name.endswith("_test.go")
    }
    for name in ("ca", "tailnet-ca", "client", "fallback", "bootstrap"):
        folder = f"/plugins-local/{MODULES}/traefik-localghost-{name}"
        assert f"{folder}/.traefik.yml" in files
    assert "/plugins-local/bootstrap.sh" in files


def test_compose_sees_no_variables_in_the_plugins(package) -> None:
    said = hub_plugins.compose_file(package, "traefik")

    assert 'exec \\"$$@\\" # ünïcode' in said
    assert in_the_container(said)["/plugins-local/bootstrap.sh"] == (
        package / "bootstrap.sh"
    ).read_text()


def test_changed_plugins_replace_the_hub(package, tmp_path) -> None:
    before = label(package)

    # Nothing in the container is another for these.
    (package / "src" / "demo" / "demo_test.go").write_text("package demo // more\n")
    assert label(package) == before
    # Vim and Emacs leave these while a file is open in them.
    (package / "src" / "demo" / ".demo.go.swp").write_bytes(b"b0VIM\xff\x00")
    (package / "src" / "demo" / ".#demo.go").symlink_to("someone@somewhere.1")
    assert label(package) == before
    elsewhere = shutil.copytree(package, tmp_path / "uvx" / "plugins", symlinks=True)
    assert label(elsewhere) == before

    (package / "src" / "demo" / "demo.go").write_text("package demo // changed\n")
    changed = label(package)
    (package / "src" / "demo" / "demo.go").rename(package / "src" / "demo" / "new.go")
    renamed = label(package)
    assert len({before, changed, renamed}) == 3


class Docker:
    """Notes the arguments and the input of each Compose command."""

    def __init__(self, monkeypatch) -> None:
        self.commands: dict[str, list[str]] = {}
        self.inputs: dict[str, str | bytes | None] = {}
        monkeypatch.setattr(cli_module.subprocess, "run", self.run)

    def run(self, command, **kwargs):
        if command[:2] == ["docker", "ps"]:
            running = "traefik 1111\tUp 2 days (healthy)\tlocalghost\ttraefik:v1\n"
            return CompletedProcess(command, 0, running, "")
        if command[:2] == ["docker", "compose"]:
            actions = {"up", "down", "run", "config"}
            action = next(filter(actions.__contains__, command))
            self.commands[action] = command
            self.inputs[action] = kwargs.get("input")
        return CompletedProcess(command, 0, "", "")

    def files(self, action: str) -> list[str]:
        command = self.commands[action]
        return [
            Path(value).name
            for option, value in zip(command, command[1:], strict=False)
            if option == "--file"
        ]


def test_the_hub_is_started_with_its_plugins(monkeypatch) -> None:
    docker = Docker(monkeypatch)

    cli_module._run_proxy("up")

    # Last, for what it adds to the service that the packaged file defines.
    assert docker.files("up") == ["proxy_compose.yaml", "-"]
    assert docker.inputs["up"] == hub_plugins.compose_file(PACKAGED, "traefik")
    # Whether the hub is up to date depends on them, too.
    assert docker.files("config") == docker.files("up")
    assert docker.inputs["config"] == docker.inputs["up"]


def test_stopping_the_hub_needs_no_plugins(monkeypatch) -> None:
    docker = Docker(monkeypatch)

    cli_module._run_proxy("down")

    assert docker.files("down") == ["proxy_compose.yaml"]
    assert docker.inputs["down"] is None


@pytest.mark.parametrize(
    "bootstrap",
    [
        lambda: cli_module._bootstrap_public_root(),
        lambda: cli_module._bootstrap_tailnet_root("tail1234"),
    ],
    ids=["localhost", "tailnet"],
)
def test_the_bootstrap_has_the_plugins_too(monkeypatch, bootstrap) -> None:
    docker = Docker(monkeypatch)
    root = SimpleNamespace(pem=b"public root")
    monkeypatch.setattr(cli_module.PublicCertificate, "parse", lambda said: root)

    assert bootstrap() is root

    assert docker.files("run")[-1] == "-"
    said = docker.inputs["run"].decode()
    assert "/plugins-local/bootstrap.sh" in in_the_container(said, "bootstrap")
