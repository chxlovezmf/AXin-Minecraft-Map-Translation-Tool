"""Exercise pagination, appearance and geometry without opening a real map."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import tkinter as tk
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image

import app
import ui_layout
from models import TextEntry
from workbench_assets import map_thumbnail


def synthetic_entries(count):
    return [
        TextEntry(str(i), f"region/r.{i % 20}.0.mca", 0, 0, i, 64, 2,
                  f"TileEntities[{i}].Text1", "sign" if i % 2 else "command",
                  f"Common dialogue {i:05d} from the stone path", "")
        for i in range(count)
    ]


class DesktopLayoutTests(TestCase):
    def setUp(self):
        prefs = patch.object(app, "get_ui_settings", return_value={})
        save = patch.object(app, "set_ui_settings")
        self.save_prefs = save.start()
        self.addCleanup(save.stop)
        prefs.start()
        self.addCleanup(prefs.stop)
        try:
            self.window = app.TranslationTool()
        except tk.TclError as exc:
            self.skipTest(f"Tk desktop is unavailable: {exc}")
        self.addCleanup(self._destroy_window)
        self.window.update()

    def _destroy_window(self):
        for callback in self.window.tk.splitlist(self.window.tk.call("after", "info")):
            self.window.tk.call("after", "cancel", callback)
        self.window.destroy()

    def _load(self, count):
        view = self.window
        view._entries = synthetic_entries(count)
        view._entry_numbers = {id(entry): number for number, entry in enumerate(view._entries, 1)}
        view.scan_result = SimpleNamespace(
            total_count=count, translated_count=0, map_name="Synthetic map", skipped_chunks=[],
        )
        view._apply_filters()
        view.update()
        return view

    def test_map_card_tracks_thumbnail_and_read_only_fallback(self):
        view = self.window
        with TemporaryDirectory() as folder:
            root = Path(folder)
            first, second = root / "With cover", root / "Without cover"
            first.mkdir()
            second.mkdir()
            icon = first / "icon.png"
            Image.new("RGB", (120, 60), "red").save(icon)
            original = icon.read_bytes()
            self.assertEqual(map_thumbnail(first).getbbox(), (0, 18, 216, 126))
            view.dir_var.set(str(first))
            self.assertEqual(view.map_title.cget("text"), first.name)
            self.assertEqual(view.map_icon.cget("image").cget("size"), (102, 68))
            view.dir_var.set(str(second))
            self.assertEqual(view.map_title.cget("text"), second.name)
            self.assertEqual(view.map_icon.cget("image").cget("size"), (36, 36))
            (second / "icon.png").write_bytes(b"not a PNG")
            self.assertIsNone(map_thumbnail(second))
            view.dir_var.set(str(first))
            view.dir_var.set(str(second))
            self.assertEqual(view.map_icon.cget("image").cget("size"), (36, 36))
            self.assertEqual(icon.read_bytes(), original)

    def test_workbench_options_use_existing_dialog_without_entries(self):
        view = self.window
        view._choose_workbench_engine("DeepL")
        mode, label = next(iter(app.MODES.items()))
        view._quick_mode._buttons_dict[label].invoke()
        self.assertEqual(view._translation_ui_settings()["translation_mode"], mode)
        self.assertEqual(view.batch_btn.cget("state"), "normal")
        self.assertEqual(view.quick_start_btn.cget("state"), "disabled")
        dialog = app.BatchTranslateDialog(view, 0, 0)
        try:
            self.assertEqual(dialog._engine_var.get(), "DeepL")
            self.assertEqual(dialog._mode.get(), label)
        finally:
            dialog.destroy()

    def test_page_keeps_selected_entry_and_unsaved_text(self):
        view = self._load(15000)
        self.assertEqual(len(view.tree.get_children()), 250)
        view.tree.selection_set("249")
        view.update()
        selected = view._entries[249]
        self.assertIs(view._selected_entry, selected)
        view._show_inspector("人工校对")
        view.trans_text.insert("1.0", "unsaved")
        view._show_inspector("翻译设置")
        view._show_inspector("人工校对")
        self.assertEqual(view.trans_text.get("1.0", "end-1c"), "unsaved")
        view.next_btn.invoke()
        view.update()
        self.assertEqual(view.tree.get_children()[0], "250")
        self.assertEqual(view.tree.selection(), ())
        self.assertIs(view._selected_entry, selected)
        view.prev_btn.invoke()
        view.update()
        self.assertEqual(view.tree.selection(), ("249",))
        self.assertEqual(view.trans_text.get("1.0", "end-1c"), "unsaved")
        view.next_btn.invoke()
        view.tree.selection_set("250")
        view.update()
        self.assertIs(view._selected_entry, view._entries[250])

    def test_search_and_batch_scope_use_all_filtered_rows(self):
        view = self._load(30000)
        view.next_btn.invoke()
        view.type_filter.set(app.TYPE_NAMES["sign"])
        view.search_entry.insert(0, "Common")
        view._apply_filters()
        self.assertEqual((view._page_index, len(view._filtered_entries)), (0, 15000))
        self.assertEqual(len(view.tree.get_children()), 250)
        view.next_btn.invoke()
        dialog = SimpleNamespace(result={"scope": "filtered", "engine": "DeepL"})
        with patch.object(app, "BatchTranslateDialog", return_value=dialog), \
             patch.object(app, "is_engine_configured", return_value=True), \
             patch.object(view, "wait_window"), patch.object(app.messagebox, "askyesno", return_value=True), \
             patch.object(app.threading, "Thread") as thread:
            view._start_batch_translate()
        targets = thread.call_args.kwargs["args"][0]
        self.assertEqual(targets, view._entries[1::2])
        view._is_batch_translating = False
        view.progress_bar.stop()
        view.search_entry.delete(0, "end")
        view.search_entry.insert(0, "no such result")
        view._apply_filters()
        self.assertEqual(view.tree.get_children(), ())
        self.assertEqual(view.prev_btn.cget("state"), "disabled")
        self.assertEqual(view.next_btn.cget("state"), "disabled")

    def test_live_theme_updates_ttk_styles_and_existing_combobox_popup(self):
        view = self.window
        self.assertEqual(app.ctk.get_appearance_mode(), "Light")
        with patch.object(app, "list_pending_tasks", return_value=[]):
            view._start_apply()
            dialog = view._writeback_dialog
            view.update()
        pop = view.tk.call("ttk::combobox::PopdownWindow", str(dialog.task_picker))
        popup_list = f"{pop}.f.l"
        view._change_appearance("深色")
        style = app.ttk.Style(view)
        self.assertEqual(view.split.cget("background"), app.APP_BG[1])
        self.assertEqual(style.lookup("App.Treeview", "background"), app.SURFACE[1])
        self.assertEqual(style.lookup("App.Treeview", "background", ["selected"]), app.ROW_SEL[1])
        self.assertEqual(style.lookup("App.Treeview.Heading", "background"), app.SURFACE_ALT[1])
        self.assertEqual(style.lookup("App.Treeview", "bordercolor"), app.BORDER[1])
        self.assertEqual(style.lookup("App.TCombobox", "fieldbackground", ["readonly"]), app.SURFACE_ALT[1])
        self.assertEqual(view.tk.call(popup_list, "cget", "-background"), app.SURFACE_ALT[1])
        self.assertEqual(str(view.tree.tag_configure("translated", "foreground")), app.ROW_TRANSLATED[1])
        self.save_prefs.assert_called_with({"appearance_mode": "dark"})
        view._change_appearance("浅色")
        self.assertEqual(style.lookup("App.Treeview", "background"), app.SURFACE[0])
        view._change_appearance("跟随系统")
        self.save_prefs.assert_called_with({"appearance_mode": "system"})

    def test_split_minimum_and_editor_toggle(self):
        view = self.window
        scale = app.ctk.ScalingTracker.get_widget_scaling(view)
        self.assertGreaterEqual(view.right_frame.winfo_width(), round(app.EDITOR_MIN * scale))
        view.split.sash_place(0, view.split.winfo_width(), 0)
        view.update()
        self.assertGreaterEqual(view.right_frame.winfo_width(), round(app.EDITOR_MIN * scale))
        view.editor_toggle.invoke()
        view.update()
        self.assertFalse(view._editor_visible())
        view.editor_toggle.invoke()
        view.update()
        self.assertTrue(view._editor_visible())
        view.minsize(1, 1)
        view.geometry("700x550")
        view.update()
        self.assertFalse(view._editor_visible())
        view.editor_toggle.invoke()
        view.update()
        self.assertEqual(tuple(map(str, view.split.panes())), (str(view.right_frame),))
        view.editor_toggle.invoke()
        view.update()
        self.assertEqual(tuple(map(str, view.split.panes())), (str(view.left_frame),))

    def test_geometry_clamps_logical_size_and_position_to_work_area(self):
        # Physical 125% work area with the app parent near the right edge.
        fake = Mock()
        fake._get_window_scaling.return_value = 1.25
        parent = Mock()
        parent.winfo_rootx.return_value = 1150
        parent.winfo_rooty.return_value = 500
        parent.winfo_width.return_value = 420
        parent.winfo_height.return_value = 300
        with patch.object(ui_layout, "_work_area", return_value=(0, 0, 1600, 820, 18, 47)):
            ui_layout.fit_window(fake, 1240, 780, parent=parent, minimum=(760, 640))
        fake.minsize.assert_called_once_with(760, 605)
        fake.geometry.assert_called_once_with("1240x605+24+9")

    def test_problem_filters_can_retranslate_existing_draft_and_column_widths_save(self):
        view = self._load(500)
        view._entries[0].translation = "Hello"
        view._entries[0].quality_issues = ["残留英文：Hello"]
        view._entries[1].failure_kind = "format"
        view.trans_filter.set("翻译失败")
        view._apply_filters()
        self.assertEqual(view._filtered_entries, [view._entries[1]])
        view.trans_filter.set("英文残留")
        view._apply_filters()
        self.assertEqual(view._filtered_entries, [view._entries[0]])
        dialog = SimpleNamespace(result={"scope": "problems", "engine": "DeepL"})
        with patch.object(app, "BatchTranslateDialog", return_value=dialog), \
             patch.object(app, "is_engine_configured", return_value=True), \
             patch.object(view, "wait_window"), patch.object(app.messagebox, "askyesno", return_value=True), \
             patch.object(app.threading, "Thread") as thread:
            view._start_batch_translate()
        self.assertEqual(thread.call_args.kwargs["args"][0], [view._entries[0]])
        view._is_batch_translating = False
        view.progress_bar.stop()
        view.tree.column("file", width=230)
        view._save_column_widths()
        self.assertEqual(self.save_prefs.call_args.args[0]["table_widths"]["file"], 230)
