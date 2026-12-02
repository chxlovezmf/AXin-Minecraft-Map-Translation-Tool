"""Synthetic checks for persisted reviews, related context and dynamic terms."""

from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import app
import prompting
import qa
import translator
import translation_reviews as reviews
from models import ScanResult, TextEntry
from translation_context import build_contexts
from translation_project import Project
from writer import apply_translations_from_dict, export_csv, export_json, import_csv, import_json


def entry(text, path="Entities[0].CustomName", *, slot=0, kind="entity_name"):
    return TextEntry("fixture", "region/r.0.0.mca", slot, 0, 0, 0, 0, path, kind, text, text)


class ReviewWorkflowTests(TestCase):
    def setUp(self):
        temporary = Path(__file__).resolve().parents[1] / ".codex-tmp"
        temporary.mkdir(exist_ok=True)
        fixture = tempfile.TemporaryDirectory(prefix="review-test-", dir=temporary)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.source = self.root / "source"
        self.source.mkdir()
        database = patch.object(reviews, "_database", return_value=self.root / "reviews.sqlite3")
        database.start()
        self.addCleanup(database.stop)

    def test_restore_four_states_only_at_original_identity_and_separate_maps(self):
        states = ("draft", "edited", "confirmed", "locked")
        entries = [entry(state, f"Entities[{index}].CustomName") for index, state in enumerate(states)]
        reviews.save_reviews(self.source, [(e, "译文", state, None) for e, state in zip(entries, states)])
        fresh = [entry(state, f"Entities[{index}].CustomName") for index, state in enumerate(states)]
        fresh.append(entry("changed", "Entities[3].CustomName"))
        reviews.restore_reviews(ScanResult("source", str(self.source), entries=fresh))
        self.assertEqual([e.translation_state for e in fresh[:4]], list(states))
        self.assertEqual([e.translation for e in fresh], ["译文"] * 4 + [""])
        other = entry("locked", "Entities[3].CustomName")
        reviews.restore_reviews(ScanResult("other", str(self.root / "other"), entries=[other]))
        self.assertEqual(other.translation, "")
        self.assertEqual(list(self.source.iterdir()), [])

    def test_persistence_rejects_stale_overwrite_and_explicit_unlock_allows_edit(self):
        row = entry("Old")
        reviews.save_reviews(self.source, [(row, "锁定原稿", "locked", None)])
        other = entry("Other", "Entities[1].CustomName")
        with self.assertRaisesRegex(ValueError, "锁定"):
            reviews.save_reviews(self.source, [(other, "不应保存", "edited", None),
                                               (row, "机器改写", "draft", None)])
        reviews.restore_reviews(ScanResult("source", str(self.source), entries=[row, other]))
        self.assertEqual((row.translation, other.translation), ("锁定原稿", ""))
        reviews.save_reviews(self.source, [(row, "锁定原稿", "confirmed", None)], allow_unlock=True)
        reviews.save_reviews(self.source, [(row, "更新", "edited", None)])
        reviews.restore_reviews(ScanResult("source", str(self.source), entries=[row]))
        self.assertEqual((row.translation, row.translation_state), ("更新", "edited"))

    def test_json_csv_round_trip_and_legacy_default_cannot_overwrite_lock(self):
        original = entry("Original")
        original.translation, original.translation_state = "人工译文", "locked"
        for kind, export, load in (("json", export_json, import_json), ("csv", export_csv, import_csv)):
            with self.subTest(kind=kind):
                path = self.root / f"export.{kind}"
                export(ScanResult("source", str(self.source), entries=[original]), path)
                fresh = entry("Original")
                result = ScanResult("source", str(self.source), entries=[fresh])
                self.assertEqual(apply_translations_from_dict(load(path), result), 1)
                self.assertEqual((fresh.translation, fresh.translation_state), ("人工译文", "locked"))
                legacy = [{"original_text": "Original", "translation": "旧译文"}]
                self.assertEqual(apply_translations_from_dict(legacy, result), 0)
                fresh.translation_state = "confirmed"
                self.assertEqual(apply_translations_from_dict(legacy, result), 1)
                self.assertEqual(fresh.translation_state, "draft")

    def test_all_batch_scope_never_submits_locked_row(self):
        locked, editable = entry("Locked"), entry("Editable", "Entities[1].CustomName")
        locked.translation, locked.translation_state = "人工译文", "locked"
        view = SimpleNamespace(
            _is_batch_translating=False, _is_scanning=False,
            scan_result=SimpleNamespace(total_count=2, translated_count=1),
            _entries=[locked, editable], wait_window=Mock(), _cancel_event=threading.Event(),
            batch_btn=Mock(), scan_btn=Mock(), apply_btn=Mock(), import_btn=Mock(),
            progress_bar=Mock(), status_label=Mock(), _set_workspace_badge=Mock(),
            _pull_trans_progress=Mock(), _batch_worker=Mock(),
        )
        dialog = SimpleNamespace(result={"scope": "all", "engine": "DeepL"})
        with patch.object(app, "BatchTranslateDialog", return_value=dialog), \
             patch.object(app, "is_engine_configured", return_value=True), \
             patch.object(app.messagebox, "askyesno", return_value=True) as confirm, \
             patch.object(app.threading, "Thread") as thread:
            app.TranslationTool._start_batch_translate(view)
        self.assertEqual(thread.call_args.kwargs["args"][0], [editable])
        self.assertIn("跳过 1 条锁定译文", confirm.call_args.args[1])
        self.assertEqual(locked.translation, "人工译文")

    def test_cancel_during_cache_lookup_stops_preparing_large_batch(self):
        cancel = threading.Event()

        def read_cache(_key):
            cancel.set()
            return "已缓存"

        with patch.object(translator, "_translation_cache", {}), \
             patch.object(translator, "get_engine_config", return_value={}), \
             patch.object(translator, "_disk_cache", side_effect=read_cache) as cache, \
             patch.object(translator, "_openai_translate_batch") as api:
            results = translator.batch_translate([str(i) for i in range(1000)], cancel_event=cancel)
        self.assertEqual(cache.call_count, 1)
        api.assert_not_called()
        self.assertEqual(results[0], "已缓存")
        self.assertEqual(results[1:], [None] * 999)


class RelatedContextTests(TestCase):
    def test_context_uses_only_same_book_page_or_same_object(self):
        book = "Entities[1].Inventory[2].components.minecraft:written_book_content"
        page = entry("Center", f"{book}.pages[1].raw", kind="book")
        previous = entry("Before", f"{book}.pages[0].raw", kind="book")
        another = entry("Other book", f"{book.replace('[2]', '[8]')}.pages[2].raw", kind="book")
        distant = entry("Page five", f"{book}.pages[4].raw", kind="book")
        name = entry("Guide", "TileEntities[2].CustomName")
        command = entry("Guide: Hello", "TileEntities[2].Command", kind="command")
        adjacent = entry("Another quest", "TileEntities[3].Command", kind="command")
        other_chunk = entry("Another chunk", name.field_path, slot=1)
        entries = [page, another, command, adjacent, distant, other_chunk, previous, name]
        self.assertEqual(build_contexts(entries, [page, command, adjacent, other_chunk]),
                         [{"neighbors": ["Before"]}, {"speaker": "Guide", "neighbors": ["Guide"]},
                          {}, {}])


class DynamicGlossaryTests(TestCase):
    def test_matches_terms_past_old_cutoff_and_explicit_aliases(self):
        project = Project(glossary=[
            *[{"source": f"Unrelated {i}", "target": "跳过"} for i in range(180)],
            {"source": "Golden Dawn", "aliases": ["Dawn Guard"], "target": "黄金黎明",
             "locked": True, "note": "阵营名称"},
            {"source": "Guard", "target": "卫兵"},
        ])
        prompt = prompting.system_prompt(project, texts=["Follow DAWN GUARD."])
        self.assertIn("Golden Dawn / Dawn Guard = 黄金黎明（锁定）", prompt)
        self.assertIn("阵营名称", prompt)
        self.assertNotIn("Unrelated", prompt)
        self.assertNotIn("Golden Dawn", prompting.system_prompt(project, texts=["Dawn Guardian"]))
        self.assertIn("术语未按表", qa.check("Follow Dawn Guard", "跟上队伍", "command", project)[0])
        self.assertEqual(qa.check("Follow Dawn Guard", "跟上黄金黎明", "command", project), [])

    def test_locked_term_is_kept_under_prompt_budget_pressure(self):
        project = Project(glossary=[
            *[{"source": f"Title {i}", "target": "很长" * 50, "note": "注释" * 100} for i in range(60)],
            {"source": "Critical", "target": "固定译名", "locked": True},
        ])
        text = " ".join(f"Title {i}" for i in range(60)) + " Critical"
        lines = prompting._glossary_lines([text], prompting.GlossaryMatcher(project))
        self.assertIn("Critical = 固定译名（锁定）", lines[0])
        self.assertLessEqual(sum(len(line) + 1 for line in lines), 1800)
