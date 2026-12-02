"""Offline tariff, holiday, receipt and configuration regressions."""

from copy import deepcopy
from datetime import datetime, timezone
import json
from unittest import TestCase
from unittest.mock import Mock, patch

import app
import translation_estimate as cost
from translation_stats import TranslationStats
from test_translation_workflow import entry


def moment(day='2026-11-30', hour=10, minute=0):
    return datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=cost.BEIJING)


def tariff(kind='flash', period='auto'):
    return dict(kind=kind, period=period, rates=deepcopy(cost.DEFAULT_PRICE_TEMPLATES[kind]))


def request(start, tokens=None, *, stage=None, duration=1):
    row = dict(started_at=start.timestamp(), finished_at=start.timestamp() + duration,
               elapsed_seconds=duration, phase='draft', attempt=1,
               usage=tokens or dict(prompt_tokens=1_000_000, completion_tokens=100_000, prompt_cache_hit_tokens=200_000))
    if stage:
        row['stage'] = stage
    return row


class TariffTests(TestCase):
    def setUp(self):
        calendar = patch.object(cost, 'calendar_workday',
                                side_effect=lambda date: date.weekday() < 5 and date.isoformat() != '2026-10-01')
        calendar.start()
        self.addCleanup(calendar.stop)
        self.tokens = dict(input_tokens=1_000_000, output_tokens=100_000, server_cached_tokens=200_000)

    def test_user_supplied_all_four_prices_and_model_aliases(self):
        for model, kind in (('deepseek-flash', 'flash'), ('deepseek-v4-flash', 'flash'),
                             ('deepseek-pro', 'pro'), ('deepseek-v4-pro', 'pro')):
            with self.subTest(model=model):
                self.assertEqual(cost.default_billing(dict(base_url='https://api.deepseek.com/v1', model=model))['kind'], kind)
        for kind, band, amount in (('flash', 'idle', 1.204), ('flash', 'peak', 2.408),
                                    ('pro', 'idle', 4.98), ('pro', 'peak', 9.96)):
            result = cost.pricing_cost(self.tokens, tariff(kind, band))
            self.assertAlmostEqual(result['low'], amount)
            self.assertEqual(result['low'], result['high'])
            self.assertEqual(result['currency'], 'CNY')

    def test_no_automatic_flash_price_for_other_provider_or_unknown_model(self):
        for profile in (dict(base_url='https://compatible.example/v1', model='deepseek-flash'),
                        dict(base_url='https://api.deepseek.com', model='other-model')):
            self.assertEqual(cost.default_billing(profile)['kind'], 'tokens')

    def test_legacy_custom_and_token_choices_preserved_without_mutation(self):
        profile = dict(base_url='https://api.deepseek.com', model='deepseek-flash')
        legacy = dict(input=5, output=9, cached_input=1, currency='USD')
        before = deepcopy(legacy)
        settings = cost.default_billing(profile, legacy)
        self.assertEqual(settings['kind'], 'custom')
        self.assertEqual(settings['custom'], before)
        settings['custom']['input'] = 99
        self.assertEqual(legacy, before)
        self.assertEqual(cost.default_billing(profile, {})['kind'], 'tokens')
        self.assertIsNone(cost.pricing_cost(self.tokens, dict(kind='tokens')))

    def test_boundaries_are_end_exclusive_and_beijing_time(self):
        for hour, minute, expected in ((8, 59, 'idle'), (9, 0, 'peak'), (11, 59, 'peak'),
                                        (12, 0, 'idle'), (13, 59, 'idle'), (14, 0, 'peak'),
                                        (17, 59, 'peak'), (18, 0, 'idle')):
            with self.subTest(hour=hour, minute=minute):
                self.assertEqual(cost.billing_periods(moment(hour=hour, minute=minute))[0], [expected])
        self.assertEqual(cost.billing_periods(datetime(2026, 11, 30, 1, tzinfo=timezone.utc))[0], ['peak'])
        self.assertEqual(cost.billing_periods(datetime(2026, 11, 30, 9))[0], ['peak'])

    def test_holidays_and_weekends_are_idle(self):
        self.assertEqual(cost.billing_periods(moment('2026-10-01'))[0], ['idle'])
        self.assertEqual(cost.billing_periods(moment('2026-11-28'))[0], ['idle'])

    def test_missing_calendar_unknown_year_and_unknown_duration_give_range(self):
        with patch.object(cost, 'calendar_workday', None):
            self.assertEqual(cost.billing_periods(moment())[0], ['idle', 'peak'])
            self.assertEqual(cost.billing_periods(moment(hour=20), 30)[0], ['idle'])
            result = cost.pricing_cost(self.tokens, tariff(), when=moment())
            self.assertAlmostEqual(result['low'], 1.204)
            self.assertAlmostEqual(result['high'], 2.408)
        with patch.object(cost, 'calendar_workday', side_effect=NotImplementedError('unsupported year')):
            self.assertEqual(cost.billing_periods(moment('2099-01-01'))[0], ['idle', 'peak'])
        self.assertEqual(cost.billing_periods(moment(hour=20), None)[0], ['idle', 'peak'])

    def test_cross_period_lunch_and_midnight_use_ranges(self):
        for hour, minute, seconds in ((8, 59, 120), (11, 59, 120), (13, 59, 120), (17, 59, 120)):
            self.assertEqual(cost.billing_periods(moment(hour=hour, minute=minute), seconds)[0], ['idle', 'peak'])
        self.assertEqual(cost.billing_periods(moment('2026-11-29', 23), 11 * 3600)[0], ['idle', 'peak'])
        self.assertEqual(cost.billing_periods(moment(hour=12), 3600)[0], ['idle'])

    def test_manual_period_overrides_unknown_calendar_and_crossing(self):
        with patch.object(cost, 'calendar_workday', None):
            for band, amount in (('idle', 1.204), ('peak', 2.408)):
                result = cost.pricing_cost(self.tokens, tariff(period=band), when=moment(), duration_seconds=None)
                self.assertEqual(result['low'], result['high'])
                self.assertAlmostEqual(result['low'], amount)

    def test_custom_prices_and_currency_are_fixed_across_periods(self):
        custom = dict(input=2, output=8, cached_input=.2, currency='USD')
        a = cost.pricing_cost(self.tokens, custom, when=moment(), duration_seconds=None)
        b = cost.pricing_cost(self.tokens, custom, when=moment(hour=22), duration_seconds=90000)
        self.assertEqual(a, b)
        self.assertEqual(a['currency'], 'USD')
        self.assertAlmostEqual(a['low'], 2.44)

    def test_template_changes_do_not_mutate_defaults_and_bad_currency_is_rejected(self):
        prices = tariff()
        prices['rates']['idle']['input'] = 5
        result = cost.pricing_cost(self.tokens, prices, when=moment(hour=8))
        self.assertAlmostEqual(result['low'], 4.404)
        self.assertEqual(cost.DEFAULT_PRICE_TEMPLATES['flash']['idle']['input'], 1)
        prices['rates']['peak']['currency'] = 'USD'
        self.assertIsNone(cost.pricing_cost(self.tokens, prices, when=moment(hour=8), duration_seconds=7200))

    def test_service_cached_tokens_are_subtracted_from_input_exactly_once(self):
        no_cache = cost.pricing_cost({**self.tokens, 'server_cached_tokens': 0}, tariff(period='idle'))
        self.assertAlmostEqual(no_cache['low'], 1.4)
        all_cache = cost.pricing_cost({**self.tokens, 'server_cached_tokens': 1_000_000}, tariff(period='idle'))
        self.assertAlmostEqual(all_cache['low'], .42)
        missing = cost.pricing_cost({**self.tokens, 'server_cached_tokens': None}, tariff(period='idle'))
        self.assertAlmostEqual(missing['low'], .42)
        self.assertAlmostEqual(missing['high'], 1.4)

    def test_request_receipt_uses_each_requests_own_time_and_preserves_trial_stage(self):
        trial_usage = dict(prompt_tokens=100_000, completion_tokens=10_000, prompt_cache_hit_tokens=20_000)
        formal_usage = dict(prompt_tokens=900_000, completion_tokens=90_000, prompt_cache_hit_tokens=180_000)
        logs = [request(moment(hour=8), trial_usage, stage='trial'), request(moment(hour=10), formal_usage)]
        actual = cost.format_actual_costs(dict(requests=2, request_log=logs), tariff())
        self.assertAlmostEqual(actual['trial']['low'], .1204)
        self.assertAlmostEqual(actual['actual_task']['low'], 2.2876)
        self.assertEqual(actual['actual_task']['low'], actual['actual_task']['high'])
        self.assertNotAlmostEqual(actual['actual_task']['low'], 2.408)

    def test_crossing_request_and_legacy_timestamps_are_uncertain(self):
        row = request(moment(hour=8, minute=59), duration=120)
        receipt = cost.request_cost(dict(requests=1, request_log=[row]), tariff())
        self.assertAlmostEqual(receipt['low'], 1.204)
        self.assertAlmostEqual(receipt['high'], 2.408)
        row.pop('started_at')
        row.pop('finished_at')
        receipt = cost.request_cost(dict(requests=1, request_log=[row]), tariff())
        self.assertLess(receipt['low'], receipt['high'])

    def test_local_cache_does_not_incur_api_charges_or_multiply_positions(self):
        stats = dict(positions=15000, local_cache_positions=15000, requests=0, request_log=[])
        receipt = cost.request_cost(stats, tariff())
        self.assertEqual((receipt['low'], receipt['high']), (0, 0))
        stats.update(requests=1, request_log=[request(moment())])
        self.assertAlmostEqual(cost.request_cost(stats, tariff())['low'], 2.408)

    def test_missing_usage_failed_retry_or_missing_request_log_not_claimed_free(self):
        row = request(moment())
        missing = deepcopy(row)
        missing.pop('usage')
        self.assertIsNone(cost.request_cost(dict(requests=2, request_log=[missing, row]), tariff()))
        self.assertIsNone(cost.request_cost(dict(requests=2, request_log=[row]), tariff()))
        row['usage'].pop('completion_tokens')
        self.assertIsNone(cost.request_cost(dict(requests=1, request_log=[row]), tariff()))

    def test_normalized_usage_and_request_stats_keep_unknown_fields(self):
        stats = TranslationStats(1)
        stats.response(dict(usage=dict(prompt_tokens=100, completion_tokens=30,
                                       prompt_tokens_details=dict(cached_tokens=50))))
        value = stats.snapshot()
        self.assertEqual((value['input_tokens'], value['server_cached_tokens']), (100, 50))
        self.assertIsNone(value['reasoning_tokens'])

    def test_forecast_separates_trial_remaining_total_in_cross_period_case(self):
        from test_translation_estimate import EstimateTests
        fixture = EstimateTests('test_fixed_prompt_is_budgeted_per_formal_batch_not_per_sample_item')
        fixture.setUp()
        try:
            trial = cost.prepare_trial([f'Quest {i}' for i in range(100)], text_types=['title'] * 100,
                                       engine='OpenAI 兼容', mode='economy')
            group = next(iter(trial['groups']))
            usage = dict(prompt_tokens=500, completion_tokens=50, prompt_cache_hit_tokens=100)
            logs = [request(moment(hour=8, minute=58), usage, duration=1) for _ in range(2)]
            for row in logs:
                row.update(prompt_characters=100, payload_characters=80)
            stats = dict(input_tokens=1000, output_tokens=100, server_cached_tokens=200,
                         usage_field_responses={field: 2 for field in cost.TOKEN_FIELDS},
                         requests=2, review_items=0, request_log=logs)
            report = cost.estimate(trial, {group: dict(stats=stats, sampled=10, completed=10)},
                                   prices=tariff(), when=moment(hour=8, minute=59).replace(second=50))
        finally:
            fixture.doCleanups()
        billing = report['billing']
        self.assertAlmostEqual(billing['trial']['low'], .001204)
        self.assertAlmostEqual(billing['remaining']['low'], .01082)
        self.assertAlmostEqual(billing['remaining']['high'], .02164)
        self.assertAlmostEqual(billing['total']['low'], .012024)
        self.assertAlmostEqual(billing['total']['high'], .022844)
        text = cost.format_report(report)
        self.assertIn('试译费用', text)
        self.assertIn('预计剩余费用', text)
        self.assertIn('预计总费用', text)


class RealCalendarTests(TestCase):
    def test_installed_calendar_holiday_makeup_workday_and_year_limit(self):
        if cost.calendar_workday is None:
            self.skipTest('Optional holiday dependency unavailable; fallback covered separately')
        self.assertEqual(cost.billing_periods(moment('2026-10-01'))[0], ['idle'])
        self.assertEqual(cost.billing_periods(moment('2026-10-10'))[0], ['peak'])
        self.assertEqual(cost.billing_periods(moment('2099-01-01'))[0], ['idle', 'peak'])


class PricingDialogTests(TestCase):
    def open_dialog(self, prefs=None, model='deepseek-flash'):
        root = app.ctk.CTk()
        root.withdraw()
        root.project = None
        root._entries = [entry(f"Text {i}") for i in range(350)]
        root._filtered_entries = root._entries[:]
        def close():
            for callback in root.tk.splitlist(root.tk.call('after', 'info')):
                root.tk.call('after', 'cancel', callback)
            root.destroy()
        self.addCleanup(close)
        settings = {'engine': 'OpenAI 兼容', **(prefs or {})}
        profile = dict(model=model, base_url='https://api.deepseek.com')
        for name, value in (('get_ui_settings', settings), ('get_openai_profiles', ['mock']),
                            ('get_active_openai_name', 'mock'), ('get_openai_profile', profile)):
            mock = patch.object(app, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        save = patch.object(app, 'set_ui_settings')
        self.save = save.start()
        self.addCleanup(save.stop)
        dialog = app.BatchTranslateDialog(root, total=350, untranslated=350)
        dialog.withdraw()
        root.update_idletasks()
        return dialog, settings

    def test_flash_default_aliases_and_manual_peak_fields(self):
        dialog, _ = self.open_dialog(model='deepseek-v4-flash')
        self.assertEqual(dialog._price_source.get(), 'DeepSeek Flash')
        self.assertEqual(float(dialog._price_entries['input'].get()), 1)
        dialog._billing_period.set(cost.BILLING_PERIODS['peak'])
        dialog._change_billing_period()
        self.assertEqual(float(dialog._price_entries['input'].get()), 2)
        dialog._confirm()
        self.assertEqual(dialog.result['prices']['period'], 'peak')
        self.assertEqual(dialog.result['prices']['rates']['idle']['cached_input'], .02)

    def test_modify_both_bands_restore_current_template_and_persist_without_erasing_legacy(self):
        key = json.dumps(['https://api.deepseek.com', 'deepseek-flash'], ensure_ascii=False)
        legacy = {key: dict(input=7, output=8, cached_input=.5, currency='USD')}
        dialog, settings = self.open_dialog({'estimate_prices': deepcopy(legacy), 'unrelated_setting': 'keep'})
        self.assertEqual(dialog._price_source.get(), '自定义价格')
        self.assertEqual(dialog._price_entries['currency'].get(), 'USD')
        dialog._price_source.set('DeepSeek Flash')
        dialog._change_price_fields()
        field = dialog._price_entries['input']
        field.delete(0, 'end')
        field.insert(0, '3')
        dialog._edit_price_period.set('高峰')
        dialog._change_price_fields()
        field.delete(0, 'end')
        field.insert(0, '6')
        dialog._price_source.set('DeepSeek Pro')
        dialog._change_price_fields()
        dialog._restore_price_defaults()
        self.assertEqual(float(dialog._price_templates['flash']['idle']['input']), 3)
        dialog._price_source.set('DeepSeek Flash')
        dialog._change_price_fields()
        dialog._restore_price_defaults()
        self.assertEqual(float(dialog._price_templates['flash']['idle']['input']), 1)
        self.assertEqual(float(dialog._price_templates['flash']['peak']['input']), 2)
        dialog._confirm()
        saved = self.save.call_args.args[0]
        self.assertEqual(settings['estimate_prices'], legacy)
        self.assertNotIn('estimate_prices', saved)
        self.assertIn('deepseek_price_templates', saved)
        self.assertEqual(saved['estimate_billing'][key]['kind'], 'flash')

    def test_token_only_selection_and_saved_billing_take_precedence(self):
        key = json.dumps(['https://api.deepseek.com', 'deepseek-flash'], ensure_ascii=False)
        prefs = dict(estimate_billing={key: dict(kind='tokens', period='auto')},
                     estimate_prices={key: dict(input=7, output=8, currency='USD')})
        dialog, _ = self.open_dialog(prefs)
        self.assertEqual(dialog._price_source.get(), '仅统计 Token')
        self.assertEqual(dialog._price_entries['input'].cget('state'), 'disabled')
        dialog._confirm()
        self.assertIsNone(dialog.result['prices'])

    def test_edited_template_prices_are_kept_on_reopen(self):
        templates = deepcopy(cost.DEFAULT_PRICE_TEMPLATES)
        templates['flash']['idle']['input'] = 3
        dialog, _ = self.open_dialog(dict(deepseek_price_templates=templates))
        self.assertEqual(float(dialog._price_entries['input'].get()), 3)
        dialog._confirm()
        self.assertEqual(dialog.result['prices']['rates']['idle']['input'], 3)

    def test_token_only_does_not_require_fixing_unused_invalid_price_edits(self):
        dialog, _ = self.open_dialog()
        dialog._price_entries['input'].delete(0, 'end')
        dialog._price_entries['input'].insert(0, 'invalid')
        dialog._price_source.set('仅统计 Token')
        dialog._change_price_fields()
        with patch.object(app.messagebox, 'showwarning') as warning:
            dialog._confirm()
        warning.assert_not_called()
        self.assertIsNone(dialog.result['prices'])
        self.assertEqual(self.save.call_args.args[0]['deepseek_price_templates']['flash']['idle']['input'], 1)
