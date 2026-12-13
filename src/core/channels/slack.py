"""Slack Socket Mode channel adapter (Block Kit approvals + Modal zero-trace OTP)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import queue
import re
import threading
import time
from typing import Any, Callable
import uuid

from src.core.broker import InteractionBroker
from src.core.channels.base import (
    ChannelError,
    IncomingCallback,
    IncomingMessage,
    IncomingOtpSubmission,
    SendResult,
)
from src.core.config import AppConfig, load_config
from src.core.telegram import ApprovalResult, OtpResult
from src.core.vault import GcpVaultService, SlackConfig

logger = logging.getLogger(__name__)

OTP_OPEN_ACTION_ID = "my_automation_open_otp_modal"
OTP_CANCEL_ACTION_ID = "my_automation_cancel_otp"
OTP_MODAL_CALLBACK_ID = "my_automation_otp_submit"
OTP_INPUT_BLOCK_ID = "otp_block"
OTP_INPUT_ACTION_ID = "otp_input"
APPROVE_ACTION_ID = "my_automation_approve"
APPROVE_NOTE_ACTION_ID = "my_automation_approve_with_note"
REJECT_ACTION_ID = "my_automation_reject"
APPROVAL_NOTE_MODAL_CALLBACK_ID = "my_automation_approval_note_submit"
APPROVAL_NOTE_BLOCK_ID = "approval_note_block"
APPROVAL_NOTE_ACTION_ID = "approval_note_input"


class SlackApiError(ChannelError):
    """Raised when a Slack Web API / Socket Mode call fails (with tokens redacted)."""


def _sanitize_slack_tokens(
    text: str, bot_token: str = "", app_token: str = ""
) -> str:
    sanitized = text
    for tok in (bot_token, app_token):
        if tok:
            sanitized = sanitized.replace(tok, "***")
    return sanitized


def split_slack_text(text: str, max_len: int = 3500) -> list[str]:
    """Split long Slack text along newline/space boundaries within max_len."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_len:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_len + 1)
        if split_at <= max_len // 3:
            split_at = remaining.rfind(" ", 0, max_len + 1)
        if split_at <= 0:
            split_at = max_len
        chunk = remaining[:split_at].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip("\n ")
    return chunks


def build_text_blocks(text: str, max_len: int = 2900) -> list[dict[str, Any]]:
    """Build plain Slack Block Kit section blocks preserving newlines within block size limits."""
    parts = split_slack_text(text, max_len=max_len) or ["요청 내용 없음"]
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": part}}
        for part in parts
    ]


def build_approval_blocks(
    summary: str,
    request_id: str,
    approve_label: str = "✅ 승인",
    reject_label: str = "❌ 거절",
    allow_note: bool = False,
    note_label: str = "📝 요구사항 추가 후 승인",
) -> list[dict[str, Any]]:
    """Build Block Kit section(s) + Approve/(Approve with Note)/Reject action buttons."""
    blocks = build_text_blocks(summary or "승인 요청", max_len=2900)
    elements: list[dict[str, Any]] = [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": approve_label},
            "style": "primary",
            "action_id": APPROVE_ACTION_ID,
            "value": f"approve:{request_id}",
        }
    ]
    if allow_note:
        elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": note_label},
                "action_id": APPROVE_NOTE_ACTION_ID,
                "value": f"approve_note_open:{request_id}",
            }
        )
    elements.append(
        {
            "type": "button",
            "text": {"type": "plain_text", "text": reject_label},
            "style": "danger",
            "action_id": REJECT_ACTION_ID,
            "value": f"reject:{request_id}",
        }
    )
    blocks.append({"type": "actions", "elements": elements})
    return blocks


def build_approval_note_modal_view(
    request_id: str,
    channel_id: str,
    message_ts: str | None,
) -> dict[str, Any]:
    """Build a Slack Modal allowing master to attach extra requirements when approving."""
    return {
        "type": "modal",
        "callback_id": APPROVAL_NOTE_MODAL_CALLBACK_ID,
        "private_metadata": json.dumps(
            {
                "request_id": request_id,
                "channel_id": channel_id,
                "message_ts": message_ts,
            },
            ensure_ascii=False,
        ),
        "title": {"type": "plain_text", "text": "승인 및 추가 요구사항"},
        "submit": {"type": "plain_text", "text": "승인 및 전달"},
        "close": {"type": "plain_text", "text": "취소"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "요청을 승인하며 반영할 추가 요구사항·제약 조건을 입력해 주세요.",
                },
            },
            {
                "type": "input",
                "block_id": APPROVAL_NOTE_BLOCK_ID,
                "optional": True,
                "label": {"type": "plain_text", "text": "추가 요구사항 / 수정 지침"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": APPROVAL_NOTE_ACTION_ID,
                    "multiline": True,
                    "placeholder": {
                        "type": "plain_text",
                        "text": "예: 일반 사용자는 본인 문서만 가능하게 제한하고 단위 테스트도 같이 추가해줘.",
                    },
                },
            },
        ],
    }


def build_otp_prompt_blocks(prompt: str, waiter_id: str) -> list[dict[str, Any]]:
    """Build Block Kit prompt opening a zero-trace OTP input modal."""
    parts = split_slack_text(prompt, max_len=2900) or ["🔐 OTP 인증 코드를 입력해 주세요."]
    blocks: list[dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": part}}
        for part in parts
    ]
    blocks.append(
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "🔐 OTP 입력하기"},
                    "style": "primary",
                    "action_id": OTP_OPEN_ACTION_ID,
                    "value": f"otp_open:{waiter_id}",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "❌ 취소"},
                    "action_id": OTP_CANCEL_ACTION_ID,
                    "value": f"otp_cancel:{waiter_id}",
                },
            ],
        }
    )
    return blocks


def build_otp_modal_view(
    waiter_id: str,
    channel_id: str,
    message_ts: str | None,
    digits: int | None,
) -> dict[str, Any]:
    """Build a Slack Modal view whose submission does not leave chat history."""
    hint = f"{digits}자리 숫자 OTP 코드를 입력해 주세요." if digits else "OTP 인증 코드를 입력해 주세요."
    placeholder = "123456" if digits == 6 else "OTP 입력"
    return {
        "type": "modal",
        "callback_id": OTP_MODAL_CALLBACK_ID,
        "private_metadata": json.dumps(
            {
                "waiter_id": waiter_id,
                "channel_id": channel_id,
                "message_ts": message_ts,
                "digits": digits,
            },
            ensure_ascii=False,
        ),
        "title": {"type": "plain_text", "text": "2차 인증 (OTP)"},
        "submit": {"type": "plain_text", "text": "확인"},
        "close": {"type": "plain_text", "text": "취소"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "모달로 입력된 OTP 코드는 채팅창에 기록되지 않습니다.",
                },
            },
            {
                "type": "input",
                "block_id": OTP_INPUT_BLOCK_ID,
                "label": {"type": "plain_text", "text": hint},
                "element": {
                    "type": "plain_text_input",
                    "action_id": OTP_INPUT_ACTION_ID,
                    "placeholder": {"type": "plain_text", "text": placeholder},
                },
            },
        ],
    }


def discover_slack_users(
    bot_token: str,
    query: str | None = None,
    web_client: Any | None = None,
) -> dict[str, Any]:
    """Inspect Slack workspace bot identity and non-bot members via WebClient."""
    token = bot_token.strip()
    if not token:
        raise ValueError("bot_token must not be empty.")

    if web_client is None:
        from slack_sdk.web import WebClient

        client = WebClient(token=token)
    else:
        client = web_client

    try:
        auth = client.auth_test()
    except Exception as exc:
        raise SlackApiError(
            f"Slack auth.test failed: {_sanitize_slack_tokens(str(exc), bot_token=token)}"
        ) from None

    users: list[dict[str, Any]] = []
    cursor: str | None = None
    norm_query = (query or "").strip().lower()

    while True:
        try:
            kwargs: dict[str, Any] = {"limit": 200}
            if cursor:
                kwargs["cursor"] = cursor
            resp = client.users_list(**kwargs)
        except Exception as exc:
            raise SlackApiError(
                f"Slack users.list failed: {_sanitize_slack_tokens(str(exc), bot_token=token)}"
            ) from None

        for member in resp.get("members") or []:
            if not isinstance(member, dict):
                continue
            uid = str(member.get("id") or "")
            if not uid or uid == "USLACKBOT" or member.get("deleted") or member.get("is_bot"):
                continue
            profile = member.get("profile") or {}
            real_name = str(member.get("real_name") or profile.get("real_name") or "")
            display_name = str(profile.get("display_name") or "")
            username = str(member.get("name") or "")
            if norm_query:
                haystack = " ".join((uid, real_name, display_name, username)).lower()
                if norm_query not in haystack:
                    continue
            users.append(
                {
                    "user_id": uid,
                    "real_name": real_name,
                    "display_name": display_name,
                    "username": username,
                }
            )

        cursor = str(
            ((resp.get("response_metadata") or {}).get("next_cursor") or "")
        ).strip()
        if not cursor:
            break

    return {
        "team": auth.get("team"),
        "bot_user_id": auth.get("user_id"),
        "bot_name": auth.get("user"),
        "users": users,
    }


def discover_slack_channels(
    bot_token: str,
    query: str | None = None,
    web_client: Any | None = None,
) -> dict[str, Any]:
    """List accessible public/private Slack channels so operator can pick a daily-report channel ID."""
    token = bot_token.strip()
    if not token:
        raise ValueError("bot_token must not be empty.")

    if web_client is None:
        from slack_sdk.web import WebClient

        client = WebClient(token=token)
    else:
        client = web_client

    channels: list[dict[str, Any]] = []
    cursor: str | None = None
    norm_query = (query or "").strip().lower()

    while True:
        try:
            kwargs: dict[str, Any] = {
                "types": "public_channel,private_channel",
                "exclude_archived": True,
                "limit": 200,
            }
            if cursor:
                kwargs["cursor"] = cursor
            resp = client.conversations_list(**kwargs)
        except Exception as exc:
            raise SlackApiError(
                f"Slack conversations.list failed: {_sanitize_slack_tokens(str(exc), bot_token=token)}"
            ) from None

        for ch in resp.get("channels") or []:
            if not isinstance(ch, dict):
                continue
            cid = str(ch.get("id") or "").strip()
            name = str(ch.get("name") or "").strip()
            if not cid:
                continue
            if norm_query and norm_query not in f"{cid} {name}".lower():
                continue
            channels.append(
                {
                    "id": cid,
                    "name": name,
                    "is_private": bool(ch.get("is_private")),
                    "is_member": bool(ch.get("is_member")),
                    "num_members": ch.get("num_members"),
                }
            )

        cursor = str(
            ((resp.get("response_metadata") or {}).get("next_cursor") or "")
        ).strip()
        if not cursor:
            break

    return {"channels": channels}


class SlackChannelAdapter:
    """Bidirectional Slack Socket Mode adapter implementing ChannelAdapter."""

    channel_name = "slack"

    def __init__(
        self,
        config: SlackConfig,
        web_client: Any | None = None,
        socket_client_factory: Callable[..., Any] | None = None,
        broker_dir: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        request_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._config = config
        if web_client is not None:
            self._web = web_client
        else:
            from slack_sdk.web import WebClient

            self._web = WebClient(token=config.bot_token)

        self._socket_factory = socket_client_factory
        self._broker = InteractionBroker(broker_dir) if broker_dir is not None else None
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._request_id_factory = request_id_factory or (lambda: uuid.uuid4().hex[:12])

        self._dm_cache: dict[str, str] = {}
        self._message_text_cache: dict[str, str] = {}
        self._bot_user_id: str | None = None
        self._event_queue: queue.Queue[
            IncomingMessage | IncomingCallback | IncomingOtpSubmission
        ] = queue.Queue()
        self._socket_lock = threading.Lock()
        self._socket_client: Any | None = None

        self._standalone_lock = threading.Lock()
        self._standalone_otp_waiters: dict[str, dict[str, Any]] = {}
        self._standalone_otp_results: dict[str, dict[str, Any]] = {}
        self._standalone_approval_results: dict[str, dict[str, Any]] = {}

    @classmethod
    def from_vault(
        cls,
        cfg: AppConfig | None = None,
        vault: GcpVaultService | None = None,
        **kwargs: Any,
    ) -> SlackChannelAdapter:
        """Instantiate SlackChannelAdapter from GCP Secret Manager."""
        resolved_cfg = cfg or load_config()
        resolved_vault = vault or GcpVaultService(resolved_cfg)
        slack_cfg = resolved_vault.get_slack_config()
        if "broker_dir" not in kwargs:
            kwargs["broker_dir"] = resolved_cfg.app_state_dir("interaction_broker")
        return cls(slack_cfg, **kwargs)

    def _redact(self, msg: str) -> str:
        return _sanitize_slack_tokens(
            msg,
            bot_token=self._config.bot_token,
            app_token=self._config.app_token,
        )

    def _call_web(self, method_name: str, **kwargs: Any) -> dict[str, Any]:
        fn = getattr(self._web, method_name)
        try:
            resp = fn(**kwargs)
        except Exception as exc:
            raise SlackApiError(
                f"Slack API '{method_name}' failed: {self._redact(str(exc))}"
            ) from None

        data = getattr(resp, "data", resp)
        if isinstance(data, dict) and data.get("ok") is False:
            raise SlackApiError(
                f"Slack API '{method_name}' returned error: {self._redact(str(data.get('error') or 'unknown'))}"
            )
        return data if isinstance(data, dict) else {"ok": True}

    def resolve_channel_id(self, target_id: str | None = None) -> str:
        """Resolve a Slack user ID (U...) or channel ID (D.../C.../G...) to a postable channel ID."""
        raw = (target_id or self._config.master_user_id or "").strip()
        if not raw:
            raise ValueError(
                "Slack 대상 ID가 없습니다. target_id 또는 slack-bot-config의 master_user_id가 필요합니다."
            )
        if raw[0] in {"D", "C", "G"}:
            return raw
        if raw in self._dm_cache:
            return self._dm_cache[raw]
        resp = self._call_web("conversations_open", users=raw)
        ch_id = str(((resp.get("channel") or {}).get("id") or "")).strip()
        if not ch_id:
            raise SlackApiError(f"Slack DM 채널을 열지 못했습니다 (user={raw}).")
        self._dm_cache[raw] = ch_id
        return ch_id

    def send_message(
        self,
        text: str,
        target_id: str | None = None,
        blocks: list[dict[str, Any]] | None = None,
    ) -> SendResult:
        """Send a Slack message to the resolved DM or channel ID."""
        if not text or not text.strip():
            raise ValueError("Message text must not be empty.")
        channel_id = self.resolve_channel_id(target_id)
        fallback_text = text[:3000] if blocks is not None else text
        kwargs: dict[str, Any] = {"channel": channel_id, "text": fallback_text}
        if blocks is not None:
            kwargs["blocks"] = blocks
        resp = self._call_web("chat_postMessage", **kwargs)
        ts = str(resp.get("ts") or "") or None
        if ts:
            self._message_text_cache[ts] = text
        return SendResult(
            ok=True,
            channel=self.channel_name,
            target_id=channel_id,
            message_id=ts,
        )

    def send_long_message(
        self, text: str, target_id: str | None = None
    ) -> list[SendResult]:
        """Send potentially long text split cleanly within Slack limits."""
        chunks = split_slack_text(text)
        if not chunks:
            raise ValueError("Message text must not be empty.")
        return [self.send_message(chunk, target_id=target_id) for chunk in chunks]

    def edit_message(
        self,
        target_id: str | None,
        message_id: str | None,
        text: str,
        blocks: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Best-effort update of an existing Slack message (for progress or clearing buttons)."""
        if not message_id or not text or not text.strip():
            return False
        try:
            channel_id = self.resolve_channel_id(target_id)
            kwargs: dict[str, Any] = {
                "channel": channel_id,
                "ts": str(message_id),
                "text": text[:3900],
            }
            if blocks is not None:
                kwargs["blocks"] = blocks
            self._call_web("chat_update", **kwargs)
            self._message_text_cache[str(message_id)] = text[:3900]
            return True
        except (SlackApiError, ValueError) as exc:
            logger.debug("Best-effort Slack chat_update failed: %s", exc)
            return False

    def delete_message(self, target_id: str | None, message_id: str | None) -> bool:
        """Best-effort delete of a bot message (Slack disallows deleting other users' messages)."""
        if not message_id:
            return False
        try:
            channel_id = self.resolve_channel_id(target_id)
            self._call_web("chat_delete", channel=channel_id, ts=str(message_id))
            return True
        except (SlackApiError, ValueError) as exc:
            logger.debug("Best-effort Slack chat_delete failed: %s", exc)
            return False

    def answer_callback(self, callback_id: str, text: str) -> None:
        """No-op for Slack Socket Mode (envelopes are ACKed immediately upon receipt)."""
        return None

    def clear_approval_buttons(
        self,
        target_id: str | None,
        message_id: str | None,
        preserved_text: str | None = None,
    ) -> None:
        """Remove Block Kit action buttons while preserving full multi-section review text."""
        if not message_id:
            return
        full_text = (
            preserved_text
            or self._message_text_cache.get(str(message_id))
            or "요청 처리 완료"
        )
        preserved_blocks = build_text_blocks(full_text, max_len=2900)[:50]
        self.edit_message(
            target_id,
            message_id,
            full_text[:3000],
            blocks=preserved_blocks,
        )

    def _create_socket_client(self) -> Any:
        if self._socket_factory is not None:
            return self._socket_factory(self._config.app_token, self._web)
        from slack_sdk.socket_mode import SocketModeClient

        return SocketModeClient(
            app_token=self._config.app_token,
            web_client=self._web,
        )

    def _ensure_bot_identity(self) -> str | None:
        if self._bot_user_id:
            return self._bot_user_id
        try:
            auth = self._call_web("auth_test")
            uid = str(auth.get("user_id") or "").strip()
            if uid:
                self._bot_user_id = uid
        except SlackApiError as exc:
            logger.debug("Slack auth_test failed: %s", exc)
        return self._bot_user_id

    def _lookup_approval_waiter(self, request_id: str) -> bool:
        with self._standalone_lock:
            if request_id in self._standalone_approval_pending:
                return True
        if self._broker is not None:
            for waiter in self._broker.list_active_waiters("approval", channel=self.channel_name):
                meta = waiter.get("metadata") or {}
                if str(meta.get("request_id") or "") == request_id:
                    return True
        return False
    def _lookup_otp_waiter_meta(self, waiter_id: str) -> dict[str, Any] | None:
        with self._standalone_lock:
            if waiter_id in self._standalone_otp_waiters:
                return dict(self._standalone_otp_waiters[waiter_id])
        if self._broker is not None:
            for waiter in self._broker.list_active_waiters("otp", channel=self.channel_name):
                if waiter.get("waiter_id") == waiter_id:
                    return dict(waiter.get("metadata") or {})
        return None

    def handle_socket_request(
        self, req_type: str, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Process one Slack Socket Mode envelope; returns optional ACK response payload."""
        if not isinstance(payload, dict):
            return None

        if req_type == "events_api":
            ev = payload.get("event")
            if not isinstance(ev, dict):
                return None
            if ev.get("type") != "message":
                return None
            if ev.get("subtype") is not None or ev.get("bot_id") is not None:
                return None
            user_id = str(ev.get("user") or "").strip()
            channel_id = str(ev.get("channel") or "").strip()
            if not user_id or not channel_id:
                return None
            if self._bot_user_id and user_id == self._bot_user_id:
                return None
            is_im = ev.get("channel_type") == "im" or channel_id.startswith("D")
            if not is_im:
                return None
            text = str(ev.get("text") or "")
            ts = str(ev.get("ts") or "") or None
            self._event_queue.put(
                IncomingMessage(
                    channel=self.channel_name,
                    external_user_id=user_id,
                    chat_id=channel_id,
                    text=text,
                    message_id=ts,
                    is_bot=False,
                    is_private=True,
                    raw=payload,
                )
            )
            return None

        if req_type == "interactive":
            itype = payload.get("type")
            user_id = str(((payload.get("user") or {}).get("id") or "")).strip()

            if itype == "block_actions":
                actions = payload.get("actions") or []
                first_act = actions[0] if actions and isinstance(actions[0], dict) else {}
                value = str(first_act.get("value") or "").strip()
                channel_id = str(((payload.get("channel") or {}).get("id") or "")).strip()
                msg_ts = str(((payload.get("message") or {}).get("ts") or "")) or None
                trigger_id = str(payload.get("trigger_id") or "").strip()
                if not user_id or not channel_id or not value:
                    return None

                if value.startswith("otp_open:"):
                    waiter_id = value.split(":", 1)[1]
                    meta = self._lookup_otp_waiter_meta(waiter_id)
                    if meta is None:
                        self.clear_approval_buttons(channel_id, msg_ts)
                        self.edit_message(channel_id, msg_ts, "⏱️ 이미 만료되었거나 완료된 OTP 요청입니다.")
                        return None
                    if not trigger_id:
                        return None
                    view = build_otp_modal_view(
                        waiter_id=waiter_id,
                        channel_id=channel_id,
                        message_ts=msg_ts,
                        digits=meta.get("digits"),
                    )
                    self._call_web("views_open", trigger_id=trigger_id, view=view)
                    return None

                if value.startswith("otp_cancel:"):
                    waiter_id = value.split(":", 1)[1]
                    with self._standalone_lock:
                        if waiter_id in self._standalone_otp_waiters:
                            self._standalone_otp_results[waiter_id] = {
                                "ok": False,
                                "cancelled": True,
                                "user_message_deleted": False,
                            }
                            return None
                    self._event_queue.put(
                        IncomingOtpSubmission(
                            channel=self.channel_name,
                            external_user_id=user_id,
                            chat_id=channel_id,
                            waiter_id=waiter_id,
                            cancelled=True,
                            message_id=msg_ts,
                            is_private=channel_id.startswith("D"),
                        )
                    )
                    return None

                if value.startswith("approve_note_open:"):
                    req_id = value.split(":", 1)[1]
                    if not self._lookup_approval_waiter(req_id):
                        self.clear_approval_buttons(channel_id, msg_ts)
                        self.edit_message(channel_id, msg_ts, "⏱️ 이미 만료되었거나 처리된 승인 요청입니다.")
                        return None
                    if not trigger_id:
                        return None
                    view = build_approval_note_modal_view(
                        request_id=req_id,
                        channel_id=channel_id,
                        message_ts=msg_ts,
                    )
                    self._call_web("views_open", trigger_id=trigger_id, view=view)
                    return None

                # Approval or other block actions
                if ":" in value:
                    req_id = value.split(":", 1)[1]
                    with self._standalone_lock:
                        if req_id in self._standalone_approval_results:
                            return None
                    # If standalone waiter pending, record directly
                    if value.startswith("approve:") or value.startswith("reject:"):
                        with self._standalone_lock:
                            if req_id in self._standalone_approval_pending:
                                approved = value.startswith("approve:")
                                self._standalone_approval_results[req_id] = {
                                    "ok": True,
                                    "approved": approved,
                                    "decision": "approved" if approved else "rejected",
                                    "request_id": req_id,
                                }
                                return None

                self._event_queue.put(
                    IncomingCallback(
                        channel=self.channel_name,
                        external_user_id=user_id,
                        chat_id=channel_id,
                        callback_id=trigger_id,
                        data=value,
                        message_id=msg_ts,
                        is_private=channel_id.startswith("D"),
                        raw=payload,
                    )
                )
                return None

            if itype == "view_submission":
                view = payload.get("view") or {}
                callback_id = view.get("callback_id")
                if callback_id == APPROVAL_NOTE_MODAL_CALLBACK_ID:
                    try:
                        meta = json.loads(str(view.get("private_metadata") or "{}"))
                    except ValueError:
                        return None
                    req_id = str(meta.get("request_id") or "").strip()
                    channel_id = str(meta.get("channel_id") or "").strip()
                    msg_ts = str(meta.get("message_ts") or "") or None
                    if not req_id or not channel_id:
                        return None

                    values = ((view.get("state") or {}).get("values") or {})
                    note_raw = str(
                        (
                            (values.get(APPROVAL_NOTE_BLOCK_ID) or {}).get(
                                APPROVAL_NOTE_ACTION_ID
                            )
                            or {}
                        ).get("value")
                        or ""
                    ).strip()
                    note_val = note_raw or None

                    with self._standalone_lock:
                        if req_id in self._standalone_approval_pending:
                            self._standalone_approval_results[req_id] = {
                                "ok": True,
                                "approved": True,
                                "decision": "approved_with_note" if note_val else "approved",
                                "request_id": req_id,
                                "note": note_val,
                            }
                            return None

                    self._event_queue.put(
                        IncomingCallback(
                            channel=self.channel_name,
                            external_user_id=user_id,
                            chat_id=channel_id,
                            callback_id="",
                            data=f"approve:{req_id}",
                            message_id=msg_ts,
                            is_private=channel_id.startswith("D"),
                            note=note_val,
                            raw=payload,
                        )
                    )
                    return None

                if callback_id != OTP_MODAL_CALLBACK_ID:
                    return None
                try:
                    meta = json.loads(str(view.get("private_metadata") or "{}"))
                except ValueError:
                    return None
                waiter_id = str(meta.get("waiter_id") or "")
                channel_id = str(meta.get("channel_id") or "")
                msg_ts = str(meta.get("message_ts") or "") or None
                digits = meta.get("digits")

                values = ((view.get("state") or {}).get("values") or {})
                otp_raw = str(
                    ((values.get(OTP_INPUT_BLOCK_ID) or {}).get(OTP_INPUT_ACTION_ID) or {}).get(
                        "value"
                    )
                    or ""
                ).strip()

                if digits is not None:
                    normalized = re.sub(r"[\s-]+", "", otp_raw)
                    if not re.fullmatch(rf"\d{{{int(digits)}}}", normalized):
                        return {
                            "response_action": "errors",
                            "errors": {
                                OTP_INPUT_BLOCK_ID: f"⚠️ {int(digits)}자리 숫자 OTP를 입력해 주세요."
                            },
                        }
                    final_otp = normalized
                else:
                    if not otp_raw:
                        return {
                            "response_action": "errors",
                            "errors": {OTP_INPUT_BLOCK_ID: "⚠️ OTP 코드를 입력해 주세요."},
                        }
                    final_otp = otp_raw

                with self._standalone_lock:
                    if waiter_id in self._standalone_otp_waiters:
                        self._standalone_otp_results[waiter_id] = {
                            "ok": True,
                            "otp_code": final_otp,
                            "user_message_deleted": True,
                        }
                        return None

                self._event_queue.put(
                    IncomingOtpSubmission(
                        channel=self.channel_name,
                        external_user_id=user_id,
                        chat_id=channel_id,
                        waiter_id=waiter_id,
                        otp_code=final_otp,
                        cancelled=False,
                        message_id=msg_ts,
                        is_private=channel_id.startswith("D"),
                    )
                )
                return None

        return None

    def _attach_listener(self, client: Any) -> None:
        from slack_sdk.socket_mode.response import SocketModeResponse

        def _listener(_sc: Any, req: Any) -> None:
            ack_payload: dict[str, Any] | None = None
            try:
                ack_payload = self.handle_socket_request(
                    str(getattr(req, "type", "")),
                    getattr(req, "payload", {}) or {},
                )
            except Exception:
                logger.exception("Unhandled error in Slack SocketMode listener")
            finally:
                try:
                    _sc.send_socket_mode_response(
                        SocketModeResponse(
                            envelope_id=req.envelope_id,
                            payload=ack_payload,
                        )
                    )
                except Exception:
                    logger.debug("Failed to ACK Slack envelope", exc_info=True)

        client.socket_mode_request_listeners.append(_listener)

    def flush_incoming(self) -> None:
        """Start the persistent Socket Mode WebSocket connection if not already connected."""
        self._ensure_bot_identity()
        with self._socket_lock:
            if self._socket_client is None:
                client = self._create_socket_client()
                self._attach_listener(client)
                client.connect()
                self._socket_client = client

    def poll_events(
        self, timeout_seconds: int = 20
    ) -> list[IncomingMessage | IncomingCallback | IncomingOtpSubmission]:
        """Block up to timeout_seconds for Slack events queued by the Socket Mode listener."""
        events: list[IncomingMessage | IncomingCallback | IncomingOtpSubmission] = []
        try:
            first = self._event_queue.get(timeout=max(0.1, float(timeout_seconds)))
            events.append(first)
        except queue.Empty:
            return []

        while True:
            try:
                events.append(self._event_queue.get_nowait())
            except queue.Empty:
                break
        return events

    def close(self) -> None:
        """Close persistent Socket Mode client if running."""
        with self._socket_lock:
            client = self._socket_client
            self._socket_client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                logger.debug("Slack SocketModeClient close failed", exc_info=True)

    # Track standalone pending approval IDs lazily initialized in __init__ if needed
    @property
    def _standalone_approval_pending(self) -> set[str]:
        if not hasattr(self, "_standalone_approval_set"):
            self._standalone_approval_set: set[str] = set()
        return self._standalone_approval_set

    def _ask_otp_via_broker(
        self,
        prompt: str,
        timeout_seconds: int,
        digits: int | None,
        dm_channel: str,
        user_id: str,
    ) -> OtpResult:
        assert self._broker is not None
        waiter_id = self._broker.create_waiter(
            "otp",
            timeout_seconds=timeout_seconds,
            channel=self.channel_name,
            user_id=user_id,
            target_id=dm_channel,
            metadata={"digits": digits, "delete_user_message": True},
        )
        sent = self.send_message(
            prompt,
            target_id=dm_channel,
            blocks=build_otp_prompt_blocks(prompt, waiter_id),
        )
        deadline = self._clock() + timeout_seconds
        try:
            while self._clock() < deadline:
                resp = self._broker.consume_waiter_response(waiter_id)
                if resp is not None:
                    return OtpResult(
                        ok=bool(resp.get("ok")),
                        otp_code=resp.get("otp_code"),
                        timed_out=bool(resp.get("timed_out", False)),
                        cancelled=bool(resp.get("cancelled", False)),
                        message_id=None,
                        user_message_deleted=bool(resp.get("user_message_deleted", True)),
                        error=resp.get("error"),
                    )
                self._sleep_fn(0.25)
        finally:
            self._broker.cleanup_waiter(waiter_id)

        self.clear_approval_buttons(dm_channel, sent.message_id)
        self.edit_message(
            dm_channel,
            sent.message_id,
            f"⏱️ OTP 입력 시간({timeout_seconds}초)이 초과되었습니다.",
        )
        return OtpResult(
            ok=False,
            timed_out=True,
            error=f"OTP 입력 시간({timeout_seconds}초) 초과",
        )

    def _send_approval_prompt(
        self,
        *,
        summary: str,
        dm_channel: str,
        request_id: str,
        approve_label: str,
        reject_label: str,
        allow_note: bool = False,
    ) -> tuple[SendResult, str]:
        chunks = split_slack_text(summary, max_len=2900) or ["승인 요청"]
        if len(chunks) > 48:
            overflow_chunks = chunks[:-1]
            final_text = chunks[-1]
            for extra_chunk in overflow_chunks:
                self.send_message(extra_chunk, target_id=dm_channel)
        else:
            final_text = summary
        sent = self.send_message(
            final_text,
            target_id=dm_channel,
            blocks=build_approval_blocks(
                final_text,
                request_id,
                approve_label,
                reject_label,
                allow_note=allow_note,
            ),
        )
        return sent, final_text

    def _request_approval_via_broker(
        self,
        summary: str,
        timeout_seconds: int,
        approve_label: str,
        reject_label: str,
        dm_channel: str,
        user_id: str,
        allow_note: bool = False,
    ) -> ApprovalResult:
        assert self._broker is not None
        request_id = self._request_id_factory()
        sent, final_summary = self._send_approval_prompt(
            summary=summary,
            dm_channel=dm_channel,
            request_id=request_id,
            approve_label=approve_label,
            reject_label=reject_label,
            allow_note=allow_note,
        )
        waiter_id = self._broker.create_waiter(
            "approval",
            timeout_seconds=timeout_seconds,
            channel=self.channel_name,
            user_id=user_id,
            target_id=dm_channel,
            metadata={
                "request_id": request_id,
                "message_id": sent.message_id,
                "channel_id": dm_channel,
                "summary": final_summary,
                "allow_note": allow_note,
            },
        )
        deadline = self._clock() + timeout_seconds
        try:
            while self._clock() < deadline:
                resp = self._broker.consume_waiter_response(waiter_id)
                if resp is not None:
                    return ApprovalResult(
                        ok=bool(resp.get("ok", True)),
                        approved=bool(resp.get("approved")),
                        decision=str(
                            resp.get("decision")
                            or ("approved" if resp.get("approved") else "rejected")
                        ),
                        timed_out=bool(resp.get("timed_out", False)),
                        request_id=request_id,
                        message_id=None,
                        note=resp.get("note"),
                        error=resp.get("error"),
                    )
                self._sleep_fn(0.25)
        finally:
            self._broker.cleanup_waiter(waiter_id)

        self.clear_approval_buttons(dm_channel, sent.message_id)
        self._best_effort_send_text(
            dm_channel, f"⏱️ 승인 응답 시간({timeout_seconds}초)이 초과되었습니다."
        )
        return ApprovalResult(
            ok=False,
            approved=False,
            decision="timeout",
            timed_out=True,
            request_id=request_id,
            error=f"승인 응답 시간({timeout_seconds}초) 초과",
        )

    def _best_effort_send_text(self, target_id: str, text: str) -> None:
        try:
            self.send_message(text, target_id=target_id)
        except (SlackApiError, ValueError) as exc:
            logger.debug("Best-effort Slack send failed: %s", exc)

    def ask_otp(
        self,
        prompt: str = "🔐 OTP 인증 코드를 입력해 주세요.",
        timeout_seconds: int = 120,
        digits: int | None = 6,
        delete_user_message: bool = True,
        target_id: str | None = None,
        user_id: str = "master",
    ) -> OtpResult:
        """Request an OTP code via Slack Modal button (using broker or standalone Socket Mode)."""
        if not (1 <= timeout_seconds <= 600):
            raise ValueError("timeout_seconds must be between 1 and 600.")
        if digits is not None and not (4 <= digits <= 12):
            raise ValueError("digits must be None or between 4 and 12.")

        dm_channel = self.resolve_channel_id(target_id)
        if self._broker is not None and self._broker.is_bridge_active(channel=self.channel_name):
            return self._ask_otp_via_broker(
                prompt=prompt,
                timeout_seconds=timeout_seconds,
                digits=digits,
                dm_channel=dm_channel,
                user_id=user_id,
            )

        waiter_id = f"otp-{uuid.uuid4().hex[:12]}"
        with self._standalone_lock:
            self._standalone_otp_waiters[waiter_id] = {
                "digits": digits,
                "channel_id": dm_channel,
            }

        client = self._create_socket_client()
        self._attach_listener(client)
        client.connect()
        sent = self.send_message(
            prompt,
            target_id=dm_channel,
            blocks=build_otp_prompt_blocks(prompt, waiter_id),
        )
        deadline = self._clock() + timeout_seconds
        try:
            while self._clock() < deadline:
                with self._standalone_lock:
                    resp = self._standalone_otp_results.pop(waiter_id, None)
                if resp is not None:
                    self.clear_approval_buttons(dm_channel, sent.message_id)
                    if resp.get("cancelled"):
                        self.edit_message(dm_channel, sent.message_id, "OTP 입력이 취소되었습니다.")
                        return OtpResult(ok=False, cancelled=True)
                    self.edit_message(
                        dm_channel,
                        sent.message_id,
                        "🔐 OTP 수신 완료 (모달로 안전하게 입력되어 채팅 기록에 남지 않았습니다.)",
                    )
                    return OtpResult(
                        ok=True,
                        otp_code=resp.get("otp_code"),
                        user_message_deleted=True,
                    )
                self._sleep_fn(0.25)
        finally:
            with self._standalone_lock:
                self._standalone_otp_waiters.pop(waiter_id, None)
                self._standalone_otp_results.pop(waiter_id, None)
            try:
                client.close()
            except Exception:
                pass

        self.clear_approval_buttons(dm_channel, sent.message_id)
        self.edit_message(
            dm_channel,
            sent.message_id,
            f"⏱️ OTP 입력 시간({timeout_seconds}초)이 초과되었습니다.",
        )
        return OtpResult(
            ok=False,
            timed_out=True,
            error=f"OTP 입력 시간({timeout_seconds}초) 초과",
        )

    def request_approval(
        self,
        summary: str,
        timeout_seconds: int = 300,
        approve_label: str = "✅ 승인",
        reject_label: str = "❌ 거절",
        target_id: str | None = None,
        user_id: str = "master",
        allow_note: bool = False,
    ) -> ApprovalResult:
        """Send Block Kit Approve/Reject buttons (plus optional note modal) and wait for click."""
        if not summary or not summary.strip():
            raise ValueError("summary must not be empty.")
        if not (1 <= timeout_seconds <= 1800):
            raise ValueError("timeout_seconds must be between 1 and 1800.")

        dm_channel = self.resolve_channel_id(target_id)
        if self._broker is not None and self._broker.is_bridge_active(channel=self.channel_name):
            return self._request_approval_via_broker(
                summary=summary,
                timeout_seconds=timeout_seconds,
                approve_label=approve_label,
                reject_label=reject_label,
                dm_channel=dm_channel,
                user_id=user_id,
                allow_note=allow_note,
            )

        request_id = self._request_id_factory()
        with self._standalone_lock:
            self._standalone_approval_pending.add(request_id)

        client = self._create_socket_client()
        self._attach_listener(client)
        client.connect()
        sent, final_summary = self._send_approval_prompt(
            summary=summary,
            dm_channel=dm_channel,
            request_id=request_id,
            approve_label=approve_label,
            reject_label=reject_label,
            allow_note=allow_note,
        )
        deadline = self._clock() + timeout_seconds
        try:
            while self._clock() < deadline:
                with self._standalone_lock:
                    resp = self._standalone_approval_results.pop(request_id, None)
                if resp is not None:
                    approved = bool(resp.get("approved"))
                    note_val = resp.get("note")
                    status_tag = "✅ 승인됨" if approved else "❌ 거절됨"
                    if approved and note_val:
                        status_tag = f"✅ 승인됨 (추가 요구사항: {note_val})"
                    self.clear_approval_buttons(
                        dm_channel,
                        sent.message_id,
                        preserved_text=f"{final_summary}\n\n— {status_tag}",
                    )
                    return ApprovalResult(
                        ok=True,
                        approved=approved,
                        decision=str(resp.get("decision") or "rejected"),
                        request_id=request_id,
                        note=note_val,
                    )
                self._sleep_fn(0.25)
        finally:
            with self._standalone_lock:
                self._standalone_approval_pending.discard(request_id)
                self._standalone_approval_results.pop(request_id, None)
            try:
                client.close()
            except Exception:
                pass

        self.clear_approval_buttons(
            dm_channel,
            sent.message_id,
            preserved_text=f"{final_summary}\n\n— ⏱️ 승인 시간 초과",
        )
        self._best_effort_send_text(
            dm_channel, f"⏱️ 승인 응답 시간({timeout_seconds}초)이 초과되었습니다."
        )
        return ApprovalResult(
            ok=False,
            approved=False,
            decision="timeout",
            timed_out=True,
            request_id=request_id,
            error=f"승인 응답 시간({timeout_seconds}초) 초과",
        )
