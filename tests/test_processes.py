"""Telling a recorded process from another given its pid."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from localghost import processes


def test_identity_is_steady_for_one_process_and_differs_between_two() -> None:
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        mine = processes.identity(os.getpid())
        assert mine
        assert mine == processes.identity(os.getpid())
        if sys.platform.startswith("linux"):
            # Elsewhere the start time is only good to the second.
            assert processes.identity(child.pid) != mine
    finally:
        child.communicate()


def test_identity_of_no_process_is_empty() -> None:
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()

    assert processes.identity(child.pid) == ""


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_a_process_has_exited_before_it_is_collected(monkeypatch, platform) -> None:
    child = subprocess.Popen([sys.executable, "-c", ""])
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
    monkeypatch.setattr(processes.sys, "platform", platform)

    # It keeps its number and its start time, so nothing else tells.
    os.kill(child.pid, 0)
    assert processes.identity(child.pid)
    assert processes.exited(child.pid)
    assert not processes.exited(os.getpid())

    child.wait()
    assert not processes.exited(child.pid), "nothing to read says nothing"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="as Linux shows it")
def test_a_process_goes_on_after_its_first_thread_has_ended() -> None:
    """Linux then calls all of it a zombie, though the rest still runs."""
    ends_its_first_thread = (
        "import ctypes, sys, threading\n"
        "threading.Thread(target=sys.stdin.read).start()\n"
        "ctypes.CDLL(None).pthread_exit(None)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", ends_its_first_thread], stdin=subprocess.PIPE
    )
    try:
        stat = Path(f"/proc/{child.pid}/stat")
        deadline = time.monotonic() + 10
        while ") Z " not in stat.read_text() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ") Z " in stat.read_text()
        assert not processes.exited(child.pid)
    finally:
        child.communicate()


def test_boot_is_known_and_in_the_past() -> None:
    assert processes.boot_id()
    assert 0 < processes.boot_time() < time.time()
