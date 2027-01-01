import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import identities
import novel_analysis
import planner
import providers
import tree_cards


def response(data):
    return {'choices': [{'message': {'content': json.dumps(data)}, 'finish_reason': 'stop'}]}


def node(fid, name, parent=None, **kw):
    return dict(id=fid, name=name, parent_id=parent, **kw)


def turns(chapter, person=None, fid=None, **extras):
    pid = f'c{chapter}p1'
    people = [person] if person else []
    observations = [dict(id=p['id'], name=p['name'], anchor=pid) for p in people]
    scene = dict(anchor=pid, summary='arrival', cast=[p['id'] for p in people])
    if fid:
        scene['cast_versions'] = {person['id']: fid}
    return (dict(scene_candidates=[dict(anchor=pid)], characters=people, observations=observations),
            dict(scenes=[scene], **extras))


def card(*ids):
    return dict(forms={fid: dict(traits=['freckles'], colors=dict(hair_color='black hair',
                     eye_color='brown eyes', skin_color='tan skin'), body_form='tall',
                     form_kind='humanoid', inferred=False, inferred_colors=[]) for fid in ids})


class DirectForms(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.settings = dict(app.DEFAULTS, translate_features=False, mode='chapter', target=1, analysis_batch_scene_limit=1,
                             api_model='test', log_raw_scene_responses=False)
        self.state = dict(settings=self.settings, cards={}, scenes=[], form_tree_version=1)
        self.api = providers.TextAPI(self.settings, '', scene_log_dir=self.folder)
        self.book = dict(chapters=[dict(title='Story', paragraphs=[
            dict(id=f'c{i}p1', text='King arrives.'), dict(id=f'c{i}p2', text='Wings appear.')])
            for i in range(1, 4)])
        self.owner = novel_analysis.stable_id('P', 'king')
        self.first = dict(id='C1', name='King', last_form_id='B',
                          forms=[node('A', 'boy'), node('B', 'bird', 'A')])

    def run_book(self, replies, cards=False):
        run = app.analyze_book if cards else app.extract_book
        with patch('providers.request', side_effect=[x if isinstance(x, Exception) else response(x)
                                                     for x in replies]) as request:
            result = run(self.folder, self.state, self.book, self.api, None)
        return result, [call.args[1]['messages'] for call in request.call_args_list]

    def test_split_percentage_and_reserve_are_applied_once(self):
        for configured, expected in ((-10, 0), (0, 0), (20, 20), (50, 50), (75, 75), (100, 75)):
            settings = dict(self.settings, context_window=1_000_000, context_split_percent=configured)
            self.assertEqual(app.project_settings(settings)['context_split_percent'], expected)
            self.assertEqual(planner.analysis_budget(settings)[1], expected * 10000)
            self.assertEqual(planner.analysis_input_budget({}, settings)[1], expected * 9000)

    def test_oversized_roster_survives_both_turns(self):
        self.settings.update(context_window=100_000, context_split_percent=50)
        self.book['chapters'] = self.book['chapters'][:2]
        appearance = 'wings ' * 30000 + 'last detail'
        self.first['forms'][1]['appearance'] = appearance
        plan, scene = turns(1, self.first, 'A')
        plan['observations'][0].update(form_id='A', clothes=[dict(group='top', prompt='blue shirt')])
        results, calls = self.run_book([plan, scene, *turns(2, dict(id=self.owner, name='King'), 'B')])
        self.assertEqual(len(results), 2)
        for messages in calls[2:]:
            prior, = json.loads(messages[1]['content'])['prior_characters']
            self.assertEqual(prior['forms'][1]['appearance'], appearance)
            self.assertEqual(prior['original_clothes'][0]['prompt'], 'blue shirt')
            self.assertEqual(prior['last_form_id'], 'B')

    def test_all_long_observations_reach_card_request(self):
        self.book['chapters'] = self.book['chapters'][:1]
        plan, scene = turns(1, self.first, 'A')
        descriptions = ['x' * 650 + str(i) for i in range(21)]
        plan['observations'] = [dict(id='C1', name='King', form_id='A', anchor='c1p1',
                                     appearance=value) for value in descriptions]
        results, _ = self.run_book([plan, scene])
        _, shots = planner.select(self.book, results, self.settings)
        with patch('identities.audit', return_value={}):
            records = identities.resolve(self.book, shots, results, self.api)
        request = tree_cards.request(records['king'])
        for rows in (request['evidence'], request['form_templates']['A']['evidence']):
            self.assertEqual([row['description'] for row in rows], descriptions)

    def test_absence_offscreen_change_resume_and_reveal(self):
        plan, scene = turns(1, self.first, 'A')
        plan['observations'].append(dict(id='C1', name='King', anchor='c1p2', form_id='B', appearance='wings'))
        with self.assertRaisesRegex(providers.ProviderError, 'offline'):
            self.run_book([plan, scene, *turns(2), providers.ProviderError('offline')])
        changed = dict(id=self.owner, name='Merlin', last_form_id='B', forms=[
            node('A', 'young'), node('X', 'half', 'A'), node('B', 'adult', 'X')])
        results, calls = self.run_book(turns(3, changed, 'X'))
        self.assertEqual(len(calls), 2)
        prior, = json.loads(calls[0][1]['content'])['prior_characters']
        self.assertEqual((prior['id'], prior['last_form_id']), (self.owner, 'B'))
        self.assertEqual([f['id'] for f in prior['forms']], ['A', 'B'])
        for word in ('BATCH_START', 'BATCH_END', 'ranges', 'reparent', 'prior_form', 'interval'):
            self.assertNotIn(word, str(calls))
        self.assertIn('last_form_id', calls[0][0]['content'])
        self.assertIn('cast_versions', calls[1][-1]['content'])
        first, absent, third = results.values()
        self.assertEqual(first['scenes'][0]['cast_versions'], {'Merlin': 'boy'})
        self.assertEqual(first['last_forms'], [dict(name='Merlin', last_form_id='B')])
        self.assertEqual(absent['last_forms'], [])
        self.assertEqual(first['form_designs'][1]['parent_id'], 'X')
        self.assertEqual(third['scenes'][0]['cast_versions'], {'Merlin': 'half'})
        self.assertNotIn('form_ranges', str(results))
        self.assertEqual(self.run_book([])[0], results)

    def test_bilingual_analysis_preserves_source_clothing_and_form_overrides(self):
        self.settings['translate_features'] = True
        self.book['chapters'] = self.book['chapters'][:1]
        plan, scene = turns(1, self.first, 'B')
        plan['observations'][0].update(form_id='B', clothes=[
            dict(group='top', prompt='绿色外套', prompt_en='green coat')])
        profile = dict(traits=['雀斑'], colors=dict(hair_color='黑发', eye_color='棕眼', skin_color='棕色皮肤'),
                       body_form='高挑', form_kind='humanoid', inferred=False, inferred_colors=[])
        replies = dict(forms=dict(A=profile, B=dict(profile, private_traits=['翅膀'])),
                       translations={'雀斑': 'freckles', '黑发': 'black hair', '棕眼': 'brown eyes',
                                     '棕色皮肤': 'tan skin', '高挑': 'tall', '翅膀': 'wings'})
        _, requests = self.run_book([plan, scene, dict(cards={'king': replies})], cards=True)
        self.assertIn('prompt_en', str(requests[0]))
        saved = self.state['cards']['king']
        self.assertEqual(saved['language_pairs']['绿色外套']['en'], 'green coat')
        app.translate_for_render(self.folder, self.state, None, None)
        with patch.object(self.api, 'ask_scene_prompts', return_value={}) as prompts:
            planner.choose_prompts(self.api, self.state['scenes'], self.book, self.state['cards'], self.settings)
        self.assertIn('wings', prompts.call_args.args[1]['scenes'][self.state['scenes'][0]['id']]['cast'][0]['fixed_appearance'])

    def test_second_turn_revision_to_cards_slots_and_wardrobe(self):
        self.book['chapters'] = self.book['chapters'][:1]
        plan, scene = turns(1, self.first, 'B', characters=[
            dict(id='C1', last_form_id='C', forms=[node('A', 'child'), node('B', 'bird', 'A'),
                                                 node('C', 'grown', 'B')])])
        plan['observations'][0].update(form_id='B', clothes=[dict(group='top', prompt='green top')])
        scene['scenes'][0]['simultaneous_forms'] = {'C1': [{'id': 'B'}, {'id': 'A'}]}
        _, calls = self.run_book([plan, scene, dict(cards={'king': card('A', 'B', 'C')})], cards=True)
        self.assertEqual(len(calls), 3)
        saved = self.state['cards']['king']['form_tree']['forms']
        self.assertEqual(saved['A']['name'], 'child')
        self.assertEqual(saved['B']['original_clothes'][0]['prompt'], 'green top')
        self.assertEqual(saved['C']['parent_id'], 'B')
        scene, = self.state['scenes']
        self.assertEqual([r['analyzed_form_id'] for r in scene['tree_bindings'].values()], ['B', 'A'])
        with patch.object(self.api, 'ask_scene_prompts', return_value={}) as prompts:
            planner.choose_prompts(self.api, [scene], self.book, self.state['cards'], self.settings)
        self.assertIn('fixed_appearance', str(prompts.call_args))

    def test_merge_redirects_old_scenes_last_and_clothes(self):
        plan, scene = turns(1, self.first, 'B')
        plan['observations'][0].update(form_id='B', clothes=[dict(group='top', prompt='green top')])
        merged = dict(id=self.owner, name='King', last_form_id='A',
                      forms=[node('A', 'king', merged_ids=['B'])])
        results, calls = self.run_book([plan, scene, *turns(2, merged), *turns(3)])
        first = next(iter(results.values()))
        self.assertEqual(first['scenes'][0]['cast_versions'], {'King': 'boy'})
        self.assertEqual(first['last_forms'][0]['last_form_id'], 'A')
        self.assertEqual(first['observations'][0]['clothes'][0]['form_id'], 'A')
        prior, = json.loads(calls[4][1]['content'])['prior_characters']
        self.assertEqual([f['id'] for f in prior['forms']], ['A'])
        self.assertEqual(self.run_book([])[0], results)

    def test_unchanged_tree_and_absent_illustration(self):
        first, scene = turns(1, self.first, 'A')
        scene['scenes'][0]['cast'] = []
        del scene['scenes'][0]['cast_versions']
        changed = dict(id=self.owner, name='King', last_form_id='A')
        results, calls = self.run_book([first, scene, *turns(2, changed, 'B'), *turns(3)])
        prior, = json.loads(calls[4][1]['content'])['prior_characters']
        self.assertEqual(prior['last_form_id'], 'A')
        self.assertEqual(len(prior['forms']), 2)
        _, shots = planner.select(self.book, results, self.settings)
        with patch('identities.audit', return_value={}):
            entries = identities.resolve(self.book, shots, results, self.api)
        self.assertEqual(set(tree_cards.templates(entries['king'])), {'A', 'B'})

    def test_shortage_retry_keeps_the_tree_and_supplies_offscreen_state(self):
        self.book['chapters'] = self.book['chapters'][:1]
        self.settings.update(target=2, analysis_batch_scene_limit=2)
        plan, scene = turns(1, self.first, 'A')
        delta = dict(scene_candidates=[dict(anchor='c1p2')], characters=[dict(id='C1', last_form_id='A')])
        scene['scenes'].append(dict(anchor='c1p2', summary='wings', cast=[]))
        results, calls = self.run_book([plan, delta, scene])
        self.assertIn('additional_observations', calls[1][-1]['content'])
        self.assertIn('characters', calls[1][-1]['content'])
        result, = results.values()
        self.assertEqual(result['last_forms'][0]['last_form_id'], 'A')
        self.assertEqual(len(result['form_designs']), 2)
        self.assertFalse(app.allow_supplement(self.state))
        self.settings['allow_appearance_versions'] = False
        self.assertTrue(app.allow_supplement(self.state))

    def test_scene_retry_and_saved_plan_never_guess_from_end_state(self):
        self.book['chapters'] = self.book['chapters'][:1]
        del self.first['last_form_id']
        plan, missing = turns(1, self.first)
        with self.assertRaisesRegex(providers.ProviderError, 'offline'):
            self.run_book([plan, providers.ProviderError('offline')])
        _, good = turns(1, self.first, 'A', characters=[dict(id='C1', last_form_id='B')])
        results, calls = self.run_book([missing, good])
        self.assertIn('also report last_form_id', calls[0][-1]['content'])
        self.assertIn('cast_versions', calls[1][-1]['content'])
        self.assertNotIn('ranges', str(calls))
        result, = results.values()
        self.assertEqual(result['last_forms'][0]['last_form_id'], 'B')
        self.assertEqual(result['scenes'][0]['cast_versions'], {'King': 'boy'})

    def test_empty_selection_still_publishes_changes(self):
        self.book['chapters'] = self.book['chapters'][:2]
        plan, _ = turns(1, self.first)
        plan.update(scene_candidates=[], skipped_scenes={'1': 1})
        results, calls = self.run_book([plan, *turns(2, dict(id=self.owner, name='King'), 'B')])
        self.assertEqual(len(calls), 3)
        prior, = json.loads(calls[1][1]['content'])['prior_characters']
        self.assertEqual(prior['last_form_id'], 'B')
        self.assertEqual(next(iter(results.values()))['scenes'], [])

    def test_legacy_open_form_survives_new_absent_batch_and_resume(self):
        old = dict(scene_candidates=[dict(anchor='c1p1')],
                   observations=[dict(id='C1', name='King', anchor='c1p1')],
                   forms=[dict(character_id='C1', id='A', name='child', anchor='c1p1', quote='King',
                               ranges=[{'from':'c1p1', 'through':'BATCH_END'}])])
        with patch.object(planner, 'ANALYSIS_VERSION', 8):
            with self.assertRaises(providers.ProviderError):
                self.run_book([old, turns(1, self.first, 'A')[1], providers.ProviderError('offline')])
        with self.assertRaises(providers.ProviderError):
            self.run_book([*turns(2), providers.ProviderError('offline')])
        results, calls = self.run_book(turns(3, dict(id=self.owner, name='King')))
        self.assertEqual(len(results), 3)
        prior, = json.loads(calls[0][1]['content'])['prior_characters']
        self.assertEqual(prior['last_form_id'], 'A')
        self.assertNotIn('prior_form', prior)

    def test_no_form_guess_for_ambiguous_clothes_and_valid_original_move(self):
        self.book['chapters'] = self.book['chapters'][:2]
        plan, scene = turns(1, self.first, 'A')
        plan['observations'].append(dict(id='C1', name='King', anchor='c1p2', clothes=[
            dict(group='top', prompt='white shirt', form_id='A'), dict(group='top', prompt='green top')]))
        with self.assertRaises(providers.ProviderError):
            self.run_book([plan, scene, providers.ProviderError('offline')])
        first, = json.loads((self.folder / 'analysis-batches.json').read_text(encoding='utf8')).values()
        shirt, other = first['observations'][1]['clothes']
        self.assertNotIn('form_id', other)
        changed = dict(id=self.owner, name='King', last_form_id='B',
                       forms=[node('A','boy'),node('B','bird','A', original_ids=[shirt['original_id']])])
        _, calls = self.run_book([*turns(2, changed, 'B'), dict(cards={'king': card('A','B')})], cards=True)
        saved = self.state['cards']['king']
        self.assertEqual(saved['form_tree']['forms']['B']['original_clothes'][0]['prompt'], 'white shirt')
        self.assertEqual(saved['unassigned_originals'][0]['prompt'], 'green top')

    def test_borrowed_body_donor_is_kept_even_without_a_selected_scene(self):
        self.book['chapters'] = self.book['chapters'][:2]
        borrowed = node('C', 'borrowed', body_reference=dict(character_id='C2', form_id='D'))
        self.first['forms'].append(borrowed)
        plan, scene = turns(1, self.first, 'C')
        plan['characters'].append(dict(id='C2', name='Donor', forms=[node('D','dragon')]))
        plan['observations'].append(dict(id='C2', name='Donor', anchor='c1p2'))
        results, calls = self.run_book([plan, scene, *turns(2)])
        priors = {item['name']:item for item in json.loads(calls[2][1]['content'])['prior_characters']}
        self.assertNotIn('last_form_id', priors['Donor'])
        self.assertEqual(priors['King']['forms'][2]['body_reference']['character_id'], priors['Donor']['id'])
        _, shots = planner.select(self.book, results, self.settings)
        with patch('identities.audit', return_value={}):
            records = identities.resolve(self.book, shots, results, self.api)
        template = tree_cards.templates(records['king'])['C']
        self.assertEqual(template['body_reference']['character'], 'donor')
        self.assertIn('D', tree_cards.templates(records['donor']))

    def test_omitting_a_node_preserves_it_and_does_not_require_reparent_evidence(self):
        self.book['chapters'] = self.book['chapters'][:2]
        revised = dict(id=self.owner, name='King', forms=[node('B','adult')], last_form_id='B')
        results, calls = self.run_book([*turns(1, self.first, 'B'), *turns(2, revised, 'A')])
        self.assertEqual(len(calls), 4)
        first, second = results.values()
        self.assertIsNone(first['form_designs'][1]['parent_id'])
        self.assertEqual(second['scenes'][0]['cast_versions'], {'King':'boy'})
        self.assertEqual(first['form_designs'][1]['label'], 'adult')

    def test_multiple_bodies_do_not_guess_clothing_from_primary(self):
        self.book['chapters'] = self.book['chapters'][:1]
        plan, scene = turns(1, self.first, 'A')
        scene['scenes'][0]['simultaneous_forms'] = {'C1':['A','B']}
        plan['observations'][0]['clothes'] = [dict(group='top', prompt='red coat')]
        results, _ = self.run_book([plan, scene])
        result, = results.values()
        self.assertNotIn('form_id', result['observations'][0]['clothes'][0])
