"""Spanish core language pack (SAP logon language ES, #1081).

PROVISIONAL. Verified on an ES logon and live in every session through ``lang.universal()``: the
"Error" popup title, the confirmation words "Sí" / "No", the confirmation popup buttons "Sí" / "No" /
"Cancelar", the inactive-objects popup title, the
debugger window title, the "maintain in original language" button, the activation success text
("activado"), the information popup title ("Información"), the original-language dialog title, and
the key names Ctrl, Alt, Escape, Mayús (Shift) and Enter ("Enter" in the main toolbar, "Intro" in
selection dialogs). The abapGit texts are EN on purpose (``same_as_en``). The fields in ``pending`` (the Delete key
name and the failing-activation fragments) are not read on a live ES logon yet:
read each one from the SAP GUI screen (see ``ADDING_A_LANGUAGE.md``, core pack, step 3), replace it and
remove it from ``pending``. While ``pending`` is not empty, ``sap_login`` reports ``provisional``.
"""

from sapguimcp.lang.schema import (
    ConfirmButton,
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
    # Equal to EN on purpose and verified: the "Error" title and the Ctrl, Alt and Escape key names. The
    # abapGit texts stay EN because abapGit's own messages are English only (as in it.py).
    same_as_en=frozenset(
        {
            "popup.type_error",
            "popup.confirm_buttons[No]",
            "keys.names[Alt]",
            "keys.names[Ctrl]",
            "keys.names[Escape]",
            "popup.abapgit_error_keywords",
            "popup.abapgit_button_labels",
            "popup.abapgit_inactive_objects",
            "popup.abapgit_transport_required",
            "popup.abapgit_no_task",
        }
    ),
    # Not read on a live ES logon yet. While any remain, ES is reported as "provisional". Delete is not in any
    # tooltip read so far. activation_denied comes from the ES texts of message class EU in T100 (the same
    # texts the status bar shows), not from a failed activation seen on screen: in SE38 a failed activation
    # shows a popup titled "Error al activar" (EU 837), not a status bar text.
    # The page keys have not been read either.
    pending=frozenset(
        {
            "status_type.activation_denied",
            "keys.names[Delete]",
            "keys.names[PageUp]",
            "keys.names[PageDown]",
        }
    ),
    popup=PopupSection(
        # Verified on an ES logon: the title of the "Indique un valor" popup is "Error".
        type_error=Text(("Error",)),
        # Verified on an ES logon: F4 in SE38 with a filter that matches nothing opens a popup titled
        # "Información" ("No existen objetos que cumplan los criterios de selección").
        type_info=Text(("Información",)),
        type_confirm=Text(("Sí", "No"), word=True),
        # Verified on an ES logon: the "Abandonar actualización atributos" popup has the buttons "Sí" / "No",
        # and "Finaliz.editor" ("¿Grabar antes de finaliz.editor?") has "Sí" / "No" / "Cancelar". Neither has
        # a keyword in its title or text, so their buttons classify them.
        confirm_buttons=canonical(
            {
                ConfirmButton.YES: Text(("Sí",)),
                ConfirmButton.NO: Text(("No",)),
                ConfirmButton.CANCEL: Text(("Cancelar",)),
            }
        ),
        # Verified on an ES logon: the popup title is "Objetos inactivos de <usuario>".
        inactive_objects=Text(("Objetos inactivos",), fold=False),
        # Verified on an ES logon: SE93 in change mode on an EN-master transaction opens a dialog titled
        # "Idioma original e idioma acceso son distintos" with the buttons "Actual.idioma maestro",
        # "Modif.idioma maestro" and "Cancelar".
        original_language_hint=RegexText((r"idioma\s+original[\s\S]*idioma\s+acceso",)),
        # Verified on an ES logon: D021T, SAPLSETX 0100 PUSH1, language ES.
        maintain_in_original=Text(("Actual.idioma maestro",)),
        abapgit_error_keywords=Text(("not found",)),
        abapgit_button_labels=Text(("OK", "Cancel", "Yes", "No")),
        abapgit_inactive_objects=Text(("Inactive Objects",)),
        abapgit_transport_required=Text(("transport required",)),
        abapgit_no_task=Text(("no modifiable task", "has no task")),
    ),
    # Verified on an ES logon: "Objeto(s) activado(s)" after an activation (EU 822). The denying fragments
    # come from the ES texts of message class EU in T100 that contain "activado" or "activar" ("El objeto no se
    # ha activado" EU 838, "...pero no se ha activado" EU 833, "...se han producido errores" EU 841, "Asistente
    # de modificación no activado" EU 534), from "no ha sido activado" (T100 AD 048) and from the usual
    # negations; "desactivado" and "inactivado" contain "activado", so they are listed as denials too.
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
                "se han producido errores",
                "fallid",
            )
        ),
    ),
    # Verified on an ES logon: the debugger window title starts with "Función debugging controla sesión".
    session_pages=SessionPagesSection(
        debugger_window=Text(("Función debugging controla sesión",), fold=False),
    ),
    # Verified on an ES logon from the button tooltips: Ctrl, Alt, Escape and Mayús (Shift).
    keys=KeysSection(
        names=canonical(
            {
                Key.CTRL: Text(("Ctrl",), word=True),
                Key.SHIFT: Text(("Mayús",), word=True),
                Key.ALT: Text(("Alt",), word=True),
                # Verified on an ES logon (desktop GUI): "Continuar (Enter)" in the main toolbar and
                # "Ejecutar (Intro)" in selection dialogs.
                Key.ENTER: Text(("Enter", "Intro"), word=True),
                Key.DELETE: Text(("Delete",), word=True),
                Key.ESCAPE: Text(("Escape", "Esc"), word=True),
                Key.PAGE_UP: Text(("PageUp", "Page Up", "PgUp"), word=True),
                Key.PAGE_DOWN: Text(("PageDown", "Page Down", "PgDn"), word=True),
            }
        ),
    ),
)
