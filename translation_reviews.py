"""Persist translation and review state outside the Minecraft save."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from models import TRANSLATION_STATES, apply_translation_changes
from writeback_task import user_task_root


def _database():
    return user_task_root().parent / "translation-reviews.sqlite3"


def _map_key(map_path):
    return os.path.normcase(str(Path(map_path).resolve()))


def _entry_key(entry):
    location = (entry.source_file, entry.chunk_x, entry.chunk_z, entry.field_path,
                entry.uid, entry.original_text, entry.related_field_paths)
    return hashlib.sha256(json.dumps(location, ensure_ascii=False).encode("utf-8")).hexdigest()


def save_reviews(map_path, changes, *, allow_unlock=False):
    if not changes:
        return
    database = _database().resolve()
    if database.is_relative_to(Path(map_path).resolve()):
        raise ValueError("校对数据目录不能位于原地图内")
    database.parent.mkdir(parents=True, exist_ok=True)
    key = _map_key(map_path)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS reviews (
            map_key TEXT NOT NULL, entry_key TEXT NOT NULL, translation TEXT NOT NULL,
            state TEXT NOT NULL, pending TEXT, PRIMARY KEY (map_key, entry_key))""")
        if "diagnostics" not in {row[1] for row in db.execute("PRAGMA table_info(reviews)")}:
            db.execute("ALTER TABLE reviews ADD COLUMN diagnostics TEXT")
        cursor = db.executemany("""INSERT INTO reviews VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(map_key, entry_key) DO UPDATE SET
            translation=excluded.translation, state=excluded.state, pending=excluded.pending,
            diagnostics=excluded.diagnostics
            WHERE reviews.state != 'locked' OR
                (reviews.translation = excluded.translation AND (excluded.state = 'locked' OR ?))""",
                       ((key, _entry_key(entry), text, state, pending,
                         json.dumps(dict(issues=entry.quality_issues, failure=entry.failure_kind), ensure_ascii=False),
                         allow_unlock)
                        for entry, text, state, pending in changes))
        if cursor.rowcount != len(changes):
            raise ValueError("本地已有锁定译文，请重新扫描并确认后再试")


def restore_reviews(result):
    database = _database()
    if not database.is_file():
        return
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        has_diagnostics = "diagnostics" in {row[1] for row in db.execute("PRAGMA table_info(reviews)")}
        rows = {key: (text, state, pending) for key, text, state, pending in db.execute(
            "SELECT entry_key, translation, state, pending FROM reviews WHERE map_key=?",
            (_map_key(result.map_path),))}
        diagnostics = dict(db.execute("SELECT entry_key, diagnostics FROM reviews WHERE map_key=?",
                                     (_map_key(result.map_path),))) if has_diagnostics else {}
    if rows:
        changes = []
        for entry in result.entries:
            saved = rows.get(_entry_key(entry))
            if saved is not None and saved[1] in TRANSLATION_STATES:
                changes.append((entry, *saved))
                if diagnostics.get(_entry_key(entry)):
                    detail = json.loads(diagnostics[_entry_key(entry)])
                    entry.quality_issues = detail.get("issues", [])
                    entry.failure_kind = detail.get("failure", "")
        apply_translation_changes(changes)


def save_run_report(stats):
    """Store counts and request outcomes, without prompts or credentials."""
    import uuid
    directory = user_task_root().parent / "translation-runs"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{uuid.uuid4().hex}.json"
    with path.open("x", encoding="utf-8") as handle:
        json.dump(stats, handle, ensure_ascii=False, indent=2)
    return path
