"""Live translation options use synthetic scan/import data and mocked HTTP only."""

from contextlib import ExitStack
from pathlib import Path
import tempfile
import tkinter as tk
from unittest import TestCase
from unittest.mock import Mock, patch

import app
import translator as tr
from models import ScanResult
from test_engine_audit import Response
from test_translation_workflow import entry
from writer import export_csv, export_json


class BatchOptionsTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(app, 'get_ui_settings', return_value={}))
        self.save_ui = self.stack.enter_context(patch.object(app, 'set_ui_settings'))
        self.save_engine = self.stack.enter_context(patch.object(app, 'set_engine_config'))
        self.stack.enter_context(patch.object(app, 'get_engine_config', return_value={
            'api_key': 'fixture-existing:fx', 'base_url': tr.DEEPL_FREE_URL,
            'extra_setting': 'preserve',
        }))
        self.folder = self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix='batch-options-', dir=Path(__file__).resolve().parents[1] / '.codex-tmp'))
        try:
            self.window = app.TranslationTool()
        except tk.TclError as exc:
            self.skipTest(f'Tk desktop unavailable: {exc}')
        self.addCleanup(self._close)
        self.window.withdraw()
        self.window.update_idletasks()

    def _close(self):
        for callback in self.window.tk.splitlist(self.window.tk.call('after', 'info')):
            self.window.tk.call('after', 'cancel', callback)
        self.window.destroy()

    def open_options(self):
        dialog = app.BatchTranslateDialog(self.window, total=0, untranslated=0)
        self.window._batch_dialog = dialog
        dialog.withdraw()
        self.window.update_idletasks()
        return dialog

    def scan(self, rows):
        result = ScanResult('Synthetic map', self.folder, entries=rows)
        self.window._scan_complete(result)
        return result

    def test_main_entry_opens_without_map_and_remains_available(self):
        window = self.window
        self.assertFalse(hasattr(window, 'deepl_config_btn'))
        window._update_buttons()
        self.assertEqual(window.batch_btn.cget('state'), 'normal')
        observed = []

        def inspect(dialog):
            observed.append(dialog)
            self.assertIsNone(window.scan_result)
            self.assertEqual(dialog._translate_btn.cget('state'), 'disabled')
            self.assertIsNone(window.grab_current(), 'Scanning/import must remain accessible')
            dialog._engine_var.set('DeepL')
            dialog._on_engine_change()
            self.assertTrue(dialog._credentials_row.winfo_manager())
            dialog.destroy()

        with patch.object(window, 'wait_window', side_effect=inspect), \
             patch.object(app, 'scan_map') as scanner, patch.object(app, 'batch_translate') as translate:
            window.batch_btn.invoke()
        self.assertEqual(len(observed), 1)
        self.assertIsNone(window._batch_dialog)
        scanner.assert_not_called()
        translate.assert_not_called()

    def test_deepl_configuration_test_and_save_work_from_options_without_scan(self):
        dialog = self.open_options()
        for engine in tr.ENGINES:
            dialog._engine_var.set(engine)
            dialog._on_engine_change()
            self.assertEqual(bool(dialog._credentials_row.winfo_manager()), engine == 'DeepL')
        dialog._engine_var.set('DeepL')
        dialog._on_engine_change()
        self.assertEqual(dialog._credentials_btn.cget('text'), 'DeepL 配置')
        session = Mock(post=Mock(return_value=Response({
            'translations': [dict(text='你好', billed_characters=5)],
        })))

        def inspect(editor):
            self.assertEqual(editor._entries['api_key'].get(), 'fixture-existing:fx')
            self.assertEqual(editor._endpoint.get(), tr.DEEPL_FREE_URL)
            editor._entries['api_key'].delete(0, 'end')
            editor._entries['api_key'].insert(0, 'fixture-modified:fx')
            with patch.object(app.threading, 'Thread') as worker, \
                 patch.object(editor, 'after', side_effect=lambda _delay, fn, *args: fn(*args)):
                editor._test_btn.invoke()
                worker.call_args.kwargs['target']()
            self.assertIn('你好', editor._test_status.cget('text'))
            self.save_engine.assert_not_called()
            editor._save_btn.invoke()

        with patch.object(dialog, 'wait_window', side_effect=inspect), \
             patch.object(tr, '_get_http_session', return_value=session):
            dialog._credentials_btn.invoke()
        session.post.assert_called_once()
        self.assertEqual(session.post.call_args.kwargs['json']['text'], ['Hello'])
        self.save_engine.assert_called_once_with('DeepL', {
            'api_key': 'fixture-modified:fx', 'base_url': tr.DEEPL_FREE_URL,
            'extra_setting': 'preserve',
        })
        self.assertIsNone(self.window.scan_result)
        self.assertTrue(dialog.winfo_exists())

    def test_empty_window_disables_start_and_direct_confirm_cannot_bypass_it(self):
        dialog = self.open_options()
        self.assertEqual(dialog._translate_btn.cget('state'), 'disabled')
        self.assertEqual(dialog._translate_btn.cget('fg_color'), app.SURFACE_ALT)
        self.assertIn('先扫描地图或导入文本', dialog._availability_hint.cget('text'))
        dialog._confirm()
        self.assertIsNone(dialog.result)
        self.assertTrue(dialog.winfo_exists())
        self.save_ui.assert_not_called()
        self.save_engine.assert_not_called()

    def test_scan_completion_updates_same_window_counts_and_scope(self):
        dialog = self.open_options()
        self.scan([entry('Hello'), entry('World', 'Entities[1].CustomName')])
        self.assertIs(self.window._batch_dialog, dialog)
        self.assertEqual(dialog._translate_btn.cget('state'), 'normal')
        self.assertIn('总计 2 条，未翻译 2 条', dialog._counts_label.cget('text'))
        self.window._is_scanning = True
        self.window._refresh_batch_dialog()
        self.assertEqual(dialog._translate_btn.cget('state'), 'disabled')
        self.assertIn('正在扫描', dialog._availability_hint.cget('text'))
        self.assertEqual(self.window.batch_btn.cget('state'), 'normal')
        self.scan([])
        self.assertEqual(dialog._translate_btn.cget('state'), 'disabled')

    def test_scan_and_filter_updates_during_real_window_wait(self):
        observations = []

        def update_while_open():
            dialog = self.window._batch_dialog
            try:
                observations.append(dialog._translate_btn.cget('state'))
                self.scan([entry('Hello')])
                observations.append(dialog._translate_btn.cget('state'))
                dialog._var.set('filtered')
                self.window.search_entry.insert(0, 'no match')
                self.window._apply_filters()
                observations.append(dialog._translate_btn.cget('state'))
            finally:
                dialog.destroy()

        self.window.after(20, update_while_open)
        self.window.batch_btn.invoke()
        self.assertEqual(observations, ['disabled', 'normal', 'disabled'])
        self.assertIsNone(self.window._batch_dialog)

    def test_engine_configuration_controls_fit_inside_visible_window(self):
        dialog = self.open_options()
        self.window.deiconify()
        dialog.deiconify()
        for engine, control in (('DeepL', dialog._credentials_btn),
                                ('OpenAI 兼容', dialog._manage_btn)):
            dialog._engine_var.set(engine)
            dialog._on_engine_change()
            self.window.update()
            left = control.winfo_rootx() - dialog.winfo_rootx()
            self.assertGreaterEqual(left, 0)
            self.assertLessEqual(left + control.winfo_width(), dialog.winfo_width())
            bottom = dialog._translate_btn.winfo_rooty() - dialog.winfo_rooty()
            self.assertLessEqual(bottom + dialog._translate_btn.winfo_height(), dialog.winfo_height())
        button = self.window.batch_btn
        scale = app.ctk.ScalingTracker.get_widget_scaling(button)
        self.assertGreaterEqual(button.winfo_height(), round(button.cget('height') * scale) - 1)
        bottom = button.winfo_rooty() - self.window.winfo_rooty() + button.winfo_height()
        self.assertLessEqual(bottom, self.window.winfo_height())

    def test_running_and_cancelling_tasks_keep_main_entry_available(self):
        self.scan([entry('Hello')])
        window = self.window
        window._is_batch_translating = True
        window._update_buttons()

        def inspect(dialog):
            self.assertEqual(window.batch_btn.cget('state'), 'normal')
            self.assertEqual(window.batch_btn.cget('text'), '翻译选项')
            self.assertEqual(dialog._translate_btn.cget('state'), 'disabled')
            self.assertEqual(dialog._credentials_btn.cget('state'), 'disabled')
            self.assertEqual(dialog._manage_btn.cget('state'), 'disabled')
            self.assertEqual(dialog._cancel_btn.cget('state'), 'normal')
            window.batch_btn.invoke()  # Reopens options without cancelling the task.
            self.assertFalse(window._cancel_event.is_set())
            dialog._cancel_btn.invoke()
            self.assertTrue(window._cancel_event.is_set())
            self.assertTrue(window._is_batch_translating)
            self.assertEqual(dialog._cancel_btn.cget('state'), 'disabled')
            self.assertEqual(window.batch_btn.cget('state'), 'normal')
            window._is_batch_translating = False
            window._update_buttons()
            self.assertFalse(dialog._cancel_btn.winfo_manager())
            self.assertEqual(dialog._translate_btn.cget('state'), 'normal')
            dialog.destroy()

        with patch.object(window, 'wait_window', side_effect=inspect):
            window.batch_btn.invoke()

    def test_filtered_scope_updates_without_reopening_and_distinguishes_problem_scope(self):
        dialog = self.open_options()
        self.scan([entry('Hello')])
        dialog._var.set('filtered')
        self.window.search_entry.insert(0, 'no such result')
        self.window._apply_filters()
        self.assertEqual(dialog._translate_btn.cget('state'), 'disabled')
        self.assertIn('当前筛选范围内没有待翻译文本', dialog._availability_hint.cget('text'))
        self.window.search_entry.delete(0, 'end')
        self.window._apply_filters()
        self.assertEqual(dialog._translate_btn.cget('state'), 'normal')
        dialog._var.set('problems')
        self.assertEqual(dialog._translate_btn.cget('state'), 'disabled')
        self.assertIn('没有可重译', dialog._availability_hint.cget('text'))
        self.window._entries[0].failure_kind = 'network'
        self.window._apply_filters()
        self.assertEqual(dialog._translate_btn.cget('state'), 'normal')

    def test_json_and_csv_import_automatically_update_pending_and_problem_scopes(self):
        dialog = self.open_options()
        for extension, export in (('json', export_json), ('csv', export_csv)):
            with self.subTest(extension=extension):
                row = entry('Hello friend')
                result = self.scan([row])
                dialog._var.set('problems')
                self.assertEqual(dialog._translate_btn.cget('state'), 'disabled')
                imported = entry('Hello friend')
                imported.translation = 'Hello friend'  # An import with a real QA issue.
                path = Path(self.folder) / f'translations.{extension}'
                export(ScanResult('Synthetic map', self.folder, entries=[imported]), path)
                with patch.object(app.filedialog, 'askopenfilename', return_value=str(path)), \
                     patch.object(app.messagebox, 'showinfo'), patch.object(app, 'save_reviews'):
                    self.window._import_translations()
                self.assertEqual(result.translated_count, 1)
                self.assertEqual(dialog._translate_btn.cget('state'), 'normal')
                dialog._var.set('untranslated')
                self.assertEqual(dialog._translate_btn.cget('state'), 'disabled')
                self.assertIn('没有待翻译文本', dialog._availability_hint.cget('text'))
                dialog._var.set('all')
                self.assertEqual(dialog._translate_btn.cget('state'), 'normal')

    def test_locked_and_blank_rows_cannot_enable_execution(self):
        dialog = self.open_options()
        row = entry('Locked')
        row.translation, row.translation_state = '人工译文', 'locked'
        self.scan([row, entry('  ', 'Entities[1].CustomName')])
        dialog._var.set('all')
        self.assertEqual(dialog._translate_btn.cget('state'), 'disabled')
        self.assertIn('锁定译文', dialog._availability_hint.cget('text'))
        row.translation_state = 'confirmed'
        self.window._update_buttons()
        self.assertEqual(dialog._translate_btn.cget('state'), 'normal')

    def test_repeated_entry_reuses_window_and_closing_does_not_change_credentials(self):
        dialog = self.open_options()
        with patch.object(app, 'BatchTranslateDialog') as constructor:
            self.window.batch_btn.invoke()
        constructor.assert_not_called()
        dialog._engine_var.set('DeepL')
        dialog._on_engine_change()
        dialog.destroy()
        self.window._update_buttons()
        self.save_engine.assert_not_called()
        self.save_ui.assert_not_called()
