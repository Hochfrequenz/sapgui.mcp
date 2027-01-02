"""``sap_get_shortcuts`` and ``sap_press_key`` fit together (#1225), and unknown keys say why (#1221).

German page key names: SAP Help, "Dialog Status for Lists" (de-DE), ``Bild hoch`` / ``Bild runter``.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import FastMCP

from sapguimcp import lang
from sapguimcp.backend.desktop import DesktopBackend
from sapguimcp.backend.desktop._key_mapping import key_to_vkey
from sapguimcp.lang.schema import Key
from sapguimcp.tools import sap_tools

_MODIFIERS = (Key.CTRL, Key.SHIFT, Key.ALT)


async def _get_shortcuts(titles: list[str]) -> Any:
    """The result of the ``sap_get_shortcuts`` tool for buttons with these tooltips."""
    mcp = FastMCP("test")
    sap_tools.register_sap_tools(mcp)
    tool = await mcp.get_tool("sap_get_shortcuts")
    assert tool is not None
    with (
        patch.object(sap_tools, "get_backend", new=AsyncMock()),
        patch.object(sap_tools, "_get_shortcut_titles_desktop", new=AsyncMock(return_value=titles)),
    ):
        result: Any = await tool.fn()  # type: ignore[attr-defined]
    assert result.success
    return result


async def _shortcuts(titles: list[str]) -> dict[str, str]:
    """The pressable shortcuts for buttons with these tooltips: action to shortcut."""
    return {info.action: info.shortcut for info in (await _get_shortcuts(titles)).shortcuts}


def _every_shortcut_of_every_pack() -> list[str]:
    names = lang.universal().keys.names
    modifiers = [variant for key in _MODIFIERS for variant in names[key].variants]
    keys = [variant for key, text in names.items() if key not in _MODIFIERS for variant in text.variants]
    keys += ["F1", "F12", "S", "F", "Q", "Einfg", "Pos1", "Tab"]
    combined = [f"{modifier}+{key}" for modifier in modifiers for key in keys]
    combined += [f"{modifiers[0]}+{modifier}+{key}" for modifier in modifiers for key in keys]
    return keys + combined


@pytest.mark.anyio
async def test_every_returned_shortcut_can_be_pressed() -> None:
    titles = [f"Aktion {number} ({shortcut})" for number, shortcut in enumerate(_every_shortcut_of_every_pack())]
    returned = await _shortcuts(titles)
    for shortcut in returned.values():
        key_to_vkey(shortcut)
    assert {"Enter", "Escape", "PageUp", "PageDown", "Ctrl+PageUp", "Ctrl+PageDown", "Ctrl+F"} <= set(returned.values())


@pytest.mark.parametrize(
    ("title", "shortcut"),
    [
        ("Weiter (PageDown)", "PageDown"),
        ("Weiter (Page Down)", "PageDown"),
        ("Weiter (PgDn)", "PageDown"),
        ("Zurueck (PgUp)", "PageUp"),
        ("Zurueck (Bild hoch)", "PageUp"),
        ("Weiter (Bild runter)", "PageDown"),
        ("Erste Seite (Strg+Bild hoch)", "Ctrl+PageUp"),
        ("Letzte Seite (Strg+Bild runter)", "Ctrl+PageDown"),
    ],
)
@pytest.mark.anyio
async def test_page_keys_are_returned_with_english_names(title: str, shortcut: str) -> None:
    assert list((await _shortcuts([title])).values()) == [shortcut]
    assert key_to_vkey(title[title.index("(") + 1 : -1]) == key_to_vkey(shortcut)


@pytest.mark.anyio
async def test_shortcuts_without_a_key_code_are_left_out() -> None:
    assert await _shortcuts(["Loeschen (Entf)", "Menue (Alt+F10)", "Ende (Strg+Ende)", "Sichern (Strg+S)"]) == {
        "Sichern": "Ctrl+S"
    }


@pytest.mark.anyio
async def test_shortcuts_without_a_key_code_are_named_as_sap_shows_them() -> None:
    result = await _get_shortcuts(
        [
            "Loeschen (Entf)",
            "Loeschen (Entf)",
            "Menue (Alt+F10)",
            "Vor (Strg+Bild auf)",
            "Avanti (Ctrl+PagGiù)",
            "Adelante (Ctrl+AvPág)",
            "Sichern (Strg+S)",
        ]
    )
    assert [(info.action, info.shortcut) for info in result.not_sendable] == [
        ("Loeschen", "Entf"),
        ("Menue", "Alt+F10"),
        ("Vor", "Strg+Bild auf"),
        ("Avanti", "Ctrl+PagGiù"),
        ("Adelante", "Ctrl+AvPág"),
    ]
    assert [info.shortcut for info in result.shortcuts] == ["Ctrl+S"]


@pytest.mark.anyio
async def test_bracket_text_that_is_no_shortcut_is_listed_nowhere() -> None:
    result = await _get_shortcuts(
        [
            "Created (2024-01-01)",
            "Liste (5)",
            "Auswahl (nur Alt)",
            "Zeile (Alt: 5)",
            "Status (Alt/Neu)",
            "Modus (Alt)",
            "Summe (Netto+Steuer)",
        ]
    )
    assert not result.shortcuts
    assert not result.not_sendable


@pytest.mark.anyio
async def test_the_tool_description_explains_not_sendable() -> None:
    """``description=`` replaces the docstring, so only this text reaches the MCP caller."""
    mcp = FastMCP("test")
    sap_tools.register_sap_tools(mcp)
    tool = await mcp.get_tool("sap_get_shortcuts")
    assert tool is not None
    assert tool.description is not None
    assert "`not_sendable`" in tool.description
    assert "sap_press_key cannot send" in tool.description


@pytest.mark.anyio
async def test_press_key_answers_an_unknown_key_with_the_known_keys() -> None:
    mcp = FastMCP("test")
    sap_tools.register_sap_tools(mcp)
    tool = await mcp.get_tool("sap_press_key")
    assert tool is not None
    backend = DesktopBackend.__new__(DesktopBackend)
    backend._session = MagicMock()  # pylint: disable=protected-access
    with patch.object(sap_tools, "get_backend", new=AsyncMock(return_value=backend)):
        result: Any = await tool.fn(key="Ctrl+Q")  # type: ignore[attr-defined]
    assert result.success is False
    assert result.key == "Ctrl+Q"
    assert result.error.startswith("Unknown key 'Ctrl+Q'. Known keys: Enter, F1-F12")


@pytest.mark.parametrize(
    ("title", "shortcut"),
    [
        ("Sichern (Strg-S)", "Ctrl+S"),
        ("Suchen (Strg - F)", "Ctrl+F"),
        ("Zurueck (Umschalt-F3)", "Shift+F3"),
        ("Drucken (Strg-Umschalt-F1)", "Ctrl+Shift+F1"),
        ("Weiter (Strg-Bild runter)", "Ctrl+PageDown"),
    ],
)
@pytest.mark.anyio
async def test_hyphen_spellings_are_resolved(title: str, shortcut: str) -> None:
    """(#1236)."""
    assert list((await _shortcuts([title])).values()) == [shortcut]


@pytest.mark.anyio
async def test_hyphen_spellings_without_a_key_code_are_named_as_sap_shows_them() -> None:
    titles = ["Menue (Alt-F10)", "Ende (Strg-Ende)", "Loeschen (Umschalt-Entf)", "Anders (Alt-X)"]

    result = await _get_shortcuts(titles)

    assert not result.shortcuts
    assert [info.shortcut for info in result.not_sendable] == ["Alt-F10", "Strg-Ende", "Umschalt-Entf", "Alt-X"]


@pytest.mark.anyio
async def test_hyphenated_words_are_no_shortcuts() -> None:
    """``alt`` is German for old and ``shift`` is a word too: these only mention them."""
    titles = ["Vergleich (Alt-Neu)", "Plan (Shift-Plan)", "Summe (Netto-Steuer)", "Stand (2024-01-01)"]

    result = await _get_shortcuts(titles)

    assert not result.shortcuts
    assert not result.not_sendable


@pytest.mark.anyio
async def test_the_tool_description_says_which_bracket_text_is_left_out() -> None:
    mcp = FastMCP("test")
    sap_tools.register_sap_tools(mcp)
    tool = await mcp.get_tool("sap_get_shortcuts")
    assert tool is not None
    assert tool.description is not None
    assert "left out" in tool.description
