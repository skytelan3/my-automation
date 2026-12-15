"""Local CLI helper for Vault, user registry, MCP inspection, and gateway daemon."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
from pathlib import Path
import sys
from typing import Any

from src.apps.daouoffice import (
    DaouOfficeAuthError,
    DaouOfficeAuthService,
    DaouOfficeWorklogError,
    DaouOfficeWorklogService,
)
from src.apps.daouoffice.catalog import CATALOG_FILENAME, load_catalog
from src.core.broker import InteractionBroker
from src.core.channels import (
    ChannelError,
    SlackChannelAdapter,
    TelegramChannelAdapter,
)
from src.core.channels.slack import (
    SlackApiError,
    discover_slack_channels,
    discover_slack_users,
)
from src.core.config import load_config
from src.core.backends import SUPPORTED_BACKENDS, create_backend, describe_backend
from src.core.gateway import AutomationGateway
from src.core.history import RequestHistoryStore
from src.core.identity import (
    ROLE_MASTER,
    ROLE_USER,
    UserProfile,
    UserRegistry,
    build_default_master_profile,
)
from src.core.profiles import AgentProfileRegistry
from src.core.telegram import TelegramApiError, TelegramService, discover_chat_ids
from src.core.telegram_bridge import TelegramBridge
from src.core.vault import GcpVaultService
from src.mcp_server import mcp


def cmd_check_vault(secret_names: list[str] | None = None) -> int:
    """Run GCP Secret Manager health check and print masked summary."""
    cfg = load_config()
    result = GcpVaultService(cfg).health_check(secret_names=secret_names)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))

    if not result.credentials_file_exists:
        print(
            "\n[안내] GCP 서비스 계정 키 파일이 아직 없습니다.\n"
            f"  1) GCP Console (프로젝트: {cfg.gcp_project_id})에서 'Secret Manager Secret Accessor' 역할의 서비스 계정(예: my-automation-vault) JSON 키를 발급하세요.\n"
            f"  2) 다운로드한 키를 '{cfg.gcp_credentials_path}' 경로에 저장하세요.\n"
            "  3) Secret Manager에 'daouoffice-credentials' (필수) 및 'telegram-bot-config' (2단계) 시크릿을 등록하세요."
        )
        return 1

    if not result.ok:
        print("\n[안내] 필수 시크릿 조회에 실패했습니다. 위 errors 항목을 확인해 주세요.")
        return 1

    tg_ready = result.secrets.get(cfg.telegram_secret_name, {}).get("ready", False)
    if secret_names is None and not tg_ready:
        print("\n[안내] 다우오피스 시크릿은 정상이며, 'telegram-bot-config'는 2단계에서 등록하면 됩니다.")
    else:
        print("\n[완료] GCP Secret Manager 시크릿 점검을 통과했습니다.")
    return 0


def cmd_mcp_info() -> int:
    """Print registered MCP server name, tools, and runtime directory paths."""
    cfg = load_config()
    tools = asyncio.run(mcp.list_tools())
    info = {
        "server_name": mcp.name,
        "tools": [
            {
                "name": t.name,
                "description": t.description,
            }
            for t in tools
        ],
        "project_dir": str(cfg.project_dir),
        "runtime_dir": str(cfg.runtime_dir),
        "users_registry_path": str(cfg.users_registry_path),
        "gcp_project_id": cfg.gcp_project_id,
        "gcp_credentials_path": str(cfg.gcp_credentials_path),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_telegram_find_chat_id() -> int:
    """Prompt for bot token securely and print recent chat IDs."""
    token = getpass.getpass("Telegram Bot Token (입력 내용은 화면에 표시되지 않습니다): ").strip()
    if not token:
        print(json.dumps({"ok": False, "error": "봇 토큰이 비어 있습니다."}, ensure_ascii=False, indent=2))
        return 1
    try:
        info = discover_chat_ids(token)
    except (ValueError, TelegramApiError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps({"ok": True, **info}, ensure_ascii=False, indent=2))
    if not info["chats"]:
        print(
            "\n[안내] 최근 대화 기록이 없습니다. 텔레그램에서 해당 봇에게 '/start' 메시지를 먼저 보낸 뒤 다시 실행해 주세요."
        )
    return 0


def cmd_telegram_send(text: str) -> int:
    """Send a test message using telegram-bot-config from GCP Secret Manager."""
    try:
        result = TelegramService.from_vault(load_config()).send_message(text)
    except (FileNotFoundError, ValueError, ChannelError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_telegram_ask_otp(
    prompt: str,
    timeout: int,
    digits: int | None,
    delete_user_message: bool = True,
) -> int:
    """Request an OTP via Telegram and print masked confirmation metadata."""
    try:
        result = TelegramService.from_vault(load_config()).ask_otp(
            prompt=prompt,
            timeout_seconds=timeout,
            digits=digits,
            delete_user_message=delete_user_message,
        )
    except (FileNotFoundError, ValueError, ChannelError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_safe_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def cmd_telegram_approval(summary: str, timeout: int) -> int:
    """Send an approval button prompt via Telegram and wait for user decision."""
    try:
        result = TelegramService.from_vault(load_config()).request_approval(
            summary=summary,
            timeout_seconds=timeout,
        )
    except (FileNotFoundError, ValueError, ChannelError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def cmd_daouoffice_status(check_live: bool = True) -> int:
    """Check saved DaouOffice session state."""
    try:
        status = DaouOfficeAuthService(load_config()).check_session_status(
            check_live=check_live
        )
    except (FileNotFoundError, ValueError, DaouOfficeAuthError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(status.to_dict(), ensure_ascii=False, indent=2))
    return 0 if status.ok else 1


def cmd_daouoffice_login(
    force_relogin: bool = False,
    headless: bool = True,
    otp_timeout: int = 120,
) -> int:
    """Run DaouOffice login (session reuse or Vault credentials + master OTP)."""
    try:
        result = DaouOfficeAuthService(load_config()).login(
            force_relogin=force_relogin,
            otp_timeout_seconds=otp_timeout,
            headless=headless,
        )
    except (
        FileNotFoundError,
        ValueError,
        ChannelError,
        DaouOfficeAuthError,
        RuntimeError,
    ) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def cmd_daouoffice_draft(json_str: str | None = None, json_file: str | None = None) -> int:
    """Validate and preview a worklog draft from JSON input without submitting."""
    try:
        if json_file:
            raw = Path(json_file).read_text(encoding="utf-8")
        elif json_str:
            raw = json_str
        else:
            raise ValueError("--json 또는 --json-file 중 하나를 지정해야 합니다.")
        parsed = json.loads(raw)
        items = parsed if isinstance(parsed, list) else [parsed]
        res = DaouOfficeWorklogService(load_config()).draft_worklogs(items=items)
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_draft_update(
    doc_id: str,
    json_str: str | None = None,
    json_file: str | None = None,
) -> int:
    """Validate and preview an update draft for an existing worklog doc without submitting."""
    try:
        if json_file:
            raw = Path(json_file).read_text(encoding="utf-8")
        elif json_str:
            raw = json_str
        else:
            raise ValueError("--json 또는 --json-file 중 하나를 지정해야 합니다.")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("수정할 필드는 JSON 객체({}) 형태여야 합니다.")
        res = DaouOfficeWorklogService(load_config()).draft_update_worklog(
            doc_id=doc_id, updates=parsed
        )
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_submit(draft_id: str, timeout: int = 300) -> int:
    """Request approval and submit a saved worklog draft to DaouOffice."""
    try:
        res = DaouOfficeWorklogService(load_config()).submit_worklog_draft(
            draft_id=draft_id, approval_timeout_seconds=timeout
        )
    except (
        FileNotFoundError,
        ValueError,
        ChannelError,
        DaouOfficeWorklogError,
        RuntimeError,
    ) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_sync_catalog(pages: int = 3) -> int:
    """Sync DaouOffice DX-part categories and contacts to local cache."""
    try:
        res = DaouOfficeWorklogService(load_config()).sync_catalog(collab_scan_pages=pages)
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_catalog(section: str = "summary", query: str | None = None) -> int:
    """Print cached DaouOffice worklog categories or contacts."""
    try:
        res = DaouOfficeWorklogService(load_config()).get_catalog_info(
            section=section, query=query
        )
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_worklogs(
    period: str = "today",
    reference_date: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    member_names: list[str] | None = None,
    include_details: bool | None = None,
) -> int:
    """Query DX-part team worklogs for today, week, month, or custom range."""
    try:
        res = DaouOfficeWorklogService(load_config()).get_team_worklogs(
            period=period,
            reference_date=reference_date,
            start_date=start_date,
            end_date=end_date,
            member_names=member_names,
            include_details=include_details,
        )
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_daily_context(
    reference_date: str | None = None,
    include_routine_plans: bool = False,
) -> int:
    """Print aggregated daily report context (progress, next-day plans, existing report)."""
    try:
        res = DaouOfficeWorklogService(load_config()).get_daily_report_context(
            reference_date=reference_date,
            include_routine_plans=include_routine_plans,
        )
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_user_init(
    display_name: str | None = None,
    telegram_id: str | None = None,
    slack_id: str | None = None,
    daouoffice_name: str | None = None,
    default_channel: str | None = None,
) -> int:
    """Initialize users.json with a default master account from Vault & catalog."""
    cfg = load_config()
    reg = UserRegistry(cfg.users_registry_path)
    resolved_tg_id = telegram_id
    if not resolved_tg_id:
        try:
            tg_cfg = GcpVaultService(cfg).get_telegram_config()
            resolved_tg_id = str(tg_cfg.allowed_chat_id)
        except Exception:
            resolved_tg_id = None

    resolved_slack_id = slack_id
    if not resolved_slack_id:
        try:
            slack_cfg = GcpVaultService(cfg).get_slack_config()
            resolved_slack_id = slack_cfg.master_user_id
        except Exception:
            resolved_slack_id = None

    resolved_member_id: str | None = None
    resolved_daou_name: str | None = daouoffice_name
    resolved_display_name = display_name
    catalog_path = cfg.app_state_dir("daouoffice") / CATALOG_FILENAME
    if catalog_path.is_file():
        try:
            cat = load_catalog(catalog_path) or {}
            me = cat.get("me") if isinstance(cat.get("me"), dict) else None
            if me:
                resolved_member_id = str(me.get("id") or "") or None
                if not resolved_daou_name:
                    resolved_daou_name = str(me.get("name") or "") or None
                if not resolved_display_name:
                    resolved_display_name = (
                        str(me.get("full_name") or me.get("name") or "") or None
                    )
        except ValueError:
            pass

    channels: dict[str, str] = {}
    if resolved_tg_id:
        channels["telegram"] = str(resolved_tg_id).strip()
    if resolved_slack_id:
        channels["slack"] = str(resolved_slack_id).strip()

    chosen_default = (
        default_channel.strip().lower()
        if default_channel and default_channel.strip()
        else ("slack" if resolved_slack_id and not resolved_tg_id else "telegram")
    )
    profile = UserProfile(
        user_id="master",
        display_name=resolved_display_name or "Master",
        role=ROLE_MASTER,
        channels=channels,
        daouoffice_member_id=resolved_member_id,
        daouoffice_name=resolved_daou_name,
        default_channel=chosen_default,
        enabled=True,
    )
    try:
        saved = reg.upsert_user(profile)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "registry_path": str(cfg.users_registry_path),
                "user": saved.to_dict(),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_user_list() -> int:
    """List all registered users from %LOCALAPPDATA%\\my_automation\\users.json."""
    cfg = load_config()
    reg = UserRegistry(cfg.users_registry_path)
    if not reg.exists():
        print(
            json.dumps(
                {
                    "ok": True,
                    "registry_exists": False,
                    "registry_path": str(cfg.users_registry_path),
                    "users": [],
                    "hint": "아직 users.json이 없습니다. `cli.py user-init`으로 초기 master를 생성할 수 있습니다.",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    users = [u.to_dict() for u in reg.list_users(include_disabled=True)]
    print(
        json.dumps(
            {
                "ok": True,
                "registry_exists": True,
                "registry_path": str(cfg.users_registry_path),
                "count": len(users),
                "users": users,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_user_add(
    user_id: str,
    role: str,
    display_name: str,
    telegram_id: str | None = None,
    slack_id: str | None = None,
    daouoffice_id: str | None = None,
    daouoffice_name: str | None = None,
    default_channel: str = "telegram",
    disabled: bool = False,
) -> int:
    """Add or update a user in users.json (auto-resolving daouoffice_id from catalog if name given)."""
    cfg = load_config()
    reg = UserRegistry(cfg.users_registry_path)

    resolved_member_id = daouoffice_id
    resolved_daou_name = daouoffice_name
    if not resolved_member_id and resolved_daou_name:
        catalog_path = cfg.app_state_dir("daouoffice") / CATALOG_FILENAME
        if catalog_path.is_file():
            cat = load_catalog(catalog_path) or {}
            matches = [
                m
                for m in (cat.get("team_members") or [])
                if isinstance(m, dict)
                and (
                    m.get("name") == resolved_daou_name
                    or m.get("full_name") == resolved_daou_name
                )
            ]
            if len(matches) == 1:
                resolved_member_id = str(matches[0].get("id") or "") or None
                resolved_daou_name = str(matches[0].get("name") or resolved_daou_name)
            elif len(matches) > 1:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": f"다우오피스 이름 '{resolved_daou_name}'이 여러 명과 일치합니다. --daouoffice-id를 직접 지정해 주세요.",
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 1

    channels: dict[str, str] = {}
    if telegram_id:
        channels["telegram"] = telegram_id.strip()
    if slack_id:
        channels["slack"] = slack_id.strip()

    try:
        profile = UserProfile(
            user_id=user_id,
            display_name=display_name,
            role=role,
            channels=channels,
            daouoffice_member_id=resolved_member_id,
            daouoffice_name=resolved_daou_name,
            default_channel=default_channel,
            enabled=not disabled,
        )
        saved = reg.upsert_user(profile)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "registry_path": str(cfg.users_registry_path),
                "user": saved.to_dict(),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_user_remove(user_id: str) -> int:
    """Remove a user from users.json."""
    cfg = load_config()
    reg = UserRegistry(cfg.users_registry_path)
    try:
        removed = reg.remove_user(user_id)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(
        json.dumps(
            {"ok": removed, "user_id": user_id, "removed": removed},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if removed else 1


def cmd_slack_find_users(query: str | None = None) -> int:
    """List workspace members from slack-bot-config for users.json setup."""
    try:
        cfg = load_config()
        slack_cfg = GcpVaultService(cfg).get_slack_config()
        info = discover_slack_users(slack_cfg.bot_token, query=query)
    except (FileNotFoundError, ValueError, SlackApiError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"ok": True, **info}, ensure_ascii=False, indent=2))
    return 0


def cmd_slack_channels(query: str | None = None) -> int:
    """List accessible public/private Slack channels so operator can pick a channel ID."""
    try:
        cfg = load_config()
        slack_cfg = GcpVaultService(cfg).get_slack_config()
        info = discover_slack_channels(slack_cfg.bot_token, query=query)
    except (FileNotFoundError, ValueError, SlackApiError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps({"ok": True, **info}, ensure_ascii=False, indent=2))
    return 0


def cmd_history(
    period: str = "week",
    user_id: str | None = None,
    profile_name: str | None = None,
    limit: int = 20,
) -> int:
    """Query bot request and token usage history from local SQLite DB."""
    try:
        cfg = load_config()
        report = RequestHistoryStore(cfg.history_db_path).query_history(
            user_id=user_id,
            period=period,
            profile_name=profile_name,
            limit=limit,
        )
    except (ValueError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_slack_send(text: str, target_id: str | None = None) -> int:
    """Send a test Slack DM/channel message using slack-bot-config."""
    try:
        adapter = SlackChannelAdapter.from_vault(load_config())
        result = adapter.send_message(text, target_id=target_id)
    except (FileNotFoundError, ValueError, ChannelError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_slack_approval(
    summary: str, target_id: str | None = None, timeout: int = 300
) -> int:
    """Send a Slack Block Kit Approve/Reject prompt and wait for decision."""
    try:
        adapter = SlackChannelAdapter.from_vault(load_config())
        result = adapter.request_approval(
            summary=summary,
            timeout_seconds=timeout,
            target_id=target_id,
        )
    except (FileNotFoundError, ValueError, ChannelError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def cmd_slack_ask_otp(
    prompt: str,
    target_id: str | None = None,
    timeout: int = 120,
    digits: int | None = 6,
) -> int:
    """Request an OTP code via Slack zero-trace modal and print masked confirmation metadata."""
    try:
        adapter = SlackChannelAdapter.from_vault(load_config())
        result = adapter.ask_otp(
            prompt=prompt,
            timeout_seconds=timeout,
            digits=digits,
            target_id=target_id,
        )
    except (FileNotFoundError, ValueError, ChannelError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_safe_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def cmd_profiles() -> int:
    """List pre-defined agent profiles and their configured model/routing rules."""
    cfg = load_config()
    try:
        reg = AgentProfileRegistry.from_config(cfg)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    profiles = [p.to_dict() for p in reg.list_profiles()]
    print(
        json.dumps(
            {
                "ok": True,
                "default_profiles_path": str(cfg.default_profiles_path),
                "default_profiles_exists": cfg.default_profiles_path.is_file(),
                "override_profiles_path": str(cfg.override_profiles_path),
                "override_profiles_exists": cfg.override_profiles_path.is_file(),
                "count": len(profiles),
                "profiles": profiles,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_gateway(
    channels: list[str] | None = None,
    mode: str = "auto",
    model: str | None = None,
    poll_timeout: int = 20,
    task_timeout: int = 600,
    backend_name: str | None = None,
) -> int:
    """Start the multi-channel / multi-user AutomationGateway daemon."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    cfg = load_config()
    selected = list(
        dict.fromkeys(c.strip().lower() for c in (channels or ["telegram"]) if c.strip())
    )
    adapters: dict[str, Any] = {}
    fallback_channels: dict[str, str] = {}

    for ch in selected:
        if ch == "telegram":
            tg = TelegramService.from_vault(cfg)
            fallback_channels["telegram"] = str(tg._config.allowed_chat_id)
            adapters["telegram"] = TelegramChannelAdapter(tg)
        elif ch == "slack":
            slack_adapter = SlackChannelAdapter.from_vault(cfg)
            if slack_adapter._config.master_user_id:
                fallback_channels["slack"] = slack_adapter._config.master_user_id
            adapters["slack"] = slack_adapter
        else:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"지원하지 않는 채널입니다: '{ch}' (지원: telegram, slack)",
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 1

    fallback_master = UserProfile(
        user_id="master",
        display_name="Master",
        role=ROLE_MASTER,
        channels=fallback_channels,
        default_channel=selected[0] if selected else "telegram",
        enabled=True,
    )
    registry = UserRegistry(
        cfg.users_registry_path,
        fallback_master=fallback_master,
    )
    broker = InteractionBroker(cfg.app_state_dir("interaction_broker"))
    profile_reg = AgentProfileRegistry.from_config(cfg)
    backend = create_backend(
        cfg, backend_name, mode=mode, model=model, task_timeout=task_timeout
    )
    backend_line = describe_backend(backend)
    users_count = len(registry.list_users(include_disabled=False))
    profiles_summary = ", ".join(
        f"{p.name}={backend.resolve_model(p) or 'CLI기본'}" for p in profile_reg.list_profiles()
    )
    gw = AutomationGateway(
        cfg=cfg,
        adapters=adapters,
        backend=backend,
        registry=registry,
        broker=broker,
        poll_timeout=poll_timeout,
        profile_registry=profile_reg,
    )
    print(
        f"[my-automation] AutomationGateway를 시작합니다.\n"
        f"  - workspace : {cfg.project_dir}\n"
        f"  - backend   : {backend.name}\n"
        f"  - {backend_line}\n"
        f"  - channels  : {', '.join(adapters.keys())}\n"
        f"  - users     : {users_count}명 / 동시 슬롯: {gw.max_concurrent_users} ({cfg.users_registry_path})\n"
        f"  - sessions  : {gw.max_conversation_turns or '무제한'}턴마다 새 대화 (MAX_CONVERSATION_TURNS)\n"
        f"  - profiles  : {profiles_summary}\n"
        f"  - broker    : {broker.broker_dir}\n"
        "종료하려면 Ctrl+C 를 누르세요."
    )
    gw.run_forever()
    return 0


def cmd_telegram_bridge(
    mode: str = "auto",
    model: str | None = None,
    poll_timeout: int = 20,
    task_timeout: int = 600,
    backend_name: str | None = None,
) -> int:
    """Start the Telegram <-> agent CLI bidirectional bridge daemon."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    cfg = load_config()
    telegram = TelegramService.from_vault(cfg)
    backend = create_backend(
        cfg, backend_name, mode=mode, model=model, task_timeout=task_timeout
    )
    print(
        f"[my-automation] Telegram 브리지를 시작합니다.\n"
        f"  - workspace : {cfg.project_dir}\n"
        f"  - {describe_backend(backend)}\n"
        f"  - broker    : {cfg.app_state_dir('interaction_broker')}\n"
        "종료하려면 Ctrl+C 를 누르세요."
    )
    bridge = TelegramBridge(
        cfg=cfg,
        telegram=telegram,
        backend=backend,
        poll_timeout=poll_timeout,
    )
    bridge.run_forever()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="my-automation MCP 로컬 점검 도구")
    sub = parser.add_subparsers(dest="command", required=True)

    p_vault = sub.add_parser("check-vault", help="GCP Secret Manager 연결 및 시크릿 준비 상태 점검")
    p_vault.add_argument(
        "--secrets",
        nargs="+",
        default=None,
        help="점검할 시크릿 이름 목록 (미지정 시 daouoffice-credentials, telegram-bot-config 확인)",
    )

    sub.add_parser("mcp-info", help="MCP 서버 이름, 등록된 도구 목록 및 런타임 경로 확인")

    sub.add_parser(
        "telegram-find-chat-id",
        help="봇 토큰을 안전하게 입력받아 본인 Telegram chat_id 조회",
    )

    p_tg_send = sub.add_parser("telegram-send", help="Telegram 알림 메시지 발송 테스트")
    p_tg_send.add_argument("text", help="발송할 메시지 내용")

    p_tg_otp = sub.add_parser("telegram-ask-otp", help="Telegram OTP 입력 요청 테스트")
    p_tg_otp.add_argument(
        "--prompt",
        default="🔐 OTP 인증 코드를 입력해 주세요.",
        help="사용자에게 보낼 OTP 요청 문구",
    )
    p_tg_otp.add_argument("--timeout", type=int, default=120, help="대기 시간(초)")
    p_tg_otp.add_argument(
        "--digits",
        type=int,
        default=6,
        help="요구할 숫자 자릿수 (0 이하 지정 시 자유 형식)",
    )
    p_tg_otp.add_argument(
        "--keep-message",
        action="store_true",
        help="OTP 수신 후 사용자가 입력한 텔레그램 메시지를 자동 삭제하지 않고 유지",
    )

    p_tg_app = sub.add_parser("telegram-approval", help="Telegram [승인/거절] 인라인 버튼 테스트")
    p_tg_app.add_argument("summary", help="승인 요청 요약 메시지")
    p_tg_app.add_argument("--timeout", type=int, default=300, help="대기 시간(초)")

    p_daou_status = sub.add_parser(
        "daouoffice-status", help="저장된 다우오피스 세션 상태 확인"
    )
    p_daou_status.add_argument(
        "--offline",
        action="store_true",
        help="브라우저 접속 없이 로컬 storage_state.json 파일 존재 여부만 확인",
    )

    p_daou_login = sub.add_parser(
        "daouoffice-login", help="다우오피스 로그인 및 세션 저장 테스트"
    )
    p_daou_login.add_argument(
        "--force",
        action="store_true",
        help="저장된 세션을 건너뛰고 ID/PW(+OTP) 재로그인 수행",
    )
    p_daou_login.add_argument(
        "--headed",
        action="store_true",
        help="브라우저 창을 띄워서 로그인 과정 확인",
    )
    p_daou_login.add_argument(
        "--otp-timeout",
        type=int,
        default=120,
        help="텔레그램 OTP 입력 대기 시간(초)",
    )

    p_daou_sync = sub.add_parser(
        "daouoffice-sync-catalog",
        help="115. DX파트 업무구분·팀원·담당자 로컬 캐시 동기화",
    )
    p_daou_sync.add_argument(
        "--pages",
        type=int,
        default=3,
        help="유관 부서 담당자 수집을 위해 스캔할 협업 이력 페이지 수",
    )

    p_daou_cat = sub.add_parser(
        "daouoffice-catalog",
        help="로컬에 캐시된 업무구분·팀원·담당자 정보 조회",
    )
    p_daou_cat.add_argument(
        "--section",
        choices=["summary", "categories", "team_members", "contacts", "departments", "keywords"],
        default="summary",
        help="조회할 섹션",
    )
    p_daou_cat.add_argument("--query", default=None, help="담당자/부서 검색어")

    p_daou_wl = sub.add_parser(
        "daouoffice-worklogs",
        help="DX파트 팀원 일간·주간·월간 업무 이력 조회",
    )
    p_daou_wl.add_argument(
        "--period",
        choices=["today", "yesterday", "week", "last_week", "month", "last_month", "custom"],
        default="today",
        help="조회 기간",
    )
    p_daou_wl.add_argument("--date", default=None, help="기준 날짜 (YYYY-MM-DD)")
    p_daou_wl.add_argument("--start", default=None, help="custom 시작일 (YYYY-MM-DD)")
    p_daou_wl.add_argument("--end", default=None, help="custom 종료일 (YYYY-MM-DD)")
    p_daou_wl.add_argument("--members", nargs="+", default=None, help="조회할 팀원 이름 목록")
    detail_grp = p_daou_wl.add_mutually_exclusive_group()
    detail_grp.add_argument("--details", action="store_true", help="본문(업무내용)까지 상세 조회")
    detail_grp.add_argument("--no-details", action="store_true", help="목록 요약만 조회")

    p_daou_ctx = sub.add_parser(
        "daouoffice-daily-context",
        help="일간 보고 생성/업데이트용 팀원 실적·명일 계획·기존 보고 컨텍스트 조회",
    )
    p_daou_ctx.add_argument("--date", default=None, help="기준 날짜 (YYYY-MM-DD)")
    p_daou_ctx.add_argument(
        "--include-routine-plans",
        action="store_true",
        help="일간 회의·상시 등 정례 계획 항목도 함께 포함",
    )

    p_daou_draft = sub.add_parser(
        "daouoffice-draft",
        help="업무 이력 초안 생성 및 검증 (Dry-run, 실제 등록 안 함)",
    )
    draft_src = p_daou_draft.add_mutually_exclusive_group(required=True)
    draft_src.add_argument("--json", dest="json_str", help="초안 항목 JSON 문자열")
    draft_src.add_argument("--json-file", dest="json_file", help="초안 항목 JSON 파일 경로")

    p_daou_draft_upd = sub.add_parser(
        "daouoffice-draft-update",
        help="기존 업무 이력 수정 초안 생성 및 Diff 검증 (Dry-run)",
    )
    p_daou_draft_upd.add_argument("doc_id", help="수정할 기존 문서 ID")
    upd_src = p_daou_draft_upd.add_mutually_exclusive_group(required=True)
    upd_src.add_argument("--json", dest="json_str", help="수정 필드 JSON 객체 문자열")
    upd_src.add_argument("--json-file", dest="json_file", help="수정 필드 JSON 파일 경로")

    p_daou_submit = sub.add_parser(
        "daouoffice-submit",
        help="[승인/거절] 확인 후 저장된 초안을 다우오피스에 등록",
    )
    p_daou_submit.add_argument("draft_id", help="daouoffice-draft가 발급한 초안 ID")
    p_daou_submit.add_argument("--timeout", type=int, default=300, help="승인 대기 시간(초)")

    p_user_init = sub.add_parser(
        "user-init",
        help="Vault 및 다우오피스 카탈로그를 바탕으로 초기 master 계정(users.json) 생성",
    )
    p_user_init.add_argument("--name", default=None, help="표시 이름 (미지정 시 카탈로그 me 이름)")
    p_user_init.add_argument("--telegram-id", default=None, help="텔레그램 chat_id 직접 지정")
    p_user_init.add_argument("--slack-id", default=None, help="슬랙 user_id(U...) 직접 지정")
    p_user_init.add_argument("--daouoffice-name", default=None, help="다우오피스 이름")
    p_user_init.add_argument("--default-channel", default=None, help="기본 채널 (telegram 또는 slack)")

    p_slack_users = sub.add_parser(
        "slack-find-users",
        help="Slack 워크스페이스 사용자 목록 조회 (users.json 등록용 U... ID 확인)",
    )
    p_slack_users.add_argument("--query", default=None, help="이름/아이디 검색어")

    p_slack_ch = sub.add_parser(
        "slack-channels",
        help="봇이 조회 가능한 Slack 공개/비공개 채널 목록 조회 (일간 보고 공용 채널 ID 확인용)",
    )
    p_slack_ch.add_argument("--query", default=None, help="채널명 검색어")

    p_history = sub.add_parser(
        "history",
        help="로컬 SQLite DB(request_history.db)의 봇 요청·토큰 이력 조회",
    )
    p_history.add_argument(
        "--period",
        choices=["today", "yesterday", "week", "last_week", "month", "all"],
        default="week",
        help="조회 기간 (기본: week)",
    )
    p_history.add_argument("--user", default=None, help="특정 사용자 user_id 필터")
    p_history.add_argument("--profile", default=None, help="특정 프로필명 필터")
    p_history.add_argument("--limit", type=int, default=20, help="최근 건수 제한 (기본: 20)")

    p_slack_send = sub.add_parser("slack-send", help="Slack DM/채널 메시지 발송 테스트")
    p_slack_send.add_argument("text", help="발송할 메시지 내용")
    p_slack_send.add_argument("--target", default=None, help="대상 Slack user_id(U...) 또는 channel_id(D...)")

    p_slack_app = sub.add_parser("slack-approval", help="Slack Block Kit [승인/거절] 버튼 테스트")
    p_slack_app.add_argument("summary", help="승인 요청 요약 메시지")
    p_slack_app.add_argument("--target", default=None, help="대상 Slack user_id(U...) 또는 channel_id(D...)")
    p_slack_app.add_argument("--timeout", type=int, default=300, help="대기 시간(초)")

    p_slack_otp = sub.add_parser("slack-ask-otp", help="Slack 모달 OTP 입력 요청 테스트")
    p_slack_otp.add_argument("--prompt", default="🔐 OTP 인증 코드를 입력해 주세요.", help="안내 문구")
    p_slack_otp.add_argument("--target", default=None, help="대상 Slack user_id(U...) 또는 channel_id(D...)")
    p_slack_otp.add_argument("--timeout", type=int, default=120, help="대기 시간(초)")
    p_slack_otp.add_argument("--digits", type=int, default=6, help="숫자 자릿수 (0 이하 시 자유 형식)")

    sub.add_parser("user-list", help="등록된 멀티유저 목록(users.json) 조회")

    p_user_add = sub.add_parser(
        "user-add",
        help="사용자 추가 또는 수정 (master / user 역할 및 채널 ID 매핑)",
    )
    p_user_add.add_argument("user_id", help="내부 사용자 ID (영문·숫자·_-)")
    p_user_add.add_argument(
        "--role",
        choices=[ROLE_MASTER, ROLE_USER],
        default=ROLE_USER,
        help="권한 역할 (master 또는 user)",
    )
    p_user_add.add_argument("--name", required=True, help="표시 이름 (예: 홍길동 대리)")
    p_user_add.add_argument("--telegram-id", default=None, help="텔레그램 user/chat ID")
    p_user_add.add_argument("--slack-id", default=None, help="향후 Slack user/DM ID")
    p_user_add.add_argument("--daouoffice-id", default=None, help="다우오피스 팀원 ID")
    p_user_add.add_argument(
        "--daouoffice-name",
        default=None,
        help="다우오피스 이름 (로컬 카탈로그에서 ID 자동 조회)",
    )
    p_user_add.add_argument(
        "--default-channel",
        default="telegram",
        help="기본 알림/승인 채널 (기본: telegram)",
    )
    p_user_add.add_argument("--disabled", action="store_true", help="비활성 상태로 등록")

    p_user_rm = sub.add_parser("user-remove", help="users.json에서 사용자 제거")
    p_user_rm.add_argument("user_id", help="제거할 사용자 ID")

    sub.add_parser("profiles", help="사전 정의된 에이전트 프로필 및 모델 매핑 조회")

    p_gw = sub.add_parser(
        "gateway",
        help="멀티채널·멀티유저 AutomationGateway 데몬 실행",
    )
    p_gw.add_argument(
        "--channels",
        nargs="+",
        default=["telegram"],
        help="활성화할 채널 어댑터 목록 (기본: telegram)",
    )
    p_gw.add_argument(
        "--mode",
        choices=["auto", "accept-edits", "plan"],
        default="auto",
        help="Antigravity CLI 실행 모드 (agy 백엔드 전용, 기본: auto)",
    )
    p_gw.add_argument(
        "--backend",
        choices=list(SUPPORTED_BACKENDS),
        default=None,
        help="에이전트 백엔드 (기본: config.env의 AUTOMATION_BACKEND, 미설정 시 agy)",
    )
    p_gw.add_argument("--model", default=None, help="사용할 모델 지정 (모든 프로필에 우선 적용)")
    p_gw.add_argument("--poll-timeout", type=int, default=20, help="채널 폴링 대기 시간(초)")
    p_gw.add_argument("--task-timeout", type=int, default=600, help="단일 요청 최대 실행 시간(초)")

    p_tg_bridge = sub.add_parser(
        "telegram-bridge",
        help="텔레그램 양방향 브리지 데몬 실행 (gateway --channels telegram 호환 별칭)",
    )
    p_tg_bridge.add_argument(
        "--mode",
        choices=["auto", "accept-edits", "plan"],
        default="auto",
        help="Antigravity CLI 실행 모드 (agy 백엔드 전용, 기본: auto)",
    )
    p_tg_bridge.add_argument(
        "--backend",
        choices=list(SUPPORTED_BACKENDS),
        default=None,
        help="에이전트 백엔드 (기본: config.env의 AUTOMATION_BACKEND, 미설정 시 agy)",
    )
    p_tg_bridge.add_argument(
        "--model",
        default=None,
        help="사용할 모델 지정 (미지정 시 CLI 기본값)",
    )
    p_tg_bridge.add_argument(
        "--poll-timeout",
        type=int,
        default=20,
        help="Telegram getUpdates long-polling 대기 시간(초)",
    )
    p_tg_bridge.add_argument(
        "--task-timeout",
        type=int,
        default=600,
        help="단일 요청 최대 실행 시간(초)",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "check-vault":
        return cmd_check_vault(secret_names=args.secrets)
    if args.command == "mcp-info":
        return cmd_mcp_info()
    if args.command == "telegram-find-chat-id":
        return cmd_telegram_find_chat_id()
    if args.command == "telegram-send":
        return cmd_telegram_send(args.text)
    if args.command == "telegram-ask-otp":
        digits = args.digits if args.digits > 0 else None
        return cmd_telegram_ask_otp(
            args.prompt,
            args.timeout,
            digits,
            delete_user_message=not args.keep_message,
        )
    if args.command == "telegram-approval":
        return cmd_telegram_approval(args.summary, args.timeout)
    if args.command == "daouoffice-status":
        return cmd_daouoffice_status(check_live=not args.offline)
    if args.command == "daouoffice-login":
        return cmd_daouoffice_login(
            force_relogin=args.force,
            headless=not args.headed,
            otp_timeout=args.otp_timeout,
        )
    if args.command == "daouoffice-sync-catalog":
        return cmd_daouoffice_sync_catalog(pages=args.pages)
    if args.command == "daouoffice-catalog":
        return cmd_daouoffice_catalog(section=args.section, query=args.query)
    if args.command == "daouoffice-worklogs":
        include_details = True if args.details else (False if args.no_details else None)
        return cmd_daouoffice_worklogs(
            period=args.period,
            reference_date=args.date,
            start_date=args.start,
            end_date=args.end,
            member_names=args.members,
            include_details=include_details,
        )
    if args.command == "daouoffice-daily-context":
        return cmd_daouoffice_daily_context(
            reference_date=args.date,
            include_routine_plans=args.include_routine_plans,
        )
    if args.command == "daouoffice-draft":
        return cmd_daouoffice_draft(json_str=args.json_str, json_file=args.json_file)
    if args.command == "daouoffice-draft-update":
        return cmd_daouoffice_draft_update(
            doc_id=args.doc_id, json_str=args.json_str, json_file=args.json_file
        )
    if args.command == "daouoffice-submit":
        return cmd_daouoffice_submit(draft_id=args.draft_id, timeout=args.timeout)
    if args.command == "user-init":
        return cmd_user_init(
            display_name=args.name,
            telegram_id=args.telegram_id,
            slack_id=args.slack_id,
            daouoffice_name=args.daouoffice_name,
            default_channel=args.default_channel,
        )
    if args.command == "slack-find-users":
        return cmd_slack_find_users(query=args.query)
    if args.command == "slack-channels":
        return cmd_slack_channels(query=args.query)
    if args.command == "history":
        return cmd_history(
            period=args.period,
            user_id=args.user,
            profile_name=args.profile,
            limit=args.limit,
        )
    if args.command == "slack-send":
        return cmd_slack_send(args.text, target_id=args.target)
    if args.command == "slack-approval":
        return cmd_slack_approval(args.summary, target_id=args.target, timeout=args.timeout)
    if args.command == "slack-ask-otp":
        digits = args.digits if args.digits > 0 else None
        return cmd_slack_ask_otp(
            args.prompt,
            target_id=args.target,
            timeout=args.timeout,
            digits=digits,
        )
    if args.command == "user-list":
        return cmd_user_list()
    if args.command == "user-add":
        return cmd_user_add(
            user_id=args.user_id,
            role=args.role,
            display_name=args.name,
            telegram_id=args.telegram_id,
            slack_id=args.slack_id,
            daouoffice_id=args.daouoffice_id,
            daouoffice_name=args.daouoffice_name,
            default_channel=args.default_channel,
            disabled=args.disabled,
        )
    if args.command == "user-remove":
        return cmd_user_remove(user_id=args.user_id)
    if args.command == "profiles":
        return cmd_profiles()
    if args.command == "gateway":
        return cmd_gateway(
            channels=args.channels,
            mode=args.mode,
            model=args.model,
            poll_timeout=args.poll_timeout,
            task_timeout=args.task_timeout,
            backend_name=args.backend,
        )
    if args.command == "telegram-bridge":
        return cmd_telegram_bridge(
            mode=args.mode,
            model=args.model,
            poll_timeout=args.poll_timeout,
            task_timeout=args.task_timeout,
            backend_name=args.backend,
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
