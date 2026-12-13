"""Unit tests for shared core config, GCP Secret Manager vault, and my-automation MCP server."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

import pytest

from src.core.config import AppConfig, load_config
from src.core.vault import (
    GcpVaultService,
    ServiceCredentials,
    TelegramConfig,
    mask_identifier,
)
from src.mcp_server import (
    daouoffice_draft_worklog,
    daouoffice_get_catalog,
    daouoffice_get_team_worklogs,
    daouoffice_login,
    daouoffice_session_status,
    daouoffice_submit_worklog,
    daouoffice_sync_catalog,
    mcp,
    telegram_ask_otp,
    telegram_request_approval,
    telegram_send_message,
    vault_health_check,
)


@dataclass
class _FakePayload:
    data: bytes


@dataclass
class _FakeResponse:
    payload: _FakePayload


class _FakeSecretManagerClient:
    def __init__(self, secrets: dict[str, str]) -> None:
        self._secrets = secrets
        self.requested_names: list[str] = []

    def access_secret_version(self, request: dict[str, str]) -> _FakeResponse:
        name = request["name"]
        self.requested_names.append(name)
        if name not in self._secrets:
            raise RuntimeError(f"404 Secret not found: {name}")
        return _FakeResponse(payload=_FakePayload(data=self._secrets[name].encode("utf-8")))


def _make_cfg(tmp_path: Path, cred_exists: bool = False) -> AppConfig:
    cred_path = tmp_path / "gcp-sa-key.json"
    if cred_exists:
        cred_path.write_text('{"type": "service_account"}', encoding="utf-8")
    return AppConfig(
        project_dir=tmp_path,
        runtime_dir=tmp_path,
        state_dir=tmp_path / "state",
        gcp_project_id="test-project-123",
        gcp_credentials_path=cred_path,
        telegram_secret_name="telegram-bot-config",
        daouoffice_secret_name="daouoffice-credentials",
        daouoffice_login_url="https://watchtek.daouoffice.com/login",
    )


def test_secret_dataclasses_redact_sensitive_fields() -> None:
    creds = ServiceCredentials(
        service="daouoffice", username="honggildong", password="SuperSecretPassword!99"
    )
    tg = TelegramConfig(bot_token="999999:SECRET_BOT_TOKEN_XYZ", allowed_chat_id=123456789)

    assert mask_identifier("honggildong") == "ho***"
    assert mask_identifier("ab") == "***"
    assert "SuperSecretPassword!99" not in repr(creds)
    assert "SuperSecretPassword!99" not in str(creds)
    assert "ho***" in repr(creds)
    assert "daouoffice" in repr(creds)
    assert "999999:SECRET_BOT_TOKEN_XYZ" not in repr(tg)
    assert "123456789" in repr(tg)


def test_vault_loads_generic_and_app_secrets_without_exposing_plaintext(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, cred_exists=True)
    fake_client = _FakeSecretManagerClient(
        {
            "projects/test-project-123/secrets/daouoffice-credentials/versions/latest": json.dumps(
                {"username": "jdoe", "password": "MyVerySecretPassword"}
            ),
            "projects/test-project-123/secrets/telegram-bot-config/versions/latest": json.dumps(
                {"bot_token": "111:SecretTgToken", "allowed_chat_id": 987654321}
            ),
            "projects/test-project-123/secrets/redmine-api/versions/latest": json.dumps(
                {"api_key": "redmine-secret-token", "url": "https://redmine.example.com"}
            ),
        }
    )
    vault = GcpVaultService(cfg, client=fake_client)

    creds = vault.get_daouoffice_credentials()
    assert creds.service == "daouoffice"
    assert creds.username == "jdoe"
    assert creds.password == "MyVerySecretPassword"

    tg = vault.get_telegram_config()
    assert tg.bot_token == "111:SecretTgToken"
    assert tg.allowed_chat_id == 987654321

    health = vault.health_check()
    serialized = json.dumps(health.to_dict(), ensure_ascii=False)
    assert health.ok is True
    assert health.credentials_file_exists is True
    assert health.secrets["daouoffice-credentials"] == {
        "ready": True,
        "type": "credentials",
        "username_masked": "jd***",
    }
    assert health.secrets["telegram-bot-config"] == {
        "ready": True,
        "type": "telegram",
        "allowed_chat_id": 987654321,
    }
    assert health.errors == []
    assert "MyVerySecretPassword" not in serialized
    assert "111:SecretTgToken" not in serialized
    assert "jdoe" not in serialized

    custom_health = vault.health_check(secret_names=["redmine-api"])
    custom_serialized = json.dumps(custom_health.to_dict(), ensure_ascii=False)
    assert custom_health.ok is True
    assert custom_health.secrets["redmine-api"] == {
        "ready": True,
        "type": "json",
        "keys_count": 2,
    }
    assert "redmine-secret-token" not in custom_serialized


def test_vault_health_check_when_credentials_file_missing(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, cred_exists=False)
    vault = GcpVaultService(cfg)

    health = vault.health_check()
    assert health.ok is False
    assert health.credentials_file_exists is False
    assert health.secrets["daouoffice-credentials"] == {"ready": False}
    assert health.secrets["telegram-bot-config"] == {"ready": False}
    assert len(health.errors) == 1


def test_vault_health_check_handles_partial_and_malformed_secrets(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, cred_exists=True)
    fake_client = _FakeSecretManagerClient(
        {
            "projects/test-project-123/secrets/daouoffice-credentials/versions/latest": json.dumps(
                {"username": "alice", "password": "AliceSecretPassword"}
            ),
            "projects/test-project-123/secrets/telegram-bot-config/versions/latest": "{not-valid-json",
        }
    )
    vault = GcpVaultService(cfg, client=fake_client)

    health = vault.health_check()
    assert health.ok is True
    assert health.secrets["daouoffice-credentials"]["ready"] is True
    assert health.secrets["daouoffice-credentials"]["username_masked"] == "al***"
    assert health.secrets["telegram-bot-config"] == {"ready": False}
    assert len(health.errors) == 1
    assert "telegram-bot-config" in health.errors[0]
    assert "AliceSecretPassword" not in json.dumps(health.to_dict())

    bad_creds_client = _FakeSecretManagerClient(
        {
            "projects/test-project-123/secrets/daouoffice-credentials/versions/latest": json.dumps(
                {"username": "alice", "password": ""}
            )
        }
    )
    with pytest.raises(ValueError, match="non-empty"):
        GcpVaultService(cfg, client=bad_creds_client).get_credentials("daouoffice-credentials")


def test_load_config_reads_runtime_config_env_without_mutating_os_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("DAOUOFFICE_SECRET_NAME", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    (tmp_path / "config.env").write_text(
        "GCP_PROJECT_ID=custom-proj-999\nDAOUOFFICE_SECRET_NAME=custom-daou\n",
        encoding="utf-8",
    )
    cfg = load_config(runtime_dir=tmp_path)
    assert cfg.gcp_project_id == "custom-proj-999"
    assert cfg.daouoffice_secret_name == "custom-daou"
    assert cfg.gcp_credentials_path == tmp_path / "gcp-sa-key.json"
    assert cfg.app_state_dir("daouoffice") == tmp_path / "state" / "daouoffice"
    assert "GCP_PROJECT_ID" not in os.environ


def test_mcp_server_registers_and_runs_vault_health_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MY_AUTOMATION_HOME", str(tmp_path))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)

    assert mcp.name == "my-automation"
    tools = asyncio.run(mcp.list_tools())
    tool_names = [t.name for t in tools]
    assert "vault_health_check" in tool_names
    assert "telegram_send_message" in tool_names
    assert "telegram_ask_otp" in tool_names
    assert "telegram_request_approval" in tool_names
    assert "daouoffice_session_status" in tool_names
    assert "daouoffice_login" in tool_names
    assert "daouoffice_sync_catalog" in tool_names
    assert "daouoffice_get_catalog" in tool_names
    assert "daouoffice_get_team_worklogs" in tool_names
    assert "daouoffice_draft_worklog" in tool_names
    assert "daouoffice_draft_delete_worklog" in tool_names
    assert "daouoffice_submit_worklog" in tool_names
    assert "request_mcp_code_change" in tool_names

    result = vault_health_check()
    assert result["ok"] is False
    assert result["credentials_file_exists"] is False
    assert result["project_id"] == "gen-lang-client-0110924032"

    tg_send = telegram_send_message("ping")
    assert tg_send["ok"] is False
    assert "error" in tg_send

    tg_otp = telegram_ask_otp()
    assert tg_otp["ok"] is False
    assert "error" in tg_otp

    tg_app = telegram_request_approval("approve?")
    assert tg_app["ok"] is False
    assert "error" in tg_app

    daou_status = daouoffice_session_status(check_live=False)
    assert daou_status["ok"] is True
    assert daou_status["state_file_exists"] is False
    assert daou_status["authenticated"] is False

    daou_login = daouoffice_login()
    assert daou_login["ok"] is False
    assert "error" in daou_login

    daou_sync = daouoffice_sync_catalog()
    assert daou_sync["ok"] is False
    assert "error" in daou_sync

    daou_cat = daouoffice_get_catalog()
    assert daou_cat["ok"] is False
    assert "error" in daou_cat

    daou_wl = daouoffice_get_team_worklogs()
    assert daou_wl["ok"] is False
    assert "error" in daou_wl

    daou_draft = daouoffice_draft_worklog([])
    assert daou_draft["ok"] is False
    assert "error" in daou_draft

    daou_submit = daouoffice_submit_worklog("wl-missing")
    assert daou_submit["ok"] is False
    assert "error" in daou_submit
