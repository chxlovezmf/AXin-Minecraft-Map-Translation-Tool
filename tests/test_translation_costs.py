"""Cost regressions using simulated APIs and synthetic positions."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch

import qa
import translator as tr
from translation_project import Project
from translation_stats import TranslationStats


class TranslationCostTests(TestCase):
    def setUp(self):
        tr._translation_cache.clear()
        tr._translation_error_local.metrics = None
        tr._translation_error_local.low_cost = False
        tr._translation_error_local.cache_session = None
        for name, value in (("get_active_openai", {"model": "mock"}),
                            ("_cache_snapshot", {}), ("_disk_cache", None)):
            mock = patch.object(tr, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        network = patch.object(tr.requests, "post", side_effect=AssertionError("Paid API forbidden"))
        network.start()
        self.addCleanup(network.stop)

    @staticmethod
    def response(messages, config=None):
        user = messages[-1]["content"]
        marker = "原文 / 初翻稿：\n" if "原文 / 初翻稿" in user else "待译条目：\n"
        rows = json.loads(user.split(marker)[-1])
        return json.dumps([{"id": row["id"], "translation": "你好"} for row in rows])

    def test_15000_positions_reuse_semantic_key_and_preserve_ambiguous_context(self):
        texts = [f"Name {i % 1000}" for i in range(15000)]
        contexts = [{"scene": f"file {i} [1,2,3]", "neighbors": []} for i in range(15000)]
        stats = {}
        with patch.object(tr, "_openai_chat_completion", side_effect=self.response) as chat:
            result = tr.batch_translate(texts, engine="OpenAI 兼容", project=Project(),
                                        contexts=contexts, review=True, stats=stats)
        self.assertEqual(len(result), 15000)
        self.assertEqual(set(result), {"你好"})
        self.assertEqual((stats["unique"], chat.call_count), (1000, 202))
        second = {}
        with patch.object(tr, "_openai_chat_completion") as chat:
            tr.batch_translate(texts, engine="OpenAI 兼容", project=Project(),
                               contexts=contexts, review=True, stats=second)
        chat.assert_not_called()
        self.assertEqual(second["local_cache_positions"], 15000)
        third = {}
        with patch.object(tr, "_openai_chat_completion", side_effect=self.response):
            tr.batch_translate(["Same", "Same"], engine="OpenAI 兼容", project=Project(),
                               contexts=[{"neighbors": ["quest A"]}, {"neighbors": ["quest B"]}], stats=third)
        self.assertEqual(third["unique"], 2)

    def test_issue_only_review_skips_clean_drafts(self):
        responses = [
            json.dumps([{"id": 1, "translation": "你好"}, {"id": 2, "translation": "Hello"}]),
            json.dumps([{"id": 1, "translation": "修订"}]),
        ]
        stats = {}
        with patch.object(tr, "_openai_chat_completion", side_effect=responses) as chat:
            result = tr.batch_translate(["First", "Second"], engine="OpenAI 兼容", project=Project(),
                                        review=True, review_only_issues=True, stats=stats)
        self.assertEqual((result, stats["review_items"]), (["你好", "修订"], 1))
        self.assertIn('"original": "Second"', chat.call_args.args[0][-1]["content"])

    def test_old_coordinate_cache_remains_readable(self):
        context = {"scene": "r.0.0.mca [1,2,3]", "speaker": "", "neighbors": []}
        def disk(key, value=None):
            return "旧缓存" if key[-1] == json.dumps(context, ensure_ascii=False, sort_keys=True) else None
        with patch.object(tr, "_disk_cache", side_effect=disk), patch.object(tr, "_openai_chat_completion") as api:
            stats = {}
            result = tr.batch_translate(["Same"], project=Project(), engine="OpenAI 兼容",
                                        contexts=[context], stats=stats)
        self.assertEqual((result, stats["local_cache_positions"]), (["旧缓存"], 1))
        api.assert_not_called()

    def test_disk_cache_flush_retains_more_than_5000_old_rows(self):
        temporary = Path(__file__).resolve().parents[1] / ".codex-tmp"
        temporary.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=temporary) as root:
            database = str(Path(root) / "cache.sqlite3")
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("CREATE TABLE translations (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.executemany("INSERT INTO translations VALUES (?, ?)", ((str(i), "old") for i in range(6000)))
            with patch.object(tr, "_CACHE_PATH", database):
                tr._flush_cache({"writes": {"new": "new value"}})
                self.assertEqual(self._row_count(database), 6001)

    @staticmethod
    def _row_count(path):
        with closing(sqlite3.connect(path)) as db:
            return db.execute("SELECT COUNT(*) FROM translations").fetchone()[0]

    def test_provider_usage_and_retries_are_actual_counts(self):
        first, second = Mock(status_code=503), Mock(status_code=200)
        second.json.return_value = {"usage": {"prompt_tokens": 120, "completion_tokens": 40,
            "prompt_cache_hit_tokens": 80, "completion_tokens_details": {"reasoning_tokens": 10}},
            "choices": [{"message": {"content": "你好"}}]}
        stats = TranslationStats(1)
        tr._translation_error_local.metrics = stats
        self.addCleanup(setattr, tr._translation_error_local, "metrics", None)
        with patch.object(tr.requests, "post", side_effect=[first, second]), patch.object(tr.time, "sleep"):
            self.assertEqual(tr._openai_chat_completion([], config={"api_key": "mock", "model": "mock"}), "你好")
        result = stats.snapshot()
        self.assertEqual((result["requests"], result["retries"], result["input_tokens"],
                          result["server_cached_tokens"], result["reasoning_tokens"]), (2, 1, 120, 80, 10))
        self.assertFalse(result["usage_complete"])
        self.assertIsNone(TranslationStats(1).snapshot()["input_tokens"])

    def test_technical_command_examples_and_format_codes_are_not_latin_warnings(self):
        self.assertEqual(qa.check("Try /clear item", "试试 /clear item", "command"), [])
        self.assertFalse(any("告示牌" in p for p in qa.check("Hi", "§a你好你好你好你好你好", "sign")))

    def test_low_cost_is_opt_in_and_restricted_to_supported_provider(self):
        with self.assertRaisesRegex(ValueError, "仅验证"):
            tr.batch_translate(["Hello"], engine="OpenAI 兼容", low_cost=True)
        response = Mock(status_code=200)
        response.json.return_value = {"choices": [{"message": {"content": "你好"}}]}
        tr._translation_error_local.low_cost = True
        self.addCleanup(setattr, tr._translation_error_local, "low_cost", False)
        with patch.object(tr.requests, "post", return_value=response) as request:
            tr._openai_chat_completion([], config={"api_key": "mock", "base_url": "https://api.deepseek.com",
                                                  "model": "mock"})
        self.assertEqual(request.call_args.kwargs["json"]["thinking"], {"type": "disabled"})
