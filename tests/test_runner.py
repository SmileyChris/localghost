import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
from pathlib import Path
from subprocess import CompletedProcess

import click
import pytest

from localghost import forwarder, ports, registry, runner


@pytest.fixture(autouse=True)
def no_relay(monkeypatch):
    """Build plans as though no relay were possible, unless a test says so.

    Whether the wider --host bind is asked for depends on it, so without
    pinning this the generated command would vary with whether Docker
    happens to be running on the machine under test.
    """
    monkeypatch.setattr(forwarder, "available", lambda: False)


@pytest.fixture(autouse=True)
def no_listeners(monkeypatch):
    """Nothing is listening unless a test says so.

    The real scan reads /proc for process groups these tests only pretend to
    have spawned, and a real group that happened to share a fake pid would
    make the outcome depend on the machine running them.
    """
    monkeypatch.setattr(ports, "listeners", lambda pgid: [])


def executable(monkeypatch, *names):
    monkeypatch.setattr(
        runner.shutil, "which", lambda name: "/bin/x" if name in names else None
    )


def test_name_precedence_and_validation(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("COMPOSE_PROJECT_NAME=from-env\n")
    assert runner.resolve_name(tmp_path) == "from-env"
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "from-shell")
    assert runner.resolve_name(tmp_path) == "from-shell"
    with pytest.raises(click.ClickException):
        runner.validate_name("Not valid")


def test_django_detection_and_runner_precedence(monkeypatch, tmp_path):
    (tmp_path / "manage.py").touch()
    (tmp_path / "uv.lock").touch()
    executable(monkeypatch, "uv")
    assert runner.discover_type(tmp_path)[0] == "django"
    assert runner.django_command(tmp_path, None)[1][:3] == ("uv", "run", "python")


def test_django_settings_preflight_warns_only_for_missing_values(monkeypatch, tmp_path):
    plan = runner.RunPlan(
        "demo",
        "django",
        ("uv", "run", "python", "manage.py", "runserver", "0"),
        8000,
        "p",
        "",
    )

    def run(command, **kwargs):
        payload = {"allowed_hosts": [], "csrf_trusted_origins": []}
        return CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(runner.subprocess, "run", run)
    warnings = runner.django_settings_warnings(plan, tmp_path)
    assert len(warnings) == 2
    assert "ALLOWED_HOSTS" in warnings[0]
    assert "CSRF_TRUSTED_ORIGINS" in warnings[1]

    def allowed(command, **kwargs):
        payload = {
            "allowed_hosts": [".localhost"],
            "csrf_trusted_origins": ["http://*.localhost"],
        }
        return CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(runner.subprocess, "run", allowed)
    assert runner.django_settings_warnings(plan, tmp_path) == []


def test_django_settings_preflight_uses_effective_public_origin(
    monkeypatch, tmp_path
):
    plan = runner.RunPlan(
        "demo",
        "django",
        ("uv", "run", "python", "manage.py", "runserver", "0"),
        8000,
        "p",
        "",
    )
    payload = {
        "allowed_hosts": ["demo.localhost"],
        "csrf_trusted_origins": ["http://demo.localhost"],
    }
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda command, **kwargs: CompletedProcess(
            command, 0, json.dumps(payload), ""
        ),
    )

    warnings = runner.django_settings_warnings(
        plan, tmp_path, public_origin="https://demo.localhost:8443"
    )

    assert warnings == [
        "Django CSRF_TRUSTED_ORIGINS does not include "
        "'https://demo.localhost:8443'; add it if CSRF-protected requests use "
        "this origin."
    ]


def test_django_settings_preflight_covers_the_tailnet_name(monkeypatch, tmp_path):
    plan = runner.RunPlan("demo", "django", ("python", "runserver", "0"), 1, "p", "")
    seen = {}

    def run(command, **kwargs):
        seen.update(kwargs["env"])
        payload = {
            "allowed_hosts": [".localhost"],
            "csrf_trusted_origins": ["http://*.localhost"],
        }
        return CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(runner.subprocess, "run", run)
    warnings = runner.django_settings_warnings(
        plan, tmp_path, tailnet_origin="https://demo.wrk"
    )

    assert ["'demo.wrk'" in warnings[0], "'https://demo.wrk'" in warnings[1]] == [
        True, True,
    ]  # fmt: skip
    # Settings that read the variable have to see it here too.
    assert seen["LOCALGHOST_HOSTS"] == "demo.localhost"


def test_django_settings_preflight_ignores_unavailable_settings(monkeypatch, tmp_path):
    plan = runner.RunPlan(
        "demo", "django", ("python", "manage.py", "runserver", "0"), 8000, "p", ""
    )
    assert (
        runner.django_settings_warnings(
            runner.RunPlan("demo", "vite", (), 1, "p", ""), tmp_path
        )
        == []
    )
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda command, **kwargs: CompletedProcess(command, 1, "", "settings failed"),
    )
    assert runner.django_settings_warnings(plan, tmp_path) == []
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError()),
    )
    assert runner.django_settings_warnings(plan, tmp_path) == []
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda command, **kwargs: CompletedProcess(command, 0, "not json", ""),
    )
    assert runner.django_settings_warnings(plan, tmp_path) == []


def test_django_setting_match_helpers():
    assert runner._host_is_allowed("demo.localhost", ["*"])
    assert runner._host_is_allowed("demo.localhost", [".localhost"])
    assert not runner._host_is_allowed("demo.localhost", ["other.localhost"])
    assert runner._origin_is_trusted("http://demo.localhost", ["http://*.localhost"])
    assert not runner._origin_is_trusted("http://demo.localhost", [])
    assert runner._origin_is_trusted("http://demo.localhost", ["http://demo.localhost"])


def test_django_runner_errors(monkeypatch, tmp_path):
    (tmp_path / "manage.py").touch()
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    with pytest.raises(click.ClickException, match="no supported"):
        runner.django_command(tmp_path, None)
    (tmp_path / "uv.lock").touch()
    monkeypatch.setattr(runner.shutil, "which", lambda _: None)
    with pytest.raises(click.ClickException, match="was not found"):
        runner.django_command(tmp_path, None)


@pytest.mark.parametrize(
    ("marker", "tool", "prefix"),
    [
        ("poetry.lock", "poetry", ("poetry", "run", "python")),
        ("Pipfile", "pipenv", ("pipenv", "run", "python")),
    ],
)
def test_django_project_runner_variants(monkeypatch, tmp_path, marker, tool, prefix):
    (tmp_path / "manage.py").touch()
    (tmp_path / marker).touch()
    executable(monkeypatch, tool)
    assert runner.django_command(tmp_path, 8123) == (
        8123,
        (*prefix, "manage.py", "runserver", "0.0.0.0:{port}"),
    )


def test_django_virtualenv_variants(monkeypatch, tmp_path):
    (tmp_path / "manage.py").touch()
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch(mode=0o755)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    assert runner.django_command(tmp_path, None)[1][0] == str(python)
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "missing"))
    with pytest.raises(click.ClickException, match="active virtualenv"):
        runner.django_command(tmp_path, None)


def test_vite_detection_manager_and_priority(monkeypatch, tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite"}, "devDependencies": {"vite": "x"}})
    )
    (tmp_path / "pnpm-lock.yaml").touch()
    executable(monkeypatch, "pnpm")
    assert runner.discover_type(tmp_path)[0] == "vite"
    assert runner.vite_command(tmp_path, None)[1] == (
        "pnpm", "run", "dev", "--host", "0.0.0.0", "--port", "{port}",
        "--strictPort",
    )
    (tmp_path / "yarn.lock").touch()
    assert runner.package_manager(tmp_path, runner._vite_manifest(tmp_path)) == "pnpm"
    (tmp_path / "package-lock.json").touch()
    assert runner.package_manager(tmp_path, runner._vite_manifest(tmp_path)) == "pnpm"
    executable(monkeypatch, "npm")
    assert runner.package_manager(tmp_path, runner._vite_manifest(tmp_path)) == "npm"
    (tmp_path / "bun.lock").touch()
    executable(monkeypatch, "bun", "pnpm", "npm")
    assert runner.package_manager(tmp_path, runner._vite_manifest(tmp_path)) == "bun"


@pytest.mark.parametrize("manifest", ["[]", '{"scripts": {}}'])
def test_ineligible_vite_manifest(tmp_path, manifest):
    (tmp_path / "package.json").write_text(manifest)
    if manifest == "[]":
        with pytest.raises(click.ClickException, match="object"):
            runner._vite_manifest(tmp_path)
    else:
        assert runner._vite_manifest(tmp_path) is None


def test_invalid_vite_json(tmp_path):
    (tmp_path / "package.json").write_text("{")
    with pytest.raises(click.ClickException, match="valid package"):
        runner._vite_manifest(tmp_path)


def test_framework_ambiguity_and_custom_plan(monkeypatch, tmp_path):
    (tmp_path / "manage.py").touch()
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite"}, "dependencies": {"vite": "x"}})
    )
    with pytest.raises(click.ClickException, match="both django and vite"):
        runner.discover_type(tmp_path)
    monkeypatch.setattr(ports, "port_available", lambda _: True)
    plan = runner.build_plan(tmp_path, "hello", None, 3000, ("echo", "ok"))
    assert plan.type == "custom" and plan.command == ("echo", "ok")
    with pytest.raises(click.ClickException, match="requires --port"):
        runner.build_plan(tmp_path, "hello", None, None, ("echo",))


def test_custom_plan_interpolates_configured_port_placeholder(monkeypatch, tmp_path):
    monkeypatch.setattr(ports, "port_available", lambda _: True)

    plan = runner.build_plan(
        tmp_path, "hello", None, 8123, ("server", "--port", "{port}", "{}")
    )

    assert plan.command == ("server", "--port", "8123", "{}")


def test_detected_command_keeps_the_braces_in_a_project_path(monkeypatch, tmp_path):
    monkeypatch.setattr(ports, "port_available", lambda _: True)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    project = tmp_path / "sh{op}"
    python = project / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch(mode=0o755)
    (project / "manage.py").touch()

    plan = runner.build_plan(project, "shop", None, 8123, ())

    assert plan.command == (str(python), "manage.py", "runserver", "0.0.0.0:8123")


def test_port_selection(monkeypatch):
    monkeypatch.setattr(ports, "port_available", lambda port: port == 8002)
    assert ports.select_port(8000, False) == 8002
    with pytest.raises(click.ClickException, match="already"):
        ports.select_port(8000, True)
    monkeypatch.setattr(ports, "port_available", lambda _: False)
    with pytest.raises(click.ClickException, match="no free"):
        ports.select_port(65535, False)


def test_bridge_model_is_ephemeral():
    text = runner.render_override(runner.create_run_bridge_compose("demo", 8123))
    assert "caddy:2.11.4-alpine" in text
    assert "restart: no" in text and "external: true" in text
    assert "localghost:" in text
    assert "traefik.docker.network=localghost" in text
    assert "Host(`demo.localhost`)" in text
    assert "io.localghost.managed=true" in text
    assert "io.localghost.tls-domains=demo.localhost" in text
    assert "ports:" not in text


def test_bridge_passes_the_hubs_forwarded_headers_through():
    # Traefik is the edge that saw the client, so the bridge must not replace
    # its client address and scheme with its own view of the internal hop.
    bridge = runner.create_run_bridge_compose("demo", 8123)["services"]["bridge"]
    command = list(bridge["command"])
    assert command[:6] == [
        "caddy",
        "reverse-proxy",
        "--from",
        ":8080",
        "--to",
        "http://host.docker.internal:8123",
    ]
    headers = [command[i + 1] for i, arg in enumerate(command) if arg == "--header-up"]
    assert headers == [
        "X-Forwarded-For: {http.request.header.X-Forwarded-For}",
        "X-Forwarded-Proto: {http.request.header.X-Forwarded-Proto}",
    ]


def test_bridge_keeps_a_dollar_sign_in_the_project_path():
    # Compose reads `$` as the start of a variable, and `$$` as itself.
    bridge = runner.create_run_bridge_compose("demo", 8123, Path("/work/pay${ment"))
    labels = bridge["services"]["bridge"]["labels"]
    assert "io.localghost.source-path=/work/pay$${ment" in labels


def test_bridge_stops_at_once():
    # Asked nicely, Caddy waits five seconds for a connection that the hub opened
    # and never used, long after the application has gone.
    bridge = runner.create_run_bridge_compose("demo", 8123)["services"]["bridge"]
    assert bridge["stop_signal"] == "SIGKILL"


@pytest.mark.parametrize(
    ("listens_at", "tries", "healthy"), [(1, 1, True), (4, 4, True), (99, 8, False)]
)
def test_bridge_health_follows_the_application_port(
    tmp_path, listens_at, tries, healthy
):
    # The hub drops the route of a container that is not healthy, so the ghost
    # page takes over when the application dies instead of a bare 502. The
    # probe connects the way the proxy does, to the same host and port.
    asked = tmp_path / "asked"
    connect = tmp_path / "nc"
    connect.write_text(
        f'#!/bin/sh\necho "$@" >>{asked}\n[ $(wc -l <{asked}) -ge {listens_at} ]\n'
    )
    connect.chmod(0o755)
    bridge = runner.create_run_bridge_compose("demo", 8123)["services"]["bridge"]
    kind, probe = bridge["healthcheck"]["test"]
    assert kind == "CMD-SHELL"

    found = subprocess.run(
        ["sh", "-c", probe], env={"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    )

    assert (found.returncode == 0) is healthy
    assert asked.read_text().splitlines() == (
        ["-z -w 1 host.docker.internal 8123"] * tries
    )


def test_bridge_health_is_slow_to_flap_and_quick_to_start():
    bridge = runner.create_run_bridge_compose("demo", 8123)["services"]["bridge"]
    health = bridge["healthcheck"]
    # A dev server that reloads in a moment must not lose its route.
    assert health["interval"] == "10s"
    assert health["retries"] == 2
    # While it starts, one check follows the other. Many a build takes a minute.
    assert health["start_interval"] == "100ms"
    assert health["start_period"] == "2m"


def test_bridge_health_check_ends_by_itself():
    # Docker kills the shell of one that takes too long, but not what that started.
    # Nothing in the container clears it away, so the dead processes would pile up.
    bridge = runner.create_run_bridge_compose("demo", 8123)["services"]["bridge"]
    health = bridge["healthcheck"]
    tries = len(re.search(r"for _ in ([\d ]+);", health["test"][1]).group(1).split())
    # What each takes with a server that doesn't answer, and the wait after it.
    assert tries * (1 + 0.1) < int(health["timeout"].removesuffix("s"))


def test_collision_inspects_any_router(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[1] == "ps":
            return CompletedProcess(command, 0, "abc\n", "")
        container = {
            "Id": "abc",
            "Config": {
                "Labels": {"traefik.http.routers.other.rule": "Host(`demo.localhost`)"}
            },
        }
        return CompletedProcess(command, 0, json.dumps([container]), "")

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.find_route_collision("demo") == "abc"
    assert len(calls) == 2


def test_collision_detects_compound_host_rule(monkeypatch):
    def run(command, **kwargs):
        if command[1] == "ps":
            return CompletedProcess(command, 0, "abc\n", "")
        container = {
            "Id": "abc",
            "Config": {
                "Labels": {
                    "traefik.http.routers.other.rule": (
                        "Host(`demo.localhost`) && PathPrefix(`/api`)"
                    )
                }
            },
        }
        return CompletedProcess(command, 0, json.dumps([container]), "")

    monkeypatch.setattr(runner.subprocess, "run", run)
    assert runner.find_route_collision("demo") == "abc"


def test_collision_none_and_docker_errors(monkeypatch):
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda command, **kwargs: CompletedProcess(command, 0, "", ""),
    )
    assert runner.find_route_collision("demo") is None


def test_vite_declared_manager_and_missing_executable(monkeypatch, tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "packageManager": "bun@1.0.0",
                "scripts": {"dev": "vite"},
                "dependencies": {"vite": "x"},
            }
        )
    )
    manifest = runner._vite_manifest(tmp_path)
    assert runner.package_manager(tmp_path, manifest) == "bun"
    monkeypatch.setattr(runner.shutil, "which", lambda _: None)
    with pytest.raises(click.ClickException, match="was not found"):
        runner.vite_command(tmp_path, None)


def test_astro_detection_and_command(monkeypatch, tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({
            "scripts": {"dev": "astro dev"},
            "devDependencies": {"astro": "x"},
        })
    )
    executable(monkeypatch, "npm")
    assert runner.discover_type(tmp_path)[0] == "astro"
    assert runner._astro_manifest(tmp_path) is not None
    assert runner.astro_command(tmp_path, None) == (4321, (
        "npm", "run", "dev", "--",
        "--port", "{port}", "--host", "0.0.0.0",
    ))


def test_astro_without_dev_script(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"devDependencies": {"astro": "x"}})
    )
    assert runner._astro_manifest(tmp_path) is None


def test_astro_without_dependency(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite"}})
    )
    assert runner._astro_manifest(tmp_path) is None


def test_astro_vite_ambiguity(monkeypatch, tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({
            "scripts": {"dev": "astro dev"},
            "dependencies": {"astro": "x", "vite": "x"},
        })
    )
    with pytest.raises(click.ClickException, match="both vite and astro"):
        runner.discover_type(tmp_path)


def test_astro_django_ambiguity(monkeypatch, tmp_path):
    (tmp_path / "manage.py").touch()
    (tmp_path / "package.json").write_text(
        json.dumps({
            "scripts": {"dev": "astro dev"},
            "devDependencies": {"astro": "x"},
        })
    )
    with pytest.raises(click.ClickException, match="both django and astro"):
        runner.discover_type(tmp_path)


def test_astro_command_missing_manifest(monkeypatch, tmp_path):
    with pytest.raises(click.ClickException, match="Astro requires"):
        runner.astro_command(tmp_path, None)


def test_astro_plan_with_detection(monkeypatch, tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({
            "scripts": {"dev": "astro dev"},
            "devDependencies": {"astro": "x"},
        })
    )
    executable(monkeypatch, "npm")
    monkeypatch.setattr(ports, "port_available", lambda _: True)
    plan = runner.build_plan(tmp_path, "astro-site", None, None, ())
    assert plan.type == "astro"
    assert plan.port == 4321
    assert plan.command == (
        "npm", "run", "dev", "--",
        "--port", "4321", "--host", "0.0.0.0",
    )


def test_astro_plan_explicit_framework(monkeypatch, tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({
            "scripts": {"dev": "astro dev"},
            "devDependencies": {"astro": "x"},
        })
    )
    executable(monkeypatch, "npm")
    monkeypatch.setattr(ports, "port_available", lambda _: True)
    plan = runner.build_plan(tmp_path, "site", "astro", None, ())
    assert plan.type == "astro"


def test_nested_framework_root_drives_name_and_working_directory(
    monkeypatch, tmp_path
):
    root = tmp_path / "customer-portal"
    nested = root / "src" / "accounts"
    nested.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "manage.py").touch()
    (root / "uv.lock").touch()
    executable(monkeypatch, "uv")
    monkeypatch.setattr(ports, "port_available", lambda _: True)

    plan = runner.build_plan(nested, None, None, None, ())

    assert plan.type == "django"
    assert plan.name == "customer-portal"
    assert plan.project_root == root
    assert plan.working_directory == root


def test_framework_search_stops_at_worktree_boundary(tmp_path):
    outside = tmp_path / "outside"
    checkout = outside / "checkout"
    nested = checkout / "src"
    nested.mkdir(parents=True)
    (checkout / ".git").touch()
    (outside / "manage.py").touch()

    with pytest.raises(click.ClickException, match="could not detect"):
        runner.discover_type(nested)


def test_modern_cakephp_detection_and_plan(monkeypatch, tmp_path):
    root = tmp_path / "bakery"
    webroot = root / "webroot"
    cake = root / "bin" / "cake"
    webroot.mkdir(parents=True)
    cake.parent.mkdir()
    cake.touch()
    cake.chmod(0o755)
    (root / "composer.json").write_text(
        json.dumps({"require": {"cakephp/cakephp": "^5.0"}})
    )
    monkeypatch.setattr(ports, "port_available", lambda _: True)

    plan = runner.build_plan(webroot, None, None, None, ())

    assert plan.type == "cakephp"
    assert plan.name == "bakery"
    assert plan.port == 8765
    assert plan.project_root == root
    assert plan.working_directory == root
    assert plan.command == (
        "bin/cake", "server", "-H", "0.0.0.0", "-p", "8765"
    )


def test_modern_cakephp_non_executable_wrapper_uses_php(monkeypatch, tmp_path):
    cake = tmp_path / "bin" / "cake"
    cake.parent.mkdir()
    cake.touch()
    (cake.parent / "cake.php").touch()
    (tmp_path / "composer.json").write_text(
        json.dumps({"require": {"cakephp/cakephp": "^4.0"}})
    )
    executable(monkeypatch, "php")

    port, command, working_directory = runner.cakephp_command(tmp_path, 9000)

    assert port == 9000
    assert command[:2] == ("php", "bin/cake.php")
    assert working_directory == tmp_path


def test_legacy_cakephp_uses_webroot_without_naming_it_webroot(
    monkeypatch, tmp_path
):
    root = tmp_path / "legacy-shop"
    webroot = root / "app" / "webroot"
    config = root / "app" / "Config"
    webroot.mkdir(parents=True)
    config.mkdir()
    (webroot / "index.php").touch()
    (config / "core.php").touch()
    executable(monkeypatch, "php")
    monkeypatch.setattr(ports, "port_available", lambda _: True)

    plan = runner.build_plan(webroot, None, None, None, ())

    assert plan.type == "cakephp"
    assert plan.name == "legacy-shop"
    assert plan.project_root == root
    assert plan.working_directory == webroot
    assert plan.command == ("php", "-S", "0.0.0.0:8765")


def test_laravel_detection_from_public_directory(monkeypatch, tmp_path):
    root = tmp_path / "orders"
    public = root / "public"
    public.mkdir(parents=True)
    (root / "artisan").touch()
    (root / "composer.json").write_text(
        json.dumps({"require": {"laravel/framework": "^12.0"}})
    )
    executable(monkeypatch, "php")
    monkeypatch.setattr(ports, "port_available", lambda _: True)

    plan = runner.build_plan(public, None, None, None, ())

    assert plan.type == "laravel"
    assert plan.name == "orders"
    assert plan.working_directory == root
    assert plan.command == (
        "php", "artisan", "serve", "--host=0.0.0.0", "--port=8000"
    )


def test_build_plan_runs_a_generic_php_project(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda name: "/usr/bin/php")
    (tmp_path / ".git").mkdir()
    _composer_at(tmp_path)
    public = tmp_path / "public"
    public.mkdir()
    (public / "index.php").touch()

    # An explicit name sidesteps deriving one from tmp_path's basename, which
    # pytest gives underscores and would fail DNS-safe validation.
    plan = runner.build_plan(tmp_path, "php-site", None, None, ())

    assert plan.type == "php"
    assert plan.project_root == tmp_path
    assert plan.working_directory == public


def test_php_and_javascript_markers_at_same_root_are_ambiguous(tmp_path):
    (tmp_path / "artisan").touch()
    (tmp_path / "composer.json").write_text(
        json.dumps({"require": {"laravel/framework": "^12.0"}})
    )
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite"}, "dependencies": {"vite": "x"}})
    )

    with pytest.raises(click.ClickException, match="both vite and laravel"):
        runner.discover_type(tmp_path)


def test_vite_plan_through_build_plan(monkeypatch, tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({
            "scripts": {"dev": "vite"},
            "devDependencies": {"vite": "x"},
        })
    )
    executable(monkeypatch, "npm")
    monkeypatch.setattr(ports, "port_available", lambda _: True)
    plan = runner.build_plan(tmp_path, "vite-site", None, None, ())
    assert plan.type == "vite"
    assert plan.port == 5173
    assert "--host" in plan.command and "--strictPort" in plan.command


def test_django_virtualenv_active(monkeypatch, tmp_path):
    (tmp_path / "manage.py").touch()
    python = tmp_path / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch(mode=0o755)
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "venv"))
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    assert runner.django_command(tmp_path, None)[1][0] == str(python)


@pytest.fixture
def free_port(monkeypatch):
    """execute() refuses a taken port; these tests are not about that check."""
    monkeypatch.setattr(ports, "port_available", lambda _: True)


def test_detected_plan_and_small_helpers(monkeypatch, tmp_path):
    (tmp_path / "manage.py").touch()
    (tmp_path / "uv.lock").touch()
    executable(monkeypatch, "uv")
    monkeypatch.setattr(ports, "port_available", lambda _: True)
    plan = runner.build_plan(tmp_path, "demo", None, None, ())
    assert plan.port == 8000 and "0.0.0.0:8000" in plan.command[-1]
    (tmp_path / ".env").write_text("# comment\nCOMPOSE_PROJECT_NAME='fine'\n")
    assert runner._dotenv_name(tmp_path / ".env") == "fine"
    assert runner._dotenv_name(tmp_path / "none") is None
    assert ports.port_available(0)


def test_dotenv_name_reads_past_text_that_is_not_utf8(tmp_path):
    """Compose takes the name from such a file, so an old comment in it is no
    reason not to run."""
    (tmp_path / ".env").write_bytes(b"# d\xe9j\xe0 vu\nCOMPOSE_PROJECT_NAME=fine\n")

    assert runner._dotenv_name(tmp_path / ".env") == "fine"


def test_a_dotenv_nobody_may_read_is_named(monkeypatch, tmp_path):
    (tmp_path / ".env").touch()

    def refuse(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "read_text", refuse)

    with pytest.raises(click.ClickException, match=r"could not read .*\.env.*denied"):
        runner._dotenv_name(tmp_path / ".env")


def test_package_manager_and_compose_failures(monkeypatch, tmp_path):
    with pytest.raises(click.ClickException, match="unsupported"):
        runner.package_manager(tmp_path, {"packageManager": "madeup@1"})
    plan = runner.RunPlan("x", "custom", ("x",), 1, "p", "services: {}\n")
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda command, **kwargs: CompletedProcess(command, 4),
    )
    with pytest.raises(click.exceptions.Exit):
        runner.stop_bridge(plan)


def test_runner_remaining_failure_helpers(monkeypatch, tmp_path):
    with pytest.raises(click.ClickException, match="Django requires"):
        runner.django_command(tmp_path, None)
    with pytest.raises(click.ClickException, match="Vite requires"):
        runner.vite_command(tmp_path, None)
    with pytest.raises(click.ClickException, match="could not detect"):
        runner.discover_type(tmp_path)
    with pytest.raises(click.ClickException, match="--type must be"):
        runner.build_plan(tmp_path, "demo", "wrong", 1, ())
    (tmp_path / ".env").write_text("OTHER=x\n")
    assert runner._dotenv_name(tmp_path / ".env") is None
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    monkeypatch.setattr(runner, "_dotenv_name", lambda _: None)
    safe = tmp_path / "safe-name"
    safe.mkdir()
    assert runner.resolve_name(safe) == "safe-name"


def test_collision_and_compose_missing_docker(monkeypatch):
    def no_docker(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(runner.subprocess, "run", no_docker)
    with pytest.raises(click.ClickException, match="docker is required"):
        runner.find_route_collision("demo")
    with pytest.raises(click.ClickException, match="docker is required"):
        runner.start_bridge(runner.RunPlan("x", "c", (), 1, "p", ""))


def test_execute_cleanup_failure_returns_failure(monkeypatch, free_port):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)

    def fail_stop(plan):
        raise RuntimeError("leak")

    monkeypatch.setattr(runner, "stop_bridge", fail_stop)

    class Child:
        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("x", "custom", ("x",), 1, "p", "")
    assert runner.execute(plan, lambda: None) == 1


def test_execute_prefers_planned_working_directory(monkeypatch, tmp_path, free_port):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    recorded = {}

    class Child:
        def wait(self):
            return 0

    def popen(*args, **kwargs):
        recorded["cwd"] = kwargs["cwd"]
        return Child()

    monkeypatch.setattr(runner.subprocess, "Popen", popen)
    planned = tmp_path / "app" / "webroot"
    plan = runner.RunPlan(
        "x", "cakephp", ("php", "-S", "0"), 1, "p", "", tmp_path, planned
    )

    assert runner.execute(plan, lambda: None, cwd=tmp_path) == 0
    assert recorded["cwd"] == planned


def test_execute_interrupt_terminates_child(monkeypatch, free_port):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)

    class Child:
        terminated = False

        def wait(self):
            if not self.terminated:
                raise KeyboardInterrupt
            return 0

        def terminate(self):
            self.terminated = True

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    assert runner.execute(runner.RunPlan("x", "c", (), 1, "p", ""), lambda: None) == 130


def test_termination_handler_grace_then_force_quit(monkeypatch):
    clock = iter([0.0, 0.5, 0.8, 3.0, 3.03, 4.9, 5.1])
    monkeypatch.setattr(runner.time, "monotonic", lambda: next(clock))
    old_handlers = runner._install_termination_handlers()
    try:
        with pytest.raises(runner._TerminationSignal):
            runner.signal.raise_signal(runner.signal.SIGINT)  # first press
        # A repeat within the grace period is ignored...
        runner.signal.raise_signal(runner.signal.SIGINT)
        runner.signal.raise_signal(runner.signal.SIGTERM)
        # ...but a repeat after it force-quits cleanly.
        with pytest.raises(runner._ForceQuit):
            runner.signal.raise_signal(runner.signal.SIGINT)
        # Held down, the key would at once give up on the route as well.
        runner.signal.raise_signal(runner.signal.SIGINT)
        runner.signal.raise_signal(runner.signal.SIGINT)
        with pytest.raises(runner._ForceQuit):
            runner.signal.raise_signal(runner.signal.SIGINT)
    finally:
        runner._restore_termination_handlers(old_handlers)


def test_execute_force_quits_stuck_child(monkeypatch, free_port):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    received = []

    def killpg(pid, signum):
        received.append(signum)

    monkeypatch.setattr(runner.os, "killpg", killpg)
    waits = {"count": 0}

    class Child:
        pid = 123

        def wait(self, timeout=None):
            waits["count"] += 1
            if waits["count"] == 1:
                raise KeyboardInterrupt
            raise runner._ForceQuit(2)

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("x", "custom", ("x",), 1, "p", "")
    assert runner.execute(plan, lambda: None) == 130
    assert received == [runner.signal.SIGINT, runner.signal.SIGKILL]


def test_execute_bridge_cleanup_interrupted_by_force_quit(monkeypatch, free_port):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    attempts = []

    def stop(plan):
        attempts.append(plan)
        raise runner._ForceQuit(2)

    monkeypatch.setattr(runner, "stop_bridge", stop)

    class Child:
        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("x", "custom", ("x",), 1, "p", "")
    assert runner.execute(plan, lambda: None) == 0
    assert len(attempts) == 1


def test_execute_retries_bridge_cleanup_after_termination_signal(
    monkeypatch, free_port
):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    attempts = []

    def stop(plan):
        attempts.append(plan)
        if len(attempts) == 1:
            raise runner._TerminationSignal(2)

    monkeypatch.setattr(runner, "stop_bridge", stop)

    class Child:
        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("x", "custom", ("x",), 1, "p", "")
    assert runner.execute(plan, lambda: None) == 0
    assert len(attempts) == 2


def test_port_in_use_and_vite_without_dependency(tmp_path):
    with socket.socket() as listener:
        listener.bind(("0.0.0.0", 0))
        assert not ports.port_available(listener.getsockname()[1])
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"dev": "x"}}))
    assert runner._vite_manifest(tmp_path) is None


def test_compose_uses_stdin(monkeypatch, tmp_path):
    monkeypatch.setattr(ports, "port_available", lambda _: True)
    plan = runner.build_plan(tmp_path, "demo", None, 3000, ("echo",))
    recorded = {}

    def run(command, **kwargs):
        recorded.update(command=command, **kwargs)
        return CompletedProcess(command, 0)

    monkeypatch.setattr(runner.subprocess, "run", run)
    runner.start_bridge(plan)
    assert recorded["command"][0:6] == [
        "docker",
        "compose",
        "--project-name",
        plan.project,
        "--file",
        "-",
    ]
    assert recorded["input"] == plan.bridge_yaml


def test_execute_lifecycle_and_cleanup(monkeypatch, tmp_path, free_port):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    stopped = []
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: stopped.append(plan))

    class Child:
        def wait(self):
            return 7

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("x", "custom", ("x",), 1, "p", "")
    assert runner.execute(plan, lambda: None) == 7
    assert stopped


def test_execute_spawn_and_cleanup_failure(monkeypatch, free_port):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)

    def fail_spawn(*args, **kwargs):
        raise OSError("nope")

    def fail_stop(plan):
        raise RuntimeError("leak")

    monkeypatch.setattr(runner.subprocess, "Popen", fail_spawn)
    monkeypatch.setattr(runner, "stop_bridge", fail_stop)
    with pytest.raises(click.ClickException, match="could not start"):
        runner.execute(runner.RunPlan("x", "custom", ("x",), 1, "p", ""), lambda: None)


def test_execute_cleans_up_after_partial_bridge_start(monkeypatch):
    cleaned = []

    def partial_start(plan):
        raise click.exceptions.Exit(3)

    monkeypatch.setattr(runner, "start_bridge", partial_start)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: cleaned.append(plan))

    with pytest.raises(click.exceptions.Exit):
        runner.execute(runner.RunPlan("x", "custom", ("x",), 1, "p", ""), lambda: None)

    assert cleaned


def test_termination_signals_the_child_process_group(monkeypatch):
    received = []

    class Child:
        pid = 123

    def killpg(pid, signum):
        received.append((pid, signum))

    monkeypatch.setattr(runner.os, "killpg", killpg)
    runner._terminate_process_tree(Child(), runner.signal.SIGTERM)
    assert received == [(123, runner.signal.SIGTERM)]


def test_termination_falls_back_to_send_signal(monkeypatch):
    received = []

    class Child:
        pid = 123

        def send_signal(self, signum):
            received.append(signum)

    monkeypatch.setattr(
        runner.os,
        "killpg",
        lambda pid, signum: (_ for _ in ()).throw(ProcessLookupError),
    )
    runner._terminate_process_tree(Child(), runner.signal.SIGTERM)
    assert received == [runner.signal.SIGTERM]


def _composer(tmp_path, *packages):
    (tmp_path / "composer.json").write_text(
        json.dumps({"require": {name: "*" for name in packages}})
    )


def test_composer_manifest_rejects_malformed_json(tmp_path):
    (tmp_path / "composer.json").write_text("{not json")

    with pytest.raises(click.ClickException, match="could not read valid composer"):
        runner._composer_manifest(tmp_path)


def test_composer_manifest_rejects_a_non_object(tmp_path):
    (tmp_path / "composer.json").write_text("[]")

    with pytest.raises(click.ClickException, match="must contain an object"):
        runner._composer_manifest(tmp_path)


def test_composer_manifest_is_absent_without_a_file(tmp_path):
    assert runner._composer_manifest(tmp_path) is None


def test_cakephp_requires_its_binary_and_dependency(tmp_path):
    _composer(tmp_path, "cakephp/cakephp")

    with pytest.raises(click.ClickException, match="requires bin/cake"):
        runner.cakephp_command(tmp_path, None)


def test_cakephp_rejects_a_non_executable_binary_without_a_php_entrypoint(tmp_path):
    _composer(tmp_path, "cakephp/cakephp")
    binary = tmp_path / "bin" / "cake"
    binary.parent.mkdir()
    binary.touch(mode=0o644)

    with pytest.raises(click.ClickException, match="bin/cake.php was not found"):
        runner.cakephp_command(tmp_path, None)


def test_laravel_requires_artisan_and_its_dependency(tmp_path):
    _composer(tmp_path, "laravel/framework")

    with pytest.raises(click.ClickException, match="requires artisan"):
        runner.laravel_command(tmp_path, None)


def test_php_command_serves_the_docroot_from_the_project_root(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda name: "/usr/bin/php")
    public = tmp_path / "public"
    public.mkdir()
    (public / "index.php").touch()

    port, command, working_directory = runner.php_command(tmp_path, None)

    assert port == 8080
    assert command == ("php", "-S", "0.0.0.0:{port}")
    assert working_directory == public


def test_php_command_honours_a_requested_port(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda name: "/usr/bin/php")
    (tmp_path / "index.php").touch()

    port, _, working_directory = runner.php_command(tmp_path, 9001)

    assert port == 9001
    assert working_directory == tmp_path


def test_php_command_requires_the_php_executable(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda name: None)
    (tmp_path / "index.php").touch()

    with pytest.raises(click.ClickException, match="PHP project runner"):
        runner.php_command(tmp_path, None)


def test_discover_type_reports_a_missing_requested_root(tmp_path):
    (tmp_path / ".git").mkdir()

    with pytest.raises(click.ClickException, match="could not find a django project"):
        runner.discover_type(tmp_path, "django")


def test_requesting_an_unknown_type_lists_the_valid_ones(tmp_path):
    with pytest.raises(click.ClickException, match="--type must be"):
        runner.discover_type(tmp_path, "rails")


def test_a_requested_type_keeps_walking_past_an_unrelated_root(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "manage.py").touch()
    nested = tmp_path / "frontend"
    nested.mkdir()
    (nested / "package.json").write_text(json.dumps({"scripts": {"dev": "vite"}}))

    assert runner.discover_type(nested, "django") == ("django", tmp_path)


def test_a_dockerfile_does_not_make_a_django_project_ambiguous(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "manage.py").touch()
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")

    assert runner.discover_type(tmp_path) == ("django", tmp_path)


def test_save_sees_the_dockerfile_django_pair_as_ambiguous(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "manage.py").touch()
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")

    with pytest.raises(click.ClickException) as error:
        runner.discover_type(tmp_path, allowed=runner.SAVABLE_NON_COMPOSE_TYPES)

    assert "both dockerfile and django were detected" in str(error.value)
    assert "--type dockerfile or --type django" in str(error.value)


def test_compose_and_django_are_ambiguous_for_run(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "manage.py").touch()
    (tmp_path / "compose.yaml").write_text("services: {}\n")

    with pytest.raises(click.ClickException, match="both compose and django"):
        runner.discover_type(tmp_path)


def test_requesting_a_type_the_command_rejects_says_so(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")

    with pytest.raises(click.ClickException) as error:
        runner.discover_type(tmp_path, "dockerfile")

    assert "'dockerfile' cannot be run" in str(error.value)
    assert "localghost save --type dockerfile --port" in str(error.value)


def test_search_path_stops_at_any_vcs_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for marker in (".git", ".hg", ".svn"):
        root = tmp_path / marker.lstrip(".")
        nested = root / "a" / "b"
        nested.mkdir(parents=True)
        (root / marker).mkdir()

        candidates = runner._search_path(nested)

        assert candidates[0] == nested
        assert candidates[-1] == root, f"{marker} did not bound the search"


def test_search_path_never_reaches_home_or_above(tmp_path, monkeypatch):
    home = tmp_path / "home"
    nested = home / "projects" / "app"
    nested.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))

    candidates = runner._search_path(nested)

    assert home not in candidates, "$HOME must never be a project root"
    assert tmp_path not in candidates, "directories above $HOME must be excluded"
    assert candidates == [nested, home / "projects"]


def test_search_path_outside_home_stops_below_the_filesystem_root(
    tmp_path, monkeypatch
):
    # Build a project tree and a $HOME that are siblings under tmp_path, so
    # the only shared ancestor is tmp_path itself. The expected candidates
    # are pinned exactly, so the assertion cannot pass because of a stray
    # VCS marker somewhere in the ambient filesystem above tmp_path.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    nested = tmp_path / "elsewhere" / "a" / "b"
    nested.mkdir(parents=True)

    candidates = runner._search_path(nested)

    assert candidates == [nested, nested.parent, tmp_path / "elsewhere"]
    assert Path("/") not in candidates


def test_search_path_excludes_home_even_when_home_has_a_vcs_marker(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    nested = home / "projects" / "app"
    nested.mkdir(parents=True)
    (home / ".git").mkdir()
    monkeypatch.setenv("HOME", str(home))

    candidates = runner._search_path(nested)

    assert home not in candidates, (
        "$HOME must never be a candidate, even with a VCS marker"
    )
    assert candidates == [nested, home / "projects"]


def test_search_path_at_home_returns_no_candidates(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    assert runner._search_path(home) == []


def _composer_at(directory, *packages):
    (directory / "composer.json").write_text(
        json.dumps({"require": {name: "*" for name in packages}})
    )


def test_compose_and_dockerfile_are_detected_types(tmp_path):
    (tmp_path / "compose.yaml").write_text("services: {}\n")
    (tmp_path / "Dockerfile").write_text("FROM scratch\n")

    assert runner._types_at(tmp_path) == ["compose", "dockerfile"]


@pytest.mark.parametrize(
    "filename",
    ["compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml"],
)
def test_every_compose_filename_is_detected(tmp_path, filename):
    (tmp_path / filename).write_text("services: {}\n")

    assert runner._types_at(tmp_path) == ["compose"]


def test_php_is_detected_from_composer_alone(tmp_path):
    _composer_at(tmp_path)

    assert runner._types_at(tmp_path) == ["php"]


@pytest.mark.parametrize("docroot", ["public", "web", "htdocs", "www"])
def test_php_is_detected_from_a_docroot_alone(tmp_path, docroot):
    target = tmp_path / docroot
    target.mkdir()
    (target / "index.php").touch()

    assert runner._types_at(tmp_path) == ["php"]
    assert runner._php_docroot(tmp_path) == target


def test_php_docroot_falls_back_to_the_project_root(tmp_path):
    (tmp_path / "index.php").touch()

    assert runner._php_docroot(tmp_path) == tmp_path


def test_php_docroot_is_absent_without_an_entrypoint(tmp_path):
    _composer_at(tmp_path)

    assert runner._php_docroot(tmp_path) is None


def test_cakephp_outranks_generic_php(tmp_path):
    _composer_at(tmp_path, "cakephp/cakephp")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "cake").touch()

    assert runner._types_at(tmp_path) == ["cakephp"]


def test_laravel_outranks_generic_php(tmp_path):
    _composer_at(tmp_path, "laravel/framework")
    (tmp_path / "artisan").touch()

    assert runner._types_at(tmp_path) == ["laravel"]


def test_a_laravel_project_missing_artisan_degrades_to_php(tmp_path):
    _composer_at(tmp_path, "laravel/framework")

    assert runner._types_at(tmp_path) == ["php"]


def test_dockerfile_is_save_only(tmp_path):
    assert "dockerfile" in runner.SAVABLE_NON_COMPOSE_TYPES
    assert "dockerfile" not in runner.RUN_TYPES


def test_default_ports_cover_every_runnable_host_type():
    host_types = [
        item for item in runner.RUN_TYPES if item not in ("compose",)
    ]
    assert set(runner.DEFAULT_PORTS) == set(host_types)


def test_generic_php_resolves_to_the_outermost_php_root(tmp_path):
    """A bare index.php in public/ must not make public/ the project root."""
    root = tmp_path / "brochure-site"
    public = root / "public"
    public.mkdir(parents=True)
    (root / ".git").mkdir()
    (public / "index.php").touch()

    assert runner.discover_type(public) == ("php", root)


def test_generic_php_resolves_at_its_own_root(tmp_path):
    root = tmp_path / "solo-site"
    root.mkdir()
    (root / ".git").mkdir()
    (root / "index.php").touch()

    assert runner.discover_type(root) == ("php", root)


def test_requested_php_also_resolves_to_the_outermost_root(tmp_path):
    root = tmp_path / "brochure-site"
    public = root / "public"
    public.mkdir(parents=True)
    (root / ".git").mkdir()
    (public / "index.php").touch()

    assert runner.discover_type(public, "php") == ("php", root)


def test_weak_php_match_prefers_the_nearer_of_two_bare_index_files(tmp_path):
    """Round 2 reverses round 1's 'outermost wins' for a bare index.php:
    with no stronger project signal anywhere, the nearest weak match wins,
    not the outermost one."""
    root = tmp_path / "legacy-shop"
    webroot = root / "app" / "webroot"
    webroot.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "index.php").touch()
    (webroot / "index.php").touch()

    assert runner.discover_type(webroot) == ("php", webroot)


def test_pinned_root_accepts_a_weak_php_match(monkeypatch, tmp_path):
    """A pinned root never walks, so even a weak bare-index.php match must
    resolve at the pin itself rather than deferring to a stronger project
    further out (there is nothing further out to defer to)."""
    root = tmp_path / "legacy-shop"
    root.mkdir()
    (root / "index.php").touch()
    monkeypatch.setattr(runner.shutil, "which", lambda name: "/usr/bin/php")
    monkeypatch.setattr(ports, "port_available", lambda _: True)

    plan = runner.build_plan(root, "legacy-shop", None, None, (), pinned=root)

    assert plan.type == "php"
    assert plan.project_root == root
    assert plan.working_directory == root


def test_pinned_root_rejects_a_type_not_detected_there(tmp_path):
    root = tmp_path / "backend"
    root.mkdir()
    (root / "manage.py").touch()

    with pytest.raises(click.ClickException, match="no vite project"):
        runner.build_plan(root, "demo", "vite", None, (), pinned=root)


def test_pinned_root_never_walks_to_discover_type(monkeypatch, tmp_path):
    """Regression: the pinned branch must resolve purely against what is
    at the pin, never falling through to discover_type's ancestor walk."""
    root = tmp_path / "backend"
    root.mkdir()
    (root / "manage.py").touch()

    def fail_discover_type(*args, **kwargs):
        pytest.fail("discover_type was called for a pinned root")

    monkeypatch.setattr(runner, "discover_type", fail_discover_type)

    with pytest.raises(click.ClickException, match="no vite project"):
        runner.build_plan(root, "demo", "vite", None, (), pinned=root)


def test_php_project_root_does_not_cross_into_an_unrelated_parent(tmp_path):
    """A composer.json project root must win immediately over walking
    further out to an unrelated composer.json higher in the tree."""
    root = tmp_path / "monorepo"
    billing = root / "services" / "billing"
    billing.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "composer.json").write_text(json.dumps({"require": {"some/pkg": "^1.0"}}))
    _composer_at(billing, "some/other-pkg")

    assert runner.discover_type(billing) == ("php", billing)


def test_php_project_root_from_a_docroot_inside_a_monorepo(tmp_path):
    root = tmp_path / "monorepo"
    billing = root / "services" / "billing"
    public = billing / "public"
    public.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "composer.json").write_text(json.dumps({"require": {"some/pkg": "^1.0"}}))
    _composer_at(billing, "some/other-pkg")
    (public / "index.php").touch()

    assert runner.discover_type(public) == ("php", billing)


def test_laravel_outranks_generic_php_found_first_in_its_public_dir(tmp_path):
    """Invoked from public/, which itself matches generic php, must still
    walk out to the laravel root rather than stopping on the shadow match."""
    root = tmp_path / "orders"
    public = root / "public"
    public.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "artisan").touch()
    (root / "composer.json").write_text(
        json.dumps({"require": {"laravel/framework": "^12.0"}})
    )
    (public / "index.php").touch()

    assert runner.discover_type(public) == ("laravel", root)


def _pin_recorder(monkeypatch):
    """Record how `execute` drives the status bar, without touching a tty."""
    calls = {}

    @contextlib.contextmanager
    def fake_pinned(
        url,
        *,
        secondary_url=None,
        stream=None,
        enabled=True,
        probe=None,
        message="starting",
        diagnose=None,
    ):
        calls["diagnose"] = diagnose
        calls["url"] = url
        calls["secondary_url"] = secondary_url
        calls["enabled"] = enabled
        calls["probe"] = probe
        calls["message"] = message
        calls["closed"] = False

        class Bar:
            def status(self, text):
                calls.setdefault("statuses", []).append(text)

        try:
            yield Bar()
        finally:
            calls["closed"] = True

    monkeypatch.setattr(runner.statusbar, "pinned", fake_pinned)
    return calls


def test_execute_pins_the_public_origin_while_the_child_runs(monkeypatch):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    calls = _pin_recorder(monkeypatch)

    class Child:
        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("demo", "custom", ("x",), 4321, "p", "")

    assert (
        runner.execute(plan, lambda: None, public_origin="http://demo.localhost") == 0
    )
    assert calls["url"] == "http://demo.localhost"
    assert calls["closed"] is True


def test_execute_pins_the_tailnet_origin_alongside(monkeypatch):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    calls = _pin_recorder(monkeypatch)

    class Child:
        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("demo", "custom", ("x",), 4321, "p", "")

    assert (
        runner.execute(
            plan,
            lambda: None,
            public_origin="http://demo.localhost",
            secondary_origin="https://demo.tail1234",
        )
        == 0
    )
    assert calls["secondary_url"] == "https://demo.tail1234"


def test_execute_probes_the_planned_port_for_readiness(monkeypatch):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    calls = _pin_recorder(monkeypatch)
    probed = {}

    def fake_tcp_probe(port, *args, **kwargs):
        probed["port"] = port
        return lambda: True

    monkeypatch.setattr(runner.statusbar, "tcp_probe", fake_tcp_probe)

    class Child:
        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("demo", "custom", ("x",), 4321, "p", "")

    runner.execute(plan, lambda: None, public_origin="http://demo.localhost")

    assert probed["port"] == 4321
    assert calls["probe"] is not None


def test_execute_releases_the_status_bar_when_interrupted(monkeypatch):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    calls = _pin_recorder(monkeypatch)

    class Child:
        pid = 4321
        waits = 0

        def wait(self):
            # Only the first wait is interrupted; the second is the one
            # `execute` itself makes while reaping the terminated child.
            Child.waits += 1
            if Child.waits == 1:
                raise KeyboardInterrupt
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    monkeypatch.setattr(runner, "_terminate_process_tree", lambda child, signum: None)
    plan = runner.RunPlan("demo", "custom", ("x",), 4321, "p", "")

    runner.execute(plan, lambda: None, public_origin="http://demo.localhost")

    # Leaving the region set would hand the shell a half-scrolling terminal.
    assert calls["closed"] is True


def test_execute_can_be_told_not_to_pin(monkeypatch):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    calls = _pin_recorder(monkeypatch)

    class Child:
        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("demo", "custom", ("x",), 4321, "p", "")

    runner.execute(
        plan, lambda: None, public_origin="http://demo.localhost", status_bar=False
    )

    assert calls["enabled"] is False


def test_execute_pins_before_the_hub_is_reconciled(monkeypatch):
    """The hub reconcile is the slow step, so the bar has to precede it."""
    order = []

    @contextlib.contextmanager
    def fake_pinned(
        url,
        *,
        secondary_url=None,
        stream=None,
        enabled=True,
        probe=None,
        message="starting",
        diagnose=None,
    ):
        order.append(f"pin:{message}")

        class Bar:
            def status(self, text):
                order.append(f"status:{text}")

        try:
            yield Bar()
        finally:
            order.append("release")

    monkeypatch.setattr(runner.statusbar, "pinned", fake_pinned)
    monkeypatch.setattr(runner, "start_bridge", lambda plan: order.append("bridge"))
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: order.append("stop"))

    class Child:
        def wait(self):
            order.append("child")
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("demo", "custom", ("x",), 4321, "p", "")

    runner.execute(
        plan,
        lambda: order.append("proxy"),
        public_origin="http://demo.localhost",
    )

    assert order[0] == "pin:starting hub"
    assert order.index("pin:starting hub") < order.index("proxy")
    # The bar names the hub step first, then switches to the application.
    assert order.index("proxy") < order.index("status:starting")
    assert order.index("status:starting") < order.index("child")
    # Teardown output scrolls normally, after the region is released.
    assert order.index("release") < order.index("stop")


def _free_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def test_execute_refuses_a_port_that_is_already_serving(monkeypatch):
    """Something already on the port means the app is about to fail to bind."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)

    class Child:
        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("demo", "custom", ("x",), port, "p", "")

    try:
        with pytest.raises(click.ClickException) as caught:
            runner.execute(plan, lambda: None, public_origin="http://demo.localhost")
    finally:
        listener.close()

    assert str(port) in str(caught.value)


def test_execute_is_quiet_when_the_port_is_free(monkeypatch):
    warnings = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: warnings.append(list(messages))
    )
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)

    class Child:
        def wait(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("demo", "custom", ("x",), _free_port(), "p", "")

    runner.execute(plan, lambda: None, public_origin="http://demo.localhost")

    assert warnings == []


def test_find_route_collision_error_paths(monkeypatch) -> None:
    from subprocess import CompletedProcess

    from localghost.runner import find_route_collision

    def failing_ps(command, **kwargs):
        return CompletedProcess(command, 1, "", "daemon down")

    monkeypatch.setattr("localghost.runner.subprocess.run", failing_ps)
    with pytest.raises(click.ClickException, match="daemon down"):
        find_route_collision("demo")

    monkeypatch.setattr(
        "localghost.runner.subprocess.run",
        lambda command, **kwargs: CompletedProcess(command, 0, "", ""),
    )
    assert find_route_collision("demo") is None

    def inspect_fails(command, **kwargs):
        if command[:2] == ["docker", "ps"]:
            return CompletedProcess(command, 0, "abc\n", "")
        return CompletedProcess(command, 1, "", "")

    monkeypatch.setattr("localghost.runner.subprocess.run", inspect_fails)
    with pytest.raises(click.ClickException, match="could not inspect"):
        find_route_collision("demo")

    def inspect_garbage(command, **kwargs):
        if command[:2] == ["docker", "ps"]:
            return CompletedProcess(command, 0, "abc\n", "")
        return CompletedProcess(command, 0, "not json", "")

    monkeypatch.setattr("localghost.runner.subprocess.run", inspect_garbage)
    with pytest.raises(click.ClickException, match="invalid container inspection"):
        find_route_collision("demo")


def test_execute_refuses_to_start_when_the_planned_port_is_taken(monkeypatch):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    _pin_recorder(monkeypatch)
    monkeypatch.setattr(ports, "port_available", lambda port: False)
    monkeypatch.setattr(
        ports,
        "holder",
        lambda port: ports.Holder(pid=4242, command="vite dev", directory="/tmp/other"),
    )
    started = []

    class Child:
        def wait(self):
            return 0

    def fake_popen(*args, **kwargs):
        started.append(args)
        return Child()

    monkeypatch.setattr(runner.subprocess, "Popen", fake_popen)
    plan = runner.RunPlan("demo", "custom", ("x",), 4321, "p", "")

    with pytest.raises(click.ClickException) as caught:
        runner.execute(plan, lambda: None, public_origin="http://demo.localhost")

    # Starting anyway leaves the bar unable to tell the squatter apart from
    # the application, which is the dead end this replaces.
    assert not started, "the application must not be launched onto a taken port"
    message = str(caught.value)
    assert "4321" in message and "4242" in message and "/tmp/other" in message


def _node_project(tmp_path, dev_script, dep="vite"):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"dev": dev_script}, "devDependencies": {dep: "x"}})
    )
    return tmp_path


def test_vite_warns_when_the_dev_script_cannot_carry_the_flags(monkeypatch, tmp_path):
    _node_project(tmp_path, "./scripts/dev.sh")
    executable(monkeypatch, "npm")
    warnings = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: warnings.append(list(messages))
    )

    runner.vite_command(tmp_path, None)

    # npm hands the flags to the wrapper, which is free to drop them. Vite
    # then picks its own port and binds loopback, and the public URL reaches
    # nothing -- with no clue as to why.
    assert warnings, "expected a warning that --port/--host cannot be enforced"
    assert "./scripts/dev.sh" in " ".join(warnings[0])


def test_vite_is_quiet_when_the_dev_script_runs_vite_itself(monkeypatch, tmp_path):
    _node_project(tmp_path, "svelte-kit sync && vite dev")
    executable(monkeypatch, "npm")
    warnings = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: warnings.append(list(messages))
    )

    runner.vite_command(tmp_path, None)

    assert not warnings


def test_a_script_naming_a_lookalike_tool_is_not_mistaken_for_it(monkeypatch, tmp_path):
    _node_project(tmp_path, "vitest --watch")
    executable(monkeypatch, "npm")
    warnings = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: warnings.append(list(messages))
    )

    runner.vite_command(tmp_path, None)

    # "vitest" contains "vite" but does not run it.
    assert warnings


def test_astro_warns_when_the_dev_script_cannot_carry_the_flags(monkeypatch, tmp_path):
    _node_project(tmp_path, "npm-run-all dev:*", dep="astro")
    executable(monkeypatch, "npm")
    warnings = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: warnings.append(list(messages))
    )

    runner.astro_command(tmp_path, None)

    assert warnings


def test_execute_breaks_the_line_after_a_ctrl_c(monkeypatch, free_port):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    breaks = []
    monkeypatch.setattr(runner, "interrupt_break", lambda: breaks.append(1))

    class Child:
        terminated = False

        def wait(self):
            if not self.terminated:
                os.kill(os.getpid(), signal.SIGINT)
            return 0

        def terminate(self):
            self.terminated = True

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    runner.execute(runner.RunPlan("x", "c", (), 1, "p", ""), lambda: None)

    assert breaks, "teardown output must not run on from the terminal's ^C echo"


def test_execute_does_not_break_the_line_for_a_termination_signal(
    monkeypatch, free_port
):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    breaks = []
    monkeypatch.setattr(runner, "interrupt_break", lambda: breaks.append(1))

    class Child:
        terminated = False

        def wait(self):
            if not self.terminated:
                raise runner._TerminationSignal(runner.signal.SIGTERM)
            return 0

        def terminate(self):
            self.terminated = True

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    runner.execute(runner.RunPlan("x", "c", (), 1, "p", ""), lambda: None)

    # SIGTERM echoes nothing, so a break would only add a stray blank line.
    assert not breaks


def test_build_plan_reports_the_port_it_had_to_walk_past(monkeypatch, tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite"}, "devDependencies": {"vite": "x"}})
    )
    executable(monkeypatch, "npm")
    monkeypatch.setattr(ports, "port_available", lambda port: port != 5173)
    monkeypatch.setattr(
        ports,
        "holder",
        lambda port: ports.Holder(pid=99, command="vite dev", directory="/other"),
    )
    warnings = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: warnings.append(list(messages))
    )

    plan = runner.build_plan(tmp_path, "demo", None, None, ())

    # Walking silently hides the one fact that explains a dev server landing
    # somewhere the public URL does not point.
    assert plan.port == 5174
    assert warnings, "expected the skipped port to be reported"
    said = " ".join(warnings[0])
    assert "5173" in said and "5174" in said and "99" in said and "/other" in said


def test_build_plan_is_quiet_when_the_default_port_was_free(monkeypatch, tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"dev": "vite"}, "devDependencies": {"vite": "x"}})
    )
    executable(monkeypatch, "npm")
    monkeypatch.setattr(ports, "port_available", lambda port: True)
    warnings = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: warnings.append(list(messages))
    )

    assert runner.build_plan(tmp_path, "demo", None, None, ()).port == 5173
    assert not warnings


def test_execute_stops_a_run_the_hub_could_never_reach(monkeypatch, free_port):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    calls = _pin_recorder(monkeypatch)
    monkeypatch.setattr(
        ports, "loopback_only", lambda pgid, port: ports.Listener("::1", port)
    )
    # No gateway to relay from, so there is nothing left but to explain.
    monkeypatch.setattr(runner.forwarder, "gateway", lambda: None)
    terminated = []
    monkeypatch.setattr(
        runner,
        "_terminate_process_tree",
        lambda child, signum: terminated.append(signum),
    )

    class Child:
        pid = 4321

        def wait(self):
            # The watcher decides mid-wait that this run is hopeless.
            assert calls["diagnose"]() is True
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("demo", "vite", ("x",), 5174, "p", "")

    with pytest.raises(click.ClickException) as caught:
        runner.execute(plan, lambda: None, public_origin="http://demo.localhost")

    assert terminated, "the run must end rather than spin at a URL that cannot work"
    message = str(caught.value)
    assert "::1" in message and "5174" in message


def test_execute_keeps_waiting_while_nothing_is_listening_yet(monkeypatch, free_port):
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    calls = _pin_recorder(monkeypatch)
    monkeypatch.setattr(ports, "loopback_only", lambda pgid, port: None)

    class Child:
        pid = 4321

        def wait(self):
            # Still booting is not a diagnosis.
            assert calls["diagnose"]() is False
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: Child())
    plan = runner.RunPlan("demo", "vite", ("x",), 5174, "p", "")

    assert (
        runner.execute(plan, lambda: None, public_origin="http://demo.localhost") == 0
    )


def _loopback_run(monkeypatch, gateway="172.17.0.1"):
    """A run whose application comes up on loopback alone."""
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    monkeypatch.setattr(
        ports, "loopback_only", lambda pgid, port: ports.Listener("::1", port)
    )
    monkeypatch.setattr(runner.forwarder, "gateway", lambda: gateway)
    return _pin_recorder(monkeypatch)


def test_execute_forwards_a_loopback_application_instead_of_ending_the_run(
    monkeypatch, free_port
):
    calls = _loopback_run(monkeypatch)
    forwarded = {}

    @contextlib.contextmanager
    def fake_forwarding(target, *, bind, port):
        forwarded.update(target=target, bind=bind, port=port)
        yield

    monkeypatch.setattr(runner.forwarder, "forwarding", fake_forwarding)
    terminated = []
    monkeypatch.setattr(
        runner, "_terminate_process_tree", lambda child, sig: terminated.append(sig)
    )

    class Child:
        pid = 4321

        def wait(self):
            # The watcher notices mid-wait; forwarding must make it workable.
            assert calls["diagnose"]() is False
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: Child())
    plan = runner.RunPlan("demo", "vite", ("x",), 5174, "p", "")

    assert runner.execute(plan, lambda: None, public_origin="http://d.localhost") == 0
    assert not terminated, "a reachable route means there is nothing to abort"
    # Same port, different interface: the bridge's route needs no change.
    assert forwarded["bind"] == "172.17.0.1" and forwarded["port"] == 5174
    assert forwarded["target"].host == "::1"


def test_execute_ends_the_run_when_the_gateway_cannot_be_found(monkeypatch, free_port):
    calls = _loopback_run(monkeypatch, gateway=None)
    terminated = []
    monkeypatch.setattr(
        runner, "_terminate_process_tree", lambda child, sig: terminated.append(sig)
    )

    class Child:
        pid = 4321

        def wait(self):
            assert calls["diagnose"]() is True
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: Child())
    plan = runner.RunPlan("demo", "vite", ("x",), 5174, "p", "")

    with pytest.raises(click.ClickException):
        runner.execute(plan, lambda: None, public_origin="http://d.localhost")
    assert terminated


def test_execute_ends_the_run_when_the_gateway_cannot_be_bound(monkeypatch, free_port):
    calls = _loopback_run(monkeypatch)

    @contextlib.contextmanager
    def refuse(target, *, bind, port):
        raise OSError("cannot assign requested address")
        yield  # pragma: no cover

    monkeypatch.setattr(runner.forwarder, "forwarding", refuse)
    monkeypatch.setattr(runner, "_terminate_process_tree", lambda child, sig: None)

    class Child:
        pid = 4321

        def wait(self):
            # Binding is the real test of the gateway; failing it is decisive.
            assert calls["diagnose"]() is True
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: Child())
    plan = runner.RunPlan("demo", "vite", ("x",), 5174, "p", "")

    with pytest.raises(click.ClickException):
        runner.execute(plan, lambda: None, public_origin="http://d.localhost")


def test_vite_omits_the_host_flag_when_a_relay_can_replace_it(monkeypatch, tmp_path):
    _node_project(tmp_path, "vite dev")
    executable(monkeypatch, "npm")
    monkeypatch.setattr(runner.forwarder, "available", lambda: True)

    command = runner.vite_command(tmp_path, None)[1]

    # --host 0.0.0.0 opens the port to the LAN. Where the relay can reach a
    # loopback application instead, asking for the wider bind is the worse
    # of the two, so it is not asked for.
    assert "--host" not in command
    assert "--strictPort" in command


def test_vite_keeps_the_host_flag_when_no_relay_is_possible(monkeypatch, tmp_path):
    _node_project(tmp_path, "vite dev")
    executable(monkeypatch, "npm")
    monkeypatch.setattr(runner.forwarder, "available", lambda: False)

    command = runner.vite_command(tmp_path, None)[1]

    # Without a relay, a loopback bind is unreachable and the wider bind is
    # the only thing that works at all.
    assert "--host" in command and "0.0.0.0" in command


def test_astro_omits_the_host_flag_when_a_relay_can_replace_it(monkeypatch, tmp_path):
    _node_project(tmp_path, "astro dev", dep="astro")
    executable(monkeypatch, "npm")
    monkeypatch.setattr(runner.forwarder, "available", lambda: True)

    assert "--host" not in runner.astro_command(tmp_path, None)[1]


def test_astro_keeps_the_host_flag_when_no_relay_is_possible(monkeypatch, tmp_path):
    _node_project(tmp_path, "astro dev", dep="astro")
    executable(monkeypatch, "npm")
    monkeypatch.setattr(runner.forwarder, "available", lambda: False)

    assert "--host" in runner.astro_command(tmp_path, None)[1]


def test_execute_leaves_a_loopback_bind_alone_where_the_hub_can_reach_it(
    monkeypatch, free_port
):
    calls = _loopback_run(monkeypatch, gateway=None)
    monkeypatch.setattr(runner.forwarder, "hub_reaches_loopback", lambda: True)
    terminated = []
    monkeypatch.setattr(
        runner, "_terminate_process_tree", lambda child, sig: terminated.append(sig)
    )

    class Child:
        pid = 4321

        def wait(self):
            assert calls["diagnose"]() is False
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: Child())
    plan = runner.RunPlan("demo", "vite", ("x",), 5174, "p", "")

    assert runner.execute(plan, lambda: None, public_origin="http://d.localhost") == 0
    assert not terminated


def _misplaced_run(monkeypatch, *listening, gateway="172.17.0.1", grace=0):
    """A run whose application listens somewhere other than the planned port."""
    monkeypatch.setattr(runner, "start_bridge", lambda plan: None)
    monkeypatch.setattr(runner, "stop_bridge", lambda plan: None)
    monkeypatch.setattr(ports, "loopback_only", lambda pgid, port: None)
    monkeypatch.setattr(ports, "listeners", lambda pgid: list(listening))
    monkeypatch.setattr(runner.forwarder, "gateway", lambda: gateway)
    monkeypatch.setattr(runner, "RELAY_GRACE", grace)
    monkeypatch.setattr(runner, "_WRONG_PORT_GRACE", grace)
    return _pin_recorder(monkeypatch)


def _judged_child(calls, verdicts):
    """A child whose run is judged once per expected verdict while it waits."""

    class Child:
        pid = 4321

        def wait(self):
            for expected in verdicts:
                assert calls["diagnose"]() is expected
            return 0

    return Child()


@contextlib.contextmanager
def _recorded_forwarding(record, target, *, bind, port):
    record.update(target=target, bind=bind, port=port)
    yield


def test_execute_relays_to_an_application_that_ignored_its_port(
    monkeypatch, free_port
):
    calls = _misplaced_run(monkeypatch, ports.Listener("::1", 5174))
    forwarded, said = {}, []
    monkeypatch.setattr(
        runner.forwarder,
        "forwarding",
        lambda target, **kw: _recorded_forwarding(forwarded, target, **kw),
    )
    monkeypatch.setattr(runner, "info", said.append)
    terminated = []
    monkeypatch.setattr(
        runner, "_terminate_process_tree", lambda child, sig: terminated.append(sig)
    )
    monkeypatch.setattr(
        runner.subprocess, "Popen", lambda *a, **k: _judged_child(calls, [False])
    )
    plan = runner.RunPlan("demo", "vite", ("x",), 6100, "p", "")

    assert runner.execute(plan, lambda: None, public_origin="http://d.localhost") == 0

    # A dev script that dropped --port leaves Vite on its own walk from 5173.
    # One listener there is unambiguously the application, so the planned
    # port is relayed to it rather than left answering 502.
    assert forwarded == {
        "target": ports.Listener("::1", 5174),
        "bind": "172.17.0.1",
        "port": 6100,
    }
    assert not terminated
    assert any("5174" in line and "6100" in line for line in said)


def test_execute_explains_an_application_listening_in_several_places(
    monkeypatch, free_port
):
    calls = _misplaced_run(
        monkeypatch, ports.Listener("127.0.0.1", 8090), ports.Listener("::1", 5174)
    )
    monkeypatch.setattr(
        runner.forwarder, "forwarding", lambda *a, **k: pytest.fail("must not relay")
    )
    terminated = []
    monkeypatch.setattr(
        runner, "_terminate_process_tree", lambda child, sig: terminated.append(sig)
    )
    monkeypatch.setattr(
        runner.subprocess, "Popen", lambda *a, **k: _judged_child(calls, [True])
    )
    plan = runner.RunPlan("demo", "vite", ("x",), 6100, "p", "")

    with pytest.raises(click.ClickException) as caught:
        runner.execute(plan, lambda: None, public_origin="http://d.localhost")

    # A database beside the dev server makes the application ambiguous;
    # relaying the wrong one would serve it at the URL. Name them all instead.
    message = str(caught.value)
    assert "127.0.0.1:8090" in message and "[::1]:5174" in message
    assert "6100" in message
    assert "#the-application-is-listening-on-another-port" in message
    assert terminated


def test_execute_does_not_relay_a_listener_off_the_tools_own_port_walk(
    monkeypatch, free_port
):
    calls = _misplaced_run(monkeypatch, ports.Listener("127.0.0.1", 8090))
    monkeypatch.setattr(
        runner.forwarder, "forwarding", lambda *a, **k: pytest.fail("must not relay")
    )
    monkeypatch.setattr(runner, "_terminate_process_tree", lambda child, sig: None)
    monkeypatch.setattr(
        runner.subprocess, "Popen", lambda *a, **k: _judged_child(calls, [True])
    )
    plan = runner.RunPlan("demo", "vite", ("x",), 6100, "p", "")

    # Vite's own walk starts at 5173; a lone listener on 8090 is more likely
    # a helper that came up first than the dev server.
    with pytest.raises(click.ClickException):
        runner.execute(plan, lambda: None, public_origin="http://d.localhost")


def test_execute_explains_a_custom_command_that_ignored_its_port(
    monkeypatch, free_port
):
    calls = _misplaced_run(monkeypatch, ports.Listener("127.0.0.1", 7100))
    monkeypatch.setattr(runner, "_terminate_process_tree", lambda child, sig: None)
    monkeypatch.setattr(
        runner.subprocess, "Popen", lambda *a, **k: _judged_child(calls, [True])
    )
    plan = runner.RunPlan("demo", "custom", ("x",), 7000, "p", "")

    with pytest.raises(click.ClickException) as caught:
        runner.execute(plan, lambda: None, public_origin="http://d.localhost")

    # There is no tool walk to recognise, and the fix is in the command.
    assert "{port}" in str(caught.value)


def test_execute_explains_when_the_relay_cannot_bind(monkeypatch, free_port):
    calls = _misplaced_run(monkeypatch, ports.Listener("::1", 5174))

    @contextlib.contextmanager
    def refuse(target, *, bind, port):
        raise OSError("cannot assign requested address")
        yield  # pragma: no cover

    monkeypatch.setattr(runner.forwarder, "forwarding", refuse)
    monkeypatch.setattr(runner, "_terminate_process_tree", lambda child, sig: None)
    monkeypatch.setattr(
        runner.subprocess, "Popen", lambda *a, **k: _judged_child(calls, [True])
    )
    plan = runner.RunPlan("demo", "vite", ("x",), 6100, "p", "")

    with pytest.raises(click.ClickException):
        runner.execute(plan, lambda: None, public_origin="http://d.localhost")


def test_execute_gives_a_misplaced_application_a_grace_before_judging(
    monkeypatch, free_port
):
    calls = _misplaced_run(
        monkeypatch,
        ports.Listener("127.0.0.1", 8090),
        ports.Listener("::1", 5174),
        grace=10,
    )
    clock = iter([100.0, 105.0, 111.0])
    monkeypatch.setattr(runner.time, "monotonic", lambda: next(clock))
    terminated = []
    monkeypatch.setattr(
        runner, "_terminate_process_tree", lambda child, sig: terminated.append(sig)
    )
    # Helpers routinely bind before the server itself does. Only once the
    # planned port has stayed empty for the whole grace is the run judged.
    monkeypatch.setattr(
        runner.subprocess,
        "Popen",
        lambda *a, **k: _judged_child(calls, [False, False, True]),
    )
    plan = runner.RunPlan("demo", "vite", ("x",), 6100, "p", "")

    with pytest.raises(click.ClickException):
        runner.execute(plan, lambda: None, public_origin="http://d.localhost")
    assert len(terminated) == 1


def test_execute_forgets_the_grace_once_the_planned_port_is_taken(
    monkeypatch, free_port
):
    listening = iter(
        [
            [ports.Listener("127.0.0.1", 8090)],
            [ports.Listener("127.0.0.1", 8090), ports.Listener("0.0.0.0", 6100)],
        ]
    )
    calls = _misplaced_run(monkeypatch, grace=10)
    monkeypatch.setattr(ports, "listeners", lambda pgid: next(listening))
    clock = iter([100.0, 200.0])
    monkeypatch.setattr(runner.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(
        runner, "_terminate_process_tree", lambda child, sig: pytest.fail("killed")
    )
    # Long past the grace, but the application arrived where it was meant to.
    monkeypatch.setattr(
        runner.subprocess, "Popen", lambda *a, **k: _judged_child(calls, [False, False])
    )
    plan = runner.RunPlan("demo", "vite", ("x",), 6100, "p", "")

    assert runner.execute(plan, lambda: None, public_origin="http://d.localhost") == 0


@pytest.mark.parametrize(
    ("layout", "project", "expected"),
    [
        ({"cineshelf/.git"}, "cineshelf/web", "cineshelf"),
        ({"acme/.git"}, "acme/apps/web", "acme"),
        ({"projects/web/.git"}, "projects/web", "web"),
        (set(), "projects/web", "web"),
        ({"app/.git"}, "app/web", "web"),
        ({"cineshelf/.git", "cineshelf/web/.localghost.toml"}, "cineshelf/web", "web"),
        ({"acme/.git", "acme/apps/.localghost.toml"}, "acme/apps/web", "web"),
    ],
)
def test_generic_folder_names_take_the_repository_folder_name(
    monkeypatch, tmp_path, layout, project, expected
):
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / project).mkdir(parents=True)
    for marker in layout:
        path = tmp_path / marker
        path.parent.mkdir(parents=True, exist_ok=True)
        if marker.endswith(".git"):
            path.mkdir()
        else:
            path.touch()

    assert runner.resolve_name(tmp_path / project) == expected


def test_a_project_remembered_under_its_generic_name_keeps_it(monkeypatch, tmp_path):
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path / "state"))
    project = tmp_path / "cineshelf" / "web"
    project.mkdir(parents=True)
    (tmp_path / "cineshelf" / ".git").mkdir()
    registry.record("web", project, "vite")

    assert runner.resolve_name(project) == "web"


def test_isolated_plan_keeps_the_app_port_and_routes_an_ephemeral_one(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(ports, "isolation_available", lambda: True)
    monkeypatch.setattr(ports, "port_available", lambda port: port != 8000)
    monkeypatch.setattr(ports, "ephemeral_port", lambda: 41873)

    plan = runner.build_plan(
        tmp_path, "demo", None, 8000, ("just", "dev", "{port}"), isolate=True
    )

    # The application has the namespace to itself, so it keeps 8000 even
    # though the host's 8000 is taken; the route goes to an ephemeral port
    # that no dev server elsewhere will want.
    assert plan.port == 41873
    assert plan.app_port == 8000
    assert plan.command == ("just", "dev", "8000")
    launch = plan.launch
    assert launch[0] == "pasta"
    assert "127.0.0.1/41873:8000" in launch
    assert "--host-lo-to-ns-lo" in launch
    assert launch[-3:] == ("just", "dev", "8000")


def test_isolation_keeps_a_loopback_dns_resolver_reachable():
    launch = runner.isolation(41873, 8000)

    # systemd-resolved and dnsmasq answer on host loopback, which resolv.conf
    # names; Go programs such as the Stripe CLI query it directly.
    assert launch[launch.index("-T") + 1] == "53"
    assert launch[launch.index("-U") + 1] == "53"


def test_isolation_without_pasta_warns_and_runs_shared(monkeypatch, tmp_path):
    monkeypatch.setattr(ports, "isolation_available", lambda: False)
    monkeypatch.setattr(ports, "port_available", lambda port: True)
    warnings = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: warnings.append(title)
    )

    plan = runner.build_plan(
        tmp_path, "demo", None, 8000, ("just", "dev"), isolate=True
    )

    # A shared .localghost.toml may ask for isolation on a machine that
    # cannot give it; the run goes ahead, and save keeps the request.
    assert warnings == ["Running without isolation"]
    assert plan.app_port is None
    assert plan.isolate
    assert plan.launch == ("just", "dev")


def test_isolation_init_reports_the_command_status():
    from localghost import init

    assert init.main(["sh", "-c", "exit 3"]) == 3
    assert init.main(["sh", "-c", "kill -TERM $$"]) == 128 + signal.SIGTERM


def test_isolation_init_says_that_there_is_no_such_command(capsys):
    from localghost import init

    assert init.main(["nothing-here"]) == 1
    said = capsys.readouterr().out
    assert said.startswith("localghost: cannot start the application: ")
    assert "'nothing-here'" in said


def test_custom_command_taking_port_walks_past_a_busy_one(monkeypatch, tmp_path):
    monkeypatch.setattr(ports, "port_available", lambda port: port != 8000)
    monkeypatch.setattr(ports, "holder", lambda port: None)
    warnings = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: warnings.append(title)
    )

    plan = runner.build_plan(
        tmp_path, "demo", None, 8000, ("just", "dev", "{port}")
    )

    assert plan.port == 8001
    assert plan.command == ("just", "dev", "8001")
    # save keeps the port asked for, not the one this run happened to get.
    assert plan.wanted_port == 8000
    assert warnings, "expected the skipped port to be reported"


def test_custom_command_naming_its_port_stays_strict(monkeypatch, tmp_path):
    monkeypatch.setattr(ports, "port_available", lambda port: port != 8000)
    monkeypatch.setattr(ports, "holder", lambda port: None)

    # The application listens where it says, so routing anywhere else would
    # point the URL at nothing.
    with pytest.raises(click.ClickException, match="already in use"):
        runner.build_plan(tmp_path, "demo", None, 8000, ("./server", "8000"))


def test_custom_command_keeps_a_free_port(monkeypatch, tmp_path):
    monkeypatch.setattr(ports, "port_available", lambda port: True)

    plan = runner.build_plan(
        tmp_path, "demo", None, 8000, ("just", "dev", "{port}")
    )

    assert plan.port == 8000
    assert plan.command == ("just", "dev", "8000")


def test_a_busy_port_suggests_isolation_only_where_it_works(monkeypatch):
    monkeypatch.setattr(ports, "holder", lambda port: None)
    said = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: said.extend(messages)
    )

    monkeypatch.setattr(ports, "isolation_available", lambda: True)
    runner._report_skipped_port(8000, 8001, name="demo", root=None)
    assert "--isolate" in ports.in_use_message(8000)

    monkeypatch.setattr(ports, "isolation_available", lambda: False)
    runner._report_skipped_port(8000, 8001, name="demo", root=None)
    assert "--isolate" not in ports.in_use_message(8000)

    assert "Retry with --isolate to keep 8000." in said[0]
    assert "--isolate" not in said[1]
@pytest.mark.parametrize("name", ["localghost", "trust", "traefik"])
def test_hub_names_are_reserved(name) -> None:
    with pytest.raises(click.ClickException, match="reserved for the localghost hub"):
        runner.validate_name(name)


def test_html_is_detected_from_index_html(tmp_path):
    (tmp_path / "index.html").touch()

    assert runner._types_at(tmp_path) == ["html"]
    assert runner.discover_type(tmp_path) == ("html", tmp_path)


def test_html_defers_to_another_type_at_the_same_directory(tmp_path):
    """Vite projects keep an index.html at their root too."""
    (tmp_path / "index.html").touch()
    (tmp_path / "manage.py").touch()

    assert runner.discover_type(tmp_path) == ("django", tmp_path)


def test_html_defers_to_a_project_further_up(tmp_path):
    root = tmp_path / "site"
    docs = root / "docs"
    docs.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "manage.py").touch()
    (docs / "index.html").touch()

    assert runner.discover_type(docs) == ("django", root)
    assert runner.discover_type(docs, "html") == ("html", docs)


def test_html_command_serves_with_this_python_in_isolated_mode(monkeypatch):
    monkeypatch.setattr(runner.forwarder, "available", lambda: True)

    port, command = runner.html_command(None)

    assert port == 8080
    assert command == (
        sys.executable, "-I", "-m", "localghost.html_server", "{port}", "127.0.0.1"
    )


def test_html_command_binds_wide_only_without_a_relay(monkeypatch):
    monkeypatch.setattr(runner.forwarder, "available", lambda: False)

    assert runner.html_command(9001)[1][-1] == "0.0.0.0"
    assert runner.html_command(9001)[0] == 9001


def _busy_holder(monkeypatch, directory):
    monkeypatch.setattr(
        ports,
        "holder",
        lambda port: ports.Holder(pid=1, command="vite", directory=str(directory)),
    )


def test_skipped_port_warning_offers_forward(monkeypatch, tmp_path):
    _busy_holder(monkeypatch, tmp_path / "web")
    said = []
    monkeypatch.setattr(
        runner, "warning", lambda title, messages: said.extend(messages)
    )

    runner._report_skipped_port(8000, 8001, name="gulch", root=tmp_path)

    assert "Already running it yourself? localghost forward gulch 8000" in said[0]


def test_hint_uses_explicit_name(monkeypatch, tmp_path):
    _busy_holder(monkeypatch, tmp_path)
    monkeypatch.setattr(ports, "port_available", lambda port: False)

    with pytest.raises(ports.PortInUse, match="forward api 8000"):
        runner.build_plan(tmp_path, "api", None, 8000, ("just", "dev"))


def test_build_plan_validates_name_before_selecting_port(monkeypatch, tmp_path):
    _busy_holder(monkeypatch, tmp_path)
    monkeypatch.setattr(ports, "port_available", lambda port: False)

    with pytest.raises(click.ClickException) as caught:
        runner.build_plan(tmp_path, "Bad Name!", None, 8000, ("just", "dev"))

    assert not isinstance(caught.value, ports.PortInUse)


@pytest.mark.parametrize("framework", sorted(runner.DEFAULT_PORTS))
def test_custom_command_takes_its_types_default_port(
    monkeypatch, tmp_path, framework
):
    monkeypatch.setattr(ports, "port_available", lambda port: True)

    # An empty directory: the type only picks the port, nothing is detected.
    plan = runner.build_plan(
        tmp_path, "demo", framework, None, ("just", "dev", "{port}")
    )

    expected = runner.DEFAULT_PORTS[framework]
    assert plan.type == "custom"
    assert plan.port == expected
    assert plan.command == ("just", "dev", str(expected))


def test_custom_command_port_beats_its_types_default(monkeypatch, tmp_path):
    monkeypatch.setattr(ports, "port_available", lambda port: True)

    plan = runner.build_plan(tmp_path, "demo", "vite", 3000, ("./server",))

    assert plan.port == 3000
