import json
import tempfile
import threading
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import app
import planner


def book(count):
    return {'chapters': [
        {'title': str(c), 'paragraphs': [{'id': f'c{c}p{i}', 'text': '正文'} for i in range(1, 5)]}
        for c in range(1, count + 1)]}


def reply(*anchors, skipped=None):
    value = {'scenes': [{'anchor': a, 'title': a, 'summary': a, 'kind': 'other', 'cast': [], 'time_block': None}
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
        self.settings = dict(app.DEFAULTS, translate_features=False, mode='chapter', target=2, group_size=2, api_model='test')

    def extract(self, novel, api, *, supplement=False):
        state = {'settings': self.settings}
        results = app.extract_book(self.folder, state, novel, api, None)
        if supplement:
            missing = planner.group_shortfalls(novel, results, self.settings)
            results.update(app.extract_book(self.folder, state, novel, api, None, supplement=missing))
        return results

    def test_only_allocated_quota_reaches_model_without_changing_checkpoints(self):
        settings = dict(self.settings, mode='book', target=8, analysis_batch_scene_limit=4)
        batches = planner.analysis_batches(book(4), settings)
        self.assertEqual(len(batches), 2)
        for batch in batches:
            key = app.analysis_checkpoint_key(batch, None)
            api = Model(reply())
            planner.extract(api, batch)
            instructions, sent = api.requests[0]
            self.assertEqual(sent['scene_request'], dict(mode='book', appearance_versions=True, batch_target=4))
            self.assertIn('Never return more than 4 scenes', instructions)
            self.assertEqual(app.analysis_checkpoint_key(batch, None), key)

    def test_overflow_uses_whole_source_range_separately_for_each_group(self):
        payload, = planner.analysis_batches(book(4), dict(self.settings, mode='group', target=2))
        api = Model(reply('c4p4', 'c2p4', 'c2p4', 'c2p1', 'c3p1', 'c1p1', 'c4p1', 'c1p4'))
        result = planner.extract(api, payload)
        self.assertEqual(api.requests[0][1]['scene_request']['batch_target'], 4)
        self.assertEqual([s['anchor'] for s in result['scenes']], ['c1p1', 'c2p4', 'c3p1', 'c4p4'])

    def test_zero_and_one_scene_quotas_with_exclusions(self):
        payload, = planner.analysis_batches(book(2), self.settings)
        payload['chapters'][0]['group_target'] = 0
        payload['chapters'][1].update(group_target=1, excluded_scene_anchors=['c2p1'])
        api = Model(reply('c1p3', 'c2p1', 'c2p2', 'c2p3', 'c2p4'))
        result = planner.extract(api, payload)
        self.assertEqual(api.requests[0][1]['scene_request']['batch_target'], 1)
        self.assertEqual([s['anchor'] for s in result['scenes']], ['c2p3'])

    def test_defaults_and_memory(self):
        self.assertTrue(app.DEFAULTS['allow_empty_scenes'])
        self.assertTrue(app.DEFAULTS['limit_scene_output'])
        self.assertEqual(planner.analysis_budget({}), (2, 200000))
        expected = {'analysis_batch_scene_limit': 100, 'card_concurrency': 4, 'cards_per_batch': 12,
                    'scene_output_tokens_per_scene': 4096}
        for field, value in expected.items():
            self.assertEqual(app.DEFAULTS[field], value)
            with self.assertRaises(ValueError):
                app.clean_settings({**self.settings, field: 0})
        custom = {field: value + 1 for field, value in expected.items()}
        self.assertEqual(app.clean_settings(self.settings)['scene_output_base_tokens'], 4096)
        self.assertEqual(app.clean_settings({**self.settings, 'scene_output_base_tokens': 0})['scene_output_base_tokens'], 0)
        with self.assertRaises(ValueError):
            app.clean_settings({**self.settings, 'scene_output_base_tokens': -1})
        custom['scene_output_base_tokens'] = 512
        custom['limit_scene_output'] = False
        with patch.object(app, 'DATA', self.folder):
            app.remember_defaults(app.clean_settings(dict(self.settings, allow_empty_scenes=False,
                                                         context_split_percent=72, **custom)))
            saved = app.load_defaults()
            self.assertFalse(saved['allow_empty_scenes'])
            self.assertEqual(saved['context_split_percent'], 72)
            self.assertEqual({field: saved[field] for field in custom}, custom)
        with self.assertRaises(ValueError):
            app.clean_settings(dict(self.settings, allow_empty_scenes=1))
        with self.assertRaises(ValueError):
            app.clean_settings(dict(self.settings, limit_scene_output=1))

    def test_context_display_units_preserve_token_budget(self):
        legacy = {'api_model': 'test', 'context_window': 131072}
        self.assertEqual(app.clean_settings(legacy)['context_window_unit'], 'K')
        self.assertEqual(app.clean_settings({'api_model': 'test'})['context_window_unit'], 'M')
        with patch.object(app, 'DATA', self.folder):
            app.remember_defaults(app.clean_settings(dict(legacy, context_window_unit='M')))
            saved = app.load_defaults()
            self.assertEqual(saved['context_window_unit'], 'M')
            self.assertEqual(planner.analysis_budget(saved), (2, 26214))
        with self.assertRaises(ValueError):
            app.clean_settings(dict(legacy, context_window_unit='G'))

    def test_output_scene_budget_preserves_group_targets_and_text(self):
        novel = book(4)
        for chapter in novel['chapters']:
            for paragraph in chapter['paragraphs']:
                paragraph['text'] *= 300
        for mode in ('book', 'group', 'chapter'):
            self.settings.update(mode=mode, target=4, analysis_batch_scene_limit=2, context_window=24000,
                                 context_split_percent=50)
            with self.subTest(mode=mode):
                batches = planner.analysis_batches(novel, self.settings)
                ratio, budget = planner.analysis_budget(self.settings)
                totals = Counter()
                paragraphs = []
                for batch in batches:
                    targets = {row['scene_group']: row['group_target'] for row in batch['chapters']}
                    self.assertLessEqual(sum(targets.values()), 2)
                    self.assertLessEqual(planner.request_tokens(batch, ratio, planner.extraction_instructions(batch)),
                                         budget)
                    totals.update(targets)
                    paragraphs.extend(p for row in batch['chapters'] for p in row['paragraphs'])
                self.assertEqual(totals, {first + 1: target for first, _, target in planner.quotas(mode, 4, 2, 4)})
                self.assertEqual(paragraphs, [p for row in novel['chapters'] for p in row['paragraphs']])

    def test_whole_chapters_move_to_the_next_batch_at_the_scene_limit(self):
        novel = book(5)
        self.settings.update(target=3, analysis_batch_scene_limit=7)
        batches = planner.analysis_batches(novel, self.settings)
        self.assertEqual([[row['number'] for row in batch['chapters']] for batch in batches], [[1, 2], [3, 4], [5]])
        for row in (row for batch in batches for row in batch['chapters']):
            self.assertEqual(row['paragraphs'], novel['chapters'][row['number'] - 1]['paragraphs'])
        self.settings['analysis_batch_scene_limit'] = 2
        batches = planner.analysis_batches(book(1), self.settings)
        self.assertEqual([batch['chapters'][0]['group_target'] for batch in batches], [2, 1])

    def test_reuses_hash_only_analysis_created_before_the_output_limit(self):
        novel = book(2)
        self.settings.update(mode='book', target=4, analysis_batch_scene_limit=2)
        old, = planner.analysis_batches(novel, self.settings, limit_scenes=False)
        old_key = app.analysis_checkpoint_key(old, None)
        old_result = reply('c1p1')
        del old_result['scenes'][0]['time_block']
        (self.folder / 'analysis-batches.json').write_text(json.dumps({old_key: old_result}), encoding='utf-8')
        results = self.extract(novel, Model())
        self.assertEqual(list(results), [old_key])
        self.assertEqual(results[old_key]['analysis_scope']['targets'], {'1': 4})
        _, scenes = planner.select(novel, results, self.settings)
        self.assertIsNone(scenes[0]['time_block'])

    def test_character_card_batches_run_concurrently_and_resume_missing_cards(self):
        self.settings.update(card_concurrency=2, cards_per_batch=2)
        state = {'settings': self.settings, 'cards': {}}
        evidence = {key: {'name': key} for key in ('a', 'b', 'c', 'd')}
        both_running = threading.Barrier(2)

        def cards_for(api, entries, settings, *, batch_number, batch_total, supplement):
            self.assertEqual(batch_total, 2)
            self.assertFalse(supplement)
            both_running.wait(timeout=5)
            if batch_number == 1:
                raise ValueError('first batch failed')
            return entries

        with patch.object(planner, 'cards_for', side_effect=cards_for):
            with self.assertRaisesRegex(ValueError, 'first batch failed'):
                app.collect_character_cards(self.folder, state, None, None, evidence)
        self.assertEqual(set(app.read(self.folder)['cards']), {'c', 'd'})
        with patch.object(planner, 'cards_for', return_value={'a': evidence['a'], 'b': evidence['b']}) as finish:
            app.collect_character_cards(self.folder, state, None, None, evidence)
        self.assertEqual(set(finish.call_args.args[1]), {'a', 'b'})
        self.assertEqual(app.read(self.folder)['cards'], evidence)

    def test_resplitting_reuses_old_checkpoint_and_keeps_partial_paragraph_coverage(self):
        novel = book(2)
        novel['chapters'][0]['paragraphs'][0]['text'] *= 4000
        settings = {**self.settings, 'mode': 'book', 'target': 4, 'context_window': 9000, 'context_split_percent': 75}
        state = {'settings': settings}
        first = planner.analysis_batches(novel, settings)[0]
        first_paragraph, = first['chapters'][0]['paragraphs']
        length = len(first_paragraph['text'])
        group_target = first['chapters'][0]['group_target']
        original = planner.extract(Model(reply()), first)
        key = app.analysis_checkpoint_key(first, None)
        path = self.folder / 'analysis-batches.json'
        path.write_text(json.dumps({key: original}), encoding='utf-8')
        app.migrate_analysis_scopes(self.folder, state, novel, app.read(self.folder, path.name), {}, None)

        state['settings'] = {**settings, 'context_window': 20000, 'context_split_percent': 75,
                             'tokens_per_han_char': 0.8}
        api = Model(reply())
        results = app.extract_book(self.folder, state, novel, api, None)
        _, pending = api.requests[0]
        remaining = [p for ch in pending['chapters'] for p in ch['paragraphs'] if p['id'] == 'c1p1']
        self.assertEqual(remaining, [{'id': 'c1p1', 'text': ('正文' * 4000)[length:], 'offset': length}])
        self.assertIn('c1p1', pending['chapters'][0]['excluded_scene_anchors'])
        self.assertEqual(pending['chapters'][0]['group_target'], 4 - group_target)
        self.assertEqual({field: results[key][field] for field in original}, original)
        self.assertEqual(len(results), 2)
        self.assertEqual(app.extract_book(self.folder, state, novel, Model(), None), results)

    def test_only_undeclared_shortages_are_retried_and_cached(self):
        novel = book(4)
        api = Model(reply('c1p1', 'c1p2', 'c2p1', 'c4p1', skipped={'2': 1, '3': 2}), reply('c4p2'))
        results = self.extract(novel, api, supplement=True)
        self.assertEqual(len(api.requests), 2)
        self.assertIn('skipped_scenes', api.requests[0][0])
        chapters = api.requests[1][1]['chapters']
        self.assertEqual([(c['number'], c['group_target'], c['excluded_scene_anchors']) for c in chapters],
                         [(4, 1, ['c4p1'])])
        self.assertEqual(results, self.extract(novel, Model(), supplement=True))
        groups, scenes = planner.select(novel, results, self.settings)
        self.assertEqual([g['target'] for g in groups], [2, 1, 0, 2])
        self.assertEqual(sum(s['active'] for s in scenes), 5)

    def test_concentrated_scenes_that_fill_the_quota_need_no_extra_request(self):
        novel = book(1)
        novel['chapters'][0]['paragraphs'] = [{'id': f'c1p{i}', 'text': '正文'} for i in range(1, 31)]
        api = Model(reply('c1p1', 'c1p3'))
        results = self.extract(novel, api)
        self.assertEqual(len(api.requests), 1)
        self.assertEqual(planner.group_shortfalls(novel, results, self.settings), {})

    def test_manual_supplement_fills_only_missing_slots_and_reuses_edited_card(self):
        novel = book(3)
        initial = reply('c1p1', 'c1p2', 'c2p1', skipped={'3': 2})
        api = Model(initial)
        results = self.extract(novel, api)
        self.assertEqual(len(api.requests), 1)
        groups, scenes = planner.select(novel, results, self.settings)
        original = scenes[2]
        original['cast'] = ['hero']
        card = {'name': 'Hero', 'aliases': ['Traveler'], 'traits': ['white hair'],
                'override': {'tag': '', 'traits': ['silver hair']}}
        state = {'id': self.folder.name, 'settings': self.settings, 'groups': groups, 'scenes': scenes,
                 'cards': {'hero': card}, 'supplement_attempt': 'trial'}
        additional = reply('c2p1', 'c2p2', 'c2p3')
        for row in additional['scenes']:
            row['cast'] = ['Traveler']
        api = Model(additional)
        app.supplement_scenes(self.folder, state, novel, api, None)
        self.assertEqual(len(api.requests), 1)
        payload = api.requests[0][1]
        self.assertEqual([row['number'] for row in payload['chapters']], [2])
        self.assertEqual(payload['chapters'][0]['excluded_scene_anchors'], ['c2p1'])
        self.assertEqual(payload['prior_characters'][0]['name'], 'Hero')
        self.assertIs(state['scenes'][2], original)
        self.assertEqual(state['cards'], {'hero': card})
        self.assertEqual([row['id'] for row in state['scenes']], ['c1p1', 'c1p2', 'c2p1', 'c2p2'])
        self.assertEqual(state['scenes'][-1]['cast'], ['hero'])
        self.assertEqual(state['supplement_result'], {'added': 1, 'skipped': 0})
        self.assertEqual(app.missing_scene_counts(state), {})

    def test_supplement_adds_a_named_form_to_an_existing_edited_card(self):
        self.settings['allow_appearance_versions'] = True
        novel = book(1)
        novel['chapters'][0]['paragraphs'][1]['text'] = '勇者变成了巨龙。'
        initial = reply('c1p1')
        initial['scenes'][0]['cast'] = ['hero']
        results = self.extract(novel, Model(initial))
        groups, scenes = planner.select(novel, results, self.settings)
        original = {'name': 'hero', 'traits': ['sharp jaw'], 'override': {'tag': '', 'traits': ['silver hair']}}
        state = {'settings': self.settings, 'operation': 'supplement', 'groups': groups, 'scenes': scenes,
                 'cards': {'hero': original}, 'supplement_attempt': 'trial'}
        additional = reply('c1p2')
        additional['scenes'][0].update(cast=['hero'], cast_versions={'hero': '龙形'})
        additional['observations'] = [{'anchor': 'c1p2', 'name': 'hero', 'appearance': '巨龙',
                                        'appearance_version': {'name': '龙形', 'quote': '变成了巨龙'}}]
        colors = {'hair_color': 'not applicable', 'eye_color': 'red eyes', 'skin_color': 'dark scales'}
        profile = {'traits': [], 'colors': colors, 'inferred': False, 'inferred_colors': []}
        alternate = {**profile, 'name': '巨龙形态', 'sources': ['龙形'],
                     'body_form': 'giant dragon', 'clothing_policy': 'none'}
        record = {**profile, 'default_appearance_name': '人形', 'default_appearance_sources': [],
                  'appearance_versions': [alternate]}
        app.supplement_scenes(self.folder, state, novel, Model(additional, {'cards': {'hero': record}}), None)
        self.assertEqual(state['cards']['hero']['override']['traits'], ['silver hair'])
        self.assertIn('giant dragon', planner.scene_styling(state['scenes'][-1], state['cards'])['hero']['appearance'])
        self.assertIn('silver hair', planner.scene_styling(state['scenes'][0], state['cards'])['hero']['appearance'])

    def test_strict_mode_ignores_skips_on_both_passes(self):
        self.settings['allow_empty_scenes'] = False
        novel = book(1)
        api = Model(reply(skipped={'1': 2}), reply('c1p1', skipped={'1': 1}))
        groups, scenes = planner.select(novel, self.extract(novel, api, supplement=True), self.settings)
        self.assertEqual(len(api.requests), 2)
        self.assertTrue(all('No voluntary skips' in system for system, _ in api.requests))
        self.assertEqual((groups[0]['target'], groups[0]['skipped_scenes'], len(scenes)), (2, 0, 1))

    def test_invalid_skips_and_duplicate_anchors(self):
        batch = planner.analysis_batches(book(1), self.settings)[0]
        for bad in [None, [], {'1': 0}, {'1': -1}, {'1': True}, {'1': '1.3'}, {'1': 1.3}, {'2': 1}, {'1': 2}]:
            result = planner.extract(Model(reply('c1p1', skipped=bad)), batch)
            self.assertEqual(result['skipped_scenes'], {'1': 0})
        result = planner.extract(Model(reply('c1p1', 'c1p1', skipped={'1': 1})), batch)
        self.assertEqual(result['skipped_scenes'], {'1': 1})

    def test_grouped_quota_and_rounded_tail(self):
        self.settings['mode'] = 'group'
        novel = book(3)
        api = Model(reply('c1p1', skipped={'3': 1}), reply('c1p1', 'c2p1'))
        groups, scenes = planner.select(novel, self.extract(novel, api, supplement=True), self.settings)
        supplement = api.requests[1][1]['chapters']
        self.assertEqual([(c['scene_group'], c['group_target']) for c in supplement], [(1, 1), (1, 1)])
        self.assertEqual([g['target'] for g in groups], [2, 0])
        self.assertEqual(len(scenes), 2)

    def test_book_supplement_cannot_reopen_skip(self):
        self.settings.update(mode='book', target=3)
        novel = book(2)
        api = Model(reply('c1p1', skipped={'1': 1}), reply('c2p1', 'c2p2'))
        groups, scenes = planner.select(novel, self.extract(novel, api, supplement=True), self.settings)
        self.assertEqual(groups[0]['target'], 2)
        self.assertEqual(sum(s['active'] for s in scenes), 2)
        self.assertEqual(api.requests[1][1]['chapters'][0]['group_target'], 1)

    def test_split_quota_counts_intentional_skips_against_their_own_share(self):
        self.settings.update(mode='book', target=4)
        novel = book(2)
        batch = planner.analysis_batches(novel, self.settings)[0]
        def fragment(index, skips):
            part = dict(batch, chapters=[dict(batch['chapters'][index], group_target=2)])
            return planner.extract(Model(reply(f'c{index + 1}p1', skipped=skips)), part)
        results = {'a': fragment(0, {'1': 1}), 'b': fragment(1, {'1': 1})}
        self.assertEqual(planner.group_shortfalls(novel, results, self.settings), {})
        results['b'] = fragment(1, None)
        self.assertEqual(planner.group_shortfalls(novel, results, self.settings)[0]['target'], 1)

    def test_analysis_allocates_exact_totals_when_book_group_or_chapter_splits(self):
        novel = book(4)
        for chapter in novel['chapters']:
            for paragraph in chapter['paragraphs']:
                paragraph['text'] *= 700
        for mode in ('book', 'group', 'chapter'):
            with self.subTest(mode=mode):
                settings = {**self.settings, 'mode': mode, 'context_window': 9000, 'context_split_percent': 75}
                batches = planner.analysis_batches(novel, settings)
                self.assertGreater(len(batches), 4)
                totals = {}
                owners = set()
                for batch in batches:
                    for group, target in {row['scene_group']: row['group_target'] for row in batch['chapters']}.items():
                        totals[group] = totals.get(group, 0) + target
                    available = {p['id'] for row in batch['chapters'] for p in row['paragraphs']
                                 if p['id'] not in row.get('excluded_scene_anchors', ())}
                    self.assertFalse(owners.intersection(available))
                    owners.update(available)
                expected = {first + 1: target for first, _, target in planner.quotas(mode, 2, 2, 4)}
                self.assertEqual(totals, expected)
                self.assertEqual(len(owners), 16)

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
