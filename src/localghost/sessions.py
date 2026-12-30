"""Filesystem-backed metadata for running Localghost applications.

`run --detach` records the application's process group. A foreground run
records the process that owns it, localghost or its supervisor, so other
terminals can see and stop it; `socket` marks a supervised one, which `detached`
then says whether a terminal is attached to.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, fields
from pathlib import Path
from typing import BinaryIO

import click

from . import processes, registry
from .compose import TAILNET_LABEL
from .feedback import COMMAND, info, warning
from .paths import state_directory
from .records import checked, holding

_STOP_GRACE_SECONDS = 10
_KILL_SECONDS = 5

# The route a forward's leader records as it exits because it was asked to
# stop, which is how a following terminal tells a stop from a crash.
STOPPED_ROUTE = "stopped"

# What `compose_state` calls a project with a routed service down.
PARTLY = "partly running"


@dataclass
class Session:
    id: str
    mode: str
    name: str
    port: int
    # None for a forward, which has no directory.
    cwd: str | None
    pid: int | None
    log: str
    project: str | None = None
    bridge_project: str | None = None
    command: tuple[str, ...] = ()
    bridge_yaml: str = ""
    detached: bool = True
    # Ran in its own network namespace, so `port` is only the host side.
    isolated: bool = False
    # Where a supervised run's terminal connects; empty for any other.
    socket: str = ""
    # A forward's routing state: "", "up", "up: <dir>", "waiting: <why>" or
    # "failing: <why>"; STOPPED_ROUTE once its leader was asked to stop. Last,
    # so older records without it still load.
    route: str = ""
    # The process `pid` was, so that another given its number isn't taken for it.
    identity: str = ""
    # The boot this was last known to run in, and the one in which localghost
    # first noticed it was down. Together they say what a reboot took with it.
    boot: str = ""
    noticed: str = ""
    # The services of a Compose project that the hub routes to, so that one
    # whose container has been removed is still known to be missing.
    routed: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return self.__dict__.copy()


def state_dir() -> Path:
    return state_directory() / "sessions"


def _path(session_id: str) -> Path:
    return state_dir() / f"{session_id}.json"


def _lock_path(session_id: str) -> Path:
    return state_dir() / f"{session_id}.lock"


def save(session: Session) -> None:
    """Write a whole record; changes to an existing one go through `update`."""
    _write(session.id, session.as_dict())


def _write(session_id: str, payload: dict[str, object]) -> None:
    state_dir().mkdir(parents=True, exist_ok=True)
    # A name of its own per writer, so two writers never share a temp file.
    temporary = state_dir() / f"{session_id}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        temporary.replace(_path(session_id))
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _locked(session_id: str) -> Iterator[None]:
    """Hold a record against every other writer, and against its removal."""
    with holding(_lock_path(session_id)):
        yield


@contextmanager
def launching(name: str) -> Iterator[None]:
    """Hold `name` from checking that it is free to recording what took it."""
    with _launch_lock(name):
        _launching.add(name)
        try:
            yield
        finally:
            _launching.discard(name)


# The names this process holds, whose bridges are its own to take down.
_launching: set[str] = set()


@contextmanager
def _launch_lock(name: str, *, wait: bool = True) -> Iterator[None]:
    path = state_dir() / f"{name}.launch"
    with holding(path, wait=wait):
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


_FIELDS = frozenset(item.name for item in fields(Session)) - {"id"}


def _load(path: Path) -> Session:
    return _session(json.loads(path.read_text(encoding="utf-8")))


def _session(payload: dict[str, object]) -> Session:
    # A later version may have added fields; the rest of its record still holds.
    return checked(Session(**{key: payload[key] for key in payload if key in _KNOWN}))


_KNOWN = _FIELDS | {"id"}


def update(session_id: str, **changes: object) -> Session | None:
    """Change only `changes` in a record, or do nothing once it is gone.

    The CLI and a forward's leader both change the same record: one its pid,
    the other its route. Each re-reads under the record's lock and writes
    back only its own fields, so neither loses the other's, nor those of a
    later version.
    """
    if changes.get("pid"):
        changes.setdefault("identity", processes.identity(int(str(changes["pid"]))))
    unknown = set(changes) - _FIELDS
    if unknown:
        raise TypeError(f"not session fields: {', '.join(sorted(unknown))}")
    with _locked(session_id):
        try:
            payload = json.loads(_path(session_id).read_text(encoding="utf-8"))
            session = _session({**payload, **changes})
        except (OSError, ValueError, TypeError):
            if not _path(session_id).exists():
                _lock_path(session_id).unlink(missing_ok=True)
            return None
        _write(session_id, {**payload, **changes})
        return session


def sessions() -> list[Session]:
    result = []
    unreadable = []
    for path in sorted(state_dir().glob("*.json")):
        try:
            result.append(_load(path))
        except (OSError, ValueError, TypeError) as exc:
            # Dropping the record silently would hide a still-running
            # application from `sessions list`, `stop`, and `clean`.
            unreadable.append(f"{path.name}: {exc}")
    if unreadable:
        warning("Unreadable session records", unreadable)
    return result


def create(
    *,
    mode: str,
    name: str,
    port: int,
    cwd: Path | None,
    command: tuple[str, ...],
    log: Path | None,
    pid: int | None,
    project: str | None = None,
    bridge_project: str | None = None,
    bridge_yaml: str = "",
    detached: bool = True,
    isolated: bool = False,
    socket: str = "",
    route: str = "",
    routed: tuple[str, ...] = (),
) -> Session:
    session = Session(
        uuid.uuid4().hex[:8],
        mode,
        name,
        port,
        str(cwd) if cwd is not None else None,
        pid,
        str(log) if log else "",
        project,
        bridge_project,
        command,
        bridge_yaml,
        detached,
        isolated,
        socket,
        route,
        processes.identity(pid) if pid else "",
        processes.boot_id(),
        routed=routed,
    )
    save(session)
    return session


def set_route(
    session_id: str,
    route: str,
    *,
    bridge_project: str | None,
    bridge_yaml: str,
) -> None:
    """Record a forward's route and bridge in one atomic save."""
    update(
        session_id, route=route, bridge_project=bridge_project, bridge_yaml=bridge_yaml
    )


@dataclass(frozen=True)
class _Container:
    """One of a Compose project's services, as Docker has it."""

    state: str
    routed: bool
    service: str
    project: str


# What Docker said about every project, or nothing yet, within `docker_asked_once`.
_said: ContextVar[list[list[_Container] | None] | None] = ContextVar(
    "_said", default=None
)


@contextmanager
def docker_asked_once() -> Iterator[None]:
    """Answer for every Compose project from one question to Docker.

    For a command that goes through all of them, when each one takes as long as all.
    Docker is asked at the first need, so that a project on record by then is in it.
    """
    outer = _said.set([])
    try:
        yield
    finally:
        _said.reset(outer)


def _containers(project: str) -> list[_Container] | None:
    """A Compose project's containers, up or not; None if Docker can't say.

    Without those of `docker compose run`, which aren't the application.
    """
    said = _said.get()
    if said is None:
        return _ask_for_containers(f"={project}")
    if not said:
        said.append(_ask_for_containers())
    found = said[0]
    if found is None:
        return None
    return [item for item in found if item.project == project]


def _ask_for_containers(project: str = "") -> list[_Container] | None:
    try:
        result = subprocess.run(
            [
                "docker", "ps", "--all",
                "--filter", f"label=com.docker.compose.project{project}",
                "--format",
                '{{.State}}\t{{.Label "traefik.enable"}}'
                '\t{{.Label "com.docker.compose.oneoff"}}'
                '\t{{.Label "com.docker.compose.service"}}'
                '\t{{.Label "com.docker.compose.project"}}',
            ],
            check=False,
            capture_output=True,
            text=True,
        )  # fmt: skip
    except OSError:
        return None
    if result.returncode:
        return None
    rows = [line.split("\t") for line in result.stdout.splitlines()]
    return [
        _Container(row[0], row[1] == "true", row[3], row[4])
        for row in rows
        if len(row) == 5 and row[2] != "True"
    ]


def alive(session: Session) -> bool:
    if session.mode == "compose" and session.project:
        # Without a folder that can be entered there is nothing to run it from, and it
        # counts as stopped whatever is left of it; `state` tells those apart.
        return os.path.isdir(f"{session.cwd or '.'}/.") and any(
            item.state in ("running", "paused", "restarting")
            for item in _containers(session.project) or []
        )
    if not session.pid:
        return False
    try:
        os.kill(session.pid, 0)
    except OSError:
        return False
    if processes.exited(session.pid):
        # Left uncollected, as by a terminal that is stuck writing.
        return False
    if not session.identity:
        # An older record. Its number can't have lasted from before this boot,
        # and its process was there before the record was.
        written = recorded_at(session)
        return written >= processes.boot_time() and not processes.started_after(
            session.pid, written
        )
    found = processes.identity(session.pid)
    return not found or found == session.identity


def _signallable(session: Session) -> bool:
    """Whether the recorded process is certainly still the application.

    `alive` gives one that can't be identified the benefit of the doubt. That
    is no reason to kill it. Nor is a damaged record's 1 or -1 a process: a
    signal to those would reach every one that this user has.
    """
    pid = session.pid or 0
    return (
        pid > 1
        and alive(session)
        and (not session.identity or processes.identity(pid) == session.identity)
    )


# How long a record waits for its forward's leader to claim it.
STARTING_GRACE = 5.0


def is_starting(session: Session) -> bool:
    """A forward recorded a moment ago, whose leader has yet to claim it."""
    return (
        session.mode == "forward"
        and session.pid is None
        and time.time() - recorded_at(session) < STARTING_GRACE
    )


def compose_state(project: str, routed: Iterable[str] = ()) -> str | None:
    """ "running", "partly running" or "stopped"; None if Docker can't say.

    Partly: something is up, but not everything the hub routes to. A restart
    policy on only some services leaves a project that way after a reboot.
    `routed` names services that ought to be among them, container or not.
    """
    found = _containers(project)
    if found is None:
        return None
    up = {item.service for item in found if item.state == "running"}
    if not up:
        return "stopped"
    down = any(item.state != "running" and item.routed for item in found)
    return PARTLY if down or not up.issuperset(routed) else "running"


def on_tailnet(session: Session) -> bool:
    """Whether a running session's own labels let the tailnet reach it."""
    if session.mode != "compose":
        return f"{TAILNET_LABEL}=false" not in session.bridge_yaml
    return any(item.up for item in shared_containers(str(session.project)))


@dataclass(frozen=True)
class Shared:
    """A container whose labels let the tailnet reach it while it runs."""

    name: str
    service: str
    # Or about to be again: Docker may be restarting it.
    up: bool
    # Made by `docker compose run`, which `up` neither starts nor replaces.
    one_off: bool = False
    # The project folder it was made from.
    folder: str = ""


def shared_containers(project: str) -> list[Shared]:
    """A project's containers, up or not, that are labelled to be shared.

    Fails if Docker can't say, which is no reason to think there are none.
    """
    listed = _docker(
        project,
        "ps", "--all", "--quiet",
        "--filter", f"label=com.docker.compose.project={project}",
        "--filter", "label=traefik.enable=true",
    ).split()  # fmt: skip
    if not listed:
        return []
    found = []
    # Inspected, as only that tells an empty label from none at all.
    for container in json.loads(_docker(project, "inspect", *listed)):
        labels = container["Config"]["Labels"] or {}
        # Read as the hub's provider does; without the label it is shared.
        if labels.get(TAILNET_LABEL, "true").strip().lower() in ("true", "1"):
            compose = "com.docker.compose"
            found.append(
                Shared(
                    container["Name"].removeprefix("/"),
                    labels.get(f"{compose}.service", ""),
                    container["State"]["Status"] not in ("created", "exited", "dead"),
                    labels.get(f"{compose}.oneoff") == "True",
                    labels.get(f"{compose}.project.working_dir", ""),
                )
            )
    return found


def _docker(project: str, *arguments: str) -> str:
    result = subprocess.run(
        ["docker", *arguments], check=False, capture_output=True, text=True
    )
    if result.returncode:
        raise click.ClickException(
            f"Docker could not say which containers of {project} are shared: "
            f"{(result.stderr or '').strip()}"
        )
    return result.stdout


def state(session: Session) -> str | None:
    """`compose_state` for any session."""
    if session.mode == "compose" and session.project and session.detached:
        return compose_state(session.project, session.routed)
    return "running" if alive(session) else "stopped"


def restorable() -> list[Session]:
    """What was running in the background when the machine last went down.

    Not what had already been seen to stop by then, nor what an earlier reboot
    took and nobody brought back before this one.
    """
    boot = processes.boot_id()
    records = sorted(sessions(), key=recorded_at)
    found = {
        item.name: item
        for item in records
        if boot
        and item.detached
        and item.boot not in ("", boot)
        and item.noticed in ("", boot)
        # A forward that never got as far as running.
        and (item.mode != "forward" or item.pid)
    }
    if not found:
        return []
    running = {
        item.name for item in records if item.name in found and state(item) == "running"
    }
    return [found[name] for name in sorted(found) if name not in running]


def keep_restorable(lost: Session) -> None:
    """Leave `lost` to be brought back later, after an attempt that failed.

    The attempt may have replaced its record with one of its own, which is
    then the one whose log says what went wrong.
    """
    latest = find(lost.name, by_id=False)
    if latest is None:
        save(lost)
    elif state(latest) != "running":
        update(latest.id, boot=lost.boot, noticed=processes.boot_id())


def live(name: str) -> Session | None:
    """The running session serving `name`; a hostname is only served once."""
    return next(
        (item for item in sessions() if item.name == name and alive(item)), None
    )


def find(target: str, *, by_id: bool = True) -> Session | None:
    """Resolve an exact session ID, else a project name.

    A name resolves to its running session, else its most recent record. One
    project's name can be another's session ID, so a caller that already has a
    name says so with `by_id=False`.
    """
    records = sessions()
    exact = next((item for item in records if by_id and item.id == target), None)
    if exact is not None:
        return exact
    named = [item for item in records if item.name == target]
    running = next((item for item in named if alive(item)), None)
    if running is not None or not named:
        return running
    return max(named, key=recorded_at)


def recorded_at(session: Session) -> float:
    try:
        return _path(session.id).stat().st_mtime
    except OSError:
        return 0.0


def discard(session: Session) -> None:
    """Drop a record whose application has already shut itself down."""
    discard_by_id(session.id)


def read(session_id: str) -> Session | None:
    """The record for `session_id` as now saved, or None once it is gone."""
    try:
        return _load(_path(session_id))
    except (OSError, ValueError, TypeError):
        return None


def open_log(session: Session) -> BinaryIO:
    try:
        return Path(session.log).open("rb")
    except OSError as exc:
        raise click.ClickException(
            f"could not read the log of {session.name}: {exc}"
        ) from exc


def mark_detached(session_id: str, detached: bool) -> None:
    """Note whether a terminal is attached; a stopped record stays gone.

    Best-effort: leaving a run must not end it because this went unsaid.
    """
    with suppress(OSError):
        update(session_id, detached=detached)


def mark_ended(session_id: str, *, terminated: bool = False) -> None:
    """Keep a finished run's record, with its log, once its route has gone.

    `terminated`: it was told to stop, as a machine going down does, so it may be
    one to restore. One that ended by itself is not.
    """
    update(
        session_id,
        pid=None,
        bridge_project=None,
        bridge_yaml="",
        socket="",
        detached=True,
        noticed="" if terminated else processes.boot_id(),
    )


def _remove(session: Session) -> None:
    # A supervisor that was killed outright left its socket behind.
    if session.socket:
        Path(session.socket).unlink(missing_ok=True)
    discard_by_id(session.id)


def discard_by_id(session_id: str) -> None:
    # Under its lock, or a writer that had just read the record would put it back.
    with _locked(session_id):
        _path(session_id).unlink(missing_ok=True)
        _lock_path(session_id).unlink(missing_ok=True)


def socket_path_for(name: str) -> str:
    """A path for a supervisor's socket, kept short for the 104-byte limit.

    An explicit state directory wins, so an isolated test never shares a
    directory with the real sessions.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and not os.environ.get("LOCALGHOST_STATE_DIR"):
        directory = Path(runtime) / "localghost"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        directory = state_dir()
        directory.mkdir(parents=True, exist_ok=True)
    return str(directory / f"{name[:32]}-{uuid.uuid4().hex[:8]}.sock")


def _wait_for_exit(session: Session, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while alive(session) and time.monotonic() < deadline:
        time.sleep(0.05)


def _holds_group(session: Session) -> bool:
    """Whether the record of a run holds its application's process group.

    That of a `run --detach` does. Any other holds the process that owns the
    application, which tears it and its bridge down on SIGTERM.
    """
    return session.detached and not session.socket


def _signal(session: Session, signum: int) -> None:
    grouped = session.mode == "host" and _holds_group(session)
    kill = os.killpg if grouped else os.kill
    with suppress(ProcessLookupError, PermissionError):
        kill(session.pid, signum)


def force_quit(session: Session) -> None:
    """Kill what a session's record holds, which `stop` may be waiting for."""
    if _signallable(session):
        _signal(session, signal.SIGKILL)


def stop(session: Session) -> None:
    # In this order, as it may end in between: then it is gone, not in doubt.
    if session.mode != "compose" and not _signallable(session) and alive(session):
        raise click.ClickException(
            f"can't tell whether process {session.pid} is still {session.name}, "
            "so it was left alone"
        )
    if session.mode == "host" and session.pid and alive(session):
        # Only an application that ignores the signal waits out the grace
        # period; the rest return when it exits.
        _signal(session, signal.SIGTERM)
        _wait_for_exit(session, _STOP_GRACE_SECONDS)
        if not _holds_group(session) and _signallable(session):
            # Killing the owner would leave the application running. Asked again,
            # it kills the application and takes the bridge down itself.
            _signal(session, signal.SIGTERM)
            _wait_for_exit(session, _STOP_GRACE_SECONDS)
        force_quit(session)
        # Even a killed process takes a moment to go.
        _wait_for_exit(session, _KILL_SECONDS)
        if alive(session):
            # Removing the record here would orphan the process: nothing else
            # remembers its pid, bridge, or log.
            raise click.ClickException(
                f"session {session.id} did not stop; process {session.pid} "
                "is still running"
            )
    elif session.mode == "forward" and session.pid and alive(session):
        # The record holds localghost's own leader, never the target server,
        # so signal that one process and nothing else: no process group. The
        # leader closes its relay and bridge on SIGTERM.
        _signal(session, signal.SIGTERM)
        _wait_for_exit(session, _STOP_GRACE_SECONDS)
        force_quit(session)
        _wait_for_exit(session, _KILL_SECONDS)
        if alive(session):
            raise click.ClickException(
                f"session {session.id} did not stop; process {session.pid} "
                "is still running"
            )
    elif session.mode == "compose" and session.project:
        # Its containers carry all `down` needs, should its folder have gone.
        folder = session.cwd if os.path.isdir(session.cwd or "") else "/"
        try:
            down = subprocess.run(
                ["docker", "compose", "--project-name", session.project, "down"],
                cwd=folder,
                check=False,
            )
        except FileNotFoundError as exc:
            raise click.ClickException("docker is required") from exc
        if down.returncode:
            # Without its record nothing could stop what is still running.
            raise click.ClickException(
                f"Docker could not stop {session.name}, so its session is kept"
            )
    if session.mode == "forward":
        # A leader notes its bridge once it is up, and takes it off record when it
        # lowers it on the way out; only one that could not needs that done here.
        session = read(session.id) or session
        if live(session.name) is None:
            # The leader normally does this itself; a crashed or killed one cannot.
            registry.set_forward_state(session.name, "stopped")
    problem = _stop_bridge(session) if session.bridge_project else None
    if problem is None:
        _remove(session)
        return
    if session.socket:
        Path(session.socket).unlink(missing_ok=True)
    # Kept, so that the next command can try the bridge again.
    update(
        session.id,
        pid=None,
        socket="",
        detached=True,
        noticed=processes.boot_id(),
    )
    raise click.ClickException(
        f"{session.name} has stopped, but its route could not be removed, which "
        f"the next command will try again: {problem}"
    )


def clean(name: str | None = None) -> int:
    """Remove stopped records, every name's or just `name`'s."""
    removed = 0
    for session in sessions():
        if name is not None and session.name != name:
            continue
        # Not one Docker can't say is stopped, nor one that is only starting.
        if state(session) != "stopped" or is_starting(session):
            continue
        if _stop_bridge(session) is None:
            _remove(session)
            removed += 1
    return removed


def reap(starting: str | None = None) -> int:
    """Take down bridges left behind by sessions whose application exited.

    A detached application that crashes, or every one after a reboot, leaves
    its bridge running. The bridge's healthcheck already takes its route off
    the hub, so the ghost page shows; this removes the container. The record
    stays so its log can still be read.

    The first time after a reboot, this also says what it took down, except
    `starting`, which is on its way back already.

    Best-effort: a command that only looks must not fail for want of this.
    """
    try:
        with docker_asked_once():
            return _reap(starting)
    except OSError as exc:
        warning("Could not update session records", [str(exc)])
        return 0


def _reap(starting: str | None) -> int:
    from concurrent.futures import ThreadPoolExecutor

    _note_reboot(starting)
    # ponytail: runs only when the CLI is used, so the record keeps saying
    # running and the idle bridge stays until then. A bridge made before the
    # healthcheck existed also keeps its route up, answering 502.
    # Supervising the detached process would close that if it matters.
    dead = [item for item in sessions() if not alive(item) and not is_starting(item)]
    _mark_dead_forwards_stopped(dead)
    by_name: dict[str, list[Session]] = {}
    for item in dead:
        if item.bridge_project and not _bridge_reused(item):
            by_name.setdefault(item.name, []).append(item)

    def take_down(named: list[Session]) -> list[Session]:
        # One Docker would not remove keeps its details, for the next try.
        return [item for item in named if _stop_bridge(item) is None]

    # Names come down together, but one name's bridges take turns to hold it.
    with ThreadPoolExecutor() as pool:
        stale = sum(pool.map(take_down, by_name.values()), [])
    if not stale:
        return 0
    # `sessions stop` and `restart` remove their own bridges, so whatever is
    # left ended some other way: a crash, an exit, or a kill. A reboot has been
    # reported already.
    boot = processes.boot_id()
    names = sorted({item.name for item in stale if item.boot in ("", boot)})
    if names:
        routes, are = ("route", "is") if len(names) == 1 else ("routes", "are")
        listed = _listed(names, most=len(names))
        info(
            f"Removed {routes} for {listed}, which {are} no longer running.",
            err=True,
        )
    for session in stale:
        update(session.id, bridge_project=None, bridge_yaml="")
        if session.mode == "forward":
            registry.set_forward_state(session.name, "stopped")
    if not names:
        pass
    elif len(names) == 1:
        info(f"Its log is kept: {COMMAND} sessions logs {names[0]}", err=True)
    else:
        info(f"Their logs are kept: {COMMAND} sessions logs NAME", err=True)
    return len(stale)


def _note_reboot(starting: str | None) -> None:
    """Bring each record up to date with this boot; say once what one ended."""
    boot = processes.boot_id()
    if not boot:
        return
    ended = []
    for item in sessions():
        now = state(item)
        if now == "running":
            changes: dict[str, object] = {}
            if item.boot != boot:
                changes["boot"] = boot
            if item.noticed:
                changes["noticed"] = ""
            if item.pid and not item.identity:
                changes["identity"] = processes.identity(item.pid)
            if changes:
                update(item.id, **changes)
        elif item.noticed or now is None:
            continue
        elif item.boot != boot:
            update(item.id, noticed=boot)
            ended.append(item.id)
        elif now == "stopped" and (item.pid or item.mode != "forward"):
            # A forward without a pid is only just being started.
            update(item.id, noticed=boot)
    names = [
        item.name for item in restorable() if item.id in ended and item.name != starting
    ]
    if names:
        were = "was" if len(names) == 1 else "were"
        them = "it" if len(names) == 1 else "them"
        info(
            f"{_listed(names)} {were} running before this machine restarted. "
            f"Bring {them} back with: {COMMAND} sessions restore",
            err=True,
        )


def _listed(names: list[str], most: int = 4) -> str:
    if len(names) > most:
        names = [*names[: most - 1], f"{len(names) - most + 1} more"]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _mark_dead_forwards_stopped(dead: list[Session]) -> None:
    """Mark a dead forward with no bridge stopped; its route is already down.

    Quiet: there is nothing to take down, so there is nothing to announce. A
    forward with a bridge is marked once that bridge is down, in `reap`.
    """
    names = {
        item.name for item in dead if item.mode == "forward" and not item.bridge_project
    }
    names -= {item.name for item in sessions() if alive(item)}
    if not names:
        return
    for entry in registry.entries():
        if entry.name in names and entry.forward_state != "stopped":
            registry.set_forward_state(entry.name, "stopped")


def _bridge_reused(session: Session) -> bool:
    """Whether a later run of the same name now routes through this bridge."""
    return any(
        # A forward's is always named alike, and up before it is on record.
        (
            item.bridge_project == session.bridge_project
            or item.name == session.name
            and item.mode == session.mode == "forward"
        )
        and item.id != session.id
        and alive(item)
        for item in sessions()
    )


def _stop_bridge(session: Session) -> str | None:
    """Take a session's bridge down, if it has one; what went wrong, if it did.

    A run being started has its bridge up before its record is written, so this
    keeps off a name while another command starts it. It never waits: two
    commands could each be starting what the other is clearing away.
    """
    if not session.bridge_project:
        return None
    if session.name in _launching:
        return _take_bridge_down(session)
    try:
        with _launch_lock(session.name, wait=False):
            return _take_bridge_down(session)
    except BlockingIOError:
        return f"{session.name} is being started by another command"


def _take_bridge_down(session: Session) -> str | None:
    if _bridge_reused(session):
        return None
    command = [
        "docker",
        "compose",
        "--project-name",
        session.bridge_project,
        "--file",
        "-",
        "down",
        "--remove-orphans",
    ]
    try:
        result = subprocess.run(
            command,
            input=session.bridge_yaml,
            text=True,
            check=False,
            capture_output=True,
            # Ctrl+C is not for Docker, which would leave the bridge half removed.
            start_new_session=True,
        )
    except OSError as exc:
        return str(exc)
    if result.returncode == 0:
        return None
    return (result.stderr or "").strip() or f"docker exited with {result.returncode}"
