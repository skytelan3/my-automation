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


def build_catalog_from_api_payloads(
    applet_id: str,
    base_payload: dict[str, Any],
    fields_payload: dict[str, Any],
    session_payload: dict[str, Any],
    collab_docs: list[dict[str, Any]],
    existing_catalog: dict[str, Any] | None = None,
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

    for doc in collab_docs:
        if not isinstance(doc, dict):
            continue
        vals = doc.get("values") if isinstance(doc.get("values"), dict) else doc
        for raw_user in vals.get(FIELD_REQ_USERS) or []:
            cleaned_user = _clean_user_entry(raw_user)
            if cleaned_user:
                contacts_by_id[cleaned_user["id"]] = cleaned_user
        for raw_dept in vals.get(FIELD_REQ_DEPTS) or []:
            cleaned_dept = _clean_dept_entry(raw_dept)
            if cleaned_dept:
                depts_by_id[cleaned_dept["id"]] = cleaned_dept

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
    }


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
    valid_sections = {"summary", "categories", "team_members", "contacts", "departments"}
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

    return {
        **base_meta,
        "counts": {
            "team_members": len(team_members),
            "dx_members": sum(1 for m in team_members if m.get("is_dx_member")),
            "categories": len(category_tree),
            "fields": len(fields),
            "contacts": len(catalog.get("contacts") or []),
            "departments": len(catalog.get("departments") or []),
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
