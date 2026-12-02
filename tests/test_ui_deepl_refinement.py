"""First-display geometry, native menu tips and provider-reported DeepL usage."""

from collections import OrderedDict
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import threading
import tkinter as tk
from unittest import TestCase
from unittest.mock import Mock, patch

import app
import translator as tr
import ui_layout
from models import ScanResult
from test_engine_audit import Response
from test_translation_workflow import entry
from translation_estimate import combine_run_stats, format_actual_costs
from translation_stats import TranslationStats


class DeepLUsageTests(TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory(
            prefix='deepl-usage-', dir=Path(__file__).resolve().parents[1] / '.codex-tmp'))
        stack.enter_context(patch.object(tr, '_CACHE_PATH', str(Path(folder) / 'cache.sqlite3')))
        stack.enter_context(patch.object(tr, '_translation_cache', OrderedDict()))
        stack.enter_context(patch.object(tr, 'get_engine_config', return_value={
            'api_key': 'fixture-secret:fx', 'base_url': tr.DEEPL_FREE_URL,
        }))
        self.session = Mock(post=Mock(side_effect=self.response))
        stack.enter_context(patch.object(tr, '_get_http_session', return_value=self.session))
        self.count = 137  # Deliberately differs from input length: only trust the provider.
        for name in ('metrics', 'cache_session', 'cancel_check'):
            setattr(tr._translation_error_local, name, None)

    def response(self, _url, **options):
        self.assertTrue(options['json']['show_billed_characters'])
        rows = [dict(text='合成译文') for _ in options['json']['text']]
        if self.count is not None:
            for row in rows:
                row['billed_characters'] = self.count
        return Response({'translations': rows})

    def translate(self, texts, **options):
        stats = {}
        values = tr.batch_translate(texts, engine='DeepL', source='auto', stats=stats, **options)
        return values, stats

    def test_186_positions_record_actual_http_calls_and_provider_characters(self):
        texts = [f'Scene {i}' for i in range(186)]
        values, stats = self.translate(texts)
        self.assertEqual(len([v for v in values if v]), 186)
        self.assertEqual(stats['requests'], 20)  # One probe + nineteen batches.
        self.assertEqual(stats['requests'], self.session.post.call_count)
        self.assertEqual(stats['billed_characters'], 186 * 137)
        self.assertTrue(stats['billed_characters_complete'])
        self.assertFalse(stats['token_metrics_applicable'])
        self.assertEqual(stats['retries'], 0)
        for field in ('input_tokens', 'output_tokens', 'server_cached_tokens', 'reasoning_tokens'):
            self.assertIsNone(stats[field])
        self.assertEqual(len(stats['request_log']), 20)
        self.assertNotIn('fixture-secret', json.dumps(stats))
        self.assertNotIn('Scene 0', json.dumps(stats))
        again, cached = self.translate(texts)
        self.assertEqual(values, again)
        self.assertEqual(cached['local_cache_positions'], 186)
        self.assertEqual((cached['requests'], cached['billed_characters']), (0, 0))
        self.assertEqual(self.session.post.call_count, 20)

    def test_missing_or_invalid_billing_fields_remain_unknown(self):
        for count in (None, -1, True, 1.5, '5'):
            with self.subTest(count=count):
                self.count = count
                values, stats = self.translate(['Hello'], ignore_cache=True)
                self.assertTrue(values[0])
                self.assertEqual(stats['requests'], 1)
                self.assertIsNone(stats['billed_characters'])
                self.assertFalse(stats['billed_characters_complete'])

    def test_partial_billing_preserves_observed_sum_and_marks_it_incomplete(self):
        def response(url, **options):
            value = self.response(url, **options)
            self.count = None
            return value
        self.count = 17
        self.session.post.side_effect = response
        with patch.object(tr, 'BATCH_SIZE', 1):
            values, stats = self.translate(['First', 'Second'], ignore_cache=True)
        self.assertTrue(all(values))
        self.assertEqual(stats['requests'], 2)
        self.assertEqual(stats['billed_character_responses'], 1)
        self.assertEqual(stats['billed_characters'], 17)
        self.assertFalse(stats['billed_characters_complete'])

    def test_rejected_and_network_requests_are_counted_per_attempt_without_fake_billing(self):
        for outcome in (Response({}, status=403), tr.requests.Timeout('fixture error')):
            with self.subTest(outcome=type(outcome).__name__):
                self.session.post.reset_mock()
                attempts = 4 if isinstance(outcome, tr.requests.Timeout) else 1
                self.session.post.side_effect = [outcome] * attempts
                with patch.object(tr, '_wait_for_retry', return_value=True), patch.object(tr, '_DeepLPolicy', return_value=None):
                    values, stats = self.translate(['Hello', 'World'], ignore_cache=True)
                self.assertEqual(values, [None, None])
                self.assertEqual((stats['requests'], stats['retries']), (attempts, attempts-1))
                self.assertIsNone(stats['billed_characters'])
                self.assertEqual(self.session.post.call_count, attempts)

    def test_cancel_after_probe_counts_only_the_request_actually_sent(self):
        cancel = threading.Event()
        def response(url, **options):
            result = self.response(url, **options)
            cancel.set()
            return result
        self.session.post.side_effect = response
        values, stats = self.translate(['First', 'Second', 'Third'], cancel_event=cancel)
        self.assertEqual(sum(bool(v) for v in values), 1)
        self.assertEqual((stats['requests'], stats['billed_characters']), (1, 137))
        self.assertTrue(stats['billed_characters_complete'])

    def test_local_validation_does_not_count_an_http_request(self):
        with patch.object(tr, 'get_engine_config', return_value={'api_key': ''}):
            _, stats = self.translate(['Hello'], ignore_cache=True)
        self.assertEqual((stats['requests'], stats['billed_characters']), (0, 0))
        self.session.post.assert_not_called()

    def test_combined_stats_preserve_partial_characters_and_never_use_token_prices(self):
        first, second = TranslationStats(1, 'DeepL'), TranslationStats(1, 'DeepL')
        first.add(requests=1)
        first.deepl_response(37)
        second.add(requests=1)
        combined = combine_run_stats(first.snapshot(), second.snapshot())
        self.assertEqual((combined['requests'], combined['billed_characters']), (2, 37))
        self.assertFalse(combined['billed_characters_complete'])
        self.assertIsNone(combined['usage_complete'])
        self.assertEqual(format_actual_costs(combined, dict(input=1, output=2, currency='USD')),
                         dict(trial=None, actual_task=None))


class TranslationOptionsLayoutTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        for name, value in (('get_ui_settings', {'engine': 'DeepL'}),
                            ('get_openai_profiles', []), ('get_active_openai_name', None),
                            ('get_engine_config', {})):
            stack.enter_context(patch.object(app, name, return_value=value))
        self.save = stack.enter_context(patch.object(app, 'set_ui_settings'))
        self.save_engine = stack.enter_context(patch.object(app, 'set_engine_config'))
        try:
            self.root = app.TranslationTool()
        except tk.TclError as exc:
            self.skipTest(f'Tk desktop unavailable: {exc}')
        self.addCleanup(self.close)

    def close(self):
        app.ctk.set_widget_scaling(1)
        app.ctk.set_window_scaling(1)
        for callback in self.root.tk.splitlist(self.root.tk.call('after', 'info')):
            self.root.tk.call('after', 'cancel', callback)
        self.root.destroy()

    def test_first_map_and_resize_keep_canvas_content_and_region_aligned_at_three_scales(self):
        for scale in (1, 1.25, 1.5):
            with self.subTest(scale=scale):
                app.ctk.set_widget_scaling(scale)
                app.ctk.set_window_scaling(scale)
                dialog = app.BatchTranslateDialog(self.root, 0, 0)
                body, observations = dialog._body, []
                canvas = body._parent_canvas
                canvas.bind('<Map>', lambda _e: observations.append(
                    (canvas.winfo_width(), body.winfo_width())), add='+')
                with patch.object(canvas, 'yview_moveto') as scroll, \
                     patch.object(canvas, 'yview_scroll') as wheel:
                    self.root.update()
                    if not canvas.winfo_viewable():
                        canvas.wait_visibility()
                    self.root.update_idletasks()
                    for size in ('460x735', '400x570'):
                        dialog.geometry(size)
                        self.root.update()
                        if not canvas.winfo_viewable():
                            canvas.wait_visibility()
                        self.root.update_idletasks()
                        width = canvas.winfo_width()
                        self.assertEqual(body.winfo_width(), width)
                        self.assertEqual(canvas.itemcget(body._create_window_id, 'width'), str(width))
                        region = tuple(map(float, canvas.cget('scrollregion').split()))
                        self.assertEqual(region[:3], (0, 0, width))
                        center = (dialog._counts_label.winfo_rootx() + dialog._counts_label.winfo_width() / 2)
                        self.assertLessEqual(abs(center - (canvas.winfo_rootx() + width / 2)), 2)
                    scroll.assert_not_called()
                    wheel.assert_not_called()
                self.assertTrue(all(viewport == content for viewport, content in observations))
                dialog.destroy()

    def test_fine_mode_tip_is_only_shown_for_the_hovered_dropdown_entry(self):
        dialog = app.BatchTranslateDialog(self.root, 0, 0)
        self.assertFalse(hasattr(dialog, '_mode_hint'))
        self.root.update()
        menu, tip = dialog._mode_menu._dropdown_menu, dialog._mode_tooltip
        original = dialog._mode.get()
        menu.activate(2)
        point = (108, 100 + menu.yposition(2) + 5)
        with patch.object(ui_layout, '_menu_bounds', return_value=(100, 100, 400, 300)), \
             patch.object(menu, 'winfo_pointerxy', return_value=point):
            tip._select()
            self.assertIsNotNone(tip._after_id)
            menu.after_cancel(tip._after_id)
            tip._show()
            self.assertIsNotNone(tip.window)
            self.assertEqual(dialog._mode.get(), original, 'Hovering must not change the selection')
            menu.activate(1)
            tip._select()
            self.assertIsNone(tip.window)
            self.assertIsNone(tip._after_id)
        self.assertIsNone(tip.window)
        self.save.assert_not_called()

    def test_deepl_editor_omits_storage_and_legacy_implementation_copy(self):
        dialog = app.DeepLConfigDialog(self.root)
        def labels(widget):
            result = [widget.cget('text')] if isinstance(widget, app.ctk.CTkLabel) else []
            for child in widget.winfo_children():
                result.extend(labels(child))
            return result
        text = '\n'.join(labels(dialog))
        for internal in ('保存位置', '旧项目', 'config.json', 'AppData', '兼容读取'):
            self.assertNotIn(internal, text)
        self.assertIn('API Key', text)
        self.assertIsNotNone(dialog._test_btn)
        self.save_engine.assert_not_called()

    def test_deepl_completion_shows_characters_and_marks_tokens_inapplicable(self):
        row = entry('Synthetic text')
        self.root._entries = [row]
        self.root._entry_numbers = {id(row): 1}
        self.root.scan_result = ScanResult('Synthetic', '.', entries=[row])
        stats = TranslationStats(1, 'DeepL')
        stats.add(requests=2)
        stats.deepl_response(37)
        self.root._batch_stats = stats.snapshot()
        self.root._batch_stats['billing_actual'] = dict(trial=None, actual_task=None)
        self.root._trans_error = ''
        with patch.object(app.messagebox, 'showinfo') as notice:
            self.root._batch_complete(1, 0, 1)
        message = notice.call_args.args[1]
        for text in ('API 请求 2', '计费字符 37（仅已返回部分', 'Token：不适用', '费用：未知'):
            self.assertIn(text, message)
        self.assertNotIn('输入 Token', message)
        self.assertNotIn('usage 完整', message)
