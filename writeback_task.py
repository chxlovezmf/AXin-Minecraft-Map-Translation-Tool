"""Internal API for immutable writeback snapshots and verified working copies."""

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid

from models import ScanResult, TextEntry
from item_text import item_reuse_key
from protected_names import collect_protected_names
from safe_files import (CopyError, checked_path, copy_verified, overlaps,
                        rename_new_directory, require_complete_map)
from writeback_preflight import Unsupported, build_plan, target_fields
from writer import _entry_to_dict
from local_data import data_root


LEGACY_TASK_ROOT = Path(__file__).parent / '.codex-tmp' / 'writeback'
PLAN_STATUSES = ('ready', 'already_target', 'changed', 'not_found', 'ambiguous',
                 'protected', 'unsupported', 'skipped')


@dataclass(frozen=True)
class WritebackTask:
    task_id: str
    directory: Path


def user_task_root():
    return data_root() / 'writeback'


def _database_record(db, task_id):
    row = db.execute('SELECT source, snapshot, snapshot_sha256 FROM task WHERE task_id=?',
                     (task_id,)).fetchone()
    if row is None or _digest(row[1]) != row[2]:
        raise ValueError(f'任务不存在或翻译快照校验失败：{task_id}')
    return row


def migrate_legacy_tasks(legacy_root, destination):
    """Copy legacy SQLite databases consistently, retaining the originals."""
    legacy_root, destination = checked_path(legacy_root), checked_path(destination)
    if overlaps(legacy_root, destination):
        raise CopyError('旧任务目录和用户数据目录不能重叠')
    if not legacy_root.exists():
        return
    for folder in legacy_root.iterdir():
        if len(folder.name) != 32 or any(c not in '0123456789abcdef' for c in folder.name):
            continue
        old_database = checked_path(folder / 'task.sqlite3')
        if not old_database.is_file():
            continue
        target = destination / folder.name
        with closing(sqlite3.connect(old_database.as_uri() + '?mode=ro', uri=True)) as old:
            source, _, digest = _database_record(old, folder.name)
            if overlaps(checked_path(source), destination):
                raise CopyError('旧任务的原地图与用户数据目录重叠')
            destination.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                with tempfile.TemporaryDirectory(prefix='.migrate-', dir=destination) as staging:
                    staged = Path(staging) / folder.name
                    staged.mkdir()
                    with closing(sqlite3.connect(staged / 'task.sqlite3')) as copied:
                        old.backup(copied)
                        if (copied.execute('PRAGMA quick_check').fetchone() != ('ok',)
                                or _database_record(copied, folder.name)[::2] != (source, digest)):
                            raise ValueError(f'任务迁移校验失败：{folder.name}')
                    try:
                        rename_new_directory(staged, target)
                    except FileExistsError:
                        pass  # Another process may have migrated this task.
            current_db = checked_path(target / 'task.sqlite3')
            with closing(sqlite3.connect(current_db.as_uri() + '?mode=ro', uri=True)) as current:
                current_source, _, current_digest = _database_record(current, folder.name)
                if (current_source, current_digest) != (source, digest):
                    raise ValueError(f'新旧目录内存在同 ID 的不同任务，已保留两份：{folder.name}')


def open_task(task_id, *, task_root=None):
    task_id = uuid.UUID(task_id).hex
    directory = checked_path(task_root if task_root is not None else user_task_root())
    if task_root is None:
        migrate_legacy_tasks(LEGACY_TASK_ROOT, directory)
    task_dir = checked_path(directory / task_id)
    if not checked_path(task_dir / 'task.sqlite3').is_file():
        raise ValueError(f'任务不存在：{task_id}')
    return WritebackTask(task_id, task_dir)


def task_database(task: WritebackTask):
    directory = checked_path(task.directory)
    if directory.parent == checked_path(LEGACY_TASK_ROOT):
        directory = open_task(task.task_id).directory
    if directory.name != uuid.UUID(task.task_id).hex:
        raise CopyError('任务目录与任务 ID 不匹配')
    db_file = checked_path(directory / 'task.sqlite3')
    if db_file.stat().st_nlink != 1:
        raise CopyError('任务数据库文件具有多个硬链接')
    return db_file


def list_pending_tasks(*, task_root=None):
    """Discover unfinished tasks without changing their progress or copies."""
    root = checked_path(user_task_root() if task_root is None else task_root)
    if task_root is None:
        migrate_legacy_tasks(LEGACY_TASK_ROOT, root)
    if not root.is_dir():
        return []
    summaries = []
    for folder in root.iterdir():
        if len(folder.name) != 32 or any(c not in '0123456789abcdef' for c in folder.name):
            continue
        task = WritebackTask(folder.name, folder)
        try:
            updated = folder.lstat().st_mtime
        except FileNotFoundError:
            continue
        try:
            path = task_database(task)
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                row = db.execute('SELECT state, source, copy_path, error FROM task WHERE task_id=?',
                                 (task.task_id,)).fetchone()
            if row is None:
                raise ValueError('任务记录缺失')
            state, source, copy_path, error = row
            updated = path.lstat().st_mtime
        except (CopyError, OSError, ValueError, sqlite3.Error) as exc:
            state, source, copy_path, error = 'unreadable', '', None, str(exc)
        if state != 'applied':
            summaries.append(dict(task=task, state=state, source=source, copy_path=copy_path,
                                  error=error, updated=updated))
    return sorted(summaries, key=lambda item: item['updated'], reverse=True)


def restart_task(task: WritebackTask):
    """Reuse a frozen snapshot in a new task, leaving all earlier files in place."""
    path = task_database(task)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        source, payload, _ = _database_record(db, task.task_id)
    return _store_task(checked_path(source), payload, path.parent.parent)


def _encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _digest(payload):
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _item_translations(entries):
    """Resolve safe donors using scan evidence. Never edit TextEntry or reviews."""
    groups = defaultdict(list)
    for entry in entries:
        key = item_reuse_key(entry)
        if key is not None and not entry.writeback_baseline.get('item_trade_input'):
            groups[key].append(entry)

    replacements, conflicts = {}, set()
    for group in groups.values():
        if len(group) == 1:
            continue
        manual = {entry.translation for entry in group
                  if entry.translation_state in ('edited', 'confirmed', 'locked')
                  and entry.is_translated}
        if len(manual) > 1:
            conflicts.update(id(entry) for entry in group)
            continue

        valid = []
        for entry in group:
            if not entry.is_translated or entry.unconfirmed_import == entry.translation:
                continue
            try:
                target_fields(dict(baseline=entry.writeback_baseline,
                                   translation=entry.translation, original_text=entry.original_text,
                                   components=entry.related_components or [entry.original_component]))
            except (ValueError, KeyError, TypeError):
                continue
            valid.append(entry)
        valid_ids = {id(entry) for entry in valid}
        preferred = {entry.translation for entry in valid
                     if entry.translation_state in ('confirmed', 'locked')}
        drafts = {entry.translation for entry in valid if entry.translation_state == 'draft'}
        candidates = preferred or (manual & {entry.translation for entry in valid} if manual else drafts)
        if len(candidates) != 1:
            continue
        canonical = next(iter(candidates))
        for entry in group:
            if entry.translation_state != 'draft' or entry.unconfirmed_import == entry.translation:
                continue
            if not entry.is_translated or (preferred and id(entry) in valid_ids and entry.translation != canonical):
                replacements[id(entry)] = canonical
    return replacements, conflicts


def create_task(scan: ScanResult, selected=None, *, task_root=None):
    """Freeze selected rows, including explicit selections with empty translations.

    With no selection, use translated scan rows. Older exchange dictionaries can
    be reported but cannot supply trusted scan baselines.
    """
    source = checked_path(scan.map_path)
    require_complete_map(source)
    default_storage = task_root is None
    task_root = checked_path(user_task_root() if default_storage else task_root)
    if not source.is_dir() or overlaps(source, task_root):
        raise CopyError('任务数据必须保存在地图目录之外')
    replacements, conflicts = _item_translations(scan.entries)
    if selected is None:
        selected = [entry for entry in scan.entries if entry.is_translated or id(entry) in replacements]
    scan_ids = {id(entry) for entry in scan.entries}
    snapshot = []
    for obj in selected:
        if isinstance(obj, TextEntry):
            row = _entry_to_dict(obj)
            if id(obj) in replacements:
                row['translation'] = replacements[id(obj)]
                row['item_translation_reused'] = True
            if id(obj) in conflicts:
                row['target_error'] = '同一物品字段的人工译文不一致，保留现有译文'
            row['baseline'] = obj.writeback_baseline if id(obj) in scan_ids else None
            if row['baseline'] and row['baseline']['source_file'] != row['source_file']:
                row['baseline'] = None
            if obj.unconfirmed_import is not None and obj.translation == obj.unconfirmed_import:
                row['target_error'] = '译文由后备规则匹配，请人工确认该条译文后再预检'
        else:
            row = {key: obj.get(key) for key in (
                'uid', 'source_file', 'field_path', 'original_text', 'translation')}
            row['baseline'] = None
        for field in ('source_file', 'field_path', 'original_text', 'translation'):
            if not isinstance(row.get(field), str):
                row[field] = ''
        row['entry_id'] = uuid.uuid4().hex
        row['components'] = row.get('original_components') or [row.get('original_component', '')]
        try:
            row['targets'] = target_fields(row)
        except (Unsupported, ValueError) as exc:
            row['targets'] = None
            row.setdefault('target_error', str(exc))
        snapshot.append(row)
    if not snapshot:
        raise ValueError('没有选择任何应用条目')
    payload = _encode({'version': 1, 'entries': snapshot})
    if default_storage:
        migrate_legacy_tasks(LEGACY_TASK_ROOT, task_root)
    return _store_task(source, payload, task_root)


def _store_task(source, payload, task_root):
    require_complete_map(source)
    if not source.is_dir() or overlaps(source, task_root):
        raise CopyError('任务数据必须保存在地图目录之外')
    task_root.mkdir(parents=True, exist_ok=True)
    task_id = uuid.uuid4().hex
    directory = task_root / task_id
    directory.mkdir()
    with closing(sqlite3.connect(directory / 'task.sqlite3')) as db, db:
        db.executescript('''
            CREATE TABLE task (
                task_id TEXT PRIMARY KEY, state TEXT NOT NULL, source TEXT NOT NULL,
                snapshot TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL,
                copy_path TEXT, manifest TEXT, error TEXT
            );
            CREATE TABLE plan (
                entry_id TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT NOT NULL
            );
            CREATE TRIGGER immutable_snapshot
                BEFORE UPDATE OF snapshot, snapshot_sha256, source ON task
                BEGIN SELECT RAISE(ABORT, 'immutable snapshot'); END;
            CREATE TRIGGER immutable_working_copy
                BEFORE UPDATE OF copy_path, manifest ON task
                WHEN OLD.state NOT IN ('copying', 'preflighting')
                BEGIN SELECT RAISE(ABORT, 'immutable working copy'); END;
        ''')
        db.execute('INSERT INTO task VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL)',
                   (task_id, 'created', str(source), payload, _digest(payload)))
    return WritebackTask(task_id, directory)


def prepare_task(task: WritebackTask, requested_output, *, confirmed_closed=False,
                 progress_callback=None):
    """Create and verify a copy, then classify every frozen entry without writing NBT."""
    db_file = task_database(task)
    directory = db_file.parent
    with closing(sqlite3.connect(db_file.as_uri() + '?mode=rw', uri=True)) as db:
        row = _database_record(db, task.task_id)
        source = checked_path(row[0])
        require_complete_map(source)
        requested = checked_path(requested_output)
        if overlaps(source, directory) or overlaps(requested, directory):
            raise CopyError('任务数据目录不能与原地图或工作副本重叠')
        entries = json.loads(row[1])['entries']
        with db:
            if db.execute("UPDATE task SET state='copying' WHERE task_id=? AND state='created'",
                          (task.task_id,)).rowcount != 1:
                raise ValueError('本阶段只接受尚未执行的任务')

        def reserved(output):
            with db:
                db.execute('UPDATE task SET copy_path=? WHERE task_id=?',
                           (str(output), task.task_id))

        try:
            output, manifest = copy_verified(source, requested, confirmed_closed=confirmed_closed,
                                             on_reserved=reserved, task_id=task.task_id)
            with db:
                db.execute("UPDATE task SET state='preflighting', copy_path=?, manifest=? WHERE task_id=?",
                           (str(output), _encode(manifest), task.task_id))
            if progress_callback is not None:
                progress_callback('正在逐条预检工作副本…')
            plan = build_plan(output, entries, collect_protected_names(str(output), include_modern=True))
            with db:
                db.executemany('INSERT INTO plan VALUES (:entry_id, :status, :reason)', plan)
                db.execute("UPDATE task SET state='planned' WHERE task_id=?", (task.task_id,))
        except Exception as exc:
            with db:
                db.execute("UPDATE task SET state='failed', error=? WHERE task_id=?",
                           (str(exc), task.task_id))
            raise
    counts = Counter(item['status'] for item in plan)
    return {'task_id': task.task_id, 'state': 'planned', 'copy_path': str(output),
            'snapshot_sha256': row[2], 'total': len(entries),
            'counts': {status: counts[status] for status in PLAN_STATUSES},
            'entries': [{**entry, **outcome} for entry, outcome in zip(entries, plan, strict=True)]}
