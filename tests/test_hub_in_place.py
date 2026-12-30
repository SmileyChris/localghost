"""A hub that already runs as it should is left alone, without waiting for it."""

from subprocess import CompletedProcess

import pytest

import localghost.cli as cli_module
from localghost.tailscale import TailscaleState

TRAEFIK = "traefik 1111"
GATEWAY = "tailscale-gateway 2222"
SHARED = TailscaleState("example.com", "tail1234", ("100.64.0.1",), {})


def up(
    service: str,
    status: str = "healthy",
    network: str = "localghost",
    image: str = "some/image:v1",
) -> str:
    return f"{service}\tUp 2 days ({status})\t{network}\t{image}\n"


class Docker:
    """Says what runs and what should, and notes the commands that change it."""

    def __init__(self, running: list[str], wanted: list[str], status: int = 0) -> None:
        self.running, self.wanted, self.status = running, wanted, status
        self.changes: list[list[str]] = []

    def run(self, command, **kwargs):
        if command[:2] == ["docker", "ps"]:
            assert "label=com.docker.compose.project=localghost" in command
            return CompletedProcess(command, 0, "".join(self.running), "")
        if command[-3:] == ["config", "--hash", "*"]:
            assert "LOCALGHOST_REGISTRY_DIR" in kwargs["env"]
            self.asked = command
            wanted = "".join(f"{service}\n" for service in self.wanted)
            return CompletedProcess(command, self.status, wanted, "")
        if command[:2] == ["docker", "compose"]:
            self.changes.append(command)
        return CompletedProcess(command, 0, "", "")


@pytest.fixture
def hub(monkeypatch):
    def start(*answers, shared: bool = False) -> Docker:
        docker = Docker(*answers)
        monkeypatch.setattr(cli_module.subprocess, "run", docker.run)
        monkeypatch.setattr(
            cli_module, "load_tailscale_state", lambda: SHARED if shared else None
        )
        return docker

    return start


@pytest.mark.parametrize("shared", [False, True])
def test_a_hub_that_runs_as_it_should_is_left_alone(hub, capsys, shared) -> None:
    wanted = [TRAEFIK, GATEWAY] if shared else [TRAEFIK]
    docker = hub([up(service) for service in reversed(wanted)], wanted, shared=shared)

    cli_module._run_proxy("up", already_running=True)

    assert docker.changes == []
    assert "Reconciling hub" in capsys.readouterr().out
    # Asked about the very files that it would be started from.
    overlays = ["", "_https", "_tailscale", "_tailscale_https"] if shared else [""]
    assert [item.rpartition("/")[2] for item in docker.asked if ".yaml" in item] == [
        f"proxy_compose{overlay}.yaml" for overlay in overlays
    ]


@pytest.mark.parametrize(
    ("running", "wanted", "status"),
    [
        pytest.param([], [TRAEFIK], 0, id="stopped"),
        pytest.param([up("traefik 3333")], [TRAEFIK], 0, id="changed"),
        pytest.param([up(TRAEFIK, "health: starting")], [TRAEFIK], 0, id="starting"),
        pytest.param([up(TRAEFIK, "unhealthy")], [TRAEFIK], 0, id="unhealthy"),
        pytest.param([up(TRAEFIK, network="other")], [TRAEFIK], 0, id="cut off"),
        # What Docker calls an image whose tag is on another one by now.
        pytest.param([up(TRAEFIK, image="af555904a096")], [TRAEFIK], 0, id="old image"),
        pytest.param([up(TRAEFIK)], [TRAEFIK, GATEWAY], 0, id="one missing"),
        pytest.param([up(TRAEFIK), up(GATEWAY)], [TRAEFIK], 0, id="one too many"),
        pytest.param([up(TRAEFIK)], [], 1, id="Compose can't say"),
    ],
)
def test_any_other_hub_is_started_or_put_right(hub, running, wanted, status) -> None:
    docker = hub(running, wanted, status)

    cli_module._run_proxy("up")

    assert [command[8:11] for command in docker.changes] == [
        ["up", "--detach", "--wait"]
    ]


@pytest.mark.parametrize("asked_for", ["force_recreate", "rebuild"])
def test_a_hub_is_made_again_when_asked(hub, asked_for) -> None:
    docker = hub([up(TRAEFIK)], [TRAEFIK])

    cli_module._run_proxy("up", **{asked_for: True})

    assert len(docker.changes) == 1
