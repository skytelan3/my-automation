"""Channel-neutral file-backed IPC broker coordinating gateway adapters and MCP tools."""

from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any
import uuid

BRIDGE_STATE_FILE = "bridge.json"
WAITERS_DIRNAME = "waiters"
DEFAULT_HEARTBEAT_TTL_SECONDS = 45.0


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


class InteractionBroker:
    """Coordinates single-consumer channel adapters (Gateway) and MCP tool interactive waiters."""

    def __init__(
        self,
        broker_dir: Path,
        heartbeat_ttl_seconds: float = DEFAULT_HEARTBEAT_TTL_SECONDS,
    ) -> None:
        self.broker_dir = broker_dir
        self.waiters_dir = broker_dir / WAITERS_DIRNAME
        self.heartbeat_path = broker_dir / BRIDGE_STATE_FILE
        self.heartbeat_ttl_seconds = heartbeat_ttl_seconds

    def heartbeat_path_for(self, channel: str | None = None) -> Path:
        """Return heartbeat JSON path for a specific channel or legacy global bridge."""
        if not channel:
            return self.heartbeat_path
        cleaned = channel.strip().lower()
        return self.broker_dir / f"bridge.{cleaned}.json"

    def write_heartbeat(
        self,
        pid: int | None = None,
        extra: dict[str, Any] | None = None,
        channel: str | None = None,
    ) -> None:
        """Record an active gateway/bridge heartbeat timestamp."""
        payload: dict[str, Any] = {
            "active": True,
            "pid": pid if pid is not None else os.getpid(),
            "updated_at": time.time(),
        }
        if channel:
            payload["channel"] = channel.strip().lower()
        if extra:
            payload.update(extra)

        _atomic_write_json(self.heartbeat_path_for(channel), payload)
        if channel is None or channel.strip().lower() == "telegram":
            _atomic_write_json(self.heartbeat_path, payload)

    def clear_heartbeat(self, channel: str | None = None) -> None:
        """Remove bridge/gateway heartbeat file(s) on graceful shutdown."""
        paths = [self.heartbeat_path_for(channel)]
        if channel is None or channel.strip().lower() == "telegram":
            paths.append(self.heartbeat_path)
        for path in paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _is_heartbeat_fresh(self, path: Path, now: float) -> bool:
        if not path.is_file():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict) or data.get("active") is not True:
            return False
        updated_at = data.get("updated_at")
        if not isinstance(updated_at, (int, float)):
            return False
        return (now - float(updated_at)) <= self.heartbeat_ttl_seconds

    def is_bridge_active(
        self,
        now: float | None = None,
        channel: str | None = None,
    ) -> bool:
        """Return True iff a live bridge/gateway heartbeat exists within TTL."""
        current = time.time() if now is None else now
        if channel is not None:
            norm_ch = channel.strip().lower()
            if self._is_heartbeat_fresh(self.heartbeat_path_for(norm_ch), current):
                return True
            if norm_ch == "telegram":
                return self._is_heartbeat_fresh(self.heartbeat_path, current)
            return False

        if self._is_heartbeat_fresh(self.heartbeat_path, current):
            return True
        if self.broker_dir.is_dir():
            for path in self.broker_dir.glob("bridge.*.json"):
                if self._is_heartbeat_fresh(path, current):
                    return True
        return False

    def create_waiter(
        self,
        kind: str,
        timeout_seconds: int,
        metadata: dict[str, Any] | None = None,
        channel: str = "telegram",
        user_id: str = "master",
        target_id: str | None = None,
    ) -> str:
        """Register a pending OTP or approval waiter scoped by (channel, user_id, target_id)."""
        if kind not in {"otp", "approval"}:
            raise ValueError(f"Unsupported waiter kind: {kind!r}")
        now = time.time()
        waiter_id = f"{kind}-{uuid.uuid4().hex[:12]}"
        req_path = self.waiters_dir / f"{waiter_id}.request.json"
        payload = {
            "waiter_id": waiter_id,
            "kind": kind,
            "channel": (channel or "telegram").strip().lower(),
            "user_id": (user_id or "master").strip(),
            "target_id": str(target_id).strip() if target_id is not None else None,
            "created_at": now,
            "expires_at": now + max(1, int(timeout_seconds)) + 5,
            "metadata": dict(metadata or {}),
        }
        _atomic_write_json(req_path, payload)
        return waiter_id

    def list_active_waiters(
        self,
        kind: str | None = None,
        now: float | None = None,
        channel: str | None = None,
        user_id: str | None = None,
        target_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List non-expired waiter requests oldest-first, pruning expired ones."""
        if not self.waiters_dir.is_dir():
            return []
        current = time.time() if now is None else now
        norm_channel = channel.strip().lower() if channel is not None else None
        norm_user = user_id.strip() if user_id is not None else None
        norm_target = str(target_id).strip() if target_id is not None else None

        active: list[dict[str, Any]] = []
        for req_path in self.waiters_dir.glob("*.request.json"):
            try:
                data = json.loads(req_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            expires_at = data.get("expires_at")
            if isinstance(expires_at, (int, float)) and current > float(expires_at):
                try:
                    req_path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if kind is not None and data.get("kind") != kind:
                continue

            item_channel = str(data.get("channel") or "telegram").strip().lower()
            item_user = str(data.get("user_id") or "master").strip()
            item_target = (
                str(data["target_id"]).strip() if data.get("target_id") is not None else None
            )

            if norm_channel is not None and item_channel != norm_channel:
                continue
            if norm_user is not None and item_user != norm_user:
                continue
            if norm_target is not None and item_target is not None and item_target != norm_target:
                continue

            active.append(data)

        active.sort(key=lambda item: float(item.get("created_at") or 0.0))
        return active

    def resolve_waiter(self, waiter_id: str, payload: dict[str, Any]) -> None:
        """Write waiter response atomically and remove the pending request."""
        resp_path = self.waiters_dir / f"{waiter_id}.response.json"
        req_path = self.waiters_dir / f"{waiter_id}.request.json"
        _atomic_write_json(resp_path, dict(payload))
        try:
            req_path.unlink(missing_ok=True)
        except OSError:
            pass

    def consume_waiter_response(self, waiter_id: str) -> dict[str, Any] | None:
        """Read and immediately unlink a waiter response so OTP codes never stay on disk."""
        resp_path = self.waiters_dir / f"{waiter_id}.response.json"
        if not resp_path.is_file():
            return None
        try:
            data = json.loads(resp_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        finally:
            try:
                resp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return data if isinstance(data, dict) else None

    def cleanup_waiter(self, waiter_id: str) -> None:
        """Remove any leftover request/response files for a waiter."""
        for suffix in (".request.json", ".response.json"):
            try:
                (self.waiters_dir / f"{waiter_id}{suffix}").unlink(missing_ok=True)
            except OSError:
                pass
