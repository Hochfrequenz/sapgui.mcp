"""VKeys 70 to 86, and every key the bundled skills and docs name for ``sap_press_key`` (#1223).

Numbers from table GUI_FKEY of the SAP GUI Scripting API.
"""

import re
from pathlib import Path

import pytest

from sapguimcp.backend.desktop._key_mapping import key_to_vkey

_GUI_FKEY_70_TO_86 = [
    "Ctrl+E",
    "Ctrl+F",
    "Ctrl+/",
    "Ctrl+\\",
    "Ctrl+N",
    "Ctrl+O",
    "Ctrl+X",
    "Ctrl+C",
    "Ctrl+V",
    "Ctrl+Z",
    "Ctrl+PageUp",
    "PageUp",
    "PageDown",
    "Ctrl+PageDown",
    "Ctrl+G",
    "Ctrl+R",
    "Ctrl+P",
]


@pytest.mark.parametrize(("vkey", "key"), list(enumerate(_GUI_FKEY_70_TO_86, start=70)))
def test_keys_of_the_table(vkey: int, key: str) -> None:
    assert key_to_vkey(key) == vkey
    assert key_to_vkey(key.lower().replace("ctrl+", "Strg + ")) == vkey
    assert key_to_vkey(key.upper().replace("CTRL+", "Control+")) == vkey


@pytest.mark.parametrize(
    ("given", "vkey"),
    [("PgUp", 81), ("PgDn", 82), ("Page Up", 81), ("page down", 82), ("Strg+PgUp", 80), ("Ctrl + Page Down", 83)],
)
def test_other_spellings_of_the_page_keys(given: str, vkey: int) -> None:
    assert key_to_vkey(given) == vkey


@pytest.mark.parametrize("given", ["Shift+PageDown", "Ctrl+Shift+F", "F", "Ctrl+Q", "Pa ge Up", "Alt+F"])
def test_combinations_outside_the_table_stay_unknown(given: str) -> None:
    with pytest.raises(KeyError):
        key_to_vkey(given)


_ROOT = Path(__file__).parents[2]
# Plans and specs under docs/ are history, not instructions, and are left out
_DOCUMENTS = sorted(
    {
        *_ROOT.glob("*.md"),
        *_ROOT.glob(".claude/skills/**/*.md"),
        *_ROOT.glob("src/sapguimcp/**/*.md"),
        *_ROOT.glob("docs/*.md"),
        *_ROOT.glob("docs/design/*.md"),
    }
)
_NAMED_KEYS = (
    # sap_press_key("F8"), sap_press_key(key="F8")
    re.compile(r"""(?:sap_press_key|press_key)\((?:key=)?["']([^"']+)["']"""),
    # a modifier combination anywhere in the text
    re.compile(r"(?<![\w+])((?:(?:Ctrl|Control|Strg|Shift|Umschalt|Alt)\+)+(?:Page ?(?:Up|Down)|\w+|[/\\]))"),
    # the first column of a table of shortcuts
    re.compile(r"^\| *(F\d{1,2}|Enter|Escape|Page ?Up|Page ?Down) *\|", re.MULTILINE),
)


# Keys a person is told to press in SAP GUI itself, not through sap_press_key
_PRESSED_BY_HAND = {("Alt+F12", "README.md")}  # opens the client options, to enable scripting


def _named_keys() -> dict[str, str]:
    """Every key named in the documents, with one document that names it."""
    named: dict[str, str] = {}
    for document in _DOCUMENTS:
        text = document.read_text(encoding="utf-8")
        for pattern in _NAMED_KEYS:
            for key in pattern.findall(text):
                name = document.relative_to(_ROOT).as_posix()
                if (key, name) not in _PRESSED_BY_HAND:
                    named.setdefault(key, name)
    return named


def test_every_documented_key_is_known() -> None:
    named = _named_keys()
    assert {"Ctrl+F", "Ctrl+S", "Control+S", "F8", "Enter"} <= set(named), "the collector finds nothing"
    unknown = []
    for key, document in named.items():
        try:
            key_to_vkey(key)
        except KeyError:
            unknown.append(f"{key} ({document})")
    assert not unknown
