"""Unit tests for SlackConfig, SlackChannelAdapter (Socket Mode/Modal/Block Kit), and Gateway integration."""

from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Any

import pytest

from src.core.broker import InteractionBroker
from src.core.channels.base import IncomingOtpSubmission
from src.core.channels.slack import (
    OTP_INPUT_ACTION_ID,
    OTP_INPUT_BLOCK_ID,
    OTP_MODAL_CALLBACK_ID,
    SlackApiError,
    SlackChannelAdapter,
    build_approval_blocks,
    split_slack_text,
)
from src.core.config import AppConfig
from src.core.gateway import AutomationGateway, BridgeTaskResult
from src.core.identity import ROLE_MASTER, ROLE_USER, RequestContext, UserProfile, UserRegistry
from src.core.vault import GcpVaultService, SlackConfig

SECRET_BOT_TOKEN = "xoxb-secret-bot-token-do-not-leak"
SECRET_APP_TOKEN = "xapp-secret-app-token-do-not-leak"


def _make_cfg(tmp_path: Path) -> AppConfig:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cred_path = tmp_path / "gcp-sa-key.json"
    if not cred_path.exists():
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


class _FakeWebClient:
    def __init__(self, fail_on_method: str | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_on_method = fail_on_method
        self._msg_seq = 0
        self.dm_map = {"U_MASTER": "D_MASTER", "U_USER": "D_USER"}

    def _record(self, method: str, kwargs: dict[str, Any]) -> None:
        self.calls.append((method, kwargs))
        if self.fail_on_method == method:
            raise RuntimeError(f"Simulated error with {SECRET_BOT_TOKEN} and {SECRET_APP_TOKEN}")

    def auth_test(self) -> dict[str, Any]:
        self._record("auth_test", {})
        return {"ok": True, "user_id": "U_BOT", "team": "WatchTek", "user": "my-automation"}

    def conversations_open(self, **kwargs: Any) -> dict[str, Any]:
        self._record("conversations_open", kwargs)
        uid = kwargs["users"]
        return {"ok": True, "channel": {"id": self.dm_map.get(uid, f"D_{uid}")}}

    def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        self._record("chat_postMessage", kwargs)
        self._msg_seq += 1
        return {"ok": True, "ts": f"1700000000.{self._msg_seq:04d}"}

    def chat_update(self, **kwargs: Any) -> dict[str, Any]:
        self._record("chat_update", kwargs)
        return {"ok": True, "ts": kwargs.get("ts")}

    def chat_delete(self, **kwargs: Any) -> dict[str, Any]:
        self._record("chat_delete", kwargs)
        return {"ok": True}

    def views_open(self, **kwargs: Any) -> dict[str, Any]:
        self._record("views_open", kwargs)
        return {"ok": True}


class _FakeSocketClient:
    def __init__(self) -> None:
        self.socket_mode_request_listeners: list[Any] = []
        self.connected = False
        self.closed = False
        self.acks: list[Any] = []

    def connect(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.closed = True
        self.connected = False

    def send_socket_mode_response(self, resp: Any) -> None:
        self.acks.append(resp)


class _FakeSecretClient:
    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping

    def access_secret_version(self, request: dict[str, str]) -> Any:
        class _Payload:
            def __init__(self, raw: str) -> None:
                self.data = raw.encode("utf-8")

        class _Resp:
            def __init__(self, raw: str) -> None:
                self.payload = _Payload(raw)

        return _Resp(self._mapping[request["name"]])


def test_slack_vault_config_and_redaction(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    sc = SlackConfig(
        bot_token=SECRET_BOT_TOKEN,
        app_token=SECRET_APP_TOKEN,
        master_user_id="U_MASTER",
    )
    assert SECRET_BOT_TOKEN not in repr(sc)
    assert SECRET_APP_TOKEN not in repr(sc)
    assert "U_MASTER" in repr(sc)

    vault = GcpVaultService(
        cfg,
        client=_FakeSecretClient(
            {
                "projects/test-project/secrets/slack-bot-config/versions/latest": json.dumps(
                    {
                        "bot_token": SECRET_BOT_TOKEN,
                        "app_token": SECRET_APP_TOKEN,
                        "master_user_id": "U_MASTER",
                    }
                )
            }
        ),
    )
    loaded = vault.get_slack_config()
    assert loaded.bot_token == SECRET_BOT_TOKEN
    assert loaded.app_token == SECRET_APP_TOKEN
    assert loaded.master_user_id == "U_MASTER"

    health = vault.health_check(secret_names=["slack-bot-config"])
    serialized = json.dumps(health.to_dict(), ensure_ascii=False)
    assert health.ok is True
    assert health.secrets["slack-bot-config"] == {
        "ready": True,
        "type": "slack",
        "has_master_user_id": True,
        "master_user_id": "U_MASTER",
    }
    assert SECRET_BOT_TOKEN not in serialized
    assert SECRET_APP_TOKEN not in serialized

    swapped_vault = GcpVaultService(
        cfg,
        client=_FakeSecretClient(
            {
                "projects/test-project/secrets/slack-bot-config/versions/latest": json.dumps(
                    {
                        "bot_token": SECRET_APP_TOKEN,
                        "app_token": SECRET_BOT_TOKEN,
                    }
                )
            }
        ),
    )
    with pytest.raises(ValueError, match="서로 바뀌어 있습니다"):
        swapped_vault.get_slack_config()


def test_slack_chunking_blocks_and_token_redaction(tmp_path: Path) -> None:
    long_summary = "\n".join(f"라인 {i}: " + ("가" * 80) for i in range(60))
    chunks = split_slack_text(long_summary, max_len=1000)
    assert len(chunks) >= 4
    assert all(len(c) <= 1000 for c in chunks)

    blocks = build_approval_blocks(long_summary, "req-1")
    section_blocks = [b for b in blocks if b["type"] == "section"]
    assert len(section_blocks) >= 2
    assert all(len(b["text"]["text"]) <= 2900 for b in section_blocks)
    assert blocks[-1]["type"] == "actions"

    adapter = SlackChannelAdapter(
        SlackConfig(SECRET_BOT_TOKEN, SECRET_APP_TOKEN, master_user_id="U_MASTER"),
        web_client=_FakeWebClient(),
    )
    adapter.clear_approval_buttons(
        "D_MASTER",
        "1700.99",
        preserved_text=long_summary + "\n\n— ✅ 승인됨",
    )
    upd_method, upd_kwargs = adapter._web.calls[-1]
    assert upd_method == "chat_update"
    assert upd_kwargs["ts"] == "1700.99"
    assert all(b["type"] == "section" for b in upd_kwargs["blocks"])
    assert len(upd_kwargs["blocks"]) >= 2
    assert "라인 59:" in upd_kwargs["blocks"][-1]["text"]["text"]

    web_err = _FakeWebClient(fail_on_method="chat_postMessage")
    adapter = SlackChannelAdapter(
        SlackConfig(SECRET_BOT_TOKEN, SECRET_APP_TOKEN, master_user_id="U_MASTER"),
        web_client=web_err,
    )
    with pytest.raises(SlackApiError) as exc_info:
        adapter.send_message("hello")
    assert SECRET_BOT_TOKEN not in str(exc_info.value)
    assert SECRET_APP_TOKEN not in str(exc_info.value)
    assert "***" in str(exc_info.value)


def test_slack_adapter_dm_cache_modal_otp_and_broker_waiters(tmp_path: Path) -> None:
    broker_dir = tmp_path / "broker"
    broker = InteractionBroker(broker_dir)
    broker.write_heartbeat(channel="slack", pid=123)

    web = _FakeWebClient()
    sock = _FakeSocketClient()
    adapter = SlackChannelAdapter(
        SlackConfig(SECRET_BOT_TOKEN, SECRET_APP_TOKEN, master_user_id="U_MASTER"),
        web_client=web,
        socket_client_factory=lambda *_args: sock,
        broker_dir=broker_dir,
        request_id_factory=lambda: "req-slk-1",
    )

    # U_MASTER opens DM once and caches D_MASTER
    r1 = adapter.send_message("첫 메시지", target_id="U_MASTER")
    r2 = adapter.send_message("둘째 메시지", target_id="U_MASTER")
    assert r1.target_id == "D_MASTER"
    assert r2.target_id == "D_MASTER"
    assert sum(1 for m, _ in web.calls if m == "conversations_open") == 1

    # Ignore bot echoes / non-IM events
    adapter._bot_user_id = "U_BOT"
    adapter.handle_socket_request(
        "events_api",
        {"event": {"type": "message", "user": "U_BOT", "channel": "D_MASTER", "channel_type": "im", "text": "echo"}},
    )
    adapter.handle_socket_request(
        "events_api",
        {"event": {"type": "message", "user": "U_MASTER", "channel": "C_TEAM", "channel_type": "channel", "text": "hi"}},
    )
    assert adapter.poll_events(timeout_seconds=0.1) == []

    # Broker-backed OTP request + modal open + validation error + valid submission
    waiter_holder: list[str] = []

    def _simulate_otp_on_sleep(_sec: float) -> None:
        active = broker.list_active_waiters("otp", channel="slack")
        if not active:
            return
        w_id = active[0]["waiter_id"]
        waiter_holder.append(w_id)

        # User clicks OTP modal button -> triggers views_open synchronously
        ack1 = adapter.handle_socket_request(
            "interactive",
            {
                "type": "block_actions",
                "trigger_id": "trig-1",
                "user": {"id": "U_MASTER"},
                "channel": {"id": "D_MASTER"},
                "message": {"ts": "1700.1"},
                "actions": [{"value": f"otp_open:{w_id}"}],
            },
        )
        assert ack1 is None
        views_open_calls = [k for m, k in web.calls if m == "views_open"]
        assert len(views_open_calls) == 1
        modal_view = views_open_calls[0]["view"]
        meta_json = modal_view["private_metadata"]

        # Malformed OTP returns inline modal validation error
        err_ack = adapter.handle_socket_request(
            "interactive",
            {
                "type": "view_submission",
                "user": {"id": "U_MASTER"},
                "view": {
                    "callback_id": OTP_MODAL_CALLBACK_ID,
                    "private_metadata": meta_json,
                    "state": {
                        "values": {
                            OTP_INPUT_BLOCK_ID: {OTP_INPUT_ACTION_ID: {"value": "12"}}
                        }
                    },
                },
            },
        )
        assert err_ack["response_action"] == "errors"

        # Valid OTP enqueues IncomingOtpSubmission and closes modal
        ok_ack = adapter.handle_socket_request(
            "interactive",
            {
                "type": "view_submission",
                "user": {"id": "U_MASTER"},
                "view": {
                    "callback_id": OTP_MODAL_CALLBACK_ID,
                    "private_metadata": meta_json,
                    "state": {
                        "values": {
                            OTP_INPUT_BLOCK_ID: {OTP_INPUT_ACTION_ID: {"value": "654321"}}
                        }
                    },
                },
            },
        )
        assert ok_ack is None
        events = adapter.poll_events(timeout_seconds=0.1)
        assert len(events) == 1
        ev = events[0]
        assert isinstance(ev, IncomingOtpSubmission)
        assert "654321" not in repr(ev)
        broker.resolve_waiter(
            w_id,
            {"ok": True, "otp_code": ev.otp_code, "user_message_deleted": True},
        )

    adapter._sleep_fn = _simulate_otp_on_sleep
    otp_res = adapter.ask_otp(prompt="OTP 입력", timeout_seconds=10, target_id="U_MASTER", user_id="master")
    assert otp_res.ok is True
    assert otp_res.otp_code == "654321"
    assert otp_res.user_message_deleted is True
    assert not sock.connected  # Never spawned a duplicate Socket Mode client while broker active


def test_gateway_with_slack_multiuser_routing_and_modal_otp(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="jeon",
            display_name="전하늘",
            role=ROLE_MASTER,
            channels={"slack": "U_MASTER"},
            default_channel="slack",
        )
    )
    reg.upsert_user(
        UserProfile(
            user_id="kim",
            display_name="김영희",
            role=ROLE_USER,
            channels={"slack": "U_USER"},
            default_channel="slack",
        )
    )

    web = _FakeWebClient()
    sock = _FakeSocketClient()
    broker = InteractionBroker(cfg.app_state_dir("interaction_broker"))
    adapter = SlackChannelAdapter(
        SlackConfig(SECRET_BOT_TOKEN, SECRET_APP_TOKEN, master_user_id="U_MASTER"),
        web_client=web,
        socket_client_factory=lambda *_args: sock,
        broker_dir=broker.broker_dir,
    )

    class _Backend:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def run_task(
            self,
            prompt: str,
            conversation_id: str | None = None,
            on_progress: Any = None,
            cancel_event: Any = None,
            context: Any = None,
        ) -> BridgeTaskResult:
            self.calls.append({"user_id": context.user_id, "prompt": prompt})
            return BridgeTaskResult(
                ok=True,
                response=f"완료({context.user_id}): {prompt}",
                conversation_id=f"conv-{context.user_id}",
                duration_seconds=0.1,
            )

    backend = _Backend()
    gw = AutomationGateway(
        cfg=cfg,
        adapters={"slack": adapter},
        backend=backend,
        registry=reg,
        broker=broker,
        progress_interval_seconds=0.0,
    )

    # 1. Slack U_USER != D_USER must authenticate as user 'kim' (not rejected as stranger!)
    # Check both '!동기화' (Korean alias) and '!help'/'!도움'/'!상태' without Slack '/' collisions
    for cmd_text, expected in [
        ("!동기화", "command_forbidden"),
        ("!도움", "command_help"),
        ("!상태", "command_status"),
    ]:
        adapter.handle_socket_request(
            "events_api",
            {
                "event": {
                    "type": "message",
                    "user": "U_USER",
                    "channel": "D_USER",
                    "channel_type": "im",
                    "text": cmd_text,
                    "ts": "1700.10",
                }
            },
        )
        ev_cmd = adapter.poll_events(timeout_seconds=0.1)[0]
        assert gw.handle_event(ev_cmd) == expected

    # Verify Slack help text uses '!status' and hides '!sync' from non-master
    help_messages = [
        k.get("text", "")
        for m, k in web.calls
        if m == "chat_postMessage" and "!도움" in k.get("text", "")
    ]
    assert help_messages
    assert "!status" in help_messages[-1]
    assert "!sync" not in help_messages[-1]

    # 2. User sends real prompt -> queued and processed under user_id='kim'
    adapter.handle_socket_request(
        "events_api",
        {
            "event": {
                "type": "message",
                "user": "U_USER",
                "channel": "D_USER",
                "channel_type": "im",
                "text": "오늘 팀 업무 요약해줘",
                "ts": "1700.11",
            }
        },
    )
    gw.start_worker()
    try:
        ev_msg = adapter.poll_events(timeout_seconds=0.1)[0]
        assert gw.handle_event(ev_msg) == "enqueued"
        gw._get_or_create_worker_state("kim").task_queue.join()
        assert backend.calls == [{"user_id": "kim", "prompt": "오늘 팀 업무 요약해줘"}]
        assert gw.get_conversation_id("kim", "slack") == "conv-kim"

        # Verify '!새대화' clears conversation_id in Slack
        adapter.handle_socket_request(
            "events_api",
            {
                "event": {
                    "type": "message",
                    "user": "U_USER",
                    "channel": "D_USER",
                    "channel_type": "im",
                    "text": "!새대화",
                    "ts": "1700.12",
                }
            },
        )
        ev_new = adapter.poll_events(timeout_seconds=0.1)[0]
        assert gw.handle_event(ev_new) == "command_new"
        assert gw.get_conversation_id("kim", "slack") is None
    finally:
        gw.stop_worker(wait=True)

    # 3. Approval callback scoped to 'kim' (U_USER / D_USER)
    app_w = broker.create_waiter(
        "approval",
        timeout_seconds=60,
        channel="slack",
        user_id="kim",
        target_id="D_USER",
        metadata={"request_id": "req-kim-1", "message_id": "1700.20"},
    )
    adapter.handle_socket_request(
        "interactive",
        {
            "type": "block_actions",
            "trigger_id": "trig-app",
            "user": {"id": "U_USER"},
            "channel": {"id": "D_USER"},
            "message": {"ts": "1700.20"},
            "actions": [{"value": "approve:req-kim-1"}],
        },
    )
    ev_cb = adapter.poll_events(timeout_seconds=0.1)[0]
    assert gw.handle_event(ev_cb) == "approval_resolved"
    assert broker.consume_waiter_response(app_w)["approved"] is True

    # 4. Master modal OTP submission resolves OTP waiter and edits prompt message
    otp_w = broker.create_waiter(
        "otp",
        timeout_seconds=60,
        channel="slack",
        user_id="jeon",
        target_id="D_MASTER",
        metadata={"digits": 6},
    )
    adapter.handle_socket_request(
        "interactive",
        {
            "type": "view_submission",
            "user": {"id": "U_MASTER"},
            "view": {
                "callback_id": OTP_MODAL_CALLBACK_ID,
                "private_metadata": json.dumps(
                    {
                        "waiter_id": otp_w,
                        "channel_id": "D_MASTER",
                        "message_ts": "1700.30",
                        "digits": 6,
                    }
                ),
                "state": {
                    "values": {
                        OTP_INPUT_BLOCK_ID: {OTP_INPUT_ACTION_ID: {"value": "123456"}}
                    }
                },
            },
        },
    )
    ev_otp = adapter.poll_events(timeout_seconds=0.1)[0]
    assert gw.handle_event(ev_otp) == "otp_routed"
    otp_resp = broker.consume_waiter_response(otp_w)
    assert otp_resp["ok"] is True
    assert otp_resp["otp_code"] == "123456"
    assert any(
        m == "chat_update" and k.get("ts") == "1700.30" and "모달로 안전하게 입력" in k.get("text", "")
        for m, k in web.calls
    )


def test_slack_approval_with_extra_requirements_modal_and_delegated_master_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src import mcp_server
    from src.core.channels.slack import (
        APPROVAL_NOTE_ACTION_ID,
        APPROVAL_NOTE_BLOCK_ID,
        APPROVAL_NOTE_MODAL_CALLBACK_ID,
        build_approval_blocks,
    )
    from src.core.gateway import AgyCliBackend, NON_MASTER_DENY_PERMISSIONS

    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="jeon",
            display_name="전하늘 과장",
            role=ROLE_MASTER,
            channels={"slack": "U_MASTER"},
            default_channel="slack",
        )
    )
    reg.upsert_user(
        UserProfile(
            user_id="kim",
            display_name="김영희 대리",
            role=ROLE_USER,
            channels={"slack": "U_USER"},
            default_channel="slack",
        )
    )

    # 1. Verify non-master CLI permissions deny file writes and shell commands, while master is unrestricted
    cli_backend = AgyCliBackend(tmp_path, agy_executable="agy", cfg=cfg)
    kim_ctx = RequestContext.from_profile(
        reg.get_user("kim"), channel="slack", reply_target="D_USER"
    )
    master_ctx = RequestContext.from_profile(
        reg.get_user("jeon"), channel="slack", reply_target="D_MASTER"
    )
    kim_cmd = cli_backend.build_command("기능 추가해줘", context=kim_ctx)
    kim_settings = json.loads(kim_cmd[kim_cmd.index("--settings") + 1])
    assert kim_settings["permissions"]["deny"] == list(NON_MASTER_DENY_PERMISSIONS)

    master_cmd = cli_backend.build_command("기능 추가해줘", context=master_ctx)
    master_settings = json.loads(master_cmd[master_cmd.index("--settings") + 1])
    assert "deny" not in master_settings["permissions"]

    # 2. Verify approval blocks include 3rd button when allow_note=True
    blocks = build_approval_blocks("코드 수정 요청", "req-chg-1", allow_note=True)
    action_vals = [el["value"] for el in blocks[-1]["elements"]]
    assert action_vals == [
        "approve:req-chg-1",
        "approve_note_open:req-chg-1",
        "reject:req-chg-1",
    ]

    # 3. Verify modal open + modal submission with extra requirements resolves waiter with note
    web = _FakeWebClient()
    sock = _FakeSocketClient()
    broker = InteractionBroker(cfg.app_state_dir("interaction_broker"))
    broker.write_heartbeat(channel="slack")
    adapter = SlackChannelAdapter(
        SlackConfig(SECRET_BOT_TOKEN, SECRET_APP_TOKEN, master_user_id="U_MASTER"),
        web_client=web,
        socket_client_factory=lambda *_args: sock,
        broker_dir=broker.broker_dir,
    )

    executed_tasks: list[dict[str, Any]] = []

    class _DelegatedBackend:
        def run_task(
            self,
            prompt: str,
            conversation_id: str | None = None,
            on_progress: Any = None,
            cancel_event: Any = None,
            context: Any = None,
            profile: Any = None,
        ) -> BridgeTaskResult:
            executed_tasks.append({"user_id": context.user_id, "role": context.role, "prompt": prompt})
            return BridgeTaskResult(
                ok=True,
                response="요청 기능 및 관리자 추가 요구사항 반영 완료",
                conversation_id="conv-master-chg",
                duration_seconds=0.2,
            )

    gw = AutomationGateway(
        cfg=cfg,
        adapters={"slack": adapter},
        backend=_DelegatedBackend(),
        registry=reg,
        broker=broker,
        progress_interval_seconds=0.0,
    )

    monkeypatch.setenv("MY_AUTOMATION_HOME", str(tmp_path))
    monkeypatch.setenv("MY_AUTOMATION_USER_ID", "kim")
    monkeypatch.setenv("MY_AUTOMATION_CHANNEL", "slack")
    monkeypatch.setenv("MY_AUTOMATION_REPLY_TARGET", "D_USER")

    from src.core.channels.router import ChannelRouter

    orig_router_init = ChannelRouter.__init__

    def _patched_router_init(self: Any, cfg_arg: Any = None, registry: Any = None, adapter_factories: Any = None) -> None:
        orig_router_init(
            self,
            cfg=cfg,
            registry=reg,
            adapter_factories={"slack": lambda _c: adapter},
        )

    monkeypatch.setattr(ChannelRouter, "__init__", _patched_router_init)

    sim_done = [False]

    def _simulate_master_modal_submit(_sec: float) -> None:
        if sim_done[0]:
            return
        waiters = broker.list_active_waiters("approval", channel="slack", user_id="jeon")
        if not waiters:
            return
        sim_done[0] = True
        req_id = waiters[0]["metadata"]["request_id"]
        msg_ts = waiters[0]["metadata"]["message_id"]
        # Master clicks [📝 요구사항 추가 후 승인]
        adapter.handle_socket_request(
            "interactive",
            {
                "type": "block_actions",
                "trigger_id": "trig-note-1",
                "user": {"id": "U_MASTER"},
                "channel": {"id": "D_MASTER"},
                "message": {"ts": msg_ts},
                "actions": [{"value": f"approve_note_open:{req_id}"}],
            },
        )
        assert any(m == "views_open" for m, _k in web.calls)
        # Master submits modal with extra instructions
        adapter.handle_socket_request(
            "interactive",
            {
                "type": "view_submission",
                "user": {"id": "U_MASTER"},
                "view": {
                    "callback_id": APPROVAL_NOTE_MODAL_CALLBACK_ID,
                    "private_metadata": json.dumps(
                        {
                            "request_id": req_id,
                            "channel_id": "D_MASTER",
                            "message_ts": msg_ts,
                        }
                    ),
                    "state": {
                        "values": {
                            APPROVAL_NOTE_BLOCK_ID: {
                                APPROVAL_NOTE_ACTION_ID: {
                                    "value": "일반 사용자는 본인 문서만 가능하도록 RBAC을 꼭 걸어줘."
                                }
                            }
                        }
                    },
                },
            },
        )
        for ev in adapter.poll_events(timeout_seconds=0.1):
            gw.handle_event(ev)

    adapter._sleep_fn = _simulate_master_modal_submit
    res = mcp_server.request_mcp_code_change(
        title="업무 이력 삭제 도구 추가",
        details="잘못 올린 일감을 삭제할 수 있는 도구를 추가해 주세요.",
        timeout_seconds=10,
    )
    assert res["ok"] is True
    assert res["approved"] is True
    assert res["decision"] == "approved_with_note"
    assert res["master_note"] == "일반 사용자는 본인 문서만 가능하도록 RBAC을 꼭 걸어줘."
    assert res["queued_for_master_execution"] is True

    # 4. Gateway consumes delegated request onto MASTER's privileged worker and notifies requester 'kim'
    gw.start_worker()
    try:
        assert gw.consume_delegated_requests() == 1
        gw._get_or_create_worker_state("jeon").task_queue.join()
    finally:
        gw.stop_worker(wait=True)

    assert len(executed_tasks) == 1
    assert executed_tasks[0]["user_id"] == "jeon"
    assert executed_tasks[0]["role"] == ROLE_MASTER
    assert "일반 사용자는 본인 문서만 가능하도록 RBAC을 꼭 걸어줘." in executed_tasks[0]["prompt"]
    assert any(
        m == "chat_postMessage"
        and k.get("channel") == "D_USER"
        and "관리자 승인 및 반영 완료" in k.get("text", "")
        for m, k in web.calls
    )
