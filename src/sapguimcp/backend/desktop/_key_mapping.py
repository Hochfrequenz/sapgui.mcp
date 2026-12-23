"""Map key names to SAP GUI VKey numbers.

SAP GUI's SendVKey accepts a numeric VKey code (0 to 86). This module maps
human-readable key names (as used by the MCP protocol's press_key method)
to those numbers.

Note: These are SAP VKeys, NOT Windows virtual key codes. "Escape" maps
to VKey 12 (F12/Cancel in SAP), not the literal Escape key.
"""

from __future__ import annotations

from sapguimcp import lang
from sapguimcp.lang.schema import Key

# Standard SAP VKey table (from SAP GUI Scripting API, Table GUI_FKEY)
_VKEY_MAP: dict[str, int] = {
    "enter": 0,
    **{f"f{i}": i for i in range(1, 13)},
    **{f"shift+f{i}": 12 + i for i in range(1, 13)},
    **{f"ctrl+f{i}": 24 + i for i in range(1, 13)},
    **{f"ctrl+shift+f{i}": 36 + i for i in range(1, 13)},
    # 49 to 69 are not in the table
    **{
        key: vkey
        for vkey, key in enumerate(
            (
                *(f"ctrl+{char}" for char in ("e", "f", "/", "\\", "n", "o", "x", "c", "v", "z")),
                *("ctrl+pageup", "pageup", "pagedown", "ctrl+pagedown"),
                *("ctrl+g", "ctrl+r", "ctrl+p"),
            ),
            start=70,
        )
    },
    # SAP-conventional aliases (not literal OS keys — see module docstring)
    "escape": 12,  # F12 = Cancel in SAP
    "backspace": 3,  # F3 = Back in SAP
    "ctrl+s": 11,  # SAP Save = Ctrl+S → maps to VKey 11 (same as F11)
}


# Modifier order of the _VKEY_MAP entries
_MODIFIER_ORDER = tuple(modifier.value.lower() for modifier in (Key.CTRL, Key.SHIFT, Key.ALT))


# Other spellings of a key: "Control" outside SAP, "PgUp" and "PgDn" in SAP's documentation of the list status
_ALIASES = {"control": "ctrl", "pgup": "pageup", "page up": "pageup", "pgdn": "pagedown", "page down": "pagedown"}


def canonical_key_name(name: str) -> str:
    """The English name of a key name of any language pack (``Strg`` -> ``Ctrl``), else ``name`` stripped.

    Surrounding spaces are ignored and the comparison is case-insensitive.
    """
    stripped = name.strip()
    for key, text in lang.universal().keys.names.items():
        if text.equals(stripped):
            return key.value
    return stripped


def _normalize(key: str) -> str:
    """``key`` in the spelling of the ``_VKEY_MAP`` keys: lower case, English names, no spaces around ``+``."""
    parts = [canonical_key_name(part).lower() for part in key.split("+")]
    parts = [_ALIASES.get(part, part) for part in parts]
    *modifiers, last = parts
    if all(modifier in _MODIFIER_ORDER for modifier in modifiers):
        modifiers.sort(key=_MODIFIER_ORDER.index)
    return "+".join([*modifiers, last])


def key_to_vkey(key: str) -> int:
    """Convert a key name to a SAP VKey number.

    Args:
        key: Key name like "Enter", "F5", "Ctrl+F2", "Escape".
              Case-insensitive. The key names of every language pack ("Strg",
              "Umschalt", "Eingabe", ...), "Control", "PgUp" and "Page Down" work
              too, as do spaces around "+" and any order of the modifiers.

    Returns:
        The SAP VKey number.

    Raises:
        KeyError: If the key name is not recognized.
    """
    normalized = _normalize(key)
    if normalized not in _VKEY_MAP:
        raise KeyError(
            f"Unknown key '{key}'. Known keys: Enter, F1-F12, Shift+, Ctrl+ and Ctrl+Shift+F1-F12, Escape, "
            "PageUp, PageDown, Ctrl+PageUp, Ctrl+PageDown, Ctrl+ one of C E F G N O P R S V X Z / \\"
        )
    return _VKEY_MAP[normalized]
