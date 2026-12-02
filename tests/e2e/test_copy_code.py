"""Copying a command out of an answer: every code block has a number, and /copy takes it
exactly as it was written - never as the screen wraps, indents and pads it."""

from __future__ import annotations

from tests.e2e.conftest import HX
from tests.e2e.stub import Stub, call, say

LIFECYCLE = """cat > lifecycle.json <<'EOF'
{
  "Rules": [
    {"ID": "archive-after-30-days", "Status": "Enabled", "Filter": {"Prefix": "events/"},
     "Transitions": [{"Days": 30, "StorageClass": "GLACIER_IR"}]}
  ]
}
EOF
aws s3api put-bucket-lifecycle-configuration --bucket acme-analytics-archive --lifecycle-configuration file://lifecycle.json --profile prod-admin --region eu-west-1"""

AWS = (
    "aws s3 cp s3://acme-data-lake-prod/raw/events/2026/11/ s3://acme-analytics-archive/events/2026-11/ "
    '--recursive --exclude "*" --include "*/orders/*.parquet" --storage-class GLACIER_IR '
    "--sse aws:kms --sse-kms-key-id alias/analytics-archive --profile prod-readonly --region eu-west-1"
)

VERSIONING = """for bucket in acme-data-lake-prod acme-analytics-archive; do
  aws s3api get-bucket-versioning \\
    --bucket "$bucket" \\
    --profile prod-readonly \\
    --query Status --output text
done"""

FIRST = f"First, archive anything under `events/` after 30 days:\n\n```bash\n{LIFECYCLE}\n```"
SECOND = (
    f"Copy November's orders into the archive bucket:\n\n```bash\n{AWS}\n```\n\n"
    f"Then check that versioning is on for both buckets:\n\n```bash\n{VERSIONING}\n```"
)


def test_copy_takes_a_code_block_exactly_as_written(hx: HX, stub: Stub) -> None:
    """Two replies, three blocks: each is tagged with the number /copy knows it by, the
    numbers carry on from one reply to the next, and what lands on the clipboard is the
    block's source - a heredoc whose terminator still starts its line, a backslash with
    nothing after it - not the rows the screen drew."""
    stub.script(say(FIRST), say(SECOND))
    term = hx.tui(columns=100, rows=44)
    term.submit("set up a lifecycle rule on the archive bucket")
    term.wait_for("/copy 1")
    term.submit("now copy november's orders there and check versioning on both buckets")
    term.wait_for("/copy 3")
    term.settle()
    term.snapshot("h-tags")
    screen = term.text()
    assert "/copy 2" in screen and "/copy 3" in screen
    assert "--region eu-west-1" in screen, "the long command wraps rather than being cut"

    # Bare /copy asks, offering the last reply's blocks and the reply whole.
    term.submit("/copy")
    term.wait_for("Copy from the last reply")
    term.settle()
    term.snapshot("h-picker")
    picker = term.text()
    assert "for bucket in acme-data-lake-prod" in picker and "6 lines" in picker
    assert "The whole reply, as written" in picker and "enter copy" in picker
    assert "cat > lifecycle.json" not in picker, "only the last reply's blocks are offered"

    term.press("down")
    term.press("enter")
    term.wait_for("Copied code block 3 (bash, 6 lines)")
    term.settle()
    term.snapshot("h-copied")
    assert hx.clipboard.read_text() == VERSIONING

    # Any block in the session by its number, the heredoc intact.
    term.submit("/copy 1")
    term.wait_for("Copied code block 1 (bash, 9 lines)")
    assert hx.clipboard.read_text() == LIFECYCLE

    term.submit("/copy 2")
    term.wait_for("Copied code block 2 (bash, 1 line)")
    assert hx.clipboard.read_text() == AWS

    term.submit("/copy all")
    term.wait_for("Copied the last reply")
    assert hx.clipboard.read_text() == SECOND

    term.submit("/copy 9")
    term.wait_for("There is no code block 9. They run from 1 to 3.")
    assert hx.clipboard.read_text() == SECOND, "a bad number copies nothing"


INSTALL_THEN_CLEAN = (
    "1. Install it:\n\n   ```bash\n   npm i foo\n   ```\n\n"
    "2. Then clean up:\n\n   > ```bash\n   > make clean\n   > ```\n\n"
    "Last, wipe the build:\n\n```bash\nrm -rf build\n```"
)


def test_a_code_block_inside_a_list_or_a_quote_has_its_own_number(hx: HX, stub: Stub) -> None:
    """A fence nested in a list item, or in a quote inside one, is tagged and counted like
    any other, so the number on the screen is the block /copy takes - and the blocks of the
    next reply carry on from the right number."""
    stub.script(say(INSTALL_THEN_CLEAN), say("And to check it:\n\n```bash\nnpm ls foo\n```"))
    term = hx.tui(columns=90, rows=44)
    term.submit("how do I set foo up?")
    term.wait_for("rm -rf build")
    term.settle()
    term.snapshot("nested-tags")
    rows = term.lines()

    def tagged(code: str) -> str:
        """The tag on the head row of the block that holds `code`."""
        at = next(i for i, row in enumerate(rows) if code in row)
        return next(row for row in reversed(rows[:at]) if "bash" in row)

    assert "/copy 1" in tagged("npm i foo")
    assert "/copy 2" in tagged("make clean")
    assert "/copy 3" in tagged("rm -rf build")

    for number, code in [(1, "npm i foo"), (2, "make clean"), (3, "rm -rf build")]:
        term.submit(f"/copy {number}")
        term.wait_for(f"Copied code block {number} (bash, 1 line)")
        assert hx.clipboard.read_text() == code

    term.submit("and to check it?")
    term.wait_for("/copy 4")
    term.submit("/copy 4")
    term.wait_for("Copied code block 4 (bash, 1 line)")
    assert hx.clipboard.read_text() == "npm ls foo"


DEEP = (
    "def settings():\n"
    "    return {\n"
    "        'feeds': [\n"
    "            'https://feeds.example.com/archive/2026/november/orders-and-returns-by-region.json',\n"
    "            'a' + ' bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb cc dd ee',\n"
    "        ],\n"
    "    }"
)


def test_a_deeply_indented_long_line_wraps_whole(hx: HX, stub: Stub) -> None:
    """A long token under a deep indent wraps onto as many rows as it needs, each inside
    the block: no row of only spaces, and no row so wide the screen cuts it."""
    stub.script(say(f"Here it is:\n\n```python\n{DEEP}\n```"))
    term = hx.tui(columns=60, rows=40)
    term.submit("write the settings")
    term.wait_for("/copy 1")
    term.settle()
    term.snapshot("deep-wrap")
    rows = term.lines()
    start = next(i for i, row in enumerate(rows) if "python" in row)
    end = next(i for i, row in enumerate(rows) if "}" in row and i > start)
    body = rows[start + 1 : end + 1]
    assert all(row.strip() for row in body), f"a row of only spaces:\n{chr(10).join(body)}"
    joined = "".join(row.strip() for row in body)
    assert "https://feeds.example.com/archive/2026/november/orders-and-returns-by-region.json" in (
        joined
    ), f"the URL was cut:\n{chr(10).join(body)}"
    assert "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbccddee" in (
        joined.replace(" ", "")
    ), f"the second line was cut:\n{chr(10).join(body)}"


def test_copy_offers_the_blocks_of_the_reply_it_would_copy(hx: HX, stub: Stub) -> None:
    """When the last model call said nothing but blank lines, the last reply is the one
    before it: /copy offers that reply's blocks, not none. Typing a block's number picks
    that block, even when another block's code has the same digit in it."""
    stub.script(
        call(
            "Bash",
            "Two steps:\n\n```bash\naws s3 ls s3://acme-2026\n```\n\n```bash\necho done\n```",
            command="true",
        ),
        say("\n\n"),
    )
    term = hx.tui("--mode", "bypass", columns=100, rows=40)
    term.submit("list the bucket")
    term.wait_for("/copy 2")
    term.settle()
    term.submit("/copy")
    term.wait_for("Copy from the last reply")
    term.settle()
    term.snapshot("picker-after-blank")
    assert "echo done" in term.text()
    term.type("2")
    # The screen was quiet before the key, so settling alone can read the
    # picker before HX has filtered it: wait for the filter, then for calm.
    # A number picks that block, not every block with a 2 in it.
    term.wait_for(lambda s: "aws s3 ls" not in s and "echo done" in s)
    term.settle()
    assert "aws s3 ls" not in term.text(), "the filter held"
    term.press("enter")
    term.wait_for("Copied code block 2 (bash, 1 line)")
    assert hx.clipboard.read_text() == "echo done"
