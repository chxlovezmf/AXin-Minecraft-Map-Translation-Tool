"""Synthetic credentials and mocked transport; actual connection is user-triggered."""

from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch

import app
import translator as tr
from test_engine_audit import Response


class ConfigStorageTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='config-storage-', dir=Path(__file__).resolve().parents[1] / '.codex-tmp')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.legacy = self.root / 'project-config.json'
        self.primary = self.root / 'user-data/config.json'
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in (('CONFIG_FILE', str(self.primary)), ('LEGACY_CONFIG_FILE', str(self.legacy)),
                            ('_engine_configs', {}), ('_active_openai', None), ('_ui_settings', {})):
            self.stack.enter_context(patch.object(tr, name, value))
        self.old = dict(configs={'OpenAI 兼容': {'old': dict(api_key='fixture-old', model='deepseek-flash')}},
                        active_openai='old', ui=dict(engine='OpenAI 兼容', translation_mode='standard'))
        self.legacy.write_text(json.dumps(self.old), encoding='utf-8')

    def test_legacy_load_is_read_only_new_key_saved_only_to_user_file(self):
        original = self.legacy.read_bytes()
        tr._load_config()
        self.assertFalse(self.primary.exists())
        tr.set_engine_config('DeepL', dict(api_key='fixture-deepl:fx', base_url=tr.DEEPL_FREE_URL))
        saved = json.loads(self.primary.read_text(encoding='utf-8'))
        self.assertEqual(saved['configs']['DeepL']['api_key'], 'fixture-deepl:fx')
        self.assertEqual(saved['configs']['OpenAI 兼容'], self.old['configs']['OpenAI 兼容'])
        self.assertEqual(saved['ui'], self.old['ui'])
        self.assertEqual(self.legacy.read_bytes(), original)
        self.assertNotIn('fixture-deepl', self.legacy.read_text(encoding='utf-8'))

    def test_user_file_is_authoritative_and_previous_copy_retained(self):
        self.primary.parent.mkdir()
        saved = dict(configs={'DeepL': dict(api_key='first:fx')}, ui=dict(engine='DeepL'))
        self.primary.write_text(json.dumps(saved), encoding='utf-8')
        tr._load_config()
        self.assertEqual(tr.get_ui_settings()['engine'], 'DeepL')
        self.assertEqual(tr.get_openai_profiles(), [], 'Do not resurrect profiles deleted from user config')
        tr.set_engine_config('DeepL', dict(api_key='second:fx'))
        previous = json.loads((self.primary.parent / 'config.previous.json').read_text(encoding='utf-8'))
        self.assertEqual(previous, saved)
        self.assertEqual(json.loads(self.primary.read_text(encoding='utf-8'))['configs']['DeepL']['api_key'], 'second:fx')

    def test_failed_atomic_save_preserves_file_and_memory(self):
        self.primary.parent.mkdir()
        self.primary.write_text(json.dumps(self.old), encoding='utf-8')
        tr._load_config()
        original = self.primary.read_bytes()
        with patch.object(tr.os, 'replace', side_effect=OSError('fixture failure')):
            with self.assertRaises(OSError):
                tr.set_engine_config('DeepL', dict(api_key='never-saved:fx'))
        self.assertEqual(self.primary.read_bytes(), original)
        self.assertNotIn('DeepL', tr._engine_configs)
        self.assertFalse(list(self.primary.parent.glob('.config-*.tmp')))

    def test_ui_updates_also_leave_legacy_project_file_untouched(self):
        original = self.legacy.read_bytes()
        tr._load_config()
        tr.set_ui_settings(dict(appearance_mode='dark'))
        self.assertEqual(self.legacy.read_bytes(), original)
        self.assertEqual(json.loads(self.primary.read_text(encoding='utf-8'))['ui']['appearance_mode'], 'dark')

    def test_existing_deepl_cache_key_survives_explicit_equivalent_endpoint(self):
        with patch.object(tr, '_cache_snapshot', return_value={}):
            first = tr.prepare_translation(['Hello'], engine='DeepL', _profile=dict(api_key='fixture:fx'))
            same = tr.prepare_translation(['Hello'], engine='DeepL', _profile=dict(api_key='fixture:fx', base_url=tr.DEEPL_FREE_URL))
            different = tr.prepare_translation(['Hello'], engine='DeepL', _profile=dict(api_key='fixture:fx', base_url=tr.DEEPL_PRO_URL))
        self.assertEqual(first['cache_prefix'], same['cache_prefix'])
        self.assertNotEqual(first['cache_prefix'], different['cache_prefix'])


class DeepLProtocolTests(TestCase):
    def setUp(self):
        self.key = 'fixture-deepl-secret:fx'
        self.cfg = dict(api_key=self.key, base_url=tr.DEEPL_FREE_URL)
        self.response = Response({'translations': [dict(text='你好', billed_characters=5)]})
        self.session = Mock(post=Mock(return_value=self.response))
        mock = patch.object(tr, '_get_http_session', return_value=self.session)
        mock.start()
        self.addCleanup(mock.stop)
        tr._translation_error_local.cancel_check = None

    def test_one_small_real_protocol_request_uses_free_and_chinese(self):
        ok, message = tr.test_deepl_connection(self.cfg)
        self.assertTrue(ok)
        self.assertIn('你好', message)
        self.assertIn('5', message)
        self.session.post.assert_called_once()
        call = self.session.post.call_args
        self.assertEqual(call.args[0], tr.DEEPL_FREE_URL)
        self.assertEqual(call.kwargs['json'], dict(text=['Hello'], source_lang='EN', target_lang='ZH-HANS', show_billed_characters=True))
        self.assertEqual(call.kwargs['headers']['Authorization'], 'DeepL-Auth-Key ' + self.key)
        self.assertFalse(call.kwargs['allow_redirects'])
        self.assertNotIn(self.key, message)

    def test_language_codes_auto_detection_and_existing_paid_config(self):
        self.assertEqual(tr.deepl_endpoint(), tr.DEEPL_FREE_URL)
        self.assertEqual(tr.deepl_endpoint(dict(api_key='legacy-pro')), tr.DEEPL_PRO_URL)
        for source, target, expected_source, expected_target in (
            ('zh-CN', 'zh-TW', 'ZH', 'ZH-HANT'), ('zh-TW', 'en', 'ZH', 'EN-US'),
            ('auto', 'pt', None, 'PT-PT'), ('fr', 'ja', 'FR', 'JA')):
            tr._deepl_translate_batch(['sample'], source, target, self.cfg)
            payload = self.session.post.call_args.kwargs['json']
            self.assertEqual(payload.get('source_lang'), expected_source)
            self.assertEqual(payload['target_lang'], expected_target)

    def test_official_errors_and_nested_messages_never_reveal_key(self):
        for status in (400, 403, 404, 413, 429, 456, 500, 503, 504, 529):
            with self.subTest(status=status):
                self.session.post.return_value = Response({'error': {'message': 'rejected ' + self.key}}, status=status)
                ok, message = tr.test_deepl_connection(self.cfg)
                self.assertFalse(ok)
                self.assertIn(str(status), message)
                self.assertNotIn(self.key, message)
        self.assertIn('服务限流', message)

    def test_missing_key_bad_address_and_oversized_payload_never_sent(self):
        self.assertFalse(tr.test_deepl_connection(dict(api_key=''))[0])
        self.assertFalse(tr.test_deepl_connection(dict(api_key=None))[0])
        for base in ('http://api-free.deepl.com', 'https://api-free.deepl.com.evil.example',
                     'https://api-free.deepl.com/v2/translate?key=fixture', 'https://other.example'):
            self.assertEqual(tr._deepl_translate_batch(['sample'], 'en', 'zh-CN', {**self.cfg, 'base_url': base}), [None])
        self.assertEqual(tr._deepl_translate_batch(['字' * 50000], 'en', 'zh-CN', self.cfg), [None])
        self.session.post.assert_not_called()

    def test_network_failure_stops_after_one_request_and_does_not_echo_exception(self):
        self.session.post.side_effect = tr.requests.exceptions.ProxyError('unsafe detail ' + self.key)
        ok, message = tr.test_deepl_connection(self.cfg)
        self.assertFalse(ok)
        self.assertIn('ProxyError', message)
        self.assertNotIn(self.key, message)
        self.session.post.assert_called_once()

    def test_missing_chinese_and_key_echo_are_rejected(self):
        for value in ('Hello', '你好 ' + self.key):
            self.session.post.return_value = Response({'translations': [dict(text=value)]})
            ok, message = tr.test_deepl_connection(self.cfg)
            self.assertFalse(ok)
            self.assertNotIn(self.key, message)


class DeepLDialogTests(TestCase):
    def setUp(self):
        self.root = app.ctk.CTk()
        self.root.withdraw()
        def close():
            for callback in self.root.tk.splitlist(self.root.tk.call('after', 'info')):
                self.root.tk.call('after', 'cancel', callback)
            self.root.destroy()
        self.addCleanup(close)
        mock = patch.object(app, 'get_engine_config', return_value={})
        mock.start()
        self.addCleanup(mock.stop)
        save = patch.object(app, 'set_engine_config')
        self.save = save.start()
        self.addCleanup(save.stop)
        self.dialog = app.DeepLConfigDialog(self.root)
        self.dialog.withdraw()
        self.root.update_idletasks()

    def test_mask_show_hide_and_default_free_save(self):
        entry = self.dialog._entries['api_key']
        self.assertEqual(entry.cget('show'), '*')
        self.dialog._secret_checks['api_key'].toggle()
        self.assertEqual(entry.cget('show'), '')
        self.dialog._secret_checks['api_key'].toggle()
        self.assertEqual(entry.cget('show'), '*')
        entry.insert(0, 'fixture-new:fx')
        self.assertEqual(self.dialog._endpoint.get(), tr.DEEPL_FREE_URL)
        self.dialog._confirm()
        self.save.assert_called_once_with('DeepL', dict(api_key='fixture-new:fx', base_url=tr.DEEPL_FREE_URL))

    def test_connection_uses_unsaved_values_without_persisting_them(self):
        self.dialog._entries['api_key'].insert(0, 'fixture-unsaved:fx')
        with patch.object(app, 'test_deepl_connection', return_value=(True, '你好，计费字符 5')) as probe, \
             patch.object(app.threading, 'Thread') as thread, \
             patch.object(self.dialog, 'after', side_effect=lambda _delay, fn, *args: fn(*args)):
            self.dialog._test_connection()
            self.assertEqual(self.dialog._save_btn.cget('state'), 'disabled')
            thread.call_args.kwargs['target']()
            self.assertEqual(self.dialog._save_btn.cget('state'), 'normal')
            self.assertIn('你好', self.dialog._test_status.cget('text'))
            self.assertEqual(probe.call_args.args[0]['api_key'], 'fixture-unsaved:fx')
        self.save.assert_not_called()

    def test_failed_save_keeps_dialog_open_with_clear_error(self):
        self.dialog._entries['api_key'].insert(0, 'fixture:fx')
        self.save.side_effect = OSError('fixture permission')
        with patch.object(app.messagebox, 'showerror') as error:
            self.dialog._confirm()
        self.assertTrue(self.dialog.winfo_exists())
        self.assertIsNone(self.dialog.result)
        error.assert_called_once()
