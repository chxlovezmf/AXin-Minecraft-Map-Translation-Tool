"""Conservative offline repair of a duplicated leading Minecraft format run."""
import re

FORMAT_CODE = re.compile(r'§[0-9A-FK-ORa-fk-or]')
_PREFIX = re.compile(r'^(?:§[0-9A-FK-ORa-fk-or])+')


def format_codes(text):
    return FORMAT_CODE.findall(text)


def repair_duplicate_prefix(original, translation):
    """Only undo an exact extra copy of the original leading run, per line.

    No inline changes, no collapsing arbitrary duplicates, and no repairs when
    any other code differs. The resulting code sequence must equal the source.
    """
    if not isinstance(original, str) or not isinstance(translation, str):
        return None
    source_lines, lines = original.split('\n'), translation.split('\n')
    if len(source_lines) != len(lines):
        return None
    changed = False
    for i, (source, target) in enumerate(zip(source_lines, lines)):
        if format_codes(source) == format_codes(target):
            continue
        match = _PREFIX.match(source)
        if not match:
            return None
        prefix = match[0]
        if not target.startswith(prefix + prefix):
            return None
        fixed = target[len(prefix):]
        if format_codes(source) != format_codes(fixed):
            return None
        lines[i] = fixed
        changed = True
    return '\n'.join(lines) if changed else None
