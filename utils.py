"""Utility functions for Minecraft Map Translation Tool."""

import hashlib
from typing import Optional


def ints_to_uuid(ints: list[int]) -> str:
    """Convert a 4-integer UUID array (from NBT IntArray) to standard UUID string."""
    if len(ints) != 4:
        return ""
    high = (ints[0] << 32) | (ints[1] & 0xFFFFFFFF)
    low = (ints[2] << 32) | (ints[3] & 0xFFFFFFFF)
    return f"{high:08x}-{low:08x}"

def longs_to_uuid(most: int, least: int) -> str:
    """Convert UUIDMost/UUIDLeast pair to standard UUID string."""
    return f"{most:016x}-{least:016x}"

def make_uid(uuid: Optional[str], x: int, y: int, z: int, text: str, field_path: str = "") -> str:
    """Generate a unique ID prioritizing UUID, then coordinates+field, then hash."""
    if uuid:
        return f"uuid:{uuid}"
    if x is not None and y is not None and z is not None and field_path:
        return f"coord:{x},{y},{z}:{field_path}"
    if x is not None and y is not None and z is not None:
        return f"coord:{x},{y},{z}"
    return f"hash:{hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}"
