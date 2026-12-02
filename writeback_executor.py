"""Commit frozen writeback plans to their verified working copies."""

from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import gzip
from io import BytesIO
import json
import os
import sqlite3
import stat
import uuid

import nbtlib

from mca_reader import McaFile
from protected_names import collect_protected_names
from safe_files import (CopyError, _read_file, _stamp, checked_path,
                        directory_identity, overlaps, require_complete_map,
                        safe_relative, session_guard)
from writeback_preflight import _check_entry, _object_keys, entry_root, replace_string
from writeback_task import _database_record, task_database


RECHECKABLE = {'ready', 'already_target', 'changed', 'not_found'}
RECOVERY_REQUIRED = {'prepared', 'replaced', 'verification_failed'}
EXECUTABLE_STATES = ('planned', 'applied', 'partial', 'apply_failed', 'paused')
CONFLICTS = {'changed', 'not_found', 'ambiguous'}


def _file_stamp(path):
    info = checked_path(path).lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise CopyError(f'回写只接受无硬链接的普通文件：{path.name}')
    return _stamp(info)


def _hash(path):
    return _read_file(path, _file_stamp(path))


def _serialize(document):
    buffer = BytesIO()
    document.write(buffer)
    return buffer.getvalue()


def _read_documents(path, slots, *, region):
    def parse(raw):
        document = nbtlib.File.from_fileobj(BytesIO(raw))
        if _serialize(document) != raw:
            raise ValueError('NBT 无法原样往返序列化')
        return document

    if not region:
        if slots != {()}:
            raise ValueError('DAT 文件不能使用区块槽位')
        with gzip.open(path, 'rb') as handle:
            return {(): parse(handle.read())}
    documents = {}
    with McaFile(str(path)) as mca:
        for slot in slots:
            mca.validate_chunk_storage(*slot)
            data = mca.read_chunk_raw(*slot)
            if data is None:
                raise ValueError(f'MCA 区块不可读：{slot}')
            documents[slot] = parse(data)
    return documents


def _slot(entry):
    return tuple(entry['baseline']['slot'] or ())


def _edit_entry(document, entry):
    root = entry_root(document, entry['baseline'])
    for old, target in zip(entry['baseline']['fields'], entry['targets'], strict=True):
        replace_string(root, target['path'], old['value'], target['value'])


def _verify(path, *, region, expected, untouched, compression, entries, counts, protected):
    _file_stamp(path)
    if region:
        with McaFile(str(path)) as mca:
            if mca.validate_region_storage(compression) != untouched:
                raise ValueError('未修改 MCA 槽位、时间戳或扇区数据发生变化')
            if any(mca.validate_chunk_storage(*slot) != scheme for slot, scheme in compression.items()):
                raise ValueError('MCA 目标区块的压缩格式发生变化')
    documents = _read_documents(path, set(expected), region=region)
    for slot, document in documents.items():
        if _serialize(document) != expected[slot]:
            raise ValueError(f'最终 NBT 与预期不同，可能涉及非目标字段：{slot}')
    for entry in entries:
        status, reason = _check_entry(entry, counts, protected,
                                      lambda slot: documents[tuple(slot or ())],
                                      verified_target=True)
        if status != 'already_target':
            raise ValueError(f'条目 {entry["entry_id"]} 验收失败：{reason}')


def _record_file(db, record, rows=()):
    with db:
        db.execute('''
        INSERT INTO writeback_files VALUES (
            :run_id, :relative_path, :state, :baseline_sha256, :before_sha256,
            :candidate_sha256, :final_sha256, :backup_path, :temp_path, :error)
        ON CONFLICT(run_id, relative_path) DO UPDATE SET
            state=excluded.state, before_sha256=excluded.before_sha256,
            candidate_sha256=excluded.candidate_sha256, final_sha256=excluded.final_sha256,
            backup_path=excluded.backup_path, temp_path=excluded.temp_path,
            error=excluded.error
        ''', record)
        db.executemany('''UPDATE writeback_entries SET recheck_status=:recheck_status,
            write_status=:write_status, verification_status=:verification_status, reason=:reason
            WHERE run_id=:run_id AND entry_id=:entry_id''', rows)


def _inspect_file(path, entries, results, counts, protected, previously_verified, *, record=None):
    try:
        stamp = _file_stamp(path)
    except FileNotFoundError:
        for entry in entries:
            results[entry['entry_id']].update(recheck_status='not_found', reason='工作副本中缺少该文件')
        return None, {}
    digest = _read_file(path, stamp)
    if record is not None:
        record['before_sha256'] = digest
    documents = {}

    def read_root(slot):
        key = tuple(slot or ())
        if key not in documents:
            documents.update(_read_documents(path, {key}, region=path.suffix == '.mca'))
        return documents[key]

    for entry in entries:
        entry_id = entry['entry_id']
        status, reason = _check_entry(entry, counts, protected, read_root,
                                      verified_target=(entry_id, digest) in previously_verified)
        results[entry_id].update(recheck_status=status, reason=reason)
    if _hash(path) != digest:
        raise CopyError('逐条检查时文件发生变化')
    return stamp, documents


def _commit_file(db, record, path, copy_root, check_copy, entries, results, counts, protected,
                 previously_verified):
    region = path.suffix == '.mca'
    phase = 'read'
    try:
        before_stamp, documents = _inspect_file(path, entries, results, counts, protected,
                                                previously_verified, record=record)
        selected = [entry for entry in entries
                    if results[entry['entry_id']]['recheck_status'] in ('ready', 'already_target')]
        edits = {_slot(entry) for entry in selected
                 if results[entry['entry_id']]['recheck_status'] == 'ready'}
        if not selected:
            record['state'] = 'no_changes'
            return

        if region:
            with McaFile(str(path)) as mca:
                untouched = mca.validate_region_storage(edits)
                compression = {slot: mca.validate_chunk_storage(*slot) for slot in edits}
        else:
            untouched = None
            compression = {}

        for entry in selected:
            if results[entry['entry_id']]['recheck_status'] == 'ready':
                _edit_entry(documents[_slot(entry)], entry)
        expected = {slot: _serialize(documents[slot]) for slot in {_slot(e) for e in selected}}
        verify = dict(region=region, expected=expected, untouched=untouched, compression=compression,
                      entries=selected, counts=counts, protected=protected)

        if edits:
            phase = 'stage'
            token = uuid.uuid4().hex
            backup = path.with_name(f'.writeback-{token}.bak')
            temporary = path.with_name(f'.writeback-{token}.tmp')
            record.update(state='staging', backup_path=backup.relative_to(copy_root).as_posix(),
                          temp_path=temporary.relative_to(copy_root).as_posix())
            _record_file(db, record, (results[entry['entry_id']] for entry in entries))
            check_copy()
            if _read_file(path, before_stamp, output=backup) != record['before_sha256']:
                raise CopyError('备份期间目标文件发生变化')
            with backup.open('r+b') as handle:
                os.fsync(handle.fileno())
            if region:
                _read_file(backup, _file_stamp(backup), output=temporary)
                _file_stamp(temporary)
                with McaFile(str(temporary)) as mca:
                    for slot in sorted(edits):
                        mca.write_chunk(*slot, expected[slot], compression_type=compression[slot])
            else:
                with temporary.open('xb') as handle:
                    handle.write(gzip.compress(expected[()], mtime=0))
            _file_stamp(temporary)
            with temporary.open('r+b') as handle:
                os.fsync(handle.fileno())
            candidate = _hash(temporary)
            record['candidate_sha256'] = candidate
            _verify(temporary, **verify)
            if _hash(backup) != record['before_sha256'] or _hash(temporary) != candidate:
                raise CopyError('备份或临时文件在验证后发生变化')
            record['state'] = 'prepared'
            _record_file(db, record)

            phase = 'replace'
            check_copy()
            if _hash(temporary) != candidate:
                raise CopyError('提交前临时文件发生变化')
            if _hash(path) != record['before_sha256'] or _file_stamp(path) != before_stamp:
                raise CopyError('提交前目标文件发生变化')
            check_copy()
            os.replace(temporary, path)
            phase = 'final'
            record['state'] = 'replaced'
            _record_file(db, record)

        check_copy()
        wanted_hash = record['candidate_sha256'] or record['before_sha256']
        record['final_sha256'] = _hash(path)
        if record['final_sha256'] != wanted_hash:
            raise CopyError('最终文件哈希与预期不一致')
        _verify(path, **verify)
        if _hash(path) != wanted_hash:
            raise CopyError('验收期间最终文件发生变化')
        record['state'] = 'verified'
    except sqlite3.Error:
        raise
    except Exception as exc:
        record.update(state={'read': 'read_failed', 'stage': 'stage_failed',
                             'replace': 'replace_failed', 'final': 'verification_failed'}[phase],
                      error=str(exc))
        if phase == 'replace':
            try:
                record['final_sha256'] = _hash(path)
            except (OSError, CopyError):
                pass
            if record['final_sha256'] != record['before_sha256']:
                record['state'] = 'verification_failed'
        for entry in entries:
            row = results[entry['entry_id']]
            if row['recheck_status'] in ('pending', 'ready', 'already_target'):
                write_status = 'not_attempted'
                if row['recheck_status'] == 'ready':
                    if phase == 'final':
                        write_status = 'replaced'
                    elif record['state'] == 'verification_failed':
                        write_status = 'unknown'
                    else:
                        write_status = 'not_committed'
                row.update(write_status=write_status, verification_status='failed', reason=str(exc))
        return

    for entry in selected:
        row = results[entry['entry_id']]
        written = row['recheck_status'] == 'ready'
        row.update(write_status='replaced' if written else 'already_target',
                   verification_status='verified',
                   reason='最终文件已逐条验收' if written else '最终文件已是目标值')


def _copy_for_task(source_path, directory, copy_path, manifest):
    source, copy_root = checked_path(source_path), checked_path(copy_path)
    require_complete_map(copy_root)
    if any(overlaps(copy_root.resolve(), path.resolve()) for path in (source, directory)):
        raise CopyError('工作副本与原地图或任务数据目录重叠')
    identity = directory_identity(copy_root)
    if not manifest.get('copy_identity'):
        raise CopyError('旧任务缺少工作副本目录身份，请重新创建并预检任务')
    if identity != manifest['copy_identity']:
        raise CopyError('当前目录与第一阶段发布的工作副本身份不一致')
    return copy_root, identity


@contextmanager
def _prepared_task(task, *, writable):
    db_file = task_database(task)
    with closing(sqlite3.connect(db_file.as_uri() + ('?mode=rw' if writable else '?mode=ro'),
                                 uri=True)) as db:
        source, payload, _ = _database_record(db, task.task_id)
        state, copy_path, raw_manifest = db.execute(
            'SELECT state, copy_path, manifest FROM task WHERE task_id=?', (task.task_id,)).fetchone()
        if state not in EXECUTABLE_STATES or not copy_path or not raw_manifest:
            raise ValueError('必须先完成第一阶段，或等待当前任务恢复')
        entries = json.loads(payload)['entries']
        manifest = json.loads(raw_manifest)
        copy_root, identity = _copy_for_task(source, db_file.parent, copy_path, manifest)
        plan = {entry_id: (status, reason) for entry_id, status, reason in
                db.execute('SELECT entry_id, status, reason FROM plan')}
        if plan.keys() != {entry['entry_id'] for entry in entries}:
            raise ValueError('逐条预检记录不完整')
        with session_guard(copy_root) as lock:
            if 'session.lock' in manifest['files'] and lock is None:
                raise CopyError('工作副本的 session.lock 已丢失')

            def check_copy():
                if directory_identity(copy_root) != identity:
                    raise CopyError('工作副本目录身份发生变化')
                path = safe_relative(copy_root, 'session.lock')
                if lock is None:
                    if path.exists():
                        raise CopyError('工作副本开始出现会话锁，请关闭地图后重试')
                elif _stamp(path.stat())[:4] != _stamp(os.fstat(lock.fileno()))[:4]:
                    raise CopyError('工作副本的会话锁发生变化')

            check_copy()
            yield db, copy_root, check_copy, manifest['files'], entries, plan


def _task_rows(entries, plan, manifest):
    counts = Counter(key for entry in entries if entry['translation'].strip()
                     for key in _object_keys(entry))
    by_file = defaultdict(list)
    results = {}
    for entry in entries:
        entry_id, relative = entry['entry_id'], entry['source_file']
        status, reason = plan[entry_id]
        eligible = status in RECHECKABLE and relative in manifest
        results[entry_id] = dict(entry_id=entry_id, relative_path=relative,
                                 preflight_status=status, reason=reason,
                                 recheck_status='pending' if eligible else 'not_checked',
                                 write_status='not_attempted', verification_status='not_applicable')
        if eligible:
            by_file[relative].append(entry)
    return counts, by_file, results


def _journal_exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='writeback_files'").fetchone() is not None


def _unresolved_paths(db):
    if not _journal_exists(db):
        return set()
    return {path for path, state in db.execute('SELECT relative_path, state FROM writeback_files')
            if state in RECOVERY_REQUIRED}


def _verified_entries(db, relative):
    if not _journal_exists(db):
        return set()
    return set(db.execute('''
        SELECT e.entry_id, f.final_sha256 FROM writeback_entries e
        JOIN writeback_files f USING (run_id, relative_path)
        WHERE e.relative_path=? AND e.verification_status='verified' AND f.state='verified'
    ''', (relative,)))


def inspect_task(task):
    """Re-read an existing working copy before asking for another confirmation."""
    with _prepared_task(task, writable=False) as (db, copy_root, check_copy, manifest, entries, plan):
        unresolved = _unresolved_paths(db)
        if unresolved:
            raise CopyError(f'有尚未确认的文件提交：{min(unresolved)}。请保留副本和备份，可另建任务。')
        counts, by_file, results = _task_rows(entries, plan, manifest)
        protected = collect_protected_names(str(copy_root), include_modern=True)
        for relative, group in by_file.items():
            check_copy()
            path = safe_relative(copy_root, relative)
            _inspect_file(path, group, results, counts, protected, _verified_entries(db, relative))
        rows = []
        for entry in entries:
            result = results[entry['entry_id']]
            status = result['recheck_status']
            rows.append({**entry, **result, 'status': result['preflight_status'] if status == 'not_checked'
                         else status})
        return dict(task_id=task.task_id, copy_path=str(copy_root), total=len(rows), entries=rows)


def execute_task(task, *, cancel_requested=None, progress_callback=None):
    """Execute a prepared task, allowing cancellation between committed files."""
    with _prepared_task(task, writable=True) as (db, copy_root, check_copy, manifest, entries, plan):
        with db:
            if db.execute("""UPDATE task SET state='applying', error=NULL
                             WHERE task_id=? AND state IN (?, ?, ?, ?, ?)""",
                          (task.task_id, *EXECUTABLE_STATES)).rowcount != 1:
                raise ValueError('工作副本任务正在执行')
        return _execute(db, task.task_id, copy_root, check_copy, manifest, entries, plan,
                        cancel_requested, progress_callback)


def _execute(db, task_id, copy_root, check_copy, manifest, entries, plan,
             cancel_requested, progress_callback):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS writeback_files (
            run_id TEXT, relative_path TEXT, state TEXT NOT NULL, baseline_sha256 TEXT,
            before_sha256 TEXT, candidate_sha256 TEXT, final_sha256 TEXT,
            backup_path TEXT, temp_path TEXT, error TEXT,
            PRIMARY KEY (run_id, relative_path)
        );
        CREATE TABLE IF NOT EXISTS writeback_entries (
            run_id TEXT, entry_id TEXT, relative_path TEXT NOT NULL, preflight_status TEXT NOT NULL,
            recheck_status TEXT NOT NULL, write_status TEXT NOT NULL,
            verification_status TEXT NOT NULL, reason TEXT NOT NULL,
            PRIMARY KEY (run_id, entry_id)
        );
        CREATE INDEX IF NOT EXISTS writeback_files_by_path ON writeback_files(relative_path, state);
    ''')
    run_id = uuid.uuid4().hex
    counts, by_file, results = _task_rows(entries, plan, manifest)
    unresolved = _unresolved_paths(db)
    protected = set() if unresolved else collect_protected_names(str(copy_root), include_modern=True)
    for result in results.values():
        result['run_id'] = run_id

    # Persist pending rows before filesystem writes so recovery can identify
    # the exact snapshot entries associated with a prepared file transaction.
    with db:
        db.executemany('INSERT INTO writeback_entries VALUES (:run_id, :entry_id, :relative_path,'
                       ' :preflight_status, :recheck_status, :write_status, :verification_status, :reason)',
                       results.values())
    files = []
    cancelled, stopped = False, None
    for relative in sorted(by_file, key=lambda path: path not in unresolved):
        if cancel_requested is not None and cancel_requested() and not unresolved:
            cancelled = True
            break
        group = by_file[relative]
        record = dict(run_id=run_id, relative_path=relative, state='blocked',
                      baseline_sha256=manifest[relative]['sha256'], before_sha256=None,
                      candidate_sha256=None, final_sha256=None, backup_path=None,
                      temp_path=None, error=None)
        try:
            if unresolved:
                raise CopyError('此文件有尚未确认的提交，需要先恢复')
            check_copy()
            path = safe_relative(copy_root, relative)
        except (CopyError, OSError) as exc:
            record['error'] = str(exc)
            for entry in group:
                results[entry['entry_id']].update(recheck_status='blocked',
                                                  verification_status='blocked', reason=str(exc))
        else:
            trusted = _verified_entries(db, relative)
            _commit_file(db, record, path, copy_root, check_copy, group, results, counts, protected, trusted)
        _record_file(db, record, (results[entry['entry_id']] for entry in group))
        files.append(record)
        if progress_callback is not None:
            progress_callback(len(files), len(by_file), relative)
        if record['state'] in ('blocked', 'verification_failed'):
            stopped = f'{relative}：{record["error"]}'
            break

    rows = list(results.values())
    applied = sum(r['write_status'] == 'replaced' and r['verification_status'] == 'verified' for r in rows)
    already_target = sum(r['write_status'] == 'already_target' and r['verification_status'] == 'verified'
                         for r in rows)
    verified = applied + already_target
    state = 'paused' if cancelled else (
        'apply_failed' if not verified else ('applied' if verified == len(rows) else 'partial'))
    conflicts = sum(r['recheck_status'] in CONFLICTS or
                    (r['recheck_status'] == 'not_checked' and r['preflight_status'] in CONFLICTS)
                    for r in rows)
    failed = sum(r['verification_status'] in ('failed', 'blocked') or r['recheck_status'] == 'unsupported'
                 for r in rows)
    pending = sum(r['recheck_status'] == 'pending' and r['verification_status'] == 'not_applicable'
                  for r in rows)
    with db:
        db.execute('UPDATE task SET state=?, error=? WHERE task_id=?', (state, stopped, task_id))
    return dict(task_id=task_id, run_id=run_id, state=state, copy_path=str(copy_root),
                total=len(rows), applied=applied, already_target=already_target,
                verified=verified, conflicts=conflicts, failed=failed, pending=pending,
                skipped=len(rows) - verified - conflicts - failed - pending, stopped=stopped,
                cancelled=cancelled, entries=rows, files=files)
