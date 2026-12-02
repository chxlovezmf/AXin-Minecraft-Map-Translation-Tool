"""Collect entity names that commands reference as identifiers, so the tool
never translates them.

Adventure/puzzle maps often use an entity's CustomName as an internal marker
and drive doors/elevators/NPCs with selectors like `@e[name=door]`. If the
tool translates those names as normal text, the selectors can no longer find
the entities and the mechanics break (classic symptom: a door won't open).

The protection set is built from every `name=` selector appearing in:
  1. data/functions/**/*.mcfunction function files
  2. every command block's Command field across all .mca files

Any text whose original value is in this set is skipped during scan and
apply. Marker names are not necessarily ASCII — the map "LATE" uses a rare
CJK character (餀) as a marker, so the regex must not assume ASCII.
"""

import json
import os
import re
from io import BytesIO

import nbtlib

from mca_reader import McaFile, find_mca_files
from item_text import command_items, generation_command, parse_command_nbt, item_leaves
from text_extractor import extract_customname_from_command

# name= in a selector argument. The name may be quoted ("door with space")
# or bare (door, or the rare CJK marker 餀). Stop at a comma, closing bracket,
# or whitespace for the bare form.
_NAME_SELECTOR_RE = re.compile(r'name="((?:[^"\\]|\\.)*)"|name=([^,\]\s]+)')
_ITEM_NAME_RE = re.compile(r'(?<!\w)Name\s*:\s*"((?:[^"\\]|\\.)*)"')


def _decode_command_string(value: str) -> str:
    """Decode the backslash escapes used inside quoted command arguments."""
    try:
        return json.loads('"' + value + '"')
    except (json.JSONDecodeError, TypeError, ValueError):
        return value.replace('\\"', '"').replace('\\\\', '\\')


def _extract_names_from_text(text: str) -> set[str]:
    names = set()
    for m in _NAME_SELECTOR_RE.finditer(text):
        value = m.group(1) if m.group(1) is not None else m.group(2)
        names.add(_decode_command_string(value))
    return names


def _fallback_item_names(line):
    """Preserve all conservative candidates except separately proven definitions."""
    values = {_decode_command_string(m.group(1)) for m in re.finditer(r'"((?:[^"\\]|\\.)*)"', line)}
    values.update(m.group(1).strip() for m in re.finditer(r'(?<!\w)Name\s*:\s*([^"\',}]+)', line))
    return values


def _extract_item_names_from_command(text: str) -> set[str]:
    """Collect item display names used as command NBT match conditions."""
    names = set()
    for line in text.splitlines():
        leaves = command_items(line)
        parsed = parse_command_nbt(line)
        # A fully understood spawn with only colored equipment has no item
        # identity prose. Its quoted CustomName is a definition, not a match.
        if (parsed is not None and generation_command(line)
                and isinstance(parsed[0].get('CustomName'), str)
                and not list(item_leaves(parsed[0]))):
            candidates = _fallback_item_names(line)
            candidates.discard(str(parsed[0]['CustomName']))
            names.update(candidates)
            continue
        if parsed is not None and not generation_command(line):
            def matched_names(node):
                if hasattr(node, 'items'):
                    for field, value in node.items():
                        if field == 'CustomName' and isinstance(value, str):
                            names.add(str(value))
                        elif hasattr(value, 'items') or isinstance(value, list):
                            matched_names(value)
                elif isinstance(node, list):
                    for value in node:
                        matched_names(value)
            matched_names(parsed[0])
        if leaves and generation_command(line) and not extract_customname_from_command(line):
            continue
        names.update(_decode_command_string(m.group(1)) for m in _ITEM_NAME_RE.finditer(line))
        if not leaves and ('display' in line or 'Lore' in line):
            # Unknown syntax: conservatively protect quoted strings and bare legacy names.
            names.update(_fallback_item_names(line))
        for leaf in leaves:
            names.add(leaf['value'])
    return names


def _scan_command_blocks(map_path: str, include_modern=False) -> set[str]:
    names: set[str] = set()
    for rel in find_mca_files(map_path):
        full = os.path.join(map_path, rel)
        try:
            mca = McaFile(full)
        except Exception:
            continue
        try:
            for cx, cz in mca.get_all_chunks():
                try:
                    raw = mca.read_chunk_raw(cx, cz)
                except Exception:
                    # A damaged chunk must not prevent scanning other chunks.
                    continue
                if raw is None:
                    continue
                try:
                    buf = BytesIO(raw)
                    nbt = nbtlib.File.from_fileobj(buf)
                except Exception:
                    continue
                if include_modern:
                    level = nbt.get('Level', nbt)
                    for container_key in ('TileEntities', 'block_entities'):
                        for block in level.get(container_key, []):
                            if hasattr(block, 'items') and 'Command' in block:
                                command = str(block['Command'])
                                names |= _extract_names_from_text(command)
                                names |= _extract_item_names_from_command(command)
                    continue
                for key in nbt.keys():
                    root = nbt[key]
                    if not hasattr(root, 'items'):
                        continue
                    # 1.8.x stores command blocks under Level.TileEntities,
                    # while newer saves may expose TileEntities at the root.
                    level = root.get('Level', root)
                    if 'TileEntities' in level:
                        for te in level['TileEntities']:
                            if hasattr(te, 'items') and 'Command' in te:
                                command = str(te['Command'])
                                names |= _extract_names_from_text(command)
                                names |= _extract_item_names_from_command(command)
        finally:
            mca.close()
    return names


def collect_protected_names(map_path: str, *, include_modern=False) -> set[str]:
    """Collect every entity name referenced via a `name=` selector."""
    names: set[str] = set()

    # 1. Function files. Datapacks use data/<namespace>/functions/**, while
    # some older/custom maps place functions directly under data/functions.
    data_dir = os.path.join(map_path, 'data')
    if os.path.isdir(data_dir):
        for root, _dirs, files in os.walk(data_dir):
            for f in files:
                if not f.endswith('.mcfunction'):
                    continue
                try:
                    with open(os.path.join(root, f), 'r', encoding='utf-8') as fh:
                        content = fh.read()
                        names |= _extract_names_from_text(content)
                        names |= _extract_item_names_from_command(content)
                except (OSError, UnicodeDecodeError):
                    pass

    # 2. Command blocks
    names |= _scan_command_blocks(map_path, include_modern)

    return names


def is_protected_marker(original_text: str, field_path: str, protected_names: set[str]) -> bool:
    """Check whether a text entry is a marker name referenced by a command.

    Two shapes carry marker names:
      - an entity's CustomName field (`Entities[N].CustomName`)
      - a summon-style command's CustomName argument (`TileEntities[N].Command`)
    """
    if not (field_path.endswith('CustomName') or field_path.endswith('Command')
            or field_path.endswith('.Name') or '.Lore[' in field_path):
        return False
    return original_text in protected_names
