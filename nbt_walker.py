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

from models import TextEntry, ScanResult
from mca_reader import McaFile, find_mca_files
from text_extractor import (
    extract_plain_text,
    should_skip_field,
    is_technical_path,
    is_translatable_field,
    extract_customname_from_command,
    extract_command_text_component,
    contains_translate_key,
)
from utils import ints_to_uuid, longs_to_uuid, make_uid
from protected_names import collect_protected_names, is_protected_marker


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
    # Skip single non-CJK characters (e.g. '@' placeholder CustomName).
    # Single CJK chars are valid — translated maps commonly have one-character
    # words like '钱' (money), and dropping them hides real translations.
    if len(stripped) == 1 and not ('一' <= stripped <= '鿿'):
        return False
    return True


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

        if should_skip_field(key_str):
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
        command_component = extract_command_text_component(value)
        if command_component:
            text, raw_component = command_component
            if not contains_translate_key(raw_component) and is_valid_text(text):
                _append_command_entry(text, value, current_path, source_file,
                                      chunk_x, chunk_z, bx, by, bz,
                                      entity_uuid, entries)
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
                          chunk_x, chunk_z, bx, by, bz, entity_uuid, entries):
    """Create a command TextEntry from extracted dialog text."""
    uid = make_uid(entity_uuid, bx, by, bz, text, current_path)
    entries.append(TextEntry(
        uid=uid,
        source_file=source_file,
        chunk_x=chunk_x, chunk_z=chunk_z,
        block_x=bx, block_y=by, block_z=bz,
        field_path=current_path,
        text_type='command',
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

                    # The root compound's children are top-level File keys
                    # Usually: "" -> Level
                    # Navigate: Level contains TileEntities, Entities
                    level = None
                    for key in nbt_file.keys():
                        child = nbt_file[key]
                        if hasattr(child, 'items') and not isinstance(child, str):
                            # This is a Compound - check if it has Level-like content
                            if ('TileEntities' in child or 'Entities' in child
                                or 'Sections' in child or 'xPosition' in child):
                                if 'xPosition' in child:
                                    level = child
                                    break
                            # Also check: maybe level IS the child and it has sub-compounds
                            # that contain the data
                            level = child
                            break

                    if level is not None:
                        lcx = int(getattr(level.get('xPosition', None), 'real', cx))
                        lcz = int(getattr(level.get('zPosition', None), 'real', cz))

                        # Walk TileEntities
                        if 'TileEntities' in level:
                            tile_entities = level['TileEntities']
                            if isinstance(tile_entities, list):
                                walk_nbt_tree(
                                    tile_entities, rel_path, lcx, lcz,
                                    0, 0, 0, entries=all_entries,
                                    path_prefix='TileEntities'
                                )

                        # Walk Entities
                        if 'Entities' in level:
                            entities = level['Entities']
                            if isinstance(entities, list):
                                walk_nbt_tree(
                                    entities, rel_path, lcx, lcz,
                                    0, 0, 0, entries=all_entries,
                                    path_prefix='Entities'
                                )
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
            # level.dat root is a compound with "Data" key
            # File keys may be the root compound name (often "")
            for key in level_file.keys():
                child = level_file[key]
                if hasattr(child, 'items') and 'Data' in child:
                    data = child['Data']
                    if 'LevelName' in data:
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
            for key in sb_file.keys():
                child = sb_file[key]
                if hasattr(child, 'items') and 'data' in child:
                    data = child['data']
                    if 'Objectives' in data:
                        for obj_index, obj in enumerate(data['Objectives']):
                            if 'DisplayName' in obj:
                                dn = str(obj['DisplayName'])
                                text = extract_plain_text(dn)
                                if is_valid_text(text):
                                    all_entries.append(TextEntry(
                                        uid=f"scoreboard:{obj_index}:{text}",
                                        source_file='data/scoreboard.dat',
                                        chunk_x=0, chunk_z=0,
                                        block_x=0, block_y=0, block_z=0,
                                        field_path=f'data.Objectives[{obj_index}].DisplayName',
                                        text_type='scoreboard',
                                        original_text=text,
                                        original_component=dn,
                                    ))
        except Exception:
            pass

    if progress_callback:
        progress_callback("整理结果...", 0.95)

    # Keep one translation unit per sign so the translator sees the complete
    # multi-line message instead of unrelated one-line fragments.
    all_entries = _merge_sign_entries(all_entries)

    # Collect names referenced by command selectors (`@e[name=...]`) and drop
    # any entry whose text is one of those markers. Translating a marker name
    # breaks the map's mechanics (doors/elevators that open via name selectors).
    protected_names = collect_protected_names(map_path)
    if protected_names:
        before = len(all_entries)
        all_entries = [
            e for e in all_entries
            if not is_protected_marker(e.original_text, e.field_path, protected_names)
        ]
        if progress_callback:
            progress_callback(
                f"跳过 {before - len(all_entries)} 条受保护的标记名 (命令引用)",
                0.96,
            )

    elapsed = (time.time() - start_time) * 1000

    result = ScanResult(
        map_name=map_name,
        map_path=map_path,
        region_files=region_files,
        total_chunks=0,
        entries=all_entries,
        scan_time_ms=elapsed,
        skipped_chunks=skipped_chunks,
    )

    if progress_callback:
        summary = f"扫描完成！找到 {len(all_entries)} 条文本 ({elapsed/1000:.1f} 秒)"
        if skipped_chunks:
            summary += f"；跳过 {len(skipped_chunks)} 个损坏区块"
        progress_callback(summary, 1.0)

    return result
