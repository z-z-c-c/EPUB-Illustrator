import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import planner


def book(count):
    return {'chapters': [
        {'title': str(c), 'paragraphs': [{'id': f'c{c}p{i}', 'text': '正文'} for i in range(1, 5)]}
        for c in range(1, count + 1)]}


def reply(*anchors, skipped=None):
    value = {'scenes': [{'anchor': a, 'title': a, 'summary': a, 'score': 80, 'kind': 'other', 'cast': []}
                        for a in anchors], 'observations': []}
    if skipped is not None:
        value['skipped_scenes'] = skipped
    return value


class Model:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.requests = []

    def ask(self, system, payload, validate, **kwargs):
        self.requests.append((system, payload))
        return validate(next(self.replies))


class SceneQuotaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.settings = dict(app.DEFAULTS, mode='chapter', target=2, group_size=2, api_model='test')

    def extract(self, novel, api):
        return app.extract_book(self.folder, {'settings': self.settings}, novel, api, None)

    def test_defaults_and_memory(self):
        self.assertTrue(app.DEFAULTS['allow_empty_scenes'])
        self.assertEqual(planner.analysis_budget({}), (2, 500000))
        with patch.object(app, 'DATA', self.folder):
            app.remember_defaults(app.clean_settings(dict(self.settings, allow_empty_scenes=False, context_split_percent=72)))
            saved = app.load_defaults()
            self.assertFalse(saved['allow_empty_scenes'])
            self.assertEqual(saved['context_split_percent'], 72)
        with self.assertRaises(ValueError):
            app.clean_settings(dict(self.settings, allow_empty_scenes=1))

    def test_context_display_units_preserve_token_budget(self):
        legacy = {'api_model': 'test', 'context_window': 131072}
        self.assertEqual(app.clean_settings(legacy)['context_window_unit'], 'K')
        self.assertEqual(app.clean_settings({'api_model': 'test'})['context_window_unit'], 'M')
        with patch.object(app, 'DATA', self.folder):
            app.remember_defaults(app.clean_settings(dict(legacy, context_window_unit='M')))
            saved = app.load_defaults()
            self.assertEqual(saved['context_window_unit'], 'M')
            self.assertEqual(planner.analysis_budget(saved), (2, 65536))
        with self.assertRaises(ValueError):
            app.clean_settings(dict(legacy, context_window_unit='G'))

    def test_only_undeclared_shortages_are_retried_and_cached(self):
        novel = book(4)
        api = Model(reply('c1p1', 'c1p2', 'c2p1', 'c4p1', skipped={'2': 1, '3': 2}), reply('c4p2'))
        results = self.extract(novel, api)
        self.assertEqual(len(api.requests), 2)
        self.assertIn('skipped_scenes', api.requests[0][0])
        chapters = api.requests[1][1]['chapters']
        self.assertEqual([(c['number'], c['group_target'], c['excluded_scene_anchors']) for c in chapters],
                         [(4, 1, ['c4p1'])])
        self.assertEqual(results, self.extract(novel, Model()))
        groups, scenes = planner.select(novel, results, self.settings)
        self.assertEqual([g['target'] for g in groups], [2, 1, 0, 2])
        self.assertEqual(sum(s['active'] for s in scenes), 5)

    def test_strict_mode_ignores_skips_on_both_passes(self):
        self.settings['allow_empty_scenes'] = False
        novel = book(1)
        api = Model(reply(skipped={'1': 2}), reply('c1p1', skipped={'1': 1}))
        groups, scenes = planner.select(novel, self.extract(novel, api), self.settings)
        self.assertEqual(len(api.requests), 2)
        self.assertTrue(all('No voluntary skips' in system for system, _ in api.requests))
        self.assertEqual((groups[0]['target'], groups[0]['skipped_scenes'], len(scenes)), (2, 0, 1))

    def test_invalid_skips_and_duplicate_anchors(self):
        batch = planner.analysis_batches(book(1), self.settings)[0]
        for bad in [None, [], {'1': 0}, {'1': -1}, {'1': True}, {'1': '1'}, {'2': 1}, {'1': 2}]:
            result = planner.extract(Model(reply('c1p1', skipped=bad)), batch)
            self.assertEqual(result['skipped_scenes'], {'1': 0})
        result = planner.extract(Model(reply('c1p1', 'c1p1', skipped={'1': 1})), batch)
        self.assertEqual(result['skipped_scenes'], {'1': 1})

    def test_grouped_quota_and_rounded_tail(self):
        self.settings['mode'] = 'group'
        novel = book(3)
        api = Model(reply('c1p1', skipped={'3': 1}), reply('c1p1', 'c2p1'))
        groups, scenes = planner.select(novel, self.extract(novel, api), self.settings)
        supplement = api.requests[1][1]['chapters']
        self.assertEqual([(c['scene_group'], c['group_target']) for c in supplement], [(1, 1), (1, 1)])
        self.assertEqual([g['target'] for g in groups], [2, 0])
        self.assertEqual(len(scenes), 2)

    def test_book_supplement_cannot_reopen_skip(self):
        self.settings.update(mode='book', target=3)
        novel = book(2)
        api = Model(reply('c1p1', skipped={'1': 1}), reply('c2p1', 'c2p2'))
        groups, scenes = planner.select(novel, self.extract(novel, api), self.settings)
        self.assertEqual(groups[0]['target'], 2)
        self.assertEqual(sum(s['active'] for s in scenes), 2)
        self.assertEqual(api.requests[1][1]['chapters'][0]['group_target'], 1)

    def test_split_quota_requires_shared_confirmation_and_counts_once(self):
        self.settings.update(mode='book', target=4)
        novel = book(2)
        batch = planner.analysis_batches(novel, self.settings)[0]
        def fragment(index, skips):
            part = dict(batch, chapters=[batch['chapters'][index]])
            return planner.extract(Model(reply(f'c{index + 1}p1', skipped=skips)), part)
        results = {'a': fragment(0, {'1': 1}), 'b': fragment(1, {'1': 1})}
        self.assertEqual(planner.group_shortfalls(novel, results, self.settings)[0]['target'], 1)
        results['b'] = fragment(1, None)
        self.assertEqual(planner.group_shortfalls(novel, results, self.settings)[0]['target'], 2)

    def test_empty_and_missing_are_separate_in_review_and_export(self):
        novel = book(2)
        api = Model(reply(skipped={'1': 2, '2': 1}), reply())
        groups, scenes = planner.select(novel, self.extract(novel, api), self.settings)
        (self.folder / 'book.json').write_text(json.dumps(novel), encoding='utf8')
        state = dict(id='test', status='review_cards', stage='cards', message='', operation='review_cards',
                     chapter_count=2, cards={}, settings=self.settings, groups=groups, scenes=scenes, exports=[])
        review = app.details(self.folder, state)
        self.assertEqual(review['target'], 1)
        self.assertEqual(review['chapters_below_scene_target'], [2])
        self.assertEqual([(e['skipped'], e['missing']) for e in review['scene_exceptions']], [(2, 0), (1, 1)])
        with patch.object(app.epub, 'export'):
            app.finished_book(self.folder, state, novel)
        self.assertEqual(state['exports'][0]['target'], 1)
