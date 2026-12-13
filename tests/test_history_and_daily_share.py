"""Unit tests for fast daily profile, shared Slack channel broadcast, and SQLite request history."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.apps.daouoffice.catalog import (
    FIELD_ASSIGNEES,
    FIELD_CATEGORY,
    FIELD_CONTENT,
    FIELD_HOURS,
    FIELD_PLAN_DETAILS,
    FIELD_PLAN_STATUS,
    FIELD_PLAN_TITLES,
    FIELD_STATUS,
    FIELD_TITLE,
    FIELD_WORK_DATE,
    FIELD_WORK_TYPE,
    build_catalog_from_api_payloads,
    save_catalog,
)
from src.apps.daouoffice.worklog import DaouOfficeWorklogService
from src.core.broker import InteractionBroker
from src.core.channels.base import ChannelError, IncomingMessage, SendResult
from src.core.channels.slack import discover_slack_channels
from src.core.config import AppConfig
from src.core.gateway import AgyCliBackend, AutomationGateway, BridgeTaskResult, parse_agy_stream_line
from src.core.history import RequestHistoryStore, estimate_tokens, sanitize_history_text
from src.core.identity import ROLE_MASTER, ROLE_USER, RequestContext, UserProfile, UserRegistry
from src.core.profiles import AgentProfileRegistry
from src.core.telegram import ApprovalResult
from tests.test_daouoffice_worklog import _sample_base, _sample_collab_docs, _sample_fields, _sample_session


def _make_cfg(tmp_path: Path, daily_channel: str | None = None) -> AppConfig:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cred_path = tmp_path / "gcp-sa-key.json"
    cred_path.write_text('{"type": "service_account"}', encoding="utf-8")
    return AppConfig(
        project_dir=Path(__file__).resolve().parents[1],
        runtime_dir=tmp_path,
        state_dir=tmp_path / "state",
        gcp_project_id="test-project",
        gcp_credentials_path=cred_path,
        telegram_secret_name="telegram-bot-config",
        daouoffice_secret_name="daouoffice-credentials",
        daouoffice_login_url="https://watchtek.daouoffice.com/login",
        daily_report_slack_channel=daily_channel,
    )


def test_history_store_wal_redaction_and_aggregations(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "request_history.db"
    store = RequestHistoryStore(db_path)

    row1 = store.record(
        channel="slack",
        user_id="hong",
        display_name="홍길동 과장",
        role="master",
        event_kind="agent",
        prompt="오늘 일간 보고 작성해줘 token=xoxb-12345-secret-abc",
        profile_name="daily",
        model="gemini-4-hydrogen-low",
        status="success",
        duration_seconds=4.2,
        num_turns=2,
        input_tokens=12000,
        output_tokens=350,
        thinking_tokens=80,
        cache_read_tokens=4000,
        total_tokens=12350,
        is_estimated=False,
        response_preview="완료했습니다 bot=1234567:ABCDEFGHIJKLMNOPQRSTUV",
    )
    row2 = store.record(
        channel="slack",
        user_id="kim",
        display_name="김영희 대리",
        role="user",
        event_kind="agent",
        prompt="업무 이력 등록",
        profile_name="worklog",
        model="gemini-4-hydrogen-low",
        status="success",
        duration_seconds=2.1,
        input_tokens=estimate_tokens("업무 이력 등록"),
        output_tokens=estimate_tokens("등록 완료"),
        total_tokens=estimate_tokens("업무 이력 등록") + estimate_tokens("등록 완료"),
        is_estimated=True,
    )
    store.record(
        channel="slack",
        user_id="kim",
        display_name="김영희 대리",
        role="user",
        event_kind="builtin_command",
        command_name="status",
        prompt="!상태",
        status="success",
        is_estimated=False,
    )
    assert row1 >= 1 and row2 > row1

    report_all = store.query_history(period="all", limit=10)
    assert report_all["ok"] is True
    assert report_all["summary"]["total_requests"] == 3
    assert report_all["summary"]["agent_requests"] == 2
    assert report_all["summary"]["command_requests"] == 1
    assert report_all["summary"]["actual_token_records"] == 1
    assert report_all["summary"]["estimated_token_records"] == 1
    assert report_all["summary"]["total_tokens"] >= 12350
    assert len(report_all["by_user"]) == 2

    # Ensure tokens are redacted
    prompts_joined = "\n".join(str(r["prompt"]) + str(r.get("response_preview") or "") for r in report_all["recent"])
    assert "xoxb-" not in prompts_joined
    assert "1234567:ABCDEFG" not in prompts_joined
    assert "[REDACTED_SLACK_TOKEN]" in prompts_joined
    assert "[REDACTED_TG_TOKEN]" in prompts_joined

    # User-filtered query
    kim_only = store.query_history(user_id="kim", period="all")
    assert kim_only["summary"]["total_requests"] == 2
    assert all(r["user_id"] == "kim" for r in kim_only["recent"])
    assert sanitize_history_text("abc xoxp-999-test-123") == "abc [REDACTED_SLACK_TOKEN]"


def test_parse_agy_stream_line_and_resolve_usage() -> None:
    init_ev = parse_agy_stream_line(
        json.dumps(
            {
                "event": "init",
                "conversation_id": "conv-1",
                "init": {"model": "gemini-4-hydrogen-low"},
            }
        )
    )
    assert init_ev is not None
    assert init_ev["model"] == "gemini-4-hydrogen-low"

    step_ev = parse_agy_stream_line(
        json.dumps(
            {
                "event": "step_update",
                "conversation_id": "conv-1",
                "step_update": {
                    "step_type": "agent_response",
                    "state": "DONE",
                    "text_delta": "ok",
                    "usage": {"input_tokens": 500, "output_tokens": 20, "total_tokens": 520},
                },
            }
        )
    )
    assert step_ev is not None
    assert step_ev["usage"]["total_tokens"] == 520

    res_ev = parse_agy_stream_line(
        json.dumps(
            {
                "event": "result",
                "conversation_id": "conv-1",
                "result": {
                    "status": "SUCCESS",
                    "response": "ok",
                    "duration_seconds": 1.5,
                    "num_turns": 2,
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 40,
                        "thinking_tokens": 12,
                        "cache_read_tokens": 200,
                        "total_tokens": 1040,
                    },
                },
            }
        )
    )
    assert res_ev is not None
    assert res_ev["num_turns"] == 2
    assert res_ev["usage"]["total_tokens"] == 1040

    # Fallback estimation when no usage emitted
    est_usage, is_est = AgyCliBackend._resolve_usage(
        result_usage=None,
        step_usages=[],
        input_text="오늘 일간 보고 작성해줘",
        output_text="작성 완료했습니다.",
    )
    assert is_est is True
    assert est_usage["total_tokens"] > 0


def test_daily_vs_report_profile_routing_and_gateway_history_command(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    preg = AgentProfileRegistry.from_config(cfg)

    p_daily, _, r_daily = preg.resolve_for_prompt("오늘 일간 보고 작성해줘")
    assert p_daily.name == "daily"
    assert p_daily.model == "gemini-4-hydrogen-low"
    assert r_daily == "auto_keyword"

    p_daily_bang, cleaned_daily, r_daily_bang = preg.resolve_for_prompt("!일간 어제 일간 보고 보여줘")
    assert p_daily_bang.name == "daily"
    assert cleaned_daily == "어제 일간 보고 보여줘"
    assert r_daily_bang == "explicit"

    p_weekly, _, r_weekly = preg.resolve_for_prompt("이번 주간 보고 요약해줘")
    assert p_weekly.name == "report"
    assert p_weekly.model == "gemini-4-neon-medium"
    assert r_weekly == "auto_keyword"

    # Gateway history tracking & !이력 RBAC
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="hong",
            display_name="홍길동 과장",
            role=ROLE_MASTER,
            channels={"slack": "U_HONG"},
            default_channel="slack",
        )
    )
    reg.upsert_user(
        UserProfile(
            user_id="kim",
            display_name="김영희 대리",
            role=ROLE_USER,
            channels={"slack": "U_KIM"},
            default_channel="slack",
        )
    )

    class _MemAdapter:
        channel_name = "slack"

        def __init__(self) -> None:
            self.sent: list[tuple[str, str]] = []

        def send_message(self, text: str, target_id: str | None = None, blocks: Any = None) -> SendResult:
            self.sent.append((str(target_id or ""), text))
            return SendResult(ok=True, channel="slack", target_id=str(target_id or ""), message_id=f"m-{len(self.sent)}")

        def send_long_message(self, text: str, target_id: str | None = None) -> list[SendResult]:
            self.sent.append((str(target_id or ""), text))
            return [SendResult(ok=True, channel="slack", target_id=str(target_id or ""), message_id=f"m-{len(self.sent)}")]

        def edit_message(self, chat_id: str, message_id: str | None, text: str) -> bool:
            return True

        def delete_message(self, chat_id: str, message_id: str | None) -> bool:
            return True

        def clear_approval_buttons(self, chat_id: str, message_id: str | None) -> None:
            return None

        def answer_callback(self, callback_id: str, text: str | None = None) -> None:
            return None

    class _UsageBackend:
        def run_task(
            self,
            prompt: str,
            conversation_id: str | None = None,
            on_progress: Any = None,
            cancel_event: Any = None,
            context: RequestContext | None = None,
            profile: Any = None,
        ) -> BridgeTaskResult:
            is_hong = context is not None and context.user_id == "hong"
            return BridgeTaskResult(
                ok=True,
                response=f"응답:{prompt}",
                conversation_id=f"conv-{context.user_id if context else 'x'}",
                duration_seconds=1.1,
                model=profile.model if profile else "gemini-4-carbon-low",
                num_turns=1,
                usage=(
                    {"input_tokens": 5000, "output_tokens": 200, "thinking_tokens": 10, "cache_read_tokens": 0, "total_tokens": 5200}
                    if is_hong
                    else None
                ),
                is_usage_estimated=not is_hong,
            )

    adapter = _MemAdapter()
    gw = AutomationGateway(
        cfg=cfg,
        adapters={"slack": adapter},
        backend=_UsageBackend(),
        registry=reg,
        broker=InteractionBroker(cfg.app_state_dir("interaction_broker")),
        progress_interval_seconds=0.0,
        profile_registry=preg,
    )
    gw.start_worker()
    try:
        gw.handle_event(IncomingMessage(channel="slack", external_user_id="U_HONG", chat_id="D_HONG", text="오늘 일간 보고 작성해줘"))
        gw.handle_event(IncomingMessage(channel="slack", external_user_id="U_KIM", chat_id="D_KIM", text="오늘 업무 이력 등록"))
        gw._get_or_create_worker_state("hong").task_queue.join()
        gw._get_or_create_worker_state("kim").task_queue.join()
    finally:
        gw.stop_worker(wait=True)

    # Non-master asking for another user's history must be blocked
    assert (
        gw.handle_event(
            IncomingMessage(channel="slack", external_user_id="U_KIM", chat_id="D_KIM", text="!이력 hong")
        )
        == "command_forbidden"
    )

    # Non-master asking for own history sees only kim's entry, not hong's
    assert (
        gw.handle_event(
            IncomingMessage(channel="slack", external_user_id="U_KIM", chat_id="D_KIM", text="!이력 오늘")
        )
        == "command_history"
    )
    kim_reply = adapter.sent[-1][1]
    assert "김영희 대리" not in kim_reply  # non-master skips [사용자별 집계]
    assert "5,200" not in kim_reply
    assert "오늘 업무 이력 등록" in kim_reply

    # Master asking !이력 sees both hong and kim aggregates
    assert (
        gw.handle_event(
            IncomingMessage(channel="slack", external_user_id="U_HONG", chat_id="D_HONG", text="!이력 오늘")
        )
        == "command_history"
    )
    hong_reply = adapter.sent[-1][1]
    assert "홍길동 과장" in hong_reply
    assert "김영희 대리" in hong_reply
    assert "5,200" in hong_reply


def test_daily_report_auto_broadcast_and_channel_discovery(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, daily_channel="C_DAILY_SHARE")
    # Seed catalog & storage_state
    state_dir = cfg.app_state_dir("daouoffice")
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "storage_state.json").write_text(
        json.dumps({"cookies": [{"name": "GOSSOcookie", "value": "x", "domain": "watchtek.daouoffice.com"}]}),
        encoding="utf-8",
    )
    catalog = build_catalog_from_api_payloads(
        applet_id="1518763437272985600",
        base_payload=_sample_base(),
        fields_payload=_sample_fields(),
        session_payload=_sample_session(),
        collab_docs=_sample_collab_docs(),
    )
    save_catalog(state_dir / "worklog_catalog.json", catalog)

    class _ApiClient:
        def __init__(self) -> None:
            self.docs: dict[str, dict[str, Any]] = {}
            self.posts = 0
            self.puts = 0

        def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            did = path.rsplit("/", 1)[-1]
            return {"data": self.docs[did]}

        def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
            self.posts += 1
            did = f"doc-{self.posts}"
            self.docs[did] = {"id": did, "appletId": "1518763437272985600", "values": payload["values"]}
            return {"code": "200", "data": {"id": did}}

        def put_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
            self.puts += 1
            did = path.rsplit("/", 1)[-1]
            self.docs[did] = payload
            return {"code": "200", "data": {"id": did}}

    class _FakeChannel:
        def __init__(self) -> None:
            self.sent: list[str] = []

        def request_approval(self, summary: str, timeout_seconds: int = 300) -> ApprovalResult:
            return ApprovalResult(ok=True, approved=True, decision="approved", request_id="ok")

        def send_message(self, text: str) -> SendResult:
            self.sent.append(text)
            return SendResult(ok=True, channel="slack", target_id="D_M", message_id="1")

    broadcasts: list[tuple[str, str]] = []
    api = _ApiClient()
    ch = _FakeChannel()
    svc = DaouOfficeWorklogService(
        cfg,
        api_client=api,
        channel=ch,
        broadcast_sender=lambda ch_id, msg: broadcasts.append((ch_id, msg)),
    )

    # 1. Regular worklog -> must NOT broadcast
    d_reg = svc.draft_worklogs(
        [{"title": "정기 보안 점검", "category": "내부 업무", "sub_category": "일반 회의", "work_date": "2026-12-10", "content": "회의 완료"}]
    )
    res_reg = svc.submit_worklog_draft(d_reg["draft_id"])
    assert res_reg["ok"] is True
    assert "daily_report_share" not in res_reg
    assert broadcasts == []

    # 2. Daily report create -> MUST broadcast
    d_daily = svc.draft_worklogs(
        [
            {
                "title": "[계획] 일간 업무 보고",
                "category": "내부 업무",
                "sub_category": "정기 보고서",
                "work_date": "2026-12-10",
                "content": "[진행 업무]\n1. 통합 검증\n- 모듈A 100%",
                "planned_next_items": [{"title": "내부 업무", "detail": "후속 작업", "goal_status": "진행중"}],
            }
        ]
    )
    res_daily = svc.submit_worklog_draft(d_daily["draft_id"])
    assert res_daily["ok"] is True
    assert res_daily["daily_report_share"] == {"shared": True, "channel_id": "C_DAILY_SHARE"}
    assert len(broadcasts) == 1
    assert "DX파트 일간 업무 보고" in broadcasts[0][1]
    assert "모듈A 100%" in broadcasts[0][1]

    # 3. Daily report update -> MUST broadcast update
    created_doc_id = res_daily["created_docs"][0]["doc_id"]
    d_upd = svc.draft_update_worklog(created_doc_id, {"content": "[진행 업무]\n1. 통합 검증\n- 모듈A 100%, 모듈B 50%"})
    res_upd = svc.submit_worklog_draft(d_upd["draft_id"])
    assert res_upd["ok"] is True
    assert res_upd["daily_report_share"] == {"shared": True, "channel_id": "C_DAILY_SHARE"}
    assert len(broadcasts) == 2
    assert "업데이트" in broadcasts[1][1]
    assert "모듈B 50%" in broadcasts[1][1]

    # 4. Broadcast failure must NOT abort DaouOffice submission
    def _failing_sender(ch_id: str, msg: str) -> None:
        raise ChannelError("channel_not_found")

    svc_fail = DaouOfficeWorklogService(
        cfg,
        api_client=api,
        channel=ch,
        broadcast_sender=_failing_sender,
    )
    d_daily2 = svc_fail.draft_worklogs(
        [
            {
                "title": "[계획] 일간 업무 보고",
                "category": "내부 업무",
                "sub_category": "정기 보고서",
                "work_date": "2026-12-11",
                "content": "본문",
                "planned_next_items": [{"title": "내부 업무", "detail": "후속", "goal_status": "진행중"}],
            }
        ]
    )
    res_fail_share = svc_fail.submit_worklog_draft(d_daily2["draft_id"])
    assert res_fail_share["ok"] is True
    assert res_fail_share["daily_report_share"]["shared"] is False

    # 5. discover_slack_channels filter & pagination
    class _WebStub:
        def conversations_list(self, **kwargs: Any) -> dict[str, Any]:
            if not kwargs.get("cursor"):
                return {
                    "channels": [{"id": "C1", "name": "dx-daily-report", "is_private": False, "is_member": True, "num_members": 6}],
                    "response_metadata": {"next_cursor": "p2"},
                }
            return {
                "channels": [{"id": "C2", "name": "general", "is_private": False, "is_member": False, "num_members": 20}],
                "response_metadata": {"next_cursor": ""},
            }

    ch_info = discover_slack_channels("xoxb-test", query="dx", web_client=_WebStub())
    assert ch_info["channels"] == [
        {"id": "C1", "name": "dx-daily-report", "is_private": False, "is_member": True, "num_members": 6}
    ]


def test_mcp_bot_usage_history_rbac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import src.mcp_server as mcp_server

    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(user_id="hong", display_name="홍길동 과장", role=ROLE_MASTER, channels={"slack": "U1"})
    )
    reg.upsert_user(
        UserProfile(user_id="kim", display_name="김영희 대리", role=ROLE_USER, channels={"slack": "U2"})
    )
    store = RequestHistoryStore(cfg.history_db_path)
    store.record(
        channel="slack", user_id="hong", display_name="홍길동 과장", role="master",
        event_kind="agent", prompt="A", status="success", total_tokens=100, is_estimated=False,
    )
    store.record(
        channel="slack", user_id="kim", display_name="김영희 대리", role="user",
        event_kind="agent", prompt="B", status="success", total_tokens=50, is_estimated=True,
    )

    monkeypatch.setattr(mcp_server, "load_config", lambda: cfg)

    monkeypatch.setenv("MY_AUTOMATION_USER_ID", "kim")
    assert mcp_server.bot_usage_history(period="all", user_id="hong")["permission_denied"] is True
    kim_hist = mcp_server.bot_usage_history(period="all")
    assert kim_hist["ok"] is True
    assert kim_hist["summary"]["total_requests"] == 1
    assert kim_hist["summary"]["total_tokens"] == 50

    monkeypatch.setenv("MY_AUTOMATION_USER_ID", "hong")
    all_hist = mcp_server.bot_usage_history(period="all")
    assert all_hist["ok"] is True
    assert all_hist["summary"]["total_requests"] == 2
    assert all_hist["summary"]["total_tokens"] == 150
