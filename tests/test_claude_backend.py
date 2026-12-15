"""Tests for the optional Claude Code CLI backend and backend selection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.core.backends import create_backend, resolve_backend_name
from src.core.claude_backend import (
    ClaudeCliBackend,
    agy_rule_to_claude_tools,
    normalize_claude_usage,
    parse_claude_stream_line,
)
from src.core.config import AppConfig
from src.core.gateway import AgyCliBackend, AutomationGateway
from src.core.identity import ROLE_MASTER, ROLE_USER, RequestContext, UserProfile, UserRegistry
from src.core.profiles import AgentProfile, AgentProfileRegistry


def _make_cfg(tmp_path: Path, **overrides: object) -> AppConfig:
    tmp_path.mkdir(parents=True, exist_ok=True)
    cred_path = tmp_path / "gcp-sa-key.json"
    if not cred_path.exists():
        cred_path.write_text('{"type": "service_account"}', encoding="utf-8")
    return AppConfig(
        project_dir=tmp_path,
        runtime_dir=tmp_path,
        state_dir=tmp_path / "state",
        gcp_project_id="test-project",
        gcp_credentials_path=cred_path,
        telegram_secret_name="telegram-bot-config",
        daouoffice_secret_name="daouoffice-credentials",
        daouoffice_login_url="https://watchtek.daouoffice.com/login",
        **overrides,  # type: ignore[arg-type]
    )


def _ctx(role: str) -> RequestContext:
    uid = "jeon" if role == ROLE_MASTER else "kim"
    return RequestContext(user_id=uid, role=role, channel="slack", display_name=uid)


def test_agy_rule_translation() -> None:
    assert agy_rule_to_claude_tools("mcp(my-automation/*)") == ["mcp__my-automation"]
    assert agy_rule_to_claude_tools("mcp(my-automation/user_whoami)") == [
        "mcp__my-automation__user_whoami"
    ]
    assert agy_rule_to_claude_tools("read_file(*)") == ["Read", "Glob", "Grep"]
    assert "Bash" in agy_rule_to_claude_tools("command(*)")
    assert agy_rule_to_claude_tools("unknown_rule(*)") == []
    assert agy_rule_to_claude_tools("") == []


def test_parse_claude_stream_events_and_usage() -> None:
    assert parse_claude_stream_line("") is None
    assert parse_claude_stream_line("not json") is None

    init = parse_claude_stream_line(
        json.dumps({"type": "system", "subtype": "init", "session_id": "s-1", "model": "claude-haiku-5-5"})
    )
    assert init == {
        "event_type": "system",
        "session_id": "s-1",
        "subtype": "init",
        "model": "claude-haiku-5-5",
    }

    assistant = parse_claude_stream_line(
        json.dumps(
            {
                "type": "assistant",
                "session_id": "s-1",
                "message": {
                    "model": "claude-haiku-5-5",
                    "content": [
                        {"type": "text", "text": "확인 중"},
                        {"type": "tool_use", "name": "mcp__my-automation__user_whoami", "input": {}},
                    ],
                },
            }
        )
    )
    assert assistant is not None
    assert assistant["texts"] == ["확인 중"]
    assert assistant["tool_names"] == ["mcp__my-automation__user_whoami"]

    result = parse_claude_stream_line(
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "master",
                "num_turns": 3,
                "duration_ms": 2664,
                "session_id": "s-1",
                "usage": {
                    "input_tokens": 6,
                    "cache_creation_input_tokens": 416,
                    "cache_read_input_tokens": 71044,
                    "output_tokens": 141,
                    "output_tokens_details": {"thinking_tokens": 35},
                },
            }
        )
    )
    assert result is not None
    assert result["response"] == "master"
    assert result["num_turns"] == 3
    assert result["duration_seconds"] == pytest.approx(2.664)
    assert normalize_claude_usage(result["usage"]) == {
        "input_tokens": 422,
        "output_tokens": 141,
        "thinking_tokens": 35,
        "cache_read_tokens": 71044,
        "total_tokens": 563,
    }
    assert normalize_claude_usage(None) is None
    assert normalize_claude_usage({"service_tier": "standard"}) is None


def test_claude_build_command_master_vs_user_permissions(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    backend = ClaudeCliBackend(tmp_path, claude_executable="claude", cfg=cfg)
    profile = AgentProfile(
        name="worklog",
        display_name="업무이력",
        model="gemini-4-hydrogen-low",
        claude_model="haiku",
        claude_effort="LOW",
        instructions_files=(),
    )
    assert profile.claude_effort == "low"

    master_cmd, master_stdin = backend.build_command("등록해줘", context=_ctx(ROLE_MASTER), profile=profile)
    assert master_cmd[:2] == ["claude", "-p"]
    assert master_cmd[master_cmd.index("--permission-mode") + 1] == "acceptEdits"
    assert master_cmd[master_cmd.index("--model") + 1] == "haiku"
    assert master_cmd[master_cmd.index("--effort") + 1] == "low"
    assert master_cmd[master_cmd.index("--allowedTools") + 1] == "mcp__my-automation"
    assert "--disallowedTools" not in master_cmd
    assert "--strict-mcp-config" in master_cmd
    assert "--resume" not in master_cmd
    # The user prompt goes through stdin unchanged; role/profile rules live in the system prompt.
    assert master_stdin == "등록해줘"
    assert "등록해줘" not in " ".join(master_cmd)
    # No built-in tools; only the system prompt file passed in is used.
    assert master_cmd[master_cmd.index("--tools") + 1] == ""
    assert "--system-prompt-file" not in master_cmd
    sp_cmd, _ = backend.build_command(
        "x", context=_ctx(ROLE_MASTER), profile=profile, system_prompt_file=tmp_path / "sp.md"
    )
    assert sp_cmd[sp_cmd.index("--system-prompt-file") + 1] == str(tmp_path / "sp.md")

    mcp_cfg = json.loads(Path(master_cmd[master_cmd.index("--mcp-config") + 1]).read_text(encoding="utf-8"))
    server = mcp_cfg["mcpServers"]["my-automation"]
    assert server["args"] == [str(tmp_path / "src" / "mcp_server.py")]

    user_cmd, _ = backend.build_command(
        "읽어줘", conversation_id="sess-9", context=_ctx(ROLE_USER), profile=profile
    )
    assert user_cmd[user_cmd.index("--permission-mode") + 1] == "dontAsk"
    denied = user_cmd[user_cmd.index("--disallowedTools") + 1].split(",")
    for tool in ("Read", "Write", "Edit", "Bash", "WebFetch"):
        assert tool in denied
    assert user_cmd[user_cmd.index("--resume") + 1] == "sess-9"

    # CLI-wide --model overrides the profile's claude_model; agy models are never passed to claude.
    override = ClaudeCliBackend(tmp_path, claude_executable="claude", model="sonnet", cfg=cfg)
    assert override.resolve_model(profile) == "sonnet"
    assert ClaudeCliBackend(tmp_path, claude_executable="claude", cfg=cfg).resolve_model(
        AgentProfile(name="x", display_name="x", model="gemini-4-carbon-low")
    ) is None

    with pytest.raises(ValueError):
        ClaudeCliBackend(tmp_path, master_permission_mode="yolo")


def test_claude_child_env_strips_api_keys_and_nested_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("CLAUDECODE", "1")
    cfg = _make_cfg(tmp_path)
    env = ClaudeCliBackend(tmp_path, cfg=cfg)._child_env(_ctx(ROLE_USER))
    assert "ANTHROPIC_API_KEY" not in env
    assert "CLAUDECODE" not in env
    assert env["MY_AUTOMATION_USER_ID"] == "kim"

    env_keep = ClaudeCliBackend(tmp_path, cfg=cfg, use_api_key=True)._child_env(None)
    assert env_keep["ANTHROPIC_API_KEY"] == "sk-test"


def test_backend_selection_defaults_to_agy(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    assert resolve_backend_name(cfg) == "agy"
    assert isinstance(create_backend(cfg), AgyCliBackend)
    assert isinstance(create_backend(cfg, "claude"), ClaudeCliBackend)

    claude_cfg = _make_cfg(tmp_path, agent_backend="claude", claude_master_permission_mode="plan")
    backend = create_backend(claude_cfg)
    assert isinstance(backend, ClaudeCliBackend)
    assert backend.master_permission_mode == "plan"
    # Explicit CLI flag wins over config.
    assert isinstance(create_backend(claude_cfg, "agy"), AgyCliBackend)

    with pytest.raises(ValueError):
        resolve_backend_name(cfg, "gpt")


def test_gateway_sessions_are_namespaced_per_backend(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="jeon",
            display_name="전하늘",
            role=ROLE_MASTER,
            channels={"slack": "U1"},
            default_channel="slack",
        )
    )
    profile = AgentProfile(name="worklog", display_name="업무", model="gemini-x", claude_model="haiku")

    agy_gw = AutomationGateway(
        cfg=cfg, adapters={}, backend=AgyCliBackend(tmp_path, agy_executable="agy", cfg=cfg), registry=reg
    )
    claude_gw = AutomationGateway(
        cfg=cfg, adapters={}, backend=ClaudeCliBackend(tmp_path, claude_executable="claude", cfg=cfg), registry=reg
    )

    agy_gw.save_conversation_id("jeon", "slack", "agy-conv", profile_name="worklog")
    claude_gw.save_conversation_id("jeon", "slack", "claude-sess", profile_name="worklog")
    assert agy_gw.get_conversation_id("jeon", "slack", profile_name="worklog") == "agy-conv"
    assert claude_gw.get_conversation_id("jeon", "slack", profile_name="worklog") == "claude-sess"
    # Existing agy session file name is unchanged (backward compatible).
    assert (cfg.user_state_dir("jeon", "gateway") / "session_slack_worklog.json").is_file()

    assert agy_gw.model_for_profile(profile) == "gemini-x"
    assert claude_gw.model_for_profile(profile) == "haiku"

    claude_gw.clear_all_conversations("jeon", "slack")
    assert claude_gw.get_conversation_id("jeon", "slack", profile_name="worklog") is None


def test_repo_profiles_define_claude_models(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    cfg = _make_cfg(tmp_path)
    reg = AgentProfileRegistry.from_config(
        AppConfig(
            project_dir=repo_root,
            runtime_dir=tmp_path / "no-override",
            state_dir=cfg.state_dir,
            gcp_project_id="x",
            gcp_credentials_path=cfg.gcp_credentials_path,
            telegram_secret_name="t",
            daouoffice_secret_name="d",
            daouoffice_login_url="https://example.invalid",
        )
    )
    models = {p.name: p.claude_model for p in reg.list_profiles()}
    assert models["worklog"] == "haiku"
    assert models["daily"] == "haiku"
    assert models["report"] == "sonnet"
    assert models["default"] == "sonnet"


_GUIDE_MD = """# 업무 이력 지침

소개 문단.

## 1. 공통 규칙

- 기본값은 사내근무

## 2. Keyword 규칙

- Keyword 필수

```
## 코드블록 안 제목은 무시
```

## 3. 카테고리 매핑

### 3-1. 유관 부서 협업 검증

- 요청부서 필수

### 3-2. 통합 검증 업무

- 통합 규칙
"""


def _guideline_setup(tmp_path: Path) -> tuple[AppConfig, AgentProfile]:
    cfg = _make_cfg(tmp_path)
    (tmp_path / "profiles").mkdir(exist_ok=True)
    (tmp_path / "profiles" / "worklog_guidelines.md").write_text(_GUIDE_MD, encoding="utf-8")
    (tmp_path / "state" / "daouoffice").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "daouoffice" / "worklog_playbook.md").write_text(
        "# 플레이북\n\n## 1. 자주 쓰는 표현\n\n- 예시\n", encoding="utf-8"
    )
    profile = AgentProfile(
        name="worklog",
        display_name="업무이력",
        extra_instructions="업무 이력 전용 모드입니다.",
        instructions_files=(
            "profiles/worklog_guidelines.md",
            "local:state/daouoffice/worklog_playbook.md",
            "local:../escape.md",
            "profiles/missing.md",
        ),
    )
    return cfg, profile


def test_guideline_sections_index_and_lookup(tmp_path: Path) -> None:
    from src.core.guidelines import build_index, profile_documents, read_guideline

    cfg, profile = _guideline_setup(tmp_path)
    docs = profile_documents(profile, cfg=cfg)
    assert [d.key for d in docs] == ["worklog_guidelines", "worklog_playbook"]
    index = build_index(docs)
    assert "`worklog_guidelines`: 업무 이력 지침" in index
    assert "    - 3-1. 유관 부서 협업 검증" in index
    assert "코드블록" not in index

    listing = read_guideline(cfg, profiles=[profile])
    assert listing["ok"] is True
    assert {d["document"] for d in listing["documents"]} == {"worklog_guidelines", "worklog_playbook"}

    whole = read_guideline(cfg, "worklog_guidelines", profiles=[profile])
    assert "통합 규칙" in whole["content"]

    parent = read_guideline(cfg, "worklog", "3", profiles=[profile])
    assert parent["ok"] is True
    assert "요청부서 필수" in parent["content"] and "통합 규칙" in parent["content"]
    assert "Keyword 필수" not in parent["content"]

    multi = read_guideline(cfg, "worklog_guidelines.md", "1, 3-2", profiles=[profile])
    assert multi["sections"] == ["1. 공통 규칙", "3-2. 통합 검증 업무"]
    assert "사내근무" in multi["content"] and "통합 규칙" in multi["content"]
    assert "요청부서 필수" not in multi["content"]

    by_title = read_guideline(cfg, "worklog_guidelines", "keyword", profiles=[profile])
    assert by_title["sections"] == ["2. Keyword 규칙"]
    # Fenced pseudo-heading stays inside section 2's content, not a new section.
    assert "코드블록 안 제목은 무시" in by_title["content"]

    assert read_guideline(cfg, "worklog_guidelines", "99", profiles=[profile])["ok"] is False
    # Only profile-referenced files are reachable; no arbitrary paths.
    assert read_guideline(cfg, "../../etc/passwd", profiles=[profile])["ok"] is False
    assert read_guideline(cfg, "escape", profiles=[profile])["ok"] is False


def test_claude_system_prompt_lists_guideline_index_not_full_text(tmp_path: Path) -> None:
    from src.core.gateway import _build_system_preface

    cfg, profile = _guideline_setup(tmp_path)
    backend = ClaudeCliBackend(tmp_path, claude_executable="claude", cfg=cfg)
    system_prompt = backend.build_system_prompt(_ctx(ROLE_USER), profile)
    assert "DX파트 업무 자동화 봇" in system_prompt
    assert "role=user" in system_prompt
    assert "업무 이력 전용 모드입니다." in system_prompt
    assert "get_work_guidelines" in system_prompt
    assert "3-1. 유관 부서 협업 검증" in system_prompt
    assert "요청부서 필수" not in system_prompt  # section body not inlined

    # agy keeps the previous behaviour: full guideline text inlined into the prompt preface.
    agy_preface = _build_system_preface(_ctx(ROLE_USER), profile=profile, cfg=cfg)
    assert "요청부서 필수" in agy_preface
    assert agy_preface.endswith("사용자 요청:\n")
    assert "get_work_guidelines" not in agy_preface


def test_gateway_rolls_over_conversation_after_max_turns(tmp_path: Path) -> None:
    from tests.test_multiuser_and_gateway import _MemoryAdapter

    from src.core.gateway import BridgeTaskResult

    cfg = _make_cfg(tmp_path)
    reg = UserRegistry(cfg.users_registry_path)
    reg.upsert_user(
        UserProfile(
            user_id="jeon",
            display_name="전하늘",
            role=ROLE_MASTER,
            channels={"telegram": "100"},
            default_channel="telegram",
        )
    )

    class _SessionBackend:
        def __init__(self) -> None:
            self.calls: list[str | None] = []
            self.counter = 0

        def run_task(self, prompt: str, conversation_id: str | None = None, **_: object) -> BridgeTaskResult:
            self.calls.append(conversation_id)
            if conversation_id is None:
                self.counter += 1
                conversation_id = f"conv-{self.counter}"
            return BridgeTaskResult(ok=True, response="ok", conversation_id=conversation_id)

    adapter = _MemoryAdapter()
    backend = _SessionBackend()
    gw = AutomationGateway(
        cfg=cfg,
        adapters={"telegram": adapter},
        backend=backend,
        registry=reg,
        progress_interval_seconds=0.0,
        max_conversation_turns=2,
    )
    ctx = RequestContext.from_profile(reg.get_user("jeon"), channel="telegram", reply_target="100")
    state = gw._get_or_create_worker_state("jeon")
    for i in range(5):
        gw._execute_task(state, ctx, f"요청 {i}")

    # turns: new(1) -> resume(2) -> limit reached, new(1) -> resume(2) -> new(1)
    assert backend.calls == [None, "conv-1", None, "conv-2", None]
    assert gw.get_conversation_state("jeon", "telegram") == ("conv-3", 1)
    rollover_edits = [t for _, _, t in adapter.edited if "새 대화로 시작했습니다" in t]
    assert any(t.startswith("✅ 처리 완료") for t in rollover_edits)

    # 0 disables the limit.
    unlimited = AutomationGateway(
        cfg=cfg,
        adapters={"telegram": adapter},
        backend=backend,
        registry=reg,
        progress_interval_seconds=0.0,
        max_conversation_turns=0,
    )
    backend.calls.clear()
    for i in range(3):
        unlimited._execute_task(state, ctx, f"요청 {i}")
    assert backend.calls == ["conv-3", "conv-3", "conv-3"]
    assert unlimited.get_conversation_state("jeon", "telegram") == ("conv-3", 4)

    # Legacy session files without a turn count are read as 0 turns.
    gw.save_conversation_id("jeon", "telegram", "legacy")
    path = gw._session_path("jeon", "telegram")
    path.write_text(json.dumps({"conversation_id": "legacy"}), encoding="utf-8")
    assert gw.get_conversation_state("jeon", "telegram") == ("legacy", 0)
    gw.clear_all_conversations("jeon", "telegram")
    assert gw.get_conversation_state("jeon", "telegram") == (None, 0)
