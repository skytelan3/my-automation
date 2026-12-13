"""Channel router resolving BoundChannel instances for RequestContext or system OTP."""

from __future__ import annotations

from typing import Callable

from src.core.channels.base import BoundChannel, ChannelAdapter, ChannelError
from src.core.channels.slack import SlackChannelAdapter
from src.core.channels.telegram import TelegramChannelAdapter
from src.core.config import AppConfig, load_config
from src.core.identity import RequestContext, UserRegistry

AdapterFactory = Callable[[AppConfig], ChannelAdapter]


def _default_telegram_factory(cfg: AppConfig) -> ChannelAdapter:
    return TelegramChannelAdapter.from_vault(cfg)


def _default_slack_factory(cfg: AppConfig) -> ChannelAdapter:
    return SlackChannelAdapter.from_vault(cfg)


class ChannelRouter:
    """Resolves the target InteractionChannel + chat/user target for outbound interactions."""

    def __init__(
        self,
        cfg: AppConfig | None = None,
        registry: UserRegistry | None = None,
        adapter_factories: dict[str, AdapterFactory] | None = None,
    ) -> None:
        self.cfg = cfg or load_config()
        self.registry = registry or UserRegistry(self.cfg.users_registry_path)
        self._factories: dict[str, AdapterFactory] = dict(
            adapter_factories
            or {
                "telegram": _default_telegram_factory,
                "slack": _default_slack_factory,
            }
        )
        self._cache: dict[str, ChannelAdapter] = {}

    def get_adapter(self, channel_name: str) -> ChannelAdapter:
        """Instantiate or return a cached ChannelAdapter by channel name."""
        norm = (channel_name or "telegram").strip().lower()
        if norm not in self._factories:
            raise ChannelError(f"지원하지 않는 알림/상호작용 채널입니다: {channel_name!r}")
        if norm not in self._cache:
            self._cache[norm] = self._factories[norm](self.cfg)
        return self._cache[norm]

    def for_context(self, ctx: RequestContext | None) -> BoundChannel:
        """Resolve a BoundChannel targeting the caller in RequestContext."""
        if ctx is None:
            return self.for_system_otp()

        channel_name = ctx.channel if ctx.channel in self._factories else ""
        target_id = ctx.reply_target

        profile = self.registry.get_user(ctx.user_id)
        if not channel_name:
            if profile is not None and profile.default_channel in self._factories:
                channel_name = profile.default_channel
            else:
                channel_name = "telegram"

        if target_id is None and profile is not None:
            target_id = profile.channel_target(channel_name)

        adapter = self.get_adapter(channel_name)
        return BoundChannel(adapter, target_id=target_id, user_id=ctx.user_id)

    def for_system_otp(self) -> BoundChannel:
        """Always route system-level OTPs and master change-approvals strictly to master."""
        master = self.registry.get_master()
        if master is not None:
            ch = (
                master.default_channel
                if master.default_channel in self._factories
                else "telegram"
            )
            target_id = master.channel_target(ch)
            return BoundChannel(
                self.get_adapter(ch),
                target_id=target_id,
                user_id=master.user_id,
            )

        return BoundChannel(
            self.get_adapter("telegram"),
            target_id=None,
            user_id="master",
        )

    def for_master_approval(self) -> BoundChannel:
        """Route code/MCP change approval prompts strictly to the master account's channel."""
        return self.for_system_otp()
