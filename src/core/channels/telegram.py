"""Telegram channel adapter wrapping TelegramService into the ChannelAdapter protocol."""

from __future__ import annotations

from typing import Any

from src.core.channels.base import (
    IncomingCallback,
    IncomingMessage,
    SendResult,
)
from src.core.config import AppConfig, load_config
from src.core.telegram import ApprovalResult, OtpResult, TelegramService


def _parse_optional_int(value: str | int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    cleaned = str(value).strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError as exc:
        raise ValueError(f"Telegram ID는 정수여야 합니다: {value!r}") from exc


class TelegramChannelAdapter:
    """Bidirectional Telegram adapter conforming to ChannelAdapter."""

    channel_name = "telegram"

    def __init__(self, service: TelegramService) -> None:
        self.service = service

    @classmethod
    def from_vault(
        cls,
        cfg: AppConfig | None = None,
        broker_dir: Any = None,
    ) -> TelegramChannelAdapter:
        """Build TelegramChannelAdapter using GCP Vault credentials."""
        resolved_cfg = cfg or load_config()
        kwargs: dict[str, Any] = {}
        if broker_dir is not None:
            kwargs["broker_dir"] = broker_dir
        return cls(TelegramService.from_vault(resolved_cfg, **kwargs))

    def _chat_id(self, target_id: str | int | None) -> int | None:
        return _parse_optional_int(target_id)

    def send_message(self, text: str, target_id: str | None = None) -> SendResult:
        res = self.service.send_message(text, chat_id=self._chat_id(target_id))
        return SendResult(
            ok=res.ok,
            channel=self.channel_name,
            target_id=str(res.chat_id),
            message_id=str(res.message_id) if res.message_id is not None else None,
            error=res.error,
        )

    def send_long_message(
        self, text: str, target_id: str | None = None
    ) -> list[SendResult]:
        results = self.service.send_long_message(text, chat_id=self._chat_id(target_id))
        return [
            SendResult(
                ok=r.ok,
                channel=self.channel_name,
                target_id=str(r.chat_id),
                message_id=str(r.message_id) if r.message_id is not None else None,
                error=r.error,
            )
            for r in results
        ]

    def edit_message(
        self, target_id: str | None, message_id: str | None, text: str
    ) -> bool:
        return self.service.edit_message_text(
            _parse_optional_int(message_id),
            text,
            chat_id=self._chat_id(target_id),
        )

    def delete_message(self, target_id: str | None, message_id: str | None) -> bool:
        return self.service._best_effort_delete_message(
            _parse_optional_int(message_id),
            chat_id=self._chat_id(target_id),
        )

    def ask_otp(
        self,
        prompt: str = "🔐 OTP 인증 코드를 입력해 주세요.",
        timeout_seconds: int = 120,
        digits: int | None = 6,
        delete_user_message: bool = True,
        target_id: str | None = None,
        user_id: str = "master",
    ) -> OtpResult:
        return self.service.ask_otp(
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            digits=digits,
            delete_user_message=delete_user_message,
            chat_id=self._chat_id(target_id),
            user_id=user_id,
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
        return self.service.request_approval(
            summary=summary,
            timeout_seconds=timeout_seconds,
            approve_label=approve_label,
            reject_label=reject_label,
            chat_id=self._chat_id(target_id),
            user_id=user_id,
            allow_note=allow_note,
        )

    def answer_callback(self, callback_id: str, text: str) -> None:
        self.service._best_effort_answer_callback(callback_id, text)

    def clear_approval_buttons(
        self, target_id: str | None, message_id: str | None
    ) -> None:
        self.service._best_effort_clear_keyboard(
            _parse_optional_int(message_id),
            chat_id=self._chat_id(target_id),
        )

    def flush_incoming(self) -> None:
        self.service.flush_updates()

    @classmethod
    def parse_update(
        cls, update: dict[str, Any]
    ) -> IncomingMessage | IncomingCallback | None:
        """Convert one raw Telegram Update dictionary into a normalized channel event."""
        if not isinstance(update, dict):
            return None

        cq = update.get("callback_query")
        if isinstance(cq, dict):
            cq_msg = cq.get("message") or {}
            cq_chat = cq_msg.get("chat") or {}
            cq_from = cq.get("from") or {}
            chat_id = cq_chat.get("id")
            from_id = cq_from.get("id")
            if chat_id is None or from_id is None:
                return None
            raw_mid = cq_msg.get("message_id")
            return IncomingCallback(
                channel=cls.channel_name,
                external_user_id=str(from_id),
                chat_id=str(chat_id),
                callback_id=str(cq.get("id") or ""),
                data=str(cq.get("data") or ""),
                message_id=str(raw_mid) if raw_mid is not None else None,
                is_private=(cq_chat.get("type", "private") == "private"),
                raw=update,
            )

        msg = update.get("message")
        if not isinstance(msg, dict):
            return None
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        chat_id = chat.get("id")
        from_id = sender.get("id")
        if chat_id is None or from_id is None:
            return None
        raw_mid = msg.get("message_id")
        return IncomingMessage(
            channel=cls.channel_name,
            external_user_id=str(from_id),
            chat_id=str(chat_id),
            text=str(msg.get("text") or ""),
            message_id=str(raw_mid) if raw_mid is not None else None,
            is_bot=bool(sender.get("is_bot") is True),
            is_private=(chat.get("type") == "private"),
            raw=update,
        )

    def poll_events(
        self, timeout_seconds: int = 20
    ) -> list[IncomingMessage | IncomingCallback]:
        """Long-poll Telegram getUpdates once and normalize into channel events."""
        payload: dict[str, Any] = {
            "timeout": timeout_seconds,
            "allowed_updates": ["message", "callback_query"],
        }
        if self.service._next_offset > 0:
            payload["offset"] = self.service._next_offset

        updates = self.service._api_call(
            "getUpdates",
            payload,
            timeout=float(timeout_seconds + 10),
        )
        if not isinstance(updates, list):
            return []

        events: list[IncomingMessage | IncomingCallback] = []
        for update in updates:
            if isinstance(update, dict) and isinstance(update.get("update_id"), int):
                self.service._next_offset = max(
                    self.service._next_offset, update["update_id"] + 1
                )
            ev = self.parse_update(update)
            if ev is not None:
                events.append(ev)
        return events
