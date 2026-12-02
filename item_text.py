"""Exact legacy item text leaves and lossless SNBT command patches."""
import re
from collections import defaultdict
import hashlib
import json
import nbtlib
from nbtlib.literal.parser import Parser, tokenize, Token
from text_extractor import _skip_argument, _skip_spaces, extract_plain_text, contains_translate_key, rebuild_component


def item_leaves(node, path=''):
    """Yield (path, string, owning display) through inventories/trades/equipment."""
    if hasattr(node, 'items'):
        display = node.get('display')
        if hasattr(display, 'items'):
            base = f'{path}.display' if path else 'display'
            if isinstance(display.get('Name'), str):
                yield base + '.Name', display['Name'], display
            lore = display.get('Lore')
            if isinstance(lore, list):
                for i, line in enumerate(lore):
                    if isinstance(line, str):
                        yield f'{base}.Lore[{i}]', line, display
        for key, value in node.items():
            if key in ('sections', 'Sections', 'block_states', 'palette', 'Heightmaps'):
                continue
            if hasattr(value, 'items') or isinstance(value, list):
                yield from item_leaves(value, f'{path}.{key}' if path else str(key))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from item_leaves(value, f'{path}[{i}]')


def _legacy_tokens(text):
    raw_tokens = list(tokenize(text))
    # Java 1.8 accepts trailing commas in SNBT compounds/lists. Keep spans.
    tokens = [token for i, token in enumerate(raw_tokens)
              if not (token.type == 'COMMA' and i+1 < len(raw_tokens)
                      and raw_tokens[i+1].type in ('CLOSE_COMPOUND', 'CLOSE_BRACKET'))]
    i = 0
    while i < len(tokens):
        token = tokens[i]
        j = i + 1
        if token.type in ('STRING', 'NUMBER'):
            while j < len(tokens) and tokens[j].type in ('STRING', 'NUMBER'):
                j += 1
        if j > i + 1:
            start, end = token.span[0], tokens[j-1].span[1]
            raw = text[start:end].strip()
            yield Token('QUOTED_STRING', '"' + raw.replace('\\','\\\\').replace('"','\\"') + '"', (start, end))
        else:
            yield token
        i = j


class _SpanParser(Parser):
    def __init__(self, stream):
        self.spans = {}
        super().__init__(stream)

    def parse(self):
        start = self.token_span[0]
        result = super().parse()
        if isinstance(result, nbtlib.String):
            self.spans[id(result)] = (start, self.token_span[1])
        return result


def parse_command_nbt(command):
    """Parse a complete SNBT tail, distinguishing no item prose from bad NBT."""
    pos = _skip_spaces(command, 0)
    while pos < len(command):
        end = _skip_argument(command, pos)
        if command[pos:pos+1] == '{':
            if command[end:].strip():
                return None
            try:
                parser = _SpanParser(_legacy_tokens(command[pos:end]))
                root = parser.parse()
                if parser.token_span[1] != end-pos:
                    return None
                return root, parser.spans, pos
            except (ValueError, KeyError, TypeError):
                return None
        if end <= pos:
            return None
        pos = _skip_spaces(command, end)
    return None


def command_items(command):
    """Return exact SNBT string spans; reject unsupported/malformed payloads."""
    parsed = parse_command_nbt(command)
    if parsed is None:
        return []
    root, spans, pos = parsed
    result = []
    for path, value, display in item_leaves(root):
        if contains_translate_key(str(value)):
            return []
        a, b = spans[id(value)]
        result.append(dict(path=path, value=str(value), name=str(display.get('Name','')),
                           start=pos+a, end=pos+b))
    return result


def generation_command(command):
    # Wrappers and commands that can modify/test existing objects remain protected.
    return bool(re.match(r'^\s*/?(give|summon|setblock|replaceitem)\s', command))


def item_command_text(command):
    leaves = command_items(command)
    return '\n'.join(extract_plain_text(x['value']) for x in leaves) if leaves else None


def rebuild_item_command(command, translation):
    leaves = command_items(command)
    if not leaves:
        return None
    if not generation_command(command):
        raise ValueError('物品命令关联未确认，保留原文')
    lines = translation.split('\n')
    if len(lines) != len(leaves) or any(not line.strip() for line in lines):
        raise ValueError('物品命令译文行数必须与原物品字段一致')
    result = command
    for leaf, line in reversed(list(zip(leaves, lines))):
        raw = leaf['value']
        replacement = rebuild_component(raw, line) if raw.lstrip().startswith(('{','[','"')) else line
        # Verify formatting codes independently of the translation engine.
        if re.findall(r'§.', raw) != re.findall(r'§.', replacement):
            raise ValueError('物品格式码发生变化')
        encoded = '"' + replacement.replace('\\','\\\\').replace('"','\\"') + '"'
        result = result[:leaf['start']] + encoded + result[leaf['end']:]
    return result


_ITEM_FIELD = re.compile(r'(?:(.*)\.)?tag\.display\.(Name|Lore\[\d+\])$')
_BUY_FIELD = re.compile(r'(?:^|\.)Offers\.Recipes\[\d+\]\.buyB?$')


def is_legacy_item_field(path):
    return _ITEM_FIELD.fullmatch(path) is not None


def _tag_signature(value):
    if isinstance(value, nbtlib.Compound):
        return [(key, _tag_signature(value[key])) for key in sorted(value)]
    if isinstance(value, list):
        return [_tag_signature(child) for child in value]
    return value.snbt()


def _item_id(value):
    if isinstance(value, nbtlib.Numeric) or (isinstance(value, str) and value.isdecimal()):
        return str(int(value))
    if not isinstance(value, str):
        return ''
    return value if ':' in value else 'minecraft:' + value


def _stack_info(stack):
    tag = stack.get('tag')
    if not isinstance(tag, nbtlib.Compound) or not isinstance(tag.get('display'), nbtlib.Compound):
        return None
    item_id = _item_id(stack.get('id'))
    if not item_id:
        return None
    damage_tag = stack.get('Damage', 0)
    if not isinstance(damage_tag, (int, nbtlib.Numeric)):
        return None
    damage = int(damage_tag)
    display = tag['display']
    identity = [item_id, damage, _tag_signature(tag),
                [(key, _tag_signature(stack[key])) for key in sorted(stack)
                 if key not in {'id', 'Count', 'Slot', 'Damage', 'tag'}]]
    return (item_id, damage, display, hashlib.sha256(
        json.dumps(identity, ensure_ascii=False).encode()).hexdigest())


def _direct_command_stack(command, root):
    # A legacy give command supplies its item ID and damage
    # outside the item tag. Require its positional arguments before borrowing.
    header = command[:command.index('{')].strip().lstrip('/').split()
    if len(header) == 5 and header[0].lower() == 'give' and re.fullmatch(r'[0-9]{1,10}', header[4]):
        damage = int(header[4])
        if damage <= 2147483647:
            return nbtlib.Compound({'id': nbtlib.String(header[2]), 'Damage': nbtlib.Int(damage), 'tag': root})
    return None


def _display_evidence(info, field, value, role):
    item_id, damage, display, fingerprint = info
    lore = display.get('Lore')
    return dict(id=item_id, damage=damage, role=role, field=field, value=value,
                name=str(display.get('Name', '')), lore=list(map(str, lore)) if isinstance(lore, list) else None,
                fingerprint=fingerprint)


def item_evidence(root, field_path, command, resolve):
    """Identify an exact stack and text slot from source NBT, not translated prose."""
    if command:
        parsed = parse_command_nbt(command)
        if parsed is None:
            return []
        payload = parsed[0]
        direct = _direct_command_stack(command, payload)
        evidence = []
        verb = command.strip().lstrip('/').split(None, 1)[0].lower()
        for path, value, display in item_leaves(payload):
            match = _ITEM_FIELD.fullmatch(path)
            stack_path = (match[1] or '') if match else ''
            stack = (resolve(payload, stack_path.split('.')) if stack_path else payload) if match else direct
            field = path.rsplit('display.', 1)[-1]
            info = _stack_info(stack) if isinstance(stack, nbtlib.Compound) else None
            if info:
                role = 'buy' if _BUY_FIELD.search(stack_path) else f'{verb}:{stack_path}'
                evidence.append(_display_evidence(info, field, str(value), role))
            else:
                # Preserve the ordered field slot and text for conservative
                # protection, even when a command stack ID is not recognizable.
                role = 'buy' if _BUY_FIELD.search(stack_path) else 'unknown'
                evidence.append(_display_evidence(('', None, display, ''), field, str(value), role))
        return evidence
    match = _ITEM_FIELD.fullmatch(field_path)
    if not match:
        return []
    stack_path, field = match[1] or '', match[2]
    stack = resolve(root, stack_path.split('.')) if stack_path else root
    info = _stack_info(stack) if isinstance(stack, nbtlib.Compound) else None
    if info is None:
        display_path = field_path.rsplit('.', 1)[0]
        display = resolve(root, display_path.split('.'))
        if not isinstance(display, nbtlib.Compound):
            return []
        info = ('', None, display, '')
    role = ('buy' if _BUY_FIELD.search(stack_path) else 'sell' if '.Offers.Recipes[' in stack_path
            else 'equipment' if re.search(r'\.(?:Equipment|ArmorItems|HandItems)\[', stack_path)
            else 'drop' if stack_path.endswith('.Item') else 'inventory')
    value = resolve(root, field_path.split('.'))
    return [_display_evidence(info, field, str(value), role)]


def collect_trade_inputs(node):
    """Read named/Lore-bearing purchase conditions, including generated shops."""
    if isinstance(node, list):
        for value in node:
            yield from collect_trade_inputs(value)
    elif isinstance(node, nbtlib.Compound):
        offers = node.get('Offers')
        recipes = offers.get('Recipes') if isinstance(offers, nbtlib.Compound) else None
        if isinstance(recipes, list):
            for recipe in recipes:
                if not isinstance(recipe, nbtlib.Compound):
                    continue
                for key in ('buy', 'buyB'):
                    stack = recipe.get(key)
                    info = _stack_info(stack) if isinstance(stack, nbtlib.Compound) else None
                    if info:
                        item_id, damage, display, _ = info
                        name = display.get('Name')
                        lore = display.get('Lore')
                        if isinstance(name, str) or isinstance(lore, list):
                            yield (item_id, damage, str(name) if isinstance(name, str) else None,
                                   tuple(map(str, lore)) if isinstance(lore, list) else None)
        for key, value in node.items():
            if key == 'Command' and isinstance(value, str) and 'Offers' in value and 'Recipes' in value:
                parsed = parse_command_nbt(str(value))
                if parsed is not None:
                    yield from collect_trade_inputs(parsed[0])
            elif key not in {'Offers', 'Sections', 'sections', 'palette', 'block_states'} and isinstance(value, (list, nbtlib.Compound)):
                yield from collect_trade_inputs(value)


def mark_trade_inputs(entries, patterns):
    by_name, by_lore = defaultdict(set), defaultdict(set)
    for pattern in patterns:
        if pattern[2] is not None:
            by_name[pattern[2]].add(pattern)
        if pattern[3] is not None:
            by_lore[pattern[3]].add(pattern)
    for entry in entries:
        baseline = entry.writeback_baseline or {}
        for item in baseline.get('item_evidence', []):
            lore = tuple(item['lore']) if item['lore'] is not None else None
            options = by_name.get(item['name'], set()) | by_lore.get(lore, set())
            if item['role'] == 'buy' or any(
                    (item['damage'] is None or damage == item['damage'])
                    and (not item['id'] or item_id == item['id'] or item_id.isdecimal() != item['id'].isdecimal())
                    and (name is None or name == item['name'])
                    and (required_lore is None or required_lore == lore)
                    for item_id, damage, name, required_lore in options):
                baseline['item_trade_input'] = True
                break


def item_reuse_key(entry):
    evidence = (entry.writeback_baseline or {}).get('item_evidence', [])
    if not evidence or any(not leaf['fingerprint'] for leaf in evidence):
        return None
    # Commands are reused only whole. Their line breaks and cross-line
    # semantics cannot be inferred from isolated inventory translations.
    return (entry.text_type == 'command_item',
            tuple((leaf['fingerprint'], leaf['role'], leaf['field'], leaf['value']) for leaf in evidence))
