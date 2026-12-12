"""Local CLI helper for testing Vault and inspecting my-automation MCP server."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from src.core.config import load_config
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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "check-vault":
        return cmd_check_vault(secret_names=args.secrets)
    if args.command == "mcp-info":
        return cmd_mcp_info()
    return 1


if __name__ == "__main__":
    sys.exit(main())
