"""SE37 and SE24 lookup: a tab that cannot be selected, or does not come up, gives a warning and no rows (#1241,
#1245, #1246).

The screen is faked as SAP's element tree: a tab strip in which only the tab that is up has its table control, below
its own tab page. A tab without a matching label cannot be selected, and a selection can have no effect or take
longer than the wait, so the table control of the tab before stays on the screen.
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
    from collections.abc import Callable, Iterable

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
    """The tab strip of a display screen; ``shown`` is the tab that is up, ``selected`` the one clicked last.

    ``lazy``: a selected tab comes up only during the wait after the click, as SAP does at times. ``stuck`` tabs never
    come up (the tab before stays), ``blank`` tabs replace the tab before but never get their table control.
    """

    def __init__(
        self,
        tabs: dict[str, tuple[str, Rows]],
        first: str,
        *,
        lazy: bool = False,
        stuck: Iterable[str] = (),
        blank: Iterable[str] = (),
    ) -> None:
        self.tabs = tabs
        self.shown = self.selected = first
        self.lazy = lazy
        self.stuck = set(stuck)
        self.blank = set(blank)
        self.clicks: list[str] = []
        self.waits = 0

    async def click_tab(self, label: str) -> None:
        names = {tab_label: name for name, (tab_label, _) in self.tabs.items()}
        if label not in names:
            raise ValueError(f"Tab not found: {label}")
        self.selected = names[label]
        self.clicks.append(self.selected)
        if not self.lazy and self.selected not in self.stuck:
            self.shown = self.selected

    def tree(self) -> list[Any]:
        pages = []
        for name, (label, _) in self.tabs.items():
            page_id = f"wnd[0]/usr/tabsSTRIP/tabp{name}"
            children = []
            if name == self.shown and name not in self.blank:
                if name in ("attributes", "properties") and self.header_field:
                    children.append(_element(31, f"{page_id}/ssub/txt", name=self.header_field))
                if name != self.header_tab:
                    children.append(_element(80, f"{page_id}/ssub/tbl"))
            pages.append(_element(91, page_id, text=label, children=children))
        return pages

    header_tab = ""
    header_field = ""

    def header_up(self) -> bool:
        return self.shown == self.header_tab and self.header_tab not in self.blank

    def rows_of(self, element_id: str) -> Rows:
        return self.tabs[element_id.split("/tabp")[1].split("/", maxsplit=1)[0]][1]

    def session(self) -> Any:
        def find_by_id(element_id: str, **_: Any) -> Any:
            if element_id == "wnd[0]":
                return SimpleNamespace(dump_tree=self.tree, text="Display")
            if "/tabp" not in element_id:  # no popup, no status bar
                return None
            count = len(self.rows_of(element_id))
            columns = SimpleNamespace(Count=0)
            return SimpleNamespace(com=SimpleNamespace(RowCount=count, VisibleRowCount=count, Columns=columns))

        return SimpleNamespace(find_by_id=find_by_id)

    async def wait_for_condition(self, condition: Callable[[Any], bool], **_: Any) -> bool:
        self.waits += 1
        if self.selected not in self.stuck:
            self.shown = self.selected
        return bool(condition(self.session()))


def _element(type_no: int, element_id: str, *, text: str = "", name: str = "", children: Any = ()) -> Any:
    return SimpleNamespace(type_as_number=type_no, id=element_id, text=text, name=name, children=list(children))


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
    backend.require_session = MagicMock(return_value=screen.session())
    backend.click_tab = AsyncMock(side_effect=screen.click_tab)
    backend.com = MagicMock()
    backend.com.run = AsyncMock(side_effect=lambda job, **_: job())
    return backend


def _page(screen: _Screen) -> Any:
    return patch(
        "sapguimcp.tools.table_helpers._read_visible_page_from_tree",
        side_effect=lambda _session, element_id, *_: screen.rows_of(element_id),
    )


async def _lookup_fm(
    missing: Iterable[str] = (),
    *,
    opens_on: str = "import",
    screen_out: list[_Screen] | None = None,
    header_text: str = "Text",
    **kwargs: Any,
) -> SE37Entry:
    with lang.use("DE"):
        t = lang.current("test")
        tabs = {
            name: (next(iter(getattr(t.se37, f"{name}_tab"))), _SE37_ROWS.get(name, []))
            for name in ("attributes", *_SE37_ROWS)
        }
        tabs.update({name: (tabs[name][0], rows) for name, rows in kwargs.pop("rows", {}).items()})
        for name in missing:
            tabs[name] = ("a label of another release", tabs[name][1])
        # SAP opens the display screen on the tab ``opens_on``
        screen = _Screen(tabs, opens_on, **kwargs)
        screen.header_tab, screen.header_field = "attributes", "TFTIT-STEXT"
        if screen_out is not None:
            screen_out.append(screen)

        def header(*_: Any) -> dict[str, str]:
            return {"TFTIT-STEXT": header_text} if screen.header_up() else {}

        with _page(screen), patch("sapguimcp.tools.se37_tools._read_se37_header", side_effect=header):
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
    assert f"did not come up: {tab}." in warning


@pytest.mark.anyio
async def test_se37_missing_import_tab_is_warned_about() -> None:
    """The attributes tab is in front, so the import tab has to be selected."""
    entry = await _lookup_fm(["import"])

    assert _se37_names(entry) == {**_SE37_NAMES, "import": []}
    (warning,) = entry.warnings
    assert "did not come up: import." in warning


@pytest.mark.anyio
async def test_se37_missing_attributes_tab_is_warned_about() -> None:
    entry = await _lookup_fm(["attributes"])

    assert _se37_names(entry) == _SE37_NAMES
    (warning,) = entry.warnings
    assert "did not come up: attributes (header data)." in warning
    assert "false" in warning  # is_rfc_enabled is false without the header data


@pytest.mark.anyio
@pytest.mark.parametrize("lazy", [False, True])
@pytest.mark.parametrize("opens_on", ["import", "export", "changing", "tables"])
async def test_se37_import_is_read_from_its_own_tab_without_the_attributes_tab(opens_on: str, lazy: bool) -> None:
    """The screen is then on the tab SAP opened on, whose rows are no import parameters."""
    entry = await _lookup_fm(["attributes"], lazy=lazy, opens_on=opens_on)

    assert _se37_names(entry) == _SE37_NAMES
    (warning,) = entry.warnings
    assert "did not come up: attributes (header data)." in warning


@pytest.mark.anyio
@pytest.mark.parametrize("opens_on", ["import", "export", "changing", "tables"])
async def test_se37_without_the_attributes_and_the_import_tab_lists_no_import(opens_on: str) -> None:
    entry = await _lookup_fm(["attributes", "import"], opens_on=opens_on)

    assert _se37_names(entry) == {**_SE37_NAMES, "import": []}
    (warning,) = entry.warnings
    assert "did not come up: attributes (header data), import." in warning


@pytest.mark.anyio
async def test_se37_all_missing_tabs_are_named_in_one_warning() -> None:
    entry = await _lookup_fm(["export", "tables"])

    assert _se37_names(entry) == {**_SE37_NAMES, "export": [], "tables": []}
    (warning,) = entry.warnings
    assert "did not come up: export, tables." in warning


@pytest.mark.anyio
@pytest.mark.parametrize("tab", ["export", "changing", "tables"])
async def test_se37_tab_after_a_missing_one_waits_for_its_own_rows(tab: str) -> None:
    """The rows left on the screen are those of the last selected tab, not of the missing one."""
    entry = await _lookup_fm([tab], lazy=True)

    assert _se37_names(entry) == {**_SE37_NAMES, tab: []}


def _se24_tabs(t: Any) -> dict[str, tuple[str, Rows]]:
    # every column the lookup reads is there, as on a real table control: a missing one would be warned about
    shared = (t.se24.kind_column, t.se24.visibility_column, t.se24.description_column)
    method = dict.fromkeys((next(iter(column)) for column in shared), "")
    attribute = method | dict.fromkeys(
        (next(iter(column)) for column in (t.se24.type_ref_column, t.se24.initial_value_column)), ""
    )
    rows = {
        "methods": [method | {next(iter(t.se24.method_column)): "GET_DATA"}],
        "attributes": [attribute | {next(iter(t.se24.attribute_column)): "MV_DATA"}],
        "interfaces": [{next(iter(t.se24.interface_label)): "IF_DEMO"}],
        "properties": [],
    }
    return {name: (next(iter(getattr(t.se24, f"{name}_tab"))), tab_rows) for name, tab_rows in rows.items()}


async def _lookup_class(
    missing: Iterable[str] = (),
    *,
    opens_on: str = "properties",
    screen_out: list[_Screen] | None = None,
    header_text: str = "Text",
    object_type: str = "class",
    **kwargs: Any,
) -> SE24Entry:
    with lang.use("DE"):
        t = lang.current("test")
        tabs = _se24_tabs(t)
        tabs.update({name: (tabs[name][0], rows) for name, rows in kwargs.pop("rows", {}).items()})
        for name in missing:
            tabs[name] = ("a label of another release", tabs[name][1])
        screen = _Screen(tabs, opens_on, **kwargs)
        screen.header_tab, screen.header_field = "properties", "VSEOCLASS-DESCRIPT"
        if screen_out is not None:
            screen_out.append(screen)

        def header(*_: Any) -> dict[str, str]:
            return {"description": header_text, "object_type": object_type} if screen.header_up() else {}

        with _page(screen), patch("sapguimcp.tools.se24_tools._read_se24_header", side_effect=header):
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
    assert f"did not come up: {_SE24_WARNED.get(tab, tab)}." in warning
    assert "false" in warning  # is_final and is_abstract are false without the header data


@pytest.mark.anyio
async def test_se24_all_missing_tabs_are_named_in_one_warning() -> None:
    entry = await _lookup_class(["attributes", "interfaces"])

    assert _se24_names(entry) == {**_SE24_NAMES, "attributes": [], "interfaces": []}
    (warning,) = entry.warnings
    assert "did not come up: attributes (attribute list), interfaces." in warning


@pytest.mark.anyio
async def test_se24_tab_after_a_missing_one_waits_for_its_own_rows() -> None:
    """The rows left on the screen are still those of the methods tab."""
    entry = await _lookup_class(["attributes"], lazy=True)

    assert _se24_names(entry) == {**_SE24_NAMES, "attributes": []}


# --- a tab that is found but does not come up (#1245) -------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["stuck", "blank"])
@pytest.mark.parametrize("tab", ["import", "export", "changing", "tables", "exceptions"])
async def test_se37_tab_that_does_not_come_up_gives_a_warning_and_no_rows(tab: str, fault: str) -> None:
    entry = await _lookup_fm(opens_on="attributes", **{fault: [tab]})

    assert _se37_names(entry) == {**_SE37_NAMES, tab: []}
    (warning,) = entry.warnings
    assert f"did not come up: {tab}." in warning


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["stuck", "blank"])
@pytest.mark.parametrize("tab", ["methods", "attributes", "interfaces", "properties"])
async def test_se24_tab_that_does_not_come_up_gives_a_warning_and_no_rows(tab: str, fault: str) -> None:
    opens_on = "attributes" if tab == "properties" else "properties"
    entry = await _lookup_class(opens_on=opens_on, **{fault: [tab]})

    assert _se24_names(entry) == {**_SE24_NAMES, **({} if tab == "properties" else {tab: []})}
    (warning,) = entry.warnings
    assert f"did not come up: {_SE24_WARNED.get(tab, tab)}." in warning


@pytest.mark.anyio
async def test_se37_attributes_tab_that_does_not_come_up_is_warned_about() -> None:
    entry = await _lookup_fm(stuck=["attributes"])

    assert _se37_names(entry) == _SE37_NAMES
    assert entry.description == ""
    (warning,) = entry.warnings
    assert "did not come up: attributes (header data)." in warning


@pytest.mark.anyio
async def test_se37_slow_tabs_that_come_up_in_time_are_read() -> None:
    entry = await _lookup_fm(opens_on="attributes", lazy=True)

    assert _se37_names(entry) == _SE37_NAMES
    assert entry.description == "Text"
    assert entry.warnings == []


@pytest.mark.anyio
async def test_se24_slow_tabs_that_come_up_in_time_are_read() -> None:
    entry = await _lookup_class(lazy=True)

    assert _se24_names(entry) == _SE24_NAMES
    assert entry.description == "Text"
    assert entry.warnings == []


@pytest.mark.anyio
async def test_se37_empty_tabs_give_no_warning() -> None:
    entry = await _lookup_fm(opens_on="attributes", rows={name: [] for name in _SE37_ROWS})

    assert _se37_names(entry) == {name: [] for name in _SE37_ROWS}
    assert entry.warnings == []


@pytest.mark.anyio
async def test_se24_empty_tabs_give_no_warning() -> None:
    entry = await _lookup_class(rows={name: [] for name in _SE24_NAMES})

    assert _se24_names(entry) == {name: [] for name in _SE24_NAMES}
    assert entry.warnings == []


# An empty tab as SAP shows it: a table control filled with blank rows
_BLANK_ROWS: Rows = [{"Parametername": "", "Methode": "", "Kurztext": ""}] * 3


@pytest.mark.anyio
async def test_tabs_with_blank_rows_give_no_warning_no_wait_and_no_entries() -> None:
    screens: list[_Screen] = []
    fm = await _lookup_fm(opens_on="attributes", rows=dict.fromkeys(_SE37_ROWS, _BLANK_ROWS), screen_out=screens)
    cls = await _lookup_class(rows=dict.fromkeys(_SE24_NAMES, _BLANK_ROWS), screen_out=screens)

    assert _se37_names(fm) == {name: [] for name in _SE37_ROWS}
    assert _se24_names(cls) == {name: [] for name in _SE24_NAMES}
    assert (fm.warnings, cls.warnings) == ([], [])
    assert [screen.waits for screen in screens] == [2, 2]  # after F7 and for the header only


@pytest.mark.anyio
async def test_a_header_field_that_is_there_but_empty_gives_no_warning() -> None:
    fm = await _lookup_fm(opens_on="attributes", header_text="")
    cls = await _lookup_class(header_text="")

    assert (fm.description, fm.warnings) == ("", [])
    assert (cls.description, cls.warnings) == ("", [])


@pytest.mark.anyio
async def test_tabs_that_come_up_at_once_need_no_wait_but_for_the_header() -> None:
    screens: list[_Screen] = []
    await _lookup_fm(opens_on="attributes", screen_out=screens)
    await _lookup_class(screen_out=screens)

    assert [screen.waits for screen in screens] == [2, 2]  # after F7 and for the header, none for a tab with rows
    assert screens[0].clicks == ["attributes", *_SE37_ROWS]
    assert screens[1].clicks == ["methods", "attributes", "interfaces", "properties"]


@pytest.mark.anyio
async def test_se37_header_tab_in_front_is_read_without_its_label() -> None:
    """Its header fields are there: a warning would be wrong. In SE24 the header tab is read last, so never in front."""
    entry = await _lookup_fm(["attributes"], opens_on="attributes")

    assert (entry.description, entry.warnings) == ("Text", [])


# --- SAP opens the class on another tab than the methods tab (#1246) -----------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("opens_on", ["attributes", "interfaces"])
async def test_se24_methods_are_read_when_sap_opens_on_another_tab(opens_on: str) -> None:
    entry = await _lookup_class(opens_on=opens_on)

    assert _se24_names(entry) == _SE24_NAMES
    assert entry.warnings == []


@pytest.mark.anyio
@pytest.mark.parametrize("opens_on", ["attributes", "interfaces"])
async def test_se24_missing_methods_tab_is_warned_about_when_sap_opens_on_another_tab(opens_on: str) -> None:
    entry = await _lookup_class(["methods"], opens_on=opens_on)

    assert _se24_names(entry) == {**_SE24_NAMES, "methods": []}
    (warning,) = entry.warnings
    assert "did not come up: methods." in warning


@pytest.mark.anyio
async def test_se24_methods_tab_in_front_is_read_without_a_click() -> None:
    screens: list[_Screen] = []
    entry = await _lookup_class(opens_on="methods", screen_out=screens)

    assert _se24_names(entry) == _SE24_NAMES
    assert screens[0].clicks == ["attributes", "interfaces", "properties"]


@pytest.mark.parametrize("register", [register_se37_tools, register_se24_tools])
def test_the_tool_description_names_the_warning_for_a_tab(register: Any) -> None:
    mcp = FastMCP("test")
    register(mcp)
    (tool,) = asyncio.run(mcp.list_tools())
    assert "warnings" in (tool.description or "")
    assert "did not come up" in (tool.description or "")
    assert "false" in (tool.description or "")


def test_the_warnings_of_an_se24_entry_are_described() -> None:
    schema = SimpleNamespace(**SE24Entry.model_fields)
    assert schema.warnings.description == "What could not be read from the screen"
