"""File-backed local IPC broker preventing Telegram getUpdates 409 conflicts."""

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


class TelegramBroker:
    """Coordinates single-poller Telegram updates between TelegramBridge and MCP tool calls."""

    def __init__(
        self,
        broker_dir: Path,
        heartbeat_ttl_seconds: float = DEFAULT_HEARTBEAT_TTL_SECONDS,
    ) -> None:
        self.broker_dir = broker_dir
        self.waiters_dir = broker_dir / WAITERS_DIRNAME
        self.heartbeat_path = broker_dir / BRIDGE_STATE_FILE
        self.heartbeat_ttl_seconds = heartbeat_ttl_seconds

    def write_heartbeat(
        self,
        pid: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Record an active bridge heartbeat timestamp."""
        payload: dict[str, Any] = {
            "active": True,
            "pid": pid if pid is not None else os.getpid(),
            "updated_at": time.time(),
        }
        if extra:
            payload.update(extra)
        _atomic_write_json(self.heartbeat_path, payload)

    def clear_heartbeat(self) -> None:
        """Remove bridge heartbeat file on graceful shutdown."""
        try:
            self.heartbeat_path.unlink(missing_ok=True)
        except OSError:
            pass

    def is_bridge_active(self, now: float | None = None) -> bool:
        """Return True iff a live bridge heartbeat exists within TTL."""
        if not self.heartbeat_path.is_file():
            return False
        try:
            data = json.loads(self.heartbeat_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict) or data.get("active") is not True:
            return False
        updated_at = data.get("updated_at")
        if not isinstance(updated_at, (int, float)):
            return False
        current = time.time() if now is None else now
        return (current - float(updated_at)) <= self.heartbeat_ttl_seconds

    def create_waiter(
        self,
        kind: str,
        timeout_seconds: int,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Register a pending OTP or approval waiter for the active TelegramBridge."""
        if kind not in {"otp", "approval"}:
            raise ValueError(f"Unsupported waiter kind: {kind!r}")
        now = time.time()
        waiter_id = f"{kind}-{uuid.uuid4().hex[:12]}"
        req_path = self.waiters_dir / f"{waiter_id}.request.json"
        payload = {
            "waiter_id": waiter_id,
            "kind": kind,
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
    ) -> list[dict[str, Any]]:
        """List non-expired waiter requests oldest-first, pruning expired ones."""
        if not self.waiters_dir.is_dir():
            return []
        current = time.time() if now is None else now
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
