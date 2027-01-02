"""Popup classification by button labels (#1213): yes/no buttons mark a confirmation when the texts say nothing."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from sapguimcp import lang
from sapguimcp.backend.desktop import DesktopBackend, _classify_popup
from sapguimcp.lang.de import DE
from sapguimcp.lang.schema import PopupSection
from sapguimcp.models.base import PopupType

_ES_ATTRIBUTES = ("Abandonar actualización atributos", "")
_ES_EDITOR = ("Finaliz.editor", "¿Grabar antes de finaliz.editor?")
_NEUTRAL = ("Dialog", "Choose")
"""Title and message without any type keyword."""


@pytest.fixture(params=[None, "XX", "DE", "EN"], ids=["no-session", "unsupported", "DE", "EN"])
def any_session(request: pytest.FixtureRequest) -> Any:
    """Every session state: the buttons are matched in every language, not only the logon language."""
    with lang.use(request.param):
        yield request.param


@pytest.mark.usefixtures("any_session")
@pytest.mark.parametrize(
    ("title", "message", "buttons"),
    [
        (*_ES_ATTRIBUTES, ["Sí", "No"]),  # read on an ES logon
        (*_ES_EDITOR, ["Sí", "No", "Cancelar"]),  # read on an ES logon
        (*_NEUTRAL, ["Yes", "No"]),
        (*_NEUTRAL, ["Yes", "No", "Cancel"]),
        (*_NEUTRAL, ["Ja", "Nein"]),
        (*_NEUTRAL, ["Ja", "Nein", "Abbrechen"]),
        (*_NEUTRAL, ["Sì", "No", "Interrompere"]),
        (*_NEUTRAL, ["No", "Yes"]),  # order does not matter
        (*_NEUTRAL, ["  Yes ", "No\xa0", "  Cancel  "]),  # blanks
        (*_NEUTRAL, ["&Yes", "&No"]),  # accelerator characters
        (*_NEUTRAL, ["YES", "no"]),
        (*_NEUTRAL, ["Yes", "No", "Cancel   (F12)"]),  # icon-only button: the label is its tooltip
        (*_NEUTRAL, ["Sí", "No", "Cancelar (Ctrl+F12)"]),
    ],
)
def test_yes_no_buttons_make_a_popup_without_keywords_a_confirmation(
    title: str, message: str, buttons: list[str]
) -> None:
    assert _classify_popup(title, message, buttons) == PopupType.CONFIRM


@pytest.mark.usefixtures("any_session")
@pytest.mark.parametrize(
    "buttons",
    [
        [],
        ["OK"],
        ["Continue"],
        ["Weiter"],
        ["Yes"],
        ["No"],
        ["Cancel"],
        ["Yes", "Cancel"],
        ["No", "Cancel"],
        ["Yes", "No", "OK"],  # a button that is neither yes, no nor cancel
        ["Yes, delete", "No"],  # whole label only
        ["Yes", "Not now"],
        ["Note", "Yes"],
        ["Yes (all)", "No"],  # only a function key hint is cut off
        ["Oui", "Non"],  # a language without a pack
    ],
)
def test_other_button_sets_leave_the_popup_unknown(buttons: list[str]) -> None:
    assert _classify_popup(*_NEUTRAL, buttons) == PopupType.UNKNOWN


@pytest.mark.usefixtures("any_session")
@pytest.mark.parametrize("popup", [_ES_ATTRIBUTES, _ES_EDITOR], ids=["attributes", "editor"])
def test_the_es_titles_are_no_longer_keywords(popup: tuple[str, str]) -> None:
    """The buttons classify these two popups; their titles were a workaround in ``type_confirm``."""
    assert _classify_popup(*popup) == PopupType.UNKNOWN


@pytest.mark.usefixtures("any_session")
@pytest.mark.parametrize(
    ("title", "message", "buttons", "expected"),
    [
        ("Error", "Indique un valor", ["Sí", "No"], PopupType.ERROR),
        ("Fehler", "Trotzdem sichern?", ["Ja", "Nein"], PopupType.ERROR),
        ("Error", "Save anyway?", ["Yes", "No", "Cancel"], PopupType.ERROR),
        ("Information", "", ["Yes", "No"], PopupType.INFO),
        ("Bestätigung", "", ["OK"], PopupType.CONFIRM),
    ],
)
def test_title_and_text_keywords_come_before_the_buttons(
    title: str, message: str, buttons: list[str], expected: PopupType
) -> None:
    assert _classify_popup(title, message, buttons) == expected


def test_a_pack_cannot_leave_out_the_button_labels() -> None:
    """Every pack field is required, so a pack without it fails at import, not silently at run time."""
    fields = {f.name: getattr(DE.popup, f.name) for f in dataclasses.fields(DE.popup) if f.name != "confirm_buttons"}
    with pytest.raises(TypeError, match="confirm_buttons"):
        PopupSection(**fields)


def _elem(type_as_number: int, text: str, tooltip: str = "", elem_id: str = "x") -> SimpleNamespace:
    return SimpleNamespace(type_as_number=type_as_number, text=text, tooltip=tooltip, id=elem_id, children=[])


@pytest.mark.anyio
async def test_check_popup_classifies_by_the_buttons_it_reads_and_presses_nothing() -> None:
    popup = MagicMock()
    popup.text = _ES_EDITOR[0]
    popup.dump_tree.return_value = [
        _elem(30, _ES_EDITOR[1]),
        _elem(40, " Sí "),
        _elem(40, "No"),
        _elem(40, "", tooltip="Cancelar (F12)"),  # icon-only button
    ]
    session = MagicMock()
    session.find_by_id.return_value = popup
    backend = DesktopBackend.__new__(DesktopBackend)

    async def run(fn):  # type: ignore[no-untyped-def]
        return fn()

    backend.com = MagicMock()
    backend.com.run = run
    backend.require_session = lambda: session  # type: ignore[method-assign]

    info = await backend.check_popup()

    assert info is not None
    assert info.popup_type == PopupType.CONFIRM
    assert [b.label for b in info.buttons] == ["Sí", "No", "Cancelar (F12)"]  # labels are reported as read
    # Reading a popup never answers it.
    popup.send_v_key.assert_not_called()
    popup.press.assert_not_called()
    popup.close.assert_not_called()
    session.find_by_id.assert_called_once_with("wnd[1]", raise_error=False)
