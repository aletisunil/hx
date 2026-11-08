"""A long shell command in the transcript: wrapped rather than cut, a collapsed one stopped
after a few rows - but never at the cost of what is said about it."""

from __future__ import annotations

from tests.e2e.conftest import HX
from tests.e2e.stub import Stub, call, say
from tests.e2e.terminal import Terminal

FIRST = (
    "aws s3 sync s3://acme-data-lake-prod/raw/events/2026/11/ ./events/ --exclude '*' "
    "--include '*/orders/*.parquet' --include '*/returns/*.parquet' --include '*/refunds/*.parquet' "
    "--exact-timestamps --size-only --no-progress --only-show-errors --profile prod-readonly "
    "--region eu-west-1 --endpoint-url https://s3.eu-west-1.amazonaws.com"
)
SCRIPT = (
    f"{FIRST}\n"
    "for bucket in acme-data-lake-prod acme-analytics-archive; do\n"
    '    aws s3api get-bucket-versioning --bucket "$bucket" --profile prod-readonly '
    "--region eu-west-1 --query Status --output text --no-cli-pager\n"
    "done"
)


def _row(term: Terminal, text: str) -> int:
    return next(i for i, row in enumerate(term.lines()) if text in row)


def test_a_long_command_keeps_its_notes_and_its_shape(hx: HX, stub: Stub) -> None:
    """Collapsed, a command too long for three rows is cut short - but `background`, its
    timeout and the count of lines not shown stay on screen. Expanded, a wrapped row of an
    indented line starts in past that line's own text, so it never reads as a line of its
    own."""
    stub.script(call("Bash", command=SCRIPT, run_in_background=True, timeout=90), say("Syncing."))
    term = hx.tui("--mode", "bypass", columns=80, rows=40)
    term.submit("sync november's events")
    term.wait_for("Syncing.")
    term.settle()
    term.snapshot("collapsed long command")
    collapsed = term.text()
    assert "…" in collapsed, "a command this long is cut short, collapsed"
    assert "background" in collapsed, f"the background note was cut:\n{collapsed}"
    assert "+3 lines  (timeout 90s)  background" in collapsed, collapsed

    term.press("ctrl+o")
    term.wait_for("done")
    term.settle()
    term.snapshot("expanded long command")
    rows = term.lines()
    at = _row(term, "aws s3api get-bucket-versioning")
    text_column = rows[at].index("aws s3api")
    wrapped = rows[at + 1]
    assert "done" not in wrapped, "the indented line is long enough to wrap"
    column = len(wrapped) - len(wrapped.lstrip())
    assert column > text_column, f"wrapped row at {column}, its line at {text_column}:\n" + (
        "\n".join(rows[at - 1 : at + 3])
    )
    assert "--no-cli-pager" in "".join(rows[at : at + 3]), "the indented line wraps whole"

    # The first line's wrapped rows also start in past the script's other lines.
    loop = _row(term, "for bucket in")
    script_column = rows[loop].index("for bucket")
    first = _row(term, "$ aws s3 sync")
    for row in rows[first + 1 : loop]:
        hang = len(row) - len(row.lstrip())
        assert hang > script_column, f"wrapped row at {hang}, the script at {script_column}:\n{row}"

    # The notes go with what came back, not on a row that reads as part of the command.
    said = _row(term, "(timeout 90s)")
    assert said > _row(term, "done"), "the notes are under the command"
    assert "⎿" in rows[said] and "background" in rows[said], rows[said]
    assert "+3 lines" not in term.text(), "expanded, every line is shown"


def test_a_long_one_line_command_wraps_under_itself(hx: HX, stub: Stub) -> None:
    """A command of one line has no other lines to be taken for, so its wrapped rows stay
    right under its text. Its notes still go with what came back once it is expanded."""
    stub.script(call("Bash", command=FIRST, timeout=90), say("Synced."))
    term = hx.tui("--mode", "bypass", columns=80, rows=40)
    term.submit("sync november's events")
    term.wait_for("Synced.")
    term.press("ctrl+o")
    term.wait_for("--endpoint-url")
    term.settle()
    term.snapshot("expanded one line command")
    rows = term.lines()
    first = _row(term, "$ aws s3 sync")
    text_column = rows[first].index("aws s3 sync")
    end = _row(term, "--endpoint-url")
    assert end > first, "the command is long enough to wrap"
    for row in rows[first + 1 : end + 1]:
        assert len(row) - len(row.lstrip()) == text_column, f"{text_column}:\n{row}"
    said = _row(term, "(timeout 90s)")
    assert said > end and "⎿" in rows[said], rows[said]
