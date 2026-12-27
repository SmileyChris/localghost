"""Short offline reference cards that teach an AI agent to use localghost."""

from __future__ import annotations

import importlib.resources as resources

from .feedback import COMMAND

CARDS = resources.files("localghost") / "guide_cards"

# Each topic is `guide_cards/<topic>.md`; the overview lists them in this order.
TOPICS = {
    "run": "start an app, check it, read its logs, stop it",
    "save": "keep a project's setup in .localghost.toml",
    "compose": "route a Docker Compose project",
    "forward": "name a server something else started",
    "troubleshoot": "404, 502, 503, busy ports, rejected hosts",
}


def render(card: str, *, command: str = COMMAND) -> str:
    """A card's text, showing localghost the way it was invoked."""
    text = (CARDS / f"{card}.md").read_text(encoding="utf-8")
    width = max(map(len, TOPICS))
    topics = "\n".join(
        f"{{localghost}} guide {topic.ljust(width)}  # {summary}"
        for topic, summary in TOPICS.items()
    )
    # Plain replacement: cards also show `{port}`, which `run` itself expands.
    return text.replace("{topics}", topics).replace("{localghost}", command)
