"""Spanish core language pack (SAP logon language ES, #1081).

PROVISIONAL. Verified on an ES logon and live in every session through ``lang.universal()``: the
"Error" popup title, the confirmation texts ("Sí" / "No" and the two confirmation popup titles
"Abandonar actualización atributos" and "Finaliz.editor"), the inactive-objects popup title, the
debugger window title, the "maintain in original language" button, the activation success text
("activado"), and the key names Ctrl, Alt, Escape and Mayús (Shift). Every other field is still the
EN value, marked ``TODO(es-core)``: ``type_info``, ``original_language_hint``, the abapGit texts, the
Enter and Delete key names, and the failing-activation fragments. Read each one from the SAP GUI screen
with an ES logon (see ``ADDING_A_LANGUAGE.md``, core pack, step 3) and replace it.
"""

from sapguimcp.lang.schema import (
    CorePack,
    Key,
    KeysSection,
    PopupSection,
    SessionPagesSection,
    StatusTypeSection,
    canonical,
)
from sapguimcp.lang.text import RegexText, Text

ES = CorePack(
    code="ES",
    # Verified on an ES logon and equal to EN on purpose: the "Error" title and the Ctrl, Alt and Escape key names.
    same_as_en=frozenset({"popup.type_error", "keys.names[Alt]", "keys.names[Ctrl]", "keys.names[Escape]"}),
    # Not read on an ES logon yet (EN placeholder or guess). While any remain, ES is reported as "provisional".
    # activation_denied is a guess from message texts and must stay here until a failed activation is read.
    pending=frozenset(
        {
            "popup.type_info",
            "popup.original_language_hint",
            "popup.abapgit_error_keywords",
            "popup.abapgit_button_labels",
            "popup.abapgit_inactive_objects",
            "popup.abapgit_transport_required",
            "popup.abapgit_no_task",
            "status_type.activation_denied",
            "keys.names[Enter]",
            "keys.names[Delete]",
        }
    ),
    popup=PopupSection(
        # Verified on an ES logon: the title of the "Indique un valor" popup is "Error".
        type_error=Text(("Error",)),
        # TODO(es-core): no ES information popup seen yet; still the EN value.
        type_info=Text(("Information",)),
        # Verified on an ES logon: the "Abandonar actualización atributos" popup has the buttons "Sí" / "No",
        # and "Finaliz.editor" ("¿Grabar antes de finaliz.editor?") has "Sí" / "No" / "Cancelar".
        # The two titles are listed because the classifier never sees the button labels.
        type_confirm=Text(("Sí", "No", "Abandonar actualización atributos", "Finaliz.editor"), word=True),
        # Verified on an ES logon: the popup title is "Objetos inactivos de <usuario>".
        inactive_objects=Text(("Objetos inactivos",), fold=False),
        # TODO(es-core): not reproduced on an ES logon (an EN-master object saved and activated on ES showed no
        # popup); still the EN value.
        original_language_hint=RegexText((r"original[\s\S]*language", r"language[\s\S]*original")),
        # Verified on an ES logon: D021T, SAPLSETX 0100 PUSH1, language ES.
        maintain_in_original=Text(("Actual.idioma maestro",)),
        # TODO(es-core): abapGit is not installed on the test system, so these stay EN values.
        abapgit_error_keywords=Text(("not found",)),
        abapgit_button_labels=Text(("OK", "Cancel", "Yes", "No")),
        abapgit_inactive_objects=Text(("Inactive Objects",)),
        abapgit_transport_required=Text(("transport required",)),
        abapgit_no_task=Text(("no modifiable task", "has no task")),
    ),
    # Verified on an ES logon: "Objeto(s) activado(s)" after an activation. The denying fragments
    # come from the ES message texts seen so far ("no ha sido activado", T100 AD 048) and from the
    # usual negations; "desactivado" contains "activado", so it is listed as a denial too.
    # TODO(es-core): confirm the failing-activation status bar text on an ES logon.
    status_type=StatusTypeSection(
        activation_confirmed=Text(("activado",)),
        activation_denied=Text(
            (
                "no ha sido activado",
                "no se ha activado",
                "no activado",
                "no está activado",
                "no fue activado",
                "inactivado",
                "no pudo",
                "desactivado",
                "no se pudo",
                "con errores",
                "fallid",
            )
        ),
    ),
    # Verified on an ES logon: the debugger window title starts with "Función debugging controla sesión".
    session_pages=SessionPagesSection(
        debugger_window=Text(("Función debugging controla sesión",), fold=False),
    ),
    # Verified on an ES logon from the button tooltips: Ctrl, Alt, Escape and Mayús (Shift).
    # TODO(es-core): Enter and Delete are not in the tooltips read so far.
    keys=KeysSection(
        names=canonical(
            {
                Key.CTRL: Text(("Ctrl",), word=True),
                Key.SHIFT: Text(("Mayús",), word=True),
                Key.ALT: Text(("Alt",), word=True),
                Key.ENTER: Text(("Enter",), word=True),
                Key.DELETE: Text(("Delete",), word=True),
                Key.ESCAPE: Text(("Escape", "Esc"), word=True),
            }
        ),
    ),
)
