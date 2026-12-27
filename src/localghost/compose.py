"""Docker Compose model inspection."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import click


def resolve_compose(
    files: tuple[Path, ...], *, cwd: Path | None = None, project: str | None = None
) -> dict[str, Any]:
    """Return Docker Compose's normalized JSON model.

    `project` resolves it as that project, rather than the one Compose would
    choose; labels that carry the project's name depend on it.

    `cwd` lets a caller resolve a project that isn't the process's own
    working directory (e.g. `run -C`) while still relying on Compose's own
    file discovery -- passing explicit `files` here instead would disable
    the automatic `compose.override.yaml` merge.
    """
    command = ["docker", "compose"]
    if project is not None:
        command.extend(["--project-name", project])
    for compose_file in files:
        command.extend(["--file", str(compose_file)])
    command.extend(["config", "--format", "json"])

    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise click.ClickException("docker is required and was not found") from exc

    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise click.ClickException(
            f"Docker Compose could not resolve the project:\n{detail}"
        )

    try:
        model = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise click.ClickException("Docker Compose returned invalid JSON") from exc
    if not isinstance(model, dict):
        raise click.ClickException("Docker Compose returned a non-object JSON model")
    return model


PROXY_NETWORK = "localghost"


def routing_problem(model: dict[str, Any]) -> str | None:
    """Describe why a Compose project would not route, or None when it will.

    Both conditions are required rather than conventional: the hub runs
    with `exposedByDefault=false`, so a service without `traefik.enable=true`
    is invisible to it, and a service off the `localghost` network is
    unreachable from it regardless of labels.
    """
    has_network = PROXY_NETWORK in (model.get("networks") or {})
    enabled = []
    attached = []
    for name, service in (model.get("services") or {}).items():
        labels = service.get("labels") or {}
        if labels.get("traefik.enable") == "true":
            enabled.append(name)
        if PROXY_NETWORK in (service.get("networks") or {}):
            attached.append(name)
    if enabled and not any(name in attached for name in enabled):
        return (
            f"service '{enabled[0]}' has traefik.enable but is not attached to "
            f"the {PROXY_NETWORK} network"
        )
    if attached and not enabled:
        return (
            f"service '{attached[0]}' is on the {PROXY_NETWORK} network but has "
            "no traefik.enable=true label"
        )
    if not has_network or not enabled:
        return "no service is configured to route through localghost"
    return None


# On a container, "false" keeps its routes off the tailnet.
TAILNET_LABEL = "io.localghost.tailnet"


def services_on_tailnet(model: dict[str, Any]) -> list[str]:
    """The routed services that tailnet hosting would share."""
    return [
        name
        for name, labels in _routed_labels(model).items()
        # Read as the hub's provider does: anything but a plain yes is a no.
        if labels.get(TAILNET_LABEL, "true").strip().lower() in ("true", "1")
    ]


def routed_hostnames(
    model: dict[str, Any], services: Iterable[str] | None = None
) -> list[str]:
    """The `.localhost` names services are routed at, without the suffix."""
    routed = _routed_labels(model)
    return list(
        dict.fromkeys(
            hostname
            for service in (routed if services is None else services)
            for key, value in routed[service].items()
            if key.endswith(".rule")
            for hostname in re.findall(r"`([a-z0-9.-]+)\.localhost`", value.lower())
        )
    )


def vite_services_without(model: dict[str, Any], variable: str) -> list[str]:
    """Shared services that look like Vite and aren't passed `variable`."""
    found = []
    for name in services_on_tailnet(model):
        service = model["services"][name]
        words = str([service.get("command"), service.get("entrypoint")])
        looks_like_vite = (
            re.search(r"\bvite\b", words) is not None
            or 5173 in declared_ports(service)
        )
        # Compose lists a variable it passes through even while it is unset.
        if looks_like_vite and variable not in (service.get("environment") or {}):
            found.append(name)
    return found


def hostname_on_tailnet(model: dict[str, Any], hostname: str) -> bool:
    """Whether the service answering at `hostname` is one of those."""
    shared = services_on_tailnet(model)
    owners = [
        name
        for name, labels in _routed_labels(model).items()
        if any(
            key.endswith(".rule") and f"`{hostname}`" in value
            for key, value in labels.items()
        )
    ]
    return any(name in shared for name in owners or shared)


def routed_services(model: dict[str, Any]) -> tuple[str, ...]:
    """The services the hub routes to that ought to have a container."""
    services = model.get("services") or {}
    return tuple(
        name
        for name in _routed_labels(model)
        if services[name].get("scale") != 0
        and (services[name].get("deploy") or {}).get("replicas") != 0
    )


def _routed_labels(model: dict[str, Any]) -> dict[str, dict[str, str]]:
    found = {}
    for name, service in (model.get("services") or {}).items():
        labels = {
            key: str(value) for key, value in (service.get("labels") or {}).items()
        }
        if labels.get("traefik.enable") == "true":
            found[name] = labels
    return found


def declared_ports(service: dict[str, Any]) -> list[int]:
    """Find container ports declared by Compose or existing Traefik labels."""
    ports: set[int] = set()

    for item in service.get("ports", []):
        target = item.get("target") if isinstance(item, dict) else item
        _add_port(ports, target)

    for item in service.get("expose", []):
        _add_port(ports, item)

    labels = service.get("labels") or {}
    if isinstance(labels, dict):
        suffix = ".loadbalancer.server.port"
        for key, value in labels.items():
            if key.startswith("traefik.http.services.") and key.endswith(suffix):
                _add_port(ports, value)

    return sorted(ports)


def _add_port(ports: set[int], value: Any) -> None:
    try:
        port = int(str(value).split("/")[0])
    except (TypeError, ValueError):
        return
    if 1 <= port <= 65535:
        ports.add(port)
