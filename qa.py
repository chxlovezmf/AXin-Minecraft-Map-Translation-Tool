"""Automatic quality checks for translated map text.

These checks are intentionally mechanical: layout limits, locked terminology,
speaker prefixes and leftover English. They run after translation (and after
the review pass) so the UI can report what still needs attention.
"""

import re

from translation_project import DEFAULT_CONSTRAINTS
from glossary import GlossaryMatcher

_LATIN_WORD = re.compile(r"[A-Za-z]{3,}")
_SPEAKER = re.compile(r"^\s*([^:：]{1,30})[:：]\s*")
_TECHNICAL = re.compile(r"/[A-Za-z][\w-]*(?:[ \t]+[@~^A-Za-z0-9_:.=\[\],{}!+-]+)*|§[0-9A-FK-ORa-fk-or]|%\d*\$?[sdif]|\$\{[^}]+\}|__[A-Z_]+_\d+__")


def issue_category(message):
    for prefix, category in (("译文为空", "empty"), ("行数", "lines"), ("告示牌", "layout"),
                             ("术语", "term"), ("残留英文", "english"), ("对话", "speaker")):
        if message.startswith(prefix):
            return category
    return "other"


def needs_review(original, translation, text_type, project=None, *, target="zh-CN", matcher=None):
    """Only actionable errors trigger the standard preset's paid review pass.

    Character-based layout limits and leftover Latin words remain visible hints.
    Exact unchanged prose is actionable; command syntax/resource IDs are excluded.
    """
    issues = check(original, translation, text_type, project, target=target, matcher=matcher)
    if any(issue_category(issue) in {"empty", "lines", "term", "speaker"} for issue in issues):
        return True
    prose = _TECHNICAL.sub("", original or "").strip()
    prose = re.sub(r"\b[a-z0-9_.-]+:[a-z0-9_./-]+\b", "", prose)
    return bool(target in ("zh-CN", "zh-TW") and original == translation
                and len(_LATIN_WORD.findall(prose)) >= 2)


def _limits(project) -> dict:
    merged = dict(DEFAULT_CONSTRAINTS)
    if project is not None:
        merged.update(getattr(project, "constraints", {}) or {})
    return merged


def _allowed_latin(project) -> list[str]:
    allowed = ["LaBoba", "Freecam", "NPC", "MC"]
    if project is not None:
        allowed.extend(str(item) for item in (getattr(project, "allow_latin", []) or []))
    return [item for item in allowed if item]


def check(original: str, translation: str, text_type: str, project=None, *, target="zh-CN",
          matcher=None) -> list[str]:
    """Return human-readable problems for one entry (empty list = pass)."""
    issues: list[str] = []
    original = original or ""
    translation = translation or ""
    if not translation.strip():
        return ["译文为空"]

    limits = _limits(project)

    if text_type in ("sign", "text_display"):
        expected = original.count("\n") + 1
        actual = translation.count("\n") + 1
        if expected != actual:
            issues.append(f"行数不符：应为 {expected} 行，实际 {actual} 行")
        if text_type == "sign":
            for line in translation.split("\n"):
                visible = re.sub(r"§[0-9A-FK-ORa-fk-or]", "", line)
                if len(visible) > limits["sign_max_chars"]:
                    issues.append(f"告示牌单行超过 {limits['sign_max_chars']} 字（字符估算，需预览）：{line}")
                    break
    elif text_type == "title" and len(translation) > limits["title_max_chars"]:
        issues.append(f"标题超过 {limits['title_max_chars']} 字")
    elif text_type == "item_name" and len(translation) > limits["item_name_max_chars"]:
        issues.append(f"物品名称超过 {limits['item_name_max_chars']} 字")
    elif text_type == "book_title" and len(translation) > limits["book_title_max_chars"]:
        issues.append(f"书名超过 {limits['book_title_max_chars']} 字")
    elif text_type == "book" and len(translation) > limits["book_page_max_chars"]:
        issues.append(f"书页超过 {limits['book_page_max_chars']} 字")

    if project is not None:
        for term in (matcher or GlossaryMatcher(project)).match(original):
            if term.locked and term.target not in translation:
                issues.append(f"术语未按表：{term.source} 应译为「{term.target}」")

    speaker = _SPEAKER.match(original)
    if text_type == "command" and speaker and "：" not in translation and ":" not in translation:
        issues.append("对话缺少说话人前缀（如“普伦蒂：”）")

    if target in ("zh-CN", "zh-TW"):
        allowed = _allowed_latin(project)
        prose = _TECHNICAL.sub("", translation)
        for word in _LATIN_WORD.findall(prose):
            if any(word.lower() == item.lower() or word.lower() in item.lower() for item in allowed):
                continue
            issues.append(f"残留英文：{word}")
            break

    return issues


def check_batch(originals, translations, text_types, project=None, *, target="zh-CN",
                matcher=None) -> list[tuple[int, list[str]]]:
    """Return ``[(index, issues), ...]`` for entries that failed a check."""
    failures = []
    if project is not None and matcher is None:
        matcher = GlossaryMatcher(project)
    for index, (original, translation) in enumerate(zip(originals, translations)):
        kind = (text_types or [None] * len(originals))[index]
        issues = check(original, translation, kind, project, target=target, matcher=matcher)
        if issues:
            failures.append((index, issues))
    return failures
