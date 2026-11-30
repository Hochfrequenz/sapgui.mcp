"""Unit tests for ``sap_tree_read`` (``_read_tree`` and the tool wrapper) — no live SAP required.

Uses a declarative ``FakeTree`` / ``FakeSession`` instead of MagicMock chains. The fake records
every mutating call so tests can assert that reading never expands, collapses or selects.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp import Client, FastMCP

from sapguimcp.backend.desktop import DesktopBackend, _tree_helpers
from sapguimcp.backend.desktop.models.com_results import TreeColumn, TreeNode, TreeReadResult
from sapguimcp.tools.tree_tools import _read_tree, register_tree_tools
from unittests.desktop.tree_fakes import FakeCollection, FakeContainer, FakeSession, FakeTree, N, dock, simple_nodes


def _read(session: FakeSession, tree_id: str | None = None, **kw: Any) -> dict[str, Any]:
    kw.setdefault("search", None)
    kw.setdefault("column", None)
    kw.setdefault("max_nodes", 200)
    kw.setdefault("root_key", None)
    return _read_tree(session, tree_id, **kw)


def test_simple_tree_levels_paths_and_flags():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    result = _read(dock(tree))
    assert result["tree_id"] == "wnd[0]/shellcont/shell"
    assert result["tree_type"] == "simple"
    assert result["columns"] == []
    by_key = {n["key"]: n for n in result["nodes"]}
    grand = by_key["          4"]
    assert grand["level"] == 2
    assert grand["path"] == ["Root", "Child Beta"]
    assert by_key["          1"]["is_folder"] is True
    assert by_key["          1"]["expanded"] is True
    assert by_key["          2"]["is_folder"] is False
    assert result["total_nodes"] == 5
    assert result["returned_nodes"] == 5
    assert result["truncated"] is False
    assert not tree.calls


def test_list_tree_has_no_columns():
    tree = FakeTree("wnd[0]/usr/tree", simple_nodes(), tree_type=1)
    result = _read(FakeSession({"wnd[0]": [FakeContainer("wnd[0]/usr", [tree])]}))
    assert result["tree_type"] == "list"
    assert result["columns"] == []
    assert result["nodes"][0]["items"] == {}


def test_column_tree_reads_items_per_column():
    nodes = [
        N("A", "Cluster", expandable=True, expanded=True, items={"C1": "Cluster", "C2": "Display"}),
        N("B", "View", parent="A", items={"C1": "View", "C2": "Maintain"}),
    ]
    tree = FakeTree("wnd[0]/shellcont/shell", nodes, tree_type=2, columns={"C1": "Name", "C2": "Action"})
    result = _read(dock(tree))
    assert result["tree_type"] == "column"
    assert result["columns"] == [{"name": "C1", "title": "Name"}, {"name": "C2", "title": "Action"}]
    assert result["nodes"][1]["items"] == {"C1": "View", "C2": "Maintain"}


def test_empty_node_label_falls_back_to_text_item():
    """The SPRO IMG column tree has an empty GetNodeTextByKey; the label lives in the TEXT item."""
    nodes = [
        N("R", "", expandable=True, expanded=True, items={"1": "", "TEXT": "Enterprise Structure"}),
        N("C", "", parent="R", items={"1": "", "TEXT": "Definition"}),
    ]
    tree = FakeTree("wnd[0]/usr/tree", nodes, tree_type=2, columns={"1": "Structure", "TEXT": ""})
    result = _read(FakeSession({"wnd[0]": [tree]}))
    assert [n["text"] for n in result["nodes"]] == ["Enterprise Structure", "Definition"]
    assert result["nodes"][1]["path"] == ["Enterprise Structure"]
    assert [n["key"] for n in _read(FakeSession({"wnd[0]": [tree]}), search="definition")["nodes"]] == ["C"]


def test_label_fallback_uses_only_text_item_never_other_columns():
    nodes = [N("R", "", items={"1": "Other column text", "TEXT": ""})]
    tree = FakeTree("wnd[0]/usr/tree", nodes, tree_type=2, columns={"1": "Structure", "TEXT": ""})
    node = _read(FakeSession({"wnd[0]": [tree]}))["nodes"][0]
    assert node["text"] == ""
    assert node["items"]["1"] == "Other column text"


def test_search_computes_path_level_flags_only_for_matches():
    nodes = [N(f"k{i}", f"other {i}") for i in range(20)] + [N("hit", "needle node", parent="k0")]
    tree = FakeTree("wnd[0]/shellcont/shell", nodes)
    result = _read(dock(tree), search="needle")
    assert [n["key"] for n in result["nodes"]] == ["hit"]
    assert result["nodes"][0]["path"] == ["other 0"]
    # GetParent is only needed for the single match (hit -> k0 -> end), never for the 20 non-matching nodes.
    assert tree.counts["GetParent"] == 2
    assert tree.counts["GetHierarchyLevel"] == 1
    assert tree.counts["IsFolderExpandable"] == 1
    assert tree.counts["IsFolderExpanded"] == 1


def test_scan_limit_hit_and_ceiling(monkeypatch: pytest.MonkeyPatch):
    assert _tree_helpers.MAX_SCAN_NODES == 20000
    monkeypatch.setattr(_tree_helpers, "MAX_SCAN_NODES", 3)
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    result = _read(dock(tree))
    assert result["scan_limit_hit"] is True
    assert result["returned_nodes"] == 3
    assert result["total_nodes"] == 5


def _transient(message: str = "disconnected") -> Exception:
    exc = RuntimeError(message)
    exc.hresult = -2147417848  # type: ignore[attr-defined]  # RPC_E_DISCONNECTED
    return exc


def test_transient_error_in_node_read_propagates_instead_of_skipping():
    class _Disconnecting(FakeTree):
        def GetNodeTextByKey(self, key: str) -> str:  # noqa: N802, ARG002
            raise _transient()

    tree = _Disconnecting("wnd[0]/shellcont/shell", simple_nodes())
    with pytest.raises(RuntimeError, match="disconnected"):
        _read(dock(tree))


def test_transient_error_in_optional_call_propagates_instead_of_degrading():
    class _Faulting(FakeTree):
        def GetParent(self, key: str) -> str:  # noqa: N802, ARG002
            raise _transient("server fault")

    tree = _Faulting("wnd[0]/shellcont/shell", simple_nodes())
    with pytest.raises(RuntimeError, match="server fault"):
        _read(dock(tree))


def test_key_retrieval_is_bounded_by_scan_ceiling(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_tree_helpers, "MAX_SCAN_NODES", 2)
    fetched: list[int] = []

    class _Counting(FakeCollection):
        def Item(self, i: int) -> Any:  # noqa: N802
            fetched.append(i)
            return super().Item(i)

    class _Tree(FakeTree):
        def GetAllNodeKeys(self) -> FakeCollection:  # noqa: N802
            return _Counting(list(self._order))

    result = _read(dock(_Tree("wnd[0]/shellcont/shell", simple_nodes())), max_nodes=1)
    assert fetched == [0, 1]
    assert result["total_nodes"] == 5
    assert result["scan_limit_hit"] is True


def test_popup_above_first_popup_is_searched():
    main = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    top = FakeTree("wnd[2]/usr/shell", [N("T", "Top")])
    session = FakeSession({"wnd[0]": [main], "wnd[2]": [top]})
    assert _read(session)["tree_id"] == "wnd[2]/usr/shell"


def test_missing_get_parent_degrades_to_empty_path_and_level_from_control():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes(), broken_methods=("GetParent",))
    result = _read(dock(tree))
    assert result["skipped_nodes"] == 0
    assert all(n["path"] == [] for n in result["nodes"])
    assert {n["key"]: n["level"] for n in result["nodes"]}["          4"] == 2


def test_missing_flag_methods_degrade():
    tree = FakeTree(
        "wnd[0]/shellcont/shell",
        simple_nodes(),
        broken_methods=("IsFolderExpandable", "IsFolderExpanded", "GetHierarchyLevel"),
    )
    by_key = {n["key"]: n for n in _read(dock(tree))["nodes"]}
    assert by_key["          1"]["is_folder"] is True  # from GetNodeChildrenCount
    assert by_key["          2"]["is_folder"] is False
    assert by_key["          1"]["expanded"] is None
    assert by_key["          4"]["level"] == 2  # len(path)


def test_explicit_tree_id_that_is_not_a_tree_gives_clear_error():
    button = FakeContainer("wnd[0]/usr/btn", [])
    button.Type = "GuiButton"
    with pytest.raises(ValueError, match="not a tree control"):
        _read(FakeSession({"wnd[0]": [button]}), "wnd[0]/usr/btn")


def test_popup_without_tree_falls_through_to_main_window():
    main = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    session = FakeSession({"wnd[0]": [main], "wnd[1]": [FakeContainer("wnd[1]/usr", [])]})
    assert _read(session)["tree_id"] == "wnd[0]/shellcont/shell"


def test_walk_depth_limit_is_logged(caplog: pytest.LogCaptureFixture):
    inner: Any = FakeTree("wnd[0]/deep/shell", simple_nodes())
    for i in range(20):
        inner = FakeContainer(f"wnd[0]/c{i}", [inner])
    with caplog.at_level(logging.DEBUG, logger=_tree_helpers.logger.name):
        assert _tree_helpers.find_tree_shells(FakeSession({"wnd[0]": [inner]})) == []
    assert "depth limit" in caplog.text


def test_node_cap_truncates_and_reports_total():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    result = _read(dock(tree), max_nodes=3)
    assert result["truncated"] is True
    assert result["returned_nodes"] == 3
    assert len(result["nodes"]) == 3
    assert result["total_nodes"] == 5


def test_exact_cap_is_not_truncated():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    result = _read(dock(tree), max_nodes=5)
    assert result["truncated"] is False
    assert result["returned_nodes"] == 5


def test_search_is_case_insensitive_with_ancestor_path_and_never_expands():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    result = _read(dock(tree), search="ALPHA")
    assert [n["text"] for n in result["nodes"]] == ["Child Alpha", "Grandchild alpha-two"]
    assert result["nodes"][1]["path"] == ["Root", "Child Beta"]
    assert not tree.calls


def test_search_restricted_to_column():
    nodes = [
        N("A", "Cluster", items={"C1": "Cluster", "C2": "Display"}),
        N("B", "Display view", items={"C1": "Display view", "C2": "Maintain"}),
    ]
    tree = FakeTree("wnd[0]/shellcont/shell", nodes, tree_type=2, columns={"C1": "Name", "C2": "Action"})
    assert [n["key"] for n in _read(dock(tree), search="display")["nodes"]] == ["A", "B"]
    assert [n["key"] for n in _read(dock(tree), search="display", column="C2")["nodes"]] == ["A"]


def test_search_column_validation():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    with pytest.raises(ValueError, match="pass search"):
        _read(dock(tree), column="C1")
    with pytest.raises(ValueError, match="not a column"):
        _read(dock(tree), search="x", column="C1")


def test_search_match_cap_and_scanned_nodes():
    nodes = [N(f"{i}", f"match {i}") for i in range(10)]
    tree = FakeTree("wnd[0]/shellcont/shell", nodes)
    result = _read(dock(tree), search="match", max_nodes=4)
    assert result["returned_nodes"] == 4
    assert result["truncated"] is True
    assert result["scanned_nodes"] == 4
    assert result["total_nodes"] == 10
    assert not tree.calls


def test_root_key_restricts_to_descendants():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    result = _read(dock(tree), root_key="          1")
    assert [n["text"] for n in result["nodes"]] == ["Child Alpha", "Child Beta", "Grandchild alpha-two"]


def test_root_key_unknown_lists_valid_keys():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    with pytest.raises(ValueError, match="valid keys"):
        _read(dock(tree), root_key="nope")


def test_autodiscovery_finds_tree_in_docking_container():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    assert _read(dock(tree))["tree_id"] == "wnd[0]/shellcont/shell"


def test_autodiscovery_no_tree_raises():
    with pytest.raises(ValueError, match="no tree control"):
        _read(FakeSession({"wnd[0]": [FakeContainer("wnd[0]/usr", [])]}))


def test_autodiscovery_two_trees_lists_both_ids():
    t1 = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    t2 = FakeTree("wnd[0]/usr/cntlOTHER/shellcont/shell", simple_nodes())
    session = FakeSession({"wnd[0]": [FakeContainer("wnd[0]/shellcont", [t1]), FakeContainer("wnd[0]/usr", [t2])]})
    with pytest.raises(ValueError, match="trees found") as excinfo:
        _read(session)
    assert "wnd[0]/shellcont/shell" in str(excinfo.value)
    assert "wnd[0]/usr/cntlOTHER/shellcont/shell" in str(excinfo.value)


def test_explicit_tree_id_wins_over_discovery():
    t1 = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    t2 = FakeTree("wnd[0]/usr/shell", [N("X", "Only")])
    session = FakeSession({"wnd[0]": [t1, t2]})
    result = _read(session, "wnd[0]/usr/shell")
    assert [n["text"] for n in result["nodes"]] == ["Only"]


def test_unknown_explicit_tree_id_is_runtime_error():
    with pytest.raises(RuntimeError, match="not found"):
        _read(FakeSession({"wnd[0]": []}), "wnd[0]/usr/missing")


def test_popup_tree_preferred_over_main_window_tree():
    main = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    popup = FakeTree("wnd[1]/usr/shell", [N("P", "Popup node")])
    session = FakeSession({"wnd[0]": [main], "wnd[1]": [popup]})
    result = _read(session)
    assert result["tree_id"] == "wnd[1]/usr/shell"
    assert result["nodes"][0]["text"] == "Popup node"


def test_per_node_com_error_is_skipped_and_counted():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes(), broken_keys=("          3",))
    result = _read(dock(tree))
    assert result["skipped_nodes"] == 1
    assert "Child Beta" not in [n["text"] for n in result["nodes"]]
    assert result["returned_nodes"] == 4


@pytest.mark.parametrize("bad", [0, 5000, -1])
def test_max_nodes_out_of_range_rejected(bad: int):
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    with pytest.raises(ValueError, match="max_nodes"):
        _read(dock(tree), max_nodes=bad)


def test_non_ascii_text_and_padded_keys_preserved():
    nodes = [N("  K  7 ", "Währungen für Größe — 日本語", expandable=True)]
    tree = FakeTree("wnd[0]/shellcont/shell", nodes)
    node = _read(dock(tree))["nodes"][0]
    assert node["key"] == "  K  7 "
    assert node["text"] == "Währungen für Größe — 日本語"


def test_model_round_trip():
    raw = _read(dock(FakeTree("wnd[0]/shellcont/shell", simple_nodes())), max_nodes=2)
    model = TreeReadResult(
        tree_id=raw["tree_id"],
        tree_type=raw["tree_type"],
        columns=[TreeColumn(**c) for c in raw["columns"]],
        nodes=[TreeNode(**n) for n in raw["nodes"]],
        total_nodes=raw["total_nodes"],
        returned_nodes=raw["returned_nodes"],
        scanned_nodes=raw["scanned_nodes"],
        skipped_nodes=raw["skipped_nodes"],
        truncated=raw["truncated"],
        scan_limit_hit=raw["scan_limit_hit"],
    )
    assert TreeReadResult.model_validate_json(model.model_dump_json()) == model
    assert model.success is True


# ---------------------------------------------------------------------------
# Tool level
# ---------------------------------------------------------------------------

_PATCH_GET_BACKEND = "sapguimcp.tools.tree_tools.get_backend"


def _tree_mcp() -> FastMCP:
    """A private server with only the tree tools (the global one registers per configured backend)."""
    local = FastMCP("tree-test")
    register_tree_tools(local)
    return local


class _InlineCom:
    async def run(self, fn, **kwargs):
        assert kwargs == {"retry_server_fault": True}
        return fn()


@pytest.mark.anyio
async def test_tool_reads_tree_via_desktop_backend():
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    session = dock(tree)
    backend = DesktopBackend(com_thread=_InlineCom())
    backend.require_session = lambda: session  # type: ignore[method-assign]
    with patch(_PATCH_GET_BACKEND, new=AsyncMock(return_value=backend)):
        async with Client(_tree_mcp()) as client:
            raw = await client.call_tool("sap_tree_read", {"search": "beta"})
    data = json.loads(raw.content[0].text)
    assert data["success"] is True
    assert [n["text"] for n in data["nodes"]] == ["Child Beta"]
    assert not tree.calls


@pytest.mark.anyio
async def test_tool_maps_value_error_to_failure():
    session = FakeSession({"wnd[0]": []})
    backend = DesktopBackend(com_thread=_InlineCom())
    backend.require_session = lambda: session  # type: ignore[method-assign]
    with patch(_PATCH_GET_BACKEND, new=AsyncMock(return_value=backend)):
        async with Client(_tree_mcp()) as client:
            raw = await client.call_tool("sap_tree_read", {})
    data = json.loads(raw.content[0].text)
    assert data["success"] is False
    assert "no tree control" in data["error"]


@pytest.mark.anyio
async def test_registration_exposes_tree_tools_with_read_only_annotation():
    async with Client(_tree_mcp()) as client:
        tools = {t.name: t for t in await client.list_tools()}
    assert "sap_tree_context_menu" in tools
    assert "sap_tree_read" in tools
    ann = tools["sap_tree_read"].annotations
    assert ann is not None
    assert ann.readOnlyHint is True
    assert ann.destructiveHint is False


def test_root_key_beyond_scan_ceiling_that_does_not_exist_is_rejected(monkeypatch: pytest.MonkeyPatch):
    """Real SAP GUI returns "" for an unknown key; that must not pass as an existing key beyond the prefix."""
    monkeypatch.setattr(_tree_helpers, "MAX_SCAN_NODES", 3)
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    with pytest.raises(ValueError, match="not found"):
        _read(dock(tree), root_key="no such key")


def test_root_key_beyond_scan_ceiling_that_exists_is_accepted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_tree_helpers, "MAX_SCAN_NODES", 3)
    tree = FakeTree("wnd[0]/shellcont/shell", simple_nodes())
    result = _read(dock(tree), root_key="          5")  # the 5th node is past the 3-key prefix
    assert result["scan_limit_hit"] is True


def test_root_key_beyond_scan_ceiling_in_a_column_tree_with_empty_labels_is_accepted(monkeypatch: pytest.MonkeyPatch):
    """Column trees (SPRO IMG) keep GetNodeTextByKey empty; the existence probe must use the TEXT item too."""
    monkeypatch.setattr(_tree_helpers, "MAX_SCAN_NODES", 2)
    nodes = [
        N("R1", "", expandable=True, expanded=True, items={"TEXT": "One"}),
        N("R2", "", expandable=True, expanded=True, items={"TEXT": "Two"}),
        N("R3", "", expandable=True, expanded=True, items={"TEXT": "Three"}),
        N("C3", "", parent="R3", items={"TEXT": "Child of three"}),
    ]
    tree = FakeTree("wnd[0]/usr/tree", nodes, tree_type=2, columns={"TEXT": ""})
    session = FakeSession({"wnd[0]": [tree]})
    assert _read(session, root_key="R3")["scan_limit_hit"] is True
    with pytest.raises(ValueError, match="not found"):
        _read(session, root_key="NO_SUCH")
