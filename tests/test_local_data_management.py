"""Synthetic migration, per-map cache isolation and protected cleanup."""
from collections import OrderedDict
from contextlib import ExitStack, closing
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from unittest import TestCase
from unittest.mock import patch

import local_data as store
import translator as tr
from translation_estimate import prepare_trial


class LocalDataFixture(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = self.stack.enter_context(tempfile.TemporaryDirectory(
            prefix='local-data-', dir=Path(__file__).resolve().parents[1] / '.codex-tmp'))
        self.root = Path(directory)
        self.data = self.root / 'data'
        self.stack.enter_context(patch.dict(os.environ, {store.DATA_ENV: str(self.data)}))

    def database(self, path, state='paused', copy_path='D:/user-selected-map'):
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE task (state TEXT, source TEXT, copy_path TEXT)')
            db.execute('INSERT INTO task VALUES (?,?,?)', (state, 'D:/original-map', copy_path))


class LocalDataTests(LocalDataFixture):
    def test_migration_copies_config_reviews_runs_and_tasks_with_no_path_rewrite(self):
        source, target = self.root / 'old', self.root / 'new'
        source.mkdir()
        payload = b'{"configs":{"DeepL":{"api_key":"fixture-key","base_url":"fixture-url"}}}'
        (source / 'config.json').write_bytes(payload)
        (source / 'translation-runs').mkdir()
        (source / 'translation-runs/run.json').write_text('{"positions":186}', encoding='utf-8')
        self.database(source / 'translation-reviews.sqlite3')
        self.database(source / 'writeback/task-id/task.sqlite3')
        original = {str(p.relative_to(source)): store.file_hash(p) for p in source.rglob('*') if p.is_file()}
        report = store.migrate_data(source, target)
        self.assertEqual((target / 'config.json').read_bytes(), payload)
        self.assertEqual(len(report['databases']), 2)
        for name, digest in original.items():
            self.assertEqual(store.file_hash(source / name), digest)
        with closing(sqlite3.connect(target / 'writeback/task-id/task.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT copy_path,state FROM task').fetchone(), ('D:/user-selected-map', 'paused'))
        with self.assertRaises(FileExistsError):
            store.migrate_data(source, target)

    def test_migration_snapshots_committed_wal_content_and_retains_source(self):
        source = self.root / 'old'
        source.mkdir()
        with closing(sqlite3.connect(source / 'reviews.sqlite3')) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE entries (translation TEXT)')
            db.execute('INSERT INTO entries VALUES (?)', ('合成译文',))
            db.commit()
            store.migrate_data(source, self.root / 'new')
            with closing(sqlite3.connect(self.root / 'new/reviews.sqlite3')) as new:
                self.assertEqual(new.execute('SELECT translation FROM entries').fetchone()[0], '合成译文')
            self.assertTrue((source / 'reviews.sqlite3').exists())

    def test_map_identity_is_stable_and_same_named_worlds_are_separate(self):
        a, b = self.root / 'one/Map', self.root / 'two/Map'
        self.assertEqual(store.cache_scope(a), store.cache_scope(a))
        self.assertNotEqual(store.cache_scope(a), store.cache_scope(b))
        self.assertNotEqual(store.cache_scope(), store.cache_scope(a))

    def test_only_cache_and_selected_old_reports_can_enter_cleanup(self):
        cache = store.prepare_cache_scope(self.root / 'Map').parent
        (cache / 'cache.sqlite3').write_bytes(b'synthetic cache')
        self.data.mkdir(exist_ok=True)
        config = self.data / 'config.json'
        config.write_text('{}', encoding='utf-8')
        self.database(self.data / 'writeback/frozen/task.sqlite3')
        self.database(self.data / 'translation-reviews.sqlite3')
        moved = store.clear_cache(cache)
        self.assertTrue(moved.is_dir())
        self.assertTrue((cache / 'map.json').exists())
        self.assertNotIn(store.LEGACY_CACHE, store.cache_paths(self.root / 'Map'))
        for protected in (config, self.data / 'writeback', self.data / 'translation-reviews.sqlite3'):
            with self.assertRaises(ValueError):
                store.clear_cache(protected)
            self.assertTrue(protected.exists())
        self.assertEqual(store.list_tasks()[0]['state'], 'paused')
        paths = store.trash_candidates()
        self.assertEqual(paths, [moved])
        store.purge_trash(paths)
        self.assertFalse(moved.exists())
        self.assertTrue(config.exists())

    def test_report_cutoff_keeps_new_reports_and_quarantines_only_confirmed_list(self):
        folder = self.data / 'translation-runs'
        folder.mkdir(parents=True)
        old, new = folder / 'old.json', folder / 'new.json'
        for path, day in ((old, 1), (new, 20)):
            path.write_text('{}', encoding='utf-8')
            stamp = datetime(2026, 11, day, tzinfo=timezone.utc).timestamp()
            os.utime(path, (stamp, stamp))
        cutoff = date(2026, 11, 10)
        self.assertEqual(store.reports_before(cutoff), [old])
        with self.assertRaises(ValueError):
            store.clear_reports([new], cutoff)
        moved = store.clear_reports([old], cutoff)
        self.assertTrue(new.exists())
        self.assertFalse(old.exists())
        self.assertTrue((moved / 'translation-runs/old.json').exists())

    def test_extra_files_in_trash_prevent_permanent_deletion(self):
        scope = store.prepare_cache_scope(self.root / 'Map').parent
        (scope / 'important-backup.bak').write_text('preserve', encoding='utf-8')
        moved = store.clear_cache(scope)
        with self.assertRaises(ValueError):
            store.trash_candidates()
        self.assertTrue((moved / scope.relative_to(self.data) / 'important-backup.bak').exists())

    def test_traversal_cannot_select_parent_or_protected_data(self):
        store.prepare_cache_scope(self.root / 'Map')
        for path in (self.data / 'translation-cache/maps/..', self.data / 'translation-cache/maps/../../writeback'):
            with self.assertRaises(ValueError):
                store.clear_cache(path)

    def test_unregistered_world_or_backup_inside_cache_tree_is_never_moved(self):
        folder = self.data / 'translation-cache/maps/user-selected-working-copy'
        folder.mkdir(parents=True)
        (folder / 'level.dat').write_bytes(b'user world')
        with self.assertRaises(ValueError):
            store.clear_cache(folder)
        self.assertEqual(store.list_caches(), [])
        store.clear_all_caches()
        self.assertEqual((folder / 'level.dat').read_bytes(), b'user world')


class IsolatedCacheTests(LocalDataFixture):
    def setUp(self):
        super().setUp()
        self.legacy = self.root / 'legacy.sqlite3'
        self.stack.enter_context(patch.object(store, 'LEGACY_CACHE', self.legacy))
        self.stack.enter_context(patch.object(tr, '_CACHE_PATH', tr._LEGACY_CACHE_PATH))
        self.stack.enter_context(patch.object(tr, '_translation_cache', OrderedDict()))
        self.stack.enter_context(patch.object(tr, 'get_engine_config', return_value={}))
        self.api = self.stack.enter_context(patch.object(tr, '_openai_translate_batch', return_value=['合成译文']))

    def test_map_disk_and_memory_caches_are_separate_without_changing_keys(self):
        a, b = self.root / 'A', self.root / 'B'
        for world in (a, a, b, b, None, None):
            self.assertEqual(tr.batch_translate(['Same text'], map_path=world), ['合成译文'])
        self.assertEqual(self.api.call_count, 3)
        tr.clear_memory_cache()
        self.assertEqual(tr.batch_translate(['Same text'], map_path=a), ['合成译文'])
        self.assertEqual(self.api.call_count, 3, 'Reopening the same map must reuse its disk cache')
        rows = store.list_caches()
        self.assertEqual(len(rows), 3)
        with closing(sqlite3.connect(store.cache_scope(a) / 'cache.sqlite3')) as x, \
             closing(sqlite3.connect(store.cache_scope(b) / 'cache.sqlite3')) as y:
            self.assertEqual(x.execute('SELECT key FROM translations').fetchall(), y.execute('SELECT key FROM translations').fetchall())

    def test_legacy_shared_cache_is_read_only_and_clear_does_not_delete_it(self):
        key = ('synthetic', 'old cache key')
        digest = tr.hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()
        with closing(sqlite3.connect(self.legacy)) as db, db:
            db.execute('CREATE TABLE translations (key TEXT PRIMARY KEY,value TEXT)')
            db.execute('INSERT INTO translations VALUES (?,?)', (digest, '旧译文'))
        before = store.file_hash(self.legacy)
        for world in (self.root / 'A', self.root / 'B'):
            session = tr._cache_session(world)
            self.assertEqual(session['values'][digest], '旧译文')
        scope = store.prepare_cache_scope(self.root / 'A').parent
        store.clear_cache(scope)
        self.assertNotIn(digest, tr._cache_session(self.root / 'A')['values'])
        self.assertEqual(tr._cache_session(self.root / 'B')['values'][digest], '旧译文')
        self.assertEqual(store.file_hash(self.legacy), before)

    def test_clearing_one_map_does_not_clear_other_map_or_general_cache(self):
        a, b = self.root / 'A', self.root / 'B'
        for world in (a, b, None):
            tr.batch_translate(['Same'], map_path=world)
        scope = store.cache_scope(a)
        store.clear_cache(scope)
        tr.clear_memory_cache(scope)
        for world in (b, None, a):
            tr.batch_translate(['Same'], map_path=world)
        self.assertEqual(self.api.call_count, 4)

    def test_trial_preview_uses_map_scope_without_writing_and_actual_ignores_cache_as_before(self):
        world = self.root / 'A'
        preview = prepare_trial(['Hello'], map_path=world)
        self.assertEqual(preview['plan']['map_path'], world)
        self.assertFalse(store.cache_scope(world).exists())
        tr.batch_translate(['Hello'], map_path=world)
        tr.batch_translate(['Hello'], map_path=world, ignore_cache=True)
        self.assertEqual(self.api.call_count, 2)

    def test_cache_alias_cannot_modify_a_protected_file(self):
        world = self.root / 'A'
        database = store.prepare_cache_scope(world)
        protected = self.data / 'config.json'
        protected.write_text('{"private":"fixture"}', encoding='utf-8')
        try:
            os.link(protected, database)
        except OSError as exc:
            self.skipTest(f'Hard links unavailable: {exc}')
        before = store.file_hash(protected)
        self.assertEqual(tr.batch_translate(['Hello'], map_path=world), ['合成译文'])
        self.assertEqual(store.file_hash(protected), before)

    def test_clear_all_caches_keeps_legacy_and_invalidates_all_managed_scopes(self):
        worlds = [self.root / 'A', self.root / 'B', None]
        for world in worlds:
            tr.batch_translate(['Same'], map_path=world)
        self.legacy.write_bytes(b'preserved legacy')
        before = store.file_hash(self.legacy)
        store.clear_all_caches()
        tr.clear_memory_cache()
        for world in worlds:
            self.assertFalse((store.cache_scope(world) / 'cache.sqlite3').exists())
            self.assertNotIn(self.legacy, store.cache_paths(world))
        self.assertNotIn(self.legacy, store.cache_paths(self.root / 'Future map'))
        self.assertEqual(store.file_hash(self.legacy), before)
