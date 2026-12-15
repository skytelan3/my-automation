"""Channel-neutral multi-user AutomationGateway and Antigravity CLI backend."""

from __future__ import annotations

from dataclasses import dataclass
import inspect
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from src.apps.daouoffice.auth import DEFAULT_STORAGE_STATE_FILENAME
from src.apps.daouoffice.catalog import CATALOG_FILENAME, load_catalog
from src.apps.daouoffice.worklog import DaouOfficeWorklogError, DaouOfficeWorklogService
from src.core.authz import PermissionDeniedError, require_master
from src.core.broker import InteractionBroker
from src.core.channels.base import (
    ChannelAdapter,
    ChannelError,
    IncomingCallback,
    IncomingMessage,
    IncomingOtpSubmission,
)
from src.core.config import AppConfig
from src.core.history import RequestHistoryStore, estimate_tokens, format_history_summary
from src.core.identity import (
    RequestContext,
    UserProfile,
    UserRegistry,
    build_default_master_profile,
)
from src.core.profiles import AgentProfile, AgentProfileRegistry, validate_profile_name

logger = logging.getLogger(__name__)

_SECRET_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[^\s"\']*'),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r'"private_key"\s*:\s*"[^"]*"'),
        '"private_key": "[REDACTED]"',
    ),
    (
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
        "[REDACTED_SLACK_TOKEN]",
    ),
    (
        re.compile(r"\bxapp-[0-9]+-[A-Za-z0-9-]{10,}\b"),
        "[REDACTED_SLACK_TOKEN]",
    ),
    (
        re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{25,}\b"),
        "[REDACTED_TELEGRAM_TOKEN]",
    ),
    (
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
        "[REDACTED_API_KEY]",
    ),
    (
        re.compile(r"""\b(?:GOSSOcookie|JSESSIONID)=[^\s;,"']{8,}"""),
        "[REDACTED_COOKIE]",
    ),
)


def redact_sensitive_text(text: str) -> str:
    """Mask private keys, bot tokens, API keys, and session cookies before outbound delivery."""
    if not text:
        return text
    out = text
    for pattern, repl in _SECRET_REDACTION_PATTERNS:
        out = pattern.sub(repl, out)
    return out

_BUILTIN_COMMAND_ALIASES: dict[str, str] = {
    "start": "help",
    "help": "help",
    "도움": "help",
    "도움말": "help",
    "new": "new",
    "새대화": "new",
    "초기화": "new",
    "status": "status",
    "상태": "status",
    "sync": "sync",
    "동기화": "sync",
    "cancel": "cancel",
    "취소": "cancel",
    "profile": "profile",
    "profiles": "profile",
    "프로필": "profile",
    "모델": "profile",
    "history": "history",
    "이력": "history",
    "사용량": "history",
}


def _command_prefix(channel: str | None) -> str:
    return "/" if (channel or "").strip().lower() == "telegram" else "!"


def _parse_builtin_command(text: str) -> str | None:
    stripped = text.strip()
    if not stripped or stripped[0] not in {"!", "/"}:
        return None
    token = stripped.split()[0][1:].lower()
    return _BUILTIN_COMMAND_ALIASES.get(token)


GUIDELINES_INLINE = "inline"
GUIDELINES_ON_DEMAND = "on_demand"


def build_agent_instructions(
    context: RequestContext | None = None,
    profile: AgentProfile | None = None,
    cfg: AppConfig | None = None,
    project_dir: Path | None = None,
    guideline_mode: str = GUIDELINES_INLINE,
) -> str:
    """Caller/RBAC/profile instructions shared by every backend.

    `inline` pastes the profile's guideline files in full (agy behaviour). `on_demand` lists only
    their section index and tells the agent to fetch sections via `get_work_guidelines`.
    """
    if context is None:
        channel_label = "telegram"
        caller_line = "- 호출자: master (관리자)\n"
        rbac_line = "- 권한: master (전체 도구 및 팀원 전체/타인 지정 업무 등록 가능)\n"
    else:
        channel_label = context.channel
        caller_name = context.display_name or context.user_id
        member_hint = (
            f", 다우오피스 담당자={context.daouoffice_name or context.daouoffice_member_id}"
            if (context.daouoffice_name or context.daouoffice_member_id)
            else ""
        )
        caller_line = (
            f"- 호출자: {caller_name} (`user_id={context.user_id}`, `role={context.role}`{member_hint})\n"
        )
        if context.is_master:
            rbac_line = "- 권한: master (전체 도구 및 타인 지정 등록·동기화·재로그인 가능)\n"
        else:
            rbac_line = (
                "- 권한: user (팀 전체 조회는 가능하나, 업무 이력 등록/수정/삭제 승인은 반드시 본인 명의로만 수행; "
                "로컬 소스 코드 직접 수정·터미널 실행·Vault 점검·강제 로그인·카탈로그 동기화·OTP 입력 불가. "
                "만약 사용자가 MCP/자동화 기능 추가·코드 수정을 요청하면 직접 파일을 수정하지 말고 "
                "반드시 `request_mcp_code_change` 도구를 호출해 관리자(master)에게 허가 및 추가 요구사항을 요청하세요.)\n"
            )

    profile_line = ""
    extra_inst = ""
    if profile is not None:
        profile_line = f"- 에이전트 프로필: {profile.display_name} (`{profile.name}`)\n"
        on_demand = guideline_mode == GUIDELINES_ON_DEMAND
        loaded_inst = profile.load_instructions(
            cfg=cfg, project_dir=project_dir, include_files=not on_demand
        )
        if loaded_inst:
            extra_inst = f"\n[프로필 지침]\n{loaded_inst}\n"
        if on_demand:
            from src.core.guidelines import build_index, profile_documents

            docs = profile_documents(profile, cfg=cfg, project_dir=project_dir)
            if docs:
                extra_inst += (
                    "\n[팀 표준 지침 목차]\n"
                    "아래 지침 본문은 `get_work_guidelines(document, section)` 도구로 필요한 섹션만 조회하세요. "
                    "업무 이력·일간 보고 초안 생성/수정 전에는 관련 섹션을 반드시 먼저 조회하고, "
                    "같은 대화에서 이미 조회한 섹션은 다시 조회하지 마세요. 단순 조회·질문에는 조회하지 않아도 됩니다.\n"
                    f"{build_index(docs)}\n"
                )

    return (
        f"[{channel_label.upper()} 게이트웨이 요청] 이 메시지는 사용자의 {channel_label} 채널에서 전달되었습니다.\n"
        f"{caller_line}"
        f"{rbac_line}"
        f"{profile_line}"
        "한국어로 간결하고 명확하게 답변해 주세요. "
        "필요 시 my-automation MCP 도구를 사용하고, 다우오피스 업무 이력 등록·수정·삭제·일간 보고 작성 시에는 "
        "반드시 daouoffice_get_catalog → daouoffice_draft_worklog(또는 daouoffice_draft_update_worklog / daouoffice_draft_delete_worklog) → "
        "daouoffice_submit_worklog(채널 승인) 절차를 따르며 비밀번호·쿠키·원본 OTP는 절대 출력하지 마세요."
        f"{extra_inst}"
    )


def _build_system_preface(
    context: RequestContext | None = None,
    profile: AgentProfile | None = None,
    cfg: AppConfig | None = None,
    project_dir: Path | None = None,
) -> str:
    body = build_agent_instructions(context, profile=profile, cfg=cfg, project_dir=project_dir)
    return f"{body}\n\n사용자 요청:\n"


@dataclass(frozen=True)
class BridgeTaskResult:
    """Outcome of a single agent turn executed by the gateway back-end."""

    ok: bool
    response: str
    conversation_id: str | None = None
    duration_seconds: float | None = None
    error: str | None = None
    cancelled: bool = False
    model: str | None = None
    num_turns: int | None = None
    usage: dict[str, int] | None = None
    is_usage_estimated: bool = False


def parse_agy_stream_line(line: str) -> dict[str, Any] | None:
    """Parse one NDJSON line emitted by `agy --output-format stream-json`."""
    cleaned = line.strip()
    if not cleaned or not cleaned.startswith("{"):
        return None
    try:
        raw = json.loads(cleaned)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None

    event_type = raw.get("event")
    if not event_type:
        return None

    parsed: dict[str, Any] = {
        "event_type": event_type,
        "conversation_id": raw.get("conversation_id"),
    }
    if event_type == "init":
        init_obj = raw.get("init") or {}
        if isinstance(init_obj, dict) and init_obj.get("model"):
            parsed["model"] = str(init_obj["model"])
    elif event_type == "step_update":
        su = raw.get("step_update") or {}
        if isinstance(su, dict):
            parsed["step_type"] = su.get("step_type")
            parsed["state"] = su.get("state")
            parsed["text_delta"] = su.get("text_delta")
            parsed["duration_seconds"] = su.get("duration_seconds")
            if isinstance(su.get("usage"), dict):
                parsed["usage"] = su["usage"]
    elif event_type == "result":
        res = raw.get("result") or {}
        if isinstance(res, dict):
            parsed["status"] = res.get("status")
            parsed["response"] = res.get("response")
            parsed["duration_seconds"] = res.get("duration_seconds")
            if isinstance(res.get("num_turns"), int):
                parsed["num_turns"] = res["num_turns"]
            if isinstance(res.get("usage"), dict):
                parsed["usage"] = res["usage"]
    return parsed


DEFAULT_AGY_ALLOWED_PERMISSIONS = ("mcp(my-automation/*)",)
NON_MASTER_DENY_PERMISSIONS = (
    "read_file(*)",
    "write_file(*)",
    "command(*)",
    "read_url(*)",
    "execute_url(*)",
    "download_url(*)",
)


class AgyCliBackend:
    """Executes user prompts via headless `agy --print --output-format stream-json`."""

    name = "agy"
    session_namespace: str | None = None

    def __init__(
        self,
        project_dir: Path,
        agy_executable: str | None = None,
        mode: str = "auto",
        model: str | None = None,
        timeout_seconds: int = 600,
        allowed_permissions: list[str] | tuple[str, ...] | None = None,
        effort: str | None = None,
        agent: str | None = None,
        cfg: AppConfig | None = None,
    ) -> None:
        self.project_dir = project_dir
        self.cfg = cfg
        self._explicit_exe = agy_executable
        self.mode = mode
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.effort = effort
        self.agent = agent
        self.allowed_permissions = (
            list(allowed_permissions)
            if allowed_permissions is not None
            else list(DEFAULT_AGY_ALLOWED_PERMISSIONS)
        )

    def _resolve_executable(self) -> str:
        if self._explicit_exe:
            return self._explicit_exe
        found = shutil.which("agy")
        if found:
            return found
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidate = Path(local_app) / "agy" / "bin" / "agy.exe"
            if candidate.is_file():
                return str(candidate)
        gemini_candidate = Path.home() / ".gemini" / "bin" / "agy.exe"
        if gemini_candidate.is_file():
            return str(gemini_candidate)
        raise FileNotFoundError(
            "agy CLI 실행 파일을 찾을 수 없습니다. PATH, %LOCALAPPDATA%\\agy\\bin\\agy.exe 또는 ~/.gemini/bin/agy.exe를 확인해 주세요."
        )

    def resolve_model(self, profile: AgentProfile | None = None) -> str | None:
        """Model actually requested from the CLI (None means the CLI default)."""
        return self.model or (profile.model if profile else None)

    def build_command(
        self,
        prompt: str,
        conversation_id: str | None = None,
        context: RequestContext | None = None,
        profile: AgentProfile | None = None,
    ) -> list[str]:
        """Build CLI invocation args for a new or continued conversation turn."""
        exe = self._resolve_executable()
        effective_prompt = (
            prompt
            if conversation_id
            else f"{_build_system_preface(context, profile=profile, cfg=self.cfg, project_dir=self.project_dir)}{prompt}"
        )
        effective_model = self.resolve_model(profile)
        effective_effort = self.effort or (profile.effort if profile else None)
        effective_agent = self.agent or (profile.agent if profile else None)
        effective_perms = (
            list(profile.allowed_permissions)
            if (profile and profile.allowed_permissions)
            else list(self.allowed_permissions)
        )
        cmd = [
            exe,
            "--output-format",
            "stream-json",
            "--mode",
            self.mode,
        ]
        if effective_model:
            cmd.extend(["--model", effective_model])
        if effective_effort:
            cmd.extend(["--effort", effective_effort])
        if effective_agent:
            cmd.extend(["--agent", effective_agent])
        perms_obj: dict[str, list[str]] = {}
        if effective_perms:
            perms_obj["allow"] = effective_perms
        deny_rules: list[str] = []
        if profile and getattr(profile, "denied_permissions", None):
            deny_rules.extend(profile.denied_permissions)
        if context is not None and not context.is_master:
            deny_rules.extend(NON_MASTER_DENY_PERMISSIONS)
        if deny_rules:
            perms_obj["deny"] = list(dict.fromkeys(deny_rules))
        if perms_obj:
            settings_payload = json.dumps(
                {"permissions": perms_obj},
                separators=(",", ":"),
            )
            cmd.extend(["--settings", settings_payload])
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])
        cmd.append(f"--print={effective_prompt}")
        return cmd

    def run_task(
        self,
        prompt: str,
        conversation_id: str | None = None,
        on_progress: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        context: RequestContext | None = None,
        profile: AgentProfile | None = None,
    ) -> BridgeTaskResult:
        """Run one Antigravity CLI turn, streaming step progress and returning the final text."""
        cmd = self.build_command(
            prompt,
            conversation_id=conversation_id,
            context=context,
            profile=profile,
        )
        proc_env = os.environ.copy()
        if context is not None:
            proc_env.update(context.to_env())

        proc = subprocess.Popen(
            cmd,
            cwd=str(self.project_dir),
            env=proc_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        active_conv_id = conversation_id
        delta_chunks: list[str] = []
        final_response: str | None = None
        final_status: str | None = None
        duration_seconds: float | None = None
        last_step_label: str | None = None
        timed_out = False
        reported_model: str | None = self.resolve_model(profile)
        reported_turns: int | None = None
        result_usage: dict[str, Any] | None = None
        step_usages: list[dict[str, Any]] = []
        effective_input_text = (
            cmd[-1][len("--print=") :]
            if cmd and str(cmd[-1]).startswith("--print=")
            else prompt
        )

        def _watchdog() -> None:
            nonlocal timed_out
            deadline = time.monotonic() + self.timeout_seconds
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    proc.terminate()
                    return
                if time.monotonic() >= deadline:
                    timed_out = True
                    proc.terminate()
                    return
                time.sleep(0.25)

        watcher = threading.Thread(target=_watchdog, daemon=True)
        watcher.start()

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                event = parse_agy_stream_line(raw_line)
                if event is None:
                    continue
                if event.get("conversation_id"):
                    active_conv_id = str(event["conversation_id"])

                etype = event["event_type"]
                if etype == "init":
                    if event.get("model"):
                        reported_model = str(event["model"])
                    if on_progress:
                        on_progress("🔄 에이전트 세션을 시작했습니다...")
                elif etype == "step_update":
                    step_type = str(event.get("step_type") or "")
                    state = str(event.get("state") or "")
                    if event.get("text_delta"):
                        delta_chunks.append(str(event["text_delta"]))
                    if isinstance(event.get("usage"), dict):
                        step_usages.append(event["usage"])
                    if state == "ACTIVE" and on_progress:
                        if step_type == "agent_response":
                            label = "✍️ 답변을 정리하고 있습니다..."
                        elif step_type:
                            label = f"⚙️ 작업 처리 중 ({step_type})..."
                        else:
                            label = "⚙️ 작업 처리 중..."
                        if label != last_step_label:
                            last_step_label = label
                            on_progress(label)
                elif etype == "result":
                    final_status = str(event.get("status") or "")
                    if event.get("response") is not None:
                        final_response = str(event["response"])
                    if isinstance(event.get("duration_seconds"), (int, float)):
                        duration_seconds = float(event["duration_seconds"])
                    if isinstance(event.get("num_turns"), int):
                        reported_turns = int(event["num_turns"])
                    if isinstance(event.get("usage"), dict):
                        result_usage = event["usage"]
        finally:
            stderr_text = ""
            if proc.stderr is not None:
                stderr_text = proc.stderr.read().strip()
            rc = proc.wait()
            watcher.join(timeout=1.0)

        text_for_usage = (
            final_response.strip()
            if final_response and final_response.strip()
            else "".join(delta_chunks).strip()
        )
        normalized_usage, is_estimated = self._resolve_usage(
            result_usage=result_usage,
            step_usages=step_usages,
            input_text=effective_input_text,
            output_text=text_for_usage,
        )

        if cancel_event is not None and cancel_event.is_set():
            return BridgeTaskResult(
                ok=False,
                response="",
                conversation_id=active_conv_id,
                duration_seconds=duration_seconds,
                error="사용자가 작업을 취소했습니다.",
                cancelled=True,
                model=reported_model,
                num_turns=reported_turns,
                usage=normalized_usage,
                is_usage_estimated=is_estimated,
            )

        if timed_out:
            return BridgeTaskResult(
                ok=False,
                response="",
                conversation_id=active_conv_id,
                duration_seconds=duration_seconds,
                error=f"작업 시간({self.timeout_seconds}초)을 초과해 중단했습니다.",
                model=reported_model,
                num_turns=reported_turns,
                usage=normalized_usage,
                is_usage_estimated=is_estimated,
            )

        if rc != 0 or (final_status and final_status not in {"SUCCESS", "OK"}):
            err_msg = stderr_text[:400] if stderr_text else f"agy 종료 코드 {rc} ({final_status or 'ERROR'})"
            return BridgeTaskResult(
                ok=False,
                response=text_for_usage,
                conversation_id=active_conv_id,
                duration_seconds=duration_seconds,
                error=err_msg,
                model=reported_model,
                num_turns=reported_turns,
                usage=normalized_usage,
                is_usage_estimated=is_estimated,
            )

        return BridgeTaskResult(
            ok=True,
            response=text_for_usage or "(응답 내용이 비어 있습니다.)",
            conversation_id=active_conv_id,
            duration_seconds=duration_seconds,
            model=reported_model,
            num_turns=reported_turns,
            usage=normalized_usage,
            is_usage_estimated=is_estimated,
        )

    @staticmethod
    def _resolve_usage(
        *,
        result_usage: dict[str, Any] | None,
        step_usages: list[dict[str, Any]],
        input_text: str,
        output_text: str,
    ) -> tuple[dict[str, int], bool]:
        if isinstance(result_usage, dict) and any(
            k in result_usage for k in ("total_tokens", "input_tokens", "output_tokens")
        ):
            in_tok = int(result_usage.get("input_tokens") or 0)
            out_tok = int(result_usage.get("output_tokens") or 0)
            think_tok = int(result_usage.get("thinking_tokens") or 0)
            cache_tok = int(result_usage.get("cache_read_tokens") or 0)
            tot_tok = int(result_usage.get("total_tokens") or (in_tok + out_tok))
            return (
                {
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "thinking_tokens": think_tok,
                    "cache_read_tokens": cache_tok,
                    "total_tokens": tot_tok,
                },
                False,
            )
        if step_usages:
            in_tok = sum(int(u.get("input_tokens") or 0) for u in step_usages)
            out_tok = sum(int(u.get("output_tokens") or 0) for u in step_usages)
            think_tok = sum(int(u.get("thinking_tokens") or 0) for u in step_usages)
            cache_tok = sum(int(u.get("cache_read_tokens") or 0) for u in step_usages)
            tot_tok = sum(
                int(u.get("total_tokens") or (int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)))
                for u in step_usages
            )
            if tot_tok > 0 or in_tok > 0 or out_tok > 0:
                return (
                    {
                        "input_tokens": in_tok,
                        "output_tokens": out_tok,
                        "thinking_tokens": think_tok,
                        "cache_read_tokens": cache_tok,
                        "total_tokens": tot_tok,
                    },
                    False,
                )

        est_in = estimate_tokens(input_text)
        est_out = estimate_tokens(output_text)
        return (
            {
                "input_tokens": est_in,
                "output_tokens": est_out,
                "thinking_tokens": 0,
                "cache_read_tokens": 0,
                "total_tokens": est_in + est_out,
            },
            True,
        )


class _UserWorkerState:
    """Mutable queue and worker state isolated per registered user_id."""

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        self.task_queue: queue.Queue[tuple[Any, ...] | None] = queue.Queue()
        self.lock = threading.Lock()
        self.active_task: str | None = None
        self.cancel_event: threading.Event | None = None
        self.worker_thread: threading.Thread | None = None


class AutomationGateway:
    """Multi-channel, multi-user gateway coordinating adapters, RBAC, broker, and agent workers."""

    def __init__(
        self,
        cfg: AppConfig,
        adapters: dict[str, ChannelAdapter],
        backend: Any,
        registry: UserRegistry | None = None,
        broker: InteractionBroker | None = None,
        poll_timeout: int = 20,
        progress_interval_seconds: float = 5.0,
        max_concurrent_users: int | None = None,
        profile_registry: AgentProfileRegistry | None = None,
        history_store: RequestHistoryStore | None = None,
        max_conversation_turns: int | None = None,
    ) -> None:
        self.cfg = cfg
        self.adapters: dict[str, ChannelAdapter] = {
            k.strip().lower(): v for k, v in adapters.items()
        }
        self.backend = backend
        self.registry = registry or UserRegistry(
            cfg.users_registry_path,
            fallback_master=build_default_master_profile(),
        )
        self.broker = broker or InteractionBroker(cfg.app_state_dir("interaction_broker"))
        self.profile_registry = profile_registry or AgentProfileRegistry.from_config(cfg)
        self.history = history_store or RequestHistoryStore(cfg.history_db_path)
        self.poll_timeout = poll_timeout
        self.progress_interval_seconds = progress_interval_seconds
        # Start a fresh agent conversation once this many requests reused the same one
        # (re-reading an ever-growing history dominates token usage). 0 disables the limit.
        self.max_conversation_turns = max(
            0,
            int(
                max_conversation_turns
                if max_conversation_turns is not None
                else getattr(cfg, "max_conversation_turns", 5)
            ),
        )
        if max_concurrent_users is None:
            enabled_users = len(self.registry.list_users(include_disabled=False))
            resolved_slots = max(2, enabled_users * 2)
        else:
            resolved_slots = max(1, int(max_concurrent_users))
        self.max_concurrent_users = resolved_slots
        self._concurrency_sem = threading.Semaphore(resolved_slots)

        self._workers_lock = threading.Lock()
        self._user_workers: dict[str, _UserWorkerState] = {}
        self._workers_started = False
        self._delegated_requests_dir = self.cfg.app_state_dir("mcp_change_requests")

    def _get_or_create_worker_state(self, user_id: str) -> _UserWorkerState:
        with self._workers_lock:
            state = self._user_workers.get(user_id)
            if state is None:
                state = _UserWorkerState(user_id)
                self._user_workers[user_id] = state
            return state

    def _ensure_user_worker_started(self, state: _UserWorkerState) -> None:
        with state.lock:
            if state.worker_thread is None or not state.worker_thread.is_alive():
                thread = threading.Thread(
                    target=self._worker_loop,
                    args=(state,),
                    name=f"gateway-worker-{state.user_id}",
                    daemon=True,
                )
                state.worker_thread = thread
                thread.start()

    def _session_path(
        self, user_id: str, channel: str, profile_name: str | None = None
    ) -> Path:
        safe_ch = re.sub(r"[^a-zA-Z0-9_-]", "_", (channel or "default").strip().lower())
        # Conversation ids are backend-specific: keep non-agy backends in their own files so
        # switching backends never feeds an agy conversation id to another CLI (or vice versa).
        namespace = getattr(self.backend, "session_namespace", None)
        suffix = (
            f"__{re.sub(r'[^a-zA-Z0-9_-]', '_', str(namespace))}" if namespace else ""
        )
        if not profile_name or profile_name.strip().lower() == "default":
            return self.cfg.user_state_dir(user_id, "gateway") / f"session_{safe_ch}{suffix}.json"
        safe_prof = validate_profile_name(profile_name)
        return (
            self.cfg.user_state_dir(user_id, "gateway")
            / f"session_{safe_ch}_{safe_prof}{suffix}.json"
        )

    def model_for_profile(self, profile: AgentProfile | None) -> str | None:
        """Model the active backend will request for this profile (None = CLI default)."""
        resolver = getattr(self.backend, "resolve_model", None)
        if callable(resolver):
            try:
                return resolver(profile)
            except TypeError:
                pass
        return getattr(self.backend, "model", None) or (profile.model if profile else None)

    def get_conversation_state(
        self, user_id: str, channel: str, profile_name: str | None = None
    ) -> tuple[str | None, int]:
        """Load (conversation_id, completed request turns) scoped to (user_id, channel[, profile])."""
        path = self._session_path(user_id, channel, profile_name=profile_name)
        if not path.is_file():
            return None, 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, 0
        if not isinstance(data, dict):
            return None, 0
        cid = data.get("conversation_id")
        try:
            turns = max(0, int(data.get("turns") or 0))
        except (TypeError, ValueError):
            turns = 0
        return (str(cid).strip() if cid else None), turns

    def get_conversation_id(
        self, user_id: str, channel: str, profile_name: str | None = None
    ) -> str | None:
        """Load persisted conversation_id scoped to (user_id, channel[, profile])."""
        return self.get_conversation_state(user_id, channel, profile_name=profile_name)[0]

    def save_conversation_id(
        self,
        user_id: str,
        channel: str,
        conversation_id: str | None,
        profile_name: str | None = None,
        turns: int = 0,
    ) -> None:
        """Persist conversation_id (and its turn count) scoped to (user_id, channel[, profile])."""
        path = self._session_path(user_id, channel, profile_name=profile_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {"conversation_id": conversation_id}
        if conversation_id:
            payload["turns"] = max(0, int(turns))
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def clear_all_conversations(self, user_id: str, channel: str) -> None:
        """Reset conversation sessions across all profiles for (user_id, channel)."""
        safe_ch = re.sub(r"[^a-zA-Z0-9_-]", "_", (channel or "default").strip().lower())
        gw_dir = self.cfg.user_state_dir(user_id, "gateway")
        if gw_dir.is_dir():
            for path in gw_dir.glob(f"session_{safe_ch}*.json"):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        self.save_conversation_id(user_id, channel, None)

    def _pinned_profile_path(self, user_id: str) -> Path:
        return self.cfg.user_state_dir(user_id, "gateway") / "profile.json"

    def get_pinned_profile(self, user_id: str) -> str | None:
        """Return pinned agent profile name for a user, or None for automatic routing."""
        path = self._pinned_profile_path(user_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        prof = data.get("profile") if isinstance(data, dict) else None
        return str(prof).strip().lower() if prof else None

    def set_pinned_profile(self, user_id: str, profile_name: str | None) -> None:
        """Pin a profile for a user or clear pinning (None -> automatic routing)."""
        path = self._pinned_profile_path(user_id)
        if profile_name is None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        norm = validate_profile_name(profile_name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"profile": norm}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _best_effort_send(
        self, adapter: ChannelAdapter, target_id: str, text: str
    ) -> None:
        try:
            adapter.send_message(text, target_id=target_id)
        except ChannelError as exc:
            logger.debug("Best-effort send failed (%s:%s): %s", adapter.channel_name, target_id, exc)

    def _resolve_user_for_event(
        self, event: IncomingMessage | IncomingCallback | IncomingOtpSubmission
    ) -> UserProfile | None:
        if (
            event.channel == "telegram"
            and event.is_private
            and event.external_user_id != event.chat_id
        ):
            return None
        return self.registry.find_by_channel(event.channel, event.external_user_id)

    def _handle_callback(
        self, adapter: ChannelAdapter, event: IncomingCallback
    ) -> str:
        user = self._resolve_user_for_event(event)
        if user is None:
            return "ignored_unauthorized"

        waiters = self.broker.list_active_waiters(
            "approval",
            channel=event.channel,
            user_id=user.user_id,
            target_id=event.chat_id,
        )
        for waiter in waiters:
            meta = waiter.get("metadata") or {}
            req_id = str(meta.get("request_id") or "")
            if not req_id:
                continue
            if event.data in {f"approve:{req_id}", f"reject:{req_id}"}:
                approved = event.data == f"approve:{req_id}"
                note_text = (event.note or "").strip() or None
                decision = (
                    "approved_with_note"
                    if (approved and note_text)
                    else ("approved" if approved else "rejected")
                )
                if event.callback_id:
                    adapter.answer_callback(
                        event.callback_id,
                        "승인되었습니다." if approved else "거절되었습니다.",
                    )
                msg_id = meta.get("message_id")
                target_msg_id = str(msg_id) if msg_id is not None else event.message_id
                summary_text = str(meta.get("summary") or "").strip()
                clear_kwargs: dict[str, Any] = {}
                if summary_text:
                    try:
                        sig = inspect.signature(adapter.clear_approval_buttons)
                        if "preserved_text" in sig.parameters:
                            status_tag = "✅ 승인됨" if approved else "❌ 거절됨"
                            if approved and note_text:
                                status_tag = f"✅ 승인됨\n📝 추가 요구사항: {note_text}"
                            clear_kwargs["preserved_text"] = (
                                f"{summary_text}\n\n— {status_tag}"
                            )
                    except (TypeError, ValueError):
                        pass
                adapter.clear_approval_buttons(
                    event.chat_id,
                    target_msg_id,
                    **clear_kwargs,
                )
                self.broker.resolve_waiter(
                    waiter["waiter_id"],
                    {
                        "ok": True,
                        "approved": approved,
                        "decision": decision,
                        "request_id": req_id,
                        "note": note_text,
                    },
                )
                return "approval_resolved"

        if event.callback_id:
            adapter.answer_callback(event.callback_id, "이미 만료된 요청입니다.")
        return "stale_callback"

    def _route_otp_reply(
        self,
        adapter: ChannelAdapter,
        waiter: dict[str, Any],
        event: IncomingMessage,
    ) -> str:
        meta = waiter.get("metadata") or {}
        digits = meta.get("digits")
        delete_user_message = bool(meta.get("delete_user_message", True))
        waiter_id = str(waiter["waiter_id"])
        text = event.text.strip()

        if text.lower() in {"/cancel", "!cancel", "!취소", "cancel", "취소"}:
            self.broker.resolve_waiter(
                waiter_id,
                {"ok": False, "cancelled": True, "user_message_deleted": False},
            )
            self._best_effort_send(adapter, event.chat_id, "OTP 입력이 취소되었습니다.")
            return "otp_routed"

        if digits is not None:
            normalized = re.sub(r"[\s-]+", "", text)
            if re.fullmatch(rf"\d{{{int(digits)}}}", normalized):
                deleted = (
                    adapter.delete_message(event.chat_id, event.message_id)
                    if delete_user_message
                    else False
                )
                self.broker.resolve_waiter(
                    waiter_id,
                    {
                        "ok": True,
                        "otp_code": normalized,
                        "user_message_deleted": deleted,
                    },
                )
                if deleted:
                    self._best_effort_send(
                        adapter,
                        event.chat_id,
                        "🔐 OTP 수신 완료 (보안을 위해 입력 메시지를 삭제했습니다.)",
                    )
                return "otp_routed"

            if delete_user_message:
                adapter.delete_message(event.chat_id, event.message_id)
            self._best_effort_send(
                adapter,
                event.chat_id,
                f"⚠️ {digits}자리 숫자 OTP를 다시 입력해 주세요. (취소: {_command_prefix(event.channel)}cancel)",
            )
            return "otp_retry_prompted"

        if text:
            deleted = (
                adapter.delete_message(event.chat_id, event.message_id)
                if delete_user_message
                else False
            )
            self.broker.resolve_waiter(
                waiter_id,
                {"ok": True, "otp_code": text, "user_message_deleted": deleted},
            )
            if deleted:
                self._best_effort_send(
                    adapter,
                    event.chat_id,
                    "🔐 OTP 수신 완료 (보안을 위해 입력 메시지를 삭제했습니다.)",
                )
        return "otp_routed"

    def _build_help_text(self, ctx: RequestContext) -> str:
        p = _command_prefix(ctx.channel)
        lines = [
            f"🤖 [my-automation 게이트웨이 안내] ({ctx.display_name} · {ctx.role})",
            "",
            "• 일반 메시지: Antigravity 에이전트에게 그대로 전달해 처리합니다.",
            '  예) "오늘 팀원 업무 요약해줘"',
            '  예) "내부 보안 개발 회의 3시간 등록 초안 만들어줘"',
            f"• {p}status : 내 작업 상태, 대화 세션, 다우오피스 세션·캐시 상태 확인",
        ]
        if ctx.is_master:
            lines.append(
                f"• {p}sync : [master] 다우오피스 업무구분·담당자 로컬 캐시 새로 동기화"
            )
        lines.extend(
            [
                f"• {p}profile : 에이전트·모델 프로필 조회/고정 ({p}profile <이름|auto>)",
                f"• {p}history : 요청·토큰 이력 조회 ({p}이력 [오늘|주간|월간|전체]"
                + (f" [user_id]" if ctx.is_master else "")
                + ")",
                f"• {p}new : 내 이전 대화 맥락 초기화 (새 대화 시작)",
                f"• {p}cancel : 현재 실행 중인 내 작업 중단",
                f"• {p}help : 도움말 보기",
                f"• 1회성 모델 지정: {p}업무 <내용> (고속) · {p}일간 <내용> (고속) · {p}보고 <내용> (고품질)",
                "• 한글 별칭: !상태, !프로필, !이력, !새대화, !취소, !도움"
                + (", !동기화" if ctx.is_master else ""),
            ]
        )
        return "\n".join(lines)

    def _build_profile_text(self, ctx: RequestContext) -> str:
        p = _command_prefix(ctx.channel)
        pinned = self.get_pinned_profile(ctx.user_id)
        mode_desc = f"고정됨 (`{pinned}`)" if pinned else "자동 라우팅 (`auto`: 키워드 기반)"
        lines = [
            f"🎛️ [에이전트 프로필 목록] (현재 모드: {mode_desc})",
            "",
        ]
        for prof in self.profile_registry.list_profiles():
            model_txt = self.model_for_profile(prof) or "CLI 기본값"
            alias_txt = ", ".join(f"{p}{a}" for a in prof.aliases) if prof.aliases else prof.name
            lines.append(f"• `{prof.name}` ({prof.display_name}) → `{model_txt}`")
            lines.append(f"  {prof.description} | 별칭: {alias_txt}")
        lines.append("")
        lines.append(f"변경: `{p}profile <이름>` 또는 `{p}profile auto` (1회성: `{p}업무 <요청>`)")
        return "\n".join(lines)

    def _build_status_text(self, ctx: RequestContext) -> str:
        state = self._get_or_create_worker_state(ctx.user_id)
        with state.lock:
            active_task = state.active_task
        qsize = state.task_queue.qsize()
        pinned = self.get_pinned_profile(ctx.user_id) or "auto (키워드 자동)"
        conv_id = self.get_conversation_id(ctx.user_id, ctx.channel)
        conv_short = conv_id[:8] if conv_id else "없음"
        state_file = self.cfg.app_state_dir("daouoffice") / DEFAULT_STORAGE_STATE_FILENAME
        catalog_file = self.cfg.app_state_dir("daouoffice") / CATALOG_FILENAME
        catalog_synced = "없음"
        if catalog_file.is_file():
            try:
                cat = load_catalog(catalog_file) or {}
                catalog_synced = str(cat.get("synced_at") or "있음")
            except ValueError:
                catalog_synced = "손상됨"
        return (
            f"📊 [게이트웨이 상태] ({ctx.display_name} · {ctx.role})\n"
            f"• 실행 상태: {'작업 중 (' + active_task[:40] + ')' if active_task else '대기 중'}\n"
            f"• 대기열: {qsize}건\n"
            f"• 에이전트 프로필: {pinned}\n"
            f"• 대화 세션({ctx.channel}): {conv_short}\n"
            f"• 다우오피스 공용 쿠키: {'있음' if state_file.is_file() else '없음 (관리자 로그인 필요)'}\n"
            f"• 기준 정보 캐시: {catalog_synced}"
        )

    def _record_history_safe(self, **kwargs: Any) -> None:
        try:
            self.history.record(**kwargs)
        except Exception as exc:
            logger.debug("Best-effort history DB write failed: %s", exc)

    def _handle_history_command(
        self, adapter: ChannelAdapter, ctx: RequestContext, cmd: str
    ) -> str:
        target = ctx.reply_target or ""
        parts = cmd.strip().split()[1:]
        period = "week"
        filter_uid: str | None = None
        period_aliases = {
            "today": "today",
            "오늘": "today",
            "yesterday": "yesterday",
            "어제": "yesterday",
            "week": "week",
            "주간": "week",
            "이번주": "week",
            "last_week": "last_week",
            "지난주": "last_week",
            "month": "month",
            "월간": "month",
            "이번달": "month",
            "all": "all",
            "전체": "all",
        }
        for tok in parts:
            low = tok.strip().lower()
            if low in period_aliases:
                period = period_aliases[low]
            elif tok.strip():
                filter_uid = tok.strip()

        if not ctx.is_master:
            if filter_uid and filter_uid != ctx.user_id:
                self._best_effort_send(
                    adapter,
                    target,
                    "⛔ 일반 사용자는 타인의 요청·토큰 이력을 조회할 수 없습니다.",
                )
                return "command_forbidden"
            filter_uid = ctx.user_id

        try:
            report = self.history.query_history(
                user_id=filter_uid,
                period=period,
                limit=10,
            )
            summary_text = format_history_summary(report, is_master=ctx.is_master)
            adapter.send_long_message(summary_text, target_id=target)
        except (ValueError, ChannelError, RuntimeError) as exc:
            self._best_effort_send(adapter, target, f"⚠️ 이력 조회 실패: {exc}")
        return "command_history"

    def _handle_builtin_command(
        self, adapter: ChannelAdapter, ctx: RequestContext, cmd: str
    ) -> str | None:
        canonical = _parse_builtin_command(cmd)
        if canonical is None:
            return None
        target = ctx.reply_target or ""
        result_code: str | None = None
        if canonical == "help":
            self._best_effort_send(adapter, target, self._build_help_text(ctx))
            result_code = "command_help"
        elif canonical == "new":
            self.clear_all_conversations(ctx.user_id, ctx.channel)
            self._best_effort_send(
                adapter, target, "🆕 새 대화를 시작합니다. (내 이전 맥락 초기화)"
            )
            result_code = "command_new"
        elif canonical == "status":
            self._best_effort_send(adapter, target, self._build_status_text(ctx))
            result_code = "command_status"
        elif canonical == "history":
            result_code = self._handle_history_command(adapter, ctx, cmd)
        elif canonical == "profile":
            parts = cmd.strip().split(None, 1)
            arg = parts[1].strip() if len(parts) > 1 else ""
            if not arg:
                self._best_effort_send(adapter, target, self._build_profile_text(ctx))
                result_code = "command_profile"
            elif arg.lower() in {"auto", "자동", "reset", "해제"}:
                self.set_pinned_profile(ctx.user_id, None)
                self._best_effort_send(
                    adapter,
                    target,
                    "🔄 에이전트 프로필을 자동 라우팅(`auto`)으로 전환했습니다.",
                )
                result_code = "command_profile"
            else:
                matched = self.profile_registry.get_profile(arg)
                if matched is None:
                    avail = ", ".join(p.name for p in self.profile_registry.list_profiles())
                    self._best_effort_send(
                        adapter,
                        target,
                        f"⚠️ 알 수 없는 프로필 '{arg}'입니다. 사용 가능: {avail}, auto",
                    )
                    result_code = "command_profile"
                else:
                    self.set_pinned_profile(ctx.user_id, matched.name)
                    self._best_effort_send(
                        adapter,
                        target,
                        f"🎛️ 기본 프로필을 `{matched.name}` ({matched.display_name} · `{self.model_for_profile(matched) or 'CLI 기본값'}`)로 고정했습니다.",
                    )
                    result_code = "command_profile"
        elif canonical == "sync":
            try:
                require_master(ctx, "gateway.cmd.sync")
            except PermissionDeniedError:
                self._best_effort_send(
                    adapter, target, "⛔ 이 명령은 관리자(master) 전용입니다."
                )
                result_code = "command_forbidden"
            else:
                try:
                    res = DaouOfficeWorklogService(self.cfg, context=ctx).sync_catalog()
                    counts = res.get("counts") or {}
                    self._best_effort_send(
                        adapter,
                        target,
                        "✅ 다우오피스 기준 정보 동기화 완료\n"
                        f"• DX파트: {counts.get('dx_members', 0)}명 | "
                        f"업무구분: {counts.get('categories', 0)}개 | "
                        f"유관부서 담당자: {counts.get('contacts', 0)}명",
                    )
                except (DaouOfficeWorklogError, ValueError, RuntimeError) as exc:
                    self._best_effort_send(adapter, target, f"⚠️ 캐시 동기화 실패: {exc}")
                result_code = "command_sync"
        elif canonical == "cancel":
            state = self._get_or_create_worker_state(ctx.user_id)
            with state.lock:
                cancel_ev = state.cancel_event
                running = state.active_task is not None
            if running and cancel_ev is not None:
                cancel_ev.set()
                self._best_effort_send(
                    adapter, target, "🛑 실행 중인 내 작업 중단을 요청했습니다."
                )
            else:
                self._best_effort_send(adapter, target, "현재 실행 중인 작업이 없습니다.")
            result_code = "command_cancel"

        if result_code is not None:
            self._record_history_safe(
                channel=ctx.channel,
                user_id=ctx.user_id,
                display_name=ctx.display_name,
                role=ctx.role,
                event_kind="builtin_command",
                command_name=canonical,
                prompt=cmd,
                status="forbidden" if result_code == "command_forbidden" else "success",
                is_estimated=False,
            )
        return result_code

    def _handle_otp_submission(
        self, adapter: ChannelAdapter, event: IncomingOtpSubmission
    ) -> str:
        user = self._resolve_user_for_event(event)
        if user is None:
            return "ignored_unauthorized"

        waiters = self.broker.list_active_waiters(
            "otp",
            channel=event.channel,
            user_id=user.user_id,
            target_id=event.chat_id,
        )
        matched = next(
            (w for w in waiters if w.get("waiter_id") == event.waiter_id),
            None,
        )
        if matched is None:
            return "stale_otp"

        if event.cancelled:
            self.broker.resolve_waiter(
                event.waiter_id,
                {"ok": False, "cancelled": True, "user_message_deleted": False},
            )
            adapter.clear_approval_buttons(event.chat_id, event.message_id)
            if event.message_id:
                adapter.edit_message(event.chat_id, event.message_id, "OTP 입력이 취소되었습니다.")
            else:
                self._best_effort_send(adapter, event.chat_id, "OTP 입력이 취소되었습니다.")
            return "otp_routed"

        self.broker.resolve_waiter(
            event.waiter_id,
            {
                "ok": True,
                "otp_code": event.otp_code,
                "user_message_deleted": True,
            },
        )
        adapter.clear_approval_buttons(event.chat_id, event.message_id)
        if event.message_id:
            adapter.edit_message(
                event.chat_id,
                event.message_id,
                "🔐 OTP 수신 완료 (모달로 안전하게 입력되어 채팅 기록에 남지 않았습니다.)",
            )
        else:
            self._best_effort_send(
                adapter,
                event.chat_id,
                "🔐 OTP 수신 완료 (모달로 안전하게 입력되어 채팅 기록에 남지 않았습니다.)",
            )
        return "otp_routed"

    def handle_event(
        self, event: IncomingMessage | IncomingCallback | IncomingOtpSubmission
    ) -> str:
        """Route one normalized channel event to OTP/approval waiters, commands, or user queue."""
        adapter = self.adapters.get(event.channel)
        if adapter is None:
            return "ignored_unknown_channel"

        if isinstance(event, IncomingOtpSubmission):
            return self._handle_otp_submission(adapter, event)

        if isinstance(event, IncomingCallback):
            return self._handle_callback(adapter, event)

        if event.is_bot:
            return "ignored_bot"

        user = self._resolve_user_for_event(event)
        if user is None:
            return "ignored_unauthorized"

        text = event.text.strip()
        if not text:
            return "ignored_empty"

        otp_waiters = self.broker.list_active_waiters(
            "otp",
            channel=event.channel,
            user_id=user.user_id,
            target_id=event.chat_id,
        )
        if otp_waiters:
            return self._route_otp_reply(adapter, otp_waiters[0], event)

        ctx = RequestContext.from_profile(
            user,
            channel=event.channel,
            reply_target=event.chat_id,
        )

        if text.startswith(("!", "/")):
            handled = self._handle_builtin_command(adapter, ctx, text)
            if handled is not None:
                return handled

        profile, effective_prompt, _reason = self.profile_registry.resolve_for_prompt(
            text, pinned_profile=self.get_pinned_profile(ctx.user_id)
        )

        state = self._get_or_create_worker_state(ctx.user_id)
        with state.lock:
            is_busy = state.active_task is not None
        pending = state.task_queue.qsize()
        state.task_queue.put((ctx, effective_prompt, profile))
        if self._workers_started:
            self._ensure_user_worker_started(state)

        if is_busy or pending > 0:
            self._best_effort_send(
                adapter,
                event.chat_id,
                f"⏳ 이전 작업을 처리 중입니다. 대기열에 추가했습니다. (대기 {pending + 1}건)",
            )
        return "enqueued"

    def _invoke_backend(
        self,
        prompt: str,
        conversation_id: str | None,
        on_progress: Callable[[str], None],
        cancel_event: threading.Event,
        context: RequestContext,
        profile: AgentProfile | None = None,
    ) -> BridgeTaskResult:
        kwargs: dict[str, Any] = {
            "conversation_id": conversation_id,
            "on_progress": on_progress,
            "cancel_event": cancel_event,
        }
        try:
            sig = inspect.signature(self.backend.run_task)
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            )
            if "context" in sig.parameters or has_var_kw:
                kwargs["context"] = context
            if profile is not None and ("profile" in sig.parameters or has_var_kw):
                kwargs["profile"] = profile
        except (TypeError, ValueError):
            pass
        return self.backend.run_task(prompt, **kwargs)

    def _execute_task(
        self,
        state: _UserWorkerState,
        ctx: RequestContext,
        prompt: str,
        profile: AgentProfile | None = None,
        delegated_meta: dict[str, Any] | None = None,
    ) -> None:
        adapter = self.adapters.get(ctx.channel)
        if adapter is None:
            logger.error("Missing adapter for channel %s", ctx.channel)
            return
        target = ctx.reply_target

        cancel_ev = threading.Event()
        with state.lock:
            state.active_task = prompt
            state.cancel_event = cancel_ev

        status_msg_id: str | None = None
        effective_model = self.model_for_profile(profile)
        badge = ""
        if profile is not None:
            badge_inner = f"{profile.display_name} · {effective_model}" if effective_model else profile.display_name
            badge = f" [{badge_inner}]"
        try:
            sent = adapter.send_message(f"⏳ 요청을 접수했습니다.{badge} 처리 중...", target_id=target)
            status_msg_id = sent.message_id
        except ChannelError as exc:
            logger.debug("Initial status message failed: %s", exc)

        last_edit_at = [0.0]

        def _on_progress(stage_text: str) -> None:
            if status_msg_id is None:
                return
            now = time.monotonic()
            if (now - last_edit_at[0]) < self.progress_interval_seconds:
                return
            if adapter.edit_message(target, status_msg_id, redact_sensitive_text(stage_text)):
                last_edit_at[0] = now

        profile_key = profile.name if profile else None
        rollover_note = ""
        try:
            with self._concurrency_sem:
                conv_id, prior_turns = self.get_conversation_state(
                    ctx.user_id, ctx.channel, profile_name=profile_key
                )
                if (
                    conv_id
                    and self.max_conversation_turns > 0
                    and prior_turns >= self.max_conversation_turns
                ):
                    rollover_note = (
                        f"\n🔄 대화가 {self.max_conversation_turns}턴을 넘어 새 대화로 시작했습니다 "
                        "(이전 대화 맥락은 이어지지 않습니다)."
                    )
                    conv_id = None
                    prior_turns = 0
                    if status_msg_id is not None:
                        adapter.edit_message(
                            target,
                            status_msg_id,
                            f"⏳ 요청을 접수했습니다.{badge} 처리 중...{rollover_note}",
                        )
                result = self._invoke_backend(
                    prompt,
                    conversation_id=conv_id,
                    on_progress=_on_progress,
                    cancel_event=cancel_ev,
                    context=ctx,
                    profile=profile,
                )
            if result.conversation_id:
                continued = bool(conv_id) and result.conversation_id == conv_id
                self.save_conversation_id(
                    ctx.user_id,
                    ctx.channel,
                    result.conversation_id,
                    profile_name=profile_key,
                    turns=(prior_turns + 1) if continued else 1,
                )

            dur = (
                f" ({result.duration_seconds:.1f}초)"
                if isinstance(result.duration_seconds, (int, float))
                else ""
            )
            usage = result.usage if isinstance(result.usage, dict) else None
            if usage is not None:
                in_tok = int(usage.get("input_tokens") or 0)
                out_tok = int(usage.get("output_tokens") or 0)
                think_tok = int(usage.get("thinking_tokens") or 0)
                cache_tok = int(usage.get("cache_read_tokens") or 0)
                tot_tok = int(usage.get("total_tokens") or (in_tok + out_tok))
                is_est = bool(result.is_usage_estimated)
            else:
                in_tok = estimate_tokens(prompt)
                out_tok = estimate_tokens(result.response)
                think_tok = 0
                cache_tok = 0
                tot_tok = in_tok + out_tok
                is_est = True

            safe_response = redact_sensitive_text(result.response)
            safe_error = redact_sensitive_text(result.error) if result.error else None
            task_status = (
                "cancelled"
                if result.cancelled
                else ("success" if result.ok else "error")
            )
            self._record_history_safe(
                channel=ctx.channel,
                user_id=ctx.user_id,
                display_name=ctx.display_name,
                role=ctx.role,
                event_kind="agent",
                prompt=prompt,
                profile_name=profile_key,
                model=result.model or effective_model,
                conversation_id=result.conversation_id or conv_id,
                status=task_status,
                duration_seconds=result.duration_seconds,
                num_turns=result.num_turns,
                input_tokens=in_tok,
                output_tokens=out_tok,
                thinking_tokens=think_tok,
                cache_read_tokens=cache_tok,
                total_tokens=tot_tok,
                is_estimated=is_est,
                response_preview=safe_response,
                error=safe_error,
            )

            if result.cancelled:
                adapter.edit_message(target, status_msg_id, "🛑 작업이 취소되었습니다.")
                return
            if result.ok:
                adapter.edit_message(target, status_msg_id, f"✅ 처리 완료{dur}{rollover_note}")
                adapter.send_long_message(safe_response, target_id=target)
                if isinstance(delegated_meta, dict):
                    req_ch = str(delegated_meta.get("requester_channel") or "").strip().lower()
                    req_target = str(delegated_meta.get("requester_target") or "").strip()
                    req_adapter = self.adapters.get(req_ch)
                    if req_adapter is not None and req_target and req_target != (target or ""):
                        notify_txt = (
                            f"✅ 요청하신 MCP/자동화 수정 작업(`{delegated_meta.get('change_id')}`: "
                            f"{delegated_meta.get('title')})이 관리자 승인 및 반영 완료되었습니다.\n\n"
                            f"{safe_response}"
                        )
                        try:
                            req_adapter.send_long_message(notify_txt, target_id=req_target)
                        except ChannelError:
                            logger.debug("Best-effort requester completion notice failed")
            else:
                adapter.edit_message(target, status_msg_id, f"⚠️ 처리 중 오류 발생{dur}")
                err_body = safe_error or "알 수 없는 오류가 발생했습니다."
                if safe_response:
                    err_body = f"{safe_response}\n\n[오류] {err_body}"
                adapter.send_long_message(err_body, target_id=target)
        except Exception as exc:
            logger.exception("Gateway task execution failed for user %s", ctx.user_id)
            safe_exc = redact_sensitive_text(str(exc))
            self._record_history_safe(
                channel=ctx.channel,
                user_id=ctx.user_id,
                display_name=ctx.display_name,
                role=ctx.role,
                event_kind="agent",
                prompt=prompt,
                profile_name=profile_key,
                model=effective_model,
                status="error",
                input_tokens=estimate_tokens(prompt),
                output_tokens=0,
                total_tokens=estimate_tokens(prompt),
                is_estimated=True,
                error=safe_exc,
            )
            adapter.edit_message(target, status_msg_id, "⚠️ 내부 오류 발생")
            self._best_effort_send(adapter, target or "", f"⚠️ 처리 중 예외가 발생했습니다: {safe_exc}")
        finally:
            with state.lock:
                state.active_task = None
                state.cancel_event = None

    def _worker_loop(self, state: _UserWorkerState) -> None:
        while True:
            item = state.task_queue.get()
            try:
                if item is None:
                    return
                if len(item) == 4:
                    ctx, prompt, profile, delegated_meta = item
                elif len(item) == 3:
                    ctx, prompt, profile = item
                    delegated_meta = None
                else:
                    ctx, prompt = item
                    profile = None
                    delegated_meta = None
                self._execute_task(
                    state,
                    ctx,
                    prompt,
                    profile=profile,
                    delegated_meta=delegated_meta,
                )
            finally:
                state.task_queue.task_done()

    def start_worker(self) -> None:
        """Enable user worker execution and ensure existing queued user workers are running."""
        with self._workers_lock:
            self._workers_started = True
            states = list(self._user_workers.values())
        for state in states:
            self._ensure_user_worker_started(state)

    def stop_worker(self, wait: bool = True) -> None:
        """Stop all active per-user worker threads cleanly."""
        with self._workers_lock:
            self._workers_started = False
            states = list(self._user_workers.values())
        for state in states:
            with state.lock:
                thread = state.worker_thread
            if thread is not None and thread.is_alive():
                state.task_queue.put(None)
        if wait:
            for state in states:
                with state.lock:
                    thread = state.worker_thread
                if thread is not None and thread.is_alive():
                    thread.join(timeout=5.0)

    def _notify_master_started(self) -> None:
        master = self.registry.get_master()
        channels_str = ", ".join(sorted(self.adapters.keys()))
        users_count = len(self.registry.list_users(include_disabled=False))
        preferred = (
            master.default_channel
            if (master is not None and master.default_channel in self.adapters)
            else next(iter(self.adapters.keys()), None)
        )
        help_cmd = f"{_command_prefix(preferred)}help"
        msg = (
            f"🟢 [my-automation 게이트웨이 시작]\n"
            f"• 채널: {channels_str}\n"
            f"• 등록된 활성 사용자: {users_count}명\n"
            f"명령어 안내는 {help_cmd} 를 입력해 주세요."
        )
        if master is not None and preferred:
            adapter = self.adapters[preferred]
            target = master.channel_target(preferred) or ""
            self._best_effort_send(adapter, target, msg)
            return

        for adapter in self.adapters.values():
            self._best_effort_send(adapter, "", msg)

    def consume_delegated_requests(self) -> int:
        """Enqueue approved MCP/code change tasks delegated from team members into master's worker queue."""
        if not self._delegated_requests_dir.is_dir():
            return 0
        master = self.registry.get_master()
        if master is None:
            return 0
        preferred_channel = (
            master.default_channel
            if master.default_channel in self.adapters
            else next(iter(self.adapters.keys()), "slack")
        )
        master_target = master.channel_target(preferred_channel)
        master_ctx = RequestContext.from_profile(
            master,
            channel=preferred_channel,
            reply_target=master_target,
        )

        enqueued_count = 0
        for req_path in sorted(self._delegated_requests_dir.glob("*.approved.json")):
            try:
                data = json.loads(req_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            finally:
                try:
                    req_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if not isinstance(data, dict):
                continue

            req_id = str(data.get("change_id") or "chg").strip()
            requester_name = str(data.get("requester_name") or data.get("requester_user_id") or "팀원")
            requester_channel = str(data.get("requester_channel") or "").strip()
            requester_target = str(data.get("requester_target") or "").strip()
            title = str(data.get("title") or "MCP 기능 수정 요청").strip()
            details = str(data.get("details") or "").strip()
            master_note = str(data.get("master_note") or "").strip()

            prompt_lines = [
                f"[승인된 팀원 MCP/자동화 코드 수정 작업 — {req_id}]",
                f"- 요청 팀원: {requester_name}",
                f"- 요청 제목: {title}",
                f"- 요청 상세:\n{details}",
            ]
            if master_note:
                prompt_lines.append(
                    f"- 관리자(master) 추가 요구사항 (반드시 최우선 반영):\n{master_note}"
                )
            prompt_lines.append(
                "\n위 승인된 요구사항과 관리자 추가 지침에 맞춰 my-automation 저장소 코드 및 단위 테스트를 수정·검증하고 변경 결과를 요약해 주세요."
            )
            full_prompt = "\n".join(prompt_lines)

            default_prof = self.profile_registry.get_profile("default")
            state = self._get_or_create_worker_state(master_ctx.user_id)
            state.task_queue.put(
                (
                    master_ctx,
                    full_prompt,
                    default_prof,
                    {
                        "change_id": req_id,
                        "requester_name": requester_name,
                        "requester_channel": requester_channel,
                        "requester_target": requester_target,
                        "title": title,
                    },
                )
            )
            if self._workers_started:
                self._ensure_user_worker_started(state)
            enqueued_count += 1
        return enqueued_count

    def _poll_adapter_loop(
        self,
        channel_name: str,
        adapter: ChannelAdapter,
        stop_event: threading.Event,
    ) -> None:
        while not stop_event.is_set():
            self.broker.write_heartbeat(channel=channel_name)
            try:
                self.consume_delegated_requests()
            except Exception:
                logger.debug("Delegated MCP change queue check failed", exc_info=True)
            try:
                events = adapter.poll_events(timeout_seconds=self.poll_timeout)
            except ChannelError as exc:
                logger.warning("Channel '%s' poll error (retrying in 3s): %s", channel_name, exc)
                time.sleep(3.0)
                continue
            except Exception:
                logger.exception("Unexpected error polling channel '%s'", channel_name)
                time.sleep(3.0)
                continue

            for ev in events:
                try:
                    self.handle_event(ev)
                except Exception:
                    logger.exception("Unhandled error routing event on '%s'", channel_name)

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        """Run polling loops for all configured channel adapters until stopped."""
        if not self.adapters:
            raise ValueError("최소 1개 이상의 ChannelAdapter가 필요합니다.")

        for ch_name, adapter in self.adapters.items():
            adapter.flush_incoming()
            self.broker.write_heartbeat(channel=ch_name)

        self.start_worker()
        self._notify_master_started()

        internal_stop = stop_event or threading.Event()
        threads: list[threading.Thread] = []
        try:
            if len(self.adapters) == 1:
                ch_name, adapter = next(iter(self.adapters.items()))
                self._poll_adapter_loop(ch_name, adapter, internal_stop)
            else:
                for ch_name, adapter in self.adapters.items():
                    t = threading.Thread(
                        target=self._poll_adapter_loop,
                        args=(ch_name, adapter, internal_stop),
                        name=f"gateway-poll-{ch_name}",
                        daemon=True,
                    )
                    threads.append(t)
                    t.start()
                while not internal_stop.is_set():
                    time.sleep(0.5)
        except KeyboardInterrupt:
            logger.info("AutomationGateway interrupted by user.")
            internal_stop.set()
        finally:
            for ch_name, adapter in self.adapters.items():
                self.broker.clear_heartbeat(channel=ch_name)
                close_fn = getattr(adapter, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        logger.debug("Adapter '%s' close failed", ch_name, exc_info=True)
            for t in threads:
                t.join(timeout=3.0)
            self.stop_worker(wait=True)
