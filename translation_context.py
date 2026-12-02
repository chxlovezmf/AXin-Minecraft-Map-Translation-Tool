"""Context from exact book and object locations captured by the scanner."""

from collections import defaultdict
import re


_PAGE = re.compile(r"^(.*\bpages)\[(\d+)\](?:\.raw)?$")
_OBJECT = re.compile(r"^((?:Entities|entities|TileEntities|block_entities)\[\d+\])\.")
_SPEAKER = re.compile(r"^([^:\r\n：]{1,30})[:：]\s*")
_TYPES = {"command", "title", "entity_name", "text_display"}


def build_contexts(entries, targets):
    books, objects = defaultdict(dict), defaultdict(list)
    locations = {}
    for entry in entries:
        baseline = entry.writeback_baseline or {}
        slot = tuple(baseline.get("slot") or (entry.chunk_x, entry.chunk_z))
        location = (entry.source_file, slot, baseline.get("root", ""))
        page = _PAGE.fullmatch(entry.field_path) if entry.text_type == "book" else None
        obj = _OBJECT.match(entry.field_path) if entry.text_type in _TYPES else None
        if page:
            key, number = (*location, page[1]), int(page[2])
            # A repeated scanner entry makes this page association ambiguous.
            books[key][number] = None if number in books[key] else entry
            locations[id(entry)] = (key, number)
        elif obj:
            key = (*location, obj[1])
            objects[key].append(entry)
            locations[id(entry)] = (key, None)
    for group in objects.values():
        group.sort(key=lambda entry: entry.field_path)

    contexts = []
    for entry in targets:
        context = {}
        speaker = _SPEAKER.match(entry.original_text) if entry.text_type in ("command", "title") else None
        if speaker:
            context["speaker"] = speaker[1].strip()
        if id(entry) in locations:
            key, number = locations[id(entry)]
            if number is None:
                neighbors = (other for other in objects[key] if other is not entry)
            elif books[key][number] is entry:
                neighbors = (books[key].get(number - 1), books[key].get(number + 1))
            else:
                neighbors = ()
            related = []
            for other in neighbors:
                if other is None:
                    continue
                text = " ".join(other.original_text.split())[:160]
                if text and text not in related:
                    related.append(text)
                if len(related) == 2:
                    break
            if related:
                context["neighbors"] = related
        contexts.append(context)
    return contexts
