"""`tailnet = false`: an application that stays on this machine."""

import json
import os
from pathlib import Path
from subprocess import CompletedProcess

import click
import pytest
from click.testing import CliRunner

from localghost import cli as cli_module
from localghost import registry, sessions, supervisor
from localghost.cli import cli
from localghost.compose import hostname_on_tailnet, services_on_tailnet
from localghost.config import RunConfig, load_config, render_run_config
from localghost.runner import build_plan
from localghost.sessions import create
from localghost.tailscale import TailscaleState

LABEL = "io.localghost.tailnet=false"


@pytest.fixture(autouse=True)
def hosting(monkeypatch) -> None:
    """Tailnet hosting is on, under .tail1234."""
    monkeypatch.setattr(
        cli_module,
        "_tailnet_url",
        lambda state, hostname: f"https://{hostname}.tail1234",
    )
    monkeypatch.setattr(cli_module, "load_tailscale_state", lambda: TailscaleState)


@pytest.fixture
def diary(tmp_path, monkeypatch) -> Path:
    project = tmp_path / "diary"
    project.mkdir()
    (project / "index.html").write_text("hello")
    monkeypatch.chdir(project)
    return project


def _model(**services: dict[str, str]) -> dict[str, object]:
    return {
        "name": "diary",
        "networks": {"localghost": {"external": True}},
        "services": {
            name: {"networks": {"localghost": None}, "labels": labels}
            for name, labels in services.items()
        },
    }


def _routed(hostname: str, **labels: str) -> dict[str, str]:
    return {
        "traefik.enable": "true",
        "traefik.http.routers.web.rule": f"Host(`{hostname}`)",
        **labels,
    }


KEPT = {"io.localghost.tailnet": "false"}


# --- the setting


@pytest.mark.parametrize("value", ['"no"', "0", "[]"])
def test_the_setting_is_true_or_false(tmp_path, value) -> None:
    path = tmp_path / ".localghost.toml"
    path.write_text(f"[run]\ntailnet = {value}\n")

    with pytest.raises(click.ClickException, match="tailnet must be true or false"):
        load_config(path)


@pytest.mark.parametrize("value", [None, True, False])
def test_the_setting_survives_a_round_trip(tmp_path, value) -> None:
    path = tmp_path / ".localghost.toml"
    path.write_text(render_run_config(RunConfig(tailnet=value)))

    assert load_config(path).tailnet is value


def test_a_local_file_can_say_either_over_the_shared_one(tmp_path) -> None:
    path = tmp_path / ".localghost.toml"
    path.write_text("[run]\ntailnet = false\n")
    (tmp_path / ".localghost.local.toml").write_text("[run]\ntailnet = true\n")

    assert load_config(path).tailnet is True


# --- host applications


def test_only_a_kept_applications_bridge_carries_the_label(diary) -> None:
    kept = build_plan(diary, None, "html", None, (), tailnet=False)
    shared = build_plan(diary, None, "html", None, ())

    assert LABEL in kept.bridge_yaml
    assert LABEL not in shared.bridge_yaml


def test_a_supervised_run_keeps_the_setting(diary, tmp_path) -> None:
    plan = build_plan(diary, None, "html", None, (), tailnet=False)
    spec = supervisor.spec_for(
        plan, session_id="x", cwd=diary, socket_path="s", log=tmp_path / "l",
        rows=1, cols=1,
    )  # fmt: skip

    assert supervisor.plan_from(json.loads(json.dumps(spec))["plan"]) == plan


def test_run_shows_no_tailnet_url_for_a_kept_application(diary) -> None:
    shared = CliRunner().invoke(cli, ["run", "--dry-run"])
    (diary / ".localghost.toml").write_text("[run]\ntailnet = false\n")
    kept = CliRunner().invoke(cli, ["run", "--dry-run"])

    assert "https://diary.tail1234" in shared.output
    assert LABEL not in shared.output
    assert kept.exit_code == 0, kept.output
    assert "tail1234" not in kept.output
    assert LABEL in kept.output


@pytest.mark.parametrize("flags", [["--extend"], ["--local"]])
def test_saving_again_keeps_the_setting(diary, flags) -> None:
    config = diary / ".localghost.toml"
    config.write_text("[run]\ntailnet = false\n")

    result = CliRunner().invoke(cli, ["save", "--no-input", "--port", "9876", *flags])

    assert result.exit_code == 0, result.output
    assert load_config(config).tailnet is False
    if flags == ["--local"]:
        # Already said by the shared file, so not repeated.
        assert "tailnet" not in (diary / ".localghost.local.toml").read_text()


def test_a_local_exception_survives_a_local_save(diary) -> None:
    (diary / ".localghost.toml").write_text("[run]\ntailnet = false\n")
    local = diary / ".localghost.local.toml"
    local.write_text("[run]\ntailnet = true\n")

    result = CliRunner().invoke(cli, ["save", "--no-input", "--local"])

    assert result.exit_code == 0, result.output
    assert "tailnet = true" in local.read_text()


# --- Compose projects


@pytest.mark.parametrize("value", ["false", "False", "no", ""])
def test_any_value_but_a_yes_keeps_a_service_off(value) -> None:
    model = _model(
        web=_routed("diary.localhost", **{"io.localghost.tailnet": value}),
        api=_routed("api.diary.localhost"),
        db={},
    )

    assert services_on_tailnet(model) == ["api"]
    assert not hostname_on_tailnet(model, "diary.localhost")
    assert hostname_on_tailnet(model, "api.diary.localhost")


@pytest.fixture
def stack(tmp_path, monkeypatch):
    """A Compose project whose resolved model a test chooses."""
    project = tmp_path / "diary"
    project.mkdir()
    (project / "compose.yaml").write_text("services: {}\n")
    monkeypatch.chdir(project)

    def use(model: dict[str, object]) -> Path:
        monkeypatch.setattr(
            cli_module, "resolve_compose", lambda files, cwd=None, project=None: model
        )
        return project

    return use


def test_a_project_nothing_keeps_off_the_tailnet_is_refused(stack) -> None:
    project = stack(_model(web=_routed("diary.localhost"), api=_routed("a.localhost")))
    (project / ".localghost.toml").write_text("[run]\ntailnet = false\n")

    result = CliRunner().invoke(cli, ["run", "--dry-run"])

    assert result.exit_code == 1
    assert "nothing keeps 'web' and 'api' off the tailnet" in result.output
    assert "add the label io.localghost.tailnet=false to each" in result.output
    # It only labels the one service it routes, so it would not be enough.
    assert "localghost save" not in result.output


def test_one_unlabelled_service_can_be_labelled_by_save(stack) -> None:
    project = stack(_model(web=_routed("diary.localhost")))
    (project / ".localghost.toml").write_text("[run]\ntailnet = false\n")

    result = CliRunner().invoke(cli, ["run", "--dry-run"])

    assert "localghost save --service web --extend" in result.output


def test_the_url_follows_the_project_run_uses_not_composes_own(
    stack, monkeypatch
) -> None:
    project = stack({})
    (project / ".localghost.toml").write_text('[run]\nname = "d"\n')

    def resolve(files, *, cwd=None, project=None):
        name = project or "diary"
        web = _routed(f"{name}.localhost", **KEPT)
        return {**_model(web=web, api=_routed(f"api.{name}.localhost")), "name": name}

    monkeypatch.setattr(cli_module, "resolve_compose", resolve)

    result = CliRunner().invoke(cli, ["run", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "Using Compose project d" in result.output
    assert "tail1234" not in result.output


def test_restart_checks_a_project_before_stopping_it(stack, monkeypatch) -> None:
    project = stack(_model(web=_routed("diary.localhost")))
    registry.record("diary", project, "compose", detached=True)
    create(
        mode="compose", name="diary", port=0, cwd=project, command=(), log=None,
        pid=None, project="diary",
    )  # fmt: skip
    monkeypatch.setattr(sessions, "alive", lambda session: True)
    stopped = []
    monkeypatch.setattr(cli_module, "stop_session", stopped.append)
    (project / ".localghost.toml").write_text("[run]\ntailnet = false\n")

    result = CliRunner().invoke(cli, ["restart", "diary", "--detach"])

    assert result.exit_code == 1
    assert "off the tailnet" in result.output
    assert stopped == []


def test_run_says_when_the_running_copy_is_still_shared(diary) -> None:
    def running(**options):
        return build_plan(diary, None, "html", None, (), **options).bridge_yaml

    session = create(
        mode="host", name="diary", port=8080, cwd=diary, command=(), log=None,
        pid=os.getpid(), bridge_yaml=running(),
    )  # fmt: skip
    (diary / ".localghost.toml").write_text("[run]\ntailnet = false\n")

    before = CliRunner().invoke(cli, ["run", "--detach"])
    sessions.update(session.id, bridge_yaml=running(tailnet=False))
    after = CliRunner().invoke(cli, ["run", "--detach"])

    assert "nothing keeps it off the tailnet yet" in before.output
    assert "localghost restart diary" in before.output
    assert "tailnet yet" not in after.output
    assert "already running" in after.output


@pytest.mark.parametrize(
    ("containers", "expected"),
    [
        ([("running", {})], True),
        ([("running", {"io.localghost.tailnet": "false"})], False),
        ([("exited", {})], False),
        ([("running", {"io.localghost.tailnet": "false"}), ("running", {})], True),
    ],
)
def test_a_running_projects_own_labels_decide(
    monkeypatch, containers, expected
) -> None:
    details = [
        {"Name": "/a", "State": {"Status": state}, "Config": {"Labels": labels}}
        for state, labels in containers
    ]
    monkeypatch.setattr(
        sessions.subprocess,
        "run",
        lambda c, **k: CompletedProcess(
            c, 0, json.dumps(details) if c[1] == "inspect" else "id", ""
        ),
    )
    session = create(
        mode="compose", name="diary", port=0, cwd=Path("/x"), command=(), log=None,
        pid=None, project="diary",
    )  # fmt: skip

    assert sessions.on_tailnet(session) is expected


def test_save_finds_the_setting_where_run_does(stack, tmp_path, monkeypatch) -> None:
    project = stack({"name": "diary", "services": {"web": {"expose": ["8000"]}}})
    (tmp_path / ".localghost.toml").write_text(
        '[run]\nroot = "diary"\ntailnet = false\n'
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        cli, ["save", "--project-root", "diary", "--type", "compose", "--no-input"]
    )

    assert result.exit_code == 0, result.output
    assert LABEL in (project / "compose.override.yaml").read_text()


def test_a_labelled_project_runs_without_a_tailnet_url(stack) -> None:
    project = stack(_model(web=_routed("diary.localhost", **KEPT)))
    (project / ".localghost.toml").write_text("[run]\ntailnet = false\n")

    result = CliRunner().invoke(cli, ["run", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "http" in result.output and "tail1234" not in result.output


def test_a_label_alone_is_enough(stack, monkeypatch) -> None:
    stack(_model(web=_routed("diary.localhost", **KEPT)))
    monkeypatch.setattr(cli_module, "_run_proxy", lambda *a, **k: None)
    monkeypatch.setattr(
        cli_module.subprocess, "run", lambda c, **k: CompletedProcess(c, 0, "", "")
    )

    result = CliRunner().invoke(cli, ["run", "--detach"])

    assert result.exit_code == 0, result.output
    assert "Public URL" in result.output and "tail1234" not in result.output


def test_saving_a_compose_project_writes_the_label(stack) -> None:
    project = stack({"name": "diary", "services": {"web": {"expose": ["8000"]}}})
    (project / ".localghost.toml").write_text('[run]\nname = "d"\ntailnet = false\n')

    result = CliRunner().invoke(
        cli, ["save", "--type", "compose", "--no-input", "--extend"]
    )

    assert result.exit_code == 0, result.output
    assert LABEL in (project / "compose.override.yaml").read_text()
    config = load_config(project / ".localghost.toml")
    assert (config.type, config.name, config.tailnet) == ("compose", "d", False)


def test_extending_adds_the_label_to_a_saved_project(stack) -> None:
    project = stack({"name": "diary", "services": {"web": {"expose": ["8000"]}}})
    assert CliRunner().invoke(cli, ["save", "--no-input"]).exit_code == 0
    override = project / "compose.override.yaml"
    assert LABEL not in override.read_text()
    (project / ".localghost.toml").write_text("[run]\ntailnet = false\n")

    result = CliRunner().invoke(cli, ["save", "--no-input", "--extend"])

    assert result.exit_code == 0, result.output
    assert override.read_text().count(LABEL) == 1
    assert override.read_text().count("traefik.enable=true") == 1


def test_a_saved_dockerfile_project_carries_the_label(tmp_path, monkeypatch) -> None:
    project = tmp_path / "diary"
    project.mkdir()
    (project / "Dockerfile").write_text("FROM scratch\n")
    (project / ".localghost.toml").write_text("[run]\ntailnet = false\n")
    monkeypatch.chdir(project)

    result = CliRunner().invoke(
        cli, ["save", "--type", "dockerfile", "--port", "8000", "--no-input"]
    )

    assert result.exit_code == 0, result.output
    assert LABEL in (project / "compose.yaml").read_text()
