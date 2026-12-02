"""One synthetic corpus across every registered provider; no real network/API."""

from contextlib import ExitStack
import importlib.util
import json
from pathlib import Path
import re
import tempfile
import threading
from unittest import TestCase
from unittest.mock import Mock, patch

import app
import translator as tr

CORPUS = [
    ('sign', 'Hi there 17'),
    ('command', 'Guard 18: Follow me.'),
    ('book', ('Chapter 19. ' + 'Find the old tower and return safely. ' * 350).rstrip()),
    ('text_display', 'First 20\n\nSecond 21\nThird 22'),
    ('command', '§aHello 23 %1$s ${quest} {{player}} {name} @a[tag=hero] minecraft:stone\\n'),
]


def localize(text, target):
    glyph = ('譯' if target in ('zh-TW', 'zh-Hant', 'ZH-HANT', 'cht') else
             '訳' if target in ('ja', 'JA', 'jp') else '译' if target in ('zh-CN', 'zh-Hans', 'ZH-HANS', 'zh') else
             'f' if target in ('fr', 'FR', 'fra') else 'e' if target in ('en', 'EN-US') else 'x')
    return re.sub(r'__MC_KEEP_\d+__|[A-Za-z]', lambda m: m[0] if m[0].startswith('__MC_KEEP_') else glyph, text)


class Response:
    def __init__(self, data=None, *, text='', status=200, url='https://www.bing.com/translator'):
        self.data, self.text, self.status_code, self.url = data, text, status, url
        self.closed = False

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise tr.requests.HTTPError('mock status', response=self)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class FakeProviders:
    def __init__(self):
        self.calls = []
        self.failures = {}
        self.cancel = None
        self.drop_marker = False

    def translated(self, engine, text, target):
        if self.cancel is not None:
            self.cancel.set()
        value = localize(text, target)
        return value.replace('__MC_KEEP_0__', '') if self.drop_marker else value

    def failure(self, engine):
        values = self.failures.get(engine, [])
        value = values.pop(0) if values else None
        if self.cancel is not None and value:
            self.cancel.set()
        if isinstance(value, Exception):
            raise value
        return Response(value if isinstance(value, dict) else {}, status=value if isinstance(value, int) else 200) if value else None

    def post(self, url, **kwargs):
        if 'deepl.com' in url:
            engine, value = 'DeepL', kwargs['json']
            self.calls.append((engine, kwargs))
            failure = self.failure(engine)
            return failure or Response({'translations': [{'text': self.translated(engine, text, value['target_lang'])}
                                                          for text in value['text']]})
        if url.endswith('/chat/completions'):
            engine, value = 'OpenAI 兼容', kwargs['json']
            self.calls.append((engine, kwargs))
            failure = self.failure(engine)
            if failure:
                return failure
            user = value['messages'][-1]['content']
            rows = json.loads(user.split('待译条目：\n')[-1])
            target = re.search(r'目标语言：[^\n]*\(([^)]+)\)', user)[1]
            items = [{'id': row['id'], 'translation': self.translated(engine, row['text'], target)} for row in rows]
            return Response({'choices': [{'message': {'content': json.dumps(list(reversed(items)))}}],
                             'usage': {'prompt_tokens': 100, 'completion_tokens': len(rows) * 20,
                                       'prompt_cache_hit_tokens': 0}})
        raise AssertionError('Unexpected URL')


class EngineContractTests(TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / '.codex-tmp'
        fixture = tempfile.TemporaryDirectory(prefix='engine-contract-', dir=root)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.backend = FakeProviders()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        tr._translation_cache.clear()
        for key in ('metrics', 'cache_session', 'thinking', 'profile', 'cancel_check'):
            setattr(tr._translation_error_local, key, None)
        configs = {'DeepL': {'api_key': 'fixture:fx'},
                   'OpenAI 兼容': {'fixture': dict(api_key='fixture', base_url='https://api.deepseek.com', model='fixture')}}
        for name, value in (('_CACHE_PATH', str(self.root / 'cache.sqlite3')), ('_engine_configs', configs),
                            ('_active_openai', 'fixture'), ('_ui_settings', {})):
            self.stack.enter_context(patch.object(tr, name, value))
        self.stack.enter_context(patch.object(tr, '_get_http_session', return_value=self.backend))
        self.stack.enter_context(patch.object(tr.requests, 'Session', return_value=self.backend))
        self.stack.enter_context(patch.object(tr.requests, 'post', side_effect=self.backend.post))
        self.stack.enter_context(patch.object(tr.time, 'sleep'))
        self.stack.enter_context(patch('socket.create_connection', side_effect=AssertionError('Network forbidden')))

    def batch(self, engine, target='zh-CN', texts=None, **options):
        stats = {}
        values = tr.batch_translate(texts or [text for _, text in CORPUS], text_types=[kind for kind, _ in CORPUS] if texts is None else None,
                                    source='auto', target=target, engine=engine, mode='economy', stats=stats, **options)
        return values, stats

    def test_every_engine_same_corpus_and_five_target_languages(self):
        for engine in tr.ENGINES:
            for target in ('zh-CN', 'zh-TW', 'ja', 'fr', 'en'):
                with self.subTest(engine=engine, target=target):
                    calls_before = len(self.backend.calls)
                    values, stats = self.batch(engine, target)
                    self.assertTrue(all(values), tr.get_last_translation_error())
                    self.assertEqual(values[0], localize(CORPUS[0][1], target))
                    for (_, original), translated in zip(CORPUS, values):
                        self.assertEqual(len(translated), len(original), 'Long text or layout was truncated')
                        self.assertEqual(translated.count('\n'), original.count('\n'))
                        self.assertEqual(tr._PROTECTED_TOKEN_RE.findall(translated), tr._PROTECTED_TOKEN_RE.findall(original))
                        self.assertEqual(re.findall(r'\d+', translated), re.findall(r'\d+', original))
                    self.assertEqual(stats['unique'], len(CORPUS))
                    if engine == 'DeepL':
                        self.assertEqual(stats['requests'], sum(name == 'DeepL'
                            for name, _ in self.backend.calls[calls_before:]))
                        self.assertIsNone(stats['billed_characters'], 'This fixture omits provider billing')
                        self.assertIsNone(stats['input_tokens'])

    def test_batch_deduplication_cache_restart_and_cross_engine_isolation(self):
        for engine in tr.ENGINES:
            with self.subTest(engine=engine):
                texts = [f'Phrase {i % 9}' for i in range(45)]
                values, stats = self.batch(engine, texts=texts)
                self.assertTrue(all(values))
                self.assertEqual(stats['unique'], 9)
                calls = len(self.backend.calls)
                tr._translation_cache.clear()
                again, cached = self.batch(engine, texts=texts)
                self.assertEqual(values, again)
                self.assertEqual(cached['local_cache_positions'], 45)
                self.assertEqual(len(self.backend.calls), calls)
                self.assertTrue(any(name == engine for name, _ in self.backend.calls))

    def test_14_ui_language_mappings_and_auto_detect_payloads(self):
        for engine in tr.ENGINES:
            for target in tr.LANGUAGES:
                if target == 'auto':
                    continue
                with self.subTest(engine=engine, target=target):
                    values, _ = self.batch(engine, target, texts=[f'Label {target}'])
                    self.assertTrue(all(values))
                    name, call = self.backend.calls[-1]
                    if engine == 'DeepL':
                        self.assertNotIn('source_lang', call['json'])
                        self.assertEqual(call['json']['target_lang'], {'zh-CN':'ZH-HANS','zh-TW':'ZH-HANT','en':'EN-US','pt':'PT-PT'}.get(target, target.upper()))

    def test_format_marker_loss_rejected_for_all_engines(self):
        self.backend.drop_marker = True
        for engine in tr.ENGINES:
            with self.subTest(engine=engine):
                values, _ = self.batch(engine, texts=['§aHello %s'], ignore_cache=True)
                self.assertEqual(values, [None])
                self.assertIn('占位符', tr.get_last_translation_error())

    def test_cancel_after_probe_preserves_completed_results_and_stops_new_calls(self):
        for engine in tr.ENGINES:
            with self.subTest(engine=engine):
                event = threading.Event()
                self.backend.cancel = event
                self.backend.calls.clear()
                values, stats = self.batch(engine, texts=[f'Cancel {i}' for i in range(30)], cancel_event=event, ignore_cache=True)
                expected = 2 if engine == 'OpenAI 兼容' else 1
                self.assertEqual(sum(bool(v) for v in values), expected)
                self.assertEqual(len(self.backend.calls), 1)
                self.assertIn('cancelled', stats['failure_counts'])
        self.backend.cancel = None

    def test_http_failures_retry_only_where_supported_and_never_fan_out(self):
        for engine in tr.ENGINES:
            with self.subTest(engine=engine):
                self.backend.calls.clear()
                self.backend.failures[engine] = [503]
                values, _ = self.batch(engine, texts=['Transient'], ignore_cache=True)
                self.assertTrue(values[0])
                self.assertEqual(len(self.backend.calls), 2)

    def test_network_failures_fail_fast_for_all_engines(self):
        for engine in tr.ENGINES:
            with self.subTest(engine=engine):
                self.backend.calls.clear()
                self.backend.failures[engine] = [tr.requests.exceptions.ProxyError('fixture route unavailable')]
                values, _ = self.batch(engine, texts=['Network failure'], ignore_cache=True)
                self.assertEqual(values, [None])
                self.assertEqual(len(self.backend.calls), 1)

    def test_cancellation_prevents_both_engines_from_retrying(self):
        for engine in tr.ENGINES:
            with self.subTest(engine=engine):
                event = threading.Event()
                self.backend.cancel = event
                self.backend.failures[engine] = [503]
                self.backend.calls.clear()
                values, _ = self.batch(engine, texts=['Cancelled retry'], ignore_cache=True, cancel_event=event)
                self.assertEqual(values, [None])
                self.assertEqual(len(self.backend.calls), 1)

    def test_deepl_rejects_invalid_response_counts_and_shapes(self):
        for payload in ({'translations': []}, []):
            with patch.object(self.backend, 'post', return_value=Response(payload)):
                self.assertEqual(tr._deepl_translate_batch(
                    ['a', 'b'], 'en', 'zh-CN', {'api_key': 'fixture:fx'}), [None, None])

    def test_retired_engines_are_rejected_without_transport(self):
        self.assertEqual(set(tr.ENGINES), {'OpenAI 兼容', 'DeepL'})
        for engine in ('Google', 'Bing', '百度'):
            with self.subTest(engine=engine):
                self.assertFalse(tr.is_engine_configured(engine))
                self.assertIsNone(tr.translate_text('Hello', engine=engine))
                with self.assertRaises(ValueError):
                    tr.batch_translate(['Hello'], engine=engine)
        self.assertFalse(self.backend.calls)

    def test_legacy_cache_prefix_and_official_endpoints_remain_compatible(self):
        import sqlite3
        from contextlib import closing
        # Captured before simplification: profile {}, en -> zh-CN, no project,
        # one entry "Legacy cached text", type None and no semantic context.
        legacy_keys = {
            'DeepL': '73a97dbefb0dc072000152074928e9b9ffa989de658dea4e8f35d898cd494461',
            'OpenAI 兼容': '1e116d6a7d92b7fbfa5f65de8345e8f04e8d80fb2e80192b869fbc1f524359d7',
        }
        with closing(sqlite3.connect(self.root / 'cache.sqlite3')) as db, db:
            db.execute('CREATE TABLE translations (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.executemany('INSERT INTO translations VALUES (?, ?)', ((key, '旧版缓存') for key in legacy_keys.values()))
        for engine in legacy_keys:
            stats = {}
            values = tr.batch_translate(['Legacy cached text'], engine=engine, _profile={}, stats=stats)
            self.assertEqual(values, ['旧版缓存'])
            self.assertEqual(stats['local_cache_positions'], 1)
        self.assertFalse(self.backend.calls)
        self.assertNotIn('beautifulsoup4', (Path(__file__).resolve().parents[1] / 'requirements.txt').read_text())
        self.assertNotIn('deep-translator', (Path(__file__).resolve().parents[1] / 'requirements.txt').read_text())


class ConfigurationStartupTests(TestCase):
    def test_fresh_import_restores_saved_engine_modes_and_prices_without_writing_config(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(prefix='engine-startup-', dir=root / '.codex-tmp') as temporary:
            folder = Path(temporary)
            source = root / 'translator.py'
            (folder / 'translator.py').write_bytes(source.read_bytes())
            settings = dict(engine='OpenAI 兼容', translation_mode='standard',
                            estimate_billing={'fixture': dict(kind='flash', period='peak')})
            config = dict(configs={'Old engine': dict(api_key='fixture'),
                                  'OpenAI 兼容': dict(api_key='fixture', model='deepseek-flash')}, ui=settings)
            path = folder / 'config.json'
            path.write_text(json.dumps(config), encoding='utf-8')
            before = path.read_bytes()
            spec = importlib.util.spec_from_file_location('startup_engine_fixture', folder / 'translator.py')
            fixture = importlib.util.module_from_spec(spec)
            with patch('writeback_task.user_task_root', return_value=folder / 'user-data' / 'tasks'):
                spec.loader.exec_module(fixture)
            self.assertEqual(fixture.get_ui_settings(), settings)
            self.assertEqual(fixture.get_active_openai()['model'], 'deepseek-flash')
            self.assertEqual(fixture.get_engine_config('Old engine'), {})
            self.assertEqual(fixture._engine_configs['Old engine'], dict(api_key='fixture'))
            self.assertEqual(path.read_bytes(), before)
            fixture.set_ui_settings({'engine': 'DeepL'})
            saved = json.loads(Path(fixture.CONFIG_FILE).read_text(encoding='utf-8'))
            self.assertEqual(saved['configs']['Old engine'], config['configs']['Old engine'])
            self.assertEqual(saved['active_openai'], 'default')
            self.assertEqual(saved['ui']['estimate_billing'], settings['estimate_billing'])
            self.assertEqual(path.read_bytes(), before)

    def test_application_starts_and_switches_all_engines_without_map_or_api_calls(self):
        profile = dict(api_key='fixture', model='deepseek-flash', base_url='https://api.deepseek.com')
        with ExitStack() as stack:
            prefs = stack.enter_context(patch.object(app, 'get_ui_settings', return_value={'engine': 'DeepL'}))
            stack.enter_context(patch.object(app, 'set_ui_settings'))
            stack.enter_context(patch.object(app, 'get_openai_profiles', return_value=['fixture']))
            stack.enter_context(patch.object(app, 'get_active_openai_name', return_value='fixture'))
            stack.enter_context(patch.object(app, 'get_openai_profile', return_value=profile))
            scan = stack.enter_context(patch.object(app, 'scan_map', side_effect=AssertionError('No real map scan')))
            window = app.TranslationTool()
            try:
                window.withdraw()
                dialog = app.BatchTranslateDialog(window, total=5, untranslated=5)
                dialog.withdraw()
                window.update_idletasks()
                self.assertEqual(dialog._engine_var.get(), 'DeepL')
                for engine in tr.ENGINES:
                    dialog._engine_var.set(engine)
                    dialog._on_engine_change()
                    self.assertEqual(bool(dialog._profile_row.winfo_manager()), engine == 'OpenAI 兼容')
                dialog.destroy()
                for retired in ('Google', 'Bing', '百度'):
                    prefs.return_value = {'engine': retired}
                    legacy = app.BatchTranslateDialog(window, total=5, untranslated=5)
                    legacy.withdraw()
                    self.assertEqual(legacy._engine_var.get(), tr.DEFAULT_ENGINE)
                    legacy.destroy()
                scan.assert_not_called()
            finally:
                for callback in window.tk.splitlist(window.tk.call('after', 'info')):
                    window.tk.call('after', 'cancel', callback)
                window.destroy()
