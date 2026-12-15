"""Claude Code CLI (`claude -p`) gateway backend, selectable alongside the default agy backend."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import uuid

from src.core.config import AppConfig
from src.core.gateway import (
    GUIDELINES_ON_DEMAND,
    NON_MASTER_DENY_PERMISSIONS,
    AgyCliBackend,
    BridgeTaskResult,
    build_agent_instructions,
)
from src.core.identity import RequestContext
from src.core.profiles import AgentProfile

logger = logging.getLogger(__name__)

MCP_SERVER_NAME = "my-automation"
CLAUDE_MCP_CONFIG_FILENAME = "claude_mcp_config.json"
DEFAULT_CLAUDE_MASTER_PERMISSION_MODE = "acceptEdits"
CLAUDE_PERMISSION_MODES = frozenset(
    {"acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan"}
)

# agy permission rule name -> Claude Code tool names it corresponds to.
_AGY_RULE_TO_CLAUDE_TOOLS: dict[str, tuple[str, ...]] = {
    "read_file": ("Read", "Glob", "Grep"),
    "write_file": ("Write", "Edit", "MultiEdit", "NotebookEdit"),
    "command": ("Bash", "PowerShell"),
    "read_url": ("WebFetch", "WebSearch"),
    "execute_url": ("WebFetch", "WebSearch"),
    "download_url": ("WebFetch", "WebSearch"),
}

# Replaces Claude Code's default (coding-oriented) system prompt for gateway runs only;
# the user's global Claude Code setup is untouched because this is passed per invocation.
GATEWAY_SYSTEM_PROMPT_HEADER = (
    "당신은 DX파트 업무 자동화 봇입니다. 팀원의 다우오피스 업무 이력·일간/주간 보고 요청을 "
    "my-automation MCP 도구로 처리합니다. 파일·터미널·웹 도구는 없으며, 코드 수정 요청은 처리하지 않습니다.\n"
)

# Environment variables that must not leak into the child `claude` process.
_NESTED_SESSION_ENV_KEYS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")
_API_CREDENTIAL_ENV_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def agy_rule_to_claude_tools(rule: str) -> list[str]:
    """Translate one agy-style permission rule into Claude Code tool names.

    `mcp(server/*)` -> `mcp__server`, `mcp(server/tool)` -> `mcp__server__tool`,
    `read_file(*)` etc. -> built-in tool names. Unknown rules map to nothing.
    """
    cleaned = (rule or "").strip()
    if not cleaned:
        return []
    name, _, rest = cleaned.partition("(")
    name = name.strip().lower()
    arg = rest[:-1].strip() if rest.endswith(")") else rest.strip()
    if name == "mcp":
        server, _, tool = arg.partition("/")
        server = server.strip()
        tool = tool.strip()
        if not server:
            return []
        if not tool or tool == "*":
            return [f"mcp__{server}"]
        return [f"mcp__{server}__{tool}"]
    return list(_AGY_RULE_TO_CLAUDE_TOOLS.get(name, ()))


def _translate_rules(rules: list[str] | tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for rule in rules:
        out.extend(agy_rule_to_claude_tools(rule))
    return list(dict.fromkeys(out))


def _short_tool_label(tool_name: str) -> str:
    prefix = f"mcp__{MCP_SERVER_NAME}__"
    if tool_name.startswith(prefix):
        return tool_name[len(prefix) :]
    return tool_name


def parse_claude_stream_line(line: str) -> dict[str, Any] | None:
    """Parse one NDJSON line emitted by `claude -p --output-format stream-json --verbose`."""
    cleaned = line.strip()
    if not cleaned or not cleaned.startswith("{"):
        return None
    try:
        raw = json.loads(cleaned)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    etype = raw.get("type")
    if not etype:
        return None

    parsed: dict[str, Any] = {
        "event_type": etype,
        "session_id": raw.get("session_id"),
    }
    if etype == "system":
        parsed["subtype"] = raw.get("subtype")
        if raw.get("model"):
            parsed["model"] = str(raw["model"])
    elif etype == "assistant":
        message = raw.get("message") or {}
        texts: list[str] = []
        tools: list[str] = []
        if isinstance(message, dict):
            if message.get("model"):
                parsed["model"] = str(message["model"])
            for block in message.get("content") or []:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text" and block.get("text"):
                    texts.append(str(block["text"]))
                elif btype == "tool_use" and block.get("name"):
                    tools.append(str(block["name"]))
        parsed["texts"] = texts
        parsed["tool_names"] = tools
    elif etype == "result":
        parsed["subtype"] = raw.get("subtype")
        parsed["is_error"] = bool(raw.get("is_error"))
        if raw.get("result") is not None:
            parsed["response"] = str(raw["result"])
        if isinstance(raw.get("num_turns"), int):
            parsed["num_turns"] = raw["num_turns"]
        if isinstance(raw.get("duration_ms"), (int, float)):
            parsed["duration_seconds"] = float(raw["duration_ms"]) / 1000.0
        if isinstance(raw.get("usage"), dict):
            parsed["usage"] = raw["usage"]
        if isinstance(raw.get("total_cost_usd"), (int, float)):
            parsed["total_cost_usd"] = float(raw["total_cost_usd"])
        errors = raw.get("errors")
        if isinstance(errors, list) and errors:
            parsed["errors"] = [str(e) for e in errors]
    return parsed


def normalize_claude_usage(usage: dict[str, Any] | None) -> dict[str, int] | None:
    """Map Claude usage (input/cache_creation/cache_read/output) onto the history DB schema."""
    if not isinstance(usage, dict):
        return None
    keys = (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    )
    if not any(k in usage for k in keys):
        return None
    in_tok = int(usage.get("input_tokens") or 0) + int(
        usage.get("cache_creation_input_tokens") or 0
    )
    out_tok = int(usage.get("output_tokens") or 0)
    cache_tok = int(usage.get("cache_read_input_tokens") or 0)
    details = usage.get("output_tokens_details")
    think_tok = int(details.get("thinking_tokens") or 0) if isinstance(details, dict) else 0
    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "thinking_tokens": think_tok,
        "cache_read_tokens": cache_tok,
        "total_tokens": in_tok + out_tok,
    }


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate `claude` together with the MCP server child processes it spawned."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
    proc.terminate()


class ClaudeCliBackend:
    """Executes user prompts via headless `claude -p --output-format stream-json`.

    Authentication follows the local `claude` login (e.g. a Claude Pro subscription).
    Unless `use_api_key=True`, ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN are stripped from
    the child environment so requests are never silently billed to an API account.
    """

    name = "claude"
    session_namespace = "claude"

    def __init__(
        self,
        project_dir: Path,
        claude_executable: str | None = None,
        model: str | None = None,
        timeout_seconds: int = 600,
        effort: str | None = None,
        cfg: AppConfig | None = None,
        master_permission_mode: str = DEFAULT_CLAUDE_MASTER_PERMISSION_MODE,
        mcp_config_path: Path | None = None,
        use_api_key: bool = False,
    ) -> None:
        if master_permission_mode not in CLAUDE_PERMISSION_MODES:
            raise ValueError(
                f"지원하지 않는 Claude 권한 모드입니다: {master_permission_mode!r} "
                f"(지원: {', '.join(sorted(CLAUDE_PERMISSION_MODES))})"
            )
        self.project_dir = project_dir
        self.cfg = cfg
        self._explicit_exe = claude_executable
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.effort = effort
        self.master_permission_mode = master_permission_mode
        self._explicit_mcp_config = mcp_config_path
        self.use_api_key = use_api_key
        self._mcp_lock = threading.Lock()
        self._mcp_config_cache: Path | None = None

    # ------------------------------------------------------------------ setup
    def _resolve_executable(self) -> str:
        if self._explicit_exe:
            return self._explicit_exe
        found = shutil.which("claude")
        if found:
            return found
        candidates = [Path.home() / ".local" / "bin" / "claude.exe"]
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "npm" / "claude.cmd")
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
        raise FileNotFoundError(
            "claude CLI 실행 파일을 찾을 수 없습니다. PATH 또는 ~/.local/bin/claude.exe를 확인해 주세요."
        )

    def _mcp_python(self) -> str:
        if self.cfg is not None:
            venv_py = self.cfg.runtime_dir / ".venv" / "Scripts" / "python.exe"
            if venv_py.is_file():
                return str(venv_py)
        return sys.executable

    def mcp_config_path(self) -> Path:
        """Return the MCP config file passed to `claude --mcp-config`, writing it if needed."""
        if self._explicit_mcp_config is not None:
            return self._explicit_mcp_config
        with self._mcp_lock:
            if self._mcp_config_cache is not None and self._mcp_config_cache.is_file():
                return self._mcp_config_cache
            payload = {
                "mcpServers": {
                    MCP_SERVER_NAME: {
                        "command": self._mcp_python(),
                        "args": [str(self.project_dir / "src" / "mcp_server.py")],
                        "env": {"PYTHONUTF8": "1"},
                    }
                }
            }
            if self.cfg is not None:
                target_dir = self.cfg.app_state_dir("gateway")
            else:
                target_dir = self.project_dir / ".claude_gateway"
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / CLAUDE_MCP_CONFIG_FILENAME
            target.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self._mcp_config_cache = target
            return target

    def resolve_model(self, profile: AgentProfile | None = None) -> str | None:
        """Model actually requested from the CLI (None means the CLI default)."""
        return self.model or (profile.claude_model if profile else None)

    def _resolve_effort(self, profile: AgentProfile | None) -> str | None:
        return self.effort or (profile.claude_effort if profile else None)

    def build_system_prompt(
        self,
        context: RequestContext | None = None,
        profile: AgentProfile | None = None,
    ) -> str:
        """Gateway-only system prompt: role/RBAC/profile rules plus a guideline index (no full text)."""
        body = build_agent_instructions(
            context,
            profile=profile,
            cfg=self.cfg,
            project_dir=self.project_dir,
            guideline_mode=GUIDELINES_ON_DEMAND,
        )
        return f"{GATEWAY_SYSTEM_PROMPT_HEADER}\n{body}\n"

    def _prompt_dir(self) -> Path:
        if self.cfg is not None:
            return self.cfg.app_state_dir("gateway") / "claude_prompts"
        return self.project_dir / ".claude_gateway" / "prompts"

    # --------------------------------------------------------------- command
    def build_command(
        self,
        prompt: str,
        conversation_id: str | None = None,
        context: RequestContext | None = None,
        profile: AgentProfile | None = None,
        system_prompt_file: Path | None = None,
    ) -> tuple[list[str], str]:
        """Build (argv, stdin_text). The prompt goes through stdin to avoid argv length limits;
        role/profile instructions go in the system prompt file (see build_system_prompt)."""
        exe = self._resolve_executable()
        effective_prompt = prompt
        is_master = context is None or context.is_master
        allow_rules = (
            list(profile.allowed_permissions)
            if (profile and profile.allowed_permissions)
            else [f"mcp({MCP_SERVER_NAME}/*)"]
        )
        deny_rules: list[str] = []
        if profile and profile.denied_permissions:
            deny_rules.extend(profile.denied_permissions)
        if not is_master:
            deny_rules.extend(NON_MASTER_DENY_PERMISSIONS)

        cmd = [
            exe,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--mcp-config",
            str(self.mcp_config_path()),
            "--strict-mcp-config",
            "--setting-sources",
            "project,local",
            "--permission-prompts",
            "none",
            "--permission-mode",
            self.master_permission_mode if is_master else "dontAsk",
            # No built-in tools (Read/Edit/Bash/...): the gateway only uses my-automation MCP.
            "--tools",
            "",
        ]
        if system_prompt_file is not None:
            cmd.extend(["--system-prompt-file", str(system_prompt_file)])
        model = self.resolve_model(profile)
        if model:
            cmd.extend(["--model", model])
        effort = self._resolve_effort(profile)
        if effort:
            cmd.extend(["--effort", effort])
        allowed_tools = _translate_rules(allow_rules)
        if allowed_tools:
            cmd.extend(["--allowedTools", ",".join(allowed_tools)])
        denied_tools = _translate_rules(deny_rules)
        if denied_tools:
            cmd.extend(["--disallowedTools", ",".join(denied_tools)])
        if conversation_id:
            cmd.extend(["--resume", conversation_id])
        return cmd, effective_prompt

    def _child_env(self, context: RequestContext | None) -> dict[str, str]:
        env = os.environ.copy()
        for key in _NESTED_SESSION_ENV_KEYS:
            env.pop(key, None)
        if not self.use_api_key:
            for key in _API_CREDENTIAL_ENV_KEYS:
                env.pop(key, None)
        if context is not None:
            env.update(context.to_env())
        return env

    # ------------------------------------------------------------------- run
    def run_task(
        self,
        prompt: str,
        conversation_id: str | None = None,
        on_progress: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        context: RequestContext | None = None,
        profile: AgentProfile | None = None,
    ) -> BridgeTaskResult:
        """Run one Claude Code turn; if resuming a stale session fails, retry once as a new session."""
        result, session_started = self._run_once(
            prompt, conversation_id, on_progress, cancel_event, context, profile
        )
        if (
            not result.ok
            and not result.cancelled
            and conversation_id
            and not session_started
        ):
            logger.info("Claude session %s could not be resumed; starting a new one.", conversation_id)
            if on_progress:
                on_progress("🔄 이전 대화를 이어갈 수 없어 새 대화로 시작합니다...")
            result, _ = self._run_once(
                prompt, None, on_progress, cancel_event, context, profile
            )
        return result

    def _run_once(
        self,
        prompt: str,
        conversation_id: str | None,
        on_progress: Callable[[str], None] | None,
        cancel_event: threading.Event | None,
        context: RequestContext | None,
        profile: AgentProfile | None,
    ) -> tuple[BridgeTaskResult, bool]:
        prompt_dir = self._prompt_dir()
        prompt_dir.mkdir(parents=True, exist_ok=True)
        system_prompt_file = prompt_dir / f"system_{uuid.uuid4().hex}.md"
        system_prompt_file.write_text(
            self.build_system_prompt(context, profile), encoding="utf-8"
        )
        try:
            return self._run_process(
                prompt,
                conversation_id,
                on_progress,
                cancel_event,
                context,
                profile,
                system_prompt_file,
            )
        finally:
            try:
                system_prompt_file.unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not remove temp system prompt %s", system_prompt_file)

    def _run_process(
        self,
        prompt: str,
        conversation_id: str | None,
        on_progress: Callable[[str], None] | None,
        cancel_event: threading.Event | None,
        context: RequestContext | None,
        profile: AgentProfile | None,
        system_prompt_file: Path,
    ) -> tuple[BridgeTaskResult, bool]:
        cmd, stdin_text = self.build_command(
            prompt,
            conversation_id=conversation_id,
            context=context,
            profile=profile,
            system_prompt_file=system_prompt_file,
        )
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.project_dir),
            env=self._child_env(context),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        timed_out = False

        def _watchdog() -> None:
            nonlocal timed_out
            deadline = time.monotonic() + self.timeout_seconds
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    _kill_process_tree(proc)
                    return
                if time.monotonic() >= deadline:
                    timed_out = True
                    _kill_process_tree(proc)
                    return
                time.sleep(0.25)

        watcher = threading.Thread(target=_watchdog, daemon=True)
        watcher.start()

        stderr_chunks: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            for chunk in proc.stderr:
                stderr_chunks.append(chunk)

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        session_id = conversation_id
        session_started = False
        reported_model = self.resolve_model(profile)
        text_parts: list[str] = []
        final_response: str | None = None
        result_seen = False
        result_is_error = False
        result_errors: list[str] = []
        result_usage: dict[str, Any] | None = None
        reported_turns: int | None = None
        duration_seconds: float | None = None
        last_label: str | None = None

        def _progress(label: str) -> None:
            nonlocal last_label
            if on_progress and label != last_label:
                last_label = label
                on_progress(label)

        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_text)
                    proc.stdin.close()
                except (BrokenPipeError, OSError) as exc:
                    logger.debug("Writing prompt to claude stdin failed: %s", exc)
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                event = parse_claude_stream_line(raw_line)
                if event is None:
                    continue
                if event.get("session_id"):
                    session_id = str(event["session_id"])
                etype = event["event_type"]
                if etype == "system" and event.get("subtype") == "init":
                    session_started = True
                    if event.get("model"):
                        reported_model = str(event["model"])
                    _progress("🔄 에이전트 세션을 시작했습니다...")
                elif etype == "assistant":
                    session_started = True
                    if event.get("model"):
                        reported_model = str(event["model"])
                    tool_names = event.get("tool_names") or []
                    texts = event.get("texts") or []
                    if texts:
                        text_parts.extend(texts)
                    if tool_names:
                        _progress(f"⚙️ 작업 처리 중 ({_short_tool_label(tool_names[-1])})...")
                    elif texts:
                        _progress("✍️ 답변을 정리하고 있습니다...")
                elif etype == "result":
                    result_seen = True
                    result_is_error = bool(event.get("is_error")) or (
                        event.get("subtype") not in (None, "success")
                    )
                    if event.get("response") is not None:
                        final_response = str(event["response"])
                    if isinstance(event.get("num_turns"), int):
                        reported_turns = int(event["num_turns"])
                    if isinstance(event.get("duration_seconds"), float):
                        duration_seconds = event["duration_seconds"]
                    if isinstance(event.get("usage"), dict):
                        result_usage = event["usage"]
                    result_errors = list(event.get("errors") or [])
        finally:
            rc = proc.wait()
            stderr_thread.join(timeout=2.0)
            watcher.join(timeout=1.0)

        stderr_text = "".join(stderr_chunks).strip()
        text_out = (
            final_response.strip()
            if final_response and final_response.strip()
            else (text_parts[-1].strip() if text_parts else "")
        )
        usage = normalize_claude_usage(result_usage)
        is_estimated = False
        if usage is None:
            usage, is_estimated = AgyCliBackend._resolve_usage(
                result_usage=None,
                step_usages=[],
                input_text=stdin_text,
                output_text=text_out,
            )

        def _result(**kwargs: Any) -> BridgeTaskResult:
            return BridgeTaskResult(
                conversation_id=session_id if session_started else conversation_id,
                duration_seconds=duration_seconds,
                model=reported_model,
                num_turns=reported_turns,
                usage=usage,
                is_usage_estimated=is_estimated,
                **kwargs,
            )

        if cancel_event is not None and cancel_event.is_set():
            return (
                _result(ok=False, response="", error="사용자가 작업을 취소했습니다.", cancelled=True),
                session_started,
            )
        if timed_out:
            return (
                _result(
                    ok=False,
                    response="",
                    error=f"작업 시간({self.timeout_seconds}초)을 초과해 중단했습니다.",
                ),
                session_started,
            )
        if rc != 0 or result_is_error or not result_seen:
            detail = "; ".join(result_errors) or (text_out if result_is_error else "") or stderr_text
            err_msg = detail[:400] if detail else f"claude 종료 코드 {rc}"
            return (
                _result(ok=False, response=text_out if not result_is_error else "", error=err_msg),
                session_started,
            )
        return (
            _result(ok=True, response=text_out or "(응답 내용이 비어 있습니다.)"),
            session_started,
        )
