"""
SE37 (Function Builder) lookup tool.

This module provides a tool to look up function module metadata from SE37,
returning strongly-typed Pydantic models with parameter and exception details.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from sapguimcp import lang
from sapguimcp.backend.desktop._com_thread import _RPC_E_DISCONNECTED, RERAISE_COM_ERRORS, _get_com_error_code
from sapguimcp.backend.manager import get_backend
from sapguimcp.models import (
    SE37Entry,
    SE37Error,
    SE37FileSummary,
    SE37Result,
)
from sapguimcp.models.se37_models import SE37Exception, SE37Parameter, SE37ParameterCategory, SE37TypingMethod
from sapguimcp.tools.desktop_wait_predicates import named_text_field_present, tab_table_control_loaded
from sapguimcp.tools.table_helpers import read_table_control_all_rows, unselected_tabs_warning

if TYPE_CHECKING:
    from collections.abc import Callable

    from sapguimcp.backend.desktop import DesktopBackend
    from sapguimcp.lang.schema import LanguagePack
    from sapguimcp.lang.text import Text


logger = logging.getLogger(__name__)

__all__ = ["register_se37_tools"]

# Threshold for writing to file instead of returning inline
MAX_INLINE_OBJECTS = 5


# =============================================================================
# SE37 Navigation Helpers
# =============================================================================


async def _click_tab(backend: DesktopBackend, tab: Text) -> str | None:
    """Click a tab trying each label of the pack text. Returns the label that matched, or None when none did."""
    return await _click_tab_desktop(backend, tab)


async def _click_tab_desktop(backend: DesktopBackend, tab: Text) -> str | None:
    """Click a tab on the desktop backend, trying each label of the pack text."""
    for label in tab:
        try:
            await backend.click_tab(label)
            await backend.wait_for_ready()
            return label
        except Exception:  # pylint: disable=broad-exception-caught
            continue
    logger.warning("Tab not found: %s", " / ".join(tab))
    return None


# The header data of the function module is on its attributes tab, read by field name
_HEADER_GROUP = "HEADER-AREA"
_HEADER_SHORT_TEXT = "TFTIT-STEXT"
_HEADER_PACKAGE = "TADIR-DEVCLASS"
_HEADER_REMOTE = "RS38L-REMOTE"  # the radio button 'remote-enabled function module'
_TYPE_TEXT_FIELDS = (31, 32)  # GuiTextField, GuiCTextField
_TYPE_RADIO_BUTTON = 41


def _reraise_if_transient(exc: Exception) -> None:
    """Re-raise a lost connection, the errors the COM thread retries and server faults: swallowing them would return
    partial header data (blank fields, RFC flag false) instead of surfacing the error."""
    if _get_com_error_code(exc) in (_RPC_E_DISCONNECTED, *RERAISE_COM_ERRORS):
        raise exc


def _read_se37_header(session: Any, flatten_fn: Any) -> dict[str, str | bool]:
    """The header data of the function module from the active attributes tab (COM thread), by field name.

    A label can carry the name of the field it labels, so the element type has to fit as well. A value that cannot
    be read is left out and the others are still read.
    """
    values: dict[str, str | bool] = {}
    try:
        wnd = session.find_by_id("wnd[0]")
        elements = list(flatten_fn(wnd.dump_tree()))
    except Exception as exc:  # pylint: disable=broad-exception-caught
        _reraise_if_transient(exc)
        logger.warning("SE37 header data could not be read from the attributes tab", exc_info=True)
        return values
    for elem in elements:
        name = getattr(elem, "name", "")
        kind = getattr(elem, "type_as_number", None)
        try:
            if name in (_HEADER_GROUP, _HEADER_SHORT_TEXT, _HEADER_PACKAGE) and kind in _TYPE_TEXT_FIELDS:
                values[name] = str(elem.text).strip()
            elif name == _HEADER_REMOTE and kind == _TYPE_RADIO_BUTTON:
                values[name] = bool(session.find_by_id(elem.id).selected)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            _reraise_if_transient(exc)
            logger.warning("SE37 header field %s could not be read", name, exc_info=True)
    return values


async def _read_tab_rows(
    backend: DesktopBackend, tab: Text, previous_rows: list[dict[str, str]]
) -> list[dict[str, str]] | None:
    """Select a tab and read its table control. None if the tab could not be selected: the table control on the
    screen is then that of another tab (#1241).

    SAP instantiates a tab page's subscreen lazily, so right after the click the table control may not exist yet
    (reads as empty) or the previous tab's rows may still be returned. Only in those cases, i.e. empty rows or
    rows identical to ``previous_rows``, wait until the clicked tab's own table control is in the tree and read
    again. A genuinely empty tab therefore costs one extra tree dump, a populated one nothing.
    """
    from sapguimcp.backend.desktop._element_finder import _flatten  # pylint: disable=import-outside-toplevel

    session = backend.require_session()
    com = backend.com
    label = await _click_tab(backend, tab)
    if label is None:
        return None
    rows = await com.run(lambda: _read_se37_table_control(session, _flatten), retry_server_fault=True)
    if not rows or rows == previous_rows:
        await backend.wait_for_condition(tab_table_control_loaded(label), timeout_ms=3000, poll_ms=250)
        rows = await com.run(lambda: _read_se37_table_control(session, _flatten), retry_server_fault=True)
    return rows


def _se37_display_reached(fm_name: str, before_title: str, before_status: str) -> Callable[[Any], bool]:
    """Build a predicate: True once F7 opened the FM display (new title carrying the name), a popup, or a new status.

    A missing function module keeps the initial screen and reports a status bar message; status text identical to
    ``before_status`` and a title identical to ``before_title`` (both read right before F7) predate the keypress and
    are ignored.
    """
    needle = fm_name.upper()
    before_title = before_title.strip()

    def _predicate(session: Any) -> bool:
        if session.find_by_id("wnd[1]", raise_error=False) is not None:
            return True
        title = str(session.find_by_id("wnd[0]").text).strip()
        if title != before_title and needle in title.upper():
            return True
        sbar = session.find_by_id("wnd[0]/sbar", raise_error=False)
        if sbar is None:
            return False
        text = str(sbar.text).strip()
        return bool(text) and text != before_status

    return _predicate


def _read_se37_table_control(session: Any, _flatten_fn: Any) -> list[dict[str, str]]:
    """Find and read the first GuiTableControl (type 80) on screen, scrolling through all of its rows.

    The optional and pass-by-value columns are checkboxes without text: they are read as ``"X"`` when set (#1148).
    The table control is re-found after each scrollbar change to avoid COM ``RPC_E_SERVERFAULT`` errors (#387).
    """
    return read_table_control_all_rows(session, _flatten_fn, read_checkboxes=True)


def _typing_method(cell_text: str) -> SE37TypingMethod | None:
    """The typing method in the typing cell of a parameter row; None for an untyped parameter.

    A text that is no typing method is logged and gives None too, the parameter is kept: the caller of this
    function returns the text in ``typing_text``.
    """
    text = " ".join(cell_text.upper().split())
    method = next((method for method in get_args(SE37TypingMethod) if method == text), None)
    if method is None and text:
        logger.warning("SE37 typing cell holds no known typing method: %r", cell_text)
    return method


def _parse_se37_params(
    rows: list[dict[str, str]], category: SE37ParameterCategory, t: LanguagePack
) -> list[SE37Parameter]:
    """Parse parameter rows from an SE37 tab into SE37Parameter models."""
    params: list[SE37Parameter] = []
    for row in rows:
        name = t.se37.parameter_name_column.first_key(row) or ""
        if not name:
            continue
        cell_text = t.se37.typing_column.first_key(row) or ""
        typing = _typing_method(cell_text)
        params.append(
            SE37Parameter(
                name=name,
                category=category,
                typing=typing,
                typing_text=(cell_text.strip() or None) if typing is None else None,
                reference_type=t.se37.type_ref_column.first_key(row) or "",
                default_value=t.se37.default_column.first_key(row) or None,
                optional="X" in (t.se37.optional_column.first_key(row) or "").upper(),
                pass_by_value="X" in (t.se37.pass_value_column.first_key(row) or "").upper(),
                description=t.se37.short_text_column.first_key(row) or "",
            )
        )
    return params


def _typing_column_missing(rows: list[dict[str, str]], t: LanguagePack) -> bool:
    """Whether a tab lists parameters but none of its rows has a typing cell, i.e. the column was not found."""
    parameter_rows = [row for row in rows if t.se37.parameter_name_column.first_key(row)]
    return bool(parameter_rows) and all(t.se37.typing_column.first_key(row) is None for row in parameter_rows)


def _name_column_missing(rows: list[dict[str, str]], column: Text) -> bool:
    """Whether a tab has rows with content but none of them has the name column, i.e. the column was not found.

    Rows without any content are no entries: they do not count.
    """
    filled_rows = [row for row in rows if any(cell.strip() for cell in row.values())]
    return bool(filled_rows) and all(column.first_key(row) is None for row in filled_rows)


async def _fill_fm_name_desktop(backend: DesktopBackend, fm_name: str, t: LanguagePack) -> bool:
    """Fill the function module name field of the SE37 initial screen. Returns whether a field was filled."""
    for label in t.se37.fm_field_label:
        try:
            await backend.fill_field(label, fm_name.upper())
            return True
        except ValueError:
            continue
    return await backend.focus_and_type("RS38L-NAME", fm_name.upper())


async def _lookup_fm_desktop(  # pylint: disable=too-many-locals
    backend: DesktopBackend, fm_name: str, t: LanguagePack
) -> SE37Entry | SE37Error:
    """Desktop-specific SE37 lookup using tab navigation and table control reading."""
    from sapguimcp.backend.desktop._element_finder import _flatten  # pylint: disable=import-outside-toplevel

    now = datetime.now(UTC)
    await backend.wait_for_ready()

    if not await _fill_fm_name_desktop(backend, fm_name, t):
        return SE37Error(function_module=fm_name, error="Could not fill function module field", retrieved_at=now)

    # Press F7 (Display)
    before_title = (await backend.get_screen_info()).title or ""
    before_f7 = (await backend.get_status_bar()).message.strip()
    await backend.press_key("F7")
    await backend.wait_for_ready()
    await backend.wait_for_condition(_se37_display_reached(fm_name, before_title, before_f7))

    # Check status bar for errors
    sbar = await backend.get_status_bar()
    if sbar.type == "E":
        return SE37Error(function_module=fm_name, error=sbar.message or "Function module not found", retrieved_at=now)

    # Verify we navigated to the FM display screen
    screen = await backend.get_screen_info()
    if fm_name.upper() not in (screen.title or "").upper():
        return SE37Error(
            function_module=fm_name, error=sbar.message or f"Function module '{fm_name}' not found", retrieved_at=now
        )

    session = backend.require_session()
    com = backend.com

    # The header data (function group, short text, package, RFC) is on the attributes tab, whose subscreen is only
    # instantiated once the tab is selected
    unselected_tabs: list[str] = []
    if await _click_tab(backend, t.se37.attributes_tab) is None:
        unselected_tabs.append("attributes")
    # Idle does not prove that the subscreen is there: wait for the short text field of the tab
    if not await backend.wait_for_condition(
        named_text_field_present((_HEADER_SHORT_TEXT,)), timeout_ms=3000, poll_ms=250
    ):
        logger.warning("SE37 attributes tab: the short text field did not appear within 3 s")
    header = await com.run(lambda: _read_se37_header(session, _flatten), retry_server_fault=True)

    # Read Import tab: try reading first (default tab), click only if table is empty.
    # SAP lazily instantiates tab subscreen controls — the table control may not
    # exist in the widget tree until the tab is explicitly activated by a click.
    import_rows = await com.run(lambda: _read_se37_table_control(session, _flatten), retry_server_fault=True)
    if not import_rows:
        selected_rows = await _read_tab_rows(backend, t.se37.import_tab, import_rows)
        if selected_rows is None:
            unselected_tabs.append("import")
        else:
            import_rows = selected_rows

    # Read Export, Changing, Tables and Exceptions tabs
    shown_rows = import_rows  # the rows of the last tab that was selected: they stay until the next one is there
    tab_rows: list[list[dict[str, str]]] = []
    for tab_name, tab in (
        ("export", t.se37.export_tab),
        ("changing", t.se37.changing_tab),
        ("tables", t.se37.tables_tab),
        ("exceptions", t.se37.exceptions_tab),
    ):
        selected_rows = await _read_tab_rows(backend, tab, shown_rows)
        if selected_rows is None:
            unselected_tabs.append(tab_name)
        else:
            shown_rows = selected_rows
        tab_rows.append(selected_rows or [])
    export_rows, changing_rows, tables_rows, exc_rows = tab_rows

    # Parse exceptions
    exceptions: list[SE37Exception] = []
    for row in exc_rows:
        name = t.se37.exception_column.first_key(row)
        if name:
            exceptions.append(SE37Exception(name=name, description=t.se37.short_text_column.first_key(row) or ""))

    warnings: list[str] = []
    if unselected_tabs:
        warnings.append(unselected_tabs_warning(unselected_tabs))
        logger.warning("SE37 tabs not selected for %s: %s", fm_name.upper(), ", ".join(unselected_tabs))
    if any(_typing_column_missing(rows, t) for rows in (import_rows, export_rows, changing_rows, tables_rows)):
        warnings.append(
            "The typing column was not found on at least one parameter tab: "
            "a null typing there does not mean that the parameter is untyped."
        )
        logger.warning("SE37 typing column not found for %s", fm_name.upper())
    tabs_without_names = [
        tab
        for tab, rows, column in (
            ("import", import_rows, t.se37.parameter_name_column),
            ("export", export_rows, t.se37.parameter_name_column),
            ("changing", changing_rows, t.se37.parameter_name_column),
            ("tables", tables_rows, t.se37.parameter_name_column),
            ("exceptions", exc_rows, t.se37.exception_column),
        )
        if _name_column_missing(rows, column)
    ]
    if tabs_without_names:
        warnings.append(
            f"The name column was not found on these tabs: {', '.join(tabs_without_names)}. "
            "Their entries are missing from this result."
        )
        logger.warning("SE37 name column not found for %s on: %s", fm_name.upper(), ", ".join(tabs_without_names))

    return SE37Entry(
        function_module=fm_name.upper(),
        function_group=str(header.get(_HEADER_GROUP) or "") or None,
        description=str(header.get(_HEADER_SHORT_TEXT) or ""),
        package=str(header.get(_HEADER_PACKAGE) or "") or None,
        is_rfc_enabled=bool(header.get(_HEADER_REMOTE)),
        import_parameters=_parse_se37_params(import_rows, "import", t),
        export_parameters=_parse_se37_params(export_rows, "export", t),
        changing_parameters=_parse_se37_params(changing_rows, "changing", t),
        tables_parameters=_parse_se37_params(tables_rows, "tables", t),
        exceptions=exceptions,
        warnings=warnings,
        retrieved_at=now,
    )


async def _capture_tab_snapshot(backend: DesktopBackend, tab: Text) -> str | None:
    """Click a tab and capture its snapshot. Returns snapshot or None."""
    for name in tab:
        try:
            await backend.click_tab(name)
            snapshot = await backend.get_snapshot()
            return str(snapshot)
        except Exception:  # pylint: disable=broad-exception-caught
            continue

    return None


async def _lookup_batch_se37_desktop(backend: DesktopBackend, fm_list: list[str], t: LanguagePack) -> SE37Result:
    """Run SE37 lookups for a batch of function modules on the desktop backend."""
    entries: list[SE37Entry] = []
    errors: list[SE37Error] = []
    for fm_name in fm_list:
        await backend.enter_transaction("/n")
        await backend.wait_for_ready()
        tx_result = await backend.enter_transaction("SE37")
        if not tx_result.success:
            errors.append(
                SE37Error(
                    function_module=fm_name,
                    error=f"Failed to navigate: {tx_result.error}",
                    retrieved_at=datetime.now(UTC),
                )
            )
            continue
        await backend.wait_for_ready()
        try:
            result = await _lookup_fm_desktop(backend, fm_name, t)
            if isinstance(result, SE37Entry):
                entries.append(result)
            else:
                errors.append(result)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception("SE37 desktop lookup failed", extra={"fm_name": fm_name})
            errors.append(SE37Error(function_module=fm_name, error=f"Error: {e}", retrieved_at=datetime.now(UTC)))
    if entries:
        return SE37Result(entries=entries, errors=errors)
    return SE37Result.failure(error=f"All {len(errors)} lookups failed", entries=[], errors=errors)


# =============================================================================
# MCP Tool Registration
# =============================================================================


def register_se37_tools(mcp: FastMCP) -> None:
    """Register SE37 tools with the MCP server."""

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Look up function module metadata from SE37 (Function Builder). "
            "If sap-adt is available, prefer its get_source tool for reading FM source code. "
            "USE THIS instead of sap_transaction('SE37') - faster and returns structured data. "
            "Returns function module signature including import/export/changing/tables parameters "
            "and exceptions. Supports single FM or list of FMs. "
            "Each parameter includes: name, typing (LIKE, TYPE or TYPE REF TO; "
            "null if untyped or if the typing text was not recognised), "
            "typing_text (that text as SAP shows it, only if not recognised), "
            "reference type, "
            "default value, optional flag, and description. "
            "An entry's warnings say if the typing column was not found (then a null typing does not mean untyped), "
            "if a tab could not be selected (then what it holds may be missing) "
            "or if the name column of a tab was not found (then entries are missing, "
            "and an empty list does not mean there are none)."
        ),
    )
    async def sap_se37_lookup(
        function_modules: str | list[str],
        output_file: str | None = None,
        session: str | None = None,
        agent_id: str | None = None,
    ) -> SE37Result | SE37FileSummary:
        """
        Look up function module metadata from SE37.

        Args:
            function_modules: Single FM name or list of names
                (e.g., 'RFC_READ_TABLE' or ['RFC_READ_TABLE', 'BAPI_USER_GET_DETAIL'])
            output_file: If provided, write full results to this JSON file and return summary.
                        Recommended for >5 function modules to avoid context overflow.
            session: Session ID (e.g., "s1", "s2"). None uses primary session.
            agent_id: Agent identifier for binding check. Optional.

        Returns:
            SE37Result with entries and errors (inline), or
            SE37FileSummary with file path and statistics (when output_file provided)
        """
        fm_list = [function_modules] if isinstance(function_modules, str) else list(function_modules)

        if not fm_list:
            return SE37Result.failure("No function modules provided")

        try:
            backend = await get_backend(session=session, agent_id=agent_id, tool_name="sap_se37_lookup")
        except ValueError as e:
            return SE37Result.failure(f"Session error: {e}")

        # Resolved once, outside the per-module error handling: an unsupported language must not become an entry error
        t = lang.current("sap_se37_lookup")

        final_result = await _lookup_batch_se37_desktop(backend, fm_list, t)

        # Write to file if requested
        if output_file:
            output_path = Path(output_file)
            output_path.parent.mkdir(parents=True, exist_ok=True)

            with output_path.open("w", encoding="utf-8") as f:
                json.dump(final_result.model_dump(mode="json"), f, indent=2, ensure_ascii=False)

            return SE37FileSummary(
                success=final_result.success,
                error=final_result.error,
                output_file=str(output_path.absolute()),
                total_requested=len(fm_list),
                successful=len(final_result.entries),
                failed=len(final_result.errors),
                sample_entries=[e.function_module for e in final_result.entries[:5]],
                sample_errors=[e.function_module for e in final_result.errors[:5]],
            )

        if len(fm_list) > MAX_INLINE_OBJECTS:
            logger.warning(
                "Returning function modules inline - consider using output_file parameter",
                extra={"count": len(fm_list)},
            )

        return final_result
