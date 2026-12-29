import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app


def scene(index, *, selected=True, skipped=False, active=True, manual=False):
    return {
        'id': str(index), 'active': active, 'skipped': skipped,
        'selected': 'a' if selected else None, 'manual_selection': manual,
        'card_revision': 2,
        'candidates': [
            {'id': 'a', 'status': 'done', 'file': 'a.png', 'hq': 0.3, 'card_revision': 2},
            {'id': 'b', 'status': 'done', 'file': 'b.png', 'hq': 0.7, 'card_revision': 2},
            {'id': 'old', 'status': 'done', 'file': 'old.png', 'hq': 0.9, 'card_revision': 1},
        ],
    }


class ReviewPaginationTests(unittest.TestCase):
    def test_pending_form_filter_runs_before_pagination(self):
        scenes = [scene(i) for i in range(43)]
        scenes[29]['cast_form_pending'] = {'bird': '待确认'}
        rows, page = app.review_slice(scenes, None, {'filter': ['form_pending'], 'page': ['3']})
        self.assertEqual([row['id'] for row in rows], ['29'])
        self.assertEqual(page['page'], 1)
        self.assertEqual(page['total'], 1)

    def test_old_pending_form_is_displayed_as_default_fallback(self):
        saved = dict(scene(1), chapter=0, anchor='c1p1', cast=['bird'], cast_form_pending={'bird': '待确认'})
        book = {'chapters': [{'title': 'One', 'paragraphs': [{'id': 'c1p1', 'text': 'The bird flies.'}]}]}
        cards = {'bird': {'name': 'Bird', 'default_appearance_name': 'Small bird'}}
        with patch.object(app, 'read', return_value=book):
            row, = app.review_scene_rows(None, [saved], cards, dict(app.DEFAULTS, hq_enabled=False))
        self.assertEqual(row['cast_form_fallback'], {'bird': True})
        self.assertEqual(row['resolved_cast_versions'], {'bird': ''})
        self.assertNotIn('cast_form_pending', row)
        self.assertIn('cast_form_pending', saved)

    def test_character_order_uses_first_selected_appearance_across_pages(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(app, 'DATA', Path(tmp)):
            state = app.create_project(b'Chapter one.', settings={}, source_format='txt')
            folder = Path(tmp) / state['id']
            rows = [dict(scene(index), chapter=0, anchor=f'c1p{index}', cast=['later']) for index in range(1, 14)]
            rows[0].update(active=False, cast=['unused'])
            rows[1].update(skipped=True, cast=['7', '2'])
            state.update(status='ready', scenes=rows[::-1], cards={
                key: {'name': key, 'traits': []} for key in ['unused', 'later', '2', '7', 'absent']})
            book = {'chapters': [{'title': 'Chapter one', 'paragraphs': [
                {'id': row['anchor'], 'text': 'Scene'} for row in rows]}]}
            with patch.object(app, 'read', return_value=book):
                for page in ('1', '2'):
                    details = app.details(folder, state, {'page': [page], 'page_size': ['10']})
                    self.assertEqual(details['review_page']['page'], int(page))
                    self.assertEqual(details['card_order'], ['7', '2', 'later', 'absent', 'unused'])
                    self.assertEqual(details['cards']['7']['subject_kind'], 'individual')
            self.assertNotIn('subject_kind', state['cards']['7'])

    def test_filter_before_pagination_and_clamp_last_page(self):
        scenes = [scene(i, skipped=i % 2 == 0) for i in range(43)]
        rows, page = app.review_slice(scenes, None, {'page': ['2'], 'filter': ['selected']})
        self.assertEqual([row['id'] for row in rows], ['41'])
        self.assertEqual(page['page_size'], 20)
        scenes[41]['skipped'] = True
        rows, page = app.review_slice(scenes, None, {'page': ['2'], 'filter': ['selected']})
        self.assertEqual((len(rows), page['page'], page['total']), (20, 1, 20))

    def test_new_redraw_resets_filter_on_previous_project_view(self):
        scenes = [scene(i) for i in range(42)]
        redraw = {'ids': ['20', '41'], 'export': 'illustrated-002.epub'}
        query = {'page': ['3'], 'filter': ['selected'], 'redraw_export': ['']}
        rows, page = app.review_slice(scenes, redraw, query)
        self.assertEqual(page['page'], 1)
        self.assertEqual(page['filter'], 'redrawn')
        self.assertEqual([row['id'] for row in rows], ['20', '41'])

    def test_single_redraw_locates_scene_on_its_filtered_page(self):
        scenes = [scene(i, selected=i % 2 == 0) for i in range(65)]
        redraw = {'ids': ['1'], 'export': 'illustrated-002.epub'}
        rows, page = app.review_slice(scenes, redraw, {'page': ['1'], 'page_size': ['10'],
            'filter': ['selected'], 'redraw_export': [''], 'focus_scene': ['50']})
        self.assertEqual((page['page'], page['filter']), (3, 'selected'))
        self.assertIn('50', [row['id'] for row in rows])

    def test_single_redraw_falls_back_to_all_when_scene_leaves_filter(self):
        scenes = [scene(i, selected=i % 2 == 0) for i in range(65)]
        rows, page = app.review_slice(scenes, None, {'page': ['1'], 'page_size': ['10'],
            'filter': ['unselected'], 'focus_scene': ['50']})
        self.assertEqual((page['page'], page['filter']), (6, 'all'))
        self.assertIn('50', [row['id'] for row in rows])

    def test_global_scoring_includes_rows_outside_the_current_page(self):
        scenes = [scene(i, manual=True) for i in range(20)]
        scenes.extend([scene(20), scene(21, skipped=True), scene(22, active=False)])
        rows, _ = app.review_slice(scenes[:22], None, {})
        self.assertEqual(len(rows), 20)
        self.assertFalse(app.review_stats(rows, True)['can_apply'])
        self.assertEqual(app.review_stats(scenes, True),
                         {'selected': 21, 'scored': 44, 'images': 44, 'can_apply': True})
