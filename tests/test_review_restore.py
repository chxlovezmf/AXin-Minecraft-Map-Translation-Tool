"""Freeze current review-state semantics; never read a real save or database."""

from copy import deepcopy
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import app
from models import ScanResult
import translation_reviews as reviews
from translation_project import Project
from writer import apply_translations_from_dict, _entry_to_dict
from test_translation_workflow import entry


class ReviewRestoreTests(TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix='review-restore-', dir=Path(__file__).resolve().parents[1] / '.codex-tmp')
        self.addCleanup(fixture.cleanup)
        self.folder = Path(fixture.name)
        self.source = self.folder / 'source'
        self.source.mkdir()
        self.marker = self.source / 'unchanged.dat'
        self.marker.write_bytes(b'synthetic original')
        self.database = self.folder / 'user-data/reviews.sqlite3'
        mock = patch.object(reviews, '_database', return_value=self.database)
        mock.start()
        self.addCleanup(mock.stop)

    def test_four_states_round_trip_with_read_only_restore_and_unchanged_map(self):
        states = ['draft', 'edited', 'confirmed', 'locked']
        rows = [entry(text, f'Entities[{i}].CustomName') for i, text in enumerate(states)]
        reviews.save_reviews(self.source, [(row, '译文', state, None) for row, state in zip(rows, states)])
        original_db = self.database.read_bytes()
        fresh = deepcopy(rows)
        reviews.restore_reviews(ScanResult('fixture', str(self.source), entries=fresh))
        self.assertEqual([row.translation_state for row in fresh], states)
        self.assertTrue(all(row.translation == '译文' for row in fresh))
        self.assertEqual(self.database.read_bytes(), original_db)
        self.assertEqual(self.marker.read_bytes(), b'synthetic original')
        self.assertEqual(list(self.source.iterdir()), [self.marker])

    def test_changed_path_original_field_uid_chunk_or_group_does_not_guess(self):
        row = entry('Original')
        reviews.save_reviews(self.source, [(row, '已确认', 'confirmed', None)])
        for attribute, value in (('original_text', 'Changed'), ('field_path', 'Other[0].Name'),
                                 ('source_file', 'region/r.1.0.mca'), ('uid', 'another-object'),
                                 ('chunk_x', 9), ('related_field_paths', ['Text2'])):
            with self.subTest(attribute=attribute):
                fresh = deepcopy(row)
                setattr(fresh, attribute, value)
                reviews.restore_reviews(ScanResult('fixture', str(self.source), entries=[fresh]))
                self.assertEqual(fresh.translation, '')
        fresh = deepcopy(row)
        reviews.restore_reviews(ScanResult('fixture', str(self.folder / 'renamed-map'), entries=[fresh]))
        self.assertEqual(fresh.translation, '')

    def test_legacy_import_and_fallback_keep_draft_in_database_after_rescan(self):
        source = entry('Original')
        exact_old = _entry_to_dict(source)
        exact_old.update(translation='旧导入')
        exact_old.pop('translation_state')
        scan = ScanResult('fixture', str(self.source), entries=[source])
        apply_translations_from_dict([exact_old], scan, save=reviews.save_reviews)
        self.assertEqual(source.translation_state, 'draft')
        restored = entry('Original')
        reviews.restore_reviews(ScanResult('fixture', str(self.source), entries=[restored]))
        self.assertEqual((restored.translation, restored.translation_state), ('旧导入', 'draft'))
        fallback = dict(original_text='Original', translation='后备导入', translation_state='locked')
        apply_translations_from_dict([fallback], scan, save=reviews.save_reviews)
        self.assertEqual(source.translation_state, 'draft')
        self.assertEqual(source.unconfirmed_import, '后备导入')

    def test_gui_scan_calls_review_restore_and_preserves_confirmed_state(self):
        row = entry('Original')
        reviews.save_reviews(self.source, [(row, '人工确认', 'confirmed', None)])
        result = ScanResult('fixture', str(self.source), entries=[deepcopy(row)])
        view = SimpleNamespace(_update_progress=Mock(), _after=Mock(), _scan_complete=Mock(), _scan_error=Mock())
        with patch.object(app, 'scan_map', return_value=result) as scan, \
             patch.object(app, 'load_project', return_value=Project()):
            app.TranslationTool._scan_worker(view, str(self.source))
        scan.assert_called_once()
        self.assertEqual((result.entries[0].translation, result.entries[0].translation_state), ('人工确认', 'confirmed'))
        self.assertIs(view._after.call_args.args[1], view._scan_complete)
        self.assertEqual(self.marker.read_bytes(), b'synthetic original')
