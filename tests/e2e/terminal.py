"""Driving the real ``hx`` binary through a pseudo-terminal.

The process gets a genuine controlling tty, so raw mode, SIGWINCH, bracketed
paste and the exit-time restore all run exactly as they do for a user. What it
paints is fed through ``pyte``, a VT emulator, so assertions are made against
the cells a terminal would show rather than against the bytes HX meant to
write.
"""

from __future__ import annotations

import contextlib
import copy
import errno
import fcntl
import html
import os
import pty
import re
import signal
import struct
import termios
import threading
import time
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pyte

KEYS: dict[str, str] = {
    "enter": "\r",
    "tab": "\t",
    "shift+tab": "\x1b[Z",
    "esc": "\x1b",
    "backspace": "\x7f",
    "up": "\x1b[A",
    "down": "\x1b[B",
    "right": "\x1b[C",
    "left": "\x1b[D",
    "home": "\x1b[H",
    "end": "\x1b[F",
    "pgup": "\x1b[5~",
    "pgdn": "\x1b[6~",
    "ctrl+up": "\x1b[1;5A",
    "ctrl+down": "\x1b[1;5B",
    "ctrl+home": "\x1b[1;5H",
    "ctrl+end": "\x1b[1;5F",
    "alt+enter": "\x1b\r",
    # A legacy terminal has no code for shift+enter: it sends Enter. That is
    # the whole reason the keyboard protocols exist.
    "shift+enter": "\r",
    "ctrl+shift+z": "\x1a",
    "alt+b": "\x1bb",
    "alt+f": "\x1bf",
    "alt+d": "\x1bd",
    "alt+y": "\x1by",
    "ctrl+_": "\x1f",
    **{f"ctrl+{c}": chr(ord(c) - ord("a") + 1) for c in "abcdefghijklnopqrstuvwxyz"},
}
"""What a legacy terminal sends for each key. ``ctrl+m`` is omitted: it is ``enter``."""

_KITTY: dict[str, str] = {
    "shift+enter": "\x1b[13;2u",
    "alt+enter": "\x1b[13;3u",
    "shift+tab": "\x1b[9;2u",
    "esc": "\x1b[27u",
    # ctrl+_ is ctrl+shift+minus on a US keyboard: the key, its shifted
    # character (flag 4, alternate keys), and ctrl+shift.
    "ctrl+_": "\x1b[45:95;6u",
    "ctrl+shift+z": "\x1b[122:90;6u",
    # cmd is the protocol's super. Only a terminal that leaves cmd to the
    # program sends these (kitty, WezTerm); the rest keep it for their menus.
    "cmd+shift+z": "\x1b[122:90;10u",
    **{f"cmd+{c}": f"\x1b[{ord(c)};9u" for c in "abcdefghijklmnopqrstuvwxyz"},
    **{f"alt+{c}": f"\x1b[{ord(c)};3u" for c in "bfdy"},
    **{f"ctrl+{c}": f"\x1b[{ord(c)};5u" for c in "abcdefghijklnopqrstuvwxyz"},
}
"""The kitty keyboard protocol with disambiguation on: every key that the
legacy encoding makes ambiguous gets a ``CSI u`` code of its own. Arrows and
the rest keep their legacy codes, as they do in kitty."""

_MODIFY_OTHER_KEYS: dict[str, str] = {
    "shift+enter": "\x1b[27;2;13~",
    "alt+enter": "\x1b[27;3;13~",
    "ctrl+_": "\x1b[27;6;95~",
    "ctrl+shift+z": "\x1b[27;6;90~",
    **{f"alt+{c}": f"\x1b[27;3;{ord(c)}~" for c in "bfdy"},
    **{f"ctrl+{c}": f"\x1b[27;5;{ord(c)}~" for c in "abcdefghijklnopqrstuvwxyz"},
}
"""xterm with ``modifyOtherKeys`` at level 2 - also how tmux passes modified
keys to a program that asked for them."""

KEYBOARDS = ("kitty", "xterm", "legacy")
"""What the emulated terminal can do with the keyboard.

``kitty`` speaks the kitty protocol (kitty, Ghostty, WezTerm, iTerm2, foot):
it keeps a stack of flags per screen and answers ``CSI ? u``. ``xterm`` has
``modifyOtherKeys`` instead. ``legacy`` has neither (Apple's Terminal). Each
sends the extended codes only once HX has asked for them, as the real ones do:
a test that always sent ``CSI 13;2u`` would pass against an HX that never
asked, which is exactly the bug it would be there to catch."""

_KEYBOARD_SEQUENCE = re.compile(
    rb"\x1b\[(?:>(\d*)u|<(\d*)u|\?u|c|>4;(\d+)m|>4m|\?(1049|1047|47)([hl])|\?(1000|1002|1003|1006)([hl]))"
)
_ESC_TAIL = re.compile(rb"\x1b(?:\[[0-?]*)?$")


class _Screen(pyte.HistoryScreen):
    """A VT screen that answers the terminal's own queries, as a real one does."""

    def __init__(self, columns: int, lines: int, reply: Callable[[str], None]) -> None:
        super().__init__(columns, lines, history=20_000, ratio=0.5)
        self._reply = reply

    def write_process_input(self, data: str) -> None:
        self._reply(data)


class Terminal:
    """One ``hx`` process on a pty, with the screen it has drawn."""

    def __init__(
        self,
        argv: list[str],
        *,
        env: dict[str, str],
        cwd: Path,
        columns: int = 100,
        rows: int = 30,
        record: Callable[[str, Terminal], None] | None = None,
        keyboard: str = "kitty",
    ) -> None:
        assert keyboard in KEYBOARDS, keyboard
        self.argv = argv
        self.keyboard = keyboard
        self.kitty_stacks: dict[str, list[int]] = {"main": [], "alt": []}
        """The kitty flags pushed on each screen, as the terminal keeps them."""
        self.modify_other_keys = 0
        self.alt_screen = False
        self._main_screen: tuple[Any, Any, Any] | None = None
        """The normal screen's cells, cursor and scrollback while the alternate
        screen covers it - what a real terminal keeps and pyte does not."""
        self.mouse_modes: set[str] = set()
        """The mouse reporting modes HX has turned on: ``1000`` clicks, ``1002``
        drags, ``1006`` the SGR encoding."""
        self.scrolled = 0
        """Rows the user has scrolled the terminal's own scrollback up by."""
        self.keyboard_log: list[str] = []
        """Every keyboard-protocol request HX made, in order: the evidence for
        what it negotiated and that it put everything back."""
        self._carry = b""
        self.columns, self.rows = columns, rows
        self._lock = threading.Lock()
        self._output = threading.Condition(self._lock)
        self._record = record
        self.raw = bytearray()
        self._last_output = time.monotonic()
        self._last_input = 0.0
        self.exit_code: int | None = None

        with warnings.catch_warnings():
            # forkpty() in a threaded process: the child only chdirs, sizes
            # its tty and execs, touching no lock another thread could hold.
            warnings.simplefilter("ignore", DeprecationWarning)
            pid, fd = pty.fork()
        if pid == 0:  # pragma: no cover - the child
            try:
                os.chdir(cwd)
                _set_size(0, columns, rows)
                os.execve(argv[0], argv, env)
            finally:
                os._exit(127)
        self.pid, self.fd = pid, fd
        _set_size(fd, columns, rows)
        self.screen = _Screen(columns, rows, self._write)
        self.stream = pyte.ByteStream(self.screen)
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    # -- output ----------------------------------------------------------

    def _read(self) -> None:
        while True:
            try:
                data = os.read(self.fd, 65536)
            except OSError as exc:
                if exc.errno in (errno.EIO, errno.EBADF):
                    break
                raise
            if not data:
                break
            with self._output:
                self.raw.extend(data)
                self._consume(data)
                self._last_output = time.monotonic()
                self._output.notify_all()
        with self._output:
            self._output.notify_all()

    def _consume(self, data: bytes) -> None:
        """Draw ``data``, acting on HX's terminal requests where they fall in it.

        Answered here rather than by pyte, which knows neither keyboard
        protocol, nor mouse reporting, nor the alternate screen - and in
        order: a kitty terminal answers ``CSI ? u`` before the ``CSI c`` sent
        after it, and a switch of screen applies to what follows it, not to
        what came before it in the same read. The requests draw nothing.
        """
        data = self._carry + data
        tail = _ESC_TAIL.search(data)
        self._carry = data[tail.start() :] if tail else b""
        if tail:
            data = data[: tail.start()]
        at = 0
        for match in _KEYBOARD_SEQUENCE.finditer(data):
            self.stream.feed(data[at : match.start()])
            at = match.end()
            self._request(match)
        self.stream.feed(data[at:])

    def _request(self, match: re.Match[bytes]) -> None:
        push, pop, level, screen, state, mouse, mouse_state = match.groups()
        text = match.group(0).decode()
        if screen is not None:
            self._switch_screen(screen.decode(), state == b"h")
            return
        if mouse is not None:
            (self.mouse_modes.add if mouse_state == b"h" else self.mouse_modes.discard)(
                mouse.decode()
            )
            return
        stack = self.kitty_stacks["alt" if self.alt_screen else "main"]
        self.keyboard_log.append(text.replace("\x1b", "ESC"))
        if text == "\x1b[c":
            self._write("\x1b[?62;22c")
        elif self.keyboard == "kitty" and push is not None:
            stack.append(int(push or 0))
        elif self.keyboard == "kitty" and pop is not None:
            del stack[len(stack) - min(len(stack), int(pop or 1)) :]
        elif self.keyboard == "kitty" and text == "\x1b[?u":
            self._write(f"\x1b[?{stack[-1] if stack else 0}u")
        elif self.keyboard == "xterm" and (level is not None or text == "\x1b[>4m"):
            self.modify_other_keys = int(level or 0)

    def _switch_screen(self, mode: str, enter: bool) -> None:
        """The alternate screen, as xterm keeps it: a blank page over the
        normal one, which comes back untouched - with its cursor for ``1049``,
        where the cursor stays for ``1047`` and ``47``. Nothing drawn on the
        alternate screen reaches the scrollback."""
        screen = self.screen
        if enter and not self.alt_screen:
            self._main_screen = (
                copy.deepcopy(screen.buffer),
                copy.copy(screen.cursor),
                (copy.copy(screen.history.top), copy.copy(screen.history.bottom)),
            )
            self.alt_screen = True
            self.scrolled = 0
            screen.erase_in_display(2)
        elif not enter and self.alt_screen and self._main_screen is not None:
            buffer, cursor, (top, bottom) = self._main_screen
            screen.buffer.clear()
            screen.buffer.update(buffer)
            screen.dirty.update(range(screen.lines))
            if mode == "1049":
                screen.cursor = cursor
            screen.history = screen.history._replace(top=top, bottom=bottom)
            self._main_screen = None
            self.alt_screen = False

    @property
    def kitty_flags(self) -> int:
        """The flags in force on the current screen."""
        stack = self.kitty_stacks["alt" if self.alt_screen else "main"]
        return stack[-1] if stack else 0

    def encode(self, key: str) -> str:
        """What this terminal sends for ``key``, given what HX has asked for."""
        if self.kitty_flags & 1 and key in _KITTY:
            return _KITTY[key]
        if self.modify_other_keys >= 2 and key in _MODIFY_OTHER_KEYS:
            return _MODIFY_OTHER_KEYS[key]
        return KEYS[key]

    def text(self) -> str:
        """The visible screen, one line per row, trailing spaces trimmed."""
        with self._lock:
            return "\n".join(line.rstrip() for line in self.screen.display)

    def lines(self) -> list[str]:
        return self.text().split("\n")

    def scrollback(self) -> str:
        """Everything that scrolled off the top, then the visible screen."""
        with self._lock:
            top = [
                "".join(line[x].data for x in range(self.columns)).rstrip()
                for line in self.screen.history.top
            ]
        return "\n".join([*top, self.text()])

    def cursor(self) -> tuple[int, int]:
        with self._lock:
            return self.screen.cursor.x, self.screen.cursor.y

    def wait_for(
        self,
        expected: str | Callable[[str], bool],
        *,
        timeout: float = 10.0,
        where: str = "screen",
    ) -> str:
        """Block until the screen shows ``expected`` (or the predicate holds)."""
        test = expected if callable(expected) else (lambda screen: expected in screen)
        read = self.text if where == "screen" else self.scrollback
        deadline = time.monotonic() + timeout
        while True:
            screen = read()
            if test(screen):
                # Matched mid-paint is not matched: a frame is often drawn in
                # more than one write, so look again once HX has gone quiet.
                # Quiet for less than a spinner frame (80ms): while a turn runs
                # HX repaints every frame, and a longer wait is never met - it
                # ran out its timeout, and a tool the test meant to catch
                # running had finished by then.
                self.settle(quiet=0.04, timeout=2)
                screen = read()
                if test(screen):
                    return screen
                continue
            if time.monotonic() > deadline or (not self.alive and self._drained()):
                self.snapshot(f"timed out waiting for {expected!r}")
                raise AssertionError(
                    f"timed out after {timeout}s waiting for {expected!r}. Screen:\n{screen}"
                )
            with self._output:
                self._output.wait(0.05)

    def wait_gone(self, text: str, *, timeout: float = 10.0) -> str:
        return self.wait_for(lambda screen: text not in screen, timeout=timeout)

    def settle(self, quiet: float = 0.25, timeout: float = 10.0) -> str:
        """Wait until HX has stopped painting for ``quiet`` seconds.

        Input sent since the last paint counts as unanswered: the screen is
        quiet only because HX has not read it yet, so first wait, up to a
        second, for the paint that answers it. A key that changes nothing
        costs that second; a test that reads the old screen costs a flake.
        """
        deadline = time.monotonic() + timeout
        with self._lock:
            pending = self._last_input > self._last_output
        answer = min(deadline, time.monotonic() + 1.0)
        while pending and time.monotonic() < answer:
            time.sleep(0.01)
            with self._lock:
                pending = self._last_input > self._last_output
        while time.monotonic() < deadline:
            with self._lock:
                idle = time.monotonic() - self._last_output
            if idle >= quiet:
                return self.text()
            time.sleep(min(quiet - idle, 0.05) or 0.01)
        return self.text()

    def _drained(self) -> bool:
        return not self._reader.is_alive()

    # -- input -----------------------------------------------------------

    def _write(self, data: str) -> None:
        if not data.startswith("\x1b[<"):
            self.scrolled = 0  # typing takes the terminal back to the bottom
        # No lock: the reader answers HX's queries through here while it holds
        # it, and one float is written whole.
        self._last_input = time.monotonic()
        with contextlib.suppress(OSError):
            os.write(self.fd, data.encode())

    def type(self, text: str) -> None:
        """Type ``text`` one character at a time, as a person would."""
        for char in text:
            self._write(char)
            time.sleep(0.002)

    def paste(self, text: str, *, newline: str = "\r") -> None:
        """A bracketed paste - what a terminal sends for cmd+v or a drag.

        Line breaks go as carriage returns by default, because that is what
        iTerm2, Apple's Terminal, xterm and tmux send: a paste is delivered as
        if typed, and Enter types CR.
        """
        self._write(f"\x1b[200~{text.replace(chr(10), newline)}\x1b[201~")

    def press(self, *keys: str) -> None:
        for key in keys:
            self._write(self.encode(key))
            # A lone ESC is only known to be ESC once nothing follows it.
            time.sleep(0.12 if key == "esc" else 0.02)

    def submit(self, text: str) -> None:
        self.type(text)
        self.press("enter")

    # -- the mouse -------------------------------------------------------
    #
    # What a terminal sends depends on what HX asked for, exactly as with the
    # keyboard. With SGR mouse reporting on, the program gets the events.
    # Without it the terminal keeps the mouse: the wheel scrolls its own
    # scrollback on the normal screen, and on the alternate screen, which has
    # none, it is sent as arrow keys (Ghostty's and so cmux's default, and
    # xterm's ``alternateScroll``). A drag selects in the terminal and the
    # program hears nothing - as it does when shift is held.

    WHEEL_ROWS = 3
    """Rows one wheel notch moves a terminal's own scrollback, or arrow keys
    it sends on the alternate screen."""

    @property
    def mouse_reporting(self) -> bool:
        return "1006" in self.mouse_modes and bool(self.mouse_modes & {"1000", "1002", "1003"})

    def _mouse(self, button: int, column: int, row: int, release: bool = False) -> None:
        self._write(f"\x1b[<{button};{column + 1};{row + 1}{'m' if release else 'M'}")
        time.sleep(0.01)

    def wheel(self, notches: int, *, at: tuple[int, int] = (10, 5)) -> None:
        """Turn the wheel: negative scrolls up, toward older output."""
        column, row = at
        for _ in range(abs(notches)):
            if self.mouse_reporting:
                self._mouse(64 if notches < 0 else 65, column, row)
            elif self.alt_screen:
                self._write((KEYS["up"] if notches < 0 else KEYS["down"]) * self.WHEEL_ROWS)
                time.sleep(0.01)
            else:
                with self._lock:
                    most = len(self.screen.history.top)
                step = -self.WHEEL_ROWS if notches < 0 else self.WHEEL_ROWS
                self.scrolled = max(0, min(most, self.scrolled - step))

    def click(self, column: int, row: int) -> None:
        """Press and release the left button on one cell."""
        if not self.mouse_reporting:
            return
        self._mouse(0, column, row)
        self._mouse(0, column, row, release=True)

    def drag(
        self,
        start: tuple[int, int],
        end: tuple[int, int],
        *,
        shift: bool = False,
        release: bool = True,
    ) -> None:
        """Hold the left button at ``start``, move to ``end`` a cell at a time
        along the rows, and let go - unless ``release`` is false, to keep the
        button down for a wheel turn mid-drag. Held shift keeps it the
        terminal's own selection."""
        if shift or not self.mouse_reporting:
            return
        (x0, y0), (x1, y1) = start, end
        self._mouse(0, x0, y0)
        steps = max(abs(y1 - y0), 1)
        for step in range(1, steps + 1):
            y = y0 + (y1 - y0) * step // steps
            x = x0 + (x1 - x0) * step // steps
            self._mouse(32, x, y)
        if release:
            self._mouse(0, x1, y1, release=True)

    def move(self, column: int, row: int) -> None:
        """Move the mouse with the left button held."""
        if self.mouse_reporting:
            self._mouse(32, column, row)

    def release(self, column: int, row: int) -> None:
        """Let go of the left button."""
        if self.mouse_reporting:
            self._mouse(0, column, row, release=True)

    def seen(self) -> str:
        """What the user sees: the screen, or the part of the scrollback they
        have scrolled the terminal to. Equal to :meth:`text` unless the wheel
        moved the terminal's own scrollback."""
        with self._lock:
            n = self.scrolled
            if not n:
                rows = [self.screen.buffer[y] for y in range(self.rows)]
            else:
                top = list(self.screen.history.top)[-n:]
                rows = top + [self.screen.buffer[y] for y in range(self.rows - len(top))]
            return "\n".join(
                "".join(line[x].data for x in range(self.columns)).rstrip() for line in rows
            )

    def whole(self) -> str:
        """The whole conversation as the user can read it, then the dock.

        On the normal screen that is the terminal's scrollback. On the
        alternate screen there is none: the conversation is scrolled to its
        top with the wheel and read a notch at a time on the way back down,
        the pages joined where they overlap. The wheel, because nothing else
        hears it - a key could answer an approval or move a picker.
        """
        if not self.alt_screen or not self.mouse_reporting:
            return self.scrollback()

        def body() -> list[str]:
            """The rows above the dock: a blank row, the prompt between two
            rules, then the hints, place and status. The top rule can carry
            the working status, so it is found as the rule above the bottom
            one rather than by being bare."""
            lines = self.lines()
            bare = [y for y, line in enumerate(lines) if line.strip() and set(line) <= {"─"}]
            if not bare:
                return lines
            top = next(
                (y for y in range(bare[-1] - 1, -1, -1) if lines[y].startswith("─")), bare[-1]
            )
            return lines[: max(0, top - 1)]

        def turn(notches: int) -> list[str]:
            before = body()
            self.wheel(notches)
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline and body() == before:
                time.sleep(0.02)
            self.settle(quiet=0.05, timeout=0.5)
            return body()

        page = body()
        while (above := turn(-10)) != page:
            page = above
        merged = list(page)
        while True:
            below = turn(1)
            if below == page:
                break
            # A notch moves the conversation WHEEL_ROWS rows, or fewer on the
            # last one, which stops at the end.
            size = len(below)
            for shift in range(self.WHEEL_ROWS, 0, -1):
                if size == len(page) and page[shift:] == below[: size - shift]:
                    merged.extend(below[size - shift :])
                    break
            else:
                raise AssertionError(
                    "a notch did not scroll the conversation by whole rows:\n"
                    + "\n".join(page)
                    + "\n--- then ---\n"
                    + "\n".join(below)
                )
            page = below
        # Read down to the end, which is where the user left it.
        dock = self.lines()[len(body()) :]
        return "\n".join(merged + dock)

    def cell(self, column: int, row: int) -> Any:
        """One cell of the screen, with its colours."""
        with self._lock:
            return self.screen.buffer[row][column]

    def resize(self, columns: int, rows: int) -> None:
        with self._lock:
            self.columns, self.rows = columns, rows
            self.screen.resize(rows, columns)
        _set_size(self.fd, columns, rows)
        with contextlib.suppress(ProcessLookupError):
            os.kill(self.pid, signal.SIGWINCH)

    # -- lifetime --------------------------------------------------------

    @property
    def alive(self) -> bool:
        if self.exit_code is not None:
            return False
        pid, status = os.waitpid(self.pid, os.WNOHANG)
        if pid == 0:
            return True
        self.exit_code = os.waitstatus_to_exitcode(status)
        return False

    def wait_exit(self, timeout: float = 10.0) -> int:
        deadline = time.monotonic() + timeout
        while self.alive:
            if time.monotonic() > deadline:
                raise AssertionError(f"hx did not exit within {timeout}s. Screen:\n{self.text()}")
            time.sleep(0.05)
        self._reader.join(2)
        assert self.exit_code is not None
        return self.exit_code

    def kill(self) -> None:
        """SIGKILL: the process dies with no chance to tidy up, as in a crash."""
        os.kill(self.pid, signal.SIGKILL)
        self.wait_exit(3)

    def close(self) -> None:
        if self.alive:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.pid, signal.SIGTERM)
            with contextlib.suppress(AssertionError):
                self.wait_exit(3)
        if self.alive:
            with contextlib.suppress(ProcessLookupError):
                os.kill(self.pid, signal.SIGKILL)
            self.wait_exit(3)
        # Once only: a closed descriptor's number goes to the next terminal
        # opened, and closing it again would close that one's pty under it.
        if self.fd >= 0:
            with contextlib.suppress(OSError):
                os.close(self.fd)
            self.fd = -1

    # -- the report ------------------------------------------------------

    def snapshot(self, label: str) -> None:
        """Record what the screen shows now, for the run's report - and, when
        ``MOCK_OUT`` names a folder, keep it there too, for a mock page."""
        if self._record is not None:
            self._record(label, self)
        out = os.environ.get("MOCK_OUT")
        if out:
            name = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
            (Path(out) / f"{name}.html").write_text(self.html())
            (Path(out) / f"{name}.txt").write_text(self.text())

    def html(self) -> str:
        """The screen as coloured HTML cells, for the report."""
        with self._lock:
            rows = [_row_html(self.screen.buffer[y], self.columns) for y in range(self.rows)]
            cursor = self.screen.cursor
            hidden = cursor.hidden
            cx, cy = cursor.x, cursor.y
        marker = "" if hidden else f'<div class="cursor" style="--x:{cx};--y:{cy}"></div>'
        body = "\n".join(rows)
        return f'<pre class="term" style="--cols:{self.columns}">{body}{marker}</pre>'


def _set_size(fd: int, columns: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))


_NAMED = {
    "black": "#1e1e1e",
    "red": "#e06c75",
    "green": "#98c379",
    "brown": "#d19a66",
    "yellow": "#d19a66",
    "blue": "#61afef",
    "magenta": "#c678dd",
    "cyan": "#56b6c2",
    "white": "#dcdfe4",
    "brightblack": "#5c6370",
    "brightred": "#ff7a85",
    "brightgreen": "#b5e890",
    "brightyellow": "#f0c674",
    "brightblue": "#80c8ff",
    "brightmagenta": "#e0a0ff",
    "brightcyan": "#7fdbe6",
    "brightwhite": "#ffffff",
}


def _colour(value: str, default: str) -> str:
    if value == "default":
        return default
    if value in _NAMED:
        return _NAMED[value]
    if len(value) == 6:
        return f"#{value}"
    return default


def _row_html(line: Any, columns: int) -> str:
    out: list[str] = []
    run: list[str] = []
    style = ""

    def flush() -> None:
        if run:
            text = html.escape("".join(run))
            out.append(f'<span style="{style}">{text}</span>' if style else text)
            run.clear()

    for x in range(columns):
        char = line[x]
        fg = _colour(char.fg, "var(--fg)")
        bg = _colour(char.bg, "transparent")
        if char.reverse:
            fg, bg = (
                (bg if bg != "transparent" else "var(--bg)"),
                (fg if fg != "var(--fg)" else "var(--fg)"),
            )
        parts = []
        if fg != "var(--fg)":
            parts.append(f"color:{fg}")
        if bg != "transparent":
            parts.append(f"background:{bg}")
        if char.bold:
            parts.append("font-weight:700")
        if char.italics:
            parts.append("font-style:italic")
        if char.underscore:
            parts.append("text-decoration:underline")
        if char.strikethrough:
            parts.append("text-decoration:line-through")
        cell_style = ";".join(parts)
        if char.data == "":
            continue  # the right half of a wide character, drawn with its left
        if not char.data.isascii():
            # Pinned to its cells. A glyph the monospace font lacks, ``⎿`` or
            # ``●``, comes from a fallback font at its own width, and drawn in
            # a run it pushed the rest of the row off the terminal's grid.
            flush()
            cells = 2 if x + 1 < columns and line[x + 1].data == "" else 1
            pinned = f"display:inline-block;width:{cells}ch;{cell_style}"
            out.append(f'<span style="{pinned}">{html.escape(char.data)}</span>')
            continue
        if cell_style != style:
            flush()
            style = cell_style
        run.append(char.data or " ")
    flush()
    return "".join(out)
