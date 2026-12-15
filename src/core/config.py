"""Shared runtime configuration loader for my-automation MCP server."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_GCP_PROJECT_ID = "gen-lang-client-0110924032"
DEFAULT_DAOUOFFICE_SECRET_NAME = "daouoffice-credentials"
DEFAULT_TELEGRAM_SECRET_NAME = "telegram-bot-config"
DEFAULT_SLACK_SECRET_NAME = "slack-bot-config"
DEFAULT_DAOUOFFICE_LOGIN_URL = "https://watchtek.daouoffice.com/login"
_SAFE_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def default_runtime_dir() -> Path:
    """Return the local non-synced runtime directory under %LOCALAPPDATA%."""
    override = os.environ.get("MY_AUTOMATION_HOME")
    if override:
        return Path(override).expanduser()
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home()
    return base / "my_automation"


@dataclass(frozen=True)
class AppConfig:
    """Application settings resolved from runtime config.env and environment."""

    project_dir: Path
    runtime_dir: Path
    state_dir: Path
    gcp_project_id: str
    gcp_credentials_path: Path
    telegram_secret_name: str
    daouoffice_secret_name: str
    daouoffice_login_url: str
    slack_secret_name: str = DEFAULT_SLACK_SECRET_NAME
    daily_report_slack_channel: str | None = None
    agent_backend: str = "agy"
    claude_master_permission_mode: str = "acceptEdits"
    claude_use_api_key: bool = False
    max_conversation_turns: int = 5

    @property
    def users_registry_path(self) -> Path:
        """Return path to local non-synced users.json registry."""
        return self.runtime_dir / "users.json"

    @property
    def history_db_path(self) -> Path:
        """Return path to local non-synced SQLite request & token history DB."""
        return self.state_dir / "request_history.db"

    @property
    def default_profiles_path(self) -> Path:
        """Return path to repo-level pre-defined agent_profiles.json."""
        return self.project_dir / "agent_profiles.json"

    @property
    def override_profiles_path(self) -> Path:
        """Return path to optional machine-local agent_profiles.json override."""
        return self.runtime_dir / "agent_profiles.json"

    def app_state_dir(self, app_name: str) -> Path:
        """Return isolated runtime state directory for a specific app module."""
        cleaned = app_name.strip().replace("\\", "/").strip("/")
        if not cleaned or ".." in cleaned.split("/"):
            raise ValueError(f"Invalid app_name: {app_name!r}")
        return self.state_dir / cleaned

    def user_state_dir(self, user_id: str, *subparts: str) -> Path:
        """Return isolated runtime state directory scoped to a specific user_id."""
        cleaned_uid = (user_id or "").strip()
        if not _SAFE_SEGMENT_RE.fullmatch(cleaned_uid):
            raise ValueError(f"Invalid user_id: {user_id!r}")
        base = self.state_dir / "users" / cleaned_uid
        if not subparts:
            return base
        validated_parts: list[str] = []
        for part in subparts:
            cleaned_part = (part or "").strip()
            if not _SAFE_SEGMENT_RE.fullmatch(cleaned_part):
                raise ValueError(f"Invalid user_state_dir subpart: {part!r}")
            validated_parts.append(cleaned_part)
        return base.joinpath(*validated_parts)


def load_config(runtime_dir: Path | None = None) -> AppConfig:
    """Load config.env (without overriding or mutating explicit env vars) and resolve paths."""
    resolved_runtime = (runtime_dir or default_runtime_dir()).expanduser()
    env_file = resolved_runtime / "config.env"
    file_env = dotenv_values(env_file) if env_file.is_file() else {}

    def _setting(key: str, default: str = "") -> str:
        val = os.environ.get(key)
        if val is not None and val.strip():
            return val.strip()
        file_val = file_env.get(key)
        if file_val is not None and file_val.strip():
            return file_val.strip()
        return default

    cred_env = _setting("GOOGLE_APPLICATION_CREDENTIALS")
    gcp_credentials_path = (
        Path(cred_env).expanduser() if cred_env else resolved_runtime / "gcp-sa-key.json"
    )

    return AppConfig(
        project_dir=PROJECT_ROOT,
        runtime_dir=resolved_runtime,
        state_dir=resolved_runtime / "state",
        gcp_project_id=_setting("GCP_PROJECT_ID", DEFAULT_GCP_PROJECT_ID),
        gcp_credentials_path=gcp_credentials_path,
        telegram_secret_name=_setting(
            "TELEGRAM_SECRET_NAME", DEFAULT_TELEGRAM_SECRET_NAME
        ),
        daouoffice_secret_name=_setting(
            "DAOUOFFICE_SECRET_NAME", DEFAULT_DAOUOFFICE_SECRET_NAME
        ),
        daouoffice_login_url=_setting(
            "DAOUOFFICE_LOGIN_URL", DEFAULT_DAOUOFFICE_LOGIN_URL
        ),
        slack_secret_name=_setting("SLACK_SECRET_NAME", DEFAULT_SLACK_SECRET_NAME),
        daily_report_slack_channel=_setting("DAILY_REPORT_SLACK_CHANNEL") or None,
        agent_backend=_setting("AUTOMATION_BACKEND", "agy").lower(),
        claude_master_permission_mode=_setting(
            "CLAUDE_MASTER_PERMISSION_MODE", "acceptEdits"
        ),
        claude_use_api_key=_setting("CLAUDE_USE_API_KEY", "").lower()
        in {"1", "true", "yes", "on"},
        max_conversation_turns=_int_setting(_setting("MAX_CONVERSATION_TURNS"), 5),
    )


def _int_setting(raw: str, default: int) -> int:
    """Parse a non-negative int setting; fall back to default on empty/invalid input."""
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default
