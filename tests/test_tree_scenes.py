"""Scene editing and render integration for form trees, without external providers."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

import app
import identities
import planner
import tree_cards
import tree_editor
import tree_scenes
import wardrobe
from test_tree_editor import example
from test_tree_wardrobe import sample


def fixture():
    state = example()
    state.update(status='ready', operation='idle', settings=dict(app.DEFAULTS, translate_features=False))
    card = state['cards']['C']
    card['form_tree'] = sample()
    card['initial_form_tree'] = deepcopy(card['form_tree'])
    card['original_clothes'] = card['form_tree']['forms']['F1']['original_clothes']
    tree_cards.project(card)
    scene, = state['scenes']
    scene.update(skipped=False, selected='old', manual_selection=True, positive='forest', negative='blur',
                 summary='林间相遇', time_block='a', people={
                     'C': dict(position='left', action='walking', props=[]),
                     'C @2': dict(position='right', action='reading', props=[])})
    scene['candidates'][0].update(id='old', positive='old')
    tree_scenes.bind_new([scene], state['cards'])
    return state


def change(state, **op):
    view = tree_editor.describe(state, 'C')
    result = tree_editor.request(state, dict(character='C', stamp=view['stamp'], draft=None, op=op))
    return {'C': {field: result[field] for field in ('stamp', 'draft')}}


class TreeScenesTests(TestCase):
    def setUp(self):
        self.handler = object.__new__(app.Handler)
        self.state = fixture()
        self.cards = self.state['cards']
        self.scene, = self.state['scenes']

    def test_single_position_and_proof_roundtrip(self):
        scene = self.scene
        proof = {'C': dict(source='simultaneous', anchor='c1p1', quote='半龙')}
        scene['cast_form_evidence'] = deepcopy(proof)
        old = deepcopy(self.state)
        app.set_scene_versions(self.state, scene, {'C': 'eyes'})
        self.assertEqual(list(wardrobe.cast_slots(scene, self.cards)), ['C', 'C @2'])
        self.assertEqual(scene['cast_versions'], {'C': 'eyes', 'C @2': 'eyes'})
        self.assertEqual(scene['tree_bindings']['C']['manual_form_id'], 'F3')
        self.assertNotIn('C', scene.get('cast_form_evidence', {}))
        app.set_scene_versions(self.state, scene, {'C': None})
        self.assertEqual(scene['cast_form_evidence'], proof)
        for key in ('people', 'cast_versions', 'tree_bindings', 'candidates', 'selected'):
            self.assertEqual(scene[key], old['scenes'][0][key])
        self.assertEqual(self.cards, old['cards'])

    def test_secondary_fallback_stays_pinned(self):
        self.scene['cast_versions'].pop('C @2')
        self.cards['C']['initial_form_bindings']['S']['C @2'] = 'F2'
        self.scene['tree_bindings']['C @2']['analyzed_form_id'] = 'F2'
        app.set_scene_versions(self.state, self.scene, {'C': ''})
        self.assertEqual(self.scene['cast_versions']['C @2'], 'dragon')

    def test_three_assignment_modes_reach_candidates(self):
        for mode in ('all', 'chapter', 'each'):
            with self.subTest(mode=mode):
                state = fixture()
                scenes = state['scenes'] = [dict(deepcopy(self.scene), id=str(i), chapter=chapter - 1,
                                                anchor=f'c{chapter}p{para}') for i, (chapter, para) in
                                           enumerate([(1, 1), (1, 2), (1, 3), (1, 5), (1, 6), (2, 1)])]
                view = tree_editor.describe(state, 'C')
                preview = tree_editor.request(state, dict(character='C', stamp=view['stamp'], draft=None,
                                              op=dict(id='F2', action='delete', preview=True)))
                rows = preview['rows']
                self.assertTrue(all('interval' not in row for row in rows))
                assignments = []
                for i, row in enumerate(rows):
                    root = dict(all=True, chapter=row['chapter'] == 1, each=i % 2 == 0)[mode]
                    assignments.append([row['scene'], row['slot'], 'F1' if root else 'F3'])
                edits = change(state, id='F2', action='delete', assignments=assignments)
                self.handler.edit_cards(state, edits)
                for scene, (_, _, fid) in zip(scenes, assignments):
                    row = scene['tree_bindings']['C']
                    self.assertEqual((row['analyzed_form_id'], row['replacement_form_id']), ('F2', fid))
                    self.assertEqual(scene['people'], self.scene['people'])
                    app.enqueue(state, scene, 1)
                    forms = scene['candidates'][-1]['cast_forms']
                    self.assertEqual([forms[k]['form_id'] for k in ('C', 'C @2')], [fid, 'F3'])

    def test_wardrobe_prompt_preview_and_candidate_agree(self):
        old = deepcopy(self.cards)
        card = self.cards['C']
        current = planner.card_for_version(card, 'dragon')
        closet = current['wardrobe']
        armor = next(o for o in closet['outfits'] if o['name'] == '轻甲')
        look = {'outfit_id': armor['id']}
        body = dict(character='C', view='front', seed=1, appearance=planner.editable_card(current),
                    wardrobe=closet, look=look)
        preview = app.preview_candidate(self.state['settings'], card, body)
        self.assertEqual(old, self.cards)
        self.handler.edit_scene_prompt(self.state, self.scene, dict(looks={'C': look}))
        second = dict(deepcopy(self.scene), id='next', looks={}, cast_versions={'C': '', 'C @2': 'eyes'})
        model = Mock()
        model.ask_scene_prompts.return_value = {}
        book = dict(chapters=[dict(paragraphs=[dict(id='c1p1', text='林间相遇')])])
        planner.choose_prompts(model, [self.scene, second], book, self.cards, self.state['settings'])
        frames = model.ask_scene_prompts.call_args.args[1]['scenes']
        self.assertEqual(frames['S']['time_block'], frames['next']['time_block'])
        first, other = frames['S']['cast']
        self.assertEqual(first['form_id'], 'F2')
        self.assertEqual(other['form_id'], 'F3')
        self.assertNotIn('scar on cheek', first['fixed_appearance'])
        self.assertIn('scar on cheek', other['fixed_appearance'])
        self.assertEqual(frames['next']['cast'][0]['form_id'], 'F1')
        self.assertNotIn('护肩', str(frames['next']['cast'][0]['wardrobe']))
        self.assertNotIn('selected', frames['next']['cast'][0]['wardrobe'])
        app.enqueue(self.state, self.scene, 1)
        candidate = self.scene['candidates'][-1]
        for text in ('black hair', 'golden eyes', '护肩', '黑裤'):
            self.assertIn(text, preview['positive'])
            self.assertIn(text, candidate['positive'])
            self.assertIn(text, str(first))
        self.scene['looks']['C']['items'].clear()
        self.assertEqual(len(candidate['looks']['C']['items']), 2)

    def test_redraw_only_real_differences(self):
        for sid, version in [('dragon', 'dragon'), ('human', ''), ('skip', 'eyes'), ('off', 'eyes')]:
            self.state['scenes'].append(dict(deepcopy(self.scene), id=sid, cast_counts={}, tree_bindings={},
                                             cast_versions={'C': version}, active=sid != 'off', skipped=sid == 'skip'))
        def apply(**op):
            return tree_scenes.affected_scenes(self.state, change(self.state, **op), self.handler.edit_cards)
        self.assertEqual(apply(id='F2', action='rename', name='半龙'), [])
        self.assertEqual(apply(id='F3', action='trait', value='blue mark', private=True), ['S'])
        self.assertEqual(apply(id='F2', action='trait', value='horns'), ['S', 'dragon'])
        self.assertEqual(apply(id='F1', action='trait', value='ears'), ['S', 'dragon', 'human'])
        self.assertEqual(tree_scenes.affected_scenes(self.state, {}, self.handler.edit_cards, ['C']),
                         ['S', 'dragon', 'human'])
        self.assertEqual(self.scene['selected'], 'old')
        self.assertNotIn('card_redraw_count', self.scene)
        self.assertEqual(len(self.scene['candidates']), 1)
        app.schedule_card_redraws(self.state, ['S', 'S'])
        self.assertEqual(self.scene['card_revision'], 1)
        self.assertNotIn('card_revision', self.state['scenes'][1])

    def test_clone_chain_writes_back_to_source(self):
        for owner, donor, source in [('B', 'C', 'F2'), ('A', 'B', 'F1')]:
            card = self.cards[owner] = example()['cards']['C']
            card.pop('initial_form_tree')
            card['independent_clone'] = True
            card['form_tree']['character_id'] = owner
            card['form_tree']['forms']['F1']['body_reference'] = dict(character_id=donor, form_id=source)
        tree_cards.sync_bodies(self.cards, self.cards)
        self.state['scenes'].append(dict(id='copy', cast=['A'], title='分身', anchor='c1p2',
                                         chapter=0, active=True, candidates=[], cast_versions={'A': ''}))
        tree_scenes.bind_new(self.state['scenes'], self.cards)
        self.assertFalse(planner.card_for_version(self.cards['A'], '')['wardrobe']['enabled'])
        view = tree_editor.describe(self.state, 'B')
        source = view['tree']['forms']['F1']['body_source']
        self.assertEqual(source['form'], self.cards['C']['form_tree']['forms']['F2']['name'])
        local = tree_editor.request(self.state, dict(character='B', stamp=view['stamp'],
                                    op=dict(action='edit', id='F1', section='fields', trait='hair_color',
                                            mode='set', value='blue hair')))
        edits = change(self.state, action='trait', id='F2', value='silver horns')
        edits['B'] = {k: local[k] for k in ('stamp', 'draft')}
        self.assertEqual(tree_scenes.affected_scenes(self.state, edits, self.handler.edit_cards), ['S', 'copy'])
        self.assertFalse(tree_cards.sync_bodies(self.cards, self.cards))
        self.assertEqual(planner.card_for_version(self.cards['C'], 'dragon')['override']['colors']['hair_color'],
                         'blue hair')
        for owner in ('A', 'B'):
            profile = planner.card_for_version(self.cards[owner], '')['override']
            self.assertIn('silver horns', profile['traits'])
            self.assertEqual(profile['colors']['hair_color'], 'blue hair')
        edits = change(self.state, action='trait', id='F3', value='unrelated')
        self.assertEqual(tree_scenes.affected_scenes(self.state, edits, self.handler.edit_cards), ['S'])

    def test_merge_remaps_both_positions_resources_and_manual_choices(self):
        card = self.cards['T'] = deepcopy(self.cards['C'])
        card.update(name='目标', initial_form_bindings={})
        for key in ('form_tree', 'initial_form_tree'):
            card[key].update(name='目标', character_id='T')
        armor = planner.card_for_version(self.cards['C'], 'dragon')['wardrobe']['outfits'][-1]
        self.handler.edit_scene_prompt(self.state, self.scene, dict(looks={'C': {'outfit_id': armor['id']}}))
        app.set_scene_versions(self.state, self.scene, {'C @2': 'dragon'})
        app.enqueue(self.state, self.scene, 1)
        before = deepcopy(self.scene['candidates'])
        app.merge_character(self.state, 'C', 'T')
        self.assertEqual(self.scene['candidates'], before)
        self.assertEqual(before[-1]['cast_forms']['C']['path'], ['人形', '半龙形态'])
        self.assertEqual(self.scene['cast'], ['T'])
        self.assertEqual(self.scene['people']['T @2']['action'], 'reading')
        ids = self.state['merged_cards']['C']['form_ids']
        self.assertEqual(len(self.cards['T']['form_tree']['forms']), 6)
        self.assertEqual(self.scene['tree_bindings']['T @2'], dict(analyzed_form_id=ids['F3'], manual_form_id=ids['F2']))
        self.assertEqual(self.cards['T']['initial_form_bindings']['S']['T'], ids['F2'])
        closet = planner.card_for_scene(self.scene, 'T', 'T', self.cards)['wardrobe']
        new_id = self.scene['looks']['T']['outfit_id']
        self.assertNotEqual(armor['id'], new_id)
        self.assertIn(new_id, wardrobe.outfit_looks(closet))
        app.enqueue(self.state, self.scene, 1)
        self.assertEqual(before[-1]['positive'], self.scene['candidates'][-1]['positive'])
        app.set_scene_versions(self.state, self.scene, {'T @2': None})
        self.assertIn('scar on cheek', planner.card_appearance(planner.card_for_scene(self.scene, 'T @2', 'T', self.cards)))

    def test_do_not_fold_independent_identities(self):
        self.cards['T'] = deepcopy(self.cards['C'])
        self.scene['cast'].append('T')
        before = deepcopy(self.state)
        with self.assertRaisesRegex(ValueError, '同幕'):
            app.merge_character(self.state, 'C', 'T')
        self.assertEqual(before, self.state)
        self.scene['cast'].remove('T')
        self.cards['T']['independent_clone'] = True
        with self.assertRaisesRegex(ValueError, '分身'):
            app.merge_character(self.state, 'C', 'T')
        new = dict(cast=['C'], cast_versions={'C': 'eyes'})
        evidence = identities.reuse_cards([new], {'C': dict(name='林岚', independent_clone=True)}, self.cards)
        self.assertNotIn('C', evidence)
        self.assertEqual(list(evidence), new['cast'])
        self.assertEqual(list(evidence), list(new['cast_versions']))

    def supplement(self, entry):
        state = self.state
        self.scene['group'] = 0
        state['groups'] = [dict(id=0, target=2)]
        proposal = dict(id='new', anchor='c1p2', group=0, active=True, chapter=0, cast=['C'],
                        cast_versions={'C': next(iter(entry['observed_versions']))})
        book = dict(chapters=[dict(paragraphs=[dict(id='c1p1'), dict(id='c1p2')])])
        def generate(folder, saved, api, stop, evidence, **options):
            if 'C' not in evidence:
                return {}
            self.assertEqual(set(evidence['C']['observed_versions']), {'child'})
            model = dict(traits=['pointed ears'], colors={}, body_form='', form_kind='unknown',
                         clothing_policy='auto', inferred=False, inferred_colors=[])
            return {'C': tree_cards.build('C', evidence['C'], dict(forms={'F4': model}), dict)}
        with patch.object(app, 'extract_book', return_value={}), \
                patch.object(planner, 'select', return_value=({0: {'skipped_scenes': 0}}, [proposal])), \
                patch.object(app, 'resolve_scene_identities', return_value={'C': entry}), \
                patch.object(app, 'collect_character_cards', side_effect=generate):
            app.supplement_scenes(None, state, book, None, None)

    def test_supplement_keeps_edits_and_adds_same_label_on_another_branch(self):
        self.handler.edit_cards(self.state, change(self.state, action='rename', id='F2', name='银龙'))
        self.handler.edit_cards(self.state, change(self.state, action='edit', id='F2', section='fields',
                                                   trait='hair_color', mode='source', value='silver hair'))
        app.set_scene_versions(self.state, self.scene, {'C': 'eyes'})
        before = deepcopy(self.cards['C'])
        previous = deepcopy(self.scene)
        entry = dict(name='林岚', observed_versions={
            'child': dict(name='异色瞳', design=dict(id='F4', label='异色瞳', parent_id='F1')),
            'dragon': dict(name='半龙', design=dict(id='F2', label='半龙'))},
            form_intervals=[dict(form='dragon', interval_id='new-range')])
        self.supplement(entry)
        card = self.cards['C']
        self.assertEqual(before['initial_form_tree'], card['initial_form_tree'])
        for k, node in before['form_tree']['forms'].items():
            self.assertEqual(node, card['form_tree']['forms'][k])
        self.assertEqual(self.scene, dict(previous, group=0))
        self.assertEqual(card['initial_form_bindings']['new']['C'], 'F4')
        actual = planner.card_for_scene(self.state['scenes'][-1], 'C', 'C', self.cards)
        self.assertIn('silver hair', planner.card_appearance(actual))
        self.assertEqual(actual['wardrobe'], planner.card_for_version(card, '')['wardrobe'])

    def test_supplement_old_form_and_rollback(self):
        original = dict(id='hat', prompt='cap', group='hat', form_id='F2', anchor='c1p2')
        entry = dict(name='林岚', observed_versions={'dragon': dict(name='半龙', design=dict(id='F2'))},
                     original_clothes=[original])
        before = deepcopy(self.cards)
        with patch.object(app, 'finalize_scene_forms', side_effect=ValueError('invalid')):
            with self.assertRaisesRegex(ValueError, 'invalid'):
                self.supplement(deepcopy(entry))
        self.assertEqual(self.cards, before)
        self.assertEqual(len(self.state['scenes']), 1)
        self.assertEqual(self.state['groups'][0]['target'], 2)
        self.supplement(entry)
        self.assertEqual(self.cards['C']['initial_form_bindings']['new']['C'], 'F2')
        dragon = self.cards['C']['form_tree']['forms']['F2']
        self.assertEqual(dragon['original_clothes'][0]['original_id'], 'hat')
        self.assertEqual(dragon['wardrobe'], before['C']['form_tree']['forms']['F2']['wardrobe'])

    def test_merge_single_card_and_pinned_third_party(self):
        self.cards['A'] = dict(name='单卡', traits=['red hair', 'round face'])
        self.cards['B'] = deepcopy(self.cards['C'])
        node = self.cards['B']['form_tree']['forms']['F1']
        node.update(body_reference=dict(character_id='C', form_id='F2'), body_pinned=True)
        app.merge_character(self.state, 'C', 'A')
        fid = self.state['merged_cards']['C']['form_ids']['F2']
        self.assertEqual(node['body_reference'], dict(character_id='A', form_id=fid))
        self.assertIn('red hair', planner.card_appearance(planner.card_for_version(self.cards['A'], '')))
        self.assertEqual(self.scene['tree_bindings']['A']['analyzed_form_id'], fid)

    def test_delete_under_manual_override_and_reset(self):
        app.set_scene_versions(self.state, self.scene, {'C': 'eyes'})
        view = tree_editor.describe(self.state, 'C')
        plan = tree_editor.request(self.state, dict(character='C', stamp=view['stamp'], draft=None,
                                   op=dict(action='delete', id='F2', preview=True)))
        row, = [r for r in plan['rows'] if r['assign']]
        self.assertTrue(row['hidden'])
        self.assertNotIn('interval', row)
        chosen = change(self.state, action='delete', id='F2', assignments=[['S', 'C', 'F1']])
        self.handler.edit_cards(self.state, chosen)
        app.set_scene_versions(self.state, self.scene, {'C': None})
        self.assertEqual(self.scene['cast_versions'], {'C': '', 'C @2': 'eyes'})
        self.assertEqual(self.scene['tree_bindings']['C'], dict(analyzed_form_id='F2', replacement_form_id='F1'))
        known = identities.card_observations([self.scene], self.cards)
        profiles = {}
        identities.add_profiles(profiles, dict(observations=known, scenes=[]), {'c1p1': (0, 0)})
        self.assertIn('F2', planner.extraction_profile(profiles['林岚'])['unavailable_form_ids'])
