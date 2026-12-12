"""Unit tests for DaouOffice Playwright auth and session-persistence service."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from src.apps.daouoffice.auth import (
    DaouOfficeAuthService,
    extract_login_error,
    extract_origin,
    has_captcha_signals,
    has_otp_signals,
    is_login_or_auth_url,
)
from src.core.config import AppConfig
from src.core.telegram import OtpResult
from src.core.vault import ServiceCredentials


def _make_cfg(tmp_path: Path) -> AppConfig:
    cred_path = tmp_path / "gcp-sa-key.json"
    cred_path.write_text('{"type": "service_account"}', encoding="utf-8")
    return AppConfig(
        project_dir=tmp_path,
        runtime_dir=tmp_path,
        state_dir=tmp_path / "state",
        gcp_project_id="test-project-123",
        gcp_credentials_path=cred_path,
        telegram_secret_name="telegram-bot-config",
        daouoffice_secret_name="daouoffice-credentials",
        daouoffice_login_url="https://watchtek.daouoffice.com/login",
    )


class _FakeVault:
    def __init__(self, username: str = "real_user", password: str = "SuperSecretPw!123") -> None:
        self.calls = 0
        self._creds = ServiceCredentials(
            service="daouoffice", username=username, password=password
        )

    def get_daouoffice_credentials(self) -> ServiceCredentials:
        self.calls += 1
        return self._creds


class _FakeTelegram:
    def __init__(self, responses: list[OtpResult]) -> None:
        self._responses = list(responses)
        self.prompts: list[dict[str, Any]] = []

    def ask_otp(
        self,
        prompt: str = "",
        timeout_seconds: int = 120,
        digits: int | None = 6,
        delete_user_message: bool = True,
    ) -> OtpResult:
        self.prompts.append(
            {
                "prompt": prompt,
                "timeout_seconds": timeout_seconds,
                "digits": digits,
                "delete_user_message": delete_user_message,
            }
        )
        return self._responses.pop(0)


@dataclass
class _FakeElement:
    selector: str
    visible: bool
    on_fill: Any
    on_click: Any
    on_press: Any
    on_type: Any = None
    disabled: bool = False

    def is_visible(self) -> bool:
        return self.visible

    def is_disabled(self) -> bool:
        return self.disabled

    def fill(self, value: str) -> None:
        self.on_fill(self.selector, value)

    def type(self, value: str, delay: int = 0) -> None:
        if self.on_type is not None:
            self.on_type(self.selector, value)
        else:
            self.on_fill(self.selector, value)

    def click(self) -> None:
        self.on_click(self.selector)

    def press(self, key: str) -> None:
        self.on_press(self.selector, key)


class _FakeLocator:
    def __init__(self, elements: list[_FakeElement]) -> None:
        self._elements = elements

    def count(self) -> int:
        return len(self._elements)

    def nth(self, idx: int) -> _FakeElement:
        return self._elements[idx]


class _FakeContext:
    def __init__(self) -> None:
        self.saved_paths: list[str] = []

    def storage_state(self, path: str) -> None:
        self.saved_paths.append(path)
        Path(path).write_text('{"cookies": [{"name": "GOSSOcookie", "value": "ok"}]}', encoding="utf-8")


class _FakePage:
    """Scriptable Playwright page stub driven by a sequence of DOM snapshots."""

    def __init__(
        self,
        initial_url: str,
        snapshots_by_stage: list[dict[str, Any]],
        auto_advance_on_wait: dict[int, int] | None = None,
    ) -> None:
        self.url = initial_url
        self._stages = list(snapshots_by_stage)
        self._stage_idx = 0
        self._auto_advance_on_wait = dict(auto_advance_on_wait or {})
        self.filled: list[tuple[str, str]] = []
        self.clicked: list[str] = []
        self.pressed: list[tuple[str, str]] = []
        self.visited_urls: list[str] = []

    def _current(self) -> dict[str, Any]:
        snap = self._stages[self._stage_idx]
        self.url = str(snap.get("url") or self.url)
        return snap

    def _advance(self) -> None:
        if self._stage_idx + 1 < len(self._stages):
            self._stage_idx += 1
            self.url = str(self._stages[self._stage_idx].get("url") or self.url)

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000) -> None:
        self.visited_urls.append(url)
        self._current()

    def wait_for_load_state(self, state: str, timeout: int = 5000) -> None:
        return None

    def wait_for_selector(self, selector: str, timeout: int = 10000) -> None:
        return None

    def wait_for_timeout(self, ms: int) -> None:
        if self._stage_idx in self._auto_advance_on_wait:
            remaining = self._auto_advance_on_wait[self._stage_idx] - 1
            if remaining <= 0:
                del self._auto_advance_on_wait[self._stage_idx]
                self._advance()
            else:
                self._auto_advance_on_wait[self._stage_idx] = remaining
        return None

    def evaluate(self, script: str) -> dict[str, Any]:
        snap = self._current()
        return {k: v for k, v in snap.items() if k != "url"}

    def locator(self, selector: str) -> _FakeLocator:
        snap = self._current()
        inputs = snap.get("inputs") or []
        buttons = snap.get("buttons") or []

        def on_fill(sel: str, val: str) -> None:
            self.filled.append((sel, val))
            if val and snap.get("unlock_button_on_input"):
                for btn in buttons:
                    btn["disabled"] = False

        def on_type(sel: str, val: str) -> None:
            self.filled.append((sel, val))
            for btn in buttons:
                btn["disabled"] = False

        def on_input_click(sel: str) -> None:
            self.clicked.append(sel)

        def on_button_click(sel: str) -> None:
            self.clicked.append(sel)
            self._advance()

        def on_press(sel: str, key: str) -> None:
            self.pressed.append((sel, key))
            self._advance()

        if selector == 'input[maxlength="1"]':
            matches = [
                _FakeElement(selector, bool(inp.get("visible")), on_fill, on_input_click, on_press, on_type)
                for inp in inputs
                if str(inp.get("maxlength") or "") == "1"
            ]
            return _FakeLocator(matches)

        if "input" in selector and "submit" not in selector:
            if 'type="password"' in selector:
                matches = [
                    _FakeElement(selector, bool(inp.get("visible")), on_fill, on_input_click, on_press, on_type)
                    for inp in inputs
                    if inp.get("type") == "password"
                ]
                return _FakeLocator(matches)
            if 'placeholder*="인증번호"' in selector:
                matches = [
                    _FakeElement(selector, bool(inp.get("visible")), on_fill, on_input_click, on_press, on_type)
                    for inp in inputs
                    if "인증번호" in str(inp.get("placeholder") or "")
                ]
                return _FakeLocator(matches)
            if 'placeholder*="OTP"' in selector:
                matches = [
                    _FakeElement(selector, bool(inp.get("visible")), on_fill, on_input_click, on_press, on_type)
                    for inp in inputs
                    if "otp" in str(inp.get("placeholder") or "").lower()
                ]
                return _FakeLocator(matches)
            if 'type="text"' in selector or "otp" in selector.lower() or "one-time-code" in selector or "numeric" in selector or 'maxlength="6"' in selector:
                matches = [
                    _FakeElement(selector, bool(inp.get("visible")), on_fill, on_input_click, on_press, on_type)
                    for inp in inputs
                    if inp.get("type") in {"text", "tel", "number", None}
                ]
                return _FakeLocator(matches)
            return _FakeLocator([])

        if "button" in selector or "submit" in selector:
            if ":has-text(" in selector:
                target_text = selector.split(':has-text("', 1)[1].split('")', 1)[0]
                matches = [
                    _FakeElement(
                        selector,
                        bool(btn.get("visible")),
                        on_fill,
                        on_button_click,
                        on_press,
                        disabled=bool(btn.get("disabled", False)),
                    )
                    for btn in buttons
                    if btn.get("visible") and target_text in str(btn.get("text") or "")
                ]
                return _FakeLocator(matches)
            if 'type="submit"' in selector:
                matches = [
                    _FakeElement(
                        selector,
                        bool(btn.get("visible")),
                        on_fill,
                        on_button_click,
                        on_press,
                        disabled=bool(btn.get("disabled", False)),
                    )
                    for btn in buttons
                    if btn.get("visible") and btn.get("type") == "submit"
                ]
                return _FakeLocator(matches)
            matches = [
                _FakeElement(
                    selector,
                    bool(btn.get("visible")),
                    on_fill,
                    on_button_click,
                    on_press,
                    disabled=bool(btn.get("disabled", False)),
                )
                for btn in buttons
                if btn.get("visible")
            ]
            return _FakeLocator(matches)

        return _FakeLocator([])


def _login_snapshot(url: str = "https://watchtek.daouoffice.com/login", error_texts: list[str] | None = None) -> dict[str, Any]:
    return {
        "url": url,
        "title": "WatchTek DaouOffice",
        "inputs": [
            {"id": None, "name": None, "type": "text", "class": "input_txt", "visible": True},
            {"id": None, "name": None, "type": "password", "class": "input_txt password", "visible": True},
        ],
        "buttons": [
            {"tag": "button", "type": "submit", "text": "로그인", "visible": True},
        ],
        "iframes": [],
        "images": [],
        "error_texts": error_texts or [],
        "body_text": "아이디\n비밀번호\n로그인",
    }


def _otp_snapshot(split_boxes: bool = False, error_texts: list[str] | None = None) -> dict[str, Any]:
    if split_boxes:
        inputs = [
            {"id": f"otp_{i}", "name": f"otp_{i}", "type": "text", "maxlength": "1", "visible": True}
            for i in range(6)
        ]
    else:
        inputs = [
            {
                "id": "otpCode",
                "name": "otpCode",
                "type": "text",
                "inputmode": "numeric",
                "maxlength": "6",
                "visible": True,
            }
        ]
    return {
        "url": "https://watchtek.daouoffice.com/login/otp",
        "title": "WatchTek DaouOffice - 2차 인증",
        "inputs": inputs,
        "buttons": [{"tag": "button", "type": "submit", "text": "인증", "visible": True}],
        "iframes": [],
        "images": [],
        "error_texts": error_texts or [],
        "body_text": "2차 인증 OTP 6자리 숫자를 입력해 주세요.",
    }


def _home_snapshot() -> dict[str, Any]:
    return {
        "url": "https://watchtek.daouoffice.com/home",
        "title": "WatchTek DaouOffice",
        "inputs": [],
        "buttons": [],
        "iframes": [],
        "images": [],
        "error_texts": [],
        "body_text": "업무 포탈 홈",
    }


def test_pure_detection_helpers() -> None:
    assert extract_origin("https://watchtek.daouoffice.com/login?next=/app") == "https://watchtek.daouoffice.com"
    assert is_login_or_auth_url("https://watchtek.daouoffice.com/login") is True
    assert is_login_or_auth_url("https://watchtek.daouoffice.com/tfa?nextUrl=%2F") is True
    assert is_login_or_auth_url("https://watchtek.daouoffice.com/login/otp") is True
    assert is_login_or_auth_url("https://watchtek.daouoffice.com/") is True
    assert is_login_or_auth_url("https://watchtek.daouoffice.com/home") is False
    assert is_login_or_auth_url("https://watchtek.daouoffice.com/app/home") is False

    assert has_captcha_signals({"iframes": [{"src": "https://www.google.com/recaptcha/api2"}]}) is True
    assert has_captcha_signals({"body_text": "자동입력 방지 문자를 입력하세요"}) is True
    assert has_captcha_signals(_login_snapshot()) is False

    assert has_otp_signals({"url": "https://watchtek.daouoffice.com/tfa?nextUrl=%2F"}) is True
    assert has_otp_signals(_otp_snapshot(split_boxes=False)) is True
    assert has_otp_signals(_otp_snapshot(split_boxes=True)) is True
    assert has_otp_signals(_login_snapshot()) is False

    assert extract_login_error({"error_texts": ["아이디 또는 비밀번호가 일치하지 않습니다."]}) == "아이디 또는 비밀번호가 일치하지 않습니다."
    assert extract_login_error({"body_text": "로그인\n비밀번호가 올바르지 않습니다."}) == "비밀번호가 올바르지 않습니다."
    assert extract_login_error(_login_snapshot()) is None


def test_reuses_valid_saved_session_without_touching_vault(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    state_dir = cfg.app_state_dir("daouoffice")
    state_dir.mkdir(parents=True, exist_ok=True)
    state_file = state_dir / "storage_state.json"
    state_file.write_text('{"cookies": []}', encoding="utf-8")

    vault = _FakeVault()
    page = _FakePage("https://watchtek.daouoffice.com/home", [_home_snapshot()])

    def runner(headless: bool, state_path: Path | None, fn: Any) -> Any:
        assert state_path == state_file
        return fn(_FakeContext(), page)

    svc = DaouOfficeAuthService(
        cfg,
        vault=vault,
        browser_runner=runner,
        probe_timeout_ms=100,
        probe_min_settle_ms=0,
        post_submit_timeout_ms=100,
    )
    res = svc.login()

    assert res.ok is True
    assert res.authenticated is True
    assert res.reused_session is True
    assert res.status == "reused_session"
    assert res.otp_used is False
    assert vault.calls == 0


def test_fresh_login_without_otp_saves_state_and_redacts_secrets(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    vault = _FakeVault(username="skytelan3", password="UltraSecretPassword!99")
    context = _FakeContext()
    page = _FakePage(
        "https://watchtek.daouoffice.com/login",
        [_login_snapshot(), _home_snapshot()],
    )

    def runner(headless: bool, state_path: Path | None, fn: Any) -> Any:
        return fn(context, page)

    svc = DaouOfficeAuthService(
        cfg,
        vault=vault,
        browser_runner=runner,
        probe_timeout_ms=100,
        probe_min_settle_ms=0,
        post_submit_timeout_ms=100,
    )
    res = svc.login()

    assert res.ok is True
    assert res.authenticated is True
    assert res.reused_session is False
    assert res.otp_used is False
    assert res.status == "logged_in"
    assert res.username_masked == "sk***"
    assert Path(res.state_file_path).is_file()
    assert len(context.saved_paths) == 1
    assert ("form input[type=\"text\"].input_txt", "skytelan3") in page.filled
    assert ("form input[type=\"password\"].input_txt", "UltraSecretPassword!99") in page.filled

    serialized = json.dumps(res.to_dict(), ensure_ascii=False)
    assert "UltraSecretPassword!99" not in serialized
    assert "skytelan3" not in serialized


def test_fresh_login_with_otp_retries_on_rejection_and_succeeds(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    vault = _FakeVault()
    tg = _FakeTelegram(
        [
            OtpResult(ok=True, otp_code="111111", user_message_deleted=True),
            OtpResult(ok=True, otp_code="654321", user_message_deleted=True),
        ]
    )
    context = _FakeContext()
    page = _FakePage(
        "https://watchtek.daouoffice.com/login",
        [
            _login_snapshot(),
            _otp_snapshot(split_boxes=True),
            _otp_snapshot(split_boxes=True, error_texts=["OTP 번호가 일치하지 않습니다."]),
            _home_snapshot(),
        ],
    )

    svc = DaouOfficeAuthService(
        cfg,
        vault=vault,
        telegram=tg,
        browser_runner=lambda _h, _s, fn: fn(context, page),
        probe_timeout_ms=100,
        probe_min_settle_ms=0,
        post_submit_timeout_ms=100,
    )
    res = svc.login()

    assert res.ok is True
    assert res.authenticated is True
    assert res.otp_used is True
    assert res.otp_attempts == 2
    assert res.status == "logged_in_with_otp"
    assert len(tg.prompts) == 2
    assert tg.prompts[0]["delete_user_message"] is True
    assert "다시 입력" in tg.prompts[1]["prompt"]
    assert "654321" not in json.dumps(res.to_dict())
    assert Path(res.state_file_path).is_file()


def test_otp_failure_stops_at_max_attempts_and_handles_cancel_timeout(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    vault = _FakeVault()

    # 3 failed OTP attempts
    tg_fail = _FakeTelegram(
        [
            OtpResult(ok=True, otp_code="111111"),
            OtpResult(ok=True, otp_code="222222"),
            OtpResult(ok=True, otp_code="333333"),
        ]
    )
    page_fail = _FakePage(
        "https://watchtek.daouoffice.com/login",
        [_login_snapshot(), _otp_snapshot(), _otp_snapshot(), _otp_snapshot(), _otp_snapshot()],
    )
    res_fail = DaouOfficeAuthService(
        cfg,
        vault=vault,
        telegram=tg_fail,
        browser_runner=lambda _h, _s, fn: fn(_FakeContext(), page_fail),
        probe_timeout_ms=100,
        probe_min_settle_ms=0,
        post_submit_timeout_ms=100,
    ).login(max_otp_attempts=3)
    assert res_fail.ok is False
    assert res_fail.status == "otp_failed"
    assert res_fail.otp_attempts == 3
    assert res_fail.debug_dom_summary is not None

    # Cancelled
    tg_cancel = _FakeTelegram([OtpResult(ok=False, cancelled=True)])
    page_cancel = _FakePage(
        "https://watchtek.daouoffice.com/login",
        [_login_snapshot(), _otp_snapshot()],
    )
    res_cancel = DaouOfficeAuthService(
        cfg,
        vault=vault,
        telegram=tg_cancel,
        browser_runner=lambda _h, _s, fn: fn(_FakeContext(), page_cancel),
    ).login()
    assert res_cancel.ok is False
    assert res_cancel.status == "otp_cancelled"
    assert res_cancel.otp_attempts == 1

    # Timeout
    tg_timeout = _FakeTelegram([OtpResult(ok=False, timed_out=True, error="시간 초과")])
    page_timeout = _FakePage(
        "https://watchtek.daouoffice.com/login",
        [_login_snapshot(), _otp_snapshot()],
    )
    res_timeout = DaouOfficeAuthService(
        cfg,
        vault=vault,
        telegram=tg_timeout,
        browser_runner=lambda _h, _s, fn: fn(_FakeContext(), page_timeout),
    ).login()
    assert res_timeout.ok is False
    assert res_timeout.status == "otp_timeout"
    assert res_timeout.otp_attempts == 1


def test_captcha_and_invalid_credentials_abort_cleanly(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    vault = _FakeVault(username="baduser", password="WrongPassword!99")

    # CAPTCHA screen
    captcha_snap = _login_snapshot()
    captcha_snap["body_text"] = "보안문자를 입력해 주세요."
    page_captcha = _FakePage("https://watchtek.daouoffice.com/login", [captcha_snap])
    res_captcha = DaouOfficeAuthService(
        cfg,
        vault=vault,
        browser_runner=lambda _h, _s, fn: fn(_FakeContext(), page_captcha),
    ).login()
    assert res_captcha.ok is False
    assert res_captcha.status == "captcha_detected"

    # Invalid credentials message
    page_bad_creds = _FakePage(
        "https://watchtek.daouoffice.com/login",
        [
            _login_snapshot(),
            _login_snapshot(error_texts=["아이디 또는 비밀번호가 일치하지 않습니다."]),
        ],
    )
    res_bad_creds = DaouOfficeAuthService(
        cfg,
        vault=vault,
        browser_runner=lambda _h, _s, fn: fn(_FakeContext(), page_bad_creds),
    ).login()
    assert res_bad_creds.ok is False
    assert res_bad_creds.status == "invalid_credentials"
    assert "일치하지 않습니다" in (res_bad_creds.error or "")
    assert "WrongPassword!99" not in json.dumps(res_bad_creds.to_dict())


def test_check_session_status_modes(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    svc_missing = DaouOfficeAuthService(cfg)
    status_missing = svc_missing.check_session_status(check_live=True)
    assert status_missing.ok is True
    assert status_missing.state_file_exists is False
    assert status_missing.authenticated is False
    assert status_missing.checked_live is False

    state_file = svc_missing.storage_state_path
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text('{"cookies": []}', encoding="utf-8")

    status_offline = svc_missing.check_session_status(check_live=False)
    assert status_offline.ok is True
    assert status_offline.state_file_exists is True
    assert status_offline.authenticated is False
    assert status_offline.checked_live is False

    page_valid = _FakePage("https://watchtek.daouoffice.com/home", [_home_snapshot()])
    status_live_ok = DaouOfficeAuthService(
        cfg,
        browser_runner=lambda _h, _s, fn: fn(_FakeContext(), page_valid),
        probe_timeout_ms=100,
        probe_min_settle_ms=0,
    ).check_session_status(check_live=True)
    assert status_live_ok.ok is True
    assert status_live_ok.authenticated is True
    assert status_live_ok.checked_live is True

    page_expired = _FakePage("https://watchtek.daouoffice.com/login", [_login_snapshot()])
    status_live_expired = DaouOfficeAuthService(
        cfg,
        browser_runner=lambda _h, _s, fn: fn(_FakeContext(), page_expired),
        probe_timeout_ms=100,
        probe_min_settle_ms=0,
    ).check_session_status(check_live=True)
    assert status_live_expired.ok is True
    assert status_live_expired.authenticated is False
    assert status_live_expired.checked_live is True


def test_otp_submit_waits_for_async_redirect_and_succeeds_in_one_attempt(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    vault = _FakeVault()
    tg = _FakeTelegram([OtpResult(ok=True, otp_code="123456", user_message_deleted=True)])
    context = _FakeContext()
    page = _FakePage(
        "https://watchtek.daouoffice.com/login",
        [
            _login_snapshot(),
            _otp_snapshot(split_boxes=False),
            _otp_snapshot(split_boxes=False),
            _home_snapshot(),
        ],
        auto_advance_on_wait={2: 2},
    )

    res = DaouOfficeAuthService(
        cfg,
        vault=vault,
        telegram=tg,
        browser_runner=lambda _h, _s, fn: fn(context, page),
        probe_timeout_ms=100,
        probe_min_settle_ms=0,
        post_submit_timeout_ms=2000,
    ).login()

    assert res.ok is True
    assert res.status == "logged_in_with_otp"
    assert res.otp_attempts == 1
    assert len(tg.prompts) == 1
    assert res.current_url == "https://watchtek.daouoffice.com/home"


def test_watchtek_tfa_route_and_placeholder_input_succeeds_first_try(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    vault = _FakeVault()
    tg = _FakeTelegram([OtpResult(ok=True, otp_code="654321", user_message_deleted=True)])
    context = _FakeContext()

    watchtek_tfa_snap = {
        "url": "https://watchtek.daouoffice.com/tfa?nextUrl=%2F",
        "title": "",
        "unlock_button_on_input": True,
        "inputs": [
            {
                "id": None,
                "name": None,
                "type": "text",
                "class": "wI-Dia_Input",
                "placeholder": "2차 인증번호를 입력해 주세요.",
                "visible": True,
            }
        ],
        "buttons": [
            {"tag": "button", "type": "button", "text": "", "class": "ZTeada_close", "visible": True, "disabled": False},
            {"tag": "button", "type": "button", "text": "로그인", "class": "wzKvsq_Button", "visible": True, "disabled": True},
        ],
        "iframes": [],
        "images": [],
        "error_texts": [],
        "body_text": "2차 인증 기기로 등록된 모바일 앱을 열어 OTP 인증 번호를 확인 후 정확하게 입력해주세요.",
    }
    page = _FakePage(
        "https://watchtek.daouoffice.com/login",
        [_login_snapshot(), watchtek_tfa_snap, _home_snapshot()],
    )

    res = DaouOfficeAuthService(
        cfg,
        vault=vault,
        telegram=tg,
        browser_runner=lambda _h, _s, fn: fn(context, page),
        probe_timeout_ms=100,
        probe_min_settle_ms=0,
        post_submit_timeout_ms=500,
    ).login()

    assert res.ok is True
    assert res.status == "logged_in_with_otp"
    assert res.otp_attempts == 1
    assert ('input[placeholder*="인증번호"]', "654321") in page.filled
    assert 'button:has-text("로그인")' in page.clicked
    assert res.current_url == "https://watchtek.daouoffice.com/home"
