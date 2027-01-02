"""Reading a columnar classic list (e.g. the SM37 job overview on SAP ERP 6.0) as a table."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from sapguimcp.tools.classic_list_helpers import (
    _horizontally_fixed_labels,
    read_classic_list_lines,
    read_classic_list_table,
    select_first_classic_list_entry,
)

_TITLES = ("Jobname", "Job name")
_USR = "/app/con[0]/ses[0]/wnd[0]/usr"


def _label(column: int, row: int, text: str) -> Any:
    return SimpleNamespace(id=f"{_USR}/lbl[{column},{row}]", text=text)


def _checkbox(row: int) -> Any:
    return SimpleNamespace(id=f"{_USR}/chk[1,{row}]", text="")


def _entry_row(row: int, name: str, status: str) -> list[Any]:
    return [
        _checkbox(row),
        _label(4, row, name),
        _label(37, row, ""),
        _label(51, row, "USER1"),
        _label(64, row, status),
    ]


def _header_row(row: int) -> list[Any]:
    return [
        _label(4, row, "Jobname"),
        _label(37, row, "Spool"),
        _label(51, row, "Job-Erstelle"),
        _label(64, row, "Status"),
    ]


class _Scrollbar:
    def __init__(self, maximum: int, page_size: int) -> None:
        self.maximum = maximum
        self.page_size = page_size
        self.position = 0


class _Usr:
    """The user area: ``pages`` maps a scroll position to the elements on screen there."""

    def __init__(self, pages: dict[int, list[Any]], scrollbar: _Scrollbar | None = None) -> None:
        self._pages = pages
        self.vertical_scrollbar = scrollbar

    def dump_tree(self) -> list[Any]:
        position = self.vertical_scrollbar.position if self.vertical_scrollbar is not None else 0
        return self._pages[position]


def _session(usr: _Usr) -> Any:
    return SimpleNamespace(find_by_id=lambda _element_id, **_: usr)


def test_reads_the_entries_below_the_header_by_column_and_skips_the_selection_and_summary_lines() -> None:
    elements = [
        _checkbox(5),  # the status selection above the header has checkboxes too
        _label(2, 5, "geplant"),
        *_header_row(10),
        *_entry_row(12, "JOB_A", "fertig"),
        *_entry_row(13, "JOB_B", "freigegeben"),
        _label(4, 36, "Zusammenfassung"),  # no checkbox: not an entry
    ]
    table = read_classic_list_table(_session(_Usr({0: elements})), _TITLES, 200)
    assert table.headers == ["Jobname", "Spool", "Job-Erstelle", "Status"]
    assert [row.data for row in table.rows] == [
        {"Jobname": "JOB_A", "Spool": "", "Job-Erstelle": "USER1", "Status": "fertig"},
        {"Jobname": "JOB_B", "Spool": "", "Job-Erstelle": "USER1", "Status": "freigegeben"},
    ]
    assert table.total_rows == 2


def test_a_screen_without_a_list_header_is_an_empty_table() -> None:
    table = read_classic_list_table(_session(_Usr({0: [_label(0, 0, "Einfache Jobauswahl")]})), _TITLES, 200)
    assert table.headers == []
    assert table.rows == []


def test_the_header_is_recognised_ignoring_case() -> None:
    elements = [
        _label(4, 3, "JOB NAME"),
        _label(30, 3, "Status"),
        _checkbox(5),
        _label(4, 5, "JOB_A"),
        _label(30, 5, "x"),
    ]
    table = read_classic_list_table(_session(_Usr({0: elements})), _TITLES, 200)
    assert [row.data for row in table.rows] == [{"JOB NAME": "JOB_A", "Status": "x"}]


def test_a_tall_screen_without_a_list_header_is_not_scanned_page_by_page() -> None:
    """The header is on the first page: when it is not there, the other pages are not read (they could be thousands)."""
    scrollbar = _Scrollbar(maximum=100000, page_size=20)
    reads: list[int] = []

    class _CountingUsr(_Usr):
        def dump_tree(self) -> list[Any]:
            reads.append(1)
            return [_label(0, 0, "unrelated")]

    table = read_classic_list_table(_session(_CountingUsr({}, scrollbar)), _TITLES, 200)
    assert table.headers == []
    assert len(reads) == 1


def _tall_list_pages(
    first_entry_row: int, last_entry_row: int, visible_rows: int, positions: list[int]
) -> dict[int, Any]:
    """The pages of a list whose entries sit on the absolute rows ``first..last``, as seen at each scroll position.

    The window shows ``visible_rows`` rows, which can be fewer than the scrollbar's page size.
    """
    pages: dict[int, list[Any]] = {}
    for position in positions:
        elements: list[Any] = []
        if position == 0:
            elements += _header_row(2)
        for absolute in range(first_entry_row, last_entry_row + 1):
            row = absolute - position
            if 0 <= row < visible_rows:
                elements += _entry_row(row, f"JOB_{absolute}", "fertig")
        pages[position] = elements
    return pages


def test_a_list_taller_than_the_window_is_read_page_by_page_without_gaps_and_the_scrollbar_is_reset() -> None:
    # the scrollbar says 10 lines per page, the window shows 8 data rows: stepping by 10 would skip two lines
    scrollbar = _Scrollbar(maximum=14, page_size=10)
    pages = _tall_list_pages(4, 21, visible_rows=8, positions=[0, 6, 12, 14])
    table = read_classic_list_table(_session(_Usr(pages, scrollbar)), _TITLES, 200)
    assert [row.data["Jobname"] for row in table.rows] == [f"JOB_{i}" for i in range(4, 22)]
    assert scrollbar.position == 0


def test_at_most_max_rows_entries_are_returned() -> None:
    elements = [*_header_row(2), *(cell for row in range(4, 9) for cell in _entry_row(row, f"JOB_{row}", "fertig"))]
    table = read_classic_list_table(_session(_Usr({0: elements})), _TITLES, 3)
    assert [row.data["Jobname"] for row in table.rows] == ["JOB_4", "JOB_5", "JOB_6"]


def test_a_list_that_starts_scrolled_is_read_from_its_top() -> None:
    scrollbar = _Scrollbar(maximum=10, page_size=10)
    scrollbar.position = 7  # the user left the list scrolled
    pages = {
        0: [*_header_row(2), *_entry_row(4, "JOB_1", "fertig")],
        6: [],
        7: [*_entry_row(4, "JOB_X", "fertig")],
        10: [*_entry_row(0, "JOB_2", "fertig")],
    }
    table = read_classic_list_table(_session(_Usr(pages, scrollbar)), _TITLES, 200)
    assert [row.data["Jobname"] for row in table.rows] == ["JOB_1", "JOB_2"]


def test_columns_with_the_same_title_are_kept_apart() -> None:
    elements = [
        _label(4, 2, "Jobname"),
        _label(20, 2, "Datum"),
        _label(35, 2, "Datum"),
        _checkbox(4),
        _label(4, 4, "JOB_A"),
        _label(20, 4, "01.10.2026"),
        _label(35, 4, "02.10.2026"),
    ]
    table = read_classic_list_table(_session(_Usr({0: elements})), _TITLES, 200)
    assert table.headers == ["Jobname", "Datum", "Datum (2)"]
    assert table.rows[0].data == {"Jobname": "JOB_A", "Datum": "01.10.2026", "Datum (2)": "02.10.2026"}


def test_lines_are_read_cell_by_cell_joined_and_empty_ones_skipped() -> None:
    elements = [
        _label(0, 0, "Job-Log Uebersicht"),
        _label(0, 2, "08.10.2026"),
        _label(12, 2, "00:49:27"),
        _label(22, 2, "Job wurde gestartet"),
        _label(0, 3, "   "),  # only blanks: no line
    ]
    assert read_classic_list_lines(_session(_Usr({0: elements})), 100) == [
        "Job-Log Uebersicht",
        "08.10.2026 00:49:27 Job wurde gestartet",
    ]


def test_lines_of_a_tall_list_are_read_page_by_page_up_to_the_limit() -> None:
    def _pages() -> dict[int, list[Any]]:
        return {
            position: [
                _label(0, absolute - position, f"line {absolute}")
                for absolute in range(20)
                if 0 <= absolute - position < 8
            ]
            for position in (0, 6, 12, 14)
        }

    scrollbar = _Scrollbar(maximum=14, page_size=10)
    assert read_classic_list_lines(_session(_Usr(_pages(), scrollbar)), 100) == [f"line {i}" for i in range(20)]
    assert scrollbar.position == 0
    assert read_classic_list_lines(_session(_Usr(_pages(), _Scrollbar(maximum=14, page_size=10))), 3) == [
        "line 0",
        "line 1",
        "line 2",
    ]


def test_the_first_entry_below_the_header_is_ticked() -> None:
    ticked: list[str] = []

    class _Box:
        def __init__(self, element_id: str) -> None:
            self._id = element_id

        @property
        def selected(self) -> bool:
            return False

        @selected.setter
        def selected(self, _value: bool) -> None:
            ticked.append(self._id)

    elements = [
        _checkbox(5),  # above the header: the status selection
        _label(2, 5, "geplant"),
        *_header_row(10),
        *_entry_row(12, "JOB_A", "fertig"),
        *_entry_row(13, "JOB_B", "fertig"),
    ]
    usr = _Usr({0: elements})
    session = SimpleNamespace(
        find_by_id=lambda element_id, **_: usr if element_id == "wnd[0]/usr" else _Box(element_id)
    )
    assert select_first_classic_list_entry(session, _TITLES)
    assert ticked == [f"{_USR}/chk[1,12]"]
    assert not select_first_classic_list_entry(_session(_Usr({0: [_label(0, 0, "no list")]})), _TITLES)


def test_a_list_cut_at_the_row_limit_is_reported_as_truncated() -> None:
    scrollbar = _Scrollbar(maximum=14, page_size=10)
    pages = _tall_list_pages(4, 21, visible_rows=8, positions=[0, 6, 12, 14])
    table = read_classic_list_table(_session(_Usr(pages, scrollbar)), _TITLES, 5)
    assert len(table.rows) == 5
    assert table.truncated  # more pages (and more entries) were left unread


def test_a_list_that_fits_the_row_limit_is_not_truncated() -> None:
    elements = [*_header_row(2), *_entry_row(4, "JOB_1", "fertig"), *_entry_row(5, "JOB_2", "fertig")]
    assert not read_classic_list_table(_session(_Usr({0: elements})), _TITLES, 2).truncated
    assert not read_classic_list_table(_session(_Usr({0: elements})), _TITLES, 200).truncated


def test_a_page_with_more_entries_than_the_limit_is_truncated() -> None:
    elements = [*_header_row(2), *(cell for row in range(4, 9) for cell in _entry_row(row, f"JOB_{row}", "fertig"))]
    assert read_classic_list_table(_session(_Usr({0: elements})), _TITLES, 3).truncated


def test_a_multi_page_list_with_exactly_the_limit_ending_on_its_last_page_is_not_truncated() -> None:
    scrollbar = _Scrollbar(maximum=14, page_size=10)
    pages = _tall_list_pages(4, 21, visible_rows=8, positions=[0, 6, 12, 14])
    table = read_classic_list_table(_session(_Usr(pages, scrollbar)), _TITLES, 18)
    assert len(table.rows) == 18
    assert not table.truncated


def _fixed_header_pages(positions: tuple[int, ...]) -> dict[int, list[Any]]:
    """A list whose window keeps a header of two lines and a blank line on top (rows 0-2) while rows 3-7 scroll."""
    pages: dict[int, list[Any]] = {}
    for position in positions:
        elements = [_label(0, 0, "Kategorie ABAP Programmierfehler"), _label(0, 1, "Datum und Zeit 08.10.2026")]
        elements += [_label(0, 3 + index, f"line {position + index}") for index in range(5) if position + index < 12]
        pages[position] = elements
    return pages


def test_a_header_above_the_scrolled_lines_is_read_once() -> None:
    """The ST22 dump detail keeps its header box on screen while the text scrolls (#1156)."""
    scrollbar = _Scrollbar(maximum=7, page_size=5)
    lines = read_classic_list_lines(_session(_Usr(_fixed_header_pages((0, 1, 2, 3, 4, 5, 6, 7)), scrollbar)), 100)
    assert lines == ["Kategorie ABAP Programmierfehler", "Datum und Zeit 08.10.2026"] + [f"line {i}" for i in range(12)]


def test_blank_rows_that_are_blank_on_both_pages_are_no_header() -> None:
    pages = {
        position: [_label(0, row, f"line {position + row}") for row in range(1, 5) if position + row < 10]
        for position in (0, 1, 2, 3, 4, 5, 6)
    }
    lines = read_classic_list_lines(_session(_Usr(pages, _Scrollbar(maximum=6, page_size=5))), 100)
    assert lines == [f"line {i}" for i in range(1, 10)]


def test_list_lines_that_repeat_further_down_are_no_header() -> None:
    """A job log whose first lines recur one page further down: the scrolled rows show them, nothing is dropped."""
    texts = ["-----", "Job gestartet", "a", "b", "-----", "Job gestartet", "c", "d", "e", "f"]
    positions = (0, 4, 5)
    pages = {
        position: [_label(0, row, texts[position + row]) for row in range(5) if position + row < len(texts)]
        for position in positions
    }
    # 5 rows on screen, a page of 8: the second page starts 4 lines down, where "-----" recurs
    lines = read_classic_list_lines(_session(_Usr(pages, _Scrollbar(maximum=5, page_size=8))), 100)
    assert lines == texts


class _WideUsr:
    """A list wider than its window: ``rows`` maps a row to its labels as (absolute column, text)."""

    def __init__(
        self,
        rows: dict[int, list[tuple[int, str]]],
        width: int,
        total: int,
        fixed: dict[int, list[tuple[int, str]]] | None = None,
    ) -> None:
        self._rows = rows
        self._fixed = fixed or {}  # list header rows: they stay in place when the list scrolls horizontally
        self._width = width
        self.horizontal_scrollbar = _Scrollbar(maximum=total - width, page_size=width)
        self.vertical_scrollbar = None

    def dump_tree(self) -> list[Any]:
        left = self.horizontal_scrollbar.position
        elements = [_label(start, row, text) for row, labels in self._fixed.items() for start, text in labels]
        for row, labels in self._rows.items():
            for start, text in labels:
                first = max(start, left)
                visible = text[first - start : left + self._width - start]
                if visible:
                    elements.append(_label(first - left, row, visible))
        return elements


def test_lines_wider_than_the_window_are_stitched_from_horizontal_slices() -> None:
    long_text = "".join(str(i % 10) for i in range(100))
    rows = {
        0: [(0, "Title"), (100, "right of the first slice")],  # a label that only starts beyond the window
        1: [(0, long_text), (100, "tail")],  # touching labels stay two labels
        2: [(0, "short"), (30, "x" * 60)],  # the second label reaches over the window edge
    }
    usr = _WideUsr(rows, width=40, total=200)
    lines = read_classic_list_lines(_session(usr), 100, wide=True)  # type: ignore[arg-type]
    assert lines == [
        "Title right of the first slice",
        f"{long_text} tail",
        f"short {'x' * 60}",
    ]
    assert usr.horizontal_scrollbar.position == 0


def test_lines_are_read_in_the_window_only_unless_wide_is_asked_for() -> None:
    usr = _WideUsr({0: [(0, "a" * 100)]}, width=40, total=100)
    assert read_classic_list_lines(_session(usr), 100) == ["a" * 40]  # type: ignore[arg-type]


def test_a_list_header_that_does_not_scroll_horizontally_is_read_once() -> None:
    """The title line keeps its screen position while the list scrolls (live-checked): it must not be repeated."""
    fixed = {0: [(0, "Report title"), (30, "1")]}
    rows = {2: [(0, "data " + "x" * 80)]}
    usr = _WideUsr(rows, width=40, total=120, fixed=fixed)
    lines = read_classic_list_lines(_session(usr), 100, wide=True)  # type: ignore[arg-type]
    assert lines == ["Report title 1", "data " + "x" * 80]


def test_a_scrolling_line_of_dashes_at_the_top_is_not_a_fixed_label() -> None:
    """A uniform run that reaches the edge reads the same in every slice although it scrolls."""
    slices = [{0: {0: "-" * 40}, 1: {0: "title"}}, {0: {0: "-" * 40}, 1: {0: "title"}}]
    assert _horizontally_fixed_labels(slices) == {1: {0: "title"}}


def test_a_fixed_title_that_reaches_the_edge_is_fixed() -> None:
    slices = [
        {0: {0: "Report title", 20: "30.11.2026  1"}, 2: {0: "data " + "x" * 12}},
        {0: {0: "Report title", 20: "30.11.2026  1"}, 2: {0: "x" * 17}},
    ]
    assert _horizontally_fixed_labels(slices) == {0: {0: "Report title", 20: "30.11.2026  1"}}


def test_labels_that_change_between_slices_are_not_fixed_but_a_key_column_in_the_same_row_is() -> None:
    slices = [{0: {0: "Title"}, 1: {0: "KEY", 10: "def"}}, {0: {0: "Title"}, 1: {0: "KEY", 10: "ghi"}}]
    assert _horizontally_fixed_labels(slices) == {0: {0: "Title"}, 1: {0: "KEY"}}


def test_blank_rows_between_fixed_rows_do_not_matter() -> None:
    slices = [{0: {0: "Title"}, 2: {0: "Selection"}, 4: {0: "a"}}, {0: {0: "Title"}, 2: {0: "Selection"}, 4: {0: "b"}}]
    assert _horizontally_fixed_labels(slices) == {0: {0: "Title"}, 2: {0: "Selection"}}


@pytest.mark.parametrize(("total", "second"), [(100, 60), (56, 45)], ids=["four slices", "two scroll positions"])
def test_a_fixed_left_key_column_is_read_once_while_the_other_columns_are_stitched(total: int, second: int) -> None:
    """SET LEFT SCROLL-BOUNDARY: the key column stays on screen and must not be repeated per slice."""

    class _KeyColumnUsr(_WideUsr):
        def dump_tree(self) -> list[Any]:
            left = self.horizontal_scrollbar.position
            elements = [_label(0, 0, "KEY1"), _label(0, 1, "TOTAL")]
            for row, labels in self._rows.items():
                for start, text in labels:
                    first = max(start, left + 6)  # the scrolling area starts right of the fixed key column
                    visible = text[first - start : left + self._width - start]
                    if visible:
                        elements.append(_label(first - left, row, visible))
            return elements

    rows = {0: [(10, "col-a"), (second, "col-b")], 1: [(10, "1"), (second, "29")]}
    usr = _KeyColumnUsr(rows, width=40, total=total)
    lines = read_classic_list_lines(_session(usr), 100, wide=True)  # type: ignore[arg-type]
    assert lines == ["KEY1 col-a col-b", "TOTAL 1 29"]


def _read_positions(usr: _WideUsr) -> list[int]:
    """Read the wide list and return the horizontal scroll position of every ``dump_tree()``."""
    positions: list[int] = []
    dump = usr.dump_tree

    def _recorded() -> list[Any]:
        positions.append(usr.horizontal_scrollbar.position)
        return dump()

    usr.dump_tree = _recorded  # type: ignore[method-assign]
    read_classic_list_lines(_session(usr), 100, wide=True)  # type: ignore[arg-type]
    return positions


@pytest.mark.parametrize(
    "columns",
    [
        pytest.param((30, 46), id="one scroll range apart"),
        pytest.param((30, 38, 46), id="evenly spaced over the scroll range"),
    ],
)
def test_equal_values_a_scroll_range_apart_are_all_kept(columns: tuple[int, ...]) -> None:
    """With two slices only (maximum 16) both showed "EUR" at screen column 30: taken for a fixed label (#1198)."""
    usr = _WideUsr({0: [(column, "EUR") for column in columns]}, width=40, total=56)
    assert read_classic_list_lines(_session(usr), 100, wide=True) == [  # type: ignore[arg-type]
        " ".join(["EUR"] * len(columns))
    ]


@pytest.mark.parametrize(
    ("total", "expected"),
    [
        pytest.param(41, [0, 1], id="maximum 1: there is no third position"),
        pytest.param(42, [0, 1, 2], id="maximum 2"),
        pytest.param(60, [0, 1, 20], id="maximum is one step: two positions"),
        pytest.param(61, [0, 20, 21], id="steps give a pair one column apart: no extra read"),
        pytest.param(62, [0, 1, 20, 22], id="last two positions two columns apart"),
        pytest.param(80, [0, 1, 20, 40], id="three positions a step apart"),
        pytest.param(100, [0, 1, 20, 40, 60], id="more positions"),
    ],
)
def test_a_third_slice_is_read_only_where_there_would_be_two(total: int, expected: list[int]) -> None:
    assert _read_positions(_WideUsr({0: [(0, "a")]}, width=40, total=total)) == expected


@pytest.mark.parametrize(
    ("total", "columns"),
    [
        pytest.param(80, (25, 45, 65), id="three positions"),
        pytest.param(100, (25, 45, 65, 85), id="four positions"),
    ],
)
def test_equal_values_a_scroll_step_apart_are_all_kept(total: int, columns: tuple[int, ...]) -> None:
    """A step (20) apart, they were on screen column 25 in every slice: taken for a fixed label (#1259)."""
    usr = _WideUsr({0: [(column, "X") for column in columns]}, width=40, total=total)
    assert read_classic_list_lines(_session(usr), 100, wide=True) == [  # type: ignore[arg-type]
        " ".join(["X"] * len(columns))
    ]


@pytest.mark.parametrize("total", [56, 100], ids=["two scroll positions", "more positions"])
def test_a_fixed_title_is_still_read_once_with_the_extra_slice(total: int) -> None:
    usr = _WideUsr({2: [(0, "data " + "x" * 45)]}, width=40, total=total, fixed={0: [(0, "Report title"), (30, "1")]})
    assert read_classic_list_lines(_session(usr), 100, wide=True) == [  # type: ignore[arg-type]
        "Report title 1",
        "data " + "x" * 45,
    ]
