"""`guide`: cards for AI agents that must keep matching the real CLI."""

import re
import shlex
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from localghost import guide
from localghost.cli import cli

CARDS = ("overview", *guide.TOPICS)


def _commands(text: str) -> list[str]:
    """Every localghost command a card shows, in a code block or inline."""
    fenced = re.findall(r"^```\w*\n(.*?)^```", text, re.M | re.S)
    lines = [line for block in fenced for line in block.splitlines()]
    prose = re.sub(r"^```\w*\n.*?^```", "", text, flags=re.M | re.S)
    lines += re.findall(r"`([^`]+)`", prose)
    return [line for line in lines if re.match(r"(uvx )?localghost( |$)", line.strip())]


def _problem(line: str) -> str | None:
    """Why the CLI would not recognise a command line, or None."""
    words = shlex.split(line, comments=True)
    words = words[words.index("localghost") + 1 :]
    if "--" in words:
        words = words[: words.index("--")]
    command: click.Command = cli
    while isinstance(command, click.Group) and words and words[0][0] != "-":
        found = command.commands.get(words.pop(0))
        if found is None:
            return "no such command"
        command = found
    known = {
        name
        for param in command.params
        if isinstance(param, click.Option)
        for name in (*param.opts, *param.secondary_opts)
    } | {"--help"}
    unknown = [word for word in words if word[0] == "-" and word not in known]
    return f"unknown options {unknown}" if unknown else None


@pytest.mark.parametrize("card", CARDS)
def test_cards_only_show_commands_the_cli_has(card: str) -> None:
    commands = _commands(guide.render(card, command="localghost"))

    assert commands
    assert {line: _problem(line) for line in commands if _problem(line)} == {}


@pytest.mark.parametrize("card", CARDS)
def test_cards_never_show_a_command_that_holds_the_shell(card: str) -> None:
    commands = _commands(guide.render(card, command="localghost"))

    holding = [
        line
        for line in commands
        if re.search(r"localghost (run|restart|forward)\b", line)
        and not re.search(r"--(detach|dry-run)\b", line)
    ]
    assert holding == []


def test_the_drift_check_notices_a_removed_command_or_flag() -> None:
    assert _problem("localghost summon-all blog")
    assert _problem("localghost sessions vanish blog")
    assert _problem("localghost run --framework django")
    assert _problem("localghost run --port 8000 -- ./server --anything") is None


@pytest.mark.parametrize("card", CARDS)
def test_cards_stay_short(card: str) -> None:
    limit = 2800 if card == "overview" else 3500

    assert len(guide.render(card, command="uvx localghost").encode()) <= limit


def test_every_card_file_is_a_listed_topic() -> None:
    files = {
        item.name.removesuffix(".md")
        for item in guide.packaged(guide.CARDS).iterdir()
        if item.name.endswith(".md")
    }

    assert files == set(CARDS)


def test_guide_prints_the_overview_with_every_topic_and_the_snippet() -> None:
    result = CliRunner().invoke(cli, ["guide"])

    assert result.exit_code == 0, result.output
    for topic, summary in guide.TOPICS.items():
        assert re.search(rf"guide {topic}\s+# {re.escape(summary)}", result.output)
    assert "AGENTS.md" in result.output
    assert "uvx localghost guide" in result.output


@pytest.mark.parametrize("topic", guide.TOPICS)
def test_guide_prints_a_topic(topic: str) -> None:
    result = CliRunner().invoke(cli, ["guide", topic])

    assert result.exit_code == 0, result.output
    assert result.output == guide.render(topic)


def test_an_unknown_topic_names_the_real_ones() -> None:
    result = CliRunner().invoke(cli, ["guide", "nope"])

    assert result.exit_code == 2
    assert all(topic in result.output for topic in guide.TOPICS)


def test_commands_match_how_localghost_was_invoked() -> None:
    text = guide.render("run", command="uvx localghost")

    assert "uvx localghost run --detach" in text
    assert "{localghost}" not in text
    assert "{port}" in text  # a literal placeholder of `run`, not ours


def test_help_points_agents_at_the_guide() -> None:
    result = CliRunner().invoke(cli, ["--help"])

    assert "AI agents" in result.output
    assert "localghost guide" in result.output


# --- the full docs


REPOSITORY_DOCS = Path(__file__).parent.parent / "docs"


def _guide(*arguments: str):
    return CliRunner().invoke(cli, ["guide", "docs", *arguments])


def test_the_package_holds_every_page_for_users() -> None:
    pages = {path.stem for path in REPOSITORY_DOCS.glob("*.md")}

    assert pages - {"index", "development"} == set(guide.PAGES)
    packaged = guide.packaged(guide.DOCS)
    for page in guide.PAGES:
        text = (packaged / f"{page}.md").read_text(encoding="utf-8")
        assert text == (REPOSITORY_DOCS / f"{page}.md").read_text(encoding="utf-8")


def test_docs_lists_pages_and_sections_briefly() -> None:
    result = _guide()

    assert result.exit_code == 0, result.output
    assert "integrating-applications: Integrating applications with" in result.output
    assert "\n    django\n" in result.output
    assert "<span" not in result.output
    assert len(result.output.encode()) < 5000


def test_docs_prints_a_section_with_what_is_nested_in_it() -> None:
    result = _guide("integrating-applications", "framework-configuration")

    assert result.output.startswith("## Framework configuration\n")
    assert "### Django" in result.output
    assert "LOCALGHOST_HOSTS" in result.output
    # The next section at its own level.
    assert "## Client addresses" not in result.output


def test_a_comment_in_a_code_block_is_not_a_heading() -> None:
    text = "# T\n\n## A\n\n```sh\n# not a heading\n```\n\nend\n"

    assert [title for _, _, title, _ in guide._headings(text)] == ["T", "A"]


def test_docs_prints_a_whole_page_and_follows_a_link() -> None:
    assert _guide("security").output.startswith("# localghost security and trust")
    assert _guide("tailscale.md#vite").output == _guide("tailscale", "vite").output


def test_docs_names_the_choices_for_a_wrong_page_or_section() -> None:
    page, section = _guide("nope"), _guide("tailscale", "nope")

    assert page.exit_code == section.exit_code == 1
    assert "troubleshooting" in page.output
    assert "vite" in section.output


def test_only_docs_takes_a_page() -> None:
    assert CliRunner().invoke(cli, ["guide", "run", "tailscale"]).exit_code == 2


def test_every_section_the_cards_and_pages_point_to_exists() -> None:
    cards = "".join(guide.render(card, command="localghost") for card in CARDS)
    wanted = re.findall(r"localghost guide docs ([a-z-]+)(?: ([a-z-]+))?", cards)
    assert wanted
    for page in guide.PAGES:
        text = guide.docs(page)
        links = re.findall(r"\]\(([a-z-]+\.md)?#([^)]+)\)", text)
        wanted += [(linked or page, anchor) for linked, anchor in links]
    for page, section in wanted:
        assert guide.docs(page, section or None)
