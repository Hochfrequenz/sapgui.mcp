"""Desktop backend — SAP GUI Scripting (COM) automation.

Bridges the async MCP protocol to synchronous COM calls via a dedicated
ComThread.
"""

# pylint: disable=broad-exception-caught,too-many-public-methods,too-many-lines

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import re
import tempfile
import threading
import time
import weakref
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from sapsucker.login import login as _sapsucker_login

try:
    from sapsucker.components.grid import GuiGridView
except ImportError:
    GuiGridView = None  # type: ignore[misc,assignment]

from sapguimcp import lang
from sapguimcp.backend.desktop import _abap_editor
from sapguimcp.backend.desktop._com_thread import (
    _RPC_E_DISCONNECTED,
    NO_SESSION_TARGET,
    RERAISE_COM_ERRORS,
    ComThread,
    SapSessionDeadError,
    SapSessionHaltedError,
    _get_com_error_code,
    classify_login_failure,
    com_call_session,
    com_call_target,
    dead_handle_code,
    describe_com_error,
    is_dead_handle_error,
    is_server_fault_error,
    is_transient_busy_error,
)
from sapguimcp.backend.desktop._landscape import _find_landscape_path, _parse_landscape_xml
from sapguimcp.backend.desktop._session_registry import DesktopSessionRegistry
from sapguimcp.lang.schema import ConfirmButton

#: Per-async-task session ID — set by BackendManager before each tool call.
#: MUST be read on the async side (in require_session), NEVER inside a ComThread lambda.
_current_session_id: ContextVar[str | None] = ContextVar("_current_session_id", default=None)
from sapguimcp.backend.desktop._element_finder import (
    _dump_flat_tree,
    _flatten,
    find_button_by_label,
    find_checkbox_by_label,
    find_combobox_by_label,
    find_field_by_label,
    find_radio_by_label,
    find_tab_by_label,
)
from sapguimcp.backend.desktop._key_mapping import key_to_vkey
from sapguimcp.backend.desktop.types import ComTreeSnapshot
from sapguimcp.models.alv_models import ModifyCellResult, TableCellClickResult
from sapguimcp.models.base import CheckActivateResult, PopupButton, PopupInfo, PopupType
from sapguimcp.models.sap_results import (
    ButtonInfo,
    ClosePopupResult,
    DropdownFillResult,
    FieldFillError,
    FieldInfo,
    FillFormResult,
    FormField,
    FormFieldsResult,
    KeyboardResult,
    LoginResult,
    SapFieldType,
    ScreenInfo,
    ScreenText,
    SessionInfo,
    SessionStatus,
    StatusBarInfo,
    StatusBarType,
    TableData,
    TableRow,
    TransactionResult,
)
from sapguimcp.session_language import set_session_language

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from sapsucker.components.session import GuiSession

    #: modify_cell's target: column, (column, expected value) checks, current values of the row, write, read back
    _CellAccess = tuple[str, list[tuple[str, str]], dict[str, str], Callable[[str], None], Callable[[], str]]

logger = logging.getLogger(__name__)

#: Status-bar message types that mean the step failed.
_ERROR_MESSAGE_TYPES = frozenset({"E", "A", "X"})

#: How often to re-read the status bar while answering stacked popups.
_MAX_POPUP_ROUNDS = 3

#: Program of SAP's generic decision dialog (POPUP_TO_CONFIRM and friends). The activation-error
#: dialog is this screen on S/4HANA and ECC; Enter answers its default button, "Activate" (#1169).
_DECISION_POPUP_PROGRAM = "SAPLSPO1"


def _dialog_open(session: Any) -> bool:
    """True while any modal dialog (``wnd[1]`` to ``wnd[3]``) stands."""
    return any(session.find_by_id(f"wnd[{i}]", raise_error=False) is not None for i in (1, 2, 3))


def _close_dialogs_topmost(session: Any, *, answer_no: bool) -> list[str]:
    """Close the standing dialogs one at a time, topmost first, and look again after every key.

    Only the topmost window ever gets a key, and never Enter, whose default answer can be "Activate" or "Yes".
    With ``answer_no`` a dialog with a "No" button (``SPOP-OPTION2`` of SAP's standard decision popup) gets
    that button, by ID and not by text; every other dialog gets F12 (Cancel). The number of keys is bounded,
    so a dialog that ignores them may still stand afterwards (check :func:`_dialog_open`). Returns what each
    dialog got (``"no"`` or ``"cancel"``).
    """
    actions: list[str] = []
    for _ in range(_MAX_POPUP_ROUNDS + 1):
        index = next((i for i in (3, 2, 1) if session.find_by_id(f"wnd[{i}]", raise_error=False) is not None), None)
        if index is None:
            break
        no_button = session.find_by_id(f"wnd[{index}]/usr/btnSPOP-OPTION2", raise_error=False) if answer_no else None
        if no_button is not None:
            cast(Any, no_button).press()
            actions.append("no")
        else:
            cast(Any, session.find_by_id(f"wnd[{index}]")).send_v_key(12)  # F12 = Cancel
            actions.append("cancel")
    return actions


def _confirms_activation(message: str) -> bool:
    """True when ``message`` positively reports a completed activation.

    "aktiviert" is a substring of "konnte nicht aktiviert werden" and "deaktiviert", so the
    confirming fragments are only trusted when no denying fragment appears. Every registered
    language is matched (``lang.universal()``).
    """
    status_type = lang.universal().status_type
    if status_type.activation_denied.contains(message):
        return False
    return status_type.activation_confirmed.contains(message)


#: Function key hint at the end of a tooltip, e.g. "Cancel (F12)": an icon-only button has no other label.
_KEY_HINT = re.compile(r"\s*\((?:[^()+\s]+\+)*F\d{1,2}\)$")


def _is_yes_no_popup(button_labels: Sequence[str]) -> bool:
    """True when the buttons are yes and no, optionally cancel, and nothing else, in any language.

    A label is compared as a whole, without accelerator ``&``, extra blanks and a function key hint.
    """
    confirm_buttons = lang.universal().popup.confirm_buttons
    found: set[ConfirmButton] = set()
    for label in button_labels:
        cleaned = _KEY_HINT.sub("", " ".join(label.replace("&", "").split()))
        kind = next((kind for kind, text in confirm_buttons.items() if text.equals(cleaned)), None)
        if kind is None:
            return False
        found.add(kind)
    return {ConfirmButton.YES, ConfirmButton.NO} <= found


def _classify_popup(title: str, message: str, button_labels: Sequence[str] = ()) -> PopupType:
    """Popup type from keywords (any case) in its title and text, else from its buttons, in every language.

    Error and info keywords match as substrings, confirm keywords only as whole words. The buttons
    decide only when no keyword matches, so an error popup with yes/no buttons stays an error.
    """
    popup = lang.universal().popup
    combined = f"{message} {title}"
    if popup.type_error.contains(combined):
        return PopupType.ERROR
    if popup.type_info.contains(combined):
        return PopupType.INFO
    if popup.type_confirm.contains(combined) or _is_yes_no_popup(button_labels):
        return PopupType.CONFIRM
    return PopupType.UNKNOWN


def _unwrap_com(field: Any) -> Any:
    """Get the raw COM dispatch object from a sapsucker wrapper."""
    return getattr(field, "com", getattr(field, "_com", field))


def _set_field_value(raw_com: Any, value: str) -> None:
    """Set a field value, handling GuiComboBox dropdown fields automatically.

    For GuiComboBox: searches the Entries collection for a matching display
    value and sets the Key property. Accepts display text ("Herr"), key ("0002"),
    or partial match.

    For other field types: sets the Text property directly.
    """
    field_type = str(getattr(raw_com, "Type", ""))
    if field_type == "GuiComboBox":
        try:
            entries = raw_com.Entries
            if entries.Count == 0:
                raise ValueError("Dropdown has no entries to select from")
            # Try exact key match first
            for i in range(entries.Count):
                entry = entries.Item(i)
                if str(entry.Key).strip() == value.strip():
                    raw_com.Key = entry.Key
                    return
            # Try display value match (case-insensitive)
            needle = value.strip().lower()
            for i in range(entries.Count):
                entry = entries.Item(i)
                if str(entry.Value).strip().lower() == needle:
                    raw_com.Key = entry.Key
                    return
            # Try substring match
            for i in range(entries.Count):
                entry = entries.Item(i)
                if needle in str(entry.Value).strip().lower():
                    raw_com.Key = entry.Key
                    return
            available = [f"{entries.Item(i).Key}={entries.Item(i).Value}" for i in range(entries.Count)]
            raise ValueError(f"Dropdown value '{value}' not found. Available: {', '.join(available)}")
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"Failed to set dropdown: {exc}") from exc
    else:
        raw_com.Text = value


def _discover_fields_from_tree(flat: list[Any]) -> list[dict[str, Any]]:
    """Extract field info from a flattened element tree.

    Pure function — no COM access. Used by discover_fields() and testable independently.
    """
    # Build label map: name -> label text
    label_map: dict[str, str] = {}
    for elem in flat:
        if elem.type_as_number == 30 and elem.text.strip():  # GuiLabel
            label_map[elem.name] = elem.text.strip()

    fields = []
    discover_types = {31, 32, 33, 34, 40, 41, 42}
    for elem in flat:
        if elem.type_as_number not in discover_types:
            continue
        # For buttons, skip those with empty text (toolbar icons)
        if elem.type_as_number == 40 and not elem.text.strip():
            continue
        # Radios, checkboxes, and buttons carry their own label in elem.text;
        # input fields (31-34) look up their label from adjacent GuiLabel elements.
        if elem.type_as_number in {40, 41, 42}:
            label = elem.text.strip() if elem.text.strip() else elem.name
        else:
            label = label_map.get(elem.name, elem.name)
        fields.append(
            {
                "id": elem.id,
                "name": elem.name,
                "label": label,
                "type": elem.type,
                "selector": elem.id,
                "value": elem.text,
            }
        )
    return fields


def _active_window_id(session: Any) -> str:
    """Return the element ID of the topmost open window.

    SAP GUI enforces strict modal stacking: wnd[2] cannot exist without wnd[1].
    We scan top-down to find the highest existing window.
    """
    for i in (3, 2, 1):
        if session.find_by_id(f"wnd[{i}]", raise_error=False) is not None:
            return f"wnd[{i}]"
    return "wnd[0]"


def _row_not_fully_loaded(data: dict[str, str], row_index: int) -> bool:
    """True if a row read from an ALV grid shows that SAP GUI has not transferred it (completely) yet.

    Two shapes occur: every cell blank, or some cells holding a placeholder instead of the value: the 1-based row
    number zero-padded to ten digits with blanks around it (``"        0000000103   "`` for the row with index 102),
    typically in the later columns of the first row after the loaded block.
    """
    values = [value.strip() for value in data.values()]
    placeholder = f"{row_index + 1:010d}"
    return not any(values) or any(value == placeholder for value in values)


_TABLE_CELL_ID = re.compile(r"\[(\d+),(\d+)\]$")


def _table_control_columns(raw: Any) -> list[tuple[str, str]]:
    """``(header, technical name)`` of each column of a ``GuiTableControl``.

    The header is the column title (the technical name for a column without one) and unique: a repeated title gets a
    counter, so no column overwrites another.
    """
    columns: list[tuple[str, str]] = []
    used: set[str] = set()
    for ci in range(int(raw.Columns.Count)):
        column = raw.Columns(ci)
        name = str(column.Name or "").strip()
        base = str(column.Title or name or f"col{ci}").strip() or f"col{ci}"
        header, counter = base, 1
        while header in used:  # also avoids a clash with a title that already looks like a numbered one
            counter += 1
            header = f"{base} ({counter})"
        used.add(header)
        columns.append((header, name))
    return columns


def _table_control_headers(raw: Any) -> list[str]:
    """Column headers of a ``GuiTableControl`` (see ``_table_control_columns``)."""
    return [header for header, _ in _table_control_columns(raw)]


def _cell_header(cell_id: str, col: int, columns: list[tuple[str, str]]) -> str:
    """The header of the column a cell belongs to: by the field name in its id, else by its column index.

    A cell id looks like ``txtDY_0253-CPDNAME[0,3]``: control type prefix, the column's name, ``[col,row]``. The
    column index in it need not be the index in ``Columns`` when columns are reordered or hidden, the name is exact.
    """
    base = cell_id.rsplit("/", 1)[-1]
    base = _TABLE_CELL_ID.sub("", base)
    matches = [(header, name) for header, name in columns if name and base.endswith(name)]
    if matches:
        return max(matches, key=lambda column: len(column[1]))[0]
    return columns[col][0] if col < len(columns) else f"col{col}"


def _table_control_window(tc: Any, columns: list[tuple[str, str]]) -> dict[int, dict[str, str]]:
    """The cells a table control shows right now, by row within the window then by column header (one ``dump_tree``)."""
    window: dict[int, dict[str, str]] = {}
    for elem in _flatten(tc.dump_tree()):
        match = _TABLE_CELL_ID.search(elem.id)
        if not match:
            continue
        col, row = int(match.group(1)), int(match.group(2))
        window.setdefault(row, {})[_cell_header(elem.id, col, columns)] = str(getattr(elem, "text", ""))
    return window


_TABLE_CONTROL_SETTLE_TIMEOUT_S = 0.5
_TABLE_CONTROL_SETTLE_POLL_S = 0.05


_WINDOW_RESIZE_TIMEOUT_S = 2.0
_WINDOW_RESIZE_POLL_S = 0.05
_WINDOW_UNCHANGED_TIMEOUT_S = 0.3
_WINDOW_RELAYOUT_TIMEOUT_S = 0.5


class _MinimizedWindowError(Exception):
    """The main window is minimized: read the table control without maximizing it."""


@contextmanager
def _maximized_main_window(session: Any, element_id: str) -> Iterator[None]:
    """Maximize the main window while a table control inside it is read, and restore its size afterwards.

    A table control shows as many rows as fit into its window, and scrolling it is not safe (see
    ``_read_table_control``), so a larger window is the only way to read more of its rows. Nothing is done for a
    control in a popup. If maximizing does not change the window's size it already was maximized (on any monitor), and
    it is left as it is. A window that was resized is restored in any case, also if reading fails; a failing resize
    only means fewer rows are read. A minimized window is left minimized: maximizing and restoring it would bring it to
    the front of the user's desktop.
    """
    window: Any = None
    candidate: Any = None
    size_before: tuple[int, int] | None = None
    visible_before = 0
    if "/wnd[0]/" in element_id:
        try:
            candidate = session.find_by_id("wnd[0]")
            candidate = getattr(candidate, "com", getattr(candidate, "_com", candidate))
            control = session.find_by_id(element_id)
            raw = getattr(control, "com", getattr(control, "_com", control))
            if _is_minimized(candidate):
                raise _MinimizedWindowError
            size_before = (int(candidate.Width), int(candidate.Height))
            visible_before = int(raw.VisibleRowCount)
            candidate.maximize()
            if _wait_for_window_resize(session, candidate, element_id, size_before, visible_before):
                window = candidate
        except _MinimizedWindowError:
            logger.debug("The main window is minimized, reading the table control without maximizing it")
        except Exception:  # pylint: disable=broad-exception-caught
            logger.warning("The main window could not be maximized, reading the table control as it is", exc_info=True)
            window = _window_if_resized(candidate, size_before)
    try:
        yield
    finally:
        if window is not None:
            maximized_lines = _visible_lines(session, element_id)
            try:
                window.restore()
            except Exception:  # pylint: disable=broad-exception-caught
                logger.warning("The main window could not be restored to its former size", exc_info=True)
            else:
                try:
                    _wait_for_layout(session, window, element_id, (visible_before, maximized_lines), size_before)
                except Exception:  # pylint: disable=broad-exception-caught
                    logger.warning(
                        "The table control's layout after restoring the window is not readable", exc_info=True
                    )


def _is_minimized(window: Any) -> bool:
    """True if the SAP GUI window is minimized (iconified); False if that cannot be told."""
    try:
        import win32gui  # type: ignore[import-untyped]  # pylint: disable=import-outside-toplevel

        return bool(win32gui.IsIconic(int(window.Handle)))
    except Exception:  # pylint: disable=broad-exception-caught
        logger.debug("Could not tell whether the main window is minimized", exc_info=True)
        return False


def _window_if_resized(window: Any, size_before: tuple[int, int] | None) -> Any:
    """``window`` if it is known to have a different size than ``size_before`` (so it must be restored), else None."""
    try:
        if window is not None and size_before is not None and (int(window.Width), int(window.Height)) != size_before:
            return window
    except Exception:  # pylint: disable=broad-exception-caught
        logger.debug("The main window's size is not readable", exc_info=True)
    return None


def _visible_lines(session: Any, element_id: str) -> int | None:
    """The number of lines the table control shows now, or None if it cannot be read."""
    try:
        control = session.find_by_id(element_id)
        raw = getattr(control, "com", getattr(control, "_com", control))
        return int(raw.VisibleRowCount)
    except Exception:  # pylint: disable=broad-exception-caught
        logger.debug("The table control's number of lines is not readable", exc_info=True)
        return None


def _wait_for_layout(
    session: Any,
    window: Any,
    element_id: str,
    lines: tuple[int, int | None],
    size_before: tuple[int, int] | None,
) -> None:
    """Wait (best effort) until the session is idle and the table control is laid out again after the restore.

    ``lines`` is the number of lines the control showed before maximizing and while maximized. Restoring the window
    lays the control out again after a round trip to the server; later COM calls would otherwise see the enlarged
    control. The wait ends when the control shows the number of lines it showed before. The restored window may differ
    from its size before (a snapped window, another monitor scaling) and then show another number: the wait then also
    ends a short while after the window is back at its former size and the control no longer shows the maximized
    number of lines. Without that, it ends at the timeout.
    """
    visible_before, maximized_lines = lines
    start = time.monotonic()
    deadline = start + _WINDOW_RESIZE_TIMEOUT_S
    while time.monotonic() < deadline:
        if not session.busy:
            control = session.find_by_id(element_id)
            raw = getattr(control, "com", getattr(control, "_com", control))
            visible = int(raw.VisibleRowCount)
            if visible == visible_before:
                return
            back = size_before is not None and (int(window.Width), int(window.Height)) == size_before
            laid_out = maximized_lines is not None and visible != maximized_lines
            if back and laid_out and time.monotonic() - start >= _WINDOW_RELAYOUT_TIMEOUT_S:
                return
        time.sleep(_WINDOW_RESIZE_POLL_S)


def _wait_for_window_resize(
    session: Any, window: Any, element_id: str, size_before: tuple[int, int], visible_before: int
) -> bool:
    """Wait for the maximized window and the table control in it to take their new size; True if the window grew.

    A table control is laid out again after its window changed its size, which takes a round trip to the server. The
    wait ends once the control shows a different number of lines, or a short while after the window changed its size
    (a control that fills no more of the window does not grow). If the window's size has not changed at all after a
    short while, it already was maximized.
    """
    start = time.monotonic()
    deadline = start + _WINDOW_RESIZE_TIMEOUT_S
    resized_at: float | None = None
    while time.monotonic() < deadline:
        now = time.monotonic()
        if resized_at is None and (int(window.Width), int(window.Height)) != size_before:
            resized_at = now
        if resized_at is None and now - start >= _WINDOW_UNCHANGED_TIMEOUT_S:
            return False
        if resized_at is not None and not session.busy:
            control = session.find_by_id(element_id)
            raw = getattr(control, "com", getattr(control, "_com", control))
            if int(raw.VisibleRowCount) != visible_before or now - resized_at >= _WINDOW_RELAYOUT_TIMEOUT_S:
                return True
        time.sleep(_WINDOW_RESIZE_POLL_S)
    return resized_at is not None


def _read_selected(session: Any, element_id: str) -> bool | None:
    """The ``Selected`` state of a checkbox or radio button, ``None`` if it cannot be read.

    A transient or disconnect error is re-raised: the caller's retry handles it, and swallowing it would report a
    state that was never read.
    """
    try:
        return bool(session.find_by_id(element_id).selected)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        if _get_com_error_code(exc) in (_RPC_E_DISCONNECTED, *RERAISE_COM_ERRORS):
            raise
        logger.debug("Could not read the state of %s", element_id, exc_info=True)
        return None


def _row_filled(rows: list[dict[str, Any]], number: int) -> bool:
    """True if ``rows`` has the row ``number`` with at least one non-blank cell."""
    return any(row["row"] == number and any(value.strip() for value in row["data"].values()) for row in rows)


def _table_control_row_total(row_count: int, visible: int, shown: int) -> int:
    """The number of rows a table control really holds.

    ``RowCount`` is not that number: SAP adds empty lines so that the last row can be scrolled to the top, and the
    control reports ``rows + VisibleRowCount - 1``. This was measured on several table controls (SE11 field lists,
    SE24 method and attribute lists, SM30 views) of SAP ERP 6.0 and S/4HANA 2025, with the real number from SE16 or
    the screen; it is not documented by SAP. A control that does not pad cannot be told from a padded one by its
    numbers alone, but one whose window shows more rows (``shown``: the index after the last non-empty line) than
    the padded relation allows is not padded: its ``RowCount`` is the number. A long control that does not pad and is
    shown from its top (``RowCount >= 2 * VisibleRowCount - 1``) is undercounted. When the table fits its window
    (``RowCount <= VisibleRowCount``) the relation is ambiguous for no or one row, so what the window shows is the
    number.
    """
    if row_count <= visible:
        return shown
    padded_total = row_count - visible + 1
    return padded_total if padded_total >= shown else row_count


def _read_table_control(tc: Any, start_row: int, end_row: int | None, max_rows: int) -> dict[str, Any]:
    """The ``TableData`` fields for a ``GuiTableControl``: the rows of its window within the requested range.

    A table control only holds the rows in its window (``VisibleRowCount`` of ``RowCount``). Scrolling it through
    ``VerticalScrollbar.Position`` is a server round trip that is known to fail or crash SAP GUI when the control sits
    in a tab subscreen (#387, #937), so it is not done here: the window is read with one ``dump_tree`` call, and a
    row's absolute index is the window's first row plus its row in the window. Rows outside the window are not
    returned; ``total_rows`` is the number of rows the control really holds (not ``RowCount``, see
    ``_table_control_row_total``), so the gap is visible and ``truncated`` is only set if rows are missing.
    ``start_row`` and ``end_row`` are those of the rows returned (``end_row`` is ``None`` and ``start_row`` the
    requested one if none is in the window). The window
    also shows empty lines after the last row, and a last line that is only partly visible reads as empty: empty
    lines at the end are dropped. A scrollbar that cannot be read although the table is longer than its window
    raises: the row numbers would be guesses.
    """
    raw: Any = getattr(tc, "com", getattr(tc, "_com", tc))
    columns = _table_control_columns(raw)
    row_count = int(raw.RowCount)
    visible = int(raw.VisibleRowCount)
    first = int(raw.VerticalScrollbar.Position) if row_count > visible else 0
    wanted_end = min(end_row or (start_row + max_rows - 1), row_count)
    # SAP GUI fills a table control's cells after the screen appears: a read straight away can show only the first
    # rows. The window counts as complete when two reads in a row agree and it shows the lines it should (all but
    # the last, which may be only partly visible and then reads as empty). How many lines it should show comes from
    # the rows the control really holds, not from RowCount, which counts empty lines: a short table would otherwise
    # wait for lines that stay empty. A table that fits its window (RowCount <= VisibleRowCount: none or one row, or a
    # control that does not pad) is expected to show RowCount rows, the last one included.
    # Trade-off: a control that does not pad and is still filling can show only the padded estimate's rows twice in a
    # row and be taken as complete. Waiting for RowCount rows instead would make every short padded table (the
    # measured case) wait out the whole timeout, and nothing in the control tells the two apart.
    if row_count > visible:
        estimated_total = row_count - visible + 1
        # the last window line may be only partly visible, unless the table ends within the window
        checked_until = min(first + visible, estimated_total) + (1 if estimated_total <= first + visible else 0)
    else:
        checked_until = row_count + 1
    deadline = time.monotonic() + _TABLE_CONTROL_SETTLE_TIMEOUT_S
    previous: list[dict[str, Any]] | None = None
    while True:
        window = sorted(_table_control_window(tc, columns).items())
        # The last line of the window is only partly visible and then reads as blank although the table has more rows:
        # blank lines that end the window are dropped (before the requested range is applied, so a blank row inside
        # the window that merely ends the range is kept).
        while window and not any(value.strip() for value in window[-1][1].values()):
            window.pop()
        rows: list[dict[str, Any]] = []
        for row_in_window, cells in window:
            number = first + row_in_window + 1
            if start_row <= number <= wanted_end:
                rows.append({"row": number, "data": cells})
        filled = sum(1 for number in range(first + 1, checked_until) if _row_filled(rows, number))
        expected = sum(1 for number in range(first + 1, checked_until) if start_row <= number <= wanted_end)
        if rows == previous and filled >= expected:
            break
        if time.monotonic() >= deadline:
            if window or row_count > visible:
                logger.warning(
                    "The table control did not show all its rows within %.1f s", _TABLE_CONTROL_SETTLE_TIMEOUT_S
                )
            # else: RowCount == VisibleRowCount with nothing shown is an empty padded control, not a slow one
            break
        previous = rows
        time.sleep(_TABLE_CONTROL_SETTLE_POLL_S)
    total_rows = _table_control_row_total(row_count, visible, first + len(window))
    wanted_end = min(end_row or (start_row + max_rows - 1), total_rows)
    truncated = len(rows) < wanted_end - start_row + 1
    if truncated:
        logger.info("Only %d of %d table control rows are in its window", len(rows), total_rows)
    return {
        "headers": [header for header, _ in columns],
        "rows": rows,
        "total_rows": total_rows,
        "start_row": rows[0]["row"] if rows else start_row,
        "end_row": rows[-1]["row"] if rows else None,
        "truncated": truncated,
    }


# Stop trying to scroll after this many scrolls in a row failed: every more attempt only adds a failing COM call.
_GRID_MAX_CONSECUTIVE_SCROLL_FAILURES = 3


def _read_grid_rows(grid: Any, headers: list[str], start: int, end: int) -> list[dict[str, Any]]:
    """Read the rows ``start`` (inclusive) to ``end`` (exclusive), both 0-based, of an ALV grid.

    A ``GuiGridView`` only holds the rows SAP GUI has transferred to the frontend: the first visible row and some
    rows after it. Cells outside read as blank or as a row-number placeholder, without any error, so an unpaged read
    of a large result silently returns blank or garbled rows (sapsucker#91). How many rows are loaded varies (about
    100 after a fresh display, fewer after scrolling, clearly fewer for a wide result), so scrolling in fixed steps
    leaves gaps. Instead, a row that is not fully loaded (see ``_row_not_fully_loaded``) is read again after
    scrolling to it: the first visible row is loaded, and so are some rows after it. A row that still looks unloaded
    then is taken as genuine data. If scrolling fails, the first read is kept (the former behaviour). The scroll
    position is restored on a best-effort basis (not if it was unreadable or the restore itself fails).

    The number of rows loaded after a scroll depends on the grid, so no row is assumed to be loaded just because it
    follows a scroll target closely. The price is one scroll per row that is blank (for example with a restricted
    field selection) or looks like the placeholder.
    """

    def _read_row(ri: int) -> dict[str, str]:
        return {col_name: str(grid.get_cell_value(ri, col_name)) for col_name in headers}

    try:
        original_first: int | None = int(grid.first_visible_row)
    except Exception:  # pylint: disable=broad-exception-caught
        original_first = None
        logger.debug("The grid's first visible row is not readable, the scroll position will not be restored")
    rows: list[dict[str, Any]] = []
    scrolled = False
    scroll_failures = 0
    try:
        for ri in range(start, end):
            data = _read_row(ri)
            if (
                headers
                and ri >= 0
                and scroll_failures < _GRID_MAX_CONSECUTIVE_SCROLL_FAILURES
                and _row_not_fully_loaded(data, ri)
            ):
                try:
                    grid.first_visible_row = ri
                except Exception:  # pylint: disable=broad-exception-caught
                    scroll_failures += 1
                    logger.debug("Scrolling the grid to row %d failed, keeping the first read", ri, exc_info=True)
                else:
                    scroll_failures = 0
                    scrolled = True
                    data = _read_row(ri)
                    if _row_not_fully_loaded(data, ri):
                        logger.debug("Row %d still looks unloaded after scrolling to it, taking it as read", ri)
            rows.append({"row": ri + 1, "data": data})
    finally:
        if scrolled and original_first is not None:
            try:
                grid.first_visible_row = original_first
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug("Could not restore the grid's first visible row", exc_info=True)
    return rows


def _locate_table(session: Any) -> tuple[Any, str, str] | None:
    """``(control, type name, element id)`` of the first grid or table control of the active window, or None.

    Same lookup and order as ``read_table``, so a write targets the control ``sap_read_table`` showed.
    """
    wnd = session.find_by_id(_active_window_id(session))
    for elem in _flatten(cast(Any, wnd).dump_tree()):
        if elem.type_as_number == 80:
            return session.find_by_id(elem.id), "GuiTableControl", elem.id
        if elem.type_as_number == 122:
            shell = session.find_by_id(elem.id)
            if isinstance(shell, GuiGridView):
                return shell, "GuiGridView", elem.id
    return None


def _grid_column_names(grid: Any) -> list[str]:
    """Technical names of a grid's columns in displayed order, the headers ``read_table`` shows."""
    col_order = grid.column_order
    # a Python list from sapsucker, or a raw COM collection
    return (
        [str(c) for c in col_order]
        if isinstance(col_order, list)
        else [str(col_order(i)) for i in range(col_order.Count)]
    )


def _resolve_grid_column(columns: list[str], column: int | str) -> str:
    """Technical column name for a 0-based index or a name (case-insensitive) among the displayed columns.

    A hidden column is not in ``columns`` and is refused: ``sap_read_table`` does not show it either.
    """
    if isinstance(column, int):
        if not 0 <= column < len(columns):
            raise ValueError(f"Column index {column} is out of range: the grid has {len(columns)} column(s).")
        return columns[column]
    wanted = column.strip().upper()
    for name in columns:
        if name.upper() == wanted:
            return name
    raise ValueError(f"Column '{column}' not found. Columns: {', '.join(columns)}.")


def _status_bar_text(session: Any, wnd_id: str) -> str:
    sbar = session.find_by_id(f"{wnd_id}/sbar", raise_error=False)
    return "" if sbar is None else str(cast(Any, sbar).text).strip()


def _resolve_table_control_column(columns: list[tuple[str, str]], column: int | str) -> tuple[int, str]:
    """``(index in Columns, header)`` for a 0-based index, a header as ``sap_read_table`` shows it, or a technical name.

    Names are compared case-insensitively; one that fits several columns is refused (the index is unambiguous).
    """
    if isinstance(column, int):
        if not 0 <= column < len(columns):
            raise ValueError(f"Column index {column} is out of range: the table control has {len(columns)} column(s).")
        return column, columns[column][0]
    wanted = column.strip().upper()
    matches = [i for i, (header, name) in enumerate(columns) if wanted in (header.upper(), name.upper())]
    if len(matches) == 1:
        return matches[0], columns[matches[0]][0]
    listed = ", ".join(header if name in ("", header) else f"{header} ({name})" for header, name in columns)
    problem = "fits several columns, pass its index" if matches else "not found"  # lang-ok: our own message
    raise ValueError(f"Column '{column}' {problem}. Columns: {listed}.")


class _TableControlView(NamedTuple):
    """A table control's window, read once it had settled."""

    control: Any  # raw COM object, fetched by id for this read
    row_count: int  # RowCount: the rows plus SAP's empty padding lines
    visible: int  # VisibleRowCount
    top: int  # 0-based index of the row on the window's first line
    total: int  # the rows the control really holds (``_table_control_row_total``)
    rows: dict[int, dict[str, str]]  # 1-based row number -> header -> text, for the window's filled rows


def _table_control_view(session: Any, element_id: str) -> _TableControlView:
    """Fetch the table control by id and read its window with the settle wait of ``_read_table_control``."""
    control = session.find_by_id(element_id)
    raw: Any = getattr(control, "com", getattr(control, "_com", control))
    row_count, visible = int(raw.RowCount), int(raw.VisibleRowCount)
    top = int(raw.VerticalScrollbar.Position) if row_count > visible else 0
    data = _read_table_control(control, 1, None, max(row_count, 1))
    rows = {r["row"]: r["data"] for r in data["rows"]}
    view = _TableControlView(raw, row_count, visible, top, data["total_rows"], rows)
    _check_scroll_position(view)  # the rows above were numbered from ``top``
    return view


def _check_scroll_position(view: _TableControlView) -> None:
    """Refuse if the window no longer starts at ``view.top``: every window line would address another row."""
    now = int(view.control.VerticalScrollbar.Position) if view.row_count > view.visible else 0
    if now != view.top:
        raise ValueError(
            f"The table control's window moved from row {view.top + 1} to row {now + 1} at the top while it was read."
        )


def _line_in_view(view: _TableControlView, row: int) -> int | None:
    """The window line (0-based) that shows ``row`` (1-based), or None if the row is not safely in view.

    The last line of a scrollable window can be only partly visible and then reads blank: it counts only with text.
    """
    line = row - 1 - view.top
    if not 0 <= line < view.visible:
        return None
    last_line = line == view.visible - 1 and view.row_count > view.visible
    if last_line and not any(text.strip() for text in view.rows.get(row, {}).values()):
        return None
    return line


_SCROLL_IDLE_TIMEOUT_S = 2.0


def _scroll_table_control(session: Any, element_id: str, row: int, wnd_id: str) -> None:
    """Scroll ``row`` (1-based) to the top of a table control's window, then wait until the session is idle.

    A scroll is a server round trip. Reading the control before SAP GUI has rebuilt it gave half-empty windows and COM
    errors and is the suspected trigger of a SAP GUI crash (#387, #937), so: one attempt without retry, a wait for
    ``session.busy`` to clear, and the caller fetches the control again by id and waits for a settled window.
    """
    control = session.find_by_id(element_id)
    raw: Any = getattr(control, "com", getattr(control, "_com", control))
    try:
        raw.VerticalScrollbar.Position = min(row - 1, int(raw.VerticalScrollbar.Maximum))
    except Exception as exc:
        raise ValueError(f"Could not scroll the table control to row {row} ({exc}).") from exc
    deadline = time.monotonic() + _SCROLL_IDLE_TIMEOUT_S
    while session.busy:
        if time.monotonic() >= deadline:
            raise ValueError(f"SAP GUI was still busy {_SCROLL_IDLE_TIMEOUT_S:.0f} s after scrolling to row {row}.")
        time.sleep(_TABLE_CONTROL_SETTLE_POLL_S)
    if (now_wnd := _active_window_id(session)) != wnd_id:
        raise ValueError(f"Scrolling to row {row} opened window {now_wnd}: handle it first.")


_TEXT_FIELD_TYPES = frozenset({"GuiTextField", "GuiCTextField"})  # lang-ok: COM type names


def _checked_table_control_cell(
    view: _TableControlView, row: int, line: int, col_index: int, header: str, columns: list[tuple[str, str]]
) -> Any:
    """The cell of ``row`` (window ``line``) in column ``col_index``, verified as that cell.

    The cell's own id must name the line and the column: ``[col,row]`` at its end, and the column's field name (the
    column number in the id need not be the index in ``Columns``, see ``_cell_header``).
    """
    cell = view.control.GetCell(line, col_index)
    cell_id = str(cell.Id)
    match = _TABLE_CELL_ID.search(cell_id)
    if match is None or int(match.group(2)) != line or _cell_header(cell_id, int(match.group(1)), columns) != header:
        raise ValueError(f"The cell found for row {row}, column {header} is {cell_id.rsplit('/', 1)[-1]}, another one.")
    return cell


def _table_control_text_cell(
    view: _TableControlView, row: int, line: int, col_index: int, header: str, columns: list[tuple[str, str]]
) -> Any:
    """Like ``_checked_table_control_cell``, and a text field: only those carry their value in ``Text``."""
    cell = _checked_table_control_cell(view, row, line, col_index, header, columns)
    cell_type = str(cell.Type)
    if cell_type not in _TEXT_FIELD_TYPES:
        raise ValueError(f"The cell in row {row}, column {header} is a {cell_type}; only text fields.")
    return cell


def _table_control_cell(
    view: _TableControlView, row: int, line: int, col_index: int, header: str, columns: list[tuple[str, str]]
) -> Any:
    """The cell to write: verified as that cell, a text field and editable."""
    cell = _table_control_text_cell(view, row, line, col_index, header, columns)
    if not cell.Changeable:
        raise ValueError(f"The cell in row {row}, column {header} is not editable.")
    return cell


class DesktopBackend:
    """SAP GUI Scripting (COM) backend.

    Manages multiple GuiSession objects via ``DesktopSessionRegistry``.
    A ``ContextVar`` (set by ``BackendManager``) determines which session
    is used for each async task.  All COM calls are dispatched to a shared
    ``ComThread`` for apartment-threading safety.
    """

    def __init__(self, com_thread: ComThread | None = None) -> None:
        self.com = com_thread or ComThread()
        self.registry = DesktopSessionRegistry()
        # SAP GUI connection id of each registered session, recorded at login (on the
        # COM thread) so the halt watchdog can be told which connection a call targets
        # without another COM call.
        self._session_connections: weakref.WeakKeyDictionary[GuiSession, str] = weakref.WeakKeyDictionary()
        # Mutation lock — serialises high-level operations that read or modify
        # the session set: list_sessions (reconciles), open_new_session (resolves
        # the new COM child by sibling index, must not race), close_session,
        # reset_to_primary, and login (#671: holds the lock for the entire
        # login flow so two parallel sap_login calls don't race on the
        # registry counter or each other's reconcile output). Without this,
        # parallel agents racing through these paths can pre-resolve stale
        # COM IDs or close newly-spawned sessions mid-iteration. See issue
        # #637 for the original failure mode.
        self._mutation_lock: asyncio.Lock = asyncio.Lock()
        # #789: a session-bound COM call that fails with a dead handle deregisters the session.
        if hasattr(self.com, "dead_handle_hook"):
            self.com.dead_handle_hook = self._on_session_call_failed

    def _session_id_of(self, session: GuiSession) -> str | None:
        """Registry id of *session* (by identity), or None if it is not registered."""
        for sid in self.registry.list_sessions():
            try:
                if self.registry.get_session(sid) is session:
                    return sid
            except ValueError:
                continue
        return None

    async def _on_session_call_failed(self, session: GuiSession, exc: BaseException) -> BaseException | None:
        """Dead-handle hook of the COM thread (#789): deregister a dead session and say so.

        ``RPC_E_DISCONNECTED`` is conclusive. ``RPC_S_UNKNOWN_IF`` can also be a stale proxy of a
        single control on a healthy session, so it is confirmed with a fail-fast probe of the session
        window first. Returns the replacement error, or None when the session is not dead (the
        original error then propagates).
        """
        sid = self._session_id_of(session)
        if sid is None:
            return None
        if dead_handle_code(exc) != _RPC_E_DISCONNECTED and not await self._probe_is_dead(session):
            return None
        # Runs on the event loop after ``wrap_future`` (not on the COM thread). Deliberately does not
        # take ``_mutation_lock``: callers such as ``list_sessions`` already hold it while running COM
        # calls, so waiting for it here would deadlock. ``prune`` is synchronous and COM-free.
        self.registry.prune([sid])
        self._unwatch_orphaned_connections()
        logger.warning("session_dead", extra={"session_id": sid, "hresult": dead_handle_code(exc)})
        return SapSessionDeadError(sid)

    async def _probe_is_dead(self, session: GuiSession) -> bool:
        """True if one fail-fast read of the session window fails with a dead-handle error."""
        try:
            with self._com_target(session, track_dead=False):
                await asyncio.wait_for(
                    self.com.run(lambda: str(session.com.FindById("wnd[0]").Type), max_retries=0),
                    timeout=self._RECONCILE_PROBE_TIMEOUT_S,
                )
        except Exception as probe_exc:  # pylint: disable=broad-exception-caught
            return is_dead_handle_error(probe_exc)
        return False

    @property
    def _session(self) -> GuiSession | None:
        """Backward compat: return primary session."""
        try:
            return self.registry.get_session(None)
        except ValueError:
            return None

    @_session.setter
    def _session(self, value: GuiSession | None) -> None:
        """Backward compat setter: register as s1 or clear registry.

        Handles the case where ``__init__`` was skipped (e.g. tests
        using ``DesktopBackend.__new__``).
        """
        if not hasattr(self, "registry"):
            self.registry = DesktopSessionRegistry()
        if value is None:
            for sid in list(self.registry.list_sessions()):
                self.registry.unregister(sid)
        elif not self.registry.has_session("s1"):
            self.registry.register(value)

    def require_session(self) -> GuiSession:
        """Return the session for the current async context.

        Reads ``_current_session_id`` ContextVar to determine which session.
        Defaults to ``'s1'`` if no ContextVar is set (backward compat).
        """
        session_id = _current_session_id.get()
        session = self.registry.get_session(session_id)  # None → "s1"
        # The COM calls this task makes next are for this session's connection.
        com_call_target.set(self._connection_of(session))
        com_call_session.set(session)
        return session

    def _connection_of(self, session: GuiSession) -> str | None:
        """SAP GUI connection id recorded for *session* at login, or None if unknown."""
        connections: weakref.WeakKeyDictionary[GuiSession, str] | None = getattr(self, "_session_connections", None)
        if connections is None:
            return None
        try:
            return connections.get(session)
        except TypeError:  # not weak-referenceable (test doubles)
            return None

    @contextlib.contextmanager
    def _com_target(self, session: GuiSession, *, track_dead: bool = True) -> Iterator[None]:
        """Mark the COM calls inside the block as targeting *session*'s connection.

        ``track_dead=False`` is for liveness probes, which read the raw error themselves instead
        of having a dead handle deregistered and replaced (issue #789).
        """
        token = com_call_target.set(self._connection_of(session))
        session_token = com_call_session.set(session if track_dead else None)
        try:
            yield
        finally:
            com_call_session.reset(session_token)
            com_call_target.reset(token)

    def _unwatch_orphaned_connections(self) -> None:
        """Stop watching connections none of whose sessions is registered any more."""
        connections = getattr(self, "_session_connections", None)
        unwatch_connection = getattr(self.com, "unwatch_connection", None)
        if connections is None or unwatch_connection is None:
            return
        live_sessions = set()
        for sid in self.registry.list_sessions():
            try:
                live_sessions.add(id(self.registry.get_session(sid)))
            except ValueError:
                continue
        for session, connection_id in list(connections.items()):
            if id(session) not in live_sessions:
                del connections[session]
                if connection_id not in connections.values():
                    unwatch_connection(connection_id)

    # ---- SapNavigation ----

    async def login(  # pylint: disable=unused-argument,too-many-arguments,too-many-positional-arguments
        self,
        url: str,
        username: str,
        password: str,
        client: str,
        language: str,
        session_id: str | None = None,
        connection_name: str | None = None,
    ) -> LoginResult:
        """Log into SAP GUI desktop, opening a NEW parallel session each call.

        ``url`` is ignored — desktop uses ``connection_name`` from system config.

        **Parallel-multi-mandant contract** (issue #671): each successful
        ``login()`` adds a fresh session to the registry **without dropping any
        existing live sessions**. Re-login is no longer a "reset". The LLM can
        be logged into the same SAP Logon entry as multiple distinct
        ``(client, user)`` tuples concurrently — they all coexist in the
        registry as ``s1``, ``s2``, ``s3``, ... and tools address them via
        the ``session_id`` parameter. Use :meth:`list_sessions` to discover
        them.

        Stale sessions (e.g. after an external SAP GUI death) are still
        cleaned up: every login first runs :meth:`_reconcile_locked` which
        probes every tracked session and prunes only the dead ones. This
        preserves the issue #633 recovery contract — the dead pre-existing
        ``s1`` is pruned before the new session is registered, so the new
        login isn't shadowed by a dead proxy.
        """

        if not connection_name:
            return LoginResult(
                success=False,
                error=(
                    "No connection_name configured for this system in systems.json. "
                    "This server drives SAP GUI for Windows and needs connection_name (the SAP Logon entry). "
                    "If you used SAP WebGUI (browser) before v1.0.0, use sapwebgui.mcp: "
                    "https://github.com/Hochfrequenz/sapwebgui.mcp"
                ),
            )

        # Hold the mutation lock for the entire login flow so two parallel
        # ``sap_login`` calls don't race on the registry counter or stomp
        # each other's reconcile output. Login is rare and expensive — the
        # serialization cost is negligible.
        async with self._mutation_lock:
            try:
                # sapsucker.login.login() (>=0.5.1) opens a NEW parallel COM
                # connection per call without disturbing any existing
                # connection on the same connection_name, and verifies
                # session.info.client / .user against the requested values,
                # raising SapConnectionError on mismatch — see
                # Hochfrequenz/sapsucker#24 / #27 for the history. The except
                # block below catches that and surfaces it as
                # LoginResult.failure.
                # Logging in opens a new connection — never a call to cancel as "halted".
                # (A breakpoint hit by login-time ABAP would still block here: the new
                # connection isn't watched until login returns.)
                # max_retries=0 (issue #879): the login callable opens a NEW parallel
                # COM connection per call. A ComThread retry after a partial failure
                # would open a *second* parallel connection silently — the retry is
                # the whole callable, not the failing COM call. A failed login
                # surfaces instead; the next login's reconcile prunes any ghost
                # connection the attempt left behind.
                com_call_target.set(NO_SESSION_TARGET)
                com_call_session.set(None)
                session = await self.com.run(
                    lambda: _sapsucker_login(
                        connection_name=connection_name,
                        client=client,
                        user=username,
                        password=password,
                        language=language,
                    ),
                    max_retries=0,
                )

                # #789: health check — the new session must answer a real COM round-trip
                # (session.info alone is cached). A dead handle is reported instead of a session id.
                if await self._login_session_is_dead(session):
                    logger.warning("login", extra={"success": False, "reason": "session_dead_after_login"})
                    return LoginResult(
                        success=False,
                        error=(
                            "SAP GUI opened the connection but the new session does not answer over COM "
                            "(RPC_S_UNKNOWN_IF / RPC_E_DISCONNECTED). No session was registered. Close any stray "
                            "SAP GUI window it left open, restart SAP Logon if that does not help, and call "
                            "sap_login again."
                        ),
                    )

                # Reconcile: prune any sessions whose underlying COM proxy
                # has died (e.g. external SAP GUI close, network drop). Live
                # sessions survive — that's what enables the parallel-multi-
                # mandant topology this PR unlocks. The previous behaviour
                # called ``self.registry.clear()`` here, which dropped *every*
                # session indiscriminately and broke parallel logins (#671).
                await self._reconcile_locked()

                new_session_id = self.registry.register(session)
                await self._watch_connection_of(session)

                def _read_user_and_language() -> tuple[str, str | None]:
                    user = str(session.info.user)
                    try:
                        return user, str(session.info.language)
                    except Exception:  # pylint: disable=broad-exception-caught
                        # A failed language read must not fail the login (#1044).
                        logger.debug("could not read the session language", exc_info=True)
                        return user, None

                user_name, logon_language = await self.com.run(_read_user_and_language)
                self.registry.set_language(new_session_id, logon_language)
                # The rest of this sap_login call works on the new session (#1044).
                set_session_language(logon_language)
                logger.info(
                    "login",
                    extra={
                        "connection": connection_name,
                        "user": user_name,
                        "language": logon_language,
                        "session_id": new_session_id,
                        "success": True,
                    },
                )
                return LoginResult(
                    success=True,
                    user=user_name,
                    session_id=new_session_id,
                    language=logon_language,
                    language_support=lang.language_support(logon_language) if logon_language else None,
                )
            except Exception as e:
                # #789: surface the real COM cause sapsucker's message hides. No retry (#879).
                failure = classify_login_failure(e)
                logger.warning(
                    "login",
                    extra={"success": False, "hresult": failure.hresult, "cause_type": failure.cause_type},
                )
                if failure.engine_lost:
                    # The engine is gone, so tracked sessions are dead: prune them. Guarded so a
                    # reconcile error can never replace the login error. With a dead engine this can
                    # delay the error reply by up to one probe timeout per tracked session.
                    try:
                        await self._reconcile_locked()
                    except Exception:  # pylint: disable=broad-exception-caught
                        logger.warning("login: reconcile after engine loss failed", exc_info=True)
                return LoginResult(success=False, error=failure.message)

    async def _login_session_is_dead(self, session: GuiSession) -> bool:
        """True if the freshly logged-in session fails one fail-fast read with a dead-handle error.

        Any other failure (busy, server fault, timeout) is not proof of a dead session and does
        not fail the login.
        """
        try:
            await asyncio.wait_for(
                self.com.run(lambda: str(session.com.FindById("wnd[0]").Type), max_retries=0),
                timeout=self._STATUS_PROBE_TIMEOUT_S,
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            return is_dead_handle_error(exc)
        return False

    async def _watch_connection_of(self, session: GuiSession) -> None:
        """Let the COM thread watch *session*'s connection for an ABAP debugger.

        Sessions opened later with ``open_new_session`` live in the same connection.
        """
        if getattr(self.com, "watch_connection", None) is None:
            return
        try:
            connection_id = await self.com.run(lambda: str(session.com.Parent.Id))
        except Exception:  # pylint: disable=broad-exception-caught
            logger.warning("watch_connection_failed", exc_info=True)
            return
        self._record_connection(session, connection_id)

    def _record_connection(self, session: GuiSession, connection_id: str) -> None:
        """Remember *session*'s connection and have the COM thread watch it for a debugger."""
        connections = getattr(self, "_session_connections", None)
        watch_connection = getattr(self.com, "watch_connection", None)
        if connections is None or watch_connection is None:
            return
        try:
            connections[session] = connection_id
        except TypeError:  # not weak-referenceable (test doubles)
            return
        watch_connection(connection_id)

    async def list_connections(self) -> list[Any]:
        """List available SAP Logon connections from the landscape file."""
        path = _find_landscape_path()
        if path is None:
            return []
        return _parse_landscape_xml(path.read_text(encoding="utf-8"))

    async def enter_transaction(self, tcode: str) -> TransactionResult:
        """Navigate to a transaction code.

        Supports parameterised transactions (e.g. ``/nZ_ABAPGIT_PULL P_REPO=...``).
        The ``TransactionResult.tcode`` field stores only the base tcode.
        """
        # Extract base tcode for the result model (strip /n prefix and parameters)
        base_tcode = tcode.split()[0] if " " in tcode else tcode
        if base_tcode.startswith("/n") or base_tcode.startswith("/o"):
            stripped = base_tcode[2:]
            if stripped:
                base_tcode = stripped
            # else: bare navigation command (/n or /o alone) — keep as-is

        session = self.require_session()

        def _enter() -> str:
            okcd = session.find_by_id("wnd[0]/tbar[0]/okcd")
            if tcode.startswith("/n") or tcode.startswith("/o"):
                transaction_input = tcode
            else:
                transaction_input = f"/n{tcode}"
            cast(Any, okcd).text = transaction_input
            wnd = session.find_by_id("wnd[0]")
            cast(Any, wnd).send_v_key(0)
            return str(cast(Any, session.find_by_id("wnd[0]")).text)

        try:
            title = await self.com.run(_enter)
            logger.info("transaction", extra={"tcode": base_tcode, "title": title, "success": True})
            return TransactionResult(
                success=True,
                tcode=base_tcode,
                page_title=title,
            )
        except Exception as e:
            logger.warning("transaction", extra={"tcode": base_tcode, "success": False, "error": str(e)})
            return TransactionResult(success=False, tcode=base_tcode, error=str(e))

    #: Per-probe timeout for ``get_session_status`` (seconds). A status check
    #: is the diagnostic call agents reach for when COM is misbehaving, so it
    #: must not hang on a wedged COM thread — ``asyncio.wait_for`` past this
    #: point reports the session as unresponsive rather than blocking forever.
    _STATUS_PROBE_TIMEOUT_S: float = 5.0

    async def get_session_status(self, session_id: str | None = None) -> SessionStatus:  # noqa: PLR0911
        """Check whether the SAP session is logged in and responsive.

        Args:
            session_id: Explicit registry session ID (e.g. ``"s2"``) to probe.
                If ``None``, falls back to ``require_session()`` which reads
                the per-call ``_current_session_id`` ContextVar set by
                ``BackendManager.get_backend(session=...)``. Pass an explicit
                ID to bypass the ContextVar (useful in tests).

        Fixes #640: previously this method only ever probed ``self._session``
        (the primary session via the property), so calls like
        ``sap_session_status(session="s2")`` silently reported on s1.
        """
        try:
            if session_id is not None:
                session = self.registry.get_session(session_id)
            else:
                session = self.require_session()
        except SapSessionDeadError as exc:
            return SessionStatus(success=True, status="dead", message=str(exc))
        except ValueError:
            return SessionStatus(success=True, status="logged_off", message="Not logged in")

        def _probe() -> str:
            # Force a real COM round-trip before trusting the session. Reading
            # ``session.info`` alone is not enough — Info returns cached values
            # even for a dead window, so a stale handle would be reported as
            # "active" while every real action fails with -2147023179 (issue
            # #789). FindById + reading ``.Type`` actually touches the live GUI
            # (mirrors ``_reconcile_locked``'s probe exactly).
            _ = session.com.FindById("wnd[0]").Type
            return str(session.info.user)

        try:
            # max_retries=0: a liveness probe must fail fast, not retry a dead
            # interface (which is in _RETRYABLE_COM_ERRORS). Bounded by
            # asyncio.wait_for so a wedged COM thread can't hang the very
            # diagnostic call agents reach for — same rationale as
            # _reconcile_locked's probe.
            with self._com_target(session, track_dead=False):
                user = await asyncio.wait_for(
                    self.com.run(_probe, max_retries=0),
                    timeout=self._STATUS_PROBE_TIMEOUT_S,
                )
            return SessionStatus(success=True, status="active", message=f"Logged in as {user}")
        except (TimeoutError, asyncio.TimeoutError):
            halted = await self._halted_connections()
            return SessionStatus(
                success=True,
                status="unknown",
                message=(
                    str(SapSessionHaltedError(sorted(halted.values())))
                    if halted
                    else f"Session did not respond within {self._STATUS_PROBE_TIMEOUT_S:g}s — the SAP GUI "
                    "may be busy or wedged. Retry shortly; if it persists, restart SAP Logon."
                ),
            )
        except SapSessionHaltedError as exc:
            return SessionStatus(success=True, status="unknown", message=str(exc))
        except Exception as exc:  # pylint: disable=broad-exception-caught
            if is_dead_handle_error(exc):
                # #789: the window/connection is gone. Reported, not deregistered here: the next call
                # on the session deregisters it and says so (sap_session_list prunes it too).
                return SessionStatus(
                    success=True,
                    status="dead",
                    message=(
                        "Session is dead: its SAP GUI window or connection was closed (COM handle gone). "
                        "It cannot be used again. Call sap_login to open a new session."
                    ),
                )
            if is_transient_busy_error(exc):
                return SessionStatus(
                    success=True,
                    status="unknown",
                    message=(
                        "Session is busy — a modal dialog may be blocking the SAP GUI. It is not dead; retry shortly."
                    ),
                )
            if is_server_fault_error(exc):
                return SessionStatus(
                    success=True,
                    status="unknown",
                    message="UNKNOWN: this session could not be confirmed active. The SAP GUI answered the "
                    "probe with a server fault (the process responds, but the session state was not read). "
                    "Do not assume it is usable; check again or call sap_login.",
                )
            hint = describe_com_error(exc)
            return SessionStatus(success=True, status="unknown", message=hint or "Session not responsive")

    async def wait_for_ready(self, timeout_ms: int = 15000) -> None:
        """Wait until the session is no longer busy."""
        session = self.require_session()
        deadline = asyncio.get_running_loop().time() + timeout_ms / 1000
        while asyncio.get_running_loop().time() < deadline:
            busy = await self.com.run(lambda: bool(session.busy))
            if not busy:
                return
            await asyncio.sleep(0.2)

    async def wait_for_condition(
        self, condition: Callable[[Any], bool], timeout_ms: int = 10000, poll_ms: int = 100
    ) -> bool:
        """Poll ``condition(session)`` on the COM thread until it returns truthy or the timeout elapses.

        Use this instead of a fixed ``wait`` when the next step needs a specific element or screen state
        (the session being idle, see ``wait_for_ready``, does not guarantee the element exists yet).
        Exceptions raised by ``condition`` count as "not yet", except a lost COM connection
        (RPC_E_DISCONNECTED), which is re-raised immediately. Returns True when the condition held,
        False on timeout (callers decide whether to continue; their normal error handling still applies).
        """
        session = self.require_session()

        last_error: Exception | None = None

        def _check() -> bool:
            nonlocal last_error
            try:
                return bool(condition(session))
            except Exception as exc:  # pylint: disable=broad-exception-caught
                if _get_com_error_code(exc) == _RPC_E_DISCONNECTED:
                    raise
                last_error = exc
                return False

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000
        while True:
            if await self.com.run(_check):
                return True
            if loop.time() >= deadline:
                logger.debug(
                    "wait_for_condition timed out",
                    extra={"timeout_ms": timeout_ms, "last_error": repr(last_error)},
                )
                return False
            await asyncio.sleep(poll_ms / 1000)

    async def wait_for_sap_ready(self, timeout_ms: int = 5000) -> None:
        """Desktop backend: COM calls are synchronous, so this is a no-op."""

    async def bring_to_front(self) -> None:
        """Bring the SAP GUI window to the foreground."""
        session = self.require_session()
        await self.com.run(
            lambda: (
                cast(Any, session.find_by_id("wnd[0]")).iconify(),
                cast(Any, session.find_by_id("wnd[0]")).restore(),
            )
        )

    async def wait(self, timeout_ms: int = 200) -> None:
        """Wait for a fixed duration."""
        await asyncio.sleep(timeout_ms / 1000)

    async def start_keepalive(self, interval_seconds: int = 300) -> None:
        """No-op — desktop sessions don't need a keepalive."""

    async def stop_keepalive(self) -> bool:
        """No-op. Returns False (no keepalive was running)."""
        return False

    async def open_new_session(self, tcode: str) -> tuple[str | None, int, str | None]:
        """Open a transaction in a new session/mode (/o).

        Returns ``(registry_session_id, session_count, page_title)``.
        The session ID is a registry ID like ``'s2'``, not a COM path.

        Reconciles the registry first so that any dead sessions left over
        from prior failures don't inflate the count or hold session IDs.
        Serialised through ``_mutation_lock`` so concurrent agents can't
        race against ``Children.Count`` / ``Children(count - 1)``.
        """
        async with self._mutation_lock:
            await self._reconcile_locked()
            return await self._open_new_session_locked(tcode)

    async def _open_new_session_locked(self, tcode: str) -> tuple[str | None, int, str | None]:
        """``open_new_session`` body — caller must hold ``_mutation_lock``."""
        session = self.require_session()
        # Resolve the parent before registering the new session, which could become primary.
        parent_id = _current_session_id.get() or self.registry.primary_session

        try:
            await self.com.run(session.create_session)
            await asyncio.sleep(1)

            def _navigate() -> tuple[Any, int, str | None, str]:
                from sapsucker._factory import wrap_com_object  # pylint: disable=import-outside-toplevel

                conn_com = session.com.Parent
                connection_id = str(conn_com.Id)
                count = conn_com.Children.Count
                if count < 2:
                    return None, count, None, connection_id
                new_ses_com = conn_com.Children(count - 1)
                new_gui_session = wrap_com_object(new_ses_com)
                # Enter transaction in new session
                new_ses_com.FindById("wnd[0]/tbar[0]/okcd").Text = f"/n{tcode}"
                new_ses_com.FindById("wnd[0]").SendVKey(0)
                title = str(new_ses_com.FindById("wnd[0]").Text)
                return new_gui_session, count, title, connection_id

            result_session, count, title, connection_id = await self.com.run(_navigate)
            if result_session is None:
                return None, count, None
            session_id = self.registry.register(result_session)
            # A session opened from another one shares its connection, so its logon language.
            self.registry.set_language(session_id, self.registry.language_of(parent_id))
            self._record_connection(result_session, connection_id)
            logger.info("open_session", extra={"tcode": tcode, "session_id": session_id, "count": count})
            return session_id, count, title
        except Exception:
            logger.exception("open_session")
            return None, 1, None

    #: A COM call running this long is reported by ``com_engine_state`` as
    #: blocking — long enough that callers queued behind it are likely
    #: wondering why they hang (issue #905), short enough to stay out of the
    #: way of ordinary calls.
    _ENGINE_BUSY_HINT_AFTER_S = 2.0

    async def list_sessions_fast(self) -> list[SessionInfo]:
        """Registry-only session listing that never touches the COM engine.

        For the busy-engine diagnostic path (issue #905): the normal
        ``list_sessions`` queues reconcile probes and property reads behind
        whatever call is blocking the engine — by the time they run, the busy
        state the caller wanted to report has long cleared. This reads the
        registry's own bookkeeping (ids, bindings, primary flag) without a
        single COM call, so it answers even while a script blocks the engine;
        the tcode/title fields stay empty.
        """
        primary = self.registry.primary_session
        return [
            SessionInfo(
                session_id=sid,
                is_primary=(sid == primary),
                agent_id=self.registry.get_bound_agent(sid),
                origin=self.registry.origin_of(sid) or "opened",
            )
            for sid in self.registry.list_sessions()
        ]

    async def com_engine_state(self) -> dict[str, Any] | None:
        """State of the connection's single COM engine, or None when idle-fast.

        Returns the ``ComThread.engine_state`` snapshot while a call has been
        running for ``_ENGINE_BUSY_HINT_AFTER_S`` — that call blocks every
        other tool call on the connection, and queued callers otherwise only
        see their own timeout without knowing why (issue #905). ``None``
        means: not busy, or busy for less than the threshold, or the COM
        thread doesn't expose engine state (test doubles).
        """
        engine_state = getattr(self.com, "engine_state", None)
        if engine_state is None:
            return None
        try:
            state = await engine_state()
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("engine_state_failed", exc_info=True)
            return None
        if state and state.get("busy") and (state.get("busy_since_s") or 0) >= self._ENGINE_BUSY_HINT_AFTER_S:
            return dict(state)
        return None

    async def list_sessions(self, *, include_dead: bool = False) -> list[SessionInfo]:
        """List all sessions from the registry with their COM properties.

        Reconciles the registry first so the returned list reflects reality
        — dead sessions are pruned, never silently included or silently
        skipped (``include_dead=True`` adds the pruned ones with status ``dead``).
        Serialised through ``_mutation_lock`` so concurrent
        ``open_new_session`` / ``close_session`` cannot leave the snapshot
        and the underlying COM tree out of sync.
        """
        async with self._mutation_lock:
            reconciled = await self._reconcile_locked()
            sessions = await self._list_sessions_locked()
            if not include_dead:
                return sessions
            # #789: sessions the probe found dead are reported as such (and are already deregistered),
            # not silently dropped from the list.
            return [
                *sessions,
                *(
                    SessionInfo(session_id=sid, status="dead", is_primary=(sid == "s1"))
                    for sid in reconciled.get("removed", [])
                ),
            ]

    async def _list_sessions_locked(self) -> list[SessionInfo]:
        """``list_sessions`` body — caller must hold ``_mutation_lock``."""
        result: list[SessionInfo] = []
        for sid in self.registry.list_sessions():
            try:
                ses = self.registry.get_session(sid)

                def _info(s: Any = ses) -> dict[str, Any]:
                    info = s.com.Info
                    return {
                        "tcode": str(info.Transaction),
                        "title": str(s.com.FindById("wnd[0]").Text),
                        "system_name": str(info.SystemName),
                        "client": str(info.Client),
                        "user": str(info.User),
                    }

                with self._com_target(ses, track_dead=False):
                    info = await self.com.run(_info)
                result.append(
                    SessionInfo(
                        session_id=sid,
                        is_primary=(sid == self.registry.primary_session),
                        agent_id=self.registry.get_bound_agent(sid),
                        origin=self.registry.origin_of(sid) or "opened",
                        **info,
                    )
                )
            except SapSessionHaltedError as exc:
                # Alive but stopped in the ABAP debugger: list it, don't hide it (#791).
                result.append(
                    SessionInfo(
                        session_id=sid,
                        is_primary=(sid == self.registry.primary_session),
                        agent_id=self.registry.get_bound_agent(sid),
                        origin=self.registry.origin_of(sid) or "opened",
                        halted_at_breakpoint=str(exc),
                    )
                )
            except Exception:  # pylint: disable=broad-exception-caught
                # Reconcile already ran above, so a COM error here is a
                # transient hiccup; skip the row but keep the session in
                # the registry. The next list_sessions call will reconcile
                # again and prune it if it really is gone.
                logger.warning("Skipping session %s in listing (COM error)", sid)
        return result

    async def close_session(self, session_id: str) -> bool:
        """Close a session by registry ID (e.g. 's2')."""
        async with self._mutation_lock:
            return await self._close_session_locked(session_id)

    async def _close_session_locked(self, session_id: str) -> bool:
        """``close_session`` body — caller must hold ``_mutation_lock``.

        Resolves the target's COM ``.Id`` *inside* the same COM lambda that
        calls ``CloseSession`` so the index is fresh: closing a session
        causes SAP to renumber the remaining ``ses[N]`` indices, so any
        pre-resolved IDs would point at the wrong window after the first
        close. The Python registry is updated regardless of the COM result
        — even on failure we drop the dead reference to avoid drift.

        Exception: a "busy" COM error (``is_transient_busy_error``) — e.g. a
        modal ABAP debugger blocking the message loop — does NOT drop the
        reference. The session is very much alive, just not accepting the
        close command right now; unregistering it here would silently orphan
        a live, in-use session from the registry's point of view, which is
        exactly the collapse issue #791 was about. The caller sees
        ``success=False`` and the session stays put for a retry.
        """
        if not self.registry.has_session(session_id):
            return False
        if self.registry.is_attached(session_id):
            # Ownership guard (issue #1009): a window the user opened is never closed by us.
            logger.warning("close_session_refused_attached", extra={"session_id": session_id})
            return False
        try:
            target = self.registry.get_session(session_id)

            def _close(t: Any = target) -> bool:
                # Get COM ID on the COM thread (Id property requires COM context).
                # CloseSession must run on the TARGET's own connection: the id is a
                # full path (/app/con[N]/ses[M]) and the primary may live on another
                # connection (two sap_login calls), or be dead.
                com_id = str(t.com.Id)
                conn = t.com.Parent
                conn.CloseSession(com_id)  # ownership-checked above (is_attached)
                return True

            with self._com_target(target, track_dead=False):
                result = await self.com.run(_close)
        except SapSessionHaltedError as exc:
            # The close was cancelled while the session sits in the ABAP debugger —
            # nothing was closed, so keep the live session for a retry.
            logger.info("close_session_halted", extra={"session_id": session_id, "error": str(exc)[:200]})
            return False
        except Exception as exc:  # pylint: disable=broad-exception-caught
            if is_transient_busy_error(exc):
                logger.info(
                    "close_session_busy",
                    extra={"session_id": session_id, "error": repr(exc)[:200]},
                )
                return False
            if is_server_fault_error(exc) and await self._session_answers(session_id):
                logger.info("close_session_server_fault", extra={"session_id": session_id, "error": repr(exc)[:200]})
                return False
            result = False
        self.registry.unregister(session_id)
        self._unwatch_orphaned_connections()
        logger.info("close_session", extra={"session_id": session_id, "success": result})
        return result

    async def _session_answers(self, session_id: str) -> bool:
        """True if the session still answers one ``Id`` read (fail-fast probe, no retries)."""
        try:
            target = self.registry.get_session(session_id)
            with self._com_target(target, track_dead=False):
                await self.com.run(lambda: str(target.com.Id), max_retries=0)
        except Exception:  # pylint: disable=broad-exception-caught
            return False
        return True

    # ---- Reconciliation & bulk cleanup (issue #637) ----

    async def reconcile(self) -> dict[str, list[str]]:
        """Probe every tracked session and prune dead ones from the registry.

        Returns ``{"alive": [...], "removed": [...]}``. ``alive`` lists the
        registry IDs that successfully responded to a liveness probe;
        ``removed`` lists the IDs that were pruned because the probe raised.

        The probe touches the live UI tree (``FindById('wnd[0]').Type``)
        instead of the cached ``Info`` sub-object — ``Info`` is a fast-path
        cache that returns the *last known* values for a dead window, so
        a dead session can probe as alive. ``FindById`` forces a real COM
        round-trip and surfaces stale-proxy errors immediately.

        The probe call uses ``max_retries=0`` so the COM thread does NOT
        retry on ``RPC_S_UNKNOWN_IF`` — a stale-interface error on a probe
        means "this session is dead", not "transient — try again".

        A server fault (``RPC_E_SERVERFAULT``, 0x80010105) on a probe proves the
        process answered, so the session is kept as alive (status unknown).

        A "server busy" error (``RPC_E_SERVERCALL_RETRYLATER`` /
        ``RPC_E_CALL_REJECTED``) is **not** treated as dead: it means the SAP
        GUI process's message loop is currently blocked and rejected the
        call outright — most commonly because a modal dialog (e.g. an ABAP
        debugger stopped at a breakpoint) is running its own nested message
        loop. That is a different failure mode than a stale/dead interface,
        and pruning the session for it destroyed the registry the moment a
        breakpoint fired (issue #791). Busy sessions are kept in ``alive``
        so the caller can retry once the dialog is dismissed.
        """
        async with self._mutation_lock:
            return await self._reconcile_locked()

    #: Per-probe timeout, in seconds. Reconciliation must not block forever
    #: on a wedged COM thread — that would deadlock the very recovery path
    #: agents reach for when COM is misbehaving. ``asyncio.wait_for`` bounds
    #: the total queue-wait + execution time; reconcile distinguishes probes
    #: that never got a turn on the worker from probes that actually started
    #: and then hung.
    _RECONCILE_PROBE_TIMEOUT_S: float = 2.0

    #: How long a session may stay classified "busy" (see
    #: ``is_transient_busy_error``) before reconcile gives up and prunes it
    #: like any other dead session. A modal ABAP debugger is expected to
    #: clear within minutes; without this cap a genuinely wedged/corrupted
    #: COM proxy that happens to raise the same busy-flavoured error on every
    #: probe would stay "alive" forever — never pruned, its binding never
    #: freed, with no recovery path (issue #791 follow-up).
    _RECONCILE_BUSY_DEAD_TIMEOUT_S: float = 900.0

    async def _reconcile_locked(self) -> dict[str, list[str]]:
        """``reconcile`` body — caller must hold ``_mutation_lock``."""
        snapshot = list(self.registry.list_sessions())
        alive: list[str] = []
        dead: list[str] = []
        for sid in snapshot:
            try:
                ses = self.registry.get_session(sid)
            except ValueError:
                # Vanished between snapshot and lookup — already gone.
                dead.append(sid)
                continue

            # Set by the probe itself once the COM worker actually runs it, i.e. after
            # any queue and throttle wait behind other calls.
            probe_started = threading.Event()

            def _probe(s: Any = ses, started: threading.Event = probe_started) -> str:
                started.set()
                # FindById on wnd[0] forces a real COM round-trip — Info
                # would happily return cached values for a dead window.
                return str(s.com.FindById("wnd[0]").Type)

            try:
                with self._com_target(ses, track_dead=False):
                    await asyncio.wait_for(
                        self.com.run(_probe, max_retries=0),
                        timeout=self._RECONCILE_PROBE_TIMEOUT_S,
                    )
                self.registry.mark_alive(sid)
                alive.append(sid)
            except (TimeoutError, asyncio.TimeoutError) as exc:
                # Not proof of death, so "busy" (kept up to the busy cap):
                # - the probe never ran: it waited behind another long COM call (#881);
                # - one of our connections is halted at an ABAP breakpoint: calls there
                #   block until a human continues the debugger. Deliberately not limited
                #   to the halted connection, since probes of other sessions time out
                #   queued behind the call the watchdog is about to cancel.
                if not probe_started.is_set() or await self._halted_connections():
                    (alive if self._keep_busy_session(sid, exc) else dead).append(sid)
                    continue
                # The probe ran and got no answer within the budget: the session
                # itself is unresponsive, so treat it as dead and let recovery proceed.
                logger.warning(
                    "reconcile_probe_timeout",
                    extra={
                        "session_id": sid,
                        "bound_to": self.registry.get_bound_agent(sid),
                        "timeout_s": self._RECONCILE_PROBE_TIMEOUT_S,
                        "error": repr(exc)[:200],
                    },
                )
                dead.append(sid)
            except SapSessionHaltedError as exc:
                # The watchdog cancelled the probe: stopped at a breakpoint, alive.
                (alive if self._keep_busy_session(sid, exc) else dead).append(sid)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                if is_transient_busy_error(exc):
                    # The process is there, it just rejected the call while
                    # busy (e.g. a modal ABAP debugger). Not proof of death.
                    if self._keep_busy_session(sid, exc):
                        alive.append(sid)
                    else:
                        dead.append(sid)
                    continue
                if is_server_fault_error(exc):
                    # The call reached the process and it threw: alive, status unknown.
                    logger.info(
                        "reconcile_session_server_fault",
                        extra={"session_id": sid, "error": repr(exc)[:200]},
                    )
                    alive.append(sid)
                    continue
                logger.info(
                    "reconcile_dead_session",
                    extra={
                        "session_id": sid,
                        "bound_to": self.registry.get_bound_agent(sid),
                        "error": repr(exc)[:200],
                    },
                )
                dead.append(sid)

        removed = self.registry.prune(dead)
        self._unwatch_orphaned_connections()
        if removed:
            logger.info(
                "reconcile_complete",
                extra={"alive": alive, "removed": removed},
            )
        return {"alive": alive, "removed": removed}

    def _keep_busy_session(self, sid: str, exc: BaseException) -> bool:
        """Record *sid* as busy; True while it is within ``_RECONCILE_BUSY_DEAD_TIMEOUT_S``.

        A session that never recovers from "busy" is indistinguishable from a truly
        wedged one and must eventually be reclaimable, so the grace period is capped.
        """
        now = time.monotonic()
        busy_for_s = now - self.registry.mark_busy(sid, now)
        if busy_for_s <= self._RECONCILE_BUSY_DEAD_TIMEOUT_S:
            logger.info(
                "reconcile_session_busy",
                extra={
                    "session_id": sid,
                    "bound_to": self.registry.get_bound_agent(sid),
                    "busy_for_s": round(busy_for_s, 1),
                    "error": repr(exc)[:200],
                },
            )
            return True
        logger.warning(
            "reconcile_busy_timeout_exceeded",
            extra={
                "session_id": sid,
                "bound_to": self.registry.get_bound_agent(sid),
                "busy_for_s": round(busy_for_s, 1),
                "timeout_s": self._RECONCILE_BUSY_DEAD_TIMEOUT_S,
                "error": repr(exc)[:200],
            },
        )
        return False

    async def _halted_connections(self) -> dict[str, str]:
        """Our SAP connections with an open ABAP debugger (see ``ComThread.halted_connections``)."""
        halted_connections = getattr(self.com, "halted_connections", None)
        if halted_connections is None:
            return {}
        try:
            result = halted_connections()
            if inspect.isawaitable(result):
                result = await result
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("halted_connections_failed", exc_info=True)
            return {}
        return dict(result) if isinstance(result, dict) else {}

    async def reset_to_primary(self) -> dict[str, list[str]]:
        """Close every session except the primary one.

        Reconciles first so we don't try to close already-dead sessions,
        then iterates the surviving non-primary sessions and closes them
        one at a time (each ``CloseSession`` may renumber sibling indices,
        so we resolve+close inside a single COM lambda per victim).

        Returns a dict with:
          - ``closed``        — registry IDs successfully closed
          - ``remaining``     — registry IDs still active afterwards
          - ``killed_agents`` — agent IDs that had been bound to closed
                                sessions; their next call will fail and
                                they should re-bind to a new session
          - ``errors``        — human-readable error strings, one per
                                failed close attempt
          - ``skipped_attached`` — attached (user-owned) sessions that were
                                left open on purpose (issue #1009)
        """
        async with self._mutation_lock:
            await self._reconcile_locked()
            # Busy-agnostic on purpose (issue #791 follow-up): the responsive-
            # preferring `registry.primary_session` would make a busy primary
            # (e.g. mid-breakpoint-debug) look like a victim while an idle
            # stray session looks "primary" — exactly inverting this sweep's
            # contract. `canonical_primary_session` always keeps 's1' (or the
            # lowest id) regardless of busy state.
            primary = self.registry.canonical_primary_session()
            all_others = [sid for sid in self.registry.list_sessions() if sid != primary]
            # Attached sessions belong to the user: report them, never close them (issue #1009).
            skipped_attached = [sid for sid in all_others if self.registry.is_attached(sid)]
            victims = [sid for sid in all_others if not self.registry.is_attached(sid)]
            closed: list[str] = []
            errors: list[str] = []
            killed_agents: list[str] = []
            for sid in victims:
                bound = self.registry.get_bound_agent(sid)
                try:
                    ok = await self._close_session_locked(sid)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    errors.append(f"{sid}: {exc}")
                    # _close_session_locked unregisters even on exception,
                    # but a raise here means we never reached that line —
                    # double-check and prune if needed.
                    if self.registry.has_session(sid):
                        self.registry.prune([sid])
                    continue
                # ``_close_session_locked`` unregisters before returning in
                # almost every case — even when CloseSession raised
                # internally — so "registry slot freed" is normally the
                # right success signal, not the COM-level boolean. The one
                # exception is a "busy" COM error (issue #791: e.g. a modal
                # debugger), where it deliberately leaves the session
                # registered rather than orphaning a live session — that
                # case falls into the ``else`` branch below as a real error.
                # ``ok=False`` with a freed slot just means COM complained on
                # the way out; we still mark it as closed AND record the COM
                # warning so the agent can see the backend chatter without
                # misreading "still pending".
                slot_freed = not self.registry.has_session(sid)
                if slot_freed:
                    closed.append(sid)
                    if bound:
                        killed_agents.append(bound)
                    if not ok:
                        errors.append(f"{sid}: closed but COM CloseSession returned False")
                else:
                    # The slot survived — that's a real failure. The
                    # session is still in the registry and a follow-up
                    # call may try to use it.
                    errors.append(f"{sid}: close failed and registry slot is still occupied")
            # Final reconcile in case CloseSession left anything behind.
            await self._reconcile_locked()
            remaining = list(self.registry.list_sessions())
            logger.info(
                "reset_to_primary",
                extra={
                    "primary": primary,
                    "closed": closed,
                    "remaining": remaining,
                    "killed_agents": killed_agents,
                    "errors": errors,
                    "skipped_attached": skipped_attached,
                },
            )
            return {
                "closed": closed,
                "remaining": remaining,
                "killed_agents": killed_agents,
                "errors": errors,
                "skipped_attached": [sid for sid in skipped_attached if sid in remaining],
            }

    async def bind_session(self, session_id: str, agent_id: str, *, force: bool = False) -> str | None:
        """Bind an agent to a session.

        Strict by default (#643): raises ``SessionBindConflictError`` if the
        session is bound to a different agent. Pass ``force=True`` to take
        over.
        """
        prev = self.registry.get_bound_agent(session_id)
        self.registry.bind(session_id, agent_id, force=force)
        return prev

    async def session_origin(self, session_id: str) -> str | None:
        """``"opened"`` / ``"attached"`` for a registered session, else None."""
        return self.registry.origin_of(session_id)

    async def detach_session(self, session_id: str) -> str | None:
        """Forget a session without touching SAP GUI (issue #1009).

        Unregisters it, stops watching its connection and drops the agent binding.
        Zero COM calls: the SAP window stays open. Returns the agent that was bound, if any.
        Works for any origin; it is the only way to drop an attached session.
        """
        async with self._mutation_lock:
            if not self.registry.has_session(session_id):
                raise ValueError(f"Session '{session_id}' not found.")
            prev = self.registry.get_bound_agent(session_id)
            # _session_connections holds sessions weakly: keep the object alive until the
            # orphan sweep has run, or the entry vanishes and the watchdog never unwatches.
            session = self.registry.get_session(session_id)
            self.registry.unregister(session_id)  # also drops the binding
            self._unwatch_orphaned_connections()
            del session
            logger.info("detach_session", extra={"session_id": session_id})
            return prev

    async def release_session(self, session_id: str) -> str | None:
        """Release agent binding from a session."""
        prev = self.registry.get_bound_agent(session_id)
        self.registry.release(session_id)
        return prev

    async def has_session(self, session_id: str) -> bool:
        """Check whether a session exists in the registry."""
        return self.registry.has_session(session_id)

    # ---- SapUiInspection ----

    async def get_status_bar(self) -> StatusBarInfo:
        """Read the SAP status bar."""
        session = self.require_session()

        def _read() -> tuple[str, str, str | None, str | None, list[str]]:
            wnd_id = _active_window_id(session)
            sbar = session.find_by_id(f"{wnd_id}/sbar", raise_error=False)
            if sbar is None:
                return "", "", None, None, []
            sb = cast(Any, sbar)
            text, msg_type = str(sb.text), str(sb.message_type)
            try:
                message_id: str | None = str(sb.message_id) or None
                message_number: str | None = str(sb.message_number) or None
                params = [str(sb.message_parameter(i)) for i in range(4)]
                while params and not params[-1]:
                    params.pop()
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug("status_bar message fields unavailable", exc_info=True)
                message_id, message_number, params = None, None, []
            return text, msg_type, message_id, message_number, params

        text, msg_type, message_id, message_number, params = await self.com.run(_read, retry_server_fault=True)
        bar_type: StatusBarType = cast(StatusBarType, msg_type) if msg_type in ("S", "E", "W", "I", "A") else "none"
        logger.debug(
            "status_bar",
            extra={"type": bar_type, "status_text": text, "message_id": message_id, "message_number": message_number},
        )
        return StatusBarInfo(
            success=True,
            type=bar_type,
            message=text,
            message_id=message_id,
            message_number=message_number,
            message_parameters=params,
        )

    async def get_screen_info(self) -> ScreenInfo:
        """Get technical screen information."""
        session = self.require_session()

        def _read() -> dict[str, Any]:
            wnd_id = _active_window_id(session)
            info = session.info
            wnd = session.find_by_id(wnd_id)
            return {
                "transaction": str(info.transaction),
                "title": str(cast(Any, wnd).text),
                "program": str(info.program),
                "dynpro": str(info.screen_number),
                "system_name": str(info.system_name),
                "client": str(info.client),
                "user": str(info.user),
            }

        data = await self.com.run(_read, retry_server_fault=True)
        return ScreenInfo(success=True, url="desktop://sap", **data)

    async def get_screen_text(  # pylint: disable=unused-argument
        self, include_dropdown_options: bool = False, keep_duplicate_labels: bool = False
    ) -> ScreenText:
        """Get readable text from the current screen via dump_tree.

        Labels and buttons are de-duplicated by default. Pass ``keep_duplicate_labels`` to get every label, in screen
        order, when the position of a label carries meaning (e.g. a list whose owner is only printed when it changes:
        a repeated value must not vanish).
        """
        session = self.require_session()

        def _read() -> dict[str, Any]:
            wnd_id = _active_window_id(session)
            wnd = session.find_by_id(wnd_id)
            title = str(cast(Any, wnd).text)
            sbar = session.find_by_id(f"{wnd_id}/sbar", raise_error=False)
            sbar_text = str(cast(Any, sbar).text) if sbar is not None else ""
            tree = cast(Any, wnd).dump_tree()

            labels, buttons, tabs, content = [], [], [], []
            for elem in _flatten(tree):
                t = elem.type_as_number
                txt = elem.text.strip()
                if not txt:
                    continue
                if t == 30:  # GuiLabel
                    labels.append(txt)
                elif t == 40:  # GuiButton
                    buttons.append(txt)
                elif t == 91:  # GuiTab
                    tabs.append(txt)
                else:
                    content.append(txt)

            return {
                "title": title,
                "status_bar": sbar_text or None,
                "tabs": tabs,
                "labels": labels if keep_duplicate_labels else list(dict.fromkeys(labels)),
                "buttons": list(dict.fromkeys(buttons)),
                "table_headers": [],
                "main_content": content,
            }

        data = await self.com.run(_read, retry_server_fault=True)
        return ScreenText(success=True, **data)

    async def discover_fields(self) -> list[FieldInfo]:
        """Discover input fields, radio buttons, checkboxes, and pushbuttons on screen."""
        session = self.require_session()

        def _discover() -> list[dict[str, Any]]:
            wnd_id = _active_window_id(session)
            usr = session.find_by_id(f"{wnd_id}/usr")
            tree = cast(Any, usr).dump_tree()
            flat = _flatten(tree)
            return _discover_fields_from_tree(flat)

        items = await self.com.run(_discover, retry_server_fault=True)
        logger.debug("discover_fields", extra={"count": len(items)})
        return [FieldInfo(**item) for item in items]

    async def get_form_fields(self, *, include_dropdown_options: bool = False) -> FormFieldsResult:
        """Detect form fields with their current values and associated labels."""

        session = self.require_session()

        def _discover() -> tuple[list[dict[str, Any]], str]:
            wnd_id = _active_window_id(session)
            usr = session.find_by_id(f"{wnd_id}/usr")
            tree = cast(Any, usr).dump_tree()
            flat = _flatten(tree)

            # Build label map: name -> label text
            label_map: dict[str, str] = {}
            for elem in flat:
                if elem.type_as_number == 30 and elem.text.strip():  # GuiLabel
                    label_map[elem.name] = elem.text.strip()

            # Type number to SapFieldType mapping
            type_map = {
                31: "text",  # GuiTextField
                32: "text",  # GuiCTextField
                33: "text",  # GuiPasswordField
                34: "dropdown",  # GuiComboBox
                42: "checkbox",  # GuiCheckBox
                41: "radio",  # GuiRadioButton
            }

            fields: list[dict[str, Any]] = []
            for elem in flat:
                if elem.type_as_number not in type_map:
                    continue
                field_type = type_map[elem.type_as_number]
                label_text = label_map.get(elem.name, elem.name)
                field_dict: dict[str, Any] = {
                    "id": elem.id,
                    "label": label_text,
                    "field_type": field_type,
                    "current_value": elem.text if elem.text else None,
                }
                if field_type in ("checkbox", "radio"):
                    # elem.text is the caption, which every labelled box has: the state is its Selected property
                    field_dict["checked"] = _read_selected(session, elem.id)
                fields.append(field_dict)
            return fields, wnd_id

        items, active_wnd = await self.com.run(_discover, retry_server_fault=True)
        logger.debug("get_form_fields", extra={"count": len(items)})

        fields = [FormField(**item) for item in items]
        if include_dropdown_options:
            for field in fields:
                if field.field_type == SapFieldType.DROPDOWN:
                    field.options = await self.get_dropdown_options(field.label)

        return FormFieldsResult(
            success=True,
            fields=fields,
            active_window=active_wnd,
        )

    async def discover_buttons(self) -> list[ButtonInfo]:
        """Discover clickable buttons on the current screen."""
        session = self.require_session()

        def _discover() -> list[dict[str, Any]]:
            wnd_id = _active_window_id(session)
            wnd = session.find_by_id(wnd_id)
            tree = cast(Any, wnd).dump_tree()
            buttons: list[dict[str, Any]] = []
            for elem in _flatten(tree):
                if elem.type_as_number != 40:  # GuiButton
                    continue
                label = elem.text.strip()
                if not label:
                    label = elem.tooltip.strip()
                if label:
                    buttons.append({"label": label, "id": elem.id, "selector": elem.id})
            return buttons

        items = await self.com.run(_discover, retry_server_fault=True)
        logger.debug("discover_buttons", extra={"count": len(items)})
        return [ButtonInfo(**item) for item in items]

    async def get_snapshot(self) -> ComTreeSnapshot:
        """Get a text dump of the SAP GUI element tree.

        Returns ComTreeSnapshot — an indented tree of element types, names,
        and text values from dump_tree(). This is NOT an ARIA snapshot.
        Used for LLM context, not structured parsing.
        """
        snapshot, *_ = await self.get_snapshot_with_depth()
        return snapshot

    async def get_snapshot_with_depth(
        self, depth: int | None = None, root: str | None = None, exclude: list[str] | None = None
    ) -> tuple[ComTreeSnapshot, int, int, int]:
        """Get a text dump with optional truncation and metadata.

        Args:
            depth: If given, truncate the tree to this many levels (counted from *root*).
            root: Element id to dump instead of the active window, e.g. ``wnd[0]/usr``.
            exclude: Element ids whose subtrees are left out, e.g. ``wnd[0]/mbar``.

        Returns:
            (snapshot, max_depth_found, elements_hidden, elements_excluded)

        Raises:
            ValueError: *root* does not exist on the current screen.
        """
        from sapguimcp.backend.desktop._snapshot_render import (  # pylint: disable=import-outside-toplevel
            render_snapshot_lines,
        )
        from sapguimcp.backend.desktop._truncation import (  # pylint: disable=import-outside-toplevel
            prune_tree,
            truncate_tree,
        )

        session = self.require_session()

        def _dump() -> tuple[str, int, int, int]:
            start = session.find_by_id(root or _active_window_id(session), raise_error=False)
            if start is None:
                raise ValueError(f"Element '{root}' not found on the current screen. Copy an id= from the snapshot.")
            if not hasattr(start, "dump_tree"):  # only containers (user area, shells, tabs, ...) have children
                raise ValueError(f"Element '{root}' has no child elements. Pass a container id as root.")
            tree = cast(Any, start).dump_tree()

            max_depth_found = 0
            elements_hidden = 0
            elements_excluded = 0

            if exclude:
                tree, elements_excluded = prune_tree(tree, exclude)

            if depth is not None:
                tree, max_depth_found, elements_hidden = truncate_tree(tree, depth)

            lines = render_snapshot_lines(tree)

            if elements_hidden > 0:
                lines.append(
                    f"\n[Truncated at depth {depth}: "
                    f"{elements_hidden} elements hidden. "
                    f"Full tree depth is {max_depth_found}. "
                    f"Use depth={max_depth_found} to see everything.]"
                )

            return "\n".join(lines), max_depth_found, elements_hidden, elements_excluded

        text, max_depth_found, elements_hidden, elements_excluded = await self.com.run(_dump, retry_server_fault=True)
        return ComTreeSnapshot(text), max_depth_found, elements_hidden, elements_excluded

    async def take_screenshot(self) -> bytes:
        """Take a screenshot of the SAP GUI window."""
        session = self.require_session()

        def _screenshot() -> bytes:
            wnd_id = _active_window_id(session)
            wnd = session.find_by_id(wnd_id)
            tmp = os.path.join(tempfile.gettempdir(), "sapgui_screenshot.png")
            cast(Any, wnd).hard_copy(tmp, 2)  # 2 = PNG
            with open(tmp, "rb") as f:
                data = f.read()
            os.unlink(tmp)
            return data

        try:
            result = await self.com.run(_screenshot)
            logger.debug("screenshot", extra={"bytes": len(result)})
            return result
        except Exception:
            logger.exception("screenshot")
            raise

    async def read_table(
        self,
        start_row: int = 1,
        end_row: int | None = None,
        max_rows: int = 100,
    ) -> TableData:
        """Read data from an ALV grid or table control."""
        session = self.require_session()

        def _read() -> dict[str, Any]:  # pylint: disable=too-many-locals

            # Find grid or table in the full window tree (not just usr).
            # SE16N places ALV grids in wnd[0]/shellcont, not wnd[0]/usr.
            wnd_id = _active_window_id(session)
            wnd = session.find_by_id(wnd_id)
            tree = cast(Any, wnd).dump_tree()
            grid_id = None
            grid_type = 0
            grid: Any = None
            for elem in _flatten(tree):
                if elem.type_as_number == 80:
                    grid_id = elem.id
                    grid_type = 80
                    break
                if elem.type_as_number == 122:
                    # A shell can also be a tree (SLG1 shows one next to its grid), and the dump calls both
                    # "GuiShell": resolve the shell to tell them apart and skip everything that is not a grid.
                    shell = session.find_by_id(elem.id)
                    if isinstance(shell, GuiGridView):
                        grid_id = elem.id
                        grid_type = 122
                        grid = shell
                        break

            if grid_id is None:
                return {"headers": [], "rows": [], "total_rows": 0, "start_row": 1}

            if grid is None:
                grid = session.find_by_id(grid_id)
            if isinstance(grid, GuiGridView):
                row_count = cast(Any, grid).row_count
                col_order = cast(Any, grid).column_order
                # col_order may be a Python list (sapsucker) or COM collection
                headers = (
                    list(col_order)
                    if isinstance(col_order, list)
                    else [str(col_order(ci)) for ci in range(col_order.Count)]
                )

                actual_end = min(end_row or (start_row + max_rows - 1), row_count)
                rows = _read_grid_rows(grid, headers, start_row - 1, actual_end)

                return {
                    "headers": headers,
                    "rows": rows,
                    "total_rows": row_count,
                    "start_row": start_row,
                    # No rows in range (e.g. an empty grid clamps actual_end to 0):
                    # report end_row=None rather than an out-of-range 0, which the
                    # TableData model rejects (end_row has ge=1). See issue #799.
                    "end_row": actual_end if actual_end >= start_row else None,
                }

            if grid_type == 80:
                with _maximized_main_window(session, grid_id):
                    return _read_table_control(session.find_by_id(grid_id), start_row, end_row, max_rows)

            return {"headers": [], "rows": [], "total_rows": 0, "start_row": 1}

        try:
            data = await self.com.run(_read)
        except Exception:
            logger.exception("read_table")
            raise
        rows = [TableRow(**r) for r in data.pop("rows", [])]
        logger.debug(
            "read_table",
            extra={"rows": len(rows), "start": data.get("start_row"), "end": data.get("end_row")},
        )
        return TableData(success=True, rows=rows, **data)

    async def click_table_cell(self, row: int, column: int | str, action: str = "click") -> TableCellClickResult:
        """Click a cell in an ALV grid table."""
        session = self.require_session()

        def _click() -> None:

            wnd_id = _active_window_id(session)
            wnd = session.find_by_id(wnd_id)
            tree = cast(Any, wnd).dump_tree()
            for elem in _flatten(tree):
                if elem.type_as_number == 122:
                    grid = session.find_by_id(elem.id)
                    if isinstance(grid, GuiGridView):
                        col_name = str(column)
                        if isinstance(column, int):
                            col_order = cast(Any, grid).column_order
                            col_count = len(col_order) if isinstance(col_order, list) else col_order.Count
                            if not 0 <= column < col_count:
                                # Clearer than the raw IndexError ("list index out of
                                # range") the COM/list access would otherwise raise. #799
                                raise ValueError(
                                    f"Column index {column} is out of range: grid has {col_count} column(s)"
                                )
                            col_name = str(col_order[column]) if isinstance(col_order, list) else str(col_order(column))
                        if action in ("dblclick", "double_click"):
                            cast(Any, grid).double_click(row - 1, col_name)
                        else:
                            cast(Any, grid).click(row - 1, col_name)
                        return
            raise ValueError("No ALV grid found on screen")

        try:
            await self.com.run(_click)
            return TableCellClickResult(success=True, row=row, column=str(column), selector_used="com")
        except Exception as e:
            return TableCellClickResult(success=False, row=row, column=str(column), selector_used="com", error=str(e))

    async def modify_cell(
        self,
        row: int,
        column: int | str,
        value: str,
        expected_current: str | None = None,
        expected_row: dict[str, str] | None = None,
        allow_empty_row: bool = False,
    ) -> ModifyCellResult:
        """Write one cell of the editable ALV grid or table control on screen and read it back (#1010).

        Never writes a cell other than the requested one. A grid addresses rows absolutely, and an untransferred row is
        loaded before it is read. A table control only holds its window: a row outside it is scrolled to the top, and
        the window line is computed from the scroll position read after the scroll; the cell's own id must name that
        line and column. ``expected_current`` / ``expected_row`` turn the write into a compare-and-swap against a row
        that moved since it was read. ``allow_empty_row`` permits a table control's empty lines after its last row.
        The change usually stays in the frontend until Enter or a save; some grids react at once.
        """
        session = self.require_session()
        # set on the COM thread; read here if the call ends in an error (e.g. a watchdog halt)
        write_started = False
        table_type: str | None = None
        scrolled = False
        scroll_sent = False  # a table control scroll was sent: it submits the screen (a grid's load does not)

        def _expected(resolve: Callable[[str], str], col: str) -> list[tuple[str, str]]:
            # Every condition is kept, also two on the same column (expected_current and an expected_row entry).
            expected = [(resolve(k), v.strip()) for k, v in (expected_row or {}).items()]
            if expected_current is not None:
                expected.append((col, expected_current.strip()))
            return expected

        def _grid_cell(grid: Any, wnd_id: str) -> _CellAccess:
            nonlocal scrolled
            row_count = int(grid.row_count)
            if not 1 <= row <= row_count:
                raise ValueError(f"Row {row} is out of range: the grid has {row_count} row(s).")
            columns = _grid_column_names(grid)
            col = _resolve_grid_column(columns, column)
            expected = _expected(lambda k: _resolve_grid_column(columns, k), col)
            row0 = row - 1
            # An untransferred row reads blank or as a placeholder, its changeable state included: load it first.
            if _row_not_fully_loaded({c: str(grid.get_cell_value(row0, c)) for c in columns}, row0):
                try:
                    grid.first_visible_row = row0
                except Exception as exc:
                    raise ValueError(f"Could not scroll to row {row} to load it ({exc}).") from exc
                scrolled = True
                if (now_wnd := _active_window_id(session)) != wnd_id:
                    raise ValueError(f"Scrolling to row {row} opened window {now_wnd}: handle it first.")
            if not grid.get_cell_changeable(row0, col):
                raise ValueError(f"The cell in row {row}, column {col} is not editable.")
            cell_type = str(grid.get_cell_type(row0, col))  # an error here refuses the write: the type is unknown
            if cell_type != "Normal":  # lang-ok: COM cell type
                raise ValueError(f"The cell in row {row}, column {col} is a {cell_type} cell; only text cells.")
            current = {c: str(grid.get_cell_value(row0, c)).strip() for c in {col, *(c for c, _ in expected)}}

            def write(text: str) -> None:
                grid.modify_cell(row0, col, text)

            def read() -> str:
                return str(grid.get_cell_value(row0, col)).strip()

            return col, expected, current, write, read

        def _table_control_cell_of(control: Any, element_id: str, wnd_id: str) -> _CellAccess:
            nonlocal scrolled, scroll_sent
            columns = _table_control_columns(getattr(control, "com", getattr(control, "_com", control)))
            col_index, col = _resolve_table_control_column(columns, column)
            expected = _expected(lambda k: _resolve_table_control_column(columns, k)[1], col)

            def _read_view() -> _TableControlView:
                view = _table_control_view(session, element_id)
                if not 1 <= row <= view.row_count:
                    raise ValueError(
                        f"Row {row} is out of range: the table control has {view.total} row(s) and "
                        f"{view.row_count - view.total} empty line(s) after them."
                    )
                if row > view.total and not allow_empty_row:
                    raise ValueError(
                        f"Row {row} is an empty line after the table control's last row ({view.total}); pass "
                        "allow_empty_row=True to write into it. A last row that is only partly visible on screen "
                        "also reads as empty."
                    )
                return view

            view = _read_view()
            line = _line_in_view(view, row)
            if line is None:
                if "/tabp" in element_id:
                    raise ValueError(
                        f"Row {row} is outside the table control's window, and the control lies in a tab subscreen, "
                        "where scrolling can crash SAP GUI (#387, #937). Scroll it by hand so the row is in view, "
                        "or write a row that is."
                    )
                scrolled = scroll_sent = True  # set before the scroll is sent: a refusal after it must still report it
                _scroll_table_control(session, element_id, row, wnd_id)
                view = _read_view()  # the scroll invalidated the old control
                line = _line_in_view(view, row)
                if line is None:
                    status = _status_bar_text(session, wnd_id)
                    raise ValueError(
                        f"Row {row} could not be brought into view; the table control now shows rows {view.top + 1} "
                        f"to {view.top + view.visible}."
                        + (f" Status bar: {status}" if status else "")  # lang-ok: our own message
                    )
            cell = _table_control_cell(view, row, line, col_index, col, columns)
            index_of = {header: i for i, (header, _) in enumerate(columns)}
            current: dict[str, str] = {}
            for c, _ in expected:
                try:
                    key_cell = _table_control_text_cell(view, row, line, index_of[c], c, columns)
                    current[c] = str(key_cell.Text).strip()
                except ValueError as exc:  # another cell or not a text field
                    raise ValueError(f"expected_row column {c}: {exc}") from exc
                except Exception as exc:
                    raise ValueError(f"Column {c} has no cell in row {row} on screen to compare ({exc}).") from exc
            current[col] = str(cell.Text).strip()
            # Last check before the write: nothing between here and the write makes a round trip to the server.
            _check_scroll_position(view)

            def write(text: str) -> None:
                cell.Text = text

            def read() -> str:
                return str(cell.Text).strip()

            return col, expected, current, write, read

        def _modify() -> ModifyCellResult:
            nonlocal write_started, table_type
            found = _locate_table(session)
            if found is None:
                raise ValueError("No ALV grid or table control on screen.")
            control, table_type, element_id = found
            wnd_id = _active_window_id(session)
            if table_type == "GuiGridView":  # lang-ok: COM type name
                col, expected, current, write, read = _grid_cell(control, wnd_id)
                commit_note = "The change usually reaches SAP only with Enter or a save (some grids react at once)"
            else:
                col, expected, current, write, read = _table_control_cell_of(control, element_id, wnd_id)
                commit_note = "The change reaches SAP only with Enter or a save"
            previous = current[col]
            differing = [f"{c} holds '{current[c]}', not '{v}'" for c, v in expected if current[c] != v]
            if differing:
                raise ValueError(
                    f"Row {row} is not the expected row: {'; '.join(differing)}. It may have moved since it was read."
                )
            status_before = _status_bar_text(session, wnd_id)
            base: dict[str, Any] = {
                "row": row,
                "column": col,
                "previous_value": previous,
                "table_type": table_type,
                "scrolled": scrolled,
            }
            try:
                write_started = True
                write(value)
            except Exception as exc:
                try:
                    now: str | None = read()
                except Exception:
                    now = None
                if now is not None and now != previous:
                    return ModifyCellResult.failure(
                        f"The write raised an error ({exc}), but the cell changed from '{previous}' to '{now}'.",
                        value=now,
                        written=True,
                        **base,
                    )
                state = "could not be read again" if now is None else f"still reads '{previous}'"
                return ModifyCellResult.failure(
                    f"The write raised an error ({exc}) and the cell {state}: it is unknown whether anything was "
                    "written.",
                    value=now or "",
                    **base,
                )
            try:
                post_wnd = _active_window_id(session)
                notes = []
                if post_wnd != wnd_id:
                    notes.append(f"The write opened window {post_wnd}: handle it first.")
                status_after = _status_bar_text(session, post_wnd)
                if status_after and status_after != status_before:
                    notes.append(f"Status bar: {status_after}")  # lang-ok: our own message
                actual = read()
            except Exception as exc:
                return ModifyCellResult.failure(
                    f"The cell was written but could not be read back: {exc}", written=True, **base
                )
            taken = actual == value.strip()
            if taken:
                notes.append(f"{commit_note}: press Enter to run its input checks, then save.")
            result: dict[str, Any] = {"value": actual, "note": " ".join(notes), "active_window": post_wnd, **base}
            if taken:
                return ModifyCellResult(written=True, **result)
            if actual == previous:
                return ModifyCellResult.failure(
                    f"The cell still holds '{previous}': SAP did not take '{value.strip()}'.", **result
                )
            return ModifyCellResult.failure(
                f"The cell in row {row}, column {col} changed from '{previous}' to '{actual}', "
                f"not to the requested '{value.strip()}'.",
                written=True,
                **result,
            )

        try:
            return await self.com.run(_modify)
        except Exception as e:
            logger.debug("modify_cell refused or failed", exc_info=True)
            where: dict[str, Any] = {"row": row, "column": str(column), "table_type": table_type, "scrolled": scrolled}
            if write_started:  # e.g. the session was halted after the write was sent
                return ModifyCellResult.failure(
                    f"{e} The write was already sent: it is unknown whether the cell was modified; read it again.",
                    **where,
                )
            after_scroll = " The scroll may already have submitted the screen." if scroll_sent else ""
            return ModifyCellResult.failure(f"{e} No cell was modified.{after_scroll}", **where)

    async def get_dropdown_options(self, label: str) -> list[str]:
        """Get options from a GuiComboBox dropdown found by label.

        Returns a list of ``"KEY - Display Value"`` strings or an empty list if the field is not
        found or is not a combobox.
        """
        session = self.require_session()

        def _read_options() -> list[str]:
            try:
                wnd_id = _active_window_id(session)
                cmb = find_combobox_by_label(session, label, wnd_id=wnd_id)
                if cmb is None:
                    return []
                return [f"{e.key} - {e.value}" for e in cmb.entries]
            except Exception:
                logger.warning("Failed to read dropdown options", extra={"label": label})
                return []

        return await self.com.run(_read_options)

    async def get_page_title(self) -> str:
        """Get the current window title."""
        session = self.require_session()

        def _title() -> str:
            wnd_id = _active_window_id(session)
            return str(cast(Any, session.find_by_id(wnd_id)).text)

        return await self.com.run(_title, retry_server_fault=True)

    # ---- SapUiPrimitives (only press_key in Phase 1) ----

    async def press_key(self, key: str) -> KeyboardResult:
        """Send a keyboard shortcut via SAP VKey."""
        session = self.require_session()
        try:
            vkey = key_to_vkey(key)
        except KeyError as exc:  # its message names the known keys
            return KeyboardResult(success=False, key=key, error=str(exc.args[0]))

        def _press() -> tuple[str, str, str, str]:
            wnd_id = _active_window_id(session)
            wnd = session.find_by_id(wnd_id)
            cast(Any, wnd).send_v_key(vkey)
            # Re-detect active window after the key press (may have opened/closed a popup)
            post_wnd = _active_window_id(session)
            title = str(cast(Any, session.find_by_id(post_wnd)).text)
            sbar = session.find_by_id(f"{post_wnd}/sbar", raise_error=False)
            if sbar is None:
                return title, "", "", post_wnd
            return title, str(cast(Any, sbar).text), str(cast(Any, sbar).message_type), post_wnd

        try:
            title, sbar_text, sbar_type, active_wnd = await self.com.run(_press)
            resolved_type: StatusBarType = (
                cast(StatusBarType, sbar_type) if sbar_type in ("S", "E", "W", "I", "A") else "none"
            )
            logger.debug("press_key", extra={"key": key, "vkey": vkey, "title": title})
            return KeyboardResult(
                success=True,
                key=key,
                page_title=title,
                status_bar_read=True,
                status_bar_type=resolved_type,
                status_bar_message=sbar_text,
                active_window=active_wnd,
            )
        except Exception as e:
            return KeyboardResult(success=False, key=key, error=str(e))

    # ---- Stub methods (Phase 2 + 3) ----

    async def fill_field(self, label: str, value: str) -> None:
        """Fill a labelled input field.

        Detects GuiComboBox fields and sets them by matching the display text
        against the dropdown entries, setting the Key property instead of Text.
        """
        session = self.require_session()

        def _fill() -> None:
            wnd_id = _active_window_id(session)
            flat_tree = _dump_flat_tree(session, wnd_id)
            field = find_field_by_label(session, label, flat_tree, wnd_id=wnd_id)
            if field is None:
                raise ValueError(f"Field not found: {label}")
            _set_field_value(_unwrap_com(field), value)

        await self.com.run(_fill)
        logger.info("fill_field", extra={"label": label})

    async def fill_main_input(self, value: str, labels: list[str]) -> bool:
        """Fill the main form input — try each label, fill first match."""
        session = self.require_session()

        def _fill() -> bool:
            wnd_id = _active_window_id(session)
            flat_tree = _dump_flat_tree(session, wnd_id)
            for lbl in labels:
                field = find_field_by_label(session, lbl, flat_tree, wnd_id=wnd_id)
                if field is not None:
                    _set_field_value(_unwrap_com(field), value)
                    return True
            return False

        result = await self.com.run(_fill)
        logger.info("fill_main_input", extra={"found": result})
        return result

    async def fill_form(self, fields: dict[str, str]) -> FillFormResult:
        """Fill multiple form fields."""

        session = self.require_session()

        def _fill() -> dict[str, Any]:
            wnd_id = _active_window_id(session)
            flat_tree = _dump_flat_tree(session, wnd_id)
            filled: list[str] = []
            not_found: list[str] = []
            errors: list[dict[str, str]] = []
            for label, value in fields.items():
                try:
                    field = find_field_by_label(session, label, flat_tree, wnd_id=wnd_id)
                    if field is None:
                        not_found.append(label)
                        continue
                    _set_field_value(_unwrap_com(field), value)
                    filled.append(label)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    errors.append({"field": label, "error": str(exc)})  # lang-ok: dict key
            return {"filled": filled, "not_found": not_found, "errors": errors, "wnd_id": wnd_id}

        data = await self.com.run(_fill)
        logger.info(
            "fill_form",
            extra={"filled": len(data["filled"]), "not_found": len(data["not_found"]), "errors": len(data["errors"])},
        )
        has_failures = len(data["not_found"]) > 0 or len(data["errors"]) > 0
        error_msg = None
        if has_failures:
            parts = []
            if data["not_found"]:
                parts.append(f"Fields not found: {', '.join(data['not_found'])}")  # lang-ok: our own message
            if data["errors"]:
                parts.append(f"Errors: {', '.join(e['field'] for e in data['errors'])}")
            error_msg = "; ".join(parts)
        return FillFormResult(
            success=not has_failures,
            error=error_msg,
            filled=data["filled"],
            not_found=data["not_found"],
            errors=[FieldFillError(**e) for e in data["errors"]],
            active_window=data["wnd_id"],
        )

    async def click_button(self, label: str) -> None:
        """Click a button by label."""
        session = self.require_session()

        def _click() -> None:
            wnd_id = _active_window_id(session)
            btn = find_button_by_label(session, label, wnd_id=wnd_id)
            if btn is None:
                raise ValueError(f"Button not found: {label}")
            cast(Any, btn).press()

        await self.com.run(_click)
        logger.info("click_button", extra={"label": label})

    async def click_tab(self, label: str) -> None:
        """Click a tab by label."""
        session = self.require_session()

        def _click() -> None:
            wnd_id = _active_window_id(session)
            tab = find_tab_by_label(session, label, wnd_id=wnd_id)
            if tab is None:
                raise ValueError(f"Tab not found: {label}")
            cast(Any, tab).select()

        await self.com.run(_click)
        logger.info("click_tab", extra={"label": label})

    async def type_text(self, text: str) -> None:
        """Type text into the focused element."""
        session = self.require_session()

        def _type() -> None:
            wnd_id = _active_window_id(session)
            wnd = session.find_by_id(wnd_id)
            focus_elem = cast(Any, wnd).focused_element
            if focus_elem is not None:
                focus_elem.text = text
            else:
                raise ValueError("No focused element found")

        await self.com.run(_type)
        logger.info("type_text", extra={"length": len(text)})

    async def set_checkbox(self, label: str, checked: bool) -> None:
        """Set a checkbox by label."""
        session = self.require_session()

        def _set() -> None:
            wnd_id = _active_window_id(session)
            chk = find_checkbox_by_label(session, label, wnd_id=wnd_id)
            if chk is None:
                raise ValueError(f"Checkbox not found: {label}")
            cast(Any, chk).selected = checked

        await self.com.run(_set)
        logger.info("set_checkbox", extra={"label": label, "checked": checked})

    async def set_radio_button(self, label: str) -> None:
        """Select a radio button by label."""
        session = self.require_session()

        def _set() -> None:
            wnd_id = _active_window_id(session)
            rad = find_radio_by_label(session, label, wnd_id=wnd_id)
            if rad is None:
                raise ValueError(f"Radio button not found: {label}")
            cast(Any, rad).selected = True

        await self.com.run(_set)
        logger.info("set_radio_button", extra={"label": label})

    async def select_dropdown(self, label: str, option: str) -> DropdownFillResult:
        """Select a dropdown option."""

        session = self.require_session()

        def _select() -> dict[str, Any]:
            wnd_id = _active_window_id(session)
            cmb = find_combobox_by_label(session, label, wnd_id=wnd_id)
            if cmb is None:
                # Also try find_field_by_label as fallback
                flat_tree = _dump_flat_tree(session, wnd_id)
                cmb = find_field_by_label(session, label, flat_tree, wnd_id=wnd_id)
            if cmb is None:
                return {"success": False, "error_message": f"Dropdown not found: {label}"}  # lang-ok: our own message
            try:
                cast(Any, cmb).value = option
                return {"success": True}
            except Exception as exc:  # pylint: disable=broad-exception-caught
                return {"success": False, "error_message": str(exc)}

        data = await self.com.run(_select)
        logger.info("select_dropdown", extra={"label": label, "option": option, "success": data["success"]})
        return DropdownFillResult(**data)

    def _current_session_key(self) -> str:
        """Registry id of the session the current async context works on."""
        return _current_session_id.get() or self.registry.primary_session

    def cached_date_format(self) -> str | None:
        """The user's date format derived for the current session (#1043), or ``None``."""
        return self.registry.date_format_of(self._current_session_key())

    def cache_date_format(self, date_format: str) -> None:
        """Remember the user's date format (a ``strftime`` pattern) for the current session (#1043)."""
        self.registry.set_date_format(self._current_session_key(), date_format)

    async def read_field_text(self, field_names: Sequence[str]) -> str | None:
        """Text of the first of the fields (technical names) that exists and shows a value, else ``None``."""
        session = self.require_session()

        def _read() -> str | None:
            wnd_id = _active_window_id(session)
            for name in field_names:
                for prefix in ("ctxt", "txt"):
                    field = session.find_by_id(f"{wnd_id}/usr/{prefix}{name}", raise_error=False)
                    if field is None:
                        continue
                    text = str(getattr(_unwrap_com(field), "Text", "") or "").strip()
                    if text:
                        return text
            return None

        return await self.com.run(_read)

    async def focus_and_type(  # pylint: disable=unused-argument
        self, accessible_name: str, text: str, delay_ms: int = 0
    ) -> bool:
        """Focus and type into an element by accessible name or field name.

        Tries multiple strategies:
        1. Direct find_by_id with common prefixes (fast, works for field names like GD-TAB)
        2. find_field_by_label (label text matching, slower)
        """
        session = self.require_session()

        def _type() -> bool:
            wnd_id = _active_window_id(session)
            # Strategy 1: try direct find_by_id with common prefixes (fast)
            for prefix in ("txt", "ctxt", "pwd", "cmb"):
                try:
                    field = session.find_by_id(f"{wnd_id}/usr/{prefix}{accessible_name}", raise_error=False)
                    if field is not None:
                        _set_field_value(_unwrap_com(field), text)
                        logger.debug(
                            "focus_and_type_found",
                            extra={"field_name": accessible_name, "strategy": "direct", "prefix": prefix},
                        )
                        return True
                except Exception as exc:
                    logger.debug(
                        "focus_and_type_error",
                        extra={"field_name": accessible_name, "prefix": prefix, "error": str(exc)},
                    )
            # Strategy 2: label-based search (slower)
            flat_tree = _dump_flat_tree(session, wnd_id)
            field = find_field_by_label(session, accessible_name, flat_tree, wnd_id=wnd_id)
            if field is None:
                return False
            _set_field_value(_unwrap_com(field), text)
            return True

        result = await self.com.run(_type)
        logger.info("focus_and_type", extra={"field_name": accessible_name, "found": result})
        return result

    # ---- SapEditor ----

    @staticmethod
    def _find_editor_shell_raw(session: Any) -> tuple[Any, str] | None:
        """Find an AbapEditor or TextEdit shell via raw COM.

        Returns ``(raw_com_shell, sub_type)`` or ``None``.
        Uses raw COM ``FindById`` to avoid sapsucker wrapper issues
        with ``GuiAbapEditor`` property access.
        """
        wnd_id = _active_window_id(session)
        raw_session: Any = getattr(session, "com", getattr(session, "_com", session))
        usr = session.find_by_id(f"{wnd_id}/usr")
        tree = cast(Any, usr).dump_tree()
        for elem in _flatten(tree):
            if elem.type_as_number == 122:  # GuiShell
                shell = session.find_by_id(elem.id)
                sub_type = getattr(cast(Any, shell), "sub_type", "")
                if sub_type in ("AbapEditor", "TextEdit"):
                    # Extract relative ID (wnd[0]/...) from full path (/app/con[N]/ses[N]/wnd[0]/...)
                    full_id = elem.id
                    wnd_idx = full_id.find("wnd[")
                    relative_id = full_id[wnd_idx:] if wnd_idx >= 0 else full_id
                    raw_shell = raw_session.FindById(relative_id, False)
                    if raw_shell is None:
                        raw_shell = getattr(shell, "com", getattr(shell, "_com", shell))
                    return raw_shell, sub_type
        return None

    async def read_editor_source(self) -> str | None:
        """Read the current source code from an open ABAP editor.

        Walks the element tree to find a ``GuiAbapEditor`` or ``GuiTextedit``
        and reads all lines via the raw COM ``GetLineCount`` / ``GetLineText``
        interface.
        """
        session = self.require_session()

        def _read() -> str | None:
            result = DesktopBackend._find_editor_shell_raw(session)
            if result is None:
                return None
            raw_shell, sub_type = result

            # Strategy 1: Text property (works for TextEdit, also fallback for AbapEditor)
            # TextEdit uses \r as line separator; normalize to \n.
            if sub_type == "TextEdit":
                try:
                    text = raw_shell.Text
                    if text and not str(text).startswith("SAPGUI."):
                        return str(text).replace("\r\n", "\n").replace("\r", "\n")
                except Exception:  # pylint: disable=broad-exception-caught
                    logger.debug("read_editor_source: Text property failed", extra={"sub_type": sub_type})

            # Strategy 2: GetLineCount + GetLineText (source-code-based editor).
            # GuiAbapEditor rows are 1-based and the base is probed (#859);
            # GuiTextedit is 0-based, so it is pinned rather than probed.
            row_base = None if sub_type == "AbapEditor" else 0
            try:
                return "\n".join(_abap_editor.read_lines(raw_shell, row_base=row_base))
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug("read_editor_source: GetLineCount/GetLineText failed", extra={"sub_type": sub_type})

            # Strategy 3: Text property as last resort (any subtype)
            try:
                text = raw_shell.Text
                if text and not str(text).startswith("SAPGUI."):
                    return str(text).replace("\r\n", "\n").replace("\r", "\n")
            except Exception:  # pylint: disable=broad-exception-caught
                logger.warning(
                    "read_editor_source",
                    extra={"sub_type": sub_type, "error": "All read strategies failed"},
                )
            return None

        source = await self.com.run(_read)
        logger.info("read_editor_source", extra={"found": source is not None})
        return source

    async def replace_editor_source(self, code: str) -> bool:
        """Replace the entire source code in an open ABAP editor.

        For ``GuiAbapEditor``: SelectRange + Delete + InsertText.
        For ``GuiTextedit``: sets the ``Text`` property directly.
        """
        session = self.require_session()

        def _replace() -> bool:

            result = DesktopBackend._find_editor_shell_raw(session)
            if result is None:
                return False
            raw_shell, sub_type = result
            # GuiAbapEditor: SelectRange + Delete + InsertText(text, line, col).
            # SelectRange(startLine, startCol, endLine, endCol) creates a proper
            # selection that Delete() respects (unlike SelectAll which doesn't).
            # InsertText signature: (text: str, line: int, col: int) — undocumented.
            # Row indexing and write verification live in _abap_editor (#859).
            if sub_type == "AbapEditor":
                try:
                    return _abap_editor.write_source(raw_shell, code)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    logger.warning("replace_editor_source AbapEditor failed: %s", exc)
                    return False
            # GuiTextedit: set Text property, then verify it took (#859).
            try:
                return _abap_editor.write_text_property(raw_shell, code)
            except Exception:  # pylint: disable=broad-exception-caught
                logger.warning(
                    "replace_editor_source",
                    extra={"sub_type": sub_type, "error": "Text property unavailable"},
                )
            return False

        replaced = await self.com.run(_replace)
        logger.info("replace_editor_source", extra={"success": replaced, "length": len(code)})
        return replaced

    async def check_and_activate(self) -> CheckActivateResult:
        """Run syntax check (Ctrl+F2) and activate (Ctrl+F3).

        Sends VKey 26 (check) and VKey 27 (activate), dismissing the
        "Inactive Objects" popup in between and re-reading the status bar
        after every dismissal — the message shown *before* a popup is
        answered is only an intermediate one (typically "... saved"), not the
        activation outcome (#859).

        ``activated`` is only True when the final message positively confirms
        an activation.  ``success`` is False on an error message, on an
        activation-error dialog and on a dialog still open after the
        confirmation rounds; a merely unconfirmed activation does not trigger
        an auto-revert.

        Keys only ever go to the topmost window.  A dialog standing on top of
        another one (``wnd[2]`` over ``wnd[1]``, typically the activation-error
        dialog over the "Inactive Objects" worklist, whose Enter would answer
        "Activate") is an explicit activation failure, recognised by position
        and not by title: all open dialogs are cancelled with F12, one at a time
        and topmost first, and ``success`` is False so the edit tools revert.
        Without a worklist the error dialog stands at ``wnd[1]`` itself: during
        the activation, an unrecognised ``wnd[1]`` that is SAP's generic
        decision dialog (``SAPLSPO1``) is therefore cancelled the same way.
        Dialogs still open after the confirmation rounds are cancelled and
        reported as a failure as well (#1169).
        """

        session = self.require_session()
        # Popups that are safe to confirm with Enter during check/activate, compared lower-cased.
        safe_popups = tuple(title.lower() for title in lang.universal().popup.inactive_objects)

        def _check_activate() -> tuple[list[str], bool, bool]:
            wnd = session.find_by_id("wnd[0]")
            messages: list[str] = []
            unexpected_dialogs: list[str] = []
            error_dialogs: list[str] = []

            def read_sbar() -> tuple[str, str]:
                sbar = session.find_by_id("wnd[0]/sbar")
                return str(cast(Any, sbar).text), str(cast(Any, sbar).message_type)

            def note(label: str, msg: str) -> None:
                entry = f"{label}: {msg}"
                if entry not in messages:
                    messages.append(entry)

            def cancel_all(label: str) -> None:
                """Cancel every open dialog with F12, topmost first; a leftover is recorded."""
                _close_dialogs_topmost(session, answer_no=False)
                if _dialog_open(session):
                    note(label, "a dialog is still open after it was cancelled with F12")

            def collect(label: str, *, activating: bool = False) -> tuple[str, str]:
                """Read the status bar, answering popups until none is left.

                Every Enter is followed by another read, so the outcome that
                only appears once the last dialog is gone is never missed
                (#859).  Unrecognised dialogs are still confirmed — leaving a
                modal standing would block every later call — but they are
                recorded, and they stop us claiming a confirmed activation.
                The exception is a generic decision dialog during the
                activation: it is the activation-error dialog, and Enter would
                answer "Activate" (#1169).
                """
                last_msg, last_type = "", ""
                for _ in range(_MAX_POPUP_ROUNDS + 1):
                    msg, msg_type = read_sbar()
                    if msg:
                        last_msg, last_type = msg, msg_type
                        note(label, msg)
                    stacked = session.find_by_id("wnd[2]", raise_error=False)
                    if stacked is not None:
                        # Position, not title: a dialog on top of a dialog we confirmed is the
                        # activation-error dialog, and Enter would answer "Activate" (#1169).
                        error_title = str(cast(Any, stacked).text)
                        error_dialogs.append(error_title)
                        note(label, f"activation error dialog '{error_title}' appeared and is being cancelled")
                        cancel_all(label)
                        return last_msg, last_type
                    popup = session.find_by_id("wnd[1]", raise_error=False)
                    if popup is None:
                        return last_msg, last_type
                    title = str(cast(Any, popup).text)
                    if not any(known in title.lower() for known in safe_popups):
                        try:
                            program = str(getattr(getattr(session, "info", None), "program", ""))
                        except Exception:  # pylint: disable=broad-exception-caught
                            program = ""  # unknown screen: handled like any unrecognised dialog
                        logger.warning(
                            "check_and_activate_unexpected_dialog",
                            extra={"title": title, "program": program, "phase": label},
                        )
                        if activating and program.upper() == _DECISION_POPUP_PROGRAM:
                            error_dialogs.append(title)
                            note(
                                label,
                                f"generic decision dialog '{title}' appeared during the activation and is being "
                                "cancelled, since Enter could answer 'Activate' on an activation-error dialog",
                            )
                            cancel_all(label)
                            return last_msg, last_type
                        unexpected_dialogs.append(title)
                    cast(Any, popup).send_v_key(0)  # Confirm with Enter

                if _dialog_open(session):
                    error_dialogs.append("<dialog still open>")
                    note(
                        label, f"a dialog was still open after {_MAX_POPUP_ROUNDS} confirmations and is being cancelled"
                    )
                    cancel_all(label)
                return last_msg, last_type

            # Check (Ctrl+F2 = VKey 26)
            cast(Any, wnd).send_v_key(26)
            _, check_type = collect("Check")
            if check_type in _ERROR_MESSAGE_TYPES or error_dialogs:
                return messages, False, False

            # Activate (Ctrl+F3 = VKey 27)
            cast(Any, wnd).send_v_key(27)
            msg, msg_type = collect("Activate", activating=True)

            failed = msg_type in _ERROR_MESSAGE_TYPES or bool(error_dialogs)
            activated = not failed and not unexpected_dialogs and _confirms_activation(msg)
            if not failed and not activated:
                detail = (
                    f" Unexpected dialog(s) were confirmed with Enter: {'; '.join(unexpected_dialogs)}."
                    if unexpected_dialogs
                    else ""
                )
                messages.append(
                    "Activation could not be confirmed — the object may still be inactive. "
                    f"Check the object in SE38 before relying on it.{detail}"
                )
            return messages, activated, not failed

        try:
            messages, activated, ok = await self.com.run(_check_activate)
            logger.info(
                "check_and_activate",
                extra={"activated": activated, "success": ok, "message_count": len(messages)},
            )
            if not ok:
                return CheckActivateResult(
                    success=False,
                    error="; ".join(messages) or "Check/activate reported an error",
                    messages=messages,
                    activated=False,
                )
            return CheckActivateResult(success=True, messages=messages, activated=activated)
        except Exception as e:
            logger.warning("check_and_activate", extra={"error": str(e)})
            return CheckActivateResult(success=False, error=str(e), messages=[], activated=False)

    async def leave_transaction_without_saving(self, tcode: str) -> bool:
        """End ``tcode`` with ``/n`` without saving anything; True when the session is no longer in it.

        Leaving releases the locks an editor in change mode holds (#1166). A session that is not in ``tcode``
        is left alone. Dialogs are answered topmost first by position and button ID, never by text and never
        with Enter, whose default answer can be "Yes", that is: save. Dialogs already open before ``/n`` (for
        example a language dialog that could not be closed) only get F12 (Cancel), since their "No" may mean
        something else. Only a dialog that ``/n`` itself raises (such as "save changes?") gets its "No" button
        (``SPOP-OPTION2`` of the standard decision popup) when it has one, else F12. On SAP S/4HANA and ECC,
        ``/n`` leaves SE24, SE37 and SE38 with unsaved changes without any dialog.
        """
        session = self.require_session()
        answered: list[str] = []  # what each dialog got, logged so a live run shows whether "No" was pressed

        def _leave() -> bool:
            if str(session.info.transaction) != tcode:
                return True
            answered.extend(f"before /n: {action}" for action in _close_dialogs_topmost(session, answer_no=False))
            if _dialog_open(session):  # the command field cannot be used while a modal dialog stands
                return False
            cast(Any, session.find_by_id("wnd[0]/tbar[0]/okcd")).text = "/n"
            cast(Any, session.find_by_id("wnd[0]")).send_v_key(0)
            answered.extend(f"after /n: {action}" for action in _close_dialogs_topmost(session, answer_no=True))
            return not _dialog_open(session) and str(session.info.transaction) != tcode

        left = await self.com.run(_leave)
        logger.info("leave_transaction_without_saving", extra={"tcode": tcode, "left": left, "answered": answered})
        return left

    async def dismiss_language_dialog(self) -> None:
        """Dismiss the 'Different original and logon languages' dialog if present.

        Checks for modal wnd[1] whose title matches ``popup.original_language_hint`` of any
        language ("originalsprache", or "original" and "language"), and presses its
        ``popup.maintain_in_original`` button. Enter is only the fallback: the dialog of SAPLSETX
        has no Enter function and stays open (seen on S/4HANA 2023 with an Italian logon).
        """
        session = self.require_session()
        popup_texts = lang.universal().popup
        hint = popup_texts.original_language_hint.pattern

        def _dismiss() -> bool:
            popup = session.find_by_id("wnd[1]", raise_error=False)
            if popup is None:
                return False
            text = str(cast(Any, popup).text).lower()
            if not hint.search(text):
                return False
            for elem in _flatten(cast(Any, popup).dump_tree()):
                if elem.type_as_number == 40 and popup_texts.maintain_in_original.equals(
                    elem.text.strip()
                ):  # GuiButton
                    cast(Any, session.find_by_id(elem.id)).press()
                    return True
            cast(Any, popup).send_v_key(0)  # Enter, for a dialog without that button
            return True

        dismissed = await self.com.run(_dismiss)
        logger.info("dismiss_language_dialog", extra={"dismissed": dismissed})

    # ---- SapPopup ----

    async def check_popup(self) -> PopupInfo | None:
        """Detect whether a popup/dialog is currently visible.

        Checks if wnd[1] exists, then reads its title, text content,
        and button labels to build a PopupInfo.
        """

        session = self.require_session()

        def _check() -> dict[str, Any] | None:
            popup = session.find_by_id("wnd[1]", raise_error=False)
            if popup is None:
                return None
            title = str(cast(Any, popup).text)
            # Collect elements from the popup
            tree = cast(Any, popup).dump_tree()
            flat = _flatten(tree)
            buttons: list[dict[str, str | None]] = []
            for elem in flat:
                if elem.type_as_number != 40:  # GuiButton
                    continue
                label = elem.text.strip()
                if not label:
                    label = elem.tooltip.strip()
                if label:
                    buttons.append({"label": label, "id": elem.id})
            # Collect text content (labels and text fields)
            texts: list[str] = []
            for elem in flat:
                if elem.type_as_number in (30, 31) and elem.text.strip():
                    texts.append(elem.text.strip())
            message = " ".join(texts) if texts else title
            return {"title": title, "message": message, "buttons": buttons}

        data = await self.com.run(_check)
        if data is None:
            logger.debug("check_popup", extra={"found": False})
            return None

        # Determine popup type from title/message keywords, else from the button labels
        popup_type = _classify_popup(
            data["title"] or "", data["message"] or "", [b["label"] or "" for b in data["buttons"]]
        )

        popup_buttons = [PopupButton(label=b["label"], id=b.get("id")) for b in data["buttons"]]
        logger.info(
            "check_popup",
            extra={"found": True, "type": popup_type, "button_count": len(popup_buttons)},
        )
        return PopupInfo(
            popup_type=popup_type,
            title=data["title"],
            message=data["message"],
            buttons=popup_buttons,
        )

    async def dismiss_popup(self, button_label: str | None = None, use_close_button: bool = False) -> ClosePopupResult:
        """Dismiss a popup by clicking a button or the close control.

        If use_close_button is True, closes the popup window directly.
        If button_label is given, finds and clicks the matching button.
        Otherwise, presses Enter (VKey 0) as default.
        """

        session = self.require_session()

        def _dismiss() -> dict[str, Any]:
            popup = session.find_by_id("wnd[1]", raise_error=False)
            if popup is None:
                return {"dismissed": False, "button_clicked": None}

            if use_close_button:
                cast(Any, popup).close()
                return {"dismissed": True, "button_clicked": None}

            if button_label:
                # Find button by label in popup
                tree = cast(Any, popup).dump_tree()
                for elem in _flatten(tree):
                    if elem.type_as_number == 40 and (
                        button_label.lower() in elem.text.lower() or button_label.lower() in elem.tooltip.lower()
                    ):
                        btn = session.find_by_id(elem.id)
                        cast(Any, btn).press()
                        return {"dismissed": True, "button_clicked": elem.text.strip()}

            # Default: press Enter
            cast(Any, popup).send_v_key(0)
            return {"dismissed": True, "button_clicked": None}

        try:
            data = await self.com.run(_dismiss)
            # Read status bar after dismissal
            sbar_text = ""
            sbar_type: StatusBarType = "none"
            if data["dismissed"]:
                try:

                    def _read_sbar() -> tuple[str, str]:
                        sbar = session.find_by_id("wnd[0]/sbar")
                        return str(cast(Any, sbar).text), str(cast(Any, sbar).message_type)

                    sbar_text, raw_type = await self.com.run(_read_sbar)
                    if raw_type == "A":
                        raw_type = "E"  # map Abort to Error
                    if raw_type in ("S", "E", "W", "I"):
                        sbar_type = cast(StatusBarType, raw_type)
                except Exception:
                    pass

            logger.info(
                "dismiss_popup",
                extra={
                    "dismissed": data["dismissed"],
                    "button": data["button_clicked"],
                    "use_close": use_close_button,
                },
            )
            return ClosePopupResult(
                success=data["dismissed"],
                error=None if data["dismissed"] else "No popup found",
                button_clicked=data["button_clicked"],
                popup_closed=data["dismissed"],
                status_bar_type=sbar_type,
                status_bar_message=sbar_text,
            )
        except Exception as e:
            logger.warning("dismiss_popup", extra={"error": str(e)})
            return ClosePopupResult(
                success=False,
                error=str(e),
                popup_closed=False,
            )
