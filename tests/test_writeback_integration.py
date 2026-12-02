"""Exercise the desktop writeback entry point and task lifecycle with synthetic maps."""

from contextlib import closing
import csv
import gc
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

import nbtlib

import app
import translation_reviews
import writeback_executor as executor
import writeback_task
from mca_reader import McaFile
from nbt_walker import scan_map
from safe_files import CopyError
from test_translation_regressions import _write_region
from test_writeback_phase_one import _sign
from test_writeback_phase_two import _chunk, _read_chunk
from writer import export_csv, export_json
from writeback_task import create_task, list_pending_tasks, open_task, prepare_task, restart_task


class WritebackIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = Path(__file__).resolve().parents[1] / '.codex-tmp'
        temporary.mkdir(exist_ok=True)
        fixture = tempfile.TemporaryDirectory(prefix='integration-test-', dir=temporary)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.source = self.root / '原地图'
        self.output = self.root / '原地图_汉化'
        self.tasks = self.root / '任务'
        (self.source / 'region').mkdir(parents=True)
        storage = patch.object(writeback_task, 'user_task_root', return_value=self.tasks)
        legacy = patch.object(writeback_task, 'LEGACY_TASK_ROOT', self.root / 'legacy')
        storage.start()
        legacy.start()
        self.addCleanup(legacy.stop)
        self.addCleanup(storage.stop)
        reviews = patch.object(translation_reviews, '_database', return_value=self.root / 'reviews.sqlite3')
        reviews.start()
        self.addCleanup(reviews.stop)

    def _fixture(self, *sign_groups):
        for index, group in enumerate(sign_groups):
            document = _chunk(0, *[_sign(number + 1, text) for number, text in enumerate(group)])
            _write_region(self.source / f'region/r.{index}.0.mca',
                          {(0, 0): executor._serialize(document)})
        scan = scan_map(str(self.source))
        for entry in scan.entries:
            entry.translation = f'译文{entry.original_text}'
        return scan

    def _hashes(self):
        return {path.relative_to(self.source): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in self.source.rglob('*') if path.is_file()}

    def _texts(self, root, index):
        chunk = _read_chunk(root / f'region/r.{index}.0.mca')
        return [str(sign['Text1']) for sign in chunk['Level']['TileEntities']]

    def _external_edit(self, index, sign_index, value):
        path = self.output / f'region/r.{index}.0.mca'
        chunk = _read_chunk(path)
        chunk['Level']['TileEntities'][sign_index]['Text1'] = nbtlib.String(value)
        with McaFile(str(path)) as region:
            region.write_chunk(0, 0, executor._serialize(chunk))

    def _window(self, scan=None):
        # Drain cycles from earlier Tk windows on their owning thread,
        # before a writeback worker starts allocating objects.
        gc.collect()
        try:
            window = app.TranslationTool()
        except tk.TclError as exc:
            self.skipTest(f'Tk desktop is unavailable: {exc}')
        self.addCleanup(self._close_window, window)
        window.scan_result = scan
        if scan is not None:
            window._entries = scan.entries
            window._entry_numbers = {id(entry): i for i, entry in enumerate(scan.entries, 1)}
            window._apply_filters()
            window._update_buttons()
        window.update()
        return window

    @staticmethod
    def _exists(window):
        try:
            return window.winfo_exists()
        except tk.TclError:
            return False

    def _close_window(self, window):
        if self._exists(window):
            # This test hosts more than one Tk root in the same process.
            # Discard widget timers that normally disappear on program exit.
            for callback in window.tk.splitlist(window.tk.call('after', 'info')):
                window.tk.call('after', 'cancel', callback)
            window._on_close()

    def _wait(self, window, condition):
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            window.update()
            if condition():
                return
            time.sleep(0.025)
        self.fail('GUI did not reach the expected state')

    def _prepare_in_gui(self, window):
        window.apply_btn.invoke()
        dialog = window._writeback_dialog
        self._wait(window, lambda: not dialog.busy)
        with patch.object(app.filedialog, 'askdirectory', return_value=str(self.root)), \
             patch.object(app.messagebox, 'askyesno', return_value=True):
            dialog.new_btn.invoke()
        self._wait(window, lambda: not dialog.busy)
        self.assertIsNotNone(dialog.task, dialog.status.cget('text'))
        self.assertIn('待写入', dialog.summary.cget('text'))
        self.assertFalse(list(self.output.rglob('*.bak')))
        return dialog

    def test_gui_creates_previews_commits_and_opens_partial_copy(self):
        scan = self._fixture(('First line', 'Second line'))
        before = self._hashes()
        window = self._window(scan)
        dialog = self._prepare_in_gui(window)
        self.assertEqual(len(dialog.tree.get_children()), 2)
        self.assertEqual(self._texts(self.output, 0), ['First line', 'Second line'])
        self._external_edit(0, 1, 'External edit')
        dialog.action_btn.invoke()
        self._wait(window, lambda: not dialog.busy)
        summary = dialog.summary.cget('text')
        self.assertIn('写入并验收 1', summary)
        self.assertIn('冲突 1', summary)
        self.assertIn('失败 0', summary)
        self.assertEqual(self._texts(self.output, 0), ['译文First line', 'External edit'])
        self.assertEqual(self._hashes(), before)
        with patch.object(app.os, 'startfile', create=True) as open_folder:
            dialog.open_btn.invoke()
        open_folder.assert_called_once_with(str(self.output))

    def test_gui_cancels_after_one_file_and_discovers_task_after_reopening(self):
        scan = self._fixture(('First line',), ('Second line',), ('Third line',))
        before = self._hashes()
        window = self._window(scan)
        dialog = self._prepare_in_gui(window)
        task_id = dialog.task.task_id
        entered, release = threading.Event(), threading.Event()
        commit = executor._commit_file

        def half_way(*args, **kwargs):
            entered.set()
            if not release.wait(8):
                raise RuntimeError('Timed out waiting for the GUI cancellation')
            return commit(*args, **kwargs)

        with patch.object(executor, '_commit_file', half_way):
            dialog.action_btn.invoke()
            try:
                self._wait(window, entered.is_set)
                dialog.close_btn.invoke()
                self.assertTrue(dialog.cancel.is_set())
            finally:
                release.set()
            self._wait(window, lambda: not dialog.busy)
        self.assertIn('待处理 2', dialog.summary.cget('text'))
        self.assertIn('已安全暂停', dialog.status.cget('text'))
        persisted, = list_pending_tasks()
        self.assertEqual((persisted['task'].task_id, persisted['state']), (task_id, 'paused'))
        with closing(sqlite3.connect(persisted['task'].directory / 'task.sqlite3')) as db:
            recorded = dict(db.execute('SELECT recheck_status, COUNT(*) FROM writeback_entries '
                                       'GROUP BY recheck_status'))
        self.assertEqual(recorded, {'pending': 2, 'ready': 1})

        dialog.request_close()
        self._close_window(window)
        self._external_edit(2, 0, 'Changed between runs')
        reopened = self._window()
        reopened.apply_btn.invoke()
        dialog = reopened._writeback_dialog
        self._wait(reopened, lambda: not dialog.busy)
        self.assertIn('已暂停', dialog.task_picker.get())
        dialog.resume_btn.invoke()
        self._wait(reopened, lambda: not dialog.busy)
        self.assertIn('待写入 1 · 已是目标值 1 · 冲突 1', dialog.summary.cget('text'))
        dialog.action_btn.invoke()
        self._wait(reopened, lambda: not dialog.busy)
        self.assertIn('写入并验收 1 · 已是目标值 1 · 冲突 1', dialog.summary.cget('text'))
        self.assertEqual(self._texts(self.output, 0), ['译文First line'])
        self.assertEqual(self._texts(self.output, 1), ['译文Second line'])
        self.assertEqual(self._texts(self.output, 2), ['Changed between runs'])
        self.assertEqual(self._hashes(), before)
        task = open_task(task_id)
        repeated = executor.execute_task(task)
        self.assertEqual((repeated['applied'], repeated['already_target'], repeated['conflicts']), (0, 2, 1))

    def test_restart_uses_frozen_snapshot_and_leaves_previous_copy_intact(self):
        scan = self._fixture(('First line',))
        before = self._hashes()
        first = create_task(scan)
        prepare_task(first, self.output, confirmed_closed=True)
        self._external_edit(0, 0, 'Keep the earlier copy')
        fresh = restart_task(first)
        preview = prepare_task(fresh, self.output, confirmed_closed=True)
        self.assertNotEqual(fresh.task_id, first.task_id)
        self.assertNotEqual(Path(preview['copy_path']), self.output)
        self.assertEqual(executor.execute_task(fresh)['verified'], 1)
        self.assertEqual(self._texts(Path(preview['copy_path']), 0), ['译文First line'])
        self.assertEqual(self._texts(self.output, 0), ['Keep the earlier copy'])
        self.assertEqual(self._hashes(), before)
        self.assertEqual([item['task'] for item in list_pending_tasks()], [first])

    def test_editor_lock_and_unlock_survive_reopening_the_map(self):
        scan = self._fixture(('First line',))
        before = self._hashes()
        window = self._window(scan)
        row = scan.entries[0]
        window.tree.selection_set('0')
        self._wait(window, lambda: window._selected_entry is row)
        window._save_translation('locked')
        self.assertEqual(window.trans_text.cget('state'), 'disabled')
        recreated = scan_map(str(self.source))
        translation_reviews.restore_reviews(recreated)
        self.assertEqual((recreated.entries[0].translation, recreated.entries[0].translation_state),
                         ('译文First line', 'locked'))
        window._unlock_translation()
        self.assertEqual(window.trans_text.cget('state'), 'normal')
        translation_reviews.restore_reviews(recreated)
        self.assertEqual(recreated.entries[0].translation_state, 'confirmed')
        self.assertEqual(self._hashes(), before)

    def test_gui_imports_existing_json_and_csv_and_confirms_fallback_before_write(self):
        scan = self._fixture(('First line', 'Second line'))
        before = self._hashes()
        json_path, csv_path = self.root / 'legacy.json', self.root / 'legacy.csv'
        first, second = scan.entries
        second.translation = ''
        export_json(scan, str(json_path))
        first.translation, second.translation = '', 'CSV 译文'
        export_csv(scan, str(csv_path))
        # Exercise the previous CSV format, which did not carry chunk or review fields.
        with csv_path.open(encoding='utf-8-sig', newline='') as handle:
            reader = csv.DictReader(handle)
            fields = [key for key in reader.fieldnames
                      if key not in ('chunk_x', 'chunk_z', 'translation_state', 'needs_writeback_confirmation')]
            rows = list(reader)
        with csv_path.open('w', encoding='utf-8-sig', newline='') as handle:
            legacy_csv = csv.DictWriter(handle, fieldnames=fields, extrasaction='ignore')
            legacy_csv.writeheader()
            legacy_csv.writerows(rows)
        first.translation, second.translation = '', ''
        window = self._window(scan)
        with patch.object(app.filedialog, 'askopenfilename', side_effect=[str(json_path), str(csv_path)]), \
             patch.object(app.messagebox, 'showinfo') as imported, \
             patch.object(app.messagebox, 'showerror') as error:
            window.import_btn.invoke()
            window.import_btn.invoke()
        self.assertEqual(imported.call_count, 2)
        error.assert_not_called()
        self.assertIsNone(first.unconfirmed_import)
        self.assertEqual(second.unconfirmed_import, 'CSV 译文')

        window.tree.selection_set('1')
        self._wait(window, lambda: window._selected_entry is second)
        window._save_translation()
        self.assertIsNone(second.unconfirmed_import)
        dialog = self._prepare_in_gui(window)
        self.assertIn('待写入 2', dialog.summary.cget('text'))
        dialog.action_btn.invoke()
        self._wait(window, lambda: not dialog.busy)
        self.assertIn('写入并验收 2', dialog.summary.cget('text'))
        self.assertEqual(self._texts(self.output, 0), ['译文First line', 'CSV 译文'])
        self.assertEqual(self._hashes(), before)

    def test_uncertain_commit_stops_later_files_and_blocks_resume_preview(self):
        first = create_task(self._fixture(('First line',), ('Second line',)))
        prepare_task(first, self.output, confirmed_closed=True)
        first_file = self.output / 'region/r.0.0.mca'
        verify = executor._verify

        def final_read(path, **kwargs):
            if path == first_file:
                raise OSError('cannot verify final file')
            verify(path, **kwargs)

        with patch.object(executor, '_verify', final_read):
            result = executor.execute_task(first)
        self.assertEqual((result['verified'], result['failed'], result['pending']), (0, 1, 1))
        self.assertIn('r.0.0.mca', result['stopped'])
        self.assertEqual(self._texts(self.output, 1), ['Second line'])
        with self.assertRaisesRegex(CopyError, '尚未确认的文件提交'):
            executor.inspect_task(first)
        with patch.object(executor.os, 'replace') as replace:
            executor.execute_task(first)
        replace.assert_not_called()
