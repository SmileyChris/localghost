"""Naming the terminal a foreground session runs in, from a fake /proc."""

from pathlib import Path

import pytest

from localghost import terminal

PTS_0 = 136 << 8
PTS_300 = (137 << 8) | 44


def _proc(root: Path, pid: int, comm: str, ppid: int, session: int, tty: int) -> None:
    (root / str(pid)).mkdir()
    (root / str(pid) / "stat").write_text(
        f"{pid} ({comm}) S {ppid} {pid} {session} {tty} 0 0 0 0\n"
    )


@pytest.fixture
def proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(terminal, "_PROC", tmp_path)
    return tmp_path


def test_names_the_app_hosting_the_nearest_terminal(proc: Path) -> None:
    _proc(proc, 10, "ghostty", 1, 10, 0)
    _proc(proc, 20, "zsh", 10, 20, PTS_0)
    _proc(proc, 30, "localghost", 20, 20, PTS_0)
    # A supervisor has left the terminal; its parent still holds it.
    _proc(proc, 40, "python (x)", 30, 40, 0)

    assert terminal.describe(40) == "Ghostty (pts/0)"
    assert terminal.describe(30) == "Ghostty (pts/0)"


def test_decodes_high_pseudo_terminal_numbers(proc: Path) -> None:
    _proc(proc, 10, "tmux: server", 1, 10, 0)
    _proc(proc, 20, "bash", 10, 20, PTS_300)

    assert terminal.describe(20) == "tmux (pts/300)"


def test_an_unrecognised_host_is_not_named(proc: Path) -> None:
    _proc(proc, 10, "node", 1, 10, 0)
    _proc(proc, 20, "bash", 10, 20, PTS_0)

    assert terminal.describe(20) is None


def test_a_name_cut_inside_a_character_is_only_unrecognised(proc: Path) -> None:
    # Linux keeps the first 15 bytes of a name, wherever that ends.
    (proc / "10").mkdir()
    (proc / "10" / "stat").write_bytes(b"10 (caf\xc3) S 1 10 10 0 0 0 0 0\n")
    _proc(proc, 20, "bash", 10, 20, PTS_0)

    assert terminal.describe(20) is None


def test_a_process_with_no_terminal_anywhere_is_not_named(proc: Path) -> None:
    _proc(proc, 10, "systemd", 1, 10, 0)
    _proc(proc, 20, "python", 10, 20, 0)

    assert terminal.describe(20) is None
    assert terminal.describe(999) is None
