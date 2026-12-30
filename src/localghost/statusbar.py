"""A status bar pinned to the last terminal row during foreground runs.

The public URL is printed once before an application starts, which its own
output then scrolls away within seconds. This keeps the URL on screen for as
long as the application runs.

It works by setting a DECSTBM scrolling region over every row *except* the
last, so application output scrolls in the rows above while the bottom row is
never touched. The region's top margin stays at row 1 deliberately: terminals
save a line falling off the top to scrollback only when the top margin is the
first row, so pinning at the bottom keeps scrollback intact where pinning a
header at the top would silently destroy it.
"""

from __future__ import annotations

import contextlib
import os
import queue
import shutil
import signal
import socket
import threading
from collections.abc import Callable, Iterator

from .feedback import LIME, MINT

# Below this width there is no room for a bar worth drawing.
MINIMUM_WIDTH = 40
# The child writes straight to the terminal, so a full-screen redraw on its
# part can erase the bar with no notification. Repainting on a slow timer
# heals that without needing to see the child's output.
_REPAINT_SECONDS = 1.0

_HINT = "Ctrl+C to stop"
_DETACH_HINT = "Ctrl+Z to detach"
_SPINNER_FRAMES = "\u280b\u2819\u2839\u2838\u283c\u2834\u2826\u2827\u2807\u280f"
# The spinner has to tick faster than the healing repaint to read as motion.
_SPINNER_SECONDS = 0.1
# How often the readiness probe retries while the application boots.
_PROBE_SECONDS = 0.25
_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"
_SAVE_CURSOR = "\x1b7"
_RESTORE_CURSOR = "\x1b8"


def _rgb(hex_colour: str) -> tuple[int, int, int]:
    value = hex_colour.lstrip("#")
    return tuple(int(value[index : index + 2], 16) for index in (0, 2, 4))


def _fg(hex_colour: str) -> str:
    return "\x1b[38;2;{};{};{}m".format(*_rgb(hex_colour))


def _terminal_size() -> tuple[int, int]:
    size = shutil.get_terminal_size()
    return size.columns, size.lines


_SEPARATOR = "  ·  "


def _host_label(url: str) -> str:
    """What the bar shows for `url`: the host, its scheme left to the link.

    The bar is short of room and every URL on it is a hyperlink to the full
    address, so the scheme is noise there. Copyable full URLs are printed
    above the bar before the application starts.
    """
    return url.split("://", 1)[-1].rstrip("/")


def _link(url: str, text: str) -> str:
    """Wrap `text` in an OSC 8 hyperlink to `url`.

    Terminals without OSC 8 support draw `text` alone, so the link costs
    nothing where it cannot be followed. The escapes take no cells, and the
    width budget counts `text` only.
    """
    return f"\x1b]8;;{url}\x1b\\{text}\x1b]8;;\x1b\\"


def _bar_line(
    url: str,
    width: int,
    *,
    secondary: str | None = None,
    spinner: str | None = None,
    message: str = "starting",
    detachable: bool = False,
    note: str | None = None,
) -> str:
    """Render the bar, budgeted to stay a cell short of the row's width.

    Writing the final column can trigger auto-wrap, and a wrap on the last
    row scrolls the screen -- the exact thing the pin exists to prevent.

    A `spinner` frame marks the application as still starting: the URL is
    dimmed until it actually answers, so the bar doubles as the readiness
    signal rather than inviting a click that would 502. `message` names the
    step being waited on, and is shown only while the spinner is. A `note`
    takes its place once ready, for a fact worth keeping on screen (where a
    forward's hostname leads).

    A `secondary` URL (the mirrored tailnet route) rides beside the primary
    when the row has room. As the window narrows, the hints go first, detaching
    before stopping, then the secondary, and only then is the primary truncated.
    Each URL is drawn as its host, linked to the full address.
    """
    target, url = url, _host_label(url)
    secondary_target = secondary
    if secondary is not None:
        secondary = _host_label(secondary)
    budget = width - 1
    wordmark = " localghost  "
    shown_note = f"{note}  " if note else ""
    status = f"{spinner} {message}  " if spinner else shown_note
    room = budget - len(wordmark) - len(status)
    if secondary is not None and room < len(url) + len(_SEPARATOR) + len(secondary):
        secondary = None
    base = f"{url}{_SEPARATOR}{secondary}" if secondary else url
    hint = next(
        (
            f"  {text} "
            for text in (
                (f"{_HINT}{_SEPARATOR}{_DETACH_HINT}",) if detachable else ()
            )
            + (_HINT,)
            if room >= len(base) + len(text) + 3
        ),
        "",
    )
    shown = url[: max(0, room - len(hint))] if len(base) + len(hint) > room else url
    padding = " " * max(0, room - len(shown) - len(hint) - (len(base) - len(url)))
    if spinner:
        rendered_status = f"{_fg(MINT)}{spinner}{_RESET} {_DIM}{message}{_RESET}  "
    else:
        rendered_status = f"{_DIM}{note}{_RESET}  " if note else ""
    rendered_hint = f"{_DIM}{hint}{_RESET}" if hint else ""
    url_style = _DIM if spinner else _fg(MINT)
    rendered_secondary = (
        f"{_DIM}{_SEPARATOR}{_RESET}{url_style}"
        f"{_link(secondary_target, secondary)}{_RESET}"
        if secondary and secondary_target
        else ""
    )
    return (
        f"{_BOLD} local{_fg(LIME)}ghost{_RESET}  "
        f"{rendered_status}"
        f"{url_style}{_link(target, shown) if shown else ''}{_RESET}"
        f"{rendered_secondary}"
        f"{padding}"
        f"{rendered_hint}"
    )


def _poll_until_ready(
    probe: Callable[[], bool],
    stop: threading.Event,
    interval: float = _PROBE_SECONDS,
    abort: Callable[[], object] | None = None,
) -> bool:
    """Retry `probe` until it succeeds, or `stop` is set. True means ready.

    `abort` judges whether the wait is worth continuing, and is asked before
    the probe and again once the probe succeeds. An application bound to
    loopback answers this process while remaining unreachable by anything
    else, so a probe that succeeds is not on its own evidence that the run
    can work.
    """
    while not stop.is_set():
        if abort is not None and abort():
            return False
        try:
            if probe():
                # Asked again: the application may have come up between the
                # check above and the probe, and a probe that succeeds says
                # nothing about whether it came up somewhere reachable.
                return not (abort is not None and abort())
        except OSError:
            # A refused connection is the expected answer while booting.
            pass
        if stop.wait(interval):
            return False
    return False


def tcp_probe(
    port: int, host: str = "localhost", timeout: float = 0.25
) -> Callable[[], bool]:
    """Readiness probe for a host application: is anything listening yet?

    The host resolves rather than being an address, so every family it names
    is tried in turn. Node dev servers bind the IPv6 loopback by default, and
    dialling 127.0.0.1 alone leaves the bar spinning for an application that
    answered seconds ago.
    """

    def probe() -> bool:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    return probe


# Traefik answers with these while a route exists but nothing is behind it.
_GATEWAY_STATUSES = frozenset({502, 503, 504})


def http_probe(url: str, timeout: float = 1.0) -> Callable[[], bool]:
    """Readiness probe for a Compose application, which owns its own ports.

    Any answer other than a gateway error means something is serving. TLS is
    left unverified on purpose: this only asks whether the loopback route
    answers, never who is on the other end, and a run before `localghost
    trust` would otherwise fail verification and spin forever.
    """
    import http.client
    import ssl
    import urllib.error
    import urllib.request

    class ProxyElsewhere(urllib.request.ProxyHandler):
        """Keeps this machine's URLs from a proxy, which would ask its own machine."""

        def proxy_open(
            self, req: urllib.request.Request, proxy: str, type: str
        ) -> object:
            host = req.host.partition(":")[0]
            if host == "127.0.0.1" or host.rpartition(".")[2] == "localhost":
                return None
            return super().proxy_open(req, proxy, type)

    context = ssl._create_unverified_context()
    opener = urllib.request.build_opener(
        ProxyElsewhere, urllib.request.HTTPSHandler(context=context)
    )

    def probe() -> bool:
        try:
            with opener.open(url, timeout=timeout) as response:
                return response.status not in _GATEWAY_STATUSES
        except urllib.error.HTTPError as error:
            return error.code not in _GATEWAY_STATUSES
        except (OSError, http.client.HTTPException, ValueError):
            return False

    return probe


class _Bar:
    """Owns the reserved row for the lifetime of a foreground run."""

    def __init__(
        self,
        url: str,
        stream,
        probe: Callable[[], bool] | None,
        message: str = "starting",
        secondary_url: str | None = None,
        diagnose: Callable[[], object] | None = None,
        detachable: bool = False,
    ) -> None:
        self._url = url
        self._detachable = detachable
        self._diagnose = diagnose
        self._secondary_url = secondary_url
        self._stream = stream
        self._probe = probe
        self._message = message
        self._note: str | None = None
        # Held while it is drawn, and by whoever is part way through a sequence.
        self.drawing = threading.Lock()
        self._released = False
        self._stop = threading.Event()
        # Wakes the painter to resize or to stop. A queue of this kind is safe
        # to use from a signal handler, where an event or a lock can hang.
        self._wake: queue.SimpleQueue[None] = queue.SimpleQueue()
        self._previous_winch: object = None
        self._painter: threading.Thread | None = None
        self._watcher: threading.Thread | None = None
        self._frame = 0
        # With no probe there is nothing to wait for, so the bar opens ready.
        self.ready_event = threading.Event()
        if probe is None:
            self.ready_event.set()

    def _emit(self, text: str, *, last: bool = False) -> None:
        # One write per repaint: the painter thread shares this descriptor
        # with the child process, and a small single write to a terminal is
        # not interleaved in practice.
        with self.drawing:
            if self._released:
                # Another thread was about to draw as the run ended.
                return
            self._released = last
            # The terminal may be the very thing that has gone away.
            with contextlib.suppress(OSError):
                self._stream.write(text)
                self._stream.flush()

    def draw(self) -> None:
        width, height = _terminal_size()
        spinner = (
            None
            if self.ready_event.is_set()
            else _SPINNER_FRAMES[self._frame % len(_SPINNER_FRAMES)]
        )
        line = _bar_line(
            self._url,
            width,
            secondary=self._secondary_url,
            spinner=spinner,
            message=self._message,
            detachable=self._detachable,
            note=self._note,
        )
        self._emit(
            f"{_SAVE_CURSOR}\x1b[{height};1H\x1b[2K{line}{_RESET}{_RESTORE_CURSOR}"
        )

    def ready(self, note: str | None = None) -> None:
        """Mark the application as answering and repaint without the spinner.

        A `note` is shown beside the URL while it stays ready.
        """
        self._note = note
        self.ready_event.set()
        self.draw()

    def status(self, message: str, *, waiting: bool = False) -> None:
        """Name the step now being waited on, without ending the wait.

        `waiting` starts the wait again on a bar that was ready, spinner and
        all: a forward's server can go away and come back.
        """
        self._message = message
        if waiting:
            self.ready_event.clear()
        self.draw()

    def resize(self) -> None:
        """Re-reserve the region after the window's height changed."""
        _, height = _terminal_size()
        self._emit(f"{_SAVE_CURSOR}\x1b[1;{height - 1}r{_RESTORE_CURSOR}")
        self.draw()

    def start(self) -> None:
        _, height = _terminal_size()
        # A leading newline scrolls one line up when the cursor is already on
        # the row the bar is about to claim; stepping back onto it leaves the
        # cursor unmoved in every other case. Without it, output restored to
        # the last row would pile up there instead of scrolling in the region.
        self._emit(f"\n\x1b[A{_SAVE_CURSOR}\x1b[1;{height - 1}r{_RESTORE_CURSOR}")
        self.draw()
        with contextlib.suppress(ValueError):
            # Signal handlers can only be installed from the main thread.
            self._previous_winch = signal.signal(signal.SIGWINCH, self._on_winch)
        if _REPAINT_SECONDS:
            self._painter = threading.Thread(target=self._repaint, daemon=True)
            self._painter.start()
        if self._probe is not None:
            self._watcher = threading.Thread(target=self._watch, daemon=True)
            self._watcher.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.put(None)
        if self._previous_winch is not None:
            with contextlib.suppress(ValueError):
                signal.signal(signal.SIGWINCH, self._previous_winch)
        _, height = _terminal_size()
        # Save before releasing: resetting the region homes the cursor too,
        # so saving afterwards would restore the shell to row 1.
        self._emit(
            f"{_SAVE_CURSOR}\x1b[r\x1b[{height};1H\x1b[2K{_RESTORE_CURSOR}", last=True
        )

    def _on_winch(self, signum: int, frame: object) -> None:
        # This interrupts the main thread anywhere, even while it holds our lock
        # or is halfway through a write to the stream, so the painter resizes.
        # It looks at the size after taking this, so one waiting is enough.
        del signum, frame
        if self._wake.empty():
            self._wake.put(None)

    def _watch(self) -> None:
        assert self._probe is not None
        if _poll_until_ready(self._probe, self._stop, abort=self._diagnose):
            self.ready()

    def _repaint(self) -> None:
        while True:
            # A spinning bar has to tick faster than a settled one, which only
            # repaints to heal over a child that cleared the screen.
            settled = self.ready_event.is_set()
            try:
                self._wake.get(
                    timeout=_REPAINT_SECONDS if settled else _SPINNER_SECONDS
                )
                paint = self.resize
            except queue.Empty:
                if not settled:
                    self._frame += 1
                paint = self.draw
            if self._stop.is_set():
                return
            paint()


class _Disabled:
    """What the caller gets when the terminal cannot host a bar.

    It draws nothing, but it still watches. Whether the application came up
    somewhere the hub can reach is a fact about the run, not about the
    terminal, and a piped run left unwatched simply hangs.
    """

    def __init__(self, diagnose: Callable[[], object] | None = None) -> None:
        self.ready_event = threading.Event()
        self.ready_event.set()
        self._stop = threading.Event()
        self._watcher: threading.Thread | None = None
        if diagnose is not None:
            self._watcher = threading.Thread(
                target=_poll_until_ready,
                args=(lambda: False, self._stop),
                kwargs={"abort": diagnose},
                daemon=True,
            )
            self._watcher.start()

    def resize(self) -> None:
        pass

    def ready(self, note: str | None = None) -> None:
        pass

    def status(self, message: str, *, waiting: bool = False) -> None:
        pass

    def stop(self) -> None:
        self._stop.set()


def supported(stream, *, enabled: bool = True) -> bool:
    if not enabled or not getattr(stream, "isatty", lambda: False)():
        return False
    if os.environ.get("TERM", "") in ("", "dumb"):
        return False
    width, height = _terminal_size()
    return width >= MINIMUM_WIDTH and height >= 3


@contextlib.contextmanager
def pinned(
    url: str,
    *,
    secondary_url: str | None = None,
    stream=None,
    enabled: bool = True,
    probe: Callable[[], bool] | None = None,
    message: str = "starting",
    diagnose: Callable[[], object] | None = None,
    detachable: bool = False,
) -> Iterator[object]:
    """Pin `url` to the last terminal row for the duration of the block.

    With a `probe`, the bar opens in a loading state and flips to ready once
    the probe first succeeds. A `secondary_url` (the mirrored tailnet route)
    is shown beside the primary while the window is wide enough.

    `diagnose` is asked, between failed probes, whether waiting is still
    worth it; a truthy answer stops the watch. It exists so a caller can end
    a wait that would otherwise never finish, without this module needing to
    know anything about why.

    `detachable` adds the detach key to the hints; the caller handles the key.
    """
    if stream is None:
        import sys

        stream = sys.stdout
    if not supported(stream, enabled=enabled):
        unwatched = _Disabled(diagnose)
        try:
            yield unwatched
        finally:
            unwatched.stop()
        return
    bar = _Bar(url, stream, probe, message, secondary_url, diagnose, detachable)
    bar.start()
    try:
        yield bar
    finally:
        # Leaving a region set would hand the user's shell a terminal that
        # only scrolls its top rows, so this must run on every exit path.
        bar.stop()
