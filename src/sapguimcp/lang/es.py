"""Spanish core language pack (SAP logon language ES, #1081).

PROVISIONAL. Verified on an ES logon and live in every session through ``lang.universal()``: the
"Error" popup title, the confirmation buttons "Sí" / "No", the inactive-objects popup title and the
debugger window title. Every other field is still the EN value, marked ``TODO(es-core)``; read it
from the SAP GUI screen with an ES logon (see ``ADDING_A_LANGUAGE.md``, core pack, step 3) and replace it.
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
    # TODO(es-core): read from the ES logon, popup titles and buttons.
    popup=PopupSection(
        type_error=Text(("Error",)),
        type_info=Text(("Information",)),
        # Verified on an ES logon: the "Abandonar actualización atributos" popup has the buttons "Sí" / "No".
        type_confirm=Text(("Sí", "No"), word=True),
        # Verified on an ES logon: the popup title is "Objetos inactivos de <usuario>".
        inactive_objects=Text(("Objetos inactivos",), fold=False),
        original_language_hint=RegexText((r"original[\s\S]*language", r"language[\s\S]*original")),
        maintain_in_original=Text(("Maint. in orig. lang.",)),
        abapgit_error_keywords=Text(("not found",)),
        abapgit_button_labels=Text(("OK", "Cancel", "Yes", "No")),
        abapgit_inactive_objects=Text(("Inactive Objects",)),
        abapgit_transport_required=Text(("transport required",)),
        abapgit_no_task=Text(("no modifiable task", "has no task")),
    ),
    # TODO(es-core): read the activation messages from the ES status bar.
    status_type=StatusTypeSection(
        activation_confirmed=Text(("activated",)),
        activation_denied=Text(("not activated", "not active", "could not", "cannot", "can't", "failed")),
    ),
    # Verified on an ES logon: the debugger window title starts with "Función debugging controla sesión".
    session_pages=SessionPagesSection(
        debugger_window=Text(("Función debugging controla sesión",), fold=False),
    ),
    # TODO(es-core): read the key names from the button tooltips of an ES logon.
    keys=KeysSection(
        names=canonical(
            {
                Key.CTRL: Text(("Ctrl",), word=True),
                Key.SHIFT: Text(("Shift",), word=True),
                Key.ALT: Text(("Alt",), word=True),
                Key.ENTER: Text(("Enter",), word=True),
                Key.DELETE: Text(("Delete",), word=True),
                Key.ESCAPE: Text(("Escape", "Esc"), word=True),
            }
        ),
    ),
)
