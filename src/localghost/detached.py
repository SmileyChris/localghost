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

_POLL = 0.5

# How long the application may listen elsewhere before the log says so. Well
# short of what stops a foreground run, as an early note does no harm.
_WRONG_PORT_NOTE = 10.0


def _target(port: int, isolated: bool) -> ports.Listener | None:
    if isolated:
        # pasta always takes host loopback, and hides its sockets from /proc.
        return ports.Listener("127.0.0.1", port)
    return ports.loopback_only(os.getpgrp(), port)


def main(argv: list[str]) -> int:
    port, isolated, run_type = int(argv[0]), argv[1] == "isolated", argv[2]
    command = argv[3:]
    child = subprocess.Popen(command)
    # The group signal is meant for the application; this only outlives it
    # long enough to report its status.
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda *_: None)
    settled = noted = False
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
            target = _target(port, isolated)
            if target is None:
                opened = ports.listeners(os.getpgrp())
                if any(item.port == port for item in opened):
                    # Bound. Asked again, in case that was only just now and on
                    # loopback; otherwise the hub can reach it as it is.
                    misplaced_since = None
                    settled = _target(port, isolated) is None
                    continue
                if not opened:
                    misplaced_since = None
                    continue
                now = time.monotonic()
                misplaced_since = misplaced_since or now
                waited = now - misplaced_since
                # Imported only now: this process lasts as long as the
                # application, and hardly ever needs any of it.
                from . import runner

                if waited >= runner.RELAY_GRACE:
                    target = runner.relay_target(run_type, opened)
                if target is None:
                    if waited >= _WRONG_PORT_NOTE and not noted:
                        noted = True
                        message = runner.misplaced_message(run_type, port, opened)
                        print(f"localghost: {message}", flush=True)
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
            where = f" to port {target.port}" if target.port != port else ""
            print(
                f"localghost: relaying {address}:{port}{where} "
                "so the hub can reach it.",
                flush=True,
            )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
