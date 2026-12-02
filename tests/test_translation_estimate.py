"""Synthetic populations and mocked provider usage; no paid or network calls."""

from pathlib import Path
import json
import re
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import app
import qa
import translator as tr
import translation_estimate as estimate
from translation_modes import mode_from_settings
from translation_project import Project
from test_translation_workflow import entry


class EstimateTests(TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / '.codex-tmp'
        fixture = tempfile.TemporaryDirectory(prefix='estimate-', dir=root)
        self.addCleanup(fixture.cleanup)
        self.cache = Path(fixture.name) / 'cache.sqlite3'
        self.profile = dict(api_key='mock', base_url='https://api.deepseek.com', model='mock-model')
        tr._translation_cache.clear()
        for key in ('cache_session', 'metrics', 'thinking', 'profile'):
            setattr(tr._translation_error_local, key, None)
        tr._translation_error_local.low_cost = False
        for target, value in (('_CACHE_PATH', str(self.cache)),
                              ('get_active_openai', Mock(side_effect=lambda: dict(self.profile)))):
            p = patch.object(tr, target, value)
            p.start()
            self.addCleanup(p.stop)
        self.requests = []
        network = patch.object(tr.requests, 'post', side_effect=self.respond)
        network.start()
        self.addCleanup(network.stop)

    def respond(self, _endpoint, **kwargs):
        payload = kwargs['json']
        self.requests.append(payload)
        user = payload['messages'][-1]['content']
        marker = '原文 / 初翻稿：\n' if '原文 / 初翻稿' in user else '待译条目：\n'
        rows = json.loads(user.split(marker)[-1])
        values = []
        for row in rows:
            original = row.get('text', row.get('draft', ''))
            tokens = ''.join(re.findall(r'__MC_KEEP_\d+__', original))
            values.append(dict(id=row['id'], translation='向导：译文' + tokens))
        response = Mock(status_code=200)
        response.json.return_value = dict(
            choices=[dict(message=dict(content=json.dumps(values)))],
            usage=dict(prompt_tokens=100 + len(user), completion_tokens=30 * len(rows),
                       prompt_cache_hit_tokens=40))
        return response

    @staticmethod
    def population(count, unique=None):
        texts, types, contexts = [], [], []
        for i in range(count):
            k = i % (unique or count)
            kind = ('sign', 'book', 'command', 'item_name')[k % 4]
            texts.append(f'Quest {k} ' + ('Long paragraph. ' * 35 if kind == 'book' else 'Go now.'))
            types.append(kind)
            contexts.append({'speaker': 'Guide'} if kind == 'command' else {})
        return texts, types, contexts

    def trial(self, count, unique=None, **kwargs):
        texts, types, contexts = self.population(count, unique)
        return estimate.prepare_trial(texts, text_types=types, contexts=contexts,
                                      project=Project(), engine='OpenAI 兼容', mode='standard', **kwargs)

    def test_dynamic_counts_and_type_length_dialogue_coverage(self):
        for size, expected in ((350, 19), (1000, 32), (15001, 60)):
            with self.subTest(size=size):
                trial = self.trial(size)
                self.assertEqual((trial['positions'], trial['unique'], trial['sample_count']),
                                 (size, size, expected))
                self.assertEqual(set(trial['groups']), set(trial['samples']))
                samples = [key for keys in trial['samples'].values() for key in keys]
                self.assertEqual(len(set(samples)), expected)
                self.assertEqual({key[1] for key in samples}, {'sign', 'book', 'command', 'item_name'})
                self.assertTrue(any(group[1] == 'long' for group in trial['samples']))
                self.assertTrue(any(group[2] == 'dialogue' for group in trial['samples']))
        self.assertFalse(self.requests)
        self.assertFalse(self.cache.exists(), 'Preview must not create a cache')

    def test_tiny_and_duplicate_populations_do_not_oversample(self):
        for missing, expected in ((0, 0), (1, 1), (7, 7), (8, 8), (20, 8), (400, 20)):
            self.assertEqual(estimate.sample_size(missing), expected)
        trial = self.trial(15600, unique=1000)
        self.assertEqual((trial['unique'], trial['sample_count']), (1000, 32))

    def test_cache_hits_not_sampled_and_preview_never_writes(self):
        texts, types, contexts = self.population(350)
        tr.batch_translate(texts[:250], text_types=types[:250], contexts=contexts[:250],
                           project=Project(), engine='OpenAI 兼容', mode='standard')
        before = self.cache.read_bytes()
        self.requests.clear()
        trial = self.trial(350)
        self.assertEqual((trial['cache_unique'], trial['missing'], trial['sample_count']), (250, 100, 10))
        self.assertFalse({k[0] for rows in trial['samples'].values() for k in rows} & set(texts[:250]))
        self.assertEqual(self.cache.read_bytes(), before)
        self.assertFalse(self.requests)

    def test_trial_valid_warnings_are_cached_and_formal_run_never_repays(self):
        trial = self.trial(350)
        result = estimate.run_trial(trial)
        self.assertEqual(len(result['reuse']), 19)
        self.assertTrue(result['report']['complete'])
        # Drop RAM cache too: successful trials must survive process restart.
        tr._translation_cache.clear()
        plan = tr.prepare_translation(trial['plan']['texts'], text_types=trial['plan']['text_types'],
                                      contexts=trial['plan']['contexts'], project=Project(),
                                      engine='OpenAI 兼容', mode='standard')
        self.assertEqual(plan['done'], 19)
        self.requests.clear()
        output = tr.batch_translate(plan['texts'], text_types=plan['text_types'], contexts=plan['contexts'],
                                    project=Project(), engine='OpenAI 兼容', mode='standard')
        self.assertTrue(all(output))
        sent = sum(len(json.loads(r['messages'][-1]['content'].split('待译条目：\n')[-1]))
                   for r in self.requests)
        self.assertEqual(sent, 350 - 19)

    def test_ignore_old_cache_still_reuses_this_trials_results(self):
        trial = self.trial(350, ignore_cache=True)
        outcome = estimate.run_trial(trial)
        self.requests.clear()
        plan = trial['plan']
        tr.batch_translate(plan['texts'], text_types=plan['text_types'], contexts=plan['contexts'],
                           project=Project(), engine='OpenAI 兼容', mode='standard', ignore_cache=True,
                           _reuse=outcome['reuse'])
        sent = sum(len(json.loads(r['messages'][-1]['content'].split('待译条目：\n')[-1]))
                   for r in self.requests)
        self.assertEqual(sent, 331)

    def test_presets_only_add_thinking_on_official_deepseek(self):
        for endpoint in ('https://api.deepseek.com', 'https://compatible.example/v1',
                         'https://api.deepseek.com.evil.example/v1'):
            self.profile['base_url'] = endpoint
            for mode, thinking, calls in (('economy', 'disabled', 1), ('standard', 'disabled', 1),
                                           ('fine', 'enabled', 2)):
                with self.subTest(endpoint=endpoint, mode=mode):
                    self.requests.clear()
                    result = tr.batch_translate(['Hello there'], engine='OpenAI 兼容', mode=mode,
                                                ignore_cache=True)
                    self.assertEqual(result, ['向导：译文'])
                    self.assertEqual(len(self.requests), calls)
                    for request in self.requests:
                        if endpoint == 'https://api.deepseek.com':
                            self.assertEqual(request['thinking'], {'type': thinking})
                        else:
                            self.assertNotIn('thinking', request)

    def test_standard_ignores_estimated_layout_and_latin_hints(self):
        self.assertFalse(qa.needs_review('Hi', '很长的告示牌内容确实超过字符估算了', 'sign', Project()))
        self.assertFalse(qa.needs_review('Try this command', '试试 /clear item', 'command', Project()))
        self.assertFalse(qa.needs_review('A label', '任务 NPC Example', 'item_name', Project()))
        self.assertTrue(qa.needs_review('Line one\nLine two', '只有一行', 'sign', Project()))
        project = Project(glossary=[{'source': 'Quest', 'target': '任务', 'locked': True}])
        self.assertTrue(qa.needs_review('Quest', '探索', 'title', project))
        self.assertTrue(qa.needs_review('Please open the door', 'Please open the door', 'book', Project()))
        self.assertFalse(qa.needs_review('minecraft:stone', 'minecraft:stone', 'item_name', Project()))
        trial = self.trial(1000)
        outcome = estimate.run_trial(trial)
        self.assertTrue(all(row['stats']['review_items'] == 0 for row in outcome['observed'].values()))

    def test_standard_reviews_only_the_actionable_entries(self):
        project = Project(glossary=[dict(source='Quest', target='任务', locked=True)])
        stats = {}
        result = tr.batch_translate(['Quest one', 'Something else'], text_types=['title', 'sign'],
                                    engine='OpenAI 兼容', mode='standard', project=project, stats=stats)
        self.assertTrue(all(result))
        self.assertEqual((stats['review_items'], len(self.requests)), (1, 2))
        review_rows = json.loads(self.requests[-1]['messages'][-1]['content'].split('原文 / 初翻稿：\n')[-1])
        self.assertEqual([row['original'] for row in review_rows], ['Quest one'])

    def test_stratified_usage_and_price_arithmetic(self):
        trial = self.trial(350)
        prices = dict(input=2, output=8, cached_input=0.2, currency='CNY')
        outcome = estimate.run_trial(trial, prices=prices)
        report = outcome['report']
        expected = {}
        for field in ('output_tokens',):
            expected[field] = round(sum(len(trial['groups'][g]) / row['sampled'] * row['stats'][field]
                                        for g, row in outcome['observed'].items()))
        self.assertEqual(report['tokens']['output_tokens'], expected['output_tokens'])
        tokens = report['tokens']
        bill = ((tokens['input_tokens'] - tokens['server_cached_tokens']) * 2 +
                tokens['server_cached_tokens'] * .2 + tokens['output_tokens'] * 8) / 1_000_000
        self.assertAlmostEqual(report['cost']['low'], bill)
        self.assertAlmostEqual(report['cost']['high'], bill)
        self.assertLessEqual(report['cost_range'][0], bill)
        self.assertGreaterEqual(report['cost_range'][1], bill)
        self.assertIn('规划参考', estimate.format_report(report))

    def test_fixed_prompt_is_budgeted_per_formal_batch_not_per_sample_item(self):
        trial = estimate.prepare_trial([f'Quest {i}' for i in range(100)], text_types=['title'] * 100,
                                       engine='OpenAI 兼容', project=Project(), mode='economy')
        group = next(iter(trial['groups']))
        usage = dict(prompt_tokens=500, completion_tokens=50, prompt_cache_hit_tokens=100)
        logs = [dict(phase='draft', attempt=1, usage=usage, prompt_characters=100,
                     payload_characters=80, elapsed_seconds=1) for _ in range(2)]
        stats = dict(input_tokens=1000, output_tokens=100, server_cached_tokens=200,
                     usage_field_responses={field: 2 for field in estimate.TOKEN_FIELDS},
                     requests=2, review_items=0, request_log=logs)
        observed = {group: dict(stats=stats, sampled=10, completed=10)}
        report = estimate.estimate(trial, observed,
                                   prices=dict(input=2, output=8, cached_input=.2, currency='CNY'))
        # Actual 1000 + variable 800*9 + fixed 100*10 future draft requests.
        self.assertEqual(report['tokens'], dict(input_tokens=9200, output_tokens=1000, server_cached_tokens=1200))
        self.assertEqual(report['requests'], 12)
        self.assertAlmostEqual(report['cost']['low'], .02424)

    def test_different_scales_trial_then_full_scheduling_with_no_duplicate_bill(self):
        results = []
        for size in (350, 1000, 15600):
            self.requests.clear()
            tr._translation_cache.clear()
            self.profile['model'] = f'scale-{size}'
            trial = self.trial(size)
            outcome = estimate.run_trial(trial, prices=dict(input=2, output=8, cached_input=.2, currency='CNY'))
            plan = trial['plan']
            self.requests.clear()
            stats = {}
            values = tr.batch_translate(plan['texts'], text_types=plan['text_types'], contexts=plan['contexts'],
                                        project=Project(), engine='OpenAI 兼容', mode='standard',
                                        _reuse=outcome['reuse'], stats=stats)
            self.assertTrue(all(values))
            self.assertEqual(stats['local_cache_positions'], trial['sample_count'])
            sent = sum(len(json.loads(r['messages'][-1]['content'].split('待译条目：\n')[-1]))
                       for r in self.requests)
            self.assertEqual(sent, size - trial['sample_count'])
            self.assertEqual(stats['review_items'], 0)
            combined = estimate.combine_run_stats(outcome['stats'], stats)
            self.assertEqual(combined['output_tokens'], size * 30)
            self.assertEqual(combined['requests'], outcome['stats']['requests'] + stats['requests'])
            self.assertEqual(outcome['report']['requests'], combined['requests'])
            self.assertGreater(outcome['report']['tokens']['input_tokens'], 0)
            results.append(dict(positions=size, sample=trial['sample_count'],
                                sample_draft_requests=trial['trial_draft_requests'],
                                formal_requests=stats['requests'], report=outcome['report']))
        self.scale_results = results

    def test_same_source_target_has_no_api_sample_or_fake_cache_hits(self):
        trial = self.trial(350, source='en', target='en')
        self.assertEqual((trial['missing'], trial['sample_count'], trial['cache_unique']), (0, 0, 0))
        self.assertEqual(trial['identity_positions'], 350)
        report = estimate.run_trial(trial)['report']
        self.assertEqual(report['tokens']['input_tokens'], 0)
        self.assertFalse(self.requests)

    def test_missing_usage_or_any_field_is_unknown_not_zero(self):
        original = self.respond
        def no_cache_usage(*args, **kwargs):
            response = original(*args, **kwargs)
            response.json.return_value['usage'].pop('prompt_cache_hit_tokens')
            return response
        with patch.object(tr.requests, 'post', side_effect=no_cache_usage):
            report = estimate.run_trial(self.trial(350))['report']
        self.assertIsNone(report['tokens']['server_cached_tokens'])
        self.assertIsNotNone(report['tokens']['input_tokens'])
        self.assertIsNone(report['cost'])
        def no_usage(*args, **kwargs):
            response = original(*args, **kwargs)
            response.json.return_value.pop('usage')
            return response
        with patch.object(tr.requests, 'post', side_effect=no_usage):
            report = estimate.run_trial(self.trial(350))['report']
        self.assertTrue(all(value is None for value in report['tokens'].values()))

    def test_price_validation_and_cache_discount_unknown(self):
        tokens = dict(input_tokens=1000, output_tokens=200, server_cached_tokens=400)
        bill = estimate.token_cost(tokens, dict(input=2, output=8, cached_input=.2, currency='CNY'))
        self.assertAlmostEqual(bill['low'], .00288)
        self.assertEqual(bill['low'], bill['high'])
        self.assertIsNone(estimate.token_cost(tokens, None))
        for value in ('NaN', 'inf', -1, 'bad'):
            self.assertIsNone(estimate.validate_pricing(dict(input=value, output=1, currency='CNY')))
        unknown = estimate.token_cost({**tokens, 'server_cached_tokens': None},
                                      dict(input=2, output=8, cached_input=.2, currency='CNY'))
        self.assertLess(unknown['low'], unknown['high'])

    def test_cancel_trial_retains_valid_results_and_caches_them(self):
        trial = self.trial(350)
        cancel = threading.Event()
        def cancel_after_first(*args):
            if args[0]:
                cancel.set()
        outcome = estimate.run_trial(trial, cancel_event=cancel, progress_callback=cancel_after_first)
        self.assertGreater(len(outcome['reuse']), 0)
        self.assertFalse(outcome['report']['complete'])
        for group, row in outcome['observed'].items():
            for local_index, reason in row['stats']['failures'].items():
                key = trial['samples'][group][local_index]
                index = trial['plan']['unique'][key][0]
                self.assertEqual(outcome['stats']['failures'][index], reason)
        tr._translation_cache.clear()
        resume = self.trial(350)
        self.assertEqual(resume['cache_unique'], len(outcome['reuse']))

    def test_cancel_formal_run_retains_trial_and_completed_work(self):
        trial = self.trial(350)
        outcome = estimate.run_trial(trial)
        cancel = threading.Event()
        def progress(done, total, preview):
            if done > len(outcome['reuse']):
                cancel.set()
        plan = trial['plan']
        values = tr.batch_translate(plan['texts'], text_types=plan['text_types'], contexts=plan['contexts'],
                                    project=Project(), engine='OpenAI 兼容', mode='standard',
                                    cancel_event=cancel, progress_callback=progress, _reuse=outcome['reuse'])
        self.assertGreater(sum(bool(v) for v in values), len(outcome['reuse']))
        self.assertTrue(all(values[plan['unique'][key][0]] for key in outcome['reuse']))
        self.requests.clear()
        values = tr.batch_translate(plan['texts'], text_types=plan['text_types'], contexts=plan['contexts'],
                                    project=Project(), engine='OpenAI 兼容', mode='standard',
                                    cancel_event=cancel, _reuse=outcome['reuse'])
        self.assertFalse(self.requests)
        self.assertEqual(sum(bool(v) for v in values), len(outcome['reuse']))

    def test_failed_route_stops_all_remaining_strata(self):
        with patch.object(tr.requests, 'post', side_effect=tr.requests.ConnectionError('offline')) as network:
            result = estimate.run_trial(self.trial(350))
        self.assertEqual(network.call_count, 1)
        self.assertFalse(result['report']['complete'])
        self.assertIsNone(result['report']['tokens']['input_tokens'])

    def test_legacy_preferences_remain_readable(self):
        self.assertEqual(mode_from_settings({}), 'standard')
        self.assertEqual(mode_from_settings({'review': False}), 'economy')
        self.assertEqual(mode_from_settings({'review': True}), 'fine')
        self.assertEqual(mode_from_settings({'review': True, 'review_only_issues': True}), 'standard')
        self.assertEqual(mode_from_settings({'translation_mode': 'standard', 'review': False}), 'standard')


class TrialGuiFlowTests(TestCase):
    def worker(self, decisions):
        rows = [entry('Original one'), entry('Original two', 'Entities[1].CustomName')]
        rows[1].translation = '已有人工译文'
        view = SimpleNamespace(project=None, _entries=rows, _entry_numbers={},
                               _trans_engine='OpenAI 兼容', _trial_requested=True, _translation_mode='standard',
                               _trial_prices=None, _trial_only=False, _cancel_event=threading.Event(),
                               _trans_start=time.time(), scan_result=SimpleNamespace(map_path='synthetic'),
                               _ask_batch_step=Mock(side_effect=decisions), _batch_complete=Mock())
        def after(_delay, function, *args):
            function(*args)
        view._after = after
        return view, rows

    def test_declining_first_confirmation_makes_no_api_call_or_translation_change(self):
        view, rows = self.worker([False])
        trial = dict(plan=dict(results=[None, None]), missing=2, positions=2, unique=2,
                     cache_unique=0, cache_positions=0, sample_count=2)
        with patch.object(app, 'prepare_trial', return_value=trial), \
             patch.object(app, 'run_trial') as run, patch.object(app, 'batch_translate') as formal, \
             patch.object(app, 'save_reviews'), patch.object(app, 'save_run_report'):
            app.TranslationTool._batch_worker(view, rows, [r.original_text for r in rows])
        run.assert_not_called()
        formal.assert_not_called()
        self.assertEqual(rows[1].translation, '已有人工译文')

    def test_declining_formal_translation_persists_and_applies_trial(self):
        view, rows = self.worker([True, False])
        trial = dict(plan=dict(results=[None, None]), missing=2, positions=2, unique=2,
                     cache_unique=0, cache_positions=0, sample_count=2)
        report = dict(complete=True)
        outcome = dict(translations=['试译成果', None], reuse={}, report=report)
        with patch.object(app, 'prepare_trial', return_value=trial), \
             patch.object(app, 'run_trial', return_value=outcome), \
             patch.object(app, 'format_report', return_value='模拟估算'), \
             patch.object(app, 'batch_translate') as formal, patch.object(app, 'save_reviews') as save, \
             patch.object(app, 'save_run_report'):
            app.TranslationTool._batch_worker(view, rows, [r.original_text for r in rows])
        formal.assert_not_called()
        self.assertEqual(rows[0].translation, '试译成果')
        self.assertEqual(rows[1].translation, '已有人工译文')
        self.assertTrue(save.called)
        self.assertTrue(view._trial_only)

    def test_mode_and_price_dialog_confirm_without_any_config_or_api_write(self):
        root = app.ctk.CTk()
        root.withdraw()
        root.project = Project()
        root._entries = [entry(f"Text {i}") for i in range(350)]
        root._filtered_entries = root._entries[:]
        def destroy():
            for callback in root.tk.splitlist(root.tk.call('after', 'info')):
                root.tk.call('after', 'cancel', callback)
            root.destroy()
        self.addCleanup(destroy)
        profile = dict(model='mock-model', base_url='https://api.deepseek.com')
        with patch.object(app, 'get_ui_settings', return_value={'engine': 'OpenAI 兼容'}), \
             patch.object(app, 'get_openai_profiles', return_value=['mock']), \
             patch.object(app, 'get_active_openai_name', return_value='mock'), \
             patch.object(app, 'get_openai_profile', return_value=profile), \
             patch.object(app, 'set_ui_settings') as save:
            dialog = app.BatchTranslateDialog(root, total=350, untranslated=350)
            dialog.withdraw()
            root.update_idletasks()
            self.assertEqual(dialog._mode.get(), '标准模式')
            self.assertLessEqual(dialog.winfo_height(), dialog.winfo_screenheight())
            self.assertEqual(dialog._price_entries['input'].cget('state'), 'disabled')
            dialog._price_source.set('自定义价格')
            dialog._change_price_fields()
            self.assertEqual(dialog._price_entries['input'].cget('state'), 'normal')
            dialog._mode.set('经济模式')
            dialog._cost_trial.set(True)
            for key, value in (('input', '2'), ('output', '8'), ('cached_input', '.2')):
                dialog._price_entries[key].insert(0, value)
            dialog._confirm()
        self.assertEqual(dialog.result['mode'], 'economy')
        self.assertFalse(dialog.result['review'])
        self.assertTrue(dialog.result['cost_trial'])
        self.assertEqual(dialog.result['prices'], dict(input=2, output=8, cached_input=.2, currency='CNY'))
        self.assertEqual(save.call_args.args[0]['translation_mode'], 'economy')
