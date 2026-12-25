"""ST22 desktop dump list: the ALV grid is keyed by technical column names (#1154)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import FastMCP

from sapguimcp import lang
from sapguimcp.backend.desktop import DesktopBackend
from sapguimcp.models import TableData
from sapguimcp.models.sap_results import ScreenInfo, StatusBarInfo, TableRow
from sapguimcp.models.st22_models import ST22Dump
from sapguimcp.tools.st22_tools import _st22_lookup_desktop, register_st22_tools

# The headers read_table returns for the ST22 dump list on SAP S/4HANA 2025 (German logon)
_TECHNICAL_HEADERS = ["DATUM", "UZEIT", "AHOST", "UNAME", "MANDT", "XHOLD", "ERRORID", "REXCEPTION", "GPROGRAM"]


def _row(n: int, time: str, user: str, error: str, program: str) -> TableRow:
    data = dict.fromkeys(_TECHNICAL_HEADERS, "")
    data.update({"DATUM": "18.11.2026", "UZEIT": time, "UNAME": user, "ERRORID": error, "GPROGRAM": program})
    return TableRow(row=n, data=data)


def _backend(table: TableData) -> Any:
    backend = MagicMock(spec=DesktopBackend)
    backend.get_status_bar = AsyncMock(return_value=StatusBarInfo(type="S", message=""))
    backend.get_screen_info = AsyncMock(return_value=ScreenInfo(title="ABAP-Laufzeitfehler", url="sap://s"))
    backend.wait_for_condition = AsyncMock(return_value=True)
    backend.read_table = AsyncMock(return_value=table)
    return backend


async def _lookup(table: TableData, language: str = "DE") -> Any:
    with (
        patch("sapguimcp.tools.st22_tools._navigate_to_st22", AsyncMock(return_value=None)),
        patch("sapguimcp.tools.st22_tools._execute_search", AsyncMock(return_value=None)),
    ):
        return await _st22_lookup_desktop(_backend(table), lang.view_for(language), "2026-11-18", None)


@pytest.mark.anyio
@pytest.mark.parametrize("language", ["DE", "EN"])
async def test_fields_are_read_from_the_technical_columns(language: str) -> None:
    rows = [
        _row(1, "09:15:00", "USER01", "MESSAGE_TYPE_X", "SAPLZTEST"),
        _row(2, "17:40:12", "USER02", "COMPUTE_INT_ZERODIVIDE", "ZREPORT"),
    ]
    result = await _lookup(TableData(success=True, headers=_TECHNICAL_HEADERS, rows=rows), language)
    assert result.success
    assert result.dump_count == 2
    # sorted by time, latest first
    first, second = result.dumps
    assert (first.time, first.user, first.error_type, first.program) == (
        "17:40:12",
        "USER02",
        "COMPUTE_INT_ZERODIVIDE",
        "ZREPORT",
    )
    assert (second.time, second.user, second.error_type, second.program) == (
        "09:15:00",
        "USER01",
        "MESSAGE_TYPE_X",
        "SAPLZTEST",
    )


@pytest.mark.anyio
async def test_title_keyed_list_still_works() -> None:
    row = TableRow(row=1, data={"Uhrzeit": "10:00:00", "Programm": "ZPROG", "Laufzeitfehler": "RAISE_EXCEPTION"})
    result = await _lookup(TableData(success=True, headers=["Uhrzeit", "Programm", "Laufzeitfehler"], rows=[row]))
    assert result.success
    assert (result.dumps[0].time, result.dumps[0].program, result.dumps[0].error_type) == (
        "10:00:00",
        "ZPROG",
        "RAISE_EXCEPTION",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("program_title", ["Program", "Terminated Program", "Canceled Program"])
async def test_title_keyed_list_en_program_column(program_title: str) -> None:
    """S/4HANA 2023 titles the program column "Canceled Program" (#1092)."""
    row = TableRow(row=1, data={"Time": "10:00:00", program_title: "ZPROG"})
    result = await _lookup(TableData(success=True, headers=["Time", program_title], rows=[row]), "EN")
    assert result.success
    assert result.dumps[0].program == "ZPROG"


@pytest.mark.anyio
async def test_unknown_columns_are_an_error_not_empty_dumps() -> None:
    row = TableRow(row=1, data={"FOO": "1", "BAR": "2"})
    result = await _lookup(TableData(success=True, headers=["FOO", "BAR"], rows=[row]))
    assert not result.success
    assert "FOO" in (result.error or "")
    assert result.dumps == []
    assert result.dump_count == 1


@pytest.mark.anyio
async def test_dump_index_opens_the_original_row_of_the_sorted_dump() -> None:
    """The list is sorted latest first; dump_index 0 must double-click the table row of the latest dump."""
    rows = [
        _row(1, "09:15:00", "USER01", "MESSAGE_TYPE_X", "SAPLZTEST"),
        _row(2, "17:40:12", "USER02", "COMPUTE_INT_ZERODIVIDE", "ZREPORT"),
    ]
    select = AsyncMock(return_value=None)
    with (
        patch("sapguimcp.tools.st22_tools._navigate_to_st22", AsyncMock(return_value=None)),
        patch("sapguimcp.tools.st22_tools._execute_search", AsyncMock(return_value=None)),
        patch("sapguimcp.tools.st22_tools._select_dump_by_index", select),
        patch("sapguimcp.tools.st22_tools._capture_desktop_detail", AsyncMock(return_value=["Fehleranalyse", "x"])),
    ):
        table = TableData(success=True, headers=_TECHNICAL_HEADERS, rows=rows)
        result = await _st22_lookup_desktop(_backend(table), lang.view_for("DE"), "2026-11-18", 0)
    assert result.success
    assert select.await_args.args[1] == 1  # the second table row holds the latest dump
    assert result.detail.program == "ZREPORT"


@pytest.mark.anyio
async def test_dump_index_does_not_need_the_list_columns() -> None:
    row = TableRow(row=1, data={"FOO": "1"})
    with (
        patch("sapguimcp.tools.st22_tools._navigate_to_st22", AsyncMock(return_value=None)),
        patch("sapguimcp.tools.st22_tools._execute_search", AsyncMock(return_value=None)),
        patch("sapguimcp.tools.st22_tools._select_dump_by_index", AsyncMock(return_value=None)),
        patch("sapguimcp.tools.st22_tools._capture_desktop_detail", AsyncMock(return_value=["Fehleranalyse", "x"])),
    ):
        table = TableData(success=True, headers=["FOO"], rows=[row])
        result = await _st22_lookup_desktop(_backend(table), lang.view_for("DE"), "2026-11-18", 0)
    assert result.success


@pytest.mark.anyio
async def test_the_alv_list_leaves_short_text_and_include_empty_without_a_warning() -> None:
    """What the descriptions say (#1255)."""
    table = TableData(success=True, headers=_TECHNICAL_HEADERS, rows=[_row(1, "09:15:00", "U", "E", "P")])
    result = await _lookup(table)
    assert (result.dumps[0].short_text, result.dumps[0].include) == ("", None)
    assert result.warnings == []


@pytest.mark.parametrize("field", ["short_text", "include"])
def test_the_field_description_says_that_the_list_never_fills_it(field: str) -> None:
    description = ST22Dump.model_fields[field].description or ""
    assert "The dump list never fills it" in description
    assert "dump_index" in description


@pytest.mark.anyio
async def test_the_tool_description_says_what_the_list_never_fills() -> None:
    mcp = FastMCP("test")
    register_st22_tools(mcp)
    tool = await mcp.get_tool("sap_st22_lookup")
    assert tool is not None
    description = tool.description or ""
    assert "The list never fills short_text (always empty) and include (always null)" in description
    assert "warnings does not mention them" in description
