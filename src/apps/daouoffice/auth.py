"""Playwright authentication and session persistence for DaouOffice."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from src.core.authz import PermissionDeniedError
from src.core.channels import ChannelError, ChannelRouter
from src.core.config import AppConfig, load_config
from src.core.identity import RequestContext
from src.core.telegram import TelegramService
from src.core.vault import GcpVaultService, mask_identifier

DEFAULT_STORAGE_STATE_FILENAME = "storage_state.json"
DEFAULT_MAX_OTP_ATTEMPTS = 3
DEFAULT_OTP_TIMEOUT_SECONDS = 120

_AUTH_PATH_PREFIXES = ("/login", "/tfa", "/otp", "/2fa", "/second-auth", "/mfa", "/sso")
_OTP_BODY_KEYWORDS = (
    "otp",
    "2차 인증",
    "2단계 인증",
    "인증번호",
    "인증 코드",
    "google authenticator",
    "일회용 비밀번호",
)
_CAPTCHA_TEXT_KEYWORDS = ("보안문자", "자동입력 방지", "captcha")
_LOGIN_ERROR_KEYWORDS = (
    "일치하지",
    "올바르지",
    "잘못",
    "실패",
    "잠금",
    "확인해",
    "invalid",
    "incorrect",
    "failed",
)

logger = logging.getLogger(__name__)
_LOGIN_LOCK = threading.Lock()


class DaouOfficeAuthError(RuntimeError):
    """Raised when DaouOffice browser automation encounters an unexpected failure."""


@dataclass(frozen=True)
class DaouOfficeSessionStatus:
    """Non-sensitive status snapshot of saved DaouOffice browser session."""

    ok: bool
    authenticated: bool
    state_file_path: str
    state_file_exists: bool
    state_updated_at: str | None = None
    current_url: str | None = None
    checked_live: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize session status to a plain dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class DaouOfficeLoginResult:
    """Non-sensitive outcome of a DaouOffice login or session-reuse attempt."""

    ok: bool
    authenticated: bool
    reused_session: bool
    otp_used: bool
    otp_attempts: int
    state_file_path: str
    status: str
    current_url: str | None = None
    username_masked: str | None = None
    error: str | None = None
    debug_dom_summary: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize login result to a plain dictionary."""
        return asdict(self)


def extract_origin(url: str) -> str:
    """Return scheme://netloc origin for a URL."""
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.netloc:
        raise ValueError(f"Invalid URL (missing scheme/host): {url!r}")
    return f"{parts.scheme}://{parts.netloc}"


def is_login_or_auth_url(url: str) -> bool:
    """Return True if the URL path corresponds to login/2FA/SSO or empty root."""
    if not url or not url.strip():
        return True
    path = (urlsplit(url.strip()).path or "").lower()
    if not path or path == "/":
        return True
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in _AUTH_PATH_PREFIXES)


def has_captcha_signals(snapshot: dict[str, Any]) -> bool:
    """Detect whether a page snapshot contains CAPTCHA / anti-bot challenge elements."""
    for frame in snapshot.get("iframes") or []:
        src = str((frame or {}).get("src") or "").lower()
        if any(token in src for token in ("recaptcha", "hcaptcha", "turnstile")):
            return True

    for inp in snapshot.get("inputs") or []:
        if not isinstance(inp, dict) or not inp.get("visible", True):
            continue
        meta = " ".join(
            str(inp.get(k) or "") for k in ("id", "name", "class", "placeholder", "src")
        ).lower()
        if "captcha" in meta:
            return True

    for img in snapshot.get("images") or []:
        if not isinstance(img, dict) or not img.get("visible", True):
            continue
        meta = " ".join(str(img.get(k) or "") for k in ("id", "alt", "src", "class")).lower()
        if "captcha" in meta or "보안문자" in meta:
            return True

    body_text = str(snapshot.get("body_text") or "").lower()
    return any(kw in body_text for kw in _CAPTCHA_TEXT_KEYWORDS)


def has_otp_signals(snapshot: dict[str, Any]) -> bool:
    """Detect whether a page snapshot represents a 2FA / OTP entry screen."""
    url = str(snapshot.get("url") or "")
    path = (urlsplit(url).path or "").lower()
    if any(token in path for token in ("/tfa", "/otp", "/2fa", "/second-auth", "/mfa")):
        return True

    visible_inputs = [
        inp
        for inp in (snapshot.get("inputs") or [])
        if isinstance(inp, dict) and inp.get("visible")
    ]
    has_password_input = any(
        str(inp.get("type") or "").lower() == "password" for inp in visible_inputs
    )

    single_char_inputs = [
        inp
        for inp in visible_inputs
        if str(inp.get("maxlength") or "") == "1"
        and str(inp.get("type") or "text").lower() != "password"
    ]
    if len(single_char_inputs) == 6:
        return True

    for inp in visible_inputs:
        meta = " ".join(
            str(inp.get(k) or "") for k in ("id", "name", "class", "placeholder")
        ).lower()
        if any(tok in meta for tok in ("otp", "authcode", "verify", "token")):
            return True
        if str(inp.get("autocomplete") or "").lower() == "one-time-code":
            return True
        if str(inp.get("inputmode") or "").lower() == "numeric":
            return True
        if str(inp.get("maxlength") or "") == "6" and str(inp.get("type") or "").lower() != "password":
            return True

    has_non_password_input = any(
        str(inp.get("type") or "text").lower() not in {"password", "checkbox", "radio", "hidden"}
        for inp in visible_inputs
    )
    body_text = str(snapshot.get("body_text") or "").lower()
    if has_non_password_input and not has_password_input:
        if any(kw in body_text for kw in _OTP_BODY_KEYWORDS):
            return True

    return False


def extract_login_error(snapshot: dict[str, Any]) -> str | None:
    """Extract a visible login/OTP error message if present in the snapshot."""
    for err_text in snapshot.get("error_texts") or []:
        cleaned = str(err_text or "").strip()
        if cleaned:
            return cleaned

    body_text = str(snapshot.get("body_text") or "")
    for line in body_text.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        lower = cleaned.lower()
        if any(kw in lower for kw in _LOGIN_ERROR_KEYWORDS):
            return cleaned
    return None


def _safe_dom_summary(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build a compact non-sensitive DOM summary without any input values."""
    inputs = [
        {
            "id": inp.get("id"),
            "name": inp.get("name"),
            "type": inp.get("type"),
            "class": inp.get("class"),
            "visible": bool(inp.get("visible")),
        }
        for inp in (snapshot.get("inputs") or [])
        if isinstance(inp, dict)
    ]
    buttons = [
        {
            "tag": btn.get("tag"),
            "type": btn.get("type"),
            "text": btn.get("text"),
            "visible": bool(btn.get("visible")),
        }
        for btn in (snapshot.get("buttons") or [])
        if isinstance(btn, dict)
    ]
    return {
        "url": snapshot.get("url"),
        "title": snapshot.get("title"),
        "inputs": inputs[:15],
        "buttons": buttons[:15],
        "error_texts": list(snapshot.get("error_texts") or [])[:5],
        "body_preview": str(snapshot.get("body_text") or "")[:400],
    }


def _capture_page_snapshot(page: Any) -> dict[str, Any]:
    """Evaluate read-only DOM metadata from a Playwright Page (never reads input values)."""
    data = page.evaluate(
        """() => {
            const isVisible = (el) => {
                const style = window.getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
            };
            const inputs = Array.from(document.querySelectorAll('input')).map((el) => ({
                id: el.id || null,
                name: el.getAttribute('name'),
                type: el.getAttribute('type') || 'text',
                class: el.className || null,
                placeholder: el.getAttribute('placeholder'),
                maxlength: el.getAttribute('maxlength'),
                autocomplete: el.getAttribute('autocomplete'),
                inputmode: el.getAttribute('inputmode'),
                visible: isVisible(el),
            }));
            const buttons = Array.from(
                document.querySelectorAll('button, input[type="submit"], a[class*="btn"], a[class*="login"]')
            ).map((el) => ({
                tag: el.tagName.toLowerCase(),
                type: el.getAttribute('type'),
                text: (el.innerText || el.getAttribute('value') || '').trim(),
                class: el.className || null,
                visible: isVisible(el),
            }));
            const iframes = Array.from(document.querySelectorAll('iframe')).map((f) => ({
                src: f.getAttribute('src'),
            }));
            const images = Array.from(document.querySelectorAll('img')).map((img) => ({
                id: img.id || null,
                alt: img.getAttribute('alt'),
                src: img.getAttribute('src'),
                class: img.className || null,
                visible: isVisible(img),
            }));
            const errorNodes = Array.from(
                document.querySelectorAll('[role="alert"], .alert, .error, .msg_error, .txt_error')
            );
            const errorTexts = errorNodes
                .filter(isVisible)
                .map((el) => (el.innerText || '').trim())
                .filter(Boolean);
            const bodyText = document.body ? (document.body.innerText || '') : '';
            return {
                title: document.title || '',
                inputs,
                buttons,
                iframes,
                images,
                error_texts: errorTexts,
                body_text: bodyText.slice(0, 1500),
            };
        }"""
    )
    return {
        "url": page.url,
        **(data if isinstance(data, dict) else {}),
    }


def _find_first_visible(page: Any, selectors: list[str]) -> Any | None:
    """Return the first visible Playwright locator matching any selector in order."""
    for selector in selectors:
        locator = page.locator(selector)
        try:
            count = locator.count()
        except Exception:
            continue
        for idx in range(count):
            item = locator.nth(idx)
            try:
                if item.is_visible():
                    return item
            except Exception:
                continue
    return None


def _fill_login_form(page: Any, username: str, password: str) -> bool:
    """Locate and submit the DaouOffice username/password login form."""
    user_input = _find_first_visible(
        page,
        [
            'form input[type="text"].input_txt',
            'form input[name="username"]',
            "input#username",
            'form input[type="text"]',
            'form input[type="email"]',
        ],
    )
    pass_input = _find_first_visible(
        page,
        [
            'form input[type="password"].input_txt',
            'form input[name="password"]',
            "input#password",
            'form input[type="password"]',
        ],
    )
    if user_input is None or pass_input is None:
        return False

    user_input.fill(username)
    pass_input.fill(password)

    submit_btn = _find_first_visible(
        page,
        [
            'form button[type="submit"]',
            'button:has-text("로그인")',
            "#login_submit",
            'input[type="submit"]',
        ],
    )
    if submit_btn is not None:
        submit_btn.click()
    else:
        pass_input.press("Enter")
    return True


def _fill_and_submit_otp(page: Any, otp_code: str) -> bool:
    """Locate and submit either a single OTP input or 6 split single-character inputs."""
    split_locator = page.locator('input[maxlength="1"]')
    visible_split = []
    try:
        for idx in range(split_locator.count()):
            item = split_locator.nth(idx)
            if item.is_visible():
                visible_split.append(item)
    except Exception:
        visible_split = []

    otp_input: Any | None = None
    if len(visible_split) == 6 and len(otp_code) == 6:
        for box, ch in zip(visible_split, otp_code):
            box.fill(ch)
        last_focused = visible_split[-1]
    else:
        otp_input = _find_first_visible(
            page,
            [
                'input[placeholder*="인증번호"]',
                'input[placeholder*="OTP" i]',
                'input[autocomplete="one-time-code"]',
                'input[name*="otp" i]',
                'input[id*="otp" i]',
                'input[inputmode="numeric"]',
                'input[maxlength="6"]',
                'form input[type="tel"]',
                'form input[type="number"]',
                'form input[type="text"]',
                'input[type="text"]',
            ],
        )
        if otp_input is None:
            return False
        try:
            otp_input.click()
        except Exception:
            pass
        otp_input.fill("")
        otp_input.fill(otp_code)
        last_focused = otp_input

    submit_btn = _find_first_visible(
        page,
        [
            'form button[type="submit"]',
            'button[type="submit"]',
            'button:has-text("확인")',
            'button:has-text("인증")',
            'button:has-text("로그인")',
            'input[type="submit"]',
        ],
    )
    if submit_btn is not None:
        if hasattr(submit_btn, "is_disabled"):
            try:
                if submit_btn.is_disabled() and otp_input is not None and hasattr(otp_input, "type"):
                    otp_input.fill("")
                    otp_input.type(otp_code, delay=30)
                for _ in range(20):
                    if not submit_btn.is_disabled():
                        break
                    page.wait_for_timeout(100)
            except Exception:
                pass
        submit_btn.click()
    else:
        last_focused.press("Enter")
    return True


def _wait_for_session_probe_state(
    page: Any,
    timeout_ms: int = 8000,
    min_settle_ms: int = 1000,
) -> dict[str, Any]:
    """Poll until saved-session navigation settles on /home or redirects to login/OTP."""
    start = time.monotonic()
    deadline = start + (timeout_ms / 1000.0)
    snap = _capture_page_snapshot(page)
    while time.monotonic() < deadline:
        url = str(snap.get("url") or "")
        visible_password = any(
            isinstance(inp, dict)
            and inp.get("visible")
            and str(inp.get("type") or "").lower() == "password"
            for inp in (snap.get("inputs") or [])
        )
        if is_login_or_auth_url(url) or visible_password or has_otp_signals(snap):
            return snap
        elapsed_ms = (time.monotonic() - start) * 1000.0
        if len(str(snap.get("body_text") or "").strip()) >= 10 and elapsed_ms >= min_settle_ms:
            return snap
        page.wait_for_timeout(250)
        snap = _capture_page_snapshot(page)
    return snap


def _wait_for_post_submit_state(
    page: Any,
    previous_url: str,
    timeout_ms: int = 10000,
    expect_otp_exit: bool = False,
    previous_error: str | None = None,
) -> dict[str, Any]:
    """Wait briefly after form submit for navigation, OTP screen, CAPTCHA, or login error."""
    if not expect_otp_exit:
        try:
            page.wait_for_load_state("domcontentloaded", timeout=min(timeout_ms, 3000))
        except Exception:
            pass

    start = time.monotonic()
    deadline = start + (timeout_ms / 1000.0)
    snapshot = _capture_page_snapshot(page)
    while time.monotonic() < deadline:
        current_url = str(snapshot.get("url") or "")
        visible_password = any(
            isinstance(inp, dict)
            and inp.get("visible")
            and str(inp.get("type") or "").lower() == "password"
            for inp in (snapshot.get("inputs") or [])
        )
        if (
            current_url != previous_url
            and not is_login_or_auth_url(current_url)
            and not visible_password
            and not has_otp_signals(snapshot)
        ):
            return snapshot
        if has_captcha_signals(snapshot):
            return snapshot
        if not expect_otp_exit:
            if has_otp_signals(snapshot) or extract_login_error(snapshot):
                return snapshot
        else:
            err = extract_login_error(snapshot)
            if err and (err != previous_error or (time.monotonic() - start) >= 1.5):
                return snapshot
        page.wait_for_timeout(300)
        snapshot = _capture_page_snapshot(page)
    return snapshot


def _default_browser_runner(
    headless: bool,
    storage_state_path: Path | None,
    fn: Callable[[Any, Any], Any],
) -> Any:
    """Run a Playwright Sync API callback safely even if called inside an asyncio loop."""
    from playwright.sync_api import sync_playwright

    def _execute() -> Any:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless)
            try:
                ctx_kwargs: dict[str, Any] = {}
                if storage_state_path is not None and storage_state_path.is_file():
                    ctx_kwargs["storage_state"] = str(storage_state_path)
                context = browser.new_context(**ctx_kwargs)
                try:
                    page = context.new_page()
                    return fn(context, page)
                finally:
                    context.close()
            finally:
                browser.close()

    try:
        asyncio.get_running_loop()
        in_running_loop = True
    except RuntimeError:
        in_running_loop = False

    if in_running_loop:
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_execute).result()
    return _execute()


class DaouOfficeAuthService:
    """Handles DaouOffice session reuse, Vault credential login, and master-routed 2FA."""

    def __init__(
        self,
        cfg: AppConfig | None = None,
        vault: GcpVaultService | None = None,
        telegram: TelegramService | None = None,
        telegram_factory: Callable[[], TelegramService] | None = None,
        channel: Any | None = None,
        channel_factory: Callable[[], Any] | None = None,
        context: RequestContext | None = None,
        browser_runner: Callable[[bool, Path | None, Callable[[Any, Any], Any]], Any] | None = None,
        probe_timeout_ms: int = 8000,
        probe_min_settle_ms: int = 1000,
        post_submit_timeout_ms: int = 15000,
    ) -> None:
        self.cfg = cfg or load_config()
        self.vault = vault or GcpVaultService(self.cfg)
        self.context = context
        self._channel = channel if channel is not None else telegram
        if channel_factory is not None:
            self._channel_factory = channel_factory
        elif telegram_factory is not None:
            self._channel_factory = telegram_factory
        else:
            self._channel_factory = lambda: ChannelRouter(self.cfg).for_system_otp()
        self._browser_runner = browser_runner or _default_browser_runner
        self._probe_timeout_ms = probe_timeout_ms
        self._probe_min_settle_ms = probe_min_settle_ms
        self._post_submit_timeout_ms = post_submit_timeout_ms

    @property
    def state_dir(self) -> Path:
        """Directory storing DaouOffice Playwright state."""
        return self.cfg.app_state_dir("daouoffice")

    @property
    def storage_state_path(self) -> Path:
        """Path to persisted Playwright storage_state.json."""
        return self.state_dir / DEFAULT_STORAGE_STATE_FILENAME

    @property
    def login_url(self) -> str:
        """Configured DaouOffice login URL."""
        return self.cfg.daouoffice_login_url

    @property
    def home_url(self) -> str:
        """Target authenticated home URL on the same origin."""
        return f"{extract_origin(self.login_url)}/home"

    def _get_channel(self) -> Any:
        if self._channel is None:
            self._channel = self._channel_factory()
        return self._channel

    def _get_telegram(self) -> Any:
        return self._get_channel()

    def _is_authenticated_snapshot(self, snapshot: dict[str, Any]) -> bool:
        current_url = str(snapshot.get("url") or "")
        if not current_url:
            return False
        try:
            same_origin = extract_origin(current_url) == extract_origin(self.login_url)
        except ValueError:
            same_origin = False
        if not same_origin:
            return False
        if is_login_or_auth_url(current_url):
            return False
        visible_password = any(
            isinstance(inp, dict)
            and inp.get("visible")
            and str(inp.get("type") or "").lower() == "password"
            for inp in (snapshot.get("inputs") or [])
        )
        if visible_password:
            return False
        if has_otp_signals(snapshot):
            return False
        return True

    def _state_updated_at(self) -> str | None:
        if not self.storage_state_path.is_file():
            return None
        mtime = self.storage_state_path.stat().st_mtime
        return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()

    def _save_storage_state(self, context: Any) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        context.storage_state(path=str(self.storage_state_path))

    def _probe_saved_session(self, headless: bool) -> tuple[bool, str | None]:
        def _run(context: Any, page: Any) -> tuple[bool, str | None]:
            page.goto(self.home_url, wait_until="domcontentloaded", timeout=30000)
            snap = _wait_for_session_probe_state(
                page,
                timeout_ms=self._probe_timeout_ms,
                min_settle_ms=self._probe_min_settle_ms,
            )
            authenticated = self._is_authenticated_snapshot(snap)
            if authenticated and context is not None and hasattr(context, "storage_state"):
                self._save_storage_state(context)
            return authenticated, snap.get("url")

        return self._browser_runner(headless, self.storage_state_path, _run)

    def check_session_status(
        self, check_live: bool = True, headless: bool = True
    ) -> DaouOfficeSessionStatus:
        """Check whether a saved DaouOffice session exists and (optionally) is still valid."""
        state_path_str = str(self.storage_state_path)
        exists = self.storage_state_path.is_file()
        updated_at = self._state_updated_at()

        if not exists:
            return DaouOfficeSessionStatus(
                ok=True,
                authenticated=False,
                state_file_path=state_path_str,
                state_file_exists=False,
                state_updated_at=None,
                checked_live=False,
            )

        if not check_live:
            return DaouOfficeSessionStatus(
                ok=True,
                authenticated=False,
                state_file_path=state_path_str,
                state_file_exists=True,
                state_updated_at=updated_at,
                checked_live=False,
            )

        try:
            authenticated, current_url = self._probe_saved_session(headless=headless)
            return DaouOfficeSessionStatus(
                ok=True,
                authenticated=authenticated,
                state_file_path=state_path_str,
                state_file_exists=True,
                state_updated_at=updated_at,
                current_url=current_url,
                checked_live=True,
            )
        except Exception as exc:
            return DaouOfficeSessionStatus(
                ok=False,
                authenticated=False,
                state_file_path=state_path_str,
                state_file_exists=True,
                state_updated_at=updated_at,
                checked_live=True,
                error=str(exc),
            )

    def login(
        self,
        force_relogin: bool = False,
        otp_timeout_seconds: int = DEFAULT_OTP_TIMEOUT_SECONDS,
        max_otp_attempts: int = DEFAULT_MAX_OTP_ATTEMPTS,
        headless: bool = True,
    ) -> DaouOfficeLoginResult:
        """Ensure an authenticated DaouOffice session, reusing cookies or logging in via Vault + Telegram OTP."""
        if not (1 <= otp_timeout_seconds <= 600):
            raise ValueError("otp_timeout_seconds must be between 1 and 600.")
        if not (1 <= max_otp_attempts <= 5):
            raise ValueError("max_otp_attempts must be between 1 and 5.")
        if force_relogin and self.context is not None and not self.context.is_master:
            raise PermissionDeniedError(
                "강제 재로그인(force_relogin)은 관리자(master)만 수행할 수 있습니다."
            )

        with _LOGIN_LOCK:
            return self._login_locked(
                force_relogin=force_relogin,
                otp_timeout_seconds=otp_timeout_seconds,
                max_otp_attempts=max_otp_attempts,
                headless=headless,
            )

    def _notify_user_waiting_for_master_otp(self) -> None:
        if self.context is None or self.context.is_master or not self.context.reply_target:
            return
        try:
            user_ch = ChannelRouter(self.cfg).for_context(self.context)
            user_ch.send_message(
                "⏳ 다우오피스 시스템 세션이 만료되어 관리자(master) 2차 인증 갱신을 대기하고 있습니다..."
            )
        except (ChannelError, ValueError, RuntimeError) as exc:
            logger.debug("Best-effort user wait notification failed: %s", exc)

    def _login_locked(
        self,
        force_relogin: bool,
        otp_timeout_seconds: int,
        max_otp_attempts: int,
        headless: bool,
    ) -> DaouOfficeLoginResult:
        state_path_str = str(self.storage_state_path)
        if not force_relogin and self.storage_state_path.is_file():
            try:
                reused_ok, current_url = self._probe_saved_session(headless=headless)
                if reused_ok:
                    return DaouOfficeLoginResult(
                        ok=True,
                        authenticated=True,
                        reused_session=True,
                        otp_used=False,
                        otp_attempts=0,
                        state_file_path=state_path_str,
                        status="reused_session",
                        current_url=current_url,
                    )
            except Exception as exc:
                logger.info("Saved session probe failed, falling back to fresh login: %s", exc)

        creds = self.vault.get_daouoffice_credentials()
        masked = mask_identifier(creds.username)

        def _perform_fresh_login(context: Any, page: Any) -> DaouOfficeLoginResult:
            page.goto(self.login_url, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_selector('form input[type="password"]', timeout=10000)
            except Exception:
                pass
            initial_snap = _capture_page_snapshot(page)

            if has_captcha_signals(initial_snap):
                return DaouOfficeLoginResult(
                    ok=False,
                    authenticated=False,
                    reused_session=False,
                    otp_used=False,
                    otp_attempts=0,
                    state_file_path=state_path_str,
                    status="captcha_detected",
                    current_url=initial_snap.get("url"),
                    username_masked=masked,
                    error="로그인 화면에 보안문자(CAPTCHA)가 감지되어 중단했습니다.",
                )

            submitted = _fill_login_form(page, creds.username, creds.password)
            if not submitted:
                return DaouOfficeLoginResult(
                    ok=False,
                    authenticated=False,
                    reused_session=False,
                    otp_used=False,
                    otp_attempts=0,
                    state_file_path=state_path_str,
                    status="unexpected_page",
                    current_url=initial_snap.get("url"),
                    username_masked=masked,
                    error="다우오피스 로그인 입력 필드를 찾지 못했습니다.",
                    debug_dom_summary=_safe_dom_summary(initial_snap),
                )

            post_snap = _wait_for_post_submit_state(
                page,
                str(initial_snap.get("url") or self.login_url),
                timeout_ms=self._post_submit_timeout_ms,
            )

            if has_captcha_signals(post_snap):
                return DaouOfficeLoginResult(
                    ok=False,
                    authenticated=False,
                    reused_session=False,
                    otp_used=False,
                    otp_attempts=0,
                    state_file_path=state_path_str,
                    status="captcha_detected",
                    current_url=post_snap.get("url"),
                    username_masked=masked,
                    error="로그인 제출 후 보안문자(CAPTCHA)가 감지되어 중단했습니다.",
                )

            if self._is_authenticated_snapshot(post_snap):
                self._save_storage_state(context)
                return DaouOfficeLoginResult(
                    ok=True,
                    authenticated=True,
                    reused_session=False,
                    otp_used=False,
                    otp_attempts=0,
                    state_file_path=state_path_str,
                    status="logged_in",
                    current_url=post_snap.get("url"),
                    username_masked=masked,
                )

            if has_otp_signals(post_snap):
                self._notify_user_waiting_for_master_otp()
                otp_channel = self._get_channel()
                requester_prefix = (
                    f"[요청: {self.context.display_name}({self.context.user_id})] "
                    if self.context is not None and not self.context.is_master
                    else ""
                )
                current_snap = post_snap
                for attempt in range(1, max_otp_attempts + 1):
                    prompt = (
                        f"🔐 {requester_prefix}다우오피스 2차 인증(OTP) 6자리 숫자를 입력해 주세요. (취소: /cancel)"
                        if attempt == 1
                        else f"⚠️ {requester_prefix}다우오피스 OTP 인증이 실패했습니다. 6자리 숫자를 다시 입력해 주세요. ({attempt}/{max_otp_attempts}회, 취소: /cancel)"
                    )
                    otp_res = otp_channel.ask_otp(
                        prompt=prompt,
                        timeout_seconds=otp_timeout_seconds,
                        digits=6,
                        delete_user_message=True,
                    )
                    if otp_res.cancelled:
                        return DaouOfficeLoginResult(
                            ok=False,
                            authenticated=False,
                            reused_session=False,
                            otp_used=True,
                            otp_attempts=attempt,
                            state_file_path=state_path_str,
                            status="otp_cancelled",
                            current_url=current_snap.get("url"),
                            username_masked=masked,
                            error="사용자가 OTP 입력을 취소했습니다.",
                        )
                    if otp_res.timed_out:
                        return DaouOfficeLoginResult(
                            ok=False,
                            authenticated=False,
                            reused_session=False,
                            otp_used=True,
                            otp_attempts=attempt,
                            state_file_path=state_path_str,
                            status="otp_timeout",
                            current_url=current_snap.get("url"),
                            username_masked=masked,
                            error=otp_res.error or "OTP 입력 시간이 초과되었습니다.",
                        )
                    if not otp_res.ok or not otp_res.otp_code:
                        return DaouOfficeLoginResult(
                            ok=False,
                            authenticated=False,
                            reused_session=False,
                            otp_used=True,
                            otp_attempts=attempt,
                            state_file_path=state_path_str,
                            status="otp_failed",
                            current_url=current_snap.get("url"),
                            username_masked=masked,
                            error=otp_res.error or "OTP 수신에 실패했습니다.",
                        )

                    otp_submitted = _fill_and_submit_otp(page, otp_res.otp_code)
                    if not otp_submitted:
                        return DaouOfficeLoginResult(
                            ok=False,
                            authenticated=False,
                            reused_session=False,
                            otp_used=True,
                            otp_attempts=attempt,
                            state_file_path=state_path_str,
                            status="unexpected_page",
                            current_url=current_snap.get("url"),
                            username_masked=masked,
                            error="OTP 입력 필드를 찾지 못했습니다.",
                            debug_dom_summary=_safe_dom_summary(current_snap),
                        )

                    current_snap = _wait_for_post_submit_state(
                        page,
                        str(current_snap.get("url") or self.login_url),
                        timeout_ms=self._post_submit_timeout_ms,
                        expect_otp_exit=True,
                        previous_error=extract_login_error(current_snap),
                    )
                    if has_captcha_signals(current_snap):
                        return DaouOfficeLoginResult(
                            ok=False,
                            authenticated=False,
                            reused_session=False,
                            otp_used=True,
                            otp_attempts=attempt,
                            state_file_path=state_path_str,
                            status="captcha_detected",
                            current_url=current_snap.get("url"),
                            username_masked=masked,
                            error="OTP 제출 후 보안문자(CAPTCHA)가 감지되어 중단했습니다.",
                        )
                    if self._is_authenticated_snapshot(current_snap):
                        self._save_storage_state(context)
                        return DaouOfficeLoginResult(
                            ok=True,
                            authenticated=True,
                            reused_session=False,
                            otp_used=True,
                            otp_attempts=attempt,
                            state_file_path=state_path_str,
                            status="logged_in_with_otp",
                            current_url=current_snap.get("url"),
                            username_masked=masked,
                        )

                return DaouOfficeLoginResult(
                    ok=False,
                    authenticated=False,
                    reused_session=False,
                    otp_used=True,
                    otp_attempts=max_otp_attempts,
                    state_file_path=state_path_str,
                    status="otp_failed",
                    current_url=current_snap.get("url"),
                    username_masked=masked,
                    error=f"OTP 인증이 {max_otp_attempts}회 실패했습니다.",
                    debug_dom_summary=_safe_dom_summary(current_snap),
                )

            login_err = extract_login_error(post_snap)
            if login_err:
                return DaouOfficeLoginResult(
                    ok=False,
                    authenticated=False,
                    reused_session=False,
                    otp_used=False,
                    otp_attempts=0,
                    state_file_path=state_path_str,
                    status="invalid_credentials",
                    current_url=post_snap.get("url"),
                    username_masked=masked,
                    error=login_err,
                )

            return DaouOfficeLoginResult(
                ok=False,
                authenticated=False,
                reused_session=False,
                otp_used=False,
                otp_attempts=0,
                state_file_path=state_path_str,
                status="unexpected_page",
                current_url=post_snap.get("url"),
                username_masked=masked,
                error="로그인 후 예상하지 못한 화면이 표시되었습니다.",
                debug_dom_summary=_safe_dom_summary(post_snap),
            )

        return self._browser_runner(headless, None, _perform_fresh_login)
