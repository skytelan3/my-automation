"""DaouOffice '115. 연구개발기획실 DX파트 업무이력관리' query & catalog sync service."""

from __future__ import annotations

import calendar
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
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
    load_catalog,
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
    ) -> None:
        self.cfg = cfg or load_config()
        self._injected_client = api_client
        self.applet_id = applet_id
        self.context = context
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

    def sync_catalog(self, collab_scan_pages: int = 3) -> dict[str, Any]:
        """Fetch Works schema, DX-part members, and collaborator contacts into local cache."""
        if self.context is not None:
            require_master(self.context, "daouoffice.sync_catalog")
        if not (0 <= collab_scan_pages <= 20):
            raise ValueError("collab_scan_pages must be between 0 and 20.")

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

        catalog = build_catalog_from_api_payloads(
            applet_id=self.applet_id,
            base_payload=base_payload,
            fields_payload=fields_payload,
            session_payload=session_payload,
            collab_docs=collab_docs,
            existing_catalog=existing,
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
    ) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
        if not isinstance(raw_item, dict):
            raise ValueError(f"항목 #{idx + 1}은 객체(dict)여야 합니다.")

        warnings: list[str] = []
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
        elif status_label == "진행중":
            warnings.append(f"항목 #{idx + 1}({raw_title}): 상태가 '진행중'이지만 진행률(%)이 비어 있습니다.")

        work_type_code, work_type_label = resolve_option(
            catalog, FIELD_WORK_TYPE, raw_item.get("work_type") or "사내근무"
        )

        sub_cids = CATEGORY_SUBFIELD_MAP.get(cat_code, [])
        sub_values: dict[str, Any] = {cid: None for cid in ALL_SUBCATEGORY_CIDS}
        sub_labels: list[dict[str, str]] = []
        fields_meta = catalog.get("fields") or {}

        if sub_cids:
            primary_cid = sub_cids[0]
            primary_meta = fields_meta.get(primary_cid) or {}
            sub_input = raw_item.get("sub_category")
            if sub_input is not None and str(sub_input).strip() != "":
                s_code, s_label = resolve_option(catalog, primary_cid, sub_input)
                sub_values[primary_cid] = s_code
                sub_labels.append({"field": primary_meta.get("label") or primary_cid, "label": s_label})
            elif primary_meta.get("required"):
                allowed = ", ".join(o["label"] for o in (primary_meta.get("active_options") or []))
                raise ValueError(
                    f"항목 #{idx + 1}({cat_label})은 하위 구분('{primary_meta.get('label')}')이 필수입니다. "
                    f"선택 가능: [{allowed}]"
                )

        if len(sub_cids) > 1 and raw_item.get("sub_category_2") not in (None, ""):
            sec_cid = sub_cids[1]
            sec_meta = fields_meta.get(sec_cid) or {}
            s2_code, s2_label = resolve_option(catalog, sec_cid, raw_item["sub_category_2"])
            sub_values[sec_cid] = s2_code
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

        if cat_label == "유관 부서 협업 검증" and not req_users_entries:
            warnings.append(f"항목 #{idx + 1}({raw_title}): 유관 부서 협업 업무이지만 담당자(요청자)가 비어 있습니다.")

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
            "planned_next_items": planned_summary,
        }
        return payload, summary, warnings

    @staticmethod
    def _format_telegram_preview(
        draft_id: str,
        summaries: list[dict[str, Any]],
        total_hours: float,
    ) -> str:
        lines = [
            f"📝 [다우오피스 업무 이력 등록 승인 요청] ({draft_id})",
            f"대상: 115. DX파트 업무이력 | 총 {len(summaries)}건 · {total_hours}H",
            "",
        ]
        for idx, item in enumerate(summaries, start=1):
            sub_txt = " / ".join(s["label"] for s in item.get("sub_categories") or [])
            cat_line = f"{item['category']}" + (f" > {sub_txt}" if sub_txt else "")
            hrs_txt = f"{item['hours']}H" if item.get("hours") is not None else "-"
            assignees_txt = ", ".join(item.get("assignees") or [])
            lines.append(f"{idx}. [{item['work_date']}] {item['title']}")
            lines.append(
                f"   • 분류: {cat_line} | 상태: {item['status']} | 시간: {hrs_txt}"
                + (f" | 수행자: {assignees_txt}" if assignees_txt else "")
            )
            if item.get("req_users") or item.get("req_depts"):
                depts = ", ".join(item.get("req_depts") or [])
                users = ", ".join(item.get("req_users") or [])
                lines.append(f"   • 요청: {depts} / {users}".strip())
            preview_body = " ".join(str(item.get("content") or "").splitlines()).strip()
            if len(preview_body) > 120:
                preview_body = preview_body[:117] + "..."
            lines.append(f"   • 내용: {preview_body}")
            if item.get("planned_next_items"):
                lines.append(f"   • 명일 예정 업무(표): {len(item['planned_next_items'])}건")
        lines.append("")
        lines.append("등록을 진행할까요?")
        text = "\n".join(lines)
        if len(text) > 3800:
            text = text[:3790] + "\n... (이하 생략)"
        return text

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

        for idx, raw_item in enumerate(items):
            payload, summary, item_warnings = self._build_single_draft_item(
                catalog, raw_item, idx, auto_plan_prefix=auto_plan_prefix
            )
            payloads.append(payload)
            summaries.append(summary)
            warnings.extend(item_warnings)

        total_hours = round(sum(float(s.get("hours") or 0.0) for s in summaries), 2)
        draft_id = f"wl-{uuid.uuid4().hex[:8]}"
        telegram_preview = self._format_telegram_preview(draft_id, summaries, total_hours)

        drafts = self._load_drafts()
        drafts[draft_id] = {
            "draft_id": draft_id,
            "owner_user_id": self.context.user_id if self.context is not None else "master",
            "status": "pending",
            "created_at": datetime.now(tz=timezone.utc).isoformat(),
            "item_count": len(summaries),
            "total_hours": total_hours,
            "warnings": warnings,
            "telegram_preview": telegram_preview,
            "summaries": summaries,
            "payloads": payloads,
        }
        self._save_drafts(drafts)

        return {
            "ok": True,
            "draft_id": draft_id,
            "owner_user_id": self.context.user_id if self.context is not None else "master",
            "status": "pending",
            "item_count": len(summaries),
            "total_hours": total_hours,
            "items": summaries,
            "warnings": warnings,
            "telegram_preview": telegram_preview,
        }

    def submit_worklog_draft(
        self,
        draft_id: str,
        approval_timeout_seconds: int = 300,
    ) -> dict[str, Any]:
        """Request approval on the caller's channel for a pending draft and POST to DaouOffice upon approval."""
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
            try:
                msg = f"✅ 다우오피스 업무 이력 {len(created_docs)}건 등록 완료 ({draft_id})"
                if errors:
                    msg += f"\n⚠️ 실패 {len(errors)}건: " + "; ".join(errors)
                channel.send_message(msg)
            except ChannelError as exc:
                logger.debug("Best-effort completion notification failed: %s", exc)

        return {
            "ok": len(errors) == 0,
            "approved": True,
            "decision": "approved",
            "draft_id": draft_id,
            "submitted_count": len(created_docs),
            "created_docs": created_docs,
            "errors": errors,
        }
