"""Backwards-compatible alias module re-exporting InteractionBroker as TelegramBroker."""

from __future__ import annotations

from src.core.broker import (
    BRIDGE_STATE_FILE,
    DEFAULT_HEARTBEAT_TTL_SECONDS,
    WAITERS_DIRNAME,
    InteractionBroker,
    _atomic_write_json,
)

TelegramBroker = InteractionBroker

__all__ = [
    "BRIDGE_STATE_FILE",
    "DEFAULT_HEARTBEAT_TTL_SECONDS",
    "InteractionBroker",
    "TelegramBroker",
    "WAITERS_DIRNAME",
    "_atomic_write_json",
]
