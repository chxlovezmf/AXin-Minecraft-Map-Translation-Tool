"""Synthetic-map regressions for staged writeback and final acceptance."""

from contextlib import closing
import gzip
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import random
import sqlite3
import string
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import nbtlib

import app
import writeback_executor as executor
from apply_translation import apply_translations
from mca_reader import McaFile
from nbt_walker import scan_map
from safe_files import CopyError
from test_translation_regressions import _write_region
from test_writeback_phase_one import _sign
from writeback_task import create_task, prepare_task


REGION = 'region/r.0.0.mca'


def _chunk(x, *objects):
    return nbtlib.File({'Level': nbtlib.Compound({
        'xPos': nbtlib.Int(x), 'zPos': nbtlib.Int(0),
        'TileEntities': nbtlib.List[nbtlib.Compound](objects),
        'Keep': nbtlib.LongArray([1, -2, 3]),
    })}, root_name='Region fixture')


def _read_chunk(path, slot=(0, 0)):
    with McaFile(str(path)) as mca:
        return nbtlib.File.from_fileobj(BytesIO(mca.read_chunk_raw(*slot)))


class PhaseTwoTests(unittest.TestCase):
    def setUp(self):
        temp_root = Path(__file__).resolve().parents[1] / '.codex-tmp'
        temp_root.mkdir(exist_ok=True)
        fixture = tempfile.TemporaryDirectory(prefix='commit-test-', dir=temp_root)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.source = self.root / 'original'
        self.copy = self.root / 'copy'
        self.path = self.copy / REGION
        (self.source / 'region').mkdir(parents=True)

    def _region(self, chunks):
        _write_region(self.source / REGION, {slot: executor._serialize(doc)
                                             for slot, doc in chunks.items()})

    def _prepare(self, translations=None):
        scan = scan_map(str(self.source))
        for entry in scan.entries:
            entry.translation = (translations.get(entry.original_text, '') if translations is not None
                                 else '译文')
        task = create_task(scan, task_root=self.root / 'tasks')
        return task, prepare_task(task, self.copy, confirmed_closed=True)

    def _database(self, task):
        return closing(sqlite3.connect(task.directory / 'task.sqlite3'))

    def _change_sign(self, index, value):
        doc = _read_chunk(self.path)
        doc['Level']['TileEntities'][index]['Text1'] = nbtlib.String(value)
        with McaFile(str(self.path)) as mca:
            mca.write_chunk(0, 0, executor._serialize(doc))

    def _simple_region(self):
        self._region({(0, 0): _chunk(0, _sign(1, 'First line'))})

    def test_mca_one_success_one_conflict_same_chunk_and_original_hashes(self):
        self._region({(0, 0): _chunk(0, _sign(1, 'First line'), _sign(2, 'Second line'))})
        hashes = {p: executor._hash(p) for p in self.source.rglob('*') if p.is_file()}
        task, plan = self._prepare({'First line': '成功', 'Second line': '翻译'})
        self.assertEqual(plan['counts']['ready'], 2)
        self._change_sign(1, 'External edit')
        before = executor._hash(self.path)
        outcome = executor.execute_task(task)
        self.assertEqual((outcome['state'], outcome['applied'], len(outcome['files'])), ('partial', 1, 1))
        first, second = outcome['entries']
        self.assertEqual((first['preflight_status'], first['write_status'], first['verification_status']),
                         ('ready', 'replaced', 'verified'))
        self.assertEqual((second['preflight_status'], second['recheck_status'], second['write_status']),
                         ('ready', 'changed', 'not_attempted'))
        doc = _read_chunk(self.path)
        self.assertEqual([s['Text1'] for s in doc['Level']['TileEntities']], ['成功', 'External edit'])
        self.assertEqual(doc['Level']['Keep'].tolist(), [1, -2, 3])
        state = outcome['files'][0]
        self.assertNotEqual(state['baseline_sha256'], before)
        self.assertEqual(state['before_sha256'], before)
        self.assertEqual(state['final_sha256'], executor._hash(self.path))
        self.assertEqual(executor._hash(self.copy / state['backup_path']), before)
        self.assertEqual({p: executor._hash(p) for p in hashes}, hashes)
        with self._database(task) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM writeback_entries').fetchone(), (2,))
            self.assertEqual(db.execute('SELECT state FROM writeback_files').fetchone(), ('verified',))

    def test_mca_multiple_chunks_allocation_growth_and_untouched_slots(self):
        self._region({(0, 0): _chunk(0, _sign(1, 'First line')),
                      (1, 0): _chunk(1, _sign(16, 'Second line')),
                      (0, 1): _chunk(0, _sign(2, 'Keep this line'))})
        source_file = self.source / REGION
        with McaFile(str(source_file)) as mca:
            mca.write_chunk(1, 0, mca.read_chunk_raw(1, 0), compression_type=1)
            untouched = mca.validate_region_storage({(0, 0), (1, 0)})
        translation = ''.join(random.Random(21).choices(string.ascii_letters, k=18000))
        task, _ = self._prepare({'First line': translation, 'Second line': '第二处'})
        self.assertEqual(executor.execute_task(task)['applied'], 2)
        self.assertGreater(self.path.stat().st_size, source_file.stat().st_size)
        self.assertEqual(self.path.stat().st_size % McaFile.SECTOR_SIZE, 0)
        with McaFile(str(self.path)) as mca:
            self.assertEqual(mca.validate_region_storage({(0, 0), (1, 0)}), untouched)
            self.assertEqual(mca.validate_chunk_storage(1, 0), 1)
        self.assertEqual(_read_chunk(self.path)['Level']['TileEntities'][0]['Text1'], translation)
        self.assertEqual(_read_chunk(self.path, (1, 0))['Level']['TileEntities'][0]['Text1'], '第二处')

    def test_gzip_dat_preserves_root_name_and_non_target_nbt(self):
        self._region({(0, 0): _chunk(0)})
        original = self.source / 'level.dat'
        document = nbtlib.File({'Data': nbtlib.Compound({
            'LevelName': nbtlib.String('Old world'), 'Seed': nbtlib.Long(-77),
            'Extra': nbtlib.Compound({'Flag': nbtlib.Byte(1)}),
        })}, root_name='World data')
        original.write_bytes(gzip.compress(executor._serialize(document)))
        before = executor._hash(original)
        task, _ = self._prepare({'Old world': '中文世界'})
        outcome = executor.execute_task(task)
        self.assertEqual((outcome['applied'], outcome['verified']), (1, 1))
        payload = (self.copy / 'level.dat').read_bytes()
        self.assertEqual(payload[:2], b'\x1f\x8b')
        restored = nbtlib.File.from_fileobj(BytesIO(gzip.decompress(payload)))
        self.assertEqual(restored.root_name, 'World data')
        self.assertEqual(restored['Data']['LevelName'], '中文世界')
        self.assertEqual(restored['Data']['Seed'], -77)
        self.assertIsInstance(restored['Data']['Extra']['Flag'], nbtlib.Byte)
        self.assertEqual(executor._hash(original), before)

    def test_grouped_sign_and_command_preserve_structure(self):
        sign = _sign(1, '[{"text":"North","color":"gold"},{"text":" door","bold":true}]',
                     '{"text":"Second","color":"yellow"}')
        sign['Text3'] = nbtlib.String('""')
        sign['Color'] = nbtlib.String('black')
        command = nbtlib.Compound({
            'id': nbtlib.String('minecraft:command_block'), 'x': nbtlib.Int(2),
            'y': nbtlib.Int(64), 'z': nbtlib.Int(0), 'auto': nbtlib.Byte(1),
            'Command': nbtlib.String(
                '/execute as @a run title @s title {"text":"Welcome","color":"red","bold":true}'),
        })
        self._region({(0, 0): _chunk(0, sign, command)})
        task, plan = self._prepare({'North door\nSecond': '北门\n第二行', 'Welcome': '欢迎'})
        self.assertEqual(plan['total'], 2)
        self.assertEqual(executor.execute_task(task)['verified'], 2)
        restored_sign, restored_command = _read_chunk(self.path)['Level']['TileEntities']
        self.assertEqual(json.loads(restored_sign['Text1']),
                         [{'text': '北门', 'color': 'gold'}, {'text': '', 'bold': True}])
        self.assertEqual(json.loads(restored_sign['Text2']), {'text': '第二行', 'color': 'yellow'})
        self.assertEqual((restored_sign['Text3'], restored_sign['Color']), ('""', 'black'))
        prefix, component = restored_command['Command'].split('title @s title ', 1)
        self.assertEqual(prefix, '/execute as @a run ')
        self.assertEqual(json.loads(component), {'text': '欢迎', 'color': 'red', 'bold': True})
        self.assertEqual(restored_command['auto'], 1)

    def test_corrupt_mca_candidate_is_rejected_before_replace(self):
        self._region({(0, 0): _chunk(0, _sign(1, 'First line')), (1, 0): _chunk(1)})
        task, _ = self._prepare()
        before = executor._hash(self.path)
        write = McaFile.write_chunk

        def corrupt(region, *args, **kwargs):
            write(region, *args, **kwargs)
            with open(region.path, 'r+b') as handle:
                # A byte in the untouched slot's padding must also be preserved.
                handle.seek(4 * 4096 - 1)
                handle.write(b'\xff')

        with patch.object(McaFile, 'write_chunk', corrupt):
            report = executor.execute_task(task)
        self.assertEqual(report['verified'], 0)
        self.assertEqual(report['files'][0]['state'], 'stage_failed')
        self.assertEqual(executor._hash(self.path), before)
        self.assertTrue((self.copy / report['files'][0]['temp_path']).is_file())

    def test_corrupt_dat_candidate_is_rejected_before_replace(self):
        self._region({(0, 0): _chunk(0)})
        with gzip.open(self.source / 'level.dat', 'wb') as handle:
            nbtlib.File({'Data': nbtlib.Compound({'LevelName': nbtlib.String('Old world')})}).write(handle)
        task, _ = self._prepare()
        path = self.copy / 'level.dat'
        before = executor._hash(path)
        with patch.object(executor.gzip, 'compress', return_value=b'invalid gzip'):
            report = executor.execute_task(task)
        self.assertEqual((report['verified'], report['files'][0]['state']), (0, 'stage_failed'))
        self.assertEqual(executor._hash(path), before)

    def test_valid_candidate_with_changed_non_target_nbt_is_rejected(self):
        self._simple_region()
        task, _ = self._prepare()
        before = executor._hash(self.path)
        write = McaFile.write_chunk

        def corrupt(region, x, z, payload, **kwargs):
            document = nbtlib.File.from_fileobj(BytesIO(payload))
            document['Level']['Keep'] = nbtlib.LongArray([9, 9, 9])
            return write(region, x, z, executor._serialize(document), **kwargs)

        with patch.object(McaFile, 'write_chunk', corrupt):
            report = executor.execute_task(task)
        file = report['files'][0]
        self.assertEqual((report['verified'], file['state']), (0, 'stage_failed'))
        self.assertIn('非目标字段', file['error'])
        self.assertEqual(executor._hash(self.path), before)

    def test_prepared_journal_and_entry_decisions_are_durable_before_replace(self):
        self._region({(0, 0): _chunk(0, _sign(1, 'First line'), _sign(2, 'Second line'))})
        task, _ = self._prepare()
        self._change_sign(1, 'External edit')
        before = executor._hash(self.path)
        real_replace = os.replace
        observed = []

        def inspect_before_replace(candidate, destination):
            with self._database(task) as db:
                state, before_hash, candidate_hash, backup = db.execute(
                    'SELECT state, before_sha256, candidate_sha256, backup_path FROM writeback_files'
                ).fetchone()
                statuses = db.execute('SELECT recheck_status FROM writeback_entries').fetchall()
            observed.append((state, before_hash, executor._hash(candidate) == candidate_hash,
                             executor._hash(self.copy / backup), sorted(statuses)))
            return real_replace(candidate, destination)

        with patch.object(executor.os, 'replace', inspect_before_replace):
            self.assertEqual(executor.execute_task(task)['verified'], 1)
        self.assertEqual(observed, [('prepared', before, True, before, [('changed',), ('ready',)])])

    def test_replace_failure_keeps_original_and_allows_safe_retry(self):
        self._simple_region()
        task, _ = self._prepare()
        before = executor._hash(self.path)
        with patch.object(executor.os, 'replace', side_effect=PermissionError('replace denied')):
            report = executor.execute_task(task)
        file = report['files'][0]
        self.assertEqual((report['applied'], file['state']), (0, 'replace_failed'))
        self.assertEqual(report['entries'][0]['write_status'], 'not_committed')
        self.assertEqual(executor._hash(self.path), before)
        self.assertEqual(executor._hash(self.copy / file['backup_path']), before)
        self.assertEqual(executor._hash(self.copy / file['temp_path']), file['candidate_sha256'])
        self.assertEqual(executor.execute_task(task)['applied'], 1)

    def test_final_reopen_failure_never_reports_success_or_automatically_rewrites(self):
        self._simple_region()
        task, _ = self._prepare()
        before = executor._hash(self.path)
        read = executor._read_documents
        real_replace = os.replace
        replaced = False

        def replace(candidate, destination):
            nonlocal replaced
            real_replace(candidate, destination)
            replaced = True

        def fail_final(path, *args, **kwargs):
            if replaced and path == self.path:
                raise OSError('simulated final read failure')
            return read(path, *args, **kwargs)

        with patch.object(executor.os, 'replace', replace), \
             patch.object(executor, '_read_documents', fail_final):
            report = executor.execute_task(task)
        file, row = report['files'][0], report['entries'][0]
        self.assertEqual((report['verified'], file['state']), (0, 'verification_failed'))
        self.assertEqual((row['write_status'], row['verification_status']), ('replaced', 'failed'))
        self.assertEqual(executor._hash(self.copy / file['backup_path']), before)
        self.assertEqual(file['candidate_sha256'], executor._hash(self.path))
        retry = executor.execute_task(task)
        self.assertEqual((retry['verified'], retry['files'][0]['state']), (0, 'blocked'))

    def test_repeat_recognizes_verified_values_without_replacing(self):
        # No stable coordinate/UUID on the list element: its fallback anchor
        # also changes when the content is translated.
        sign = _sign(1, 'First line')
        del sign['x']
        self._region({(0, 0): _chunk(0, sign)})
        task, _ = self._prepare()
        first = executor.execute_task(task)
        self.assertEqual(first['applied'], 1)
        before = executor._hash(self.path)
        with patch.object(executor.os, 'replace') as replace:
            second = executor.execute_task(task)
        replace.assert_not_called()
        self.assertEqual((second['applied'], second['already_target']), (0, 1))
        self.assertEqual(executor._hash(self.path), before)

    def test_existing_target_with_content_anchor_is_verified_without_replacing(self):
        sign = _sign(1, 'First line')
        del sign['x']
        self._region({(0, 0): _chunk(0, sign)})
        task, _ = self._prepare()
        self._change_sign(0, '译文')
        with patch.object(executor.os, 'replace') as replace:
            report = executor.execute_task(task)
        replace.assert_not_called()
        self.assertEqual((report['applied'], report['already_target']), (0, 1))

    def test_legacy_manifest_without_copy_identity_fails_closed(self):
        self._simple_region()
        task, _ = self._prepare()
        with self._database(task) as db, db:
            raw, = db.execute('SELECT manifest FROM task').fetchone()
            manifest = json.loads(raw)
            del manifest['copy_identity']
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute('UPDATE task SET manifest=?', (json.dumps(manifest),))
            db.execute('DROP TRIGGER immutable_working_copy')
            db.execute('UPDATE task SET manifest=?', (json.dumps(manifest),))
        before = executor._hash(self.path)
        with self.assertRaisesRegex(CopyError, '旧任务缺少工作副本目录身份'):
            executor.execute_task(task)
        self.assertEqual(executor._hash(self.path), before)

    def test_detects_multiple_links_even_without_link_creation_permissions(self):
        self._simple_region()
        task, _ = self._prepare()
        real_lstat = Path.lstat
        before = executor._hash(self.path)

        def mock_lstat(path):
            info = real_lstat(path)
            if path == self.path:
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=2)
            return info

        with patch.object(Path, 'lstat', mock_lstat):
            report = executor.execute_task(task)
        self.assertEqual((report['verified'], report['files'][0]['state']), (0, 'read_failed'))
        self.assertIn('无硬链接', report['files'][0]['error'])
        self.assertEqual(executor._hash(self.path), before)

    def test_direct_write_and_unprepared_task_are_blocked(self):
        self._simple_region()
        before = executor._hash(self.source / REGION)
        with self.assertRaisesRegex(CopyError, '暂停旧版直接回写'):
            apply_translations(str(self.source), 'unused.json', create_backup=False)
        ui = SimpleNamespace(scan_result=Mock(), _is_scanning=False,
                             _is_batch_translating=False, _writeback_dialog=None)
        with patch.object(app, 'WritebackDialog') as dialog, patch.object(app, 'export_json') as export:
            app.TranslationTool._start_apply(ui)
        dialog.assert_called_once_with(ui, ui.scan_result)
        export.assert_not_called()
        scan = scan_map(str(self.source))
        scan.entries[0].translation = '译'
        task = create_task(scan, task_root=self.root / 'tasks')
        with self.assertRaisesRegex(ValueError, '第一阶段'):
            executor.execute_task(task)
        self.assertEqual(executor._hash(self.source / REGION), before)

    def test_replaced_copy_directory_is_rejected(self):
        self._simple_region()
        task, _ = self._prepare()
        self.copy.rename(self.root / 'released-copy')
        (self.copy / 'region').mkdir(parents=True)
        self.path.write_bytes((self.source / REGION).read_bytes())
        before = executor._hash(self.path)
        with self.assertRaisesRegex(CopyError, '目录与第一阶段'):
            executor.execute_task(task)
        self.assertEqual(executor._hash(self.path), before)

    def test_working_file_hardlink_to_original_is_rejected(self):
        self._simple_region()
        task, _ = self._prepare()
        original = self.source / REGION
        before = executor._hash(original)
        self.path.unlink()
        try:
            os.link(original, self.path)
        except OSError as exc:
            self.skipTest(f'无法在当前环境创建真实硬链接：{exc}')
        report = executor.execute_task(task)
        self.assertEqual((report['verified'], report['files'][0]['state']), (0, 'read_failed'))
        self.assertIn('无硬链接', report['files'][0]['error'])
        self.assertEqual(original.read_bytes(), self.path.read_bytes())
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(), before)
