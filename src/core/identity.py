"""Multi-user identity, registry, and execution context propagation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any
import uuid

from src.core.config import AppConfig

ROLE_MASTER = "master"
ROLE_USER = "user"
VALID_ROLES = frozenset({ROLE_MASTER, ROLE_USER})
USER_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

ENV_USER_ID = "MY_AUTOMATION_USER_ID"
ENV_USER_ROLE = "MY_AUTOMATION_USER_ROLE"
ENV_CHANNEL = "MY_AUTOMATION_CHANNEL"
ENV_REPLY_TARGET = "MY_AUTOMATION_REPLY_TARGET"
ENV_DAOUOFFICE_MEMBER_ID = "MY_AUTOMATION_DAOUOFFICE_MEMBER_ID"
ENV_DAOUOFFICE_NAME = "MY_AUTOMATION_DAOUOFFICE_NAME"
ENV_DISPLAY_NAME = "MY_AUTOMATION_DISPLAY_NAME"


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def validate_user_id(user_id: str) -> str:
    """Validate and return a normalized user_id safe for filesystem paths."""
    cleaned = (user_id or "").strip()
    if not USER_ID_PATTERN.fullmatch(cleaned):
        raise ValueError(
            f"user_id는 1~64자의 영문, 숫자, '_', '-'만 허용됩니다: {user_id!r}"
        )
    return cleaned


def validate_role(role: str) -> str:
    """Validate role ('master' or 'user')."""
    cleaned = (role or "").strip().lower()
    if cleaned not in VALID_ROLES:
        raise ValueError(f"role은 'master' 또는 'user'여야 합니다: {role!r}")
    return cleaned


@dataclass(frozen=True)
class UserProfile:
    """Registered operator ('master') or team member ('user') profile."""

    user_id: str
    display_name: str
    role: str = ROLE_USER
    channels: dict[str, str] = field(default_factory=dict)
    daouoffice_member_id: str | None = None
    daouoffice_name: str | None = None
    default_channel: str = "telegram"
    enabled: bool = True

    def __post_init__(self) -> None:
        uid = validate_user_id(self.user_id)
        role = validate_role(self.role)
        norm_channels = {
            str(k).strip().lower(): str(v).strip()
            for k, v in (self.channels or {}).items()
            if str(k).strip() and str(v).strip()
        }
        object.__setattr__(self, "user_id", uid)
        object.__setattr__(self, "role", role)
        object.__setattr__(
            self, "display_name", (self.display_name or uid).strip() or uid
        )
        object.__setattr__(self, "channels", norm_channels)
        object.__setattr__(
            self,
            "default_channel",
            (self.default_channel or "telegram").strip().lower() or "telegram",
        )
        object.__setattr__(
            self,
            "daouoffice_member_id",
            str(self.daouoffice_member_id).strip()
            if self.daouoffice_member_id is not None
            and str(self.daouoffice_member_id).strip()
            else None,
        )
        object.__setattr__(
            self,
            "daouoffice_name",
            str(self.daouoffice_name).strip()
            if self.daouoffice_name is not None and str(self.daouoffice_name).strip()
            else None,
        )
        object.__setattr__(self, "enabled", bool(self.enabled))

    def channel_target(self, channel: str) -> str | None:
        """Return external channel target/chat ID for the given channel name."""
        return self.channels.get((channel or "").strip().lower())

    def to_dict(self) -> dict[str, Any]:
        """Serialize user profile to a JSON-compatible dict."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UserProfile:
        """Deserialize a user profile dictionary."""
        if not isinstance(data, dict):
            raise ValueError("사용자 프로필은 dict 형식이어야 합니다.")
        return cls(
            user_id=str(data.get("user_id") or ""),
            display_name=str(data.get("display_name") or data.get("user_id") or ""),
            role=str(data.get("role") or ROLE_USER),
            channels=dict(data.get("channels") or {}),
            daouoffice_member_id=data.get("daouoffice_member_id"),
            daouoffice_name=data.get("daouoffice_name"),
            default_channel=str(data.get("default_channel") or "telegram"),
            enabled=bool(data.get("enabled", True)),
        )


def build_default_master_profile(
    telegram_chat_id: int | str | None = None,
    display_name: str = "Master",
    daouoffice_member_id: str | None = None,
    daouoffice_name: str | None = None,
) -> UserProfile:
    """Create a default single-master profile (backwards compatible with single-user setup)."""
    channels: dict[str, str] = {}
    if telegram_chat_id is not None and str(telegram_chat_id).strip():
        channels["telegram"] = str(telegram_chat_id).strip()
    return UserProfile(
        user_id="master",
        display_name=display_name,
        role=ROLE_MASTER,
        channels=channels,
        daouoffice_member_id=daouoffice_member_id,
        daouoffice_name=daouoffice_name,
        default_channel="telegram",
        enabled=True,
    )


@dataclass(frozen=True)
class RequestContext:
    """Execution context attached to each gateway turn and propagated into MCP tools."""

    user_id: str
    role: str
    channel: str = "mcp"
    reply_target: str | None = None
    daouoffice_member_id: str | None = None
    daouoffice_name: str | None = None
    display_name: str = ""

    def __post_init__(self) -> None:
        uid = validate_user_id(self.user_id)
        role = validate_role(self.role)
        object.__setattr__(self, "user_id", uid)
        object.__setattr__(self, "role", role)
        object.__setattr__(
            self, "channel", (self.channel or "mcp").strip().lower() or "mcp"
        )
        object.__setattr__(
            self,
            "reply_target",
            str(self.reply_target).strip()
            if self.reply_target is not None and str(self.reply_target).strip()
            else None,
        )
        object.__setattr__(
            self,
            "daouoffice_member_id",
            str(self.daouoffice_member_id).strip()
            if self.daouoffice_member_id is not None
            and str(self.daouoffice_member_id).strip()
            else None,
        )
        object.__setattr__(
            self,
            "daouoffice_name",
            str(self.daouoffice_name).strip()
            if self.daouoffice_name is not None and str(self.daouoffice_name).strip()
            else None,
        )
        object.__setattr__(self, "display_name", (self.display_name or uid).strip() or uid)

    @property
    def is_master(self) -> bool:
        """Return True iff the caller holds the master role."""
        return self.role == ROLE_MASTER

    @property
    def is_user(self) -> bool:
        """Return True iff the caller holds the standard user role."""
        return self.role == ROLE_USER

    @classmethod
    def from_profile(
        cls,
        profile: UserProfile,
        channel: str | None = None,
        reply_target: str | None = None,
    ) -> RequestContext:
        """Build a RequestContext from a registered UserProfile."""
        resolved_channel = (channel or profile.default_channel or "mcp").strip().lower()
        resolved_target = (
            str(reply_target).strip()
            if reply_target is not None and str(reply_target).strip()
            else profile.channel_target(resolved_channel)
            or profile.channel_target(profile.default_channel)
        )
        return cls(
            user_id=profile.user_id,
            role=profile.role,
            channel=resolved_channel,
            reply_target=resolved_target,
            daouoffice_member_id=profile.daouoffice_member_id,
            daouoffice_name=profile.daouoffice_name,
            display_name=profile.display_name,
        )

    def to_env(self) -> dict[str, str]:
        """Serialize context into environment variables passed to headless agent subprocesses."""
        env: dict[str, str] = {
            ENV_USER_ID: self.user_id,
            ENV_USER_ROLE: self.role,
            ENV_CHANNEL: self.channel,
            ENV_DISPLAY_NAME: self.display_name,
        }
        if self.reply_target:
            env[ENV_REPLY_TARGET] = self.reply_target
        if self.daouoffice_member_id:
            env[ENV_DAOUOFFICE_MEMBER_ID] = self.daouoffice_member_id
        if self.daouoffice_name:
            env[ENV_DAOUOFFICE_NAME] = self.daouoffice_name
        return env

    def to_safe_dict(self) -> dict[str, Any]:
        """Return a non-secret representation safe for MCP tool responses."""
        return {
            "user_id": self.user_id,
            "display_name": self.display_name,
            "role": self.role,
            "is_master": self.is_master,
            "channel": self.channel,
            "reply_target": self.reply_target,
            "daouoffice_member_id": self.daouoffice_member_id,
            "daouoffice_name": self.daouoffice_name,
        }

    @classmethod
    def from_env(
        cls,
        cfg: AppConfig,
        registry: UserRegistry | None = None,
    ) -> RequestContext:
        """Resolve execution RequestContext from process env + authoritative UserRegistry."""
        reg = registry if registry is not None else UserRegistry(cfg.users_registry_path)
        env_uid = (os.environ.get(ENV_USER_ID) or "").strip()
        env_channel = (os.environ.get(ENV_CHANNEL) or "").strip().lower()
        env_target = (os.environ.get(ENV_REPLY_TARGET) or "").strip() or None

        if env_uid:
            uid = validate_user_id(env_uid)
            profile = reg.get_user(uid)
            if profile is not None:
                if not profile.enabled:
                    raise PermissionError(
                        f"비활성화된 사용자 계정입니다 ({uid}). 관리자에게 문의해 주세요."
                    )
                return cls.from_profile(
                    profile,
                    channel=env_channel or profile.default_channel,
                    reply_target=env_target,
                )

            env_role = validate_role(os.environ.get(ENV_USER_ROLE) or ROLE_USER)
            return cls(
                user_id=uid,
                role=env_role,
                channel=env_channel or "mcp",
                reply_target=env_target,
                daouoffice_member_id=(os.environ.get(ENV_DAOUOFFICE_MEMBER_ID) or "").strip()
                or None,
                daouoffice_name=(os.environ.get(ENV_DAOUOFFICE_NAME) or "").strip() or None,
                display_name=(os.environ.get(ENV_DISPLAY_NAME) or uid).strip() or uid,
            )

        master = reg.get_master()
        if master is not None:
            return cls.from_profile(
                master,
                channel=env_channel or "mcp",
                reply_target=env_target or master.channel_target(master.default_channel),
            )

        return cls(
            user_id="master",
            role=ROLE_MASTER,
            channel=env_channel or "mcp",
            reply_target=env_target,
            daouoffice_member_id=(os.environ.get(ENV_DAOUOFFICE_MEMBER_ID) or "").strip()
            or None,
            daouoffice_name=(os.environ.get(ENV_DAOUOFFICE_NAME) or "").strip() or None,
            display_name=(os.environ.get(ENV_DISPLAY_NAME) or "Master").strip() or "Master",
        )


class UserRegistry:
    """File-backed registry mapping channel identities to master/user profiles."""

    def __init__(
        self,
        path: Path,
        fallback_master: UserProfile | None = None,
    ) -> None:
        self.path = path
        self._fallback_master = fallback_master

    def exists(self) -> bool:
        """Return True iff users.json exists on disk."""
        return self.path.is_file()

    def _load_raw(self) -> dict[str, UserProfile]:
        if not self.path.is_file():
            if self._fallback_master is not None:
                return {self._fallback_master.user_id: self._fallback_master}
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"users.json을 읽을 수 없습니다: {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError("users.json 최상위 형식은 JSON 객체여야 합니다.")

        users_node = raw.get("users")
        if users_node is None:
            return {}
        profiles: dict[str, UserProfile] = {}
        if isinstance(users_node, dict):
            for uid, item in users_node.items():
                if not isinstance(item, dict):
                    continue
                merged = {"user_id": uid, **item}
                profile = UserProfile.from_dict(merged)
                profiles[profile.user_id] = profile
        elif isinstance(users_node, list):
            for item in users_node:
                profile = UserProfile.from_dict(item)
                profiles[profile.user_id] = profile
        else:
            raise ValueError("users.json의 'users' 필드는 객체 또는 배열이어야 합니다.")
        return profiles

    def _save_raw(self, profiles: dict[str, UserProfile]) -> None:
        payload = {
            "version": 1,
            "users": {
                uid: profile.to_dict()
                for uid, profile in sorted(profiles.items(), key=lambda kv: kv[0])
            },
        }
        _atomic_write_json(self.path, payload)

    def list_users(self, include_disabled: bool = True) -> list[UserProfile]:
        """Return registered users sorted by user_id."""
        profiles = self._load_raw()
        items = list(profiles.values())
        if not include_disabled:
            items = [u for u in items if u.enabled]
        return sorted(items, key=lambda u: (0 if u.role == ROLE_MASTER else 1, u.user_id))

    def get_user(self, user_id: str) -> UserProfile | None:
        """Look up a user profile by user_id."""
        uid = validate_user_id(user_id)
        return self._load_raw().get(uid)

    def get_master(self) -> UserProfile | None:
        """Return the primary enabled master profile (or fallback master)."""
        for profile in self.list_users(include_disabled=False):
            if profile.role == ROLE_MASTER:
                return profile
        return self._fallback_master

    def find_by_channel(self, channel: str, external_id: str | int) -> UserProfile | None:
        """Find an enabled user mapped to the given (channel, external_id) pair."""
        norm_channel = (channel or "").strip().lower()
        norm_ext = str(external_id).strip()
        if not norm_channel or not norm_ext:
            return None
        for profile in self.list_users(include_disabled=False):
            if profile.channels.get(norm_channel) == norm_ext:
                return profile
        return None

    def upsert_user(self, profile: UserProfile) -> UserProfile:
        """Insert or update a user profile, guarding against duplicate channel mappings."""
        profiles = self._load_raw() if self.path.is_file() else {}
        for existing_uid, existing in profiles.items():
            if existing_uid == profile.user_id:
                continue
            for ch, ext_id in profile.channels.items():
                if existing.channels.get(ch) == ext_id:
                    raise ValueError(
                        f"채널 '{ch}' ID '{ext_id}'는 이미 사용자 '{existing_uid}'에 등록되어 있습니다."
                    )

        # Guard against disabling the last enabled master.
        if profile.user_id in profiles:
            was_master = (
                profiles[profile.user_id].role == ROLE_MASTER
                and profiles[profile.user_id].enabled
            )
            still_master = profile.role == ROLE_MASTER and profile.enabled
            if was_master and not still_master:
                other_masters = [
                    u
                    for uid, u in profiles.items()
                    if uid != profile.user_id and u.role == ROLE_MASTER and u.enabled
                ]
                if not other_masters:
                    raise ValueError("마지막 활성 master 계정은 강등하거나 비활성화할 수 없습니다.")

        profiles[profile.user_id] = profile
        self._save_raw(profiles)
        return profile

    def remove_user(self, user_id: str) -> bool:
        """Delete a user by user_id while preventing removal of the last active master."""
        uid = validate_user_id(user_id)
        if not self.path.is_file():
            return False
        profiles = self._load_raw()
        target = profiles.get(uid)
        if target is None:
            return False
        if target.role == ROLE_MASTER and target.enabled:
            other_masters = [
                u
                for other_uid, u in profiles.items()
                if other_uid != uid and u.role == ROLE_MASTER and u.enabled
            ]
            if not other_masters:
                raise ValueError("마지막 활성 master 계정은 삭제할 수 없습니다.")
        del profiles[uid]
        self._save_raw(profiles)
        return True
