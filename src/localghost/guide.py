"""Offline reference for AI agents: short cards, and the full docs behind them."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import TYPE_CHECKING

import click

from .feedback import COMMAND

if TYPE_CHECKING:
    from importlib.resources.abc import Traversable

CARDS = "guide_cards"
# Links to the pages in the repository's `docs/`, which the package holds copies of.
DOCS = "docs"

# Each topic is `guide_cards/<topic>.md`; the overview lists them in this order.
TOPICS = {
    "run": "start an app, check it, read its logs, stop it",
    "save": "keep a project's setup in .localghost.toml",
    "compose": "route a Docker Compose project",
    "forward": "name a server something else started",
    "troubleshoot": "404, 502, 503, busy ports, rejected hosts",
}

# Each is `docs/<page>.md`, most useful first. The site's home page and its
# page for contributors are left out.
PAGES = (
    "running-host-apps",
    "saving-setup",
    "integrating-applications",
    "tailscale",
    "operations",
    "troubleshooting",
    "security",
    "architecture",
)


def packaged(folder: str) -> Traversable:
    import importlib.resources

    return importlib.resources.files("localghost") / folder


def render(card: str, *, command: str = COMMAND) -> str:
    """A card's text, showing localghost the way it was invoked."""
    text = (packaged(CARDS) / f"{card}.md").read_text(encoding="utf-8")
    listed = {**TOPICS, "docs": "the full docs, by section"}
    width = max(map(len, listed))
    topics = "\n".join(
        f"{{localghost}} guide {topic.ljust(width)}  # {summary}"
        for topic, summary in listed.items()
    )
    # Plain replacement: cards also show `{port}`, which `run` itself expands.
    return text.replace("{topics}", topics).replace("{localghost}", command)


def docs_index(*, command: str = COMMAND) -> str:
    """Every page of the docs, with the sections that can be read alone."""
    lines = [
        "# localghost docs",
        "",
        "The full docs for this version. Pages are long, so read one section:",
        "",
        f"    {command} guide docs PAGE [SECTION]",
        "",
        "A link in a page works too:",
        "",
        f"    {command} guide docs tailscale.md#vite",
    ]
    for page in PAGES:
        (_, _, title, _), *sections = _headings(_page(page))
        lines += ["", f"{page}: {title}"]
        lines += [
            f"{'  ' * (level - 1)}{anchor}" for _, level, _, anchor in sections
        ]
    return "\n".join(lines) + "\n"


def docs(page: str, section: str | None = None) -> str:
    """A page of the docs, or one section of it with what is nested in it."""
    page, _, linked = page.partition("#")
    page = page.removesuffix(".md")
    section = section or linked or None
    if page not in PAGES:
        raise click.ClickException(
            f"no docs page '{page}'; choose from {', '.join(PAGES)}"
        )
    text = _page(page)
    if section is None:
        return text
    headings = list(_headings(text))
    for position, (start, level, _, anchor) in enumerate(headings):
        if anchor == section.removeprefix("#"):
            end = next(
                (line for line, other, _, _ in headings[position + 1 :]
                 if other <= level),
                None,
            )  # fmt: skip
            return "\n".join(text.splitlines()[start:end]).rstrip() + "\n"
    raise click.ClickException(
        f"no section '{section}' in {page}; choose from "
        + ", ".join(anchor for _, _, _, anchor in headings[1:])
    )


def _page(page: str) -> str:
    text = (packaged(DOCS) / f"{page}.md").read_text(encoding="utf-8")
    # The name's two colours, which only the site can show.
    return re.sub(r'<span class="brand-accent">(.*?)</span>', r"\1", text)


def _headings(text: str) -> Iterator[tuple[int, int, str, str]]:
    """Each heading's line number, level, title, and anchor on the site."""
    fenced = False
    for number, line in enumerate(text.splitlines()):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and (found := re.match(r"(#+) (.+)", line)):
            title = found[2].strip()
            words = re.sub(r"[^\w\s-]", "", title).strip().lower()
            yield number, len(found[1]), title, re.sub(r"[-\s]+", "-", words)
