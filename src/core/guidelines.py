"""On-demand access to team guideline documents (index + per-section lookup).

Instead of pasting every guideline file into each prompt, agents get a compact index
(document keys and section headings) and fetch only the sections they need through the
`get_work_guidelines` MCP tool. Only files referenced by agent profiles are exposed.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Iterable

from src.core.config import AppConfig
from src.core.profiles import AgentProfile, AgentProfileRegistry

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_SECTION_ID_RE = re.compile(r"^([0-9]+(?:-[0-9]+)*)\.?\s+")


@dataclass(frozen=True)
class GuidelineSection:
    level: int
    section_id: str | None
    title: str
    start_line: int
    end_line: int  # exclusive


@dataclass(frozen=True)
class GuidelineDocument:
    key: str
    path: Path
    title: str
    sections: tuple[GuidelineSection, ...]


def document_key(path: Path) -> str:
    return path.stem.strip().lower()


def parse_sections(text: str) -> tuple[str, list[GuidelineSection]]:
    """Return (document title, sections at heading level >= 2) with line ranges."""
    lines = text.splitlines()
    title = ""
    headings: list[tuple[int, int, str]] = []  # (line_no, level, text)
    in_fence = False
    for idx, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING_RE.match(line)
        if not match:
            continue
        level = len(match.group(1))
        heading = match.group(2).strip()
        if level == 1 and not title:
            title = heading
            continue
        if level >= 2:
            headings.append((idx, level, heading))

    sections: list[GuidelineSection] = []
    for pos, (line_no, level, heading) in enumerate(headings):
        end = len(lines)
        for next_line, next_level, _ in headings[pos + 1 :]:
            if next_level <= level:
                end = next_line
                break
        id_match = _SECTION_ID_RE.match(heading)
        sections.append(
            GuidelineSection(
                level=level,
                section_id=id_match.group(1) if id_match else None,
                title=heading,
                start_line=line_no,
                end_line=end,
            )
        )
    return title, sections


def load_document(path: Path) -> GuidelineDocument:
    text = path.read_text(encoding="utf-8")
    title, sections = parse_sections(text)
    return GuidelineDocument(
        key=document_key(path),
        path=path,
        title=title or path.stem,
        sections=tuple(sections),
    )


def profile_documents(
    profile: AgentProfile | None,
    cfg: AppConfig | None = None,
    project_dir: Path | None = None,
) -> list[GuidelineDocument]:
    if profile is None:
        return []
    docs: list[GuidelineDocument] = []
    for path in profile.guideline_paths(cfg=cfg, project_dir=project_dir):
        try:
            docs.append(load_document(path))
        except OSError:
            continue
    return docs


def available_documents(
    cfg: AppConfig,
    profiles: Iterable[AgentProfile] | None = None,
) -> dict[str, GuidelineDocument]:
    """All guideline documents referenced by any agent profile, keyed by file stem."""
    if profiles is None:
        profiles = AgentProfileRegistry.from_config(cfg).list_profiles()
    out: dict[str, GuidelineDocument] = {}
    for profile in profiles:
        for doc in profile_documents(profile, cfg=cfg):
            out.setdefault(doc.key, doc)
    return out


def build_index(docs: Iterable[GuidelineDocument]) -> str:
    """Compact table of contents: document keys and their section ids/titles."""
    lines: list[str] = []
    for doc in docs:
        lines.append(f"- `{doc.key}`: {doc.title}")
        for sec in doc.sections:
            indent = "    " if sec.level >= 3 else "  "
            lines.append(f"{indent}- {sec.title}")
    return "\n".join(lines)


def _match_sections(doc: GuidelineDocument, query: str) -> list[GuidelineSection]:
    wanted: list[GuidelineSection] = []
    for token in (t.strip() for t in query.split(",")):
        if not token:
            continue
        exact = [s for s in doc.sections if s.section_id and s.section_id == token.rstrip(".")]
        if exact:
            wanted.extend(exact)
            continue
        lowered = token.lower()
        wanted.extend(s for s in doc.sections if lowered in s.title.lower())
    # Drop sections already contained in a selected parent section.
    unique: list[GuidelineSection] = []
    for sec in dict.fromkeys(wanted):
        if any(
            other is not sec and other.start_line <= sec.start_line and sec.end_line <= other.end_line
            for other in wanted
        ):
            continue
        unique.append(sec)
    return sorted(unique, key=lambda s: s.start_line)


def resolve_document(docs: dict[str, GuidelineDocument], name: str) -> GuidelineDocument | None:
    key = (name or "").strip().lower()
    if key.endswith(".md"):
        key = key[:-3]
    if not key:
        return None
    if key in docs:
        return docs[key]
    if f"{key}_guidelines" in docs:
        return docs[f"{key}_guidelines"]
    prefixed = [d for k, d in docs.items() if k.startswith(key)]
    return prefixed[0] if len(prefixed) == 1 else None


def read_guideline(
    cfg: AppConfig,
    document: str = "",
    section: str = "",
    profiles: Iterable[AgentProfile] | None = None,
) -> dict[str, object]:
    """Lookup used by the MCP tool: index when no document, else full doc or chosen sections."""
    docs = available_documents(cfg, profiles=profiles)
    if not (document or "").strip():
        return {
            "ok": True,
            "documents": [
                {
                    "document": d.key,
                    "title": d.title,
                    "sections": [s.title for s in d.sections],
                }
                for d in docs.values()
            ],
            "hint": "document와 section(번호 예: '2', '3-1' 또는 제목 일부, 쉼표로 여러 개)을 지정해 조회하세요.",
        }
    doc = resolve_document(docs, document)
    if doc is None:
        return {
            "ok": False,
            "error": f"지침 문서를 찾을 수 없습니다: {document!r}",
            "available": sorted(docs.keys()),
        }
    text_lines = doc.path.read_text(encoding="utf-8").splitlines()
    if not (section or "").strip():
        return {"ok": True, "document": doc.key, "title": doc.title, "content": "\n".join(text_lines).strip()}
    matched = _match_sections(doc, section)
    if not matched:
        return {
            "ok": False,
            "error": f"'{doc.key}'에서 섹션을 찾을 수 없습니다: {section!r}",
            "sections": [s.title for s in doc.sections],
        }
    content = "\n\n".join(
        "\n".join(text_lines[s.start_line : s.end_line]).strip() for s in matched
    )
    return {
        "ok": True,
        "document": doc.key,
        "title": doc.title,
        "sections": [s.title for s in matched],
        "content": content,
    }
