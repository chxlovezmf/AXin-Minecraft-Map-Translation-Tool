"""Reusable literal matching for project terms and their source aliases."""

from collections import defaultdict
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class Term:
    source: str
    target: str
    locked: bool
    note: str


def _word(character):
    return character.isascii() and (character.isalnum() or character == "_")


class GlossaryMatcher:
    def __init__(self, project):
        prefixes = defaultdict(dict)
        for item in getattr(project, "glossary", ()) or ():
            if not isinstance(item, dict):
                continue
            source, target = (str(item.get(key) or "").strip() for key in ("source", "target"))
            if not source or not target:
                continue
            aliases = item.get("aliases") or []
            if isinstance(aliases, str):
                aliases = [aliases]
            if not isinstance(aliases, (list, tuple)):
                aliases = []
            term = Term(source, target, bool(item.get("locked")), str(item.get("note") or ""))
            for spelling in (source, *aliases):
                if isinstance(spelling, str) and (spelling := spelling.strip()):
                    key = spelling.casefold()
                    prefixes[key[0]].setdefault(key, {})[term] = spelling
        self._prefixes = {
            first: (re.compile("|".join(map(re.escape, sorted(items, key=len, reverse=True)))),
                    items, sorted({len(key) for key in items}))
            for first, items in prefixes.items()
        }
        self._starts = re.compile("[" + re.escape("".join(prefixes)) + "]") if prefixes else None

    def match(self, text):
        if self._starts is None:
            return {}
        text = text.casefold()
        matched = {}
        for start in self._starts.finditer(text):
            pos = start.start()
            if _word(text[pos]) and pos > 0 and _word(text[pos - 1]):
                continue
            pattern, terms, lengths = self._prefixes[start[0]]
            hit = pattern.match(text, pos)
            if not hit:
                continue
            longest = hit[0]
            for length in lengths:
                if length > len(longest):
                    break
                spelling, end = longest[:length], pos + length
                if _word(spelling[-1]) and end < len(text) and _word(text[end]):
                    continue
                for term, alias in terms.get(spelling, {}).items():
                    matched.setdefault(term, set()).add(alias)
        return matched
