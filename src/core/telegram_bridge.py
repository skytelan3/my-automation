"""Telegram front-end / Antigravity CLI back-end bidirectional bridge daemon."""

from __future__ import annotations

from dataclasses import dataclass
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
from src.core.config import AppConfig, load_config
from src.core.telegram import TelegramApiError, TelegramService
from src.core.telegram_broker import TelegramBroker

logger = logging.getLogger(__name__)

SESSION_STATE_FILE = "session_state.json"

_BRIDGE_SYSTEM_PREFACE = (
    "[Telegram 브리지 요청] 이 메시지는 사용자의 텔레그램 봇에서 전달되었습니다. "
    "한국어로 간결하고 명확하게 답변해 주세요. "
    "필요 시 my-automation MCP 도구를 사용하고, 다우오피스 업무 이력 등록/일간 보고 작성 시에는 "
    "반드시 daouoffice_get_catalog → daouoffice_draft_worklog → daouoffice_submit_worklog "
    "(텔레그램 승인) 절차를 따르며 비밀번호·쿠키·원본 OTP는 절대 출력하지 마세요.\n\n"
    "사용자 요청:\n"
)


@dataclass(frozen=True)
class BridgeTaskResult:
    """Outcome of a single agent turn executed by the bridge back-end."""

    ok: bool
    response: str
    conversation_id: str | None = None
    duration_seconds: float | None = None
    error: str | None = None
    cancelled: bool = False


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
    if event_type == "step_update":
        su = raw.get("step_update") or {}
        if isinstance(su, dict):
            parsed["step_type"] = su.get("step_type")
            parsed["state"] = su.get("state")
            parsed["text_delta"] = su.get("text_delta")
            parsed["duration_seconds"] = su.get("duration_seconds")
    elif event_type == "result":
        res = raw.get("result") or {}
        if isinstance(res, dict):
            parsed["status"] = res.get("status")
            parsed["response"] = res.get("response")
            parsed["duration_seconds"] = res.get("duration_seconds")
    return parsed


class AgyCliBackend:
    """Executes Telegram prompts via headless `agy --print --output-format stream-json`."""

    def __init__(
        self,
        project_dir: Path,
        agy_executable: str | None = None,
        mode: str = "auto",
        model: str | None = None,
        timeout_seconds: int = 600,
    ) -> None:
        self.project_dir = project_dir
        self._explicit_exe = agy_executable
        self.mode = mode
        self.model = model
        self.timeout_seconds = timeout_seconds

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
        raise FileNotFoundError(
            "agy CLI 실행 파일을 찾을 수 없습니다. PATH 또는 %LOCALAPPDATA%\\agy\\bin\\agy.exe를 확인해 주세요."
        )

    def build_command(
        self,
        prompt: str,
        conversation_id: str | None = None,
    ) -> list[str]:
        """Build CLI invocation args for a new or continued conversation turn."""
        exe = self._resolve_executable()
        effective_prompt = prompt if conversation_id else f"{_BRIDGE_SYSTEM_PREFACE}{prompt}"
        cmd = [
            exe,
            "--output-format",
            "stream-json",
            "--mode",
            self.mode,
        ]
        if self.model:
            cmd.extend(["--model", self.model])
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
    ) -> BridgeTaskResult:
        """Run one Antigravity CLI turn, streaming step progress and returning the final text."""
        cmd = self.build_command(prompt, conversation_id=conversation_id)
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.project_dir),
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
                    if on_progress:
                        on_progress("🔄 에이전트 세션을 시작했습니다...")
                elif etype == "step_update":
                    step_type = str(event.get("step_type") or "")
                    state = str(event.get("state") or "")
                    if event.get("text_delta"):
                        delta_chunks.append(str(event["text_delta"]))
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
        finally:
            stderr_text = ""
            if proc.stderr is not None:
                stderr_text = proc.stderr.read().strip()
            rc = proc.wait()
            watcher.join(timeout=1.0)

        if cancel_event is not None and cancel_event.is_set():
            return BridgeTaskResult(
                ok=False,
                response="",
                conversation_id=active_conv_id,
                duration_seconds=duration_seconds,
                error="사용자가 작업을 취소했습니다.",
                cancelled=True,
            )

        if timed_out:
            return BridgeTaskResult(
                ok=False,
                response="",
                conversation_id=active_conv_id,
                duration_seconds=duration_seconds,
                error=f"작업 시간({self.timeout_seconds}초)을 초과해 중단했습니다.",
            )

        text = (final_response if final_response is not None else "".join(delta_chunks)).strip()
        if rc != 0 or (final_status and final_status not in {"SUCCESS", "OK"}):
            err_msg = stderr_text[:400] if stderr_text else f"agy 종료 코드 {rc} ({final_status or 'ERROR'})"
            return BridgeTaskResult(
                ok=False,
                response=text,
                conversation_id=active_conv_id,
                duration_seconds=duration_seconds,
                error=err_msg,
            )

        return BridgeTaskResult(
            ok=True,
            response=text or "(응답 내용이 비어 있습니다.)",
            conversation_id=active_conv_id,
            duration_seconds=duration_seconds,
        )


class TelegramBridge:
    """Single-poller Telegram front-end routing commands, prompts, OTP, and approvals."""

    def __init__(
        self,
        cfg: AppConfig,
        telegram: TelegramService,
        backend: Any,
        broker: TelegramBroker | None = None,
        poll_timeout: int = 20,
        progress_interval_seconds: float = 5.0,
    ) -> None:
        self.cfg = cfg
        self.telegram = telegram
        self.backend = backend
        self.broker = broker or TelegramBroker(cfg.app_state_dir("telegram_broker"))
        self.poll_timeout = poll_timeout
        self.progress_interval_seconds = progress_interval_seconds
        self._session_state_path = self.broker.broker_dir / SESSION_STATE_FILE
        self._conversation_id: str | None = self._load_conversation_id()

        self._task_queue: queue.Queue[str | None] = queue.Queue()
        self._state_lock = threading.Lock()
        self._active_task: str | None = None
        self._cancel_event: threading.Event | None = None
        self._worker_thread: threading.Thread | None = None

    def _load_conversation_id(self) -> str | None:
        if not self._session_state_path.is_file():
            return None
        try:
            data = json.loads(self._session_state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        cid = data.get("conversation_id") if isinstance(data, dict) else None
        return str(cid).strip() if cid else None

    def _save_conversation_id(self, conversation_id: str | None) -> None:
        self._conversation_id = conversation_id
        self._session_state_path.parent.mkdir(parents=True, exist_ok=True)
        self._session_state_path.write_text(
            json.dumps({"conversation_id": conversation_id}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _allowed_chat_id(self) -> int:
        return self.telegram._config.allowed_chat_id

    def _handle_callback_query(self, cq: dict[str, Any]) -> str:
        cq_msg = cq.get("message") or {}
        cq_chat = cq_msg.get("chat") or {}
        cq_from = cq.get("from") or {}
        if (
            cq_chat.get("id") != self._allowed_chat_id()
            or cq_from.get("id") != self._allowed_chat_id()
        ):
            return "ignored_unauthorized"

        cq_id = str(cq.get("id") or "")
        data = str(cq.get("data") or "")
        waiters = self.broker.list_active_waiters("approval")

        for waiter in waiters:
            meta = waiter.get("metadata") or {}
            req_id = str(meta.get("request_id") or "")
            if not req_id:
                continue
            if data in {f"approve:{req_id}", f"reject:{req_id}"}:
                approved = data == f"approve:{req_id}"
                decision = "approved" if approved else "rejected"
                if cq_id:
                    self.telegram._best_effort_answer_callback(
                        cq_id,
                        "승인되었습니다." if approved else "거절되었습니다.",
                    )
                msg_id = meta.get("message_id")
                self.telegram._best_effort_clear_keyboard(
                    msg_id if isinstance(msg_id, int) else None
                )
                self.broker.resolve_waiter(
                    waiter["waiter_id"],
                    {
                        "ok": True,
                        "approved": approved,
                        "decision": decision,
                        "request_id": req_id,
                    },
                )
                return "approval_resolved"

        if cq_id:
            self.telegram._best_effort_answer_callback(cq_id, "이미 만료된 요청입니다.")
        return "stale_callback"

    def _route_otp_reply(
        self,
        waiter: dict[str, Any],
        text: str,
        user_msg_id: int | None,
    ) -> str:
        meta = waiter.get("metadata") or {}
        digits = meta.get("digits")
        delete_user_message = bool(meta.get("delete_user_message", True))
        waiter_id = str(waiter["waiter_id"])

        if text.lower() in {"/cancel", "cancel", "취소"}:
            self.broker.resolve_waiter(
                waiter_id,
                {"ok": False, "cancelled": True, "user_message_deleted": False},
            )
            self.telegram._best_effort_send("OTP 입력이 취소되었습니다.")
            return "otp_routed"

        if digits is not None:
            normalized = re.sub(r"[\s-]+", "", text)
            if re.fullmatch(rf"\d{{{int(digits)}}}", normalized):
                deleted = (
                    self.telegram._best_effort_delete_message(user_msg_id)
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
                    self.telegram._best_effort_send(
                        "🔐 OTP 수신 완료 (보안을 위해 입력 메시지를 삭제했습니다.)"
                    )
                return "otp_routed"

            if delete_user_message:
                self.telegram._best_effort_delete_message(user_msg_id)
            self.telegram._best_effort_send(
                f"⚠️ {digits}자리 숫자 OTP를 다시 입력해 주세요. (취소: /cancel)"
            )
            return "otp_retry_prompted"

        if text:
            deleted = (
                self.telegram._best_effort_delete_message(user_msg_id)
                if delete_user_message
                else False
            )
            self.broker.resolve_waiter(
                waiter_id,
                {"ok": True, "otp_code": text, "user_message_deleted": deleted},
            )
            if deleted:
                self.telegram._best_effort_send(
                    "🔐 OTP 수신 완료 (보안을 위해 입력 메시지를 삭제했습니다.)"
                )
        return "otp_routed"

    def _build_help_text(self) -> str:
        return (
            "🤖 [my-automation 텔레그램 브리지 안내]\n\n"
            "• 일반 메시지: Antigravity 에이전트에게 그대로 전달해 처리합니다.\n"
            "  예) \"오늘 팀원 업무 요약해줘\"\n"
            "  예) \"내부 보안 개발 회의 3시간 등록 초안 만들어줘\"\n"
            "• /status : 현재 작업 상태, 대화 세션, 다우오피스 세션·캐시 상태 확인\n"
            "• /sync : 다우오피스 업무구분·담당자 로컬 캐시 새로 동기화\n"
            "• /new : 이전 대화 맥락 초기화 (새 대화 시작)\n"
            "• /cancel : 현재 실행 중인 에이전트 작업 중단\n"
            "• /help : 도움말 보기"
        )

    def _build_status_text(self) -> str:
        with self._state_lock:
            active_task = self._active_task
        qsize = self._task_queue.qsize()
        conv_short = self._conversation_id[:8] if self._conversation_id else "없음"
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
            "📊 [브리지 상태]\n"
            f"• 실행 상태: {'작업 중 (' + active_task[:40] + ')' if active_task else '대기 중'}\n"
            f"• 대기열: {qsize}건\n"
            f"• 대화 세션: {conv_short}\n"
            f"• 다우오피스 쿠키: {'있음' if state_file.is_file() else '없음 (로그인 필요)'}\n"
            f"• 기준 정보 캐시: {catalog_synced}"
        )

    def _handle_builtin_command(self, cmd: str) -> str | None:
        normalized = cmd.split()[0].lower()
        if normalized in {"/start", "/help"}:
            self.telegram._best_effort_send(self._build_help_text())
            return "command_help"
        if normalized == "/new":
            self._save_conversation_id(None)
            self.telegram._best_effort_send("🆕 새 대화를 시작합니다. (이전 맥락 초기화)")
            return "command_new"
        if normalized == "/status":
            self.telegram._best_effort_send(self._build_status_text())
            return "command_status"
        if normalized == "/sync":
            try:
                res = DaouOfficeWorklogService(self.cfg).sync_catalog()
                counts = res.get("counts") or {}
                self.telegram._best_effort_send(
                    "✅ 다우오피스 기준 정보 동기화 완료\n"
                    f"• DX파트: {counts.get('dx_members', 0)}명 | "
                    f"업무구분: {counts.get('categories', 0)}개 | "
                    f"유관부서 담당자: {counts.get('contacts', 0)}명"
                )
            except (DaouOfficeWorklogError, ValueError, RuntimeError) as exc:
                self.telegram._best_effort_send(f"⚠️ 캐시 동기화 실패: {exc}")
            return "command_sync"
        if normalized == "/cancel":
            with self._state_lock:
                cancel_ev = self._cancel_event
                running = self._active_task is not None
            if running and cancel_ev is not None:
                cancel_ev.set()
                self.telegram._best_effort_send("🛑 실행 중인 작업 중단을 요청했습니다.")
            else:
                self.telegram._best_effort_send("현재 실행 중인 작업이 없습니다.")
            return "command_cancel"
        return None

    def handle_update(self, update: dict[str, Any]) -> str:
        """Route a single Telegram update to OTP/approval waiters, commands, or task queue."""
        if not isinstance(update, dict):
            return "ignored"

        cq = update.get("callback_query")
        if isinstance(cq, dict):
            return self._handle_callback_query(cq)

        msg = update.get("message")
        if not isinstance(msg, dict):
            return "ignored"
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        if chat.get("id") != self._allowed_chat_id():
            return "ignored_unauthorized"
        if sender.get("is_bot") is True:
            return "ignored_bot"
        if chat.get("type") == "private" and sender.get("id") != self._allowed_chat_id():
            return "ignored_unauthorized"

        raw_msg_id = msg.get("message_id")
        user_msg_id = (
            raw_msg_id
            if isinstance(raw_msg_id, int) and not isinstance(raw_msg_id, bool)
            else None
        )
        text = (msg.get("text") or "").strip()
        if not text:
            return "ignored_empty"

        otp_waiters = self.broker.list_active_waiters("otp")
        if otp_waiters:
            return self._route_otp_reply(otp_waiters[0], text, user_msg_id)

        if text.startswith("/"):
            handled = self._handle_builtin_command(text)
            if handled is not None:
                return handled

        with self._state_lock:
            is_busy = self._active_task is not None
        pending = self._task_queue.qsize()
        self._task_queue.put(text)
        if is_busy or pending > 0:
            self.telegram._best_effort_send(
                f"⏳ 이전 작업을 처리 중입니다. 대기열에 추가했습니다. (대기 {pending + 1}건)"
            )
        return "enqueued"

    def _execute_task(self, prompt: str) -> None:
        cancel_ev = threading.Event()
        with self._state_lock:
            self._active_task = prompt
            self._cancel_event = cancel_ev

        status_msg_id: int | None = None
        try:
            sent = self.telegram.send_message("⏳ 요청을 접수했습니다. 처리 중...")
            status_msg_id = sent.message_id
        except TelegramApiError as exc:
            logger.debug("Initial status message failed: %s", exc)

        last_edit_at = [0.0]

        def _on_progress(stage_text: str) -> None:
            if status_msg_id is None:
                return
            now = time.monotonic()
            if (now - last_edit_at[0]) < self.progress_interval_seconds:
                return
            if self.telegram.edit_message_text(status_msg_id, stage_text):
                last_edit_at[0] = now

        try:
            result = self.backend.run_task(
                prompt,
                conversation_id=self._conversation_id,
                on_progress=_on_progress,
                cancel_event=cancel_ev,
            )
            if result.conversation_id:
                self._save_conversation_id(result.conversation_id)

            dur = (
                f" ({result.duration_seconds:.1f}초)"
                if isinstance(result.duration_seconds, (int, float))
                else ""
            )
            if result.cancelled:
                self.telegram.edit_message_text(status_msg_id, "🛑 작업이 취소되었습니다.")
                return
            if result.ok:
                self.telegram.edit_message_text(status_msg_id, f"✅ 처리 완료{dur}")
                self.telegram.send_long_message(result.response)
            else:
                self.telegram.edit_message_text(status_msg_id, f"⚠️ 처리 중 오류 발생{dur}")
                err_body = result.error or "알 수 없는 오류가 발생했습니다."
                if result.response:
                    err_body = f"{result.response}\n\n[오류] {err_body}"
                self.telegram.send_long_message(err_body)
        except Exception as exc:
            logger.exception("Bridge task execution failed")
            self.telegram.edit_message_text(status_msg_id, "⚠️ 내부 오류 발생")
            self.telegram._best_effort_send(f"⚠️ 처리 중 예외가 발생했습니다: {exc}")
        finally:
            with self._state_lock:
                self._active_task = None
                self._cancel_event = None

    def _worker_loop(self) -> None:
        while True:
            item = self._task_queue.get()
            try:
                if item is None:
                    return
                self._execute_task(item)
            finally:
                self._task_queue.task_done()

    def start_worker(self) -> None:
        """Start the single background worker thread if not already running."""
        if self._worker_thread is None or not self._worker_thread.is_alive():
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="telegram-bridge-worker",
                daemon=True,
            )
            self._worker_thread.start()

    def stop_worker(self, wait: bool = True) -> None:
        """Signal the worker thread to stop."""
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._task_queue.put(None)
            if wait:
                self._worker_thread.join(timeout=5.0)

    def run_forever(self, stop_event: threading.Event | None = None) -> None:
        """Run the single-poller getUpdates loop until stopped or KeyboardInterrupt."""
        offset = self.telegram.flush_updates()
        self.broker.write_heartbeat()
        self.start_worker()
        self.telegram._best_effort_send(
            "🟢 [my-automation 텔레그램 브리지 시작]\n"
            "이제 텔레그램에서 바로 업무 조회·등록을 요청할 수 있습니다. (/help)"
        )
        try:
            while stop_event is None or not stop_event.is_set():
                self.broker.write_heartbeat()
                poll_payload: dict[str, Any] = {
                    "timeout": self.poll_timeout,
                    "allowed_updates": ["message", "callback_query"],
                }
                if offset > 0:
                    poll_payload["offset"] = offset
                try:
                    updates = self.telegram._api_call(
                        "getUpdates",
                        poll_payload,
                        timeout=float(self.poll_timeout + 10),
                    )
                except TelegramApiError as exc:
                    logger.warning("Telegram poll error (retrying in 3s): %s", exc)
                    time.sleep(3.0)
                    continue

                if not isinstance(updates, list):
                    continue
                for update in updates:
                    if isinstance(update, dict) and isinstance(update.get("update_id"), int):
                        offset = max(offset, update["update_id"] + 1)
                        self.telegram._next_offset = max(self.telegram._next_offset, offset)
                    try:
                        self.handle_update(update)
                    except Exception:
                        logger.exception("Unhandled error routing Telegram update")
        except KeyboardInterrupt:
            logger.info("Telegram bridge interrupted by user.")
        finally:
            self.broker.clear_heartbeat()
            self.stop_worker(wait=True)
