# pylint: disable=too-many-lines
"""
abapGit integration tools for SAP (SAP GUI for Windows).

This module provides:
- List: Enumerate all registered abapGit repositories and their metadata
- Pull: Fetch and apply changes from a remote git repository via Z_ABAPGIT_PULL_MCP
- SE38 Verification: Read ABAP report source code to verify pulls

The pull operation uses the Z_ABAPGIT_PULL_MCP transaction which calls the abapGit
ABAP API directly, avoiding fragile UI automation. The ABAP report source is
maintained in:
  https://github.com/Hochfrequenz/Z_ABAPGIT_PULL_MCP_SHORTCUT/blob/main/src/z_abapgit_pull_mcp_shortcut.prog.abap

If the Z_ABAPGIT_PULL_MCP transaction is not found, you need to create it in SAP.
The tool will provide a link to the source code.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import httpx
from fastmcp import FastMCP
from mcp.types import ToolAnnotations

from sapguimcp import lang
from sapguimcp.backend.manager import get_backend
from sapguimcp.lang import INVARIANT
from sapguimcp.models.abapgit_models import (
    AbapGitActionResult,
    AbapGitListResult,
    AbapGitRepoInfo,
    AbapGitRepoSummary,
)
from sapguimcp.models.config import get_settings
from sapguimcp.tools.sap_tools import _TRANSACTION_NOT_FOUND_MESSAGE

if TYPE_CHECKING:
    from collections.abc import Callable

    from sapguimcp.backend.desktop import DesktopBackend
    from sapguimcp.lang.schema import LanguagePack
    from sapguimcp.models.base import PopupInfo
    from sapguimcp.models.sap_results import StatusBarInfo


logger = logging.getLogger(__name__)

__all__ = ["parse_repo_list_output", "parse_repo_list_total", "register_abapgit_tools", "validate_github_pat"]


async def validate_github_pat(pat: str) -> tuple[bool, str]:
    """
    Validate a GitHub PAT by calling GET /user.

    Returns:
        (True, github_username) if the token is valid.
        (False, error_message) if the token is invalid or unreachable.
    """
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://api.github.com/user",
                headers={
                    "Authorization": f"token {pat}",
                    "User-Agent": "sapgui-mcp",
                },
                timeout=5.0,
            )
        if resp.status_code == 200:
            login = resp.json().get("login", "unknown")
            return True, login
        try:
            msg = resp.json().get("message", f"HTTP {resp.status_code}")
        except (ValueError, KeyError):  # non-JSON error responses (e.g. 502 proxy)
            msg = f"HTTP {resp.status_code}"
        return False, msg
    except (httpx.HTTPError, OSError) as exc:
        return False, f"GitHub API unreachable: {exc}"


# Helper Data Structures


@dataclass
class PullParams:
    """Parameters for pull operation after validation."""

    repo: str | None
    trkorr: str | None
    username: str | None
    pat: str | None
    tcode_with_params: str
    branch: str | None = None  # short name as sent in the OK-code
    expected_ref: str | None = None  # refs/heads/<branch>: what the report must echo
    key: str | None = None  # the 12-digit key as sent (pull by key); then repo is None
    label: str = ""  # the repo_name to report: the repo, or ``key <12 digits>``


# Error Detection Helpers

_TRANSPORT_REQUIRED_GUIDANCE = (
    "A transport request (TRKORR) is required for this pull. "
    "Look up an open transport request (e.g. via SE09/SE10) and "
    "retry: sap_abapgit_pull(repo=..., trkorr='<TRKORR>')"
)

_NO_TASK_GUIDANCE = (
    "The logged-in user has no modifiable task (Aufgabe) in the specified transport. "
    "Create a task under this transport in SE09, or use a different transport "
    "where you have a modifiable task."
)


def _is_transport_required_error(error_text: str) -> bool:
    """Check if an error message indicates a transport request is required."""
    return lang.universal().popup.abapgit_transport_required.contains(
        error_text
    ) or INVARIANT.abapgit_trkorr_hint.contains(error_text)


def _is_no_task_error(error_text: str) -> bool:
    """Check if an error message indicates the user has no task in the transport."""
    return lang.universal().popup.abapgit_no_task.contains(error_text)


def _is_transaction_not_found(status: StatusBarInfo, t: LanguagePack) -> bool:
    """Check if the status bar says the pull transaction does not exist.

    The desktop status bar carries the message ID (S# 343), which does not depend on the logon language. The text
    check stays until a live run shows the ID
    arrives after an OK-code entry too.
    """
    if (status.message_id, status.message_number) == _TRANSACTION_NOT_FOUND_MESSAGE:
        return True
    message = status.message or ""
    return t.common.not_found.contains(message) or t.common.does_not_exist.contains(message)


_CREDENTIALS_POPUP_NAME = "password_popup"

# The report passes the exception text as one MESSAGE ... WITH parameter, which is cut at 50 characters,
# so an English logon can end right after "PA". Only match that when the text ends there, so that other
# missing forms ("Could not find the form PAYMENT_X") do not get the credentials hint.
_CREDENTIALS_POPUP_CUT_ENGLISH = "could not find the form pa"

_CREDENTIALS_POPUP_GUIDANCE = (
    "abapGit tried to ask for credentials, most likely because the git host answered HTTP 401, and its "
    "password popup cannot be shown when abapGit is called through the API. "
    "Check that the token is valid and not expired (GitHub rejects an invalid token even for public "
    "repositories): the `pat` argument if you passed one (it takes precedence), otherwise ABAPGIT_PAT / "
    "GITHUB_PAT. Otherwise check that the SAP system can reach the git host."
)


def _is_credentials_popup_error(error_text: str) -> bool:
    """Check if an error message is abapGit's missing password popup (a rejected or missing login)."""
    lower = error_text.lower()
    return _CREDENTIALS_POPUP_NAME in lower or lower.rstrip(". ").endswith(_CREDENTIALS_POPUP_CUT_ENGLISH)


def _enrich_transport_error(error_text: str) -> str:
    """If the error is transport- or credentials-related, append actionable guidance."""
    if _is_credentials_popup_error(error_text):
        return f"{error_text.rstrip('. ')}. {_CREDENTIALS_POPUP_GUIDANCE}"
    if _is_transport_required_error(error_text):
        return f"{error_text.rstrip('. ')}. {_TRANSPORT_REQUIRED_GUIDANCE}"
    if _is_no_task_error(error_text):
        return f"{error_text.rstrip('. ')}. {_NO_TASK_GUIDANCE}"
    return error_text


async def _check_for_error_popup(backend: "DesktopBackend") -> str | None:
    """Check for SAP error popup dialog and extract message text."""
    try:
        text = await _check_for_error_popup_desktop(backend)
        if not text:
            return None
        popup = lang.universal().popup
        if not (popup.abapgit_error_keywords.contains(text) or INVARIANT.abapgit_error_words.contains(text)):
            return None
        lines = text.split("\n")
        message_lines = [
            line.strip() for line in lines if line.strip() and not popup.abapgit_button_labels.equals(line.strip())
        ]
        if message_lines:
            logger.info("Found error popup", extra={"popup_message": message_lines[0]})
            return " ".join(message_lines)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.debug("Checking for popup", extra={"error": str(e)})
    return None


async def _check_for_error_popup_desktop(backend: "DesktopBackend") -> str | None:
    """Check for error popup via check_popup (desktop backend)."""
    popup = await backend.check_popup()
    if popup is None:
        return None
    return popup.message


async def _read_screen_text_desktop(backend: "DesktopBackend") -> str:
    """The text to scan for errors on the desktop backend: the COM snapshot of the screen."""
    snapshot = await backend.get_snapshot()
    return str(snapshot)


async def _check_screen_for_errors(backend: "DesktopBackend", t: LanguagePack) -> str | None:
    """Check the entire screen for error indicators as a fallback."""
    try:
        body_text = await _read_screen_text_desktop(backend)
        body_lower = body_text.lower()

        for pattern in (*t.abapgit.screen_errors, *INVARIANT.abapgit_screen_errors):
            idx = body_lower.find(pattern.lower())
            if idx >= 0:
                start = max(0, idx - 50)
                end = min(len(body_text), idx + 150)
                context = " ".join(body_text[start:end].split())
                if context:
                    logger.info("Found error on screen", extra={"context": context[:100]})
                    return context
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.debug("Checking screen for errors", extra={"error": str(e)})
    return None


# Pull Parameter Validation


# Repository selector: an abapGit name (hyphens and dots allowed, "/NS/NAME" namespaces) or an https URL
# without userinfo, query or fragment. Allow-listed so that no OK-code separator can slip through.
_REPO_NAME_PATTERN = re.compile(r"[A-Za-z0-9_/.-]{1,255}")
_REPO_URL_PATTERN = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?/[A-Za-z0-9._/-]+")
_MAX_REPO_LENGTH = 255

# Cap for the whole OK-code. 255 is the cap from the implementation plan (#996), not a verified limit: the field
# accepted 1000 characters when set via scripting, but where it truncates on send was not measured.
_MAX_OKCODE_LENGTH = 255


def _display_value(value: str) -> str:
    """Render a rejected value for an error message; values that may carry credentials are not echoed."""
    return "<redacted>" if "@" in value else repr(value)


def _validate_repo_selector(repo: str) -> str | None:
    """Validate the repository name or URL. Returns an error message if invalid, None if OK."""
    if len(repo) > _MAX_REPO_LENGTH:
        shown = "<redacted>" if "@" in repo else f"{repo[:40]!r}..."
        return f"Invalid repository: {shown} is {len(repo)} characters long, maximum {_MAX_REPO_LENGTH}."
    valid = (
        not repo.startswith("-")
        and ".." not in repo.split("/")
        and (_REPO_NAME_PATTERN.fullmatch(repo) is not None or _REPO_URL_PATTERN.fullmatch(repo) is not None)
    )
    if valid:
        return None
    return (
        f"Invalid repository: {_display_value(repo)}. "
        "Use the abapGit name (letters, digits, `_` `-` `.` `/`) or an https:// Git URL. "
        "`;`, `=`, spaces and line breaks are not allowed."
    )


def _validate_param(value: str, param_name: str, pattern: str, description: str) -> str | None:
    """Validate a parameter value against a pattern. Returns error message if invalid, None if OK."""
    if not re.fullmatch(pattern, value):
        return f"Invalid {param_name}: contains forbidden characters. {description}"
    return None


_BRANCH_PATTERN = re.compile(r"[A-Za-z0-9._/-]{1,200}")
_BRANCH_PREFIX = "refs/heads/"


def _validate_branch(branch: str) -> tuple[str, str] | str:
    """Validate a branch. Returns ``(short_name, full_ref)``, or an error message starting with ``Invalid branch:``."""
    shown = repr(branch if len(branch) <= 80 else branch[:80] + "...")
    hint = (
        "Use a branch name such as `main`, `feature/x` or `refs/heads/x` "
        "(letters, digits, `_` `-` `.` `/`, at most 200 characters; `;`, `=`, spaces and line breaks are not allowed)."
    )

    def invalid(reason: str) -> str:
        return f"Invalid branch: {shown}: {reason}. {hint}"

    if not branch.strip():
        return invalid("a branch must not be blank")
    short = branch.removeprefix(_BRANCH_PREFIX)
    if short.startswith("refs/"):
        return invalid("only branches (refs/heads/) are supported")
    if _BRANCH_PATTERN.fullmatch(short) is None:
        return invalid("contains characters that are not allowed or is too long")
    parts = short.split("/")
    if (
        short.startswith(("-", "/"))
        or short.endswith(("/", "."))
        or ".." in short
        or "" in parts
        or any(part.startswith(".") or part.endswith(".lock") for part in parts)
        or short == "HEAD"
    ):
        return invalid("not a valid git branch name")
    return short, _BRANCH_PREFIX + short


_KEY_PATTERN = re.compile(r"[0-9]{1,12}")


def _validate_key(key: str) -> str | None:
    """Validate a repository key (1 to 12 digits, nothing else, not stripped). Returns an error message or None."""
    if _KEY_PATTERN.fullmatch(key) is not None:
        return None
    return f"Invalid key: {key[:40]!r}: must be 1 to 12 digits (the key from sap_abapgit_list_repos)."


_PACKAGE_PATTERN = re.compile(r"[A-Za-z0-9_/$]{1,30}")


def _validate_package(package: str) -> str | None:
    """Validate an ABAP package name (no blanks, no wildcards, not stripped). Returns an error message or None."""
    if _PACKAGE_PATTERN.fullmatch(package) is not None:
        return None
    return (
        f"Invalid package: {package[:40]!r}: give the exact ABAP package name (at most 30 characters; letters, "
        "digits, `_` `/` `$`). Blanks and wildcards are not allowed."
    )


def _failure_label(repo: str | None, key: str | None, package: str | None = None) -> str:
    """The ``repo_name`` of a result when the parameters could not be validated (or before the report answered)."""
    if repo is not None:
        return "<redacted>" if "@" in repo else repo[:80]
    if key is None and package is not None:
        return f"package {package}" if _PACKAGE_PATTERN.fullmatch(package) else "package"
    if key is None:
        return "(none)"
    return f"key {key.zfill(12)}" if _KEY_PATTERN.fullmatch(key) else "key"


_NO_SELECTOR = "Give exactly one of repo, package or key (package and key: see sap_abapgit_list_repos)."


def _validate_selector(repo: str | None, key: str | None, package: str | None = None) -> str | None:
    """Exactly one of repo, package and key must be given and valid; returns an error message otherwise."""
    if sum(value is not None for value in (repo, key, package)) > 1:
        return "Give only one of repo, package or key, not several (omit the unused ones, do not pass an empty string)."
    if repo is not None:
        return _validate_repo_selector(repo)
    if key is not None:
        return _validate_key(key)
    if package is not None:
        return _validate_package(package)
    return _NO_SELECTOR


def _validate_and_prepare_params(  # pylint: disable=too-many-return-statements,too-many-locals
    repo: str | None,
    trkorr: str | None,
    username: str | None,
    pat: str | None,
    branch: str | None = None,
    key: str | None = None,
) -> PullParams | AbapGitActionResult:
    """Validate inputs and prepare pull parameters. Returns error result if validation fails."""
    label = _failure_label(repo, key)
    selector_error = _validate_selector(repo, key)
    if selector_error:
        return AbapGitActionResult.failure_result(action="pull", repo_name=label, error=selector_error)
    # The selector is valid from here on: report a valid repo in full, only rejected input is cut or redacted.
    if repo is not None:
        label = repo

    short_branch: str | None = None
    expected_ref: str | None = None
    if branch is not None:
        branch_result = _validate_branch(branch)
        if isinstance(branch_result, str):
            return AbapGitActionResult.failure_result(action="pull", repo_name=label, error=branch_result)
        short_branch, expected_ref = branch_result

    # Validate other parameters to prevent command injection via semicolons/special chars
    if trkorr:
        # SAP transport requests: alphanumeric only (e.g., "XYZK900010")
        error = _validate_param(trkorr, "trkorr", r"[A-Za-z0-9]+", "Only alphanumeric allowed.")
        if error:
            return AbapGitActionResult.failure_result(action="pull", repo_name=label, error=error)

    # Get credentials from settings if not provided
    settings = get_settings()
    effective_pat = pat or settings.abapgit_pat or settings.github_pat
    effective_username = username
    if not effective_username and effective_pat:
        effective_username = settings.github_user or "x-access-token"

    # Validate all OK-code parameters
    for value, name, pattern, description in (
        (effective_username, "username", r"[A-Za-z0-9_-]+", "Only alphanumeric, underscores, hyphens allowed."),
        (effective_pat, "pat", r"[A-Za-z0-9_]+", "Only alphanumeric and underscores allowed."),
    ):
        if value:
            error = _validate_param(value, name, pattern, description)
            if error:
                return AbapGitActionResult.failure_result(action="pull", repo_name=label, error=error)

    # Build transaction command
    # Note: All params are validated above to contain only safe characters (no semicolons/spaces)
    # so they won't break the semicolon-separated OK-Code command syntax.
    # A pull by key sends only P_KEY, never P_REPO: an old report without P_KEY then stops at "P_REPO is required".
    padded_key = key.zfill(12) if key is not None else None
    params = [f"P_KEY={padded_key}"] if padded_key is not None else [f"P_REPO={repo}"]
    if short_branch:
        params.append(f"P_BRANCH={short_branch}")
    if trkorr:
        params.append(f"P_TRKORR={trkorr}")
    if effective_username:
        params.append(f"P_USER={effective_username}")
    if effective_pat:
        params.append(f"P_TOKEN={effective_pat}")

    tcode_with_params = f"/nZ_ABAPGIT_PULL_MCP {'; '.join(params)};"
    if len(tcode_with_params) > _MAX_OKCODE_LENGTH:
        return AbapGitActionResult.failure_result(
            action="pull",
            repo_name=label,
            error=(
                f"The pull command is too long ({len(tcode_with_params)} characters, maximum {_MAX_OKCODE_LENGTH}). "
                "Use the abapGit repository name instead of the URL, or a shorter branch name."
            ),
        )

    return PullParams(
        repo=repo,
        trkorr=trkorr,
        username=effective_username,
        pat=effective_pat,
        tcode_with_params=tcode_with_params,
        branch=short_branch,
        expected_ref=expected_ref,
        key=padded_key,
        label=label,
    )


# OK-Code Field Handling — delegates to backend.enter_transaction()


async def _enter_tcode_via_okcode(
    backend: "DesktopBackend", tcode_with_params: str, repo: str
) -> AbapGitActionResult | None:
    """Enter a parameterised transaction via the OK-Code field. Returns error or None."""
    result = await backend.enter_transaction(tcode_with_params)
    if not result.success:
        return AbapGitActionResult.failure_result(
            action="pull",
            repo_name=repo,
            error=result.error or "Failed to enter transaction via OK-Code field",
        )
    return None


# Pull Result Analysis


async def _analyze_pull_result(backend: "DesktopBackend", repo: str, t: LanguagePack) -> AbapGitActionResult:
    """Analyze status bar and screen to determine pull result."""
    status = await backend.get_status_bar()
    msg = status.message or ""
    msg_type = status.type or ""

    logger.info("Pull result", extra={"status_type": msg_type, "status_message": msg})

    # Check for explicit success or error on first read
    is_success = INVARIANT.abapgit_pull_successful.contains(msg) or (
        INVARIANT.abapgit_successful.contains(msg) and msg_type in ("S", "I")
    )
    is_error = msg_type in ("E", "A") or t.abapgit.status_error.contains(msg) or INVARIANT.abapgit_error.contains(msg)

    if is_success:
        return AbapGitActionResult.success_result(action="pull", repo_name=repo, message=msg)
    if is_error:
        return AbapGitActionResult.failure_result(action="pull", repo_name=repo, error=_enrich_transport_error(msg))

    # Retry status bar read
    await backend.wait(2000)
    status = await backend.get_status_bar()
    final_msg = status.message or msg
    final_type = status.type or msg_type
    logger.info("Final status check", extra={"status_type": final_type, "status_message": final_msg})

    # Check final status
    is_final_success = INVARIANT.abapgit_pull_successful.contains(final_msg)
    is_final_error = final_type in ("E", "A")
    screen_error = None if final_msg and final_type != "none" else await _check_screen_for_errors(backend, t)

    if is_final_success:
        return AbapGitActionResult.success_result(action="pull", repo_name=repo, message=final_msg)
    if is_final_error or screen_error:
        return AbapGitActionResult.failure_result(
            action="pull", repo_name=repo, error=_enrich_transport_error(screen_error or final_msg)
        )

    # Treat ambiguous result based on whether we got any status message.
    # Empty status bar is ambiguous: the pull may or may not have run (an expired PAT ends in cx_root in ABAP,
    # but an empty bar has also been seen after a pull that went through).
    if not final_msg:
        return AbapGitActionResult.failure_result(
            action="pull",
            repo_name=repo,
            error="Pull status unknown: SAP status bar was empty after pull. "
            "The pull may have run: an empty status bar has also been seen after a pull that went through. "
            "Check the repository in abapGit (last pull time) or the transport task before retrying. "
            "If the pull did not run, an invalid or expired token is one possible cause: "
            "the `pat` argument if you passed one (it takes precedence), otherwise ABAPGIT_PAT / GITHUB_PAT.",
        )
    return AbapGitActionResult.success_result(
        action="pull", repo_name=repo, message=f"Pull completed. Status: {final_msg}"
    )


# Main Pull Implementation


async def _handle_popup_error(backend: "DesktopBackend", repo: str) -> AbapGitActionResult | None:
    """Check for error popup and return failure if found, None otherwise."""
    popup_error = await _check_for_error_popup(backend)
    if popup_error:
        await backend.press_key("Enter")
        await backend.wait(500)
        return AbapGitActionResult.failure_result(
            action="pull", repo_name=repo, error=_enrich_transport_error(popup_error)
        )
    return None


async def _execute_pull_transaction(
    backend: "DesktopBackend", params: PullParams, repo: str, t: LanguagePack
) -> AbapGitActionResult | None:
    """Execute pull transaction and return failure result if error, None if OK to continue."""
    okcode_error = await _enter_tcode_via_okcode(backend, params.tcode_with_params, repo)
    if okcode_error:
        return okcode_error

    # Check if transaction was found
    status = await backend.get_status_bar()
    if _is_transaction_not_found(status, t):
        return AbapGitActionResult.failure_result(
            action="pull",
            repo_name=repo,
            error=(
                "Transaction Z_ABAPGIT_PULL_MCP not found. Create this transaction in your SAP system. "
                "See https://github.com/Hochfrequenz/Z_ABAPGIT_PULL_MCP_SHORTCUT for the ABAP source code."
            ),
        )
    return None


def _is_inactive_objects_popup(popup: PopupInfo) -> bool:
    """Return True if the popup is the "Inaktive Objekte" / "Inactive Objects" dialog.

    The phrase may be in the window title (the message is built from the dialog's
    labels, not its title) or in the message.
    """
    return lang.universal().popup.abapgit_inactive_objects.contains(f"{popup.title or ''} {popup.message or ''}")


async def _run_pull_and_check_errors(backend: "DesktopBackend", repo: str) -> AbapGitActionResult | None:
    """Execute F8 and wait for SAP to finish processing. Returns error if found."""
    await backend.press_key("F8")

    # Fast-fail: check for immediate error popups (bad transport, auth error)
    await backend.wait(2000)
    popup_result = await _handle_popup_error(backend, repo)
    if popup_result:
        return popup_result

    # Wait for deserialization to finish (networkidle = 500ms with no requests).
    try:
        await backend.wait_for_ready(timeout_ms=120_000)
    except Exception:  # pylint: disable=broad-exception-caught
        logger.warning("networkidle timeout after F8 -- pull may still be running")

    # SAP may show an "Inaktive Objekte" / "Inactive Objects" popup after pull.
    # Detect via check_popup() instead of parsing snapshot text.
    popup = await backend.check_popup()
    if popup and _is_inactive_objects_popup(popup):
        logger.info("Detected inactive objects popup, confirming with Enter")
        await backend.press_key("Enter")
        await backend.wait(2000)
        try:
            await backend.wait_for_ready(timeout_ms=30_000)
        except Exception:  # pylint: disable=broad-exception-caught
            pass

    return await _handle_popup_error(backend, repo)


def _clean_timestamp(value: str) -> str | None:
    """Return None for empty or initial ABAP TIMESTAMPL values (all zeros)."""
    if not value or value.replace("0", "").replace(".", "") == "":
        return None
    return value


_LIST_TOTAL_LINE = re.compile(r"^TOTAL~(\d+)(?:~|$)")


_LIST_KEY_PATTERN = re.compile(r"[0-9]{12}")


def _list_key(field: str) -> str | None:
    """The key of a LIST row: exactly 12 digits, else None (a row clipped at the window width cuts the key first)."""
    key = field.strip()
    return key if _LIST_KEY_PATTERN.fullmatch(key) else None


def _parse_repo_lines(raw_output: str) -> tuple[list[AbapGitRepoInfo], int]:
    """Parse tilde-delimited WRITE output from Z_ABAPGIT_PULL_MCP_SHORTCUT LIST mode.

    Expected format per line: name~url~package~branch~deserialized_at~deserialized_by~offline[~key]
    The trailing repository key must be exactly 12 digits, else ``key=None`` (older reports do not write it).
    Uses ~ as delimiter because | (pipe) characters can be lost in WRITE output.
    Lines that don't match (headers, empty, UI noise) are skipped. Returns the repositories and the number of skipped
    lines that look like repository lines (at least four fields, not the TOTAL header), which are registered but cannot
    be listed, such as an online repository without a usable URL.
    """
    repos: list[AbapGitRepoInfo] = []
    skipped = 0
    for line in raw_output.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("~")
        if len(parts) < 4 or _LIST_TOTAL_LINE.match(line):
            continue
        name = parts[0].strip()
        url = parts[1].strip()
        package = parts[2].strip()
        is_offline = parts[6].strip().upper() == "X" if len(parts) > 6 else False
        if is_offline:
            # An offline repository has no remote URL, and often no name either: list it under its package.
            name = name or package
            if not name:
                skipped += 1
                continue
        elif not name or not url:
            skipped += 1
            continue
        repos.append(
            AbapGitRepoInfo(
                name=name,
                url=url,
                package=package,
                branch=parts[3].strip(),
                last_pull_at=(_clean_timestamp(parts[4].strip())) if len(parts) > 4 else None,
                last_pull_by=(parts[5].strip() or None) if len(parts) > 5 else None,
                is_offline=is_offline,
                key=_list_key(parts[7]) if len(parts) > 7 else None,
            )
        )
    return repos, skipped


def parse_repo_list_output(raw_output: str) -> list[AbapGitRepoInfo]:
    """Parse tilde-delimited WRITE output from Z_ABAPGIT_PULL_MCP_SHORTCUT LIST mode (see `_parse_repo_lines`)."""
    return _parse_repo_lines(raw_output)[0]


def parse_repo_list_total(raw_output: str) -> int | None:
    """Return the repository count from the ``TOTAL~<n>`` header line of the LIST output, if there is one.

    The companion report writes the number of registered repositories as the first line, so that a reader can
    tell a complete list from a short read. Older versions of the report do not write it.
    """
    for line in raw_output.splitlines():
        match = _LIST_TOTAL_LINE.match(line.strip())
        if match:
            return int(match.group(1))
    return None


_LIST_LABEL_ID = re.compile(r"lbl\[(\d+),(\d+)\]$")
_LIST_FIRST_DATA_ROW = 2  # screen rows 0 and 1 are the fixed list header (title, page number)
_LIST_HORIZONTAL_OVERLAP = 25  # characters two horizontal slices of a line share; they are compared when stitching


def _list_screen_rows(usr: Any) -> dict[int, str]:
    """The data labels of the classic list currently on screen, by screen row (one ``dump_tree()`` call)."""
    rows: dict[int, str] = {}
    for elem in usr.dump_tree():
        match = _LIST_LABEL_ID.search(elem.id)
        if match and int(match.group(1)) == 0 and int(match.group(2)) >= _LIST_FIRST_DATA_ROW:
            rows[int(match.group(2))] = str(elem.text)
    return rows


def _scrollbar_range(usr: Any, attribute: str) -> tuple[int, int]:
    """``(maximum, page_size)`` of one of the user area's scrollbars, ``(0, 0)`` if the area has none.

    A scrollbar that exists but cannot be read raises: reading on without it would silently return a cut list.
    """
    scrollbar = getattr(usr, attribute, None)
    if scrollbar is None:
        logger.debug("abapGit list: no %s", attribute)
        return 0, 0
    return max(int(scrollbar.maximum), 0), max(int(scrollbar.page_size), 0)


def _scroll_positions(maximum: int, step: int) -> list[int]:
    """Scroll positions ``step`` apart from ``step``... up to ``maximum``, always including ``maximum`` itself."""
    positions = [*range(step, maximum + 1, step)]
    if maximum > 0 and (not positions or positions[-1] != maximum):
        positions.append(maximum)
    return positions


def _read_list_lines(session: Any, problems: list[str] | None = None) -> list[str]:
    """Read every line of the classic list on screen, however long the list and however long its lines (COM thread).

    SAP GUI shows a window-sized part of a classic list: the visible lines vertically and, for each line, only as many
    characters as fit horizontally (a label holds the visible slice, so longer lines end mid-field). Both are scrolled
    through here: page by page with the vertical scrollbar (a line's absolute index is the scroll position plus its
    screen row) and, for lines that fill the window, with the horizontal scrollbar in slices that overlap and are
    stitched together. Pages overlap a little as well; lines are keyed by index, so that costs nothing. Both
    scrollbars are reset afterwards. A list without usable scrollbars is read as one page. Anything that may have left a
    line cut or damaged is logged and described in ``problems`` (if given), so the caller can refuse to call the list
    complete.
    """
    usr = session.find_by_id("wnd[0]/usr")
    v_last, v_page = _scrollbar_range(usr, "vertical_scrollbar")
    h_last, h_page = _scrollbar_range(usr, "horizontal_scrollbar")
    v_step = max(v_page - _LIST_FIRST_DATA_ROW, 1)
    width = h_page if h_page > _LIST_HORIZONTAL_OVERLAP else 0  # 0: no horizontal stitching possible
    h_positions = _scroll_positions(h_last, width - _LIST_HORIZONTAL_OVERLAP) if width else []

    def _problem(message: str, *args: Any) -> None:
        logger.warning("abapGit list: " + message, *args)
        if problems is not None:
            problems.append(message % args)

    if h_last > 0 and not width:
        _problem("the horizontal scrollbar is unusable, lines wider than the window may be cut")

    lines: dict[int, str] = {}
    try:
        for wanted in [0, *_scroll_positions(v_last, v_step)]:
            if wanted:
                usr.vertical_scrollbar.position = wanted
            position = int(usr.vertical_scrollbar.position) if v_last else 0  # SAP clamps: use where it really is
            if h_positions:
                usr.horizontal_scrollbar.position = 0
            page = _list_screen_rows(usr)
            stitched = dict(page)
            open_rows = {row for row, text in page.items() if width and len(text) >= width}
            for h_position in h_positions:
                if not open_rows:
                    break
                usr.horizontal_scrollbar.position = h_position
                slice_rows = _list_screen_rows(usr)
                for row in sorted(open_rows):
                    if row not in slice_rows:
                        _problem("no slice at position %d for line %d", h_position, position + row)
                        open_rows.discard(row)
                        continue
                    piece = slice_rows[row]
                    overlap = len(stitched[row]) - h_position
                    if overlap < 0:  # a gap: the earlier slice did not reach this far, stop extending the row
                        _problem("gap while stitching line %d", position + row)
                        open_rows.discard(row)
                        continue
                    if piece[:overlap] != stitched[row][h_position:]:
                        _problem("slices of line %d do not overlap consistently", position + row)
                    stitched[row] += piece[overlap:]
                    if len(piece) < width:
                        open_rows.discard(row)
            for row, text in stitched.items():
                lines[position + row] = text
    finally:
        for attribute in ("horizontal_scrollbar", "vertical_scrollbar"):
            try:
                getattr(usr, attribute).position = 0
            except Exception:  # pylint: disable=broad-exception-caught
                logger.debug("Could not reset a scrollbar of the abapGit list", exc_info=True)
    return [lines[index] for index in sorted(lines)]


def _abapgit_list_displayed(session: Any) -> bool:
    """True once the list screen holds the report's output: the TOTAL header or a data line."""
    usr = session.find_by_id("wnd[0]/usr")
    return any(text.startswith("TOTAL~") or "~" in text for text in _list_screen_rows(usr).values())


_FILTER_MAX_LENGTH = 200
_KEY_FILTER = re.compile(r"[0-9]{1,12}")


def _validate_list_filters(name: str | None, package: str | None, url: str | None, key: str | None) -> str | None:
    """Return an error message when a list filter is blank, too long or (key) malformed, else None."""
    for label, value in (("name", name), ("package", package), ("url", url), ("key", key)):
        if value is None:
            continue
        if not value.strip():
            return f"Invalid filter: {label} must not be empty"  # lang-ok: our own message
        if len(value) > _FILTER_MAX_LENGTH:
            return f"Invalid filter: {label} is longer than {_FILTER_MAX_LENGTH} characters"
    if key is not None and not _KEY_FILTER.fullmatch(key.strip()):
        return "Invalid filter: key must be 1 to 12 digits"
    return None


def _glob_match(pattern: str, text: str) -> bool:
    """Match ``text`` against ``pattern`` where ``*`` is any run of characters and ``?`` any single one.

    Iterative with a single backtrack point (O(len(pattern) * len(text)) worst case), so user input cannot cause
    catastrophic backtracking as a regex built from it could.
    """
    p = t = 0
    star = -1
    mark = 0
    while t < len(text):
        if p < len(pattern) and pattern[p] == "*":
            star = p
            mark = t
            p += 1
        elif p < len(pattern) and pattern[p] in ("?", text[t]):
            p += 1
            t += 1
        elif star >= 0:
            p = star + 1
            mark += 1
            t = mark
        else:
            return False
    return pattern[p:].strip("*") == ""


def _text_matcher(value: str) -> Callable[[str], bool]:
    """Case-insensitive matcher: a value with ``*`` or ``?`` is a glob for the whole string, else a substring.

    Only ``*`` and ``?`` are wildcards; everything else, including ``[`` and ``.``, is literal.
    """
    needle = value.strip().casefold()
    if "*" not in needle and "?" not in needle:
        return lambda text: needle in text.casefold()
    return lambda text: _glob_match(needle, text.casefold())


def _filter_repos(
    repos: list[AbapGitRepoInfo],
    name: str | None = None,
    package: str | None = None,
    url: str | None = None,
    key: str | None = None,
) -> list[AbapGitRepoInfo]:
    """Keep the repositories that match all given filters (AND).

    ``name``, ``package`` and ``url`` are case-insensitive substrings or globs, ``key`` is an exact match on the key
    zero-padded to 12 digits (so ``12`` finds ``000000000012``). An offline
    repository has an empty URL, so a ``url`` filter never matches it, and a repository without a key never matches
    a ``key`` filter.
    """
    checks: list[Callable[[AbapGitRepoInfo], bool]] = []
    if name is not None:
        matches_name = _text_matcher(name)
        checks.append(lambda repo: matches_name(repo.name))
    if package is not None:
        matches_package = _text_matcher(package)
        checks.append(lambda repo: matches_package(repo.package))
    if url is not None:
        matches_url = _text_matcher(url)
        checks.append(lambda repo: bool(repo.url) and matches_url(repo.url))
    if key is not None:
        wanted = key.strip().zfill(12)
        checks.append(lambda repo: repo.key == wanted)
    return [repo for repo in repos if all(check(repo) for check in checks)]


def _apply_list_filters(
    result: AbapGitListResult,
    name: str | None = None,
    package: str | None = None,
    url: str | None = None,
    key: str | None = None,
    compact: bool = False,
) -> AbapGitListResult:
    """Filter a successful, complete list result (after the read and its completeness check) and shape it."""
    if not result.success:
        return result
    # Safe: a result straight from _abapgit_list_repos only ever holds AbapGitRepoInfo (summaries are
    # built below, after filtering), so the cast only narrows the declared union type.
    all_repos = cast("list[AbapGitRepoInfo]", result.repos)
    matched = _filter_repos(all_repos, name, package, url, key)
    total = result.total_count if result.total_count is not None else len(all_repos)
    shaped: list[AbapGitRepoInfo | AbapGitRepoSummary] = (
        [AbapGitRepoSummary(name=r.name, package=r.package, key=r.key) for r in matched] if compact else list(matched)
    )
    filtered = any(value is not None for value in (name, package, url, key))
    message = f"0 of {total} repositories match the filters" if filtered and not matched else None
    return AbapGitListResult(success=True, repos=shaped, total_count=total, matched_count=len(matched), message=message)


async def _read_report_screen(backend: "DesktopBackend", read_problems: list[str]) -> str:
    """Read the report's WRITE output from the screen (after F8)."""
    return await _read_report_screen_desktop(backend, read_problems)


async def _read_report_screen_desktop(desktop: "DesktopBackend", read_problems: list[str]) -> str:
    """Read the report's WRITE output on the desktop backend."""
    # On the desktop backend, WRITE output appears as labels (GuiLabel) in a classic list that is only as
    # big as the window: read all of it, not just what is visible.
    await desktop.wait_for_ready()
    if not await desktop.wait_for_condition(_abapgit_list_displayed, timeout_ms=5000):
        logger.warning("The abapGit list did not show within 5 s, reading the screen as it is")
    session = desktop.require_session()
    return "\n".join(await desktop.com.run(lambda: _read_list_lines(session, read_problems)))


def _is_garbled_row(line: str, width: int = 7) -> bool:
    """True for a repository row whose fields are shifted or cut, e.g. by a ``~`` inside a repository name.

    ``width`` is the number of fields a complete row has at least: 7 without the key field, 8 with it. A report
    without the key field writes 7 fields, so one ``~`` gives 8 with something else than a key last.
    """
    parts = line.strip().split("~")
    if len(parts) < 4 or _LIST_TOTAL_LINE.match(line.strip()):
        return False
    if len(parts) < width or len(parts) > 8 or (len(parts) == 8 and _list_key(parts[7]) is None):
        return True
    return len(parts) > 6 and parts[6].strip().upper() not in ("", "X")


async def _abapgit_list_repos(backend: "DesktopBackend") -> AbapGitListResult:
    """List all registered abapGit repositories via Z_ABAPGIT_PULL_MCP P_ACTION=LIST."""
    return (await _read_repo_list(backend))[0]


async def _read_repo_list(backend: "DesktopBackend") -> tuple[AbapGitListResult, str | None]:
    """Read the repository list; also say why it cannot be proven to be whole and correct (None if it can).

    A list can be good enough to show and still not good enough to pick a pull target from.
    """
    logger.info("Listing abapGit repositories")
    # Resolved outside the try: an unsupported session language must reach the caller, not become a failure result.
    t = lang.current("sap_abapgit_list_repos")

    try:
        tcode_with_params = "/nZ_ABAPGIT_PULL_MCP P_ACTION=LIST;"
        okcode_error = await _enter_tcode_via_okcode(backend, tcode_with_params, "LIST")
        if okcode_error:
            return AbapGitListResult(success=False, error=okcode_error.error or "Failed to enter transaction"), None

        # Check if transaction was found
        status = await backend.get_status_bar()
        if _is_transaction_not_found(status, t):
            missing = AbapGitListResult(
                success=False,
                error=(
                    "Transaction Z_ABAPGIT_PULL_MCP not found. "
                    "Ensure the report is deployed with LIST support. "
                    "See https://github.com/Hochfrequenz/Z_ABAPGIT_PULL_MCP_SHORTCUT"
                ),
            )
            return missing, None

        # Execute report with F8
        await backend.press_key("F8")

        # Read the WRITE output from the screen
        read_problems: list[str] = []
        raw_output = await _read_report_screen(backend, read_problems)

        repos, skipped = _parse_repo_lines(raw_output or "")
        total = parse_repo_list_total(raw_output or "")
        logger.info("Found repositories", extra={"count": len(repos), "skipped": skipped, "total": total})
        if skipped:
            logger.warning("%d registered repositories cannot be listed (online without a usable URL)", skipped)

        incomplete: list[str] = []
        if total is not None and len(repos) + skipped != total:
            # A short list must not pass as the list: "not in the list" would read as "not registered".
            incomplete.append(
                f"The report lists {total} repositories but only {len(repos) + skipped} could be read from the screen"
            )
        if read_problems:
            incomplete.append(
                "the list could not be read reliably, some entries may be cut or damaged: "
                + "; ".join(read_problems[:3])
            )
        if incomplete:
            partial = AbapGitListResult(
                success=False,
                repos=list(repos),
                error="; ".join(incomplete) + ". The repositories that were read are returned, the list is incomplete.",
            )
            # for a pull by package the second value is the next step
            return partial, "Retry; if it fails again, " + (
                "pass repo (the exact name or URL) instead of package"
                if total is not None
                else "update Z_ABAPGIT_PULL_MCP_SHORTCUT to a current version"
            )
        if not repos:
            sbar = await backend.get_status_bar()
            if sbar.type in ("E", "A"):
                return AbapGitListResult(success=False, error=f"abapGit list failed: {sbar.message}"), None
        if total is None:
            logger.info("The report writes no TOTAL header: the completeness of the list cannot be verified")

        # The TOTAL header of a report with the key field has 8 fields, like its rows.
        lines = (raw_output or "").splitlines()
        width = max([7, *(len(line.strip().split("~")) for line in lines if _LIST_TOTAL_LINE.match(line.strip()))])
        doubt: str | None = None
        if total is None:
            doubt = (
                "the report writes no TOTAL header, so the completeness of the list cannot be verified. "
                "Update Z_ABAPGIT_PULL_MCP_SHORTCUT to a current version"
            )
        elif skipped:
            selector = (
                "key (from sap_abapgit_list_repos)" if any(r.key for r in repos) else "repo (the exact name or URL)"
            )
            doubt = (
                f"{skipped} registered repositories cannot be listed, one of them may belong to the package. "
                f"To pull a listed repository, pass {selector} instead of package"
            )
        elif any(_is_garbled_row(line, width) for line in lines):
            doubt = (
                "a row of the list is garbled (cut, or a `~` in a repository name shifts its fields). "
                "Rename such a repository in abapGit, or pass repo (the exact name or URL) instead of package"
            )
        listed = AbapGitListResult(
            success=True, repos=list(repos), total_count=len(repos) + skipped, matched_count=len(repos)
        )
        return listed, doubt

    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.exception("abapGit list repos failed")
        return AbapGitListResult(success=False, error=str(e)), None


_BRANCH_ECHO = re.compile(r"BRANCH~(refs/heads/\S+)")


async def _read_branch_echo(backend: "DesktopBackend") -> str | None:
    """Read the ``BRANCH~<full ref>`` line the report writes after a pull with a branch; None if not exactly one."""
    problems: list[str] = []
    try:
        raw_output = await _read_report_screen(backend, problems)
    except Exception:  # pylint: disable=broad-exception-caught
        # An outdated report writes no list: the screen is not a list and reading it may raise.
        logger.warning("Could not read the branch echo of the report", exc_info=True)
        return None
    if problems:
        # A cut or inconsistently stitched line must not be read as a (mismatching) echo: fail closed.
        logger.warning("The branch echo could not be read reliably: %s", "; ".join(problems[:3]))
        return None
    matches = [m for line in (raw_output or "").splitlines() if (m := _BRANCH_ECHO.fullmatch(line.strip()))]
    return matches[0].group(1) if len(matches) == 1 else None


async def _confirm_branch(
    backend: "DesktopBackend", result: AbapGitActionResult, params: PullParams
) -> AbapGitActionResult:
    """Turn a successful pull with a branch into a success only if the report echoed that branch."""
    echo = await _read_branch_echo(backend)
    if echo is not None and echo == params.expected_ref:
        result.branch = echo
        return result
    found = f"the report echoed {echo!r} instead of {params.expected_ref!r}" if echo else "no readable `BRANCH~` line"
    return AbapGitActionResult.failure_result(
        action="pull",
        repo_name=result.repo_name,
        error=(
            f"The pull ran, but the report did not confirm branch {params.branch!r} ({found}). "
            "The report is probably outdated and ignores P_BRANCH, so the pull may have run on the previously "
            "selected branch (or the echo could not be read from the screen). "
            "Update Z_ABAPGIT_PULL_MCP_SHORTCUT and check the branch with sap_abapgit_list_repos."
        ),
    )


def _annotate_branch_failure(result: AbapGitActionResult, params: PullParams) -> AbapGitActionResult:
    """Add guidance to the failures that are specific to a pull with a branch."""
    error = result.error or ""
    if error.startswith("Branch restore failed:"):
        result.error = (
            f"WARNING: the repository may have been left on branch {params.branch}: "
            f"restoring the previous branch failed. {error}"
        )
    elif error.startswith("Pin restore failed:"):
        result.error = (
            "WARNING: the previous branch was restored, but re-applying its commit pin failed, so the repository "
            f"may no longer be pinned. Check the original pin before retrying. {error}"
        )
    elif error.startswith(tuple(INVARIANT.abapgit_branch_not_found)):
        result.error = f"{error} The selected branch is unchanged; check the branch name on the remote."
    return result


async def _check_branch_outcome(
    backend: "DesktopBackend", result: AbapGitActionResult, params: PullParams
) -> AbapGitActionResult:
    """Apply the branch-specific checks to a pull result; a pull without a branch is returned as it is."""
    if params.branch is None:
        return result
    if result.success:
        return await _confirm_branch(backend, result, params)
    return _annotate_branch_failure(result, params)


_OLD_REPORT_MARKER = "p_repo is required for pull action"
_KEY_NOT_FOUND_HINT = (
    " The key may belong to an offline repository or not exist on this system; list the repositories to check."
)
_NAME_FROM_STATUS = re.compile(r"Pull successful: (?:branch=\S+ repo=(?P<b>\S+)|(?!branch=)(?P<n>\S+))")
# like _NAME_FROM_STATUS, but takes the whole rest, so that a name with blanks can be compared as well
_NAME_FROM_STATUS_TO_END = re.compile(r"Pull successful: (?:branch=\S+ repo=(?P<b>.+)|(?!branch=)(?P<n>.+))")
_MAX_TRUSTED_MESSAGE = 70  # the status bar holds about 73 characters: a longer text may be cut
_MAX_TRUSTED_NAME = 45  # the report cuts every message field at 50 characters


def _annotate_key_failure(result: AbapGitActionResult) -> AbapGitActionResult:
    """Add guidance to the failures that are specific to a pull by key (old report, unknown key, transport hint)."""
    error = result.error or ""
    lower = error.lower()
    if _OLD_REPORT_MARKER in lower:
        result.error = (
            'The report does not support pulling by key (it answered "P_REPO is required for PULL action"). '
            "Update Z_ABAPGIT_PULL_MCP_SHORTCUT to a version with P_KEY, or pass repo instead. Nothing was pulled."
        )
    elif INVARIANT.abapgit_key_not_found.contains(error):
        result.error = error.rstrip() + _KEY_NOT_FOUND_HINT
    elif "sap_abapgit_pull(repo=..." in error:
        result.error = error.replace("sap_abapgit_pull(repo=...", "sap_abapgit_pull(key=...")
    return result


def _name_from_success(result: AbapGitActionResult) -> AbapGitActionResult:
    """After a successful pull by key, report the repository name from the status text, if it can be trusted."""
    message = (result.message or "").strip()
    if len(message) >= _MAX_TRUSTED_MESSAGE:
        return result
    match = _NAME_FROM_STATUS.fullmatch(message)
    if match is None:
        return result
    name = match.group("b") or match.group("n")
    if len(name) < _MAX_TRUSTED_NAME:
        result.repo_name = name
    return result


def _check_key_outcome(result: AbapGitActionResult, params: PullParams) -> AbapGitActionResult:
    """Apply the key-specific result handling; a pull by name is returned as it is."""
    if params.key is None:
        return result
    if result.success:
        return _name_from_success(result)
    return _annotate_key_failure(result)


_MAX_CANDIDATES = 10


def _describe_candidate(repo: AbapGitRepoInfo) -> str:
    url = "<redacted>" if "@" in repo.url else repo.url
    return f"name={repo.name!r}, package={repo.package!r}, key={repo.key or 'unknown'}, url={url}"


def _report_view(value: str) -> str:
    """A name or URL as the report compares it with P_REPO: without case, trailing slash and ``.git``."""
    return value.casefold().rstrip("/").removesuffix(".git")


def _selector_for(
    chosen: AbapGitRepoInfo, repos: list[AbapGitRepoInfo], fits: Callable[[str], bool]
) -> tuple[str | None, str | None] | str:
    """``(repo, key)`` that binds exactly ``chosen`` in the report, or an error message.

    The key is the only unique identifier. A report that lists none matches P_REPO against name OR URL, so a
    URL or name is only used when no other repository answers to it. Of those, the first whose pull command
    ``fits`` is taken; if none does, the pull itself reports the length.
    """
    if chosen.key is not None:
        if sum(repo.key == chosen.key for repo in repos) != 1:
            return (
                f"The list holds key {chosen.key} more than once, so it cannot be trusted. "
                "Pass repo (the exact name or URL) instead of package."
            )
        return None, chosen.key
    unique = [
        value
        for value in (chosen.url, chosen.name)
        if sum(_report_view(value) in (_report_view(repo.name), _report_view(repo.url)) for repo in repos) == 1
        and _validate_repo_selector(value) is None
    ]
    if unique:
        return next((value for value in unique if fits(value)), unique[0]), None
    return (
        f"The list carries no key for {_describe_candidate(chosen)}, and neither its URL nor its name identifies "
        "it uniquely. Update Z_ABAPGIT_PULL_MCP_SHORTCUT to a version that lists the key."
    )


def _find_by_package(repos: list[AbapGitRepoInfo], package: str) -> AbapGitRepoInfo | str:
    """The one online repository registered for exactly ``package``, or an error message."""
    registered = [repo for repo in repos if repo.package.upper() == package.upper()]
    online = [repo for repo in registered if not repo.is_offline]
    if len(online) == 1:
        return online[0]
    if len(online) > 1:
        shown = "; ".join(_describe_candidate(repo) for repo in online[:_MAX_CANDIDATES])
        more = f"; and {len(online) - _MAX_CANDIDATES} more" if len(online) > _MAX_CANDIDATES else ""
        step = (
            "Pass key (or repo) instead"
            if all(repo.key for repo in online)
            else "Pass repo (a name or URL that only one of them has) instead, or update "
            "Z_ABAPGIT_PULL_MCP_SHORTCUT to a version that lists keys"
        )
        return f"{len(online)} repositories are registered for package {package}: {shown}{more}. {step}."
    if registered:
        return (
            f"The repository of package {package} is offline: there is no remote to pull from. "
            "Import a new ZIP file for it in abapGit."
        )
    return (
        f"No online repository is registered for package {package}. The package must be the repository's own "
        "package (a sub-package does not select it); see sap_abapgit_list_repos."
    )


async def _resolve_package(
    backend: "DesktopBackend", package: str, fits: Callable[[str], bool]
) -> tuple[AbapGitRepoInfo, str | None, str | None, str] | str:
    """Pick the pull target for ``package`` from the list: ``(chosen, repo, key, remark)`` or an error."""
    listed, doubt = await _read_repo_list(backend)
    if not listed.success:
        error = (listed.error or "").replace("The repositories that were read are returned, the", "The")
        return f"The repository list could not be read completely: {error}" + (f" {doubt}." if doubt else "")
    if doubt:
        return f"The repository list cannot be used to choose a pull target: {doubt}."
    # A result straight from the read only holds AbapGitRepoInfo (summaries are built by the list filters).
    repos = cast("list[AbapGitRepoInfo]", listed.repos)
    chosen = _find_by_package(repos, package)
    if isinstance(chosen, str):
        return chosen
    selector = _selector_for(chosen, repos, fits)
    if isinstance(selector, str):
        return selector
    skipped = any(entry.is_offline and entry.package.upper() == package.upper() for entry in repos)
    return chosen, *selector, " An offline repository of the same package was skipped." if skipped else ""


def _other_name_in_status(message: str, chosen_name: str) -> str | None:
    """The repository name in a success status if it cannot be ``chosen_name``, else None.

    Case and blanks are ignored. The report and the status bar cut long texts, so a name that may be cut only has to
    be the start of the chosen one.
    """
    text = message.strip()
    match = _NAME_FROM_STATUS_TO_END.fullmatch(text)
    if match is None:
        return None
    shown = match.group("b") or match.group("n")
    may_be_cut = len(text) >= _MAX_TRUSTED_MESSAGE or len(shown) >= _MAX_TRUSTED_NAME
    expected, found = ("".join(name.split()).casefold() for name in (chosen_name, shown))
    same = expected.startswith(found) if may_be_cut else expected == found
    return None if same else shown


def _check_repo_outcome(result: AbapGitActionResult, status: str | None, params: PullParams) -> AbapGitActionResult:
    """Compare the name in a success status with what the caller passed as ``repo`` (name or URL).

    ``status`` is the text of the successful pull (None if the pull failed); ``result`` may already be a failure
    of a later check, which then also has to say which repository the report named.
    """
    repo = params.repo
    if repo is None or status is None:
        return result
    is_url = repo.casefold().startswith("https://")
    # abapGit derives the name of a repository from the last part of its URL
    expected = _report_view(repo).rsplit("/", 1)[-1] if is_url else repo
    other = _other_name_in_status(status, expected)
    if other is None:
        return result
    check = f"check it with sap_abapgit_list_repos(name={other!r}) (URL, last pull time) and the transport"
    if is_url:  # a repository can be renamed in abapGit, so another name may still be the repository of this URL
        note = f"Check what was pulled: you passed the URL {repo!r}, the report names {other!r}; {check}."
        if result.success:
            result.message = f"{note} Status: {status}"  # lang-ok: our own message
        else:
            result.error = f"{result.error} {note}"
        return result
    also = "" if result.success else f"Also: {result.error} "
    error = (
        f"The report says it pulled {other!r}, not the requested {repo!r}: {other!r} was probably pulled and its "
        f"objects overwritten. {also}Next: {check}. If it is the one you wanted, no second call is needed for it. "
        "If not, do not repeat this call, because this report version may take the first name that contains yours. "
        "Update Z_ABAPGIT_PULL_MCP_SHORTCUT, or pull the wanted one in abapGit."
    )
    return AbapGitActionResult.failure_result(action="pull", repo_name=result.repo_name, error=error)


async def _pull_by_package(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    backend: "DesktopBackend",
    package: str,
    repo: str | None,
    key: str | None,
    trkorr: str | None,
    username: str | None,
    pat: str | None,
    branch: str | None,
) -> AbapGitActionResult:
    """Resolve ``package`` to one repository through the list, then pull it like a pull by key or by name."""
    label = _failure_label(repo, key, package)

    def failed(error: str) -> AbapGitActionResult:
        return AbapGitActionResult.failure_result(action="pull", repo_name=label, error=error)

    error = _validate_selector(repo, key, package)
    if error:
        return failed(error)
    try:
        # Reject every other bad parameter before SAP is touched: a one-letter name stands in for the unknown target,
        # it gives the shortest command there is, so nothing that could fit is refused for its length.
        checked = _validate_and_prepare_params("r", trkorr, username, pat, branch)
        if isinstance(checked, AbapGitActionResult):
            return failed(checked.error or "Invalid parameters")
        lang.current("sap_abapgit_pull")  # an unsupported session language must reach the caller

        def fits(value: str) -> bool:
            return isinstance(_validate_and_prepare_params(value, trkorr, username, pat, branch), PullParams)

        resolved = await _resolve_package(backend, package, fits)
    except lang.UnsupportedLanguageError:
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.exception("abapGit pull by package", extra={"repo": label})
        return failed(f"{e}. Nothing was pulled.")
    if isinstance(resolved, str):
        return failed(f"{resolved} Nothing was pulled.")

    chosen, repo, key, remark = resolved
    # the status is compared with the chosen repository here, not with the selector
    statuses: list[str] = []
    result = await _abapgit_pull_via_api(backend, repo, trkorr, username, pat, branch, key, keep_status=statuses)
    note = f"repository {chosen.name!r} (key {chosen.key or 'unknown'}) of package {chosen.package}"
    other = _other_name_in_status(statuses[0], chosen.name) if statuses else None
    if other is not None:
        selector = f"key={key!r}" if key is not None else f"repo={repo!r}"
        also = "" if result.success else f"Also: {result.error} "
        return AbapGitActionResult.failure_result(
            action="pull",
            repo_name=chosen.name,
            error=(
                f"The report says it pulled {other!r}, but the chosen one was {note}: something else may have been "
                f"pulled and its objects overwritten. {also}Next: check it with "
                f"sap_abapgit_list_repos(name={other!r}) (last pull time) and the transport. If it is the one you "
                "wanted, no second call is needed for it. If not, list the repositories again and pull "
                f"{chosen.name!r} with {selector}."
            ),
        )
    result.repo_name = chosen.name
    if result.success:
        result.message = f"Chosen {note}.{remark} {result.message}"
    else:
        hint = (result.error or "").replace("sap_abapgit_pull(key=...", "sap_abapgit_pull(package=...")
        hint = hint.replace("sap_abapgit_pull(repo=...", "sap_abapgit_pull(package=...")
        result.error = f"{hint} (Chosen {note}.)"
    return result


async def _abapgit_pull_via_api(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    backend: "DesktopBackend",
    repo: str | None,
    trkorr: str | None,
    username: str | None,
    pat: str | None,
    branch: str | None = None,
    key: str | None = None,
    package: str | None = None,
    keep_status: list[str] | None = None,
) -> AbapGitActionResult:
    """Pull changes using the Z_ABAPGIT_PULL_MCP transaction (abapGit ABAP API)."""
    if package is not None:
        return await _pull_by_package(backend, package, repo, key, trkorr, username, pat, branch)
    label = _failure_label(repo, key)
    logger.info("Starting abapGit Pull via API", extra={"repo": label})
    try:
        # Validate first: rejecting malformed input needs no SAP text, so no logon language (#1115).
        params_result = _validate_and_prepare_params(repo, trkorr, username, pat, branch, key)
        if isinstance(params_result, AbapGitActionResult):
            return params_result
        params = params_result
        label = params.label
        t = lang.current("sap_abapgit_pull")

        logger.info(
            "Calling transaction with params",
            extra={
                "repo": params.label,
                "trkorr": params.trkorr,
                "user": params.username,
                "has_pat": bool(params.pat),
            },
        )

        # Execute transaction
        tx_error = await _execute_pull_transaction(backend, params, params.label, t)
        if tx_error:
            return _check_key_outcome(tx_error, params)

        # Run pull and check for popup errors
        popup_error = await _run_pull_and_check_errors(backend, params.label)
        if popup_error:
            return _check_key_outcome(popup_error, params)

        analyzed = await _analyze_pull_result(backend, params.label, t)
        status = analyzed.message  # the branch check drops it on failure
        outcome = await _check_branch_outcome(backend, analyzed, params)
        if keep_status is None:
            outcome = _check_repo_outcome(outcome, status, params)
        elif status is not None:  # the caller compares the name itself
            keep_status.append(status)
        return _check_key_outcome(outcome, params)

    except lang.UnsupportedLanguageError:
        # An unsupported session language must reach the caller, not become a failure result.
        raise
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.exception("abapGit pull via API", extra={"repo": label})
        return AbapGitActionResult.failure_result(action="pull", repo_name=label, error=str(e))


# =============================================================================
# SE38 Verification
# =============================================================================


# =============================================================================
# Tool Registration
# =============================================================================


def register_abapgit_tools(mcp: FastMCP) -> None:
    """Register abapGit tools with the MCP server."""

    @mcp.tool(
        annotations=ToolAnnotations(
            title="abapGit List Repositories",
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "List registered abapGit repositories with their metadata. "
            "Returns repo names, Git URLs, packages, branches, last pull timestamps and (when the report "
            "provides it) the repository key, plus total_count and matched_count. "
            "Use name/package/url/key to filter instead of listing everything (a system can have hundreds of "
            "repositories): name, package and url are case-insensitive substrings, or globs when they contain "
            "* or ?; key is an exact match, digits, zero-padded to 12; all given filters must match. "
            "compact=True returns only name, package and key. "
            "Use this to discover the correct repo name before calling sap_abapgit_pull."
        ),
    )
    async def sap_abapgit_list_repos(
        name: str | None = None,
        package: str | None = None,
        url: str | None = None,
        key: str | None = None,
        compact: bool = False,
        session: str | None = None,
        agent_id: str | None = None,
    ) -> AbapGitListResult:
        """
        List registered abapGit repositories, optionally filtered.

        The complete list is always read from SAP (the report has no filter); filtering happens afterwards, so
        total_count is the number of all registered repositories and matched_count the number that match.

        Args:
            name: Case-insensitive substring or glob (* and ?) for the repository name. Optional.
            package: Same, for the ABAP package. Optional.
            url: Same, for the Git URL (never matches offline repositories). Optional.
            key: Exact abapGit repository key (1-12 digits, zero-padded to 12; surrounding blanks are stripped).
                 Optional.
            compact: Return only name, package and key per repository.
            session: Session ID (e.g., "s1", "s2"). None uses primary session.
            agent_id: Agent identifier for binding check. Optional.

        Returns:
            AbapGitListResult with the matching repositories (AbapGitRepoInfo objects, or AbapGitRepoSummary
            objects when compact=True) plus total_count and matched_count

        Example:
            sap_abapgit_list_repos(package="Z_MYAPP*", compact=True)
        """
        error = _validate_list_filters(name, package, url, key)
        if error:
            return AbapGitListResult(success=False, error=error)
        try:
            backend = await get_backend(session=session, agent_id=agent_id, tool_name="sap_abapgit_list_repos")
        except ValueError as e:
            return AbapGitListResult(success=False, error=f"Session error: {e}")
        result = await _abapgit_list_repos(backend)
        return _apply_list_filters(result, name, package, url, key, compact)

    @mcp.tool(
        annotations=ToolAnnotations(
            title="abapGit Pull",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=True,
            open_world_hint=True,
        ),
        description=(
            "abapGit pull from a git repository. "
            "WARNING: overwrites local ABAP objects. "
            "Give one of repo (full name/URL), package (exact) or key (sap_abapgit_list_repos). "
            "A failed call may still have pulled: old reports pull the first name containing a part. "
            "If the error asks for a transport, retry with trkorr=... "
            "If 'status unknown', check the last pull time before retrying. "
            "Optional branch switches the repository persistently (only on success) and clears a commit pin."
        ),
    )
    async def sap_abapgit_pull(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        repo: str | None = None,
        trkorr: str | None = None,
        username: str | None = None,
        pat: str | None = None,
        branch: str | None = None,
        key: str | None = None,
        package: str | None = None,
        session: str | None = None,
        agent_id: str | None = None,
    ) -> AbapGitActionResult:
        """
        Pull changes from a remote git repository using abapGit API.

        WARNING: Pull overwrites local ABAP objects with remote versions.
        NOTE: "Pull status unknown" means the pull may or may not have run. Check the last pull time in
        abapGit or the transport task first; only if it did not run, call again or press F8.
        IMPORTANT: All filenames must be lowercase (e.g., zcl_my_class.clas.abap, not uppercase).

        Args:
            repo: abapGit repository name (hyphens allowed, e.g. MY-PROJECT-ABAP) or its full https URL.
                  Matched exactly by the report, not a pattern. Exactly one of `repo`, `package` and `key`;
                  omit the unused ones, do not pass an empty string. Pass the full name: a status that names
                  another repository is a failure, also if `repo` is only a part of that name (which reports
                  without a TOTAL header accept; the pull has then already happened). With a URL, another name
                  is a success whose `message` asks to check, because a repository can be renamed in abapGit.
            trkorr: Transport request (optional, but error if SAP requires it).
                    If pull fails with "Transport required", retry with trkorr.
            username: GitHub username (optional for public repos)
            pat: GitHub Personal Access Token (optional for public repos).
                 Falls back to ABAPGIT_PAT env var, then GITHUB_PAT.
            branch: Branch to pull (optional): `main`, `feature/x` or `refs/heads/x`. Without it the repository
                    is pulled on its selected branch. SIDE EFFECT: switches the registered repository to this
                    branch persistently (like a branch switch in the abapGit UI) and clears a commit pin; the
                    switch is kept only if the pull succeeds and is restored on failure. The result's `branch`
                    echoes the full branch the repository is on; `sap_abapgit_list_repos` shows it too.
            key: abapGit repository key, 1 to 12 digits (zero-padded to 12), as shown by `sap_abapgit_list_repos`
                 (online repositories only). Use it instead of `repo` when name or URL is not unique: abapGit
                 allows two repositories with the same name or URL, the key is the only unique identifier.
                 Exactly one of `repo`, `package` and `key`. Unlike the `key` filter of `sap_abapgit_list_repos`,
                 it is not stripped: surrounding blanks are rejected. Needs a report version with P_KEY.
            package: ABAP package of the repository, exact name (case does not matter): no substring, no
                     wildcard, and a sub-package does not select the repository of its parent. Exactly one of
                     `repo`, `package` and `key`. The repository list is read first and the pull only starts if
                     that list is verifiably complete and exactly one online repository has this package;
                     several matches are listed in the error. It is then pulled by its key (by unique URL or
                     name if the report lists no key). `repo_name` and `message` say which repository was chosen.
                     If the report's status names another repository, the result is a failure naming both.
                     A registration changed between the list and the pull (a few seconds) is not noticed.
            session: Session ID (e.g., "s1", "s2"). None uses primary session.
            agent_id: Agent identifier for binding check. Optional.

        Returns:
            AbapGitActionResult with success status and details; for a pull by key `repo_name` is the
            repository name when the status text names it reliably, else `key <12 digits>`.

        Example:
            sap_abapgit_pull(repo="Z_PUBLIC_REPO")
            sap_abapgit_pull(repo="MY-PROJECT-ABAP")
            sap_abapgit_pull(repo="https://github.com/org/MY-PROJECT-ABAP")
            sap_abapgit_pull(repo="Z_PUBLIC_REPO", trkorr="XYZK900010")
            sap_abapgit_pull(repo="Z_PUBLIC_REPO", branch="feature/x", trkorr="XYZK900010")
            sap_abapgit_pull(key="000000000012")
            sap_abapgit_pull(package="Z_MYAPP", trkorr="XYZK900010")
            sap_abapgit_pull(key="000000000012", branch="feature/x", trkorr="XYZK900010")
        """
        try:
            backend = await get_backend(session=session, agent_id=agent_id, tool_name="sap_abapgit_pull")
        except ValueError as e:
            return AbapGitActionResult.failure_result(
                action="pull", repo_name=_failure_label(repo, key, package), error=f"Session error: {e}"
            )
        return await _abapgit_pull_via_api(backend, repo, trkorr, username, pat, branch, key, package)

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Read SE38 Source",
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
        description=(
            "Read ABAP report source code from SE38. "
            "If sap-adt is available, prefer its get_source tool. "
            "Navigates to SE38, enters the program name, and displays the source code. "
            "Useful for verifying abapGit pull operations."
        ),
    )
    async def sap_read_se38_source(  # the tool is a stub: it only reports that it is unsupported
        program_name: str,  # noqa: ARG001
        session: str | None = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Read ABAP report source code from SE38.

        Args:
            program_name: The ABAP program/report name (e.g., Z_REPORT_TEST)
            session: Session ID (e.g., "s1", "s2"). None uses primary session.
            agent_id: Agent identifier for binding check. Optional.

        Returns:
            Dict with success, source_code, program_name, error fields

        Example:
            sap_read_se38_source(program_name="Z_MY_REPORT")
        """
        try:
            backend = await get_backend(session=session, agent_id=agent_id, tool_name="sap_read_se38_source")
        except ValueError as e:
            return {"success": False, "error": f"Session error: {e}"}
        del backend
        return {
            "success": False,
            "error": "sap_read_se38_source is not supported on the desktop backend. "
            "Use sap_se38_edit to open the report in SE38 instead.",
        }
