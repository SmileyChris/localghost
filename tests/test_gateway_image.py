"""The tailnet gateway's image is downloaded, or built here when it can't be."""

import re
import shutil
from pathlib import Path
from subprocess import CompletedProcess

import pytest

import localghost.cli as cli_module
from localghost.gateway_image import image_name
from localghost.tailscale import TailscaleError, TailscaleState

SOURCES = Path(cli_module.__file__).parent / "tailscale_gateway"
SHARED = TailscaleState("example.com", "tail1234", ("100.64.0.1",), {})


@pytest.fixture
def sources(tmp_path) -> Path:
    return shutil.copytree(SOURCES, tmp_path / "sources")


def test_the_image_comes_from_the_repositorys_own_registry() -> None:
    assert re.fullmatch(
        r"ghcr\.io/smileychris/localghost-tailscale-gateway:[0-9a-f]{12}",
        image_name(SOURCES),
    )


def copied_into_the_image() -> list[str]:
    copies = re.findall(
        r"^COPY (?!--from)(.+) \S+$", (SOURCES / "Dockerfile").read_text(), re.MULTILINE
    )
    return [name for names in copies for name in names.split()]


@pytest.mark.parametrize("name", ["Dockerfile", *copied_into_the_image()])
def test_an_edited_source_makes_it_another_image(sources, name) -> None:
    with (sources / name).open("a") as file:
        file.write("\n")

    assert image_name(sources) != image_name(SOURCES)


@pytest.mark.parametrize("name", ["page.html", "dns/names.go"])
def test_a_new_source_makes_it_another_image(sources, name) -> None:
    (sources / name).parent.mkdir(exist_ok=True)
    (sources / name).write_text("")

    assert image_name(sources) != image_name(SOURCES)


@pytest.mark.parametrize(
    "name",
    [
        "main_test.go",
        "dns/names_test.go",
        # What `go build` and an editor leave in a checkout.
        "localghost-tailscale-gateway",
        ".idea/workspace.xml",
    ],
)
def test_what_does_not_go_into_the_image_leaves_it_the_same(sources, name) -> None:
    (sources / name).parent.mkdir(exist_ok=True)
    (sources / name).write_bytes(b"\x7fELF\xff")

    assert image_name(sources) == image_name(SOURCES)


class Docker:
    """Has the images it is given, and notes what it is asked to do."""

    def __init__(self, *failing: str, has_image: bool = False) -> None:
        self.failing = failing if has_image else ("inspect", *failing)
        self.commands: list[list[str]] = []
        self.environments: list[dict[str, str] | None] = []

    def run(self, command, **kwargs):
        self.commands.append(command)
        self.environments.append(kwargs.get("env"))
        failed = any(step in command for step in self.failing)
        return CompletedProcess(command, int(failed), b"", b"no space" * failed)

    @property
    def steps(self) -> list[str]:
        return [
            step
            for command in self.commands
            for step in ("inspect", "pull", "build")
            if step in command
        ]


def test_an_image_that_is_here_is_not_downloaded_again(monkeypatch) -> None:
    docker = Docker(has_image=True)
    monkeypatch.setattr(cli_module.subprocess, "run", docker.run)

    cli_module._ensure_gateway_image("tail1234")

    assert docker.commands == [["docker", "image", "inspect", image_name(SOURCES)]]


def test_a_missing_image_is_downloaded(monkeypatch, capsys) -> None:
    docker = Docker()
    monkeypatch.setattr(cli_module.subprocess, "run", docker.run)

    cli_module._ensure_gateway_image("tail1234")

    assert docker.steps == ["inspect", "pull"]
    assert docker.commands[-1][-1] == image_name(SOURCES)
    assert capsys.readouterr().out == ""


def test_an_image_that_cannot_be_downloaded_is_built_here(monkeypatch, capsys) -> None:
    docker = Docker("pull")
    monkeypatch.setattr(cli_module.subprocess, "run", docker.run)

    cli_module._ensure_gateway_image("tail1234")

    assert docker.steps == ["inspect", "pull", "build"]
    build = docker.commands[-1]
    # Traefik's own image isn't built.
    assert build[-2:] == ["build", "tailscale-gateway"]
    assert any("proxy_compose_tailscale.yaml" in item for item in build)
    environment = docker.environments[-1]
    assert environment is not None
    assert environment["LOCALGHOST_GATEWAY_IMAGE"] == image_name(SOURCES)
    assert environment["LOCALGHOST_TAILSCALE_SUFFIX"] == "tail1234"
    # It takes a minute or more, so it says why.
    assert "building it here" in capsys.readouterr().out


def test_a_gateway_that_cannot_be_built_either_is_reported(monkeypatch) -> None:
    docker = Docker("pull", "build")
    monkeypatch.setattr(cli_module.subprocess, "run", docker.run)

    with pytest.raises(TailscaleError, match="no space"):
        cli_module._ensure_gateway_image("tail1234")


def test_getting_the_image_requires_docker(monkeypatch) -> None:
    def missing(command, **kwargs):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(cli_module.subprocess, "run", missing)

    with pytest.raises(TailscaleError, match="docker is required"):
        cli_module._ensure_gateway_image("tail1234")


@pytest.mark.parametrize("rebuild", [False, True])
def test_a_start_leaves_the_image_to_compose(monkeypatch, rebuild) -> None:
    """Compose downloads what isn't there, and builds what it can't download."""
    docker = Docker()
    monkeypatch.setattr(cli_module.subprocess, "run", docker.run)
    monkeypatch.setattr(cli_module, "load_tailscale_state", lambda: SHARED)

    cli_module._run_proxy("up", rebuild=rebuild)

    assert not any("image" in command for command in docker.commands)
    up = next(i for i, command in enumerate(docker.commands) if "up" in command)
    assert ("--build" in docker.commands[up]) == rebuild
    assert "--no-build" not in docker.commands[up]
    environment = docker.environments[up]
    assert environment is not None
    assert environment["LOCALGHOST_GATEWAY_IMAGE"] == image_name(SOURCES)


def test_enrolling_uses_the_same_image(monkeypatch) -> None:
    docker = Docker()
    monkeypatch.setattr(cli_module.subprocess, "run", docker.run)

    with pytest.raises(TailscaleError, match="no Tailscale address"):
        cli_module._bootstrap_tailscale_gateway("tail1234", "laptop", "key")

    environment = docker.environments[-1]
    assert environment is not None
    assert environment["LOCALGHOST_GATEWAY_IMAGE"] == image_name(SOURCES)
