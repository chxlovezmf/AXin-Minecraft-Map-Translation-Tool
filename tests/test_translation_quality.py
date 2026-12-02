"""Tests for the project-aware translation pipeline (offline)."""

import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import qa
import prompting
import translator as tr
import nbtlib
import nbt_walker as nb
from apply_translation import _find_and_replace_in_nbt
from translation_project import (
    Project, extract_candidates, merge_candidates, project_json,
    load_project, save_project,
)


def _entry(text, text_type="command"):
    return SimpleNamespace(original_text=text, text_type=text_type,
                           source_file="region/r.0.0.mca",
                           display_location="[1, 64, 2]")


class ProjectTests(unittest.TestCase):
    def test_candidates_include_speakers_and_names(self):
        entries = [
            _entry("Prently: As Louisiana was about to check on Princess Yoomi, she finds her...."),
            _entry("Prently: What? What's happening?!?!"),
            _entry("Queen Sunset: Thank the Sun Gods! I shall name you Princess Yoomi"),
            _entry("Golden Dawn: The Lost Princess", "text_display"),
            _entry("Golden Dawn", "sign"),
        ]
        candidates = extract_candidates(entries)
        names = {item["source"].lower() for item in candidates}
        self.assertIn("prently", names)
        self.assertIn("queen sunset", names)
        self.assertIn("golden dawn", names)

    def test_roundtrip_and_digest_changes(self):
        project = Project(map_name="test", style="童话", synopsis="摘要",
                          glossary=[{"source": "Yoomi", "target": "悠米", "locked": True}],
                          characters=[{"source": "Prently", "target": "普伦蒂", "voice": "冷静"}])
        restored = Project.from_dict(json.loads(project_json(project)))
        self.assertEqual(restored.map_name, "test")
        self.assertEqual(restored.glossary[0]["target"], "悠米")
        before = project.digest()
        project.glossary[0]["target"] = "晨曦"
        self.assertNotEqual(before, project.digest())

    def test_merge_candidates_does_not_overwrite(self):
        project = Project(glossary=[{"source": "Yoomi", "target": "悠米", "locked": True}])
        added = merge_candidates(project, [
            {"source": "Yoomi", "kind": "name"},
            {"source": "Louisiana", "kind": "name"},
        ])
        self.assertEqual(added, 1)
        self.assertEqual(len(project.glossary), 2)
        self.assertEqual(project.glossary[0]["target"], "悠米")

    def test_save_and_load_project(self):
        directory = os.path.join(tempfile.gettempdir(), f"mcproj-{uuid.uuid4().hex}")
        try:
            os.makedirs(directory)
        except OSError:
            self.skipTest("temporary directory is not writable here")
        try:
            project = Project(map_name="world", glossary=[{"source": "A", "target": "甲"}])
            save_project(directory, project)
            loaded = load_project(directory)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.glossary[0]["target"], "甲")
        finally:
            import shutil
            shutil.rmtree(directory, ignore_errors=True)

    def test_legacy_project_is_loaded_and_preserved_after_new_save(self):
        with tempfile.TemporaryDirectory() as directory:
            old = Path(directory) / 'translation_project.json'
            old.write_text(project_json(Project(style='旧风格')), encoding='utf-8')
            project = load_project(directory)
            self.assertEqual(project.style, '旧风格')
            project.style = '新风格'
            new = Path(save_project(directory, project))
            self.assertEqual(new.name, Path(directory).name + '_翻译项目.json')
            self.assertEqual(load_project(directory).style, '新风格')
            self.assertEqual(json.loads(old.read_text(encoding='utf-8'))['style'], '旧风格')

    def test_named_project_survives_map_folder_rename(self):
        with tempfile.TemporaryDirectory() as directory:
            old_map = Path(directory) / '旧地图'
            old_map.mkdir()
            save_project(str(old_map), Project(style='新设置'))
            (old_map / 'translation_project.json').write_text(
                project_json(Project(style='旧设置')), encoding='utf-8')
            new_map = Path(directory) / '新地图'
            old_map.rename(new_map)
            self.assertEqual(load_project(str(new_map)).style, '新设置')

    def test_invalid_or_ambiguous_project_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / '别的地图_翻译项目.json'
            first.write_text('{invalid', encoding='utf-8')
            with self.assertRaises(ValueError):
                load_project(directory)
            self.assertEqual(first.read_text(encoding='utf-8'), '{invalid')
            (Path(directory) / '另一地图_翻译项目.json').write_text('{}', encoding='utf-8')
            with self.assertRaises(ValueError):
                load_project(directory)


class PromptTests(unittest.TestCase):
    def setUp(self):
        self.project = Project(
            map_name="world",
            style="童话叙事，中文全角标点",
            synopsis="公主出走，记者调查。",
            characters=[{"source": "Prently", "target": "普伦蒂", "voice": "冷静"}],
            glossary=[{"source": "Golden Dawn", "target": "黄金黎明", "locked": True},
                      {"source": "Yoomi", "target": "悠米", "locked": True}],
        )

    def test_system_prompt_contains_glossary_and_voice(self):
        system = prompting.system_prompt(self.project, texts=["Prently: Golden Dawn greeted Yoomi."])
        self.assertIn("Golden Dawn = 黄金黎明", system)
        self.assertIn("Yoomi = 悠米", system)
        self.assertIn("普伦蒂", system)
        self.assertIn("童话叙事", system)

    def test_batch_prompt_carries_constraints_and_context(self):
        prompt = prompting.batch_user_prompt(
            ["LINE ONE\nLINE TWO"], ["sign"],
            [{"speaker": "", "scene": "r.0.0.mca [1, 64, 2]", "neighbors": ["before"]}],
            self.project,
        )
        payload = json.loads(prompt.split("待译条目：\n", 1)[1])
        self.assertEqual(payload[0]["constraints"]["lines"], 2)
        self.assertEqual(payload[0]["constraints"]["max_chars_per_line"],
                         self.project.constraints["sign_max_chars"])
        self.assertEqual(payload[0]["context"], ["before"])

    def test_project_prompt_is_used_for_openai_batch(self):
        captured = {}

        def fake_chat(messages, config=None):
            captured["system"] = messages[0]["content"]
            captured["user"] = messages[-1]["content"]
            return json.dumps([{"id": 1, "translation": "悠米"}], ensure_ascii=False)

        with patch.object(tr, "_openai_chat_completion", side_effect=fake_chat):
            result = tr._openai_translate_batch(
                ["Yoomi"], text_types=["command"], project=self.project,
                contexts=[{"speaker": "Prently", "scene": "x", "neighbors": []}],
            )
        self.assertEqual(result, ["悠米"])
        self.assertIn("Yoomi = 悠米", captured["system"])
        self.assertIn('"id": 1', captured["user"])


class QaTests(unittest.TestCase):
    def setUp(self):
        self.project = Project(glossary=[
            {"source": "Golden Dawn", "target": "黄金黎明", "locked": True},
        ])

    def test_sign_line_count_and_length(self):
        self.assertTrue(qa.check("A\nB", "甲", "sign", self.project))
        issues = qa.check("A\nB", "甲", "sign", self.project)
        self.assertTrue(any("行数" in item for item in issues))
        issues = qa.check("A", "这一行实在是太长了超过十个字", "sign", self.project)
        self.assertTrue(any("超过" in item for item in issues))

    def test_locked_glossary_and_english(self):
        issues = qa.check("Golden Dawn is here", "金色黎明在此", "book", self.project)
        self.assertTrue(any("术语" in item for item in issues))
        issues = qa.check("Hello", "Hello 世界", "book", self.project)
        self.assertTrue(any("英文" in item for item in issues))
        self.assertEqual(qa.check("Golden Dawn", "黄金黎明", "book", self.project), [])

    def test_speaker_prefix(self):
        issues = qa.check("Prently: Hello", "你好", "command", self.project)
        self.assertTrue(any("说话人" in item for item in issues))


class ProjectAwareBatchTests(unittest.TestCase):
    def setUp(self):
        tr._translation_cache.clear()
        disk = patch.object(tr, "_disk_cache", return_value=None)
        disk.start()
        self.addCleanup(disk.stop)
        profile = patch.object(tr, "get_active_openai", return_value={"model": "test"})
        profile.start()
        self.addCleanup(profile.stop)

    def test_review_pass_replaces_draft(self):
        project = Project(glossary=[{"source": "Hello", "target": "你好", "locked": True}])
        calls = []

        def fake_chat(messages, config=None):
            calls.append(messages[0]["content"])
            if "审校" in messages[0]["content"]:
                return json.dumps([{"id": 1, "translation": "你好，世界"}], ensure_ascii=False)
            return json.dumps([{"id": 1, "translation": "初稿"}], ensure_ascii=False)

        with patch.object(tr, "_openai_chat_completion", side_effect=fake_chat), \
             patch.object(tr, "get_active_openai", return_value={"model": "test"}):
            result = tr.batch_translate(
                ["Hello"], engine="OpenAI 兼容", project=project,
                contexts=[{}], review=True, ignore_cache=True,
            )
        self.assertEqual(result, ["你好，世界"])
        self.assertEqual(len(calls), 2)

    def test_initial_and_review_results_are_matched_by_id(self):
        responses = [
            [{"id": 2, "translation": "初稿乙"}, {"id": 1, "translation": "初稿甲"}],
            [{"id": 2, "translation": "审校乙"}, {"id": 1, "translation": "审校甲"}],
        ]
        with patch.object(tr, "_openai_chat_completion", side_effect=map(json.dumps, responses)) as chat:
            result = tr.batch_translate(["First", "Second"], engine="OpenAI 兼容",
                                        project=Project(), review=True)
        review_input = chat.call_args_list[1].args[0][-1]["content"]
        self.assertIn('"original": "First", "draft": "初稿甲"', review_input)
        self.assertEqual(result, ["审校甲", "审校乙"])

    def test_id_set_is_validated_without_guessing(self):
        cases = (
            ([{"id": 1}, {"id": 1}], "重复"),
            ([{"id": 1}], "缺少"),
            ([{"id": 1}, {"id": 3}], "无效"),
            ([{"id": 1}, {"id": 2}, {"id": 3}], "无效"),
            ([{"id": True}, {"id": 2}], "无效"),
            (["甲", "乙"], "无效"),
        )
        for payload, reason in cases:
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(tr._TranslationIDError, reason):
                    tr._parse_translation_list(json.dumps(payload), 2)
        with self.assertRaisesRegex(tr._TranslationIDError, "ID 字段"):
            tr._parse_translation_list('[{"id": 99, "id": 1, "translation": "甲"}]', 1)

    def test_invalid_probe_ids_do_not_discard_later_batches(self):
        responses = [
            [{"id": 1, "translation": "错位"}, {"id": 1, "translation": "错位"}],
            [{"id": 1, "translation": "第三条"}],
            [{"id": 1, "translation": "第四条"}],
        ]
        with patch.object(tr, "BATCH_SIZE", 1), patch.dict(tr.ENGINE_WORKERS, {"OpenAI 兼容": 1}), \
             patch.object(tr, "_openai_chat_completion", side_effect=map(json.dumps, responses)) as chat:
            result = tr.batch_translate(["First", "Second", "Third", "Fourth"], engine="OpenAI 兼容")
        self.assertEqual(result, [None, None, "第三条", "第四条"])
        self.assertEqual(chat.call_count, 3)
        self.assertIn("重复", tr.get_last_translation_error())

    def test_review_format_fallback_is_per_entry(self):
        for invalid in ("__MC_KEEP_0__甲", "甲__MC_KEEP_1__", "", None,
                        "__MC_KEEP_0__甲__MC_KEEP_1____MC_KEEP_1__",
                        "__MC_KEEP_1__甲__MC_KEEP_0__", "__MC_KEEP_0__甲__MC_KEEP_1__ %d"):
            with self.subTest(revision=invalid):
                draft = [{"id": 1, "translation": "__MC_KEEP_0__初稿__MC_KEEP_1__"},
                         {"id": 2, "translation": "初稿乙__MC_KEEP_0__"}]
                review = [{"id": 2, "translation": "审校乙__MC_KEEP_0__"},
                          {"id": 1, "translation": invalid}]
                with patch.object(tr, "_openai_chat_completion",
                                  side_effect=[json.dumps(draft), json.dumps(review)]):
                    result = tr.batch_translate(["§aFirst %s", "Second ${name}"],
                                                engine="OpenAI 兼容", project=Project(),
                                                review=True, ignore_cache=True)
                self.assertEqual(result, ["§a初稿%s", "审校乙${name}"])

    def test_invalid_review_ids_keep_the_full_draft(self):
        draft = [{"id": 1, "translation": "初稿甲"}, {"id": 2, "translation": "初稿乙"}]
        review = [{"id": 1, "translation": "错误甲"}, {"id": 1, "translation": "错误乙"}]
        with patch.object(tr, "_openai_chat_completion", side_effect=[json.dumps(draft), json.dumps(review)]):
            result = tr.batch_translate(["First", "Second"], engine="OpenAI 兼容",
                                        project=Project(), review=True)
        self.assertEqual(result, ["初稿甲", "初稿乙"])

    def test_project_initial_and_review_use_selected_languages_and_separate_caches(self):
        for target, label, translation in (("zh-CN", "简体中文", "译文"),
                                           ("zh-TW", "繁体中文", "譯文"),
                                           ("en", "英语", "Hello")):
            with self.subTest(target=target), patch.object(
                tr, "_openai_chat_completion", return_value=json.dumps([{"id": 1, "translation": translation}])
            ) as chat:
                for _ in range(2):
                    result = tr.batch_translate(["Bonjour"], source="fr", target=target,
                                                engine="OpenAI 兼容", project=Project(), review=True)
                    self.assertEqual(result, [translation])
                self.assertEqual(chat.call_count, 2)
                for call in chat.call_args_list:
                    system, user = call.args[0]
                    self.assertIn("原文语言：法语 (fr)", user["content"])
                    self.assertIn(f"目标语言：{label} ({target})", user["content"])
                    if target == "en":
                        self.assertNotIn("中文使用全角标点", system["content"])


class ItemTextTests(unittest.TestCase):
    def _root(self):
        return nbtlib.Compound({
            "Inventory": nbtlib.List[nbtlib.Compound]([
                nbtlib.Compound({
                    "id": nbtlib.String("minecraft:bow"),
                    "count": nbtlib.Byte(1),
                    "components": nbtlib.Compound({
                        "minecraft:custom_name": nbtlib.String("Yoomi's Bow"),
                    }),
                }),
                nbtlib.Compound({
                    "id": nbtlib.String("minecraft:player_head"),
                    "count": nbtlib.Byte(1),
                    "components": nbtlib.Compound({
                        "minecraft:custom_name": nbtlib.Compound({
                            "text": nbtlib.String("Spice Jar"),
                            "color": nbtlib.String("gold"),
                        }),
                    }),
                }),
                nbtlib.Compound({
                    "id": nbtlib.String("minecraft:written_book"),
                    "count": nbtlib.Byte(1),
                    "components": nbtlib.Compound({
                        "minecraft:written_book_content": nbtlib.Compound({
                            "title": nbtlib.Compound({"raw": nbtlib.String("Selfish")}),
                            "author": nbtlib.String("author"),
                            "pages": nbtlib.List[nbtlib.String]([]),
                        }),
                    }),
                }),
            ]),
        })

    def test_item_names_and_book_titles_are_extracted_and_written(self):
        root = self._root()
        entries = []
        nb._extract_item_text_entries(root["Inventory"], "playerdata/test.dat",
                                      0, 0, entries, path="Inventory")
        self.assertEqual([entry.original_text for entry in entries],
                         ["Yoomi's Bow", "Spice Jar", "Selfish"])
        self.assertEqual([entry.text_type for entry in entries],
                         ["item_name", "item_name", "book_title"])
        self.assertEqual(entries[0].field_path,
                         "Inventory[0].components.minecraft:custom_name")
        self.assertEqual(entries[1].field_path,
                         "Inventory[1].components.minecraft:custom_name.text")
        self.assertEqual(entries[2].field_path,
                         "Inventory[2].components.minecraft:written_book_content.title.raw")

        for entry in entries:
            self.assertTrue(_find_and_replace_in_nbt(root, {
                "field_path": entry.field_path,
                "original_component": entry.original_component,
                "translation": f"译:{entry.original_text}",
            }))
        self.assertEqual(str(root["Inventory"][0]["components"]["minecraft:custom_name"]),
                         "译:Yoomi's Bow")
        self.assertEqual(str(root["Inventory"][1]["components"]["minecraft:custom_name"]["text"]),
                         "译:Spice Jar")
        self.assertEqual(
            str(root["Inventory"][2]["components"]["minecraft:written_book_content"]["title"]["raw"]),
            "译:Selfish")

    def test_scan_playerdata_reads_inventory_items(self):
        directory = os.path.join(tempfile.gettempdir(), f"mcplayer-{uuid.uuid4().hex}")
        try:
            os.makedirs(os.path.join(directory, "source", "playerdata"))
        except OSError:
            self.skipTest("temporary directory is not writable here")
        try:
            buffer = __import__("io").BytesIO()
            nbtlib.File({"Inventory": self._root()["Inventory"]}).write(buffer)
            source = Path(directory) / 'source'
            with open(source / "playerdata" / "abc.dat", "wb") as handle:
                import gzip
                handle.write(gzip.compress(buffer.getvalue()))
            entries = []
            nb._scan_playerdata(str(source), entries)
            self.assertEqual(len(entries), 3)
            self.assertEqual(entries[0].source_file, "playerdata/abc.dat")

            from writeback_executor import execute_task
            from writeback_task import create_task, prepare_task
            entries[0].translation = "译:弓"
            scan = nb.ScanResult(map_path=str(source), map_name='source', entries=entries)
            task = create_task(scan, task_root=Path(directory) / 'tasks')
            copy = Path(directory) / 'copy'
            prepare_task(task, copy, confirmed_closed=True)
            self.assertEqual(execute_task(task)['applied'], 1)
            payload = copy / "playerdata" / "abc.dat"
            import gzip
            with gzip.open(payload, "rb") as handle:
                restored = nbtlib.File.from_fileobj(__import__("io").BytesIO(handle.read()))
            self.assertEqual(
                str(restored["Inventory"][0]["components"]["minecraft:custom_name"]),
                "译:弓")
        finally:
            import shutil
            shutil.rmtree(directory, ignore_errors=True)


class UiSettingsTests(unittest.TestCase):
    def test_ui_settings_roundtrip(self):
        with patch.object(tr, "_ui_settings", {}), patch.object(tr, "_save_config"):
            tr.set_ui_settings({"engine": "OpenAI 兼容", "review": True})
            settings = tr.get_ui_settings()
            self.assertEqual(settings["engine"], "OpenAI 兼容")
            self.assertTrue(settings["review"])


if __name__ == "__main__":
    unittest.main()
