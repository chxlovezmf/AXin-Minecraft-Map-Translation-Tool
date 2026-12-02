"""Build and evaluate exact, read-only NBT writeback plans."""

from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
import gzip
import hashlib
from io import BytesIO
import re

import nbtlib

from apply_translation import _replacement_value, _resolve_path, _split_group_translation
from item_text import item_evidence, is_legacy_item_field
from mca_reader import McaFile
from protected_names import is_protected_marker
from safe_files import CopyError, require_complete_map, safe_relative


class Unsupported(ValueError):
    pass


def _identity(compound):
    for keys in (('UUID',), ('UUIDMost', 'UUIDLeast'), ('x', 'y', 'z'),
                 ('Slot', 'id'), ('Slot',), ('Name',)):
        if all(key in compound for key in keys):
            return [[key, compound[key].snbt()] for key in keys]
    return [['compound_sha256', hashlib.sha256(compound.snbt().encode()).hexdigest()]]


def _field(root, path):
    """Resolve a leaf and capture the identities of enclosing list objects."""
    current, anchors, ambiguous = root, [], False
    for part in path.split('.'):
        if not hasattr(current, 'items'):
            raise LookupError(path)
        match = re.fullmatch(r'(.+)\[(\d+)\]', part)
        if match:
            name, index = match.group(1), int(match.group(2))
            values = current.get(name)
            if not isinstance(values, list) or index >= len(values):
                raise LookupError(path)
            current = values[index]
            if isinstance(current, nbtlib.Compound):
                identity = _identity(current)
                anchors.append(identity)
                ambiguous |= sum(isinstance(item, nbtlib.Compound) and _identity(item) == identity
                                 for item in values) > 1
        else:
            if part not in current:
                raise LookupError(path)
            current = current[part]
    if not isinstance(current, nbtlib.String):
        raise Unsupported(f'目标不是 NBT 字符串：{path}')
    return {'path': path, 'type': 'String', 'value': str(current),
            'anchors': anchors, 'ambiguous': ambiguous}


def capture_baselines(entries, root, root_path='', slot=None):
    """Capture raw fields while the scanner still has the exact parsed chunk."""
    position = _chunk_position(root) if slot is not None else {}
    for entry in entries:
        paths = entry.related_field_paths or [entry.field_path]
        try:
            fields = [_field(root, path) for path in paths]
            guards = []
            first = paths[0]
            if entry.text_type == 'sign':
                if re.search(r'\.Text[1-4]$', first):
                    siblings = [first[:-1] + str(i) for i in range(1, 5)]
                elif re.search(r'\.messages\[\d+\]$', first):
                    siblings = [first.rsplit('[', 1)[0] + f'[{i}]' for i in range(4)]
                else:
                    siblings = []
                for path in siblings:
                    if path not in paths:
                        guards.append({'path': path, 'value': _guard_value(root, path)})
        except (LookupError, Unsupported):
            continue
        entry.writeback_baseline = {'root': root_path, 'slot': list(slot) if slot else None,
                                    'source_file': entry.source_file, 'fields': fields,
                                    'guards': guards, 'chunk_position': position}
        if entry.text_type == 'command_item' or is_legacy_item_field(first):
            entry.writeback_baseline['item_evidence'] = item_evidence(
                root, first, entry.original_component if entry.text_type == 'command_item' else '', _resolve_path)


def _chunk_position(root):
    return {key: root[key].snbt() for key in ('xPos', 'zPos', 'xPosition', 'zPosition', 'Position')
            if key in root}


def _guard_value(root, path):
    tag = _resolve_path(root, path.split('.'))
    return tag.snbt() if tag is not None else None


def target_fields(entry):
    baseline = entry.get('baseline')
    if not baseline:
        return None
    fields = baseline['fields']
    components = entry['components']
    lines = (_split_group_translation(entry['translation'], len(fields))
             if len(fields) > 1 else [entry['translation']])
    result = []
    for field, component, line in zip(fields, components, lines, strict=True):
        name = field['path'].rsplit('.', 1)[-1]
        target = _replacement_value(name, field['value'], component, line, name.endswith(']'))
        if name == 'Command' and target == field['value'] and line != entry['original_text']:
            raise Unsupported('无法重建此命令的译文')
        result.append({'path': field['path'], 'type': field['type'], 'value': target})
    return result


def _object_keys(entry):
    baseline = entry.get('baseline')
    if baseline:
        for field in baseline['fields']:
            yield (entry['source_file'], tuple(baseline['slot'] or ()),
                   baseline['root'], field['path'])


def build_plan(copy_root, entries, protected_names):
    require_complete_map(copy_root)
    counts = Counter(key for entry in entries if entry['translation'].strip()
                     for key in _object_keys(entry))
    # Scan entries arrive in file order, but selected entries need not.
    by_file = {}
    for entry in entries:
        by_file.setdefault(entry['source_file'], []).append(entry)
    outcomes = {}
    for source_file, file_entries in by_file.items():
        with ExitStack() as stack:
            cache = {}
            last_slot, last_document = None, None

            def read_root(slot):
                nonlocal last_slot, last_document
                key = tuple(slot or ())
                if key != last_slot:
                    path = safe_relative(copy_root, source_file)
                    if path.suffix == '.mca' and len(key) == 2:
                        if 'mca' not in cache:
                            cache['mca'] = stack.enter_context(McaFile(str(path)))
                        mca = cache['mca']
                        mca.validate_chunk_storage(*key)
                        data = mca.read_chunk_raw(*key)
                        if data is None:
                            raise Unsupported('区块数据不可读或压缩格式不支持')
                    elif not key and (source_file in ('level.dat', 'data/scoreboard.dat')
                                      or re.fullmatch(r'playerdata/[^/]+\.dat', source_file)):
                        with gzip.open(path, 'rb') as handle:
                            data = handle.read()
                    else:
                        raise Unsupported('不支持此文件或区块定位格式')
                    last_document = nbtlib.File.from_fileobj(BytesIO(data))
                    last_slot = key
                return last_document

            def slot_key(entry):
                return tuple((entry.get('baseline') or {}).get('slot') or ())

            for entry in sorted(file_entries, key=slot_key):
                outcomes[entry['entry_id']] = _check_entry(entry, counts, protected_names, read_root)
    return [{'entry_id': entry['entry_id'], 'status': outcomes[entry['entry_id']][0],
             'reason': outcomes[entry['entry_id']][1]} for entry in entries]


def entry_root(document, baseline):
    path = baseline['root']
    root = _resolve_path(document, path.split('.')) if path else document
    if root is None:
        raise LookupError('NBT 根不存在')
    return root


def replace_string(root, path, before, after):
    parts = path.split('.')
    parent = _resolve_path(root, parts[:-1]) if len(parts) > 1 else root
    leaf = parts[-1]
    match = re.fullmatch(r'(.+)\[(\d+)\]', leaf)
    if match:
        parent, leaf = parent[match.group(1)], int(match.group(2))
    current = parent[leaf]
    if not isinstance(current, nbtlib.String) or str(current) != before:
        raise ValueError(f'写入前字段已变化：{path}')
    parent[leaf] = nbtlib.String(after)


def _check_entry(entry, counts, protected_names, read_root, *, verified_target=False):
    if not entry['translation'].strip():
        return 'skipped', '未填写译文'
    if is_protected_marker(entry['original_text'], entry['field_path'], protected_names):
        return 'protected', '命令引用的受保护名称'
    baseline = entry.get('baseline')
    if not baseline:
        return 'unsupported', '没有精确的扫描基线，请扫描地图并导入旧版译文'
    item_field = entry.get('text_type') == 'command_item' or is_legacy_item_field(entry['field_path'])
    if item_field and 'item_evidence' not in baseline:
        return 'unsupported', '旧任务缺少物品匹配证据，请重新扫描并创建新任务'
    evidence = baseline.get('item_evidence', [])
    if baseline.get('item_trade_input'):
        before = [field['value'] for field in baseline['fields']]
        after = [field['value'] for field in entry.get('targets') or []]
        if before != after:
            return 'protected', '村民收购匹配需要保留物品名称及 Lore'
    if any(leaf['name'] in protected_names or leaf['value'] in protected_names for leaf in evidence):
        return 'protected', '命令检测或任务关联需要保留物品文本'
    if entry.get('target_error'):
        return 'unsupported', entry['target_error']
    try:
        if target_fields(entry) != entry.get('targets'):
            return 'unsupported', '任务包含旧版或不一致的文本组件目标，请重新创建回写任务'
    except (ValueError, KeyError, TypeError) as exc:
        return 'unsupported', f'无法安全保留文本组件：{exc}'
    if any(counts[key] > 1 for key in _object_keys(entry)):
        return 'ambiguous', '多个选中条目指向同一字段'
    try:
        document = read_root(baseline['slot'])
        root = entry_root(document, baseline)
        if baseline['slot'] is not None and _chunk_position(root) != baseline['chunk_position']:
            return 'changed', '同一区域槽位内的 NBT 区块坐标发生变化'
        wanted = baseline['fields']
        actual = [_field(root, field['path']) for field in wanted]
        for guard in baseline.get('guards', []):
            if _guard_value(root, guard['path']) != guard['value']:
                return 'changed', f"告示牌其他行发生变化：{guard['path']}"
    except CopyError as exc:
        return 'unsupported', str(exc)
    except (FileNotFoundError, LookupError) as exc:
        return 'not_found', f'定位失败：{exc}'
    except Exception as exc:
        return 'unsupported', f'无法验证 NBT：{exc}'
    values = [field['value'] for field in actual]
    at_target = values == [field['value'] for field in entry['targets']]
    if any(field['ambiguous'] for field in wanted + actual):
        return 'ambiguous', '列表中存在无法唯一识别的对象'
    if not (at_target and verified_target):
        anchors = [field['anchors'] for field in wanted]
        if at_target and anchors != [field['anchors'] for field in actual]:
            # A listed object's identity can include the translated field.
            # Normalize this entry only, so unrelated edits still conflict.
            normalized = deepcopy(root)
            for old, current in zip(wanted, actual, strict=True):
                replace_string(normalized, old['path'], current['value'], old['value'])
            actual = [_field(normalized, field['path']) for field in wanted]
            if any(field['ambiguous'] for field in actual):
                return 'ambiguous', '恢复原值后对象身份无法唯一识别'
        if anchors != [field['anchors'] for field in actual]:
            return 'changed', '对象身份或结构变化'
    if at_target:
        return 'already_target', '全部定位字段都已是预期目标值'
    for old, current in zip(wanted, actual, strict=True):
        if old['value'] != current['value']:
            return 'changed', f"扫描后的原值变化：{old['path']}"
    return 'ready', '全部字段与原始基线一致'
