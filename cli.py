"""Local CLI helper for testing Vault and inspecting my-automation MCP server."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
from pathlib import Path
import sys

from src.apps.daouoffice import (
    DaouOfficeAuthError,
    DaouOfficeAuthService,
    DaouOfficeWorklogError,
    DaouOfficeWorklogService,
)
from src.core.config import load_config
from src.core.telegram import TelegramApiError, TelegramService, discover_chat_ids
from src.core.telegram_bridge import AgyCliBackend, TelegramBridge
from src.core.vault import GcpVaultService
from src.mcp_server import mcp


def cmd_check_vault(secret_names: list[str] | None = None) -> int:
    """Run GCP Secret Manager health check and print masked summary."""
    cfg = load_config()
    result = GcpVaultService(cfg).health_check(secret_names=secret_names)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))

    if not result.credentials_file_exists:
        print(
            "\n[안내] GCP 서비스 계정 키 파일이 아직 없습니다.\n"
            f"  1) GCP Console (프로젝트: {cfg.gcp_project_id})에서 'Secret Manager Secret Accessor' 역할의 서비스 계정(예: my-automation-vault) JSON 키를 발급하세요.\n"
            f"  2) 다운로드한 키를 '{cfg.gcp_credentials_path}' 경로에 저장하세요.\n"
            "  3) Secret Manager에 'daouoffice-credentials' (필수) 및 'telegram-bot-config' (2단계) 시크릿을 등록하세요."
        )
        return 1

    if not result.ok:
        print("\n[안내] 필수 시크릿 조회에 실패했습니다. 위 errors 항목을 확인해 주세요.")
        return 1

    tg_ready = result.secrets.get(cfg.telegram_secret_name, {}).get("ready", False)
    if secret_names is None and not tg_ready:
        print("\n[안내] 다우오피스 시크릿은 정상이며, 'telegram-bot-config'는 2단계에서 등록하면 됩니다.")
    else:
        print("\n[완료] GCP Secret Manager 시크릿 점검을 통과했습니다.")
    return 0


def cmd_mcp_info() -> int:
    """Print registered MCP server name, tools, and runtime directory paths."""
    cfg = load_config()
    tools = asyncio.run(mcp.list_tools())
    info = {
        "server_name": mcp.name,
        "tools": [
            {
                "name": t.name,
                "description": t.description,
            }
            for t in tools
        ],
        "project_dir": str(cfg.project_dir),
        "runtime_dir": str(cfg.runtime_dir),
        "gcp_project_id": cfg.gcp_project_id,
        "gcp_credentials_path": str(cfg.gcp_credentials_path),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_telegram_find_chat_id() -> int:
    """Prompt for bot token securely and print recent chat IDs."""
    token = getpass.getpass("Telegram Bot Token (입력 내용은 화면에 표시되지 않습니다): ").strip()
    if not token:
        print(json.dumps({"ok": False, "error": "봇 토큰이 비어 있습니다."}, ensure_ascii=False, indent=2))
        return 1
    try:
        info = discover_chat_ids(token)
    except (ValueError, TelegramApiError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1

    print(json.dumps({"ok": True, **info}, ensure_ascii=False, indent=2))
    if not info["chats"]:
        print(
            "\n[안내] 최근 대화 기록이 없습니다. 텔레그램에서 해당 봇에게 '/start' 메시지를 먼저 보낸 뒤 다시 실행해 주세요."
        )
    return 0


def cmd_telegram_send(text: str) -> int:
    """Send a test message using telegram-bot-config from GCP Secret Manager."""
    try:
        result = TelegramService.from_vault(load_config()).send_message(text)
    except (FileNotFoundError, ValueError, TelegramApiError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_telegram_ask_otp(
    prompt: str,
    timeout: int,
    digits: int | None,
    delete_user_message: bool = True,
) -> int:
    """Request an OTP via Telegram and print masked confirmation metadata."""
    try:
        result = TelegramService.from_vault(load_config()).ask_otp(
            prompt=prompt,
            timeout_seconds=timeout,
            digits=digits,
            delete_user_message=delete_user_message,
        )
    except (FileNotFoundError, ValueError, TelegramApiError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_safe_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def cmd_telegram_approval(summary: str, timeout: int) -> int:
    """Send an approval button prompt via Telegram and wait for user decision."""
    try:
        result = TelegramService.from_vault(load_config()).request_approval(
            summary=summary,
            timeout_seconds=timeout,
        )
    except (FileNotFoundError, ValueError, TelegramApiError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def cmd_daouoffice_draft(json_str: str | None = None, json_file: str | None = None) -> int:
    """Validate and preview a worklog draft from JSON input without submitting."""
    try:
        if json_file:
            raw = Path(json_file).read_text(encoding="utf-8")
        elif json_str:
            raw = json_str
        else:
            raise ValueError("--json 또는 --json-file 중 하나를 지정해야 합니다.")
        parsed = json.loads(raw)
        items = parsed if isinstance(parsed, list) else [parsed]
        res = DaouOfficeWorklogService(load_config()).draft_worklogs(items=items)
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_submit(draft_id: str, timeout: int = 300) -> int:
    """Request Telegram approval and submit a saved worklog draft to DaouOffice."""
    try:
        res = DaouOfficeWorklogService(load_config()).submit_worklog_draft(
            draft_id=draft_id, approval_timeout_seconds=timeout
        )
    except (
        FileNotFoundError,
        ValueError,
        TelegramApiError,
        DaouOfficeWorklogError,
        RuntimeError,
    ) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_sync_catalog(pages: int = 3) -> int:
    """Sync DaouOffice DX-part categories and contacts to local cache."""
    try:
        res = DaouOfficeWorklogService(load_config()).sync_catalog(collab_scan_pages=pages)
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_catalog(section: str = "summary", query: str | None = None) -> int:
    """Print cached DaouOffice worklog categories or contacts."""
    try:
        res = DaouOfficeWorklogService(load_config()).get_catalog_info(
            section=section, query=query
        )
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_worklogs(
    period: str = "today",
    reference_date: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    member_names: list[str] | None = None,
    include_details: bool | None = None,
) -> int:
    """Query DX-part team worklogs for today, week, month, or custom range."""
    try:
        res = DaouOfficeWorklogService(load_config()).get_team_worklogs(
            period=period,
            reference_date=reference_date,
            start_date=start_date,
            end_date=end_date,
            member_names=member_names,
            include_details=include_details,
        )
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_status(check_live: bool = True) -> int:
    """Check saved DaouOffice session state."""
    try:
        status = DaouOfficeAuthService(load_config()).check_session_status(
            check_live=check_live
        )
    except (FileNotFoundError, ValueError, DaouOfficeAuthError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(status.to_dict(), ensure_ascii=False, indent=2))
    return 0 if status.ok else 1


def cmd_daouoffice_login(
    force_relogin: bool = False,
    headless: bool = True,
    otp_timeout: int = 120,
) -> int:
    """Run DaouOffice login (session reuse or Vault credentials + Telegram OTP)."""
    try:
        result = DaouOfficeAuthService(load_config()).login(
            force_relogin=force_relogin,
            otp_timeout_seconds=otp_timeout,
            headless=headless,
        )
    except (
        FileNotFoundError,
        ValueError,
        TelegramApiError,
        DaouOfficeAuthError,
        RuntimeError,
    ) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def cmd_daouoffice_draft(json_str: str | None = None, json_file: str | None = None) -> int:
    """Validate and preview a worklog draft from JSON input without submitting."""
    try:
        if json_file:
            raw = Path(json_file).read_text(encoding="utf-8")
        elif json_str:
            raw = json_str
        else:
            raise ValueError("--json 또는 --json-file 중 하나를 지정해야 합니다.")
        parsed = json.loads(raw)
        items = parsed if isinstance(parsed, list) else [parsed]
        res = DaouOfficeWorklogService(load_config()).draft_worklogs(items=items)
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_submit(draft_id: str, timeout: int = 300) -> int:
    """Request Telegram approval and submit a saved worklog draft to DaouOffice."""
    try:
        res = DaouOfficeWorklogService(load_config()).submit_worklog_draft(
            draft_id=draft_id, approval_timeout_seconds=timeout
        )
    except (
        FileNotFoundError,
        ValueError,
        TelegramApiError,
        DaouOfficeWorklogError,
        RuntimeError,
    ) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_sync_catalog(pages: int = 3) -> int:
    """Sync DaouOffice DX-part categories and contacts to local cache."""
    try:
        res = DaouOfficeWorklogService(load_config()).sync_catalog(collab_scan_pages=pages)
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_catalog(section: str = "summary", query: str | None = None) -> int:
    """Print cached DaouOffice worklog categories or contacts."""
    try:
        res = DaouOfficeWorklogService(load_config()).get_catalog_info(
            section=section, query=query
        )
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_daouoffice_worklogs(
    period: str = "today",
    reference_date: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    member_names: list[str] | None = None,
    include_details: bool | None = None,
) -> int:
    """Query DX-part team worklogs for today, week, month, or custom range."""
    try:
        res = DaouOfficeWorklogService(load_config()).get_team_worklogs(
            period=period,
            reference_date=reference_date,
            start_date=start_date,
            end_date=end_date,
            member_names=member_names,
            include_details=include_details,
        )
    except (FileNotFoundError, ValueError, DaouOfficeWorklogError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="my-automation MCP 로컬 점검 도구")
    sub = parser.add_subparsers(dest="command", required=True)

    p_vault = sub.add_parser("check-vault", help="GCP Secret Manager 연결 및 시크릿 준비 상태 점검")
    p_vault.add_argument(
        "--secrets",
        nargs="+",
        default=None,
        help="점검할 시크릿 이름 목록 (미지정 시 daouoffice-credentials, telegram-bot-config 확인)",
    )

    sub.add_parser("mcp-info", help="MCP 서버 이름, 등록된 도구 목록 및 런타임 경로 확인")

    sub.add_parser(
        "telegram-find-chat-id",
        help="봇 토큰을 안전하게 입력받아 본인 Telegram chat_id 조회",
    )

    p_tg_send = sub.add_parser("telegram-send", help="Telegram 알림 메시지 발송 테스트")
    p_tg_send.add_argument("text", help="발송할 메시지 내용")

    p_tg_otp = sub.add_parser("telegram-ask-otp", help="Telegram OTP 입력 요청 테스트")
    p_tg_otp.add_argument(
        "--prompt",
        default="🔐 OTP 인증 코드를 입력해 주세요.",
        help="사용자에게 보낼 OTP 요청 문구",
    )
    p_tg_otp.add_argument("--timeout", type=int, default=120, help="대기 시간(초)")
    p_tg_otp.add_argument(
        "--digits",
        type=int,
        default=6,
        help="요구할 숫자 자릿수 (0 이하 지정 시 자유 형식)",
    )
    p_tg_otp.add_argument(
        "--keep-message",
        action="store_true",
        help="OTP 수신 후 사용자가 입력한 텔레그램 메시지를 자동 삭제하지 않고 유지",
    )

    p_tg_app = sub.add_parser("telegram-approval", help="Telegram [승인/거절] 인라인 버튼 테스트")
    p_tg_app.add_argument("summary", help="승인 요청 요약 메시지")
    p_tg_app.add_argument("--timeout", type=int, default=300, help="대기 시간(초)")

    p_daou_status = sub.add_parser(
        "daouoffice-status", help="저장된 다우오피스 세션 상태 확인"
    )
    p_daou_status.add_argument(
        "--offline",
        action="store_true",
        help="브라우저 접속 없이 로컬 storage_state.json 파일 존재 여부만 확인",
    )

    p_daou_login = sub.add_parser(
        "daouoffice-login", help="다우오피스 로그인 및 세션 저장 테스트"
    )
    p_daou_login.add_argument(
        "--force",
        action="store_true",
        help="저장된 세션을 건너뛰고 ID/PW(+OTP) 재로그인 수행",
    )
    p_daou_login.add_argument(
        "--headed",
        action="store_true",
        help="브라우저 창을 띄워서 로그인 과정 확인",
    )
    p_daou_login.add_argument(
        "--otp-timeout",
        type=int,
        default=120,
        help="텔레그램 OTP 입력 대기 시간(초)",
    )

    p_daou_sync = sub.add_parser(
        "daouoffice-sync-catalog",
        help="115. DX파트 업무구분·팀원·담당자 로컬 캐시 동기화",
    )
    p_daou_sync.add_argument(
        "--pages",
        type=int,
        default=3,
        help="유관 부서 담당자 수집을 위해 스캔할 협업 이력 페이지 수",
    )

    p_daou_cat = sub.add_parser(
        "daouoffice-catalog",
        help="로컬에 캐시된 업무구분·팀원·담당자 정보 조회",
    )
    p_daou_cat.add_argument(
        "--section",
        choices=["summary", "categories", "team_members", "contacts", "departments"],
        default="summary",
        help="조회할 섹션",
    )
    p_daou_cat.add_argument("--query", default=None, help="담당자/부서 검색어")

    p_daou_wl = sub.add_parser(
        "daouoffice-worklogs",
        help="DX파트 팀원 일간·주간·월간 업무 이력 조회",
    )
    p_daou_wl.add_argument(
        "--period",
        choices=["today", "yesterday", "week", "last_week", "month", "last_month", "custom"],
        default="today",
        help="조회 기간",
    )
    p_daou_wl.add_argument("--date", default=None, help="기준 날짜 (YYYY-MM-DD)")
    p_daou_wl.add_argument("--start", default=None, help="custom 시작일 (YYYY-MM-DD)")
    p_daou_wl.add_argument("--end", default=None, help="custom 종료일 (YYYY-MM-DD)")
    p_daou_wl.add_argument("--members", nargs="+", default=None, help="조회할 팀원 이름 목록")
    detail_grp = p_daou_wl.add_mutually_exclusive_group()
    detail_grp.add_argument("--details", action="store_true", help="본문(업무내용)까지 상세 조회")
    detail_grp.add_argument("--no-details", action="store_true", help="목록 요약만 조회")

    p_daou_draft = sub.add_parser(
        "daouoffice-draft",
        help="업무 이력 초안 생성 및 검증 (Dry-run, 실제 등록 안 함)",
    )
    draft_src = p_daou_draft.add_mutually_exclusive_group(required=True)
    draft_src.add_argument("--json", dest="json_str", help="초안 항목 JSON 문자열")
    draft_src.add_argument("--json-file", dest="json_file", help="초안 항목 JSON 파일 경로")

    p_daou_submit = sub.add_parser(
        "daouoffice-submit",
        help="텔레그램 [승인/거절] 확인 후 저장된 초안을 다우오피스에 등록",
    )
    p_daou_submit.add_argument("draft_id", help="daouoffice-draft가 발급한 초안 ID")
    p_daou_submit.add_argument("--timeout", type=int, default=300, help="텔레그램 승인 대기 시간(초)")

    p_tg_bridge = sub.add_parser(
        "telegram-bridge",
        help="텔레그램 양방향 브리지 데몬 실행 (메시지 수신 -> Antigravity CLI -> 진행/결과 응답)",
    )
    p_tg_bridge.add_argument(
        "--mode",
        choices=["auto", "accept-edits", "plan"],
        default="auto",
        help="Antigravity CLI 실행 모드 (기본: auto)",
    )
    p_tg_bridge.add_argument(
        "--model",
        default=None,
        help="사용할 모델 지정 (미지정 시 CLI 기본값)",
    )
    p_tg_bridge.add_argument(
        "--poll-timeout",
        type=int,
        default=20,
        help="Telegram getUpdates long-polling 대기 시간(초)",
    )
    p_tg_bridge.add_argument(
        "--task-timeout",
        type=int,
        default=600,
        help="단일 요청 최대 실행 시간(초)",
    )

    return parser


def cmd_telegram_bridge(
    mode: str = "auto",
    model: str | None = None,
    poll_timeout: int = 20,
    task_timeout: int = 600,
) -> int:
    """Start the Telegram <-> Antigravity CLI bidirectional bridge daemon."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    cfg = load_config()
    telegram = TelegramService.from_vault(cfg)
    backend = AgyCliBackend(
        project_dir=cfg.project_dir,
        mode=mode,
        model=model,
        timeout_seconds=task_timeout,
    )
    exe = backend._resolve_executable()
    print(
        f"[my-automation] Telegram 브리지를 시작합니다.\n"
        f"  - workspace : {cfg.project_dir}\n"
        f"  - agy cli   : {exe} (mode={mode})\n"
        f"  - broker    : {cfg.app_state_dir('telegram_broker')}\n"
        "종료하려면 Ctrl+C 를 누르세요."
    )
    bridge = TelegramBridge(
        cfg=cfg,
        telegram=telegram,
        backend=backend,
        poll_timeout=poll_timeout,
    )
    bridge.run_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "check-vault":
        return cmd_check_vault(secret_names=args.secrets)
    if args.command == "mcp-info":
        return cmd_mcp_info()
    if args.command == "telegram-find-chat-id":
        return cmd_telegram_find_chat_id()
    if args.command == "telegram-send":
        return cmd_telegram_send(args.text)
    if args.command == "telegram-ask-otp":
        digits = args.digits if args.digits > 0 else None
        return cmd_telegram_ask_otp(
            args.prompt,
            args.timeout,
            digits,
            delete_user_message=not args.keep_message,
        )
    if args.command == "telegram-approval":
        return cmd_telegram_approval(args.summary, args.timeout)
    if args.command == "daouoffice-status":
        return cmd_daouoffice_status(check_live=not args.offline)
    if args.command == "daouoffice-login":
        return cmd_daouoffice_login(
            force_relogin=args.force,
            headless=not args.headed,
            otp_timeout=args.otp_timeout,
        )
    if args.command == "daouoffice-sync-catalog":
        return cmd_daouoffice_sync_catalog(pages=args.pages)
    if args.command == "daouoffice-catalog":
        return cmd_daouoffice_catalog(section=args.section, query=args.query)
    if args.command == "daouoffice-worklogs":
        include_details = True if args.details else (False if args.no_details else None)
        return cmd_daouoffice_worklogs(
            period=args.period,
            reference_date=args.date,
            start_date=args.start,
            end_date=args.end,
            member_names=args.members,
            include_details=include_details,
        )
    if args.command == "daouoffice-draft":
        return cmd_daouoffice_draft(json_str=args.json_str, json_file=args.json_file)
    if args.command == "daouoffice-submit":
        return cmd_daouoffice_submit(draft_id=args.draft_id, timeout=args.timeout)
    if args.command == "telegram-bridge":
        return cmd_telegram_bridge(
            mode=args.mode,
            model=args.model,
            poll_timeout=args.poll_timeout,
            task_timeout=args.task_timeout,
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
