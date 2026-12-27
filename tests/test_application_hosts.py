"""Applications are told the names they are served at, Vite in its own way."""

import json
import sys
from subprocess import CompletedProcess

import pytest
from click.testing import CliRunner

from localghost import runner, tailscale
from localghost.cli import cli
from localghost.compose import (
    routed_hostnames,
    services_on_tailnet,
    vite_services_without,
)
from localghost.tailscale import (
    HOSTS,
    VITE_ALLOWED_HOSTS,
    TailscaleError,
    TailscaleState,
    application_environment,
    save_state,
)


@pytest.fixture(autouse=True)
def nothing_inherited(monkeypatch) -> None:
    monkeypatch.delenv(VITE_ALLOWED_HOSTS, raising=False)


@pytest.fixture
def hosting() -> None:
    save_state(TailscaleState("example.com", "tail1234", ("100.64.0.1",), {}))


def _plan(**changes) -> runner.RunPlan:
    return runner.RunPlan("shop", "vite", ("x",), 1, "p", "", **changes)


def _service(hostname: str, *, labels=None, **service) -> dict:
    return {
        "networks": {"localghost": None},
        "labels": {
            "traefik.enable": "true",
            "traefik.http.routers.a.rule": f"Host(`{hostname}`)",
            "traefik.http.routers.a-secure.rule": f"Host(`{hostname}`)",
            **(labels or {}),
        },
        **service,
    }


def _model(**services: dict) -> dict:
    return {"networks": {"localghost": {"external": True}}, "services": services}


# --- the variable


def _public_hosting() -> None:
    save_state(TailscaleState("example.com", "dev", ("100.64.0.1",), {}))


def test_names_under_a_private_suffix_are_allowed_as_one_value(hosting) -> None:
    # Vite before 8.1 doesn't split the variable, so one has to cover them all.
    assert _plan().environment()[VITE_ALLOWED_HOSTS] == ".tail1234"
    environment = application_environment(*[["shop", "admin"]] * 2)
    assert environment[VITE_ALLOWED_HOSTS] == ".tail1234"


def test_only_its_own_names_are_allowed_under_a_public_suffix() -> None:
    _public_hosting()
    assert _plan().environment()[VITE_ALLOWED_HOSTS] == "shop.dev"
    environment = application_environment(*[["shop", "admin"]] * 2)
    assert environment[VITE_ALLOWED_HOSTS] == "shop.dev,admin.dev"


def test_nothing_is_set_without_tailnet_hosting() -> None:
    assert VITE_ALLOWED_HOSTS not in _plan().environment()


def test_nothing_is_set_for_an_application_kept_off_the_tailnet(hosting) -> None:
    assert VITE_ALLOWED_HOSTS not in _plan(tailnet=False).environment()


def test_a_value_already_set_is_left_alone(hosting, monkeypatch) -> None:
    monkeypatch.setenv(VITE_ALLOWED_HOSTS, "a.example")
    assert _plan().environment()[VITE_ALLOWED_HOSTS] == "a.example"


def test_unreadable_hosting_state_does_not_stop_an_application(monkeypatch) -> None:
    def broken():
        raise TailscaleError("invalid saved Tailscale state")

    monkeypatch.setattr(tailscale, "load_state", broken)
    environment = application_environment(["shop"], ["shop"])
    assert environment[HOSTS] == "shop.localhost"
    assert VITE_ALLOWED_HOSTS not in environment


def test_an_application_is_told_every_name_it_has(hosting, monkeypatch) -> None:
    # Such as from a terminal that another application opened.
    monkeypatch.setenv(HOSTS, "other.localhost")
    assert _plan().environment()[HOSTS] == "shop.localhost,shop.tail1234"
    assert _plan(tailnet=False).environment()[HOSTS] == "shop.localhost"


def test_the_local_name_is_given_without_tailnet_hosting() -> None:
    assert _plan().environment()[HOSTS] == "shop.localhost"


# --- each way of starting


def test_a_foreground_application_receives_it(hosting, monkeypatch, tmp_path) -> None:
    out = tmp_path / "seen"
    code = (
        "import os, pathlib; pathlib.Path('seen')"
        f".write_text(os.environ['{VITE_ALLOWED_HOSTS}'])"
    )
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    monkeypatch.setattr(runner.ports, "port_available", lambda port: True)
    command = (sys.executable, "-c", code)
    plan = runner.RunPlan("shop", "custom", command, 1, "p", "")

    assert runner.execute(plan, lambda: None, cwd=tmp_path, status_bar=False) == 0
    assert out.read_text() == ".tail1234"


@pytest.mark.parametrize("detach", [True, False])
def test_compose_receives_it(hosting, monkeypatch, tmp_path, detach) -> None:
    (tmp_path / "compose.yaml").write_text("services: {}\n")
    model = _model(
        app=_service("shop.localhost", command=["npm", "run", "dev:vite"]),
        api=_service("api.shop.localhost"),
    )
    started = []
    monkeypatch.setattr("localghost.cli._run_proxy", lambda *args, **kwargs: None)

    def run(command, **kwargs):
        if "up" in command:
            env = kwargs["env"]
            started.append((env[VITE_ALLOWED_HOSTS], env[HOSTS]))
        output = json.dumps(model) if "config" in command else ""
        return CompletedProcess(command, 0, output, "")

    monkeypatch.setattr("localghost.cli.subprocess.run", run)
    arguments = ["run", "-C", str(tmp_path), "--type", "compose", "--name", "shop"]
    result = CliRunner().invoke(cli, [*arguments, *(["--detach"] if detach else [])])

    assert result.exit_code == 0, result.output
    names = "shop.localhost,api.shop.localhost,shop.tail1234,api.shop.tail1234"
    assert started == [(".tail1234", names)]
    # The container won't see it until its service asks for it.
    assert "Vite may refuse the tailnet name" in result.output
    assert "'app'" in result.output
    assert f"{VITE_ALLOWED_HOSTS}:" in result.output


# --- reading a Compose project


def test_which_names_a_compose_project_has() -> None:
    model = _model(
        app=_service("Shop.localhost"),
        admin=_service("admin.localhost", labels={"io.localghost.tailnet": "false"}),
    )
    assert routed_hostnames(model) == ["shop", "admin"]
    assert routed_hostnames(model, services_on_tailnet(model)) == ["shop"]


@pytest.mark.parametrize(
    ("service", "expected"),
    [
        ({"command": ["sh", "-c", "npm run dev:vite -- --host"]}, ["app"]),
        ({"entrypoint": ["npx", "vite"]}, ["app"]),
        ({"expose": ["5173"]}, ["app"]),
        ({"command": ["gunicorn"], "expose": ["8000"]}, []),
        ({"command": ["python", "manage.py", "send_invites"]}, []),
        # Compose lists a passed-through variable as null while it is unset.
        ({"expose": ["5173"], "environment": {VITE_ALLOWED_HOSTS: None}}, []),
        ({"expose": ["5173"], "labels": {"io.localghost.tailnet": "false"}}, []),
    ],
)
def test_a_vite_service_that_would_not_see_it(service, expected) -> None:
    model = _model(app=_service("shop.localhost", **service))
    assert vite_services_without(model, VITE_ALLOWED_HOSTS) == expected


def test_nothing_is_said_without_tailnet_hosting(capsys) -> None:
    from localghost import cli as cli_module

    cli_module._explain_vite_hosts(
        _model(app=_service("shop.localhost", expose=["5173"]))
    )
    captured = capsys.readouterr()
    assert captured.out + captured.err == ""
