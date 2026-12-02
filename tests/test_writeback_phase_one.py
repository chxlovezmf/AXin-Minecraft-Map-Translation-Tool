"""Synthetic fixtures for verified copy and read-only planning."""

from collections import namedtuple
import gzip
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import nbtlib

import safe_files
import writeback_task
from apply_translation import apply_translations
from nbt_walker import scan_map
from test_translation_regressions import _write_region
from writeback_preflight import build_plan
from writeback_task import create_task, open_task, prepare_task
from writer import apply_translations_from_dict, export_json, import_json


def _sign(x, first, second=''):
    return nbtlib.Compound({
        'id': nbtlib.String('Sign'), 'x': nbtlib.Int(x), 'y': nbtlib.Int(64),
        'z': nbtlib.Int(0), 'Text1': nbtlib.String(first), 'Text2': nbtlib.String(second),
    })


def _region(source, signs=(), entities=(), commands=(), x_position=0):
    chunk = nbtlib.File({'Level': nbtlib.Compound({
        'xPosition': nbtlib.Int(x_position), 'zPosition': nbtlib.Int(0),
        'TileEntities': nbtlib.List[nbtlib.Compound]([*signs, *commands]),
        'Entities': nbtlib.List[nbtlib.Compound](entities),
    })})
    buffer = BytesIO()
    chunk.write(buffer)
    _write_region(source / 'region' / 'r.0.0.mca', {(0, 0): buffer.getvalue()})


class PhaseOneTests(unittest.TestCase):
    def setUp(self):
        temp_root = Path(__file__).resolve().parents[1] / '.codex-tmp'
        temp_root.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='writeback-test-', dir=temp_root)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.source = self.root / 'source'
        self.output = self.root / 'translated'
        self.tasks = self.root / 'tasks'
        (self.source / 'region').mkdir(parents=True)
        (self.source / 'empty').mkdir()
        # The lock file persists after the game releases the OS lock.
        (self.source / 'session.lock').write_bytes(b'closed')
        (self.source / 'resources.zip').write_bytes(b'preserve this fixture')
        _region(self.source, [_sign(1, 'First'), _sign(2, 'Second', 'Line two')])

    def _task(self, scan=None, selected=None):
        scan = scan or scan_map(str(self.source))
        for entry in scan.entries:
            if not entry.translation:
                entry.translation = '译文'
        return create_task(scan, selected, task_root=self.tasks)

    def _prepare(self, task):
        return prepare_task(task, self.output, confirmed_closed=True)

    def _db(self, task):
        return closing(sqlite3.connect(task.directory / 'task.sqlite3'))

    def _hashes(self, root):
        return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in root.rglob('*') if p.is_file()}

    def test_verified_copy_keeps_original_and_uses_numbered_output(self):
        self.output.mkdir()
        (self.output / 'keep').write_text('existing')
        before = self._hashes(self.source)
        task = self._task()
        result = self._prepare(task)
        copied = Path(result['copy_path'])
        self.assertEqual(copied.name, 'translated (2)')
        self.assertEqual(before, self._hashes(self.source))
        self.assertEqual(before, self._hashes(copied))
        self.assertTrue((copied / 'empty').is_dir())
        self.assertTrue((self.output / 'keep').is_file())
        self.assertEqual(result['counts']['ready'], 2)
        self.assertFalse(list(self.root.glob('*.INCOMPLETE')))
        with self._db(task) as db:
            state, raw_manifest, copy_path = db.execute('SELECT state, manifest, copy_path FROM task').fetchone()
            self.assertEqual(state, 'planned')
            self.assertEqual(Path(copy_path), copied)
            self.assertTrue(json.loads(raw_manifest)['session_lock_acquired'])

    def test_source_change_blocks_preflight(self):
        task = self._task()
        read = safe_files._read_file

        def change_after_copy(path, stamp, output=None, locked_handle=None):
            result = read(path, stamp, output, locked_handle)
            if output is not None and path.name == 'resources.zip':
                path.write_bytes(b'external change during copy')
            return result

        with patch.object(safe_files, '_read_file', side_effect=change_after_copy), \
             patch('writeback_task.build_plan') as plan:
            with self.assertRaises(safe_files.CopyError):
                self._prepare(task)
            plan.assert_not_called()
        with self._db(task) as db:
            state, copy_path, manifest = db.execute('SELECT state, copy_path, manifest FROM task').fetchone()
            self.assertEqual(state, 'failed')
            self.assertIsNone(manifest)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plan').fetchone()[0], 0)
        incomplete = Path(copy_path)
        self.assertEqual(incomplete.name, f'.writeback-{task.task_id}.INCOMPLETE')
        self.assertTrue(incomplete.is_dir())
        self.assertFalse(self.output.exists())
        with self.assertRaisesRegex(safe_files.CopyError, 'INCOMPLETE'):
            build_plan(incomplete, [], set())
        with self.assertRaisesRegex(safe_files.CopyError, 'INCOMPLETE'):
            apply_translations(str(incomplete), 'unused.json')

    def test_destination_collision_at_publication_preserves_existing_directory(self):
        rename = safe_files.rename_new_directory

        def race(staged, candidate):
            if candidate == self.output:
                self.output.mkdir()
                (self.output / 'keep').write_text('the other process owns this')
            return rename(staged, candidate)

        with patch.object(safe_files, 'rename_new_directory', side_effect=race):
            result = self._prepare(self._task())
        self.assertEqual(Path(result['copy_path']).name, 'translated (2)')
        self.assertTrue((self.output / 'keep').is_file())
        self.assertFalse(list(self.root.glob('*.INCOMPLETE')))

    @unittest.skipUnless(os.name == 'nt', 'Windows user data directory')
    def test_default_task_storage_uses_e_drive_and_explicit_test_override(self):
        legacy = self.root / 'empty-legacy'
        local = self.root / 'local'
        scan = scan_map(str(self.source))
        scan.entries[0].translation = '新译文'
        with patch.dict(os.environ):
            os.environ.pop('AXIN_TRANSLATOR_DATA_DIR', None)
            self.assertEqual(writeback_task.user_task_root(), Path('E:/AXinMinecraftMapTranslator/writeback'))
        with patch.dict(os.environ, {'LOCALAPPDATA': str(local),
                                    'AXIN_TRANSLATOR_DATA_DIR': str(local / 'AXinMinecraftMapTranslator')}), \
             patch.object(writeback_task, 'LEGACY_TASK_ROOT', legacy):
            task = create_task(scan)
            self.assertEqual(task.directory.parent, local / 'AXinMinecraftMapTranslator' / 'writeback')
            self.assertEqual(open_task(task.task_id), task)

    def test_migration_preserves_legacy_and_latest_sqlite_snapshot(self):
        task = self._task()
        user_root = self.root / 'user-data'
        with self._db(task) as original:
            original.execute('PRAGMA journal_mode=WAL')
            original.execute("UPDATE task SET error='先前留下的错误'")
            original.commit()
            with patch.object(writeback_task, 'LEGACY_TASK_ROOT', self.tasks), \
                 patch.object(writeback_task, 'user_task_root', return_value=user_root):
                migrated = open_task(task.task_id)
                with self._db(migrated) as db:
                    self.assertEqual(db.execute('SELECT error FROM task').fetchone()[0], '先前留下的错误')
                self.assertEqual(self._prepare(task)['counts']['ready'], 2)
                self.assertEqual(open_task(task.task_id), migrated)
                with self._db(migrated) as db:
                    self.assertEqual(db.execute('SELECT state FROM task').fetchone()[0], 'planned')
            self.assertEqual(original.execute('SELECT state FROM task').fetchone()[0], 'created')
        self.assertTrue((task.directory / 'task.sqlite3').exists())

    def test_migration_retains_existing_plan_and_manifest(self):
        task = self._task()
        self._prepare(task)
        with self._db(task) as old:
            expected = old.execute('SELECT state, copy_path, manifest FROM task').fetchone()
            plan = old.execute('SELECT * FROM plan ORDER BY entry_id').fetchall()
        user_root = self.root / 'user-data'
        writeback_task.migrate_legacy_tasks(self.tasks, user_root)
        migrated = open_task(task.task_id, task_root=user_root)
        with self._db(migrated) as db:
            self.assertEqual(db.execute('SELECT state, copy_path, manifest FROM task').fetchone(), expected)
            self.assertEqual(db.execute('SELECT * FROM plan ORDER BY entry_id').fetchall(), plan)

    def test_destination_corruption_blocks_preflight(self):
        task = self._task()
        read = safe_files._read_file

        def corrupt_copy(path, stamp, output=None, locked_handle=None):
            result = read(path, stamp, output, locked_handle)
            if output is not None and path.name == 'resources.zip':
                output.write_bytes(b'x' * stamp[2])
            return result

        with patch.object(safe_files, '_read_file', side_effect=corrupt_copy):
            with self.assertRaisesRegex(safe_files.CopyError, '完整性'):
                self._prepare(task)

    def test_disk_space_small(self):
        usage = namedtuple('Usage', 'total used free')(100, 100, 0)
        with patch.object(safe_files.shutil, 'disk_usage', return_value=usage):
            with self.assertRaisesRegex(safe_files.CopyError, '磁盘空间不足'):
                self._prepare(self._task())
        self.assertFalse(self.output.exists())

    def test_real_exclusive_session_lock_blocks_copy(self):
        task = self._task()
        with (self.source / 'session.lock').open('r+b') as handle:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            command = [
                sys.executable, '-B', '-c',
                'import sys; from safe_files import copy_verified; '
                'copy_verified(sys.argv[1], sys.argv[2], confirmed_closed=True)',
                str(self.source), str(self.output),
            ]
            # Use a separate process because POSIX record locks are process-owned.
            result = subprocess.run(command, capture_output=True, timeout=10,
                                    cwd=Path(__file__).resolve().parents[1])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'CopyError', result.stderr)
        self.assertFalse(self.output.exists())
        self.assertEqual(self._prepare(task)['counts']['ready'], 2)

    def test_same_mca_independent_status_and_partial_group_conflict(self):
        task = self._task()
        _region(self.source, [_sign(1, 'First'), _sign(2, 'Second', 'Changed')])
        result = self._prepare(task)
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['counts']['ready'], 1)
        self.assertEqual(result['counts']['changed'], 1)
        self.assertIn('Text2', result['entries'][1]['reason'])

    def test_same_slot_with_different_chunk_coordinates_is_rejected(self):
        task = self._task()
        _region(self.source, [_sign(1, 'First'), _sign(2, 'Second', 'Line two')],
                x_position=32)
        result = self._prepare(task)
        self.assertEqual(result['counts']['changed'], 2)

    def test_same_entity_multiple_fields_use_distinct_entry_ids(self):
        item = nbtlib.Compound({
            'id': nbtlib.String('Villager'), 'UUIDMost': nbtlib.Long(1),
            'UUIDLeast': nbtlib.Long(2), 'CustomName': nbtlib.String('Merchant'),
            'Offers': nbtlib.Compound({'CustomName': nbtlib.String('Welcome')}),
        })
        _region(self.source, entities=[item])
        result = self._prepare(self._task())
        self.assertEqual(result['counts']['ready'], 2)
        self.assertEqual(len({entry['uid'] for entry in result['entries']}), 1)
        self.assertEqual(len({entry['entry_id'] for entry in result['entries']}), 2)

    def test_already_target_checks_every_field(self):
        scan = scan_map(str(self.source))
        entry = next(e for e in scan.entries if e.related_field_paths)
        entry.translation = '甲\n乙'
        task = self._task(scan, [entry])
        # List position is part of the exact locator.
        _region(self.source, [_sign(1, 'First'), _sign(2, '甲', '乙')])
        result = self._prepare(task)
        self.assertEqual(result['counts']['already_target'], 1)

    def test_frozen_snapshot_survives_external_export_changes(self):
        scan = scan_map(str(self.source))
        entry = scan.entries[0]
        entry.translation = '第一版'
        export = self.root / 'export.json'
        export_json(scan, export)
        task = self._task(scan, [entry])
        entry.translation = '第二版'
        export_json(scan, export)
        with self._db(task) as db, self.assertRaises(sqlite3.IntegrityError):
            db.execute("UPDATE task SET snapshot='changed'")
        result = self._prepare(task)
        self.assertEqual(result['entries'][0]['translation'], '第一版')
        self.assertEqual(result['entries'][0]['targets'][0]['value'], '第一版')

    def test_legacy_export_requires_current_scan_binding(self):
        scan = scan_map(str(self.source))
        entry = scan.entries[0]
        entry.translation = '人工译文'
        export = self.root / 'legacy.json'
        export_json(scan, export)
        imported = import_json(export)[:1]
        entry.translation = ''
        legacy = self._prepare(self._task(scan, imported))
        self.assertEqual(legacy['counts']['unsupported'], 1)
        self.assertEqual(apply_translations_from_dict(imported, scan), 1)
        safe = self._prepare(self._task(scan, [entry]))
        self.assertEqual(safe['counts']['ready'], 1)

    def test_weak_import_remains_blocked_after_export_and_reimport(self):
        scan = scan_map(str(self.source))
        entry = scan.entries[0]
        self.assertEqual(apply_translations_from_dict(
            [{'original_text': entry.original_text, 'translation': '弱匹配'}], scan), 1)
        export = self.root / 'again.json'
        export_json(scan, export)
        rescanned = scan_map(str(self.source))
        self.assertEqual(apply_translations_from_dict(import_json(export), rescanned), 1)
        result = self._prepare(create_task(rescanned, task_root=self.tasks))
        self.assertEqual(result['counts']['unsupported'], 1)
        self.assertIn('人工确认', result['entries'][0]['reason'])

    def test_new_text_in_previously_empty_sign_line_is_a_conflict(self):
        task = self._task()
        _region(self.source, [_sign(1, 'First', 'New line'), _sign(2, 'Second', 'Line two')])
        result = self._prepare(task)
        self.assertEqual(result['counts']['changed'], 1)
        self.assertIn('Text2', result['entries'][0]['reason'])

    def test_missing_location_and_new_protected_name(self):
        villager = nbtlib.Compound({
            'id': nbtlib.String('Villager'), 'UUIDMost': nbtlib.Long(1),
            'UUIDLeast': nbtlib.Long(2), 'CustomName': nbtlib.String('Merchant'),
        })
        _region(self.source, signs=[_sign(1, 'First')], entities=[villager])
        task = self._task()
        command = nbtlib.Compound({
            'id': nbtlib.String('Control'),
            'Command': nbtlib.String('say @e[name=Merchant]'),
        })
        _region(self.source, entities=[villager], commands=[command])
        result = self._prepare(task)
        self.assertEqual(result['counts']['not_found'], 1)
        self.assertEqual(result['counts']['protected'], 1)

    def test_overlap_and_unsafe_relative_paths(self):
        with self.assertRaises(safe_files.CopyError):
            safe_files.copy_verified(self.source, self.source / 'nested', confirmed_closed=True)
        for name in ('../outside.dat', 'D:\\local.dat', '/level.dat', 'data//level.dat',
                     'data/CON.dat', 'level.dat:stream'):
            with self.subTest(name=name), self.assertRaises(safe_files.CopyError):
                safe_files.safe_relative(self.source, name)

    def test_symlink_stops_copy(self):
        try:
            (self.source / 'linked').symlink_to(self.root, target_is_directory=True)
        except OSError:
            if os.environ.get('WRITEBACK_REQUIRE_SYMLINKS') == '1':
                raise
            self.skipTest('操作系统未授权创建符号链接')
        with self.assertRaises(safe_files.CopyError):
            safe_files.copy_verified(self.source, self.output, confirmed_closed=True)
        self.assertFalse(self.output.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows file symlink')
    def test_windows_file_symlink_and_output_parent_alias_are_rejected(self):
        link = self.source / 'linked-resource.zip'
        parent_alias = self.root / 'parent-alias'
        try:
            link.symlink_to(self.root / 'dangling.zip')
            parent_alias.symlink_to(self.root, target_is_directory=True)
        except OSError:
            if os.environ.get('WRITEBACK_REQUIRE_SYMLINKS') == '1':
                raise
            self.skipTest('Windows 未授权创建真实符号链接')
        with self.assertRaisesRegex(safe_files.CopyError, '链接'):
            safe_files.copy_verified(self.source, self.output, confirmed_closed=True)
        with self.assertRaisesRegex(safe_files.CopyError, '链接'):
            safe_files.copy_verified(self.source, parent_alias / 'out', confirmed_closed=True)
        self.assertFalse(self.output.exists())

    def test_symbolic_link_mode_is_rejected_without_needing_create_privilege(self):
        link = self.source / 'linked'
        real_lstat = Path.lstat

        def lstat(path):
            if path == link:
                return SimpleNamespace(st_mode=stat.S_IFLNK, st_file_attributes=0)
            return real_lstat(path)

        with patch.object(Path, 'lstat', lstat):
            with self.assertRaisesRegex(safe_files.CopyError, '链接'):
                safe_files.safe_relative(self.source, 'linked/level.dat')

    @unittest.skipUnless(os.name == 'nt', 'Windows junction')
    def test_windows_junction_stops_copy(self):
        import _winapi
        junction = self.source / 'junction'
        try:
            _winapi.CreateJunction(str(self.root), str(junction))
        except OSError:
            self.skipTest('操作系统未授权创建目录联接')
        try:
            with self.assertRaisesRegex(safe_files.CopyError, '重解析点'):
                safe_files.copy_verified(self.source, self.output, confirmed_closed=True)
            self.assertFalse(self.output.exists())
        finally:
            junction.rmdir()

    def test_dat_and_duplicate_targets_and_empty_selection_rows(self):
        with gzip.open(self.source / 'level.dat', 'wb') as handle:
            nbtlib.File({'Data': nbtlib.Compound({
                'LevelName': nbtlib.String('The world')})}).write(handle)
        scan = scan_map(str(self.source))
        dat = next(e for e in scan.entries if e.source_file == 'level.dat')
        dat.translation = '世界'
        sign = next(e for e in scan.entries if e.source_file.endswith('.mca'))
        sign.translation = '牌子'
        selected = [dat, sign, sign, {'translation': ''}]
        result = self._prepare(create_task(scan, selected, task_root=self.tasks))
        self.assertEqual(result['total'], 4)
        self.assertEqual(result['counts']['ready'], 1)
        self.assertEqual(result['counts']['ambiguous'], 2)
        self.assertEqual(result['counts']['skipped'], 1)
