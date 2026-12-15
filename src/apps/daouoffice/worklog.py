"""DaouOffice '115. 연구개발기획실 DX파트 업무이력관리' query & catalog sync service."""

from __future__ import annotations

import calendar
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
from typing import Any, Callable
from urllib.parse import urlsplit
import uuid

import requests

from src.apps.daouoffice.auth import DEFAULT_STORAGE_STATE_FILENAME, extract_origin
from src.apps.daouoffice.catalog import (
    CATALOG_FILENAME,
    CATEGORY_SUBFIELD_MAP,
    DEFAULT_WORKLOG_APPLET_ID,
    FIELD_ASSIGNEES,
    FIELD_CATEGORY,
    FIELD_CONTENT,
    FIELD_DUE_DATE,
    FIELD_EST_MH,
    FIELD_HOURS,
    FIELD_KEYWORD,
    FIELD_PLAN_DETAILS,
    FIELD_PLAN_HOURS,
    FIELD_PLAN_STATUS,
    FIELD_PLAN_TITLES,
    FIELD_PROGRESS,
    FIELD_REMAINING,
    FIELD_REQ_DEPTS,
    FIELD_REQ_NOTE,
    FIELD_REQ_USERS,
    FIELD_STATUS,
    FIELD_TITLE,
    FIELD_WORK_DATE,
    FIELD_WORK_TYPE,
    build_catalog_from_api_payloads,
    decode_field_value,
    infer_collab_sub_category,
    infer_keyword,
    load_catalog,
    record_worklog_to_catalog,
    resolve_members,
    resolve_option,
    resolve_single_contact,
    resolve_single_department,
    save_catalog,
    summarize_catalog,
    to_works_dept_payload,
    to_works_user_payload,
)
from src.core.authz import PermissionDeniedError, require_master
from src.core.channels import ChannelError, ChannelRouter
from src.core.config import AppConfig, load_config
from src.core.identity import RequestContext
from src.core.telegram import TelegramService

KST = timezone(timedelta(hours=9))
DRAFTS_FILENAME = "worklog_drafts.json"
ALL_SUBCATEGORY_CIDS = tuple(
    cid for cids in CATEGORY_SUBFIELD_MAP.values() for cid in cids
)
_STANDALONE_INTEGRATION_SUB1 = frozenset(
    {"성능 검증", "보안 검증", "시험 자동화 연구", "TC 설계·구성", "연구 노트 작성", "검증 방법론 연구"}
)
logger = logging.getLogger(__name__)


class DaouOfficeWorklogError(RuntimeError):
    """Base error raised during DaouOffice worklog API calls."""


class DaouOfficeSessionExpiredError(DaouOfficeWorklogError):
    """Raised when saved cookies are missing, expired, or redirected to login/2FA."""


def _parse_date(raw: str) -> date:
    cleaned = raw.strip().replace("-", "")
    if len(cleaned) != 8 or not cleaned.isdigit():
        raise ValueError(f"Invalid date format (expected YYYY-MM-DD or YYYYMMDD): {raw!r}")
    return datetime.strptime(cleaned, "%Y%m%d").date()


def resolve_date_range(
    period: str = "today",
    reference_date: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[str, str]:
    """Resolve period ('today', 'yesterday', 'week', 'last_week', 'month', 'last_month', 'custom') to YYYYMMDD tuple."""
    normalized = (period or "today").strip().lower()
    if normalized == "custom":
        if not start_date:
            raise ValueError("start_date is required when period='custom'.")
        s_dt = _parse_date(start_date)
        e_dt = _parse_date(end_date) if end_date else s_dt
        if s_dt > e_dt:
            raise ValueError("start_date must not be after end_date.")
        return s_dt.strftime("%Y%m%d"), e_dt.strftime("%Y%m%d")

    ref = _parse_date(reference_date) if reference_date else datetime.now(tz=KST).date()

    if normalized == "today":
        s_dt = e_dt = ref
    elif normalized == "yesterday":
        s_dt = e_dt = ref - timedelta(days=1)
    elif normalized == "week":
        s_dt = ref - timedelta(days=ref.weekday())
        e_dt = s_dt + timedelta(days=6)
    elif normalized == "last_week":
        this_mon = ref - timedelta(days=ref.weekday())
        s_dt = this_mon - timedelta(days=7)
        e_dt = s_dt + timedelta(days=6)
    elif normalized == "month":
        s_dt = ref.replace(day=1)
        last_day = calendar.monthrange(ref.year, ref.month)[1]
        e_dt = ref.replace(day=last_day)
    elif normalized == "last_month":
        first_this = ref.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        s_dt = last_prev.replace(day=1)
        e_dt = last_prev
    else:
        raise ValueError(
            "period must be one of: today, yesterday, week, last_week, month, last_month, custom"
        )
    return s_dt.strftime("%Y%m%d"), e_dt.strftime("%Y%m%d")


def _format_ymd(raw: Any) -> str | None:
    if not raw:
        return None
    s = str(raw).strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s


def _is_daily_report_doc(item: dict[str, Any]) -> bool:
    title = str(item.get("title") or "")
    title_compact = title.replace(" ", "")
    if not title_compact or "회의" in title_compact:
        return False
    if any(
        tok in title_compact
        for tok in ("일간보고", "일간업무보고", "일일보고", "일일업무보고")
    ) or (("일간" in title_compact or "일일" in title_compact) and "보고" in title_compact):
        return True
    kw_compact = str(item.get("keyword") or "").replace(" ", "")
    if item.get("category") == "내부 업무":
        is_regular_report = any(
            str(sub.get("label") or "") == "정기 보고서"
            for sub in (item.get("sub_categories") or [])
            if isinstance(sub, dict)
        )
        if is_regular_report and (
            "일간" in title_compact
            or "일일" in title_compact
            or any(
                tok in kw_compact
                for tok in ("일간보고", "일간업무보고", "일일보고", "일일업무보고")
            )
        ):
            return True
    return False


_ROUTINE_EXACT_DETAILS = frozenset(
    {
        "상시",
        "상시 대응",
        "상시 업무",
        "일간 회의",
        "주간 회의",
        "일반 회의",
        "일감 이관",
        "문의 대응",
        "협업 대응",
        "일감 이관 및 문의 대응",
        "문의 대응 및 일감 이관",
        "일간 보고",
        "일간 업무 보고",
        "일간 보고 작성",
        "일일 보고",
    }
)
_SPECIFIC_PLAN_RE = re.compile(r"#\d+|\d+\s*%")


def _is_routine_plan_item(plan: dict[str, Any]) -> bool:
    title_txt = str(plan.get("title") or "").strip()
    detail_txt = str(plan.get("detail") or "").strip()
    compact = f"{title_txt} {detail_txt}".replace(" ", "")
    detail_compact = detail_txt.replace(" ", "")
    if any(
        tok in compact
        for tok in (
            "일간회의",
            "주간회의",
            "일반회의",
            "상시업무",
            "상시대응",
            "일간보고",
            "일간업무보고",
            "일일보고",
            "일일업무보고",
        )
    ):
        return True
    if detail_txt in _ROUTINE_EXACT_DETAILS:
        return True
    if not _SPECIFIC_PLAN_RE.search(detail_txt):
        if any(
            tok in detail_compact
            for tok in ("일감이관", "문의대응", "협업대응", "단순문의", "배포문의")
        ):
            return True
        if detail_compact in {"협업상시", "상시협업"} or (
            detail_txt.startswith("협업") and "상시" in detail_compact
        ):
            return True
    return False


class _DaouOfficeApiClient:
    """Cookie-backed HTTP client reusing Playwright's saved storage_state.json."""

    def __init__(self, origin: str, storage_state_path: Path) -> None:
        self.origin = origin
        self.host = urlsplit(origin).hostname or ""
        self.storage_state_path = storage_state_path
        self._cookies = self._load_cookies(storage_state_path, self.host)

    @staticmethod
    def _load_cookies(storage_state_path: Path, target_host: str) -> list[dict[str, Any]]:
        if not storage_state_path.is_file():
            raise DaouOfficeSessionExpiredError(
                "저장된 다우오피스 세션이 없습니다. 먼저 daouoffice_login을 실행해 주세요."
            )
        state = json.loads(storage_state_path.read_text(encoding="utf-8"))
        raw_cookies = state.get("cookies") if isinstance(state, dict) else None
        if not isinstance(raw_cookies, list) or not raw_cookies:
            raise DaouOfficeSessionExpiredError(
                "저장된 다우오피스 세션 쿠키가 비어 있습니다. daouoffice_login으로 다시 로그인해 주세요."
            )
        matched: list[dict[str, Any]] = []
        for c in raw_cookies:
            if not isinstance(c, dict):
                continue
            domain = str(c.get("domain") or "").lstrip(".")
            if not domain or target_host == domain or target_host.endswith(f".{domain}"):
                matched.append(c)
        return matched

    def _new_session(self) -> requests.Session:
        sess = requests.Session()
        sess.headers.update(
            {
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        for c in self._cookies:
            name = c.get("name")
            value = c.get("value")
            if name and value is not None:
                sess.cookies.set(
                    name,
                    str(value),
                    domain=c.get("domain") or self.host,
                    path=c.get("path") or "/",
                )
        return sess

    def _parse_response(self, resp: requests.Response, path: str) -> dict[str, Any]:
        if resp.status_code in {301, 302, 303, 307, 308}:
            location = str(resp.headers.get("Location") or "").lower()
            if any(tok in location for tok in ("/login", "/tfa", "/otp", "/sso")):
                raise DaouOfficeSessionExpiredError(
                    "다우오피스 세션이 만료되었습니다. daouoffice_login으로 다시 로그인해 주세요."
                )
            raise DaouOfficeWorklogError(
                f"예상하지 못한 리다이렉트 응답 ({resp.status_code}) on {path}"
            )

        if resp.status_code in {401, 403}:
            raise DaouOfficeSessionExpiredError(
                "다우오피스 인증이 만료되었거나 권한이 없습니다. daouoffice_login을 실행해 주세요."
            )

        if resp.status_code >= 400:
            raise DaouOfficeWorklogError(
                f"다우오피스 API 오류 (HTTP {resp.status_code}) on {path}"
            )

        try:
            body = resp.json()
        except ValueError as exc:
            raise DaouOfficeWorklogError(
                f"다우오피스 API가 JSON이 아닌 응답을 반환했습니다 ({path})."
            ) from exc

        if not isinstance(body, dict):
            raise DaouOfficeWorklogError(f"예상하지 못한 응답 형식입니다 ({path}).")
        return body

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Issue an authenticated GET request and decode JSON, checking for session expiry."""
        url = f"{self.origin}{path}"
        with self._new_session() as sess:
            try:
                resp = sess.get(
                    url,
                    params=params,
                    timeout=20.0,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                raise DaouOfficeWorklogError(f"다우오피스 API 요청 실패 ({path}): {exc}") from exc
        return self._parse_response(resp, path)

    def post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Issue an authenticated POST JSON request and decode JSON."""
        url = f"{self.origin}{path}"
        with self._new_session() as sess:
            try:
                resp = sess.post(
                    url,
                    json=payload,
                    timeout=20.0,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                raise DaouOfficeWorklogError(f"다우오피스 API 등록 실패 ({path}): {exc}") from exc
        return self._parse_response(resp, path)

    def put_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Issue an authenticated PUT JSON request and decode JSON."""
        url = f"{self.origin}{path}"
        with self._new_session() as sess:
            try:
                resp = sess.put(
                    url,
                    json=payload,
                    timeout=20.0,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                raise DaouOfficeWorklogError(f"다우오피스 API 수정 실패 ({path}): {exc}") from exc
        return self._parse_response(resp, path)

    def delete_json(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Issue an authenticated DELETE request and decode JSON (tolerating 204 empty body)."""
        url = f"{self.origin}{path}"
        with self._new_session() as sess:
            try:
                kwargs: dict[str, Any] = {
                    "timeout": 20.0,
                    "allow_redirects": False,
                }
                if payload is not None:
                    kwargs["json"] = payload
                resp = sess.delete(url, **kwargs)
            except requests.RequestException as exc:
                raise DaouOfficeWorklogError(f"다우오피스 API 삭제 실패 ({path}): {exc}") from exc
        if resp.status_code == 204 or (200 <= resp.status_code < 300 and not (resp.text or "").strip()):
            return {"code": "200", "message": "OK"}
        return self._parse_response(resp, path)


class DaouOfficeWorklogService:
    """Service for syncing reference catalogs, querying team worklogs, and drafting/submitting worklogs."""

    def __init__(
        self,
        cfg: AppConfig | None = None,
        api_client: Any | None = None,
        applet_id: str = DEFAULT_WORKLOG_APPLET_ID,
        telegram: TelegramService | None = None,
        telegram_factory: Callable[[], TelegramService] | None = None,
        channel: Any | None = None,
        channel_factory: Callable[[], Any] | None = None,
        context: RequestContext | None = None,
        broadcast_sender: Callable[[str, str], Any] | None = None,
    ) -> None:
        self.cfg = cfg or load_config()
        self._injected_client = api_client
        self.applet_id = applet_id
        self.context = context
        self._broadcast_sender = broadcast_sender
        self._channel = channel if channel is not None else telegram
        if channel_factory is not None:
            self._channel_factory = channel_factory
        elif telegram_factory is not None:
            self._channel_factory = telegram_factory
        elif self.context is not None:
            ctx = self.context
            self._channel_factory = lambda: ChannelRouter(self.cfg).for_context(ctx)
        else:
            self._channel_factory = lambda: ChannelRouter(self.cfg).for_system_otp()

    @property
    def state_dir(self) -> Path:
        """Directory storing shared DaouOffice runtime state and local catalog cache."""
        return self.cfg.app_state_dir("daouoffice")

    @property
    def storage_state_path(self) -> Path:
        """Path to Playwright storage_state.json (shared master session)."""
        return self.state_dir / DEFAULT_STORAGE_STATE_FILENAME

    @property
    def catalog_path(self) -> Path:
        """Path to local non-synced worklog_catalog.json (shared catalog)."""
        return self.state_dir / CATALOG_FILENAME

    @property
    def drafts_path(self) -> Path:
        """Path to pending/submitted worklog drafts JSON (isolated per user when context is set)."""
        if self.context is not None:
            return self.cfg.user_state_dir(self.context.user_id, "daouoffice") / DRAFTS_FILENAME
        return self.state_dir / DRAFTS_FILENAME

    def _get_channel(self) -> Any:
        if self._channel is None:
            self._channel = self._channel_factory()
        return self._channel

    def _get_telegram(self) -> Any:
        return self._get_channel()

    def _get_client(self) -> Any:
        if self._injected_client is not None:
            return self._injected_client
        origin = extract_origin(self.cfg.daouoffice_login_url)
        return _DaouOfficeApiClient(origin, self.storage_state_path)

    def sync_catalog(
        self,
        collab_scan_pages: int = 3,
        recent_scan_pages: int | None = None,
    ) -> dict[str, Any]:
        """Fetch Works schema, DX-part members, collaborator contacts, and keyword DB into local cache."""
        if self.context is not None:
            require_master(self.context, "daouoffice.sync_catalog")
        if not (0 <= collab_scan_pages <= 20):
            raise ValueError("collab_scan_pages must be between 0 and 20.")
        effective_recent = collab_scan_pages if recent_scan_pages is None else recent_scan_pages
        if not (0 <= effective_recent <= 20):
            raise ValueError("recent_scan_pages must be between 0 and 20.")

        client = self._get_client()
        existing = load_catalog(self.catalog_path)

        session_payload = client.get_json("/gw/api/user/session")
        base_payload = client.get_json(
            f"/gw/api/works/applets/{self.applet_id}/base",
            params={"access": "true"},
        )
        fields_payload = client.get_json(
            f"/gw/api/works/applets/{self.applet_id}/fields",
            params={"p": "true"},
        )

        collab_docs: list[dict[str, Any]] = []
        for page_num in range(collab_scan_pages):
            docs_payload = client.get_json(
                f"/gw/api/works/applets/{self.applet_id}/docs",
                params={
                    "q": f"{FIELD_CATEGORY}:1",
                    "page": page_num,
                    "offset": 100,
                    "property": FIELD_WORK_DATE,
                    "direction": "desc",
                    "ac": "true",
                },
            )
            batch = docs_payload.get("data") or []
            if not batch:
                break
            collab_docs.extend(batch)
            page_meta = docs_payload.get("page") or {}
            if page_meta.get("lastPage") is True:
                break

        recent_docs: list[dict[str, Any]] = []
        for page_num in range(effective_recent):
            docs_payload = client.get_json(
                f"/gw/api/works/applets/{self.applet_id}/docs",
                params={
                    "page": page_num,
                    "offset": 100,
                    "property": FIELD_WORK_DATE,
                    "direction": "desc",
                    "ac": "true",
                },
            )
            batch = docs_payload.get("data") or []
            if not batch:
                break
            recent_docs.extend(batch)
            page_meta = docs_payload.get("page") or {}
            if page_meta.get("lastPage") is True:
                break

        catalog = build_catalog_from_api_payloads(
            applet_id=self.applet_id,
            base_payload=base_payload,
            fields_payload=fields_payload,
            session_payload=session_payload,
            collab_docs=collab_docs,
            existing_catalog=existing,
            recent_docs=recent_docs,
        )
        save_catalog(self.catalog_path, catalog)
        return {
            "ok": True,
            "catalog_path": str(self.catalog_path),
            **summarize_catalog(catalog, section="summary"),
        }

    def _ensure_catalog(self) -> dict[str, Any]:
        cached = load_catalog(self.catalog_path)
        if cached is not None:
            return cached
        self.sync_catalog()
        loaded = load_catalog(self.catalog_path)
        if loaded is None:
            raise DaouOfficeWorklogError("업무 이력 기준 정보 캐시를 생성하지 못했습니다.")
        return loaded

    def get_catalog_info(
        self,
        section: str = "summary",
        query: str | None = None,
        auto_sync: bool = True,
    ) -> dict[str, Any]:
        """Return cached worklog categories, DX-part members, or collaborator contacts."""
        catalog = load_catalog(self.catalog_path)
        if catalog is None:
            if not auto_sync:
                return {
                    "ok": False,
                    "catalog_path": str(self.catalog_path),
                    "error": "로컬 캐시가 없습니다. daouoffice_sync_catalog를 먼저 실행해 주세요.",
                }
            catalog = self._ensure_catalog()

        return {
            "ok": True,
            "catalog_path": str(self.catalog_path),
            **summarize_catalog(catalog, section=section, query=query),
        }

    @staticmethod
    def _decode_doc(
        catalog: dict[str, Any],
        doc: dict[str, Any],
        detail_doc: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        merged_values = dict(doc.get("values") or {})
        if isinstance(detail_doc, dict) and isinstance(detail_doc.get("values"), dict):
            merged_values.update(detail_doc["values"])

        title = str(merged_values.get(FIELD_TITLE) or "").strip()
        cat_code = merged_values.get(FIELD_CATEGORY)
        cat_label = decode_field_value(catalog, FIELD_CATEGORY, cat_code)

        sub_categories: list[dict[str, str]] = []
        if cat_code is not None:
            for sub_cid in CATEGORY_SUBFIELD_MAP.get(str(cat_code), []):
                sub_val = merged_values.get(sub_cid)
                sub_label = decode_field_value(catalog, sub_cid, sub_val)
                if sub_label and sub_label != "선택안함":
                    fld_label = (
                        (catalog.get("fields") or {}).get(sub_cid, {}).get("label")
                        or sub_cid
                    )
                    sub_categories.append({"field": fld_label, "label": sub_label})

        assignees = [
            str(u.get("fullName") or u.get("name") or "").strip()
            for u in (merged_values.get(FIELD_ASSIGNEES) or [])
            if isinstance(u, dict)
        ]
        creator = merged_values.get("creator") if isinstance(merged_values.get("creator"), dict) else {}
        author = str(creator.get("fullName") or creator.get("name") or "").strip()

        req_depts = [
            str(d.get("name") or "").strip()
            for d in (merged_values.get(FIELD_REQ_DEPTS) or [])
            if isinstance(d, dict) and d.get("name")
        ]
        req_users = [
            str(u.get("fullName") or u.get("name") or "").strip()
            for u in (merged_values.get(FIELD_REQ_USERS) or [])
            if isinstance(u, dict) and (u.get("fullName") or u.get("name"))
        ]

        raw_hours = merged_values.get(FIELD_HOURS)
        hours = float(raw_hours) if isinstance(raw_hours, (int, float)) else 0.0

        plan_titles = list(merged_values.get(FIELD_PLAN_TITLES) or [])
        plan_details = list(merged_values.get(FIELD_PLAN_DETAILS) or [])
        plan_hours = list(merged_values.get(FIELD_PLAN_HOURS) or [])
        plan_statuses = list(merged_values.get(FIELD_PLAN_STATUS) or [])
        max_plan = max(
            len(plan_titles), len(plan_details), len(plan_hours), len(plan_statuses), 0
        )
        planned_next_items: list[dict[str, Any]] = []
        for idx in range(max_plan):
            p_title = plan_titles[idx] if idx < len(plan_titles) else None
            p_detail = plan_details[idx] if idx < len(plan_details) else None
            p_hour = plan_hours[idx] if idx < len(plan_hours) else None
            p_status_code = plan_statuses[idx] if idx < len(plan_statuses) else None
            p_status = decode_field_value(catalog, FIELD_PLAN_STATUS, p_status_code)
            if p_title or p_detail or p_hour is not None:
                planned_next_items.append(
                    {
                        "title": p_title,
                        "detail": p_detail,
                        "expected_hours": p_hour,
                        "goal_status": p_status,
                    }
                )

        record: dict[str, Any] = {
            "id": str(doc.get("id") or ""),
            "date": _format_ymd(merged_values.get(FIELD_WORK_DATE)),
            "due_date": _format_ymd(merged_values.get(FIELD_DUE_DATE)),
            "author": author,
            "assignees": assignees,
            "title": title,
            "is_plan": "[계획]" in title,
            "keyword": merged_values.get(FIELD_KEYWORD) or None,
            "category": cat_label,
            "sub_categories": sub_categories,
            "status": decode_field_value(catalog, FIELD_STATUS, merged_values.get(FIELD_STATUS)),
            "progress": merged_values.get(FIELD_PROGRESS),
            "hours": round(hours, 2),
            "work_type": decode_field_value(
                catalog, FIELD_WORK_TYPE, merged_values.get(FIELD_WORK_TYPE)
            ),
        }
        if req_depts:
            record["req_depts"] = req_depts
        if req_users:
            record["req_users"] = req_users
        if merged_values.get(FIELD_REQ_NOTE):
            record["req_note"] = merged_values.get(FIELD_REQ_NOTE)
        if FIELD_CONTENT in merged_values:
            record["content"] = merged_values.get(FIELD_CONTENT)
        if merged_values.get(FIELD_REMAINING):
            record["remaining"] = merged_values.get(FIELD_REMAINING)
        if planned_next_items:
            record["planned_next_items"] = planned_next_items
        return record

    def get_team_worklogs(
        self,
        period: str = "today",
        reference_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        member_names: list[str] | None = None,
        include_details: bool | None = None,
        max_detail_docs: int = 100,
    ) -> dict[str, Any]:
        """Query and aggregate DX-part worklogs for today, week, month, or custom range."""
        if not (1 <= max_detail_docs <= 300):
            raise ValueError("max_detail_docs must be between 1 and 300.")

        catalog = self._ensure_catalog()
        start_ymd, end_ymd = resolve_date_range(
            period=period,
            reference_date=reference_date,
            start_date=start_date,
            end_date=end_date,
        )
        target_members = resolve_members(catalog, member_names)
        member_ids = [m["id"] for m in target_members]
        query = (
            f"{FIELD_ASSIGNEES}:({' '.join(member_ids)}) "
            f"AND {FIELD_WORK_DATE}:[{start_ymd} TO {end_ymd}]"
        )

        client = self._get_client()
        raw_docs: list[dict[str, Any]] = []
        for page_num in range(10):
            resp = client.get_json(
                f"/gw/api/works/applets/{self.applet_id}/docs",
                params={
                    "q": query,
                    "page": page_num,
                    "offset": 100,
                    "property": FIELD_WORK_DATE,
                    "direction": "desc",
                    "ac": "true",
                },
            )
            batch = resp.get("data") or []
            if not batch:
                break
            raw_docs.extend(batch)
            page_meta = resp.get("page") or {}
            if page_meta.get("lastPage") is True:
                break

        normalized_period = (period or "today").strip().lower()
        if include_details is not None:
            fetch_details = include_details
        elif normalized_period in {"today", "yesterday", "week", "last_week"}:
            fetch_details = len(raw_docs) <= max_detail_docs
        else:
            fetch_details = False

        details_by_id: dict[str, dict[str, Any]] = {}
        if fetch_details and raw_docs:
            target_ids = [str(d["id"]) for d in raw_docs[:max_detail_docs] if d.get("id")]

            def _fetch_one(doc_id: str) -> tuple[str, dict[str, Any] | None]:
                try:
                    payload = client.get_json(
                        f"/gw/api/works/applets/{self.applet_id}/docs/{doc_id}"
                    )
                    data = payload.get("data")
                    return doc_id, data if isinstance(data, dict) else None
                except DaouOfficeSessionExpiredError:
                    raise
                except DaouOfficeWorklogError as exc:
                    logger.debug("Detail fetch skipped for %s: %s", doc_id, exc)
                    return doc_id, None

            if self._injected_client is not None:
                for did in target_ids:
                    k, v = _fetch_one(did)
                    if v is not None:
                        details_by_id[k] = v
            else:
                with ThreadPoolExecutor(max_workers=5) as pool:
                    for k, v in pool.map(_fetch_one, target_ids):
                        if v is not None:
                            details_by_id[k] = v

        decoded_items = [
            self._decode_doc(catalog, d, details_by_id.get(str(d.get("id") or "")))
            for d in raw_docs
        ]

        member_buckets: dict[str, dict[str, Any]] = {
            m["full_name"]: {
                "id": m["id"],
                "name": m["name"],
                "full_name": m["full_name"],
                "doc_count": 0,
                "total_hours": 0.0,
                "by_category": {},
                "items": [],
            }
            for m in target_members
        }
        category_totals: dict[str, dict[str, Any]] = {}
        total_hours = 0.0

        for item in decoded_items:
            hrs = float(item.get("hours") or 0.0)
            total_hours += hrs
            cat = item.get("category") or "미분류"

            if cat not in category_totals:
                category_totals[cat] = {"doc_count": 0, "total_hours": 0.0}
            category_totals[cat]["doc_count"] += 1
            category_totals[cat]["total_hours"] = round(
                category_totals[cat]["total_hours"] + hrs, 2
            )

            matched_owners = [a for a in (item.get("assignees") or []) if a in member_buckets]
            if not matched_owners and item.get("author") in member_buckets:
                matched_owners = [item["author"]]
            for owner in matched_owners:
                bucket = member_buckets[owner]
                bucket["doc_count"] += 1
                bucket["total_hours"] = round(bucket["total_hours"] + hrs, 2)
                bucket["by_category"][cat] = round(
                    bucket["by_category"].get(cat, 0.0) + hrs, 2
                )
                bucket["items"].append(item)

        missing_members = [
            name for name, b in member_buckets.items() if b["doc_count"] == 0
        ]

        return {
            "ok": True,
            "applet_id": self.applet_id,
            "applet_name": catalog.get("applet_name"),
            "period": normalized_period,
            "start_date": _format_ymd(start_ymd),
            "end_date": _format_ymd(end_ymd),
            "details_included": fetch_details,
            "total_docs": len(decoded_items),
            "total_hours": round(total_hours, 2),
            "missing_members": missing_members,
            "by_category": category_totals,
            "by_member": list(member_buckets.values()),
        }

    def get_daily_report_context(
        self,
        reference_date: str | None = None,
        include_routine_plans: bool = False,
    ) -> dict[str, Any]:
        """Aggregate team daily progress, next-day plans, collab counts, and existing daily report docs."""
        start_ymd, end_ymd = resolve_date_range(
            period="today",
            reference_date=reference_date,
        )
        team_res = self.get_team_worklogs(
            period="custom",
            start_date=start_ymd,
            end_date=end_ymd,
            include_details=True,
            max_detail_docs=150,
        )

        existing_reports_by_id: dict[str, dict[str, Any]] = {}
        existing_reports_extra: list[dict[str, Any]] = []
        member_entries: list[dict[str, Any]] = []
        team_collab_by_type: dict[str, int] = {}
        team_collab_by_member: dict[str, dict[str, int]] = {}
        seen_worklog_ids: set[str] = set()
        anon_worklog_count = 0

        for bucket in team_res.get("by_member") or []:
            full_name = str(bucket.get("full_name") or "").strip()
            worklogs: list[dict[str, Any]] = []
            for it in bucket.get("items") or []:
                if _is_daily_report_doc(it):
                    did = str(it.get("id") or "").strip()
                    if did:
                        existing_reports_by_id.setdefault(did, it)
                    else:
                        existing_reports_extra.append(it)
                else:
                    worklogs.append(it)
                    did = str(it.get("id") or "").strip()
                    if did:
                        seen_worklog_ids.add(did)
                    else:
                        anon_worklog_count += 1

            total_hours = round(sum(float(it.get("hours") or 0.0) for it in worklogs), 2)
            raw_plans: list[dict[str, Any]] = []
            filtered_plans: list[dict[str, Any]] = []
            routine_excluded = 0
            in_progress_fallbacks: list[dict[str, Any]] = []
            member_collab: dict[str, int] = {}

            for it in worklogs:
                for plan in it.get("planned_next_items") or []:
                    if not isinstance(plan, dict):
                        continue
                    is_routine = _is_routine_plan_item(plan)
                    annotated = {
                        **plan,
                        "source_doc_id": it.get("id"),
                        "source_title": it.get("title"),
                        "is_routine": is_routine,
                    }
                    raw_plans.append(annotated)
                    if include_routine_plans or not is_routine:
                        filtered_plans.append(annotated)
                    else:
                        routine_excluded += 1

                if it.get("status") == "진행중" or it.get("remaining"):
                    in_progress_fallbacks.append(
                        {
                            "id": it.get("id"),
                            "title": it.get("title"),
                            "category": it.get("category"),
                            "sub_categories": it.get("sub_categories") or [],
                            "status": it.get("status"),
                            "progress": it.get("progress"),
                            "remaining": it.get("remaining"),
                        }
                    )

                if it.get("category") == "유관 부서 협업 검증":
                    labels = [
                        str(sub.get("label") or "").strip()
                        for sub in (it.get("sub_categories") or [])
                        if isinstance(sub, dict) and str(sub.get("label") or "").strip()
                    ]
                    collab_key = " / ".join(labels) if labels else "유관 부서 협업 검증"
                    member_collab[collab_key] = member_collab.get(collab_key, 0) + 1
                    team_collab_by_type[collab_key] = (
                        team_collab_by_type.get(collab_key, 0) + 1
                    )

            if member_collab:
                team_collab_by_member[full_name] = member_collab

            member_entries.append(
                {
                    "id": bucket.get("id"),
                    "name": bucket.get("name"),
                    "full_name": full_name,
                    "doc_count": len(worklogs),
                    "total_hours": total_hours,
                    "has_explicit_plan": bool(raw_plans),
                    "routine_plans_excluded_count": routine_excluded,
                    "planned_next_items": filtered_plans,
                    "in_progress_fallback_candidates": in_progress_fallbacks,
                    "collab_summary": member_collab,
                    "worklogs": worklogs,
                }
            )

        existing_daily_reports = list(existing_reports_by_id.values()) + existing_reports_extra
        missing_members = [
            b["full_name"] for b in member_entries if b["doc_count"] == 0
        ]
        members_missing_plan = [
            b["full_name"]
            for b in member_entries
            if b["doc_count"] > 0 and not b["has_explicit_plan"]
        ]

        return {
            "ok": True,
            "date": _format_ymd(start_ymd),
            "applet_id": self.applet_id,
            "applet_name": team_res.get("applet_name"),
            "mode_suggestion": "update" if existing_daily_reports else "create",
            "existing_daily_reports": existing_daily_reports,
            "total_worklog_docs": len(seen_worklog_ids) + anon_worklog_count,
            "missing_members": missing_members,
            "members_missing_plan": members_missing_plan,
            "team_collab_summary": {
                "total": sum(team_collab_by_type.values()),
                "by_type": team_collab_by_type,
                "by_member": team_collab_by_member,
            },
            "by_member": member_entries,
        }

    def _load_drafts(self) -> dict[str, Any]:
        if not self.drafts_path.is_file():
            return {}
        data = json.loads(self.drafts_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    def _save_drafts(self, drafts: dict[str, Any]) -> None:
        self.drafts_path.parent.mkdir(parents=True, exist_ok=True)
        self.drafts_path.write_text(
            json.dumps(drafts, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    @staticmethod
    def _resolve_self_member_for_user(
        catalog: dict[str, Any], ctx: RequestContext
    ) -> dict[str, Any]:
        members = [
            m for m in (catalog.get("team_members") or []) if isinstance(m, dict)
        ]
        if ctx.daouoffice_member_id:
            for m in members:
                if str(m.get("id") or "") == str(ctx.daouoffice_member_id):
                    return m
            raise ValueError(
                f"등록된 daouoffice_member_id({ctx.daouoffice_member_id})를 카탈로그 팀원 목록에서 찾을 수 없습니다."
            )
        if ctx.daouoffice_name:
            matched = [
                m
                for m in members
                if (m.get("name") or "") == ctx.daouoffice_name
                or (m.get("full_name") or "") == ctx.daouoffice_name
            ]
            if len(matched) == 1:
                return matched[0]
            if len(matched) > 1:
                raise ValueError(
                    f"다우오피스 이름 '{ctx.daouoffice_name}'이 중복되어 daouoffice_member_id 지정이 필요합니다."
                )
        raise ValueError(
            "일반 사용자 계정에 다우오피스 담당자(daouoffice_member_id)가 매핑되어 있지 않습니다. 관리자에게 문의해 주세요."
        )

    def _build_single_draft_item(
        self,
        catalog: dict[str, Any],
        raw_item: dict[str, Any],
        idx: int,
        auto_plan_prefix: bool,
    ) -> tuple[
        dict[str, Any],
        dict[str, Any],
        list[str],
        list[dict[str, Any]],
        list[str],
        list[dict[str, str]],
    ]:
        if not isinstance(raw_item, dict):
            raise ValueError(f"항목 #{idx + 1}은 객체(dict)여야 합니다.")

        warnings: list[str] = []
        missing_fields: list[dict[str, Any]] = []
        auto_inferred: list[str] = []
        excluded_routine_plans: list[dict[str, str]] = []
        raw_title = str(raw_item.get("title") or "").strip()
        content = str(raw_item.get("content") or "").strip()
        if not raw_title:
            raise ValueError(f"항목 #{idx + 1}의 'title'(업무명)이 비어 있습니다.")
        if not content:
            raise ValueError(f"항목 #{idx + 1}의 'content'(업무내용)가 비어 있습니다.")

        today_ymd = datetime.now(tz=KST).strftime("%Y%m%d")
        work_ymd = (
            _parse_date(str(raw_item["work_date"])).strftime("%Y%m%d")
            if raw_item.get("work_date")
            else today_ymd
        )

        cat_input = raw_item.get("category")
        if cat_input is None or str(cat_input).strip() == "":
            raise ValueError(f"항목 #{idx + 1}의 'category'(업무구분)가 필요합니다.")
        cat_code, cat_label = resolve_option(catalog, FIELD_CATEGORY, cat_input)

        status_input = raw_item.get("status") or "종료"
        status_code, status_label = resolve_option(catalog, FIELD_STATUS, status_input)

        due_ymd: str | None = None
        if raw_item.get("due_date"):
            due_ymd = _parse_date(str(raw_item["due_date"])).strftime("%Y%m%d")
        elif status_label == "종료":
            due_ymd = work_ymd

        raw_hours = raw_item.get("hours")
        hours: float | None = None
        if raw_hours is not None and raw_hours != "":
            try:
                hours = float(raw_hours)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"항목 #{idx + 1}의 'hours' 값이 올바르지 않습니다: {raw_hours!r}") from exc
            if not (0 <= hours <= 24):
                raise ValueError(f"항목 #{idx + 1}의 'hours'는 0~24 사이여야 합니다.")

        raw_progress = raw_item.get("progress")
        progress: int | None = None
        if raw_progress is not None and raw_progress != "":
            try:
                progress = int(raw_progress)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"항목 #{idx + 1}의 'progress' 값이 올바르지 않습니다.") from exc
            if not (0 <= progress <= 100):
                raise ValueError(f"항목 #{idx + 1}의 'progress'는 0~100 사이여야 합니다.")

        work_type_code, work_type_label = resolve_option(
            catalog, FIELD_WORK_TYPE, raw_item.get("work_type") or "사내근무"
        )

        req_users_entries: list[dict[str, Any]] = []
        for req_name in raw_item.get("requester_names") or []:
            if str(req_name).strip():
                req_users_entries.append(resolve_single_contact(catalog, str(req_name)))

        req_depts_entries: list[dict[str, Any]] = []
        seen_dept_ids: set[str] = set()
        for dept_name in raw_item.get("requester_depts") or []:
            if str(dept_name).strip():
                d_entry = resolve_single_department(catalog, str(dept_name))
                if d_entry["id"] not in seen_dept_ids:
                    seen_dept_ids.add(d_entry["id"])
                    req_depts_entries.append(d_entry)

        if not req_depts_entries and req_users_entries:
            for u in req_users_entries:
                did = u.get("dept_id")
                dname = u.get("dept_name")
                if did and dname and str(did) not in seen_dept_ids:
                    seen_dept_ids.add(str(did))
                    matched_dept = next(
                        (d for d in (catalog.get("departments") or []) if str(d.get("id")) == str(did)),
                        {"id": str(did), "name": dname},
                    )
                    req_depts_entries.append(matched_dept)
            if req_depts_entries:
                auto_inferred.append(
                    f"항목 #{idx + 1}: 요청부서 {', '.join(d['name'] for d in req_depts_entries)} 자동 보완 (요청자 기준)"
                )

        sub_cids = CATEGORY_SUBFIELD_MAP.get(cat_code, [])
        sub_values: dict[str, Any] = {cid: None for cid in ALL_SUBCATEGORY_CIDS}
        sub_labels: list[dict[str, str]] = []
        sub1_label = ""
        sub2_label = ""
        fields_meta = catalog.get("fields") or {}

        if sub_cids:
            primary_cid = sub_cids[0]
            primary_meta = fields_meta.get(primary_cid) or {}
            sub_input = raw_item.get("sub_category")
            if (sub_input is None or str(sub_input).strip() == "") and cat_label == "유관 부서 협업 검증" and req_depts_entries:
                inferred_sub1, sub1_reason = infer_collab_sub_category(
                    catalog, [str(d.get("name") or "") for d in req_depts_entries]
                )
                if inferred_sub1:
                    sub_input = inferred_sub1
                    auto_inferred.append(
                        f"항목 #{idx + 1}: 1차 구분 '{inferred_sub1}' ({sub1_reason})"
                    )
            if sub_input is not None and str(sub_input).strip() != "":
                s_code, s_label = resolve_option(catalog, primary_cid, sub_input)
                sub_values[primary_cid] = s_code
                sub1_label = s_label
                sub_labels.append({"field": primary_meta.get("label") or primary_cid, "label": s_label})
            elif primary_meta.get("required"):
                allowed = ", ".join(o["label"] for o in (primary_meta.get("active_options") or []))
                raise ValueError(
                    f"항목 #{idx + 1}({cat_label})은 하위 구분('{primary_meta.get('label')}')이 필수입니다. "
                    f"선택 가능: [{allowed}]"
                )

        sec_meta: dict[str, Any] = {}
        sec_opts: list[str] = []
        if len(sub_cids) > 1:
            sec_cid = sub_cids[1]
            sec_meta = fields_meta.get(sec_cid) or {}
            sec_opts = [
                str(o["label"])
                for o in (sec_meta.get("active_options") or [])
                if isinstance(o, dict) and o.get("label")
            ]
            if raw_item.get("sub_category_2") not in (None, ""):
                s2_code, s2_label = resolve_option(catalog, sec_cid, raw_item["sub_category_2"])
                sub_values[sec_cid] = s2_code
                sub2_label = s2_label
                sub_labels.append({"field": sec_meta.get("label") or sec_cid, "label": s2_label})

        assignee_names = raw_item.get("assignees")
        if self.context is not None and not self.context.is_master:
            self_member = self._resolve_self_member_for_user(catalog, self.context)
            if assignee_names:
                requested_members = resolve_members(catalog, list(assignee_names))
                self_id = str(self_member.get("id") or "")
                for req_m in requested_members:
                    if str(req_m.get("id") or "") != self_id:
                        raise PermissionDeniedError(
                            "일반 사용자는 본인 명의의 업무 이력만 등록할 수 있습니다. "
                            f"(요청된 수행자: {req_m.get('full_name') or req_m.get('name')})"
                        )
            matched_assignees = [self_member]
        elif assignee_names:
            matched_assignees = resolve_members(catalog, list(assignee_names))
        else:
            me = catalog.get("me")
            if not isinstance(me, dict) or not me.get("id"):
                raise ValueError("로컬 캐시에 내 사용자 정보(me)가 없습니다. daouoffice-sync-catalog를 실행해 주세요.")
            matched_assignees = [me]
        assignees_payload = [to_works_user_payload(u) for u in matched_assignees]

        plan_titles: list[str] = []
        plan_details: list[str] = []
        plan_hours: list[float | None] = []
        plan_statuses: list[str] = []
        planned_summary: list[dict[str, Any]] = []

        for p_item in raw_item.get("planned_next_items") or []:
            if not isinstance(p_item, dict):
                raise ValueError(f"항목 #{idx + 1}의 planned_next_items 원소는 객체여야 합니다.")
            p_title = str(p_item.get("title") or "").strip()
            p_detail = str(p_item.get("detail") or "").strip()
            if not p_title or not p_detail:
                raise ValueError(f"항목 #{idx + 1}의 예정 업무(planned_next_items)는 title과 detail이 필요합니다.")
            if _is_routine_plan_item({"title": p_title, "detail": p_detail}):
                excluded_routine_plans.append({"title": p_title, "detail": p_detail})
                warnings.append(
                    f"항목 #{idx + 1}({raw_title}): 상시 업무는 예정 업무에 제외합니다. (제외: {p_title} — {p_detail})"
                )
                continue
            p_hr_raw = p_item.get("expected_hours")
            p_hr = float(p_hr_raw) if p_hr_raw not in (None, "") else None
            p_goal_code, p_goal_label = resolve_option(
                catalog, FIELD_PLAN_STATUS, p_item.get("goal_status") or "진행중"
            )
            plan_titles.append(p_title)
            plan_details.append(p_detail)
            plan_hours.append(p_hr)
            plan_statuses.append(p_goal_code)
            planned_summary.append(
                {
                    "title": p_title,
                    "detail": p_detail,
                    "expected_hours": p_hr,
                    "goal_status": p_goal_label,
                }
            )

        is_plan = bool(raw_item.get("is_plan")) or bool(planned_summary) or "[계획]" in raw_title
        final_title = raw_title
        if is_plan and auto_plan_prefix and not final_title.startswith("[계획]"):
            final_title = f"[계획] {final_title}"

        keyword = str(raw_item.get("keyword") or "").strip() or None
        if keyword is None:
            inferred_kw, kw_reason = infer_keyword(
                catalog,
                category=cat_label,
                sub_category=sub1_label,
                sub_category_2=sub2_label,
                title=raw_title,
            )
            if inferred_kw:
                keyword = inferred_kw
                auto_inferred.append(
                    f"항목 #{idx + 1}: Keyword '{inferred_kw}' ({kw_reason})"
                )
            else:
                msg = f"항목 #{idx + 1}({raw_title}): Keyword를 자동 유추할 수 없습니다."
                warnings.append(msg)
                missing_fields.append(
                    {
                        "item_index": idx + 1,
                        "title": final_title,
                        "field": "keyword",
                        "label": "Keyword",
                        "reason": "이력 DB 또는 표준 규칙으로 Keyword를 확정할 수 없습니다.",
                    }
                )

        if hours is None and status_label != "계획":
            warnings.append(f"항목 #{idx + 1}({raw_title}): 소요 시간(H)이 비어 있습니다.")
            missing_fields.append(
                {
                    "item_index": idx + 1,
                    "title": final_title,
                    "field": "hours",
                    "label": "소요 시간(H)",
                    "reason": "소요 시간(시간 단위, 예: 1.5)이 입력되지 않았습니다.",
                }
            )

        if progress is None and status_label == "진행중":
            warnings.append(f"항목 #{idx + 1}({raw_title}): 상태가 '진행중'이지만 진행률(%)이 비어 있습니다.")
            missing_fields.append(
                {
                    "item_index": idx + 1,
                    "title": final_title,
                    "field": "progress",
                    "label": "진행률(%)",
                    "reason": "상태가 '진행중'이지만 현재 진행률(%)이 비어 있습니다.",
                }
            )

        if cat_label == "유관 부서 협업 검증":
            if not req_users_entries:
                warnings.append(f"항목 #{idx + 1}({raw_title}): 유관 부서 협업 업무이지만 담당자(요청자)가 비어 있습니다.")
                missing_fields.append(
                    {
                        "item_index": idx + 1,
                        "title": final_title,
                        "field": "requester_names",
                        "label": "요청 담당자",
                        "reason": "유관 부서 협업 업무의 요청 담당자 이름이 비어 있습니다.",
                    }
                )
            if not req_depts_entries:
                warnings.append(f"항목 #{idx + 1}({raw_title}): 유관 부서 협업 업무이지만 요청부서가 비어 있습니다.")
                missing_fields.append(
                    {
                        "item_index": idx + 1,
                        "title": final_title,
                        "field": "requester_depts",
                        "label": "요청 부서",
                        "reason": "유관 부서 협업 업무의 요청 부서가 비어 있습니다.",
                    }
                )
            if not sub2_label and len(sub_cids) > 1:
                sec_lbl = sec_meta.get("label") or "유관 부서 업무 구분"
                warnings.append(f"항목 #{idx + 1}({raw_title}): '{sec_lbl}'(2차 구분)이 비어 있습니다.")
                missing_fields.append(
                    {
                        "item_index": idx + 1,
                        "title": final_title,
                        "field": "sub_category_2",
                        "label": sec_lbl,
                        "reason": f"유관 부서 협업의 '{sec_lbl}'을 선택해 주세요.",
                        "options": sec_opts,
                    }
                )
        elif (
            cat_label == "통합 검증 업무"
            and sub1_label
            and sub1_label not in _STANDALONE_INTEGRATION_SUB1
            and not sub2_label
            and len(sub_cids) > 1
        ):
            sec_lbl = sec_meta.get("label") or "통합 검증 하위 업무 구분"
            warnings.append(f"항목 #{idx + 1}({raw_title}): '{sec_lbl}'(2차 구분)이 비어 있습니다.")
            missing_fields.append(
                {
                    "item_index": idx + 1,
                    "title": final_title,
                    "field": "sub_category_2",
                    "label": sec_lbl,
                    "reason": f"'{sub1_label}'의 '{sec_lbl}'을 선택해 주세요.",
                    "options": sec_opts,
                }
            )

        req_note = str(raw_item.get("req_note") or "").strip() or None
        remaining = str(raw_item.get("remaining") or "").strip() or None

        est_mh: float | None = None
        if raw_item.get("estimated_mh") not in (None, ""):
            est_mh = float(raw_item["estimated_mh"])

        values: dict[str, Any] = {
            FIELD_TITLE: final_title,
            FIELD_KEYWORD: keyword,
            FIELD_CATEGORY: cat_code,
            FIELD_STATUS: status_code,
            FIELD_PROGRESS: progress,
            **sub_values,
            FIELD_ASSIGNEES: assignees_payload,
            FIELD_WORK_TYPE: work_type_code,
            FIELD_REQ_DEPTS: [to_works_dept_payload(d) for d in req_depts_entries] or None,
            FIELD_REQ_USERS: [to_works_user_payload(u) for u in req_users_entries] or None,
            FIELD_REQ_NOTE: req_note,
            FIELD_DUE_DATE: due_ymd,
            FIELD_EST_MH: est_mh,
            FIELD_CONTENT: content,
            FIELD_REMAINING: remaining,
            FIELD_WORK_DATE: work_ymd,
            FIELD_HOURS: hours,
            FIELD_PLAN_TITLES: plan_titles,
            FIELD_PLAN_DETAILS: plan_details,
            FIELD_PLAN_HOURS: plan_hours,
            FIELD_PLAN_STATUS: plan_statuses,
        }
        payload = {
            "appletId": self.applet_id,
            "values": values,
            "privateFlag": False,
            **values,
        }

        summary = {
            "title": final_title,
            "is_plan": is_plan,
            "work_date": _format_ymd(work_ymd),
            "due_date": _format_ymd(due_ymd),
            "keyword": keyword,
            "category": cat_label,
            "sub_categories": sub_labels,
            "status": status_label,
            "progress": progress,
            "hours": hours,
            "work_type": work_type_label,
            "assignees": [u.get("fullName") or u.get("name") for u in assignees_payload],
            "req_depts": [d.get("name") for d in req_depts_entries],
            "req_users": [u.get("full_name") or u.get("name") for u in req_users_entries],
            "req_note": req_note,
            "content": content,
            "remaining": remaining,
            "planned_next_items": planned_summary,
        }
        return payload, summary, warnings, missing_fields, auto_inferred, excluded_routine_plans

    @staticmethod
    def _format_planned_items_lines(planned: list[dict[str, Any]] | None) -> list[str]:
        rows: list[str] = []
        for p_idx, p_item in enumerate(planned or [], start=1):
            if not isinstance(p_item, dict):
                continue
            p_title = str(p_item.get("title") or "").strip()
            p_detail = str(p_item.get("detail") or "").strip()
            p_hours = p_item.get("expected_hours")
            p_status = str(p_item.get("goal_status") or "").strip()

            head = p_title or "-"
            if p_detail:
                head = f"{p_title} — {p_detail}" if p_title else p_detail

            meta_parts: list[str] = []
            if p_hours is not None and p_hours != "":
                meta_parts.append(f"예상: {p_hours}H")
            if p_status and p_status != "선택안함":
                meta_parts.append(f"목표: {p_status}")
            suffix = f" ({', '.join(meta_parts)})" if meta_parts else ""
            rows.append(f"   {p_idx}) {head}{suffix}")
        return rows

    @classmethod
    def _format_telegram_preview(
        cls,
        draft_id: str,
        summaries: list[dict[str, Any]],
        total_hours: float,
        warnings: list[str] | None = None,
    ) -> str:
        lines = [
            f"📝 [다우오피스 업무 이력 등록 승인 요청] ({draft_id})",
            f"대상: 115. DX파트 업무이력 | 총 {len(summaries)}건 · {total_hours}H",
        ]
        for idx, item in enumerate(summaries, start=1):
            lines.append("")
            lines.append("━━━━━━━━━━━━━━━━━━━━")
            sub_txt = " > ".join(s["label"] for s in item.get("sub_categories") or [])
            cat_line = f"{item['category']}" + (f" > {sub_txt}" if sub_txt else "")
            hrs_txt = f"{item['hours']}H" if item.get("hours") is not None else "-"
            progress_val = item.get("progress")
            status_txt = str(item.get("status") or "-")
            if progress_val is not None:
                status_txt = f"{status_txt} ({progress_val:g}%)"
            assignees_txt = ", ".join(item.get("assignees") or [])
            work_date = item.get("work_date") or "-"
            due_date = item.get("due_date") or work_date

            lines.append(f"{idx}. [{work_date}] {item['title']}")
            lines.append(f"• 업무구분: {cat_line}")
            lines.append(f"• Keyword: {item.get('keyword') or '-'}")
            lines.append(
                f"• 상태: {status_txt} | 시간: {hrs_txt} | 근무형태: {item.get('work_type') or '-'}"
            )
            lines.append(
                f"• 완료예정일: {due_date}"
                + (f" | 수행자: {assignees_txt}" if assignees_txt else "")
            )
            if item.get("req_users") or item.get("req_depts"):
                depts = ", ".join(item.get("req_depts") or []) or "-"
                users = ", ".join(item.get("req_users") or []) or "-"
                lines.append(f"• 요청부서/담당자: {depts} / {users}")
            if item.get("req_note"):
                lines.append(f"• 요청내용: {item['req_note']}")

            body_raw = str(item.get("content") or "").replace("\r\n", "\n").rstrip()
            lines.append("")
            lines.append("[업무내용]")
            lines.append(body_raw if body_raw else "(내용 없음)")

            rem_raw = str(item.get("remaining") or "").replace("\r\n", "\n").strip()
            if rem_raw:
                lines.append("")
                lines.append("[잔여업무]")
                lines.append(rem_raw)

            plan_rows = cls._format_planned_items_lines(item.get("planned_next_items"))
            if plan_rows:
                lines.append("")
                lines.append(f"[명일 업무 진행 계획 (표 · {len(plan_rows)}건)]")
                lines.extend(plan_rows)

        if warnings:
            lines.append("")
            lines.append("⚠️ 확인 사항")
            for w in warnings:
                lines.append(f"• {w}")

        lines.append("")
        lines.append("위 내용 전체로 등록을 진행할까요?")
        return "\n".join(lines)

    def draft_worklogs(
        self,
        items: list[dict[str, Any]],
        auto_plan_prefix: bool = True,
    ) -> dict[str, Any]:
        """Validate one or more worklog entries, build a dry-run preview, and persist a pending draft."""
        if not isinstance(items, list) or not (1 <= len(items) <= 20):
            raise ValueError("items는 1개 이상 20개 이하의 목록이어야 합니다.")

        catalog = self._ensure_catalog()
        payloads: list[dict[str, Any]] = []
        summaries: list[dict[str, Any]] = []
        warnings: list[str] = []
        missing_fields: list[dict[str, Any]] = []
        auto_inferred: list[str] = []
        excluded_routine_plans: list[dict[str, str]] = []

        for idx, raw_item in enumerate(items):
            payload, summary, item_warnings, item_missing, item_inferred, item_excluded = self._build_single_draft_item(
                catalog, raw_item, idx, auto_plan_prefix=auto_plan_prefix
            )
            payloads.append(payload)
            summaries.append(summary)
            warnings.extend(item_warnings)
            missing_fields.extend(item_missing)
            auto_inferred.extend(item_inferred)
            excluded_routine_plans.extend(item_excluded)

        total_hours = round(sum(float(s.get("hours") or 0.0) for s in summaries), 2)
        draft_id = f"wl-{uuid.uuid4().hex[:8]}"
        telegram_preview = self._format_telegram_preview(
            draft_id, summaries, total_hours, warnings=warnings
        )
        needs_clarification = bool(missing_fields)

        drafts = self._load_drafts()
        drafts[draft_id] = {
            "draft_id": draft_id,
            "owner_user_id": self.context.user_id if self.context is not None else "master",
            "status": "pending",
            "created_at": datetime.now(tz=timezone.utc).isoformat(),
            "item_count": len(summaries),
            "total_hours": total_hours,
            "warnings": warnings,
            "needs_clarification": needs_clarification,
            "missing_fields": missing_fields,
            "auto_inferred": auto_inferred,
            "excluded_routine_plans": excluded_routine_plans,
            "telegram_preview": telegram_preview,
            "summaries": summaries,
            "payloads": payloads,
        }
        self._save_drafts(drafts)

        return {
            "ok": True,
            "draft_id": draft_id,
            "action": "create",
            "owner_user_id": self.context.user_id if self.context is not None else "master",
            "status": "pending",
            "item_count": len(summaries),
            "total_hours": total_hours,
            "items": summaries,
            "warnings": warnings,
            "needs_clarification": needs_clarification,
            "missing_fields": missing_fields,
            "auto_inferred": auto_inferred,
            "excluded_routine_plans": excluded_routine_plans,
            "telegram_preview": telegram_preview,
        }

    @staticmethod
    def _format_update_preview(
        draft_id: str,
        doc_id: str,
        title: str,
        work_date: str | None,
        changes: list[dict[str, Any]],
        warnings: list[str] | None = None,
    ) -> str:
        lines = [
            f"✏️ [다우오피스 업무 이력 수정 승인 요청] ({draft_id})",
            f"대상: [{work_date or '-'}] {title} (문서 ID: {doc_id})",
            "",
        ]
        for ch in changes:
            before_val = str(ch.get("before") or "-").replace("\r\n", "\n")
            after_val = str(ch.get("after") or "-").replace("\r\n", "\n")
            is_multiline_or_long = (
                "\n" in before_val
                or "\n" in after_val
                or len(before_val) > 80
                or len(after_val) > 80
            )
            if not is_multiline_or_long:
                lines.append(f"• {ch['label']}: {before_val} → {after_val}")
            else:
                lines.append("")
                lines.append(f"• [{ch['label']}] 변경")
                lines.append("  [변경 전]")
                lines.append(before_val)
                lines.append("")
                lines.append("  [변경 후]")
                lines.append(after_val)
        if warnings:
            lines.append("")
            lines.append("⚠️ 확인 사항")
            for w in warnings:
                lines.append(f"• {w}")
        lines.append("")
        lines.append("위 내용으로 수정을 진행할까요?")
        return "\n".join(lines)

    @classmethod
    def _compute_update_changes(
        cls, before: dict[str, Any], after: dict[str, Any]
    ) -> list[dict[str, Any]]:
        def _sub_str(item: dict[str, Any]) -> str:
            subs = item.get("sub_categories") or []
            return " > ".join(s.get("label") or "" for s in subs if s.get("label")) or "-"

        def _val_str(v: Any) -> str:
            if v is None or v == "":
                return "-"
            if isinstance(v, list):
                return ", ".join(str(x) for x in v) if v else "-"
            return str(v)

        tracked: list[tuple[str, str, Any, Any]] = [
            ("title", "업무명", _val_str(before.get("title")), _val_str(after.get("title"))),
            ("keyword", "Keyword", _val_str(before.get("keyword")), _val_str(after.get("keyword"))),
            ("category", "업무구분", _val_str(before.get("category")), _val_str(after.get("category"))),
            ("sub_categories", "하위구분", _sub_str(before), _sub_str(after)),
            ("status", "상태", _val_str(before.get("status")), _val_str(after.get("status"))),
            ("progress", "진행률(%)", _val_str(before.get("progress")), _val_str(after.get("progress"))),
            ("hours", "소요시간(H)", _val_str(before.get("hours")), _val_str(after.get("hours"))),
            ("work_date", "업무날짜", _val_str(before.get("date")), _val_str(after.get("date"))),
            ("due_date", "계획완료일", _val_str(before.get("due_date")), _val_str(after.get("due_date"))),
            ("work_type", "근무형태", _val_str(before.get("work_type")), _val_str(after.get("work_type"))),
            ("assignees", "수행자", _val_str(before.get("assignees")), _val_str(after.get("assignees"))),
            ("req_depts", "요청부서", _val_str(before.get("req_depts")), _val_str(after.get("req_depts"))),
            ("req_users", "요청자", _val_str(before.get("req_users")), _val_str(after.get("req_users"))),
            ("req_note", "요청내용", _val_str(before.get("req_note")), _val_str(after.get("req_note"))),
            ("content", "업무내용", _val_str(before.get("content")), _val_str(after.get("content"))),
            ("remaining", "잔여업무", _val_str(before.get("remaining")), _val_str(after.get("remaining"))),
        ]
        changes: list[dict[str, Any]] = []
        for field_key, label, old_v, new_v in tracked:
            if old_v != new_v:
                changes.append(
                    {
                        "field": field_key,
                        "label": label,
                        "before": old_v,
                        "after": new_v,
                    }
                )
        if before.get("planned_next_items") != after.get("planned_next_items"):
            old_rows = cls._format_planned_items_lines(before.get("planned_next_items"))
            new_rows = cls._format_planned_items_lines(after.get("planned_next_items"))
            changes.append(
                {
                    "field": "planned_next_items",
                    "label": "명일 예정 업무(표)",
                    "before": "\n".join(old_rows) if old_rows else "-",
                    "after": "\n".join(new_rows) if new_rows else "-",
                }
            )
        return changes

    def draft_update_worklog(
        self,
        doc_id: str,
        updates: dict[str, Any],
        auto_plan_prefix: bool = True,
    ) -> dict[str, Any]:
        """Fetch an existing worklog doc, patch fields cleanly, and save a dry-run update draft."""
        cleaned_doc_id = str(doc_id or "").strip()
        if not cleaned_doc_id:
            raise ValueError("수정할 문서 ID(doc_id)가 필요합니다.")
        if not isinstance(updates, dict) or not updates:
            raise ValueError("수정할 필드(updates dict)가 비어 있습니다.")

        catalog = self._ensure_catalog()
        client = self._get_client()
        raw = client.get_json(f"/gw/api/works/applets/{self.applet_id}/docs/{cleaned_doc_id}")
        doc_data = raw.get("data")
        if not isinstance(doc_data, dict):
            raise DaouOfficeWorklogError(
                f"문서({cleaned_doc_id}) 데이터를 불러오지 못했습니다."
            )

        orig_values = dict(doc_data.get("values") or {})
        if not orig_values:
            # Some test stubs return fields at top-level or inside values
            orig_values = {k: v for k, v in doc_data.items() if k.startswith("_")}

        # RBAC: non-master users can only edit docs where they are an assignee
        if self.context is not None and not self.context.is_master:
            self_member = self._resolve_self_member_for_user(catalog, self.context)
            self_id = str(self_member.get("id") or "")
            existing_assignee_ids = {
                str(u.get("id") or "")
                for u in (orig_values.get(FIELD_ASSIGNEES) or [])
                if isinstance(u, dict)
            }
            if self_id not in existing_assignee_ids:
                raise PermissionDeniedError(
                    "일반 사용자는 본인이 수행자인 업무 이력만 수정할 수 있습니다."
                )
            if "assignees" in updates and updates["assignees"] is not None:
                req_members = resolve_members(catalog, list(updates["assignees"]))
                for req_m in req_members:
                    if str(req_m.get("id") or "") != self_id:
                        raise PermissionDeniedError(
                            "일반 사용자는 수행자를 타인으로 변경할 수 없습니다."
                        )

        new_values = dict(orig_values)
        warnings: list[str] = []

        if "title" in updates and updates["title"] is not None:
            new_title = str(updates["title"]).strip()
            if not new_title:
                raise ValueError("'title'(업무명)은 비울 수 없습니다.")
            new_values[FIELD_TITLE] = new_title

        if "keyword" in updates:
            kw_raw = updates["keyword"]
            new_values[FIELD_KEYWORD] = str(kw_raw).strip() if kw_raw else None

        category_changed = False
        if "category" in updates and updates["category"] is not None:
            new_cat_code, _ = resolve_option(catalog, FIELD_CATEGORY, updates["category"])
            old_cat_code = str(orig_values.get(FIELD_CATEGORY) or "")
            if new_cat_code != old_cat_code:
                category_changed = True
                for sub_cid in ALL_SUBCATEGORY_CIDS:
                    new_values[sub_cid] = None
            new_values[FIELD_CATEGORY] = new_cat_code

        effective_cat_code = str(
            new_values.get(FIELD_CATEGORY)
            if new_values.get(FIELD_CATEGORY) is not None
            else ""
        )
        sub_cids = CATEGORY_SUBFIELD_MAP.get(effective_cat_code, [])
        fields_meta = catalog.get("fields") or {}

        if sub_cids:
            primary_cid = sub_cids[0]
            primary_meta = fields_meta.get(primary_cid) or {}
            if "sub_category" in updates:
                sub_val = updates["sub_category"]
                if sub_val is None or str(sub_val).strip() == "":
                    new_values[primary_cid] = None
                else:
                    s_code, _ = resolve_option(catalog, primary_cid, sub_val)
                    new_values[primary_cid] = s_code
            elif category_changed and primary_meta.get("required"):
                allowed = ", ".join(o["label"] for o in (primary_meta.get("active_options") or []))
                raise ValueError(
                    f"업무구분 변경 시 하위 구분('{primary_meta.get('label')}')이 필수입니다. "
                    f"선택 가능: [{allowed}]"
                )

            if len(sub_cids) > 1 and "sub_category_2" in updates:
                sec_cid = sub_cids[1]
                sub2_val = updates["sub_category_2"]
                if sub2_val is None or str(sub2_val).strip() == "":
                    new_values[sec_cid] = None
                else:
                    s2_code, _ = resolve_option(catalog, sec_cid, sub2_val)
                    new_values[sec_cid] = s2_code
        elif updates.get("sub_category") or updates.get("sub_category_2"):
            warnings.append("선택한 업무구분에는 하위 구분 필드가 없습니다.")

        if "status" in updates and updates["status"] is not None:
            st_code, st_label = resolve_option(catalog, FIELD_STATUS, updates["status"])
            new_values[FIELD_STATUS] = st_code
            if st_label == "종료" and "progress" not in updates:
                new_values[FIELD_PROGRESS] = None

        if "progress" in updates:
            p_raw = updates["progress"]
            if p_raw is None or p_raw == "":
                new_values[FIELD_PROGRESS] = None
            else:
                p_int = int(p_raw)
                if not (0 <= p_int <= 100):
                    raise ValueError("'progress'는 0~100 사이여야 합니다.")
                new_values[FIELD_PROGRESS] = p_int

        if "hours" in updates:
            h_raw = updates["hours"]
            if h_raw is None or h_raw == "":
                new_values[FIELD_HOURS] = None
            else:
                h_float = float(h_raw)
                if not (0 <= h_float <= 24):
                    raise ValueError("'hours'는 0~24 사이여야 합니다.")
                new_values[FIELD_HOURS] = h_float

        if "work_date" in updates and updates["work_date"] is not None:
            new_values[FIELD_WORK_DATE] = _parse_date(str(updates["work_date"])).strftime("%Y%m%d")

        if "due_date" in updates:
            d_raw = updates["due_date"]
            new_values[FIELD_DUE_DATE] = (
                _parse_date(str(d_raw)).strftime("%Y%m%d") if d_raw else None
            )

        if "work_type" in updates and updates["work_type"] is not None:
            wt_code, _ = resolve_option(catalog, FIELD_WORK_TYPE, updates["work_type"])
            new_values[FIELD_WORK_TYPE] = wt_code

        if "assignees" in updates and updates["assignees"] is not None:
            matched_assignees = resolve_members(catalog, list(updates["assignees"]))
            new_values[FIELD_ASSIGNEES] = [to_works_user_payload(u) for u in matched_assignees]

        if "requester_names" in updates:
            req_entries: list[dict[str, Any]] = []
            for rname in updates["requester_names"] or []:
                if str(rname).strip():
                    req_entries.append(resolve_single_contact(catalog, str(rname)))
            new_values[FIELD_REQ_USERS] = [to_works_user_payload(u) for u in req_entries] or None
            if "requester_depts" not in updates and req_entries:
                auto_depts: list[dict[str, Any]] = []
                seen_dids: set[str] = set()
                for u in req_entries:
                    did = u.get("dept_id")
                    dname = u.get("dept_name")
                    if did and dname and str(did) not in seen_dids:
                        seen_dids.add(str(did))
                        matched_dept = next(
                            (d for d in (catalog.get("departments") or []) if str(d.get("id")) == str(did)),
                            {"id": str(did), "name": dname},
                        )
                        auto_depts.append(matched_dept)
                new_values[FIELD_REQ_DEPTS] = [to_works_dept_payload(d) for d in auto_depts] or None

        if "requester_depts" in updates:
            dept_entries = [
                resolve_single_department(catalog, str(dname))
                for dname in (updates["requester_depts"] or [])
                if str(dname).strip()
            ]
            new_values[FIELD_REQ_DEPTS] = [to_works_dept_payload(d) for d in dept_entries] or None

        if "req_note" in updates:
            rn = updates["req_note"]
            new_values[FIELD_REQ_NOTE] = str(rn).strip() if rn else None

        if "content" in updates and updates["content"] is not None:
            new_content = str(updates["content"]).strip()
            if not new_content:
                raise ValueError("'content'(업무내용)는 비울 수 없습니다.")
            new_values[FIELD_CONTENT] = new_content

        if "remaining" in updates:
            rem = updates["remaining"]
            new_values[FIELD_REMAINING] = str(rem).strip() if rem else None

        if "estimated_mh" in updates:
            emh = updates["estimated_mh"]
            new_values[FIELD_EST_MH] = float(emh) if emh not in (None, "") else None

        excluded_routine_plans: list[dict[str, str]] = []
        if "planned_next_items" in updates:
            plan_titles: list[str] = []
            plan_details: list[str] = []
            plan_hours: list[float | None] = []
            plan_statuses: list[str] = []
            for p_item in updates["planned_next_items"] or []:
                if not isinstance(p_item, dict):
                    raise ValueError("planned_next_items 원소는 객체여야 합니다.")
                p_title = str(p_item.get("title") or "").strip()
                p_detail = str(p_item.get("detail") or "").strip()
                if not p_title or not p_detail:
                    raise ValueError("예정 업무(planned_next_items)는 title과 detail이 필요합니다.")
                if _is_routine_plan_item({"title": p_title, "detail": p_detail}):
                    excluded_routine_plans.append({"title": p_title, "detail": p_detail})
                    warnings.append(
                        f"상시 업무는 예정 업무에 제외합니다. (제외: {p_title} — {p_detail})"
                    )
                    continue
                p_hr_raw = p_item.get("expected_hours")
                p_hr = float(p_hr_raw) if p_hr_raw not in (None, "") else None
                p_goal_code, _ = resolve_option(
                    catalog, FIELD_PLAN_STATUS, p_item.get("goal_status") or "진행중"
                )
                plan_titles.append(p_title)
                plan_details.append(p_detail)
                plan_hours.append(p_hr)
                plan_statuses.append(p_goal_code)
            new_values[FIELD_PLAN_TITLES] = plan_titles or [None]
            new_values[FIELD_PLAN_DETAILS] = plan_details or [None]
            new_values[FIELD_PLAN_HOURS] = plan_hours or [None]
            new_values[FIELD_PLAN_STATUS] = plan_statuses or [None]

        cur_title = str(new_values.get(FIELD_TITLE) or "").strip()
        has_plans = any(bool(x) for x in (new_values.get(FIELD_PLAN_TITLES) or []))
        if (
            auto_plan_prefix
            and (bool(updates.get("is_plan")) or has_plans)
            and cur_title
            and not cur_title.startswith("[계획]")
        ):
            new_values[FIELD_TITLE] = f"[계획] {cur_title}"

        before_summary = self._decode_doc(
            catalog,
            {"id": cleaned_doc_id, "values": orig_values},
            detail_doc={"id": cleaned_doc_id, "values": orig_values},
        )
        after_summary = self._decode_doc(
            catalog,
            {"id": cleaned_doc_id, "values": new_values},
            detail_doc={"id": cleaned_doc_id, "values": new_values},
        )
        changes = self._compute_update_changes(before_summary, after_summary)
        if not changes:
            raise ValueError("기존 문서와 달라진 항목이 없습니다.")

        put_payload = dict(doc_data)
        put_payload["appletId"] = put_payload.get("appletId") or self.applet_id
        put_payload["id"] = cleaned_doc_id
        put_payload["values"] = new_values
        for k, v in new_values.items():
            if k in put_payload:
                put_payload[k] = v

        draft_id = f"wl-upd-{uuid.uuid4().hex[:8]}"
        preview = self._format_update_preview(
            draft_id=draft_id,
            doc_id=cleaned_doc_id,
            title=str(after_summary.get("title") or cleaned_doc_id),
            work_date=after_summary.get("date"),
            changes=changes,
            warnings=warnings,
        )

        drafts = self._load_drafts()
        drafts[draft_id] = {
            "draft_id": draft_id,
            "action": "update",
            "doc_id": cleaned_doc_id,
            "owner_user_id": self.context.user_id if self.context is not None else "master",
            "status": "pending",
            "created_at": datetime.now(tz=timezone.utc).isoformat(),
            "title": after_summary.get("title"),
            "changes": changes,
            "warnings": warnings,
            "excluded_routine_plans": excluded_routine_plans,
            "telegram_preview": preview,
            "before": before_summary,
            "after": after_summary,
            "put_payload": put_payload,
        }
        self._save_drafts(drafts)

        return {
            "ok": True,
            "draft_id": draft_id,
            "action": "update",
            "doc_id": cleaned_doc_id,
            "owner_user_id": self.context.user_id if self.context is not None else "master",
            "status": "pending",
            "changes": changes,
            "before": before_summary,
            "after": after_summary,
            "warnings": warnings,
            "excluded_routine_plans": excluded_routine_plans,
            "telegram_preview": preview,
        }

    @staticmethod
    def _format_delete_preview(
        draft_id: str,
        items: list[dict[str, Any]],
        reason: str | None = None,
    ) -> str:
        total_hours = round(sum(float(it.get("hours") or 0.0) for it in items), 2)
        lines = [
            f"🗑️ [다우오피스 업무 이력 삭제 승인 요청] ({draft_id})",
            f"대상: 115. DX파트 업무이력 | 총 {len(items)}건 · {total_hours}H",
        ]
        if reason and reason.strip():
            lines.append(f"사유: {reason.strip()}")
        for idx, item in enumerate(items, start=1):
            subs = item.get("sub_categories") or []
            sub_str = " > ".join(s.get("label") or "" for s in subs if isinstance(s, dict) and s.get("label"))
            cat_str = str(item.get("category") or "-")
            if sub_str:
                cat_str = f"{cat_str} > {sub_str}"
            assignees = ", ".join(item.get("assignees") or []) or "-"
            lines.extend(
                [
                    "",
                    "━━━━━━━━━━━━━━━━━━━━",
                    f"{idx}. [{item.get('date') or '-'}] {item.get('title') or item.get('id')}",
                    f"• 문서 ID: {item.get('id')}",
                    f"• 업무구분: {cat_str}",
                    f"• 수행자: {assignees} | 상태: {item.get('status') or '-'} | 시간: {item.get('hours') or 0}H",
                ]
            )
        lines.extend(["", "⚠️ 승인 시 위 문서가 다우오피스에서 영구 삭제됩니다. 진행할까요?"])
        return "\n".join(lines)

    def draft_delete_worklogs(
        self,
        doc_ids: list[str],
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Fetch existing worklog doc(s), enforce assignee RBAC, and create a dry-run deletion draft."""
        if not isinstance(doc_ids, list) or not doc_ids:
            raise ValueError("삭제할 문서 ID 목록(doc_ids)이 비어 있습니다.")

        cleaned_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in doc_ids:
            cid = str(raw_id or "").strip()
            if cid and cid not in seen:
                seen.add(cid)
                cleaned_ids.append(cid)
        if not cleaned_ids:
            raise ValueError("유효한 삭제 대상 문서 ID(doc_ids)가 없습니다.")

        catalog = self._ensure_catalog()
        client = self._get_client()

        self_id: str | None = None
        if self.context is not None and not self.context.is_master:
            self_member = self._resolve_self_member_for_user(catalog, self.context)
            self_id = str(self_member.get("id") or "")

        items: list[dict[str, Any]] = []
        for cid in cleaned_ids:
            raw = client.get_json(f"/gw/api/works/applets/{self.applet_id}/docs/{cid}")
            doc_data = raw.get("data")
            if not isinstance(doc_data, dict):
                raise DaouOfficeWorklogError(f"문서({cid}) 데이터를 불러오지 못했습니다.")

            orig_values = dict(doc_data.get("values") or {})
            if not orig_values:
                orig_values = {k: v for k, v in doc_data.items() if k.startswith("_")}

            if self_id is not None:
                existing_assignee_ids = {
                    str(u.get("id") or "")
                    for u in (orig_values.get(FIELD_ASSIGNEES) or [])
                    if isinstance(u, dict)
                }
                if self_id not in existing_assignee_ids:
                    raise PermissionDeniedError(
                        f"일반 사용자는 본인이 수행자인 업무 이력만 삭제할 수 있습니다. (문서 ID: {cid})"
                    )

            summary = self._decode_doc(
                catalog,
                {"id": cid, "values": orig_values},
                detail_doc={"id": cid, "values": orig_values},
            )
            summary["id"] = cid
            items.append(summary)

        draft_id = f"wl-del-{uuid.uuid4().hex[:8]}"
        preview = self._format_delete_preview(draft_id=draft_id, items=items, reason=reason)
        owner_uid = self.context.user_id if self.context is not None else "master"
        total_hours = round(sum(float(it.get("hours") or 0.0) for it in items), 2)

        drafts = self._load_drafts()
        drafts[draft_id] = {
            "draft_id": draft_id,
            "action": "delete",
            "doc_ids": cleaned_ids,
            "reason": reason.strip() if reason and reason.strip() else None,
            "owner_user_id": owner_uid,
            "status": "pending",
            "created_at": datetime.now(tz=timezone.utc).isoformat(),
            "items": items,
            "telegram_preview": preview,
        }
        self._save_drafts(drafts)

        return {
            "ok": True,
            "draft_id": draft_id,
            "action": "delete",
            "doc_ids": cleaned_ids,
            "item_count": len(items),
            "total_hours": total_hours,
            "owner_user_id": owner_uid,
            "status": "pending",
            "items": items,
            "telegram_preview": preview,
        }

    def _resolve_daily_report_slack_channel(self) -> str | None:
        env_ch = (getattr(self.cfg, "daily_report_slack_channel", None) or "").strip()
        if env_ch:
            return env_ch
        try:
            from src.core.vault import GcpVaultService

            slack_cfg = GcpVaultService(self.cfg).get_slack_config()
            vault_ch = (getattr(slack_cfg, "daily_report_channel_id", None) or "").strip()
            return vault_ch or None
        except (FileNotFoundError, ValueError, RuntimeError):
            return None

    @staticmethod
    def _format_daily_report_share_message(
        action: str,
        doc_summary: dict[str, Any],
        doc_url: str | None,
    ) -> str:
        work_date = str(doc_summary.get("date") or doc_summary.get("work_date") or "").strip() or "-"
        header_tag = " · 업데이트" if action == "update" else ""
        title = str(doc_summary.get("title") or "일간 업무 보고").strip()
        body = str(doc_summary.get("content") or "").strip()
        parts = [f"📋 *[DX파트 일간 업무 보고{header_tag}]* ({work_date}) — {title}"]
        if body:
            parts.append("")
            parts.append(body)
        if doc_url:
            parts.append("")
            parts.append(f"🔗 다우오피스 원문: {doc_url}")
        return "\n".join(parts)

    def _maybe_broadcast_daily_report(
        self,
        *,
        action: str,
        doc_summary: dict[str, Any],
        doc_url: str | None,
    ) -> dict[str, Any] | None:
        if not _is_daily_report_doc(doc_summary):
            return None
        channel_id = self._resolve_daily_report_slack_channel()
        if not channel_id:
            return None

        message = self._format_daily_report_share_message(action, doc_summary, doc_url)
        try:
            if self._broadcast_sender is not None:
                self._broadcast_sender(channel_id, message)
            else:
                from src.core.channels.slack import SlackChannelAdapter

                SlackChannelAdapter.from_vault(self.cfg).send_long_message(
                    message, target_id=channel_id
                )
            return {"shared": True, "channel_id": channel_id}
        except (ChannelError, ValueError, FileNotFoundError, RuntimeError) as exc:
            logger.warning("Daily report Slack broadcast failed (%s): %s", channel_id, exc)
            return {"shared": False, "channel_id": channel_id, "error": str(exc)}

    def submit_worklog_draft(
        self,
        draft_id: str,
        approval_timeout_seconds: int = 300,
    ) -> dict[str, Any]:
        """Request approval on the caller's channel and POST/PUT to DaouOffice upon approval."""
        drafts = self._load_drafts()
        draft = drafts.get(draft_id)
        if not isinstance(draft, dict):
            raise ValueError(f"초안 ID({draft_id!r})를 찾을 수 없습니다.")

        owner_uid = draft.get("owner_user_id")
        if (
            self.context is not None
            and not self.context.is_master
            and owner_uid is not None
            and owner_uid != self.context.user_id
        ):
            raise PermissionDeniedError("본인이 작성한 초안만 승인 및 등록할 수 있습니다.")

        if draft.get("status") == "submitted":
            return {
                "ok": False,
                "approved": False,
                "decision": "already_submitted",
                "draft_id": draft_id,
                "error": "이미 등록 완료된 초안입니다.",
                "created_docs": draft.get("created_docs") or [],
            }

        channel = self._get_channel()
        approval = channel.request_approval(
            summary=str(draft.get("telegram_preview") or f"업무 이력 초안 {draft_id} 등록 승인"),
            timeout_seconds=approval_timeout_seconds,
        )

        if approval.timed_out:
            return {
                "ok": False,
                "approved": False,
                "decision": "timeout",
                "draft_id": draft_id,
                "error": approval.error or "승인 응답 시간이 초과되었습니다.",
            }

        if not approval.approved:
            draft["status"] = "rejected"
            draft["updated_at"] = datetime.now(tz=timezone.utc).isoformat()
            self._save_drafts(drafts)
            return {
                "ok": False,
                "approved": False,
                "decision": approval.decision,
                "draft_id": draft_id,
            }

        client = self._get_client()
        origin = extract_origin(self.cfg.daouoffice_login_url)

        if draft.get("action") == "update":
            target_doc_id = str(draft.get("doc_id") or "")
            put_payload = draft.get("put_payload")
            if not target_doc_id or not isinstance(put_payload, dict):
                raise DaouOfficeWorklogError(f"수정 초안({draft_id}) 데이터가 손상되었습니다.")
            client.put_json(
                f"/gw/api/works/applets/{self.applet_id}/docs/{target_doc_id}",
                put_payload,
            )
            doc_url = f"{origin}/gw/app/works/applet/{self.applet_id}/doc/{target_doc_id}"
            draft["status"] = "submitted"
            draft["updated_at"] = datetime.now(tz=timezone.utc).isoformat()
            draft["updated_docs"] = [
                {
                    "title": draft.get("title") or target_doc_id,
                    "doc_id": target_doc_id,
                    "doc_url": doc_url,
                }
            ]
            self._save_drafts(drafts)
            share_info = self._maybe_broadcast_daily_report(
                action="update",
                doc_summary=draft.get("after") or {},
                doc_url=doc_url,
            )
            try:
                done_msg = (
                    f"✅ 다우오피스 업무 이력 수정 완료 ({draft_id})\n"
                    f"• 문서: {draft.get('title') or target_doc_id} ({target_doc_id})"
                )
                if share_info and share_info.get("shared"):
                    done_msg += f"\n📢 공용 Slack 채널({share_info['channel_id']})에도 공유 완료"
                channel.send_message(done_msg)
            except ChannelError as exc:
                logger.debug("Best-effort update notification failed: %s", exc)
            resp_out: dict[str, Any] = {
                "ok": True,
                "approved": True,
                "decision": "approved",
                "action": "update",
                "draft_id": draft_id,
                "doc_id": target_doc_id,
                "doc_url": doc_url,
                "changes": draft.get("changes") or [],
            }
            if share_info is not None:
                resp_out["daily_report_share"] = share_info
            return resp_out

        if draft.get("action") == "delete":
            target_ids = [str(x).strip() for x in (draft.get("doc_ids") or []) if str(x).strip()]
            if not target_ids:
                raise DaouOfficeWorklogError(f"삭제 초안({draft_id})에 대상 문서 ID가 없습니다.")
            items_by_id = {
                str(it.get("id") or ""): it
                for it in (draft.get("items") or [])
                if isinstance(it, dict)
            }
            deleted_docs: list[dict[str, Any]] = []
            del_errors: list[str] = []

            for doc_id in target_ids:
                title = str((items_by_id.get(doc_id) or {}).get("title") or doc_id)
                try:
                    client.delete_json(f"/gw/api/works/applets/{self.applet_id}/docs/{doc_id}")
                    deleted_docs.append({"doc_id": doc_id, "title": title})
                except DaouOfficeSessionExpiredError:
                    raise
                except DaouOfficeWorklogError as exc:
                    del_errors.append(f"{title} ({doc_id}): {exc}")

            draft["deleted_docs"] = deleted_docs
            draft["errors"] = del_errors
            draft["updated_at"] = datetime.now(tz=timezone.utc).isoformat()
            if not del_errors:
                draft["status"] = "submitted"
            elif deleted_docs:
                draft["status"] = "partial_failure"
            else:
                draft["status"] = "failed"
            self._save_drafts(drafts)

            if deleted_docs:
                try:
                    done_msg = f"🗑️ 다우오피스 업무 이력 {len(deleted_docs)}건 삭제 완료 ({draft_id})"
                    if del_errors:
                        done_msg += f"\n⚠️ 실패 {len(del_errors)}건: " + "; ".join(del_errors)
                    channel.send_message(done_msg)
                except ChannelError as exc:
                    logger.debug("Best-effort delete notification failed: %s", exc)

            return {
                "ok": len(del_errors) == 0,
                "approved": True,
                "decision": "approved",
                "action": "delete",
                "draft_id": draft_id,
                "deleted_count": len(deleted_docs),
                "deleted_docs": deleted_docs,
                "errors": del_errors,
            }

        created_docs: list[dict[str, Any]] = []
        errors: list[str] = []

        for idx, payload in enumerate(draft.get("payloads") or []):
            title = (draft.get("summaries") or [{}])[idx].get("title") or f"item-{idx + 1}"
            try:
                resp = client.post_json(
                    f"/gw/api/works/applets/{self.applet_id}/docs",
                    payload,
                )
                data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
                doc_id = str(data.get("id") or "")
                doc_url = (
                    f"{origin}/gw/app/works/applet/{self.applet_id}/doc/{doc_id}"
                    if doc_id
                    else None
                )
                created_docs.append(
                    {"title": title, "doc_id": doc_id, "doc_url": doc_url}
                )
            except DaouOfficeSessionExpiredError:
                raise
            except DaouOfficeWorklogError as exc:
                errors.append(f"{title}: {exc}")

        draft["created_docs"] = created_docs
        draft["errors"] = errors
        draft["updated_at"] = datetime.now(tz=timezone.utc).isoformat()
        if not errors:
            draft["status"] = "submitted"
        elif created_docs:
            draft["status"] = "partial_failure"
        else:
            draft["status"] = "failed"
        self._save_drafts(drafts)

        if created_docs:
            daily_share_info: dict[str, Any] | None = None
            summaries_list = draft.get("summaries") or []
            payloads_list = draft.get("payloads") or []
            for idx, created in enumerate(created_docs):
                if idx < len(summaries_list) and idx < len(payloads_list):
                    raw_vals = payloads_list[idx].get("values") or {}
                    doc_summary = {
                        **summaries_list[idx],
                        "content": raw_vals.get(FIELD_CONTENT) or summaries_list[idx].get("content"),
                    }
                    shared_res = self._maybe_broadcast_daily_report(
                        action="create",
                        doc_summary=doc_summary,
                        doc_url=created.get("doc_url"),
                    )
                    if shared_res is not None:
                        daily_share_info = shared_res

            # Best-effort incremental learning into local keyword/dept DB
            try:
                cached_catalog = load_catalog(self.catalog_path)
                if isinstance(cached_catalog, dict):
                    catalog_changed = False
                    for idx, _created in enumerate(created_docs):
                        if idx >= len(summaries_list):
                            break
                        s = summaries_list[idx]
                        subs = s.get("sub_categories") or []
                        sub1 = str(subs[0].get("label") or "") if len(subs) >= 1 and isinstance(subs[0], dict) else ""
                        sub2 = str(subs[1].get("label") or "") if len(subs) >= 2 and isinstance(subs[1], dict) else ""
                        if record_worklog_to_catalog(
                            cached_catalog,
                            category=str(s.get("category") or ""),
                            sub_category=sub1,
                            sub_category_2=sub2,
                            keyword=s.get("keyword"),
                            req_depts=list(s.get("req_depts") or []),
                        ):
                            catalog_changed = True
                    if catalog_changed:
                        save_catalog(self.catalog_path, cached_catalog)
            except Exception as exc:
                logger.debug("Best-effort catalog learning skipped: %s", exc)

            try:
                msg = f"✅ 다우오피스 업무 이력 {len(created_docs)}건 등록 완료 ({draft_id})"
                if daily_share_info and daily_share_info.get("shared"):
                    msg += f"\n📢 공용 Slack 채널({daily_share_info['channel_id']})에도 공유 완료"
                if errors:
                    msg += f"\n⚠️ 실패 {len(errors)}건: " + "; ".join(errors)
                channel.send_message(msg)
            except ChannelError as exc:
                logger.debug("Best-effort completion notification failed: %s", exc)
        else:
            daily_share_info = None

        result_payload: dict[str, Any] = {
            "ok": len(errors) == 0,
            "approved": True,
            "decision": "approved",
            "draft_id": draft_id,
            "submitted_count": len(created_docs),
            "created_docs": created_docs,
            "errors": errors,
        }
        if daily_share_info is not None:
            result_payload["daily_report_share"] = daily_share_info
        return result_payload
