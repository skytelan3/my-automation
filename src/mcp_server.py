"""Antigravity MCP stdio server hub for personal service automations (my-automation)."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.mcpserver import MCPServer  # noqa: E402

from src.apps.daouoffice import (  # noqa: E402
    DaouOfficeAuthError,
    DaouOfficeAuthService,
    DaouOfficeWorklogError,
    DaouOfficeWorklogService,
)
from src.core.config import load_config  # noqa: E402
from src.core.telegram import TelegramApiError, TelegramService  # noqa: E402
from src.core.vault import GcpVaultService  # noqa: E402

# MCP stdio reserves stdout exclusively for JSON-RPC frames; log to stderr only.
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

mcp = MCPServer("my-automation")


@mcp.tool()
def vault_health_check(secret_names: list[str] | None = None) -> dict[str, Any]:
    """Check GCP Secret Manager connectivity and secret readiness without exposing any secret values."""
    cfg = load_config()
    result = GcpVaultService(cfg).health_check(secret_names=secret_names)
    return result.to_dict()


@mcp.tool()
def telegram_send_message(text: str) -> dict[str, Any]:
    """Send a notification message to the configured allowed Telegram chat."""
    try:
        service = TelegramService.from_vault(load_config())
        return service.send_message(text).to_dict()
    except (FileNotFoundError, ValueError, TelegramApiError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def telegram_ask_otp(
    prompt: str = "🔐 OTP 인증 코드를 입력해 주세요.",
    timeout_seconds: int = 120,
    digits: int | None = 6,
    delete_user_message: bool = True,
) -> dict[str, Any]:
    """Request an OTP code via Telegram and return only masked confirmation metadata."""
    try:
        service = TelegramService.from_vault(load_config())
        result = service.ask_otp(
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            digits=digits,
            delete_user_message=delete_user_message,
        )
        return result.to_safe_dict()
    except (FileNotFoundError, ValueError, TelegramApiError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def telegram_request_approval(
    summary: str,
    timeout_seconds: int = 300,
    approve_label: str = "✅ 승인",
    reject_label: str = "❌ 거절",
) -> dict[str, Any]:
    """Send an approval summary with inline Approve/Reject buttons and wait for user decision."""
    try:
        service = TelegramService.from_vault(load_config())
        result = service.request_approval(
            summary=summary,
            timeout_seconds=timeout_seconds,
            approve_label=approve_label,
            reject_label=reject_label,
        )
        return result.to_dict()
    except (FileNotFoundError, ValueError, TelegramApiError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_session_status(check_live: bool = True) -> dict[str, Any]:
    """Check whether a saved DaouOffice session exists and is currently authenticated."""
    try:
        service = DaouOfficeAuthService(load_config())
        return service.check_session_status(check_live=check_live).to_dict()
    except (FileNotFoundError, ValueError, DaouOfficeAuthError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_login(
    force_relogin: bool = False,
    otp_timeout_seconds: int = 120,
    headless: bool = True,
) -> dict[str, Any]:
    """Ensure DaouOffice login using saved cookies or Vault credentials + Telegram OTP."""
    try:
        service = DaouOfficeAuthService(load_config())
        result = service.login(
            force_relogin=force_relogin,
            otp_timeout_seconds=otp_timeout_seconds,
            headless=headless,
        )
        return result.to_dict()
    except (
        FileNotFoundError,
        ValueError,
        TelegramApiError,
        DaouOfficeAuthError,
        RuntimeError,
    ) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_sync_catalog(collab_scan_pages: int = 3) -> dict[str, Any]:
    """Sync DaouOffice DX-part categories, team members, and collaborator contacts to local cache."""
    try:
        service = DaouOfficeWorklogService(load_config())
        return service.sync_catalog(collab_scan_pages=collab_scan_pages)
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_get_catalog(
    section: str = "summary",
    query: str | None = None,
) -> dict[str, Any]:
    """Read cached DaouOffice worklog categories, DX-part members, or collaborator contacts."""
    try:
        service = DaouOfficeWorklogService(load_config())
        return service.get_catalog_info(section=section, query=query)
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_get_team_worklogs(
    period: str = "today",
    reference_date: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    member_names: list[str] | None = None,
    include_details: bool | None = None,
) -> dict[str, Any]:
    """Query and summarize DX-part team worklogs for today, week, month, or custom date range."""
    try:
        service = DaouOfficeWorklogService(load_config())
        return service.get_team_worklogs(
            period=period,
            reference_date=reference_date,
            start_date=start_date,
            end_date=end_date,
            member_names=member_names,
            include_details=include_details,
        )
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_draft_worklog(
    items: list[dict[str, Any]],
    auto_plan_prefix: bool = True,
) -> dict[str, Any]:
    """Validate and create a dry-run draft of one or more DaouOffice worklogs for approval."""
    try:
        service = DaouOfficeWorklogService(load_config())
        return service.draft_worklogs(items=items, auto_plan_prefix=auto_plan_prefix)
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_submit_worklog(
    draft_id: str,
    approval_timeout_seconds: int = 300,
) -> dict[str, Any]:
    """Send a pending worklog draft to Telegram for approval and submit to DaouOffice only if approved."""
    try:
        service = DaouOfficeWorklogService(load_config())
        return service.submit_worklog_draft(
            draft_id=draft_id,
            approval_timeout_seconds=approval_timeout_seconds,
        )
    except (
        FileNotFoundError,
        ValueError,
        TelegramApiError,
        DaouOfficeWorklogError,
        RuntimeError,
    ) as exc:
        return {"ok": False, "error": str(exc)}


if __name__ == "__main__":
    mcp.run(transport="stdio")
