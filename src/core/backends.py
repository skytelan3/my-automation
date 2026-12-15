"""Factory for selecting the gateway agent backend (agy by default, or Claude Code)."""

from __future__ import annotations

from typing import Any

from src.core.claude_backend import ClaudeCliBackend
from src.core.config import AppConfig
from src.core.gateway import AgyCliBackend

SUPPORTED_BACKENDS = ("agy", "claude")
DEFAULT_BACKEND = "agy"


def resolve_backend_name(cfg: AppConfig, override: str | None = None) -> str:
    """Pick the backend: CLI flag > AUTOMATION_BACKEND (env / config.env) > agy."""
    name = (override or cfg.agent_backend or DEFAULT_BACKEND).strip().lower()
    if name not in SUPPORTED_BACKENDS:
        raise ValueError(
            f"지원하지 않는 백엔드입니다: {name!r} (지원: {', '.join(SUPPORTED_BACKENDS)})"
        )
    return name


def create_backend(
    cfg: AppConfig,
    backend: str | None = None,
    *,
    mode: str = "auto",
    model: str | None = None,
    task_timeout: int = 600,
) -> Any:
    """Instantiate the selected backend. `mode` applies to agy only."""
    name = resolve_backend_name(cfg, backend)
    if name == "claude":
        return ClaudeCliBackend(
            project_dir=cfg.project_dir,
            model=model,
            timeout_seconds=task_timeout,
            cfg=cfg,
            master_permission_mode=cfg.claude_master_permission_mode,
            use_api_key=cfg.claude_use_api_key,
        )
    return AgyCliBackend(
        project_dir=cfg.project_dir,
        mode=mode,
        model=model,
        timeout_seconds=task_timeout,
        cfg=cfg,
    )


def describe_backend(backend: Any) -> str:
    """One-line banner text for the startup message."""
    exe = backend._resolve_executable()
    if isinstance(backend, ClaudeCliBackend):
        auth = "API 키" if backend.use_api_key else "로그인 구독(API 키 제외)"
        return f"claude cli : {exe} (master 권한 모드={backend.master_permission_mode}, 인증={auth})"
    return f"agy cli   : {exe} (mode={getattr(backend, 'mode', 'auto')})"
