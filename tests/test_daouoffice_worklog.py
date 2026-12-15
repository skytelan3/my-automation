"""Unit tests for DaouOffice worklog catalog cache and team worklog query service."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from src.apps.daouoffice.catalog import (
    FIELD_ASSIGNEES,
    FIELD_CATEGORY,
    FIELD_CONTENT,
    FIELD_HOURS,
    FIELD_KEYWORD,
    FIELD_PLAN_DETAILS,
    FIELD_PLAN_HOURS,
    FIELD_PLAN_STATUS,
    FIELD_PLAN_TITLES,
    FIELD_PROGRESS,
    FIELD_REQ_DEPTS,
    FIELD_REQ_USERS,
    FIELD_STATUS,
    FIELD_TITLE,
    FIELD_WORK_DATE,
    FIELD_WORK_TYPE,
    build_catalog_from_api_payloads,
    load_catalog,
    resolve_members,
    save_catalog,
    search_contacts,
    summarize_catalog,
)
from src.apps.daouoffice.worklog import (
    DaouOfficeSessionExpiredError,
    DaouOfficeWorklogService,
    _is_routine_plan_item,
    resolve_date_range,
)
from src.core.config import AppConfig
from src.core.telegram import ApprovalResult, TelegramSendResult


def _make_cfg(tmp_path: Path) -> AppConfig:
    tmp_path.mkdir(parents=True, exist_ok=True)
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


def _sample_session() -> dict[str, Any]:
    return {
        "data": {
            "id": "1001",
            "name": "홍길동",
            "position": "과장",
            "loginId": "hong",
        }
    }


def _sample_base() -> dict[str, Any]:
    return {
        "data": {
            "id": "1518763437272985600",
            "name": "115. 연구개발기획실 DX파트 업무이력관리",
            "admins": [
                {
                    "id": "9000",
                    "name": "임원A",
                    "position": "상무",
                    "fullName": "임원A 상무",
                    "deptId": "90",
                    "deptName": "연구개발 기획실,임원",
                },
                {
                    "id": "1001",
                    "name": "홍길동",
                    "position": "과장",
                    "fullName": "홍길동 과장",
                    "deptId": "10",
                    "deptName": "DX파트",
                },
                {
                    "id": "1002",
                    "name": "김영희",
                    "position": "대리",
                    "fullName": "김영희 대리",
                    "deptId": "10",
                    "deptName": "DX파트",
                },
            ],
        }
    }


def _sample_fields() -> dict[str, Any]:
    return {
        "data": [
            {
                "cid": FIELD_CATEGORY,
                "label": "업무구분",
                "fieldType": "radio",
                "valueType": "SELECT",
                "properties": {"required": True},
                "options": [
                    {"value": -999, "displayText": "선택안함"},
                    {"value": 0, "displayText": "통합 검증 업무"},
                    {"value": 1, "displayText": "유관 부서 협업 검증"},
                    {"value": 5, "displayText": "내부 업무"},
                ],
            },
            {
                "cid": "_t6fdejqc0",
                "label": "통합 검증 업무 구분",
                "fieldType": "radio",
                "valueType": "SELECT",
                "properties": {"required": True},
                "options": [
                    {"value": 0, "displayText": "선택안함"},
                    {"value": 3, "displayText": "베타 통합 검증(OS)"},
                    {"value": 12, "displayText": "미사용_테스트 환경 구축"},
                ],
            },
            {
                "cid": "_4imcyd3az",
                "label": "통합 검증 하위 업무 구분",
                "fieldType": "radio",
                "valueType": "SELECT",
                "properties": {"required": False},
                "options": [
                    {"value": -999, "displayText": "선택안함"},
                    {"value": 0, "displayText": "검증 계획 업무"},
                ],
            },
            {
                "cid": "_je5xz6khy",
                "label": "유관 부서 구분",
                "fieldType": "radio",
                "valueType": "SELECT",
                "properties": {"required": True},
                "options": [
                    {"value": 0, "displayText": "선택안함"},
                    {"value": 1, "displayText": "기술"},
                ],
            },
            {
                "cid": "_ujjx41uab",
                "label": "유관 부서 업무 구분",
                "fieldType": "radio",
                "valueType": "SELECT",
                "properties": {"required": False},
                "options": [
                    {"value": 1, "displayText": "일감 이관"},
                ],
            },
            {
                "cid": "_pw15689j9",
                "label": "내부 업무 구분",
                "fieldType": "radio",
                "valueType": "SELECT",
                "properties": {"required": True},
                "options": [
                    {"value": 0, "displayText": "선택안함"},
                    {"value": 1, "displayText": "일반 회의"},
                    {"value": 2, "displayText": "정기 보고서"},
                ],
            },
            {
                "cid": FIELD_STATUS,
                "label": "업무상태",
                "fieldType": "radio",
                "valueType": "SELECT",
                "properties": {"required": True},
                "options": [
                    {"value": 0, "displayText": "계획"},
                    {"value": 1, "displayText": "종료"},
                    {"value": 3, "displayText": "진행중"},
                ],
            },
            {
                "cid": FIELD_WORK_TYPE,
                "label": "근무 지원 형태",
                "fieldType": "radio",
                "valueType": "SELECT",
                "properties": {"required": False},
                "options": [
                    {"value": 0, "displayText": "사내근무"},
                    {"value": 3, "displayText": "원격"},
                ],
            },
            {
                "cid": FIELD_PLAN_STATUS,
                "label": "업무 목표 계획",
                "fieldType": "select",
                "valueType": "SELECT",
                "multiple": True,
                "properties": {"required": False},
                "options": [
                    {"value": -999, "displayText": "선택안함"},
                    {"value": 0, "displayText": "완료"},
                    {"value": 1, "displayText": "진행중"},
                ],
            },
        ]
    }


def _sample_collab_docs() -> list[dict[str, Any]]:
    return [
        {
            "id": "c1",
            "values": {
                FIELD_REQ_DEPTS: [{"id": "200", "name": "신속대응파트", "code": "W05"}],
                FIELD_REQ_USERS: [
                    {
                        "id": "5001",
                        "name": "박담당",
                        "position": "대리",
                        "fullName": "박담당 대리",
                        "deptId": "200",
                        "deptName": "신속대응파트",
                    }
                ],
            },
        }
    ]


class _FakeApiClient:
    def __init__(self, responses: dict[tuple[str, str], dict[str, Any]] | None = None) -> None:
        self._responses = responses or {}
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((path, params))
        if path.endswith("/docs") and params:
            key = (path, f"page={params.get('page')}|q={params.get('q')}")
            if key in self._responses:
                return self._responses[key]
        if (path, "") in self._responses:
            return self._responses[(path, "")]
        raise AssertionError(f"Unexpected API call: {path} params={params}")

    def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.posts.append((path, payload))
        doc_id = f"created-{len(self.posts)}"
        return {"code": "200", "message": "OK", "data": {"id": doc_id}}

    def delete_json(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if not hasattr(self, "deletes"):
            self.deletes: list[str] = []
        self.deletes.append(path)
        return {"code": "200", "message": "OK"}


class _FakeApprovalTelegram:
    def __init__(self, approval: ApprovalResult) -> None:
        self._approval = approval
        self.requests: list[str] = []
        self.sent_messages: list[str] = []

    def request_approval(self, summary: str, timeout_seconds: int = 300) -> ApprovalResult:
        self.requests.append(summary)
        return self._approval

    def send_message(self, text: str) -> TelegramSendResult:
        self.sent_messages.append(text)
        return TelegramSendResult(ok=True, chat_id=12345, message_id=99)


def test_resolve_date_range_variants() -> None:
    assert resolve_date_range("today", reference_date="2026-12-11") == ("20261211", "20261211")
    assert resolve_date_range("yesterday", reference_date="2026-12-11") == ("20261210", "20261210")
    assert resolve_date_range("week", reference_date="2026-12-11") == ("20261207", "20261213")
    assert resolve_date_range("last_week", reference_date="2026-12-11") == ("20261130", "20261206")
    assert resolve_date_range("month", reference_date="2026-12-11") == ("20261201", "20261231")
    assert resolve_date_range("last_month", reference_date="2026-01-15") == ("20251201", "20251231")
    assert resolve_date_range("custom", start_date="2026-12-01", end_date="2026-12-05") == (
        "20261201",
        "20261205",
    )

    with pytest.raises(ValueError):
        resolve_date_range("custom", start_date="2026-12-10", end_date="2026-12-01")
    with pytest.raises(ValueError):
        resolve_date_range("bad_period")


def test_catalog_build_search_and_preserve_existing_contacts() -> None:
    existing = {
        "contacts": [
            {
                "id": "5999",
                "name": "수동담당",
                "position": "과장",
                "full_name": "수동담당 과장",
                "dept_id": "201",
                "dept_name": "개발팀",
                "login_id": None,
            }
        ],
        "departments": [{"id": "201", "name": "개발팀", "code": "DEV"}],
    }
    catalog = build_catalog_from_api_payloads(
        applet_id="1518763437272985600",
        base_payload=_sample_base(),
        fields_payload=_sample_fields(),
        session_payload=_sample_session(),
        collab_docs=_sample_collab_docs(),
        existing_catalog=existing,
    )

    assert catalog["me"]["id"] == "1001"
    dx_members = resolve_members(catalog)
    assert [m["name"] for m in dx_members] == ["홍길동", "김영희"]
    assert resolve_members(catalog, ["김영희"])[0]["id"] == "1002"

    # Active options exclude 선택안함 and 미사용_
    cat_summary = summarize_catalog(catalog, section="categories")
    os_opts = [
        o["label"]
        for c in cat_summary["categories"]
        if c["value"] == "0"
        for sf in c["sub_fields"]
        if sf["cid"] == "_t6fdejqc0"
        for o in sf["options"]
    ]
    assert os_opts == ["베타 통합 검증(OS)"]

    # Both newly harvested and existing contacts exist
    assert len(search_contacts(catalog, "박담당")) == 1
    assert len(search_contacts(catalog, "수동담당")) == 1
    assert len(search_contacts(catalog, "신속대응")) == 1


def test_sync_and_query_team_worklogs_with_pagination_and_details(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    applet_id = "1518763437272985600"
    expected_q = f"{FIELD_ASSIGNEES}:(1001 1002) AND {FIELD_WORK_DATE}:[20261211 TO 20261211]"

    doc_1 = {
        "id": "d1",
        "values": {
            "creator": {"id": "1001", "fullName": "홍길동 과장"},
            FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
            FIELD_WORK_DATE: "20261211",
            FIELD_TITLE: "[계획] 일간 업무 보고",
            FIELD_KEYWORD: "일간 업무 보고",
            FIELD_CATEGORY: 5,
            "_pw15689j9": 2,
            FIELD_STATUS: 1,
            FIELD_HOURS: 0.5,
            FIELD_WORK_TYPE: 0,
        },
    }
    doc_2 = {
        "id": "d2",
        "values": {
            "creator": {"id": "1001", "fullName": "홍길동 과장"},
            FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
            FIELD_WORK_DATE: "20261211",
            FIELD_TITLE: "OS 검증",
            FIELD_CATEGORY: 0,
            "_t6fdejqc0": 3,
            FIELD_STATUS: 3,
            FIELD_PROGRESS: 60,
            FIELD_HOURS: 1.6,
            FIELD_WORK_TYPE: 0,
        },
    }

    fake_client = _FakeApiClient(
        {
            ("/gw/api/user/session", ""): _sample_session(),
            (f"/gw/api/works/applets/{applet_id}/base", ""): _sample_base(),
            (f"/gw/api/works/applets/{applet_id}/fields", ""): _sample_fields(),
            (f"/gw/api/works/applets/{applet_id}/docs", f"page=0|q={FIELD_CATEGORY}:1"): {
                "data": _sample_collab_docs(),
                "page": {"lastPage": True},
            },
            (f"/gw/api/works/applets/{applet_id}/docs", "page=0|q=None"): {
                "data": [doc_1, doc_2],
                "page": {"lastPage": True},
            },
            (f"/gw/api/works/applets/{applet_id}/docs", f"page=0|q={expected_q}"): {
                "data": [doc_1],
                "page": {"lastPage": False},
            },
            (f"/gw/api/works/applets/{applet_id}/docs", f"page=1|q={expected_q}"): {
                "data": [doc_2],
                "page": {"lastPage": True},
            },
            (f"/gw/api/works/applets/{applet_id}/docs/d1", ""): {
                "data": {
                    "id": "d1",
                    "values": {
                        FIELD_CONTENT: "[진행 업무]\n- 보고서\n[예정 업무]\n- 다음 작업",
                        FIELD_PLAN_TITLES: ["내부 업무"],
                        FIELD_PLAN_DETAILS: ["고객 지원 포털 개선"],
                        FIELD_PLAN_HOURS: [1.5],
                        FIELD_PLAN_STATUS: [1],
                    },
                }
            },
            (f"/gw/api/works/applets/{applet_id}/docs/d2", ""): {
                "data": {
                    "id": "d2",
                    "values": {
                        FIELD_CONTENT: "OS 베타 검증 수행",
                    },
                }
            },
        }
    )

    svc = DaouOfficeWorklogService(cfg, api_client=fake_client, applet_id=applet_id)
    sync_res = svc.sync_catalog(collab_scan_pages=1)
    assert sync_res["ok"] is True
    assert sync_res["counts"]["dx_members"] == 2
    assert sync_res["counts"]["contacts"] == 1
    assert sync_res["counts"]["keyword_buckets"] >= 1
    assert svc.catalog_path.is_file()
    kw_info = svc.get_catalog_info(section="keywords", auto_sync=False)
    assert kw_info["ok"] is True
    assert any(
        any(tk["keyword"] == "일간 업무 보고" for tk in b["top_keywords"])
        for b in kw_info["keyword_buckets"]
    )

    res = svc.get_team_worklogs(period="today", reference_date="2026-12-11")
    assert res["ok"] is True
    assert res["details_included"] is True
    assert res["total_docs"] == 2
    assert res["total_hours"] == 2.1
    assert res["missing_members"] == ["김영희 대리"]
    assert res["by_category"]["내부 업무"]["total_hours"] == 0.5
    assert res["by_category"]["통합 검증 업무"]["total_hours"] == 1.6

    hong_bucket = next(m for m in res["by_member"] if m["name"] == "홍길동")
    assert hong_bucket["doc_count"] == 2
    assert hong_bucket["total_hours"] == 2.1
    plan_item = next(i for i in hong_bucket["items"] if i["id"] == "d1")
    assert plan_item["is_plan"] is True
    assert "고객 지원 포털 개선" in plan_item["planned_next_items"][0]["detail"]
    assert plan_item["planned_next_items"][0]["goal_status"] == "진행중"


def test_session_expired_error_when_storage_state_missing(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    svc = DaouOfficeWorklogService(cfg)
    save_catalog(
        svc.catalog_path,
        build_catalog_from_api_payloads(
            applet_id=svc.applet_id,
            base_payload=_sample_base(),
            fields_payload=_sample_fields(),
            session_payload=_sample_session(),
            collab_docs=[],
        ),
    )

    with pytest.raises(DaouOfficeSessionExpiredError):
        svc.get_team_worklogs(period="today", reference_date="2026-12-11")


def _seed_service_with_catalog(
    tmp_path: Path,
    api_client: _FakeApiClient | None = None,
    telegram: _FakeApprovalTelegram | None = None,
) -> DaouOfficeWorklogService:
    cfg = _make_cfg(tmp_path)
    svc = DaouOfficeWorklogService(
        cfg,
        api_client=api_client or _FakeApiClient(),
        telegram=telegram,
    )
    save_catalog(
        svc.catalog_path,
        build_catalog_from_api_payloads(
            applet_id=svc.applet_id,
            base_payload=_sample_base(),
            fields_payload=_sample_fields(),
            session_payload=_sample_session(),
            collab_docs=_sample_collab_docs(),
        ),
    )
    return svc


def test_draft_worklogs_batch_collab_and_plan_prefix(tmp_path: Path) -> None:
    svc = _seed_service_with_catalog(tmp_path)

    draft = svc.draft_worklogs(
        [
            {
                "title": "내부 보안 개발 회의",
                "category": "내부 업무",
                "sub_category": "일반 회의",
                "hours": 3,
                "status": "종료",
                "work_date": "2026-12-13",
                "content": "엔진개발실 통신구간 암호화 제의 논의\n금요일 후속 회의 예정",
            },
            {
                "title": "베타 통합 검증 규격 산정",
                "category": "통합 검증 업무",
                "sub_category": "베타 통합 검증(OS)",
                "sub_category_2": "검증 계획 업무",
                "hours": 2.5,
                "status": "진행중",
                "work_date": "2026-12-13",
                "content": "디스크 규격산정 보고서 작성 진행 중",
            },
            {
                "title": "기술지원 일감 이관",
                "category": "유관 부서 협업 검증",
                "sub_category": "기술",
                "sub_category_2": "일감 이관",
                "hours": 0.5,
                "requester_names": ["박담당"],
                "req_note": "패치 문의",
                "content": "신속대응파트 패치 일감 이관 처리",
            },
            {
                "title": "일간 업무 보고",
                "category": "내부 업무",
                "sub_category": "정기 보고서",
                "hours": 0.5,
                "content": "[진행 업무]\n1. 보안 회의\n\n[예정 업무]\n1. 규격 산정",
                "planned_next_items": [
                    {
                        "title": "베타 통합 검증(OS)",
                        "detail": "디스크 규격산정 보고서 완료",
                        "expected_hours": 2.0,
                    }
                ],
            },
        ]
    )

    assert draft["ok"] is True
    assert draft["status"] == "pending"
    assert draft["item_count"] == 4
    assert draft["total_hours"] == 6.5
    assert len(draft["warnings"]) == 1  # item 2 is 진행중 without progress

    stored = svc._load_drafts()[draft["draft_id"]]
    p0, p1, p2, p3 = stored["payloads"]
    assert p0["values"][FIELD_CATEGORY] == "5"
    assert p0["values"]["_pw15689j9"] == "1"
    assert p1["values"][FIELD_CATEGORY] == "0"
    assert p1["values"]["_t6fdejqc0"] == "3"
    assert p1["values"]["_4imcyd3az"] == "0"
    assert p2["values"][FIELD_REQ_USERS][0]["id"] == "5001"
    assert p2["values"][FIELD_REQ_DEPTS][0]["name"] == "신속대응파트"
    assert p3["values"][FIELD_TITLE] == "[계획] 일간 업무 보고"
    assert p3["values"][FIELD_PLAN_TITLES] == ["베타 통합 검증(OS)"]
    assert p3["values"][FIELD_PLAN_DETAILS] == ["디스크 규격산정 보고서 완료"]
    assert p3["values"][FIELD_PLAN_HOURS] == [2.0]
    assert p3["values"][FIELD_PLAN_STATUS] == ["1"]

    # Validation checks
    with pytest.raises(ValueError, match="하위 구분"):
        svc.draft_worklogs([{"title": "누락", "category": "내부 업무", "content": "x"}])
    with pytest.raises(ValueError, match="찾을 수 없습니다"):
        svc.draft_worklogs(
            [
                {
                    "title": "협업",
                    "category": "유관 부서 협업 검증",
                    "sub_category": "기술",
                    "requester_names": ["없는사람"],
                    "content": "x",
                }
            ]
        )


def test_submit_worklog_draft_approval_reject_and_timeout(tmp_path: Path) -> None:
    # 1. Approved -> POSTs items, prevents duplicate submit
    api_ok = _FakeApiClient()
    tg_ok = _FakeApprovalTelegram(
        ApprovalResult(ok=True, approved=True, decision="approved", request_id="r1")
    )
    svc_ok = _seed_service_with_catalog(tmp_path, api_client=api_ok, telegram=tg_ok)
    draft = svc_ok.draft_worklogs(
        [
            {
                "title": "보안 회의",
                "category": "내부 업무",
                "sub_category": "일반 회의",
                "hours": 3,
                "content": "회의 내용",
            },
            {
                "title": "규격 산정",
                "category": "통합 검증 업무",
                "sub_category": "베타 통합 검증(OS)",
                "hours": 2.5,
                "status": "진행중",
                "progress": 50,
                "content": "보고서 작성",
            },
        ]
    )
    submit_res = svc_ok.submit_worklog_draft(draft["draft_id"])
    assert submit_res["ok"] is True
    assert submit_res["approved"] is True
    assert submit_res["submitted_count"] == 2
    assert len(api_ok.posts) == 2
    assert len(tg_ok.sent_messages) == 1
    assert "created-1" in (submit_res["created_docs"][0]["doc_url"] or "")

    dup_res = svc_ok.submit_worklog_draft(draft["draft_id"])
    assert dup_res["ok"] is False
    assert dup_res["decision"] == "already_submitted"
    assert len(api_ok.posts) == 2

    # 2. Rejected -> zero POSTs, draft marked rejected
    api_rej = _FakeApiClient()
    tg_rej = _FakeApprovalTelegram(
        ApprovalResult(ok=True, approved=False, decision="rejected", request_id="r2")
    )
    svc_rej = _seed_service_with_catalog(tmp_path / "rej", api_client=api_rej, telegram=tg_rej)
    d_rej = svc_rej.draft_worklogs(
        [{"title": "A", "category": "내부 업무", "sub_category": "일반 회의", "content": "B"}]
    )
    res_rej = svc_rej.submit_worklog_draft(d_rej["draft_id"])
    assert res_rej["ok"] is False
    assert res_rej["decision"] == "rejected"
    assert api_rej.posts == []
    assert svc_rej._load_drafts()[d_rej["draft_id"]]["status"] == "rejected"

    # 3. Timeout -> zero POSTs, draft stays pending
    api_to = _FakeApiClient()
    tg_to = _FakeApprovalTelegram(
        ApprovalResult(ok=False, approved=False, decision="timeout", timed_out=True, error="시간 초과")
    )
    svc_to = _seed_service_with_catalog(tmp_path / "to", api_client=api_to, telegram=tg_to)
    d_to = svc_to.draft_worklogs(
        [{"title": "A", "category": "내부 업무", "sub_category": "일반 회의", "content": "B"}]
    )
    res_to = svc_to.submit_worklog_draft(d_to["draft_id"])
    assert res_to["ok"] is False
    assert res_to["decision"] == "timeout"
    assert api_to.posts == []
    assert svc_to._load_drafts()[d_to["draft_id"]]["status"] == "pending"


def test_draft_and_submit_update_worklog_with_category_change_and_rbac(
    tmp_path: Path,
) -> None:
    from src.core.authz import PermissionDeniedError
    from src.core.identity import ROLE_USER, RequestContext

    class _UpdateApiClient:
        def __init__(self, doc_map: dict[str, dict[str, Any]]) -> None:
            self._doc_map = doc_map
            self.puts: list[tuple[str, dict[str, Any]]] = []

        def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            doc_id = path.rsplit("/", 1)[-1]
            return {"data": self._doc_map[doc_id]}

        def put_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
            self.puts.append((path, payload))
            return {"data": {"id": payload.get("id")}}

    existing_doc = {
        "appletId": "1518763437272985600",
        "id": "doc-upd-1",
        "subFormId": None,
        "titleCid": "_t4p7n0vym",
        "privateFlag": False,
        "values": {
            FIELD_TITLE: "#12345 보안 점검",
            FIELD_KEYWORD: None,
            FIELD_CATEGORY: "1",
            "_je5xz6khy": "2",
            "_ujjx41uab": None,
            FIELD_STATUS: "1",
            FIELD_PROGRESS: None,
            FIELD_HOURS: 0.5,
            FIELD_WORK_DATE: "20261213",
            FIELD_WORK_TYPE: "0",
            FIELD_ASSIGNEES: [{"id": "1001", "name": "홍길동", "fullName": "홍길동 과장"}],
            FIELD_CONTENT: "#12345 보안 점검 내용",
        },
    }
    other_doc = {
        "appletId": "1518763437272985600",
        "id": "doc-other-1",
        "values": {
            FIELD_TITLE: "타인 업무",
            FIELD_CATEGORY: "5",
            "_pw15689j9": "1",
            FIELD_STATUS: "1",
            FIELD_HOURS: 1.0,
            FIELD_WORK_DATE: "20261213",
            FIELD_WORK_TYPE: "0",
            FIELD_ASSIGNEES: [{"id": "1002", "name": "김영희", "fullName": "김영희 대리"}],
            FIELD_CONTENT: "내용",
        },
    }

    api = _UpdateApiClient({"doc-upd-1": existing_doc, "doc-other-1": other_doc})
    tg = _FakeApprovalTelegram(
        ApprovalResult(ok=True, approved=True, decision="approved", request_id="r-upd")
    )
    svc = _seed_service_with_catalog(tmp_path / "master", api_client=api, telegram=tg)

    upd_draft = svc.draft_update_worklog(
        "doc-upd-1",
        {
            "category": "내부 업무",
            "sub_category": "일반 회의",
            "keyword": "회의",
            "hours": 1.0,
        },
    )
    assert upd_draft["ok"] is True
    assert upd_draft["action"] == "update"
    changed_fields = {c["field"] for c in upd_draft["changes"]}
    assert {"category", "sub_categories", "keyword", "hours"} <= changed_fields

    # Category switched from 1 -> 5 so old _je5xz6khy must be cleared to None
    saved_draft = svc._load_drafts()[upd_draft["draft_id"]]
    assert saved_draft["put_payload"]["values"]["_je5xz6khy"] is None
    assert saved_draft["put_payload"]["values"]["_pw15689j9"] == "1"

    submitted = svc.submit_worklog_draft(upd_draft["draft_id"])
    assert submitted["ok"] is True
    assert submitted["action"] == "update"
    assert len(api.puts) == 1
    assert api.puts[0][0].endswith("/docs/doc-upd-1")

    # Non-master user cannot edit another member's doc, but CAN edit their own doc
    kim_ctx = RequestContext(
        user_id="kim",
        role=ROLE_USER,
        channel="slack",
        reply_target="D_KIM",
        daouoffice_member_id="1002",
        daouoffice_name="김영희",
    )
    kim_svc = DaouOfficeWorklogService(
        svc.cfg,
        api_client=api,
        channel=_FakeApprovalTelegram(
            ApprovalResult(ok=True, approved=False, decision="rejected", request_id="r-rej")
        ),
        context=kim_ctx,
    )
    with pytest.raises(PermissionDeniedError):
        kim_svc.draft_update_worklog("doc-upd-1", {"keyword": "수정시도"})

    kim_upd = kim_svc.draft_update_worklog("doc-other-1", {"keyword": "회의"})
    assert kim_upd["ok"] is True
    rej_res = kim_svc.submit_worklog_draft(kim_upd["draft_id"])
    assert rej_res["decision"] == "rejected"
    assert len(api.puts) == 1


class _DailyContextApiClient:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs
        self._by_id = {str(d["id"]): d for d in docs}

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if path.endswith("/docs"):
            return {"data": self._docs, "page": {"lastPage": True}}
        doc_id = path.rsplit("/", 1)[-1]
        if doc_id in self._by_id:
            return {"data": self._by_id[doc_id]}
        raise AssertionError(f"Unexpected path: {path}")


def test_get_daily_report_context_create_and_fallbacks(tmp_path: Path) -> None:
    from src.apps.daouoffice.catalog import FIELD_REMAINING

    docs = [
        {
            "id": "d-hong-1",
            "values": {
                FIELD_TITLE: "[계획] 베타 통합 검증(OS) - 규격 산정",
                FIELD_WORK_DATE: "20261210",
                FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
                FIELD_CATEGORY: 0,
                "_t6fdejqc0": 3,
                FIELD_STATUS: 3,
                FIELD_PROGRESS: 70.0,
                FIELD_HOURS: 4.0,
                FIELD_CONTENT: "규격 산정 진행\n지연 사유: 스크립트 수정 병행",
                FIELD_REMAINING: "모듈B 마무리 예정",
                FIELD_PLAN_TITLES: ["내부 업무 - 일반 회의", "통합 검증 업무 - 베타 통합 검증(OS)"],
                FIELD_PLAN_DETAILS: ["DX파트 일간 회의", "모듈B 100%"],
                FIELD_PLAN_HOURS: [0.5, 3.0],
                FIELD_PLAN_STATUS: [1, 1],
            },
        },
        {
            "id": "d-hong-2",
            "values": {
                FIELD_TITLE: "부서간 교차 검증 - 기술지원본부 1건",
                FIELD_WORK_DATE: "20261210",
                FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
                FIELD_CATEGORY: 1,
                "_je5xz6khy": 1,
                "_ujjx41uab": 1,
                FIELD_STATUS: 1,
                FIELD_HOURS: 0.5,
                FIELD_CONTENT: "#12345 조치 완료",
            },
        },
        {
            "id": "d-kim-1",
            "values": {
                FIELD_TITLE: "베타 통합 검증(OS) - 모듈A 검증",
                FIELD_WORK_DATE: "20261210",
                FIELD_ASSIGNEES: [{"id": "1002", "fullName": "김영희 대리"}],
                FIELD_CATEGORY: 0,
                "_t6fdejqc0": 3,
                FIELD_STATUS: 3,
                FIELD_PROGRESS: 50.0,
                FIELD_HOURS: 6.0,
                FIELD_CONTENT: "모듈A 검증 50%",
                FIELD_REMAINING: "모듈A 100% 완료 필요",
            },
        },
    ]
    svc = _seed_service_with_catalog(tmp_path, api_client=_DailyContextApiClient(docs))

    ctx = svc.get_daily_report_context(reference_date="2026-12-10")
    assert ctx["ok"] is True
    assert ctx["date"] == "2026-12-10"
    assert ctx["mode_suggestion"] == "create"
    assert ctx["existing_daily_reports"] == []
    assert ctx["total_worklog_docs"] == 3
    assert ctx["members_missing_plan"] == ["김영희 대리"]
    assert ctx["team_collab_summary"]["total"] == 1
    assert ctx["team_collab_summary"]["by_type"] == {"기술 / 일감 이관": 1}

    by_name = {m["full_name"]: m for m in ctx["by_member"]}
    hong = by_name["홍길동 과장"]
    assert hong["doc_count"] == 2
    assert hong["has_explicit_plan"] is True
    assert hong["routine_plans_excluded_count"] == 1
    assert len(hong["planned_next_items"]) == 1
    assert hong["planned_next_items"][0]["detail"] == "모듈B 100%"
    assert hong["collab_summary"] == {"기술 / 일감 이관": 1}

    kim = by_name["김영희 대리"]
    assert kim["doc_count"] == 1
    assert kim["has_explicit_plan"] is False
    assert len(kim["in_progress_fallback_candidates"]) == 1
    assert kim["in_progress_fallback_candidates"][0]["remaining"] == "모듈A 100% 완료 필요"

    ctx_with_routine = svc.get_daily_report_context(
        reference_date="2026-12-10", include_routine_plans=True
    )
    hong_all = {m["full_name"]: m for m in ctx_with_routine["by_member"]}["홍길동 과장"]
    assert len(hong_all["planned_next_items"]) == 2


def test_get_daily_report_context_detects_existing_report_for_update(tmp_path: Path) -> None:
    docs = [
        {
            "id": "rep-1",
            "values": {
                FIELD_TITLE: "[계획] 일간 업무 보고",
                FIELD_WORK_DATE: "20261210",
                FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
                FIELD_CATEGORY: 5,
                "_pw15689j9": 2,
                FIELD_STATUS: 1,
                FIELD_HOURS: 0.5,
                FIELD_CONTENT: "[진행 업무]\n1. 통합 검증\n- 모듈A 50%",
                FIELD_PLAN_TITLES: ["내부 업무"],
                FIELD_PLAN_DETAILS: ["보고서 보완"],
                FIELD_PLAN_STATUS: [1],
            },
        },
        {
            "id": "wl-1",
            "values": {
                FIELD_TITLE: "DX 파트 일간 회의",
                FIELD_WORK_DATE: "20261210",
                FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
                FIELD_CATEGORY: 5,
                "_pw15689j9": 1,
                FIELD_STATUS: 1,
                FIELD_HOURS: 0.5,
                FIELD_CONTENT: "DX 파트 일간 회의",
            },
        },
    ]
    svc = _seed_service_with_catalog(tmp_path, api_client=_DailyContextApiClient(docs))

    ctx = svc.get_daily_report_context(reference_date="2026-12-10")
    assert ctx["ok"] is True
    assert ctx["mode_suggestion"] == "update"
    assert len(ctx["existing_daily_reports"]) == 1
    assert ctx["existing_daily_reports"][0]["id"] == "rep-1"
    # Daily meeting stays in worklogs, while existing daily report is separated
    assert ctx["total_worklog_docs"] == 1
    hong = {m["full_name"]: m for m in ctx["by_member"]}["홍길동 과장"]
    assert [w["id"] for w in hong["worklogs"]] == ["wl-1"]


def test_report_profile_loads_daily_report_guidelines(tmp_path: Path) -> None:
    from src.core.profiles import AgentProfileRegistry

    project_root = Path(__file__).resolve().parents[1]
    cfg = AppConfig(
        project_dir=project_root,
        runtime_dir=tmp_path,
        state_dir=tmp_path / "state",
        gcp_project_id="test-project",
        gcp_credentials_path=tmp_path / "missing-sa.json",
        telegram_secret_name="telegram-bot-config",
        daouoffice_secret_name="daouoffice-credentials",
        daouoffice_login_url="https://watchtek.daouoffice.com/login",
    )
    reg = AgentProfileRegistry.from_config(cfg)
    report = reg.get_profile("report")
    assert report is not None
    assert "profiles/daily_report_guidelines.md" in report.instructions_files
    prompt = report.load_instructions(cfg=cfg)
    assert "daouoffice_get_daily_report_context" in prompt


def test_full_multiline_create_and_update_previews_no_truncation(tmp_path: Path) -> None:
    multiline_content = "\n".join(
        [
            "[진행 업무]",
            "1. 베타 통합 검증(OS)",
            "- 공통/설정 100%, SMS 70% (자동화 스크립트 수정 병행으로 지연) (담당자A)",
            "- NMS 85% (일감 3건 등록) (담당자B)",
            "2. 성능 검증",
            "- 서버 최소 사양 검증 100% — 750대 10GB 메모리 안정성 확인 완료 (담당자C, 담당자D)",
            "3. 실증 환경 배포 및 안정성 검증",
            "- 제품 배포 2건: 고객사A(SMS 증설), 고객사B(POC) (담당자D)",
            "4. 협업 검증",
            "- 기술 지원: 기능 문의 1건, 일감 이관 6건 (담당자D)",
        ]
    )
    assert len(multiline_content) > 250

    svc = _seed_service_with_catalog(tmp_path)
    draft = svc.draft_worklogs(
        [
            {
                "title": "일간 업무 보고",
                "category": "내부 업무",
                "sub_category": "정기 보고서",
                "keyword": "일간 업무 보고",
                "work_date": "2026-12-10",
                "due_date": "2026-12-11",
                "status": "진행중",
                "progress": 80,
                "hours": 1.5,
                "content": multiline_content,
                "remaining": "잔여 검증 항목 1건\n내일 오전 완료 예정",
                "planned_next_items": [
                    {
                        "title": "베타 통합 검증(OS)",
                        "detail": "NCM 컨피그 조회 검증 지원",
                        "expected_hours": 2.0,
                        "goal_status": "진행중",
                    },
                    {
                        "title": "내부 업무",
                        "detail": "고객 지원 포털 개선",
                        "goal_status": "진행중",
                    },
                ],
            }
        ]
    )
    preview = draft["telegram_preview"]
    assert "Keyword: 일간 업무 보고" in preview
    assert "상태: 진행중 (80%)" in preview
    assert "근무형태: 사내근무" in preview
    assert "완료예정일: 2026-12-11" in preview
    assert multiline_content in preview
    assert "잔여 검증 항목 1건\n내일 오전 완료 예정" in preview
    assert "1) 베타 통합 검증(OS) — NCM 컨피그 조회 검증 지원 (예상: 2.0H, 목표: 진행중)" in preview
    assert "2) 내부 업무 — 고객 지원 포털 개선 (목표: 진행중)" in preview
    assert "..." not in preview

    # Update preview also preserves full multi-line content diff (> 160 chars) & planned_next_items
    updated_content = multiline_content + "\n5. 내부 업무\n- 사양 최적화 방안 보고서 작성 완료"
    api = _DailyContextApiClient(
        [
            {
                "id": "doc-full-1",
                "values": {
                    FIELD_TITLE: "[계획] 일간 업무 보고",
                    FIELD_WORK_DATE: "20261210",
                    FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
                    FIELD_CATEGORY: 5,
                    "_pw15689j9": 2,
                    FIELD_STATUS: 1,
                    FIELD_HOURS: 0.5,
                    FIELD_CONTENT: multiline_content,
                    FIELD_PLAN_TITLES: ["내부 업무"],
                    FIELD_PLAN_DETAILS: ["기존 계획"],
                    FIELD_PLAN_HOURS: [1.0],
                    FIELD_PLAN_STATUS: [1],
                },
            }
        ]
    )
    svc_upd = _seed_service_with_catalog(tmp_path / "upd", api_client=api)
    upd = svc_upd.draft_update_worklog(
        "doc-full-1",
        {
            "content": updated_content,
            "planned_next_items": [
                {"title": "내부 업무", "detail": "신규 보완 계획", "expected_hours": 1.5, "goal_status": "진행중"}
            ],
        },
    )
    upd_preview = upd["telegram_preview"]
    assert "[업무내용] 변경" in upd_preview
    assert multiline_content in upd_preview
    assert updated_content in upd_preview
    assert "1) 내부 업무 — 기존 계획" in upd_preview
    assert "1) 내부 업무 — 신규 보완 계획 (예상: 1.5H, 목표: 진행중)" in upd_preview
    assert "(이하 생략)" not in upd_preview


def test_keyword_db_inference_and_ambiguous_missing_field_clarification(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    api = _FakeApiClient()
    tg = _FakeApprovalTelegram(
        ApprovalResult(ok=True, approved=True, decision="approved", request_id="kw-1")
    )
    svc = DaouOfficeWorklogService(cfg, api_client=api, telegram=tg)

    # Seed recent_docs for keyword_stats & dept_subcat_stats learning:
    # - 통합 검증 업무 > 베타 통합 검증(OS) > 정규 TC 검증: "OS 베타 검증" appears 3/4 (75% >= 70%)
    # - 내부 업무 > 정기 보고서: split 2x "일간 보고", 2x "주간 보고" (50/50 -> requires title match)
    # - 유관 부서 협업 검증 > 기술 (신속대응파트) appears twice
    recent_docs = [
        {
            "id": "r1",
            "values": {
                FIELD_CATEGORY: 0,
                "_t6fdejqc0": 3,
                "_4imcyd3az": 0,
                FIELD_KEYWORD: "OS 베타 검증",
            },
        },
        {
            "id": "r2",
            "values": {
                FIELD_CATEGORY: 0,
                "_t6fdejqc0": 3,
                "_4imcyd3az": 0,
                FIELD_KEYWORD: "OS 베타 검증",
            },
        },
        {
            "id": "r3",
            "values": {
                FIELD_CATEGORY: 0,
                "_t6fdejqc0": 3,
                "_4imcyd3az": 0,
                FIELD_KEYWORD: "OS 베타 검증",
            },
        },
        {
            "id": "r4",
            "values": {
                FIELD_CATEGORY: 0,
                "_t6fdejqc0": 3,
                "_4imcyd3az": 0,
                FIELD_KEYWORD: "기타 검증",
            },
        },
        {
            "id": "r5",
            "values": {
                FIELD_CATEGORY: 5,
                "_pw15689j9": 2,
                FIELD_KEYWORD: "일간 보고",
            },
        },
        {
            "id": "r6",
            "values": {
                FIELD_CATEGORY: 5,
                "_pw15689j9": 2,
                FIELD_KEYWORD: "일간 보고",
            },
        },
        {
            "id": "r7",
            "values": {
                FIELD_CATEGORY: 5,
                "_pw15689j9": 2,
                FIELD_KEYWORD: "주간 보고",
            },
        },
        {
            "id": "r8",
            "values": {
                FIELD_CATEGORY: 5,
                "_pw15689j9": 2,
                FIELD_KEYWORD: "주간 보고",
            },
        },
        {
            "id": "r9",
            "values": {
                FIELD_CATEGORY: 1,
                "_je5xz6khy": 1,
                "_ujjx41uab": 1,
                FIELD_KEYWORD: "기술 지원 - 일감 이관",
                FIELD_REQ_DEPTS: [{"id": "200", "name": "신속대응파트", "code": "W05"}],
            },
        },
        {
            "id": "r10",
            "values": {
                FIELD_CATEGORY: 1,
                "_je5xz6khy": 1,
                "_ujjx41uab": 1,
                FIELD_KEYWORD: "기술 지원 - 일감 이관",
                FIELD_REQ_DEPTS: [{"id": "200", "name": "신속대응파트", "code": "W05"}],
            },
        },
    ]
    fields_payload = _sample_fields()
    for fld in fields_payload["data"]:
        if fld["cid"] == "_t6fdejqc0":
            fld["options"].append({"value": 5, "displayText": "성능 검증"})
    catalog = build_catalog_from_api_payloads(
        applet_id=svc.applet_id,
        base_payload=_sample_base(),
        fields_payload=fields_payload,
        session_payload=_sample_session(),
        collab_docs=_sample_collab_docs(),
        recent_docs=recent_docs,
    )
    save_catalog(svc.catalog_path, catalog)

    # 1) High-confidence auto-inference skips unnecessary questions:
    # - Collab item omits requester_depts, sub_category, and keyword -> all inferred cleanly!
    # - Integration item omits keyword -> DB 75% picks "OS 베타 검증"!
    # - Regular report with "주간" in title disambiguates split DB -> "주간 보고"!
    # - Standalone 성능 검증 omits sub_category_2 and keyword -> NOT flagged missing!
    inferred_draft = svc.draft_worklogs(
        [
            {
                "title": "패치 일감 전달",
                "category": "유관 부서 협업 검증",
                "sub_category_2": "일감 이관",
                "requester_names": ["박담당"],
                "hours": 1.0,
                "content": "패치 일감 이관 완료",
            },
            {
                "title": "OS 통합 검증 수행",
                "category": "통합 검증 업무",
                "sub_category": "베타 통합 검증(OS)",
                "sub_category_2": "검증 계획 업무",
                "hours": 2.0,
                "content": "정규 TC 계획 수행",
            },
            {
                "title": "DX파트 주간 업무 취합",
                "category": "내부 업무",
                "sub_category": "정기 보고서",
                "hours": 0.5,
                "content": "주간 업무 취합 완료",
            },
            {
                "title": "단독 성능 측정",
                "category": "통합 검증 업무",
                "sub_category": "성능 검증",
                "hours": 1.5,
                "content": "부하 테스트 수행",
            },
        ]
    )
    assert inferred_draft["needs_clarification"] is False
    assert inferred_draft["missing_fields"] == []
    assert inferred_draft["warnings"] == []
    assert inferred_draft["items"][0]["req_depts"] == ["신속대응파트"]
    assert inferred_draft["items"][0]["sub_categories"][0]["label"] == "기술"
    assert inferred_draft["items"][0]["keyword"] == "기술 지원 - 일감 이관"
    assert inferred_draft["items"][1]["keyword"] == "OS 베타 검증"
    assert inferred_draft["items"][2]["keyword"] == "주간 보고"
    assert inferred_draft["items"][3]["keyword"] == "성능 검증"
    assert len(inferred_draft["auto_inferred"]) >= 5

    # Incremental learning on submit updates local catalog DB
    submit_res = svc.submit_worklog_draft(inferred_draft["draft_id"])
    assert submit_res["ok"] is True
    updated_cat = load_catalog(svc.catalog_path)
    assert updated_cat is not None
    assert updated_cat["keyword_stats"]["통합 검증 업무|베타 통합 검증(OS)|검증 계획 업무"]["OS 베타 검증"] == 4
    assert updated_cat["dept_subcat_stats"]["신속대응파트"]["기술"] == 3

    # 2) Truly ambiguous / missing critical inputs trigger needs_clarification=True:
    ambiguous_draft = svc.draft_worklogs(
        [
            {
                # Collab missing hours, requester_names, requester_depts, sub_category_2 -> flagged
                "title": "유관 부서 요청 처리",
                "category": "유관 부서 협업 검증",
                "sub_category": "기술",
                "content": "요청 처리",
            },
            {
                # 진행중 missing progress & hours; 베타 통합 검증(OS) missing sub_category_2
                "title": "베타 검증 작업",
                "category": "통합 검증 업무",
                "sub_category": "베타 통합 검증(OS)",
                "status": "진행중",
                "content": "검증 진행",
            },
            {
                # 정기 보고서 with ambiguous title ("기타 문서") & missing hours -> keyword + hours flagged
                "title": "기타 문서 정리",
                "category": "내부 업무",
                "sub_category": "정기 보고서",
                "content": "정리",
            },
            {
                # status="계획" without hours -> hours must NOT be flagged missing
                "title": "내일 검증 예정",
                "category": "통합 검증 업무",
                "sub_category": "성능 검증",
                "status": "계획",
                "content": "내일 진행 예정",
            },
        ]
    )
    assert ambiguous_draft["needs_clarification"] is True
    missing_by_item: dict[int, set[str]] = {}
    for mf in ambiguous_draft["missing_fields"]:
        missing_by_item.setdefault(mf["item_index"], set()).add(mf["field"])

    assert missing_by_item[1] == {
        "hours",
        "requester_names",
        "requester_depts",
        "sub_category_2",
        "keyword",
    }
    assert missing_by_item[2] == {"hours", "progress", "sub_category_2"}
    assert missing_by_item[3] == {"keyword", "hours"}
    assert 4 not in missing_by_item


def test_routine_standing_plans_excluded_from_context_and_drafts(tmp_path: Path) -> None:
    # 1. Pure routine detector behavior
    assert _is_routine_plan_item({"title": "유관 부서 협업 검증", "detail": "일감 이관 및 문의 대응"}) is True
    assert _is_routine_plan_item({"title": "협업", "detail": "문의 대응"}) is True
    assert _is_routine_plan_item({"title": "유관 부서", "detail": "상시"}) is True
    assert _is_routine_plan_item({"title": "통합 검증 업무 - 베타 통합 검증(OS)", "detail": "일감 검증"}) is False
    assert _is_routine_plan_item({"title": "유관 부서 협업 검증", "detail": "#12345 패치 일감 이관"}) is False
    assert _is_routine_plan_item({"title": "통합 검증 업무 - 성능 검증", "detail": "서버 최소 사양 검증"}) is False

    # 2. get_daily_report_context excludes standing collab plan alongside daily meeting
    docs = [
        {
            "id": "d-routine-1",
            "values": {
                FIELD_TITLE: "[계획] 성능 검증 - 서버 최소 사양 검증",
                FIELD_WORK_DATE: "20261209",
                FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
                FIELD_CATEGORY: 0,
                "_t6fdejqc0": 3,
                FIELD_STATUS: 1,
                FIELD_HOURS: 5.5,
                FIELD_CONTENT: "서버 최소 사양 검증 수행",
                FIELD_PLAN_TITLES: [
                    "내부 업무 - 일반 회의",
                    "유관 부서 협업 검증",
                    "통합 검증 업무 - 베타 통합 검증(OS)",
                ],
                FIELD_PLAN_DETAILS: [
                    "DX파트 일간 회의",
                    "일감 이관 및 문의 대응",
                    "서버 최소 사양 검증",
                ],
                FIELD_PLAN_HOURS: [0.5, None, 2.0],
                FIELD_PLAN_STATUS: [1, 1, 1],
            },
        }
    ]
    api = _DailyContextApiClient(docs)
    svc = _seed_service_with_catalog(tmp_path, api_client=api)

    ctx = svc.get_daily_report_context(reference_date="2026-12-09")
    hong = next(m for m in ctx["by_member"] if m["full_name"] == "홍길동 과장")
    assert hong["routine_plans_excluded_count"] == 2
    assert [p["detail"] for p in hong["planned_next_items"]] == ["서버 최소 사양 검증"]

    # 3. draft_worklogs strips routine items, suppresses [계획] if none remain, and emits exact notice
    draft = svc.draft_worklogs(
        [
            {
                "title": "정기 회의 및 협업 정리",
                "category": "내부 업무",
                "sub_category": "일반 회의",
                "hours": 1.0,
                "content": "안건 논의",
                "planned_next_items": [
                    {"title": "유관 부서 협업 검증", "detail": "일감 이관 및 문의 대응"}
                ],
            },
            {
                "title": "통합 검증 수행",
                "category": "통합 검증 업무",
                "sub_category": "베타 통합 검증(OS)",
                "sub_category_2": "검증 계획 업무",
                "hours": 2.0,
                "content": "검증 진행",
                "planned_next_items": [
                    {"title": "유관 부서 협업 검증", "detail": "문의 대응"},
                    {"title": "통합 검증 업무 - 베타 통합 검증(OS)", "detail": "일감 검증 100%"},
                ],
            },
        ]
    )
    assert draft["needs_clarification"] is False
    assert len(draft["excluded_routine_plans"]) == 2
    assert any("상시 업무는 예정 업무에 제외합니다." in w for w in draft["warnings"])
    assert draft["items"][0]["title"] == "정기 회의 및 협업 정리"
    assert draft["items"][0]["is_plan"] is False
    assert draft["items"][0]["planned_next_items"] == []
    assert draft["items"][1]["title"] == "[계획] 통합 검증 수행"
    assert [p["detail"] for p in draft["items"][1]["planned_next_items"]] == ["일감 검증 100%"]

    # 4. draft_update_worklog also excludes routine planned_next_items and warns
    upd = svc.draft_update_worklog(
        "d-routine-1",
        {
            "planned_next_items": [
                {"title": "유관 부서 협업 검증", "detail": "일감 이관 및 문의 대응"},
                {"title": "통합 검증 업무 - 베타 통합 검증(OS)", "detail": "신규 보완 100%"},
            ]
        },
    )
    assert len(upd["excluded_routine_plans"]) == 1
    assert any("상시 업무는 예정 업무에 제외합니다." in w for w in upd["warnings"])
    assert "상시 업무는 예정 업무에 제외합니다." in upd["telegram_preview"]
    assert [p["detail"] for p in upd["after"]["planned_next_items"]] == ["신규 보완 100%"]


def test_draft_delete_worklogs_approval_and_non_master_rbac(tmp_path: Path) -> None:
    from src.core.authz import PermissionDeniedError
    from src.core.identity import ROLE_USER, RequestContext

    applet = "1518763437272985600"
    api = _FakeApiClient(
        {
            (f"/gw/api/works/applets/{applet}/docs/doc-hong", ""): {
                "data": {
                    "id": "doc-hong",
                    "values": {
                        FIELD_TITLE: "홍길동 테스트 일감",
                        FIELD_WORK_DATE: "20261213",
                        FIELD_CATEGORY: 5,
                        "_pw15689j9": 1,
                        FIELD_STATUS: 1,
                        FIELD_HOURS: 0.5,
                        FIELD_ASSIGNEES: [{"id": "1001", "name": "홍길동", "position": "과장"}],
                    },
                }
            },
            (f"/gw/api/works/applets/{applet}/docs/doc-kim", ""): {
                "data": {
                    "id": "doc-kim",
                    "values": {
                        FIELD_TITLE: "김영희 본인 일감",
                        FIELD_WORK_DATE: "20261213",
                        FIELD_CATEGORY: 5,
                        "_pw15689j9": 1,
                        FIELD_STATUS: 1,
                        FIELD_HOURS: 1.0,
                        FIELD_ASSIGNEES: [{"id": "1002", "name": "김영희", "position": "대리"}],
                    },
                }
            },
        }
    )

    # 1. Non-master user 'kim' (member_id=1002) cannot draft delete for Hong's doc
    kim_ctx = RequestContext(
        user_id="kim",
        display_name="김영희 대리",
        role=ROLE_USER,
        channel="slack",
        reply_target="U_KIM",
        daouoffice_member_id="1002",
        daouoffice_name="김영희",
    )
    tg_approve = _FakeApprovalTelegram(
        ApprovalResult(ok=True, approved=True, decision="approved", request_id="r-del")
    )
    svc_kim = _seed_service_with_catalog(tmp_path, api_client=api, telegram=tg_approve)
    svc_kim.context = kim_ctx

    with pytest.raises(PermissionDeniedError, match="본인이 수행자인 업무 이력만 삭제"):
        svc_kim.draft_delete_worklogs(["doc-hong"])

    # 2. Non-master user 'kim' CAN draft & delete her own doc after approval
    draft_own = svc_kim.draft_delete_worklogs(["doc-kim"], reason="중복 테스트 등록")
    assert draft_own["ok"] is True
    assert draft_own["action"] == "delete"
    assert draft_own["item_count"] == 1
    assert "중복 테스트 등록" in draft_own["telegram_preview"]

    sub_own = svc_kim.submit_worklog_draft(draft_own["draft_id"])
    assert sub_own["ok"] is True
    assert sub_own["action"] == "delete"
    assert sub_own["deleted_count"] == 1
    assert api.deletes == [f"/gw/api/works/applets/{applet}/docs/doc-kim"]

    # 3. Master can delete multiple docs (and rejection aborts cleanly without DELETE calls)
    tg_reject = _FakeApprovalTelegram(
        ApprovalResult(ok=True, approved=False, decision="rejected", request_id="r-rej")
    )
    svc_master_rej = _seed_service_with_catalog(tmp_path, api_client=api, telegram=tg_reject)
    draft_m_rej = svc_master_rej.draft_delete_worklogs(["doc-hong", "doc-kim"])
    res_rej = svc_master_rej.submit_worklog_draft(draft_m_rej["draft_id"])
    assert res_rej["ok"] is False
    assert res_rej["approved"] is False
    assert len(api.deletes) == 1  # unchanged

    svc_master_ok = _seed_service_with_catalog(tmp_path, api_client=api, telegram=tg_approve)
    draft_m_ok = svc_master_ok.draft_delete_worklogs(["doc-hong", "doc-kim"])
    res_ok = svc_master_ok.submit_worklog_draft(draft_m_ok["draft_id"])
    assert res_ok["ok"] is True
    assert res_ok["deleted_count"] == 2
    assert len(api.deletes) == 3


def test_daily_report_self_exclusion_deployment_label_and_no_product_id_rules(
    tmp_path: Path,
) -> None:
    from src.core.profiles import AgentProfileRegistry

    docs = [
        {
            "id": "rep-daily-variant",
            "values": {
                FIELD_TITLE: "[계획] 금일 일일 업무 보고",
                FIELD_KEYWORD: "일간 보고",
                FIELD_WORK_DATE: "20261215",
                FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
                FIELD_CATEGORY: 5,
                "_pw15689j9": 2,
                FIELD_STATUS: 1,
                FIELD_HOURS: 0.5,
                FIELD_CONTENT: "[진행 업무]\n1. 배포 업무\n- 제품 배포 1건",
                FIELD_PLAN_TITLES: ["내부 업무 - 정기 보고서"],
                FIELD_PLAN_DETAILS: ["일간 보고 작성"],
                FIELD_PLAN_STATUS: [1],
            },
        },
        {
            "id": "rep-keyword-only",
            "values": {
                FIELD_TITLE: "금일 정리",
                FIELD_KEYWORD: "일간 업무 보고",
                FIELD_WORK_DATE: "20261215",
                FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
                FIELD_CATEGORY: 5,
                "_pw15689j9": 2,
                FIELD_STATUS: 1,
                FIELD_HOURS: 0.5,
                FIELD_CONTENT: "정리",
            },
        },
        {
            "id": "wl-real-work",
            "values": {
                FIELD_TITLE: "제품 배포 진행",
                FIELD_WORK_DATE: "20261215",
                FIELD_ASSIGNEES: [{"id": "1001", "fullName": "홍길동 과장"}],
                FIELD_CATEGORY: 0,
                "_t6fdejqc0": 3,
                FIELD_STATUS: 1,
                FIELD_HOURS: 3.0,
                FIELD_CONTENT: "고객사A(POC) 배포",
                FIELD_PLAN_TITLES: ["내부 업무 - 정기 보고서", "내부 업무 - 일반 문서 작성"],
                FIELD_PLAN_DETAILS: ["일간 보고 작성", "보고서 보완"],
                FIELD_PLAN_STATUS: [1, 1],
            },
        },
    ]
    svc = _seed_service_with_catalog(tmp_path, api_client=_DailyContextApiClient(docs))

    ctx = svc.get_daily_report_context(reference_date="2026-12-15")
    assert ctx["ok"] is True
    assert ctx["mode_suggestion"] == "update"
    assert [r["id"] for r in ctx["existing_daily_reports"]] == [
        "rep-daily-variant",
        "rep-keyword-only",
    ]
    assert ctx["total_worklog_docs"] == 1
    hong = {m["full_name"]: m for m in ctx["by_member"]}["홍길동 과장"]
    assert [w["id"] for w in hong["worklogs"]] == ["wl-real-work"]
    assert hong["routine_plans_excluded_count"] == 1
    assert [p["detail"] for p in hong["planned_next_items"]] == ["보고서 보완"]

    # Recording the daily report itself as a 0.5h worklog draft remains supported.
    draft = svc.draft_worklogs(
        [
            {
                "title": "일간 업무 보고",
                "category": "내부 업무",
                "sub_category": "정기 보고서",
                "keyword": "일간 업무 보고",
                "work_date": "2026-12-15",
                "hours": 0.5,
                "content": "[진행 업무]\n1. 배포 업무\n- 제품 배포 1건: 고객사A(POC) (홍길동)",
                "planned_next_items": [
                    {"title": "통합 검증 업무 - 베타 통합 검증(OS)", "detail": "모듈A 100%"}
                ],
            }
        ]
    )
    assert draft["ok"] is True
    assert draft["items"][0]["hours"] == 0.5
    assert draft["items"][0]["category"] == "내부 업무"

    # Both daily & report profiles expose the new formatting/exclusion rules.
    project_root = Path(__file__).resolve().parents[1]
    reg = AgentProfileRegistry.from_config(
        AppConfig(
            project_dir=project_root,
            runtime_dir=tmp_path,
            state_dir=tmp_path / "state",
            gcp_project_id="test-project",
            gcp_credentials_path=tmp_path / "missing-sa.json",
            telegram_secret_name="telegram-bot-config",
            daouoffice_secret_name="daouoffice-credentials",
            daouoffice_login_url="https://watchtek.daouoffice.com/login",
        )
    )
    for prof_name in ("daily", "report"):
        prof = reg.get_profile(prof_name)
        assert prof is not None
        inst = prof.load_instructions(cfg=svc.cfg, project_dir=project_root)
        assert "배포 업무" in inst
        assert "ID" in inst
        assert "일간 보고" in inst


def test_beta_integration_perf_security_separation_and_guidelines(tmp_path: Path) -> None:
    from src.core.profiles import AgentProfileRegistry

    cfg = _make_cfg(tmp_path)
    svc = DaouOfficeWorklogService(cfg, api_client=_FakeApiClient())
    fields_payload = _sample_fields()
    for fld in fields_payload["data"]:
        if fld["cid"] == "_t6fdejqc0":
            fld["options"].extend(
                [
                    {"value": 5, "displayText": "성능 검증"},
                    {"value": 7, "displayText": "보안 검증"},
                ]
            )
        elif fld["cid"] == "_4imcyd3az":
            fld["options"].append({"value": 6, "displayText": "성능 검증"})

    catalog = build_catalog_from_api_payloads(
        applet_id=svc.applet_id,
        base_payload=_sample_base(),
        fields_payload=fields_payload,
        session_payload=_sample_session(),
        collab_docs=_sample_collab_docs(),
    )
    save_catalog(svc.catalog_path, catalog)

    # 1) Beta integration performance work keeps sub1="베타 통합 검증(OS)" and sub2="성능 검증",
    #    while standalone 보안 검증 (outside beta integration) omits sub_category_2 cleanly.
    draft = svc.draft_worklogs(
        [
            {
                "title": "베타 통합 검증(OS) - 성능 검증",
                "category": "통합 검증 업무",
                "sub_category": "베타 통합 검증(OS)",
                "sub_category_2": "성능 검증",
                "hours": 3.0,
                "content": "OS 베타 환경 내 서버 최소 사양 성능 검증 수행",
            },
            {
                "title": "단독 보안 취약점 점검",
                "category": "통합 검증 업무",
                "sub_category": "보안 검증",
                "hours": 2.0,
                "content": "비베타 신규 모듈 보안 검증 수행",
            },
        ]
    )
    assert draft["ok"] is True
    assert draft["needs_clarification"] is False
    assert draft["missing_fields"] == []
    assert [s["label"] for s in draft["items"][0]["sub_categories"]] == [
        "베타 통합 검증(OS)",
        "성능 검증",
    ]
    assert [s["label"] for s in draft["items"][1]["sub_categories"]] == ["보안 검증"]
    assert draft["items"][1]["keyword"] == "보안 검증"

    # 2) worklog / daily / report profiles load the beta vs standalone separation rules.
    project_root = Path(__file__).resolve().parents[1]
    reg = AgentProfileRegistry.from_config(
        AppConfig(
            project_dir=project_root,
            runtime_dir=tmp_path,
            state_dir=tmp_path / "state",
            gcp_project_id="test-project",
            gcp_credentials_path=tmp_path / "missing-sa.json",
            telegram_secret_name="telegram-bot-config",
            daouoffice_secret_name="daouoffice-credentials",
            daouoffice_login_url="https://watchtek.daouoffice.com/login",
        )
    )
    for prof_name in ("worklog", "daily", "report"):
        prof = reg.get_profile(prof_name)
        assert prof is not None
        inst = prof.load_instructions(cfg=cfg, project_dir=project_root)
        assert "베타 통합 검증" in inst
        assert "성능 검증" in inst
        assert "보안 검증" in inst
