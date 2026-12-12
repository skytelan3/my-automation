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
    resolve_members,
    save_catalog,
    search_contacts,
    summarize_catalog,
)
from src.apps.daouoffice.worklog import (
    DaouOfficeSessionExpiredError,
    DaouOfficeWorklogService,
    resolve_date_range,
)
from src.core.config import AppConfig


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
                "cid": "_pw15689j9",
                "label": "내부 업무 구분",
                "fieldType": "radio",
                "valueType": "SELECT",
                "properties": {"required": True},
                "options": [
                    {"value": 0, "displayText": "선택안함"},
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
    def __init__(self, responses: dict[tuple[str, str], dict[str, Any]]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((path, params))
        if path.endswith("/docs") and params:
            key = (path, f"page={params.get('page')}|q={params.get('q')}")
            if key in self._responses:
                return self._responses[key]
        if (path, "") in self._responses:
            return self._responses[(path, "")]
        raise AssertionError(f"Unexpected API call: {path} params={params}")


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
    assert svc.catalog_path.is_file()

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
