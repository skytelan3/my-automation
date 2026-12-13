"""Local reference catalog cache for DaouOffice DX-part worklog categories and contacts."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

DEFAULT_WORKLOG_APPLET_ID = "1518763437272985600"
DEFAULT_WORKLOG_APPLET_NAME = "115. 연구개발기획실 DX파트 업무이력관리"
CATALOG_FILENAME = "worklog_catalog.json"

FIELD_TITLE = "_km53mb8km"
FIELD_KEYWORD = "_jdtfyb63k"
FIELD_CATEGORY = "_vvxzmr25s"
FIELD_STATUS = "_smuigt9v9"
FIELD_PROGRESS = "_54pkw0hpx"
FIELD_ASSIGNEES = "_wc8xr2uqh"
FIELD_WORK_TYPE = "_a4sm9iy6n"
FIELD_REQ_DEPTS = "_l9yze8kx9"
FIELD_REQ_USERS = "_rojwk3v9j"
FIELD_REQ_NOTE = "_v1r7sjhzd"
FIELD_DUE_DATE = "_9za91zg2v"
FIELD_EST_MH = "_ewciyesz1"
FIELD_CONTENT = "_r4ly7zrr9"
FIELD_REMAINING = "_ztbwikrqg"
FIELD_WORK_DATE = "_t4p7n0vym"
FIELD_HOURS = "_swusl4vav"
FIELD_PLAN_TITLES = "_4b1krhayy"
FIELD_PLAN_DETAILS = "_7ifhjbr1s"
FIELD_PLAN_HOURS = "_5cqaig2kj"
FIELD_PLAN_STATUS = "_34feq2jt4"

CATEGORY_SUBFIELD_MAP: dict[str, list[str]] = {
    "0": ["_t6fdejqc0", "_4imcyd3az"],
    "6": ["_4xs2as6z8"],
    "1": ["_je5xz6khy", "_ujjx41uab"],
    "2": ["_m7c7baluu"],
    "4": ["_dt17rxixo"],
    "5": ["_pw15689j9"],
}


def _clean_user_entry(raw: Any, is_dx_member: bool | None = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    uid = str(raw.get("id") or "").strip()
    name = str(raw.get("name") or "").strip()
    if not uid or not name:
        return None
    position = str(raw.get("position") or "").strip()
    dept_name = str(raw.get("deptName") or "").strip()
    full_name = str(raw.get("fullName") or (f"{name} {position}".strip())).strip()
    entry: dict[str, Any] = {
        "id": uid,
        "name": name,
        "position": position,
        "full_name": full_name,
        "dept_id": str(raw.get("deptId") or "").strip() or None,
        "dept_name": dept_name or None,
        "login_id": str(raw.get("loginId") or "").strip() or None,
    }
    if is_dx_member is not None:
        entry["is_dx_member"] = is_dx_member
    return entry


def _clean_dept_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    did = str(raw.get("id") or "").strip()
    name = str(raw.get("name") or "").strip()
    if not did or not name:
        return None
    return {
        "id": did,
        "name": name,
        "code": str(raw.get("code") or "").strip() or None,
    }


def _is_active_option(display_text: str) -> bool:
    cleaned = display_text.strip()
    if not cleaned:
        return False
    if cleaned == "선택안함":
        return False
    if "미사용" in cleaned:
        return False
    return True


def _clean_option_label(raw: str | None) -> str:
    cleaned = (raw or "").strip()
    if not cleaned or cleaned == "선택안함":
        return ""
    return cleaned


def _extract_doc_labels(
    parsed_fields: dict[str, dict[str, Any]], vals: dict[str, Any]
) -> tuple[str, str, str]:
    """Decode category and 1st/2nd subcategory display labels from raw doc values."""
    cat_code = vals.get(FIELD_CATEGORY)
    if cat_code is None:
        return "", "", ""
    cat_key = str(cat_code).strip()
    cat_opts = (parsed_fields.get(FIELD_CATEGORY) or {}).get("options") or {}
    cat_label = _clean_option_label(cat_opts.get(cat_key))
    if not cat_label:
        return "", "", ""

    sub_cids = CATEGORY_SUBFIELD_MAP.get(cat_key, [])
    sub1_label = ""
    sub2_label = ""
    if len(sub_cids) >= 1:
        sub1_val = vals.get(sub_cids[0])
        if sub1_val is not None:
            s1_opts = (parsed_fields.get(sub_cids[0]) or {}).get("options") or {}
            sub1_label = _clean_option_label(s1_opts.get(str(sub1_val).strip()))
    if len(sub_cids) >= 2:
        sub2_val = vals.get(sub_cids[1])
        if sub2_val is not None:
            s2_opts = (parsed_fields.get(sub_cids[1]) or {}).get("options") or {}
            sub2_label = _clean_option_label(s2_opts.get(str(sub2_val).strip()))
    return cat_label, sub1_label, sub2_label


def _record_keyword_count(
    keyword_stats: dict[str, dict[str, int]],
    cat_label: str,
    sub1_label: str,
    sub2_label: str,
    keyword: str | None,
) -> bool:
    """Increment historical keyword frequency in exact 3-part bucket key."""
    cat = _clean_option_label(cat_label)
    sub1 = _clean_option_label(sub1_label)
    sub2 = _clean_option_label(sub2_label)
    kw = " ".join((keyword or "").split()).strip()
    if not cat or not kw:
        return False
    key = f"{cat}|{sub1}|{sub2}"
    bucket = keyword_stats.setdefault(key, {})
    bucket[kw] = int(bucket.get(kw, 0)) + 1
    return True


def _record_dept_subcat_count(
    dept_subcat_stats: dict[str, dict[str, int]],
    dept_name: str | None,
    sub1_label: str | None,
) -> bool:
    """Increment historical collab department -> 1st subcategory frequency."""
    dept = (dept_name or "").strip()
    sub1 = _clean_option_label(sub1_label)
    if not dept or not sub1:
        return False
    bucket = dept_subcat_stats.setdefault(dept, {})
    bucket[sub1] = int(bucket.get(sub1, 0)) + 1
    return True


def _copy_nested_stats(raw: Any) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    if not isinstance(raw, dict):
        return out
    for outer_k, inner in raw.items():
        if not isinstance(outer_k, str) or not isinstance(inner, dict):
            continue
        cleaned_inner: dict[str, int] = {}
        for inner_k, cnt in inner.items():
            if isinstance(inner_k, str) and isinstance(cnt, (int, float)) and int(cnt) > 0:
                cleaned_inner[inner_k] = int(cnt)
        if cleaned_inner:
            out[outer_k] = cleaned_inner
    return out


def build_catalog_from_api_payloads(
    applet_id: str,
    base_payload: dict[str, Any],
    fields_payload: dict[str, Any],
    session_payload: dict[str, Any],
    collab_docs: list[dict[str, Any]],
    existing_catalog: dict[str, Any] | None = None,
    recent_docs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build or refresh a local worklog reference catalog from DaouOffice API responses."""
    base_data = base_payload.get("data") if isinstance(base_payload.get("data"), dict) else {}
    session_data = (
        session_payload.get("data") if isinstance(session_payload.get("data"), dict) else {}
    )
    fields_data = fields_payload.get("data") if isinstance(fields_payload.get("data"), list) else []

    admins_raw = base_data.get("admins") if isinstance(base_data.get("admins"), list) else []
    me_id = str(session_data.get("id") or "").strip()
    me_from_admins = next(
        (a for a in admins_raw if isinstance(a, dict) and str(a.get("id") or "") == me_id),
        None,
    )
    me_entry = _clean_user_entry(me_from_admins or session_data) or {}
    dx_dept_id = me_entry.get("dept_id")

    team_members: list[dict[str, Any]] = []
    seen_member_ids: set[str] = set()
    for admin in admins_raw:
        if not isinstance(admin, dict):
            continue
        dept_name = str(admin.get("deptName") or "").strip()
        dept_id = str(admin.get("deptId") or "").strip()
        position = str(admin.get("position") or "").strip()
        is_dx = (
            dept_name == "DX파트"
            or (bool(dx_dept_id) and dept_id == dx_dept_id)
        ) and position != "상무"
        cleaned = _clean_user_entry(admin, is_dx_member=is_dx)
        if cleaned and cleaned["id"] not in seen_member_ids:
            seen_member_ids.add(cleaned["id"])
            team_members.append(cleaned)

    parsed_fields: dict[str, dict[str, Any]] = {}
    for fld in fields_data:
        if not isinstance(fld, dict):
            continue
        cid = str(fld.get("cid") or "").strip()
        if not cid:
            continue
        props = fld.get("properties") if isinstance(fld.get("properties"), dict) else {}
        options_map: dict[str, str] = {}
        active_options: list[dict[str, str]] = []
        for opt in fld.get("options") or []:
            if not isinstance(opt, dict):
                continue
            val = opt.get("value")
            if val is None:
                continue
            val_str = str(val)
            text = str(opt.get("displayText") or "").strip()
            options_map[val_str] = text
            if _is_active_option(text):
                active_options.append({"value": val_str, "label": text})

        parsed_fields[cid] = {
            "cid": cid,
            "label": str(fld.get("label") or "").strip(),
            "field_type": fld.get("fieldType"),
            "value_type": fld.get("valueType"),
            "required": bool(props.get("required")),
            "multiple": bool(fld.get("multiple")),
            "options": options_map,
            "active_options": active_options,
        }

    contacts_by_id: dict[str, dict[str, Any]] = {}
    depts_by_id: dict[str, dict[str, Any]] = {}

    if isinstance(existing_catalog, dict):
        for c in existing_catalog.get("contacts") or []:
            if isinstance(c, dict) and c.get("id"):
                contacts_by_id[str(c["id"])] = dict(c)
        for d in existing_catalog.get("departments") or []:
            if isinstance(d, dict) and d.get("id"):
                depts_by_id[str(d["id"])] = dict(d)

    docs_for_stats: list[dict[str, Any]] = []
    seen_doc_ids: set[str] = set()
    for doc in list(collab_docs or []) + list(recent_docs or []):
        if not isinstance(doc, dict):
            continue
        raw_doc_id = doc.get("id")
        if raw_doc_id is not None and str(raw_doc_id).strip():
            doc_id = str(raw_doc_id).strip()
            if doc_id in seen_doc_ids:
                continue
            seen_doc_ids.add(doc_id)
        docs_for_stats.append(doc)

    keyword_stats: dict[str, dict[str, int]] = {}
    dept_subcat_stats: dict[str, dict[str, int]] = {}

    for doc in docs_for_stats:
        vals = doc.get("values") if isinstance(doc.get("values"), dict) else doc
        doc_depts: list[str] = []
        for raw_user in vals.get(FIELD_REQ_USERS) or []:
            cleaned_user = _clean_user_entry(raw_user)
            if cleaned_user:
                contacts_by_id[cleaned_user["id"]] = cleaned_user
                if cleaned_user.get("dept_name"):
                    doc_depts.append(str(cleaned_user["dept_name"]))
        explicit_depts: list[str] = []
        for raw_dept in vals.get(FIELD_REQ_DEPTS) or []:
            cleaned_dept = _clean_dept_entry(raw_dept)
            if cleaned_dept:
                depts_by_id[cleaned_dept["id"]] = cleaned_dept
                explicit_depts.append(cleaned_dept["name"])

        cat_label, sub1_label, sub2_label = _extract_doc_labels(parsed_fields, vals)
        if cat_label:
            _record_keyword_count(
                keyword_stats,
                cat_label,
                sub1_label,
                sub2_label,
                vals.get(FIELD_KEYWORD),
            )
            if cat_label == "유관 부서 협업 검증" and sub1_label:
                for dept_name in explicit_depts or doc_depts:
                    _record_dept_subcat_count(dept_subcat_stats, dept_name, sub1_label)

    if not docs_for_stats and isinstance(existing_catalog, dict):
        keyword_stats = _copy_nested_stats(existing_catalog.get("keyword_stats"))
        dept_subcat_stats = _copy_nested_stats(existing_catalog.get("dept_subcat_stats"))

    contacts = sorted(
        contacts_by_id.values(),
        key=lambda x: (str(x.get("dept_name") or ""), str(x.get("name") or "")),
    )
    departments = sorted(
        depts_by_id.values(),
        key=lambda x: str(x.get("name") or ""),
    )

    return {
        "applet_id": applet_id,
        "applet_name": str(base_data.get("name") or DEFAULT_WORKLOG_APPLET_NAME),
        "synced_at": datetime.now(tz=timezone.utc).isoformat(),
        "me": me_entry,
        "team_members": team_members,
        "fields": parsed_fields,
        "category_subfield_map": CATEGORY_SUBFIELD_MAP,
        "contacts": contacts,
        "departments": departments,
        "keyword_stats": keyword_stats,
        "dept_subcat_stats": dept_subcat_stats,
    }


def record_worklog_to_catalog(
    catalog: dict[str, Any],
    *,
    category: str,
    sub_category: str = "",
    sub_category_2: str = "",
    keyword: str | None = None,
    req_depts: list[str] | None = None,
) -> bool:
    """Incrementally record an approved worklog's keyword and dept mapping into local catalog."""
    changed = False
    keyword_stats = catalog.setdefault("keyword_stats", {})
    if isinstance(keyword_stats, dict) and keyword:
        if _record_keyword_count(keyword_stats, category, sub_category, sub_category_2, keyword):
            changed = True

    dept_stats = catalog.setdefault("dept_subcat_stats", {})
    if (
        isinstance(dept_stats, dict)
        and _clean_option_label(category) == "유관 부서 협업 검증"
        and _clean_option_label(sub_category)
        and req_depts
    ):
        for dept_name in req_depts:
            if _record_dept_subcat_count(dept_stats, dept_name, sub_category):
                changed = True
    return changed


_DEPT_COLLAB_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("기술", ("기술지원", "신속대응", "장애대응", "솔루션", "itsm", "사업관리")),
    ("개발", ("개발", "시각화팀", "큐브")),
    ("영업", ("영업", "컨설팅", "경영관리")),
)


def infer_collab_sub_category(
    catalog: dict[str, Any], dept_names: list[str]
) -> tuple[str | None, str | None]:
    """Infer '유관 부서 구분' from historical dept mappings or guideline dept patterns."""
    cleaned_depts = [str(d).strip() for d in (dept_names or []) if str(d).strip()]
    if not cleaned_depts:
        return None, None

    dept_stats = catalog.get("dept_subcat_stats") or {}
    if isinstance(dept_stats, dict):
        agg: dict[str, int] = {}
        for dept in cleaned_depts:
            bucket = dept_stats.get(dept)
            if isinstance(bucket, dict):
                for sub1, cnt in bucket.items():
                    if isinstance(cnt, (int, float)) and int(cnt) > 0:
                        agg[sub1] = agg.get(sub1, 0) + int(cnt)
        if agg:
            total = sum(agg.values())
            top_sub1, top_cnt = sorted(agg.items(), key=lambda kv: (-kv[1], kv[0]))[0]
            if total >= 2 and (top_cnt / total) >= 0.70:
                return top_sub1, f"이력 DB 자동 유추 {round(top_cnt * 100 / total)}%"

    matched_labels: set[str] = set()
    for dept in cleaned_depts:
        lowered = dept.lower()
        dept_hit: str | None = None
        for label, tokens in _DEPT_COLLAB_KEYWORDS:
            if any(tok in lowered for tok in tokens):
                dept_hit = label
                break
        if dept_hit is None:
            return None, None
        matched_labels.add(dept_hit)

    if len(matched_labels) == 1:
        return next(iter(matched_labels)), "요청부서 기준 자동 유추"
    return None, None


def infer_keyword(
    catalog: dict[str, Any],
    *,
    category: str,
    sub_category: str = "",
    sub_category_2: str = "",
    title: str = "",
) -> tuple[str | None, str | None]:
    """Infer worklog Keyword from historical DB (>=70% / title match) or standard rules."""
    cat = _clean_option_label(category)
    sub1 = _clean_option_label(sub_category)
    sub2 = _clean_option_label(sub_category_2)
    title_lower = (title or "").strip().lower()
    if not cat:
        return None, None

    keyword_stats = catalog.get("keyword_stats") or {}
    exact_counts: dict[str, int] = {}
    fallback_counts: dict[str, int] = {}

    if isinstance(keyword_stats, dict):
        exact_key = f"{cat}|{sub1}|{sub2}"
        raw_exact = keyword_stats.get(exact_key)
        if isinstance(raw_exact, dict):
            exact_counts = {
                str(k): int(v)
                for k, v in raw_exact.items()
                if isinstance(k, str) and isinstance(v, (int, float)) and int(v) > 0
            }
        if exact_counts:
            total = sum(exact_counts.values())
            top_kw, top_cnt = sorted(exact_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
            if total >= 2 and (top_cnt / total) >= 0.70:
                return top_kw, f"이력 DB 자동 유추 {round(top_cnt * 100 / total)}%"

        if sub2:
            prefix = f"{cat}|{sub1}|"
            for k, raw_bucket in keyword_stats.items():
                if isinstance(k, str) and k.startswith(prefix) and isinstance(raw_bucket, dict):
                    for kw, cnt in raw_bucket.items():
                        if isinstance(kw, str) and isinstance(cnt, (int, float)) and int(cnt) > 0:
                            fallback_counts[kw] = fallback_counts.get(kw, 0) + int(cnt)
            if fallback_counts:
                total = sum(fallback_counts.values())
                top_kw, top_cnt = sorted(fallback_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
                if total >= 2 and (top_cnt / total) >= 0.70:
                    return top_kw, f"이력 DB 자동 유추 {round(top_cnt * 100 / total)}%"

        search_pool = exact_counts or fallback_counts
        if search_pool and title_lower:
            title_matches = [
                (kw, cnt)
                for kw, cnt in search_pool.items()
                if len(kw) >= 2 and kw.lower() in title_lower
            ]
            if title_matches:
                best_kw, _ = max(title_matches, key=lambda kv: (len(kv[0]), kv[1]))
                return best_kw, "이력 DB+제목 일치 자동 유추"

    # Priority 2: Deterministic guideline rules
    if cat == "유관 부서 협업 검증" and sub1 and sub2:
        return f"{sub1} 지원 - {sub2}", "표준 규칙 자동 유추"
    if cat in {
        "연구 과제 검증 인프라 환경 관리",
        "실증 환경 배포 및 안정성 검증",
        "교육",
        "통합 검증 업무",
    } and sub1:
        return sub1, "표준 규칙 자동 유추"
    if cat == "내부 업무":
        if sub1 == "일반 회의":
            return "회의", "표준 규칙 자동 유추"
        if sub1 == "업무 인수 인계":
            return "업무 인수 인계", "표준 규칙 자동 유추"
        if sub1 == "정기 보고서":
            if "일간" in title_lower:
                return "일간 보고", "표준 규칙 자동 유추"
            if "주간" in title_lower:
                return "주간 보고", "표준 규칙 자동 유추"
            if "월간" in title_lower:
                return "월간 보고", "표준 규칙 자동 유추"

    return None, None


def load_catalog(path: Path) -> dict[str, Any] | None:
    """Read local worklog_catalog.json if present."""
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"Invalid worklog catalog format at {path}")
    return parsed


def save_catalog(path: Path, catalog: dict[str, Any]) -> None:
    """Persist local worklog_catalog.json outside the Git repository."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")


def decode_field_value(catalog: dict[str, Any], cid: str, value: Any) -> str | None:
    """Translate a radio/select numeric code into its displayText label."""
    if value is None:
        return None
    fields = catalog.get("fields") or {}
    fld = fields.get(cid)
    if not isinstance(fld, dict):
        return None
    options = fld.get("options") or {}
    return options.get(str(value))


def search_contacts(catalog: dict[str, Any], query: str) -> list[dict[str, Any]]:
    """Find cached collaborator contacts matching name, full_name, or dept_name."""
    needle = query.strip().lower()
    contacts = catalog.get("contacts") or []
    if not needle:
        return list(contacts)
    matches = []
    for c in contacts:
        if not isinstance(c, dict):
            continue
        haystack = " ".join(
            str(c.get(k) or "") for k in ("name", "full_name", "dept_name", "position")
        ).lower()
        if needle in haystack:
            matches.append(c)
    return matches


def resolve_members(
    catalog: dict[str, Any], member_names: list[str] | None = None
) -> list[dict[str, Any]]:
    """Resolve DX-part team members from catalog, optionally filtered by name."""
    all_members = [
        m for m in (catalog.get("team_members") or []) if isinstance(m, dict)
    ]
    dx_members = [m for m in all_members if m.get("is_dx_member")]
    base_pool = dx_members or all_members

    if not member_names:
        return base_pool

    cleaned_queries = [q.strip().lower() for q in member_names if q and q.strip()]
    if not cleaned_queries:
        return base_pool

    matched: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for q in cleaned_queries:
        hits = [
            m
            for m in all_members
            if q in str(m.get("name") or "").lower()
            or q in str(m.get("full_name") or "").lower()
        ]
        if not hits:
            raise ValueError(f"팀원을 찾을 수 없습니다: {q!r}")
        for m in hits:
            mid = str(m["id"])
            if mid not in seen_ids:
                seen_ids.add(mid)
                matched.append(m)
    return matched


def summarize_catalog(
    catalog: dict[str, Any],
    section: str = "summary",
    query: str | None = None,
) -> dict[str, Any]:
    """Return a structured summary or filtered section of the cached catalog."""
    valid_sections = {
        "summary",
        "categories",
        "team_members",
        "contacts",
        "departments",
        "keywords",
    }
    if section not in valid_sections:
        raise ValueError(f"Unknown catalog section: {section!r}")

    fields = catalog.get("fields") or {}
    cat_field = fields.get(FIELD_CATEGORY) or {}
    category_tree: list[dict[str, Any]] = []
    for opt in cat_field.get("active_options") or []:
        val = opt["value"]
        sub_cids = (catalog.get("category_subfield_map") or {}).get(val, [])
        sub_groups = []
        for sub_cid in sub_cids:
            sub_fld = fields.get(sub_cid)
            if isinstance(sub_fld, dict):
                sub_groups.append(
                    {
                        "cid": sub_cid,
                        "label": sub_fld.get("label"),
                        "options": sub_fld.get("active_options") or [],
                    }
                )
        category_tree.append(
            {
                "value": val,
                "label": opt["label"],
                "sub_fields": sub_groups,
            }
        )

    team_members = catalog.get("team_members") or []
    contacts = search_contacts(catalog, query or "") if query else (catalog.get("contacts") or [])
    departments = catalog.get("departments") or []
    if query and section == "departments":
        q = query.strip().lower()
        departments = [d for d in departments if q in str(d.get("name") or "").lower()]

    base_meta = {
        "applet_id": catalog.get("applet_id"),
        "applet_name": catalog.get("applet_name"),
        "synced_at": catalog.get("synced_at"),
        "me": catalog.get("me"),
    }

    if section == "categories":
        return {
            **base_meta,
            "categories": category_tree,
            "statuses": (fields.get(FIELD_STATUS) or {}).get("active_options") or [],
            "work_types": (fields.get(FIELD_WORK_TYPE) or {}).get("active_options") or [],
            "plan_goal_statuses": (fields.get(FIELD_PLAN_STATUS) or {}).get("active_options") or [],
        }
    if section == "team_members":
        return {**base_meta, "team_members": team_members}
    if section == "contacts":
        return {**base_meta, "contacts_count": len(contacts), "contacts": contacts}
    if section == "departments":
        return {**base_meta, "departments_count": len(departments), "departments": departments}

    keyword_stats = catalog.get("keyword_stats") or {}
    dept_subcat_stats = catalog.get("dept_subcat_stats") or {}

    if section == "keywords":
        q_lower = (query or "").strip().lower()
        keyword_buckets: list[dict[str, Any]] = []
        if isinstance(keyword_stats, dict):
            for bucket_key, raw_counts in keyword_stats.items():
                if not isinstance(bucket_key, str) or not isinstance(raw_counts, dict):
                    continue
                valid_items = [
                    (str(kw), int(cnt))
                    for kw, cnt in raw_counts.items()
                    if isinstance(kw, str) and isinstance(cnt, (int, float)) and int(cnt) > 0
                ]
                if not valid_items:
                    continue
                if q_lower and q_lower not in bucket_key.lower() and not any(
                    q_lower in kw.lower() for kw, _ in valid_items
                ):
                    continue
                valid_items.sort(key=lambda kv: (-kv[1], kv[0]))
                total = sum(cnt for _, cnt in valid_items)
                keyword_buckets.append(
                    {
                        "key": bucket_key,
                        "total": total,
                        "top_keywords": [
                            {
                                "keyword": kw,
                                "count": cnt,
                                "share_pct": round(cnt * 100 / total, 1),
                            }
                            for kw, cnt in valid_items[:10]
                        ],
                    }
                )
        keyword_buckets.sort(key=lambda b: (-b["total"], b["key"]))

        filtered_dept_stats: dict[str, dict[str, int]] = {}
        if isinstance(dept_subcat_stats, dict):
            for dept_name, raw_sub in dept_subcat_stats.items():
                if not isinstance(dept_name, str) or not isinstance(raw_sub, dict):
                    continue
                if q_lower and q_lower not in dept_name.lower() and not any(
                    q_lower in str(sk).lower() for sk in raw_sub.keys()
                ):
                    continue
                cleaned_sub = {
                    str(sk): int(sv)
                    for sk, sv in raw_sub.items()
                    if isinstance(sv, (int, float)) and int(sv) > 0
                }
                if cleaned_sub:
                    filtered_dept_stats[dept_name] = cleaned_sub

        return {
            **base_meta,
            "buckets_count": len(keyword_buckets),
            "keyword_buckets": keyword_buckets,
            "dept_subcat_stats": filtered_dept_stats,
        }

    return {
        **base_meta,
        "counts": {
            "team_members": len(team_members),
            "dx_members": sum(1 for m in team_members if m.get("is_dx_member")),
            "categories": len(category_tree),
            "fields": len(fields),
            "contacts": len(catalog.get("contacts") or []),
            "departments": len(catalog.get("departments") or []),
            "keyword_buckets": len(keyword_stats) if isinstance(keyword_stats, dict) else 0,
            "dept_mappings": len(dept_subcat_stats) if isinstance(dept_subcat_stats, dict) else 0,
        },
        "dx_members": [m.get("full_name") for m in team_members if m.get("is_dx_member")],
        "categories": [
            {
                "value": c["value"],
                "label": c["label"],
                "sub_labels": [sf["label"] for sf in c["sub_fields"]],
            }
            for c in category_tree
        ],
    }


def resolve_option(
    catalog: dict[str, Any], cid: str, value_or_label: str | int
) -> tuple[str, str]:
    """Resolve a Works option code or label against active options for a field."""
    fields = catalog.get("fields") or {}
    fld = fields.get(cid)
    if not isinstance(fld, dict):
        raise ValueError(f"기준 정보에 필드({cid})가 없습니다.")

    options: dict[str, str] = fld.get("options") or {}
    active: list[dict[str, str]] = fld.get("active_options") or []
    fld_label = fld.get("label") or cid

    raw_str = str(value_or_label).strip()
    if not raw_str:
        allowed = ", ".join(opt["label"] for opt in active)
        raise ValueError(f"'{fld_label}' 값이 비어 있습니다. 선택 가능: [{allowed}]")

    if raw_str in options:
        lbl = options[raw_str]
        if lbl == "선택안함" or raw_str == "-999":
            allowed = ", ".join(opt["label"] for opt in active)
            raise ValueError(f"'{fld_label}'에 '선택안함'은 사용할 수 없습니다. 선택 가능: [{allowed}]")
        return raw_str, lbl

    lowered = raw_str.lower()
    for opt in active:
        if opt["label"].strip().lower() == lowered:
            return opt["value"], opt["label"]

    partial = [opt for opt in active if lowered in opt["label"].strip().lower()]
    if len(partial) == 1:
        return partial[0]["value"], partial[0]["label"]
    if len(partial) > 1:
        candidates = ", ".join(opt["label"] for opt in partial)
        raise ValueError(f"'{fld_label}' 값 {raw_str!r}이(가) 모호합니다. 후보: [{candidates}]")

    allowed = ", ".join(opt["label"] for opt in active)
    raise ValueError(
        f"'{fld_label}'에서 {raw_str!r}을(를) 찾을 수 없습니다. 선택 가능: [{allowed}]"
    )


def resolve_single_contact(catalog: dict[str, Any], name_or_query: str) -> dict[str, Any]:
    """Resolve a unique collaborator contact (or team member) by name/query."""
    needle = name_or_query.strip()
    if not needle:
        raise ValueError("담당자 이름이 비어 있습니다.")

    pool: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for entry in list(catalog.get("contacts") or []) + list(catalog.get("team_members") or []):
        if isinstance(entry, dict) and entry.get("id"):
            eid = str(entry["id"])
            if eid not in seen_ids:
                seen_ids.add(eid)
                pool.append(entry)

    lowered = needle.lower()
    exact = [
        c
        for c in pool
        if str(c.get("full_name") or "").strip().lower() == lowered
        or str(c.get("name") or "").strip().lower() == lowered
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        names = ", ".join(
            f"{c.get('full_name')}({c.get('dept_name') or '-'})" for c in exact
        )
        raise ValueError(f"담당자 {needle!r}이(가) 여러 명 있습니다. 부서/직급을 포함해 지정해 주세요: [{names}]")

    partial = [
        c
        for c in pool
        if lowered
        in " ".join(
            str(c.get(k) or "") for k in ("name", "full_name", "dept_name", "position")
        ).lower()
    ]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(
            f"{c.get('full_name')}({c.get('dept_name') or '-'})" for c in partial[:8]
        )
        raise ValueError(f"담당자 {needle!r} 검색 결과가 여러 건입니다: [{names}]")

    raise ValueError(
        f"로컬 캐시에서 담당자 {needle!r}을(를) 찾을 수 없습니다. "
        "daouoffice-sync-catalog를 다시 실행하거나 이름/부서를 확인해 주세요."
    )


def resolve_single_department(catalog: dict[str, Any], name_or_query: str) -> dict[str, Any]:
    """Resolve a unique department entry from cached departments."""
    needle = name_or_query.strip()
    if not needle:
        raise ValueError("요청부서 이름이 비어 있습니다.")

    depts = [d for d in (catalog.get("departments") or []) if isinstance(d, dict) and d.get("id")]
    lowered = needle.lower()
    exact = [d for d in depts if str(d.get("name") or "").strip().lower() == lowered]
    if len(exact) == 1:
        return exact[0]

    partial = [d for d in depts if lowered in str(d.get("name") or "").lower()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(str(d.get("name")) for d in partial[:8])
        raise ValueError(f"요청부서 {needle!r} 검색 결과가 여러 건입니다: [{names}]")

    raise ValueError(f"로컬 캐시에서 요청부서 {needle!r}을(를) 찾을 수 없습니다.")


def to_works_user_payload(entry: dict[str, Any]) -> dict[str, Any]:
    """Convert a cached user entry into a Works doc API user object."""
    payload: dict[str, Any] = {
        "id": str(entry["id"]),
        "name": entry.get("name"),
        "position": entry.get("position"),
        "fullName": entry.get("full_name"),
        "deptId": entry.get("dept_id"),
        "deptName": entry.get("dept_name"),
        "loginId": entry.get("login_id"),
    }
    return {k: v for k, v in payload.items() if v is not None}


def to_works_dept_payload(entry: dict[str, Any]) -> dict[str, Any]:
    """Convert a cached department entry into a Works doc API department object."""
    payload: dict[str, Any] = {
        "id": str(entry["id"]),
        "name": entry.get("name"),
        "code": entry.get("code"),
    }
    return {k: v for k, v in payload.items() if v is not None}
