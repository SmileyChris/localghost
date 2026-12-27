"""Which Compose project a directory runs as when `name:` is in play."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from localghost import compose_project, registry
from localghost.cli import cli


class Docker:
    """Containers by project directory, and volumes, under each project name."""

    def __init__(self) -> None:
        self.containers: dict[str, list[Path]] = {}
        self.volumes: dict[str, list[str]] = {}

    def labels(self, listing: list[str], project: str, label: str) -> list[str]:
        if listing[0] == "ps":
            assert label == "project.working_dir"
            return [str(item) for item in self.containers.get(project, [])]
        assert (listing, label) == (["volume", "ls"], "volume")
        return self.volumes.get(project, [])


@pytest.fixture
def docker(monkeypatch) -> Docker:
    fake = Docker()
    monkeypatch.setattr(compose_project, "_labels", fake.labels)
    return fake


@pytest.fixture
def shop(tmp_path, monkeypatch) -> Path:
    """A project in `shop` whose Compose file says `name: acme`."""
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "state"))
    root = tmp_path / "here" / "shop"
    root.mkdir(parents=True)
    (root / "compose.yaml").write_text("name: acme\nservices: {}\n")
    install(monkeypatch, "acme")
    return root


def install(monkeypatch, name: str, **volumes: dict) -> None:
    model = {
        "name": name,
        "networks": {"localghost": {"external": True}},
        "volumes": volumes or {"db": {"name": f"{name}_db"}},
        "services": {
            "web": {
                "labels": {"traefik.enable": "true"},
                "networks": {"localghost": None},
            }
        },
    }
    monkeypatch.setattr("localghost.cli.resolve_compose", lambda *a, **k: model)


def dry_run(root: Path, *args: str):
    return CliRunner().invoke(cli, ["run", "-C", str(root), "--dry-run", *args])


def runs_as(root: Path, name: str) -> str:
    result = dry_run(root)
    assert result.exit_code == 0, result.output
    assert f"//{name}.localhost" in result.output
    return result.output


def another(tmp_path: Path) -> Path:
    other = tmp_path / "elsewhere" / "shop"
    other.mkdir(parents=True)
    return other


def test_a_new_project_uses_the_name_in_the_compose_file(shop, docker) -> None:
    assert "Using project name" not in runs_as(shop, "acme")


@pytest.mark.parametrize("remembered", [False, True])
def test_volumes_from_before_names_were_followed_are_kept(
    shop, docker, remembered
) -> None:
    # Also after `sessions forget`, which must not decide what data it gets.
    docker.volumes["shop"] = ["db"]
    if remembered:
        registry.record("shop", shop, "compose")

    assert "Using project name shop, not acme" in runs_as(shop, "shop")


def test_a_project_is_kept_after_its_directory_moved(shop, docker, tmp_path) -> None:
    docker.containers["shop"] = [tmp_path / "gone" / "shop"]
    registry.record("shop", tmp_path / "gone" / "shop", "compose")

    runs_as(shop, "shop")


@pytest.mark.parametrize("run_type", ["django", "forward"])
def test_a_project_is_kept_after_its_name_was_used_for_something_else(
    shop, docker, run_type
) -> None:
    docker.volumes["shop"] = ["db"]
    if run_type == "forward":
        registry.record_forward("shop", 8000, detached=True)
    else:
        registry.record("shop", shop, run_type)

    runs_as(shop, "shop")


def test_a_saved_project_only_run_with_docker_compose_follows_it(shop, docker) -> None:
    # 4.9's `save` remembered the folder name without starting anything.
    registry.record("shop", shop, "compose")
    docker.volumes["acme"] = ["db"]

    runs_as(shop, "acme")


def test_volumes_of_another_directory_with_the_same_name_are_not_guessed_at(
    shop, docker, tmp_path
) -> None:
    docker.volumes["shop"] = ["db"]
    registry.record("shop", another(tmp_path), "compose")

    result = dry_run(shop)

    assert result.exit_code != 0
    assert "--name acme or --name shop" in result.output
    assert dry_run(shop, "--name", "shop").exit_code == 0


def test_another_directory_with_the_same_name_and_no_shared_volumes_is_ignored(
    shop, docker, tmp_path
) -> None:
    docker.volumes["shop"] = ["uploads"]
    docker.containers["shop"] = [another(tmp_path)]

    runs_as(shop, "acme")


def test_data_under_both_names_follows_the_last_one_used(shop, docker) -> None:
    docker.volumes = {"shop": ["db"], "acme": ["db"]}

    result = dry_run(shop)
    assert result.exit_code != 0
    assert "either of two Compose projects" in result.output

    registry.record("acme", shop, "compose")
    runs_as(shop, "acme")


def test_a_second_checkout_does_not_take_over_the_named_project(
    shop, docker, tmp_path
) -> None:
    owner = another(tmp_path)
    docker.containers["acme"] = [owner]
    docker.volumes["acme"] = ["db"]

    result = dry_run(shop)
    assert result.exit_code != 0
    assert f"{owner} uses that project" in result.output

    # Unless it is one that localghost has been running by its folder name.
    registry.record("shop", shop, "compose")
    runs_as(shop, "shop")


def test_a_second_checkout_is_stopped_by_the_registry_alone(
    shop, docker, tmp_path
) -> None:
    # `sessions stop` removes the containers that would have said whose it is.
    docker.volumes["acme"] = ["db"]
    registry.record("acme", another(tmp_path), "compose")

    assert dry_run(shop).exit_code != 0


@pytest.mark.parametrize(
    "volume", [{"name": "shared"}, {"name": "acme_db", "external": True}]
)
def test_a_volume_that_is_the_same_in_any_project_does_not_decide(
    monkeypatch, shop, docker, volume
) -> None:
    install(monkeypatch, "acme", db=volume)
    docker.volumes["shop"] = ["db"]

    runs_as(shop, "acme")


@pytest.mark.parametrize("name", ["my_acme", "acme-", "a" * 70])
def test_a_name_that_is_no_hostname_is_refused_but_not_for_existing_projects(
    monkeypatch, shop, docker, name
) -> None:
    install(monkeypatch, name)

    result = dry_run(shop)
    assert result.exit_code != 0
    assert "cannot be used as a hostname" in result.output

    docker.volumes["shop"] = ["db"]
    runs_as(shop, "shop")


@pytest.mark.parametrize("name", ["localghost", "traefik"])
def test_the_hubs_own_names_are_refused_however_they_are_given(
    monkeypatch, shop, docker, name
) -> None:
    # `up` or `down` on the project `localghost` would act on the hub itself.
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", name)

    result = dry_run(shop)

    assert result.exit_code != 0
    assert "reserved" in result.output


def test_dotenv_settles_the_name_whatever_docker_holds(shop, docker) -> None:
    (shop / ".env").write_text("COMPOSE_PROJECT_NAME=chosen\n")
    docker.volumes = {"shop": ["db"], "acme": ["db"]}

    runs_as(shop, "chosen")


def test_save_leaves_an_unsettled_name_for_run_to_explain(
    monkeypatch, shop, docker
) -> None:
    docker.volumes = {"shop": ["db"], "acme": ["db"]}
    before = registry.entries()

    result = CliRunner().invoke(
        cli,
        ["save", "-C", str(shop), "--service", "web", "--port", "8000", "--no-input"],
    )

    assert result.exit_code == 0, result.output
    assert registry.entries() == before


def test_docker_is_asked_by_label(monkeypatch) -> None:
    monkeypatch.undo()
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return compose_project.subprocess.CompletedProcess(command, 0, "db\n\n", "")

    monkeypatch.setattr(compose_project.subprocess, "run", run)

    assert compose_project._labels(["volume", "ls"], "acme", "volume") == ["db"]
    assert commands == [
        [
            "docker", "volume", "ls",
            "--filter", "label=com.docker.compose.project=acme",
            "--format", '{{.Label "com.docker.compose.volume"}}',
        ]
    ]  # fmt: skip
