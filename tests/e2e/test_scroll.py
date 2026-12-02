"""Scrolling and selecting in the default screen.

HX draws on the alternate screen and takes the mouse: the wheel scrolls only
the conversation, the prompt and the status lines stay on the bottom rows, and
a drag selects and copies. ``/fullscreen off`` gives the terminal its own
scrollback, wheel and selection back.

The emulated terminal sends mouse events only once HX has asked for them, and
otherwise does what cmux does: the wheel scrolls its own scrollback on the
normal screen and becomes arrow keys on the alternate screen.
"""

from __future__ import annotations

import json
import threading
import time

from tests.e2e.conftest import HX
from tests.e2e.stub import Stub, say
from tests.e2e.terminal import Terminal

TURNS = [
    (
        "How does the session store decide when to compact?",
        """It compacts when the next request would not fit. Before each turn, the loop adds up three things:

- the tokens the last response reported as input,
- an estimate for the new user message,
- a reserve for the reply (`maxOutput`, 32k by default).

When that sum passes **85%** of the model's context window, the loop runs a compaction before it sends the turn.

## What compaction does

1. It keeps the system prompt and the last two exchanges as they are.
2. It sends everything older to the model with a summary prompt.
3. It replaces those messages with one summary message, marked so it is never summarized again.

```ts
if (used + estimate + reserve > window * 0.85) {
  await compact(session, { keep: 2 });
}
```

The summary call uses the same model, so a long session pays for one extra request at that point.""",
    ),
    (
        "Where is the 85% set? Can a user change it?",
        """It is a constant in `src/core/compaction.ts`, not a setting:

```ts
export const COMPACT_AT = 0.85;
export const KEEP_EXCHANGES = 2;
```

A user cannot change it today. Two things read it:

- `shouldCompact()` in the loop, before each turn.
- The status bar, which turns the context meter yellow at 70% and red at `COMPACT_AT`.

If you want it configurable, the natural place is `settings.json` under `context.compactAt`, read once in `config.ts` and passed into the loop.""",
    ),
    (
        "Is anything risky about lowering it to 70%?",
        """A little. Three things change:

- **More summary calls.** A session compacts earlier, so it compacts more often. Each one costs a full request over the old messages.
- **Less verbatim history.** The model sees a summary sooner, so it can lose an exact detail, such as a file path from early on.
- **The meter colours.** The yellow band starts at 70% today, so it would never show. Move it to 55%, or derive both from one value.

Nothing breaks. If you try it, run a long session and compare how often the summary drops a detail you needed.""",
    ),
]

SELECTED_BG = "3a3a4a"
"""The dark theme's ``selected_bg``: what a selected cell is painted on."""

DOCK_ROWS = 6
"""Rule, prompt, rule, key hints, place and status: the rows that stay put."""


def converse(term: Terminal, turns: list[tuple[str, str]] = TURNS) -> None:
    for question, answer in turns:
        term.submit(question)
        term.wait_for(answer.split()[-1])
        term.settle()


def row_of(term: Terminal, text: str) -> int:
    """The screen row ``text`` is on. It must be on exactly one."""
    rows = [y for y, line in enumerate(term.lines()) if text in line]
    assert len(rows) == 1, f"{text!r} on rows {rows}:\n{term.text()}"
    return rows[0]


def copied(hx: HX, expected: str | None = None, timeout: float = 5.0) -> str:
    """The clipboard, once the copy HX started has landed: the clipboard tool
    runs as its own process, after the release that started it."""
    deadline = time.monotonic() + timeout
    text = ""
    while time.monotonic() < deadline:
        text = hx.clipboard.read_text() if hx.clipboard.exists() else ""
        if (expected is None and text) or text == expected:
            return text
        time.sleep(0.05)
    return text


def highlighted(term: Terminal, row: int) -> list[int]:
    """The columns of ``row`` painted as selected."""
    return [x for x in range(term.columns) if term.cell(x, row).bg == SELECTED_BG]


def test_the_wheel_scrolls_the_conversation_and_the_dock_stays(hx: HX, stub: Stub) -> None:
    """In cmux the wheel moved the prompt and the status lines up with everything
    else. Now it scrolls only the conversation: the six dock rows do not change
    while the text above them moves, the prompt is not touched, and a new
    question brings the view back to the end."""
    stub.script(*(say(answer) for _, answer in TURNS), say("Then keep it at 85%."))
    term = hx.tui(columns=100, rows=30)
    assert term.alt_screen and term.mouse_reporting, "HX owns the screen and the mouse"
    converse(term)
    dock = term.lines()[-DOCK_ROWS:]
    assert "Ask HX…" in dock[1]
    assert "you needed." in term.text()
    term.snapshot("at the bottom")

    term.wheel(-5)
    term.wait_gone("you needed.")
    term.settle()
    term.snapshot("five notches up")
    scrolled = term.lines()
    assert scrolled[-DOCK_ROWS:] == dock, "the prompt and the status lines did not move"
    assert "Where is the 85% set? Can a user change it?" in term.text()
    assert "Ask HX…" in scrolled[-5], "the wheel sent no arrow keys into the prompt's history"
    assert term.scrolled == 0, "nothing reached the terminal's own scrollback"

    # Typing does not pull the view away from what is being read.
    term.type("so keep 85%?")
    term.wait_for("so keep 85%?")
    assert term.lines()[:-DOCK_ROWS] == scrolled[:-DOCK_ROWS]

    # The wheel goes back down, and stops at the end.
    term.wheel(10)
    term.wait_for("you needed.")
    term.settle()
    assert term.lines()[-DOCK_ROWS - 3 :][0:2] != scrolled[-DOCK_ROWS - 3 :][0:2]

    # Scrolled up again, sending a question shows its answer.
    term.wheel(-4)
    term.wait_gone("you needed.")
    term.press("enter")
    term.wait_for("Then keep it at 85%.")
    term.settle()
    term.snapshot("after sending while scrolled up")
    assert term.lines()[-DOCK_ROWS:][0] == dock[0]


def test_an_answer_streaming_in_does_not_move_what_you_are_reading(hx: HX, stub: Stub) -> None:
    """Scrolled up while the model writes, the rows being read stay where they
    are: the new text grows below them, not under them."""
    hold = threading.Event()
    question, answer = TURNS[2]
    stub.script(
        *(say(a) for _, a in TURNS[:2]),
        say(answer, hold=hold, hold_after=40),
    )
    term = hx.tui(columns=100, rows=30)
    converse(term, TURNS[:2])
    term.submit(question)
    term.wait_for("A little. Three things change:")
    term.wheel(-4)
    term.settle()
    reading = term.lines()[:12]
    term.snapshot("scrolled up mid-answer")

    hold.set()
    stub.wait_for_requests(3)
    term.settle(quiet=0.6)
    term.snapshot("the answer finished below")
    assert term.lines()[:12] == reading, "what was being read did not move"

    term.press("ctrl+end")
    term.wait_for("you needed.")


def test_a_drag_selects_and_copies_when_released(hx: HX, stub: Stub) -> None:
    """A drag paints the cells it covers and puts their text on the clipboard
    when the button is let go - with no message about it. The transcript's
    margin and a code block's indent are not copied, a click clears the
    selection, and so does a key."""
    stub.script(*(say(answer) for _, answer in TURNS))
    term = hx.tui(columns=100, rows=30)
    converse(term, TURNS[:2])
    before = term.text()

    # Two bullet lines, from the dash of the first to past the end of the second.
    first = row_of(term, "- shouldCompact()")
    term.drag((1, first), (99, first + 1))
    term.settle()
    term.snapshot("two lines selected")
    two_lines = (
        "- shouldCompact() in the loop, before each turn.\n"
        "- The status bar, which turns the context meter yellow at 70% and red at COMPACT_AT."
    )
    assert copied(hx, two_lines) == two_lines
    assert highlighted(term, first)[0] == 1
    assert highlighted(term, first + 1), "the second line is painted too"
    assert not highlighted(term, first + 2)
    assert not highlighted(term, first - 1)
    assert term.text() == before, "no toast, no notice: the screen only changed colour"

    # A click clears it, and copies nothing.
    term.click(40, row_of(term, "A user cannot change it today."))
    term.settle()
    assert not highlighted(term, first) and not highlighted(term, first + 1)
    time.sleep(0.3)
    assert hx.clipboard.read_text() == two_lines, "a click copies nothing"

    # Code comes without the indent the block is drawn with.
    code = row_of(term, "export const COMPACT_AT = 0.85;")
    term.drag((0, code), (99, code + 1))
    code_text = "export const COMPACT_AT = 0.85;\nexport const KEEP_EXCHANGES = 2;"
    assert copied(hx, code_text) == code_text

    # Part of one line, dragged right to left.
    line = row_of(term, "It is a constant in src/core/compaction.ts")
    text = term.lines()[line]
    start = text.index("src/core/compaction.ts")
    end = start + len("src/core/compaction.ts") - 1
    term.drag((end, line), (start, line))
    assert copied(hx, "src/core/compaction.ts") == "src/core/compaction.ts"
    assert highlighted(term, line) == list(range(start, end + 1))

    # A key clears it too.
    term.type("x")
    term.wait_for("x")
    term.settle()
    assert not highlighted(term, line)


def test_a_selection_runs_past_the_screen_with_the_wheel(hx: HX, stub: Stub) -> None:
    """Holding the button and turning the wheel keeps the selection's start
    where it was in the conversation, so one drag can copy more than a screen."""
    stub.script(*(say(answer) for _, answer in TURNS))
    term = hx.tui(columns=100, rows=30)
    converse(term)
    end_row = row_of(term, "you needed.")
    term.drag((99, end_row), (99, end_row), release=False)
    term.wheel(-6)
    term.wait_for("It is a constant in src/core/compaction.ts")
    term.settle()
    top = row_of(term, "It is a constant in src/core/compaction.ts")
    term.move(1, top)
    term.release(1, top)
    term.settle()
    term.snapshot("selection across scrolled text")
    text = copied(hx)
    assert text.startswith("It is a constant in src/core/compaction.ts, not a setting:")
    assert "Is anything risky about lowering it to 70%?" in text
    assert text.endswith("you needed.")
    assert highlighted(term, top)


def test_fullscreen_off_hands_the_terminal_back(hx: HX, stub: Stub) -> None:
    """``/fullscreen off`` is today's scrollback screen: the mouse is the
    terminal's again, so its wheel scrolls its own scrollback - dock and all -
    and the choice is kept for the next session."""
    stub.script(*(say(answer) for _, answer in TURNS))
    term = hx.tui(columns=100, rows=30)
    converse(term)
    term.submit("/fullscreen off")
    term.wait_for(lambda _: not term.alt_screen)
    term.wait_for("Fullscreen off.")
    term.settle()
    assert not term.mouse_reporting
    assert json.loads((hx.hx_home / "settings.json").read_text())["tui"]["fullscreen"] is False

    term.wheel(-5)
    seen = term.seen()
    term.snapshot("fullscreen off, terminal scrolled up")
    assert "Ask HX…" not in seen, "the terminal scrolled its scrollback, prompt and all"
    term.press("ctrl+d")
    assert term.wait_exit() == 0

    again = hx.tui(columns=100, rows=30)
    assert not again.alt_screen and not again.mouse_reporting
    again.submit("/fullscreen on")
    again.wait_for(lambda _: again.alt_screen and again.mouse_reporting)


def test_the_dock_selects_and_copies_too(hx: HX, stub: Stub) -> None:
    """In cmux a drag over the place and the status lines copied nothing: only
    the conversation took a selection. The dock's rows copy like any other,
    and a drag that starts in the dock stays in it - running up past its top
    row neither scrolls the conversation nor reaches into it."""
    stub.script(*(say(answer) for _, answer in TURNS[:2]))
    term = hx.tui(columns=100, rows=30)
    converse(term, TURNS[:2])
    rows = term.lines()
    place, status = rows[-2].rstrip(), rows[-1].rstrip()
    assert place.strip() and status.strip(), term.text()
    above = rows[:-DOCK_ROWS]

    term.drag((0, term.rows - 2), (99, term.rows - 1))
    term.settle()
    term.snapshot("place and status selected")
    indent = min(len(line) - len(line.lstrip()) for line in (place, status))
    expected = f"{place[indent:]}\n{status[indent:]}"
    assert copied(hx, expected) == expected
    assert highlighted(term, term.rows - 2) and highlighted(term, term.rows - 1)
    assert not highlighted(term, term.rows - 3)

    # Started on the status line and dragged up into the conversation, the
    # selection stops at the dock's first row, and the conversation stays put.
    term.drag((40, term.rows - 1), (0, 2))
    term.settle()
    assert term.lines()[:-DOCK_ROWS] == above, "the conversation did not scroll"
    assert not any(highlighted(term, row) for row in range(term.rows - DOCK_ROWS))
    dock = term.lines()[-DOCK_ROWS:]
    whole = [line.rstrip() for line in dock[:-1]] + [dock[-1][:41].rstrip()]
    expected = "\n".join(whole).strip("\n")
    assert copied(hx, expected) == expected


def test_no_notice_on_the_first_screen(hx: HX) -> None:
    """The first screen is the prompt alone. The mouse keys are in the full
    key list, with the terminal's own selection."""
    term = hx.tui(columns=100, rows=30)
    first = term.settle()
    term.snapshot("first session")
    assert "shift" not in first and "Drag" not in first
    term.press("ctrl+o")
    keys = term.wait_for("shift+drag")
    term.snapshot("every key")
    assert "Select and copy" in keys


def test_mouse_off_and_on(hx: HX) -> None:
    """``/mouse off`` gives the mouse to the terminal without leaving the
    screen; ``/mouse on`` takes it back."""
    term = hx.tui(columns=100, rows=30)
    term.submit("/mouse off")
    term.wait_for("Mouse off.")
    assert term.alt_screen and not term.mouse_reporting
    term.submit("/mouse on")
    term.wait_for("Mouse on.")
    assert term.mouse_reporting


def test_exit_gives_back_the_screen_and_the_mouse(hx: HX, stub: Stub) -> None:
    """ctrl+d leaves the alternate screen and turns mouse reporting off, so the
    shell gets its own screen, wheel and selection back."""
    stub.script(say("Bye for now."))
    term = hx.tui(columns=100, rows=30)
    term.submit("hello")
    term.wait_for("Bye for now.")
    term.press("ctrl+d")
    assert term.wait_exit() == 0
    assert not term.alt_screen
    assert term.mouse_modes == set(), "every mouse mode turned off"
    screen = term.text()
    term.snapshot("after exit")
    assert "Bye for now." not in screen and "Ask HX…" not in screen
