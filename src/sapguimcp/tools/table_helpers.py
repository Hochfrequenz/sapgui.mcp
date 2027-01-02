"""Shared helpers for reading SAP GUI desktop table controls (type 80).

Centralises the scroll-with-re-find logic that prevents COM
``RPC_E_SERVERFAULT`` (0x80010105) errors on tab-hosted
``GuiTableControl`` widgets.  See #387.

The critical pattern (from SAP community best practice): after changing
``VerticalScrollbar.Position``, the table control must be **re-found** via
``findById`` because the COM cell references become stale when the scrollbar
position changes and SAP reloads the table contents.

Reference: https://simpleexcelvba.com/how-to-automate-scrolling-in-sap-table/
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, Literal, cast

from sapguimcp.backend.desktop._com_thread import _RPC_E_DISCONNECTED, _get_com_error_code
from sapguimcp.tools.desktop_wait_predicates import find_tab_page, find_table_control_below

if TYPE_CHECKING:
    from sapguimcp.lang.text import Text

logger = logging.getLogger(__name__)

ColumnKeys = Literal["title", "name"]
"""Which column property keys the row dicts: the displayed ``Title`` (language-dependent, falls back to the
``Name`` when a column has no title) or the technical ``Name`` (``DD03D-FIELDNAME``, language-independent)."""


def _find_table_control_info(
    session: Any, flatten_fn: Any, column_keys: ColumnKeys = "title", tab_labels: tuple[str, ...] | None = None
) -> tuple[str, list[str], int, int] | None:
    """Locate the first GuiTableControl (type 80) and return its metadata.

    ``column_keys`` selects the column keys, see :data:`ColumnKeys`.

    Returns ``(element_id, column_titles, row_count, visible_row_count)``
    or ``None`` if no table control is found. With ``tab_labels``, only a table control below the tab page with one
    of these texts counts.
    """
    wnd = session.find_by_id("wnd[0]")
    tree = cast(Any, wnd).dump_tree()
    flat = flatten_fn(tree)

    if tab_labels is not None:
        tab_page = find_tab_page(flat, tab_labels)
        below = None if tab_page is None else find_table_control_below(flat, tab_page)
        flat = [] if below is None else [below]

    for elem in flat:
        if elem.type_as_number != 80:
            continue
        tc = session.find_by_id(elem.id)
        raw: Any = getattr(tc, "com", getattr(tc, "_com", tc))
        if column_keys == "name":
            col_titles = [raw.Columns(c).Name for c in range(raw.Columns.Count)]
        else:
            col_titles = [raw.Columns(c).Title or raw.Columns(c).Name for c in range(raw.Columns.Count)]
        return elem.id, col_titles, raw.RowCount, raw.VisibleRowCount
    return None


def _get_raw_tc(session: Any, element_id: str) -> Any:
    """Re-find a table control by ID and return the raw COM object.

    This **must** be called after every scrollbar position change to get
    fresh cell references.
    """
    tc = session.find_by_id(element_id)
    return getattr(tc, "com", getattr(tc, "_com", tc))


_CELL_ID_SUFFIX = re.compile(r"\[(\d+),(\d+)\]$")  # table control cell ids end in [column,row] (page-relative)
_TYPE_CHECKBOX = 42  # GuiCheckBox
_CHECKED = "X"


def _read_visible_page_from_tree(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    session: Any, element_id: str, col_titles: list[str], count: int, flatten_fn: Any, read_checkboxes: bool = False
) -> list[dict[str, str]] | None:
    """Read *count* visible rows with one ``dump_tree()`` call instead of two COM calls per cell (#928).

    Cells are recognised by their ``[column,row]`` id suffix. Returns ``None`` when the dump contains no cells or
    fewer than *count* rows (e.g. a page that was not repainted yet), or fails, so the caller can fall back to
    ``_read_visible_page``. As there, a missing cell within a row leaves its column out of that row. A lost COM
    connection is not swallowed. A checkbox has no text: with ``read_checkboxes`` its state is read (one COM call per
    checkbox) and the cell holds ``"X"`` when it is checked, ``""`` otherwise.
    """
    try:
        tree = session.find_by_id(element_id).dump_tree()
        cells: dict[tuple[int, int], str] = {}
        for elem in flatten_fn(tree):
            match = _CELL_ID_SUFFIX.search(elem.id)
            if match:
                text = elem.text
                if read_checkboxes and elem.type_as_number == _TYPE_CHECKBOX:
                    text = _CHECKED if session.find_by_id(elem.id).selected else ""
                cells[(int(match.group(2)), int(match.group(1)))] = text
    except Exception as exc:  # pylint: disable=broad-exception-caught
        if _get_com_error_code(exc) == _RPC_E_DISCONNECTED:
            raise
        logger.warning("Table control tree dump failed, falling back to per-cell reads", exc_info=True)
        return None
    if len({row for row, _column in cells if row < count}) < count:
        logger.warning(
            "Table control dump has %d of %d expected rows, falling back to per-cell reads",
            len({row for row, _column in cells if row < count}),
            count,
        )
        return None
    return [{title: cells[(r, c)] for c, title in enumerate(col_titles) if (r, c) in cells} for r in range(count)]


def _read_visible_page(
    raw: Any, col_titles: list[str], count: int, read_checkboxes: bool = False
) -> list[dict[str, str]]:
    """Read *count* visible rows from a freshly-found table control (checkboxes as in the tree reader above)."""
    rows: list[dict[str, str]] = []
    for r in range(count):
        row_data: dict[str, str] = {}
        for c, title in enumerate(col_titles):
            try:
                cell = raw.GetCell(r, c)
                if read_checkboxes and getattr(cell, "Type", "") == "GuiCheckBox":
                    row_data[title] = _CHECKED if cell.Selected else ""
                else:
                    row_data[title] = cell.Text
            except Exception:  # pylint: disable=broad-exception-caught
                pass
        rows.append(row_data)
    return rows


def read_table_control(session: Any, flatten_fn: Any, column_keys: ColumnKeys = "title") -> list[dict[str, str]]:
    """Read the first GuiTableControl's visible page (no scrolling).

    For tables that fit on one page this returns all rows.  For larger
    tables only the currently visible rows are returned.
    """
    info = _find_table_control_info(session, flatten_fn, column_keys)
    if info is None:
        return []
    element_id, col_titles, total, visible = info
    readable = min(total, visible)
    page = _read_visible_page_from_tree(session, element_id, col_titles, readable, flatten_fn)
    if page is not None:
        return page
    raw = _get_raw_tc(session, element_id)
    return _read_visible_page(raw, col_titles, readable)


def read_table_control_all_rows(
    session: Any, flatten_fn: Any, read_checkboxes: bool = False, column_keys: ColumnKeys = "title"
) -> list[dict[str, str]]:
    """Read ALL rows from the first GuiTableControl, scrolling as needed.

    ``column_keys="name"`` keys the rows by the technical column ``Name`` instead of the language-dependent
    ``Title`` (default).

    With ``read_checkboxes``, checkbox cells (e.g. the key flag of an SE11 field list) hold ``"X"`` when checked.

    After each ``VerticalScrollbar.Position`` change the table control is
    **re-found** via ``findById`` so that the COM cell references are fresh.
    This is the SAP-recommended pattern and avoids the
    ``RPC_E_SERVERFAULT`` (0x80010105) crash.  See #387.
    """
    info = _find_table_control_info(session, flatten_fn, column_keys)
    if info is None:
        return []
    return _read_rows(session, flatten_fn, info, read_checkboxes)


def read_tab_table_rows(
    session: Any, flatten_fn: Any, tab_labels: tuple[str, ...], read_checkboxes: bool = False
) -> list[dict[str, str]] | None:
    """All rows of the table control of the tab with one of ``tab_labels``, or None if that tab shows none.

    None means that the tab is not the one on the screen, or not yet: the table control that may be there belongs to
    another tab (#1245). An empty list is a tab that is up and lists nothing.
    """
    info = _find_table_control_info(session, flatten_fn, tab_labels=tab_labels)
    if info is None:
        return None
    return _read_rows(session, flatten_fn, info, read_checkboxes)


def _read_rows(
    session: Any, flatten_fn: Any, info: tuple[str, list[str], int, int], read_checkboxes: bool
) -> list[dict[str, str]]:
    """All rows of the table control described by ``info`` (see ``_find_table_control_info``), scrolling as needed."""
    element_id, col_titles, total, visible = info

    if total <= visible:
        page = _read_visible_page_from_tree(session, element_id, col_titles, total, flatten_fn, read_checkboxes)
        if page is not None:
            return page
        raw = _get_raw_tc(session, element_id)
        return _read_visible_page(raw, col_titles, total, read_checkboxes)

    rows: list[dict[str, str]] = []
    first_row = 0  # index of the first row the control shows
    scrolled = False
    while len(rows) < total:
        # Re-find the table control to get fresh cell references
        raw = _get_raw_tc(session, element_id)
        # SAP does not scroll past the last full page: the control then shows rows that were read already. They are
        # skipped, so that the rows after the last full page are not lost and none is read twice.
        already_read = len(rows) - first_row
        if already_read < 0:
            logger.warning(
                "Table control page starts at row %d, after the first unread row %d: stopping at %d of %d rows",
                first_row,
                len(rows),
                len(rows),
                total,
            )
            break
        readable = min(visible, total - first_row)
        page = _read_visible_page_from_tree(session, element_id, col_titles, readable, flatten_fn, read_checkboxes)
        if page is None:
            page = _read_visible_page(raw, col_titles, readable, read_checkboxes)
        new_rows = page[already_read:]
        if not new_rows:
            break
        rows.extend(new_rows)
        if len(rows) >= total:
            break
        try:
            raw.VerticalScrollbar.Position = len(rows)
            scrolled = True
            first_row = int(_get_raw_tc(session, element_id).VerticalScrollbar.Position)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("Scrollbar position change failed", extra={"position": len(rows)})
            break

    # Scroll back to top
    if scrolled:
        try:
            raw = _get_raw_tc(session, element_id)
            raw.VerticalScrollbar.Position = 0
        except Exception:  # pylint: disable=broad-exception-caught
            pass
    return rows


def tabs_not_read_warning(tabs: list[str]) -> str:
    """The warning of a lookup entry for tabs that could not be selected (#1241) or did not come up (#1245)."""
    return (
        "These tabs could not be selected or did not come up: "  # lang-ok: our own message
        f"{', '.join(tabs)}. What they hold may be missing from this result: an empty list, an empty value or false "
        "there says nothing about the object."
    )


def name_column_missing(rows: list[dict[str, str]], column: Text) -> bool:
    """Whether a table has rows with content but none of them has the name column, i.e. the column was not found.

    Rows without any content are no entries: they do not count.
    """
    filled_rows = [row for row in rows if any(cell.strip() for cell in row.values())]
    return bool(filled_rows) and all(column.first_key(row) is None for row in filled_rows)


def name_column_warning(tabs: list[str]) -> str:
    """The warning of a lookup entry for tabs whose name column was not found (#1239)."""
    return (
        f"The name column was not found on these tabs: {', '.join(tabs)}. "  # lang-ok: our own message
        "Their entries are missing from this result."
    )


def columns_missing(rows: list[dict[str, str]], columns: dict[str, Text]) -> list[str]:
    """The names (keys of ``columns``) of the columns that none of ``rows`` has. Without rows none is missing."""
    return [name for name, title in columns.items() if rows and all(title.first_key(row) is None for row in rows)]


def columns_not_found_warning(columns: list[str]) -> str:
    """The warning for columns that were not found: their values are missing from the result (#1242)."""
    return (
        f"These columns were not found: {', '.join(columns)}. "  # lang-ok: our own message
        "Their values are missing from this result: an empty value, 0, false or 'public' there says nothing about "
        "what SAP holds."
    )
