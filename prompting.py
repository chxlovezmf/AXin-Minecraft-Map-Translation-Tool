"""Prompt assembly for project-aware translation and review passes."""

import json
import logging

from glossary import GlossaryMatcher

from translation_project import DEFAULT_CONSTRAINTS, Project


def _constraints(project: Project) -> dict:
    merged = dict(DEFAULT_CONSTRAINTS)
    if project is not None:
        merged.update(project.constraints or {})
    return merged


def constraints_for(text_type: str, original: str, project: Project) -> dict:
    limits = _constraints(project)
    text = original or ""
    if text_type == "sign":
        return {
            "lines": text.count("\n") + 1,
            "max_chars_per_line": limits["sign_max_chars"],
        }
    if text_type == "text_display":
        return {
            "lines": text.count("\n") + 1,
            "max_chars_per_line": 18,
        }
    if text_type == "title":
        return {"max_chars": limits["title_max_chars"]}
    if text_type == "item_name":
        return {"max_chars": limits["item_name_max_chars"]}
    if text_type == "book_title":
        return {"max_chars": limits["book_title_max_chars"]}
    if text_type == "book":
        return {"max_chars": limits["book_page_max_chars"]}
    if text_type == "command":
        speaker = ""
        head = text.split(":", 1)
        if len(head) == 2 and 1 < len(head[0]) <= 30:
            speaker = head[0].strip()
        return {"keep_speaker_prefix": bool(speaker), "speaker": speaker}
    return {}


def _glossary_lines(texts, matcher, budget=1800) -> list[str]:
    hits = {}
    for text in texts:
        for term, spellings in matcher.match(text).items():
            hits.setdefault(term, set()).update(spellings)
    lines, used, included = [], 0, []
    for term in sorted(hits, key=lambda term: not term.locked):
        marker = "（锁定）" if term.locked else ""
        aliases = sorted(alias for alias in hits[term] if alias != term.source)
        source = " / ".join((term.source, *aliases))
        line = f"- {source} = {term.target}{marker}"
        if not term.locked and used + len(line) + 1 > budget:
            continue
        note = " ".join(term.note.split())[:140]
        if note and used + len(line) + len(note) + 6 <= budget:
            line += f"  // {note}"
        lines.append(line)
        included.append(source)
        used += len(line) + 1
    if included:
        logging.getLogger(__name__).debug("请求注入术语：%s", ", ".join(included))
    return lines


def _character_lines(project: Project, texts=()) -> list[str]:
    lines = []
    combined = "\n".join(texts).casefold()
    for item in project.characters or []:
        source = str(item.get("source", "")).strip()
        target = str(item.get("target", "")).strip()
        if not source or not target:
            continue
        if texts and source.casefold() not in combined:
            continue
        voice = str(item.get("voice", "") or "").strip()
        lines.append(f"- {source} → {target}" + (f"（{voice}）" if voice else ""))
    return lines


def system_prompt(project: Project, *, target="zh-CN", texts=(), matcher=None) -> str:
    parts = [
        "你是一名资深游戏本地化译者。译文使用本次请求指定的目标语言。",
        "只翻译玩家可见的自然语言，不解释、不总结、不添加引号。",
    ]
    if project is not None:
        if project.map_name:
            parts.append(f"当前地图：{project.map_name}")
        if project.preset and project.preset != "auto":
            parts.append(f"风格预设：{project.preset}")
        if project.style:
            parts.append(f"风格要求：{project.style}")
        if project.synopsis:
            parts.append(f"剧情摘要（只作理解背景，不要翻译进正文）：{project.synopsis}")

        characters = _character_lines(project, texts) if texts else _character_lines(project)[:40]
        if characters:
            parts.append("人物与语气（名字必须按此表）：\n" + "\n".join(characters))

        glossary = _glossary_lines(texts, matcher or GlossaryMatcher(project)) if texts else []
        if glossary:
            parts.append("术语表（出现时必须使用对应译名，不得改写）：\n" + "\n".join(glossary))

        punctuation = ("中文使用全角标点；“……”和“——”按中文习惯。"
                       if target in ("zh-CN", "zh-TW") else "标点遵循目标语言习惯。")
        parts.append(
            "硬规则：\n"
            f"1. {punctuation}\n"
            "2. 保留原文的换行数量、说话人前缀和格式码。\n"
            "3. 不翻译 @用户名、计分板内部 ID、版本号、纯数字。\n"
            "4. 译文要像同一本书里出来的：语气、称呼、专名前后一致。"
        )
    return "\n\n".join(parts)


def _item_payload(texts, text_types, contexts, project):
    items = []
    for index, text in enumerate(texts):
        kind = (text_types or [None] * len(texts))[index]
        context = (contexts or [{}] * len(texts))[index] or {}
        item = {
            "id": index + 1,
            "type": kind or "unknown",
            "text": text,
        }
        if context.get("speaker"):
            item["speaker"] = context["speaker"]
        if context.get("neighbors"):
            item["context"] = context["neighbors"]
        constraints = constraints_for(kind, text, project)
        if constraints:
            item["constraints"] = constraints
        items.append(item)
    return items


def batch_user_prompt(texts, text_types, contexts, project: Project) -> str:
    items = _item_payload(texts, text_types, contexts, project)
    return (
        "按输入顺序翻译以下条目。每条都要遵守自己的 constraints（行数、每行字数、"
        "说话人前缀）；上下文只用于理解，不要翻译。\n"
        "只返回一个 JSON 数组，元素形如 {\"id\": 1, \"translation\": \"译文\"}，"
        f"必须正好 {len(items)} 个，每个输入 id 原样返回一次，保留所有 __MC_KEEP_n__ 标记。"
        "不要 Markdown、不要解释。\n\n"
        "待译条目：\n" + json.dumps(items, ensure_ascii=False)
    )


def review_user_prompt(originals, drafts, text_types, contexts, project: Project) -> str:
    items = []
    for index, (original, draft) in enumerate(zip(originals, drafts)):
        kind = (text_types or [None] * len(originals))[index]
        context = (contexts or [{}] * len(originals))[index] or {}
        item = {
            "id": index + 1,
            "type": kind or "unknown",
            "original": original,
            "draft": draft,
        }
        if context.get("speaker"):
            item["speaker"] = context["speaker"]
        if context.get("neighbors"):
            item["context"] = context["neighbors"]
        constraints = constraints_for(kind, original, project)
        if constraints:
            item["constraints"] = constraints
        items.append(item)

    return (
        "你是审校。逐条检查初翻稿，只修改有问题的条目，其余原样返回。\n"
        "重点检查：术语是否按术语表、人物语气是否一致、前后逻辑是否通顺、"
        "行数和每行字数是否超限、说话人前缀是否保留、是否残留不该保留的原文。\n"
        "只返回 JSON 数组，元素形如 {\"id\": 1, \"translation\": \"修订后的译文\"}，"
        f"必须正好 {len(items)} 个，每个输入 id 原样返回一次。"
        "保留初稿的所有 __MC_KEEP_n__ 标记及顺序，不要解释。\n\n"
        "原文 / 初翻稿：\n" + json.dumps(items, ensure_ascii=False)
    )
