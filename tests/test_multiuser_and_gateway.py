"""Unit tests for multi-user identity/RBAC, InteractionBroker, AutomationGateway, and DaouOffice isolation."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from src.apps.daouoffice.auth import DaouOfficeAuthService
from src.apps.daouoffice.catalog import (
    FIELD_CATEGORY,
    FIELD_STATUS,
    FIELD_WORK_DATE,
    FIELD_WORK_TYPE,
    build_catalog_from_api_payloads,
    save_catalog,
)
from src.apps.daouoffice.worklog import DaouOfficeWorklogService
from src.core.authz import PermissionDeniedError, require_master
from src.core.broker import InteractionBroker
from src.core.channels.base import (
    BoundChannel,
    IncomingCallback,
    IncomingMessage,
    SendResult,
)
from src.core.config import AppConfig
from src.core.gateway import (
    AgyCliBackend,
    AutomationGateway,
    BridgeTaskResult,
    NON_MASTER_DENY_PERMISSIONS,
    redact_sensitive_text,
)
from src.core.identity import (
    ROLE_MASTER,
    ROLE_USER,
    RequestContext,
    UserProfile,
    UserRegistry,
    build_default_master_profile,
)
from src.core.telegram import ApprovalResult, OtpResult
from src.core.vault import ServiceCredentials
import src.mcp_server as mcp_server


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


class _MemoryAdapter:
    """In-memory bidirectional ChannelAdapter fake supporting multiple targets."""

    channel_name = "telegram"

    def __init__(self) -> None:
        self.sent: list[tuple[str | None, str]] = []
        self.edited: list[tuple[str | None, str | None, str]] = []
        self.deleted: list[tuple[str | None, str | None]] = []
        self.callbacks: list[tuple[str, str]] = []
        self.cleared_buttons: list[tuple[str | None, str | None]] = []
        self.otp_prompts: list[tuple[str | None, str, str]] = []
        self.otp_responses: list[OtpResult] = []
        self.approval_prompts: list[tuple[str | None, str, str]] = []
        self.approval_responses: list[ApprovalResult] = []
        self._msg_seq = 0

    def send_message(self, text: str, target_id: str | None = None) -> SendResult:
        self._msg_seq += 1
        self.sent.append((target_id, text))
        return SendResult(
            ok=True,
            channel=self.channel_name,
            target_id=str(target_id or ""),
            message_id=str(self._msg_seq),
        )

    def send_long_message(
        self, text: str, target_id: str | None = None
    ) -> list[SendResult]:
        return [self.send_message(text, target_id=target_id)]

    def edit_message(
        self, target_id: str | None, message_id: str | None, text: str
    ) -> bool:
        self.edited.append((target_id, message_id, text))
        return True

    def delete_message(self, target_id: str | None, message_id: str | None) -> bool:
        self.deleted.append((target_id, message_id))
        return True

    def ask_otp(
        self,
        prompt: str = "",
        timeout_seconds: int = 120,
        digits: int | None = 6,
        delete_user_message: bool = True,
        target_id: str | None = None,
        user_id: str = "master",
    ) -> OtpResult:
        self.otp_prompts.append((target_id, user_id, prompt))
        if self.otp_responses:
            return self.otp_responses.pop(0)
        return OtpResult(ok=True, otp_code="654321", user_message_deleted=True)

    def request_approval(
        self,
        summary: str,
        timeout_seconds: int = 300,
        approve_label: str = "✅ 승인",
        reject_label: str = "❌ 거절",
        target_id: str | None = None,
        user_id: str = "master",
    ) -> ApprovalResult:
        self.approval_prompts.append((target_id, user_id, summary))
        if self.approval_responses:
            return self.approval_responses.pop(0)
        return ApprovalResult(ok=True, approved=True, decision="approved", request_id="r1")

    def answer_callback(self, callback_id: str, text: str) -> None:
        self.callbacks.append((callback_id, text))

    def clear_approval_buttons(
        self, target_id: str | None, message_id: str | None
    ) -> None:
        self.cleared_buttons.append((target_id, message_id))

    def flush_incoming(self) -> None:
        return None

    def poll_events(self, timeout_seconds: int = 20) -> list[Any]:
        return []


class _ContextRecordingBackend:
    """Fake backend verifying per-user RequestContext and conversation_id isolation."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self.block_users: dict[str, threading.Event] = {}

    def run_task(
        self,
        prompt: str,
        conversation_id: str | None = None,
        on_progress: Any = None,
        cancel_event: threading.Event | None = None,
        context: RequestContext | None = None,
    ) -> BridgeTaskResult:
        uid = context.user_id if context else "unknown"
        if uid in self.block_users:
            self.block_users[uid].wait(timeout=2.0)
        if on_progress:
            on_progress("⚙️ 작업 처리 중...")
        new_cid = conversation_id or f"conv-{uid}-1"
        with self._lock:
            self.calls.append(
                {
                    "user_id": uid,
                    "role": context.role if context else None,
                    "prompt": prompt,
                    "in_conv": conversation_id,
                    "out_conv": new_cid,
                }
            )
        return BridgeTaskResult(
            ok=True,
            response=f"[{uid}] 응답: {prompt}",
            conversation_id=new_cid,
            duration_seconds=0.2,
        )


def test_user_registry_crud_uniqueness_and_master_protection(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(
        cfg.users_registry_path,
        fallback_master=build_default_master_profile(telegram_chat_id=999),
    )

    # Fallback master before users.json exists
    assert not reg.exists()
    assert reg.find_by_channel("telegram", 999).user_id == "master"

    master = UserProfile(
        user_id="jeon",
        display_name="전하늘 팀장",
        role=ROLE_MASTER,
        channels={"telegram": "10001"},
        daouoffice_member_id="1001",
        daouoffice_name="전하늘",
    )
    kim = UserProfile(
        user_id="kim",
        display_name="김영희 대리",
        role=ROLE_USER,
        channels={"telegram": "20002", "slack": "U_KIM"},
        daouoffice_member_id="1002",
        daouoffice_name="김영희",
    )
    reg.upsert_user(master)
    reg.upsert_user(kim)
    assert reg.exists()

    assert reg.find_by_channel("telegram", "20002").user_id == "kim"
    assert reg.find_by_channel("slack", "U_KIM").user_id == "kim"
    assert reg.get_master().user_id == "jeon"

    # Reject duplicate channel mapping on another user
    with pytest.raises(ValueError, match="이미 사용자"):
        reg.upsert_user(
            UserProfile(
                user_id="park",
                display_name="박철수",
                role=ROLE_USER,
                channels={"telegram": "20002"},
            )
        )

    # Cannot delete or demote last active master
    with pytest.raises(ValueError, match="마지막 활성 master"):
        reg.remove_user("jeon")
    with pytest.raises(ValueError, match="마지막 활성 master"):
        reg.upsert_user(
            UserProfile(
                user_id="jeon",
                display_name="전하늘 팀장",
                role=ROLE_USER,
                channels={"telegram": "10001"},
            )
        )

    assert reg.remove_user("kim") is True
    assert reg.remove_user("kim") is False


def test_request_context_from_env_uses_authoritative_registry_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="jeon",
            display_name="전하늘",
            role=ROLE_MASTER,
            channels={"telegram": "10001"},
            daouoffice_member_id="1001",
            daouoffice_name="전하늘",
        )
    )
    reg.upsert_user(
        UserProfile(
            user_id="kim",
            display_name="김영희",
            role=ROLE_USER,
            channels={"telegram": "20002"},
            daouoffice_member_id="1002",
            daouoffice_name="김영희",
        )
    )
    reg.upsert_user(
        UserProfile(
            user_id="disabled_user",
            display_name="퇴사자",
            role=ROLE_USER,
            channels={"telegram": "30003"},
            enabled=False,
        )
    )

    # Even if env tries to claim ROLE_MASTER for user 'kim', registry forces ROLE_USER!
    monkeypatch.setenv("MY_AUTOMATION_USER_ID", "kim")
    monkeypatch.setenv("MY_AUTOMATION_USER_ROLE", "master")
    monkeypatch.setenv("MY_AUTOMATION_CHANNEL", "telegram")
    ctx = RequestContext.from_env(cfg, reg)
    assert ctx.user_id == "kim"
    assert ctx.role == ROLE_USER
    assert ctx.is_master is False
    assert ctx.reply_target == "20002"
    assert ctx.daouoffice_member_id == "1002"

    with pytest.raises(PermissionDeniedError):
        require_master(ctx, "daouoffice.sync_catalog")

    monkeypatch.setenv("MY_AUTOMATION_USER_ID", "disabled_user")
    with pytest.raises(PermissionError, match="비활성화"):
        RequestContext.from_env(cfg, reg)


def test_interaction_broker_channel_and_user_waiter_isolation(tmp_path: Path) -> None:
    broker = InteractionBroker(tmp_path / "broker", heartbeat_ttl_seconds=10.0)
    broker.write_heartbeat(channel="slack")
    assert broker.is_bridge_active(channel="slack") is True
    assert broker.is_bridge_active(channel="telegram") is False

    broker.write_heartbeat(channel="telegram")
    assert broker.is_bridge_active(channel="telegram") is True

    w_a = broker.create_waiter(
        "approval",
        timeout_seconds=60,
        channel="telegram",
        user_id="alice",
        target_id="111",
        metadata={"request_id": "req-a"},
    )
    w_b = broker.create_waiter(
        "approval",
        timeout_seconds=60,
        channel="telegram",
        user_id="bob",
        target_id="222",
        metadata={"request_id": "req-b"},
    )

    assert [w["waiter_id"] for w in broker.list_active_waiters("approval", user_id="alice", target_id="111")] == [w_a]
    assert [w["waiter_id"] for w in broker.list_active_waiters("approval", user_id="bob", target_id="222")] == [w_b]
    assert broker.list_active_waiters("approval", channel="slack", user_id="alice") == []


def test_gateway_multiuser_rbac_session_isolation_and_waiter_routing(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="master1",
            display_name="전하늘",
            role=ROLE_MASTER,
            channels={"telegram": "10001"},
            daouoffice_member_id="1001",
            daouoffice_name="전하늘",
        )
    )
    reg.upsert_user(
        UserProfile(
            user_id="user1",
            display_name="김영희",
            role=ROLE_USER,
            channels={"telegram": "20002"},
            daouoffice_member_id="1002",
            daouoffice_name="김영희",
        )
    )

    adapter = _MemoryAdapter()
    broker = InteractionBroker(cfg.app_state_dir("interaction_broker"))
    backend = _ContextRecordingBackend()
    gw = AutomationGateway(
        cfg=cfg,
        adapters={"telegram": adapter},
        backend=backend,
        registry=reg,
        broker=broker,
        progress_interval_seconds=0.0,
    )

    # Stranger ignored
    assert (
        gw.handle_event(
            IncomingMessage(
                channel="telegram",
                external_user_id="99999",
                chat_id="99999",
                text="안녕",
            )
        )
        == "ignored_unauthorized"
    )

    # Normal user /sync forbidden, /help hides /sync
    assert (
        gw.handle_event(
            IncomingMessage(
                channel="telegram",
                external_user_id="20002",
                chat_id="20002",
                text="/sync",
            )
        )
        == "command_forbidden"
    )
    assert any(t == "20002" and "관리자(master) 전용" in m for t, m in adapter.sent)

    assert (
        gw.handle_event(
            IncomingMessage(
                channel="telegram",
                external_user_id="20002",
                chat_id="20002",
                text="/help",
            )
        )
        == "command_help"
    )
    user_help = adapter.sent[-1][1]
    assert "/sync" not in user_help

    # Waiter scoping: user1 approval cannot be resolved by master1 callback, only user1 resolves it
    w_user = broker.create_waiter(
        "approval",
        timeout_seconds=60,
        channel="telegram",
        user_id="user1",
        target_id="20002",
        metadata={"request_id": "req-u1", "message_id": 50},
    )
    assert (
        gw.handle_event(
            IncomingCallback(
                channel="telegram",
                external_user_id="10001",
                chat_id="10001",
                callback_id="cb-wrong",
                data="approve:req-u1",
            )
        )
        == "stale_callback"
    )
    assert (
        gw.handle_event(
            IncomingCallback(
                channel="telegram",
                external_user_id="20002",
                chat_id="20002",
                callback_id="cb-ok",
                data="approve:req-u1",
            )
        )
        == "approval_resolved"
    )
    assert broker.consume_waiter_response(w_user)["approved"] is True

    # OTP waiter on master1 cannot be hijacked by user1
    w_otp = broker.create_waiter(
        "otp",
        timeout_seconds=60,
        channel="telegram",
        user_id="master1",
        target_id="10001",
        metadata={"digits": 6, "delete_user_message": True},
    )
    # user1 sends 6 digits -> treated as normal prompt, NOT OTP!
    assert (
        gw.handle_event(
            IncomingMessage(
                channel="telegram",
                external_user_id="20002",
                chat_id="20002",
                text="123456",
                message_id="88",
            )
        )
        == "enqueued"
    )
    assert (
        gw.handle_event(
            IncomingMessage(
                channel="telegram",
                external_user_id="10001",
                chat_id="10001",
                text="654321",
                message_id="89",
            )
        )
        == "otp_routed"
    )
    assert broker.consume_waiter_response(w_otp)["otp_code"] == "654321"

    # Per-user queue and session isolation
    gw.start_worker()
    try:
        gw.handle_event(
            IncomingMessage(
                channel="telegram",
                external_user_id="10001",
                chat_id="10001",
                text="마스터 요청",
            )
        )
        gw._get_or_create_worker_state("master1").task_queue.join()
        gw._get_or_create_worker_state("user1").task_queue.join()

        assert gw.get_conversation_id("master1", "telegram") == "conv-master1-1"
        assert gw.get_conversation_id("user1", "telegram") == "conv-user1-1"

        # Resetting user1 conversation must NOT affect master1
        gw.handle_event(
            IncomingMessage(
                channel="telegram",
                external_user_id="20002",
                chat_id="20002",
                text="/new",
            )
        )
        assert gw.get_conversation_id("user1", "telegram") is None
        assert gw.get_conversation_id("master1", "telegram") == "conv-master1-1"
    finally:
        gw.stop_worker(wait=True)

    # Verify AgyCliBackend build_command renders role-aware preface and scoped MCP allowlist
    preface_cmd = AgyCliBackend(cfg.project_dir, agy_executable="agy").build_command(
        "테스트",
        context=RequestContext(
            user_id="user1",
            role=ROLE_USER,
            channel="telegram",
            reply_target="20002",
            daouoffice_member_id="1002",
            daouoffice_name="김영희",
            display_name="김영희",
        ),
    )
    assert "role=user" in preface_cmd[-1]
    assert "본인 명의" in preface_cmd[-1]
    assert "--dangerously-skip-permissions" not in preface_cmd
    assert "--settings" in preface_cmd
    settings_idx = preface_cmd.index("--settings")
    assert '"mcp(my-automation/*)"' in preface_cmd[settings_idx + 1]


def test_daouoffice_worklog_user_isolation_assignee_lock_and_ownership(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    base_payload = {
        "data": {
            "id": "1518763437272985600",
            "name": "115. 연구개발기획실 DX파트 업무이력관리",
            "admins": [
                {"id": "1001", "name": "전하늘", "position": "팀장", "fullName": "전하늘 팀장", "deptId": "10", "deptName": "DX파트"},
                {"id": "1002", "name": "김영희", "position": "대리", "fullName": "김영희 대리", "deptId": "10", "deptName": "DX파트"},
            ],
        }
    }
    fields_payload = {
        "data": [
            {
                "cid": FIELD_CATEGORY,
                "label": "업무구분",
                "fieldType": "radio",
                "valueType": "SELECT",
                "properties": {"required": True},
                "options": [{"value": 5, "displayText": "내부 업무"}],
            },
            {
                "cid": FIELD_STATUS,
                "label": "상태",
                "fieldType": "select",
                "valueType": "SELECT",
                "options": [{"value": 1, "displayText": "종료"}],
            },
            {
                "cid": FIELD_WORK_TYPE,
                "label": "근무형태",
                "fieldType": "select",
                "valueType": "SELECT",
                "options": [{"value": 0, "displayText": "사내근무"}],
            },
        ]
    }
    session_payload = {"data": {"id": "1001", "name": "전하늘", "position": "팀장", "loginId": "jeon"}}

    user_ctx = RequestContext(
        user_id="kim",
        role=ROLE_USER,
        channel="telegram",
        reply_target="20002",
        daouoffice_member_id="1002",
        daouoffice_name="김영희",
        display_name="김영희 대리",
    )
    master_ctx = RequestContext(
        user_id="jeon",
        role=ROLE_MASTER,
        channel="telegram",
        reply_target="10001",
        daouoffice_member_id="1001",
        daouoffice_name="전하늘",
        display_name="전하늘 팀장",
    )

    class _FakeApi:
        def __init__(self) -> None:
            self.posts: list[dict[str, Any]] = []

        def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            return {"data": [], "page": {"total": 0, "lastPage": True}}

        def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
            self.posts.append(payload)
            return {"data": {"id": "99001"}}

    api = _FakeApi()
    adapter = _MemoryAdapter()
    user_svc = DaouOfficeWorklogService(
        cfg,
        api_client=api,
        channel=BoundChannel(adapter, target_id="20002", user_id="kim"),
        context=user_ctx,
    )
    master_svc = DaouOfficeWorklogService(
        cfg,
        api_client=api,
        channel=BoundChannel(adapter, target_id="10001", user_id="jeon"),
        context=master_ctx,
    )

    save_catalog(
        user_svc.catalog_path,
        build_catalog_from_api_payloads(
            applet_id=user_svc.applet_id,
            base_payload=base_payload,
            fields_payload=fields_payload,
            session_payload=session_payload,
            collab_docs=[],
        ),
    )

    # sync_catalog blocked for user
    with pytest.raises(PermissionDeniedError):
        user_svc.sync_catalog()

    # Team query allowed for user
    team_res = user_svc.get_team_worklogs(period="today", reference_date="2026-12-13")
    assert team_res["ok"] is True

    # User draft auto-locks assignee to self even when assignees is omitted
    draft = user_svc.draft_worklogs(
        [
            {
                "title": "DX 자동화 정리",
                "category": "내부 업무",
                "sub_category": None,
                "hours": 2,
                "content": "문서 정리",
            }
        ]
    )
    assert draft["items"][0]["assignees"] == ["김영희 대리"]
    assert draft["owner_user_id"] == "kim"
    assert (cfg.user_state_dir("kim", "daouoffice") / "worklog_drafts.json").is_file()

    # User trying to draft under another teammate's name fails with PermissionDeniedError
    with pytest.raises(PermissionDeniedError):
        user_svc.draft_worklogs(
            [
                {
                    "title": "타인 대리 등록 시도",
                    "category": "내부 업무",
                    "assignees": ["전하늘"],
                    "hours": 1,
                    "content": "테스트",
                }
            ]
        )

    # Approval and submit routes to user's own target (20002) and posts with user's assignee ID (1002)
    submitted = user_svc.submit_worklog_draft(draft["draft_id"])
    assert submitted["ok"] is True
    assert adapter.approval_prompts[0][0] == "20002"
    assert api.posts[0]["values"]["_wc8xr2uqh"][0]["id"] == "1002"

    # Master can assign another member cleanly in master's isolated draft store
    master_draft = master_svc.draft_worklogs(
        [
            {
                "title": "팀원 지정 테스트",
                "category": "내부 업무",
                "assignees": ["김영희"],
                "hours": 1,
                "content": "테스트",
            }
        ]
    )
    assert master_draft["items"][0]["assignees"] == ["김영희 대리"]
    assert (cfg.user_state_dir("jeon", "daouoffice") / "worklog_drafts.json").is_file()


def test_daouoffice_auth_user_routes_otp_to_master_and_blocks_force_relogin(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="jeon",
            display_name="전하늘 팀장",
            role=ROLE_MASTER,
            channels={"telegram": "10001"},
        )
    )
    reg.upsert_user(
        UserProfile(
            user_id="kim",
            display_name="김영희 대리",
            role=ROLE_USER,
            channels={"telegram": "20002"},
        )
    )

    class _FakeVault:
        def get_daouoffice_credentials(self) -> ServiceCredentials:
            return ServiceCredentials(service="daouoffice", username="master_id", password="pw")

    @dataclass
    class _FakeInput:
        selector: str
        val: str = ""

        def wait_for(self, state: str = "visible", timeout: int = 0) -> None:
            return None

        def is_visible(self) -> bool:
            return True

        def is_enabled(self) -> bool:
            return True

        def fill(self, text: str) -> None:
            self.val = text

        def click(self) -> None:
            return None

    class _FakePage:
        def __init__(self) -> None:
            self.stage = "login"

        @property
        def url(self) -> str:
            if self.stage == "login":
                return "https://watchtek.daouoffice.com/login"
            if self.stage == "tfa":
                return "https://watchtek.daouoffice.com/tfa"
            return "https://watchtek.daouoffice.com/home"

        def goto(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def wait_for_selector(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def wait_for_timeout(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def locator(self, selector: str) -> Any:
            page = self

            class _Loc:
                @property
                def first(self) -> Any:
                    return self

                def nth(self, _idx: int) -> Any:
                    return self

                def count(self) -> int:
                    if page.stage == "login" and selector in {
                        'form input[type="text"]',
                        'form input[type="password"]',
                        'form button[type="submit"]',
                    }:
                        return 1
                    if page.stage == "tfa" and selector in {
                        'input[placeholder*="인증번호"]',
                        'button:has-text("로그인")',
                    }:
                        return 1
                    return 0

                def wait_for(self, **_kwargs: Any) -> None:
                    return None

                def is_visible(self) -> bool:
                    return True

                def is_enabled(self) -> bool:
                    return True

                def is_disabled(self) -> bool:
                    return False

                def fill(self, value: str) -> None:
                    return None

                def type(self, value: str, **_kwargs: Any) -> None:
                    return None

                def press(self, key: str) -> None:
                    return None

                def click(self) -> None:
                    if "input" in selector:
                        return
                    if page.stage == "login":
                        page.stage = "tfa"
                    elif page.stage == "tfa":
                        page.stage = "home"

            return _Loc()

        def evaluate(self, script: str, *_args: Any) -> Any:
            if "body_text" in script or "inputs" in script:
                if self.stage == "login":
                    return {
                        "url": self.url,
                        "inputs": [{"visible": True, "type": "password"}],
                        "iframes": [],
                        "images": [],
                        "body_text": "로그인",
                        "buttons": [],
                    }
                if self.stage == "tfa":
                    return {
                        "url": self.url,
                        "inputs": [{"visible": True, "type": "text", "placeholder": "2차 인증번호"}],
                        "iframes": [],
                        "images": [],
                        "body_text": "2차 인증",
                        "buttons": [],
                    }
                return {
                    "url": self.url,
                    "inputs": [],
                    "iframes": [],
                    "images": [],
                    "body_text": "홈",
                    "buttons": [],
                }
            return None

    class _FakeContext:
        def storage_state(self, path: str) -> None:
            Path(path).write_text('{"cookies": [{"name": "JSESSIONID", "value": "x"}]}', encoding="utf-8")

    def _runner(_headless: bool, _path: Path | None, fn: Any) -> Any:
        return fn(_FakeContext(), _FakePage())

    user_ctx = RequestContext(
        user_id="kim",
        role=ROLE_USER,
        channel="telegram",
        reply_target="20002",
    )
    adapter = _MemoryAdapter()
    master_otp_ch = BoundChannel(adapter, target_id="10001", user_id="jeon")

    svc = DaouOfficeAuthService(
        cfg,
        vault=_FakeVault(),
        channel=master_otp_ch,
        context=user_ctx,
        browser_runner=_runner,
        post_submit_timeout_ms=500,
    )

    with pytest.raises(PermissionDeniedError):
        svc.login(force_relogin=True)

    # Normal login triggered by user routes OTP to master (10001) with requester note!
    res = svc.login(force_relogin=False)
    assert res.ok is True
    assert res.otp_used is True
    assert len(adapter.otp_prompts) == 1
    assert adapter.otp_prompts[0][0] == "10001"
    assert "kim" in adapter.otp_prompts[0][2]


def test_mcp_server_tool_level_rbac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_AUTOMATION_HOME", str(tmp_path))
    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="master1",
            display_name="전하늘",
            role=ROLE_MASTER,
            channels={"telegram": "10001"},
            daouoffice_member_id="1001",
            daouoffice_name="전하늘",
        )
    )
    reg.upsert_user(
        UserProfile(
            user_id="user1",
            display_name="김영희",
            role=ROLE_USER,
            channels={"telegram": "20002"},
            daouoffice_member_id="1002",
            daouoffice_name="김영희",
        )
    )

    monkeypatch.setenv("MY_AUTOMATION_USER_ID", "user1")
    monkeypatch.setenv("MY_AUTOMATION_CHANNEL", "telegram")

    who = mcp_server.user_whoami()
    assert who["ok"] is True
    assert who["user_id"] == "user1"
    assert who["role"] == ROLE_USER
    assert who["is_master"] is False

    assert mcp_server.vault_health_check()["permission_denied"] is True
    assert mcp_server.telegram_ask_otp()["permission_denied"] is True
    assert mcp_server.daouoffice_sync_catalog()["permission_denied"] is True
    assert mcp_server.daouoffice_login(force_relogin=True)["permission_denied"] is True

    monkeypatch.setenv("MY_AUTOMATION_USER_ID", "master1")
    who_m = mcp_server.user_whoami()
    assert who_m["ok"] is True
    assert who_m["is_master"] is True
    vault_res = mcp_server.vault_health_check(secret_names=[])
    assert vault_res.get("permission_denied") is not True


def test_agent_profiles_routing_override_and_gateway_isolation(tmp_path: Path) -> None:
    import json
    from src.core.profiles import AgentProfileRegistry

    proj_dir = tmp_path / "proj"
    rt_dir = tmp_path / "rt"
    proj_dir.mkdir()
    rt_dir.mkdir()
    cred_path = rt_dir / "gcp-sa-key.json"
    cred_path.write_text('{"type": "service_account"}', encoding="utf-8")

    # Copy real repo agent_profiles.json & profiles/ into proj_dir and add a local override
    repo_root = Path(__file__).resolve().parent.parent
    repo_profiles = repo_root / "agent_profiles.json"
    (proj_dir / "agent_profiles.json").write_text(
        repo_profiles.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (proj_dir / "profiles").mkdir(parents=True, exist_ok=True)
    (proj_dir / "profiles" / "worklog_guidelines.md").write_text(
        (repo_root / "profiles" / "worklog_guidelines.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (rt_dir / "state" / "daouoffice").mkdir(parents=True, exist_ok=True)
    (rt_dir / "state" / "daouoffice" / "worklog_playbook.md").write_text(
        "로컬 추가 플레이북 규칙", encoding="utf-8"
    )
    (rt_dir / "agent_profiles.json").write_text(
        json.dumps(
            {
                "version": 1,
                "profiles": {
                    "worklog": {
                        "display_name": "업무이력 (커스텀)",
                        "model": "gemini-4-hydrogen-low",
                        "effort": "low",
                        "agent": "worklog-fast",
                        "priority": 10,
                        "aliases": ["worklog", "업무", "등록"],
                        "auto_match_keywords": ["업무 이력", "일감 이관"],
                        "instructions_files": [
                            "profiles/worklog_guidelines.md",
                            "local:state/daouoffice/worklog_playbook.md",
                        ],
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    cfg = AppConfig(
        project_dir=proj_dir,
        runtime_dir=rt_dir,
        state_dir=rt_dir / "state",
        gcp_project_id="test-project",
        gcp_credentials_path=cred_path,
        telegram_secret_name="telegram-bot-config",
        daouoffice_secret_name="daouoffice-credentials",
        daouoffice_login_url="https://watchtek.daouoffice.com/login",
    )
    preg = AgentProfileRegistry.from_config(cfg)

    # 1. Explicit one-shot prefix (!업무 ... / !report ...)
    prof, cleaned, reason = preg.resolve_for_prompt("!업무 일감 이관 0.5시간")
    assert prof.name == "worklog"
    assert prof.display_name == "업무이력 (커스텀)"
    assert cleaned == "일감 이관 0.5시간"
    assert reason == "explicit"

    # 2. Keyword priority: report(20) beats worklog(10) on '주간 업무 이력 보고'
    prof_r, cleaned_r, reason_r = preg.resolve_for_prompt("이번 주간 보고 정리해줘")
    assert prof_r.name == "report"
    assert prof_r.model == "gemini-4-neon-medium"
    assert reason_r == "auto_keyword"

    # 3. Auto keyword match for worklog
    prof_w, _, reason_w = preg.resolve_for_prompt("업무 이력 등록, #12345 일감 이관 0.5시간")
    assert prof_w.name == "worklog"
    assert prof_w.model == "gemini-4-hydrogen-low"
    assert reason_w == "auto_keyword"

    # 4. Pinned overrides keyword match
    prof_p, _, reason_p = preg.resolve_for_prompt("일간 보고 작성", pinned_profile="worklog")
    assert prof_p.name == "worklog"
    assert reason_p == "pinned"

    # 5. Fallback to default
    prof_d, _, reason_d = preg.resolve_for_prompt("안녕")
    assert prof_d.name == "default"
    assert prof_d.model == "gemini-4-carbon-low"
    assert reason_d == "default"

    # 6. AgyCliBackend passes profile model/effort/agent and guideline files (CLI --model overrides)
    backend = AgyCliBackend(proj_dir, agy_executable="agy", cfg=cfg)
    cmd = backend.build_command("테스트", profile=prof_w)
    assert cmd[cmd.index("--model") + 1] == "gemini-4-hydrogen-low"
    assert cmd[cmd.index("--effort") + 1] == "low"
    assert cmd[cmd.index("--agent") + 1] == "worklog-fast"
    assert "`Keyword` 필수 기재 규칙" in cmd[-1]
    assert "로컬 추가 플레이북 규칙" in cmd[-1]

    override_backend = AgyCliBackend(proj_dir, agy_executable="agy", model="custom-top")
    cmd_override = override_backend.build_command("테스트", profile=prof_w)
    assert cmd_override[cmd_override.index("--model") + 1] == "custom-top"

    # 7. Gateway !profile pin/reset and per-profile session isolation
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="master",
            display_name="전하늘",
            role=ROLE_MASTER,
            channels={"slack": "U_MASTER"},
            default_channel="slack",
        )
    )
    adapter = _MemoryAdapter()
    adapter.channel_name = "slack"

    class _ProfileBackend:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def run_task(
            self,
            prompt: str,
            conversation_id: str | None = None,
            on_progress: Any = None,
            cancel_event: Any = None,
            context: Any = None,
            profile: Any = None,
        ) -> BridgeTaskResult:
            pname = profile.name if profile else "none"
            self.calls.append({"prompt": prompt, "profile": pname, "in_conv": conversation_id})
            return BridgeTaskResult(
                ok=True,
                response=f"ok:{pname}",
                conversation_id=conversation_id or f"conv-{pname}",
                duration_seconds=0.1,
            )

    pbackend = _ProfileBackend()
    gw = AutomationGateway(
        cfg=cfg,
        adapters={"slack": adapter},
        backend=pbackend,
        registry=reg,
        broker=InteractionBroker(cfg.app_state_dir("interaction_broker")),
        progress_interval_seconds=0.0,
        profile_registry=preg,
    )

    assert gw.handle_event(
        IncomingMessage(channel="slack", external_user_id="U_MASTER", chat_id="D_M", text="!profile")
    ) == "command_profile"
    assert "worklog" in adapter.sent[-1][1]

    assert gw.handle_event(
        IncomingMessage(channel="slack", external_user_id="U_MASTER", chat_id="D_M", text="!프로필 report")
    ) == "command_profile"
    assert gw.get_pinned_profile("master") == "report"

    gw.start_worker()
    try:
        # Pinned 'report' runs even for general text
        gw.handle_event(
            IncomingMessage(channel="slack", external_user_id="U_MASTER", chat_id="D_M", text="요약해줘")
        )
        gw._get_or_create_worker_state("master").task_queue.join()
        assert pbackend.calls[-1]["profile"] == "report"
        assert gw.get_conversation_id("master", "slack", profile_name="report") == "conv-report"

        # Reset pinning back to auto, then one-shot !업무 routes to worklog with its own session
        assert gw.handle_event(
            IncomingMessage(channel="slack", external_user_id="U_MASTER", chat_id="D_M", text="!profile auto")
        ) == "command_profile"
        assert gw.get_pinned_profile("master") is None

        gw.handle_event(
            IncomingMessage(channel="slack", external_user_id="U_MASTER", chat_id="D_M", text="!업무 #12345 등록")
        )
        gw._get_or_create_worker_state("master").task_queue.join()
        assert pbackend.calls[-1] == {"prompt": "#12345 등록", "profile": "worklog", "in_conv": None}
        assert gw.get_conversation_id("master", "slack", profile_name="worklog") == "conv-worklog"
        assert gw.get_conversation_id("master", "slack", profile_name="report") == "conv-report"
    finally:
        gw.stop_worker(wait=True)


def test_agy_cli_backend_resolves_gemini_bin_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    agy_exe = fake_home / ".gemini" / "bin" / "agy.exe"
    agy_exe.parent.mkdir(parents=True, exist_ok=True)
    agy_exe.write_bytes(b"stub")

    monkeypatch.setattr("src.core.gateway.shutil.which", lambda _name: None)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty_local"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    backend = AgyCliBackend(tmp_path)
    assert backend._resolve_executable() == str(agy_exe)


def test_gateway_default_concurrency_slots_double_enabled_users(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(cfg.users_registry_path)
    for uid, role, enabled in [
        ("master", ROLE_MASTER, True),
        ("u1", ROLE_USER, True),
        ("u2", ROLE_USER, True),
        ("u3_off", ROLE_USER, False),
    ]:
        reg.upsert_user(
            UserProfile(
                user_id=uid,
                display_name=uid,
                role=role,
                channels={"telegram": uid},
                default_channel="telegram",
                enabled=enabled,
            )
        )

    gw_default = AutomationGateway(
        cfg=cfg,
        adapters={"telegram": _MemoryAdapter()},
        backend=object(),
        registry=reg,
    )
    assert gw_default.max_concurrent_users == 6

    gw_explicit = AutomationGateway(
        cfg=cfg,
        adapters={"telegram": _MemoryAdapter()},
        backend=object(),
        registry=reg,
        max_concurrent_users=5,
    )
    assert gw_explicit.max_concurrent_users == 5

    empty_reg = UserRegistry(
        tmp_path / "empty_users.json",
        fallback_master=UserProfile(
            user_id="disabled_master",
            display_name="Off",
            role=ROLE_MASTER,
            enabled=False,
        ),
    )
    gw_floor = AutomationGateway(
        cfg=cfg,
        adapters={"telegram": _MemoryAdapter()},
        backend=object(),
        registry=empty_reg,
    )
    assert gw_floor.max_concurrent_users == 2


def test_gateway_security_hardening_deny_rules_and_secret_redaction(tmp_path: Path) -> None:
    from src.core.profiles import AgentProfileRegistry

    repo_root = Path(__file__).resolve().parent.parent
    cfg = AppConfig(
        project_dir=repo_root,
        runtime_dir=tmp_path,
        state_dir=tmp_path / "state",
        gcp_project_id="test-project",
        gcp_credentials_path=tmp_path / "gcp-sa-key.json",
        telegram_secret_name="telegram-bot-config",
        daouoffice_secret_name="daouoffice-credentials",
        daouoffice_login_url="https://watchtek.daouoffice.com/login",
    )
    preg = AgentProfileRegistry.from_config(cfg)
    backend = AgyCliBackend(repo_root, agy_executable="agy", cfg=cfg)

    master_ctx = RequestContext(user_id="jeon", display_name="전하늘", role=ROLE_MASTER, channel="slack", reply_target="D_M")
    user_ctx = RequestContext(user_id="kim", display_name="김영희", role=ROLE_USER, channel="slack", reply_target="D_U")

    # 1. worklog/daily/report enforce strict read/write/command/url deny even for master
    expected_deny = [
        "read_file(*)",
        "write_file(*)",
        "command(*)",
        "read_url(*)",
        "execute_url(*)",
        "download_url(*)",
    ]
    for pname in ("worklog", "daily", "report"):
        prof = preg.get_profile(pname)
        assert prof is not None
        cmd = backend.build_command("테스트", context=master_ctx, profile=prof)
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        assert settings["permissions"]["deny"] == expected_deny

    # 2. default profile: master is unrestricted, non-master is locked down
    default_prof = preg.get_profile("default")
    assert default_prof is not None
    cmd_master_default = backend.build_command("코드 수정", context=master_ctx, profile=default_prof)
    settings_master_default = json.loads(cmd_master_default[cmd_master_default.index("--settings") + 1])
    assert "deny" not in settings_master_default["permissions"]

    cmd_user_default = backend.build_command("안녕", context=user_ctx, profile=default_prof)
    settings_user_default = json.loads(cmd_user_default[cmd_user_default.index("--settings") + 1])
    assert settings_user_default["permissions"]["deny"] == list(NON_MASTER_DENY_PERMISSIONS)

    # 3. redact_sensitive_text masks all secret classes without touching Korean worklog text
    fake_pem = (
        "-----BEGIN PRIVATE " + "KEY-----\n"
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQCtest\n"
        "-----END PRIVATE " + "KEY-----"
    )
    fake_json_pk = '{"private_key": "line1\\nline2"}'
    fake_slack_bot = "xoxb-" + "123456789012-1234567890123-FakeSlackTokenABCDEF"
    fake_slack_app = "xapp-" + "1-A0123456789-1234567890123-FakeSlackAppToken"
    fake_tg = "123456789:" + "AAFakeTelegramBotToken_1234567890ab"
    fake_cookie = "GOSSOcookie=" + "fakeSessionCookieValue12345"
    sample = (
        f"정상 업무 요약: 베타 통합 검증(OS) 2.5H\n"
        f"{fake_pem}\n{fake_json_pk}\n{fake_slack_bot}\n{fake_slack_app}\n{fake_tg}\n{fake_cookie}"
    )
    redacted = redact_sensitive_text(sample)
    assert "정상 업무 요약: 베타 통합 검증(OS) 2.5H" in redacted
    assert "MIIEvQIBADAN" not in redacted
    assert "line1\\nline2" not in redacted
    assert "FakeSlackTokenABCDEF" not in redacted
    assert "FakeSlackAppToken" not in redacted
    assert "FakeTelegramBotToken" not in redacted
    assert "fakeSessionCookieValue12345" not in redacted
    assert "[REDACTED_PRIVATE_KEY]" in redacted
    assert "[REDACTED_SLACK_TOKEN]" in redacted
    assert "[REDACTED_TELEGRAM_TOKEN]" in redacted
    assert "[REDACTED_COOKIE]" in redacted

    # 4. End-to-end AutomationGateway redacts outbound messages and stored history
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="kim",
            display_name="김영희",
            role=ROLE_USER,
            channels={"telegram": "20002"},
            default_channel="telegram",
        )
    )
    adapter = _MemoryAdapter()

    class _LeakyBackend:
        def run_task(self, *_args: Any, **_kwargs: Any) -> BridgeTaskResult:
            return BridgeTaskResult(
                ok=True,
                response=f"결과:\n{fake_pem}\n토큰: {fake_slack_bot}",
                conversation_id="conv-leak-1",
                duration_seconds=0.1,
            )

    gw = AutomationGateway(
        cfg=cfg,
        adapters={"telegram": adapter},
        backend=_LeakyBackend(),
        registry=reg,
        progress_interval_seconds=0.0,
    )
    gw.start_worker()
    try:
        gw.handle_event(
            IncomingMessage(channel="telegram", external_user_id="20002", chat_id="20002", text="안녕")
        )
        gw._get_or_create_worker_state("kim").task_queue.join()
    finally:
        gw.stop_worker(wait=True)

    delivered = "\n".join(msg for _, msg in adapter.sent)
    assert "MIIEvQIBADAN" not in delivered
    assert "FakeSlackTokenABCDEF" not in delivered
    assert "[REDACTED_PRIVATE_KEY]" in delivered
    assert "[REDACTED_SLACK_TOKEN]" in delivered

    hist = gw.history.query_history(user_id="kim", period="all", limit=5)
    stored_preview = hist["recent"][0]["response_preview"]
    assert "MIIEvQIBADAN" not in stored_preview
    assert "FakeSlackTokenABCDEF" not in stored_preview
    assert "[REDACTED_PRIVATE_KEY]" in stored_preview
