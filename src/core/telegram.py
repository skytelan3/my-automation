"""Shared Telegram Bot API two-way communication service (notifications, OTP, approval)."""

from __future__ import annotations

import logging
from pathlib import Path
import re
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Callable

import requests

from src.core.broker import InteractionBroker
from src.core.config import AppConfig, load_config
from src.core.errors import ChannelError
from src.core.vault import GcpVaultService, TelegramConfig

TELEGRAM_API_BASE = "https://api.telegram.org"

logger = logging.getLogger(__name__)


def split_telegram_text(text: str, max_len: int = 3900) -> list[str]:
    """Split long Telegram text along newline boundaries within max_len."""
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


class TelegramApiError(ChannelError):
    """Raised when a Telegram Bot API request fails (with bot token strictly redacted)."""


def mask_otp(code: str | None) -> str:
    """Mask an OTP string so only the first two characters remain visible."""
    if not code:
        return ""
    cleaned = code.strip()
    if len(cleaned) <= 2:
        return "***"
    return cleaned[:2] + "*" * (len(cleaned) - 2)


def _sanitize_token(text: str, token: str) -> str:
    """Remove any occurrence of the bot token from error or log strings."""
    if token:
        return text.replace(token, "***")
    return text


def _post_telegram_api(
    session: Any,
    api_base: str,
    token: str,
    method: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> Any:
    """Execute a Telegram Bot API POST request without leaking bot_token in exceptions."""
    url = f"{api_base.rstrip('/')}/bot{token}/{method}"
    try:
        response = session.post(url, json=payload or {}, timeout=timeout)
    except requests.RequestException as exc:
        raise TelegramApiError(
            f"Telegram API '{method}' request failed: {_sanitize_token(str(exc), token)}"
        ) from None

    try:
        body = response.json()
    except ValueError:
        snippet = _sanitize_token((response.text or "")[:200], token)
        raise TelegramApiError(
            f"Telegram API '{method}' returned non-JSON response (HTTP {response.status_code}): {snippet}"
        ) from None

    if not isinstance(body, dict):
        raise TelegramApiError(f"Telegram API '{method}' returned unexpected payload type.")

    if response.status_code >= 400 or body.get("ok") is not True:
        description = _sanitize_token(str(body.get("description") or "Unknown error"), token)
        error_code = body.get("error_code", response.status_code)
        raise TelegramApiError(
            f"Telegram API '{method}' failed ({error_code}): {description}"
        )

    return body.get("result")


@dataclass(frozen=True)
class TelegramSendResult:
    """Result of sending a Telegram message."""

    ok: bool
    chat_id: int
    message_id: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize send result to a plain dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class OtpResult:
    """Result of requesting an OTP code via Telegram; redacts the OTP value in repr."""

    ok: bool
    otp_code: str | None = None
    timed_out: bool = False
    cancelled: bool = False
    message_id: int | None = None
    user_message_deleted: bool = False
    error: str | None = None

    def __repr__(self) -> str:
        otp_display = "'***'" if self.otp_code else "None"
        return (
            f"OtpResult(ok={self.ok!r}, otp_code={otp_display}, "
            f"timed_out={self.timed_out!r}, cancelled={self.cancelled!r}, "
            f"message_id={self.message_id!r}, "
            f"user_message_deleted={self.user_message_deleted!r}, error={self.error!r})"
        )

    def to_safe_dict(self) -> dict[str, Any]:
        """Return a redacted dictionary safe for logs and MCP tool responses."""
        return {
            "ok": self.ok,
            "received": bool(self.otp_code),
            "otp_masked": mask_otp(self.otp_code),
            "otp_length": len(self.otp_code) if self.otp_code else 0,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "message_id": self.message_id,
            "user_message_deleted": self.user_message_deleted,
            "error": self.error,
        }


@dataclass(frozen=True)
class ApprovalResult:
    """Result of an inline-button approval prompt (with optional reviewer note/instructions)."""

    ok: bool
    approved: bool
    decision: str
    timed_out: bool = False
    request_id: str = ""
    message_id: int | None = None
    note: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize approval result to a plain dictionary."""
        return asdict(self)


def discover_chat_ids(
    bot_token: str,
    session: Any | None = None,
    api_base: str = TELEGRAM_API_BASE,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Inspect bot identity and recent chat IDs from getUpdates without exposing bot_token."""
    token = bot_token.strip()
    if not token:
        raise ValueError("bot_token must not be empty.")

    http_session = session or requests.Session()
    me = _post_telegram_api(http_session, api_base, token, "getMe", {}, timeout=timeout)
    updates = _post_telegram_api(
        http_session, api_base, token, "getUpdates", {"timeout": 0}, timeout=timeout
    )

    seen_ids: set[int] = set()
    chats: list[dict[str, Any]] = []

    def _record_chat(chat: Any) -> None:
        if not isinstance(chat, dict):
            return
        chat_id = chat.get("id")
        if not isinstance(chat_id, int) or isinstance(chat_id, bool):
            return
        if chat_id in seen_ids:
            return
        seen_ids.add(chat_id)
        chats.append(
            {
                "chat_id": chat_id,
                "type": chat.get("type"),
                "username": chat.get("username"),
                "first_name": chat.get("first_name"),
            }
        )

    if isinstance(updates, list):
        for update in updates:
            if not isinstance(update, dict):
                continue
            msg = update.get("message")
            if isinstance(msg, dict):
                _record_chat(msg.get("chat"))
            cq = update.get("callback_query")
            if isinstance(cq, dict) and isinstance(cq.get("message"), dict):
                _record_chat(cq["message"].get("chat"))

    me_dict = me if isinstance(me, dict) else {}
    return {
        "bot_username": me_dict.get("username"),
        "bot_first_name": me_dict.get("first_name"),
        "chats": chats,
    }


class TelegramService:
    """Two-way Telegram bot helper restricted to a single allowed_chat_id."""

    def __init__(
        self,
        config: TelegramConfig,
        session: Any | None = None,
        api_base: str = TELEGRAM_API_BASE,
        clock: Callable[[], float] = time.monotonic,
        request_id_factory: Callable[[], str] | None = None,
        broker_dir: Path | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._session = session or requests.Session()
        self._api_base = api_base.rstrip("/")
        self._clock = clock
        self._request_id_factory = request_id_factory or (lambda: uuid.uuid4().hex[:12])
        self._next_offset: int = 0
        self._broker = InteractionBroker(broker_dir) if broker_dir is not None else None
        self._sleep_fn = sleep_fn

    @classmethod
    def from_vault(
        cls,
        cfg: AppConfig | None = None,
        vault: GcpVaultService | None = None,
        **kwargs: Any,
    ) -> TelegramService:
        """Instantiate TelegramService using credentials loaded from GCP Secret Manager."""
        resolved_cfg = cfg or load_config()
        resolved_vault = vault or GcpVaultService(resolved_cfg)
        tg_config = resolved_vault.get_telegram_config()
        if "broker_dir" not in kwargs:
            kwargs["broker_dir"] = resolved_cfg.app_state_dir("interaction_broker")
        return cls(tg_config, **kwargs)

    def _resolve_chat_id(self, chat_id: int | None = None) -> int:
        return self._config.allowed_chat_id if chat_id is None else int(chat_id)

    def _api_call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> Any:
        return _post_telegram_api(
            self._session,
            self._api_base,
            self._config.bot_token,
            method,
            payload=payload,
            timeout=timeout,
        )

    def flush_updates(self) -> int:
        """Drain pending updates so stale messages or callbacks are not consumed."""
        payload: dict[str, Any] = {"timeout": 0}
        if self._next_offset > 0:
            payload["offset"] = self._next_offset
        updates = self._api_call("getUpdates", payload, timeout=15.0)
        if isinstance(updates, list) and updates:
            max_id = max(
                u["update_id"]
                for u in updates
                if isinstance(u, dict) and isinstance(u.get("update_id"), int)
            )
            self._next_offset = max(self._next_offset, max_id + 1)
            self._ack_offset(self._next_offset)
        return self._next_offset

    def _ack_offset(self, offset: int) -> None:
        if offset <= 0:
            return
        self._next_offset = max(self._next_offset, offset)
        try:
            self._api_call(
                "getUpdates",
                {"offset": self._next_offset, "timeout": 0},
                timeout=10.0,
            )
        except TelegramApiError as exc:
            logger.debug("Best-effort offset ack failed: %s", exc)

    def _best_effort_send(self, text: str, chat_id: int | None = None) -> None:
        try:
            self.send_message(text, chat_id=chat_id)
        except TelegramApiError as exc:
            logger.debug("Best-effort Telegram message failed: %s", exc)

    def _best_effort_answer_callback(self, callback_query_id: str, text: str) -> None:
        try:
            self._api_call(
                "answerCallbackQuery",
                {"callback_query_id": callback_query_id, "text": text},
                timeout=10.0,
            )
        except TelegramApiError as exc:
            logger.debug("Best-effort answerCallbackQuery failed: %s", exc)

    def _best_effort_clear_keyboard(
        self, message_id: int | None, chat_id: int | None = None
    ) -> None:
        if message_id is None:
            return
        resolved_chat_id = self._resolve_chat_id(chat_id)
        try:
            self._api_call(
                "editMessageReplyMarkup",
                {
                    "chat_id": resolved_chat_id,
                    "message_id": message_id,
                    "reply_markup": {"inline_keyboard": []},
                },
                timeout=10.0,
            )
        except TelegramApiError as exc:
            logger.debug("Best-effort editMessageReplyMarkup failed: %s", exc)

    def _best_effort_delete_message(
        self, message_id: int | None, chat_id: int | None = None
    ) -> bool:
        if message_id is None:
            return False
        resolved_chat_id = self._resolve_chat_id(chat_id)
        try:
            self._api_call(
                "deleteMessage",
                {
                    "chat_id": resolved_chat_id,
                    "message_id": message_id,
                },
                timeout=10.0,
            )
            return True
        except TelegramApiError as exc:
            logger.debug("Best-effort deleteMessage failed: %s", exc)
            return False

    def send_message(
        self,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        chat_id: int | None = None,
    ) -> TelegramSendResult:
        """Send a message to the configured (or specified) Telegram chat_id."""
        if not text or not text.strip():
            raise ValueError("Message text must not be empty.")
        resolved_chat_id = self._resolve_chat_id(chat_id)
        payload: dict[str, Any] = {
            "chat_id": resolved_chat_id,
            "text": text,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup

        result = self._api_call("sendMessage", payload, timeout=15.0)
        message_id = result.get("message_id") if isinstance(result, dict) else None
        return TelegramSendResult(
            ok=True,
            chat_id=resolved_chat_id,
            message_id=message_id,
        )

    def send_long_message(
        self, text: str, chat_id: int | None = None
    ) -> list[TelegramSendResult]:
        """Send potentially long text split safely within Telegram message length limits."""
        chunks = split_telegram_text(text)
        if not chunks:
            raise ValueError("Message text must not be empty.")
        return [self.send_message(chunk, chat_id=chat_id) for chunk in chunks]

    def edit_message_text(
        self, message_id: int | None, text: str, chat_id: int | None = None
    ) -> bool:
        """Best-effort update of an existing bot message (used for live progress)."""
        if message_id is None or not text or not text.strip():
            return False
        resolved_chat_id = self._resolve_chat_id(chat_id)
        try:
            self._api_call(
                "editMessageText",
                {
                    "chat_id": resolved_chat_id,
                    "message_id": message_id,
                    "text": text[:4000],
                },
                timeout=10.0,
            )
            return True
        except TelegramApiError as exc:
            logger.debug("Best-effort editMessageText failed: %s", exc)
            return False

    def _ask_otp_via_broker(
        self,
        prompt: str,
        timeout_seconds: int,
        digits: int | None,
        delete_user_message: bool,
        chat_id: int | None = None,
        user_id: str = "master",
    ) -> OtpResult:
        assert self._broker is not None
        resolved_chat_id = self._resolve_chat_id(chat_id)
        sent = self.send_message(prompt, chat_id=resolved_chat_id)
        waiter_id = self._broker.create_waiter(
            "otp",
            timeout_seconds=timeout_seconds,
            channel="telegram",
            user_id=user_id,
            target_id=str(resolved_chat_id),
            metadata={
                "digits": digits,
                "delete_user_message": delete_user_message,
                "prompt_message_id": sent.message_id,
                "chat_id": resolved_chat_id,
            },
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
                        message_id=sent.message_id,
                        user_message_deleted=bool(resp.get("user_message_deleted", False)),
                        error=resp.get("error"),
                    )
                self._sleep_fn(0.25)
        finally:
            self._broker.cleanup_waiter(waiter_id)

        self._best_effort_send(
            f"⏱️ OTP 입력 시간({timeout_seconds}초)이 초과되었습니다.",
            chat_id=resolved_chat_id,
        )
        return OtpResult(
            ok=False,
            timed_out=True,
            message_id=sent.message_id,
            error=f"OTP 입력 시간({timeout_seconds}초) 초과",
        )

    def _send_approval_prompt(
        self,
        summary: str,
        reply_markup: dict[str, Any],
        chat_id: int,
    ) -> TelegramSendResult:
        chunks = split_telegram_text(summary, max_len=3800) or ["승인 요청"]
        for extra_chunk in chunks[:-1]:
            self.send_message(extra_chunk, chat_id=chat_id)
        return self.send_message(
            chunks[-1],
            reply_markup=reply_markup,
            chat_id=chat_id,
        )

    def _request_approval_via_broker(
        self,
        summary: str,
        timeout_seconds: int,
        approve_label: str,
        reject_label: str,
        chat_id: int | None = None,
        user_id: str = "master",
    ) -> ApprovalResult:
        assert self._broker is not None
        resolved_chat_id = self._resolve_chat_id(chat_id)
        request_id = self._request_id_factory()
        approve_data = f"approve:{request_id}"
        reject_data = f"reject:{request_id}"
        sent = self._send_approval_prompt(
            summary,
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": approve_label, "callback_data": approve_data},
                        {"text": reject_label, "callback_data": reject_data},
                    ]
                ]
            },
            chat_id=resolved_chat_id,
        )
        waiter_id = self._broker.create_waiter(
            "approval",
            timeout_seconds=timeout_seconds,
            channel="telegram",
            user_id=user_id,
            target_id=str(resolved_chat_id),
            metadata={
                "request_id": request_id,
                "message_id": sent.message_id,
                "chat_id": resolved_chat_id,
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
                        decision=str(resp.get("decision") or ("approved" if resp.get("approved") else "rejected")),
                        timed_out=bool(resp.get("timed_out", False)),
                        request_id=request_id,
                        message_id=sent.message_id,
                        note=resp.get("note"),
                        error=resp.get("error"),
                    )
                self._sleep_fn(0.25)
        finally:
            self._broker.cleanup_waiter(waiter_id)

        self._best_effort_clear_keyboard(sent.message_id, chat_id=resolved_chat_id)
        self._best_effort_send(
            f"⏱️ 승인 응답 시간({timeout_seconds}초)이 초과되었습니다.",
            chat_id=resolved_chat_id,
        )
        return ApprovalResult(
            ok=False,
            approved=False,
            decision="timeout",
            timed_out=True,
            request_id=request_id,
            message_id=sent.message_id,
            error=f"승인 응답 시간({timeout_seconds}초) 초과",
        )

    def ask_otp(
        self,
        prompt: str = "🔐 OTP 인증 코드를 입력해 주세요.",
        timeout_seconds: int = 120,
        digits: int | None = 6,
        delete_user_message: bool = True,
        chat_id: int | None = None,
        user_id: str = "master",
    ) -> OtpResult:
        """Prompt target chat_id for an OTP code and wait via long-polling (or active broker)."""
        if not (1 <= timeout_seconds <= 600):
            raise ValueError("timeout_seconds must be between 1 and 600.")
        if digits is not None and not (4 <= digits <= 12):
            raise ValueError("digits must be None or between 4 and 12.")

        resolved_chat_id = self._resolve_chat_id(chat_id)
        if self._broker is not None and self._broker.is_bridge_active(channel="telegram"):
            return self._ask_otp_via_broker(
                prompt=prompt,
                timeout_seconds=timeout_seconds,
                digits=digits,
                delete_user_message=delete_user_message,
                chat_id=resolved_chat_id,
                user_id=user_id,
            )

        offset = self.flush_updates()
        sent = self.send_message(prompt, chat_id=resolved_chat_id)
        deadline = self._clock() + timeout_seconds

        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                break

            poll_timeout = min(20, int(remaining)) if remaining >= 1 else 0
            poll_payload: dict[str, Any] = {
                "timeout": poll_timeout,
                "allowed_updates": ["message"],
            }
            if offset > 0:
                poll_payload["offset"] = offset

            updates = self._api_call(
                "getUpdates",
                poll_payload,
                timeout=float(poll_timeout + 10),
            )
            if not isinstance(updates, list):
                continue

            for update in updates:
                if not isinstance(update, dict):
                    continue
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    offset = max(offset, update_id + 1)
                    self._next_offset = max(self._next_offset, offset)

                msg = update.get("message")
                if not isinstance(msg, dict):
                    continue
                chat = msg.get("chat") or {}
                sender = msg.get("from") or {}
                if chat.get("id") != resolved_chat_id:
                    continue
                if sender.get("is_bot") is True:
                    continue
                if (
                    chat.get("type") == "private"
                    and sender.get("id") != resolved_chat_id
                ):
                    continue

                raw_msg_id = msg.get("message_id")
                user_msg_id = (
                    raw_msg_id
                    if isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool)
                    else None
                )
                text = (msg.get("text") or "").strip()
                if text.lower() in {"/cancel", "cancel", "취소"}:
                    self._ack_offset(offset)
                    self._best_effort_send("OTP 입력이 취소되었습니다.", chat_id=resolved_chat_id)
                    return OtpResult(
                        ok=False,
                        cancelled=True,
                        message_id=sent.message_id,
                    )

                if digits is not None:
                    normalized = re.sub(r"[\s-]+", "", text)
                    if re.fullmatch(rf"\d{{{digits}}}", normalized):
                        deleted = (
                            self._best_effort_delete_message(user_msg_id, chat_id=resolved_chat_id)
                            if delete_user_message
                            else False
                        )
                        self._ack_offset(offset)
                        if deleted:
                            self._best_effort_send(
                                "🔐 OTP 수신 완료 (보안을 위해 입력 메시지를 삭제했습니다.)",
                                chat_id=resolved_chat_id,
                            )
                        return OtpResult(
                            ok=True,
                            otp_code=normalized,
                            message_id=sent.message_id,
                            user_message_deleted=deleted,
                        )
                    if delete_user_message:
                        self._best_effort_delete_message(user_msg_id, chat_id=resolved_chat_id)
                    self._best_effort_send(
                        f"⚠️ {digits}자리 숫자 OTP를 다시 입력해 주세요. (취소: /cancel)",
                        chat_id=resolved_chat_id,
                    )
                    continue

                if text:
                    deleted = (
                        self._best_effort_delete_message(user_msg_id, chat_id=resolved_chat_id)
                        if delete_user_message
                        else False
                    )
                    self._ack_offset(offset)
                    if deleted:
                        self._best_effort_send(
                            "🔐 OTP 수신 완료 (보안을 위해 입력 메시지를 삭제했습니다.)",
                            chat_id=resolved_chat_id,
                        )
                    return OtpResult(
                        ok=True,
                        otp_code=text,
                        message_id=sent.message_id,
                        user_message_deleted=deleted,
                    )

        self._ack_offset(offset)
        self._best_effort_send(
            f"⏱️ OTP 입력 시간({timeout_seconds}초)이 초과되었습니다.",
            chat_id=resolved_chat_id,
        )
        return OtpResult(
            ok=False,
            timed_out=True,
            message_id=sent.message_id,
            error=f"OTP 입력 시간({timeout_seconds}초) 초과",
        )

    def request_approval(
        self,
        summary: str,
        timeout_seconds: int = 300,
        approve_label: str = "✅ 승인",
        reject_label: str = "❌ 거절",
        chat_id: int | None = None,
        user_id: str = "master",
        allow_note: bool = False,
    ) -> ApprovalResult:
        """Send an inline-button approval prompt and wait for the user's decision."""
        if not summary or not summary.strip():
            raise ValueError("summary must not be empty.")
        if not (1 <= timeout_seconds <= 1800):
            raise ValueError("timeout_seconds must be between 1 and 1800.")

        resolved_chat_id = self._resolve_chat_id(chat_id)
        if self._broker is not None and self._broker.is_bridge_active(channel="telegram"):
            return self._request_approval_via_broker(
                summary=summary,
                timeout_seconds=timeout_seconds,
                approve_label=approve_label,
                reject_label=reject_label,
                chat_id=resolved_chat_id,
                user_id=user_id,
            )

        request_id = self._request_id_factory()
        approve_data = f"approve:{request_id}"
        reject_data = f"reject:{request_id}"

        offset = self.flush_updates()
        sent = self._send_approval_prompt(
            summary,
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": approve_label, "callback_data": approve_data},
                        {"text": reject_label, "callback_data": reject_data},
                    ]
                ]
            },
            chat_id=resolved_chat_id,
        )
        deadline = self._clock() + timeout_seconds

        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                break

            poll_timeout = min(20, int(remaining)) if remaining >= 1 else 0
            poll_payload: dict[str, Any] = {
                "timeout": poll_timeout,
                "allowed_updates": ["callback_query"],
            }
            if offset > 0:
                poll_payload["offset"] = offset

            updates = self._api_call(
                "getUpdates",
                poll_payload,
                timeout=float(poll_timeout + 10),
            )
            if not isinstance(updates, list):
                continue

            for update in updates:
                if not isinstance(update, dict):
                    continue
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    offset = max(offset, update_id + 1)
                    self._next_offset = max(self._next_offset, offset)

                cq = update.get("callback_query")
                if not isinstance(cq, dict):
                    continue

                cq_msg = cq.get("message") or {}
                cq_chat = cq_msg.get("chat") or {}
                cq_from = cq.get("from") or {}
                if (
                    cq_chat.get("id") != resolved_chat_id
                    or cq_from.get("id") != resolved_chat_id
                ):
                    continue

                cq_id = str(cq.get("id") or "")
                data = str(cq.get("data") or "")
                if data in {approve_data, reject_data}:
                    approved = data == approve_data
                    decision = "approved" if approved else "rejected"
                    if cq_id:
                        self._best_effort_answer_callback(
                            cq_id,
                            "승인되었습니다." if approved else "거절되었습니다.",
                        )
                    self._best_effort_clear_keyboard(sent.message_id, chat_id=resolved_chat_id)
                    self._ack_offset(offset)
                    return ApprovalResult(
                        ok=True,
                        approved=approved,
                        decision=decision,
                        request_id=request_id,
                        message_id=sent.message_id,
                    )

                if cq_id:
                    self._best_effort_answer_callback(cq_id, "이미 만료된 요청입니다.")

        self._best_effort_clear_keyboard(sent.message_id, chat_id=resolved_chat_id)
        self._best_effort_send(
            f"⏱️ 승인 응답 시간({timeout_seconds}초)이 초과되었습니다.",
            chat_id=resolved_chat_id,
        )
        self._ack_offset(offset)
        return ApprovalResult(
            ok=False,
            approved=False,
            decision="timeout",
            timed_out=True,
            request_id=request_id,
            message_id=sent.message_id,
            error=f"승인 응답 시간({timeout_seconds}초) 초과",
        )
