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
    if isinstance(data, str):
        return data
    if isinstance(data, list):
        return ''.join(_extract_recursive(item) for item in data)
    if isinstance(data, dict):
        parts = []
        # 'text' key is the main text content
        if 'text' in data:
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
        if data:
            replaced_first = False
            for item in data:
                if isinstance(item, dict):
                    item.pop('extra', None)
                    if 'text' in item:
                        if not replaced_first:
                            item['text'] = text
                            replaced_first = True
                        else:
                            # Clear remaining text elements to avoid duplication
                            item['text'] = ''
            if not replaced_first:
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
        return m.group(1)
    m = re.search(r"CustomName:\s*'([^'\\]*(?:\\.[^'\\]*)*)'", command)
    if m:
        return m.group(1)
    return None
