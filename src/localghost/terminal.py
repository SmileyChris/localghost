"""Name the terminal a foreground process is running in, when that is knowable.

Only Linux exposes this cheaply (through /proc). Elsewhere, or when the
terminal application isn't one we can name in plain words, this returns
None and callers fall back to "another terminal".
"""

from __future__ import annotations

from pathlib import Path

# Process names of terminal hosts, as /proc/<pid>/comm reports them (at most
# 15 characters), mapped to what a person would call them.
_FRIENDLY = {
    "alacritty": "Alacritty",
    "code": "VS Code",
    "foot": "foot",
    "ghostty": "Ghostty",
    "gnome-terminal-": "GNOME Terminal",
    "kgx": "Console",
    "kitty": "kitty",
    "konsole": "Konsole",
    "ptyxis-agent": "Ptyxis",
    "screen": "screen",
    "sshd": "an SSH session",
    "sshd-session": "an SSH session",
    "t3code": "T3 Code",
    "T3-Code-x86_64.": "T3 Code",
    "tilix": "Tilix",
    "tmux: server": "tmux",
    "wezterm-gui": "WezTerm",
    "xfce4-terminal": "Xfce Terminal",
    "xterm": "xterm",
    "zellij": "zellij",
}

_PROC = Path("/proc")


def _stat(pid: int) -> tuple[str, int, int, int] | None:
    """(comm, ppid, session id, tty_nr) for a process, or None."""
    try:
        raw = (_PROC / str(pid) / "stat").read_text(errors="replace")
    except OSError:
        return None
    # comm is parenthesised and may itself hold spaces or parentheses.
    comm = raw[raw.index("(") + 1 : raw.rindex(")")]
    fields = raw[raw.rindex(")") + 2 :].split()
    # state ppid pgrp session tty_nr ...
    return comm, int(fields[1]), int(fields[3]), int(fields[4])


def _tty_name(tty_nr: int) -> str | None:
    major = (tty_nr >> 8) & 0xFFF
    minor = (tty_nr & 0xFF) | ((tty_nr >> 12) & 0xFFF00)
    if 136 <= major <= 143:
        return f"pts/{(major - 136) * 256 + minor}"
    if major == 4 and minor < 64:
        return f"tty{minor}"
    return None


def describe(pid: int) -> str | None:
    """Name the terminal a process runs in, e.g. "Ghostty (pts/0)", or None.

    The process itself may have no terminal (a supervisor detaches from it),
    so the nearest ancestor that has one is used. The terminal application is
    the parent of that terminal's session leader, normally the shell.
    """
    current = pid
    for _ in range(32):
        stat = _stat(current)
        if stat is None:
            return None
        _, ppid, session, tty_nr = stat
        if tty_nr:
            break
        if ppid <= 1:
            return None
        current = ppid
    else:
        return None
    tty = _tty_name(tty_nr)
    leader = _stat(session)
    host = _stat(leader[1]) if leader else None
    app = _FRIENDLY.get(host[0]) if host else None
    if app is None or tty is None:
        return None
    return f"{app} ({tty})"
