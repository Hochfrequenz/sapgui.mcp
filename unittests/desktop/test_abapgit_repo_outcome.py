"""Tests for what ``sap_abapgit_pull(repo=...)`` makes of a status that names a repository (#1228)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from sapguimcp.models.sap_results import StatusBarInfo
from sapguimcp.tools import abapgit_tools
from sapguimcp.tools.abapgit_tools import _abapgit_pull_via_api
from unittests.desktop.test_abapgit_package import _backend

if TYPE_CHECKING:
    from sapguimcp.models.abapgit_models import AbapGitActionResult

pytestmark = pytest.mark.usefixtures("lang_de")

URL = "https://github.com/org/MY-PROJECT"


@pytest.fixture(autouse=True)
def _no_settings_credentials():
    with patch.object(
        abapgit_tools, "get_settings", return_value=SimpleNamespace(abapgit_pat=None, github_pat=None, github_user=None)
    ):
        yield


async def _pull(repo: str, status: str, **kwargs: Any) -> AbapGitActionResult:
    backend = _backend(StatusBarInfo(type="S", message=status))
    return await _abapgit_pull_via_api(backend, repo, "TRK1", None, None, **kwargs)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("repo", "status"),
    [
        ("MY_REPO", "Pull successful: SOMETHING_ELSE"),
        ("MY_REPO", "Pull successful: MY_REP"),
        ("/ABC/NAME", "Pull successful: /ABC/OTHER"),
        # reports without TOTAL match `repo` as a substring of the name and take the first hit
        ("MY_REPO", "Pull successful: MY_REPO_2"),
        ("MY", "Pull successful: MY_REPO"),
        ("BEYOND_THE_CUT", "Pull successful: " + "N" * 50),
    ],
)
async def test_a_status_naming_another_repository_is_no_success(repo: str, status: str) -> None:
    result = await _pull(repo, status)
    shown = status.removeprefix("Pull successful: ")
    assert not result.success
    assert result.repo_name == repo
    for fragment in (
        repr(repo),
        f"{shown!r} was probably pulled",
        f"sap_abapgit_list_repos(name={shown!r})",
        "If it is the one you wanted, no second call is needed",
        "do not repeat this call",
        "Update Z_ABAPGIT_PULL_MCP_SHORTCUT",
        "in abapGit",
    ):
        assert fragment in (result.error or "")
    # the report that answered takes the first hit: neither a full name nor a key selects exactly there
    assert "full name" not in (result.error or "")
    assert "key" not in (result.error or "")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("repo", "status"),
    [
        ("my_repo", "Pull successful: MY_REPO"),
        ("MyRepo", "Pull successful: My Repo"),
        ("N" * 60, "Pull successful: " + "N" * 50),
        (URL, "Pull successful: MY-PROJECT"),
        (URL + ".git", "Pull successful: my-project"),
        (URL + "/", "Pull successful: MY-PROJECT"),
        (URL + ".GIT/", "Pull successful: MY-PROJECT"),
        ("MY_REPO", "Pull completed. Status: something"),
    ],
)
async def test_the_same_repository_is_a_plain_success(repo: str, status: str) -> None:
    backend = _backend(StatusBarInfo(type="S", message=status))
    result = await _abapgit_pull_via_api(backend, repo, "TRK1", None, None)
    assert result.success, result.error
    assert result.repo_name == repo
    assert result.message in (status, f"Pull completed. Status: {status}")


@pytest.mark.anyio
async def test_a_url_against_another_name_stays_a_success_with_a_note() -> None:
    status = "Pull successful: Renamed in SAP"
    result = await _pull(URL, status)
    assert result.success, result.error
    assert result.repo_name == URL
    for fragment in (
        "Check what was pulled",
        repr(URL),
        "sap_abapgit_list_repos(name='Renamed in SAP')",
        "last pull time",
        status,
    ):
        assert fragment in (result.message or "")
    assert "substring" not in (result.message or "")


async def _branch_pull(repo: str, status: str, screen: str) -> AbapGitActionResult:
    backend = _backend(StatusBarInfo(type="S", message=status))
    with patch.object(abapgit_tools, "_read_report_screen", AsyncMock(return_value=screen)):
        return await _abapgit_pull_via_api(backend, repo, "TRK1", None, None, branch="feature/x")


ECHO = "BRANCH~refs/heads/feature/x"
ECHOED = "Pull successful: branch=refs/heads/feature/x repo="


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "screen"),
    [
        ("Pull successful: MY_REPO_2", ""),  # an old report ignores P_BRANCH and writes no BRANCH~ line
        (ECHOED + "MY_REPO_2", ECHO),
    ],
)
async def test_another_name_is_a_failure_with_and_without_a_confirmed_branch(status: str, screen: str) -> None:
    result = await _branch_pull("MY_REPO", status, screen)
    assert not result.success
    assert "'MY_REPO_2' was probably pulled" in (result.error or "")
    assert ("did not confirm branch" in (result.error or "")) is (screen == "")


@pytest.mark.anyio
async def test_the_note_on_a_url_survives_an_unconfirmed_branch() -> None:
    result = await _branch_pull(URL, "Pull successful: Renamed in SAP", "")
    assert not result.success
    assert "did not confirm branch" in (result.error or "")
    assert "'Renamed in SAP'" in (result.error or "")


@pytest.mark.anyio
async def test_a_name_cut_in_a_branch_status_is_no_failure() -> None:
    name = "A_VERY_LONG_REPOSITORY_NAME_THAT_GETS_CUT"
    result = await _branch_pull(name, (ECHOED + name)[:73], ECHO)
    assert result.success, result.error
