"""Process-group leader for a detached host run.

A foreground run relays a loopback-bound application from the Docker gateway
for as long as it lasts. A detached run leaves no localghost process behind to
do that, so the hub could never reach such an application. Where a relay is
possible, and so needed, this stays behind in the application's process group
instead: it starts the command, raises the
same relay once the application binds loopback, and exits with the command's
status. `sessions stop` signals the whole group, which reaches the application
directly.

It also notes in the log when the application comes up on another port. A
foreground run stops then, to put the explanation in front of somebody; here
nobody is watching, and an application still starting may yet recover.

Usage: python -m localghost.detached PORT {shared,isolated} TYPE COMMAND...
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time

from . import forwarder, ports
from .misplaced import misplaced_message

_POLL = 0.5

# How long the application may listen elsewhere before the log says so. Well
# short of what stops a foreground run, as an early note does no harm.
_WRONG_PORT_NOTE = 10.0


def main(argv: list[str]) -> int:
    port, isolated, run_type = int(argv[0]), argv[1] == "isolated", argv[2]
    command = argv[3:]
    try:
        child = subprocess.Popen(command)
    except OSError as exc:
        print(f"localghost: cannot start the application: {exc}", flush=True)
        return 1
    # The group signal is meant for the application; this only outlives it
    # long enough to report its status.
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda *_: None)
    # Not before, as the application comes first.
    forwarder.prepare()
    settled = noted = False
    reachable = 0
    misplaced_since: float | None = None
    with contextlib.ExitStack() as relays:
        while True:
            try:
                code = child.wait(timeout=_POLL)
                return 128 - code if code < 0 else code
            except subprocess.TimeoutExpired:
                pass
            if settled:
                continue
            # pasta always takes host loopback, and hides its sockets from /proc.
            opened = (
                [ports.Listener("127.0.0.1", port)]
                if isolated
                else ports.listeners(os.getpgrp())
            )
            target = ports.loopback_among(opened, port)
            if target is None and any(item.port == port for item in opened):
                # The hub can reach it as it is. Seen twice, in case a tool was
                # only testing that the port is free for an application that
                # then binds loopback.
                misplaced_since = None
                reachable += 1
                settled = reachable > 1
                if settled and noted:
                    print(
                        f"localghost: now listening on port {port} as expected.",
                        flush=True,
                    )
                continue
            reachable = 0
            if target is None:
                if not opened:
                    misplaced_since = None
                    continue
                now = time.monotonic()
                misplaced_since = misplaced_since or now
                if (
                    now - misplaced_since >= _WRONG_PORT_NOTE
                    and not noted
                    # A server that left this process group is still there.
                    and not ports.listeners_on(port)
                ):
                    # Only said, never relayed to as a foreground run may: a
                    # helper that came up first would be served for good, with
                    # nobody watching.
                    noted = True
                    message = misplaced_message(run_type, port, opened)
                    print(f"localghost: so far, {message}", flush=True)
                continue
            settled = True
            address = forwarder.gateway()
            try:
                if address is None:
                    raise OSError("no Docker gateway address")
                relays.enter_context(
                    forwarder.forwarding(target, bind=address, port=port)
                )
            except OSError as exc:
                print(f"localghost: cannot relay to {target.port}: {exc}", flush=True)
                continue
            print(
                f"localghost: relaying {address}:{port} so the hub can reach it.",
                flush=True,
            )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
