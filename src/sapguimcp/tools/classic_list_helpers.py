"""Read a columnar classic list (``WRITE`` output) from the desktop session as a table.

Some transactions show their result as a classic list instead of an ALV grid, e.g. the SM37 job overview on SAP ERP
6.0: a header line, then one line per entry that starts with a selection checkbox, then a summary line. SAP GUI shows
such a list as ``GuiLabel`` / ``GuiCheckBox`` elements whose ids carry their position, ``lbl[column,row]`` and
``chk[column,row]``, so the columns of the header line can be matched to the cells of the entries by position.
"""

from __future__ import annotations

import logging
import re
from itertools import pairwise
from typing import Any

from sapguimcp.models import TableData
from sapguimcp.models.sap_results import TableRow

logger = logging.getLogger(__name__)

__all__ = ["read_classic_list_table"]

_POSITIONED = re.compile(r"/(lbl|chk)\[(\d+),(\d+)\]$")


# Pages overlap by this many lines: the page size also counts lines that are no data (the list header), so stepping by
# the full page size could skip lines. Lines are keyed by their absolute row, so the overlap costs nothing.
_PAGE_OVERLAP = 4
_H_OVERLAP = 25  # columns two horizontal slices share, so that no label falls between them


def _scroll_positions(maximum: int, page_size: int) -> list[int]:
    """The vertical scroll positions to read a list from: its top, then overlapping pages up to ``maximum``."""
    positions = [0]
    if maximum > 0 and page_size > 0:
        step = max(page_size - _PAGE_OVERLAP, 1)
        positions += [*range(step, maximum + 1, step), maximum]
    return positions


def _cells(usr: Any) -> tuple[dict[int, dict[int, str]], dict[int, str]]:
    """The labels of the screen by row and column, and the ids of the checkboxes by row (one ``dump_tree()``)."""
    labels: dict[int, dict[int, str]] = {}
    checkboxes: dict[int, str] = {}
    for elem in usr.dump_tree():
        match = _POSITIONED.search(elem.id)
        if not match:
            continue
        column, row = int(match.group(2)), int(match.group(3))
        if match.group(1) == "chk":
            checkboxes[row] = str(elem.id)
        else:
            labels.setdefault(row, {})[column] = str(elem.text)
    return labels, checkboxes


def _header(labels: dict[int, dict[int, str]], header_titles: tuple[str, ...]) -> tuple[int, dict[int, str]] | None:
    """The row of the column titles and its titles by column: the first row that has one of ``header_titles``."""
    wanted = {title.lower() for title in header_titles}
    for row in sorted(labels):
        titles = {column: text.strip() for column, text in labels[row].items() if text.strip()}
        if any(text.lower() in wanted for text in titles.values()):
            seen: dict[str, int] = {}
            for column in sorted(titles):  # two columns with the same title must not collide in an entry
                seen[titles[column]] = seen.get(titles[column], 0) + 1
                if seen[titles[column]] > 1:
                    titles[column] = f"{titles[column]} ({seen[titles[column]]})"
            return row, titles
    return None


def _entry(cells: dict[int, str], titles: dict[int, str]) -> dict[str, str]:
    """One entry by column title: each cell belongs to the last title that starts at or before its column."""
    starts = sorted(titles)
    entry = {titles[start]: "" for start in starts}
    for column in sorted(cells):
        owner = [start for start in starts if start <= column]
        if owner:
            title = titles[owner[-1]]
            entry[title] = (
                (entry[title] + " " + cells[column].strip()).strip() if entry[title] else cells[column].strip()
            )
    return entry


def read_classic_list_table(session: Any, header_titles: tuple[str, ...], max_rows: int) -> TableData:
    """Read the classic list on screen as a table (run on the COM thread). Empty if the screen has no such list.

    ``header_titles`` are titles the header line is recognised by (compared ignoring case). Entries are the lines
    below the header that start with a checkbox. The header must be on the first page. A list taller than the
    window is read page by page with the vertical scrollbar (a line's absolute row is the scroll position plus its
    screen row); the scrollbar is reset afterwards.
    """
    usr = session.find_by_id("wnd[0]/usr")
    scrollbar = getattr(usr, "vertical_scrollbar", None)
    maximum = max(int(scrollbar.maximum), 0) if scrollbar is not None else 0
    page_size = max(int(scrollbar.page_size), 1) if scrollbar is not None else 0

    titles: dict[int, str] | None = None
    header_line = -1  # absolute row of the header line
    more_than_returned = False  # the list holds more entries than ``max_rows``
    entries: dict[int, dict[str, str]] = {}
    positions = _scroll_positions(maximum, page_size)
    try:
        pages = list(dict.fromkeys(positions))
        for page_index, wanted in enumerate(pages):
            if scrollbar is not None and maximum > 0:
                scrollbar.position = wanted  # always, so a list that starts scrolled is read from its top
            offset = int(scrollbar.position) if scrollbar is not None and maximum > 0 else 0  # SAP clamps: where it is
            labels, checkboxes = _cells(usr)
            checkbox_rows = set(checkboxes)
            if titles is None:
                header = _header(labels, header_titles)
                if header is None:
                    break  # the header is on the first page; a list without one is not scanned page by page
                header_row, titles = header
                header_line = offset + header_row
                logger.debug("Classic list header at row %d: %s", header_row, titles)
            for row in sorted(checkbox_rows):
                # only the lines below the header are entries (the selection above it has checkboxes as well)
                if row in labels and offset + row > header_line and (offset + row) not in entries:
                    entries[offset + row] = _entry(labels[row], titles)
            if len(entries) >= max_rows:
                more_than_returned = len(entries) > max_rows or page_index < len(pages) - 1
                break
    finally:
        if scrollbar is not None and maximum > 0:
            try:
                scrollbar.position = 0
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug("Could not reset the scrollbar of the classic list", exc_info=True)

    if titles is None:
        return TableData(success=True, headers=[], rows=[])
    ordered = [entries[row] for row in sorted(entries)][:max_rows]
    headers = [titles[column] for column in sorted(titles)]
    rows = [TableRow(row=index, data=entry) for index, entry in enumerate(ordered, start=1)]
    return TableData(success=True, headers=headers, rows=rows, total_rows=len(rows), truncated=more_than_returned)


def select_first_classic_list_entry(session: Any, header_titles: tuple[str, ...]) -> bool:
    """Tick the checkbox of the first entry on the screen below the header line (COM thread). False if there is none.

    For actions that work on the selected entries, e.g. the job log of SM37 on SAP ERP 6.0. Only the entries that are
    on screen are considered; a list is shown from its top when it is opened.
    """
    usr = session.find_by_id("wnd[0]/usr")
    labels, checkboxes = _cells(usr)
    header = _header(labels, header_titles)
    if header is None:
        return False
    header_row, _titles = header
    for row in sorted(checkboxes):
        if row > header_row and row in labels:
            session.find_by_id(checkboxes[row]).selected = True
            return True
    return False


def _fixed_header_rows(first_page: dict[int, str], scrolled_page: dict[int, str], offset: int) -> int:
    """The number of rows at the top of the window that do not scroll: they read the same on a page scrolled by
    ``offset``, although a scrolled row there would show the line ``offset`` rows further down.

    A row whose text is also that line further down is a list line that merely repeats, not a header. Counted up to
    the last header row that has text, so that rows which happen to be blank on both pages are not taken for one.
    """
    last_row = max(first_page, default=-1)
    fixed = 0
    for row in range(last_row + 1):
        text = first_page.get(row, "")
        if scrolled_page.get(row, "") != text:
            break
        if text:
            if first_page.get(offset + row, "") == text:
                break  # the scrolled line at this row: a repeated list line, not a header
            fixed = row + 1
    return fixed


def _horizontally_fixed_labels(slices: list[dict[int, dict[int, str]]]) -> dict[int, dict[int, str]]:
    """The labels that do not scroll horizontally, by row and screen column: the list header (title line, selection
    summary) and fixed left key columns (``SET LEFT SCROLL-BOUNDARY`` / ``NO-SCROLLING``).

    SAP GUI keeps them in place while the rest of the list scrolls, so the same label (same column, same text) is
    on screen in every slice (live-checked on the job overview, where the job name column and the header stay while
    the other columns scroll). Counting each slice's copy of such a label as a part of a wider line would repeat its
    text. A scrolling label cannot read the same in every slice, except a uniform character run that reaches the
    right edge of what is shown (e.g. a line of dashes): that one is not taken for a fixed label.
    """
    if len(slices) < 2:
        return {}
    # the window width is not the scrollbar's page size (live: 11 on a list in a window of ~60 columns): take the
    # right edge of the widest label seen
    edge = max(
        (column + len(text) for one in slices for cells in one.values() for column, text in cells.items()), default=0
    )
    fixed: dict[int, dict[int, str]] = {}
    for row, cells in slices[0].items():
        for column, text in cells.items():
            stripped = text.strip()
            if not stripped or any(other.get(row, {}).get(column) != text for other in slices[1:]):
                continue
            if column + len(text) >= edge and len(stripped) > 1 and len(set(stripped)) == 1:
                continue
            fixed.setdefault(row, {})[column] = text
    return fixed


def _horizontal_positions(maximum: int, step: int) -> list[int]:
    """The horizontal scroll positions to read a list from, ``maximum`` (> 0) being the last one.

    Two of them are always one column apart; where the steps alone give no such pair, position 1 is read as well.
    A scrolling label is taken for a fixed one if the same text is on its screen column in every slice. Equal values
    spaced like the positions do that (``maximum`` apart with two positions, a step apart with more; #1198, #1259).
    With such a pair it takes equal labels that start in neighbouring columns, which is assumed not to happen. It can:
    adjacent one-character values may still be taken for fixed ones.
    """
    positions = list(dict.fromkeys([0, *range(step, maximum + 1, step), maximum]))
    if all(right - left > 1 for left, right in pairwise(positions)):
        positions.insert(1, 1)
    return positions


def _labels_across_width(usr: Any) -> dict[int, dict[int, str]]:
    """The labels of the screen by row and *absolute* column, also those right of the window (one slice per step).

    SAP GUI shows a window-sized part of a list: a label that reaches over the window edge holds only its visible
    part. The horizontal scrollbar is moved over the list in overlapping slices; a label of a slice starts at the
    slice's scroll position plus its column, and the parts of one label seen in several slices are put together.
    Labels that do not scroll (the list header, fixed left key columns) are read once, at their screen column.
    The scrollbar is reset afterwards. A list that fits the window is read as it is.
    """
    scrollbar = getattr(usr, "horizontal_scrollbar", None)
    maximum = max(int(scrollbar.maximum), 0) if scrollbar is not None else 0
    if scrollbar is None or maximum == 0:
        return _cells(usr)[0]
    page_size = max(int(scrollbar.page_size), 1)
    step = max(page_size - _H_OVERLAP, page_size // 2, 1)
    slices: list[tuple[int, dict[int, dict[int, str]]]] = []
    try:
        for wanted in _horizontal_positions(maximum, step):
            scrollbar.position = wanted
            slices.append((int(scrollbar.position), _cells(usr)[0]))  # SAP clamps: use where it really is
    finally:
        try:
            scrollbar.position = 0
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("Could not reset the horizontal scrollbar of the classic list", exc_info=True)
    fixed = _horizontally_fixed_labels([cells for _, cells in slices])
    parts: dict[int, list[tuple[int, str]]] = {}
    for offset, cells_by_row in slices:
        for row, cells in cells_by_row.items():
            moving = {column: text for column, text in cells.items() if column not in fixed.get(row, {})}
            parts.setdefault(row, []).extend((offset + column, text) for column, text in moving.items())
    labels: dict[int, dict[int, str]] = {}
    for row, pieces in parts.items():
        merged: list[tuple[int, str]] = []
        for start, text in sorted(pieces, key=lambda piece: piece[0]):
            if merged and start < merged[-1][0] + len(merged[-1][1]):  # overlaps the label before: the same label
                first, joined = merged[-1]
                merged[-1] = (first, joined + text[first + len(joined) - start :])
            else:
                merged.append((start, text))
        labels[row] = {**dict(merged), **fixed.get(row, {})}
    return labels


def read_classic_list_lines(session: Any, max_lines: int, wide: bool = False) -> list[str]:
    """Read the text of the classic list on screen line by line (COM thread): the cells of a line joined by a space.

    A list taller than the window is read page by page with the vertical scrollbar, which is reset afterwards.
    Lines without text are skipped. For lists that are plain text (e.g. the job log), not columns. A header above
    the scrolled area (e.g. the box at the top of an ST22 dump) stays on screen while the list scrolls: it is read
    from the first page only (#1156).
    """
    usr = session.find_by_id("wnd[0]/usr")
    scrollbar = getattr(usr, "vertical_scrollbar", None)
    maximum = max(int(scrollbar.maximum), 0) if scrollbar is not None else 0
    page_size = max(int(scrollbar.page_size), 1) if scrollbar is not None else 0
    positions = _scroll_positions(maximum, page_size)
    lines: dict[int, str] = {}
    first_page: dict[int, str] | None = None
    fixed_rows: int | None = None  # rows of the header above the scrolled area, known from the second page on
    try:
        for wanted in dict.fromkeys(positions):
            if scrollbar is not None and maximum > 0:
                scrollbar.position = wanted
            offset = int(scrollbar.position) if scrollbar is not None and maximum > 0 else 0
            labels = _labels_across_width(usr) if wide else _cells(usr)[0]
            page = {
                row: " ".join(cells[column].strip() for column in sorted(cells) if cells[column].strip())
                for row, cells in labels.items()
            }
            if first_page is None:
                first_page = page
            elif fixed_rows is None and offset > 0:
                fixed_rows = _fixed_header_rows(first_page, page, offset)
            for row, text in page.items():
                if offset > 0 and row < (fixed_rows or 0):
                    continue  # the fixed header again, not the list line at this position
                if text and (offset + row) not in lines:
                    lines[offset + row] = text
            if len(lines) >= max_lines:
                break
    finally:
        if scrollbar is not None and maximum > 0:
            try:
                scrollbar.position = 0
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug("Could not reset the scrollbar of the classic list", exc_info=True)
    return [lines[index] for index in sorted(lines)][:max_lines]
