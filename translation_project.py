"""Per-map translation project: glossary, style, characters and context.

The project file lives next to the save as ``<map>_翻译项目.json`` so a map
keeps its own terminology and voice. Older ``translation_project.json`` files
remain readable. Only the prompt scaffold in :mod:`prompting` is generic.
"""

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Optional

PROJECT_FILENAME = "translation_project.json"
PROJECT_SUFFIX = "_翻译项目.json"
PROJECT_VERSION = 1

DEFAULT_CONSTRAINTS = {
    "sign_max_chars": 10,
    "title_max_chars": 16,
    "subtitle_max_chars": 24,
    "book_page_max_chars": 260,
    "item_name_max_chars": 20,
    "book_title_max_chars": 20,
}

_STOPWORDS = {
    "The", "A", "An", "And", "But", "Or", "If", "In", "On", "At", "To",
    "Of", "For", "With", "From", "By", "As", "Is", "Are", "Was", "Were",
    "This", "That", "These", "Those", "It", "Its", "He", "She", "They",
    "You", "We", "I", "My", "Your", "His", "Her", "Their", "Our", "Me",
    "Then", "There", "Here", "What", "When", "Where", "Who", "Why", "How",
    "Not", "No", "Yes", "All", "Some", "Every", "Only", "Just", "Now",
    "Once", "After", "Before", "Dear", "Hello", "Well", "Oh", "Ah",
}

_SPEAKER_RE = re.compile(r"^\s*([A-Z][A-Za-z'’ .-]{1,30}?):\s")
_NAME_RE = re.compile(
    r"(?<![A-Za-z])([A-Z][A-Za-z'’-]{1,}(?:\s+[A-Z][A-Za-z'’-]{1,}){0,3})(?![A-Za-z])"
)


@dataclass
class Project:
    """Translation project settings for one map."""

    map_name: str = ""
    source_lang: str = "en"
    target_lang: str = "zh-CN"
    preset: str = "auto"
    style: str = ""
    synopsis: str = ""
    characters: list = field(default_factory=list)
    glossary: list = field(default_factory=list)
    examples: list = field(default_factory=list)
    constraints: dict = field(default_factory=lambda: dict(DEFAULT_CONSTRAINTS))
    allow_latin: list = field(default_factory=list)
    inherit_from: str = ""
    version: int = PROJECT_VERSION

    # ── helpers ──────────────────────────────────────────────
    def glossary_map(self) -> dict[str, str]:
        result = {}
        for item in self.glossary or []:
            source = str(item.get("source", "")).strip()
            target = str(item.get("target", "")).strip()
            if source and target:
                result[source.lower()] = target
        return result

    def locked_terms(self) -> list[dict]:
        return [
            item for item in (self.glossary or [])
            if item.get("locked") and str(item.get("source", "")).strip()
            and str(item.get("target", "")).strip()
        ]

    def character_map(self) -> dict[str, dict]:
        return {
            str(item.get("source", "")).lower(): item
            for item in (self.characters or [])
            if str(item.get("source", "")).strip()
        }

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "map_name": self.map_name,
            "source_lang": self.source_lang,
            "target_lang": self.target_lang,
            "preset": self.preset,
            "style": self.style,
            "synopsis": self.synopsis,
            "characters": self.characters,
            "glossary": self.glossary,
            "examples": self.examples,
            "constraints": self.constraints,
            "allow_latin": self.allow_latin,
            "inherit_from": self.inherit_from,
        }

    def digest(self) -> str:
        """Stable fingerprint used in translation cache keys."""
        payload = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def from_dict(cls, data: dict) -> "Project":
        if not isinstance(data, dict):
            return cls()
        constraints = dict(DEFAULT_CONSTRAINTS)
        constraints.update(data.get("constraints") or {})
        return cls(
            map_name=str(data.get("map_name", "") or ""),
            source_lang=str(data.get("source_lang", "en") or "en"),
            target_lang=str(data.get("target_lang", "zh-CN") or "zh-CN"),
            preset=str(data.get("preset", "auto") or "auto"),
            style=str(data.get("style", "") or ""),
            synopsis=str(data.get("synopsis", "") or ""),
            characters=list(data.get("characters") or []),
            glossary=list(data.get("glossary") or []),
            examples=list(data.get("examples") or []),
            constraints=constraints,
            allow_latin=list(data.get("allow_latin") or []),
            inherit_from=str(data.get("inherit_from", "") or ""),
            version=int(data.get("version", PROJECT_VERSION) or PROJECT_VERSION),
        )


# ── file IO ──────────────────────────────────────────────────
def project_path(map_path: str) -> str:
    map_name = os.path.basename(os.path.normpath(map_path))
    return os.path.join(map_path, f"{map_name}{PROJECT_SUFFIX}")


def load_project(map_path: str) -> Optional[Project]:
    path = project_path(map_path)
    if not os.path.isfile(path):
        legacy_path = os.path.join(map_path, PROJECT_FILENAME)
        # A renamed or copied map can still use its existing project file.
        with os.scandir(map_path) as directory:
            candidates = [entry.path for entry in directory
                          if entry.is_file() and entry.name.endswith(PROJECT_SUFFIX)]
        if len(candidates) > 1:
            raise ValueError("发现多个翻译项目文件，请将需要使用的文件改名为当前地图名加上“_翻译项目.json”。")
        if candidates:
            path = candidates[0]
        elif os.path.isfile(legacy_path):
            path = legacy_path
        else:
            return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("项目内容必须是 JSON 对象")
        return Project.from_dict(data)
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError(f"{os.path.basename(path)}：{exc}") from exc


def save_project(map_path: str, project: Project) -> str:
    path = project_path(map_path)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(project.to_dict(), handle, ensure_ascii=False, indent=2)
    return path


def project_json(project: Project) -> str:
    return json.dumps(project.to_dict(), ensure_ascii=False, indent=2)


# ── candidate extraction (no network) ────────────────────────
def extract_candidates(entries, limit: int = 100) -> list[dict]:
    """Find likely names/speakers so the user can confirm them quickly."""
    counts: dict[tuple[str, str], int] = {}

    def add(source: str, kind: str):
        source = source.strip(" .,:;!?'\"")
        if len(source) < 2:
            return
        key = (source.lower(), kind)
        counts[key] = counts.get(key, 0) + 1

    for entry in entries or []:
        text = str(getattr(entry, "original_text", "") or "")
        etype = str(getattr(entry, "text_type", "") or "")
        if not text:
            continue
        if etype in ("command", "title"):
            match = _SPEAKER_RE.match(text)
            if match:
                add(match.group(1), "speaker")
        for match in _NAME_RE.finditer(text):
            name = match.group(1)
            words = name.split()
            if any(word in _STOPWORDS for word in words):
                continue
            if len(name) < 3:
                continue
            add(name, "name")

    candidates = []
    for (lower, kind), count in counts.items():
        if count < 2 and kind != "speaker":
            continue
        # Keep the first observed spelling for display.
        display = lower
        for entry in entries or []:
            text = str(getattr(entry, "original_text", "") or "")
            match = re.search(re.escape(lower), text, re.IGNORECASE)
            if match:
                display = match.group(0)
                break
        candidates.append({"source": display, "count": count, "kind": kind})

    candidates.sort(key=lambda item: (-item["count"], item["source"].lower()))
    return candidates[:limit]


def merge_candidates(project: Project, candidates: list[dict]) -> int:
    """Add unknown candidates to the glossary with an empty target."""
    known = {str(item.get("source", "")).lower() for item in project.glossary or []}
    added = 0
    for item in candidates:
        source = str(item.get("source", "")).strip()
        if not source or source.lower() in known:
            continue
        project.glossary.append({
            "source": source,
            "target": "",
            "locked": False,
            "note": "说话人" if item.get("kind") == "speaker" else "",
        })
        known.add(source.lower())
        added += 1
    return added


# ── AI profile (one call, user confirms) ─────────────────────
def _json_object(content: Optional[str]) -> Optional[dict]:
    if not content:
        return None
    text = re.sub(r"^\s*<think>.*?</think>\s*", "", content, flags=re.DOTALL | re.IGNORECASE)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def profile_messages(project: Project, entries, limit: int = 14) -> list[dict]:
    """Build the one-shot prompt that proposes synopsis/style/characters/terms."""
    samples = []
    seen_types = set()
    for entry in entries or []:
        etype = str(getattr(entry, "text_type", "") or "")
        text = str(getattr(entry, "original_text", "") or "").strip()
        if not text or len(text) > 500:
            continue
        if etype in seen_types and len(samples) >= 6:
            continue
        seen_types.add(etype)
        samples.append({"type": etype, "text": text})
        if len(samples) >= limit:
            break

    candidates = [
        {"source": item.get("source"), "kind": item.get("kind")}
        for item in extract_candidates(entries, limit=60)
    ]

    payload = {
        "map_name": project.map_name,
        "samples": samples,
        "candidates": candidates,
    }
    system = (
        "你是游戏本地化总监。根据给定地图样本，输出一个 JSON 对象，包含："
        '{"synopsis": "150字以内剧情摘要", "preset": "fairy_tale|modern|horror|wuxia", '
        '"style": "翻译风格要求（语气、人称、标点、长度感）", '
        '"characters": [{"source": "原文名", "target": "中文名", "voice": "说话风格"}], '
        '"glossary": [{"source": "原文术语", "target": "中文译名", "note": "说明"}]}。'
        "只输出 JSON，不要解释；译名要自然、统一，专有名词保留可辨识度。"
    )
    user = "请分析这张地图并给出配置：\n" + json.dumps(payload, ensure_ascii=False)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def apply_profile(project: Project, data: dict) -> Project:
    """Merge AI suggestions without overwriting user-authored values."""
    if not isinstance(data, dict):
        return project
    if not project.synopsis:
        project.synopsis = str(data.get("synopsis", "") or "")
    if not project.style:
        project.style = str(data.get("style", "") or "")
    if project.preset in ("", "auto") and data.get("preset"):
        project.preset = str(data.get("preset"))

    known_chars = {str(item.get("source", "")).lower() for item in project.characters or []}
    for item in data.get("characters") or []:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source", "")).strip()
        target = str(item.get("target", "")).strip()
        if source and target and source.lower() not in known_chars:
            project.characters.append({
                "source": source,
                "target": target,
                "voice": str(item.get("voice", "") or ""),
            })
            known_chars.add(source.lower())

    by_source = {
        str(item.get("source", "")).lower(): item
        for item in project.glossary or []
        if isinstance(item, dict) and str(item.get("source", "")).strip()
    }
    for item in data.get("glossary") or []:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source", "")).strip()
        target = str(item.get("target", "")).strip()
        if not source or not target:
            continue
        existing = by_source.get(source.lower())
        if existing is not None:
            if not str(existing.get("target", "")).strip():
                existing["target"] = target
                existing["note"] = str(item.get("note", "") or existing.get("note", ""))
        else:
            project.glossary.append({
                "source": source,
                "target": target,
                "locked": False,
                "note": str(item.get("note", "") or ""),
            })
    return project


def generate_profile(project: Project, entries, chat_fn) -> Optional[Project]:
    """Ask the configured model for a starter profile. Returns None on failure."""
    content = chat_fn(profile_messages(project, entries))
    data = _json_object(content)
    if data is None:
        return None
    return apply_profile(project, data)
