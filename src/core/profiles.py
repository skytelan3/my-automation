"""Pre-defined agent profile registry for model/effort/instruction routing."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import Any

from src.core.config import AppConfig

PROFILE_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def resolve_instruction_path(
    entry: str,
    project_dir: Path | None,
    runtime_dir: Path | None,
) -> Path | None:
    """Map an instructions_files entry to a path; `local:` entries live under the runtime dir.

    Rejects empty entries and any `..` traversal. Does not check existence.
    """
    cleaned = (entry or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("local:"):
        rel = cleaned[len("local:") :].strip().replace("\\", "/").lstrip("/")
        base = runtime_dir
    else:
        rel = cleaned.replace("\\", "/").lstrip("/")
        base = project_dir
    if base is None or not rel or ".." in rel.split("/"):
        return None
    return base / rel


def validate_profile_name(name: str) -> str:
    """Validate an agent profile identifier."""
    cleaned = (name or "").strip().lower()
    if not PROFILE_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            f"프로필 이름은 1~64자의 영문, 숫자, '_', '-'만 허용됩니다: {name!r}"
        )
    return cleaned


@dataclass(frozen=True)
class AgentProfile:
    """Declarative execution profile specifying model, effort, agent, permissions, and routing."""

    name: str
    display_name: str
    description: str = ""
    model: str | None = None
    effort: str | None = None
    agent: str | None = None
    priority: int = 0
    claude_model: str | None = None
    claude_effort: str | None = None
    allowed_permissions: tuple[str, ...] = ("mcp(my-automation/*)",)
    denied_permissions: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    auto_match_keywords: tuple[str, ...] = ()
    extra_instructions: str = ""
    instructions_files: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        norm_name = validate_profile_name(self.name)
        object.__setattr__(self, "name", norm_name)
        object.__setattr__(
            self, "display_name", (self.display_name or norm_name).strip() or norm_name
        )
        object.__setattr__(self, "description", (self.description or "").strip())
        object.__setattr__(
            self,
            "model",
            str(self.model).strip() if self.model is not None and str(self.model).strip() else None,
        )
        object.__setattr__(
            self,
            "effort",
            str(self.effort).strip().lower()
            if self.effort is not None and str(self.effort).strip()
            else None,
        )
        object.__setattr__(
            self,
            "agent",
            str(self.agent).strip() if self.agent is not None and str(self.agent).strip() else None,
        )
        object.__setattr__(self, "priority", int(self.priority))
        for attr, lower in (("claude_model", False), ("claude_effort", True)):
            val = getattr(self, attr)
            cleaned_val = str(val).strip() if val is not None and str(val).strip() else None
            if cleaned_val is not None and lower:
                cleaned_val = cleaned_val.lower()
            object.__setattr__(self, attr, cleaned_val)
        object.__setattr__(
            self,
            "allowed_permissions",
            tuple(str(p).strip() for p in (self.allowed_permissions or ()) if str(p).strip()),
        )
        object.__setattr__(
            self,
            "denied_permissions",
            tuple(str(p).strip() for p in (self.denied_permissions or ()) if str(p).strip()),
        )
        object.__setattr__(
            self,
            "aliases",
            tuple(
                dict.fromkeys(
                    str(a).strip().lower()
                    for a in (self.aliases or ())
                    if str(a).strip()
                )
            ),
        )
        object.__setattr__(
            self,
            "auto_match_keywords",
            tuple(
                str(kw).strip()
                for kw in (self.auto_match_keywords or ())
                if str(kw).strip()
            ),
        )
        object.__setattr__(self, "extra_instructions", (self.extra_instructions or "").strip())
        object.__setattr__(
            self,
            "instructions_files",
            tuple(str(f).strip() for f in (self.instructions_files or ()) if str(f).strip()),
        )

    def guideline_paths(
        self,
        cfg: AppConfig | None = None,
        project_dir: Path | None = None,
    ) -> list[Path]:
        """Resolve configured instructions_files to existing files (repo-relative or `local:`)."""
        resolved_proj = cfg.project_dir if cfg is not None else project_dir
        resolved_rt = cfg.runtime_dir if cfg is not None else None
        paths: list[Path] = []
        for entry in self.instructions_files:
            target_path = resolve_instruction_path(entry, resolved_proj, resolved_rt)
            if target_path is not None and target_path.is_file():
                paths.append(target_path)
        return paths

    def load_instructions(
        self,
        cfg: AppConfig | None = None,
        project_dir: Path | None = None,
        include_files: bool = True,
    ) -> str:
        """Load inline extra_instructions plus (optionally) the configured guideline files."""
        parts: list[str] = []
        if self.extra_instructions:
            parts.append(self.extra_instructions)
        if not include_files:
            return "\n\n".join(parts)

        for target_path in self.guideline_paths(cfg=cfg, project_dir=project_dir):
            if target_path.is_file():
                try:
                    content = target_path.read_text(encoding="utf-8").strip()
                except OSError:
                    continue
                if content:
                    parts.append(content)
        return "\n\n".join(parts)

    def to_dict(self) -> dict[str, Any]:
        """Serialize profile to JSON-compatible dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> AgentProfile:
        """Parse an AgentProfile from a raw JSON mapping."""
        if not isinstance(data, dict):
            raise ValueError(f"프로필 '{name}' 정의는 JSON 객체여야 합니다.")
        raw_perms = data.get("allowed_permissions")
        perms = (
            tuple(raw_perms)
            if raw_perms is not None
            else ("mcp(my-automation/*)",)
        )
        return cls(
            name=name,
            display_name=str(data.get("display_name") or name),
            description=str(data.get("description") or ""),
            model=data.get("model"),
            effort=data.get("effort"),
            agent=data.get("agent"),
            priority=int(data.get("priority", 0)),
            claude_model=data.get("claude_model"),
            claude_effort=data.get("claude_effort"),
            allowed_permissions=perms,
            denied_permissions=tuple(data.get("denied_permissions") or ()),
            aliases=tuple(data.get("aliases") or ()),
            auto_match_keywords=tuple(data.get("auto_match_keywords") or ()),
            extra_instructions=str(data.get("extra_instructions") or ""),
            instructions_files=tuple(data.get("instructions_files") or ()),
        )


def _builtin_fallback_profile() -> AgentProfile:
    return AgentProfile(
        name="default",
        display_name="기본 에이전트",
        description="기본 실행 프로필",
        model=None,
        priority=0,
        allowed_permissions=("mcp(my-automation/*)",),
        aliases=("default", "기본"),
    )


def _load_profiles_file(path: Path) -> dict[str, AgentProfile]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"에이전트 프로필 파일({path})을 읽을 수 없습니다: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"에이전트 프로필 파일({path}) 최상위는 JSON 객체여야 합니다.")
    node = raw.get("profiles", raw)
    if not isinstance(node, dict):
        raise ValueError(f"에이전트 프로필 파일({path})의 'profiles'는 객체여야 합니다.")
    loaded: dict[str, AgentProfile] = {}
    for key, val in node.items():
        profile = AgentProfile.from_dict(str(key), val)
        loaded[profile.name] = profile
    return loaded


class AgentProfileRegistry:
    """Loads pre-defined agent profiles and resolves prompts to the matching profile."""

    def __init__(self, profiles: dict[str, AgentProfile] | None = None) -> None:
        merged = dict(profiles or {})
        if not merged:
            merged["default"] = _builtin_fallback_profile()
        self._profiles: dict[str, AgentProfile] = merged

    @classmethod
    def from_config(cls, cfg: AppConfig) -> AgentProfileRegistry:
        """Load repo agent_profiles.json and overlay optional local override file."""
        profiles: dict[str, AgentProfile] = {}
        profiles.update(_load_profiles_file(cfg.default_profiles_path))
        profiles.update(_load_profiles_file(cfg.override_profiles_path))
        return cls(profiles)

    def list_profiles(self) -> list[AgentProfile]:
        """Return all profiles ordered by descending priority, then name."""
        return sorted(
            self._profiles.values(),
            key=lambda p: (-p.priority, p.name),
        )

    def get_profile(self, name_or_alias: str) -> AgentProfile | None:
        """Look up a profile by canonical name or any configured alias."""
        key = (name_or_alias or "").strip().lower()
        if not key:
            return None
        if key in self._profiles:
            return self._profiles[key]
        for profile in self.list_profiles():
            if key in profile.aliases:
                return profile
        return None

    def default_profile(self) -> AgentProfile:
        """Return 'default' profile or the lowest-priority profile."""
        if "default" in self._profiles:
            return self._profiles["default"]
        ordered = self.list_profiles()
        return ordered[-1] if ordered else _builtin_fallback_profile()

    def resolve_for_prompt(
        self,
        text: str,
        pinned_profile: str | None = None,
    ) -> tuple[AgentProfile, str, str]:
        """Resolve (profile, cleaned_prompt, reason) for a user prompt."""
        stripped = (text or "").strip()

        # 1. Explicit one-shot prefix (!worklog <prompt>, !업무 <prompt>, !pro <prompt>)
        if stripped.startswith(("!", "/")):
            parts = stripped.split(None, 1)
            if len(parts) == 2 and parts[1].strip():
                token = parts[0][1:].strip().lower()
                matched = self.get_profile(token)
                if matched is not None:
                    return matched, parts[1].strip(), "explicit"

        # 2. Sticky pinned profile for this user
        if pinned_profile and pinned_profile.strip().lower() != "auto":
            pinned = self.get_profile(pinned_profile)
            if pinned is not None:
                return pinned, stripped, "pinned"

        # 3. Automatic keyword match ordered by descending priority
        lowered = stripped.lower()
        for profile in self.list_profiles():
            for kw in profile.auto_match_keywords:
                if kw.lower() in lowered:
                    return profile, stripped, "auto_keyword"

        # 4. Default profile fallback
        return self.default_profile(), stripped, "default"
