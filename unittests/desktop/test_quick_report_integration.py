"""Integration tests for sap_quick_report on the desktop backend (needs a real SAP system)."""

import sys

import pytest

from sapguimcp.models.quick_report_models import ScreenClassification
from sapguimcp.tools.quick_report_tools import _execute_quick_report
from unittests.desktop.conftest import TEST_REPORT, go_home, skip_no_sap

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


@skip_no_sap
@pytest.mark.anyio
async def test_quick_report_runs_the_lock_entry_overview(backend):
    """SM12 (display of lock entries, read-only) exists on every system and has a selection screen.

    Whatever the system holds, the call must end on a result: a list, a grid or "no data".
    """
    result = await _execute_quick_report(backend, tcode="SM12", max_rows=5)
    try:
        assert result.success, result.error
        assert result.screen_type in (
            ScreenClassification.TABLE,
            ScreenClassification.LIST,
            ScreenClassification.EMPTY,
        ), result.model_dump_json(indent=2)
        if result.screen_type == ScreenClassification.TABLE:
            assert result.table is not None
            assert len(result.table.rows) <= 5
        if result.screen_type == ScreenClassification.LIST:
            assert result.list_lines
            assert len(result.list_lines) <= 5
    finally:
        await go_home(backend)


@skip_no_sap
@pytest.mark.anyio
async def test_quick_report_fails_for_a_transaction_that_does_not_exist(backend):
    result = await _execute_quick_report(backend, tcode="ZZNOSUCHTCODE")
    try:
        assert not result.success
        assert result.error
    finally:
        await go_home(backend)


@skip_no_sap
@pytest.mark.anyio
async def test_quick_report_does_not_press_f8_when_a_field_is_missing(backend):
    result = await _execute_quick_report(backend, tcode="SM12", fields={"NoSuchFieldLabelXyz": "1"})
    try:
        assert not result.success
        assert "NoSuchFieldLabelXyz" in (result.error or "")
        assert "F8 was not pressed" in (result.error or "")
    finally:
        await go_home(backend)


@skip_no_sap
@pytest.mark.anyio
async def test_quick_report_reads_a_classic_list(backend):
    """SA38 runs the test report, which WRITEs one line: the result is a classic list holding that line.

    The S/4 test report currently prints a different text than the documented one (docs/SAP_TEST_PREREQUISITES.md),
    so both texts are accepted.
    """
    result = await _execute_quick_report(backend, tcode="SA38", fields={"RS38M-PROGRAMM": TEST_REPORT})
    try:
        assert result.success, result.error
        assert result.report_executed
        assert result.screen_type == ScreenClassification.LIST, result.model_dump_json(indent=2)
        assert any(
            text in line.upper() for line in result.list_lines or [] for text in ("HELLO WORLD", "MCP TEST REPORT")
        ), result.list_lines
    finally:
        await go_home(backend)


# Display transactions whose result is a classic list that can be wider than the SAP GUI window. The job overview is
# one on both system types (live-checked). The test skips (and says so) when none of them has a horizontal scroll range,
# because then the wide-list path has not been exercised.
_WIDE_LIST_TCODES = ("SM37",)


def _horizontal_range(session) -> tuple[int, int]:  # type: ignore[no-untyped-def]
    """(maximum, page size) of the horizontal scrollbar of the list on screen."""
    usr = session.find_by_id("wnd[0]/usr")
    bar = getattr(usr, "horizontal_scrollbar", None)
    if bar is None:
        return 0, 0
    return max(int(bar.maximum), 0), int(bar.page_size)


def _labels_at_right_end(session) -> list[str]:  # type: ignore[no-untyped-def]
    """The texts of the labels shown when the list is scrolled to its right end (the scrollbar is reset)."""
    usr = session.find_by_id("wnd[0]/usr")
    bar = usr.horizontal_scrollbar
    try:
        bar.position = int(bar.maximum)
        return [str(e.text).strip() for e in usr.dump_tree() if "/lbl[" in str(e.id) and str(e.text).strip()]
    finally:
        bar.position = 0


@skip_no_sap
@pytest.mark.anyio
async def test_quick_report_reads_a_classic_list_wider_than_the_window(backend):
    """#1101: the wide reader assumes that lbl[col,row] ids are relative to the horizontal scroll position.

    Runs standard display reports until one has a horizontal scroll range, then checks that the lines of the result
    reach into the part of the list that is right of the window: the labels visible at the right end appear in the
    lines, and the window-only reading is a prefix-wise subset of the wide one.
    """
    from sapguimcp.tools.classic_list_helpers import read_classic_list_lines  # noqa: PLC0415

    tried: list[str] = []
    for tcode in _WIDE_LIST_TCODES:
        result = await _execute_quick_report(backend, tcode=tcode, max_rows=50)
        try:
            if not (result.success and result.screen_type == ScreenClassification.LIST):
                tried.append(f"{tcode}: {result.screen_type} {result.error or result.status_bar_message}")
                continue
            session = backend.require_session()
            maximum, _page = await backend.com.run(lambda s=session: _horizontal_range(s))
            if maximum == 0:
                tried.append(f"{tcode}: list fits the window")
                continue
            assert result.list_lines
            narrow = await backend.com.run(lambda s=session: read_classic_list_lines(s, 50, wide=False))
            # The list header keeps its screen position while the list scrolls: it must be read once, not once per
            # horizontal slice ("von :von :von :").
            assert len(result.list_lines) == len(narrow), (len(result.list_lines), len(narrow))
            for wide_line, narrow_line in zip(result.list_lines, narrow, strict=True):
                assert wide_line.startswith(narrow_line[:20]), (wide_line, narrow_line)
            for wide_line, narrow_line in zip(result.list_lines[:3], narrow[:3], strict=True):
                # header rows only: a data row may hold the same value in a column right of the window as well
                for word in {w for w in narrow_line.split() if len(w) >= 4}:
                    assert wide_line.count(word) <= narrow_line.count(word), (word, wide_line, narrow_line)
            window_width = max(len(line) for line in narrow)
            for wide_line, narrow_line in zip(result.list_lines[:3], narrow[:3], strict=True):
                if len(narrow_line) < window_width - 5:  # ends before the window edge: nothing is cut
                    assert wide_line == narrow_line, (wide_line, narrow_line)
            assert max(map(len, result.list_lines)) >= max(map(len, narrow))
            right_labels = [
                label for label in await backend.com.run(lambda s=session: _labels_at_right_end(s)) if len(label) >= 3
            ]
            joined = " ".join(result.list_lines)
            assert all(label in joined for label in right_labels), (right_labels[:5], result.list_lines[:5])
            return
        finally:
            await go_home(backend)
    pytest.skip(f"no candidate produced a list wider than the window (horizontal scroll range): {tried}")
