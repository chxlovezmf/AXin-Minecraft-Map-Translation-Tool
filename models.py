"""Minecraft Map Translation Tool - Data Models"""

from dataclasses import dataclass, field
from typing import Optional


TRANSLATION_STATES = ("draft", "edited", "confirmed", "locked")


def apply_translation_changes(changes):
    for entry, translation, state, pending in changes:
        entry.translation = translation
        entry.translation_state = state
        entry.unconfirmed_import = pending


@dataclass
class TextEntry:
    """Represents a single translatable text found in a Minecraft map."""
    uid: str                    # UUID or "coord:{x},{y},{z}" or "hash:{sha256}"
    source_file: str            # relative path like "region/r.0.0.mca"
    chunk_x: int                # chunk coordinates
    chunk_z: int
    block_x: int                # block coordinates
    block_y: int
    block_z: int
    field_path: str             # "TileEntities[3].Text1"
    text_type: str              # sign/entity_name/command/book/scoreboard/level_name
    original_text: str          # plain text (stripped of JSON wrapping)
    original_component: str     # original JSON text component (for write-back)
    translation: str = ""       # user's translation
    # A grouped sign keeps one entry for several sign lines while retaining
    # the individual NBT fields needed for safe write-back.
    related_field_paths: list[str] = field(default_factory=list)
    related_components: list[str] = field(default_factory=list)
    # Internal scan evidence. The public JSON/CSV exchange format stays unchanged.
    writeback_baseline: Optional[dict] = field(default=None, repr=False, compare=False)
    unconfirmed_import: Optional[str] = field(default=None, repr=False, compare=False)
    translation_state: str = "draft"
    quality_issues: list[str] = field(default_factory=list)
    failure_kind: str = ""

    @property
    def is_translated(self) -> bool:
        return bool(self.translation.strip())

    @property
    def display_location(self) -> str:
        return f"[{self.block_x}, {self.block_y}, {self.block_z}]"


@dataclass
class ScanResult:
    """Result of scanning a Minecraft map."""
    map_name: str
    map_path: str
    region_files: list[str] = field(default_factory=list)
    total_chunks: int = 0
    entries: list[TextEntry] = field(default_factory=list)
    scan_time_ms: float = 0.0
    skipped_chunks: list[str] = field(default_factory=list)

    protected_item_texts: list[dict] = field(default_factory=list)

    @property
    def total_count(self) -> int:
        return len(self.entries)

    @property
    def translated_count(self) -> int:
        return sum(1 for e in self.entries if e.is_translated)

    @property
    def text_types(self) -> list[str]:
        types = set(e.text_type for e in self.entries)
        return sorted(types)
