"""Unit tests for TelegramBroker, broker-backed TelegramService, and TelegramBridge."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import Any

from src.core.config import AppConfig
from src.core.telegram import TelegramService, split_telegram_text
from src.core.telegram_bridge import (
    BridgeTaskResult,
    TelegramBridge,
    parse_agy_stream_line,
)
from src.core.telegram_broker import TelegramBroker
from src.core.vault import TelegramConfig

ALLOWED_CHAT_ID = 987654321
INTRUDER_CHAT_ID = 111222333


def _make_cfg(tmp_path: Path) -> AppConfig:
    cred_path = tmp_path / "gcp-sa-key.json"
    cred_path.write_text('{"type": "service_account"}', encoding="utf-8")
    return AppConfig(
        project_dir=tmp_path,
        runtime_dir=tmp_path,
        state_dir=tmp_path / "state",
        gcp_project_id="test-project",
        gcp_credentials_path=cred_path,
        telegram_secret_name="telegram-bot-config",
        daouoffice_secret_name="daouoffice-credentials",
        daouoffice_login_url="https://watchtek.daouoffice.com/login",
    )


@dataclass
class _FakeHttpResponse:
    status_code: int
    payload: Any
    text: str = ""

    def json(self) -> Any:
        return self.payload


class _FakeSession:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, url: str, json: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, dict(json or {})))
        return self._handler(method, dict(json or {}))


class _FakeBackend:
    def __init__(self, responses: list[BridgeTaskResult]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.started_event = threading.Event()
        self.release_event = threading.Event()
        self.release_event.set()

    def run_task(
        self,
        prompt: str,
        conversation_id: str | None = None,
        on_progress: Any = None,
        cancel_event: threading.Event | None = None,
    ) -> BridgeTaskResult:
        self.calls.append({"prompt": prompt, "conversation_id": conversation_id})
        self.started_event.set()
        if on_progress:
            on_progress("🔄 에이전트 세션을 시작했습니다...")
        self.release_event.wait(timeout=2.0)
        if cancel_event is not None and cancel_event.is_set():
            return BridgeTaskResult(
                ok=False,
                response="",
                conversation_id=conversation_id,
                cancelled=True,
                error="cancelled",
            )
        if on_progress:
            on_progress("✍️ 답변을 정리하고 있습니다...")
        return self._responses.pop(0)


def test_broker_heartbeat_waiters_and_response_unlinking(tmp_path: Path) -> None:
    broker = TelegramBroker(tmp_path / "broker", heartbeat_ttl_seconds=10.0)
    assert broker.is_bridge_active() is False

    broker.write_heartbeat(pid=1234)
    assert broker.is_bridge_active() is True
    assert broker.is_bridge_active(now=time.time() + 20.0) is False

    w1 = broker.create_waiter("otp", timeout_seconds=60, metadata={"digits": 6})
    active = broker.list_active_waiters("otp")
    assert len(active) == 1
    assert active[0]["waiter_id"] == w1

    # Expired waiter is pruned automatically
    assert broker.list_active_waiters("otp", now=time.time() + 100.0) == []
    assert broker.list_active_waiters("otp") == []

    w2 = broker.create_waiter("otp", timeout_seconds=60, metadata={"digits": 6})
    broker.resolve_waiter(w2, {"ok": True, "otp_code": "654321"})
    resp_file = broker.waiters_dir / f"{w2}.response.json"
    assert resp_file.is_file()

    consumed = broker.consume_waiter_response(w2)
    assert consumed == {"ok": True, "otp_code": "654321"}
    # Response file must be immediately deleted after consumption
    assert not resp_file.exists()
    assert broker.consume_waiter_response(w2) is None

    broker.clear_heartbeat()
    assert broker.is_bridge_active() is False


def test_telegram_service_uses_broker_without_getupdates_when_bridge_active(
    tmp_path: Path,
) -> None:
    broker_dir = tmp_path / "broker"
    broker = TelegramBroker(broker_dir)
    broker.write_heartbeat(pid=999)

    def handler(method: str, payload: dict[str, Any]) -> _FakeHttpResponse:
        assert method != "getUpdates", "Must NOT call getUpdates while bridge is active!"
        if method == "sendMessage":
            return _FakeHttpResponse(200, {"ok": True, "result": {"message_id": 55}})
        raise AssertionError(method)

    session = _FakeSession(handler)

    def _resolve_on_sleep(_seconds: float) -> None:
        for w in broker.list_active_waiters("otp"):
            broker.resolve_waiter(
                w["waiter_id"],
                {"ok": True, "otp_code": "123456", "user_message_deleted": True},
            )
        for w in broker.list_active_waiters("approval"):
            broker.resolve_waiter(
                w["waiter_id"],
                {"ok": True, "approved": True, "decision": "approved"},
            )

    tg = TelegramService(
        TelegramConfig(bot_token="111:TOKEN", allowed_chat_id=ALLOWED_CHAT_ID),
        session=session,
        broker_dir=broker_dir,
        sleep_fn=_resolve_on_sleep,
        request_id_factory=lambda: "req-abc",
    )

    otp_res = tg.ask_otp(prompt="OTP 입력", timeout_seconds=10)
    assert otp_res.ok is True
    assert otp_res.otp_code == "123456"
    assert otp_res.user_message_deleted is True
    assert all(m != "getUpdates" for m, _ in session.calls)

    app_res = tg.request_approval("승인할까요?", timeout_seconds=10)
    assert app_res.ok is True
    assert app_res.approved is True
    assert app_res.decision == "approved"
    assert all(m != "getUpdates" for m, _ in session.calls)


def test_parse_agy_stream_line_and_split_telegram_text() -> None:
    assert parse_agy_stream_line("") is None
    assert parse_agy_stream_line("not json") is None

    init_ev = parse_agy_stream_line(
        '{"event":"init","conversation_id":"conv-1","init":{"cwd":"C:/repo"}}'
    )
    assert init_ev == {"event_type": "init", "conversation_id": "conv-1"}

    step_ev = parse_agy_stream_line(
        '{"event":"step_update","conversation_id":"conv-1","step_update":{"step_type":"agent_response","state":"ACTIVE","text_delta":"안녕"}}'
    )
    assert step_ev["step_type"] == "agent_response"
    assert step_ev["text_delta"] == "안녕"

    res_ev = parse_agy_stream_line(
        '{"event":"result","conversation_id":"conv-1","result":{"status":"SUCCESS","response":"완료","duration_seconds":3.2}}'
    )
    assert res_ev["status"] == "SUCCESS"
    assert res_ev["response"] == "완료"
    assert res_ev["duration_seconds"] == 3.2

    long_text = "\n".join(f"라인 {i}: " + ("가" * 60) for i in range(100))
    chunks = split_telegram_text(long_text, max_len=500)
    assert len(chunks) > 5
    assert all(len(c) <= 500 for c in chunks)


def test_bridge_routing_otp_approval_commands_and_worker(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    broker_dir = cfg.app_state_dir("telegram_broker")
    broker = TelegramBroker(broker_dir)

    sent_messages: list[str] = []
    edited_messages: list[tuple[int, str]] = []
    deleted_ids: list[int] = []
    answered_callbacks: list[tuple[str, str]] = []
    cleared_keyboards: list[int] = []
    next_msg_id = [100]

    def handler(method: str, payload: dict[str, Any]) -> _FakeHttpResponse:
        if method == "sendMessage":
            next_msg_id[0] += 1
            sent_messages.append(payload["text"])
            return _FakeHttpResponse(200, {"ok": True, "result": {"message_id": next_msg_id[0]}})
        if method == "editMessageText":
            edited_messages.append((payload["message_id"], payload["text"]))
            return _FakeHttpResponse(200, {"ok": True, "result": True})
        if method == "deleteMessage":
            deleted_ids.append(payload["message_id"])
            return _FakeHttpResponse(200, {"ok": True, "result": True})
        if method == "answerCallbackQuery":
            answered_callbacks.append((payload["callback_query_id"], payload["text"]))
            return _FakeHttpResponse(200, {"ok": True, "result": True})
        if method == "editMessageReplyMarkup":
            cleared_keyboards.append(payload["message_id"])
            return _FakeHttpResponse(200, {"ok": True, "result": True})
        raise AssertionError(method)

    tg = TelegramService(
        TelegramConfig(bot_token="111:TOKEN", allowed_chat_id=ALLOWED_CHAT_ID),
        session=_FakeSession(handler),
        broker_dir=broker_dir,
    )
    backend = _FakeBackend(
        [
            BridgeTaskResult(
                ok=True,
                response="첫 번째 응답입니다.",
                conversation_id="conv-xyz-123",
                duration_seconds=2.5,
            ),
            BridgeTaskResult(
                ok=True,
                response="두 번째 이어진 응답입니다.",
                conversation_id="conv-xyz-123",
                duration_seconds=1.1,
            ),
        ]
    )

    bridge = TelegramBridge(
        cfg=cfg,
        telegram=tg,
        backend=backend,
        broker=broker,
        progress_interval_seconds=0.0,
    )

    # 1. Security: ignore unauthorized user & bot
    assert (
        bridge.handle_update(
            {
                "message": {
                    "message_id": 1,
                    "chat": {"id": INTRUDER_CHAT_ID, "type": "private"},
                    "from": {"id": INTRUDER_CHAT_ID, "is_bot": False},
                    "text": "hack",
                }
            }
        )
        == "ignored_unauthorized"
    )

    # 2. Built-in commands do not call backend
    assert (
        bridge.handle_update(
            {
                "message": {
                    "message_id": 2,
                    "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                    "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                    "text": "/help",
                }
            }
        )
        == "command_help"
    )
    assert any("/status" in m for m in sent_messages)
    assert backend.calls == []

    # 3. Active OTP waiter routing (invalid format -> retry, valid -> resolved & deleted)
    otp_w = broker.create_waiter("otp", 60, {"digits": 6, "delete_user_message": True})
    assert (
        bridge.handle_update(
            {
                "message": {
                    "message_id": 3,
                    "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                    "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                    "text": "12",
                }
            }
        )
        == "otp_retry_prompted"
    )
    assert (
        bridge.handle_update(
            {
                "message": {
                    "message_id": 4,
                    "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                    "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                    "text": "654321",
                }
            }
        )
        == "otp_routed"
    )
    assert deleted_ids == [3, 4]
    assert broker.consume_waiter_response(otp_w)["otp_code"] == "654321"
    assert backend.calls == []

    # 4. Active approval callback routing
    app_w = broker.create_waiter(
        "approval", 60, {"request_id": "req999", "message_id": 77}
    )
    assert (
        bridge.handle_update(
            {
                "callback_query": {
                    "id": "cb-1",
                    "from": {"id": ALLOWED_CHAT_ID},
                    "message": {"chat": {"id": ALLOWED_CHAT_ID}},
                    "data": "approve:req999",
                }
            }
        )
        == "approval_resolved"
    )
    assert answered_callbacks == [("cb-1", "승인되었습니다.")]
    assert cleared_keyboards == [77]
    assert broker.consume_waiter_response(app_w)["approved"] is True

    # 5. Enqueue real prompts -> worker runs backend, preserves conversation_id, edits progress
    bridge.start_worker()
    try:
        assert (
            bridge.handle_update(
                {
                    "message": {
                        "message_id": 5,
                        "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                        "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                        "text": "오늘 팀원 업무 알려줘",
                    }
                }
            )
            == "enqueued"
        )
        bridge._task_queue.join()
        assert backend.calls[0]["conversation_id"] is None
        assert "첫 번째 응답입니다." in sent_messages
        assert any("처리 완료" in txt for _, txt in edited_messages)

        # Follow-up reuses conversation_id
        bridge.handle_update(
            {
                "message": {
                    "message_id": 6,
                    "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                    "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                    "text": "그 중 내 업무만 요약해줘",
                }
            }
        )
        bridge._task_queue.join()
        assert backend.calls[1]["conversation_id"] == "conv-xyz-123"
        assert "두 번째 이어진 응답입니다." in sent_messages

        # /new resets conversation_id
        assert (
            bridge.handle_update(
                {
                    "message": {
                        "message_id": 7,
                        "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                        "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                        "text": "/new",
                    }
                }
            )
            == "command_new"
        )
        assert bridge._conversation_id is None
    finally:
        bridge.stop_worker(wait=True)
