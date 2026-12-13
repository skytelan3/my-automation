"""Antigravity MCP stdio server hub for multi-user / multi-channel automations (my-automation)."""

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
from src.core.authz import PermissionDeniedError, require_master  # noqa: E402
from src.core.channels import ChannelError, ChannelRouter  # noqa: E402
from src.core.config import AppConfig, load_config  # noqa: E402
from src.core.history import RequestHistoryStore  # noqa: E402
from src.core.identity import RequestContext, UserRegistry  # noqa: E402
from src.core.vault import GcpVaultService  # noqa: E402

# MCP stdio reserves stdout exclusively for JSON-RPC frames; log to stderr only.
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

mcp = MCPServer("my-automation")


def _current_context(cfg: AppConfig) -> RequestContext:
    registry = UserRegistry(cfg.users_registry_path)
    return RequestContext.from_env(cfg, registry=registry)


@mcp.tool()
def user_whoami() -> dict[str, Any]:
    """Return the active caller identity, role ('master' or 'user'), channel target, and DaouOffice mapping."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        return {"ok": True, **ctx.to_safe_dict()}
    except (PermissionError, ValueError) as exc:
        return {"ok": False, "error": str(exc), "permission_denied": isinstance(exc, PermissionError)}


@mcp.tool()
def bot_usage_history(
    period: str = "week",
    user_id: str | None = None,
    profile_name: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Query bot request and token usage history from SQLite DB (non-master users are locked to own user_id)."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        cleaned_uid = user_id.strip() if user_id and user_id.strip() else None
        if not ctx.is_master:
            if cleaned_uid is not None and cleaned_uid != ctx.user_id:
                raise PermissionDeniedError(
                    "일반 사용자는 본인 요청·토큰 이력만 조회할 수 있습니다."
                )
            cleaned_uid = ctx.user_id
        return RequestHistoryStore(cfg.history_db_path).query_history(
            user_id=cleaned_uid,
            period=period,
            profile_name=profile_name,
            limit=limit,
        )
    except PermissionDeniedError as exc:
        return {"ok": False, "error": str(exc), "permission_denied": True}
    except (PermissionError, ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def vault_health_check(secret_names: list[str] | None = None) -> dict[str, Any]:
    """Check GCP Secret Manager connectivity and secret readiness without exposing any secret values (master only)."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        require_master(ctx, "vault.health_check")
        result = GcpVaultService(cfg).health_check(secret_names=secret_names)
        return result.to_dict()
    except PermissionDeniedError as exc:
        return {"ok": False, "error": str(exc), "permission_denied": True}
    except (PermissionError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def telegram_send_message(text: str) -> dict[str, Any]:
    """Send a notification message to the current caller's active interaction channel."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        channel = ChannelRouter(cfg).for_context(ctx)
        return channel.send_message(text).to_dict()
    except (PermissionError, FileNotFoundError, ValueError, ChannelError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def telegram_ask_otp(
    prompt: str = "🔐 OTP 인증 코드를 입력해 주세요.",
    timeout_seconds: int = 120,
    digits: int | None = 6,
    delete_user_message: bool = True,
) -> dict[str, Any]:
    """Request an OTP code via the master's channel and return only masked confirmation metadata (master only)."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        require_master(ctx, "channel.ask_otp")
        channel = ChannelRouter(cfg).for_system_otp()
        result = channel.ask_otp(
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            digits=digits,
            delete_user_message=delete_user_message,
        )
        return result.to_safe_dict()
    except PermissionDeniedError as exc:
        return {"ok": False, "error": str(exc), "permission_denied": True}
    except (PermissionError, FileNotFoundError, ValueError, ChannelError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def telegram_request_approval(
    summary: str,
    timeout_seconds: int = 300,
    approve_label: str = "✅ 승인",
    reject_label: str = "❌ 거절",
) -> dict[str, Any]:
    """Send an approval summary with Approve/Reject buttons to the caller's channel and wait for decision."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        channel = ChannelRouter(cfg).for_context(ctx)
        result = channel.request_approval(
            summary=summary,
            timeout_seconds=timeout_seconds,
            approve_label=approve_label,
            reject_label=reject_label,
        )
        return result.to_dict()
    except (PermissionError, FileNotFoundError, ValueError, ChannelError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_session_status(check_live: bool = True) -> dict[str, Any]:
    """Check whether the shared DaouOffice session exists and is currently authenticated."""
    try:
        cfg = load_config()
        _current_context(cfg)
        service = DaouOfficeAuthService(cfg)
        return service.check_session_status(check_live=check_live).to_dict()
    except (PermissionError, FileNotFoundError, ValueError, DaouOfficeAuthError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_login(
    force_relogin: bool = False,
    otp_timeout_seconds: int = 120,
    headless: bool = True,
) -> dict[str, Any]:
    """Ensure shared DaouOffice login using saved cookies or Vault credentials + master-routed OTP."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        service = DaouOfficeAuthService(cfg, context=ctx)
        result = service.login(
            force_relogin=force_relogin,
            otp_timeout_seconds=otp_timeout_seconds,
            headless=headless,
        )
        return result.to_dict()
    except PermissionDeniedError as exc:
        return {"ok": False, "error": str(exc), "permission_denied": True}
    except (
        PermissionError,
        FileNotFoundError,
        ValueError,
        ChannelError,
        DaouOfficeAuthError,
        RuntimeError,
    ) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_sync_catalog(collab_scan_pages: int = 3) -> dict[str, Any]:
    """Sync DaouOffice DX-part categories, team members, and collaborator contacts to local cache (master only)."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        service = DaouOfficeWorklogService(cfg, context=ctx)
        return service.sync_catalog(collab_scan_pages=collab_scan_pages)
    except PermissionDeniedError as exc:
        return {"ok": False, "error": str(exc), "permission_denied": True}
    except (PermissionError, FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_get_catalog(
    section: str = "summary",
    query: str | None = None,
) -> dict[str, Any]:
    """Read cached DaouOffice worklog categories, DX-part members, or collaborator contacts."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        service = DaouOfficeWorklogService(cfg, context=ctx)
        return service.get_catalog_info(section=section, query=query)
    except (PermissionError, FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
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
        cfg = load_config()
        ctx = _current_context(cfg)
        service = DaouOfficeWorklogService(cfg, context=ctx)
        return service.get_team_worklogs(
            period=period,
            reference_date=reference_date,
            start_date=start_date,
            end_date=end_date,
            member_names=member_names,
            include_details=include_details,
        )
    except (PermissionError, FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_get_daily_report_context(
    reference_date: str | None = None,
    include_routine_plans: bool = False,
) -> dict[str, Any]:
    """Collect team daily progress, planned next-day items, collab counts, and existing daily report doc."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        service = DaouOfficeWorklogService(cfg, context=ctx)
        return service.get_daily_report_context(
            reference_date=reference_date,
            include_routine_plans=include_routine_plans,
        )
    except (PermissionError, FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_draft_worklog(
    items: list[dict[str, Any]],
    auto_plan_prefix: bool = True,
) -> dict[str, Any]:
    """Validate and create a dry-run draft of worklogs (non-master callers are locked to own assignee)."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        service = DaouOfficeWorklogService(cfg, context=ctx)
        return service.draft_worklogs(items=items, auto_plan_prefix=auto_plan_prefix)
    except PermissionDeniedError as exc:
        return {"ok": False, "error": str(exc), "permission_denied": True}
    except (PermissionError, FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_draft_update_worklog(
    doc_id: str,
    updates: dict[str, Any],
    auto_plan_prefix: bool = True,
) -> dict[str, Any]:
    """Fetch an existing DaouOffice worklog doc and create an approval-gated update draft (own docs only for non-master)."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        service = DaouOfficeWorklogService(cfg, context=ctx)
        return service.draft_update_worklog(
            doc_id=doc_id, updates=updates, auto_plan_prefix=auto_plan_prefix
        )
    except PermissionDeniedError as exc:
        return {"ok": False, "error": str(exc), "permission_denied": True}
    except (PermissionError, FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def daouoffice_submit_worklog(
    draft_id: str,
    approval_timeout_seconds: int = 300,
) -> dict[str, Any]:
    """Send a pending worklog draft to the caller's channel for approval and submit to DaouOffice only if approved."""
    try:
        cfg = load_config()
        ctx = _current_context(cfg)
        service = DaouOfficeWorklogService(cfg, context=ctx)
        return service.submit_worklog_draft(
            draft_id=draft_id,
            approval_timeout_seconds=approval_timeout_seconds,
        )
    except PermissionDeniedError as exc:
        return {"ok": False, "error": str(exc), "permission_denied": True}
    except (
        PermissionError,
        FileNotFoundError,
        ValueError,
        ChannelError,
        DaouOfficeWorklogError,
        RuntimeError,
    ) as exc:
        return {"ok": False, "error": str(exc)}


if __name__ == "__main__":
    mcp.run(transport="stdio")
