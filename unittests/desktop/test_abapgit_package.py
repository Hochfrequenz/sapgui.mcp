"""Tests for pulling by ABAP package with ``sap_abapgit_pull(package=...)``."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sapguimcp.backend.desktop import DesktopBackend
from sapguimcp.models.sap_results import StatusBarInfo
from sapguimcp.tools import abapgit_tools
from sapguimcp.tools.abapgit_tools import _abapgit_pull_via_api

if TYPE_CHECKING:
    from sapguimcp.models.abapgit_models import AbapGitActionResult

pytestmark = pytest.mark.usefixtures("lang_de")

OK = StatusBarInfo(type="S", message="Pull successful: MY_REPO")


@pytest.fixture(autouse=True)
def _no_settings_credentials():
    with patch.object(
        abapgit_tools, "get_settings", return_value=SimpleNamespace(abapgit_pat=None, github_pat=None, github_user=None)
    ):
        yield


def _row(name: str, package: str, key: str | None = "000000000001", url: str | None = None, offline: str = "") -> str:
    url = f"https://github.com/org/{name}" if url is None else url
    fields = [name, url, package, "refs/heads/main", "", "", offline]
    if key is not None:
        fields.append(key)
    return "~".join(fields)


def _listing(*rows: str, total: int | None = -1) -> str:
    header = [] if total is None else [f"TOTAL~{len(rows) if total == -1 else total}"]
    return "\n".join([*header, *rows])


REPO = _row("MY_REPO", "Z_FOO", "000000000012")
OTHER = _row("OTHER", "Z_BAR", "000000000013")


def _backend(status: StatusBarInfo, list_status: StatusBarInfo | None = None) -> Any:
    """A backend whose status bar is empty after every OK-code and shows ``status`` after F8 of a pull."""
    backend = MagicMock(spec=DesktopBackend)
    sent: list[str] = []
    executed: list[bool] = [False]

    async def enter(command: str) -> Any:
        sent.append(command)
        executed[0] = False
        return SimpleNamespace(success=True, error=None)

    async def press(_key: str) -> None:
        executed[0] = True

    async def status_bar() -> StatusBarInfo:
        if not executed[0]:
            return StatusBarInfo(type="none", message="")
        if "P_ACTION=LIST" in sent[-1]:
            return list_status or StatusBarInfo(type="none", message="")
        return status

    backend.enter_transaction = AsyncMock(side_effect=enter)
    backend.press_key = AsyncMock(side_effect=press)
    backend.get_status_bar = AsyncMock(side_effect=status_bar)
    backend.wait = AsyncMock()
    backend.wait_for_ready = AsyncMock()
    backend.check_popup = AsyncMock(return_value=None)
    backend.require_session = MagicMock(return_value=MagicMock())
    backend.sent = sent
    return backend


def _pulls(backend: Any) -> list[str]:
    """The OK-codes that were sent to pull something (everything but the LIST command)."""
    return [command for command in backend.sent if "P_ACTION=LIST" not in command]


async def _pull(
    raw: str, status: StatusBarInfo = OK, problems: list[str] | None = None, **kwargs: Any
) -> tuple[AbapGitActionResult, Any]:
    backend = _backend(status)

    async def read(_: Any, read_problems: list[str]) -> str:
        read_problems.extend(problems or [])
        return raw

    kw: dict[str, Any] = {"repo": None, "trkorr": "TRK1", "username": None, "pat": None, "package": "Z_FOO"}
    kw.update(kwargs)
    with patch.object(abapgit_tools, "_read_report_screen", side_effect=read):
        result = await _abapgit_pull_via_api(backend, **kw)
    return result, backend


def _assert_nothing_pulled(result: AbapGitActionResult, backend: Any, *fragments: str) -> None:
    assert not result.success
    assert not _pulls(backend)
    for fragment in (*fragments, "Nothing was pulled"):
        assert fragment in (result.error or "")


# --- the one match --------------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_single_match_is_pulled_by_its_key_and_the_result_names_it() -> None:
    result, backend = await _pull(_listing(REPO, OTHER))
    assert result.success, result.error
    assert _pulls(backend) == ["/nZ_ABAPGIT_PULL_MCP P_KEY=000000000012; P_TRKORR=TRK1;"]
    assert result.repo_name == "MY_REPO"
    assert "package Z_FOO" in (result.message or "")
    assert "'MY_REPO' (key 000000000012)" in (result.message or "")
    assert "Pull successful: MY_REPO" in (result.message or "")


@pytest.mark.anyio
async def test_package_case_is_ignored_as_sap_does() -> None:
    result, backend = await _pull(_listing(REPO, OTHER), package="z_foo")
    assert result.success, result.error
    assert len(_pulls(backend)) == 1


@pytest.mark.anyio
async def test_namespace_package_is_accepted() -> None:
    result, _ = await _pull(_listing(_row("MY_REPO", "/ABC/PKG")), package="/ABC/PKG")
    assert result.success, result.error


def _success(message: str) -> StatusBarInfo:
    return StatusBarInfo(type="S", message=message)


LONG_NAME = "N" * 60


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "status"),
    [
        ("MY_REPO", "Pull successful: SOMETHING_ELSE"),
        ("MY_REPO", "Pull successful: MY_REPO_2"),
        ("MY_REPO", "Pull successful: MY_REP"),  # short and complete: a different repository
        (LONG_NAME, "Pull successful: " + "N" * 49 + "X"),
    ],
)
async def test_a_status_that_names_another_repository_is_not_a_success(name: str, status: str) -> None:
    result, _ = await _pull(_listing(_row(name, "Z_FOO")), _success(status))
    assert not result.success
    shown = status.removeprefix("Pull successful: ")
    for fragment in (repr(name), repr(shown), "may have been pulled"):
        assert fragment in (result.error or "")
    assert "Nothing was pulled" not in (result.error or "")
    assert result.repo_name == name  # the description: it names the chosen repository


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "status"),
    [
        ("MY_REPO", "Pull successful: my_repo"),
        ("My Repo", "Pull successful: My Repo"),
        (LONG_NAME, "Pull successful: " + "N" * 50),  # the report cuts a field at 50 characters
        (LONG_NAME, "Pull successful: branch=refs/heads/feature/x repo=" + "n" * 23),  # cut by the status bar
        ("MY_REPO", "Pull successful: branch=refs/heads/very/long/br"),  # cut before the name
    ],
)
async def test_a_cut_or_differently_cased_name_is_still_the_chosen_one(name: str, status: str) -> None:
    result, _ = await _pull(_listing(_row(name, "Z_FOO")), _success(status))
    assert result.success, result.error
    assert result.repo_name == name


@pytest.mark.anyio
async def test_without_a_key_the_unique_url_is_sent() -> None:
    result, backend = await _pull(_listing(_row("MY_REPO", "Z_FOO", None), _row("OTHER", "Z_BAR", None)))
    assert result.success, result.error
    assert _pulls(backend) == ["/nZ_ABAPGIT_PULL_MCP P_REPO=https://github.com/org/MY_REPO; P_TRKORR=TRK1;"]
    assert result.repo_name == "MY_REPO"


@pytest.mark.anyio
async def test_without_a_key_a_shared_url_falls_back_to_the_unique_name() -> None:
    url = "https://github.com/org/shared"
    raw = _listing(_row("MY_REPO", "Z_FOO", None, url), _row("OTHER", "Z_BAR", None, url + ".git/"))
    result, backend = await _pull(raw)
    assert result.success, result.error
    assert _pulls(backend) == ["/nZ_ABAPGIT_PULL_MCP P_REPO=MY_REPO; P_TRKORR=TRK1;"]


@pytest.mark.anyio
async def test_without_a_key_and_without_a_unique_name_or_url_nothing_is_pulled() -> None:
    url = "https://github.com/org/shared"
    raw = _listing(_row("MY_REPO", "Z_FOO", None, url), _row("my_repo", "Z_BAR", None, url))
    result, backend = await _pull(raw)
    _assert_nothing_pulled(result, backend, "Z_FOO", "key")


@pytest.mark.anyio
async def test_the_same_key_twice_in_the_list_pulls_nothing() -> None:
    result, backend = await _pull(_listing(REPO, _row("OTHER", "Z_BAR", "000000000012")))
    _assert_nothing_pulled(result, backend, "000000000012")


async def _pull_with_branch(raw: str, branch: str) -> Any:
    backend = _backend(StatusBarInfo(type="S", message=f"Pull successful: branch=refs/heads/{branch} repo=AB"))
    screens = [raw, f"BRANCH~refs/heads/{branch}"]
    with patch.object(abapgit_tools, "_read_report_screen", AsyncMock(side_effect=screens)):
        await _abapgit_pull_via_api(backend, None, "TRK1", None, None, branch=branch, package="Z_FOO")
    return backend


@pytest.mark.anyio
async def test_without_a_key_the_unique_name_is_sent_if_the_url_makes_the_command_too_long() -> None:
    backend = await _pull_with_branch(_listing(_row("MY_REPO", "Z_FOO", None)), "b" * 185)
    assert _pulls(backend) == [f"/nZ_ABAPGIT_PULL_MCP P_REPO=MY_REPO; P_BRANCH={'b' * 185}; P_TRKORR=TRK1;"]


@pytest.mark.anyio
async def test_a_name_shorter_than_a_key_is_not_refused_before_the_list_is_read() -> None:
    # P_REPO=AB fits into the command, P_KEY=<12 digits> would not
    backend = await _pull_with_branch(_listing(_row("AB", "Z_FOO", None)), "b" * 190)
    assert _pulls(backend) == [f"/nZ_ABAPGIT_PULL_MCP P_REPO=AB; P_BRANCH={'b' * 190}; P_TRKORR=TRK1;"]


@pytest.mark.anyio
async def test_a_too_long_url_does_not_fall_back_to_a_shared_name() -> None:
    raw = _listing(_row("MY_REPO", "Z_FOO", None), _row("my_repo", "Z_BAR", None, "https://github.com/org/x"))
    backend = await _pull_with_branch(raw, "b" * 185)
    assert not _pulls(backend)


# --- no match, several matches, offline -----------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("package", ["Z_FO", "Z_FOO_SUB", "FOO"])
async def test_only_the_whole_package_matches(package: str) -> None:
    result, backend = await _pull(_listing(REPO, OTHER), package=package)
    _assert_nothing_pulled(result, backend, f"No online repository is registered for package {package}", "sub-package")
    assert result.repo_name == f"package {package}"


@pytest.mark.anyio
async def test_empty_list_pulls_nothing() -> None:
    result, backend = await _pull(_listing())
    _assert_nothing_pulled(result, backend, "No online repository")


@pytest.mark.anyio
async def test_several_matches_are_listed_and_nothing_is_pulled() -> None:
    result, backend = await _pull(_listing(REPO, _row("SECOND", "Z_FOO", None)))
    _assert_nothing_pulled(
        result,
        backend,
        "2 repositories",
        "name='MY_REPO', package='Z_FOO', key=000000000012",
        "name='SECOND', package='Z_FOO', key=unknown",
    )


@pytest.mark.anyio
async def test_a_long_candidate_list_is_cut_and_says_so() -> None:
    rows = [_row(f"R{i}", "Z_FOO", f"{i:012d}") for i in range(1, 14)]
    result, backend = await _pull(_listing(*rows))
    _assert_nothing_pulled(result, backend, "13 repositories", "3 more")


@pytest.mark.anyio
async def test_offline_repository_is_never_pulled() -> None:
    result, backend = await _pull(_listing(_row("MY_REPO", "Z_FOO", url="", offline="X"), OTHER))
    _assert_nothing_pulled(result, backend, "offline")


@pytest.mark.anyio
async def test_offline_repository_beside_an_online_one_is_left_alone() -> None:
    offline = _row("OFF", "Z_FOO", "000000000099", url="", offline="X")
    result, backend = await _pull(_listing(offline, REPO))
    assert result.success, result.error
    assert "P_KEY=000000000012" in _pulls(backend)[0]


# --- the list cannot be trusted -------------------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("raw", "problems", "fragment"),
    [
        (_listing(REPO, total=2), None, "incomplete"),
        (_listing(REPO), ["gap while stitching line 3"], "could not be read reliably"),
        # an online repository without URL is counted by the report but cannot be listed: it may share the package
        (_listing(REPO, "X~~Z_FOO~refs/heads/main~~~"), None, "cannot be listed"),
        (_listing(REPO, total=None), None, "TOTAL"),
        ("", None, "TOTAL"),
        # a "~" in a name shifts every field of the row
        (_listing(REPO, "a~b~https://github.com/org/x~Z_FOO~refs/heads/main~~someone~~000000000014"), None, "garbled"),
        (_listing(REPO, "a~b~https://github.com/org/x~Z_FOO~refs/heads/main~~someone~"), None, "garbled"),
        # report versions with TOTAL but without the key field: a never-pulled "a~b" has 8 fields
        (_listing(REPO, "a~b~https://github.com/org/x~Z_FOO~refs/heads/main~~~"), None, "garbled"),
        # a cut key
        (_listing(REPO, _row("X", "Z_BAR", "0000000")), None, "garbled"),
    ],
)
async def test_an_unverified_list_pulls_nothing(raw: str, problems: list[str] | None, fragment: str) -> None:
    result, backend = await _pull(raw, problems=problems)
    _assert_nothing_pulled(result, backend, fragment)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "damaged",
    [
        "MY_REPO~https://github.com/org/MY_REPO~Z_FOO~refs/heads/main",
        "MY_REPO~https://github.com/org/MY_REPO~Z_FOO~refs/heads/main~",
        "MY_REPO~https://github.com/org/MY_REPO~Z_FOO~refs/heads/main~~someone",
    ],
)
async def test_a_truncated_row_is_not_a_pull_target(damaged: str) -> None:
    result, backend = await _pull(_listing(damaged, OTHER))
    _assert_nothing_pulled(result, backend, "garbled")


@pytest.mark.anyio
async def test_a_truncated_row_of_another_package_pulls_nothing_either() -> None:
    result, backend = await _pull(_listing(REPO, "X~https://github.com/org/X~Z_FO~refs/heads/main"))
    _assert_nothing_pulled(result, backend, "garbled")


@pytest.mark.anyio
async def test_a_row_shorter_than_the_header_is_truncated() -> None:
    # a report with the key writes 8 fields in every line, the header included: 7 fields mean the key was cut off
    rows = [_row("MY_REPO", "Z_FOO", None), OTHER]
    result, backend = await _pull("\n".join(["TOTAL~2~~~~~~", *rows]))
    _assert_nothing_pulled(result, backend, "garbled")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("header", "key"),
    [("TOTAL~1~~~~~", None), ("TOTAL~1~~~~~~", "000000000012"), ("TOTAL~1~~~~~", "000000000012")],
)
async def test_complete_rows_of_all_report_versions_are_accepted(header: str, key: str | None) -> None:
    result, backend = await _pull(f"{header}\n{_row('MY_REPO', 'Z_FOO', key)}")
    assert result.success, result.error
    assert len(_pulls(backend)) == 1


@pytest.mark.anyio
async def test_a_failing_list_read_pulls_nothing() -> None:
    backend = _backend(OK)
    with patch.object(abapgit_tools, "_read_report_screen", AsyncMock(side_effect=RuntimeError("boom"))):
        result = await _abapgit_pull_via_api(backend, None, "TRK1", None, None, package="Z_FOO")
    _assert_nothing_pulled(result, backend, "boom")


@pytest.mark.anyio
async def test_a_list_without_total_header_asks_for_an_update_and_not_for_repo() -> None:
    result, backend = await _pull(_listing(REPO, total=None))
    _assert_nothing_pulled(result, backend, "Update Z_ABAPGIT_PULL_MCP_SHORTCUT")
    assert "repo=" not in (result.error or "")
    assert "pass repo" not in (result.error or "")
    assert ".." not in (result.error or "")


@pytest.mark.anyio
async def test_an_unlistable_repository_points_to_pull_by_key() -> None:
    result, backend = await _pull(_listing(REPO, "X~~Z_BAR~refs/heads/main~~~"))
    _assert_nothing_pulled(result, backend, "pass key")
    assert ".." not in (result.error or "")


@pytest.mark.anyio
async def test_an_incomplete_list_does_not_claim_to_return_repositories() -> None:
    result, backend = await _pull(_listing(REPO, total=2))
    _assert_nothing_pulled(result, backend, "incomplete")
    assert "are returned" not in (result.error or "")


@pytest.mark.anyio
async def test_a_skipped_offline_repository_is_mentioned() -> None:
    offline = _row("OFF", "Z_FOO", "000000000099", url="", offline="X")
    with_offline, _ = await _pull(_listing(offline, REPO))
    without, _ = await _pull(_listing(REPO))
    assert "offline repository of the same package was skipped" in (with_offline.message or "")
    assert "offline" not in (without.message or "")


# --- another name than the chosen one (#1231) ------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("key", "selector"),
    [("000000000012", "key='000000000012'"), (None, "repo='https://github.com/org/MY_REPO'")],
)
async def test_another_name_says_how_to_pull_the_chosen_one_exactly(key: str | None, selector: str) -> None:
    result, _ = await _pull(_listing(_row("MY_REPO", "Z_FOO", key)), _success("Pull successful: OTHER_ONE"))
    assert not result.success
    for fragment in ("no second call is needed", "list the repositories again", selector):
        assert fragment in (result.error or "")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "screen"),
    [
        ("Pull successful: OTHER_ONE", ""),  # no BRANCH~ line: the branch is not confirmed
        ("Pull successful: branch=refs/heads/feature/x repo=OTHER_ONE", "BRANCH~refs/heads/feature/x"),
    ],
)
async def test_another_name_is_kept_with_and_without_a_confirmed_branch(status: str, screen: str) -> None:
    backend = _backend(_success(status))
    with patch.object(abapgit_tools, "_read_report_screen", AsyncMock(side_effect=[_listing(REPO), screen])):
        result = await _abapgit_pull_via_api(backend, None, "TRK1", None, None, branch="feature/x", package="Z_FOO")
    assert not result.success
    assert result.repo_name == "MY_REPO"
    assert "'OTHER_ONE'" in (result.error or "")
    assert "may have been pulled" in (result.error or "")
    assert ("did not confirm branch" in (result.error or "")) is (screen == "")


# --- next steps (#1229) ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_several_matches_with_keys_say_to_pass_key() -> None:
    result, backend = await _pull(_listing(REPO, _row("SECOND", "Z_FOO", "000000000077")))
    _assert_nothing_pulled(result, backend, "Pass key")


@pytest.mark.anyio
async def test_several_matches_without_keys_do_not_ask_for_a_key() -> None:
    result, backend = await _pull(_listing(_row("A", "Z_FOO", None), _row("B", "Z_FOO", None)))
    _assert_nothing_pulled(result, backend, "Pass repo", "update Z_ABAPGIT_PULL_MCP_SHORTCUT")
    assert "Pass key" not in (result.error or "")


@pytest.mark.anyio
@pytest.mark.parametrize(("key", "step"), [("000000000012", "pass key"), (None, "pass repo")])
async def test_an_unlistable_repository_names_a_step_the_report_supports(key: str | None, step: str) -> None:
    row = _row("MY_REPO", "Z_FOO", key)
    result, backend = await _pull(_listing(row, "X~~Z_BAR~refs/heads/main~~~"))
    _assert_nothing_pulled(result, backend, step)


@pytest.mark.anyio
async def test_a_garbled_row_names_a_next_step() -> None:
    result, backend = await _pull(_listing(REPO, "a~b~https://github.com/org/x~Z_FOO~refs/heads/main~~~"))
    _assert_nothing_pulled(result, backend, "pass repo", "Rename")


@pytest.mark.anyio
async def test_an_incomplete_list_names_a_next_step() -> None:
    result, backend = await _pull(_listing(REPO, total=2))
    _assert_nothing_pulled(result, backend, "Retry", "pass repo")


@pytest.mark.anyio
async def test_an_unreliable_list_without_total_does_not_suggest_repo() -> None:
    result, backend = await _pull(_listing(REPO, total=None), problems=["gap while stitching line 3"])
    _assert_nothing_pulled(result, backend, "Retry", "update Z_ABAPGIT_PULL_MCP_SHORTCUT")
    assert "pass repo" not in (result.error or "").lower()


@pytest.mark.anyio
async def test_the_same_key_twice_and_an_offline_repository_name_a_next_step() -> None:
    twice, _ = await _pull(_listing(REPO, _row("OTHER", "Z_BAR", "000000000012")))
    assert "Pass repo" in (twice.error or "")
    offline, _ = await _pull(_listing(_row("OFF", "Z_FOO", url="", offline="X")))
    assert "ZIP" in (offline.error or "")


# --- selectors and input --------------------------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    "package",
    ["", " ", " Z_FOO", "Z_FOO ", "Z_FOO\n", "Z FOO", "Z_*", "Z_FO?", "Z%", "Z_FOO;P_REPO=X", "Z" * 31, "ZÄ"],
)
async def test_invalid_package_never_touches_sap(package: str) -> None:
    result, backend = await _pull(_listing(REPO), package=package)
    assert not result.success
    assert (result.error or "").startswith("Invalid package:")
    assert result.repo_name == "package"
    assert not backend.sent


@pytest.mark.anyio
@pytest.mark.parametrize(
    "others",
    [{"repo": "R"}, {"repo": ""}, {"key": "12"}, {"repo": "R", "key": "12"}],
)
async def test_package_together_with_another_selector_never_touches_sap(others: dict[str, str]) -> None:
    result, backend = await _pull(_listing(REPO), **others)
    assert not result.success
    assert "Give only one of repo, package or key" in (result.error or "")
    assert not backend.sent


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad",
    [{"branch": "a b"}, {"trkorr": "A;B"}, {"username": "a b", "pat": "tok"}, {"pat": "a;b"}],
)
async def test_other_invalid_input_is_rejected_before_the_list_is_read(bad: dict[str, str]) -> None:
    result, backend = await _pull(_listing(REPO), **bad)
    assert not result.success
    assert result.repo_name == "package Z_FOO"
    assert not backend.sent


# --- failures of the pull itself ------------------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["000000000012", None])
async def test_a_failed_pull_names_the_chosen_repository_and_suggests_package(key: str | None) -> None:
    status = StatusBarInfo(type="E", message="Transport required: provide P_TRKORR")
    result, _ = await _pull(_listing(_row("MY_REPO", "Z_FOO", key)), status, trkorr=None)
    assert not result.success
    assert result.repo_name == "MY_REPO"
    assert "'MY_REPO'" in (result.error or "")
    assert "sap_abapgit_pull(package=..., trkorr=" in (result.error or "")


@pytest.mark.anyio
async def test_a_branch_is_passed_on_and_confirmed() -> None:
    backend = _backend(StatusBarInfo(type="S", message="Pull successful: branch=refs/heads/feature/x repo=MY_REPO"))
    screens = [_listing(REPO), "BRANCH~refs/heads/feature/x"]
    with patch.object(abapgit_tools, "_read_report_screen", AsyncMock(side_effect=screens)):
        result = await _abapgit_pull_via_api(backend, None, "TRK1", None, None, branch="feature/x", package="Z_FOO")
    assert result.success, result.error
    assert result.branch == "refs/heads/feature/x"
    assert "P_KEY=000000000012; P_BRANCH=feature/x;" in _pulls(backend)[0]


# --- the registered tool --------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_tool_passes_package_on_and_labels_a_session_error() -> None:
    mcp = abapgit_tools.FastMCP("t")
    abapgit_tools.register_abapgit_tools(mcp)
    tool = await mcp.get_tool("sap_abapgit_pull")
    assert tool is not None
    assert "package" in tool.parameters["properties"]
    assert "package" not in tool.parameters.get("required", [])
    with patch.object(abapgit_tools, "get_backend", AsyncMock(side_effect=ValueError("nope"))):
        failed = await tool.fn(package="Z_FOO")
    assert (failed.success, failed.repo_name) == (False, "package Z_FOO")
    backend = _backend(OK)
    with (
        patch.object(abapgit_tools, "get_backend", AsyncMock(return_value=backend)),
        patch.object(abapgit_tools, "_read_report_screen", AsyncMock(return_value=_listing(REPO))),
    ):
        result = await tool.fn(package="Z_FOO")
    assert result.success, result.error
    assert result.repo_name == "MY_REPO"
