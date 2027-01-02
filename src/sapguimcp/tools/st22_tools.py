"""
ST22 (Short Dump Analysis) lookup tool.

This module provides a tool to list and inspect ABAP runtime errors (short dumps)
from ST22, returning strongly-typed Pydantic models with dump details.

ST22 flow:
1. Navigate to ST22 (selection screen with date/user/program filters)
2. Click "Heute"/"Today" or "Gestern"/"Yesterday" buttons for quick access,
   or fill date fields and press F8 for custom date ranges
3. Parse the dump list from the ALV grid
4. Optionally double-click a dump row to get detail text
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from sapguimcp import lang
from sapguimcp.backend.manager import get_backend
from sapguimcp.lang.schema import DumpSection
from sapguimcp.models import TableData
from sapguimcp.models.st22_models import (
    ST22Dump,
    ST22DumpDetail,
    ST22DumpDetailResult,
    ST22DumpListResult,
)
from sapguimcp.tools.classic_list_helpers import read_classic_list_lines
from sapguimcp.tools.desktop_wait_predicates import screen_changed
from sapguimcp.tools.table_helpers import columns_not_found_warning
from sapguimcp.user_date_format import resolve_user_date_format
from sapguimcp.utils import format_sap_date_as

if TYPE_CHECKING:
    from sapguimcp.backend.desktop import DesktopBackend
    from sapguimcp.lang import LanguagePack
    from sapguimcp.lang.text import Text


logger = logging.getLogger(__name__)

# Upper bound for waiting on the detail screen after a dump was opened (#928); the former fixed wait took 1 s.
_ST22_DETAIL_WAIT_MS = 1000
# The dump detail is a long list; the call stack is well within its first lines, the rest (source, system fields,
# loaded programs) is not read.
_ST22_DETAIL_MAX_LINES = 800

__all__ = ["register_st22_tools"]

# The desktop dump list is an ALV grid; ``read_table`` keys its cells by the technical column names (field names of
# the list structure), which are the same in every logon language (#1154). The translated column titles in the
# language packs stay as a fallback for a list that is keyed by its titles.
_DUMP_LIST_COLUMNS: dict[str, tuple[str, ...]] = {  # lang-ok: technical ALV field names, not UI text
    "time": ("UZEIT",),
    "program": ("GPROGRAM",),
    "error_type": ("ERRORID",),
    "user": ("UNAME",),
}


# =============================================================================
# ST22 Navigation Helpers
# =============================================================================


async def _navigate_to_st22(backend: "DesktopBackend") -> str | None:
    """Navigate to ST22. Returns error message or None on success."""
    tx_result = await backend.enter_transaction("ST22")
    if not tx_result.success:
        return f"Failed to navigate to ST22: {tx_result.error}"

    await backend.wait_for_ready()
    return None


async def _clear_user_field(backend: "DesktopBackend", t: LanguagePack) -> None:
    """Clear the user field to search for all users.

    ST22 pre-fills the user field with the current user.
    We need to clear it using the backend's fill_field.
    """
    for label in t.common.user:
        try:
            await backend.fill_field(label, "")
            return
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("Could not clear user field with label=%r", label)
    # Fallback: try SAP technical field name (desktop backend)
    try:
        if await backend.focus_and_type("S_UNAME-LOW", ""):
            return
    except Exception:  # pylint: disable=broad-exception-caught
        pass
    logger.debug("User field not found for clearing")


async def _fill_date_field(backend: "DesktopBackend", t: LanguagePack, target_date: str) -> str | None:
    """Fill the date field with a formatted date. Returns error or None."""
    try:
        # Typed in the date format of the user, read off the pre-filled date before it is overwritten.
        date_format = await resolve_user_date_format(backend, ("S_DATUM-LOW",), t.date_format)
        formatted = format_sap_date_as(target_date, date_format)
    except ValueError:
        return f"Invalid date format: {target_date} (expected YYYY-MM-DD)"

    # Find and fill the date field
    for label in t.st22.date_field:
        try:
            await backend.fill_field(label, formatted)
            return None
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("Could not fill date field with label=%r", label)

    # Fallback: try SAP technical field name (desktop backend)
    try:
        if await backend.focus_and_type("S_DATUM-LOW", formatted):
            return None
    except Exception:  # pylint: disable=broad-exception-caught
        pass

    return "Could not find date field"


async def _try_quick_button(backend: "DesktopBackend", t: LanguagePack, target_date: str | None) -> bool:
    """Try to use the Today or Yesterday quick buttons.

    These buttons navigate directly to the dump list for all users,
    bypassing the selection screen filters.

    Returns True if a button was clicked, False otherwise.
    """
    today = date.today()
    yesterday = today - timedelta(days=1)

    if target_date is None or target_date == today.isoformat():
        labels = t.st22.today
    elif target_date == yesterday.isoformat():
        labels = t.st22.yesterday
    else:
        return False

    for label in labels:
        try:
            await backend.click_button(label)
            await backend.wait_for_ready()
            return True
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("Quick button click failed for label=%r", label)

    return False


async def _execute_search(backend: "DesktopBackend", t: LanguagePack, target_date: str | None) -> str | None:
    """Execute the ST22 search. Returns error or None.

    Strategy:
    1. Try the Today/Yesterday quick buttons (preferred - works for all users)
    2. Fall back to clearing user field + filling date + F8
    """
    # Strategy 1: Quick buttons for today/yesterday
    if await _try_quick_button(backend, t, target_date):
        return None

    # Strategy 2: Manual search with date field + F8
    # Clear user field to search for all users
    await _clear_user_field(backend, t)

    # Fill date if specified
    if target_date:
        error = await _fill_date_field(backend, t, target_date)
        if error:
            return error

    # Press F8 to execute
    await backend.press_key("F8")
    await backend.wait_for_ready()

    return None


async def _select_dump_by_index(backend: "DesktopBackend", dump_index: int, dump_count: int) -> str | None:
    """Select a dump from the list by double-clicking the row via click_table_cell.

    Returns error message or None on success.
    """
    if dump_index < 0 or dump_index >= dump_count:
        return f"dump_index {dump_index} out of range (0..{dump_count - 1})"

    try:
        # Use click_table_cell with dblclick action, row is 1-based in the backend
        result = await backend.click_table_cell(row=dump_index + 1, column=0, action="dblclick")
        if not result.success:
            return f"Could not select dump at index {dump_index}: {result.error}"
        await backend.wait_for_ready()
        return None
    except Exception as e:  # pylint: disable=broad-exception-caught
        return f"Could not find row at index {dump_index}: {e}"


async def _capture_desktop_detail(backend: "DesktopBackend", t: LanguagePack) -> list[str]:
    """Read the lines of the dump detail screen.

    SAP ERP 6.0 and S/4HANA show the detail as a classic list of labels with a vertical scrollbar (PageDown does not
    scroll it), so it is read with the classic list reader: line by line, page by page. Without labels in a list
    layout, the labels of the screen are the fallback.
    """
    desktop = backend
    session = desktop.require_session()
    lines: list[str] = await desktop.com.run(
        lambda: read_classic_list_lines(session, _ST22_DETAIL_MAX_LINES), retry_server_fault=True
    )
    if lines:
        call_stack_headings = _headings(t).call_stack
        if len(lines) >= _ST22_DETAIL_MAX_LINES and not any(
            _heading_key(line) in call_stack_headings for line in lines
        ):
            logger.warning(
                "ST22 detail: read %d lines without reaching the call stack, it is not in the result", len(lines)
            )
        return lines
    screen_text = await desktop.get_screen_text(keep_duplicate_labels=True)
    return list(screen_text.labels)


def _heading_key(line: str) -> str:
    """A line as it is compared with the section headings: trimmed, without a trailing question mark, lower case."""
    return line.strip().rstrip("?").strip().lower()


@dataclass(frozen=True)
class _Headings:
    """The headings of the dump detail screen of one language view, as ``_heading_key`` writes them."""

    what_happened: frozenset[str]
    how_to_correct: frozenset[str]
    """'What can you do?' and 'How to correct the error' are both advice: how_to_correct holds every such section."""
    call_stack: frozenset[str]
    termination: frozenset[str]
    """The section on where the program terminated, which names the include and line in full."""
    every: frozenset[str]
    """Every heading that ends a section, the ones above included."""


def _headings(t: LanguagePack) -> _Headings:
    """The headings of the session's view: the sections, the call stack and the other headings that end a section."""

    def keys(text: Text) -> frozenset[str]:
        return frozenset(_heading_key(variant) for variant in text)

    what_happened = keys(t.st22.section[DumpSection.WHAT_HAPPENED])
    how_to_correct = keys(t.st22.section[DumpSection.HOW_TO_CORRECT])
    call_stack = keys(t.st22.call_stack_heading)
    termination = keys(t.st22.termination_heading)
    other = keys(t.st22.section[DumpSection.ERROR_ANALYSIS]) | keys(t.st22.other_headings) | termination
    return _Headings(
        what_happened, how_to_correct, call_stack, termination, what_happened | how_to_correct | call_stack | other
    )


# One call stack entry: number, kind, program, include and (if the list is wide enough to show it) the line number;
# the name of the called method or form follows on the next line.
# The kind can carry a qualifier in brackets, e.g. "MODULE (PBO)" (#1156).
_CALL_STACK_ENTRY = re.compile(r"^(\d+)\s+([A-Z][A-Z_]*(?:\s+\([A-Z]+\))?)\s+(\S+)\s+(\S+)(?:\s+(\d+))?$")
# A line number followed by a quoted include, as in the text on where the program terminated: 'in line 36 of the
# include "ZCL_X======CM00C"' (German: 'in Zeile 36 des Includes "..."'). The number stands on its own, so digits
# inside a name do not count.
_LINE_AND_INCLUDE = re.compile(r'(?<!\S)(\d+)(?=\s)[^"\d]*"([^"\s]+)"')
_MAX_CALL_STACK_ENTRIES = 20


def _section_text(lines: list[str], headings: frozenset[str], every: frozenset[str]) -> str:
    """The lines below every heading in ``headings`` (in screen order), each up to the next heading in ``every``."""
    body: list[str] = []
    collecting = False
    for line in lines:
        key = _heading_key(line)
        if key in every:
            collecting = key in headings
        elif collecting and line.strip():
            body.append(line.strip())
    return "\n".join(body)


def _call_stack_entries(lines: list[str], headings: _Headings) -> list[tuple[re.Match[str], str]]:
    """The entries (match of the first line, name of the second) of the call stack section, topmost first."""
    entries: list[tuple[re.Match[str], str]] = []
    for index, line in enumerate(lines):
        if _heading_key(line) not in headings.call_stack:
            continue
        position = index + 1
        while position < len(lines) and _heading_key(lines[position]) not in headings.every:
            match = _CALL_STACK_ENTRY.match(lines[position].strip())
            if match:
                name = ""
                following = lines[position + 1].strip() if position + 1 < len(lines) else ""
                if (
                    following
                    and not _CALL_STACK_ENTRY.match(following)
                    and _heading_key(following) not in headings.every
                ):
                    name = following
                    position += 1
                entries.append((match, name))
                if len(entries) >= _MAX_CALL_STACK_ENTRIES:
                    return entries
            position += 1
        break
    return entries


def _termination_point(
    lines: list[str], include: str | None, line: int | None, headings: _Headings
) -> tuple[str | None, int | None]:
    """The include and line where the program terminated, completed from the text of the dump (#1156).

    The call stack shows the include cut off at its column width (``ZCL_X======CM`` for ``ZCL_X======CM00C``) and,
    in a narrow window, no line. The section on where the program terminated names both in full: its first line
    number followed by a quoted include that starts with the include of the call stack. Only that section is
    searched, so numbers of other sections (e.g. the release in the system environment) cannot be taken for the line.
    """
    if not include:
        return include, line
    section = _section_text(lines, headings.termination, headings.every)
    for match in _LINE_AND_INCLUDE.finditer(section):
        if match.group(2).startswith(include):
            return match.group(2), line if line is not None else int(match.group(1))
    return include, line


def _parse_desktop_detail_lines(lines: list[str], source_dump: "ST22Dump", t: LanguagePack) -> "ST22DumpDetail":
    """Parse the lines of the dump detail screen into an ST22DumpDetail model.

    The screen is made of sections under headings ('What happened?', 'What can you do?', 'Error analysis', ... in
    German or English). The call stack lists the topmost call first, which is where the program terminated: program,
    include and line come from it. Without a call stack the metadata of the list entry is kept.
    """
    headings = _headings(t)
    stack = _call_stack_entries(lines, headings)
    program = source_dump.program
    include = source_dump.include
    line: int | None = None
    if stack:
        top, _top_name = stack[0]
        # The topmost call is where the program terminated: program, include and line belong together
        program = top.group(3)
        include = top.group(4)
        line = int(top.group(5)) if top.group(5) else None
        include, line = _termination_point(lines, include, line, headings)
    call_stack = [" ".join(part for part in (*match.groups(default=""), name) if part) for match, name in stack]
    # The detail repeats the short text under a heading named like the short text column of the list
    short_text_headings = frozenset(_heading_key(variant) for variant in t.st22.col_short_text) & headings.every
    short_text = " ".join(_section_text(lines, short_text_headings, headings.every).splitlines())
    return ST22DumpDetail(
        error_type=source_dump.error_type,
        short_text=short_text or source_dump.short_text,
        what_happened=_section_text(lines, headings.what_happened, headings.every),
        how_to_correct=_section_text(lines, headings.how_to_correct, headings.every),
        program=program,
        include=include,
        line=line,
        call_stack=call_stack,
        raw_text="\n".join(lines)[:10240],  # truncated to ~10 KB
    )


# =============================================================================
# Main Lookup Logic
# =============================================================================


def _has_column(headers: list[str], technical: tuple[str, ...], title: Text) -> bool:
    """True when the dump list has the column, under its technical name or one of its titles."""
    return any(h in technical for h in headers) or any(title.equals(h) for h in headers)


def _dump_cell(row: dict[str, str], technical: tuple[str, ...], title: Text) -> str:
    """The cell of a dump-list row, looked up by technical column name first, then by column title (#1154)."""
    for name in technical:
        if name in row:
            return row[name] or ""
    return title.first_key(row) or ""


def _column_warnings(missing: list[str]) -> list[str]:
    """The ``warnings`` of a result for which the dump list lacks the columns of the fields ``missing``."""
    if not missing:
        return []
    logger.warning("ST22 columns not found: %s", ", ".join(missing))
    warning = columns_not_found_warning(missing)
    if "time" in missing:  # lang-ok: field name; dump_index counts in the order of the list then
        warning += " Without the time the dumps are not sorted latest first."  # lang-ok: our own message
    return [warning]


async def _st22_lookup_desktop(  # pylint: disable=too-many-locals,too-many-branches,too-many-return-statements
    backend: "DesktopBackend",
    t: LanguagePack,
    target_date: str | None,
    dump_index: int | None,
) -> ST22DumpListResult | ST22DumpDetailResult:
    """Desktop ST22 lookup using read_table."""
    now = datetime.now(UTC)
    date_str = target_date or date.today().isoformat()
    logger.info("ST22 desktop backend path", extra={"date": date_str})
    # Navigate to ST22
    error = await _navigate_to_st22(backend)
    if error:
        return ST22DumpListResult.failure(
            error=error,
            dumps=[],
            dump_count=0,
            date_searched=date_str,
            retrieved_at=now,
        )

    # Execute search
    error = await _execute_search(backend, t, target_date)
    if error:
        return ST22DumpListResult.failure(
            error=error,
            dumps=[],
            dump_count=0,
            date_searched=date_str,
            retrieved_at=now,
        )

    # Check status bar for "no dumps"
    sbar = await backend.get_status_bar()
    if sbar.message and t.st22.no_dumps.contains(sbar.message):
        if dump_index is not None:
            return ST22DumpDetailResult.failure(
                error=f"No dumps found for {date_str} -- cannot select dump_index {dump_index}",
                detail=None,
                retrieved_at=now,
            )
        return ST22DumpListResult(
            dumps=[],
            dump_count=0,
            date_searched=date_str,
            retrieved_at=now,
        )

    # Read table data
    table_data: TableData = await backend.read_table(start_row=1, max_rows=200)

    if not table_data.headers:
        return ST22DumpListResult(
            dumps=[],
            dump_count=0,
            date_searched=date_str,
            retrieved_at=now,
        )

    titles: dict[str, Text] = {
        "time": t.st22.col_time,
        "program": t.st22.col_program,
        "error_type": t.st22.col_error_type,
        "user": t.common.user,
    }
    missing = [
        name
        for name, title in titles.items()
        if table_data.rows and not _has_column(table_data.headers, _DUMP_LIST_COLUMNS[name], title)
    ]
    if dump_index is None and len(missing) == len(titles):
        # Without any known column every dump would come back with empty fields; say so instead of success (#1154).
        # Only in list mode: opening a dump by index does not need the list columns. dump_count is the number of
        # rows the list showed, although none of them could be read into ``dumps``.
        return ST22DumpListResult.failure(
            error=f"ST22 dump list: none of the expected columns found in headers {table_data.headers}",
            dumps=[],
            dump_count=len(table_data.rows),
            date_searched=date_str,
            retrieved_at=now,
        )

    # Convert to ST22Dump models. short_text and include stay empty for the ALV grid: its cells are keyed by technical
    # names, and theirs are not known (#1255). The field descriptions and the tool description say so.
    dumps: list[ST22Dump] = []
    for idx, tr in enumerate(table_data.rows):
        d = tr.data
        dumps.append(
            ST22Dump(
                index=idx,
                time=_dump_cell(d, _DUMP_LIST_COLUMNS["time"], titles["time"]),
                program=_dump_cell(d, _DUMP_LIST_COLUMNS["program"], titles["program"]),
                include=d.get("Include", None),  # lang-ok: column title is the same in every language
                error_type=_dump_cell(d, _DUMP_LIST_COLUMNS["error_type"], titles["error_type"]),
                short_text=t.st22.col_short_text.first_key(d) or "",
                user=_dump_cell(d, _DUMP_LIST_COLUMNS["user"], titles["user"]),
            )
        )

    # Sort by time descending, keeping a mapping from sorted index to original
    # table row position (needed for double-clicking the correct row).
    indexed_dumps = [(d.index, d) for d in dumps]  # (original_table_row, dump)
    indexed_dumps.sort(key=lambda pair: pair[1].time, reverse=True)
    sorted_to_ui: dict[int, int] = {}
    dumps = []
    for new_idx, (orig_idx, dump) in enumerate(indexed_dumps):
        sorted_to_ui[new_idx] = orig_idx
        dump.index = new_idx
        dumps.append(dump)

    if dump_index is None:
        return ST22DumpListResult(
            dumps=dumps,
            dump_count=len(dumps),
            date_searched=date_str,
            warnings=_column_warnings(missing),
            retrieved_at=now,
        )

    # Bounds check
    if dump_index < 0 or dump_index >= len(dumps):
        return ST22DumpDetailResult.failure(
            error=f"dump_index {dump_index} out of range (0..{len(dumps) - 1})",
            detail=None,
            retrieved_at=now,
        )

    target_dump = dumps[dump_index]

    # Use the original table row position for clicking, not the sorted index
    ui_row_idx = sorted_to_ui[dump_index]
    before_title = (await backend.get_screen_info()).title or ""
    before_status = (await backend.get_status_bar()).message.strip()
    error = await _select_dump_by_index(backend, ui_row_idx, len(dumps))
    if error:
        return ST22DumpDetailResult.failure(error=error, detail=None, retrieved_at=now)

    # Wait for the detail screen (new title, new status text or a popup) instead of a fixed time (#928), then read
    # it by scrolling through the pages. Bounded by the former fixed wait: if nothing changes, read what is there.
    await backend.wait_for_condition(screen_changed(before_title, before_status), timeout_ms=_ST22_DETAIL_WAIT_MS)
    detail_lines = await _capture_desktop_detail(backend, t)

    # Parse the detail text into structured fields
    detail = _parse_desktop_detail_lines(detail_lines, target_dump, t)

    # The detail takes these from the list: the error type, the program only without a call stack, and the order the
    # dump_index counts in from the time.
    in_detail = {"error_type": True, "time": True, "program": not detail.program}
    warnings = _column_warnings([name for name in missing if in_detail.get(name)])
    return ST22DumpDetailResult(detail=detail, warnings=warnings, retrieved_at=now)


async def _st22_lookup(  # pylint: disable=too-many-return-statements,too-many-locals,too-many-branches
    backend: "DesktopBackend",
    t: LanguagePack,
    target_date: str | None,
    dump_index: int | None,
) -> ST22DumpListResult | ST22DumpDetailResult:
    """Core ST22 lookup logic."""
    return await _st22_lookup_desktop(backend, t, target_date, dump_index)


# =============================================================================
# MCP Tool Registration
# =============================================================================


def register_st22_tools(mcp: FastMCP) -> None:
    """Register ST22 tools with the MCP server."""

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Look up ABAP short dumps (runtime errors) from ST22. "
            "If sap-adt is available, prefer its list_short_dumps/get_short_dump_details tools. "
            "USE THIS instead of sap_transaction('ST22') - faster and returns structured data. "
            "Two-step workflow: call once without dump_index to list dumps, "
            "then call again with dump_index=N to read a specific dump's detail. "
            "By default lists today's dumps. Use date parameter for other dates. "
            "warnings says if a column was not found in the dump list (then its values are missing: an empty value "
            "there says nothing about the dump). "
            "The list never fills short_text (always empty) and include (always null), also when ST22 shows the "
            "short text column, and warnings does not mention them: read them in the detail."
        ),
    )
    async def sap_st22_lookup(  # pylint: disable=redefined-outer-name
        date: str | None = None,
        dump_index: int | None = None,
        output_file: str | None = None,
        session: str | None = None,
        agent_id: str | None = None,
    ) -> ST22DumpListResult | ST22DumpDetailResult:
        """
        Look up short dumps from ST22.

        Args:
            date: Date to search (YYYY-MM-DD). Default: today.
                  Uses Today/Yesterday toolbar buttons when applicable.
            dump_index: Select the Nth dump from the list (0-based) to read detail.
                        If None, returns the dump list only.
            output_file: If provided, write results to this JSON file (on success only).
            session: Session ID (e.g., "s1", "s2"). None uses primary session.
            agent_id: Agent identifier for binding check. Optional.

        Returns:
            ST22DumpListResult (when dump_index is None) with list of dumps, or
            ST22DumpDetailResult (when dump_index is set) with full dump details
        """
        try:
            backend = await get_backend(session=session, agent_id=agent_id, tool_name="sap_st22_lookup")
        except ValueError as e:
            now = datetime.now(UTC)
            error_msg = f"Session error: {e}"
            if dump_index is not None:
                return ST22DumpDetailResult.failure(error=error_msg, detail=None, retrieved_at=now)
            return ST22DumpListResult.failure(
                error=error_msg,
                dumps=[],
                dump_count=0,
                date_searched=date or "",
                retrieved_at=now,
            )

        # Outside the try below: a session language without a pack (UnsupportedLanguageError) fails the call.
        t = lang.current("sap_st22_lookup")

        try:
            result = await _st22_lookup(backend, t, date, dump_index)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.exception("ST22 lookup failed")
            now = datetime.now(UTC)
            error_msg = f"ST22 lookup failed: {e}"
            if dump_index is not None:
                return ST22DumpDetailResult.failure(error=error_msg, detail=None, retrieved_at=now)
            return ST22DumpListResult.failure(
                error=error_msg,
                dumps=[],
                dump_count=0,
                date_searched=date or "",
                retrieved_at=now,
            )

        # Write to file if requested (only on success)
        if output_file and result.success:
            output_path = Path(output_file)
            output_path.parent.mkdir(parents=True, exist_ok=True)

            with output_path.open("w", encoding="utf-8") as f:
                json.dump(result.model_dump(mode="json"), f, indent=2, ensure_ascii=False)

        return result
