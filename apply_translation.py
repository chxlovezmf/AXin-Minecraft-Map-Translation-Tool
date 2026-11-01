#!/usr/bin/env python3
"""Apply translations from a translation JSON file back into Minecraft map files.

Usage:
    python apply_translation.py <map_path> <translation.json> [--backup] [--dry-run]

This module reads the translation JSON, maps entries to .mca chunk data,
reconstructs text components, and writes back the modified chunks.
"""

import json
import os
import sys
import shutil
import zlib
import gzip
import re
import tempfile
from io import BytesIO
from typing import Optional

import nbtlib

from mca_reader import McaFile
from text_extractor import rebuild_component, rebuild_command_text_component
from protected_names import collect_protected_names, is_protected_marker


def apply_translations(
    map_path: str,
    translations_path: str,
    create_backup: bool = True,
    dry_run: bool = False,
    progress_callback=None,
) -> dict:
    """
    Apply translations from a JSON file to the map files.

    Args:
        map_path: Path to the Minecraft map root directory
        translations_path: Path to the translation JSON file
        create_backup: Whether to create .bak files before modifying
        dry_run: If True, only show what would be done without writing
        progress_callback: Optional callback(message, progress_0_1)

    Returns:
        dict with stats: total, applied, failed, skipped
    """
    # Load translations
    with open(translations_path, 'r', encoding='utf-8') as f:
        trans_data = json.load(f)

    entries = trans_data.get('entries', [])
    if not entries:
        raise ValueError("翻译文件中没有条目")

    # Entity marker names referenced by command selectors (`@e[name=...]`) must
    # not be overwritten — the map's mechanics (doors, elevators) depend on them.
    protected_names = collect_protected_names(map_path)
    protected_skipped = 0
    if protected_names:
        kept = []
        for entry in entries:
            if is_protected_marker(entry.get('original_text', ''), entry.get('field_path', ''), protected_names):
                protected_skipped += 1
            else:
                kept.append(entry)
        entries = kept
        if protected_skipped and progress_callback:
            progress_callback(f"跳过 {protected_skipped} 条受保护的标记名 (命令引用)", 0.0)
        if not entries:
            raise ValueError("全部条目均为受保护的标记名，无可写入内容")

    # Group entries by source file
    by_file: dict[str, list[dict]] = {}
    for entry in entries:
        if not entry.get('translation'):
            continue
        sf = entry.get('source_file', '')
        if sf not in by_file:
            by_file[sf] = []
        by_file[sf].append(entry)

    stats = {
        'total': len(entries),
        'applied': 0,
        'failed': 0,
        'skipped': 0,
        'protected_skipped': protected_skipped,
        'files_modified': 0,
        'files_total': len(by_file),
    }

    if dry_run:
        if progress_callback:
            msg = f"[DRY RUN] 将修改 {len(by_file)} 个文件中的 {len(entries)} 条文本"
            progress_callback(msg, 1.0)
        return {**stats, 'dry_run': True}

    # Create backup of entire map directory
    if create_backup:
        backup_dir = map_path.rstrip('/\\') + '.bak'
        if not os.path.exists(backup_dir):
            if progress_callback:
                progress_callback(f"创建备份: {backup_dir}", 0.0)
            shutil.copytree(map_path, backup_dir)
            stats['backup_path'] = backup_dir

    total_files = len(by_file)
    for file_idx, (rel_path, file_entries) in enumerate(by_file.items()):
        full_path = os.path.join(map_path, rel_path)

        if progress_callback:
            progress_callback(
                f"处理: {rel_path} ({file_idx + 1}/{total_files})",
                (file_idx + 1) / total_files
            )

        if not os.path.exists(full_path):
            if progress_callback:
                progress_callback(f"跳过: {rel_path} (文件不存在)", None)
            stats['skipped'] += len(file_entries)
            continue

        # Handle level.dat and scoreboard.dat differently
        if rel_path in ('level.dat', 'data/scoreboard.dat'):
            try:
                ok = _apply_to_gzip_nbt(rel_path, full_path, file_entries)
                if ok:
                    stats['applied'] += len(file_entries)
                    stats['files_modified'] += 1
                else:
                    stats['failed'] += len(file_entries)
            except Exception as e:
                if progress_callback:
                    progress_callback(f"失败: {rel_path}: {e}", None)
                stats['failed'] += len(file_entries)
            continue

        if not rel_path.endswith('.mca'):
            stats['skipped'] += len(file_entries)
            continue

        # Apply to .mca file
        try:
            ok = _apply_to_mca(full_path, file_entries)
            if ok:
                stats['applied'] += len(file_entries)
                stats['files_modified'] += 1
            else:
                stats['failed'] += len(file_entries)
        except Exception as e:
            if progress_callback:
                progress_callback(f"失败: {rel_path}: {e}", None)
            stats['failed'] += len(file_entries)

    return stats


def _entry_to_nbt_path(entry: dict) -> tuple:
    """Convert a field_path like 'TileEntities[3].Text1' into (path_parts, field_name)."""
    path = entry.get('field_path', '')
    # Split by dots
    parts = path.split('.')
    return parts


def _nbt_field_exists(nbt_root, field_path: str) -> bool:
    """Check that a normal compound field exists before a grouped write."""
    parts = field_path.split('.')
    if not parts or '[' in parts[-1]:
        return False
    current = nbt_root
    for part in parts[:-1]:
        if '[' in part and ']' in part:
            name, idx_str = part.split('[', 1)
            try:
                idx = int(idx_str.rstrip(']'))
            except ValueError:
                return False
            if not hasattr(current, 'items') or name not in current:
                return False
            values = current[name]
            if not isinstance(values, list) or idx >= len(values):
                return False
            current = values[idx]
        else:
            if not hasattr(current, 'items') or part not in current:
                return False
            current = current[part]
    return hasattr(current, 'items') and parts[-1] in current


def _split_group_translation(translation: str, field_count: int) -> list[str]:
    """Map a grouped translation back to its original sign-line count."""
    if field_count <= 0:
        return []
    normalized = (translation or '').replace('\r\n', '\n').replace('\r', '\n')
    lines = normalized.split('\n')
    if len(lines) > field_count:
        # Keep all translated content instead of silently dropping overflow.
        lines = lines[:field_count - 1] + [' '.join(lines[field_count - 1:])]
    return lines + [''] * (field_count - len(lines))


def _find_and_replace_group_in_nbt(nbt_root, entry: dict, field_paths: list[str]) -> bool:
    """Write one multi-line sign translation back to its individual fields."""
    if not all(_nbt_field_exists(nbt_root, path) for path in field_paths):
        return False

    components = entry.get('original_components', [])
    lines = _split_group_translation(entry.get('translation', ''), len(field_paths))
    for index, field_path in enumerate(field_paths):
        line_entry = dict(entry)
        line_entry.pop('field_paths', None)
        line_entry.pop('original_components', None)
        line_entry['field_path'] = field_path
        line_entry['translation'] = lines[index]
        if isinstance(components, list) and index < len(components):
            line_entry['original_component'] = components[index]
        if not _find_and_replace_in_nbt(nbt_root, line_entry):
            return False
    return True


def is_plain_book_page(field_path: str, value: str) -> bool:
    """Check if an NBT book page field holds a plain string (not a JSON component).

    Minecraft stores written_book pages as JSON text components but
    writable_book (unsigned book) pages as plain strings. Write-back must
    preserve each format — wrapping a plain string in JSON quotes makes the
    game render the literal quotes.
    """
    if not re.search(r'pages\[\d+\]$', field_path):
        return False
    s = (value or '').strip()
    return not (s.startswith('{') or s.startswith('[') or s.startswith('"'))


def _is_plain_string(value: str) -> bool:
    """Whether an NBT string holds a plain string rather than a JSON text
    component (which starts with a quote, brace, or bracket)."""
    s = (value or '').strip()
    return not (s.startswith('{') or s.startswith('[') or s.startswith('"'))


def _rebuild_command(original_command: str, translation: str) -> str:
    """Rebuild a Command field with the translation, preserving command structure.

    Handles three formats:
    - JSON text component command (starts with '"'): whole string IS the
      component, so replace it wholesale.
    - entitydata/summon-style command containing CustomName:"...": only the
      quoted CustomName text is replaced, keeping the prefix/UUID/attributes.
    - Anything else: fall back to rebuild_component.
    """
    stripped = original_command.strip()
    rebuilt_display_command = rebuild_command_text_component(original_command, translation)
    if rebuilt_display_command is not None:
        return rebuilt_display_command
    if stripped.startswith('"'):
        return rebuild_component(stripped, translation)
    m = re.search(r'(CustomName:\s*")([^"\\]*(?:\\.[^"\\]*)*)(")', original_command)
    quote = '"'
    if not m:
        m = re.search(r"(CustomName:\s*')([^'\\]*(?:\\.[^'\\]*)*)(')", original_command)
        quote = "'"
    if m:
        escaped = translation.replace('\\', '\\\\')
        if quote == '"':
            escaped = escaped.replace('"', '\\"')
        else:
            escaped = escaped.replace("'", "\\'")
        return original_command[:m.start(2)] + escaped + original_command[m.end(2):]
    # A command we do not explicitly understand is executable map logic, not
    # plain text. Leaving it untouched prevents a translation write from
    # replacing a working command with JSON and breaking map mechanics.
    return original_command


def _find_and_replace_in_nbt(nbt_root, entry: dict) -> bool:
    """Find the target field in an NBT tree and replace its text."""
    field_paths = entry.get('field_paths')
    if isinstance(field_paths, list) and len(field_paths) > 1:
        return _find_and_replace_group_in_nbt(nbt_root, entry, field_paths)

    field_path = entry.get('field_path', '')
    translation = entry.get('translation', '')
    original_component = entry.get('original_component', '')
    uid = entry.get('uid', '')

    parts = field_path.split('.')
    if not parts:
        return False

    # Navigate to the parent compound, last part is the field name
    target_field = parts[-1]
    parent_parts = parts[:-1]

    current = nbt_root
    for part in parent_parts:
        # Handle list indexing like TileEntities[3]
        if '[' in part and ']' in part:
            name, idx_str = part.split('[', 1)
            idx = int(idx_str.rstrip(']'))
            if hasattr(current, 'items') and name in current:
                lst = current[name]
                if isinstance(lst, list) and idx < len(lst):
                    current = lst[idx]
                else:
                    return False
            else:
                return False
        else:
            if hasattr(current, 'items') and part in current:
                current = current[part]
            else:
                return False

    if not hasattr(current, 'items'):
        return False

    # target_field may itself be a list index, e.g. 'pages[0]' for book pages
    m = re.match(r'^(.+)\[(\d+)\]$', target_field)
    if m:
        name, idx_str = m.groups()
        idx = int(idx_str)
        if name not in current:
            return False
        lst = current[name]
        if not isinstance(lst, list) or idx >= len(lst):
            return False
        old_value = str(lst[idx])
        # Book pages come in two storage formats: writable_book stores plain
        # strings, written_book stores JSON text components. Rebuild the page
        # in its original format — wrapping a plain string in JSON quotes would
        # make the game render the literal quotes.
        if is_plain_book_page(field_path, old_value):
            new_value = translation
        elif original_component:
            new_value = rebuild_component(original_component, translation)
        else:
            new_value = rebuild_component(old_value, translation)
        lst[idx] = nbtlib.String(new_value)
        return True

    if target_field not in current:
        return False

    old_value = str(current[target_field])

    # Rebuild the text. Command fields keep their command structure; other
    # JSON text components are rebuilt wholesale.
    if original_component:
        if target_field == 'LevelName':
            # level.dat stores the world name as a plain NBT string. The
            # scanner keeps a JSON-encoded copy only for export consistency;
            # writing that JSON wrapper would make the game show quotation
            # marks in the world list.
            new_value = translation
        elif target_field == 'Command':
            new_value = _rebuild_command(original_component, translation)
        elif target_field == 'CustomName' and _is_plain_string(old_value):
            # Entity CustomName is often a plain string marker (e.g. "door").
            # Wrapping it in JSON quotes makes the game render the literal
            # quotes. Only rebuild when the NBT value is actually a JSON text
            # component (starts with a quote/brace/bracket).
            new_value = translation
        else:
            new_value = rebuild_component(original_component, translation)
    else:
        # Direct string replacement
        new_value = translation

    # Convert to nbtlib String
    current[target_field] = nbtlib.String(new_value)
    return True


def _apply_to_mca(mca_path: str, entries: list[dict]) -> bool:
    """Apply translations to a .mca file."""
    mca = McaFile(mca_path)
    applied_any = False

    # Group entries by chunk
    by_chunk = {}
    for entry in entries:
        chunk_x = entry.get('chunk', [0, 0])[0]
        chunk_z = entry.get('chunk', [0, 0])[1]
        key = (chunk_x, chunk_z)
        if key not in by_chunk:
            by_chunk[key] = []
        by_chunk[key].append(entry)

    for (cx, cz), chunk_entries in by_chunk.items():
        if not mca.has_chunk(cx, cz):
            continue

        raw_bytes = mca.read_chunk_raw(cx, cz)
        if raw_bytes is None:
            continue

        try:
            buf = BytesIO(raw_bytes)
            nbt_file = nbtlib.File.from_fileobj(buf)
        except Exception:
            continue

        # Find the root compound (Level)
        modified = False
        for key in nbt_file.keys():
            child = nbt_file[key]
            if not hasattr(child, 'items'):
                continue
            for entry in chunk_entries:
                if _find_and_replace_in_nbt(child, entry):
                    modified = True

        if modified:
            # Serialize back to NBT bytes
            with tempfile.NamedTemporaryFile(suffix='.nbt', delete=False) as tmp:
                tmpname = tmp.name
            nbt_file.save(tmpname)
            with open(tmpname, 'rb') as f:
                new_nbt_bytes = f.read()
            os.unlink(tmpname)

            mca.write_chunk(cx, cz, new_nbt_bytes)
            applied_any = True

    mca.close()
    return applied_any


def _apply_to_gzip_nbt(rel_path: str, full_path: str, entries: list[dict]) -> bool:
    """Apply translations to a gzipped NBT file (level.dat, scoreboard.dat)."""

    with open(full_path, 'rb') as f:
        compressed = f.read()
    decompressed = gzip.decompress(compressed)

    buf = BytesIO(decompressed)
    nbt_file = nbtlib.File.from_fileobj(buf)

    modified = False
    for key in nbt_file.keys():
        child = nbt_file[key]
        if not hasattr(child, 'items'):
            continue
        for entry in entries:
            if _find_and_replace_in_nbt(child, entry):
                modified = True

    if modified:
        with tempfile.NamedTemporaryFile(suffix='.nbt', delete=False) as tmp:
            tmpname = tmp.name
        nbt_file.save(tmpname)
        with open(tmpname, 'rb') as f:
            new_nbt_bytes = f.read()
        os.unlink(tmpname)

        compressed = gzip.compress(new_nbt_bytes)
        with open(full_path, 'wb') as f:
            f.write(compressed)
        return True

    return False


def main():
    """CLI entry point."""
    if len(sys.argv) < 3:
        print("用法: python apply_translation.py <地图目录> <翻译文件.json> [--no-backup] [--dry-run]")
        sys.exit(1)

    map_path = sys.argv[1]
    trans_path = sys.argv[2]
    create_backup = '--no-backup' not in sys.argv
    dry_run = '--dry-run' in sys.argv

    def progress(msg, pct):
        if pct is not None:
            bar = '█' * int(pct * 30) + '░' * (30 - int(pct * 30))
            print(f"\r{bar} {pct*100:.0f}% - {msg}", end='', flush=True)
        else:
            print(f"\n{msg}")

    print(f"应用翻译: {map_path}")
    stats = apply_translations(map_path, trans_path, create_backup, dry_run, progress)

    print()
    if dry_run:
        print(f"[DRY RUN] 将修改 {stats['files_total']} 个文件，{stats['total']} 条文本")
    else:
        print(f"完成! 修改了 {stats['files_modified']} 个文件，{stats['applied']} 条文本")
        if stats.get('backup_path'):
            print(f"备份: {stats['backup_path']}")


if __name__ == '__main__':
    main()
