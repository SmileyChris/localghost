"""What localghost loads before it does anything, as every command waits for that."""

import subprocess
import sys

import pytest

from localghost import sessions

# Each takes 3 to 20 ms, mostly for what it loads in turn. All of localghost takes 25.
HEAVY = {
    "asyncio",
    "concurrent.futures",
    "email",
    "http.client",
    "importlib.metadata",
    "importlib.resources",
    "keyring",
    "logging",
    "rich",
    "ruamel",
    "ssl",
    "tempfile",
    "urllib.request",
}


def _loaded(script: str) -> set[str]:
    """The modules that a script prints the names of, run on its own."""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script], check=True, capture_output=True, text=True
    )
    return set(result.stdout.split())


@pytest.mark.parametrize("program", ["cli", "supervisor", "detached", "forward_leader"])
def test_what_is_seldom_needed_is_not_loaded_at_the_start(program: str) -> None:
    loaded = _loaded(
        "import sys; before = set(sys.modules); "
        f"import localghost.{program}; print(*set(sys.modules) - before)"
    )

    assert HEAVY & loaded == set()


# Tells what is loaded once there is nothing left to do but wait for it.
APPLICATION = """
import sys

class Application:
    pid = 0

    def wait(self, timeout=None):
        print(*sys.modules)
        return 0
"""


def test_a_run_has_what_it_may_need_later() -> None:
    """An upgrade, or clearing uv's cache, can remove it while the run goes on."""
    loaded = _loaded(
        APPLICATION
        + """
from localghost import runner

runner.start_bridge = runner.stop_bridge = lambda plan: None
plan = runner.RunPlan("shop", "custom", ("shop",), 0, "shop", "")
runner.execute(plan, lambda: None, spawn=lambda *_, **__: Application())
"""
    )

    assert {"asyncio", "rich.console", "rich.text"} <= loaded


def test_printing_loads_nothing_that_was_not_prepared() -> None:
    loaded = _loaded(
        """
import io, os, sys

from localghost import feedback

class Terminal(io.StringIO):
    def isatty(self):
        return True

os.environ["TERM"] = "xterm-256color"
feedback.prepare()
before = set(sys.modules)
stdout, sys.stdout, sys.stderr = sys.stdout, Terminal(), Terminal()
feedback.info("Removing the route…")
feedback.warning("Route left behind", ["see `docker ps`"])
said, sys.stdout = sys.stdout.getvalue() + sys.stderr.getvalue(), stdout
assert "\x1b[" in said, said
print(*set(sys.modules) - before)
"""
    )

    assert loaded == set()


def test_a_detached_run_has_what_it_may_need_later() -> None:
    loaded = _loaded(
        APPLICATION
        + """
from localghost import detached

detached.subprocess.Popen = lambda command: Application()
detached.main(["1", "shared", "custom", "shop"])
"""
    )

    assert "asyncio" in loaded


def test_a_forward_has_what_it_may_need_later(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("LOCALGHOST_STATE_DIR", str(tmp_path))
    session = sessions.create(
        mode="forward", name="shop", port=1, cwd=tmp_path, command=(), log=None, pid=1
    )
    loaded = _loaded(
        f"""
import sys

from localghost import forward_leader, forwards

def sleep(seconds):
    print(*sys.modules)
    raise forward_leader.Stopped

forward_leader.main(
    [{session.id!r}],
    sleep=sleep,
    observe=lambda: forwards.Observation(
        listeners=(), probe_ok=False, holder_directory=None, holder_pid=None, owner=None
    ),
)
"""
    )

    assert {"asyncio", "rich.console", "rich.text"} <= loaded
