import contextlib
import io
import os
import pty
import select
import sys
from pathlib import Path

import pytest

from localghost import feedback


class Console:
    def __init__(self):
        self.items = []

    def print(self, item="", **kwargs):
        self.items.append(item)


def test_plain_feedback_is_stable(monkeypatch):
    standard = Console()
    errors = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: False)
    monkeypatch.setattr(feedback, "_console", lambda err: errors if err else standard)

    feedback.info("Starting")
    feedback.success("Done")
    feedback.warning("Settings", ["First", "Second"])
    feedback.run_plan(
        name="demo",
        type="vite",
        command=("npm", "run", "dev"),
        port=5173,
        url="http://demo.localhost",
        dry_run=True,
    )

    assert standard.items == ["Starting", "Done"]
    assert errors.items[0:2] == [
        "Warning: Settings: First",
        "Warning: Settings: Second",
    ]
    assert errors.items[2].startswith("Dry run: demo (vite)\n")
    assert "Command: npm run dev" in errors.items[2]


def test_rich_feedback_uses_compact_components(monkeypatch):
    console = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: True)
    monkeypatch.setattr(feedback, "_console", lambda err: console)

    feedback.info("Starting")
    feedback.warning("Settings", ["Missing host"])
    feedback.run_plan(
        name="demo",
        type="django",
        command=("python", "manage.py", "runserver"),
        port=8000,
        url="http://demo.localhost",
        dry_run=False,
    )
    feedback.action("Try", "localghost run", " in a project")
    feedback.details([("Key", "Value")], title="Status")
    feedback.choices("Pick", [("web", "port 8000", True)])

    # Warnings and the run plan print a heading line above their rows, with
    # no frame; every row is its own soft-wrapped line.
    assert len(console.items) == 12


def test_next_actions_highlight_each_runnable_command(monkeypatch):
    console = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: True)
    monkeypatch.setattr(feedback, "_console", lambda err: console)

    feedback.next_actions(https_enabled=True)

    route_hint = console.items[1]
    assert route_hint.plain == (
        "Save a setup: localghost save, or localghost run to run a local app."
    )
    assert [
        (route_hint.plain[span.start : span.end], span.style)
        for span in route_hint.spans
    ] == [
        ("Save a setup: ", "bold"),
        ("localghost save", feedback.LIME),
        (", or ", "default"),
        ("localghost run", feedback.LIME),
        (" to run a local app.", "default"),
    ]


def test_title_uses_the_localghost_wordmark_in_interactive_terminals(monkeypatch):
    console = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: True)
    monkeypatch.setattr(feedback, "_console", lambda err: console)

    feedback.title(welcome=True)

    assert len(console.items) == 3
    assert console.items[1] == ""
    assert console.items[2] == "Easy .localhost URLs for your local apps."


def test_title_keeps_the_gap_without_a_welcome_message(monkeypatch):
    console = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: True)
    monkeypatch.setattr(feedback, "_console", lambda err: console)

    feedback.title()

    assert len(console.items) == 2
    assert console.items[1] == ""


def test_title_shows_the_wordmark_only_once_per_process(monkeypatch):
    """Commands compose -- `save --run` re-enters `run`, which prints
    a title of its own -- so the wordmark has to be a per-invocation mark
    rather than a per-command one, or a single command line prints it
    twice."""
    console = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: True)
    monkeypatch.setattr(feedback, "_console", lambda err: console)

    feedback.title()
    feedback.title()

    assert len(console.items) == 2


def test_title_does_not_burn_the_wordmark_on_a_plain_stream(monkeypatch):
    """The guard is set only when the mark is actually drawn: a piped
    command must not consume the one title a later interactive command in
    the same process would have shown."""
    plain = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: False)
    monkeypatch.setattr(feedback, "_console", lambda err: plain)
    feedback.title()

    rich = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: True)
    monkeypatch.setattr(feedback, "_console", lambda err: rich)
    feedback.title()

    assert plain.items == []
    assert len(rich.items) == 2


def test_next_actions_use_plain_text_outside_interactive_terminals(monkeypatch):
    standard = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: False)
    monkeypatch.setattr(feedback, "_console", lambda err: standard)

    feedback.next_actions(https_enabled=False)

    assert standard.items == [
        "Stop the hub: localghost hub down",
        "Save a setup: localghost save, or "
        "localghost run to run a local app.",
        "Enable HTTPS: localghost trust install after installing mkcert.",
    ]


def test_choices_use_plain_text_outside_interactive_terminals(monkeypatch):
    standard = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: False)
    monkeypatch.setattr(feedback, "_console", lambda err: standard)

    feedback.choices("Services", [("web", "ports 8000", True)])
    feedback.details([("Key", "Value")], title="Status")
    feedback.action("Try", "localghost run")

    assert standard.items == [
        "Services:\n  web: ports 8000 (likely)",
        "Status\nKey: Value",
        "Try: localghost run",
    ]


def test_routes_are_a_titled_list(monkeypatch):
    standard = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: False)
    monkeypatch.setattr(feedback, "_console", lambda err: standard)
    feedback.routes([])
    feedback.routes([("demo.localhost", "/work/demo")])
    assert standard.items == [
        "No application routes are active yet.",
        "Active routes\ndemo.localhost: /work/demo",
    ]


class KwargsConsole:
    def __init__(self):
        self.calls = []

    def print(self, item="", **kwargs):
        self.calls.append((item, kwargs))


def test_plain_blocks_never_hard_wrap(monkeypatch):
    """Piped output must keep long paths on one line."""
    console = KwargsConsole()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: False)
    monkeypatch.setattr(feedback, "_console", lambda err: console)

    feedback.run_plan(
        name="demo",
        type="custom",
        command=("./server",),
        port=8080,
        url="http://demo.localhost",
        dry_run=True,
        project_root=__import__("pathlib").Path("/" + "x" * 120),
    )
    feedback.compose_dry_run(project="demo", url="http://demo.localhost")
    feedback.choices("Services", [("web", "ports 8000", True)])
    feedback.routes([("demo.localhost", "/" + "y" * 120)])

    assert console.calls, "nothing printed"
    for item, kwargs in console.calls:
        assert kwargs.get("soft_wrap") is True, item


class _Stream(io.StringIO):
    """A stdout stand-in whose tty-ness the test decides."""

    def __init__(self, tty):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


# A folder or a service can have a name that Rich would take for styling.
_STYLED = "a[tag]b :smile: [/x]"


@pytest.mark.parametrize("tty", [False, True], ids=["piped", "terminal"])
@pytest.mark.parametrize(
    "show",
    [
        lambda text: feedback.info(text),
        lambda text: feedback.info([(text, "default")]),
        lambda text: feedback.success(text),
        lambda text: feedback.failure(text),
        lambda text: feedback.warning(text, [text]),
        lambda text: feedback.action(text, text, text),
        lambda text: feedback.details([(text, text)], title=text),
        lambda text: feedback.styled([(text, "default")]),
        lambda text: feedback.choices(text, [(text, text, True)]),
        lambda text: feedback.routes([(text, text)]),
        lambda text: feedback.compose_dry_run(project=text, url=text),
        lambda text: feedback.forward_plan(
            name=text, port=80, url=text, background=False
        ),
        lambda text: feedback.run_plan(
            name=text,
            type="custom",
            command=("serve",),
            port=80,
            url=text,
            dry_run=False,
            project_root=Path("/work") / text,
        ),
    ],
)
def test_text_that_looks_like_markup_is_shown_as_it_is(monkeypatch, show, tty):
    stream = _Stream(tty)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)

    show(_STYLED)

    shown = stream.getvalue()
    for part in ("a[tag]b", ":smile:", "[/x]"):
        assert part in shown


@pytest.mark.parametrize("tty", [False, True], ids=["piped", "terminal"])
def test_output_is_shown_when_columns_says_there_is_no_room(monkeypatch, tty):
    stream = _Stream(tty)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", "0")
    monkeypatch.setattr(sys, "stdout", stream)

    feedback.info("Starting the hub")

    assert "Starting the hub\n" in stream.getvalue()


def test_interrupt_break_gives_the_terminal_echo_its_own_line():
    code = "from localghost import feedback; feedback.interrupt_break()"
    child, terminal = pty.fork()
    if child == 0:
        os.execv(sys.executable, [sys.executable, "-c", code])

    printed = b""
    # Linux fails to read from a terminal that nobody has open any more.
    with contextlib.suppress(OSError):
        while data := os.read(terminal, 1024):
            printed += data
    os.close(terminal)

    # The tty echoes ^C wherever the cursor is, so whatever is printed next
    # runs on from it unless a line break separates them.
    assert os.waitpid(child, 0)[1] == 0, printed
    assert printed == b"\r\n"


def test_interrupt_break_is_only_for_the_terminal_ctrl_c_was_typed_at(monkeypatch):
    """A run's background process writes to its application's terminal, which
    doesn't show that Ctrl+C was pressed in the one attached to it."""
    user, program = os.openpty()
    with os.fdopen(program, "w") as stream:
        monkeypatch.setattr(sys, "stdout", stream)

        feedback.interrupt_break()

        assert not select.select([user], [], [], 0.1)[0]
    os.close(user)


def test_interrupt_break_is_quiet_when_output_is_redirected(monkeypatch):
    stream = _Stream(tty=False)
    monkeypatch.setattr(sys, "stdout", stream)

    feedback.interrupt_break()

    # No echo reaches a redirected stream, so a break would only be a stray
    # blank line in the captured log. FORCE_COLOR must not sway this: it says
    # to keep styling, not that a terminal is listening.
    monkeypatch.setenv("FORCE_COLOR", "3")
    feedback.interrupt_break()
    assert stream.getvalue() == ""


def test_sign_off_marks_localghost_after_application_output(monkeypatch):
    console = Console()
    monkeypatch.setattr(feedback, "_console", lambda err: console)

    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: False)
    feedback.sign_off()
    assert console.items == []

    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: True)
    feedback.sign_off()
    assert console.items[-1].plain == "localghost"


def test_run_plan_leaves_the_custom_type_out_of_its_heading(monkeypatch):
    console = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: False)
    monkeypatch.setattr(feedback, "_console", lambda err: console)

    feedback.run_plan(
        name="shop",
        type="custom",
        command=("./serve",),
        port=8080,
        url="http://shop.localhost",
        dry_run=False,
    )

    assert console.items[0].startswith("Running shop\n")


def test_command_prefix_follows_how_localghost_was_run(monkeypatch, tmp_path):
    tag = "Signature: 8a477f597d28d172789f06886806bc55"
    cache = tmp_path / "cache"
    ephemeral = cache / "any-bucket" / "abc123"
    tool = tmp_path / "tools" / "localghost"
    for environment in (ephemeral, tool):
        environment.mkdir(parents=True)
        # uv tags every environment it creates, tools included.
        (environment / "CACHEDIR.TAG").write_text(tag)
    (cache / "CACHEDIR.TAG").write_text(tag)
    monkeypatch.setenv("UV", "/usr/bin/uv")

    # uvx runs from a throwaway environment inside uv's tagged cache.
    monkeypatch.setattr(sys, "prefix", str(ephemeral))
    assert feedback._command() == "uvx localghost"

    # An installed tool or a project venv puts `localghost` on PATH.
    monkeypatch.setattr(sys, "prefix", str(tool))
    assert feedback._command() == "localghost"
    monkeypatch.setattr(sys, "prefix", str(ephemeral))
    monkeypatch.delenv("UV")
    assert feedback._command() == "localghost"


def test_url_rows_are_terminal_hyperlinks(monkeypatch):
    console = Console()
    monkeypatch.setattr(feedback, "_rich_terminal", lambda err: True)
    monkeypatch.setattr(feedback, "_console", lambda err: console)

    feedback.forward_plan(
        name="demo",
        port=5173,
        url="https://demo.localhost",
        background=False,
        tailnet_url="https://demo.tail1234",
    )

    links = [
        span.style.link
        for line in console.items[1:]
        for span in line.spans
        if getattr(span.style, "link", None)
    ]
    # Each URL row links to its full address; the Target row is not a link.
    assert links == ["https://demo.localhost", "https://demo.tail1234"]
