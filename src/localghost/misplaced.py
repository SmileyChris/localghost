"""An application that came up on a port other than the planned one.

Apart from `runner` so that a detached run's leader, which lasts as long as
the application, can have these from the start without loading the rest.
"""

from __future__ import annotations

from . import ports
from .feedback import COMMAND

# How long the planned port may stay empty while a dev server listens where it
# would have landed on its own, before it is relayed to.
RELAY_GRACE = 5.0

# Where an error sends a reader for the longer story.
DOCS = "https://smileychris.github.io/localghost"

DEFAULT_PORTS = {
    "django": 8000,
    "vite": 5173,
    "astro": 4321,
    "cakephp": 8765,
    "laravel": 8000,
    "php": 8080,
    "html": 8080,
}


def shown_address(found: ports.Listener) -> str:
    """Render a listener the way a reader expects to see it written."""
    host = f"[{found.host}]" if ":" in found.host else found.host
    return f"{host}:{found.port}"


def relay_target(run_type: str, opened: list[ports.Listener]) -> ports.Listener | None:
    """The one listener a relay may point the planned port at, if any.

    Only a Vite or Astro dev server that ignored its --port has a known place
    to land: its own default, walked upward past anything taken, the way
    localghost's own selection walks. A lone listener there is the
    application. Anywhere else, or beside other listeners, it could as easily
    be a helper the dev script started first, and relaying to that would
    serve the wrong thing at the URL.
    """
    if len(opened) != 1 or run_type not in ("vite", "astro"):
        return None
    only = opened[0]
    start = DEFAULT_PORTS[run_type]
    return only if start <= only.port < start + ports.WALK else None


def misplaced_message(run_type: str, port: int, opened: list[ports.Listener]) -> str:
    """Explain an application that came up on a port other than the planned one."""
    ordered = sorted(opened, key=lambda item: item.port)
    places = [shown_address(item) for item in ordered]
    where = (
        places[0] if len(places) == 1 else ", ".join(places[:-1]) + " and " + places[-1]
    )
    lines = [
        f"the application is listening on {where}, not on port {port} "
        "where the hub expects it",
    ]
    if run_type in ("vite", "astro"):
        lines.append(
            "  the dev script appears to drop the --port localghost passes; "
            f'forward "$@" to {run_type}, or name the command directly: '
            f"{COMMAND} run --port {port} -- <command> --port {port}"
        )
    else:
        lines.append(
            "  the command has to listen on the port it is given: include {port} "
            "in it, or pass --port to match where it already listens"
        )
    lines.append(
        f"  see {DOCS}/troubleshooting/#the-application-is-listening-on-another-port"
    )
    return "\n".join(lines)
