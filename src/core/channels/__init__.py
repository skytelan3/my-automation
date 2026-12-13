"""Interaction channel abstractions, implementations, and router."""

from src.core.channels.base import (
    BoundChannel,
    ChannelAdapter,
    ChannelError,
    IncomingCallback,
    IncomingMessage,
    InteractionChannel,
    SendResult,
)
from src.core.channels.router import ChannelRouter
from src.core.channels.telegram import TelegramChannelAdapter

__all__ = [
    "BoundChannel",
    "ChannelAdapter",
    "ChannelError",
    "ChannelRouter",
    "IncomingCallback",
    "IncomingMessage",
    "InteractionChannel",
    "SendResult",
    "TelegramChannelAdapter",
]
