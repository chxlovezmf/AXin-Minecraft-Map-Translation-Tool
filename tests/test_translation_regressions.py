"""Offline regression tests using only synthetic maps."""
import json
import os
import shutil
import struct
import sys
import threading
import tempfile
import unittest
import uuid
import zlib
from io import BytesIO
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
import nbt_walker as nb
from nbt_walker import _merge_sign_entries, _process_string_value, scan_map
from models import ScanResult, TextEntry
from writer import _entry_to_dict, apply_translations_from_dict, export_json
from writeback_executor import execute_task
from writeback_task import create_task, prepare_task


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
        with patch.object(tr, "_deepl_translate_batch", return_value=[None]) as translate:
            result = tr.batch_translate([f"text {i}" for i in range(50)], engine="DeepL")
        self.assertEqual(translate.call_count, 1)
        self.assertEqual(result, [None] * 50)
        self.assertIn("试译", tr.get_last_translation_error())

    def test_cache_is_separate_for_engine_and_language(self):
        with patch.object(tr, "_deepl_translate_batch", return_value=["译文"]) as deepl, \
             patch.object(tr, "_openai_translate_batch", return_value=["译文"]) as openai:
            for engine, target in [("DeepL", "zh-CN"), ("DeepL", "zh-CN"),
                                   ("OpenAI 兼容", "zh-CN"), ("DeepL", "ja")]:
                self.assertEqual(tr.batch_translate(["hello"], engine=engine, target=target), ["译文"])
        self.assertEqual(deepl.call_count, 2)
        self.assertEqual(openai.call_count, 1)

    def test_cache_is_separate_for_model(self):
        with patch.object(tr, "get_active_openai", side_effect=[{"model": "a"}, {"model": "b"}]), \
             patch.object(tr, "_openai_translate_batch", return_value=["译文"]) as translate:
            for _ in range(2):
                tr.batch_translate(["hello"], engine="OpenAI 兼容")
        self.assertEqual(translate.call_count, 2)

    def test_context_is_not_deduplicated_across_types(self):
        with patch.object(tr, "_deepl_translate_batch", side_effect=lambda texts, *args, **kw: ["译文"] * len(texts)) as translate:
            tr.batch_translate(["hello", "hello"], engine="DeepL", text_types=["book", "entity_name"])
        self.assertEqual(sum(len(call.args[0]) for call in translate.call_args_list), 2)

    def test_duplicate_progress_counts_real_entries(self):
        progress = []
        with patch.object(tr, "_deepl_translate_batch", side_effect=lambda texts, *a, **kw: ["译" + text for text in texts]):
            result = tr.batch_translate(["a", "a", "a", "b", "b"], engine="DeepL",
                progress_callback=lambda done, total, preview: progress.append(done))
        self.assertEqual(result, ["译a"] * 3 + ["译b"] * 2)
        self.assertEqual(progress, [0, 3, 5])

    def test_failed_results_are_not_cached(self):
        with patch.object(tr, "_deepl_translate_batch", side_effect=[[None], ["译文"]]) as translate:
            self.assertEqual(tr.batch_translate(["hello"], engine="DeepL"), [None])
            self.assertEqual(tr.batch_translate(["hello"], engine="DeepL"), ["译文"])
        self.assertEqual(translate.call_count, 2)

    def test_two_failed_batches_stop_more_requests(self):
        with patch.dict(tr.ENGINE_WORKERS, {"DeepL": 1}), \
             patch.object(tr, "_deepl_translate_batch", side_effect=[["译文"], [None] * 10, [None] * 10]) as call:
            result = tr.batch_translate([str(i) for i in range(30)], engine="DeepL")
        self.assertEqual(call.call_count, 3)
        self.assertEqual(result[0], "译文")
        self.assertEqual(result[1:], [None] * 29)

    def test_ai_thinking_stripped_before_json_parse(self):
        response = Mock(status_code=200)
        response.json.return_value = {"choices": [{"message": {
            "content": '<think>analysis</think>[{"id":1,"translation":"__MC_KEEP_0__你好"}]'}}]}
        with patch.object(tr.requests, "post", return_value=response):
            content = tr._openai_chat_completion([], config={"api_key": "test", "model": "test"})
        self.assertEqual(tr._parse_translation_list(content, 1), ["__MC_KEEP_0__你好"])

    def test_cancel_prevents_new_requests(self):
        cancel = threading.Event()
        def translate(*args, **kwargs):
            cancel.set()
            return ["译文"]
        with patch.object(tr, "_deepl_translate_batch", side_effect=translate) as call:
            result = tr.batch_translate(["a", "b", "c"], engine="DeepL", cancel_event=cancel)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result, ["译文", None, None])

    def test_ai_invalid_json_is_reported_without_fanout(self):
        with patch.object(tr, "get_active_openai", return_value={}), \
             patch.object(tr, "_openai_chat_completion", return_value="not json") as call:
            result = tr.batch_translate([str(i) for i in range(40)], engine="OpenAI 兼容")
        self.assertEqual(result, [None] * 40)
        self.assertEqual(call.call_count, 1)
        self.assertIn("JSON", tr.get_last_translation_error())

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

    def test_ignore_cache_forces_request(self):
        with patch.object(tr, '_deepl_translate_batch', return_value=['你好']) as translate:
            tr.batch_translate(['hello'], engine='DeepL')
            tr.batch_translate(['hello'], engine='DeepL')
            self.assertEqual(translate.call_count, 1)
            tr.batch_translate(['hello'], engine='DeepL', ignore_cache=True)
            self.assertEqual(translate.call_count, 2)

    def test_persistent_cache_survives_memory_reset(self):
        self.disk_cache.stop()
        temp_root = Path(tr.__file__).parent / '.codex-tmp'
        temp_root.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temp_root) as directory, patch.object(tr, '_CACHE_PATH', str(Path(directory) / 'test.sqlite3')):
            with patch.object(tr, '_deepl_translate_batch', return_value=['你好']) as translate:
                self.assertEqual(tr.batch_translate(['hello'], engine='DeepL'), ['你好'])
                tr._translation_cache.clear()
                self.assertEqual(tr.batch_translate(['hello'], engine='DeepL'), ['你好'])
                self.assertEqual(translate.call_count, 1)

    def test_cache_failure_does_not_block_translation(self):
        self.disk_cache.stop()
        with patch.object(tr.sqlite3, 'connect', side_effect=tr.sqlite3.OperationalError('unavailable')), patch.object(tr, '_deepl_translate_batch', return_value=['你好']):
            self.assertEqual(tr.batch_translate(['hello'], engine='DeepL'), ['你好'])

    def test_deepl_free_endpoint_auto_detect_and_timeout(self):
        response = Mock(status_code=200)
        response.json.return_value = {"translations": [{"text": "你好"}]}
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        session = Mock(post=Mock(return_value=response))
        with patch.object(tr, "get_engine_config", return_value={"api_key": "test:fx"}), \
             patch.object(tr, "_get_http_session", return_value=session):
            self.assertEqual(tr._deepl_translate_batch(["hello"], "auto", "zh-CN"), ["你好"])
        args, kwargs = session.post.call_args
        self.assertIn("api-free", args[0])
        self.assertNotIn("source_lang", kwargs["json"])
        self.assertIn("timeout", kwargs)

    def test_thinking_output_not_saved_as_translation(self):
        self.assertEqual(tr._sanitize_translation("<think>analysis</think>你好"), "你好")
        self.assertIsNone(tr._sanitize_translation("<think>unfinished"))

    def test_batch_response_preserves_protected_markers(self):
        with patch.object(tr, "_openai_chat_completion",
                          return_value=json.dumps([{"id": 1, "translation": "__MC_KEEP_0__你好"}])):
            self.assertEqual(tr._openai_translate_batch(["§aHello"]), ["§a你好"])
        with patch.object(tr, "_openai_chat_completion",
                          return_value=json.dumps([{"id": 1, "translation": "你好"}])):
            self.assertEqual(tr._openai_translate_batch(["§aHello"]), [None])

    def test_deepl_uses_target_variants_and_generic_chinese_source(self):
        response = Mock(status_code=200)
        response.json.return_value = {"translations": [{"text": "譯文"}]}
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        session = Mock(post=Mock(return_value=response))
        with patch.object(tr, "get_engine_config", return_value={"api_key": "test:fx"}), \
             patch.object(tr, "_get_http_session", return_value=session):
            for source, target, source_code, target_code in (
                ("zh-CN", "zh-TW", "ZH", "ZH-HANT"),
                ("zh-TW", "zh-CN", "ZH", "ZH-HANS"),
                ("fr", "en", "FR", "EN-US"),
                ("en", "pt", "EN", "PT-PT"),
            ):
                with self.subTest(source=source, target=target):
                    self.assertEqual(tr._deepl_translate_batch(["text"], source, target), ["譯文"])
                    payload = session.post.call_args.kwargs["json"]
                    self.assertEqual((payload["source_lang"], payload["target_lang"]),
                                     (source_code, target_code))


class NewChunkFormatTests(unittest.TestCase):
    """1.18+ flattened chunks: block_entities, messages signs, component books."""

    @staticmethod
    def _sign():
        return nbtlib.Compound({
            'id': nbtlib.String('minecraft:sign'),
            'x': nbtlib.Int(48), 'y': nbtlib.Int(70), 'z': nbtlib.Int(-30),
            'front_text': nbtlib.Compound({
                'messages': nbtlib.List[nbtlib.String]([
                    nbtlib.String(''), nbtlib.String('Line one'),
                    nbtlib.String('Line two'), nbtlib.String(''),
                ]),
            }),
            'back_text': nbtlib.Compound({
                'messages': nbtlib.List[nbtlib.String]([
                    nbtlib.String('Back side'), nbtlib.String(''),
                    nbtlib.String(''), nbtlib.String(''),
                ]),
            }),
        })

    def test_flat_chunk_root_is_used_without_level_wrapper(self):
        flat = nbtlib.Compound({'xPos': nbtlib.Int(3), 'zPos': nbtlib.Int(-2),
                                'block_entities': nbtlib.List[nbtlib.Compound]([])})
        self.assertIs(nb.chunk_root(flat), flat)
        legacy = nbtlib.Compound({'Level': nbtlib.Compound({'TileEntities': nbtlib.List[nbtlib.Compound]([])})})
        self.assertIn('TileEntities', nb.chunk_root(legacy))

    def test_sign_messages_are_scanned_per_side(self):
        container = nbtlib.List[nbtlib.Compound]([self._sign()])
        entries = []
        nb._extract_sign_entries(container, 'region/r.0.0.mca', 3, -2, entries, 'block_entities')
        self.assertEqual([e.original_text for e in entries], ['Line one\nLine two', 'Back side'])
        self.assertEqual([e.text_type for e in entries], ['sign', 'sign'])
        self.assertEqual(entries[0].related_field_paths, [
            'block_entities[0].front_text.messages[1]',
            'block_entities[0].front_text.messages[2]',
        ])
        self.assertEqual(entries[1].related_field_paths, [
            'block_entities[0].back_text.messages[0]',
        ])

    def test_sign_messages_write_back_as_plain_strings(self):
        root = nbtlib.Compound({'block_entities': nbtlib.List[nbtlib.Compound]([self._sign()])})
        entry = {
            'field_paths': ['block_entities[0].front_text.messages[1]',
                            'block_entities[0].front_text.messages[2]'],
            'original_components': ['Line one', 'Line two'],
            'original_component': 'Line one',
            'translation': '第一行\n第二行',
        }
        self.assertTrue(_find_and_replace_in_nbt(root, entry))
        messages = root['block_entities'][0]['front_text']['messages']
        # Plain sign lines must stay plain; JSON-quoting them shows quotes in game.
        self.assertEqual(str(messages[1]), '第一行')
        self.assertEqual(str(messages[2]), '第二行')
        self.assertEqual(str(root['block_entities'][0]['back_text']['messages'][0]), 'Back side')

    def test_command_block_in_block_entities_is_scanned(self):
        container = nbtlib.List[nbtlib.Compound]([nbtlib.Compound({
            'id': nbtlib.String('minecraft:command_block'),
            'x': nbtlib.Int(1), 'y': nbtlib.Int(64), 'z': nbtlib.Int(2),
            'Command': nbtlib.String('say Hello there'),
        })])
        entries = []
        nb.walk_nbt_tree(container, 'region/r.0.0.mca', 0, 0,
                         entries=entries, path_prefix='block_entities')
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].text_type, 'command')
        self.assertEqual(entries[0].original_text, 'Hello there')
        self.assertEqual(entries[0].field_path, 'block_entities[0].Command')

    def test_book_component_pages_are_scanned_and_written_plain(self):
        root = nbtlib.Compound({
            'block_entities': nbtlib.List[nbtlib.Compound]([nbtlib.Compound({
                'id': nbtlib.String('minecraft:lectern'),
                'x': nbtlib.Int(10), 'y': nbtlib.Int(65), 'z': nbtlib.Int(4),
                'Book': nbtlib.Compound({
                    'id': nbtlib.String('minecraft:written_book'),
                    'components': nbtlib.Compound({
                        'minecraft:written_book_content': nbtlib.Compound({
                            'pages': nbtlib.List[nbtlib.Compound]([
                                nbtlib.Compound({'raw': nbtlib.String('Page one')}),
                                nbtlib.Compound({'raw': nbtlib.String('Page two')}),
                            ]),
                        }),
                    }),
                }),
            })]),
        })
        entries = []
        nb._extract_book_entries(root['block_entities'], 'region/r.0.0.mca',
                                 0, 0, entries, 'block_entities')
        self.assertEqual([e.original_text for e in entries], ['Page one', 'Page two'])
        self.assertEqual(entries[0].field_path,
                         'block_entities[0].Book.components.'
                         'minecraft:written_book_content.pages[0].raw')
        self.assertTrue(_find_and_replace_in_nbt(root, {
            'field_path': entries[0].field_path,
            'original_component': entries[0].original_component,
            'translation': '第一页',
        }))
        page = root['block_entities'][0]['Book']['components'] \
            ['minecraft:written_book_content']['pages'][0]
        self.assertEqual(str(page['raw']), '第一页')


    def test_text_display_labels_are_scanned_and_written(self):
        root = nbtlib.Compound({'Entities': nbtlib.List[nbtlib.Compound]([
            nbtlib.Compound({
                'id': nbtlib.String('minecraft:text_display'),
                'Pos': nbtlib.List[nbtlib.Double]([
                    nbtlib.Double(10.5), nbtlib.Double(64.0), nbtlib.Double(-3.2),
                ]),
                'text': nbtlib.String('Floating\nlabel'),
            }),
        ])})
        entries = []
        nb._extract_text_display_entries(root['Entities'], 'entities/r.0.0.mca',
                                         0, 0, entries, 'Entities')
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.text_type, 'text_display')
        self.assertEqual(entry.original_text, 'Floating\nlabel')
        self.assertEqual((entry.block_x, entry.block_y, entry.block_z), (10, 64, -3))
        self.assertTrue(_find_and_replace_in_nbt(root, {
            'field_path': entry.field_path,
            'original_component': entry.original_component,
            'translation': '悬浮\n标签',
        }))
        self.assertEqual(str(root['Entities'][0]['text']), '悬浮\n标签')

    def test_single_character_labels_are_kept(self):
        self.assertTrue(nb.is_valid_text('B'))
        self.assertFalse(nb.is_valid_text('@'))
        self.assertFalse(nb.is_valid_text('7'))

    def test_on_screen_titles_get_their_own_type(self):
        entries = []
        _process_string_value(
            '/execute as @a[x=1,y=2,z=3,distance=..1] run title @a title {"text":"Evergreen Harbour"}',
            'Command', 'block_entities[0].Command', 'region/r.0.0.mca',
            0, 0, 1, 64, 2, 'command', 'minecraft:command_block', None, entries,
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].text_type, 'title')
        self.assertEqual(entries[0].original_text, 'Evergreen Harbour')

    def test_execute_run_title_is_scanned_and_rebuilt(self):
        command = ('/execute as @a[x=344,y=135,z=-49,distance=..1] as @a '
                   'run title @a title {"text":"The Golden Hearth","bold":true}')
        self.assertEqual(
            extract_command_text_component(command),
            ('The Golden Hearth', '{"text":"The Golden Hearth","bold":true}'),
        )
        rebuilt = rebuild_command_text_component(command, '黄金壁炉')
        self.assertTrue(rebuilt.startswith(
            '/execute as @a[x=344,y=135,z=-49,distance=..1] as @a run title @a title '))
        self.assertIn('"黄金壁炉"', rebuilt)
        self.assertNotIn('The Golden Hearth', rebuilt)


def _write_region(path: Path, chunks: dict) -> None:
    """Write a minimal .mca file so scan_map can be exercised offline."""
    header = bytearray(8192)
    body = bytearray()
    sector = 2
    for (chunk_x, chunk_z), nbt_bytes in chunks.items():
        compressed = zlib.compress(nbt_bytes)
        payload = struct.pack('>I', len(compressed) + 1) + b'\x02' + compressed
        sector_count = (len(payload) + 4095) // 4096
        index = (chunk_z % 32) * 32 + (chunk_x % 32)
        header[index * 4:index * 4 + 4] = struct.pack(
            '>I', (sector << 8) | sector_count)
        body += payload.ljust(sector_count * 4096, b'\x00')
        sector += sector_count
    path.write_bytes(bytes(header + body))


class MapRoundTripTests(unittest.TestCase):
    """Scan and write-back must work for legacy and 1.18+ chunk layouts."""

    def _roundtrip(self, chunk) -> dict:
        buffer = BytesIO()
        chunk.write(buffer)
        directory = str(Path(tempfile.gettempdir()) / f'mcscan-test-{uuid.uuid4().hex}')
        try:
            os.makedirs(directory)
        except OSError:
            self.skipTest('temporary directory is not writable here')
        # Some sandboxes only allow writes under the project; skip instead of
        # failing the suite when the system temp directory is read-only.
        try:
            (Path(directory) / '.write-test').write_text('ok', encoding='utf-8')
        except OSError:
            self.skipTest('temporary directory is not writable here')
        try:
            source = Path(directory) / 'source'
            source.mkdir()
            _write_region(source / 'r.0.0.mca',
                          {(0, 0): buffer.getvalue()})

            result = scan_map(str(source))
            self.assertEqual(result.skipped_chunks, [])
            for entry in result.entries:
                entry.translation = f"译:{entry.original_text.splitlines()[0]}"

            task = create_task(result, task_root=Path(directory) / 'tasks')
            copy = Path(directory) / 'copy'
            prepare_task(task, copy, confirmed_closed=True)
            stats = execute_task(task)
            self.assertEqual(stats['applied'], len(result.entries))

            again = scan_map(str(copy))
            self.assertEqual([e.original_text for e in again.entries],
                             [e.translation for e in result.entries])
            return {e.text_type: e.original_text for e in again.entries}
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def test_legacy_level_chunk_roundtrip(self):
        chunk = nbtlib.File({'Level': nbtlib.Compound({
            'xPosition': nbtlib.Int(0), 'zPosition': nbtlib.Int(0),
            'TileEntities': nbtlib.List[nbtlib.Compound]([
                nbtlib.Compound({
                    'id': nbtlib.String('minecraft:sign'),
                    'x': nbtlib.Int(80), 'y': nbtlib.Int(60), 'z': nbtlib.Int(112),
                    'Text1': nbtlib.String('"Old line one"'),
                    'Text2': nbtlib.String('"Old line two"'),
                }),
                nbtlib.Compound({
                    'id': nbtlib.String('minecraft:command_block'),
                    'x': nbtlib.Int(81), 'y': nbtlib.Int(60), 'z': nbtlib.Int(112),
                    'Command': nbtlib.String('/say Old dialogue'),
                }),
            ]),
        })})
        texts = self._roundtrip(chunk)
        self.assertEqual(texts['sign'], '译:Old line one')
        self.assertEqual(texts['command'], '译:Old dialogue')

    def test_flat_chunk_roundtrip(self):
        chunk = nbtlib.File({
            'xPos': nbtlib.Int(0), 'zPos': nbtlib.Int(0),
            'block_entities': nbtlib.List[nbtlib.Compound]([
                nbtlib.Compound({
                    'id': nbtlib.String('minecraft:sign'),
                    'x': nbtlib.Int(1), 'y': nbtlib.Int(64), 'z': nbtlib.Int(2),
                    'front_text': nbtlib.Compound({
                        'messages': nbtlib.List[nbtlib.String]([
                            nbtlib.String(''), nbtlib.String('New line'),
                            nbtlib.String(''), nbtlib.String(''),
                        ]),
                    }),
                    'back_text': nbtlib.Compound({
                        'messages': nbtlib.List[nbtlib.String]([
                            nbtlib.String(''), nbtlib.String(''),
                            nbtlib.String(''), nbtlib.String(''),
                        ]),
                    }),
                }),
                nbtlib.Compound({
                    'id': nbtlib.String('minecraft:command_block'),
                    'x': nbtlib.Int(3), 'y': nbtlib.Int(64), 'z': nbtlib.Int(4),
                    'Command': nbtlib.String(
                        '/execute as @a run title @a title {"text":"Welcome"}'),
                }),
            ]),
        })
        texts = self._roundtrip(chunk)
        self.assertEqual(texts['sign'], '译:New line')
        self.assertEqual(texts['title'], '译:Welcome')


class UiLifecycleTests(unittest.TestCase):
    def test_scan_prepares_project_draft_without_writing_file(self):
        ui = SimpleNamespace(project_btn=Mock())
        result = SimpleNamespace(map_path='map', map_name='测试地图', entries=[])
        with patch.object(app, 'load_project', return_value=None), \
             patch.object(app, 'save_project') as save:
            loaded = app.TranslationTool._ensure_project(ui, result)
        self.assertFalse(loaded)
        self.assertEqual(ui.project.map_name, '测试地图')
        ui.project_btn.configure.assert_called_once_with(state='normal')
        save.assert_not_called()

    def test_unreadable_project_is_not_replaced_by_scan(self):
        ui = SimpleNamespace(project='old', project_btn=Mock())
        result = SimpleNamespace(map_path='map')
        with patch.object(app, 'load_project', side_effect=ValueError('invalid')), \
             patch.object(app, 'save_project') as save, \
             patch.object(app.messagebox, 'showwarning') as warning:
            app.TranslationTool._ensure_project(ui, result)
        save.assert_not_called()
        warning.assert_called_once()
        self.assertIsNone(ui.project)
        ui.project_btn.configure.assert_called_once_with(state='disabled')

    def test_export_defaults_distinguish_text_files(self):
        ui = SimpleNamespace(scan_result=SimpleNamespace(map_name='测试地图'))
        with patch.object(app.filedialog, 'asksaveasfilename', return_value='') as dialog:
            app.TranslationTool._export_json(ui)
            self.assertEqual(dialog.call_args.kwargs['initialfile'], '测试地图_文本翻译.json')
            app.TranslationTool._export_csv(ui)
            self.assertEqual(dialog.call_args.kwargs['initialfile'], '测试地图_文本翻译.csv')
            app.TranslationTool._generate_guide(ui)
            self.assertEqual(dialog.call_args.kwargs['initialfile'], '测试地图_替换指南.html')

    def test_type_filter_groups_related_types_without_changing_entries(self):
        kinds = ['sign', 'text_display', 'command', 'title', 'book', 'book_title',
                 'entity_name', 'item_name', 'level_name', 'scoreboard', 'unknown', 'future_type']
        entries = [SimpleNamespace(text_type=kind, is_translated=False,
                                  original_text='text', translation='') for kind in kinds]
        ui = SimpleNamespace(_entries=entries, search_entry=Mock(), type_filter=Mock(),
                             trans_filter=Mock(), _sync_tree=Mock(), _filter_key=None)
        ui.search_entry.get.return_value = ''
        ui.trans_filter.get.return_value = '全部'
        for category in app.TYPE_GROUPS:
            ui.type_filter.get.return_value = category
            app.TranslationTool._apply_filters(ui)
            expected = [entry for entry in entries
                        if app.TYPE_NAMES.get(entry.text_type, '其他') == category]
            self.assertEqual(ui._filtered_entries, expected)
        self.assertEqual([entry.text_type for entry in entries], kinds)

    def test_filtered_rows_keep_scan_numbers_after_refresh(self):
        first = TextEntry('1', 'region/a.mca', 0, 0, 0, 0, 0, 'a', 'sign', 'First', 'First')
        second = TextEntry('2', 'region/a.mca', 0, 0, 0, 0, 0, 'b', 'sign', 'Second', 'Second')
        tree = Mock()
        tree.get_children.return_value = []
        tree.exists.return_value = True
        tree.item.return_value = ()
        ui = SimpleNamespace(tree=tree, _filtered_entries=[second],
                             _entry_numbers={id(first): 1, id(second): 2},
                             _update_count_label=Mock(), _page_index=0, _selected_entry=None,
                             _visible_entries={}, _filter_key=None, page_label=Mock(),
                             prev_btn=Mock(), next_btn=Mock())
        ui._render_page = lambda: app.TranslationTool._render_page(ui)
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
        dialog = SimpleNamespace(result={"engine": "DeepL", "scope": "all"})
        with patch.object(app, "BatchTranslateDialog", return_value=dialog), \
             patch.object(app, "is_engine_configured", return_value=True), \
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
                             status_label=Mock(), progress_bar=Mock(), _after=Mock(),
                             _pull_trans_progress=Mock())
        app.TranslationTool._pull_trans_progress(ui)
        self.assertTrue(ui._is_batch_translating)
        ui._after.assert_called_once()

    def test_progress_switches_to_exact_count_after_first_result(self):
        bar = Mock()
        bar.cget.return_value = "indeterminate"
        ui = SimpleNamespace(_is_batch_translating=True, _cancel_event=threading.Event(),
                             _trans_progress=140, _trans_total=200, _trans_display=0,
                             _trans_start=app.time.time(), _trans_engine_label="测试",
                             _trans_preview="", status_label=Mock(), progress_bar=bar,
                             _after=Mock(), _pull_trans_progress=Mock())
        app.TranslationTool._pull_trans_progress(ui)
        bar.stop.assert_called_once()
        bar.configure.assert_called_once_with(mode="determinate")
        bar.set.assert_called_once_with(0.7)
        self.assertIn("140/200", ui.status_label.configure.call_args.kwargs["text"])

    def test_worker_exception_still_schedules_completion(self):
        ui = SimpleNamespace(_trans_engine="DeepL", _trans_total=1, _trans_progress=0,
            _trans_start=app.time.time(), _cancel_event=threading.Event(),
            _after=Mock(), _batch_complete=Mock())
        with patch.object(app, "batch_translate", side_effect=RuntimeError("secret not displayed")):
            app.TranslationTool._batch_worker(ui, [SimpleNamespace(translation="旧译文")], ["hello"])
        ui._after.assert_called_once()
        self.assertIn("RuntimeError", ui._trans_error)
        self.assertNotIn("secret", ui._trans_error)


if __name__ == "__main__":
    unittest.main()
