/**
 * A mouse selection over the document, and what it copies.
 *
 * The selection is held in document coordinates - a row of the whole
 * document and a cell on it - not in screen coordinates, so it stays on the
 * same text while the viewport scrolls under it and while an answer grows
 * below it. Both ends are inclusive cells, the way a terminal selects.
 */

import { activeBackground, openStyles, SEGMENT_RESET } from "./ansi.ts";
import { splitCells, stripAnsi } from "./width.ts";

/** A row of the document and a cell on it. */
export type Point = readonly [row: number, column: number];

/** Where a drag started, and where it is now. */
export interface Selection {
  readonly anchor: Point;
  readonly head: Point;
}

const before = (a: Point, b: Point) => a[0] < b[0] || (a[0] === b[0] && a[1] < b[1]);

/** The selection's ends, first one first. */
export function ordered(selection: Selection): [Point, Point] {
  const { anchor, head } = selection;
  return before(head, anchor) ? [head, anchor] : [anchor, head];
}

/** Whether a press and a release on the same cell: a click, not a selection. */
export const isEmpty = (selection: Selection) =>
  selection.anchor[0] === selection.head[0] && selection.anchor[1] === selection.head[1];

/** The cells `[from, to]` of `row` that the selection covers, or `null`. */
export function span(selection: Selection, row: number, width: number): [number, number] | null {
  const [start, end] = ordered(selection);
  if (row < start[0] || row > end[0]) return null;
  const from = row === start[0] ? start[1] : 0;
  const to = row === end[0] ? end[1] : width - 1;
  return from <= to ? [from, Math.min(to, width - 1)] : null;
}

/**
 * `line` with cells `[from, to]` repainted by `paint`. The cells keep their
 * characters and lose their own colours, as a terminal's selection does; the
 * styling in force after them is opened again.
 */
export function highlight(
  line: string,
  from: number,
  to: number,
  paint: (text: string) => string,
): string {
  const [left, rest] = splitCells(line, from);
  const [middle, right] = splitCells(rest, to - from + 1);
  const passed = left + middle;
  const reopen = openStyles(passed)[0] + activeBackground(passed);
  return `${left}${SEGMENT_RESET}${paint(stripAnsi(middle))}${SEGMENT_RESET}${reopen}${right}`;
}

const leading = (text: string) => text.length - text.trimStart().length;

/**
 * The text a selection covers, one line per row. Trailing blanks go, as do
 * the blanks every line starts with - the transcript's margin and a code
 * block's indent - so a copied block pastes as it was written. The first row
 * counts as starting at the column the selection starts on.
 */
export function selectedText(selection: Selection, rows: readonly string[]): string {
  const [start, end] = ordered(selection);
  const plain = (row: number) => stripAnsi(rows[row] ?? "");
  if (start[0] === end[0]) {
    const [, rest] = splitCells(plain(start[0]), start[1]);
    return splitCells(rest, end[1] - start[1] + 1)[0].trimEnd();
  }
  const lines: string[] = [];
  for (let row = start[0]; row <= end[0]; row++) {
    let text = plain(row);
    if (row === end[0]) text = splitCells(text, end[1] + 1)[0];
    lines.push(text.trimEnd());
  }
  // The shared indent, where the first row's starts no earlier than the drag.
  const indents = lines
    .map((text, index) => (index === 0 ? Math.max(start[1], leading(text)) : leading(text)))
    .filter((_, index) => (lines[index] as string).trim() !== "");
  const indent = indents.length ? Math.min(...indents) : 0;
  const cut = lines.map((text, index) => {
    if (text.trim() === "") return "";
    return splitCells(text, index === 0 ? Math.max(start[1], indent) : indent)[1];
  });
  // Blank rows at either end are where the drag started or stopped, not text.
  let first = 0;
  let last = cut.length - 1;
  while (first <= last && cut[first] === "") first++;
  while (last >= first && cut[last] === "") last--;
  return cut.slice(first, last + 1).join("\n");
}
