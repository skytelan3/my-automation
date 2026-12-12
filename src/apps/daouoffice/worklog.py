"""DaouOffice '115. 연구개발기획실 DX파트 업무이력관리' query & catalog sync service."""

from __future__ import annotations

import calendar
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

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
    save_catalog,
    summarize_catalog,
)
from src.core.config import AppConfig, load_config

KST = timezone(timedelta(hours=9))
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


class DaouOfficeWorklogService:
    """Service for syncing reference catalogs and querying team worklogs in DaouOffice Works."""

    def __init__(
        self,
        cfg: AppConfig | None = None,
        api_client: Any | None = None,
        applet_id: str = DEFAULT_WORKLOG_APPLET_ID,
    ) -> None:
        self.cfg = cfg or load_config()
        self._injected_client = api_client
        self.applet_id = applet_id

    @property
    def state_dir(self) -> Path:
        """Directory storing DaouOffice runtime state and local catalog cache."""
        return self.cfg.app_state_dir("daouoffice")

    @property
    def storage_state_path(self) -> Path:
        """Path to Playwright storage_state.json."""
        return self.state_dir / DEFAULT_STORAGE_STATE_FILENAME

    @property
    def catalog_path(self) -> Path:
        """Path to local non-synced worklog_catalog.json."""
        return self.state_dir / CATALOG_FILENAME

    def _get_client(self) -> Any:
        if self._injected_client is not None:
            return self._injected_client
        origin = extract_origin(self.cfg.daouoffice_login_url)
        return _DaouOfficeApiClient(origin, self.storage_state_path)

    def sync_catalog(self, collab_scan_pages: int = 3) -> dict[str, Any]:
        """Fetch Works schema, DX-part members, and collaborator contacts into local cache."""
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
