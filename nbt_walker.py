"""NBT tree walker that extracts translatable text from Minecraft NBT data.

Walks the decoded NBT tree recursively, identifies translatable text fields
(Sign Text1-4, CustomName, Command, etc.), and produces TextEntry objects.
"""

import os
import json
import gzip
import re
from io import BytesIO
from typing import Any, Callable, Optional

import nbtlib

from item_text import command_items, item_command_text, generation_command, collect_trade_inputs, mark_trade_inputs
from models import TextEntry, ScanResult
from mca_reader import McaFile, find_mca_files
from text_extractor import (
    extract_plain_text,
    should_skip_field,
    is_technical_path,
    is_translatable_field,
    extract_customname_from_command,
    extract_command_text_component,
    display_command_kind,
    contains_translate_key,
)
from utils import ints_to_uuid, longs_to_uuid, make_uid
from protected_names import collect_protected_names, is_protected_marker
from writeback_preflight import capture_baselines


# Field paths that indicate content type
FIELD_TYPE_MAP = {
    'Text1': 'sign', 'Text2': 'sign', 'Text3': 'sign', 'Text4': 'sign',
    'CustomName': 'entity_name',
    'Command': 'command',
    'LevelName': 'level_name',
    'DisplayName': 'scoreboard',
    'Name': 'entity_name',
}


def get_text_type(field_name: str, parent_type: Optional[str] = None) -> str:
    """Determine the type of text based on field name and parent context."""
    if parent_type:
        return parent_type
    return FIELD_TYPE_MAP.get(field_name, 'unknown')


def is_valid_text(text: str) -> bool:
    """Check if the extracted text is valid translatable content."""
    if not text or not text.strip():
        return False
    stripped = text.strip()
    # Skip pure numeric
    if stripped.isdigit():
        return False
    # Skip Minecraft resource identifiers
    if text.startswith('minecraft:') or text.startswith('textures/'):
        return False
    # Skip block/item IDs
    if text.startswith('block.') or text.startswith('item.'):
        return False
    # Skip single placeholder characters such as '@'. Single CJK chars are
    # valid—translated maps use one-character words like '钱' (money)—and
    # single letters are real labels on adventure maps ('B', 'L').
    if len(stripped) == 1 and not stripped.isalpha() and not ('一' <= stripped <= '鿿'):
        return False
    return True


_SIGN_IDS = {'minecraft:sign', 'minecraft:hanging_sign'}
_TEXT_DISPLAY_ID = 'minecraft:text_display'
_BOOK_CONTENT_KEYS = {'minecraft:written_book_content', 'minecraft:writable_book_content'}
# Subtrees that cannot contain player-visible prose. Skipping them keeps the
# book search cheap on 1.18+ chunks, where block state palettes are large.
_SKIP_SUBTREES = {'sections', 'block_states', 'palette', 'Heightmaps',
                  'structures', 'block_ticks', 'fluid_ticks'}


def _as_int(value, default: int = 0) -> int:
    """Convert an NBT numeric tag to int, tolerating missing values."""
    try:
        return int(getattr(value, 'real', value))
    except (TypeError, ValueError):
        return default


def _tag_position(node):
    """Return (x, y, z) for a block entity or entity, or None when unknown."""
    if all(key in node for key in ('x', 'y', 'z')):
        return (_as_int(node.get('x')), _as_int(node.get('y')),
                _as_int(node.get('z')))
    pos = node.get('Pos')
    if isinstance(pos, list) and len(pos) == 3:
        try:
            return tuple(_as_int(pos[i]) for i in range(3))
        except (TypeError, ValueError):
            return None
    return None


def chunk_root(nbt_file):
    """Return the compound that directly holds chunk data.

    Legacy chunks (up to 1.17) wrap everything in a ``Level`` compound. Since
    1.18 the chunk is flattened: ``xPos``, ``sections`` and ``block_entities``
    live at the root, so the root itself is the level.
    """
    level = nbt_file.get('Level')
    if level is not None and hasattr(level, 'items'):
        return level
    return nbt_file


def _extract_sign_entries(container, source_file, chunk_x, chunk_z, entries, prefix):
    """Extract one entry per sign side from 1.20+ ``front_text``/``back_text``.

    Modern signs keep their lines in ``<side>.messages`` (a list of four text
    components) instead of the legacy ``Text1``..``Text4`` fields. Both the
    front and the back of a sign are separate translation units.
    """
    for index, block_entity in enumerate(container):
        if not hasattr(block_entity, 'items'):
            continue
        if str(block_entity.get('id', '')) not in _SIGN_IDS:
            continue

        block_x = _as_int(block_entity.get('x'))
        block_y = _as_int(block_entity.get('y'))
        block_z = _as_int(block_entity.get('z'))

        for side in ('front_text', 'back_text'):
            side_data = block_entity.get(side)
            if not hasattr(side_data, 'items'):
                continue
            messages = side_data.get('messages')
            if not isinstance(messages, list):
                continue

            lines = [(line_index, str(message))
                     for line_index, message in enumerate(messages)
                     if str(message).strip()]
            if not lines:
                continue

            paths = [f'{prefix}[{index}].{side}.messages[{line_index}]'
                     for line_index, _ in lines]
            components = [raw for _, raw in lines]
            texts = [
                extract_plain_text(raw) if is_likely_json_component(raw) else raw.strip()
                for raw in components
            ]
            text = '\n'.join(texts)
            if not is_valid_text(text):
                continue

            entries.append(TextEntry(
                uid=make_uid(None, block_x, block_y, block_z, text, paths[0]),
                source_file=source_file,
                chunk_x=chunk_x, chunk_z=chunk_z,
                block_x=block_x, block_y=block_y, block_z=block_z,
                field_path=paths[0],
                text_type='sign',
                original_text=text,
                original_component=components[0],
                related_field_paths=paths,
                related_components=components,
            ))


def _extract_text_display_entries(container, source_file, chunk_x, chunk_z, entries, prefix):
    """Extract floating labels from ``minecraft:text_display`` entities.

    Maps use text displays for labels floating above item frames and build
    props. The text lives in ``text``: a plain string, a JSON component, or
    (1.20.5+) an NBT component compound whose ``text`` child is prose.
    """
    for index, entity in enumerate(container):
        if not hasattr(entity, 'items'):
            continue
        if str(entity.get('id', '')) != _TEXT_DISPLAY_ID:
            continue

        text_tag = entity.get('text')
        if isinstance(text_tag, str):
            field_path = f'{prefix}[{index}].text'
            raw = str(text_tag)
        elif hasattr(text_tag, 'items') and isinstance(text_tag.get('text'), str):
            field_path = f'{prefix}[{index}].text.text'
            raw = str(text_tag['text'])
        else:
            continue

        text = extract_plain_text(raw) if is_likely_json_component(raw) else raw.strip()
        if not text or not is_valid_text(text):
            continue

        block_x, block_y, block_z = _tag_position(entity) or (0, 0, 0)
        entries.append(TextEntry(
            uid=make_uid(None, block_x, block_y, block_z, text, field_path),
            source_file=source_file,
            chunk_x=chunk_x, chunk_z=chunk_z,
            block_x=block_x, block_y=block_y, block_z=block_z,
            field_path=field_path,
            text_type='text_display',
            original_text=text,
            original_component=(raw if is_likely_json_component(raw)
                                else json.dumps(text, ensure_ascii=False)),
        ))


def _extract_book_entries(container, source_file, chunk_x, chunk_z, entries, prefix):
    """Find written/writable books stored as 1.20.5+ item components."""
    _scan_book_components(container, prefix, source_file, chunk_x, chunk_z,
                          entries, (0, 0, 0))


def _scan_book_components(node, path, source_file, chunk_x, chunk_z, entries, coords):
    """Recursively look for ``*_book_content`` components inside a container."""
    if hasattr(node, 'items'):
        position = _tag_position(node)
        if position is not None:
            coords = position

        for key, value in node.items():
            key_str = str(key)
            child_path = f'{path}.{key_str}' if path else key_str
            if key_str in _BOOK_CONTENT_KEYS and hasattr(value, 'items'):
                _append_book_pages(value, child_path, source_file, chunk_x,
                                   chunk_z, entries, coords)
            elif key_str in _SKIP_SUBTREES:
                continue
            elif hasattr(value, 'items') or isinstance(value, list):
                _scan_book_components(value, child_path, source_file, chunk_x,
                                      chunk_z, entries, coords)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _scan_book_components(item, f'{path}[{index}]', source_file,
                                  chunk_x, chunk_z, entries, coords)


def _append_book_pages(component, path, source_file, chunk_x, chunk_z, entries, coords):
    """Append one entry per non-empty page of a book content component."""
    pages = component.get('pages')
    if not isinstance(pages, list):
        return

    block_x, block_y, block_z = coords
    for index, page in enumerate(pages):
        # 1.20.5+ stores each page as {raw: <text>}; older books store the
        # text component (or plain string) directly in the list.
        if hasattr(page, 'items'):
            if 'raw' not in page:
                continue
            page_path = f'{path}.pages[{index}].raw'
            raw = str(page['raw'])
        else:
            page_path = f'{path}.pages[{index}]'
            raw = str(page)

        text = extract_plain_text(raw) if is_likely_json_component(raw) else raw.strip()
        if not text or not is_valid_text(text):
            continue

        entries.append(TextEntry(
            uid=make_uid(None, block_x, block_y, block_z, text, page_path),
            source_file=source_file,
            chunk_x=chunk_x, chunk_z=chunk_z,
            block_x=block_x, block_y=block_y, block_z=block_z,
            field_path=page_path,
            text_type='book',
            original_text=text,
            original_component=(raw if is_likely_json_component(raw)
                                else json.dumps(text, ensure_ascii=False)),
        ))


def _component_leaf(value):
    """Return ``(path_suffix, raw_text, component)`` for one NBT text component."""
    if isinstance(value, str):
        return '', str(value), str(value)
    if hasattr(value, 'items'):
        for key in ('text', 'raw'):
            child = value.get(key)
            if isinstance(child, str):
                return f'.{key}', str(child), str(child)
    return None


_ITEM_NAME_COMPONENTS = (
    ('minecraft:custom_name', 'item_name'),
    ('minecraft:item_name', 'item_name'),
)


def _extract_item_text_entries(node, source_file, chunk_x, chunk_z, entries,
                               path: str = '', coords=(0, 0, 0)):
    """Extract item display names and written-book titles from item stacks.

    Works for block containers, entity items (item frames/armor stands) and
    player inventories. Names are stored either as a plain string or as an NBT
    text-component compound; both are handled.
    """
    block_x, block_y, block_z = coords
    if hasattr(node, 'items'):
        coords = _tag_position(node) or coords
        block_x, block_y, block_z = coords
        display = node.get('display')
        if hasattr(display, 'items') and isinstance(display.get('Lore'), list):
            for index, raw in enumerate(display['Lore']):
                if not isinstance(raw, str) or contains_translate_key(str(raw)):
                    continue
                text = extract_plain_text(str(raw))
                if is_valid_text(text):
                    field_path = f'{path}.display.Lore[{index}]' if path else f'display.Lore[{index}]'
                    entries.append(TextEntry(
                        uid=make_uid(None, block_x, block_y, block_z, text, field_path),
                        source_file=source_file, chunk_x=chunk_x, chunk_z=chunk_z,
                        block_x=block_x, block_y=block_y, block_z=block_z,
                        field_path=field_path, text_type='item_lore',
                        original_text=text, original_component=str(raw)))
        components = node.get('components')
        if components is not None and hasattr(components, 'items'):
            base = f'{path}.components' if path else 'components'
            for key, text_type in _ITEM_NAME_COMPONENTS:
                if key not in components:
                    continue
                leaf = _component_leaf(components[key])
                if leaf is None:
                    continue
                suffix, raw, _ = leaf
                text = extract_plain_text(raw) if is_likely_json_component(raw) else raw.strip()
                if not text or not is_valid_text(text):
                    continue
                field_path = f'{base}.{key}{suffix}'
                entries.append(TextEntry(
                    uid=f"item:{source_file}:{field_path}",
                    source_file=source_file,
                    chunk_x=chunk_x, chunk_z=chunk_z,
                    block_x=block_x, block_y=block_y, block_z=block_z,
                    field_path=field_path,
                    text_type=text_type,
                    original_text=text,
                    original_component=(raw if is_likely_json_component(raw)
                                        else json.dumps(text, ensure_ascii=False)),
                ))

            book = components.get('minecraft:written_book_content')
            if hasattr(book, 'items'):
                leaf = _component_leaf(book.get('title'))
                if leaf is not None:
                    suffix, raw, _ = leaf
                    text = extract_plain_text(raw) if is_likely_json_component(raw) else raw.strip()
                    if text and is_valid_text(text):
                        field_path = f'{base}.minecraft:written_book_content.title{suffix}'
                        entries.append(TextEntry(
                            uid=f"item:{source_file}:{field_path}",
                            source_file=source_file,
                            chunk_x=chunk_x, chunk_z=chunk_z,
                            block_x=block_x, block_y=block_y, block_z=block_z,
                            field_path=field_path,
                            text_type='book_title',
                            original_text=text,
                            original_component=(raw if is_likely_json_component(raw)
                                                else json.dumps(text, ensure_ascii=False)),
                        ))

        for key, value in node.items():
            key_str = str(key)
            if key_str in ('pages', 'Sections', 'sections', 'palette', 'Heightmaps'):
                continue
            if key_str == 'components':
                # A shulker/container component can hold nested item stacks.
                if hasattr(value, 'items'):
                    _extract_item_text_entries(value, source_file, chunk_x, chunk_z,
                                               entries, f'{path}.components' if path else 'components',
                                               coords)
                continue
            if hasattr(value, 'items') or isinstance(value, list):
                child_path = f'{path}.{key_str}' if path else key_str
                _extract_item_text_entries(value, source_file, chunk_x, chunk_z,
                                           entries, child_path, coords)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _extract_item_text_entries(item, source_file, chunk_x, chunk_z, entries,
                                       f'{path}[{index}]', coords)


def _scan_playerdata(map_path, entries):
    """Scan player inventories for named items and book titles."""
    folder = os.path.join(map_path, 'playerdata')
    if not os.path.isdir(folder):
        return
    for name in sorted(os.listdir(folder)):
        if not name.endswith('.dat'):
            continue
        try:
            with gzip.open(os.path.join(folder, name), 'rb') as handle:
                root = nbtlib.File.from_fileobj(BytesIO(handle.read()))
        except Exception:
            continue
        start = len(entries)
        for key in ('Inventory', 'EnderItems'):
            container = root.get(key)
            if isinstance(container, list):
                _extract_item_text_entries(container, f'playerdata/{name}', 0, 0,
                                           entries, path=key)
        walk_nbt_tree(root, f'playerdata/{name}', entries=entries)
        # Books carried by the player also hold pages that need translating.
        _extract_book_entries(root, f'playerdata/{name}', 0, 0, entries, '')
        capture_baselines(entries[start:], root)


def walk_nbt_tree(
    nbt_data: Any,
    source_file: str,
    chunk_x: int = 0,
    chunk_z: int = 0,
    block_x: int = 0,
    block_y: int = 0,
    block_z: int = 0,
    parent_type: Optional[str] = None,
    entries: Optional[list[TextEntry]] = None,
    path_prefix: str = "",
    parent_entity_id: Optional[str] = None,
    uuid: Optional[str] = None,
    coord_x: Optional[int] = None,
    coord_y: Optional[int] = None,
    coord_z: Optional[int] = None,
) -> list[TextEntry]:
    """
    Recursively walk an NBT tree and extract translatable text entries.

    Uses nbtlib's tree structure: TAG_Compound behaves like a dict,
    TAG_List behaves like a list, etc.
    """
    if entries is None:
        entries = []

    # Skip non-container types
    if not hasattr(nbt_data, 'items') and not hasattr(nbt_data, '__iter__'):
        return entries

    # Handle Compound (dict-like)
    if hasattr(nbt_data, 'items'):
        _walk_compound(
            nbt_data, source_file, chunk_x, chunk_z,
            block_x, block_y, block_z,
            parent_type, entries, path_prefix,
            parent_entity_id, uuid, coord_x, coord_y, coord_z
        )

    # Handle List (list-like) - but not the root directly
    elif isinstance(nbt_data, list):
        _walk_list(
            nbt_data, source_file, chunk_x, chunk_z,
            block_x, block_y, block_z,
            parent_type, entries, path_prefix,
            parent_entity_id, uuid, coord_x, coord_y, coord_z
        )

    return entries


def _walk_compound(compound, source_file, chunk_x, chunk_z,
                   block_x, block_y, block_z,
                   parent_type, entries, path_prefix,
                   parent_entity_id, uuid, coord_x, coord_y, coord_z):
    """Walk a TAG_Compound (dict-like) node."""

    # Detect entity context
    entity_id = None
    if 'id' in compound and hasattr(compound['id'], '__str__'):
        entity_id = str(compound['id'])

    entity_uuid = uuid
    if 'UUID' in compound and hasattr(compound['UUID'], '__iter__'):
        uuid_ints = [int(v) for v in compound['UUID']]
        if len(uuid_ints) == 4:
            entity_uuid = ints_to_uuid(uuid_ints)
    elif 'UUIDMost' in compound and 'UUIDLeast' in compound:
        entity_uuid = longs_to_uuid(int(compound['UUIDMost']), int(compound['UUIDLeast']))

    # Extract coordinates
    ex, ey, ez = coord_x, coord_y, coord_z
    if ex is None and 'x' in compound:
        ex = int(compound['x'])
    if ey is None and 'y' in compound:
        ey = int(compound['y'])
    if ez is None and 'z' in compound:
        ez = int(compound['z'])
    if ex is None and 'Pos' in compound and isinstance(compound['Pos'], list) \
            and len(compound['Pos']) == 3:
        # Entities store their position as a list of doubles.
        try:
            ex, ey, ez = (_as_int(compound['Pos'][i]) for i in range(3))
        except (TypeError, ValueError):
            ex, ey, ez = coord_x, coord_y, coord_z

    for key, value in compound.items():
        key_str = str(key)
        current_path = f"{path_prefix}.{key_str}" if path_prefix else key_str

        # Convert nbtlib types to Python native for comparison
        if hasattr(value, 'real'):
            # Numeric nbtlib type
            continue
        value_raw = value

        # Convert nbtlib String to Python str for processing
        if hasattr(value, '__str__') and not hasattr(value, 'items') and not isinstance(value, list):
            value_str = str(value)
        else:
            value_str = None

        if should_skip_field(key_str) and key_str not in ('Equipment', 'ArmorItems', 'HandItems', 'Player'):
            continue
        if is_technical_path(current_path):
            # But still recurse into compound children for tile entities
            if hasattr(value, 'items') or isinstance(value, list):
                walk_nbt_tree(
                    value, source_file, chunk_x, chunk_z,
                    block_x, block_y, block_z,
                    parent_type, entries, current_path,
                    parent_entity_id=entity_id,
                    uuid=entity_uuid,
                    coord_x=ex, coord_y=ey, coord_z=ez
                )
            continue

        # Detect if this is a sign
        detected_type = parent_type
        if entity_id == 'minecraft:sign':
            detected_type = 'sign'
        elif entity_id and entity_id != 'minecraft:sign':
            detected_type = FIELD_TYPE_MAP.get(key_str, parent_type or 'entity_name')

        if detected_type is None:
            detected_type = FIELD_TYPE_MAP.get(key_str)

        if hasattr(value, 'items') or isinstance(value, list):
            # Recurse into containers (Compound, List)
            walk_nbt_tree(
                value, source_file, chunk_x, chunk_z,
                block_x, block_y, block_z,
                detected_type, entries, current_path,
                parent_entity_id=entity_id,
                uuid=entity_uuid,
                coord_x=ex, coord_y=ey, coord_z=ez
            )
        elif value_str is not None:
            _process_string_value(
                value_str, key_str, current_path, source_file,
                chunk_x, chunk_z, ex, ey, ez,
                detected_type, entity_id, entity_uuid, entries
            )


def _walk_list(lst, source_file, chunk_x, chunk_z,
              block_x, block_y, block_z,
              parent_type, entries, path_prefix,
              parent_entity_id, uuid, coord_x, coord_y, coord_z):
    """Walk a TAG_List node."""
    for i, item in enumerate(lst):
        item_path = f"{path_prefix}[{i}]"
        if hasattr(item, 'items') or isinstance(item, list):
            walk_nbt_tree(
                item, source_file, chunk_x, chunk_z,
                block_x, block_y, block_z,
                parent_type, entries, item_path,
                parent_entity_id, uuid, coord_x, coord_y, coord_z
            )
        elif isinstance(item, str):
            # Strings in a list (e.g., book pages)
            if 'pages' in path_prefix:
                item_str = str(item) if not isinstance(item, str) else item
                _process_string_value(
                    item_str, f'pages[{i}]', item_path, source_file,
                    chunk_x, chunk_z, coord_x or 0, coord_y or 0, coord_z or 0,
                    'book', parent_entity_id, uuid, entries
                )


def _process_string_value(value, key, current_path, source_file,
                          chunk_x, chunk_z, bx, by, bz,
                          detected_type, entity_id, entity_uuid, entries):
    """Process a string value: check if translatable, extract text, create entry."""

    if value is None or value.strip().lower() in {'null', 'none'}:
        return

    # Commands need special handling
    if key == 'Command':
        item_text = item_command_text(value)
        if item_text and not extract_customname_from_command(value):
            _append_command_entry(item_text, value, current_path, source_file,
                                  chunk_x, chunk_z, bx, by, bz, entity_uuid, entries, 'command_item')
            return
        command_component = extract_command_text_component(value)
        if command_component:
            text, raw_component = command_component
            if not contains_translate_key(raw_component) and is_valid_text(text):
                # On-screen title/subtitle/actionbar text is more useful when it
                # is not mixed in with ordinary command blocks.
                text_type = 'title' if display_command_kind(value) == 'title' else 'command'
                _append_command_entry(text, value, current_path, source_file,
                                      chunk_x, chunk_z, bx, by, bz,
                                      entity_uuid, entries, text_type)
            return

        stripped = value.strip()
        # Store the FULL command string as original_component so write-back can
        # rebuild it in place (rebuild_component on a bare entitydata string
        # would replace the whole Command and break the command block).
        if stripped.startswith(('"', '{', '[')):
            # NPC dialog stored as a JSON text component command,
            # e.g. Command = "These are some money." or {"text":"..."}.
            text = extract_plain_text(value)
            if is_valid_text(text):
                _append_command_entry(text, value, current_path, source_file,
                                      chunk_x, chunk_z, bx, by, bz,
                                      entity_uuid, entries)
            return
        extracted = extract_customname_from_command(value)
        if extracted and not contains_translate_key(extracted):
            text = extract_plain_text(extracted)
            if is_valid_text(text):
                _append_command_entry(text, value, current_path, source_file,
                                      chunk_x, chunk_z, bx, by, bz,
                                      entity_uuid, entries)
        return

    # Sign texts, CustomName, etc.
    if not is_translatable_field(current_path):
        return

    # Try to extract as JSON text component
    if is_likely_json_component(value) and contains_translate_key(value):
        # Minecraft will localize this component itself using the active
        # language file; translating the key would corrupt the component.
        return
    text = extract_plain_text(value)
    if not text or not text.strip():
        # If extraction yields empty string from a JSON component, skip
        # (empty text components are not translatable)
        if is_likely_json_component(value):
            return
        # Try as raw string (non-JSON)
        s = value.strip().strip('"')
        if is_valid_text(s):
            text = s
        else:
            return
    elif not is_valid_text(text):
        return

    # Determine type
    text_type = detected_type or get_text_type(key, detected_type)

    uid = make_uid(entity_uuid, bx, by, bz, text, current_path)
    entries.append(TextEntry(
        uid=uid,
        source_file=source_file,
        chunk_x=chunk_x, chunk_z=chunk_z,
        block_x=bx, block_y=by, block_z=bz,
        field_path=current_path,
        text_type=text_type,
        original_text=text,
        original_component=value if is_likely_json_component(value) else json.dumps(text, ensure_ascii=False),
    ))


def _append_command_entry(text, original_component, current_path, source_file,
                          chunk_x, chunk_z, bx, by, bz, entity_uuid, entries,
                          text_type='command'):
    """Create a command TextEntry from extracted dialog text."""
    uid = make_uid(entity_uuid, bx, by, bz, text, current_path)
    entries.append(TextEntry(
        uid=uid,
        source_file=source_file,
        chunk_x=chunk_x, chunk_z=chunk_z,
        block_x=bx, block_y=by, block_z=bz,
        field_path=current_path,
        text_type=text_type,
        original_text=text,
        original_component=original_component,
    ))


_SIGN_FIELD_RE = re.compile(r'^(.*)\.Text([1-4])$')


def _sign_group_key(entry: TextEntry):
    """Return the stable identity of one sign, or ``None`` for other text."""
    if entry.text_type != 'sign':
        return None
    match = _SIGN_FIELD_RE.match(entry.field_path)
    if not match:
        return None
    return (
        entry.source_file,
        entry.chunk_x,
        entry.chunk_z,
        entry.block_x,
        entry.block_y,
        entry.block_z,
        match.group(1),
    )


def _merge_sign_entries(entries: list[TextEntry]) -> list[TextEntry]:
    """Merge the non-empty lines of each sign into one translation entry."""
    grouped: dict[tuple, list[tuple[int, TextEntry]]] = {}
    for entry in entries:
        key = _sign_group_key(entry)
        if key is not None:
            match = _SIGN_FIELD_RE.match(entry.field_path)
            grouped.setdefault(key, []).append((int(match.group(2)), entry))

    merged: dict[tuple, TextEntry] = {}
    for key, items in grouped.items():
        if len(items) < 2:
            continue
        items.sort(key=lambda item: item[0])
        lines = [entry for _, entry in items]
        first = lines[0]
        merged[key] = TextEntry(
            uid=first.uid,
            source_file=first.source_file,
            chunk_x=first.chunk_x,
            chunk_z=first.chunk_z,
            block_x=first.block_x,
            block_y=first.block_y,
            block_z=first.block_z,
            field_path=first.field_path,
            text_type='sign',
            original_text='\n'.join(entry.original_text for entry in lines),
            original_component=first.original_component,
            related_field_paths=[entry.field_path for entry in lines],
            related_components=[entry.original_component for entry in lines],
        )
        if all(entry.writeback_baseline for entry in lines):
            merged[key].writeback_baseline = {
                **first.writeback_baseline,
                'fields': [field for entry in lines
                           for field in entry.writeback_baseline['fields']],
                'guards': [guard for guard in first.writeback_baseline['guards']
                           if guard['path'] not in merged[key].related_field_paths],
            }

    if not merged:
        return entries

    result: list[TextEntry] = []
    emitted: set[tuple] = set()
    for entry in entries:
        key = _sign_group_key(entry)
        if key not in merged:
            result.append(entry)
        elif key not in emitted:
            result.append(merged[key])
            emitted.add(key)
    return result


def is_likely_json_component(s: str) -> bool:
    """Check if a string looks like a JSON text component."""
    if not s:
        return False
    s = s.strip()
    return s.startswith('{') or s.startswith('[') or s.startswith('"')


def scan_map(map_path: str, progress_callback: Optional[Callable[[str, float], None]] = None) -> ScanResult:
    """
    Scan a Minecraft map directory and extract all translatable text.

    Supports:
    - Main world: region/*.mca
    - Other dimensions: DIM-1/region/*.mca, DIM1/region/*.mca
    - entities/*.mca
    - level.dat, data/scoreboard.dat

    If no .mca files are found, provides clear guidance.
    """
    import time
    start_time = time.time()

    map_name = os.path.basename(map_path.rstrip('/\\'))
    if progress_callback:
        progress_callback(f"正在扫描 {map_name}...", 0.0)

    # Find all .mca files recursively (support multi-dimension maps)
    mca_files = find_mca_files(map_path)

    # Classify by directory (use both / and os.sep for cross-platform)
    _sep = '/'
    region_files = [f for f in mca_files if _sep + 'region' + _sep in f or f.startswith('region' + _sep)]
    entity_files = [f for f in mca_files if _sep + 'entities' + _sep in f or f.startswith('entities' + _sep)]

    if not region_files:
        # No .mca files found at all — give specific guidance
        if not mca_files:
            error_msg = (
                f"目录中未找到 .mca 文件：\n{map_path}\n\n"
                "可能的原因：\n"
                "  1. 目录层级不对，请直接选择地图存档文件夹\n"
                "     (正确的路径通常是 .minecraft/saves/地图名/)\n"
                "  2. 地图使用了不同的存档格式\n"
                "  3. 该路径下没有 Minecraft 地图存档\n\n"
                "验证方法：在文件夹内搜索是否有 .mca 文件"
            )
            raise ValueError(error_msg)
        else:
            # Has .mca files but none in region/ — user should still know
            warning_msg = (
                f"警告：找到 {len(mca_files)} 个 .mca 文件，但不在 region/ 目录中\n"
                f"可能会跳过部分维度数据"
            )
            if progress_callback:
                progress_callback(warning_msg, 0.05)
            # Continue scanning what we found

    if progress_callback:
        progress_callback(f"找到 {len(region_files)} 个区域文件, {len(entity_files)} 个实体文件", 0.05)

    all_entries = []
    command_warnings = []
    trade_inputs = set()
    skipped_chunks = []
    total_files = len(mca_files)

    for file_idx, rel_path in enumerate(mca_files):
        full_path = os.path.join(map_path, rel_path)
        if progress_callback:
            progress_callback(
                f"正在解析 {os.path.basename(rel_path)} ({file_idx + 1}/{total_files})",
                0.05 + 0.85 * (file_idx / total_files)
            )

        try:
            mca = McaFile(full_path)
            chunks = mca.get_all_chunks()

            for cx, cz in chunks:
                try:
                    nbt_bytes = mca.read_chunk_nbt(cx, cz)
                except Exception as e:
                    skipped_chunks.append(
                        f"{rel_path} [{cx}, {cz}]: {e}"
                    )
                    continue
                if nbt_bytes is None:
                    continue

                try:
                    # Parse binary NBT with nbtlib.File.from_fileobj
                    buf = BytesIO(nbt_bytes)
                    nbt_file = nbtlib.File.from_fileobj(buf)

                    # 1.18+ chunks are flat; older chunks keep a "Level" wrapper.
                    # Entity region files store "Entities" at the root.
                    level = chunk_root(nbt_file)
                    lcx = _as_int(level.get('xPos', level.get('xPosition')), cx)
                    lcz = _as_int(level.get('zPos', level.get('zPosition')), cz)

                    start = len(all_entries)
                    for container_key in ('block_entities', 'TileEntities', 'Entities'):
                        container = level.get(container_key)
                        if not isinstance(container, list):
                            continue

                        trade_inputs.update(collect_trade_inputs(container))

                        # Signs (1.20+ messages lists), books (1.20.5+ item
                        # components) and floating labels (text_display) need
                        # structure-aware extraction; everything else is handled
                        # by the generic walker below.
                        _extract_sign_entries(
                            container, rel_path, lcx, lcz, all_entries, container_key
                        )
                        _extract_book_entries(
                            container, rel_path, lcx, lcz, all_entries, container_key
                        )
                        _extract_text_display_entries(
                            container, rel_path, lcx, lcz, all_entries, container_key
                        )
                        for index, block_entity in enumerate(container):
                            if hasattr(block_entity, 'items'):
                                command = str(block_entity.get('Command', ''))
                                if 'display' in command and ('Name' in command or 'Lore' in command):
                                    leaves = command_items(command)
                                    if not leaves or extract_customname_from_command(command):
                                        command_warnings.append(dict(source_file=rel_path, chunk=[lcx, lcz],
                                            field_path=f'{container_key}[{index}].Command', original_text=command,
                                            reason='无法完整解析物品 NBT' if not leaves else '保留旧实体名称翻译单元，内嵌物品暂缓'))
                                position = _tag_position(block_entity) or (0, 0, 0)
                                _extract_item_text_entries(
                                    block_entity, rel_path, lcx, lcz, all_entries,
                                    path=f'{container_key}[{index}]', coords=position,
                                )
                        walk_nbt_tree(
                            container, rel_path, lcx, lcz,
                            0, 0, 0, entries=all_entries,
                            path_prefix=container_key
                        )
                    capture_baselines(all_entries[start:], level,
                                      '' if level is nbt_file else 'Level', (cx, cz))
                except Exception as e:
                    # Skip chunks that fail to parse, but keep scanning the file.
                    skipped_chunks.append(
                        f"{rel_path} [{cx}, {cz}] 无法解析: {e}"
                    )

            mca.close()
        except Exception as e:
            if progress_callback:
                progress_callback(f"警告: 无法读取 {rel_path}: {e}",
                                  0.05 + 0.85 * ((file_idx + 1) / total_files))

    # Scan level.dat for world name
    level_dat_path = os.path.join(map_path, 'level.dat')
    if os.path.exists(level_dat_path):
        try:
            with gzip.open(level_dat_path, 'rb') as f:
                level_data = f.read()
            buf = BytesIO(level_data)
            level_file = nbtlib.File.from_fileobj(buf)
            start = len(all_entries)
            player = level_file.get('Data', {}).get('Player')
            if hasattr(player, 'items'):
                _extract_item_text_entries(player, 'level.dat', 0, 0, all_entries, 'Data.Player')
                walk_nbt_tree(player, 'level.dat', entries=all_entries, path_prefix='Data.Player')
                _extract_book_entries(player, 'level.dat', 0, 0, all_entries, 'Data.Player')
                capture_baselines(all_entries[start:], level_file)
            # level.dat root holds a single "Data" compound.
            data = level_file.get('Data')
            if hasattr(data, 'items') and 'LevelName' in data:
                name_text = str(data['LevelName'])
                if is_valid_text(name_text) and name_text != map_name:
                    all_entries.append(TextEntry(
                        uid=f"level_name:{name_text}",
                        source_file='level.dat',
                        chunk_x=0, chunk_z=0,
                        block_x=0, block_y=0, block_z=0,
                        field_path='Data.LevelName',
                        text_type='level_name',
                        original_text=name_text,
                        original_component=json.dumps(name_text, ensure_ascii=False),
                    ))
                    capture_baselines(all_entries[-1:], level_file)
        except Exception:
            pass

    # Scan scoreboard.dat
    scoreboard_path = os.path.join(map_path, 'data', 'scoreboard.dat')
    if os.path.exists(scoreboard_path):
        try:
            with gzip.open(scoreboard_path, 'rb') as f:
                sb_data = f.read()
            buf = BytesIO(sb_data)
            sb_file = nbtlib.File.from_fileobj(buf)
            root_key = 'data'
            data = sb_file.get(root_key)
            if not hasattr(data, 'items'):
                root_key = 'Data'
                data = sb_file.get(root_key)
            objectives = data.get('Objectives') if hasattr(data, 'items') else None
            if isinstance(objectives, list):
                for obj_index, obj in enumerate(objectives):
                    if 'DisplayName' in obj:
                        dn = str(obj['DisplayName'])
                        text = extract_plain_text(dn)
                        if is_valid_text(text):
                            all_entries.append(TextEntry(
                                uid=f"scoreboard:{obj_index}:{text}",
                                source_file='data/scoreboard.dat',
                                chunk_x=0, chunk_z=0,
                                block_x=0, block_y=0, block_z=0,
                                field_path=f'{root_key}.Objectives[{obj_index}].DisplayName',
                                text_type='scoreboard',
                                original_text=text,
                                original_component=dn,
                            ))
                            capture_baselines(all_entries[-1:], sb_file)
        except Exception:
            pass

    # Player inventories hold the items the player actually carries, including
    # custom item names and written-book titles.
    _scan_playerdata(map_path, all_entries)

    if progress_callback:
        progress_callback("整理结果...", 0.95)

    mark_trade_inputs(all_entries, trade_inputs)

    # Keep one translation unit per sign so the translator sees the complete
    # multi-line message instead of unrelated one-line fragments.
    all_entries = _merge_sign_entries(all_entries)

    # Collect names referenced by command selectors (`@e[name=...]`) and drop
    # any entry whose text is one of those markers. Translating a marker name
    # breaks the map's mechanics (doors/elevators that open via name selectors).
    protected_names = collect_protected_names(map_path, include_modern=True)
    protected_items = list(command_warnings)
    kept = []
    for entry in all_entries:
        reason = ''
        if entry.text_type == 'command_item':
            leaves = command_items(entry.original_component)
            if not generation_command(entry.original_component) or any(
                    leaf['name'] in protected_names or leaf['value'] in protected_names for leaf in leaves):
                reason = '命令生成/匹配关联未能安全确认'
        if is_protected_marker(entry.original_text, entry.field_path, protected_names):
            reason = '命令引用的受保护物品/实体文本'
        if reason:
            protected_items.append(dict(source_file=entry.source_file, field_path=entry.field_path,
                                        chunk=[entry.chunk_x, entry.chunk_z],
                                        original_text=entry.original_text, reason=reason))
        else:
            kept.append(entry)
    # A protected item's Lore must stay in sync with its identity too.
    owners = {(e.source_file, e.chunk_x, e.chunk_z, e.field_path.rsplit('.', 1)[0])
              for e in all_entries if e.field_path.endswith('.display.Name')
              and e.original_text in protected_names}
    all_entries = []
    for entry in kept:
        owner = entry.field_path.split('.Lore[', 1)[0]
        if entry.text_type == 'item_lore' and (entry.source_file, entry.chunk_x, entry.chunk_z, owner) in owners:
            protected_items.append(dict(source_file=entry.source_file, field_path=entry.field_path,
                                        chunk=[entry.chunk_x, entry.chunk_z], original_text=entry.original_text,
                                        reason='所属物品名称参与命令匹配'))
        else:
            all_entries.append(entry)
    if progress_callback and protected_items:
        progress_callback(f'保留 {len(protected_items)} 条逻辑关联文本原文', 0.96)

    elapsed = (time.time() - start_time) * 1000

    result = ScanResult(
        map_name=map_name,
        map_path=map_path,
        region_files=region_files,
        total_chunks=0,
        entries=all_entries,
        scan_time_ms=elapsed,
        skipped_chunks=skipped_chunks,
        protected_item_texts=protected_items,
    )

    if progress_callback:
        summary = f"扫描完成！找到 {len(all_entries)} 条文本 ({elapsed/1000:.1f} 秒)"
        if protected_items:
            summary += f'；保留 {len(protected_items)} 条关联或待核实文本'
        if skipped_chunks:
            summary += f"；跳过 {len(skipped_chunks)} 个损坏区块"
        progress_callback(summary, 1.0)

    return result
