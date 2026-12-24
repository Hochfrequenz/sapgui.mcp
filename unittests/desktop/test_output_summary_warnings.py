"""The summary returned for ``output_file`` says which results have ``warnings`` (#1243)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import FastMCP

from sapguimcp import lang
from sapguimcp.models import SE24Entry, SE24Result, SE37Entry, SE37Result
from sapguimcp.models.slg1_models import SLG1LogListResult
from sapguimcp.tools.se24_tools import register_se24_tools
from sapguimcp.tools.se37_tools import register_se37_tools
from sapguimcp.tools.slg1_tools import register_slg1_tools

if TYPE_CHECKING:
    from pathlib import Path

_NOW = datetime(2026, 11, 18, tzinfo=UTC)


def _se37_entry(name: str, warnings: list[str]) -> SE37Entry:
    return SE37Entry(
        function_module=name,
        function_group=None,
        description="",
        package=None,
        is_rfc_enabled=False,
        import_parameters=[],
        export_parameters=[],
        changing_parameters=[],
        tables_parameters=[],
        exceptions=[],
        warnings=warnings,
        retrieved_at=_NOW,
    )


def _se24_entry(name: str, warnings: list[str]) -> SE24Entry:
    return SE24Entry(class_name=name, object_type="class", warnings=warnings, retrieved_at=_NOW)


async def _call(register: Any, name: str, module: str, batch: str, result: Any, **kwargs: Any) -> Any:
    mcp = FastMCP("test")
    register(mcp)
    tool = await mcp.get_tool(name)
    with (
        patch(f"{module}.get_backend", AsyncMock(return_value=MagicMock())),
        patch(f"{module}.{batch}", AsyncMock(return_value=result)),
        lang.use("DE"),
    ):
        return await tool.fn(**kwargs)


def _class_tool(kind: str) -> tuple[Any, str, str, str, Any, str]:
    if kind == "se37":
        return (
            register_se37_tools,
            "sap_se37_lookup",
            "sapguimcp.tools.se37_tools",
            "_lookup_batch_se37_desktop",
            lambda entries: SE37Result(entries=[_se37_entry(n, w) for n, w in entries], errors=[]),
            "function_modules",
        )
    return (
        register_se24_tools,
        "sap_se24_lookup",
        "sapguimcp.tools.se24_tools",
        "_lookup_batch_se24_desktop",
        lambda entries: SE24Result(entries=[_se24_entry(n, w) for n, w in entries], errors=[]),
        "classes",
    )


async def _summary(kind: str, entries: list[tuple[str, list[str]]], tmp_path: Path) -> dict[str, Any]:
    register, name, module, batch, result, parameter = _class_tool(kind)
    summary = await _call(
        register,
        name,
        module,
        batch,
        result(entries),
        output_file=str(tmp_path / "out.json"),
        **{parameter: [n for n, _ in entries]},
    )
    return summary.model_dump(mode="json")


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["se37", "se24"])
async def test_the_summary_names_every_entry_with_warnings(kind: str, tmp_path: Path) -> None:
    """All of them, also beyond the five sample entries."""
    entries = [(f"Z{i}", ["something is missing"] if i in (1, 6) else []) for i in range(7)]

    summary = await _summary(kind, entries, tmp_path)

    assert summary["entries_with_warnings"] == ["Z1", "Z6"]


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["se37", "se24"])
async def test_the_summary_without_warnings_keeps_its_keys(kind: str, tmp_path: Path) -> None:
    summary = await _summary(kind, [("Z1", [])], tmp_path)

    assert "entries_with_warnings" not in summary


async def _slg1_summary(warnings: list[str], tmp_path: Path) -> dict[str, Any]:
    result = SLG1LogListResult(logs=[], log_count=0, logs_truncated=False, warnings=warnings, retrieved_at=_NOW)
    summary = await _call(
        register_slg1_tools,
        "sap_slg1_lookup",
        "sapguimcp.tools.slg1_tools",
        "_slg1_lookup",
        result,
        object="*",
        output_file=str(tmp_path / "out.json"),
    )
    return summary.model_dump(mode="json")


@pytest.mark.anyio
async def test_the_slg1_summary_repeats_the_warnings(tmp_path: Path) -> None:
    summary = await _slg1_summary(["a column was not found"], tmp_path)

    assert summary["warnings"] == ["a column was not found"]


@pytest.mark.anyio
async def test_the_slg1_summary_without_warnings_keeps_its_keys(tmp_path: Path) -> None:
    assert "warnings" not in await _slg1_summary([], tmp_path)
