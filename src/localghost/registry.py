"""Filesystem registry of hostnames the hub has routed.

Ghost pages read this: the hub's fallback middleware serves a "project is
offline" page for any hostname remembered here. Entries persist until
`localghost sessions forget` removes them; stale entries only make the page report
an old date.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from .feedback import warning
from .paths import state_directory
from .records import checked, holding


@dataclass(frozen=True)
class RunFlags:
    """What `run` was explicitly told, so `restart` can tell it again.

    Only flags: what detection or a config file chose is worked out afresh,
    so editing the config still takes effect on the next restart.
    """

    type: str | None = None
    root: str | None = None
    port: int | None = None
    config: str | None = None
    isolate: bool = False
    command: tuple[str, ...] = ()


@dataclass(frozen=True)
class RegistryEntry:
    hostname: str
    name: str
    # None for a forward, which has no directory.
    directory: str | None
    type: str
    last_started: str
    # How the project last ran, so `restart` can bring it back the same way.
    detached: bool = False
    # Whether it last ran in its own network namespace, for the hub's page.
    isolated: bool = False
    flags: RunFlags = RunFlags()
    # A forward only: None, "waiting" or "stopped".
    forward_state: str | None = None

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def registry_dir() -> Path:
    return state_directory() / "registry"


def record(
    name: str,
    directory: Path,
    run_type: str,
    *,
    detached: bool | None = None,
    isolated: bool | None = None,
    flags: RunFlags | None = None,
) -> None:
    """Remember that `name.localhost` routes to a project in `directory`.

    `detached` and `isolated` are how it was started; `detached=None` (a save,
    not a run) keeps those as last recorded, and when it was last started.
    `flags` are always replaced: a save leaves none, as the config it wrote now
    holds them. Best-effort: a run must never fail because its ghost could not
    be written.
    """
    started = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
    try:
        with _locked(name):
            previous = next((item for item in entries() if item.name == name), None)
            if detached is None:
                detached = previous.detached if previous else False
                started = previous.last_started if previous else started
            if isolated is None:
                isolated = previous.isolated if previous else False
            entry = RegistryEntry(
                hostname=f"{name}.localhost",
                name=name,
                # `run -C app` gives a path that means nothing from another directory.
                directory=str(directory.resolve()),
                type=run_type,
                last_started=started,
                detached=detached,
                isolated=isolated,
                flags=flags or RunFlags(),
            )
            _write(entry)
    except OSError as exc:
        warning("Could not record project for ghost pages", [str(exc)])


def record_forward(name: str, port: int, *, detached: bool) -> None:
    """Remember that `name.localhost` forwards to `port`. Best-effort."""
    entry = RegistryEntry(
        hostname=f"{name}.localhost",
        name=name,
        directory=None,
        type="forward",
        last_started=datetime.now(UTC)
        .astimezone()
        .isoformat(timespec="seconds"),
        detached=detached,
        flags=RunFlags(port=port),
        forward_state=None,
    )
    try:
        with _locked(name):
            _write(entry)
    except OSError as exc:
        warning("Could not record forward for ghost pages", [str(exc)])


def set_forward_state(
    name: str, state: str | None, *, warn: bool = True
) -> OSError | None:
    """Mark a remembered forward waiting or stopped; ignore anything else.

    Best-effort: returns the error when the write failed, None otherwise.
    `warn=False` leaves saying so to the caller, so a long-lived leader can
    say it once rather than on every change.
    """
    entry = next((item for item in entries() if item.name == name), None)
    if entry is None or not is_forward(entry):
        return None
    try:
        _change(name, forward_state=state)
    except OSError as exc:
        if warn:
            warning("Could not update forward for ghost pages", [str(exc)])
        return exc
    return None


def is_forward(entry: RegistryEntry) -> bool:
    return entry.type == "forward"


def update(name: str, *, detached: bool) -> None:
    """Change how a remembered project is running, leaving the rest alone."""
    entry = next((item for item in entries() if item.name == name), None)
    if entry is None:
        return
    try:
        _change(name, detached=detached)
    except OSError as exc:
        warning("Could not update project for ghost pages", [str(exc)])


def restore(entry: RegistryEntry) -> None:
    """Re-write a previously read entry verbatim (undo for `forget`)."""
    try:
        with _locked(entry.name):
            _write(entry)
    except OSError as exc:
        warning("Could not restore project for ghost pages", [str(exc)])


@contextmanager
def _locked(name: str) -> Iterator[None]:
    """Hold an entry against every other writer, and against its removal."""
    path = registry_dir() / f"{name}.lock"
    with holding(path):
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


def _change(name: str, **changes: object) -> None:
    """Write only `changes` to an entry, or nothing once it is gone.

    A forward's leader and the terminal following it change the same entry. Each
    reads it again under its lock, or it would put back what the other changed.
    """
    with _locked(name):
        for entry in entries():
            if entry.name == name:
                _write(replace(entry, **changes))


def _write(entry: RegistryEntry) -> None:
    registry_dir().mkdir(parents=True, exist_ok=True)
    path = registry_dir() / f"{entry.name}.json"
    # A name of its own per writer: a forward's leader and the terminal
    # following it both write the same entry, and a shared temp file lets one
    # rename the other's half-written JSON into place.
    temporary = registry_dir() / f"{entry.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(
            json.dumps(asdict(entry), indent=2) + "\n", encoding="utf-8"
        )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_flags(payload: object) -> RunFlags:
    if not isinstance(payload, dict):
        return RunFlags()
    port = payload.get("port")
    return checked(
        RunFlags(
            type=payload.get("type"),
            root=payload.get("root"),
            # Of the right type it may still not be a port, and `True` is an int.
            port=port if type(port) is int and 1 <= port <= 65535 else None,
            config=payload.get("config"),
            isolate=payload.get("isolate") is True,
            command=tuple(payload.get("command") or ()),
        )
    )


def entries() -> list[RegistryEntry]:
    result = []
    try:
        paths = sorted(registry_dir().glob("*.json"))
    except OSError:
        return []
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            result.append(
                checked(
                    RegistryEntry(
                        hostname=payload["hostname"],
                        name=payload["name"],
                        directory=payload.get("directory"),
                        type=payload["type"],
                        # Listed last if it isn't a time, rather than not at all.
                        last_started=str(payload["last_started"]),
                        detached=payload.get("detached") is True,
                        isolated=payload.get("isolated") is True,
                        flags=_read_flags(payload.get("flags")),
                        forward_state=payload.get("forward_state"),
                    )
                )
            )
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return result


def forget(name: str) -> bool:
    if (
        not name
        or "/" in name
        or "\\" in name
        or Path(name).name != name
        or name in {".", ".."}
    ):
        return False
    path = registry_dir() / f"{name}.json"
    try:
        path.lstat()
        # Under its lock, or a writer that had just read it would put it back.
        with _locked(name):
            path.unlink()
    except FileNotFoundError:
        return False
    return True


def forget_all() -> int:
    removed = 0
    for entry in entries():
        if forget(entry.name):
            removed += 1
    return removed
