"""Offline regression tests: no credentials, API requests, or map writes."""
import json
import sys
import threading
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import translator as tr
import app
import nbtlib
from apply_translation import _find_and_replace_in_nbt
from text_extractor import (
    extract_plain_text,
    extract_command_text_component,
    rebuild_command_text_component,
)
from nbt_walker import _merge_sign_entries, _process_string_value
from models import ScanResult, TextEntry
from writer import _entry_to_dict, apply_translations_from_dict


class TranslationTests(unittest.TestCase):
    def setUp(self):
        tr._translation_cache.clear()
        tr._set_translation_error("")
        self.config = patch.object(tr, "get_engine_config", return_value={})
        self.config.start()
        self.addCleanup(self.config.stop)
        self.disk_cache = patch.object(tr, '_disk_cache', return_value=None)
        self.disk_cache.start()
        self.addCleanup(self.disk_cache.stop)
        self.block_requests = patch.object(tr.requests.Session, "request",
                                           side_effect=AssertionError("network forbidden in test"))
        self.block_requests.start()
        self.addCleanup(self.block_requests.stop)

    def test_failed_probe_does_not_launch_entire_map(self):
        with patch.object(tr, "translate_text", return_value=None) as translate:
            result = tr.batch_translate([f"text {i}" for i in range(50)])
        self.assertEqual(translate.call_count, 1)
        self.assertEqual(result, [None] * 50)
        self.assertIn("试译", tr.get_last_translation_error())

    def test_cache_is_separate_for_engine_and_language(self):
        with patch.object(tr, "translate_text", return_value="译文") as translate:
            for engine, target in [("Google", "zh-CN"), ("Google", "zh-CN"),
                                   ("Bing", "zh-CN"), ("Google", "ja")]:
                self.assertEqual(tr.batch_translate(["hello"], engine=engine, target=target), ["译文"])
        self.assertEqual(translate.call_count, 3)

    def test_cache_is_separate_for_model(self):
        with patch.object(tr, "get_active_openai", side_effect=[{"model": "a"}, {"model": "b"}]), \
             patch.object(tr, "_openai_translate_batch", return_value=["译文"]) as translate:
            for _ in range(2):
                tr.batch_translate(["hello"], engine="OpenAI 兼容")
        self.assertEqual(translate.call_count, 2)

    def test_context_is_not_deduplicated_across_types(self):
        with patch.object(tr, "translate_text", return_value="译文") as translate:
            tr.batch_translate(["hello", "hello"], text_types=["book", "entity_name"])
        self.assertEqual(translate.call_count, 2)

    def test_duplicate_progress_counts_real_entries(self):
        progress = []
        with patch.object(tr, "translate_text", side_effect=lambda text, *a: "译" + text):
            result = tr.batch_translate(["a", "a", "a", "b", "b"],
                progress_callback=lambda done, total, preview: progress.append(done))
        self.assertEqual(result, ["译a"] * 3 + ["译b"] * 2)
        self.assertEqual(progress, [0, 3, 5])

    def test_failed_results_are_not_cached(self):
        with patch.object(tr, "translate_text", side_effect=[None, "译文"]) as translate:
            self.assertEqual(tr.batch_translate(["hello"]), [None])
            self.assertEqual(tr.batch_translate(["hello"]), ["译文"])
        self.assertEqual(translate.call_count, 2)

    def test_two_failed_batches_stop_more_requests(self):
        with patch.dict(tr.ENGINE_WORKERS, {"Google": 1}), \
             patch.object(tr, "translate_text", side_effect=["译文", None, None]) as call:
            result = tr.batch_translate([str(i) for i in range(30)])
        self.assertEqual(call.call_count, 3)
        self.assertEqual(result[0], "译文")
        self.assertEqual(result[1:], [None] * 29)

    def test_baidu_error_is_reported_with_bounded_https_request(self):
        response = Mock(status_code=200)
        response.json.return_value = {"error_code": "54003"}
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        session = Mock(post=Mock(return_value=response))
        with patch.object(tr, "get_engine_config", return_value={"appid": "test", "appkey": "test"}), \
             patch.object(tr, "_baidu_next_request", 0), \
             patch.object(tr, "_get_http_session", return_value=session):
            self.assertEqual(tr._official_translate_batch(["hello"], "auto", "zh-CN", "百度"), [None])
        args, kwargs = session.post.call_args
        self.assertTrue(args[0].startswith("https://"))
        self.assertIn("timeout", kwargs)
        self.assertEqual(len(kwargs["data"]["sign"]), 32)
        self.assertIn("54003", tr.get_last_translation_error())

    def test_ai_thinking_stripped_before_json_parse(self):
        response = Mock(status_code=200)
        response.json.return_value = {"choices": [{"message": {
            "content": '<think>analysis</think>["__MC_KEEP_0__你好"]'}}]}
        with patch.object(tr.requests, "post", return_value=response):
            content = tr._openai_chat_completion([], config={"api_key": "test", "model": "test"})
        self.assertEqual(tr._parse_translation_list(content, 1), ["__MC_KEEP_0__你好"])

    def test_cancel_prevents_new_requests(self):
        cancel = threading.Event()
        def translate(*args):
            cancel.set()
            return "译文"
        with patch.object(tr, "translate_text", side_effect=translate) as call:
            result = tr.batch_translate(["a", "b", "c"], cancel_event=cancel)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result, ["译文", None, None])

    def test_ai_invalid_json_is_reported_without_fanout(self):
        with patch.object(tr, "get_active_openai", return_value={}), \
             patch.object(tr, "_openai_chat_completion", return_value="not json") as call:
            result = tr.batch_translate([str(i) for i in range(40)], engine="OpenAI 兼容")
        self.assertEqual(result, [None] * 40)
        self.assertEqual(call.call_count, 1)
        self.assertIn("JSON", tr.get_last_translation_error())

    def test_google_format_markers_preserved(self):
        with patch.object(tr, "_google_translate", side_effect=lambda text, *a: text.replace("Hello", "你好")):
            self.assertEqual(tr.translate_text("§aHello %s"), "§a你好 %s")
        with patch.object(tr, "_google_translate", return_value="你好"):
            self.assertIsNone(tr.translate_text("§aHello %s"))
        self.assertIn("占位符", tr.get_last_translation_error())

    def test_google_429_has_diagnostic(self):
        response = SimpleNamespace(status_code=429)
        with patch.object(tr, "_get_http_session", return_value=Mock(get=Mock(return_value=response))):
            self.assertIsNone(tr._google_translate("hello"))
        self.assertIn("429", tr.get_last_translation_error())

    def test_bing_supports_quoted_lowercase_ig(self):
        page = 'var params_AbusePreventionHelper = [123,"token",1]; {"ig":"abc"}<div id="rich_tta" data-iid="translator.1"></div>'
        session = Mock(get=Mock(return_value=SimpleNamespace(status_code=200, text=page)))
        with patch.object(tr, "_bing_session", None), patch.object(tr.requests, "Session", return_value=session):
            self.assertTrue(tr._init_bing_session())
        self.assertEqual(tr._bing_ig, "abc")

    def test_bing_follows_trusted_redirect_and_fallback_iid(self):
        page = 'params_AbusePreventionHelper=[123,"token",1]; {"ig":"abc"}<span data-iid="translator.2"></span>'
        response = SimpleNamespace(status_code=200, text=page, url='https://cn.bing.com/translator')
        session = Mock(get=Mock(return_value=response))
        session.post.return_value.json.return_value = [{'translations': [{'text': '你好'}]}]
        with patch.object(tr, '_bing_session', None), patch.object(tr.requests, 'Session', return_value=session):
            self.assertEqual(tr._bing_translate('hello'), '你好')
        self.assertTrue(session.post.call_args.args[0].startswith('https://cn.bing.com/'))
        self.assertEqual(session.post.call_args.kwargs['headers']['Origin'], 'https://cn.bing.com')

    def test_bing_rejects_untrusted_redirect(self):
        response = SimpleNamespace(status_code=200, text='', url='https://bing.com.example.org/translator')
        with patch.object(tr, '_bing_session', None), patch.object(tr.requests, 'Session', return_value=Mock(get=Mock(return_value=response))):
            self.assertFalse(tr._init_bing_session())

    def test_bing_retries_one_transient_failure(self):
        first = Mock(status_code=503)
        second = Mock(status_code=200)
        second.json.return_value = [{'translations': [{'text': '你好'}]}]
        session = Mock()
        session.get.return_value = SimpleNamespace(
            status_code=200,
            text='params_AbusePreventionHelper=[123,"token",1]; {"ig":"abc"}<div id="rich_tta" data-iid="translator.1"></div>',
            url='https://www.bing.com/translator')
        session.post.side_effect = [first, second]
        with patch.object(tr, '_bing_session', None), patch.object(tr.requests, 'Session', return_value=session):
            self.assertEqual(tr._bing_translate('hello'), '你好')
        self.assertEqual(session.post.call_count, 2)

    def test_json_null_is_not_scanned_as_none(self):
        self.assertEqual(extract_plain_text('null'), '')
        self.assertEqual(extract_plain_text('{"text":null}'), '')
        entries = []
        _process_string_value('null', 'Text1', 'TileEntities[0].Text1', 'r.0.0.mca',
                              0, 0, 0, 64, 0, 'sign', 'minecraft:sign', None, entries)
        self.assertEqual(entries, [])

    def test_legacy_say_command_is_scanned_as_dialogue(self):
        command = '/say Bain: Hurry up and find him!'
        self.assertEqual(
            extract_command_text_component(command),
            ('Bain: Hurry up and find him!', 'Bain: Hurry up and find him!'),
        )
        entries = []
        _process_string_value(
            command, 'Command', 'TileEntities[0].Command',
            'region/r.0.0.mca', 0, 0, 1, 64, 2,
            'command', 'minecraft:command_block', None, entries,
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].text_type, 'command')
        self.assertEqual(entries[0].original_text, 'Bain: Hurry up and find him!')

    def test_legacy_say_command_rebuild_keeps_prefix(self):
        self.assertEqual(
            rebuild_command_text_component('/say Bain: Hello', '贝恩：你好'),
            '/say 贝恩：你好',
        )

    def test_sign_lines_are_merged_into_one_context_entry(self):
        entries = []
        for key, text in [('Text1', 'Did you Fall in'), ('Text2', '????'),
                          ('Text3', 'Press to go to'), ('Text4', 'start!')]:
            _process_string_value(
                json.dumps(text), key, f'TileEntities[0].{key}',
                'region/r.0.0.mca', 0, 0, 1, 64, 2,
                'sign', 'minecraft:sign', None, entries,
            )

        merged = _merge_sign_entries(entries)
        self.assertEqual(len(merged), 1)
        self.assertEqual(
            merged[0].original_text,
            'Did you Fall in\n????\nPress to go to\nstart!',
        )
        self.assertEqual(
            merged[0].related_field_paths,
            [f'TileEntities[0].Text{i}' for i in range(1, 5)],
        )

    def test_import_keeps_edited_text_at_its_own_location(self):
        def entry(chunk, path, original, translation):
            return TextEntry('same-entity', 'region/r.0.0.mca', chunk, 0, 0, 64, 0,
                             path, 'entity_name', original, original, translation)

        saved = [entry(1, 'Entities[0].CustomName', 'Prisoner', '手动修改'),
                 entry(1, 'Entities[0].Item.Name', 'Code', '代码'),
                 entry(2, 'Entities[0].CustomName', 'Prisoner', '另一处')]
        exported = [_entry_to_dict(item) for item in saved]
        scanned = [entry(item.chunk_x, item.field_path, item.original_text, '') for item in saved]
        result = ScanResult('test', 'test', entries=scanned)
        self.assertEqual(apply_translations_from_dict(exported, result), 3)
        self.assertEqual([item.translation for item in scanned], ['手动修改', '代码', '另一处'])

    def test_import_does_not_guess_ambiguous_fallback(self):
        saved = [dict(uid='shared', original_text='Same', translation='第一处'),
                 dict(uid='shared', original_text='Same', translation='第二处')]
        entry = TextEntry('shared', 'region/r.0.0.mca', 0, 0, 0, 0, 0,
                          'Entities[0].Name', 'entity_name', 'Same', 'Same')
        result = ScanResult('test', 'test', entries=[entry])
        self.assertEqual(apply_translations_from_dict(saved, result), 0)
        self.assertEqual(entry.translation, '')

    def test_grouped_sign_translation_writes_back_line_by_line(self):
        root = nbtlib.Compound({
            'TileEntities': nbtlib.List[nbtlib.Compound]([
                nbtlib.Compound({
                    'Text1': nbtlib.String('"Line one"'),
                    'Text2': nbtlib.String('"Line two"'),
                }),
            ]),
        })
        entry = {
            'field_paths': ['TileEntities[0].Text1', 'TileEntities[0].Text2'],
            'original_components': ['"Line one"', '"Line two"'],
            'original_component': '"Line one"',
            'translation': '第一行\n第二行',
        }
        self.assertTrue(_find_and_replace_in_nbt(root, entry))
        self.assertEqual(str(root['TileEntities'][0]['Text1']), '"第一行"')
        self.assertEqual(str(root['TileEntities'][0]['Text2']), '"第二行"')

    def test_long_web_text_preserves_breaks_and_markers(self):
        text = 'a' * 895 + '§a' + 'b' * 1800 + '\r\n  Last line  \n'
        calls = []
        def echo(value, *args):
            calls.append(value)
            self.assertLessEqual(len(value), 900)
            return value
        with patch.object(tr, '_bing_translate', side_effect=echo):
            self.assertEqual(tr.translate_text(text, engine='Bing'), text)
        self.assertGreater(len(calls), 3)
        self.assertTrue(any('__MC_KEEP_0__' in value for value in calls))

    def test_segment_failure_does_not_save_partial_page(self):
        with patch.object(tr, '_bing_translate', side_effect=['译文', None]):
            self.assertIsNone(tr.translate_text('a' * 1000, engine='Bing'))

    def test_ignore_cache_forces_request(self):
        with patch.object(tr, 'translate_text', return_value='你好') as translate:
            tr.batch_translate(['hello'])
            tr.batch_translate(['hello'])
            self.assertEqual(translate.call_count, 1)
            tr.batch_translate(['hello'], ignore_cache=True)
            self.assertEqual(translate.call_count, 2)

    def test_persistent_cache_survives_memory_reset(self):
        self.disk_cache.stop()
        temp_root = Path(tr.__file__).parent / '.codex-tmp'
        temp_root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temp_root) as directory, patch.object(tr, '_CACHE_PATH', str(Path(directory) / 'test.sqlite3')):
            with patch.object(tr, 'translate_text', return_value='你好') as translate:
                self.assertEqual(tr.batch_translate(['hello']), ['你好'])
                tr._translation_cache.clear()
                self.assertEqual(tr.batch_translate(['hello']), ['你好'])
                self.assertEqual(translate.call_count, 1)

    def test_cache_failure_does_not_block_translation(self):
        self.disk_cache.stop()
        with patch.object(tr.sqlite3, 'connect', side_effect=tr.sqlite3.OperationalError('unavailable')), patch.object(tr, 'translate_text', return_value='你好'):
            self.assertEqual(tr.batch_translate(['hello']), ['你好'])

    def test_deepl_free_endpoint_auto_detect_and_timeout(self):
        response = Mock(status_code=200)
        response.json.return_value = {"translations": [{"text": "你好"}]}
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        session = Mock(post=Mock(return_value=response))
        with patch.object(tr, "get_engine_config", return_value={"api_key": "test:fx"}), \
             patch.object(tr, "_get_http_session", return_value=session):
            self.assertEqual(tr._official_translate_batch(["hello"], "auto", "zh-CN", "DeepL"), ["你好"])
        args, kwargs = session.post.call_args
        self.assertIn("api-free", args[0])
        self.assertNotIn("source_lang", kwargs["json"])
        self.assertIn("timeout", kwargs)

    def test_thinking_output_not_saved_as_translation(self):
        self.assertEqual(tr._sanitize_translation("<think>analysis</think>你好"), "你好")
        self.assertIsNone(tr._sanitize_translation("<think>unfinished"))

    def test_batch_response_preserves_protected_markers(self):
        with patch.object(tr, "_openai_chat_completion", return_value=json.dumps(["__MC_KEEP_0__你好"])):
            self.assertEqual(tr._openai_translate_batch(["§aHello"]), ["§a你好"])
        with patch.object(tr, "_openai_chat_completion", return_value=json.dumps(["你好"])):
            self.assertEqual(tr._openai_translate_batch(["§aHello"]), [None])


class UiLifecycleTests(unittest.TestCase):
    def test_filtered_rows_keep_scan_numbers_after_refresh(self):
        first = TextEntry('1', 'region/a.mca', 0, 0, 0, 0, 0, 'a', 'sign', 'First', 'First')
        second = TextEntry('2', 'region/a.mca', 0, 0, 0, 0, 0, 'b', 'sign', 'Second', 'Second')
        tree = Mock()
        tree.get_children.return_value = []
        tree.exists.return_value = True
        tree.item.return_value = ()
        ui = SimpleNamespace(tree=tree, _filtered_entries=[second],
                             _entry_numbers={id(first): 1, id(second): 2},
                             _update_count_label=Mock())
        app.TranslationTool._sync_tree(ui)
        self.assertEqual(tree.insert.call_args.kwargs['values'][0], 2)
        second.translation = '已修改'
        app.TranslationTool._refresh_entry_row(ui, second)
        self.assertEqual(tree.item.call_args.kwargs['values'][0], 2)

    def test_second_run_resets_display_progress(self):
        entry = SimpleNamespace(original_text="Hello", text_type="sign", is_translated=False)
        ui = SimpleNamespace(_is_batch_translating=False, _is_scanning=False, _is_applying=False,
            scan_result=SimpleNamespace(total_count=1, translated_count=0), _entries=[entry],
            _trans_display=100, _cancel_event=threading.Event(), wait_window=Mock(),
            batch_btn=Mock(), scan_btn=Mock(), apply_btn=Mock(), import_btn=Mock(),
            progress_bar=Mock(), status_label=Mock(), _set_workspace_badge=Mock(),
            _pull_trans_progress=Mock(), _batch_worker=Mock())
        dialog = SimpleNamespace(result={"engine": "Google", "scope": "all"})
        with patch.object(app, "BatchTranslateDialog", return_value=dialog), \
             patch.object(app.messagebox, "askyesno", return_value=True), \
             patch.object(app.threading, "Thread"):
            app.TranslationTool._start_batch_translate(ui)
        self.assertEqual(ui._trans_display, 0)
        self.assertEqual(ui._trans_progress, 0)
        ui.progress_bar.set.assert_called_with(0)

    def test_cancel_keeps_ui_locked_until_worker_returns(self):
        cancel = threading.Event()
        cancel.set()
        ui = SimpleNamespace(_is_batch_translating=True, _cancel_event=cancel,
                             status_label=Mock(), _after=Mock(), _pull_trans_progress=Mock())
        app.TranslationTool._pull_trans_progress(ui)
        self.assertTrue(ui._is_batch_translating)
        ui._after.assert_called_once()

    def test_worker_exception_still_schedules_completion(self):
        ui = SimpleNamespace(_trans_engine="Google", _trans_total=1, _trans_progress=0,
            _trans_start=app.time.time(), _cancel_event=threading.Event(),
            _after=Mock(), _batch_complete=Mock())
        with patch.object(app, "batch_translate", side_effect=RuntimeError("secret not displayed")):
            app.TranslationTool._batch_worker(ui, [SimpleNamespace(translation="旧译文")], ["hello"])
        ui._after.assert_called_once()
        self.assertIn("RuntimeError", ui._trans_error)
        self.assertNotIn("secret", ui._trans_error)


if __name__ == "__main__":
    unittest.main()
