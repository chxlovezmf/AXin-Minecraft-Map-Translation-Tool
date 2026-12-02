"""Minecraft JSON Text Component parser and translator.

Text components in Minecraft can be:
  - Simple string: "Hello"
  - Object: {"text":"Hello", "color":"red"}
  - Array: ["", {"text":"A"}, {"text":"B"}]
  - With extras: {"text":"A", "extra":[{"text":"B"}]}
  - Translate: {"translate":"block.stone"}
"""

import json
import re
import ast
from typing import Any


_DISPLAY_COMMAND_RE = re.compile(r'/?\s*(tellraw|title|say)\b', re.IGNORECASE)


def _skip_argument(text: str, pos: int) -> int:
    """Skip one command argument, keeping bracketed selectors (with spaces) whole."""
    depth, quote, escaped = 0, None, False
    while pos < len(text):
        char = text[pos]
        if quote:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == quote:
                quote = None
        elif char in ('"', "'"):
            quote = char
        elif char in '([{':
            depth += 1
        elif char in ')]}':
            depth -= 1
        elif char.isspace() and depth <= 0:
            break
        pos += 1
    return pos


def _skip_spaces(text: str, pos: int) -> int:
    while pos < len(text) and text[pos].isspace():
        pos += 1
    return pos


def _locate_display_command(command: str):
    """Locate a display command and where its text component starts.

    Returns ``(component_start, keyword)`` or ``None``. Handles a command that
    begins with ``tellraw`` / ``title`` / ``say`` as well as one nested after
    ``execute ... run``, which newer maps use for on-screen titles.
    """
    tail_start = _skip_spaces(command, 0)
    for _ in range(20):
        execute = re.match(r'/?execute\s+', command[tail_start:], re.IGNORECASE)
        if not execute:
            break
        pos = tail_start + execute.end()
        arguments = []
        while pos < len(command):
            end = _skip_argument(command, pos)
            token = command[pos:end]
            arguments.append((token, pos, end))
            if token.lower() == 'run':
                tail_start = _skip_spaces(command, end)
                break
            # Java 1.8: execute <entity> <x> <y> <z> [detect ...] <command>.
            if len(arguments) == 4 and all(re.fullmatch(r'[~^]?(?:[-+]?\d+(?:\.\d+)?)?', a[0])
                                           for a in arguments[1:]):
                tail_start = _skip_spaces(command, end)
                if command[tail_start:].startswith('detect '):
                    for _ in range(6):
                        tail_start = _skip_spaces(command, _skip_argument(command, tail_start))
                break
            pos = _skip_spaces(command, end)
        else:
            return None

    match = _DISPLAY_COMMAND_RE.match(command, tail_start)
    if not match:
        return None

    keyword = match.group(1).lower()
    pos = _skip_spaces(command, match.end())
    if keyword == 'say':
        # ``say`` takes the rest of the command as plain message text.
        return pos, keyword

    pos = _skip_spaces(command, _skip_argument(command, pos))  # target selector
    if keyword == 'title':
        pos = _skip_spaces(command, _skip_argument(command, pos))  # title/subtitle/actionbar
    return pos, keyword


def parse_component(value):
    """Accept strict JSON and the unquoted object keys used by Java 1.8."""
    try:
        return json.loads(value)
    except ValueError:
        # Never run key substitutions inside command/URL/string values.
        tokens = re.split(r'''("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')''', value)
        for index, token in enumerate(tokens):
            if token.startswith("'"):
                tokens[index] = json.dumps(ast.literal_eval(token), ensure_ascii=False)
            elif not token.startswith('"'):
                token = re.sub(r'([{,]\s*)([A-Za-z_][\w.-]*)(\s*:)', r'\1"\2"\3', token)
                tokens[index] = re.sub(r'(:\s*)([A-Za-z_][\w./:+-]*)(?=\s*[,}\]])',
                    lambda m: m[0] if m[2] in ('true', 'false', 'null') else m[1] + json.dumps(m[2]), token)
        return json.loads(''.join(tokens))


def extract_plain_text(component_json: str) -> str:
    """Extract plain text from a Minecraft JSON text component string."""
    if not component_json or component_json == '""':
        return ""

    try:
        data = parse_component(component_json)
    except (json.JSONDecodeError, ValueError, SyntaxError):
        # Maybe already a plain string with surrounding quotes
        s = component_json.strip()
        if s.startswith('"') and s.endswith('"'):
            return s[1:-1]
        return s

    return _extract_recursive(data)


def _extract_recursive(data: Any) -> str:
    """Recursively extract text from a parsed JSON component."""
    if data is None or isinstance(data, bool):
        # Empty Minecraft text components are commonly encoded as JSON null.
        # Never expose Python's ``None`` as user-visible map text.
        return ""
    if isinstance(data, str):
        return data
    if isinstance(data, list):
        return ''.join(_extract_recursive(item) for item in data)
    if isinstance(data, dict):
        parts = []
        # 'text' key is the main text content
        if 'text' in data and data['text'] is not None:
            parts.append(data['text'])
        # 'translate' key is a translation key - use as-is
        if 'translate' in data and not parts:
            parts.append(data['translate'])
        # 'extra' array contains additional text components
        if 'extra' in data and isinstance(data['extra'], list):
            parts.extend(_extract_recursive(item) for item in data['extra'])
        # 'with' array for translate placeholders
        if 'with' in data and isinstance(data['with'], list):
            parts.extend(_extract_recursive(item) for item in data['with'])
        return ''.join(parts)
    return str(data)


def contains_translate_key(component_json: str) -> bool:
    """Whether a component delegates wording to Minecraft's locale files.

    A ``translate`` component contains a key such as ``chat.type.text`` rather
    than player-authored prose. Replacing that key with a machine translation
    breaks the component, so callers should leave it unchanged.
    """
    try:
        data = parse_component(component_json)
    except (json.JSONDecodeError, ValueError, TypeError, SyntaxError):
        return False

    def walk(value: Any) -> bool:
        if isinstance(value, dict):
            if 'translate' in value:
                return True
            return any(walk(item) for item in value.values())
        if isinstance(value, list):
            return any(walk(item) for item in value)
        return False

    return walk(data)


def rebuild_component(original_json: str, translation: str) -> str:
    """
    Rebuild a JSON text component with the translation replacing text content.
    Preserves containers, formatting, events and command values. Ambiguous
    independent interactive spans require separate translations.
    """
    if not original_json or original_json == '""':
        return json.dumps(translation, ensure_ascii=False)

    try:
        data = parse_component(original_json)
    except (json.JSONDecodeError, ValueError, SyntaxError):
        if original_json.lstrip().startswith(('{', '[')):
            raise ValueError('无法安全解析文本组件，已阻止回写')
        return json.dumps(translation, ensure_ascii=False)

    # Plain string component: just replace directly
    if isinstance(data, str):
        return json.dumps(translation, ensure_ascii=False)

    _replace_text_recursive(data, translation)

    return json.dumps(data, ensure_ascii=False)


def _replace_text_recursive(data: Any, text: str):
    """Edit visible leaves only; never discard event-bearing component nodes."""
    slots = []
    interactive = False

    def walk(value):
        nonlocal interactive
        if isinstance(value, dict):
            interactive |= any(key in value for key in ('clickEvent', 'hoverEvent', 'insertion'))
            if isinstance(value.get('text'), str):
                slots.append((value, 'text', value['text']))
            for key in ('extra', 'with'):
                if isinstance(value.get(key), list):
                    walk(value[key])
        elif isinstance(value, list):
            for index, child in enumerate(value):
                if isinstance(child, str):
                    slots.append((value, index, child))
                else:
                    walk(child)

    walk(data)
    meaningful = [slot for slot in slots if slot[2].strip()]
    if interactive and len(meaningful) > 1:
        raise ValueError('含多个独立交互文本片段，不能合并回写，请分段处理')
    targets = meaningful or slots[:1]
    for index, (parent, key, _original) in enumerate(targets):
        parent[key] = text if index == 0 else ''


def is_translatable_field(field_path: str) -> bool:
    """Check if an NBT field path is a translatable text field."""
    # Fields that contain translatable text
    translatable_patterns = [
        r'\.Text[1-4]$',
        r'\.CustomName$',
        # 1.20.5+ stores entity CustomName as an NBT text component compound;
        # only its "text" child is prose, the styling siblings stay untouched.
        r'\.CustomName\.text$',
        r'\.Command$',
        r'\.LevelName$',
        r'\.DisplayName$',
        r'\.Name$',
        r'pages\[\d+\]$',
    ]
    for pattern in translatable_patterns:
        if re.search(pattern, field_path):
            return True
    return False


def should_skip_field(field_name: str) -> bool:
    """Check if a field should be skipped (technical fields)."""
    skip_fields = {
        'id', 'x', 'y', 'z', 'xPosition', 'zPosition',
        'DataVersion', 'Version', 'Data', 'Player', 'Dimension',
        'GameType', 'LastPlayed', 'RandomSeed', 'SizeOnDisk',
        'Time', 'dayTime', 'allowCommands', 'hardcore',
        'MapFeatures', 'generatorName', 'generatorVersion',
        'generatorOptions', 'initialized', 'LevelName',
        'SpawnX', 'SpawnY', 'SpawnZ', 'UUID', 'UUIDMost', 'UUIDLeast',
        'Pos', 'Motion', 'Rotation', 'FallDistance', 'Fire',
        'Air', 'OnGround', 'Invulnerable', 'NoAI', 'PersistenceRequired',
        'Silent', 'active_effects', 'Attributes', 'Equipment',
        'DropChances', 'HandDropChances', 'ArmorItems', 'HandItems',
    }
    return field_name in skip_fields


def is_technical_path(field_path: str) -> bool:
    """Check if a path leads to non-translatable technical data."""
    technical_patterns = [
        r'\.id$',
        r'\.x$', r'\.y$', r'\.z$',
        r'\.Spawn[XYZ]$',
        r'\.Pos\[\d+\]$',
        r'\.Motion\[\d+\]$',
        r'\.Rotation\[\d+\]$',
    ]
    if re.search(r'^Section', field_path):
        return True
    for pattern in technical_patterns:
        if re.search(pattern, field_path):
            return True
    return False


def extract_customname_from_command(command: str) -> str | None:
    """Extract CustomName JSON from a command block's Command field."""
    # Match CustomName:"..." or CustomName:'...'
    m = re.search(r'CustomName:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', command)
    if m:
        raw = m.group(1)
        try:
            # A summon/entitydata command commonly stores a JSON component
            # inside an escaped SNBT string: {\"text\":\"Hello\"}.
            return json.loads('"' + raw + '"')
        except (json.JSONDecodeError, ValueError):
            return raw.replace('\\"', '"').replace('\\\\', '\\')
    m = re.search(r"CustomName:\s*'([^'\\]*(?:\\.[^'\\]*)*)'", command)
    if m:
        return m.group(1).replace("\\'", "'").replace('\\\\', '\\')
    return None


def display_command_kind(command: str) -> str | None:
    """Return ``title``/``tellraw``/``say`` for a display command, else None."""
    located = _locate_display_command(command)
    return located[1] if located else None


def extract_command_text_component(command: str) -> tuple[str, str] | None:
    """Extract the JSON text component from a display command.

    Minecraft stores central-screen messages in ``title`` / ``subtitle`` /
    ``actionbar`` commands and chat messages in ``tellraw`` commands. Older
    maps commonly use the plain-text ``say`` command instead of JSON text
    components. The command prefix must remain untouched when the translated
    component is written back.
    """
    located = _locate_display_command(command)
    if not located:
        return None
    start, keyword = located

    component = command[start:]
    if keyword == 'say':
        # ``say`` is the legacy, plain-text dialogue path used by maps made
        # for 1.6.x and earlier. It has no JSON component to decode.
        return component, component

    try:
        data, end = json.JSONDecoder().raw_decode(component)
    except (json.JSONDecodeError, ValueError):
        # Minecraft 1.8 command blocks commonly use SNBT-like JSON such as
        # {text:"Hello"}; accept that legacy form without treating the whole
        # executable command as ordinary text.
        try:
            data = parse_component(component)
        except (ValueError, SyntaxError):
            return None
        return _extract_recursive(data), component

    raw_component = component[:end]
    text = _extract_recursive(data)
    return text, raw_component


def rebuild_command_text_component(command: str, translation: str) -> str | None:
    """Replace the JSON component of a supported display command.

    ``None`` means the command does not carry a supported display component;
    callers must leave it unchanged rather than treating the whole command as
    a text component. Legacy ``say`` commands keep their command prefix and
    replace only the visible message, and ``execute ... run`` prefixes stay
    untouched.
    """
    located = _locate_display_command(command)
    if not located:
        return None
    start, keyword = located

    if keyword == 'say':
        return command[:start] + translation

    try:
        _, end = json.JSONDecoder().raw_decode(command[start:])
    except (json.JSONDecodeError, ValueError):
        try:
            parse_component(command[start:])
        except (ValueError, SyntaxError):
            return None
        return command[:start] + rebuild_component(command[start:], translation)

    replacement = rebuild_component(command[start:start + end], translation)
    return command[:start] + replacement + command[start + end:]
