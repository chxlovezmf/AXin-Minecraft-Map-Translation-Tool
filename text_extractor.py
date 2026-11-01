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
from typing import Any


_TELLRAW_PREFIX_RE = re.compile(r'^\s*/?tellraw\s+\S+\s+', re.IGNORECASE)
_TITLE_PREFIX_RE = re.compile(
    r'^\s*/?title\s+\S+\s+(?:title|subtitle|actionbar)\s+', re.IGNORECASE
)
_SAY_PREFIX_RE = re.compile(r'^\s*/?say\s+', re.IGNORECASE)
_LEGACY_TEXT_RE = re.compile(
    r'(?:^|[,{])\s*text\s*:\s*"((?:[^"\\]|\\.)*)"', re.IGNORECASE
)


def extract_plain_text(component_json: str) -> str:
    """Extract plain text from a Minecraft JSON text component string."""
    if not component_json or component_json == '""':
        return ""

    try:
        data = json.loads(component_json)
    except (json.JSONDecodeError, ValueError):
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
        data = json.loads(component_json)
    except (json.JSONDecodeError, ValueError, TypeError):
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
    Preserves the original JSON structure (color, formatting, etc.)
    but replaces all text values with the translated string.
    """
    if not original_json or original_json == '""':
        return json.dumps(translation, ensure_ascii=False)

    try:
        data = json.loads(original_json)
    except (json.JSONDecodeError, ValueError):
        return json.dumps(translation, ensure_ascii=False)

    # Plain string component: just replace directly
    if isinstance(data, str):
        return json.dumps(translation, ensure_ascii=False)

    _replace_text_recursive(data, translation)

    return json.dumps(data, ensure_ascii=False)


def _replace_text_recursive(data: Any, text: str):
    """Replace text content in the component, preserving structure."""
    if isinstance(data, dict):
        if 'text' in data:
            data['text'] = text
            # Remove extra/with to avoid duplicate text in-game
            data.pop('extra', None)
            data.pop('with', None)
        elif 'translate' in data:
            data['with'] = [text]
        elif 'extra' in data:
            # No 'text' key, content only in extra
            data['text'] = text
            data.pop('extra', None)
    elif isinstance(data, list):
        if not data:
            data.append({'text': text})
            return

        # Arrays may contain a leading plain string (often "") followed by
        # styled objects. Replace the first non-empty visible text slot and
        # clear later text slots; otherwise the original language is left in
        # the component next to the new translation.
        first_slot = None
        replaced = False
        for index, item in enumerate(data):
            if isinstance(item, str):
                if item and not replaced:
                    data[index] = text
                    replaced = True
                elif item and replaced:
                    data[index] = ''
                elif first_slot is None:
                    first_slot = ('string', index)
            elif isinstance(item, dict):
                if 'text' in item:
                    if first_slot is None:
                        first_slot = ('dict', item)
                    if item.get('text') and not replaced:
                        item['text'] = text
                        item.pop('extra', None)
                        item.pop('with', None)
                        replaced = True
                    elif item.get('text') and replaced:
                        item['text'] = ''
                        item.pop('extra', None)
                        item.pop('with', None)
                elif 'extra' in item and first_slot is None:
                    first_slot = ('dict', item)

        if not replaced:
            if first_slot and first_slot[0] == 'string':
                data[first_slot[1]] = text
            elif first_slot and first_slot[0] == 'dict':
                item = first_slot[1]
                item['text'] = text
                item.pop('extra', None)
                item.pop('with', None)
            else:
                data.insert(0, {'text': text})


def is_translatable_field(field_path: str) -> bool:
    """Check if an NBT field path is a translatable text field."""
    # Fields that contain translatable text
    translatable_patterns = [
        r'\.Text[1-4]$',
        r'\.CustomName$',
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


def extract_command_text_component(command: str) -> tuple[str, str] | None:
    """Extract the JSON text component from a display command.

    Minecraft stores central-screen messages in ``title`` / ``subtitle`` /
    ``actionbar`` commands and chat messages in ``tellraw`` commands. Older
    maps commonly use the plain-text ``say`` command instead of JSON text
    components. The command prefix must remain untouched when the translated
    component is written back.
    """
    prefix = (
        _TELLRAW_PREFIX_RE.match(command)
        or _TITLE_PREFIX_RE.match(command)
        or _SAY_PREFIX_RE.match(command)
    )
    if not prefix:
        return None

    component = command[prefix.end():].lstrip()
    if _SAY_PREFIX_RE.match(command):
        # ``say`` is the legacy, plain-text dialogue path used by maps made
        # for 1.6.x and earlier. It has no JSON component to decode.
        return component, component

    try:
        data, end = json.JSONDecoder().raw_decode(component)
    except (json.JSONDecodeError, ValueError):
        # Minecraft 1.8 command blocks commonly use SNBT-like JSON such as
        # {text:"Hello"}; accept that legacy form without treating the whole
        # executable command as ordinary text.
        match = _LEGACY_TEXT_RE.search(component)
        if not match:
            return None
        try:
            text = json.loads('"' + match.group(1) + '"')
        except (json.JSONDecodeError, ValueError):
            text = match.group(1)
        return text, component

    raw_component = component[:end]
    text = _extract_recursive(data)
    return text, raw_component


def rebuild_command_text_component(command: str, translation: str) -> str | None:
    """Replace the JSON component of a supported display command.

    ``None`` means the command does not carry a supported display component;
    callers must leave it unchanged rather than treating the whole command as
    a text component. Legacy ``say`` commands keep their command prefix and
    replace only the visible message.
    """
    prefix = (
        _TELLRAW_PREFIX_RE.match(command)
        or _TITLE_PREFIX_RE.match(command)
        or _SAY_PREFIX_RE.match(command)
    )
    if not prefix:
        return None

    if _SAY_PREFIX_RE.match(command):
        return command[:prefix.end()] + translation

    leading = command[prefix.end():]
    whitespace_len = len(leading) - len(leading.lstrip())
    start = prefix.end() + whitespace_len
    try:
        _, end = json.JSONDecoder().raw_decode(command[start:])
    except (json.JSONDecodeError, ValueError):
        # Legacy 1.8 components are not strict JSON. Replacing the complete
        # component with a JSON string keeps the title command executable.
        if _LEGACY_TEXT_RE.search(command[start:]):
            return command[:start] + json.dumps(translation, ensure_ascii=False)
        return None

    replacement = rebuild_component(command[start:start + end], translation)
    return command[:start] + replacement + command[start + end:]
