"""Live checks that sap_press_key / sap_transaction still see a popup after the readiness wait (#928).

Both tools used to sleep a fixed time (300 / 200 ms) after the step so a popup could render. They now wait until the
session is idle, bounded by that time. These tests drive the real tool functions on a live system and assert that a
popup opened by the step is seen when the tool returns. Nothing is saved: the popups are dismissed and discarded.

Targets exist on S/4HANA and ECC:

* F4 on the table name field of SE16 opens the search help dialog (a key that opens a popup, no data touched).
* SU3 (own user data): change an input field, then leave with F3. SAP asks whether to save the changed data
  ("data will be lost"). The change is never saved. (A transaction call such as /nSE16 leaves without a dialog.)
* OB52 opens a "define work area" dialog as soon as it starts: a transaction that opens a popup at once.
"""

import contextlib
import json
import sys
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp import Client, FastMCP

from sapguimcp.backend.desktop._element_finder import _flatten
from sapguimcp.tools.sap_tools import register_sap_tools
from unittests.desktop.conftest import go_home, skip_no_sap

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="SAP GUI COM is Windows-only"),
    skip_no_sap,
]

_TEXT_FIELD_TYPES = (31, 32)  # GuiTextField, GuiCTextField


async def _call_tool(backend, tool: str, args: dict[str, Any]) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    """Call a registered sap_tools tool through the MCP protocol, with the live backend behind it."""
    server = FastMCP("popup-after-wait")
    register_sap_tools(server)
    with patch("sapguimcp.tools.sap_tools.get_backend", new=AsyncMock(return_value=backend)):
        async with Client(server) as client:
            raw = await client.call_tool(tool, args, raise_on_error=False)
    return json.loads(raw.content[0].text)  # type: ignore[no-any-return]


async def _discard_and_go_home(backend) -> None:  # type: ignore[no-untyped-def]
    """Answer a "save changes?" dialog with No (or close any dialog) and return to Easy Access. Never raises."""
    session = backend.require_session()

    def _press_no() -> None:
        for button in ("wnd[1]/usr/btnSPOP-OPTION2", "wnd[1]/usr/btnBUTTON_2"):
            element = session.find_by_id(button, raise_error=False)
            if element is not None:
                element.press()
                return
        raise RuntimeError("no No button found")

    for _ in range(4):
        try:
            if await backend.check_popup() is None:
                break
            try:
                await backend.com.run(_press_no)
            except Exception:  # pylint: disable=broad-except
                await backend.dismiss_popup(use_close_button=True)
        except Exception:  # pylint: disable=broad-except
            break
    with contextlib.suppress(Exception):
        await go_home(backend)


async def _change_a_su3_field(backend) -> str:  # type: ignore[no-untyped-def]
    """Open SU3 and edit the first input field without saving. Returns the id of the edited field."""
    result = await backend.enter_transaction("SU3")
    assert result.success, f"SU3 did not open: {result.error}"
    await backend.wait_for_ready()
    session = backend.require_session()

    def _edit() -> str:
        usr = session.find_by_id("wnd[0]/usr")
        for elem in _flatten(usr.dump_tree()):
            if elem.type_as_number not in _TEXT_FIELD_TYPES:
                continue
            field = session.find_by_id(elem.id)
            if not field.changeable:
                continue
            field.set_focus()
            field.text = f"{field.text}0"
            return str(elem.id)
        raise AssertionError("SU3 shows no input field to change")

    return await backend.com.run(_edit)


@pytest.mark.anyio
async def test_press_key_f4_popup_is_seen(backend) -> None:
    """sap_press_key F4 on an input field: the search help dialog is open when the tool returns."""
    try:
        await backend.enter_transaction("SE16")
        await backend.wait_for_ready()
        session = backend.require_session()

        def _focus_table_field() -> None:
            usr = session.find_by_id("wnd[0]/usr")
            for elem in _flatten(usr.dump_tree()):
                if elem.type_as_number in _TEXT_FIELD_TYPES and "TABLENAME" in str(elem.id).upper():
                    session.find_by_id(elem.id).set_focus()
                    return
            raise AssertionError("SE16 table name field not found")

        await backend.com.run(_focus_table_field)

        result = await _call_tool(backend, "sap_press_key", {"key": "F4"})
        assert result["success"] is True, result
        popup = await backend.check_popup()
        assert popup is not None, f"F4 opened no dialog: {result}"
        assert result.get("active_window") == "wnd[1]", result
    finally:
        await _discard_and_go_home(backend)


@pytest.mark.anyio
async def test_press_key_f3_on_changed_screen_popup_is_seen(backend) -> None:
    """sap_press_key F3 on a screen with changed data: the "data will be lost" dialog is open when the tool returns."""
    try:
        await _change_a_su3_field(backend)
        result = await _call_tool(backend, "sap_press_key", {"key": "F3"})
        assert result["success"] is True, result
        popup = await backend.check_popup()
        assert popup is not None, f"F3 on a changed screen opened no dialog: {result}"
        assert result.get("active_window") == "wnd[1]", result
    finally:
        await _discard_and_go_home(backend)


@pytest.mark.anyio
async def test_transaction_that_opens_a_popup_at_once_is_seen(backend) -> None:
    """sap_transaction OB52 (posting periods): its "define work area" dialog opens at once and is seen on return.

    Display only: the dialog is cancelled and nothing is saved. Probed on S/4HANA and ECC.
    """
    try:
        result = await _call_tool(backend, "sap_transaction", {"tcode": "OB52"})
        assert result["success"] is True, result
        popup = await backend.check_popup()
        assert popup is not None, f"OB52 opened no dialog: {result}"
    finally:
        await _discard_and_go_home(backend)
