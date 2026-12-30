"""Foreground host-process runner and its ephemeral Caddy bridge."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import click

from . import feedback, forwarder, ports, registry, statusbar
from .compose import TAILNET_LABEL
from .feedback import COMMAND, info, interrupt_break, warning
from .generator import (
    DNS_SAFE_PROJECT,
    HOST_BRIDGE_IMAGE,
    PROXY_NETWORK,
    RESERVED_NAMES,
    render_override,
    reserved_name_error,
)
from .misplaced import (
    DEFAULT_PORTS,
    RELAY_GRACE,
    misplaced_message,
    relay_target,
    shown_address,
)
from .tailscale import application_environment

if TYPE_CHECKING:
    from ruamel.yaml.comments import CommentedMap

# On a bridge whose application is not to be shared.
KEPT_OFF_TAILNET = f"{TAILNET_LABEL}=false"


@dataclass(frozen=True)
class RunPlan:
    name: str
    type: str
    command: tuple[str, ...]
    port: int
    project: str
    bridge_yaml: str
    project_root: Path | None = None
    working_directory: Path | None = None
    # Whether the project asked for isolation, kept even where it could not
    # be had, so saving the project does not quietly drop the request.
    isolate: bool = False
    # The application's port inside its own network namespace, when
    # isolation is in effect; `port` is then only the host side of it.
    app_port: int | None = None
    # A custom command's port before any walk past a busy one; what `save`
    # keeps, so the configured port is not rewritten by one busy run.
    wanted_port: int | None = None
    # As configured; False keeps the application's route off the tailnet.
    tailnet: bool | None = None

    @property
    def launch(self) -> tuple[str, ...]:
        if self.app_port is None:
            return self.command
        return (*isolation(self.port, self.app_port), *self.command)

    def environment(self) -> dict[str, str]:
        names = [self.name]
        return application_environment(names, [] if self.tailnet is False else names)


SUPPORTED_TYPES = (
    "compose",
    "dockerfile",
    "django",
    "vite",
    "astro",
    "cakephp",
    "laravel",
    "php",
    "html",
)
RUN_TYPES = tuple(item for item in SUPPORTED_TYPES if item != "dockerfile")
# Types the non-Compose save path can persist. Compose is handled separately
# because it extends a resolved Compose model rather than writing run defaults
# or scaffolding a Dockerfile project.
SAVABLE_NON_COMPOSE_TYPES = tuple(item for item in SUPPORTED_TYPES if item != "compose")

# How long the planned port may stay empty while the application listens
# somewhere else before the run acts on it. Helpers routinely bind before the
# server itself does -- a database the dev script starts first, say. A relay
# kills nothing and rests on firm evidence, so it can be raised sooner; a run
# is only stopped once a boot that slow would have finished.
_WRONG_PORT_GRACE = 30.0

COMPOSE_FILENAMES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
)
PHP_DOCROOTS = ("public", "web", "htdocs", "www")


def type_choices(prefix: str, allowed: tuple[str, ...] = SUPPORTED_TYPES) -> str:
    """Render a type list for an error message."""
    *leading, last = allowed
    return f"{prefix} must be {', '.join(leading)}, or {last}"


class _TerminationSignal(Exception):
    """Internal control flow used to make termination run normal cleanup."""

    def __init__(self, signum: int) -> None:
        self.signum = signum


class _ForceQuit(_TerminationSignal):
    """A termination signal repeated after the grace period has elapsed."""


CONFIG_NAME = ".localghost.toml"

# Folder names that say what a directory holds rather than which project it
# is; a host project in one is named after the repository folder above it.
GENERIC_NAMES = frozenset(
    {
        "web", "www", "site", "app", "frontend", "client", "ui",
        "backend", "server", "api",
        "apps", "packages", "src",
        "dist", "build", "out", "public",
    }
)  # fmt: skip


def resolve_name(cwd: Path) -> str:
    """Resolve the public name with Compose-compatible precedence."""
    value = os.environ.get("COMPOSE_PROJECT_NAME") or _dotenv_name(cwd / ".env")
    if not value:
        value = _folder_name(cwd)
        named = _named_directory(cwd)
        # A project already remembered under its folder name keeps it, so
        # this naming never strands an existing route as a duplicate.
        if named != cwd and not any(
            entry.name == value
            and entry.directory is not None
            and Path(entry.directory) == cwd
            for entry in registry.entries()
        ):
            value = _folder_name(named)
    validate_name(value)
    return value


def _folder_name(path: Path) -> str:
    value = "".join(
        char for char in path.name.lower() if char.isalnum() or char in "-_"
    )
    return value.lstrip("-_")


def _named_directory(root: Path) -> Path:
    """The folder a project is named after: `root`, unless its name is generic.

    A generic name climbs to the nearest non-generic parent, but only inside a
    repository and never past a folder holding .localghost.toml or the
    repository root, since outside them the parent says nothing about the
    project. A climb that ends on another generic name keeps `root`.
    """
    candidates = _search_path(root.resolve())
    if not candidates or not _is_repository(candidates[-1]):
        return root
    for path in candidates:
        if path.name.lower() not in GENERIC_NAMES:
            return path
        if (path / CONFIG_NAME).exists() or _is_repository(path):
            break
    return root


def _is_repository(path: Path) -> bool:
    return any((path / marker).exists() for marker in VCS_MARKERS)


def validate_name(name: str) -> None:
    if not DNS_SAFE_PROJECT.fullmatch(name):
        raise click.ClickException(
            f"'{name}' is not a DNS-safe project name; use --name with lowercase "
            "letters, numbers, and hyphens"
        )
    if name in RESERVED_NAMES:
        raise reserved_name_error(name)


def resolve_pinned_type(
    pinned: Path,
    requested: str | None,
    *,
    allowed: tuple[str, ...] = RUN_TYPES,
    from_flag: bool = True,
) -> tuple[str, Path]:
    """Resolve the project type at an exact, already-pinned root.

    A pinned root never walks: it resolves entirely against what is detected
    at that exact directory, including a weak php match (a bare index.php) —
    pinning means "this is the root", so there is nothing further out to
    defer to. Shared by `build_plan`'s own pinned handling and by `run`'s
    up-front compose check, so both resolve type and root from one piece of
    logic rather than two independently maintained copies.

    `from_flag` controls whether the mismatch error may suggest dropping
    `--project-root`: that advice is only true when the pin actually came
    from the flag, not from `[run].root` or a discovered `.localghost.toml`.
    """
    detected = [item for item in _types_at(pinned) if item in allowed]
    if requested is not None:
        if requested not in detected:
            available = ", ".join(detected) if detected else "nothing"
            hint = "drop --type to auto-detect"
            if from_flag:
                hint += ", or drop --project-root to search from the current directory"
            raise click.ClickException(
                f"no {requested} project at '{pinned}'; detected "
                f"{available} there; {hint}"
            )
        return requested, pinned
    if not detected:
        raise click.ClickException(
            f"could not detect a project type from '{pinned}'; provide "
            "--type, or a command after -- together with --port"
        )
    if len(detected) > 1:
        choices = " or ".join(f"--type {item}" for item in detected)
        raise click.ClickException(
            f"both {' and '.join(detected)} were detected; rerun with {choices}"
        )
    return detected[0], pinned


def build_plan(
    cwd: Path,
    name: str | None,
    framework: str | None,
    port: int | None,
    command: tuple[str, ...],
    *,
    pinned: Path | None = None,
    pinned_from_flag: bool = True,
    isolate: bool = False,
    starting: bool = True,
    freed_port: int | None = None,
    tailnet: bool | None = None,
) -> RunPlan:
    """Plan a host run; `starting=False` only plans what `save` will write.

    A port that was asked for is then kept even if it is busy right now.
    `freed_port` is one that will have been let go by the time this starts.
    """
    cwd = cwd.resolve()
    isolated = isolate and ports.isolation_available()
    if isolate and not isolated:
        warning(
            "Running without isolation",
            [
                "[run].isolate needs pasta (the passt package) on Linux; "
                "the application shares the host's ports instead"
            ],
        )
    if command:
        project_root = cwd
        working_directory = cwd
        # The type does not choose what runs here, only the port to expect.
        port = port or DEFAULT_PORTS.get(framework)
        if port is None:
            raise click.ClickException("a custom command requires --port or --type")
        public_name = name or resolve_name(project_root)
        validate_name(public_name)
        selected_type = "custom"
        wanted_port = port
        # A command that takes {port} runs wherever it is told, so a busy
        # port can be walked past; one that names its own port cannot move.
        # Isolated, the namespace is its own, so the port is always free.
        flexible = any("{port}" in part for part in command)
        app_port = (
            port
            if isolated or not starting
            else ports.select_port(
                port,
                strict=not flexible,
                name=public_name,
                root=project_root,
                freed=freed_port,
            )
        )
        if app_port != port:
            _report_skipped_port(port, app_port, name=public_name, root=project_root)
        selected_command = tuple(
            part.replace("{port}", str(app_port)) for part in command
        )
    else:
        if pinned is not None:
            selected_type, project_root = resolve_pinned_type(
                pinned, framework, from_flag=pinned_from_flag
            )
        else:
            selected_type, project_root = discover_type(cwd, framework)
        working_directory = project_root
        public_name = name or resolve_name(project_root)
        validate_name(public_name)
        if selected_type == "django":
            default_port, selected_command = django_command(project_root, port)
        elif selected_type == "vite":
            default_port, selected_command = vite_command(project_root, port)
        elif selected_type == "astro":
            default_port, selected_command = astro_command(project_root, port)
        elif selected_type == "cakephp":
            default_port, selected_command, working_directory = cakephp_command(
                project_root, port
            )
        elif selected_type == "laravel":
            default_port, selected_command = laravel_command(project_root, port)
        elif selected_type == "php":
            default_port, selected_command, working_directory = php_command(
                project_root, port
            )
        elif selected_type == "html":
            default_port, selected_command = html_command(port)
        else:  # Click validates the public option; retain this for direct callers.
            raise click.ClickException(type_choices("--type"))
        wanted_port = port or default_port
        app_port = (
            wanted_port
            if isolated or (not starting and port is not None)
            else ports.select_port(
                wanted_port,
                strict=port is not None,
                name=public_name,
                root=project_root,
                freed=freed_port,
            )
        )
        if app_port != wanted_port:
            _report_skipped_port(
                wanted_port, app_port, name=public_name, root=project_root
            )
        selected_command = tuple(
            part.replace("{port}", str(app_port)) for part in selected_command
        )
    # Isolated, the host side is only ever reached through the hub, so it
    # takes a port from the ephemeral range rather than one a dev server
    # elsewhere might want.
    selected_port = ports.ephemeral_port() if isolated else app_port
    project = _session_project(project_root)
    return RunPlan(
        public_name,
        selected_type,
        selected_command,
        selected_port,
        project,
        render_override(
            create_run_bridge_compose(
                public_name, selected_port, project_root, tailnet=tailnet is not False
            )
        ),
        project_root,
        working_directory,
        isolate,
        app_port if isolated else None,
        # Only a custom command can walk from a saved port; a built-in type
        # holds a saved port strictly, so it has to save the one it got.
        wanted_port if selected_type == "custom" else None,
        tailnet,
    )


def isolation(host_port: int, app_port: int) -> tuple[str, ...]:
    """Run a command in its own network namespace, reachable on `host_port`.

    pasta gives the namespace its own loopback and outbound access, so the
    application and its helpers keep their usual ports whatever the host or
    another run already holds. Only `app_port` comes out, on host loopback,
    where the gateway relay picks it up like any loopback-bound application.

    --host-lo-to-ns-lo delivers that to the namespace's loopback, which is
    where a dev server binds; without it pasta targets the namespace's
    public address. -T/-U 53 mirror only DNS into the namespace, because a
    resolver on host loopback (systemd-resolved, dnsmasq) is what resolv.conf
    names. Mirroring more would claim the very ports the application wants --
    other host services are reached over the gateway instead.
    """
    return (
        "pasta",
        "--config-net",
        "--foreground",
        "--quiet",
        "--host-lo-to-ns-lo",
        "-t",
        f"127.0.0.1/{host_port}:{app_port}",
        "-u",
        "none",
        "-T",
        "53",
        "-U",
        "53",
        "--",
        sys.executable,
        "-I",
        "-m",
        "localghost.init",
    )


def discover_type(
    cwd: Path,
    requested: str | None = None,
    allowed: tuple[str, ...] = RUN_TYPES,
) -> tuple[str, Path]:
    """Return the nearest project type this command supports, and its root.

    Ambiguity is computed after filtering to `allowed`, so a type another
    command handles never blocks this one. Generic `php` defers to anything
    stronger found further up; see `_php_project_strength`. `html` defers
    to any other type at the same directory, and to any but a weak `php`
    further up: the nearer of two fallbacks wins.
    """
    if requested is not None and requested not in SUPPORTED_TYPES:
        raise click.ClickException(type_choices("--type"))
    if requested is not None and requested not in allowed:
        if requested == "dockerfile":
            raise click.ClickException(
                f"'dockerfile' cannot be run directly; run `{COMMAND} save "
                "--type dockerfile --port <port>` to build a Compose file first"
            )
        raise click.ClickException(
            f"'{requested}' is not available here; {type_choices('--type', allowed)}"
        )
    start = cwd.resolve()
    fallback: tuple[str, Path] | None = None
    for candidate in _search_path(start):
        detected = [item for item in _types_at(candidate) if item in allowed]
        if requested is None and "html" in detected:
            detected.remove("html")
            if not detected and fallback is None:
                fallback = ("html", candidate)
        if requested is not None:
            if requested in detected:
                if requested == "php" and _php_project_strength(candidate) != "strong":
                    if fallback is None:
                        fallback = (requested, candidate)
                    continue
                return requested, candidate
            continue
        if detected == ["php"]:
            if _php_project_strength(candidate) == "strong":
                return "php", candidate
            if fallback is None:
                fallback = ("php", candidate)
            continue
        if len(detected) > 1:
            choices = " or ".join(f"--type {item}" for item in detected)
            raise click.ClickException(
                f"both {' and '.join(detected)} were detected; rerun with {choices}"
            )
        if detected:
            return detected[0], candidate
    if fallback is not None:
        return fallback
    if requested is not None:
        raise click.ClickException(
            f"could not find a {requested} project root from '{start}'"
        )
    raise click.ClickException(
        f"could not detect a project type from '{start}'; provide --type, "
        "or a command after -- together with --port"
    )


VCS_MARKERS = (".git", ".hg", ".svn")


def _search_path(start: Path) -> list[Path]:
    """Candidate project directories, nearest first.

    `$HOME` itself and everything above it, including the filesystem root,
    are never candidates, so a stray manifest there cannot be adopted — even
    when `$HOME` holds a VCS marker. Search then stops after the first
    remaining directory holding a VCS marker, which is itself a candidate.
    """
    candidates = [start, *start.parents]
    home = Path.home().resolve()
    excluded = {home, *home.parents}
    candidates = [path for path in candidates if path not in excluded]
    boundary = next(
        (
            path
            for path in candidates
            if any((path / marker).exists() for marker in VCS_MARKERS)
        ),
        None,
    )
    if boundary is not None:
        return candidates[: candidates.index(boundary) + 1]
    return candidates


def _compose_file(cwd: Path) -> Path | None:
    for filename in COMPOSE_FILENAMES:
        candidate = cwd / filename
        if candidate.is_file():
            return candidate
    return None


def _php_docroot(cwd: Path) -> Path | None:
    """The directory holding index.php, or None when there is no entrypoint."""
    for name in PHP_DOCROOTS:
        candidate = cwd / name
        if (candidate / "index.php").is_file():
            return candidate
    if (cwd / "index.php").is_file():
        return cwd
    return None


def _php_project_strength(cwd: Path) -> str | None:
    """How strongly this directory looks like a php project root.

    `composer.json` or a populated docroot means a project; a bare
    `index.php` means a directory that is probably itself a docroot.
    """
    if _composer_manifest(cwd) is not None:
        return "strong"
    for name in PHP_DOCROOTS:
        if (cwd / name / "index.php").is_file():
            return "strong"
    if (cwd / "index.php").is_file():
        return "weak"
    return None


def _php_type(cwd: Path, composer: dict[str, object] | None) -> str | None:
    """Resolve the PHP tier: the most specific framework wins."""
    cake_dependency = composer is not None and _has_composer_dependency(
        composer, "cakephp/cakephp"
    )
    if (cake_dependency and (cwd / "bin" / "cake").is_file()) or _legacy_cakephp_root(
        cwd
    ):
        return "cakephp"
    laravel_dependency = composer is not None and _has_composer_dependency(
        composer, "laravel/framework"
    )
    if laravel_dependency and (cwd / "artisan").is_file():
        return "laravel"
    if composer is not None or _php_docroot(cwd) is not None:
        return "php"
    return None


def _types_at(cwd: Path) -> list[str]:
    """Every project type present at this directory, in SUPPORTED_TYPES order."""
    detected = []
    if _compose_file(cwd) is not None:
        detected.append("compose")
    if (cwd / "Dockerfile").is_file():
        detected.append("dockerfile")
    if (cwd / "manage.py").is_file():
        detected.append("django")
    if _vite_manifest(cwd) is not None:
        detected.append("vite")
    if _astro_manifest(cwd) is not None:
        detected.append("astro")
    php = _php_type(cwd, _composer_manifest(cwd))
    if php is not None:
        detected.append(php)
    if (cwd / "index.html").is_file():
        detected.append("html")
    return detected


def django_command(
    cwd: Path, requested_port: int | None
) -> tuple[int, tuple[str, ...]]:
    if not (cwd / "manage.py").is_file():
        raise click.ClickException("Django requires manage.py in the current directory")
    if (cwd / "uv.lock").is_file():
        _require_executable("uv", "Django project runner")
        prefix = ("uv", "run", "python")
    elif (cwd / "poetry.lock").is_file():
        _require_executable("poetry", "Django project runner")
        prefix = ("poetry", "run", "python")
    elif (cwd / "Pipfile").is_file() or (cwd / "Pipfile.lock").is_file():
        _require_executable("pipenv", "Django project runner")
        prefix = ("pipenv", "run", "python")
    elif os.environ.get("VIRTUAL_ENV"):
        python = Path(os.environ["VIRTUAL_ENV"]) / "bin" / "python"
        _require_path(python, "active virtualenv Python")
        prefix = (str(python),)
    elif (cwd / ".venv").is_dir():
        python = cwd / ".venv" / "bin" / "python"
        _require_path(python, "local .venv Python")
        prefix = (str(python),)
    else:
        raise click.ClickException(
            "no supported Django runner found; install uv, poetry, or pipenv, "
            "activate a virtualenv, or provide a command after --"
        )
    return requested_port or 8000, (*prefix, "manage.py", "runserver", "0.0.0.0:{port}")


def cakephp_command(
    cwd: Path, requested_port: int | None
) -> tuple[int, tuple[str, ...], Path]:
    """Return the appropriate modern or legacy CakePHP development server."""
    if _legacy_cakephp_root(cwd):
        _require_executable("php", "CakePHP project runner")
        return (
            requested_port or 8765,
            ("php", "-S", "0.0.0.0:{port}"),
            (cwd / "app" / "webroot"),
        )

    manifest = _composer_manifest(cwd)
    cake = cwd / "bin" / "cake"
    if (
        manifest is None
        or not _has_composer_dependency(manifest, "cakephp/cakephp")
        or not cake.is_file()
    ):
        raise click.ClickException(
            "CakePHP requires bin/cake and a cakephp/cakephp Composer dependency"
        )
    if os.access(cake, os.X_OK):
        command = ("bin/cake", "server", "-H", "0.0.0.0", "-p", "{port}")
    else:
        cake_php = cwd / "bin" / "cake.php"
        if not cake_php.is_file():
            raise click.ClickException(
                "CakePHP bin/cake is not executable and bin/cake.php was not found"
            )
        _require_executable("php", "CakePHP project runner")
        command = (
            "php",
            "bin/cake.php",
            "server",
            "-H",
            "0.0.0.0",
            "-p",
            "{port}",
        )
    return requested_port or 8765, command, cwd


def laravel_command(
    cwd: Path, requested_port: int | None
) -> tuple[int, tuple[str, ...]]:
    manifest = _composer_manifest(cwd)
    if (
        manifest is None
        or not _has_composer_dependency(manifest, "laravel/framework")
        or not (cwd / "artisan").is_file()
    ):
        raise click.ClickException(
            "Laravel requires artisan and a laravel/framework Composer dependency"
        )
    _require_executable("php", "Laravel project runner")
    return requested_port or 8000, (
        "php",
        "artisan",
        "serve",
        "--host=0.0.0.0",
        "--port={port}",
    )


def php_command(
    cwd: Path, requested_port: int | None
) -> tuple[int, tuple[str, ...], Path]:
    """Serve a plain PHP project from its docroot with the built-in server."""
    _require_executable("php", "PHP project runner")
    docroot = _php_docroot(cwd) or cwd
    return (
        requested_port or DEFAULT_PORTS["php"],
        ("php", "-S", "0.0.0.0:{port}"),
        docroot,
    )


def html_command(requested_port: int | None) -> tuple[int, tuple[str, ...]]:
    """Serve the directory, reloading open pages on change; see `html_server`.

    -I keeps a stray module in the served directory from being imported.
    """
    bind = "127.0.0.1" if forwarder.available() else "0.0.0.0"
    return (
        requested_port or DEFAULT_PORTS["html"],
        (sys.executable, "-I", "-m", "localghost.html_server", "{port}", bind),
    )


def astro_command(cwd: Path, requested_port: int | None) -> tuple[int, tuple[str, ...]]:
    manifest = _astro_manifest(cwd)
    if manifest is None:
        raise click.ClickException(
            "Astro requires a valid package.json with a dev script and astro dependency"
        )
    manager = package_manager(cwd, manifest)
    _require_executable(manager, "Astro package manager")
    _warn_if_flags_cannot_reach(manifest, "astro")
    commands = {
        "npm": ("npm", "run", "dev", "--"),
        # pnpm forwards the separator itself to the script. Yarn 1 forwards
        # arguments without it (and warns that future versions will not strip
        # it), so npm is the only manager here that needs the explicit
        # separator.
        "pnpm": ("pnpm", "run", "dev"),
        "yarn": ("yarn", "run", "dev"),
        "bun": ("bun", "run", "dev"),
    }
    return requested_port or 4321, (
        *commands[manager],
        "--port",
        "{port}",
        *_host_flags(),
    )


def package_manager(cwd: Path, manifest: dict[str, object]) -> str:
    declared = manifest.get("packageManager")
    if isinstance(declared, str) and declared:
        manager = declared.split("@", 1)[0]
        if manager not in {"npm", "pnpm", "yarn", "bun"}:
            raise click.ClickException(f"unsupported packageManager '{manager}'")
        return manager
    lockfiles = {
        "npm": ("package-lock.json", "npm-shrinkwrap.json"),
        "pnpm": ("pnpm-lock.yaml",),
        "yarn": ("yarn.lock",),
        "bun": ("bun.lock", "bun.lockb"),
    }
    found = [
        manager
        for manager in _PACKAGE_MANAGER_PRIORITY
        if any((cwd / item).is_file() for item in lockfiles[manager])
    ]
    if not found:
        return "npm"
    for manager in found:
        if shutil.which(manager) is not None:
            return manager
    # Preserve the deterministic error for a project whose detected managers
    # are all unavailable, while preferring an installed fallback when there is
    # one.
    return found[0]


def _bridge_healthcheck(host_port: int) -> CommentedMap:
    """Report the bridge unhealthy while the application is not listening.

    Nothing of ours stays running to notice an application that dies, and the
    bridge would keep the route up and answer 502. Traefik drops the route of
    a container that is not healthy, so the hub's ghost page takes over. The
    probe connects the way the proxy does, to the same host and port.

    Slow on purpose: a check every ten seconds costs next to nothing per
    bridge, and two failures in a row mean an application that reloads in a
    moment keeps its route.

    Until the first pass one check follows the other, for the route of an
    application to be there as soon as it listens. After two minutes it is taken
    for one that may never do so, and checked like the rest. Starting a check
    costs Docker far more than the connect in it, so each tries for about a
    second.

    That is nine when connects go unanswered, and the timeout is longer still:
    Docker would kill the shell and leave its `nc`, which nothing in the
    container clears away once it has ended.
    """
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    connect = f"nc -z -w 1 host.docker.internal {host_port}"
    return CommentedMap(
        {
            "test": CommentedSeq(
                [
                    "CMD-SHELL",
                    f"for _ in 1 2 3 4 5 6 7 8; do {connect} && exit; sleep .1; done; "
                    "exit 1",
                ]
            ),
            "interval": "10s",
            "timeout": "10s",
            "retries": 2,
            "start_period": "2m",
            "start_interval": "100ms",
        }
    )


def create_run_bridge_compose(
    name: str,
    host_port: int,
    source_path: Path | None = None,
    *,
    tailnet: bool = True,
) -> CommentedMap:
    """Return the fileless, foreground-owned bridge Compose model."""
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    router = f"{name}-app"
    service = CommentedMap()
    service["image"] = HOST_BRIDGE_IMAGE
    service["command"] = CommentedSeq(
        [
            "caddy",
            "reverse-proxy",
            "--from",
            ":8080",
            "--to",
            f"http://host.docker.internal:{host_port}",
            # Traefik is the edge that saw the client. Caddy would otherwise
            # replace the client address and scheme with its own view of this
            # internal hop, so hand Traefik's values on unchanged.
            "--header-up",
            "X-Forwarded-For: {http.request.header.X-Forwarded-For}",
            "--header-up",
            "X-Forwarded-Proto: {http.request.header.X-Forwarded-Proto}",
        ]
    )
    service["extra_hosts"] = CommentedSeq(["host.docker.internal:host-gateway"])
    service["restart"] = "no"
    # Asked nicely, Caddy waits five seconds for a connection that the hub opened and
    # never used. By then the application has gone, so there is nothing to finish.
    service["stop_signal"] = "SIGKILL"
    service["healthcheck"] = _bridge_healthcheck(host_port)
    service["networks"] = CommentedSeq([PROXY_NETWORK])
    labels = [
        "traefik.enable=true",
        f"traefik.docker.network={PROXY_NETWORK}",
        f"traefik.http.routers.{router}.entrypoints=web",
        f"traefik.http.routers.{router}.rule=Host(`{name}.localhost`)",
        f"traefik.http.routers.{router}.service={router}",
        f"traefik.http.routers.{router}-secure.entrypoints=websecure",
        f"traefik.http.routers.{router}-secure.rule=Host(`{name}.localhost`)",
        f"traefik.http.routers.{router}-secure.service={router}",
        f"traefik.http.routers.{router}-secure.tls=true",
        f"traefik.http.services.{router}.loadbalancer.server.port=8080",
        "io.localghost.managed=true",
        "io.localghost.kind=host-run-bridge",
        f"io.localghost.tls-domains={name}.localhost",
    ]
    if not tailnet:
        labels.append(KEPT_OFF_TAILNET)
    if source_path is not None:
        # Compose would read a `$` in the path as the start of a variable.
        escaped = str(source_path).replace("$", "$$")
        labels.append(f"io.localghost.source-path={escaped}")
    service["labels"] = CommentedSeq(labels)
    document = CommentedMap({"services": CommentedMap({"bridge": service})})
    document["networks"] = CommentedMap(
        {PROXY_NETWORK: CommentedMap({"external": True, "name": PROXY_NETWORK})}
    )
    return document


def find_route_collision(name: str) -> str | None:
    try:
        listed = subprocess.run(
            ["docker", "ps", "--all", "--quiet"],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise click.ClickException("docker is required") from exc
    if listed.returncode:
        raise click.ClickException(
            listed.stderr.strip() or "could not inspect Docker containers"
        )
    identifiers = listed.stdout.split()
    if not identifiers:
        return None
    inspected = subprocess.run(
        ["docker", "inspect", *identifiers], check=False, capture_output=True, text=True
    )
    if inspected.returncode:
        raise click.ClickException(
            inspected.stderr.strip() or "could not inspect Docker containers"
        )
    try:
        containers = json.loads(inspected.stdout)
    except json.JSONDecodeError as exc:
        raise click.ClickException(
            "Docker returned invalid container inspection data"
        ) from exc
    hostname = f"`{name}.localhost`"
    for container in containers:
        labels = container.get("Config", {}).get("Labels", {})
        if isinstance(labels, dict) and any(
            _rule_claims_hostname(str(value), hostname)
            for key, value in labels.items()
            if key.startswith("traefik.http.routers.") and key.endswith(".rule")
        ):
            return str(container.get("Id") or container.get("Name", "unknown")).lstrip(
                "/"
            )
    return None


def start_bridge(plan: RunPlan) -> None:
    _compose(plan, ["up", "--detach"])


def stop_bridge(plan: RunPlan) -> None:
    # Ctrl+C is not for Docker, which would leave the bridge half removed. Without
    # a terminal at all, as in a group of its own `stty tostop` would suspend it.
    _compose(plan, ["down", "--remove-orphans"], start_new_session=True)


def _compose(plan: RunPlan, action: list[str], **options: bool) -> None:
    command = [
        "docker",
        "compose",
        "--project-name",
        plan.project,
        "--file",
        "-",
        *action,
    ]
    try:
        result = subprocess.run(
            command, input=plan.bridge_yaml, text=True, check=False, **options
        )
    except FileNotFoundError as exc:
        raise click.ClickException("docker is required") from exc
    if result.returncode:
        raise click.exceptions.Exit(result.returncode)


def execute(
    plan: RunPlan,
    start_proxy: Callable[[], None],
    *,
    cwd: Path | None = None,
    public_origin: str | None = None,
    secondary_origin: str | None = None,
    status_bar: bool = True,
    spawn: Callable[..., subprocess.Popen[bytes]] | None = None,
) -> int:
    bridge_attempted = False
    child: subprocess.Popen[bytes] | None = None
    status = 1
    cleanup_error: Exception | None = None
    stopped: list[str] = []
    misplaced_since: list[float] = []
    relay_refused: list[bool] = []
    relays = contextlib.ExitStack()
    bridged: list[ports.Listener] = []
    old_handlers = _install_termination_handlers()

    def relay(target: ports.Listener, describe: Callable[[str], str]) -> bool:
        """Relay the planned port from the Docker gateway to `target`.

        False when no gateway can be read or bound here; binding is the only
        real test of whether the address belongs to this host.
        """
        address = forwarder.gateway()
        if address is None:
            return False
        try:
            relays.enter_context(
                forwarder.forwarding(target, bind=address, port=plan.port)
            )
        except OSError:
            return False
        bridged.append(target)
        info(describe(address))
        return True

    def stop(message: str) -> bool:
        """End a run that cannot work, leaving `message` to explain it.

        Stopping the child also ends the wait blocking on it; the message is
        raised once the bar and the bridge are gone.
        """
        stopped.append(message)
        _terminate_process_tree(child, signal.SIGTERM)
        return True

    def hopeless() -> bool:
        """Has the application come up somewhere the hub cannot reach?

        Asked around each readiness probe, because an application bound to
        loopback answers this process while staying unreachable by the hub,
        and one on the wrong port leaves the probe failing forever. Where a
        relay can stand in for the missing route, raising it is not a reason
        to stop waiting, so the answer stays False; only a run nothing can
        rescue is stopped.
        """
        if child is None or stopped or bridged:
            return False
        found = ports.loopback_only(child.pid, plan.port)
        if found is None:
            return misplaced()
        misplaced_since.clear()
        # Asked only now: it consults Docker, which is not worth doing on
        # every poll for an application that has not bound anything yet.
        if forwarder.hub_reaches_loopback():
            return False
        if relay(
            found,
            lambda address: (
                f"Application bound {shown_address(found)}; relaying from "
                f"{address}:{plan.port} so the hub can reach it."
            ),
        ):
            return False
        return stop(_unreachable_message(plan, found))

    def misplaced() -> bool:
        """Has the application come up on some port other than the planned one?

        Usually a dev script that dropped --port, leaving the server on its
        own default. Only judged once the planned port has stayed empty while
        something else listens, for long enough that a helper binding before
        the server -- a database the script starts first -- is not mistaken
        for the application having landed elsewhere.
        """
        opened = ports.listeners(child.pid)
        if not opened or any(item.port == plan.port for item in opened):
            misplaced_since.clear()
            return False
        now = time.monotonic()
        if not misplaced_since:
            misplaced_since.append(now)
        waited = now - misplaced_since[0]
        target = relay_target(plan.type, opened)
        if target is not None and not relay_refused and waited >= RELAY_GRACE:
            if relay(
                target,
                lambda address: (
                    f"Application is listening on {shown_address(target)} rather "
                    f"than port {plan.port}; relaying from {address}:"
                    f"{plan.port} so the hub can reach it."
                ),
            ):
                return False
            relay_refused.append(True)
        if waited < _WRONG_PORT_GRACE:
            return False
        return stop(misplaced_message(plan.type, plan.port, opened))

    try:
        # Opened before the hub is reconciled: that is the slowest step of a
        # cold start, and the URL is most wanted while waiting on it. Hub and
        # bridge progress scroll above the bar; teardown runs after it is
        # released, so those messages are plain output either way.
        with statusbar.pinned(
            public_origin or f"http://{plan.name}.localhost",
            secondary_url=secondary_origin,
            enabled=status_bar and public_origin is not None,
            # pasta accepts on the host port before the application is up,
            # so only an HTTP answer shows an isolated run is ready.
            probe=(
                statusbar.http_probe(f"http://127.0.0.1:{plan.port}/")
                if plan.app_port is not None
                else statusbar.tcp_probe(plan.port)
            ),
            message="starting hub",
            diagnose=hopeless,
        ) as bar:
            start_proxy()
            bridge_attempted = True
            start_bridge(plan)
            bar.status("starting")
            if not ports.port_available(plan.port):
                # Sampled before the child exists, so this is somebody else.
                # Starting anyway would leave the readiness probe unable to
                # tell the squatter apart from the application, so the run
                # ends here rather than at a URL serving the wrong thing.
                raise click.ClickException(
                    ports.in_use_message(
                        plan.port, name=plan.name, root=plan.project_root
                    )
                )
            if plan.app_port is not None and not forwarder.hub_reaches_loopback():
                # pasta always takes host loopback, and hides its sockets
                # from /proc, so the relay cannot wait to be discovered.
                relay(
                    ports.Listener("127.0.0.1", plan.port),
                    lambda address: (
                        f"Relaying {address}:{plan.port} into the isolated "
                        "network namespace."
                    ),
                )
            try:
                child = (spawn or _spawn_in_own_session)(
                    list(plan.launch),
                    cwd=plan.working_directory or cwd or Path.cwd(),
                    env=plan.environment(),
                )
            except OSError as exc:
                raise click.ClickException(
                    f"could not start application command: {exc}"
                ) from exc
            # For the end, or a relay. Not before, as the application comes first.
            forwarder.prepare()
            feedback.prepare()
            status = child.wait()
    except (KeyboardInterrupt, _TerminationSignal) as interrupted:
        signum = (
            signal.SIGINT
            if isinstance(interrupted, KeyboardInterrupt)
            else interrupted.signum
        )
        status = 128 + signum
        if signum == signal.SIGINT:
            interrupt_break()
        if child is not None:
            _terminate_process_tree(child, signum)
            try:
                child.wait()
            except _ForceQuit:
                # The child is not exiting and the user asked again after
                # the grace period: force it down and stop waiting.
                with contextlib.suppress(AttributeError, ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                info("Force quitting.")
                # Even a killed process takes a moment to go.
                with contextlib.suppress(subprocess.TimeoutExpired, _ForceQuit):
                    child.wait(1)
    finally:
        try:
            if bridge_attempted:
                try:
                    stop_bridge(plan)
                except _ForceQuit:
                    # A repeat Ctrl+C after the grace period landed during
                    # teardown; give up on removing the bridge here (it is
                    # reclaimed on the next run).
                    info("Bridge cleanup interrupted.")
                except _TerminationSignal:
                    # A termination signal landed mid-teardown. Retry once
                    # to leave no bridge behind; repeats within the grace
                    # period are ignored by the handler.
                    try:
                        stop_bridge(plan)
                    except Exception as exc:  # preserve the child status below
                        cleanup_error = exc
                except Exception as exc:  # preserve the child status below
                    cleanup_error = exc
            relays.close()
            _restore_termination_handlers(old_handlers)
        except _ForceQuit:
            # A force-quit landed during the final bookkeeping; exit with
            # the interrupted status rather than crashing.
            pass
    if cleanup_error:
        warning(
            "Bridge cleanup failed",
            [f"Could not remove bridge '{plan.project}': {cleanup_error}"],
        )
        if status == 0:
            return 1
    if stopped:
        # Raised only once the bar has been released and the bridge torn
        # down, so the diagnosis is the last thing left on screen.
        raise click.ClickException(stopped[0])
    return status


def _spawn_in_own_session(
    launch: list[str], *, cwd: Path, env: dict[str, str]
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(launch, cwd=cwd, env=env, start_new_session=True)


def _unreachable_message(plan: RunPlan, found: ports.Listener) -> str:
    """Explain an application that started somewhere the hub cannot reach."""
    lines = [
        f"the application is listening on {shown_address(found)}, which the "
        "hub cannot reach",
        "  it binds loopback only, and the hub connects from a container over "
        "the host gateway",
        f"  it must listen on all interfaces for http://{plan.name}.localhost "
        "to resolve",
    ]
    if plan.type in ("vite", "astro"):
        lines.append(
            f"  the dev script appears to drop the --host localghost passes; "
            f'forward "$@" to {plan.type}, or name the command directly: '
            f"{COMMAND} run --port {plan.port} -- <command> --host 0.0.0.0 "
            f"--port {plan.port}"
        )
    return "\n".join(lines)


def django_settings_warnings(
    plan: RunPlan,
    cwd: Path,
    *,
    public_origin: str | None = None,
    tailnet_origin: str | None = None,
) -> list[str]:
    """Return advisory warnings from Django's loaded settings, if available."""
    if plan.type != "django":
        return []
    command = [
        *plan.command[:-2],
        "shell",
        "-c",
        (
            "import json; from django.conf import settings; "
            "print(json.dumps({'allowed_hosts': settings.ALLOWED_HOSTS, "
            "'csrf_trusted_origins': settings.CSRF_TRUSTED_ORIGINS}))"
        ),
    ]
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=plan.environment(),
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return []
    if result.returncode:
        return []
    try:
        settings = json.loads(result.stdout.splitlines()[-1])
        allowed_hosts = settings["allowed_hosts"]
        csrf_origins = settings["csrf_trusted_origins"]
    except (IndexError, KeyError, TypeError, json.JSONDecodeError):
        return []
    host = f"{plan.name}.localhost"
    served = [(host, public_origin or f"http://{host}")]
    if tailnet_origin:
        served.append((tailnet_origin.split("://", 1)[1], tailnet_origin))
    warnings = []
    for host, origin in served:
        if not isinstance(allowed_hosts, list) or not _host_is_allowed(
            host, allowed_hosts
        ):
            warnings.append(
                f"Django ALLOWED_HOSTS does not include '{host}'; add it before "
                "opening the public URL."
            )
        if not isinstance(csrf_origins, list) or not _origin_is_trusted(
            origin, csrf_origins
        ):
            warnings.append(
                f"Django CSRF_TRUSTED_ORIGINS does not include '{origin}'; add it "
                "if CSRF-protected requests use this origin."
            )
    return warnings


def _rule_claims_hostname(rule: str, hostname: str) -> bool:
    """Conservatively detect Host/HostRegexp rules that include the hostname."""
    return hostname in rule and ("Host(" in rule or "HostRegexp(" in rule)


def _host_is_allowed(host: str, allowed_hosts: list[object]) -> bool:
    normalized_host = host.lower().rstrip(".")
    for item in allowed_hosts:
        if not isinstance(item, str):
            continue
        pattern = item.lower().rstrip(".")
        if pattern == "*" or pattern == normalized_host:
            return True
        if pattern.startswith(".") and normalized_host.endswith(pattern):
            return True
    return False


def _origin_is_trusted(origin: str, origins: list[object]) -> bool:
    if origin in origins:
        return True
    scheme, host = origin.split("://", 1)
    return f"{scheme}://*.{host.partition('.')[2]}" in origins


_FORCE_QUIT_DELAY = 2.0  # seconds of grace before a repeat Ctrl+C force-quits


def _install_termination_handlers() -> dict[int, signal.Handlers]:
    heeded_at: float | None = None

    def terminate(signum: int, frame: object) -> None:
        nonlocal heeded_at
        del frame
        now = time.monotonic()
        if heeded_at is None:
            heeded_at = now
            raise _TerminationSignal(signum)
        if now - heeded_at < _FORCE_QUIT_DELAY:
            # A repeat within the grace period is almost always an accidental
            # double-press, or a key held down; keep the shutdown going.
            return
        # The graceful shutdown is stuck and the user asked again after
        # the grace period: force quit cleanly.
        heeded_at = now
        raise _ForceQuit(signum)

    return {
        signum: signal.signal(signum, terminate)
        for signum in (signal.SIGINT, signal.SIGTERM)
    }


def _restore_termination_handlers(old_handlers: dict[int, signal.Handlers]) -> None:
    for signum, handler in old_handlers.items():
        signal.signal(signum, handler)


_DETACH_KEY = b"\x1a"  # Ctrl+Z
_KEY_POLL_SECONDS = 0.1
_HANGUP_GRACE_SECONDS = 5.0


class _Hangup(Exception):
    """The terminal went away."""


def _install_hangup_handler(old_handlers: dict[int, signal.Handlers]) -> None:
    """Raise `_Hangup` when the terminal closes, to be undone with the others."""

    def hang_up(signum: int, frame: object) -> None:
        del signum, frame
        # A closing terminal can hang up twice, from the kernel and the shell.
        # Left to the default, the second would end this process before what it
        # was attached to has been handed over, so it stays ignored from here on.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        old_handlers.pop(signal.SIGHUP, None)
        raise _Hangup

    old_handlers[signal.SIGHUP] = signal.signal(signal.SIGHUP, hang_up)


def detach_key_available() -> bool:
    """Can this process read a key from the terminal it is in front of?"""
    try:
        return (
            sys.stdin.isatty()
            and sys.stdout.isatty()
            and os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
        )
    except (AttributeError, OSError, ValueError):
        return False


@contextlib.contextmanager
def _claim_detach_key() -> Iterator[int | None]:
    """Take Ctrl+Z from the terminal, yielding the descriptor to read it on.

    It has to arrive as a byte. As SIGTSTP it would also stop a `uvx` or
    `uv run` parent, which shares this process group, and leave a stopped job
    in the shell. ISIG stays on, so Ctrl+C is still a signal, and echo stays on
    so typing into the log behaves as it did.
    """
    if not detach_key_available():
        yield None
        return
    descriptor = sys.stdin.fileno()
    saved = termios.tcgetattr(descriptor)
    claimed = termios.tcgetattr(descriptor)
    claimed[3] &= ~(termios.ICANON | termios.ECHOCTL)
    claimed[6][termios.VSUSP] = os.fpathconf(descriptor, "PC_VDISABLE")
    claimed[6][termios.VMIN] = 1
    claimed[6][termios.VTIME] = 0
    termios.tcsetattr(descriptor, termios.TCSADRAIN, claimed)
    try:
        yield descriptor
    finally:
        # The terminal may be the very thing that has gone away.
        with contextlib.suppress(termios.error, OSError):
            termios.tcsetattr(descriptor, termios.TCSADRAIN, saved)


def _detach_key_pressed(descriptor: int | None) -> tuple[bool, int | None]:
    """Wait briefly for input; returns (pressed, descriptor still worth reading)."""
    if descriptor is None:
        time.sleep(_KEY_POLL_SECONDS)
        return False, None
    readable, _, _ = select.select([descriptor], [], [], _KEY_POLL_SECONDS)
    if not readable:
        return False, descriptor
    try:
        pressed = os.read(descriptor, 1024)
    except OSError:
        return False, None
    if not pressed:
        return False, None
    return _DETACH_KEY in pressed, descriptor


def _signal_group(pid: int, signum: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signum)


def attached_compose_up(
    command: list[str], *, cwd: Path, env: dict[str, str]
) -> int | None:
    """Run `docker compose up` attached; its status, or None if detached.

    It gets its own session so its group can be signalled apart from this
    process: the `docker` parent ignores a signal sent to it alone, as the
    plugin doing the work is a separate child. Hanging up that group ends the
    client and leaves the containers running; SIGINT is Compose's graceful
    stop. Compose's key menu is off because it draws on the bar's row and
    would read the terminal this process is reading.
    """
    terminal = detach_key_available()
    old_handlers = _install_termination_handlers()
    _install_hangup_handler(old_handlers)
    child = None
    try:
        child = subprocess.Popen(
            command,
            cwd=cwd,
            env={**env, "COMPOSE_MENU": "0"},
            start_new_session=True,
        )
        return _wait_for_compose(child, terminal)
    finally:
        if child is not None and child.poll() is None:
            _signal_group(child.pid, signal.SIGKILL)
        _restore_termination_handlers(old_handlers)


def _wait_for_compose(child: subprocess.Popen[bytes], terminal: bool) -> int | None:
    try:
        with _claim_detach_key() as key:
            detach_requested = False
            while not detach_requested:
                status = child.poll()
                if status is not None:
                    return status
                detach_requested, key = _detach_key_pressed(key)
        _hang_up_compose(child)
        return None
    except _Hangup:
        if terminal:
            _hang_up_compose(child)
            return None
        # A script's connection going is not a request to keep running.
        return _stop_compose(child, signal.SIGINT, signal.SIGHUP)
    except _TerminationSignal as interrupted:
        return _stop_compose(child, interrupted.signum, interrupted.signum)


def _hang_up_compose(child: subprocess.Popen[bytes]) -> None:
    _signal_group(child.pid, signal.SIGHUP)
    try:
        child.wait(timeout=_HANGUP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        # The containers survive this too; only the client is lost.
        _signal_group(child.pid, signal.SIGKILL)
        child.wait()


def _stop_compose(
    child: subprocess.Popen[bytes], signum: int, reported: int
) -> int:
    _signal_group(child.pid, signum)
    # A repeat Ctrl+C after the grace period asks Compose to force the stop,
    # as it would in a plain terminal; one more gives up on it altogether.
    forced = False
    while True:
        try:
            child.wait()
            return 128 + reported
        except _ForceQuit:
            if forced:
                _signal_group(child.pid, signal.SIGKILL)
                info("Force quitting.")
            else:
                _signal_group(child.pid, signal.SIGINT)
                forced = True
        except _Hangup:
            pass


def _terminate_process_tree(child: subprocess.Popen[bytes], signum: int) -> None:
    try:
        os.killpg(child.pid, signum)
        return
    except (AttributeError, ProcessLookupError):
        pass
    send_signal = getattr(child, "send_signal", None)
    if send_signal is not None:
        send_signal(signum)
    else:
        child.terminate()


_JSON_DEPENDENCY_KEYS = ("dependencies", "devDependencies")
_PACKAGE_MANAGER_PRIORITY = ("bun", "pnpm", "yarn", "npm")


def _has_dependency(manifest: dict[str, object], name: str) -> bool:
    return any(
        isinstance(group, dict) and name in group
        for group in (manifest.get(key) for key in _JSON_DEPENDENCY_KEYS)
    )


def _has_composer_dependency(manifest: dict[str, object], name: str) -> bool:
    return any(
        isinstance(manifest.get(group), dict) and name in manifest[group]
        for group in ("require", "require-dev")
    )


def _composer_manifest(cwd: Path) -> dict[str, object] | None:
    path = cwd / "composer.json"
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise click.ClickException(
            f"could not read valid composer.json: {exc}"
        ) from exc
    if not isinstance(value, dict):
        raise click.ClickException("composer.json must contain an object")
    return value


def _legacy_cakephp_root(cwd: Path) -> bool:
    return (cwd / "app" / "Config" / "core.php").is_file() and (
        cwd / "app" / "webroot" / "index.php"
    ).is_file()


def _vite_manifest(cwd: Path) -> dict[str, object] | None:
    return _package_json_with_dev_script_and_dep(cwd, "vite")


def _astro_manifest(cwd: Path) -> dict[str, object] | None:
    return _package_json_with_dev_script_and_dep(cwd, "astro")


def _package_json_with_dev_script_and_dep(
    cwd: Path, dep: str
) -> dict[str, object] | None:
    path = cwd / "package.json"
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise click.ClickException(f"could not read valid package.json: {exc}") from exc
    if not isinstance(value, dict):
        raise click.ClickException("package.json must contain an object")
    scripts = value.get("scripts")
    if not isinstance(scripts, dict) or not isinstance(scripts.get("dev"), str):
        return None
    if not _has_dependency(value, dep):
        return None
    return value


def _report_skipped_port(
    wanted: int, selected: int, *, name: str, root: Path | None
) -> None:
    """Say which port was passed over, and to whom.

    Walking on silently hides the one fact that explains a dev server coming
    up somewhere the public URL does not point: an application that ignores
    the port it is given starts from its own default, meets the same squatter
    and picks its own replacement.
    """
    held = ports.holder(wanted)
    detail = f"Port {wanted} is in use, so {selected} was chosen instead."
    if held is not None and held.pid is not None:
        detail += f" It is held by pid {held.pid}"
        if held.command:
            detail += f": {held.command}"
        detail += "."
        if held.directory:
            detail += f" Working directory: {held.directory}."
    hint = ports.forward_hint(held, wanted, name, root)
    if hint:
        detail += f" {hint}"
    if ports.isolation_available():
        detail += f" Retry with --isolate to keep {wanted}."
    warning("Port in use", [detail])


def _host_flags() -> tuple[str, ...]:
    """`--host 0.0.0.0` only where nothing else can reach the application.

    The wider bind exposes the application port to the LAN. A relay reaches a
    loopback bind without that, so where one can be raised the flag is not
    worth asking for; where one cannot, it is the only thing that works.
    """
    return () if forwarder.available() else ("--host", "0.0.0.0")


def _dev_script_runs(script: str, tool: str) -> bool:
    """Does the `dev` script invoke `tool` itself, rather than something else?

    Only a script that runs the tool directly can be handed `--port`/`--host`:
    npm forwards them to whatever `dev` names, and a wrapper script or task
    runner is free to drop them on the floor.
    """
    return re.search(rf"(?<![\w-]){re.escape(tool)}(?![\w-])", script) is not None


def _warn_if_flags_cannot_reach(manifest: dict[str, object], tool: str) -> None:
    script = manifest["scripts"]["dev"]
    if _dev_script_runs(script, tool):
        return
    warning(
        "Dev script may ignore the port",
        [
            f"package.json runs `{script}` for `dev`, which does not invoke "
            f"{tool} directly, so --port and --host cannot be enforced through "
            f"it. If {tool} then chooses another port or binds only loopback, "
            "the public URL will not reach it; start the dev server directly "
            f"with `{COMMAND} run --port <port> -- <command>` if that happens."
        ],
    )


def vite_command(cwd: Path, requested_port: int | None) -> tuple[int, tuple[str, ...]]:
    manifest = _vite_manifest(cwd)
    if manifest is None:
        raise click.ClickException(
            "Vite requires a valid package.json with a dev script and vite dependency"
        )
    manager = package_manager(cwd, manifest)
    _require_executable(manager, "Vite package manager")
    _warn_if_flags_cannot_reach(manifest, "vite")
    commands = {
        "npm": ("npm", "run", "dev", "--"),
        "pnpm": ("pnpm", "run", "dev"),
        "yarn": ("yarn", "run", "dev"),
        "bun": ("bun", "run", "dev"),
    }
    return requested_port or 5173, (
        *commands[manager],
        *_host_flags(),
        "--port",
        "{port}",
        "--strictPort",
    )


def _require_executable(executable: str, description: str) -> None:
    if shutil.which(executable) is None:
        raise click.ClickException(
            f"{description} '{executable}' was not found; provide a command after --"
        )


def _require_path(path: Path, description: str) -> None:
    if not path.is_file() or not os.access(path, os.X_OK):
        raise click.ClickException(f"{description} was not found at '{path}'")


def _dotenv_name(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        # Compose takes the name from a file in another encoding too.
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise click.ClickException(f"could not read {path}: {exc}") from exc
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator and key.strip() == "COMPOSE_PROJECT_NAME":
            return value.strip().strip("'\"")
    return None


def _session_project(cwd: Path) -> str:
    digest = hashlib.sha256(str(cwd.resolve()).encode()).hexdigest()[:10]
    return f"localghost-host-{digest}-{uuid.uuid4().hex[:8]}"
