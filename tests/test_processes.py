"""Telling a recorded process from another given its pid."""

import os
import subprocess
import sys
import time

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


def test_boot_is_known_and_in_the_past() -> None:
    assert processes.boot_id()
    assert 0 < processes.boot_time() < time.time()
