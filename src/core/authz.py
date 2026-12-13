"""Role-based access control (RBAC) helpers for multi-user my-automation."""

from __future__ import annotations

from src.core.identity import RequestContext


class PermissionDeniedError(PermissionError):
    """Raised when a caller attempts an action restricted to the master role."""


MASTER_ONLY_ACTIONS: frozenset[str] = frozenset(
    {
        "vault.health_check",
        "channel.ask_otp",
        "daouoffice.login.force",
        "daouoffice.sync_catalog",
        "daouoffice.assign_other_member",
        "daouoffice.submit_other_draft",
        "system.manage_users",
        "gateway.cmd.sync",
    }
)

_ACTION_LABELS: dict[str, str] = {
    "vault.health_check": "시크릿 Vault 점검",
    "channel.ask_otp": "시스템 OTP 입력 요청",
    "daouoffice.login.force": "다우오피스 강제 재로그인",
    "daouoffice.sync_catalog": "다우오피스 기준 정보 동기화",
    "daouoffice.assign_other_member": "타인 명의 업무 이력 등록",
    "daouoffice.submit_other_draft": "타인 초안 승인·등록",
    "system.manage_users": "사용자·권한 관리",
    "gateway.cmd.sync": "/sync 기준 정보 동기화 명령",
}


def require_master(ctx: RequestContext, action: str) -> None:
    """Assert that the request context holds the master role, raising PermissionDeniedError otherwise."""
    if ctx.is_master:
        return
    label = _ACTION_LABELS.get(action, action)
    raise PermissionDeniedError(
        f"권한이 없습니다: '{label}' 작업은 관리자(master) 전용입니다. "
        f"(현재 사용자: {ctx.user_id}, role={ctx.role})"
    )


def require_permission(ctx: RequestContext, action: str) -> None:
    """Check whether the given RequestContext is permitted to perform an action."""
    if action in MASTER_ONLY_ACTIONS:
        require_master(ctx, action)
