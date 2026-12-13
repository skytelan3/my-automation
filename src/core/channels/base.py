"""Channel-neutral interaction interfaces, normalized events, and BoundChannel helper."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from src.core.errors import ChannelError


@dataclass(frozen=True)
class SendResult:
    """Normalized result returned after sending a message on any channel."""

    ok: bool
    channel: str
    target_id: str
    message_id: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize send result to a plain dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class IncomingMessage:
    """Normalized inbound text message from a chat channel (Telegram, Slack, etc.)."""

    channel: str
    external_user_id: str
    chat_id: str
    text: str
    message_id: str | None = None
    is_bot: bool = False
    is_private: bool = True
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IncomingCallback:
    """Normalized inbound interactive button callback from a chat channel."""

    channel: str
    external_user_id: str
    chat_id: str
    callback_id: str
    data: str
    message_id: str | None = None
    is_private: bool = True
    note: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IncomingOtpSubmission:
    """Normalized OTP submission or cancellation received from an interactive channel UI (e.g., modal)."""

    channel: str
    external_user_id: str
    chat_id: str
    waiter_id: str
    otp_code: str | None = None
    cancelled: bool = False
    message_id: str | None = None
    is_private: bool = True

    def __repr__(self) -> str:
        otp_display = "'***'" if self.otp_code else "None"
        return (
            f"IncomingOtpSubmission(channel={self.channel!r}, "
            f"external_user_id={self.external_user_id!r}, chat_id={self.chat_id!r}, "
            f"waiter_id={self.waiter_id!r}, otp_code={otp_display}, "
            f"cancelled={self.cancelled!r}, message_id={self.message_id!r}, "
            f"is_private={self.is_private!r})"
        )


class InteractionChannel(Protocol):
    """Protocol for outbound/interactive messaging on any communication channel."""

    channel_name: str

    def send_message(self, text: str, target_id: str | None = None) -> SendResult: ...

    def send_long_message(self, text: str, target_id: str | None = None) -> list[SendResult]: ...

    def edit_message(
        self, target_id: str | None, message_id: str | None, text: str
    ) -> bool: ...

    def delete_message(self, target_id: str | None, message_id: str | None) -> bool: ...

    def ask_otp(
        self,
        prompt: str = "🔐 OTP 인증 코드를 입력해 주세요.",
        timeout_seconds: int = 120,
        digits: int | None = 6,
        delete_user_message: bool = True,
        target_id: str | None = None,
        user_id: str = "master",
    ) -> Any: ...

    def request_approval(
        self,
        summary: str,
        timeout_seconds: int = 300,
        approve_label: str = "✅ 승인",
        reject_label: str = "❌ 거절",
        target_id: str | None = None,
        user_id: str = "master",
        allow_note: bool = False,
    ) -> Any: ...


class ChannelAdapter(InteractionChannel, Protocol):
    """Full bidirectional adapter interface used by AutomationGateway."""

    def answer_callback(self, callback_id: str, text: str) -> None: ...

    def clear_approval_buttons(
        self, target_id: str | None, message_id: str | None
    ) -> None: ...

    def flush_incoming(self) -> None: ...

    def poll_events(
        self, timeout_seconds: int = 20
    ) -> list[IncomingMessage | IncomingCallback | IncomingOtpSubmission]: ...


class BoundChannel:
    """Binds an InteractionChannel to a fixed (user_id, target_id) for domain services."""

    def __init__(
        self,
        channel: InteractionChannel,
        target_id: str | None = None,
        user_id: str = "master",
    ) -> None:
        self._channel = channel
        self.target_id = target_id
        self.user_id = user_id

    @property
    def channel_name(self) -> str:
        """Return underlying channel identifier."""
        return self._channel.channel_name

    def send_message(self, text: str) -> SendResult:
        """Send a message to the bound target."""
        return self._channel.send_message(text, target_id=self.target_id)

    def send_long_message(self, text: str) -> list[SendResult]:
        """Send potentially long text to the bound target."""
        return self._channel.send_long_message(text, target_id=self.target_id)

    def ask_otp(
        self,
        prompt: str = "🔐 OTP 인증 코드를 입력해 주세요.",
        timeout_seconds: int = 120,
        digits: int | None = 6,
        delete_user_message: bool = True,
    ) -> Any:
        """Prompt the bound target for an OTP code."""
        return self._channel.ask_otp(
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            digits=digits,
            delete_user_message=delete_user_message,
            target_id=self.target_id,
            user_id=self.user_id,
        )

    def request_approval(
        self,
        summary: str,
        timeout_seconds: int = 300,
        approve_label: str = "✅ 승인",
        reject_label: str = "❌ 거절",
        allow_note: bool = False,
    ) -> Any:
        """Send an approval prompt with buttons to the bound target."""
        kwargs: dict[str, Any] = {
            "summary": summary,
            "timeout_seconds": timeout_seconds,
            "approve_label": approve_label,
            "reject_label": reject_label,
            "target_id": self.target_id,
            "user_id": self.user_id,
        }
        if allow_note:
            kwargs["allow_note"] = True
        return self._channel.request_approval(**kwargs)
