"""Shared pytest isolation fixtures."""

import subprocess

import pytest

from localghost import feedback, health, scope


@pytest.fixture(autouse=True)
def unshown_wordmark(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test a fresh copy of `title`'s once-per-process guard.

    `feedback.title` prints the wordmark at most once per process so that
    `save --run`, which re-enters `run`, does not print it twice. A test
    session is one process running many CLI invocations, so the guard has
    to be reset between them or the first test to reach a terminal-shaped
    `title` would silence every later one.
    """
    monkeypatch.setattr(feedback, "_wordmark_shown", False)


@pytest.fixture(autouse=True)
def neutral_colour_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Rich's terminal detection out of the ambient environment's hands.

    Rich decides `is_terminal` from `TTY_COMPATIBLE`, then `FORCE_COLOR`,
    and only then from `isatty()`. Click's `CliRunner` already swaps in a
    non-tty stream, so the assertions on plain output hold under any capture
    mode -- but either of those variables overrides that, and a developer or
    CI runner exporting one turns the plain-output tests red against
    perfectly good code.
    """
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("TTY_COMPATIBLE", raising=False)


@pytest.fixture(autouse=True)
def unnamed_terminal(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the developer's own terminal out of foreground-session wording.

    Tests record sessions under real process IDs, often the test runner's
    own, so naming its terminal would make the output depend on where pytest
    was launched. test_terminal.py exercises the real lookup.
    """
    if request.module.__name__.endswith("test_terminal"):
        return
    monkeypatch.setattr("localghost.terminal.describe", lambda pid: None)


@pytest.fixture(autouse=True)
def mkcert_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pass the CLI's up-front mkcert check whether or not the host has it.

    Trust tests replace the installers themselves; without this they would
    pass on a machine with mkcert and fail on one without.
    """
    monkeypatch.setattr("localghost.cli.require_mkcert", lambda: "mkcert")


@pytest.fixture(autouse=True)
def _foreground_compose_through_subprocess_run(monkeypatch):
    """Send a foreground `compose up` where tests fake it, not to real Docker."""
    monkeypatch.setattr(
        "localghost.cli.attached_compose_up",
        lambda command, *, cwd, env: subprocess.run(
            command, cwd=cwd, env=env, check=False
        ).returncode,
    )


@pytest.fixture(autouse=True)
def no_systemd_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """Launch commands unwrapped, whether or not the host runs systemd.

    Tests that assert on a background process's command line would otherwise
    see a `systemd-run` prefix on a systemd host and none elsewhere.
    `test_scope` turns it on where the wrapping itself is the subject.
    """
    monkeypatch.setattr(scope, "_available", lambda: False)


@pytest.fixture(autouse=True)
def no_hub_to_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's own hub from answering for a test's applications.

    Tests that need an answer put one in place of this; `test_health` asks a
    server of its own.
    """
    monkeypatch.setattr(health, "ask", lambda hostname, *, secure: None)
    monkeypatch.setattr(health, "wait_until_dropped", lambda hostnames: None)
    monkeypatch.setattr(health, "wait_until_routed", lambda: None)
