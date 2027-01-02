"""SE24, SLG1 and ST22: a column that is not found by its title is named in ``warnings`` (#1242).

An answer without a problem keeps the shape it had before.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import FastMCP

from sapguimcp import lang
from sapguimcp.models import TableData
from sapguimcp.models.sap_results import TableRow
from sapguimcp.tools.se24_tools import register_se24_tools
from sapguimcp.tools.slg1_tools import _read_log_tree, _slg1_lookup_desktop, register_slg1_tools
from sapguimcp.tools.st22_tools import _st22_lookup_desktop, register_st22_tools
from unittests.desktop.test_se24_se37_missing_tab import _lookup_class
from unittests.desktop.test_slg1_log_tree import _NODES, _backend, _session, _tree
from unittests.desktop.test_st22_dump_list_columns import _TECHNICAL_HEADERS
from unittests.desktop.test_st22_dump_list_columns import _backend as _st22_backend

if TYPE_CHECKING:
    from collections.abc import Iterable

# --- SE24 ------------------------------------------------------------------------------------------------------------

_METHOD = {"Methode": "GET_DATA", "Art": "", "Sichtbarkeit": "Public", "Beschreibung": ""}
_ATTRIBUTE = {
    "Attribut": "MV_DATA",
    "Art": "",
    "Sichtbarkeit": "Private",
    "Bezugstyp": "",
    "Beschreibung": "",
    "Initialer Wert": "",
}


def _without(row: dict[str, str], *titles: str) -> dict[str, str]:
    return {title: value for title, value in row.items() if title not in titles}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tab", "row", "title", "named"),
    [
        ("methods", _METHOD, "Art", "methods.is_static"),
        ("methods", _METHOD, "Sichtbarkeit", "methods.visibility"),
        ("methods", _METHOD, "Beschreibung", "methods.description"),
        ("attributes", _ATTRIBUTE, "Art", "attributes.is_static and is_constant"),
        ("attributes", _ATTRIBUTE, "Sichtbarkeit", "attributes.visibility"),
        ("attributes", _ATTRIBUTE, "Bezugstyp", "attributes.type_ref"),
        ("attributes", _ATTRIBUTE, "Initialer Wert", "attributes.default_value"),
        ("attributes", _ATTRIBUTE, "Beschreibung", "attributes.description"),
    ],
)
async def test_se24_missing_column_is_named(tab: str, row: dict[str, str], title: str, named: str) -> None:
    entry = await _lookup_class(rows={tab: [_without(row, title), dict.fromkeys(_without(row, title), "")]})

    (warning,) = entry.warnings
    assert f"columns were not found: {named}." in warning


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tab", "title"), [("methods", "Methode"), ("attributes", "Attribut"), ("interfaces", "Interface")]
)
async def test_se24_missing_name_column_is_named(tab: str, title: str) -> None:
    """Without the name column there are no entries, so the other columns are not reported for that tab."""
    entry = await _lookup_class(rows={tab: [{"another title": "X"}]})

    (warning,) = entry.warnings
    assert f"name column was not found on these tabs: {tab}." in warning
    assert title not in warning


@pytest.mark.anyio
async def test_se24_interface_without_a_visibility_column_gives_no_warning() -> None:
    """An interface has no visibility column: its methods table has method, level, method type and description."""
    rows = {
        "methods": [_without(_METHOD, "Sichtbarkeit")],
        "attributes": [_without(_ATTRIBUTE, "Sichtbarkeit")],
    }
    entry = await _lookup_class(rows=rows, object_type="interface")

    assert entry.object_type == "interface"
    assert entry.warnings == []


@pytest.mark.anyio
async def test_se24_with_every_column_gives_no_warning() -> None:
    entry = await _lookup_class(rows={"methods": [_METHOD], "attributes": [_ATTRIBUTE]})

    assert entry.warnings == []


# --- SLG1 ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "named"),
    [("100", "message_count"), ("101", "external_id"), ("102", "object"), ("103", "subobject"), ("107", "log_number")],
)
def test_slg1_missing_tree_column_is_reported(column: str, named: str) -> None:
    tree = _tree(_NODES)
    tree.get_column_names.return_value = [c for c in tree.get_column_names.return_value if c != column]
    missing: list[str] = []
    _read_log_tree(_session(tree), 50, missing)

    assert missing == [named]


async def _slg1_tree(columns: Iterable[str]) -> Any:
    tree = _tree(_NODES)
    tree.get_column_names.return_value = list(columns)
    backend = _backend()
    backend.com.run = AsyncMock(side_effect=lambda job, **_: job())
    backend.require_session = MagicMock(return_value=_session(tree))
    return await _slg1_lookup_desktop(backend, lang.view_for("DE"), "*")


@pytest.mark.anyio
async def test_slg1_answer_from_the_tree_warns_about_a_missing_column() -> None:
    result = await _slg1_tree(["001", "100", "102", "103", "107"])

    assert result.success
    (warning,) = result.warnings
    assert "columns were not found: external_id." in warning
    assert result.model_dump(mode="json")["warnings"] == [warning]


@pytest.mark.anyio
async def test_slg1_answer_without_a_problem_has_no_warnings_key() -> None:
    result = await _slg1_tree(["001", "100", "101", "102", "103", "107"])

    assert result.success
    assert "warnings" not in result.model_dump(mode="json")


_GRID = {
    "Protokollnummer": "1",
    "Objekt": "O",
    "Unterobjekt": "S",
    "Ext. Identif.": "E",
    "Datum": "07.10.2026",
    "Uhrzeit": "10:00:00",
    "Benutzer": "U",
    "Anzahl Nachr.": "3",
}


async def _slg1_grid(row: dict[str, str]) -> Any:
    backend = _backend()
    backend.read_table = AsyncMock(
        return_value=TableData(success=True, headers=list(row), rows=[TableRow(row=1, data=row)])
    )
    return await _slg1_lookup_desktop(backend, lang.view_for("DE"), "*")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("title", "named"),
    [
        ("Objekt", "object"),
        ("Unterobjekt", "subobject"),
        ("Ext. Identif.", "external_id"),
        ("Datum", "date"),
        ("Uhrzeit", "time"),
        ("Benutzer", "user"),
        ("Anzahl Nachr.", "message_count"),
    ],
)
async def test_slg1_missing_grid_title_is_named(title: str, named: str) -> None:
    result = await _slg1_grid(_without(_GRID, title))

    (warning,) = result.warnings
    assert f"columns were not found: {named}." in warning


@pytest.mark.anyio
async def test_slg1_grid_with_every_title_gives_no_warning() -> None:
    result = await _slg1_grid(_GRID)

    assert result.success
    assert "warnings" not in result.model_dump(mode="json")


# --- ST22 ------------------------------------------------------------------------------------------------------------


async def _st22(headers: list[str], dump_index: int | None = None, detail: Iterable[str] = ()) -> Any:
    data = dict.fromkeys(headers, "x")
    table = TableData(success=True, headers=headers, rows=[TableRow(row=1, data=data)])
    with (
        patch("sapguimcp.tools.st22_tools._navigate_to_st22", AsyncMock(return_value=None)),
        patch("sapguimcp.tools.st22_tools._execute_search", AsyncMock(return_value=None)),
        patch("sapguimcp.tools.st22_tools._select_dump_by_index", AsyncMock(return_value=None)),
        patch("sapguimcp.tools.st22_tools._capture_desktop_detail", AsyncMock(return_value=list(detail))),
    ):
        return await _st22_lookup_desktop(_st22_backend(table), lang.view_for("DE"), "2026-11-18", dump_index)


def _headers_without(*names: str) -> list[str]:
    return [header for header in _TECHNICAL_HEADERS if header not in names]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("header", "named"),
    [("UZEIT", "time"), ("UNAME", "user"), ("ERRORID", "error_type"), ("GPROGRAM", "program")],
)
async def test_st22_list_names_a_missing_column(header: str, named: str) -> None:
    result = await _st22(_headers_without(header))

    assert result.success
    (warning,) = result.warnings
    assert f"columns were not found: {named}." in warning
    assert ("not sorted" in warning) == (named == "time")


@pytest.mark.anyio
async def test_st22_list_with_the_technical_columns_has_no_warnings_key() -> None:
    """The ALV grid has no short text and no include column: neither is warned about."""
    result = await _st22(_TECHNICAL_HEADERS)

    assert result.success
    assert "warnings" not in result.model_dump(mode="json")


@pytest.mark.anyio
async def test_st22_detail_names_the_columns_it_takes_from_the_list() -> None:
    result = await _st22(_headers_without("ERRORID", "GPROGRAM", "UNAME"), 0)

    (warning,) = result.warnings
    assert "columns were not found: program, error_type." in warning


@pytest.mark.anyio
async def test_st22_detail_with_the_program_from_the_call_stack_does_not_name_it() -> None:
    stack = ["Aktive Aufrufe/Ereignisse", "1 METHOD ZPROG ZPROG=CM001 5", "DO_IT"]
    result = await _st22(_headers_without("GPROGRAM", "UNAME"), 0, stack)

    assert result.detail.program == "ZPROG"
    assert "warnings" not in result.model_dump(mode="json")


# --- descriptions ----------------------------------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("register", [register_se24_tools, register_slg1_tools, register_st22_tools])
async def test_the_tool_description_names_the_warning_for_a_column(register: Any) -> None:
    mcp = FastMCP("test")
    register(mcp)
    (tool,) = await mcp.list_tools()
    assert "warnings" in (tool.description or "")
    assert "column was not found" in (tool.description or "")


@pytest.mark.anyio
async def test_se24_a_cell_missing_in_one_row_only_gives_no_warning() -> None:
    """The column is there: a single row can lack its cell."""
    entry = await _lookup_class(rows={"attributes": [_ATTRIBUTE, _without(_ATTRIBUTE, "Initialer Wert")]})

    assert entry.warnings == []
