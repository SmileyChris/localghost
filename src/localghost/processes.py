"""Telling one process, and one boot of the machine, from another.

A pid alone names a process only while it lives: numbers are reused, most of
all across a reboot, where a recorded one may belong to any other program.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from functools import cache
from pathlib import Path


@cache
def boot_id() -> str:
    """An identifier for this boot, or "" where the system offers none."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return _output(["sysctl", "-n", "kern.bootsessionuuid"])


@cache
def boot_time() -> float:
    """When this boot began, as a Unix time, or 0.0 when unknown."""
    try:
        stat = Path("/proc/stat").read_text()
    except OSError:
        stat = _output(["sysctl", "-n", "kern.boottime"])
    found = re.search(r"^btime (\d+)|\bsec = (\d+)", stat, re.M)
    return float(found[1] or found[2]) if found else 0.0


def identity(pid: int) -> str:
    """What sets `pid` apart from any other process that ever has its number.

    Its start time, within this boot. "" when it can't be read, which says
    nothing either way.
    """
    if sys.platform.startswith("linux"):
        fields = _stat(pid)
        started = fields[19] if len(fields) > 19 else ""
    else:
        started = _output(["ps", "-o", "lstart=", "-p", str(pid)])
    return f"{boot_id()}:{started}" if started else ""


def exited(pid: int) -> bool:
    """Whether `pid` has ended and only its parent has yet to collect it.

    Until then it keeps its number and its start time. False when that can't
    be read, which says nothing either way.
    """
    if sys.platform.startswith("linux"):
        fields = _stat(pid)
        # One whose first thread has ended looks the same while others run on.
        return len(fields) > 17 and fields[0] in "ZX" and int(fields[17]) < 2
    return _output(["ps", "-o", "state=", "-p", str(pid)]).startswith("Z")


def _stat(pid: int) -> list[str]:
    """What Linux tells of `pid` after its name, or nothing if it can't be read."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
    except OSError:
        return []
    # The command name, in parentheses, may itself hold spaces and ")".
    return stat.rpartition(")")[2].split()


def started_after(pid: int, moment: float) -> bool:
    """Whether `pid` clearly began later than `moment`, a Unix time."""
    began = _began(pid)
    # Both ends are rounded, and the clock may have been set since.
    return began is not None and began > moment + 60


def _began(pid: int) -> float | None:
    """When `pid` started, as a Unix time."""
    started = identity(pid).removeprefix(f"{boot_id()}:")
    if not started:
        return None
    if sys.platform.startswith("linux"):
        boot = boot_time()
        return boot + int(started) / os.sysconf("SC_CLK_TCK") if boot else None
    try:
        moment = datetime.strptime(started, "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC).timestamp()


def _output(command: list[str]) -> str:
    # `ps` words a start time in the caller's own time zone and language, which
    # must not make one process look like two.
    environment = {**os.environ, "TZ": "UTC0", "LC_ALL": "C"}
    try:
        result = subprocess.run(
            command, check=False, capture_output=True, text=True, env=environment
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""
