"""Confirmation and protection checks using synthetic managed data only."""
from contextlib import ExitStack
from pathlib import Path
import os
import tempfile
import tkinter as tk
from unittest import TestCase
from unittest.mock import patch

import app
import local_data as store


class DataManagerUITests(TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory(
            prefix='data-manager-', dir=Path(__file__).resolve().parents[1] / '.codex-tmp'))
        self.folder = Path(folder)
        stack.enter_context(patch.dict(os.environ, {store.DATA_ENV: str(self.folder / 'data')}))
        stack.enter_context(patch.object(store, 'PROJECT_ROOT', self.folder / 'project'))
        stack.enter_context(patch.object(app, 'get_ui_settings', return_value={}))
        stack.enter_context(patch.object(app, 'set_ui_settings'))
        try:
            self.window = app.TranslationTool()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        self.addCleanup(self.close)
        self.window.withdraw()

    def close(self):
        for callback in self.window.tk.splitlist(self.window.tk.call('after', 'info')):
            self.window.tk.call('after', 'cancel', callback)
        self.window.destroy()

    def test_entry_is_available_without_map_and_protected_rows_cannot_be_deleted(self):
        self.window.data_btn.invoke()
        dialog = self.window._data_dialog
        self.assertIsNone(self.window.scan_result)
        self.assertTrue(dialog.winfo_exists())
        protected = next(key for key, value in dialog._rows.items() if value['name'] == '配置')
        dialog.tree.selection_set(protected)
        dialog._selection()
        self.assertEqual(dialog.cache_button.cget('state'), 'disabled')
        with patch('data_manager.messagebox.askyesno') as confirmation:
            dialog._clear_selected()
        confirmation.assert_not_called()

    def test_cache_cleanup_requires_confirmation_and_is_blocked_during_translation(self):
        scope = store.prepare_cache_scope(self.folder / 'Map').parent
        cache = scope / 'cache.sqlite3'
        cache.write_bytes(b'synthetic')
        self.window.data_btn.invoke()
        dialog = self.window._data_dialog
        key = next(key for key, value in dialog._rows.items() if value['kind'] == 'cache')
        dialog.tree.selection_set(key)
        with patch('data_manager.messagebox.askyesno', return_value=False) as confirm:
            dialog._clear_selected()
        confirm.assert_called_once()
        self.assertTrue(cache.exists())
        self.window._is_batch_translating = True
        with patch('data_manager.messagebox.showinfo'), patch('data_manager.messagebox.askyesno') as confirm:
            dialog._clear_selected()
        confirm.assert_not_called()
        self.assertTrue(cache.exists())
        self.window._is_batch_translating = False
