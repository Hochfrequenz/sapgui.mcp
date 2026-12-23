"""Tests for what ``sap_abapgit_pull(repo=...)`` makes of a status that names a repository (#1228)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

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
    ],
)
async def test_a_status_naming_another_repository_is_no_success(repo: str, status: str) -> None:
    result = await _pull(repo, status)
    shown = status.removeprefix("Pull successful: ")
    assert not result.success
    assert result.repo_name == repo
    for fragment in (repr(repo), repr(shown), "A pull may have happened"):
        assert fragment in (result.error or "")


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
@pytest.mark.parametrize(
    ("repo", "shown"),
    [
        ("MY", "MY_REPO"),  # an old report matches substrings and takes the first hit
        ("MY_REPO", "MY_REPO_2"),
        (URL, "Renamed in SAP"),
        ("BEYOND_THE_CUT", "N" * 50),
    ],
)
async def test_an_undecidable_name_stays_a_success_and_asks_to_check(repo: str, shown: str) -> None:
    result = await _pull(repo, f"Pull successful: {shown}")
    assert result.success, result.error
    assert result.repo_name == repo
    for fragment in ("Check what was pulled", repr(repo), repr(shown), f"Pull successful: {shown}"):
        assert fragment in (result.message or "")


@pytest.mark.anyio
async def test_another_name_is_reported_even_if_the_branch_is_not_confirmed() -> None:
    result = await _pull("MY_REPO", "Pull successful: SOMETHING_ELSE", branch="feature/x")
    assert not result.success
    assert "'SOMETHING_ELSE'" in (result.error or "")
