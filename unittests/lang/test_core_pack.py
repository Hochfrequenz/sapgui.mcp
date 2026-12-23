"""Core packs: log on in a language that has only the ``universal()`` sections (#1081).

A core-only session gets popup classification, activation checks and key names in its own language;
the transaction tools fail early with ``UnsupportedLanguageError``. Every language's ``universal()``
keywords also apply to EN and DE sessions, so the collision guard checks them against EN/DE texts.
"""

import dataclasses
from collections.abc import Callable, Iterator
from types import MappingProxyType
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from sapguimcp import lang
from sapguimcp.backend.desktop import _classify_popup, _confirms_activation
from sapguimcp.lang import CorePack, UnsupportedLanguageError, _register_for_tests
from sapguimcp.lang.de import DE
from sapguimcp.lang.en import EN
from sapguimcp.lang.schema import Key, Leaf, PackLike, UniversalView, iter_leaves, merge, resolve
from sapguimcp.lang.text import RegexText, Text
from sapguimcp.models.base import PopupType
from sapguimcp.session_language import set_session_language
from sapguimcp.tools.sap_tools import parse_shortcut_from_title
from sapguimcp.tools.se16_tools import register_se16_tools
from unittests.lang.synthetic_pack import CORE_CODE, core_pack, core_word

FULL = lang.supported_languages()  # snapshots of the real packs; a new full or core pack must not break these tests
LOGON = lang.logon_languages()
YY = core_pack()


@pytest.fixture
def yy() -> Iterator[CorePack]:
    with _register_for_tests(YY) as pack:
        yield pack


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("yy")
def test_a_core_language_is_a_logon_language_but_not_a_full_one() -> None:
    assert lang.logon_languages() == (*LOGON, CORE_CODE)
    assert lang.supported_languages() == FULL
    with pytest.raises(UnsupportedLanguageError):
        lang.pack_for(CORE_CODE)


@pytest.mark.usefixtures("yy")
@pytest.mark.parametrize(
    ("code", "level"), [("DE", "full"), ("en", "full"), (CORE_CODE, "core"), ("QQ", "none"), (None, "none")]
)
def test_language_support(code: str | None, level: str) -> None:
    assert lang.language_support(code) == level


def test_a_core_pack_is_provisional_while_it_has_pending_fields_and_core_without() -> None:
    provisional = dataclasses.replace(YY, pending=frozenset({"popup.type_info"}))
    with _register_for_tests(provisional):
        assert lang.language_support(CORE_CODE) == "provisional"
    with _register_for_tests(dataclasses.replace(provisional, pending=frozenset())):
        assert lang.language_support(CORE_CODE) == "core"


def test_registration_is_scoped_to_the_block() -> None:
    ctrl = lang.universal().keys.names[Key.CTRL].variants
    with _register_for_tests(YY):
        assert lang.language_support(CORE_CODE) == "core"
    assert lang.logon_languages() == LOGON
    assert lang.language_support(CORE_CODE) == "none"
    assert lang.universal().keys.names[Key.CTRL].variants == ctrl


def test_registration_refuses_a_code_that_has_a_full_pack() -> None:
    with pytest.raises(ValueError, match="already registered"), _register_for_tests(dataclasses.replace(YY, code="DE")):
        pass


@pytest.mark.usefixtures("yy")
def test_current_explains_that_the_language_has_only_a_core_pack() -> None:
    with (
        lang.use(CORE_CODE),
        pytest.raises(
            UnsupportedLanguageError, match=rf"SE24 lookup needs a full language pack for {CORE_CODE}, .* core pack"
        ) as excinfo,
    ):
        lang.current("SE24 lookup")
    assert excinfo.value.supported == FULL


def test_a_core_pack_is_not_a_language_pack() -> None:
    assert isinstance(YY, UniversalView)
    assert not isinstance(YY, lang.LanguagePack)


# ---------------------------------------------------------------------------
# Provisional packs: unverified EN placeholders are listed, never silent
# ---------------------------------------------------------------------------


def _normalized(leaf: Leaf) -> tuple[type, frozenset[str]]:
    """A leaf's kind and variants ignoring order and the ``fold``/``word`` flags, and case for ``Text``.

    Regex patterns and templates keep their case: ``\\S`` and ``\\s`` mean opposite things, and a
    placeholder name is case-sensitive. Limit: an extra variant still makes a leaf differ from EN, so a
    copy padded with one more word is not caught.
    """
    if isinstance(leaf, RegexText):
        return type(leaf), frozenset(leaf.patterns)
    if isinstance(leaf, Text):
        return type(leaf), frozenset(value.casefold() for value in leaf.variants)
    return type(leaf), frozenset(leaf.variants)  # Template


def _equals_en(leaf: Leaf, reference: Leaf) -> bool:
    return _normalized(leaf) == _normalized(reference)


def _check_provisional_lists(pack: CorePack) -> None:
    """Listed paths are real and disjoint; no EN copy is unlisted; ``same_as_en`` is exactly EN.

    ``pending`` may also hold guessed (non-EN) values: it means "not verified on a live logon yet".
    """
    paths = {path for path, _ in iter_leaves(pack)}
    listed = pack.pending | pack.same_as_en
    assert listed <= paths, f"unknown paths: {sorted(listed - paths)}"
    assert not pack.pending & pack.same_as_en, f"in both lists: {sorted(pack.pending & pack.same_as_en)}"
    reference = lang.pack_for("EN")
    equal = {path for path, leaf in iter_leaves(pack) if _equals_en(leaf, resolve(reference, path))}
    assert equal <= listed, f"equal to EN but unlisted: {sorted(equal - listed)}"
    assert pack.same_as_en <= equal, f"in same_as_en but no longer equal to EN: {sorted(pack.same_as_en - equal)}"


def _with_en_values(pack: CorePack, paths: frozenset[str], **lists: frozenset[str]) -> CorePack:
    """``pack`` with the EN value at every path in ``paths``."""
    reference = lang.pack_for("EN")
    sections: dict[str, object] = {}
    for section_name in (field.name for field in dataclasses.fields(UniversalView)):
        section = getattr(pack, section_name)
        values: dict[str, object] = {}
        for field in dataclasses.fields(section):
            value = getattr(section, field.name)
            prefix = f"{section_name}.{field.name}"
            if isinstance(value, dict | MappingProxyType):
                values[field.name] = MappingProxyType(
                    {
                        key: resolve(reference, f"{prefix}[{key}]") if f"{prefix}[{key}]" in paths else v
                        for key, v in value.items()
                    }
                )
            else:
                values[field.name] = resolve(reference, prefix) if prefix in paths else value
        sections[section_name] = type(section)(**values)
    return dataclasses.replace(pack, **sections, **lists)


_PENDING = frozenset({"popup.type_info", "keys.names[Enter]"})
_SAME = frozenset({"popup.type_error", "keys.names[Ctrl]"})


def _provisional() -> CorePack:
    return _with_en_values(YY, _PENDING | _SAME, pending=_PENDING, same_as_en=_SAME)


@pytest.mark.parametrize("code", list(lang._CORE_PACKS))  # pylint: disable=protected-access
def test_every_registered_core_pack_lists_its_unverified_and_en_equal_fields(code: str) -> None:
    _check_provisional_lists(lang._CORE_PACKS[code])  # pylint: disable=protected-access


def test_the_check_passes_for_a_fully_translated_and_for_a_provisional_core_pack() -> None:
    _check_provisional_lists(YY)
    _check_provisional_lists(_provisional())


def test_the_check_rejects_a_path_that_is_not_a_field() -> None:
    with pytest.raises(AssertionError, match="unknown paths"):
        _check_provisional_lists(dataclasses.replace(_provisional(), pending=_PENDING | {"popup.type_typo"}))


def test_the_check_rejects_a_path_in_both_lists() -> None:
    with pytest.raises(AssertionError, match="in both lists"):
        _check_provisional_lists(dataclasses.replace(_provisional(), same_as_en=_SAME | {"popup.type_info"}))


def test_the_check_rejects_an_en_value_that_is_not_listed() -> None:
    with pytest.raises(AssertionError, match="equal to EN but unlisted"):
        _check_provisional_lists(dataclasses.replace(_provisional(), pending=frozenset({"popup.type_info"})))


def test_the_check_rejects_a_same_as_en_entry_that_no_longer_equals_en() -> None:
    with pytest.raises(AssertionError, match="same_as_en but no longer equal to EN"):
        _check_provisional_lists(dataclasses.replace(_provisional(), same_as_en=_SAME | {"popup.type_confirm"}))


def test_the_check_accepts_a_guessed_non_en_value_in_pending() -> None:
    guessed = dataclasses.replace(_provisional(), pending=_PENDING | {"popup.type_confirm"})
    assert "popup.type_confirm" not in {p for p, leaf in iter_leaves(guessed) if leaf == resolve(EN, p)}
    _check_provisional_lists(guessed)


def _en_leaf_with(path: str, **changes: object) -> CorePack:
    """The provisional pack with the EN leaf at ``path`` changed (variants given as a tuple)."""
    pack = _provisional()
    section_name, field_name = path.split(".")
    section = getattr(pack, section_name)
    leaf = dataclasses.replace(getattr(section, field_name), **changes)
    return dataclasses.replace(pack, **{section_name: dataclasses.replace(section, **{field_name: leaf})})


@pytest.mark.parametrize(
    "disguise",
    [
        lambda en: {"variants": tuple(v.upper() for v in en.variants)},
        lambda en: {"fold": not en.fold, "word": not en.word},
    ],
    ids=["other case", "flipped flags"],
)
def test_a_disguised_en_copy_still_counts_as_en_and_must_be_listed(
    disguise: Callable[[Text], dict[str, object]],
) -> None:
    path = "popup.type_info"
    en_leaf = resolve(EN, path)
    assert isinstance(en_leaf, Text)
    changed = disguise(en_leaf)
    disguised = _en_leaf_with(path, **changed)
    with pytest.raises(AssertionError, match="equal to EN but unlisted"):
        _check_provisional_lists(dataclasses.replace(disguised, pending=frozenset(), same_as_en=_SAME))
    _check_provisional_lists(disguised)  # listed in pending, it passes


def test_the_en_comparison_covers_regex_text_and_ignores_an_extra_variant_only_by_design() -> None:
    assert _equals_en(RegexText(("b", "a"), fold=False), RegexText(("a", "b")))
    assert not _equals_en(RegexText((r"a\S",)), RegexText((r"a\s",)))  # regex case is meaning
    assert _equals_en(Text(("Esc", "Escape")), Text(("escape", "esc"), word=True))  # order, case, flags
    assert not _equals_en(RegexText(("a",)), Text(("a",)))
    assert not _equals_en(Text(("a", "extra")), Text(("a",)))  # the documented limit


def test_the_provisional_lists_do_not_disturb_the_walkers() -> None:
    assert dict(iter_leaves(_provisional())).keys() == dict(iter_leaves(YY)).keys()
    with _register_for_tests(_provisional()):
        assert (
            lang.universal().keys.names[Key.CTRL].variants[-1] == lang.pack_for("EN").keys.names[Key.CTRL].variants[-1]
        )


# ---------------------------------------------------------------------------
# The language-independent core works in the core language
# ---------------------------------------------------------------------------


def test_universal_holds_the_core_language_after_the_other_ones() -> None:
    ctrl = lang.universal().keys.names[Key.CTRL].variants
    with _register_for_tests(YY):
        assert lang.universal().keys.names[Key.CTRL].variants == (*ctrl, core_word("Ctrl"))


@pytest.mark.usefixtures("yy")
@pytest.mark.parametrize("session", [CORE_CODE, "DE", None])
def test_popups_activation_and_key_names_of_the_core_language(session: str | None) -> None:
    with lang.use(session):
        assert _classify_popup(core_word("Error"), "") == PopupType.ERROR
        assert _classify_popup(core_word("Information"), "") == PopupType.INFO
        assert _classify_popup(core_word("Confirm"), "") == PopupType.CONFIRM
        assert _confirms_activation(f"Object {core_word('activated')}")
        assert not _confirms_activation(f"Object {core_word('could not')} {core_word('activated')}")
        info = parse_shortcut_from_title(f"X ({core_word('Ctrl')}+S)")
    assert info is not None
    assert info.shortcut == "Ctrl+S"


# ---------------------------------------------------------------------------
# A transaction tool fails early and clearly, as an MCP error (not an empty result)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.usefixtures("yy")
async def test_a_transaction_tool_in_a_core_language_fails_with_a_clear_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = AsyncMock()

    async def get_backend(**_kwargs: object) -> AsyncMock:
        set_session_language(CORE_CODE)  # what BackendManager does for a session logged on in YY
        return backend

    monkeypatch.setattr("sapguimcp.tools.se16_tools.get_backend", get_backend)
    server = FastMCP("t")
    register_se16_tools(server)
    async with Client(server) as client:
        with pytest.raises(ToolError, match=rf"sap_se16_query needs a full language pack for {CORE_CODE}"):
            await client.call_tool("sap_se16_query", {"table": "T000"})
    assert not backend.mock_calls  # failed before touching SAP


# ---------------------------------------------------------------------------
# Collision guard: another language's texts must not match EN/DE texts that EN/DE do not match
# ---------------------------------------------------------------------------

_EN_DE_TEXTS = (
    # popup titles and texts
    "Fehler",
    "Error",
    "Hinweis",
    "Information",
    "Bestätigung",
    "Sichern bestätigen",
    "Confirm",
    "Daten sichern? Ja",
    "Inaktive Objekte",
    "Inactive Objects",
    "ABAP-Laufzeitfehler",
    "ABAP Runtime Errors",
    "Abweichende Original- und Anmeldesprache",
    "Originalsprache und Anmeldesprache",
    "Different original and logon languages",
    "Requests",
    "Objekttyp CL_X ist nicht vorhanden",
    # abapGit messages
    "Transport required: provide P_TRKORR",
    "Branch restore failed: was refs/heads/main; Transport required",
    # status-bar messages
    "Objekt wurde aktiviert",
    "Object activated",
    "Objekt konnte nicht aktiviert werden",
    "Object could not be activated",
    "Programm ZFOO gesichert",
    "Daten gesichert",
    "Document saved",
    "Object is locked by another user",
    # window titles and key names
    "SAP Easy Access",
    "Sichern (Strg+S)",
    "Save (Ctrl+S)",
    "Beenden (Umschalt+F3)",
    "Weiter (Eingabe)",
    "Löschen (Entf)",
)
"""EN/DE screen texts from the popup, status and shortcut tests."""

_EN_DE_BUTTONS = ("Yes", "No", "Cancel", "Ja", "Nein", "Abbrechen", "OK", "Continue", "Weiter")
"""EN/DE popup button labels."""

_UNIVERSAL = {field.name for field in dataclasses.fields(UniversalView)}
_OWN = dict(iter_leaves(merge([DE, EN])))


def _universal_leaves(pack: PackLike) -> dict[str, Leaf]:
    """Every text of the ``universal()`` sections, so a new field there is guarded without an edit."""
    return {path: leaf for path, leaf in iter_leaves(pack) if path.split(".")[0] in _UNIVERSAL}


def _matches(leaf: Leaf, text: str) -> bool:
    """Wider than any call site: a substring in any case (the desktop lower-cases titles itself)."""
    if isinstance(leaf, RegexText):
        return bool(leaf.pattern.search(text) or leaf.pattern.search(text.lower()))
    return any(variant.lower() in text.lower() for variant in leaf.variants)


def _is_label(leaf: Leaf, label: str) -> bool:
    """A button label is compared with the whole label (#1213), never searched in a text."""
    assert isinstance(leaf, Text)
    return leaf.equals(label)


def _new_matches(leaves: dict[str, Leaf]) -> list[str]:
    """Texts a field matches although the EN and DE values of the same field do not.

    The button labels are checked against EN/DE button labels, every other field against EN/DE texts.
    """
    found: list[str] = []
    for path, leaf in leaves.items():
        is_button = path.startswith("popup.confirm_buttons[")
        matches = _is_label if is_button else _matches
        found += [
            f"{path} matches {text!r}"
            for text in (_EN_DE_BUTTONS if is_button else _EN_DE_TEXTS)
            if matches(leaf, text) and not matches(_OWN[path], text)
        ]
    return found


@pytest.mark.parametrize("code", [code for code in LOGON if code not in ("DE", "EN")])
def test_no_registered_language_changes_how_en_de_texts_are_read(code: str) -> None:
    """Every shipped full or core pack besides DE and EN."""
    pack = lang._CORE_PACKS.get(code) or lang.pack_for(code)  # pylint: disable=protected-access
    assert _new_matches(_universal_leaves(pack)) == []


def test_the_test_core_pack_changes_no_en_de_reading() -> None:
    assert _new_matches(_universal_leaves(YY)) == []


def test_the_guard_covers_every_universal_field() -> None:
    assert {path.split("[")[0] for path in _universal_leaves(YY)} >= {
        "popup.type_error",
        "popup.inactive_objects",
        "popup.original_language_hint",
        "popup.abapgit_transport_required",
        "popup.confirm_buttons",
        "status_type.activation_denied",
        "session_pages.debugger_window",
        "keys.names",
    }


@pytest.mark.parametrize(
    ("path", "leaf", "text"),
    [
        ("popup.type_error", Text(("Objekt",)), "Objekttyp CL_X ist nicht vorhanden"),
        ("popup.inactive_objects", Text(("Daten",), fold=False), "Daten gesichert"),
        ("popup.original_language_hint", RegexText(("gesichert",)), "Daten gesichert"),
        ("popup.abapgit_no_task", Text(("required",)), "Transport required: provide P_TRKORR"),
        ("keys.names[Ctrl]", Text(("Weiter",), word=True), "Weiter (Eingabe)"),
        ("popup.confirm_buttons[Yes]", Text(("OK",)), "OK"),  # would make every OK/Cancel popup a confirmation
        ("popup.confirm_buttons[No]", Text(("Cancel",)), "Cancel"),
    ],
)
def test_a_colliding_word_fails_the_guard(path: str, leaf: Leaf, text: str) -> None:
    """A word of the new language that also occurs in EN or DE text would change how that text is read."""
    assert f"{path} matches {text!r}" in _new_matches({**_universal_leaves(YY), path: leaf})


def test_a_button_label_only_collides_as_a_whole_label() -> None:
    """A short label such as ``No`` is part of "Note" and "could not"; it matches only a button reading exactly it."""
    assert _new_matches({"popup.confirm_buttons[Yes]": Text(("Non",))}) == []
    assert _new_matches({"popup.confirm_buttons[No]": Text(("No",))}) == []  # EN's own label
