"""Shared runtime configuration loader for my-automation MCP server."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_GCP_PROJECT_ID = "gen-lang-client-0110924032"
DEFAULT_DAOUOFFICE_SECRET_NAME = "daouoffice-credentials"
DEFAULT_TELEGRAM_SECRET_NAME = "telegram-bot-config"
DEFAULT_DAOUOFFICE_LOGIN_URL = "https://watchtek.daouoffice.com/login"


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

    def app_state_dir(self, app_name: str) -> Path:
        """Return isolated runtime state directory for a specific app module."""
        cleaned = app_name.strip().replace("\\", "/").strip("/")
        if not cleaned or ".." in cleaned.split("/"):
            raise ValueError(f"Invalid app_name: {app_name!r}")
        return self.state_dir / cleaned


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
    )
