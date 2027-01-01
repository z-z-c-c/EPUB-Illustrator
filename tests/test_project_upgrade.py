"""Released c225038 projects. All files and runs are confined to temporary directories."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zipfile import ZipFile

import app
import planner
import project_upgrade
import tree_editor
import wardrobe
from test_scene_quotas import Model, reply


class ReleaseTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = Path(tmp.name)
        with patch.object(app, 'DATA', data):
            state = app.create_project(b'First paragraph.\nSecond paragraph.\nThird paragraph.', {}, source_format='txt')
        self.folder = data / state['id']
        self.path = self.folder / 'project.json'
        self.backup = self.folder / 'project.before-form-tree.json'
        state.pop('form_tree_version')
        state.pop('local_clothing_settings')
        settings = state['settings']
        for field in ('allow_appearance_versions', 'allow_model_clothing_exclusion', *app.CARD_SETTINGS,
                      *app.IDENTITY_SETTINGS, *app.SCENE_OUTPUT_SETTINGS, 'analysis_batch_scene_limit'):
            settings.pop(field, None)
        settings.update(translate_features=False, hq_enabled=False, api_model='test', target=2, context_window=12000,
                        context_split_percent=100, tokens_per_han_char=2)
        state.update(status='paused', stage='planning', operation='analyze')
        self.state = state
        self.book = app.read(self.folder, 'book.json')

    def write(self):
        raw = json.dumps(self.state, ensure_ascii=False).encode()
        self.path.write_bytes(raw)
        return raw

    def test_local_clothing_choices_preserve_old_values_once(self):
        from test_tree_editor import example
        self.state.update(form_tree_version=1, cards=example()['cards'])
        card = self.state['cards']['C']
        for key in ('form_tree', 'initial_form_tree'):
            forms = card[key]['forms']
            forms['F1'].update(clothing_policy='grounded', wardrobe={'mode': 'random'})
            forms['F3']['clothing_policy'] = 'auto'
        raw = self.write()
        state = app.read(self.folder)
        self.assertEqual(raw, self.path.read_bytes())
        for key in ('form_tree', 'initial_form_tree'):
            forms = state['cards']['C'][key]['forms']
            self.assertEqual(forms['F2']['clothing_policy'], 'grounded')
            self.assertEqual(forms['F3']['clothing_policy'], 'auto')
            self.assertEqual(forms['F3']['wardrobe']['mode'], 'random')
        forms = state['cards']['C']['form_tree']['forms']
        forms['F4'] = dict(name='新形态', parent_id='F1')
        app.save(self.folder, state)
        reopened = app.read(self.folder)
        self.assertEqual(reopened['cards']['C']['form_tree']['forms'], forms)

    def completed(self):
        original = dict(id='shirt', group='top', prompt='white shirt', source='original', anchor='c1p1')
        closet = dict(enabled=True, required_groups=['top'], mode='ai_outfit',
                      groups=[dict(id='G', label='护甲', conflicts=['top'])], items=[original],
                      outfits=[dict(id='day', name='日常', item_ids=['shirt'])])
        card = dict(name='阿青', traits=['black hair'], override=dict(tag='hero', traits=['elf', 'elf']),
                    evidence=[], wardrobe=closet, original_clothes=[original])
        self.state.update(status='ready', operation='idle', stage='complete',
                          cards={'a': card, 'b': dict(name='小林', english='brown eyes, scarf')},
                          groups=[dict(id=0, target=2)], exports=[dict(filename='illustrated-001.epub', count=1, target=2)])
        for i, p in enumerate(self.book['chapters'][0]['paragraphs']):
            sid = p['id']
            candidate = dict(id='old', file='a' * 32 + '.png', media='image/png', hq=.92, seed=42,
                             positive='original prompt', negative='blur', status='done')
            self.state['scenes'].append(dict(id=sid, chapter=0, anchor=sid, active=i < 2, group=0,
                cast=['a', 'b'], positive='forest', negative='blur', title=sid, summary='rain',
                people={k: dict(position='center', action='reading', props=[]) for k in ('a', 'b')},
                looks={'a': dict(mode='manual', items=[original], outfit_id='day', outfit_name='日常')},
                candidates=[candidate], selected='old', manual_selection=True, skipped=i == 1))
        (self.folder / 'images' / ('a' * 32 + '.png')).write_bytes(b'test image fixture')
        (self.folder / 'illustrated-001.epub').write_bytes(b'old export')
        return self.write()

    def test_completed_open_idempotent_and_export(self):
        raw = self.completed()
        with patch.object(app, 'TextAPI', side_effect=AssertionError), patch.object(app, 'ComfyAPI', side_effect=AssertionError):
            state = app.read(self.folder)
            self.assertEqual(self.backup.read_bytes(), raw)
            saved = self.path.read_bytes()
            with patch.object(app, 'atomic', side_effect=AssertionError):
                self.assertEqual(state, app.read(self.folder))
                view = app.details(self.folder, state)
                self.assertIn('tree_view', view['cards']['a'])
            self.assertEqual(saved, self.path.read_bytes())
            for key, expected in [('a', 'hero, elf, elf'), ('b', 'brown eyes, scarf')]:
                card = state['cards'][key]
                self.assertEqual(card['released_card'], self.state['cards'][key])
                self.assertEqual(card['initial_form_tree'], card['form_tree'])
                self.assertEqual(planner.card_appearance(planner.card_for_version(card, '')), expected)
                self.assertFalse(view['cards'][key]['tree_view']['tree']['forms']['F1']['resolved']['fields'])
            card = state['cards']['a']
            self.assertEqual(planner.card_for_version(card, '')['wardrobe'], self.state['cards']['a']['wardrobe'])
            self.assertEqual(state['exports'], self.state['exports'])
            for before, after in zip(self.state['scenes'], state['scenes']):
                self.assertEqual(before, {k: v for k, v in after.items() if k != 'tree_bindings'})
                self.assertEqual(after['tree_bindings']['a']['analyzed_form_id'], 'F1')
                self.assertIn('white shirt', planner.compose(after, state['cards'], state['settings'])[0])
            app.finished_book(self.folder, state, self.book)
            self.assertEqual((self.folder / 'illustrated-001.epub').read_bytes(), b'old export')
            with ZipFile(self.folder / 'illustrated-002.epub') as archive:
                self.assertEqual(archive.testzip(), None)
                self.assertTrue(any(archive.read(entry) == b'test image fixture' for entry in archive.namelist()))

    def test_unknown_or_inconsistent_data_never_overwrites(self):
        self.completed()
        before = deepcopy(self.state)
        for update in (dict(form_groups={}), dict(appearance_versions={}), dict(traits=[]),
                       dict(wardrobe={'groups': [{'id': 'broken', 'conflicts': ['gone']}]})):
            self.state = deepcopy(before)
            self.state['cards']['b'].update(update)
            raw = self.write()
            with self.assertRaises(ValueError):
                app.read(self.folder)
            self.assertEqual(raw, self.path.read_bytes())
            self.assertFalse(self.backup.exists())
        self.state = dict(before, form_tree_version=999)
        raw = self.write()
        with self.assertRaises(ValueError):
            app.read(self.folder)
        self.assertEqual(raw, self.path.read_bytes())

    def test_listing_and_unreleased_projects_are_read_only(self):
        raw = self.completed()
        self.assertEqual(app.project_listing(self.path)['id'], self.folder.name)
        self.assertEqual(self.path.read_bytes(), raw)
        self.state['settings']['allow_appearance_versions'] = True
        self.state['cards']['a']['form_groups'] = {}
        raw = self.write()
        expected = dict(self.state, settings=dict(self.state['settings'], context_split_percent=75))
        self.assertEqual(app.read(self.folder), expected)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertFalse(self.backup.exists())
        self.path.write_bytes(b'{')
        self.assertEqual(app.project_listing(self.path)['status'], 'error')
        self.assertEqual(self.path.read_bytes(), b'{')

    def test_damaged_scene_and_unmatched_cache_keep_originals(self):
        self.completed()
        self.state['scenes'][0].pop('anchor')
        raw = self.write()
        with self.assertRaises(ValueError):
            app.read(self.folder)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertFalse(self.backup.exists())
        self.state['scenes'] = []
        self.write()
        state = app.read(self.folder)
        cache = self.folder / 'analysis-batches.json'
        raw = json.dumps({'unknown': reply('c1p1')}).encode()
        cache.write_bytes(raw)
        api = Model()
        with self.assertRaisesRegex(ValueError, '无法核对旧分析缓存'):
            app.extract_book(self.folder, state, self.book, api, None)
        self.assertFalse(api.requests)
        self.assertEqual(cache.read_bytes(), raw)

    def test_write_failure_can_retry(self):
        raw = self.completed()
        write = app.atomic
        def fail(path, content):
            if path == self.path:
                raise OSError('full')
            write(path, content)
        with patch.object(app, 'atomic', side_effect=fail), self.assertRaises(OSError):
            app.read(self.folder)
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(self.backup.read_bytes(), raw)
        self.assertEqual(app.read(self.folder)['form_tree_version'], project_upgrade.VERSION)

    def test_paused_card_batch_resumes_only_missing_card(self):
        self.completed()
        self.state.update(operation='analyze', status='paused', stage='planning',
                          evidence={k: dict(name=c['name'], evidence=[]) for k, c in self.state['cards'].items()})
        del self.state['cards']['b']
        self.write()
        state = app.read(self.folder)
        before = deepcopy(state['cards']['a'])
        model = Mock()
        def ask(system, payload, validate, **kwargs):
            self.assertEqual(list(payload['characters']), ['b'])
            self.assertIn('F1', payload['characters']['b']['form_templates'])
            row = dict(traits=['freckles'], inferred=False, inferred_colors=[],
                       colors=dict(hair_color='red hair', eye_color='blue eyes', skin_color='tan skin'))
            return validate(dict(cards={'b': dict(forms={'F1': row})}))
        model.ask.side_effect = ask
        app.analyze_book(self.folder, state, self.book, model, None)
        self.assertEqual(state['cards']['a'], before)
        self.assertEqual(state['scenes'][0]['tree_bindings']['b']['analyzed_form_id'], 'F1')
        app.analyze_book(self.folder, app.read(self.folder), self.book, model, None)
        model.ask.assert_called_once()

    def test_released_digest_and_new_limits(self):
        self.write()
        state = app.read(self.folder)
        book = dict(chapters=[dict(title='A', paragraphs=[dict(id='c1p1', text='山'*4000),
                                                         dict(id='c1p2', text='海'*2000)])])
        # Generated by main c225038 with the above data, before any scope metadata existed.
        first = '9c6fe10cab53da056654c6d559f0abb715589a0ecc2a64bfecdb0eb0e6264f2d'
        path = self.folder / 'analysis-batches.json'
        raw = json.dumps({first: dict(reply('c1p1'), profiles_analyzed=True)}).encode()
        path.write_bytes(raw)
        app.migrate_analysis_scopes(self.folder, state, book, app.read(self.folder, path.name), {}, None)
        self.assertEqual((self.folder / 'analysis-batches.before-form-tree.json').read_bytes(), raw)
        state['settings']['context_window'] = 100000
        api = Model(reply('c1p2'))
        results = app.extract_book(self.folder, state, book, api, None)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(api.requests), 1)
        chapter, = api.requests[0][1]['chapters']
        self.assertEqual(chapter['paragraphs'], book['chapters'][0]['paragraphs'][1:])
        self.assertEqual(chapter['group_target'], 1)
        self.assertEqual(app.extract_book(self.folder, state, book, Model(), None), results)

    def test_chapter_cache_and_released_automatic_supplement(self):
        self.write()
        state = app.read(self.folder)
        old = self.folder / 'analysis.json'
        old.write_text(json.dumps({'1:0': reply('c1p1')}), encoding='utf8')
        cache = {'old-supplement': dict(reply('c1p2'), supplement=True)}
        (self.folder / 'analysis-batches.json').write_text(json.dumps(cache), encoding='utf8')
        results = app.extract_book(self.folder, state, self.book, Model(), None)
        self.assertEqual(set(results), {'1:0', 'old-supplement'})
        self.assertEqual(len(planner.select(self.book, results, state['settings'])[1]), 2)

    def test_partial_chapter_uses_remaining_quota(self):
        self.write()
        state = app.read(self.folder)
        book = dict(chapters=[dict(title='x', paragraphs=[dict(id='c1p1', text='a'*6000),
                                                         dict(id='c1p2', text='b'*1000)])])
        (self.folder / 'analysis.json').write_text(json.dumps({'1:0': reply('c1p1')}), encoding='utf8')
        api = Model(reply('c1p2'))
        results = app.extract_book(self.folder, state, book, api, None)
        self.assertEqual(len(results), 2)
        chapter, = api.requests[0][1]['chapters']
        self.assertEqual(chapter['paragraphs'], book['chapters'][0]['paragraphs'][1:])
        self.assertEqual(chapter['group_target'], 1)

    def test_paused_render_resumes_submitted_job(self):
        self.completed()
        self.state.update(status='paused', operation='render_initial', stage='drawing')
        scene = self.state['scenes'][1]
        scene.update(skipped=False, manual_selection=False, selected=None, candidates=[])
        # Released compose kept repeated traits and had no per-position metadata.
        prompt = ('anime-style illustration.best quality,\nforest\n'
                  'Person 1: center, hero, elf, elf, white shirt, reading\n'
                  'Person 2: center, brown eyes, scarf, reading')
        scene['candidates'].append(dict(id='b'*32, prompt_id='queued', status='submitted', attempts=1,
                                        looks=scene['looks'], positive=prompt, negative='blur'))
        self.write()
        stop = app.JobStop()
        with patch.dict(app.JOBS, {self.folder.name: stop}), patch.object(app, 'ComfyAPI') as provider, \
                patch.object(app.TextAPI, 'ask_scene_prompts', side_effect=AssertionError):
            server = provider.return_value
            server.result.return_value = (b'completed', 'image/png')
            app.run(self.folder, '', stop)
        state = app.read(self.folder)
        self.assertEqual(state['status'], 'ready', state['message'])
        server.result.assert_called_once_with('queued')
        server.submit.assert_not_called()
        self.assertEqual(state['scenes'][0]['selected'], 'old')
        self.assertEqual(state['scenes'][1]['selected'], 'b'*32)

    def test_group_count_is_distinct_from_explicit_positions(self):
        self.completed()
        state = app.read(self.folder)
        card = state['cards']['a']
        card['form_tree']['forms']['F1']['subject_kind'] = 'group'
        app.tree_cards.project(card)
        row = dict(cast=['a'], cast_counts={'a': 3})
        self.assertEqual(wardrobe.cast_slots(row, state['cards']), {'a': 'a'})
        row['tree_bindings'] = {'a @2': {'analyzed_form_id': 'F1'}}
        self.assertEqual(list(wardrobe.cast_slots(row, state['cards'])), ['a', 'a @2'])
