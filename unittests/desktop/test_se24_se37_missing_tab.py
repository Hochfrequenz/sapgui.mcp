"""SE37 and SE24 lookup: a tab that cannot be selected gives a warning and no rows (#1241).

The screen is faked: it shows the rows of the selected tab, and a tab without a matching label cannot be selected,
so the rows of the tab before stay on the screen.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import FastMCP

from sapguimcp import lang
from sapguimcp.backend.desktop import DesktopBackend
from sapguimcp.models.sap_results import ScreenInfo, StatusBarInfo
from sapguimcp.models.se24_models import SE24Entry
from sapguimcp.models.se37_models import SE37Entry
from sapguimcp.tools.se24_tools import _lookup_class_desktop, register_se24_tools
from sapguimcp.tools.se37_tools import _lookup_fm_desktop, register_se37_tools

if TYPE_CHECKING:
    from collections.abc import Iterable

Rows = list[dict[str, str]]


def _parameter(name: str) -> dict[str, str]:
    return {"Parametername": name, "Typisierung": "TYPE"}


_SE37_ROWS: dict[str, Rows] = {
    "import": [_parameter("IV_IN")],
    "export": [_parameter("EV_OUT")],
    "changing": [_parameter("CV_BOTH")],
    "tables": [_parameter("T_TAB")],
    "exceptions": [{"Ausnahme": "NOT_FOUND"}],
}


class _Screen:
    """The tab strip of a display screen: ``shown`` are the rows of the table control on it.

    With ``lazy`` a selected tab shows its rows only after the wait for its table control, as SAP does at times.
    """

    def __init__(self, tabs: dict[str, tuple[str, Rows]], first: str, *, lazy: bool = False) -> None:
        self.labels = {label: name for name, (label, _) in tabs.items()}
        self.rows = {name: rows for name, (_, rows) in tabs.items()}
        self.shown: Rows = self.rows.get(first, [])
        self.selected: str = first
        self.lazy = lazy

    async def click_tab(self, label: str) -> None:
        if label not in self.labels:
            raise ValueError(f"Tab not found: {label}")
        self.selected = self.labels[label]
        if not self.lazy:
            self.shown = self.rows[self.selected]

    async def wait_for_condition(self, *_: Any, **__: Any) -> bool:
        self.shown = self.rows.get(self.selected, self.shown)
        return True


def _backend(screen: _Screen, title: str) -> Any:
    backend = MagicMock(spec=DesktopBackend)
    backend.fill_field = AsyncMock()
    backend.press_key = AsyncMock()
    backend.wait_for_ready = AsyncMock()
    backend.wait_for_condition = AsyncMock(side_effect=screen.wait_for_condition)
    titles = iter(["Initial"])
    backend.get_screen_info = AsyncMock(side_effect=lambda: ScreenInfo(title=next(titles, title), url="sap://s"))
    backend.get_status_bar = AsyncMock(return_value=StatusBarInfo(type="S", message=""))
    backend.check_popup = AsyncMock(return_value=None)
    backend.require_session = MagicMock(return_value=MagicMock())
    backend.click_tab = AsyncMock(side_effect=screen.click_tab)
    backend.com = MagicMock()
    backend.com.run = AsyncMock(side_effect=lambda job, **_: job())
    return backend


async def _lookup_fm(missing: Iterable[str] = (), *, lazy: bool = False, opens_on: str = "import") -> SE37Entry:
    with lang.use("DE"):
        t = lang.current("test")
        tabs = {
            name: (next(iter(getattr(t.se37, f"{name}_tab"))), _SE37_ROWS.get(name, []))
            for name in ("attributes", *_SE37_ROWS)
        }
        for name in missing:
            tabs[name] = ("a label of another release", tabs[name][1])
        # SAP opens the display screen on the tab ``opens_on``: it stays there if the attributes tab is missing
        first = opens_on if "attributes" in missing else "attributes"
        screen = _Screen(tabs, first, lazy=lazy)
        with (
            patch("sapguimcp.tools.se37_tools._read_se37_table_control", side_effect=lambda *_: screen.shown),
            patch("sapguimcp.tools.se37_tools._read_se37_header", return_value={}),
        ):
            entry = await _lookup_fm_desktop(_backend(screen, "Display ZFM"), "ZFM", t)
    assert isinstance(entry, SE37Entry)
    return entry


def _se37_names(entry: SE37Entry) -> dict[str, list[str]]:
    return {
        "import": [p.name for p in entry.import_parameters],
        "export": [p.name for p in entry.export_parameters],
        "changing": [p.name for p in entry.changing_parameters],
        "tables": [p.name for p in entry.tables_parameters],
        "exceptions": [e.name for e in entry.exceptions],
    }


_SE37_NAMES = {
    "import": ["IV_IN"],
    "export": ["EV_OUT"],
    "changing": ["CV_BOTH"],
    "tables": ["T_TAB"],
    "exceptions": ["NOT_FOUND"],
}


@pytest.mark.anyio
async def test_se37_with_all_tabs_gives_no_warning() -> None:
    entry = await _lookup_fm()

    assert _se37_names(entry) == _SE37_NAMES
    assert entry.warnings == []


@pytest.mark.anyio
@pytest.mark.parametrize("tab", ["export", "changing", "tables", "exceptions"])
async def test_se37_missing_tab_gives_a_warning_and_no_rows(tab: str) -> None:
    entry = await _lookup_fm([tab])

    assert _se37_names(entry) == {**_SE37_NAMES, tab: []}
    (warning,) = entry.warnings
    assert f"could not be selected: {tab}." in warning


@pytest.mark.anyio
async def test_se37_missing_import_tab_is_warned_about() -> None:
    """The attributes tab is in front, so the import tab has to be selected."""
    entry = await _lookup_fm(["import"])

    assert _se37_names(entry) == {**_SE37_NAMES, "import": []}
    (warning,) = entry.warnings
    assert "could not be selected: import." in warning


@pytest.mark.anyio
async def test_se37_missing_attributes_tab_is_warned_about() -> None:
    entry = await _lookup_fm(["attributes"])

    assert _se37_names(entry) == _SE37_NAMES
    (warning,) = entry.warnings
    assert "could not be selected: attributes (header data)." in warning
    assert "false" in warning  # is_rfc_enabled is false without the header data


@pytest.mark.anyio
@pytest.mark.parametrize("lazy", [False, True])
@pytest.mark.parametrize("opens_on", ["import", "export", "changing", "tables"])
async def test_se37_import_is_read_from_its_own_tab_without_the_attributes_tab(opens_on: str, lazy: bool) -> None:
    """The screen is then on the tab SAP opened on, whose rows are no import parameters."""
    entry = await _lookup_fm(["attributes"], lazy=lazy, opens_on=opens_on)

    assert _se37_names(entry) == _SE37_NAMES
    (warning,) = entry.warnings
    assert "could not be selected: attributes (header data)." in warning


@pytest.mark.anyio
@pytest.mark.parametrize("opens_on", ["import", "export", "changing", "tables"])
async def test_se37_without_the_attributes_and_the_import_tab_lists_no_import(opens_on: str) -> None:
    entry = await _lookup_fm(["attributes", "import"], opens_on=opens_on)

    assert _se37_names(entry) == {**_SE37_NAMES, "import": []}
    (warning,) = entry.warnings
    assert "could not be selected: attributes (header data), import." in warning


@pytest.mark.anyio
async def test_se37_all_missing_tabs_are_named_in_one_warning() -> None:
    entry = await _lookup_fm(["export", "tables"])

    assert _se37_names(entry) == {**_SE37_NAMES, "export": [], "tables": []}
    (warning,) = entry.warnings
    assert "could not be selected: export, tables." in warning


@pytest.mark.anyio
@pytest.mark.parametrize("tab", ["export", "changing", "tables"])
async def test_se37_tab_after_a_missing_one_waits_for_its_own_rows(tab: str) -> None:
    """The rows left on the screen are those of the last selected tab, not of the missing one."""
    entry = await _lookup_fm([tab], lazy=True)

    assert _se37_names(entry) == {**_SE37_NAMES, tab: []}


def _se24_tabs(t: Any) -> dict[str, tuple[str, Rows]]:
    rows = {
        "methods": [{next(iter(t.se24.method_column)): "GET_DATA"}],
        "attributes": [{next(iter(t.se24.attribute_column)): "MV_DATA"}],
        "interfaces": [{next(iter(t.se24.interface_label)): "IF_DEMO"}],
        "properties": [],
    }
    return {name: (next(iter(getattr(t.se24, f"{name}_tab"))), tab_rows) for name, tab_rows in rows.items()}


async def _lookup_class(missing: Iterable[str] = (), *, lazy: bool = False) -> SE24Entry:
    with lang.use("DE"):
        t = lang.current("test")
        tabs = _se24_tabs(t)
        for name in missing:
            tabs[name] = ("a label of another release", tabs[name][1])
        # The display screen starts on a tab without table rows, so that the methods tab has to be selected
        screen = _Screen(tabs, "properties", lazy=lazy)
        with (
            patch("sapguimcp.tools.se24_tools.read_table_control_all_rows", side_effect=lambda *_: screen.shown),
            patch("sapguimcp.tools.se24_tools._read_se24_header", return_value={}),
        ):
            entry = await _lookup_class_desktop(_backend(screen, "Display ZCL"), "ZCL", t)
    assert isinstance(entry, SE24Entry)
    return entry


def _se24_names(entry: SE24Entry) -> dict[str, list[str]]:
    return {
        "methods": [m.name for m in entry.methods],
        "attributes": [a.name for a in entry.attributes],
        "interfaces": entry.interfaces,
    }


_SE24_WARNED = {"attributes": "attributes (attribute list)", "properties": "properties (header data)"}
_SE24_NAMES = {"methods": ["GET_DATA"], "attributes": ["MV_DATA"], "interfaces": ["IF_DEMO"]}


@pytest.mark.anyio
async def test_se24_with_all_tabs_gives_no_warning() -> None:
    entry = await _lookup_class()

    assert _se24_names(entry) == _SE24_NAMES
    assert entry.warnings == []


@pytest.mark.anyio
@pytest.mark.parametrize("tab", ["methods", "attributes", "interfaces", "properties"])
async def test_se24_missing_tab_gives_a_warning_and_no_rows(tab: str) -> None:
    entry = await _lookup_class([tab])

    assert _se24_names(entry) == {**_SE24_NAMES, **({} if tab == "properties" else {tab: []})}
    (warning,) = entry.warnings
    assert f"could not be selected: {_SE24_WARNED.get(tab, tab)}." in warning
    assert "false" in warning  # is_final and is_abstract are false without the header data


@pytest.mark.anyio
async def test_se24_all_missing_tabs_are_named_in_one_warning() -> None:
    entry = await _lookup_class(["attributes", "interfaces"])

    assert _se24_names(entry) == {**_SE24_NAMES, "attributes": [], "interfaces": []}
    (warning,) = entry.warnings
    assert "could not be selected: attributes (attribute list), interfaces." in warning


@pytest.mark.anyio
async def test_se24_tab_after_a_missing_one_waits_for_its_own_rows() -> None:
    """The rows left on the screen are still those of the methods tab."""
    entry = await _lookup_class(["attributes"], lazy=True)

    assert _se24_names(entry) == {**_SE24_NAMES, "attributes": []}


@pytest.mark.parametrize("register", [register_se37_tools, register_se24_tools])
def test_the_tool_description_names_the_warning_for_a_tab(register: Any) -> None:
    mcp = FastMCP("test")
    register(mcp)
    (tool,) = asyncio.run(mcp.list_tools())
    assert "warnings" in (tool.description or "")
    assert "a tab could not be selected" in (tool.description or "")
    assert "false" in (tool.description or "")


def test_the_warnings_of_an_se24_entry_are_described() -> None:
    schema = SimpleNamespace(**SE24Entry.model_fields)
    assert schema.warnings.description == "What could not be read from the screen"
