#!/usr/bin/env python3
"""Rebuild translated Minecraft text and inspect legacy translation JSON.

Usage:
    python apply_translation.py <map_path> <translation.json> --dry-run
"""

import json
import sys
import re

import nbtlib

from item_text import rebuild_item_command
from text_extractor import rebuild_component, rebuild_command_text_component, extract_customname_from_command
from protected_names import collect_protected_names, is_protected_marker
from safe_files import CopyError, require_complete_map


LEGACY_WRITEBACK_DISABLED = '已暂停旧版直接回写以保护原地图。请在图形界面使用「应用译文 / 任务」回写工作副本。'


def apply_translations(
    map_path: str,
    translations_path: str,
    create_backup: bool = True,
    dry_run: bool = False,
    progress_callback=None,
) -> dict:
    """
    Inspect a legacy translation JSON in dry-run mode.

    Args:
        map_path: Path to the Minecraft map root directory
        translations_path: Path to the translation JSON file
        create_backup: Retained for existing callers
        dry_run: Must be True to inspect the JSON without writing
        progress_callback: Optional callback(message, progress_0_1)

    Returns:
        dict with stats: total, applied, failed, skipped
    """
    require_complete_map(map_path)
    if not dry_run:
        raise CopyError(LEGACY_WRITEBACK_DISABLED)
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

    if progress_callback:
        msg = f"[DRY RUN] 涉及 {len(by_file)} 个文件中的 {len(entries)} 条文本"
        progress_callback(msg, 1.0)
    return {**stats, 'dry_run': True}

def _resolve_path(nbt_root, parts: list[str]):
    """Walk dotted field parts, supporting list indexes such as ``Items[3]``."""
    current = nbt_root
    for part in parts:
        match = re.match(r'^(.+)\[(\d+)\]$', part)
        if match:
            name, index = match.group(1), int(match.group(2))
            if not hasattr(current, 'items') or name not in current:
                return None
            values = current[name]
            if not isinstance(values, list) or index >= len(values):
                return None
            current = values[index]
        else:
            if not hasattr(current, 'items') or part not in current:
                return None
            current = current[part]
    return current


def _nbt_field_exists(nbt_root, field_path: str) -> bool:
    """Check that a field (including a list element) exists before a grouped write."""
    parts = field_path.split('.')
    if not parts or not field_path:
        return False
    return _resolve_path(nbt_root, parts) is not None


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
    item_result = (None if extract_customname_from_command(original_command)
                   else rebuild_item_command(original_command, translation))
    if item_result is not None:
        return item_result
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
        original_name = extract_customname_from_command(original_command)
        replacement = (rebuild_component(original_name, translation)
                       if original_name and not _is_plain_string(original_name) else translation)
        escaped = replacement.replace('\\', '\\\\')
        if quote == '"':
            escaped = escaped.replace('"', '\\"')
        else:
            escaped = escaped.replace("'", "\\'")
        return original_command[:m.start(2)] + escaped + original_command[m.end(2):]
    # A command we do not explicitly understand is executable map logic, not
    # plain text. Leaving it untouched prevents a translation write from
    # replacing a working command with JSON and breaking map mechanics.
    return original_command


def _replacement_value(field, old, original_component, translation, indexed=False):
    """Calculate the existing writer's intended string without mutating NBT."""
    if (field == 'Name' or field.startswith('Lore[')) and re.findall(r'§.', old) != re.findall(r'§.', translation):
        raise ValueError('物品格式码发生变化')
    if not indexed and field == 'Command':
        return _rebuild_command(original_component or old, translation)
    if (not indexed and field == 'LevelName') or _is_plain_string(old):
        return translation
    return rebuild_component(original_component or old, translation)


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
    if not parts or not field_path:
        return False

    target_field = parts[-1]
    parent = _resolve_path(nbt_root, parts[:-1])
    if parent is None or not hasattr(parent, 'items'):
        return False

    # target_field may itself be a list index, e.g. 'pages[0]' or 'messages[1]'
    match = re.match(r'^(.+)\[(\d+)\]$', target_field)
    if match:
        name, index = match.group(1), int(match.group(2))
        if name not in parent:
            return False
        values = parent[name]
        if not isinstance(values, list) or index >= len(values):
            return False
        old_value = str(values[index])
        new_value = _replacement_value(target_field, old_value, original_component,
                                       translation, indexed=True)
        values[index] = nbtlib.String(new_value)
        return True

    if target_field not in parent:
        return False
    old_value = str(parent[target_field])

    # Rebuild the text. Command fields keep their command structure; plain NBT
    # strings stay plain (wrapping them in JSON would show quotation marks);
    # JSON text components are rebuilt wholesale.
    new_value = _replacement_value(target_field, old_value, original_component, translation)

    parent[target_field] = nbtlib.String(new_value)
    return True


def main():
    """CLI entry point."""
    if len(sys.argv) < 3:
        print("用法: python apply_translation.py <地图目录> <翻译文件.json> --dry-run")
        sys.exit(1)

    map_path = sys.argv[1]
    trans_path = sys.argv[2]
    dry_run = '--dry-run' in sys.argv

    def progress(msg, pct):
        if pct is not None:
            bar = '█' * int(pct * 30) + '░' * (30 - int(pct * 30))
            print(f"\r{bar} {pct*100:.0f}% - {msg}", end='', flush=True)
        else:
            print(f"\n{msg}")

    print(f"检查译文: {map_path}")
    try:
        stats = apply_translations(map_path, trans_path, dry_run=dry_run, progress_callback=progress)
    except CopyError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)

    print()
    print(f"[DRY RUN] 涉及 {stats['files_total']} 个文件，{stats['total']} 条文本")


if __name__ == '__main__':
    main()
