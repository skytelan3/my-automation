"""Unit tests for shared Telegram two-way communication service."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest
import requests

from src.core.telegram import (
    OtpResult,
    TelegramApiError,
    TelegramService,
    discover_chat_ids,
    mask_otp,
)
from src.core.vault import TelegramConfig

SECRET_TOKEN = "123456:SUPER_SECRET_BOT_TOKEN_DO_NOT_LEAK"
ALLOWED_CHAT_ID = 987654321
INTRUDER_CHAT_ID = 111222333


@dataclass
class _FakeHttpResponse:
    status_code: int
    payload: Any
    text: str = ""

    def json(self) -> Any:
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class _FakeSession:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any], float | None]] = []

    def post(self, url: str, json: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, dict(json or {}), timeout))
        return self._handler(method, dict(json or {}), timeout, len(self.calls))


class _FakeClock:
    def __init__(self, step: float = 1.0) -> None:
        self.now = 0.0
        self._step = step

    def __call__(self) -> float:
        current = self.now
        self.now += self._step
        return current


def _make_config() -> TelegramConfig:
    return TelegramConfig(bot_token=SECRET_TOKEN, allowed_chat_id=ALLOWED_CHAT_ID)


def test_send_message_success_and_token_redaction() -> None:
    def ok_handler(method: str, payload: dict[str, Any], timeout: float | None, idx: int) -> _FakeHttpResponse:
        assert method == "sendMessage"
        assert payload == {"chat_id": ALLOWED_CHAT_ID, "text": "작업 완료"}
        return _FakeHttpResponse(200, {"ok": True, "result": {"message_id": 42}})

    svc = TelegramService(_make_config(), session=_FakeSession(ok_handler))
    res = svc.send_message("작업 완료")
    assert res.ok is True
    assert res.chat_id == ALLOWED_CHAT_ID
    assert res.message_id == 42

    def network_err_handler(*_: Any) -> Any:
        raise requests.ConnectionError(
            f"HTTPSConnectionPool failed for https://api.telegram.org/bot{SECRET_TOKEN}/sendMessage"
        )

    svc_net_err = TelegramService(_make_config(), session=_FakeSession(network_err_handler))
    with pytest.raises(TelegramApiError) as exc_info:
        svc_net_err.send_message("hello")
    assert SECRET_TOKEN not in str(exc_info.value)
    assert "***" in str(exc_info.value)

    def api_err_handler(*_: Any) -> _FakeHttpResponse:
        return _FakeHttpResponse(
            401,
            {"ok": False, "error_code": 401, "description": f"Unauthorized {SECRET_TOKEN}"},
        )

    svc_api_err = TelegramService(_make_config(), session=_FakeSession(api_err_handler))
    with pytest.raises(TelegramApiError) as api_exc_info:
        svc_api_err.send_message("hello")
    assert SECRET_TOKEN not in str(api_exc_info.value)


def test_ask_otp_flushes_stale_ignores_intruder_and_masks_otp() -> None:
    get_updates_round = 0
    sent_texts: list[str] = []
    deleted_message_ids: list[int] = []

    def handler(method: str, payload: dict[str, Any], timeout: float | None, idx: int) -> _FakeHttpResponse:
        nonlocal get_updates_round
        if method == "sendMessage":
            sent_texts.append(payload["text"])
            return _FakeHttpResponse(200, {"ok": True, "result": {"message_id": 100 + len(sent_texts)}})
        if method == "deleteMessage":
            assert payload["chat_id"] == ALLOWED_CHAT_ID
            deleted_message_ids.append(payload["message_id"])
            return _FakeHttpResponse(200, {"ok": True, "result": True})
        if method == "getUpdates":
            get_updates_round += 1
            if get_updates_round == 1:
                # Initial flush finds an old stale update_id=50
                return _FakeHttpResponse(
                    200,
                    {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 50,
                                "message": {
                                    "message_id": 500,
                                    "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                                    "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                                    "text": "999999",
                                },
                            }
                        ],
                    },
                )
            if get_updates_round == 2:
                # Flush ack
                assert payload["offset"] == 51
                return _FakeHttpResponse(200, {"ok": True, "result": []})
            if get_updates_round == 3:
                # Poll 1: intruder + bot message + malformed input from allowed user
                assert payload["offset"] == 51
                return _FakeHttpResponse(
                    200,
                    {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 51,
                                "message": {
                                    "message_id": 501,
                                    "chat": {"id": INTRUDER_CHAT_ID, "type": "private"},
                                    "from": {"id": INTRUDER_CHAT_ID, "is_bot": False},
                                    "text": "000000",
                                },
                            },
                            {
                                "update_id": 52,
                                "message": {
                                    "message_id": 502,
                                    "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                                    "from": {"id": ALLOWED_CHAT_ID, "is_bot": True},
                                    "text": "111111",
                                },
                            },
                            {
                                "update_id": 53,
                                "message": {
                                    "message_id": 503,
                                    "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                                    "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                                    "text": "abc",
                                },
                            },
                        ],
                    },
                )
            if get_updates_round == 4:
                # Poll 2: valid 6-digit OTP with space separator
                assert payload["offset"] == 54
                return _FakeHttpResponse(
                    200,
                    {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 54,
                                "message": {
                                    "message_id": 504,
                                    "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                                    "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                                    "text": "482 910",
                                },
                            }
                        ],
                    },
                )
            return _FakeHttpResponse(200, {"ok": True, "result": []})
        raise AssertionError(f"Unexpected method: {method}")

    svc = TelegramService(_make_config(), session=_FakeSession(handler), clock=_FakeClock(step=1.0))
    res = svc.ask_otp(prompt="OTP 입력", timeout_seconds=30, digits=6)

    assert res.ok is True
    assert res.otp_code == "482910"
    assert res.message_id == 101
    assert res.user_message_deleted is True
    assert deleted_message_ids == [503, 504]
    assert "482910" not in repr(res)
    assert "482910" not in json.dumps(res.to_safe_dict())
    assert res.to_safe_dict()["otp_masked"] == "48****"
    assert res.to_safe_dict()["otp_length"] == 6
    assert res.to_safe_dict()["user_message_deleted"] is True
    assert mask_otp("482910") == "48****"
    assert mask_otp("12") == "***"
    assert sent_texts[0] == "OTP 입력"
    assert any("6자리 숫자 OTP" in t for t in sent_texts[1:])
    assert any("입력 메시지를 삭제했습니다" in t for t in sent_texts)


def test_ask_otp_delete_user_message_opt_out_and_failure_resilience() -> None:
    def _make_handler(delete_fails: bool) -> tuple[Any, list[int]]:
        deleted_ids: list[int] = []

        def handler(method: str, payload: dict[str, Any], timeout: float | None, idx: int) -> _FakeHttpResponse:
            if method == "sendMessage":
                return _FakeHttpResponse(200, {"ok": True, "result": {"message_id": 300}})
            if method == "deleteMessage":
                deleted_ids.append(payload["message_id"])
                if delete_fails:
                    return _FakeHttpResponse(
                        400,
                        {"ok": False, "error_code": 400, "description": "Bad Request: message can't be deleted"},
                    )
                return _FakeHttpResponse(200, {"ok": True, "result": True})
            if method == "getUpdates":
                if payload.get("timeout", 0) > 0:
                    return _FakeHttpResponse(
                        200,
                        {
                            "ok": True,
                            "result": [
                                {
                                    "update_id": 10,
                                    "message": {
                                        "message_id": 777,
                                        "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                                        "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                                        "text": "654321",
                                    },
                                }
                            ],
                        },
                    )
                return _FakeHttpResponse(200, {"ok": True, "result": []})
            raise AssertionError(method)

        return handler, deleted_ids

    opt_out_handler, opt_out_deleted = _make_handler(delete_fails=False)
    svc_opt_out = TelegramService(_make_config(), session=_FakeSession(opt_out_handler), clock=_FakeClock())
    res_opt_out = svc_opt_out.ask_otp(timeout_seconds=10, delete_user_message=False)
    assert res_opt_out.ok is True
    assert res_opt_out.otp_code == "654321"
    assert res_opt_out.user_message_deleted is False
    assert opt_out_deleted == []

    fail_handler, fail_deleted = _make_handler(delete_fails=True)
    svc_fail = TelegramService(_make_config(), session=_FakeSession(fail_handler), clock=_FakeClock())
    res_fail = svc_fail.ask_otp(timeout_seconds=10, delete_user_message=True)
    assert res_fail.ok is True
    assert res_fail.otp_code == "654321"
    assert res_fail.user_message_deleted is False
    assert fail_deleted == [777]


def test_ask_otp_cancel_and_timeout() -> None:
    def cancel_handler(method: str, payload: dict[str, Any], timeout: float | None, idx: int) -> _FakeHttpResponse:
        if method == "sendMessage":
            return _FakeHttpResponse(200, {"ok": True, "result": {"message_id": 10}})
        if method == "getUpdates":
            if payload.get("timeout", 0) > 0:
                return _FakeHttpResponse(
                    200,
                    {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 1,
                                "message": {
                                    "chat": {"id": ALLOWED_CHAT_ID, "type": "private"},
                                    "from": {"id": ALLOWED_CHAT_ID, "is_bot": False},
                                    "text": "/cancel",
                                },
                            }
                        ],
                    },
                )
            return _FakeHttpResponse(200, {"ok": True, "result": []})
        raise AssertionError(method)

    svc_cancel = TelegramService(_make_config(), session=_FakeSession(cancel_handler), clock=_FakeClock())
    res_cancel = svc_cancel.ask_otp(timeout_seconds=10)
    assert res_cancel.ok is False
    assert res_cancel.cancelled is True
    assert res_cancel.otp_code is None

    def timeout_handler(method: str, payload: dict[str, Any], timeout: float | None, idx: int) -> _FakeHttpResponse:
        if method == "sendMessage":
            return _FakeHttpResponse(200, {"ok": True, "result": {"message_id": 20}})
        return _FakeHttpResponse(200, {"ok": True, "result": []})

    svc_timeout = TelegramService(
        _make_config(),
        session=_FakeSession(timeout_handler),
        clock=_FakeClock(step=3.0),
    )
    res_timeout = svc_timeout.ask_otp(timeout_seconds=5)
    assert res_timeout.ok is False
    assert res_timeout.timed_out is True
    assert isinstance(res_timeout, OtpResult)


def test_request_approval_approve_reject_and_security_checks() -> None:
    answered_callbacks: list[dict[str, Any]] = []
    cleared_messages: list[int] = []

    def approve_handler(method: str, payload: dict[str, Any], timeout: float | None, idx: int) -> _FakeHttpResponse:
        if method == "sendMessage":
            kb = payload["reply_markup"]["inline_keyboard"][0]
            assert kb[0]["callback_data"] == "approve:req123"
            assert kb[1]["callback_data"] == "reject:req123"
            return _FakeHttpResponse(200, {"ok": True, "result": {"message_id": 77}})
        if method == "getUpdates":
            if payload.get("timeout", 0) > 0:
                return _FakeHttpResponse(
                    200,
                    {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 10,
                                "callback_query": {
                                    "id": "cb-intruder",
                                    "from": {"id": INTRUDER_CHAT_ID},
                                    "message": {"chat": {"id": ALLOWED_CHAT_ID}},
                                    "data": "approve:req123",
                                },
                            },
                            {
                                "update_id": 11,
                                "callback_query": {
                                    "id": "cb-stale",
                                    "from": {"id": ALLOWED_CHAT_ID},
                                    "message": {"chat": {"id": ALLOWED_CHAT_ID}},
                                    "data": "approve:old999",
                                },
                            },
                            {
                                "update_id": 12,
                                "callback_query": {
                                    "id": "cb-valid",
                                    "from": {"id": ALLOWED_CHAT_ID},
                                    "message": {"chat": {"id": ALLOWED_CHAT_ID}},
                                    "data": "approve:req123",
                                },
                            },
                        ],
                    },
                )
            return _FakeHttpResponse(200, {"ok": True, "result": []})
        if method == "answerCallbackQuery":
            answered_callbacks.append(payload)
            return _FakeHttpResponse(200, {"ok": True, "result": True})
        if method == "editMessageReplyMarkup":
            cleared_messages.append(payload["message_id"])
            return _FakeHttpResponse(200, {"ok": True, "result": True})
        raise AssertionError(method)

    svc = TelegramService(
        _make_config(),
        session=_FakeSession(approve_handler),
        clock=_FakeClock(),
        request_id_factory=lambda: "req123",
    )
    res = svc.request_approval("업무 이력 3건 저장할까요?", timeout_seconds=30)
    assert res.ok is True
    assert res.approved is True
    assert res.decision == "approved"
    assert res.request_id == "req123"
    assert cleared_messages == [77]
    assert [c["callback_query_id"] for c in answered_callbacks] == ["cb-stale", "cb-valid"]
    assert answered_callbacks[0]["text"] == "이미 만료된 요청입니다."
    assert answered_callbacks[1]["text"] == "승인되었습니다."

    def reject_handler(method: str, payload: dict[str, Any], timeout: float | None, idx: int) -> _FakeHttpResponse:
        if method == "sendMessage":
            return _FakeHttpResponse(200, {"ok": True, "result": {"message_id": 88}})
        if method == "getUpdates" and payload.get("timeout", 0) > 0:
            return _FakeHttpResponse(
                200,
                {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 20,
                            "callback_query": {
                                "id": "cb-reject",
                                "from": {"id": ALLOWED_CHAT_ID},
                                "message": {"chat": {"id": ALLOWED_CHAT_ID}},
                                "data": "reject:req456",
                            },
                        }
                    ],
                },
            )
        if method in {"getUpdates", "answerCallbackQuery", "editMessageReplyMarkup"}:
            return _FakeHttpResponse(200, {"ok": True, "result": [] if method == "getUpdates" else True})
        raise AssertionError(method)

    svc_reject = TelegramService(
        _make_config(),
        session=_FakeSession(reject_handler),
        clock=_FakeClock(),
        request_id_factory=lambda: "req456",
    )
    res_reject = svc_reject.request_approval("저장할까요?", timeout_seconds=30)
    assert res_reject.ok is True
    assert res_reject.approved is False
    assert res_reject.decision == "rejected"


def test_request_approval_timeout_clears_keyboard() -> None:
    cleared: list[int] = []

    def timeout_handler(method: str, payload: dict[str, Any], timeout: float | None, idx: int) -> _FakeHttpResponse:
        if method == "sendMessage":
            return _FakeHttpResponse(200, {"ok": True, "result": {"message_id": 55}})
        if method == "editMessageReplyMarkup":
            cleared.append(payload["message_id"])
            return _FakeHttpResponse(200, {"ok": True, "result": True})
        return _FakeHttpResponse(200, {"ok": True, "result": []})

    svc = TelegramService(
        _make_config(),
        session=_FakeSession(timeout_handler),
        clock=_FakeClock(step=4.0),
        request_id_factory=lambda: "req789",
    )
    res = svc.request_approval("승인 요청", timeout_seconds=5)
    assert res.ok is False
    assert res.approved is False
    assert res.decision == "timeout"
    assert res.timed_out is True
    assert cleared == [55]


def test_discover_chat_ids_deduplicates_and_redacts_token() -> None:
    def handler(method: str, payload: dict[str, Any], timeout: float | None, idx: int) -> _FakeHttpResponse:
        if method == "getMe":
            return _FakeHttpResponse(
                200,
                {"ok": True, "result": {"username": "my_auto_bot", "first_name": "MyAuto"}},
            )
        if method == "getUpdates":
            return _FakeHttpResponse(
                200,
                {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 1,
                            "message": {
                                "chat": {
                                    "id": ALLOWED_CHAT_ID,
                                    "type": "private",
                                    "username": "skytelan3",
                                    "first_name": "Sky",
                                }
                            },
                        },
                        {
                            "update_id": 2,
                            "callback_query": {
                                "message": {
                                    "chat": {
                                        "id": ALLOWED_CHAT_ID,
                                        "type": "private",
                                        "username": "skytelan3",
                                        "first_name": "Sky",
                                    }
                                }
                            },
                        },
                    ],
                },
            )
        raise AssertionError(method)

    info = discover_chat_ids(SECRET_TOKEN, session=_FakeSession(handler))
    assert info == {
        "bot_username": "my_auto_bot",
        "bot_first_name": "MyAuto",
        "chats": [
            {
                "chat_id": ALLOWED_CHAT_ID,
                "type": "private",
                "username": "skytelan3",
                "first_name": "Sky",
            }
        ],
    }
    assert SECRET_TOKEN not in json.dumps(info)
