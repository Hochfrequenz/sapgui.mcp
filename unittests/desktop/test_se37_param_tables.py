"""SE37 signature tabs: checkbox columns, the default-value column title and scrolling past the visible rows (#1148).

The row data is modelled on the function builder of a German logon (BAPI_USER_GET_DETAIL), see the issue.
The tables tab is shortened to 22 of its 26 rows, which is enough to scroll past the 20 visible ones.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP

from sapguimcp import lang
from sapguimcp.backend.desktop._element_finder import _flatten
from sapguimcp.models.se37_models import SE37Parameter
from sapguimcp.tools.se37_tools import _parse_se37_params, _read_se37_table_control, register_se37_tools

if TYPE_CHECKING:
    import pytest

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
    element = SimpleNamespace(type_as_number=80, id="wnd[0]/usr/tblSIG", text="", children=[])
    wnd = SimpleNamespace(dump_tree=lambda: [element])
    return SimpleNamespace(find_by_id=lambda path: wnd if path == "wnd[0]" else table)


def test_import_tab_reads_checkboxes_and_the_default_column_of_a_german_session() -> None:
    rows = _read_se37_table_control(_session(_Table(list(_IMPORT))), _flatten)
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
    rows = _read_se37_table_control(_session(_Table(table_rows)), _flatten)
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
    read = _read_se37_table_control(_session(_Table(rows)), _flatten)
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


def test_both_meanings_of_a_null_typing_are_described() -> None:
    """In the result schema and in the tool description (#1221)."""
    mcp = FastMCP("test")
    register_se37_tools(mcp)
    (tool,) = asyncio.run(mcp.list_tools())
    for description in (SE37Parameter.model_fields["typing"].description or "", tool.description or ""):
        assert "untyped" in description
        assert "not recognised" in description
