"""Choosing which Compose project a directory runs as.

`docker compose` names a project after a `name:` in the Compose file, and
otherwise after the directory. Localghost before 4.10 always used the
directory, so one directory can have its containers and volumes under either.
Starting the wrong project shows an application with empty volumes, so where
the two names differ Docker is asked which of them holds anything, and a
choice it cannot settle is left to the user.
"""

from __future__ import annotations

import enum
import subprocess
from pathlib import Path
from typing import Any

import click

from . import registry
from .generator import DNS_SAFE_PROJECT, RESERVED_NAMES

_LABEL = "com.docker.compose"


class Claim(enum.Enum):
    """What a directory has under a project name."""

    NONE = "nothing"
    OURS = "containers or volumes"
    # Another existing directory uses the project, and it has volumes of the
    # same names as this one's: whose they are cannot be told.
    SHARED = "volumes another directory may own"
    THEIRS = "only another directory's containers or volumes"


def settle(root: Path, model: dict[str, Any], folder: str) -> tuple[str, str | None]:
    """The project name for `root`, and a note when it is not Compose's own.

    `model` is Compose's resolved one, whose name is Compose's own choice, and
    `folder` the name localghost used to derive from the directory.
    """
    declared = str(model.get("name") or folder)
    if declared == folder:
        return folder, None
    root = root.resolve()
    usable = bool(DNS_SAFE_PROJECT.fullmatch(declared)) and (
        declared not in RESERVED_NAMES
    )
    remembered = _remembered(root, {folder, declared})
    volumes = _project_volumes(model, declared)
    in_folder, folder_owner = _claim(folder, root, volumes)
    in_declared, declared_owner = _claim(declared, root, volumes)
    instead = f"Using project name {folder}, not {declared} from the Compose file: "

    if in_folder is Claim.OURS:
        # With data under both, the one this directory last used.
        choice = remembered if usable and in_declared is Claim.OURS else folder
        if choice == folder:
            return folder, f"{instead}this directory's containers or volumes are there."
        if choice == declared:
            return declared, None
    elif in_folder is Claim.SHARED:
        if usable and in_declared is Claim.OURS and remembered == declared:
            return declared, None
    else:
        if usable and in_declared in (Claim.NONE, Claim.OURS):
            return declared, None
        reason = (
            f"{declared_owner} uses that project"
            if usable
            else "it cannot be used as a hostname"
        )
        if remembered == folder and in_folder is Claim.NONE:
            return folder, f"{instead}{reason}."
        raise click.ClickException(
            f"cannot use the project name '{declared}' from the Compose file: "
            f"{reason}; choose another with --name, or with COMPOSE_PROJECT_NAME "
            "in .env"
        )
    also = f", which {folder_owner} also uses" if folder_owner else ""
    options = f"--name {declared} or --name {folder}" if usable else f"--name {folder}"
    raise click.ClickException(
        "this directory's data may be in either of two Compose projects: "
        f"'{declared}', named in the Compose file, or '{folder}', named after the "
        f"directory{also}; choose with {options}, or with COMPOSE_PROJECT_NAME in "
        ".env"
    )


def _remembered(root: Path, names: set[str]) -> str | None:
    """The name of these this directory last ran or was saved as."""
    found = [
        entry
        for entry in registry.entries()
        if entry.name in names
        and entry.type == "compose"
        and entry.directory is not None
        and Path(entry.directory).resolve() == root
    ]
    return max(found, key=lambda entry: entry.last_started).name if found else None


def _project_volumes(model: dict[str, Any], declared: str) -> set[str]:
    """Volumes whose content depends on the project name.

    An external volume, or one with a `name:` of its own, is the same volume
    under any project.
    """
    return {
        key
        for key, volume in (model.get("volumes") or {}).items()
        if (volume or {}).get("name", f"{declared}_{key}") == f"{declared}_{key}"
        and not (volume or {}).get("external")
    }


def _claim(project: str, root: Path, volumes: set[str]) -> tuple[Claim, Path | None]:
    """What `root` has under `project`, and any other directory that uses it."""
    directories = {
        Path(line).resolve()
        for line in _labels(["ps", "--all"], project, "project.working_dir")
    }
    # A directory that is gone was most likely this one, before it was moved.
    here = any(item == root or not item.is_dir() for item in directories)
    others = [item for item in directories if item != root and item.is_dir()]
    others += [
        directory
        for entry in registry.entries()
        if entry.name == project
        and entry.type == "compose"
        and entry.directory is not None
        and (directory := Path(entry.directory).resolve()) != root
        and directory.is_dir()
    ]
    # `sessions stop` removes the containers, so volumes are often all there is.
    held = here or bool(volumes & set(_labels(["volume", "ls"], project, "volume")))
    if others:
        return (Claim.SHARED if held else Claim.THEIRS), min(others)
    return (Claim.OURS if held else Claim.NONE), None


def _labels(listing: list[str], project: str, label: str) -> list[str]:
    """One label's values over what `docker LISTING` finds for a project."""
    try:
        result = subprocess.run(
            [
                "docker", *listing,
                "--filter", f"label={_LABEL}.project={project}",
                "--format", f'{{{{.Label "{_LABEL}.{label}"}}}}',
            ],
            check=False,
            capture_output=True,
            text=True,
        )  # fmt: skip
    except FileNotFoundError as exc:
        raise click.ClickException("docker is required and was not found") from exc
    if result.returncode != 0:
        raise click.ClickException(
            f"could not ask Docker what the project '{project}' holds:\n"
            f"{result.stderr.strip()}"
        )
    return [line for line in result.stdout.splitlines() if line]
