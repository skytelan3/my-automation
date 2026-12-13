"""Backwards-compatible TelegramBridge wrapper powered by AutomationGateway."""

from __future__ import annotations

from pathlib import Path
import queue
import threading
from typing import Any

from src.core.broker import InteractionBroker
from src.core.channels.telegram import TelegramChannelAdapter
from src.core.config import AppConfig
from src.core.gateway import (
    AgyCliBackend,
    AutomationGateway,
    BridgeTaskResult,
    _build_system_preface,
    parse_agy_stream_line,
)
from src.core.identity import UserRegistry, build_default_master_profile
from src.core.telegram import TelegramService

SESSION_STATE_FILE = "session_state.json"
_BRIDGE_SYSTEM_PREFACE = _build_system_preface(None)


class TelegramBridge:
    """Single-channel Telegram front-end delegating to AutomationGateway."""

    def __init__(
        self,
        cfg: AppConfig,
        telegram: TelegramService,
        backend: Any,
        broker: InteractionBroker | None = None,
        poll_timeout: int = 20,
        progress_interval_seconds: float = 5.0,
        registry: UserRegistry | None = None,
    ) -> None:
        self.cfg = cfg
        self.telegram = telegram
        self.backend = backend
        self.broker = broker or InteractionBroker(cfg.app_state_dir("interaction_broker"))
        self.poll_timeout = poll_timeout
        self.progress_interval_seconds = progress_interval_seconds

        self.adapter = TelegramChannelAdapter(telegram)
        fallback_master = build_default_master_profile(
            telegram_chat_id=telegram._config.allowed_chat_id
        )
        self.registry = registry or UserRegistry(
            cfg.users_registry_path,
            fallback_master=fallback_master,
        )
        self.gateway = AutomationGateway(
            cfg=cfg,
            adapters={"telegram": self.adapter},
            backend=backend,
            registry=self.registry,
            broker=self.broker,
            poll_timeout=poll_timeout,
            progress_interval_seconds=progress_interval_seconds,
        )

    @property
    def _master_user_id(self) -> str:
        master = self.registry.get_master()
        return master.user_id if master is not None else "master"

    @property
    def _task_queue(self) -> queue.Queue[Any]:
        return self.gateway._get_or_create_worker_state(self._master_user_id).task_queue

    @property
    def _conversation_id(self) -> str | None:
        return self.gateway.get_conversation_id(self._master_user_id, "telegram")

    @_conversation_id.setter
    def _conversation_id(self, value: str | None) -> None:
        self.gateway.save_conversation_id(self._master_user_id, "telegram", value)

    def handle_update(self, update: dict[str, Any]) -> str:
        """Route one raw Telegram update via AutomationGateway."""
        if not isinstance(update, dict):
            return "ignored"
        event = TelegramChannelAdapter.parse_update(update)
        if event is None:
            if "message" in update and isinstance(update.get("message"), dict):
                return "ignored_unauthorized"
            return "ignored"
        return self.gateway.handle_event(event)

    def start_worker(self) -> None:
        """Start background worker execution."""
        self.gateway.start_worker()

    def stop_worker(self, wait: bool = True) -> None:
        """Signal worker threads to stop."""
        self.gateway.stop_worker(wait=wait)

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        """Run the polling loop until stopped."""
        self.gateway.run_forever(stop_event=stop_event)


__all__ = [
    "AgyCliBackend",
    "AutomationGateway",
    "BridgeTaskResult",
    "SESSION_STATE_FILE",
    "TelegramBridge",
    "_BRIDGE_SYSTEM_PREFACE",
    "parse_agy_stream_line",
]
