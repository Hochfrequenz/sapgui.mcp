"""SE37 signature tabs: checkbox columns, the default-value column title and scrolling past the visible rows (#1148).

The row data is modelled on the function builder of a German logon (BAPI_USER_GET_DETAIL), see the issue.
The tables tab is shortened to 22 of its 26 rows, which is enough to scroll past the 20 visible ones.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import FastMCP

from sapguimcp import lang
from sapguimcp.backend.desktop import DesktopBackend
from sapguimcp.backend.desktop._element_finder import _flatten
from sapguimcp.models.sap_results import ScreenInfo, StatusBarInfo
from sapguimcp.models.se37_models import SE37Entry, SE37Parameter
from sapguimcp.tools.se37_tools import (
    _lookup_fm_desktop,
    _parse_se37_params,
    _read_se37_table_control,
    register_se37_tools,
)

# Column titles of the signature table controls on a German logon (Columns(c).Title)
_TITLES = [
    "Parametername",
    "Typisierung",
    "Bezugstyp",
    "Vorschlagswert",
    "Optional",
    "Wertübergabe",
    "Kurztext",
    "Langtext",
]

# (name, typing, type, default, optional, pass by value, short text) as recorded for the import tab
_IMPORT = [
    ("USERNAME", "LIKE", "BAPIBNAME-BAPIBNAME", "", False, True, "Benutzername"),
    ("CACHE_RESULTS", "TYPE", "FLAG_X", "'X'", True, True, "Ergebnisse sollen im Workprozess zwischengepuffert werden"),
    ("EXTUID_GET", "TYPE", "BAPIEXTUIDGET", "", True, True, "Leseflags für Externe UserID"),
]

# the tables tab, shortened to 22 rows: more than the 20 visible rows; only RETURN is mandatory
_TABLES = [
    "PARAMETER", "PROFILES", "ACTIVITYGROUPS", "RETURN", "ADDTEL", "ADDFAX", "ADDTTX", "ADDTLX", "ADDSMTP", "ADDRML",
    "ADDX400", "ADDRFC", "ADDPRT", "ADDSSF", "ADDURI", "ADDPAG", "ADDCOMREM", "PARAMETER1", "GROUPS", "UCLASSSYS",
    "EXTIDHEAD", "EXTIDPART",
]  # fmt: skip


class _Table:
    """Fake signature table control: checkbox cells have no text, ``visible`` rows are shown from ``position``."""

    def __init__(self, rows: list[tuple[Any, ...]], visible: int = 20) -> None:
        self.rows = rows
        self.visible = visible
        self.position = 0

    def dump_tree(self) -> list[Any]:
        return []  # forces the per-cell fallback

    @property
    def com(self) -> Any:
        table = self

        class _Scrollbar:
            @property
            def Position(self) -> int:  # noqa: N802
                return table.position

            @Position.setter
            def Position(self, value: int) -> None:  # noqa: N802
                table.position = min(value, max(len(table.rows) - table.visible, 0))

        def _cell(r: int, c: int) -> Any:
            value = table.rows[table.position + r][c]
            if isinstance(value, bool):
                return SimpleNamespace(Type="GuiCheckBox", Selected=value, Text="")
            return SimpleNamespace(Type="GuiTextField", Text=value)

        class _Columns:
            Count = len(_TITLES)

            def __call__(self, c: int) -> Any:
                return SimpleNamespace(Title=_TITLES[c], Name=f"RSFBPARA-{c}")

        return SimpleNamespace(
            RowCount=len(table.rows),
            VisibleRowCount=table.visible,
            Columns=_Columns(),
            GetCell=_cell,
            VerticalScrollbar=_Scrollbar(),
        )


def _session(table: _Table) -> Any:
    page = "wnd[0]/usr/tabsTAB/tabpSIG"
    element = SimpleNamespace(type_as_number=80, id=f"{page}/tblSIG", text="", children=[])
    tab = SimpleNamespace(type_as_number=91, id=page, text="Import", children=[element])
    wnd = SimpleNamespace(dump_tree=lambda: [tab])
    return SimpleNamespace(find_by_id=lambda path: wnd if path == "wnd[0]" else table)


def test_import_tab_reads_checkboxes_and_the_default_column_of_a_german_session() -> None:
    rows = _read_se37_table_control(_session(_Table(list(_IMPORT))), _flatten, "Import")
    with lang.use("DE"):
        params = _parse_se37_params(rows, "import", lang.current("test"))

    got = [(p.name, p.default_value, p.optional, p.pass_by_value) for p in params]
    assert got == [
        ("USERNAME", None, False, True),
        ("CACHE_RESULTS", "'X'", True, True),
        ("EXTUID_GET", None, True, True),
    ]


def test_tables_tab_is_scrolled_past_the_visible_rows() -> None:
    table_rows = [(n, "LIKE", "BAPI", "", n != "RETURN", False, "") for n in _TABLES]
    rows = _read_se37_table_control(_session(_Table(table_rows)), _flatten, "Import")
    with lang.use("DE"):
        params = _parse_se37_params(rows, "tables", lang.current("test"))

    assert [p.name for p in params] == _TABLES
    assert [p.name for p in params if not p.optional] == ["RETURN"]


# (name, typing, type, default, optional, pass by value, short text): the typing methods besides LIKE and TYPE (#1180)
_OTHER_TYPINGS = [
    ("IO_OBJECT", "TYPE REF TO", "CL_GUI_CONTROL", "", False, False, "class reference"),
    ("IO_HANDLER", "TYPE REF TO", "IF_MESSAGE", "", True, True, "interface reference"),
    ("IV_ANY", "", "", "", True, False, "untyped"),
    ("IV_LIKE", "LIKE", "SY-SUBRC", "0", True, True, "like"),
    ("IV_TYPE", "type", "FLAG", "'X'", True, False, "lower case"),
]


def _parse_rows(rows: list[tuple[Any, ...]]) -> list[Any]:
    read = _read_se37_table_control(_session(_Table(rows)), _flatten, "Import")
    with lang.use("DE"):
        return _parse_se37_params(read, "import", lang.current("test"))


def test_type_ref_to_and_untyped_parameters_are_kept() -> None:
    params = _parse_rows(list(_OTHER_TYPINGS))

    got = [(p.name, p.typing, p.reference_type, p.default_value, p.optional, p.pass_by_value) for p in params]
    assert got == [
        ("IO_OBJECT", "TYPE REF TO", "CL_GUI_CONTROL", None, False, False),
        ("IO_HANDLER", "TYPE REF TO", "IF_MESSAGE", None, True, True),
        ("IV_ANY", None, "", None, True, False),
        ("IV_LIKE", "LIKE", "SY-SUBRC", "0", True, True),
        ("IV_TYPE", "TYPE", "FLAG", "'X'", True, False),
    ]


def test_an_unknown_typing_cell_is_reported_as_no_typing_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING"):
        (param,) = _parse_rows([("IV_ODD", "TYPE LINE OF", "T", "", False, False, "")])

    assert (param.name, param.typing) == ("IV_ODD", None)
    assert any("typing" in record.getMessage() for record in caplog.records)


def test_an_unrecognised_typing_text_is_returned_as_shown_and_only_then() -> None:
    """(#1235): the caller can tell an unrecognised typing from an untyped parameter."""
    odd, untyped, typed = _parse_rows(
        [
            ("IV_ODD", "Type line of", "T", "", False, False, ""),
            ("IV_ANY", "", "", "", False, False, ""),
            ("IV_LIKE", "LIKE", "SY-SUBRC", "", False, False, ""),
        ]
    )

    assert (odd.typing, odd.typing_text) == (None, "Type line of")
    assert (untyped.typing, untyped.typing_text) == (None, None)
    assert (typed.typing, typed.typing_text) == ("LIKE", None)


async def _lookup_with_tabs(
    import_rows: list[dict[str, str]],
    export_rows: list[dict[str, str]],
    exception_rows: list[dict[str, str]] | None = None,
    changing_rows: list[dict[str, str]] | None = None,
    tables_rows: list[dict[str, str]] | None = None,
) -> SE37Entry:
    """Run the lookup of one function module whose tabs show the given rows (header and screen faked)."""
    backend = MagicMock(spec=DesktopBackend)
    backend.fill_field = AsyncMock()
    backend.press_key = AsyncMock()
    backend.wait_for_ready = AsyncMock()
    backend.wait_for_condition = AsyncMock(return_value=True)
    backend.get_screen_info = AsyncMock(
        side_effect=[ScreenInfo(title="Initial", url="sap://s"), ScreenInfo(title="Display ZFM", url="sap://s")]
    )
    backend.get_status_bar = AsyncMock(return_value=StatusBarInfo(type="S", message=""))
    backend.require_session = MagicMock(return_value=MagicMock())
    backend.click_tab = AsyncMock()
    backend.com = MagicMock()
    backend.com.run = AsyncMock(return_value={"TFTIT-STEXT": "Text"})  # header of the attributes tab
    tabs = AsyncMock(
        side_effect=[import_rows, export_rows, changing_rows or [], tables_rows or [], exception_rows or []]
    )
    with patch("sapguimcp.tools.se37_tools._read_tab_rows", new=tabs), lang.use("DE"):
        entry = await _lookup_fm_desktop(backend, "ZFM", lang.current("test"))
    assert isinstance(entry, SE37Entry)
    return entry


@pytest.mark.anyio
async def test_a_missing_typing_column_gives_one_warning() -> None:
    """One per function module, however many parameters and tabs lack the column (#1235)."""
    rows = [{"Parametername": "IV_A"}, {"Parametername": "IV_B"}]

    entry = await _lookup_with_tabs(rows, [{"Parametername": "EV_C"}])

    assert [(p.name, p.typing, p.typing_text) for p in entry.import_parameters] == [
        ("IV_A", None, None),
        ("IV_B", None, None),
    ]
    (warning,) = entry.warnings
    assert "typing column" in warning


@pytest.mark.anyio
async def test_a_missing_typing_column_on_one_tab_is_warned_about() -> None:
    entry = await _lookup_with_tabs([{"Parametername": "IV_A", "Typisierung": "TYPE"}], [{"Parametername": "EV_C"}])

    assert len(entry.warnings) == 1


@pytest.mark.anyio
async def test_an_untyped_parameter_gives_no_warning() -> None:
    rows = [{"Parametername": "IV_ANY", "Typisierung": ""}]

    entry = await _lookup_with_tabs(rows, [])

    (param,) = entry.import_parameters
    assert (param.typing, param.typing_text, entry.warnings) == (None, None, [])


@pytest.mark.anyio
async def test_a_missing_name_column_is_warned_about_with_its_tabs() -> None:
    """The signature must not look like that of a function module without parameters (#1239)."""
    rows = _read_se37_table_control(_session(_Table(list(_IMPORT))), _flatten, "Import")
    unknown = [{("Unknown title" if k == "Parametername" else k): v for k, v in row.items()} for row in rows]

    entry = await _lookup_with_tabs(unknown, unknown)

    assert (entry.import_parameters, entry.export_parameters) == ([], [])
    (warning,) = entry.warnings
    assert "name column" in warning
    assert "import, export" in warning


@pytest.mark.anyio
async def test_a_missing_exception_name_column_is_warned_about() -> None:
    entry = await _lookup_with_tabs([], [], [{"Unknown title": "NOT_FOUND", "Kurztext": "not found"}])

    assert entry.exceptions == []
    (warning,) = entry.warnings
    assert "name column" in warning
    assert "exceptions" in warning


@pytest.mark.anyio
async def test_exceptions_under_their_own_column_title_give_no_warning() -> None:
    entry = await _lookup_with_tabs([], [], [{"Ausnahme": "NOT_FOUND", "Kurztext": "not found"}])

    assert [e.name for e in entry.exceptions] == ["NOT_FOUND"]
    assert entry.warnings == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tab", "argument"),
    [
        ("import", "import_rows"),
        ("export", "export_rows"),
        ("changing", "changing_rows"),
        ("tables", "tables_rows"),
        ("exceptions", "exception_rows"),
    ],
)
async def test_every_tab_is_checked_for_its_name_column(tab: str, argument: str) -> None:
    rows: dict[str, list[dict[str, str]]] = {"import_rows": [], "export_rows": []}
    rows[argument] = [{"Unknown title": "NAME"}]

    entry = await _lookup_with_tabs(**rows)

    (warning,) = entry.warnings
    assert f"these tabs: {tab}." in warning


@pytest.mark.anyio
@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([], id="no rows"),
        pytest.param([{"Parametername": "", "Typisierung": "", "Optional": ""}] * 3, id="empty rows"),
        pytest.param([{"Unknown title": "", "Typisierung": " ", "Optional": ""}] * 3, id="empty rows, unknown title"),
    ],
)
async def test_a_function_module_without_parameters_gives_no_warning(rows: list[dict[str, str]]) -> None:
    entry = await _lookup_with_tabs(rows, rows, rows)

    assert entry.warnings == []


def test_both_meanings_of_a_null_typing_are_described() -> None:
    """In the result schema and in the tool description (#1221)."""
    mcp = FastMCP("test")
    register_se37_tools(mcp)
    (tool,) = asyncio.run(mcp.list_tools())
    for description in (SE37Parameter.model_fields["typing"].description or "", tool.description or ""):
        assert "untyped" in description
        assert "not recognised" in description
    assert "typing_text" in (tool.description or "")
    assert "warnings" in (tool.description or "")
    assert "name column" in (tool.description or "")
    assert "an empty list does not mean there are none" in (tool.description or "")
