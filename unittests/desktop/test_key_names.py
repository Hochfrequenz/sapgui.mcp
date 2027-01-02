"""``sap_press_key`` accepts the key names of every language pack (#1181).

Behaviour taken over from Hochfrequenz/sapwebgui.mcp#86.
"""

import asyncio
import re

import pytest
from fastmcp import FastMCP

from sapguimcp import lang
from sapguimcp.backend.desktop._key_mapping import key_to_vkey
from sapguimcp.tools.sap_tools import register_sap_tools


@pytest.mark.parametrize(
    ("given", "vkey"),
    [
        ("Strg+S", 11),
        ("STRG+s", 11),
        ("Control+S", 11),
        ("control+s", 11),
        ("Ctrl + S", 11),
        (" Strg + S ", 11),
        ("Eingabe", 0),
        ("Intro", 0),
        ("Invio", 0),
        ("Esc", 12),
        ("Umschalt+F1", 13),
        ("Umsch+F3", 15),
        ("MAYÚS+F3", 15),
        ("Maiusc+F3", 15),
        ("Strg+F2", 26),
        ("Strg+Umschalt+F3", 39),
        ("Control + Shift + F3", 39),
        ("Umschalt+Strg+F3", 39),
    ],
)
def test_localized_and_spaced_names(given: str, vkey: int) -> None:
    assert key_to_vkey(given) == vkey


@pytest.mark.parametrize("number", range(1, 13))
@pytest.mark.parametrize(
    "spelling",
    ["Ctrl+Shift+F{}", "Shift+Ctrl+F{}", "control+shift+f{}", "Strg+Umschalt+F{}", "Umsch + Strg + F{}"],
)
def test_ctrl_shift_function_keys(spelling: str, number: int) -> None:
    """VKeys 37 to 48, table GUI_FKEY of the SAP GUI Scripting API (#1220); 13 to 24 are Shift+F1 to F12."""
    assert key_to_vkey(spelling.format(number)) == 36 + number


def test_every_key_name_of_every_pack_means_the_same_key_as_its_english_name() -> None:
    """No name may mean different keys in two packs; ``Delete`` has no VKey in any language."""
    seen: dict[str, str] = {}
    for key, text in lang.universal().keys.names.items():
        for variant in text.variants:
            assert seen.setdefault(variant.lower(), key.value) == key.value
            for template in ("{}", "{}+F3", "{} + S"):
                try:
                    expected = key_to_vkey(template.format(key.value))
                except KeyError:
                    with pytest.raises(KeyError):
                        key_to_vkey(template.format(variant))
                else:
                    assert key_to_vkey(template.format(variant.upper())) == expected


@pytest.mark.parametrize("given", ["Entf", "Strg+Q", "Strgg+S", "Strg+", "++", "", "Strg S", "Ctrl+Ctrl+S"])
def test_unknown_names_raise_with_the_input_and_the_known_keys(given: str) -> None:
    with pytest.raises(KeyError, match=re.escape(f"Unknown key '{given}'. Known keys: Enter")):
        key_to_vkey(given)


def test_every_key_the_tool_description_lists_is_accepted() -> None:
    mcp = FastMCP("test")
    register_sap_tools(mcp)
    tool = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "sap_press_key")
    register = tool.fn.__doc__ or ""  # type: ignore[attr-defined]
    listed = re.findall(r'^\s*- "([^"]+)" -', register, flags=re.MULTILINE)
    listed += re.findall(r'", "([^"]+)" - ', register)  # a second key on the same line
    assert "Ctrl+S" in listed
    for key in listed:
        key_to_vkey(key)
    assert "Strg+" in tool.parameters["properties"]["key"]["description"]
