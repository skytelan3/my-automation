"""Antigravity MCP stdio server hub for personal service automations (my-automation)."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.mcpserver import MCPServer  # noqa: E402

from src.core.config import load_config  # noqa: E402
from src.core.vault import GcpVaultService  # noqa: E402

# MCP stdio reserves stdout exclusively for JSON-RPC frames; log to stderr only.
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

mcp = MCPServer("my-automation")


@mcp.tool()
def vault_health_check(secret_names: list[str] | None = None) -> dict[str, Any]:
    """Check GCP Secret Manager connectivity and secret readiness without exposing any secret values."""
    cfg = load_config()
    result = GcpVaultService(cfg).health_check(secret_names=secret_names)
    return result.to_dict()


if __name__ == "__main__":
    mcp.run(transport="stdio")
