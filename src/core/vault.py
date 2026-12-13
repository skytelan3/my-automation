"""Shared GCP Secret Manager vault service with strict secret redaction."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from typing import Any

from src.core.config import AppConfig


def mask_identifier(value: str) -> str:
    """Mask an identifier (such as username) so only the first two characters show."""
    cleaned = value.strip()
    if len(cleaned) <= 2:
        return "***"
    return cleaned[:2] + "***"


@dataclass(frozen=True)
class ServiceCredentials:
    """Service login credentials; never exposes plaintext password in repr."""

    service: str
    username: str
    password: str

    def __repr__(self) -> str:
        return (
            f"ServiceCredentials(service={self.service!r}, "
            f"username={mask_identifier(self.username)!r}, password='***')"
        )


@dataclass(frozen=True)
class TelegramConfig:
    """Telegram bot credentials and allowed chat ID; redacts bot token in repr."""

    bot_token: str
    allowed_chat_id: int

    def __repr__(self) -> str:
        return f"TelegramConfig(bot_token='***', allowed_chat_id={self.allowed_chat_id})"


@dataclass(frozen=True)
class SlackConfig:
    """Slack Socket Mode bot credentials; strictly redacts bot and app tokens in repr."""

    bot_token: str
    app_token: str
    master_user_id: str | None = None
    daily_report_channel_id: str | None = None

    def __repr__(self) -> str:
        return (
            "SlackConfig(bot_token='***', app_token='***', "
            f"master_user_id={self.master_user_id!r}, "
            f"daily_report_channel_id={self.daily_report_channel_id!r})"
        )


@dataclass(frozen=True)
class VaultHealthResult:
    """Non-sensitive status snapshot of GCP Secret Manager readiness."""

    ok: bool
    project_id: str
    credentials_file_path: str
    credentials_file_exists: bool
    secrets: dict[str, dict[str, Any]]
    errors: list[str]

    def to_dict(self) -> dict[str, Any]:
        """Serialize health check status into a plain dictionary."""
        return asdict(self)


class GcpVaultService:
    """Reads app and shared secrets directly from GCP Secret Manager for local execution."""

    def __init__(self, cfg: AppConfig, client: Any | None = None) -> None:
        self.cfg = cfg
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client

        from google.cloud import secretmanager

        cred_path = self.cfg.gcp_credentials_path
        if cred_path.is_file():
            self._client = secretmanager.SecretManagerServiceClient.from_service_account_file(
                str(cred_path)
            )
            return self._client

        explicit_adc = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        if explicit_adc:
            raise FileNotFoundError(
                f"GOOGLE_APPLICATION_CREDENTIALS file not found: {cred_path}"
            )

        raise FileNotFoundError(
            f"GCP service account key not found at '{cred_path}'. "
            "Download the Secret Manager Secret Accessor JSON key and save it there."
        )

    def get_secret_text(self, secret_name: str, version: str = "latest") -> str:
        """Fetch raw UTF-8 secret payload from GCP Secret Manager."""
        client = self._get_client()
        resource_name = (
            f"projects/{self.cfg.gcp_project_id}/secrets/{secret_name}/versions/{version}"
        )
        response = client.access_secret_version(request={"name": resource_name})
        return response.payload.data.decode("utf-8")

    def get_secret_json(self, secret_name: str, version: str = "latest") -> dict[str, Any]:
        """Fetch and validate a JSON object secret from GCP Secret Manager."""
        raw = self.get_secret_text(secret_name, version=version)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Secret '{secret_name}' does not contain valid JSON: {exc.msg}"
            ) from exc

        if not isinstance(parsed, dict):
            raise ValueError(f"Secret '{secret_name}' must be a JSON object.")
        return parsed

    def get_credentials(
        self, secret_name: str, service_label: str | None = None
    ) -> ServiceCredentials:
        """Load and validate username/password credentials for any configured service."""
        data = self.get_secret_json(secret_name)
        username = str(data.get("username") or "").strip()
        password = str(data.get("password") or "")
        if not username or not password:
            raise ValueError(
                f"Secret '{secret_name}' must include non-empty 'username' and 'password'."
            )
        return ServiceCredentials(
            service=service_label or secret_name,
            username=username,
            password=password,
        )

    def get_daouoffice_credentials(self) -> ServiceCredentials:
        """Load and validate DaouOffice username and password."""
        return self.get_credentials(
            self.cfg.daouoffice_secret_name,
            service_label="daouoffice",
        )

    def get_telegram_config(self) -> TelegramConfig:
        """Load and validate Telegram bot_token and allowed_chat_id."""
        data = self.get_secret_json(self.cfg.telegram_secret_name)
        bot_token = str(data.get("bot_token") or "").strip()
        raw_chat_id = data.get("allowed_chat_id")
        if not bot_token:
            raise ValueError(
                f"Secret '{self.cfg.telegram_secret_name}' must include a non-empty 'bot_token'."
            )
        if isinstance(raw_chat_id, bool) or raw_chat_id is None:
            raise ValueError(
                f"Secret '{self.cfg.telegram_secret_name}' must include integer 'allowed_chat_id'."
            )
        try:
            allowed_chat_id = int(raw_chat_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Secret '{self.cfg.telegram_secret_name}' has invalid 'allowed_chat_id'."
            ) from exc
        return TelegramConfig(bot_token=bot_token, allowed_chat_id=allowed_chat_id)

    def get_slack_config(self) -> SlackConfig:
        """Load and validate Slack bot_token, app_token, and optional master_user_id."""
        data = self.get_secret_json(self.cfg.slack_secret_name)
        bot_token = str(data.get("bot_token") or "").strip()
        app_token = str(data.get("app_token") or "").strip()
        if not bot_token:
            raise ValueError(
                f"Secret '{self.cfg.slack_secret_name}' must include a non-empty 'bot_token'."
            )
        if not app_token:
            raise ValueError(
                f"Secret '{self.cfg.slack_secret_name}' must include a non-empty 'app_token'."
            )
        if bot_token.startswith("xapp-") and app_token.startswith("xoxb-"):
            raise ValueError(
                f"Secret '{self.cfg.slack_secret_name}'의 'bot_token'과 'app_token' 값이 서로 바뀌어 있습니다. "
                "bot_token은 'xoxb-', app_token은 'xapp-'로 시작해야 합니다."
            )
        if not bot_token.startswith("xoxb-"):
            raise ValueError(
                f"Secret '{self.cfg.slack_secret_name}'의 'bot_token'은 'xoxb-'로 시작해야 합니다."
            )
        if not app_token.startswith("xapp-"):
            raise ValueError(
                f"Secret '{self.cfg.slack_secret_name}'의 'app_token'은 'xapp-'로 시작해야 합니다."
            )
        raw_master = data.get("master_user_id")
        master_user_id = (
            str(raw_master).strip()
            if raw_master is not None and str(raw_master).strip()
            else None
        )
        raw_daily_ch = data.get("daily_report_channel_id")
        daily_report_channel_id = (
            str(raw_daily_ch).strip()
            if raw_daily_ch is not None and str(raw_daily_ch).strip()
            else None
        )
        return SlackConfig(
            bot_token=bot_token,
            app_token=app_token,
            master_user_id=master_user_id,
            daily_report_channel_id=daily_report_channel_id,
        )

    def health_check(self, secret_names: list[str] | None = None) -> VaultHealthResult:
        """Verify GCP Secret Manager connectivity and secret readiness without leaking values."""
        custom_mode = secret_names is not None
        raw_targets = (
            secret_names
            if secret_names is not None
            else [self.cfg.daouoffice_secret_name, self.cfg.telegram_secret_name]
        )
        targets = list(dict.fromkeys(s.strip() for s in raw_targets if s and s.strip()))

        cred_file_exists = self.cfg.gcp_credentials_path.is_file()
        can_query = cred_file_exists or self._client is not None
        errors: list[str] = []
        secrets_status: dict[str, dict[str, Any]] = {}

        if not can_query:
            errors.append(
                f"GCP 서비스 계정 키 파일이 없습니다: {self.cfg.gcp_credentials_path}"
            )
            for name in targets:
                secrets_status[name] = {"ready": False}
            return VaultHealthResult(
                ok=False,
                project_id=self.cfg.gcp_project_id,
                credentials_file_path=str(self.cfg.gcp_credentials_path),
                credentials_file_exists=False,
                secrets=secrets_status,
                errors=errors,
            )

        for name in targets:
            try:
                if name == self.cfg.telegram_secret_name:
                    tg = self.get_telegram_config()
                    secrets_status[name] = {
                        "ready": True,
                        "type": "telegram",
                        "allowed_chat_id": tg.allowed_chat_id,
                    }
                elif name == self.cfg.slack_secret_name:
                    slack_cfg = self.get_slack_config()
                    secrets_status[name] = {
                        "ready": True,
                        "type": "slack",
                        "has_master_user_id": bool(slack_cfg.master_user_id),
                        "master_user_id": slack_cfg.master_user_id,
                    }
                elif name == self.cfg.daouoffice_secret_name:
                    creds = self.get_credentials(name, service_label="daouoffice")
                    secrets_status[name] = {
                        "ready": True,
                        "type": "credentials",
                        "username_masked": mask_identifier(creds.username),
                    }
                else:
                    data = self.get_secret_json(name)
                    if "username" in data or "password" in data:
                        creds = self.get_credentials(name)
                        secrets_status[name] = {
                            "ready": True,
                            "type": "credentials",
                            "username_masked": mask_identifier(creds.username),
                        }
                    else:
                        secrets_status[name] = {
                            "ready": True,
                            "type": "json",
                            "keys_count": len(data),
                        }
            except Exception as exc:
                secrets_status[name] = {"ready": False}
                errors.append(f"{name}: {exc}")

        if custom_mode:
            ok = bool(targets) and all(
                bool(secrets_status.get(name, {}).get("ready")) for name in targets
            )
        else:
            ok = bool(
                secrets_status.get(self.cfg.daouoffice_secret_name, {}).get("ready")
            )

        return VaultHealthResult(
            ok=ok,
            project_id=self.cfg.gcp_project_id,
            credentials_file_path=str(self.cfg.gcp_credentials_path),
            credentials_file_exists=cred_file_exists,
            secrets=secrets_status,
            errors=errors,
        )
