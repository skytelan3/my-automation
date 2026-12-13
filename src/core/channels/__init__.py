"""Interaction channel abstractions, implementations, and router."""

from src.core.channels.base import (
    BoundChannel,
    ChannelAdapter,
    ChannelError,
    IncomingCallback,
    IncomingMessage,
    IncomingOtpSubmission,
    InteractionChannel,
    SendResult,
)
from src.core.channels.router import ChannelRouter
from src.core.channels.slack import SlackApiError, SlackChannelAdapter
from src.core.channels.telegram import TelegramChannelAdapter

__all__ = [
    "BoundChannel",
    "ChannelAdapter",
    "ChannelError",
    "ChannelRouter",
    "IncomingCallback",
    "IncomingMessage",
    "IncomingOtpSubmission",
    "InteractionChannel",
    "SendResult",
    "SlackApiError",
    "SlackChannelAdapter",
    "TelegramChannelAdapter",
]
