"""Focused mocked DeepL recovery/usage and offline format repair regressions."""
from contextlib import ExitStack
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import threading
from unittest import TestCase
from unittest.mock import Mock,patch
import app
import translator as tr
from translation_stats import TranslationStats
from format_codes import repair_duplicate_prefix
from repair_format_codes import repair_export
from test_engine_audit import Response


class DeepLRecoveryTests(TestCase):
    def setUp(self):
        self.cfg=dict(api_key='fixture-key:fx',base_url=tr.DEEPL_FREE_URL)
        self.session=Mock()
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(tr,'_get_http_session',return_value=self.session))
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.codex-tmp', prefix='deepl-recovery-')
        self.addCleanup(temporary.cleanup)
        self.stack.enter_context(patch.object(tr,'_CACHE_PATH',str(Path(temporary.name)/'cache.sqlite3')))
        from collections import OrderedDict
        self.stack.enter_context(patch.object(tr,'_translation_cache',OrderedDict()))
        self.real_wait=tr._wait_for_retry
        self.wait=self.stack.enter_context(patch.object(tr,'_wait_for_retry',return_value=True))
        tr._translation_error_local.cancel_check=None
        tr._translation_error_local.metrics=None
        tr._translation_error_local.deepl_policy=None

    def good(self):
        return Response({'translations':[dict(text='你好',billed_characters=5)]})

    def test_429_529_and_temporary_service_errors_retry_then_succeed(self):
        for status in (429,529,500,502,503,504):
            with self.subTest(status=status):
                first=Response({'message':'temporary'},status=status);first.headers={'Retry-After':'2','X-Trace-ID':'fixture-trace'}
                self.session.post.side_effect=[first,self.good()]
                metrics=TranslationStats(1,engine='DeepL');tr._translation_error_local.metrics=metrics
                self.assertEqual(tr._deepl_translate_batch(['Hello'],'en','zh-CN',self.cfg,retries=3),['你好'])
                snapshot=metrics.snapshot();self.assertEqual((snapshot['requests'],snapshot['retries'],snapshot['billed_characters']),(2,1,5))
                self.assertGreaterEqual(snapshot['request_log'][0]['retry_delay_seconds'],2)
                self.assertEqual(snapshot['request_log'][0]['trace_id'],'fixture-trace')
                self.assertTrue(first.closed)

    def test_retries_are_bounded_and_long_retry_after_stops(self):
        self.session.post.return_value=Response({},status=429)
        self.assertEqual(tr._deepl_translate_batch(['Hello'],'en','zh-CN',self.cfg,retries=3),[None]);self.assertEqual(self.session.post.call_count,4)
        self.session.post.reset_mock();r=Response({},status=429);r.headers={'Retry-After':'120'};self.session.post.return_value=r
        tr._deepl_translate_batch(['Hello'],'en','zh-CN',self.cfg,retries=3)
        self.session.post.assert_called_once()

    def test_auth_quota_and_invalid_requests_stop_the_shared_run(self):
        for status in (400,401,403,404,413,456):
            self.session.post.reset_mock();self.session.post.return_value=Response({},status=status)
            policy=tr._DeepLPolicy();tr._translation_error_local.deepl_policy=policy
            tr._deepl_translate_batch(['Hello'],'en','zh-CN',self.cfg,retries=3)
            self.session.post.assert_called_once();self.assertTrue(policy.fatal.is_set())
            tr._translation_error_local.message = ''
            tr._deepl_translate_batch(['Other'],'en','zh-CN',self.cfg,retries=3)
            self.session.post.assert_called_once();self.assertIn(str(status),tr._translation_error_local.message)

    def test_transient_network_retry_but_proxy_and_tls_fail_fast(self):
        for exc in (tr.requests.ConnectTimeout(),tr.requests.ReadTimeout(),tr.requests.ConnectionError()):
            self.session.post.side_effect=[exc,self.good()]
            self.assertEqual(tr._deepl_translate_batch(['Hello'],'en','zh-CN',self.cfg,retries=3),['你好'])
        for exc in (tr.requests.exceptions.ProxyError(),tr.requests.exceptions.SSLError()):
            self.session.post.reset_mock();self.session.post.side_effect=exc
            self.assertEqual(tr._deepl_translate_batch(['Hello'],'en','zh-CN',self.cfg,retries=3),[None]);self.session.post.assert_called_once()

    def test_cancel_during_backoff_does_not_send_again(self):
        self.session.post.return_value=Response({},status=429);self.wait.return_value=False
        self.assertEqual(tr._deepl_translate_batch(['Hello'],'en','zh-CN',self.cfg,retries=3),[None]);self.session.post.assert_called_once()

    def test_http_200_bad_body_is_not_retried_or_rebilled(self):
        self.session.post.return_value=Response({'translations':[]})
        tr._deepl_translate_batch(['Hello'],'en','zh-CN',self.cfg,retries=3);self.session.post.assert_called_once()

    def test_successful_probe_and_other_batches_are_not_replayed(self):
        def response(_url,**kwargs):
            texts=kwargs['json']['text'];r=Response({'translations':[dict(text='译文',billed_characters=len(t)) for t in texts]})
            if texts==['word1'] and not getattr(self,'failed_once',False):
                self.failed_once=True;return Response({},status=429)
            return r
        self.session.post.side_effect=response
        texts=[f'word{i}' for i in range(3)]
        with patch.object(tr,'get_engine_config',return_value=self.cfg),patch.object(tr,'translation_chunks',side_effect=lambda keys,_:[[k] for k in keys]),patch.object(tr,'_DeepLPolicy',return_value=None):
            result=tr.batch_translate(texts,engine='DeepL',ignore_cache=True)
        self.assertEqual(result,['译文']*3)
        from collections import Counter
        counts=Counter(tuple(c.kwargs['json']['text']) for c in self.session.post.call_args_list)
        self.assertEqual(counts,{('word0',):1,('word1',):2,('word2',):1})

    def test_shared_rate_limit_cooldown_moves_next_request(self):
        policy=tr._DeepLPolicy()
        with patch.object(tr.time,'monotonic',return_value=10):
            policy.defer(2);policy.defer(1);self.assertEqual(policy.next_request,12)
        policy.fatal.set();self.assertFalse(policy.wait_turn())

    def test_http_date_retry_after_and_real_wait_cancellation(self):
        from email.utils import formatdate
        with patch.object(tr.time, 'time', return_value=100):
            self.assertEqual(tr._retry_delay(0, formatdate(102, usegmt=True)), 2)
        with patch.object(tr, '_translation_cancelled', return_value=True):
            self.assertFalse(self.real_wait(1))


class FormattingFixTests(TestCase):
    def test_restore_rejects_added_literal_code_instead_of_doubling(self):
        source='§4Helmet of Hallowed Fire';_,tokens=tr._protect_translation_tokens(source)
        self.assertIsNone(tr._restore_translation_tokens('§4__MC_KEEP_0__圣火头盔',tokens))
        from translation_stats import failure_kind
        self.assertEqual(failure_kind(tr.get_last_translation_error()), 'format')
        self.assertEqual(tr._restore_translation_tokens('__MC_KEEP_0__圣火头盔',tokens),'§4圣火头盔')

    def test_original_duplicates_and_selector_codes_are_legal(self):
        for text in ['§4§4Original','§4§lTitle§r body','@e[name=§4Ghost] says hello']:
            protected,tokens=tr._protect_translation_tokens(text)
            self.assertEqual(tr._restore_translation_tokens(protected,tokens),text)

    def test_exact_duplicate_prefix_only_and_preserve_order(self):
        self.assertEqual(repair_duplicate_prefix('§4Title','§4§4标题'),'§4标题')
        self.assertEqual(repair_duplicate_prefix('§4§lTitle§r body','§4§l§4§l标题§r 正文'),'§4§l标题§r 正文')
        for original,translation in [('§4Title','§4§4§4标题'),('§4Title','§4§l标题'),('Title','§4标题'),('§4§4Title','§4§4标题'),('§4Title§r','§4§4标题')]:
            self.assertIsNone(repair_duplicate_prefix(original,translation))

    def test_repair_is_per_line_and_rejects_inline_or_missing_codes(self):
        self.assertEqual(repair_duplicate_prefix('§4One\n§bTwo','§4§4一\n§b二'),'§4一\n§b二')
        self.assertIsNone(repair_duplicate_prefix('§4One\n§bTwo','§4§4一\n二'))
        self.assertIsNone(repair_duplicate_prefix('One §4Two','一 §4§4二'))

    def test_export_is_copy_only_and_manual_states_untouched(self):
        data={'entries':[dict(original_text='§4Title',translation='§4§4标题',translation_state=state) for state in ('draft','edited','confirmed','locked')]}
        before=deepcopy(data);fixed,counts=repair_export(data)
        self.assertEqual(data,before);self.assertEqual(counts,dict(repaired_draft_positions=1,manual_review_positions=3))
        self.assertEqual(fixed['entries'][0]['translation'],'§4标题')
        self.assertTrue(all(row['translation']=='§4§4标题' for row in fixed['entries'][1:]))

    def test_cache_prefix_repair_is_local_without_changing_persistent_cache(self):
        text='§4Helmet of Hallowed Fire'
        with patch.object(tr,'_disk_cache',return_value='§4§4圣火头盔') as disk,patch.object(tr,'_translation_cache',{}):
            plan=tr._prepare_translation([text],engine='DeepL',_profile=dict(api_key='fixture'))
        self.assertEqual(plan['results'],['§4圣火头盔']);self.assertFalse(plan['pending'])
        self.assertTrue(all(len(call.args)==1 for call in disk.call_args_list))

    def test_ambiguous_cached_format_failure_does_not_schedule_api(self):
        with patch.object(tr,'_disk_cache',return_value='§4§l标题'),patch.object(tr,'_translation_cache',{}):
            plan=tr._prepare_translation(['§4Title'],engine='DeepL',_profile=dict(api_key='fixture'))
        self.assertEqual(plan['results'],[None]);self.assertFalse(plan['pending'])


class DeepLUsageTests(TestCase):
    def test_manual_get_official_free_and_pro_only(self):
        session=Mock(get=Mock(return_value=Response(dict(character_count=25,character_limit=100,api_key_character_count=10,api_key_character_limit=30))))
        with patch.object(tr,'_get_http_session',return_value=session):
            tr._translation_error_local.cancel_check=None
            for endpoint in (tr.DEEPL_FREE_URL,tr.DEEPL_PRO_URL):
                with patch.object(tr,'_translation_cancelled',return_value=True):
                    usage,error=tr.get_deepl_usage(dict(api_key='fixture',base_url=endpoint))
                self.assertFalse(error);self.assertEqual(usage,dict(used=25,limit=100,remaining=75,key_remaining=20))
                self.assertEqual(session.get.call_args.args[0],endpoint.replace('/translate','/usage'))
                self.assertFalse(session.get.call_args.kwargs['allow_redirects'])
        session.post.assert_not_called()

    def test_quota_error_invalid_json_and_missing_fields_stay_unknown(self):
        session=Mock()
        with patch.object(tr,'_get_http_session',return_value=session):
            tr._translation_error_local.cancel_check=None
            for response in (Response({},status=403),Response({'character_count':1}),Response({'character_count':True,'character_limit':10})):
                session.get.return_value=response
                self.assertIsNone(tr.get_deepl_usage(dict(api_key='fixture'))[0])

    def test_dialog_usage_is_manual_and_uses_unsaved_config(self):
        root=app.ctk.CTk();root.withdraw()
        try:
            with patch.object(app,'get_engine_config',return_value={}),patch.object(app,'get_deepl_usage',return_value=(dict(used=25,limit=100,remaining=75),'')) as get,patch.object(app,'set_engine_config') as save:
                dialog=app.DeepLConfigDialog(root);dialog.withdraw();get.assert_not_called()
                dialog._entries['api_key'].insert(0,'fixture-unsaved')
                with patch.object(app.threading,'Thread') as thread,patch.object(dialog,'after',side_effect=lambda _,fn,*args:fn(*args)):
                    dialog._refresh_usage();thread.call_args.kwargs['target']()
                self.assertIn('25',dialog._usage_status.cget('text'));self.assertIn('75',dialog._usage_status.cget('text'))
                self.assertEqual(get.call_args.args[0]['api_key'],'fixture-unsaved');save.assert_not_called();dialog.destroy()
        finally:
            for callback in root.tk.splitlist(root.tk.call('after','info')):root.tk.call('after','cancel',callback)
            root.destroy()
