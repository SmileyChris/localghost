"""Keep a background process out of the terminal or agent that started it.

`start_new_session` detaches a process from its terminal, but not from its
systemd cgroup. A process started from a transient scope -- a terminal tab, an
SSH login, an agent's tool session -- dies with that scope when systemd stops
it, however thoroughly it detached. Launching through `systemd-run --scope`
puts it in a scope of its own: the command still runs as this process's direct
child (same pid, same process group), so everything that signals or reaps it
keeps working.
"""

from __future__ import annotations

import os
import re
import shutil
import uuid
from functools import cache

_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")


@cache
def _available() -> bool:
    """Is there a systemd user manager to ask for a scope?"""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return bool(
        runtime
        and shutil.which("systemd-run")
        # The socket `systemd-run --user` talks to; no manager, no socket.
        and os.path.exists(os.path.join(runtime, "systemd", "private"))
    )


def own_scope(command: list[str], name: str) -> list[str]:
    """`command` prefixed to run in its own transient user scope, if possible.

    Unchanged where systemd's user manager is not available, so a session there
    behaves as it always has.
    """
    if not _available():
        return command
    safe = _UNSAFE.sub("-", name).strip("-") or "app"
    unit = f"localghost-{safe}-{uuid.uuid4().hex[:8]}"
    return [
        "systemd-run", "--user", "--scope", "--quiet", "--collect",
        f"--unit={unit}", "--", *command,
    ]  # fmt: skip
