"""SQLite-backed gateway request and token usage history store."""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any

KST = timezone(timedelta(hours=9))

_SLACK_TOKEN_RE = re.compile(r"xox[bpa]-[A-Za-z0-9-]+")
_TELEGRAM_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")
_BEARER_TOKEN_RE = re.compile(r"ya29\.[A-Za-z0-9._-]+")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS request_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    date_kst TEXT NOT NULL,
    channel TEXT NOT NULL,
    user_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    command_name TEXT,
    prompt TEXT NOT NULL,
    profile_name TEXT,
    model TEXT,
    conversation_id TEXT,
    status TEXT NOT NULL,
    duration_seconds REAL,
    num_turns INTEGER,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    thinking_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    is_estimated INTEGER NOT NULL DEFAULT 1,
    response_preview TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_request_history_date_kst
    ON request_history (date_kst);
CREATE INDEX IF NOT EXISTS idx_request_history_user_date
    ON request_history (user_id, date_kst);
"""


def estimate_tokens(text: str | None) -> int:
    """Estimate token count heuristically from UTF-8 byte length (~3 bytes/token for mixed Korean/ASCII)."""
    cleaned = (text or "").strip()
    if not cleaned:
        return 0
    return max(1, (len(cleaned.encode("utf-8")) + 2) // 3)


def sanitize_history_text(text: str | None, max_len: int = 4000) -> str:
    """Redact bot/OAuth tokens and truncate long payloads before storing in history DB."""
    if not text:
        return ""
    cleaned = _SLACK_TOKEN_RE.sub("[REDACTED_SLACK_TOKEN]", str(text))
    cleaned = _TELEGRAM_TOKEN_RE.sub("[REDACTED_TG_TOKEN]", cleaned)
    cleaned = _BEARER_TOKEN_RE.sub("[REDACTED_OAUTH_TOKEN]", cleaned)
    if len(cleaned) > max_len:
        return cleaned[: max(0, max_len - 3)] + "..."
    return cleaned


def _parse_iso_date(raw: str) -> date:
    cleaned = raw.strip().replace("-", "")
    if len(cleaned) != 8 or not cleaned.isdigit():
        raise ValueError(f"잘못된 날짜 형식입니다 (YYYY-MM-DD 기대): {raw!r}")
    return datetime.strptime(cleaned, "%Y%m%d").date()


def resolve_history_range(
    period: str = "week",
    start_date: str | None = None,
    end_date: str | None = None,
    reference_date: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve period name ('today', 'yesterday', 'week', 'month', 'all', 'custom') in KST."""
    norm = (period or "week").strip().lower()
    if norm in {"오늘", "today"}:
        norm = "today"
    elif norm in {"어제", "yesterday"}:
        norm = "yesterday"
    elif norm in {"이번주", "주간", "week"}:
        norm = "week"
    elif norm in {"지난주", "last_week"}:
        norm = "last_week"
    elif norm in {"이번달", "월간", "month"}:
        norm = "month"
    elif norm in {"전체", "all"}:
        norm = "all"

    if norm == "all":
        return None, None

    if norm == "custom":
        if not start_date:
            raise ValueError("period='custom'인 경우 start_date가 필요합니다.")
        s_dt = _parse_iso_date(start_date)
        e_dt = _parse_iso_date(end_date) if end_date else s_dt
        if s_dt > e_dt:
            raise ValueError("start_date가 end_date보다 늦을 수 없습니다.")
        return s_dt.isoformat(), e_dt.isoformat()

    ref = _parse_iso_date(reference_date) if reference_date else datetime.now(tz=KST).date()
    if norm == "today":
        s_dt = e_dt = ref
    elif norm == "yesterday":
        s_dt = e_dt = ref - timedelta(days=1)
    elif norm == "week":
        s_dt = ref - timedelta(days=ref.weekday())
        e_dt = s_dt + timedelta(days=6)
    elif norm == "last_week":
        this_mon = ref - timedelta(days=ref.weekday())
        s_dt = this_mon - timedelta(days=7)
        e_dt = s_dt + timedelta(days=6)
    elif norm == "month":
        s_dt = ref.replace(day=1)
        e_dt = ref.replace(day=calendar.monthrange(ref.year, ref.month)[1])
    else:
        raise ValueError(
            "period는 today, yesterday, week, last_week, month, all, custom 중 하나여야 합니다."
        )
    return s_dt.isoformat(), e_dt.isoformat()


class RequestHistoryStore:
    """Thread-safe SQLite store for bot commands, prompts, and actual/estimated token usage."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._init_lock = threading.Lock()
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _ensure_schema(self) -> None:
        if self._initialized and self.db_path.is_file():
            return
        with self._init_lock:
            if self._initialized and self.db_path.is_file():
                return
            with self._connect() as conn:
                conn.executescript(_SCHEMA_SQL)
            self._initialized = True

    def record(
        self,
        *,
        channel: str,
        user_id: str,
        display_name: str,
        role: str,
        event_kind: str,
        prompt: str,
        status: str,
        command_name: str | None = None,
        profile_name: str | None = None,
        model: str | None = None,
        conversation_id: str | None = None,
        duration_seconds: float | None = None,
        num_turns: int | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        thinking_tokens: int = 0,
        cache_read_tokens: int = 0,
        total_tokens: int | None = None,
        is_estimated: bool = False,
        response_preview: str | None = None,
        error: str | None = None,
        created_at: datetime | None = None,
    ) -> int:
        """Persist one bot request or command event and return its inserted row id."""
        self._ensure_schema()
        now_kst = (created_at or datetime.now(tz=KST)).astimezone(KST)
        in_tok = max(0, int(input_tokens or 0))
        out_tok = max(0, int(output_tokens or 0))
        think_tok = max(0, int(thinking_tokens or 0))
        cache_tok = max(0, int(cache_read_tokens or 0))
        tot_tok = (
            max(0, int(total_tokens))
            if total_tokens is not None
            else (in_tok + out_tok)
        )

        safe_prompt = sanitize_history_text(prompt, max_len=4000)
        safe_resp = sanitize_history_text(response_preview, max_len=300) if response_preview else None
        safe_err = sanitize_history_text(error, max_len=400) if error else None

        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO request_history (
                    created_at, date_kst, channel, user_id, display_name, role,
                    event_kind, command_name, prompt, profile_name, model,
                    conversation_id, status, duration_seconds, num_turns,
                    input_tokens, output_tokens, thinking_tokens,
                    cache_read_tokens, total_tokens, is_estimated,
                    response_preview, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_kst.isoformat(timespec="seconds"),
                    now_kst.strftime("%Y-%m-%d"),
                    (channel or "unknown").strip().lower(),
                    (user_id or "unknown").strip(),
                    (display_name or user_id or "unknown").strip(),
                    (role or "user").strip().lower(),
                    (event_kind or "agent").strip().lower(),
                    command_name,
                    safe_prompt,
                    profile_name,
                    model,
                    conversation_id,
                    (status or "success").strip().lower(),
                    round(float(duration_seconds), 2)
                    if isinstance(duration_seconds, (int, float))
                    else None,
                    int(num_turns) if isinstance(num_turns, int) else None,
                    in_tok,
                    out_tok,
                    think_tok,
                    cache_tok,
                    tot_tok,
                    1 if is_estimated else 0,
                    safe_resp,
                    safe_err,
                ),
            )
            return int(cur.lastrowid or 0)

    def query_history(
        self,
        *,
        user_id: str | None = None,
        period: str = "week",
        start_date: str | None = None,
        end_date: str | None = None,
        profile_name: str | None = None,
        limit: int = 20,
        reference_date: str | None = None,
    ) -> dict[str, Any]:
        """Query aggregated request counts, token usage, per-user/profile stats, and recent entries."""
        if not (1 <= int(limit) <= 200):
            raise ValueError("limit은 1 이상 200 이하의 정수여야 합니다.")

        self._ensure_schema()
        s_date, e_date = resolve_history_range(
            period=period,
            start_date=start_date,
            end_date=end_date,
            reference_date=reference_date,
        )

        clauses: list[str] = []
        params: list[Any] = []
        if s_date is not None and e_date is not None:
            clauses.append("date_kst BETWEEN ? AND ?")
            params.extend([s_date, e_date])
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id.strip())
        if profile_name:
            clauses.append("profile_name = ?")
            params.append(profile_name.strip().lower())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._connect() as conn:
            agg = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_requests,
                    SUM(CASE WHEN event_kind = 'agent' THEN 1 ELSE 0 END) AS agent_requests,
                    SUM(CASE WHEN event_kind = 'builtin_command' THEN 1 ELSE 0 END) AS command_requests,
                    SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS success_count,
                    SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_count,
                    SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END) AS cancelled_count,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(thinking_tokens), 0) AS thinking_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                    SUM(CASE WHEN event_kind = 'agent' AND is_estimated = 0 THEN 1 ELSE 0 END) AS actual_token_records,
                    SUM(CASE WHEN event_kind = 'agent' AND is_estimated = 1 THEN 1 ELSE 0 END) AS estimated_token_records
                FROM request_history
                {where_sql}
                """,
                params,
            ).fetchone()

            by_user_rows = conn.execute(
                f"""
                SELECT
                    user_id,
                    MAX(display_name) AS display_name,
                    COUNT(*) AS requests,
                    SUM(CASE WHEN event_kind = 'agent' THEN 1 ELSE 0 END) AS agent_requests,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens
                FROM request_history
                {where_sql}
                GROUP BY user_id
                ORDER BY total_tokens DESC, requests DESC
                """,
                params,
            ).fetchall()

            by_profile_rows = conn.execute(
                f"""
                SELECT
                    COALESCE(profile_name, command_name, 'command') AS profile_or_cmd,
                    COALESCE(model, '-') AS model,
                    COUNT(*) AS requests,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM request_history
                {where_sql}
                GROUP BY COALESCE(profile_name, command_name, 'command'), COALESCE(model, '-')
                ORDER BY requests DESC, total_tokens DESC
                """,
                params,
            ).fetchall()

            recent_rows = conn.execute(
                f"""
                SELECT
                    id, created_at, date_kst, channel, user_id, display_name, role,
                    event_kind, command_name, prompt, profile_name, model,
                    status, duration_seconds, num_turns,
                    input_tokens, output_tokens, thinking_tokens, cache_read_tokens,
                    total_tokens, is_estimated, response_preview, error
                FROM request_history
                {where_sql}
                ORDER BY id DESC
                LIMIT ?
                """,
                [*params, int(limit)],
            ).fetchall()

        summary = {
            "total_requests": int(agg["total_requests"] or 0),
            "agent_requests": int(agg["agent_requests"] or 0),
            "command_requests": int(agg["command_requests"] or 0),
            "success_count": int(agg["success_count"] or 0),
            "error_count": int(agg["error_count"] or 0),
            "cancelled_count": int(agg["cancelled_count"] or 0),
            "total_tokens": int(agg["total_tokens"] or 0),
            "input_tokens": int(agg["input_tokens"] or 0),
            "output_tokens": int(agg["output_tokens"] or 0),
            "thinking_tokens": int(agg["thinking_tokens"] or 0),
            "cache_read_tokens": int(agg["cache_read_tokens"] or 0),
            "actual_token_records": int(agg["actual_token_records"] or 0),
            "estimated_token_records": int(agg["estimated_token_records"] or 0),
        }

        return {
            "ok": True,
            "db_path": str(self.db_path),
            "period": period,
            "start_date": s_date,
            "end_date": e_date,
            "user_id_filter": user_id,
            "profile_filter": profile_name,
            "summary": summary,
            "by_user": [dict(r) for r in by_user_rows],
            "by_profile": [dict(r) for r in by_profile_rows],
            "recent": [dict(r) for r in recent_rows],
        }


def format_history_summary(report: dict[str, Any], *, is_master: bool = False) -> str:
    """Render a compact Korean summary of request history & token usage for chat replies."""
    s = report.get("summary") or {}
    period_label = (
        f"{report['start_date']} ~ {report['end_date']}"
        if report.get("start_date") and report.get("end_date")
        else "전체 기간"
    )
    scope_label = f" (사용자: {report['user_id_filter']})" if report.get("user_id_filter") else (" (전체 팀원)" if is_master else "")

    lines = [
        f"🧾 *[봇 요청·토큰 이력]* {period_label}{scope_label}",
        f"• 총 요청: {s.get('total_requests', 0):,}건 "
        f"(AI {s.get('agent_requests', 0):,} · 명령 {s.get('command_requests', 0):,} | "
        f"성공 {s.get('success_count', 0)} · 오류 {s.get('error_count', 0)})",
        f"• 총 토큰: {s.get('total_tokens', 0):,} "
        f"(입력 {s.get('input_tokens', 0):,} / 출력 {s.get('output_tokens', 0):,} / "
        f"사고 {s.get('thinking_tokens', 0):,} | "
        f"실측 {s.get('actual_token_records', 0)}건 · 추정 {s.get('estimated_token_records', 0)}건)",
    ]

    if is_master and report.get("by_user"):
        lines.append("")
        lines.append("*[사용자별 집계]*")
        for u in (report.get("by_user") or [])[:10]:
            lines.append(
                f"• {u['display_name']} (`{u['user_id']}`): "
                f"{u['requests']}건 · {int(u['total_tokens'] or 0):,} tok"
            )

    if report.get("by_profile"):
        lines.append("")
        lines.append("*[프로필·모델별]*")
        for p in (report.get("by_profile") or [])[:8]:
            lines.append(
                f"• `{p['profile_or_cmd']}` ({p['model']}): "
                f"{p['requests']}건 · {int(p['total_tokens'] or 0):,} tok"
            )

    recent = report.get("recent") or []
    lines.append("")
    if not recent:
        lines.append("해당 기간의 요청 이력이 없습니다.")
        return "\n".join(lines)

    lines.append(f"*[최근 요청 {min(len(recent), 10)}건]*")
    for row in recent[:10]:
        ts_short = str(row.get("created_at") or "")[5:16].replace("T", " ")
        prompt_one = " ".join(str(row.get("prompt") or "").splitlines()).strip()
        if len(prompt_one) > 45:
            prompt_one = prompt_one[:42] + "..."
        tag = row.get("profile_name") or row.get("command_name") or row.get("event_kind")
        tok = int(row.get("total_tokens") or 0)
        est_mark = "~" if row.get("is_estimated") else ""
        who = f"{row.get('display_name')} | " if is_master else ""
        lines.append(
            f"• [{ts_short}] {who}`{tag}` · {est_mark}{tok:,} tok · {row.get('status')} — {prompt_one}"
        )

    return "\n".join(lines)
