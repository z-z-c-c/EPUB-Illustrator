import copy
import unittest
from html.parser import HTMLParser
from unittest.mock import Mock, patch

import app
import identities
import planner
import wardrobe


class SceneCompositionTests(unittest.TestCase):
    def setUp(self):
        self.settings = dict(app.DEFAULTS, translate_features=False)
        self.colors = {'hair_color': 'white hair', 'eye_color': 'red eyes', 'skin_color': 'brown skin'}
        self.book = {'chapters': [{'title': '窗边', 'paragraphs': [
            {'id': 'c1p1', 'text': '深夜，她在窗边脱下外套，将它搭在椅背上，然后戴上帽子。'}]}]}

    def test_shared_card_has_separate_directions_and_grounded_wardrobe(self):
        self.book['chapters'][0]['paragraphs'][0]['text'] = '两只异兽冲出，其中一只披着护甲。'
        armor = {'id': 'armor', 'group': 'top', 'prompt': 'iron armor', 'source': 'user'}
        cards = {'beast': {'name': '异兽', 'body_form': 'heavy four-legged beast', 'form_kind': 'nonhumanoid',
                           'clothing_policy': 'grounded', 'traits': ['stone scales'], 'colors': self.colors,
                           'wardrobe': {**wardrobe.empty_closet(), 'enabled': True, 'items': [armor]}}}
        scene = {'id': 'c1p1', 'anchor': 'c1p1', 'chapter': 0, 'title': '异兽冲出', 'summary': '两只异兽冲出',
                 'cast': ['beast'], 'cast_counts': {'beast': 2}, 'active': True, 'candidates': []}
        self.assertEqual(list(wardrobe.cast_slots(scene).values()), ['beast', 'beast'])

        class Model:
            def ask_scene_prompts(self, system, payload, validate):
                frame = payload['scenes']['c1p1']
                assert frame['cast_count'] == 2
                people = {}
                for entry, position, action, quote in zip(frame['cast'], ('on the left', 'on the right'),
                                                           ('leaps ahead', 'turns away'), ('披着护甲', '穿黑外套')):
                    assert entry['shared_card'] == 'beast' and entry['generate_clothing']
                    people[entry['id']] = dict(position=position, action=action, props=[], plot_items=[],
                                              wardrobe_adjustments={}, camera_view='side view', head_view='not applicable',
                                              clothing=[dict(group='top', prompt='iron armor', anchor='c1p1', quote=quote)])
                row = dict(positive='wide shot', negative='merged silhouettes', people=people)
                return {'c1p1': validate('c1p1', row)}

        scene.update(planner.choose_prompts(Model(), [scene], self.book, cards, self.settings)['c1p1'])
        first, second = planner.compose(scene, cards, self.settings)[0].splitlines()[-2:]
        self.assertIn('Person 1: side view, on the left, heavy four-legged beast', first)
        self.assertIn('iron armor, leaps ahead', first)
        self.assertIn('Person 2: side view, on the right, heavy four-legged beast', second)
        self.assertIn('no clothing, turns away', second)
        self.assertNotIn('iron armor', second)

        second_slot = list(wardrobe.cast_slots(scene))[1]
        handler = object.__new__(app.Handler)
        state = {'settings': self.settings, 'cards': cards, 'status': 'ready'}
        handler.edit_scene_prompt(state, scene, {'looks': {second_slot: [{'id': 'armor'}]}})
        self.assertIn('iron armor, turns away', planner.compose(scene, cards, self.settings)[0])
        cards['beast']['clothing_policy'] = 'none'
        scene['plot_items'][second_slot] = [{'id': 'ax', 'kind': 'held', 'prompt': 'iron poleaxe'}]
        positive, _ = planner.compose(scene, cards, self.settings)
        self.assertEqual(positive.count('no clothing'), 2)
        self.assertNotIn('iron armor', positive)
        self.assertIn('turns away, iron poleaxe', positive)

        app.enqueue(state, scene, 1)
        handler.edit_scene_prompt(state, scene, {'cast_counts': {'beast': 1}})
        self.assertEqual(wardrobe.cast_slots(scene), {'beast': 'beast'})
        self.assertNotIn(second_slot, scene['looks'])
        self.assertIn('Person 2', scene['candidates'][0]['positive'])
        self.assertTrue(scene['card_redraw_count'])

    def test_group_keeps_one_slot_alongside_copies_of_an_individual(self):
        api = Mock()
        model_card = {'colors': self.colors, 'traits': ['faint silhouettes'], 'inferred': False,
                      'inferred_colors': [], 'clothing_policy': 'none'}
        api.ask.side_effect = lambda system, payload, validate, **kwargs: validate({'cards': {
            'ghosts': {**model_card, 'subject_kind': 'group'},
            'guard': {**model_card, 'traits': ['stone armor']},
        }})
        cards = planner.cards_for(api, {'ghosts': {'name': '幽灵群'}, 'guard': {'name': '守卫'}}, self.settings)
        scene = {'id': 'c1p1', 'anchor': 'c1p1', 'chapter': 0, 'title': '门口', 'summary': '幽灵群穿过两名守卫',
                 'cast': ['ghosts', 'guard'], 'cast_counts': {'ghosts': 3, 'guard': 2}, 'candidates': []}

        def draft(system, payload, validate):
            frame = payload['scenes']['c1p1']
            entries = frame['cast']
            self.assertEqual(frame['cast_count'], 3)
            self.assertEqual(entries[0]['subject_kind'], 'group')
            self.assertNotIn('shared_card', entries[0])
            self.assertEqual([entry['shared_card'] for entry in entries[1:]], ['guard', 'guard'])
            people = {entry['id']: dict(position=position, action=action, props=[], plot_items=[], wardrobe_adjustments={},
                                       camera_view='side view', head_view='not applicable')
                      for entry, position, action in zip(entries, ('archway', 'left', 'right'),
                                                         ('drift together', 'steps back', 'turns around'))}
            return {'c1p1': validate('c1p1', {'positive': 'wide shot', 'negative': 'split screen', 'people': people})}

        api.ask_scene_prompts.side_effect = draft
        scene.update(planner.choose_prompts(api, [scene], self.book, cards, self.settings)['c1p1'])
        state = {'status': 'ready', 'settings': self.settings, 'scenes': [scene], 'cards': cards}
        app.enqueue(state, scene, 1)
        candidate = scene['candidates'][0]
        self.assertEqual([card for _, card in candidate['cast_slots']], ['ghosts', 'guard', 'guard'])
        self.assertIn('group, white hair, red eyes, brown skin, faint silhouettes', candidate['positive'])
        self.assertNotIn('Person 4', candidate['positive'])

        handler = object.__new__(app.Handler)
        with self.assertRaisesRegex(ValueError, '出镜数量'):
            handler.edit_scene_prompt(state, scene, {'cast_counts': {'ghosts': 2, 'guard': 1}})
        handler.edit_scene_prompt(state, scene, {'cast_counts': {'guard': 1}})
        self.assertEqual(scene['cast_counts'], {'ghosts': 3})
        for subject_kind, expected in [('individual', 4), ('group', 2)]:
            appearance = planner.editable_card(cards['ghosts'])
            self.assertEqual(handler.edit_cards(state, {'ghosts': {**appearance, 'subject_kind': subject_kind}}),
                             {'ghosts'})
            self.assertEqual(len(wardrobe.cast_slots(scene, cards)), expected)
            self.assertEqual(planner.editable_card(cards['ghosts']), appearance)
        self.assertEqual([card for _, card in candidate['cast_slots']], ['ghosts', 'guard', 'guard'])

    def test_required_card_fields_and_camera(self):
        with self.assertRaisesRegex(ValueError, '瞳色'):
            planner.card_override({'tag': '', 'traits': [], 'colors': {**self.colors, 'eye_color': ''}})
        people = {'a': {'position': 'by window', 'action': 'looks outside', 'props': []}}
        with self.assertRaisesRegex(ValueError, '角度'):
            planner.cast_directions(people, ['a'], require_camera=True)
        self.assertEqual(planner.cast_directions(people, ['a']), people)

        colors = self.colors

        class Model:
            def ask(self, system, payload, validate, **kwargs):
                return validate({'cards': {'a': {'colors': colors, 'traits': [], 'inferred': False,
                                                   'inferred_colors': ['skin_color']}}})

        card = planner.cards_for(Model(), {'a': {'name': 'A'}}, self.settings)['a']
        self.assertTrue(card['inferred'])
        self.assertIn('red eyes', planner.card_appearance(card))

    def test_named_appearance_versions_follow_each_scene_including_flashbacks(self):
        self.settings.update(allow_appearance_versions=True, target=4)
        stages = [('青年', '洛特是个高大的青年。'), ('龙形', '洛特变成一条巨龙。'),
                  ('幼年', '回忆里，年幼的洛特遇见了骑士。'), ('少年', '回忆里，少年洛特捡起木剑。')]
        self.book['chapters'][0]['paragraphs'] = [{'id': f'c1p{i}', 'text': text}
                                                   for i, (_, text) in enumerate(stages, 1)]
        data = {'scenes': [], 'observations': []}
        for i, (version, quote) in enumerate(stages, 1):
            key, anchor = ('勇者' if i == 4 else '洛特'), f'c1p{i}'
            data['scenes'].append({'anchor': anchor, 'title': version, 'summary': version, 'kind': 'action',
                                   'cast': [key], 'cast_versions': {key: version}, 'time_block': 't1' if i <= 2 else 't2'})
            data['observations'].append({'anchor': anchor, 'name': '洛特', 'appearance': version, 'aliases': ['勇者'],
                                         'appearance_version': {'name': version, 'quote': quote}})
        api = Mock()
        api.ask.side_effect = lambda system, payload, validate, **kwargs: validate(data)
        batch, = planner.analysis_batches(self.book, self.settings)
        result = planner.extract(api, batch)
        _, scenes = planner.select(self.book, {'batch': result}, self.settings)
        with patch.object(identities, 'audit', return_value={}):
            evidence = identities.resolve(self.book, scenes, {'batch': result}, api)
        self.assertEqual(list(evidence), ['洛特'])
        self.assertEqual(set(evidence['洛特']['observed_versions']), {'龙形', '幼年', '少年', '青年'})
        self.assertEqual([scene['cast_versions']['洛特'] for scene in scenes], ['青年', '龙形', '幼年', '少年'])
        self.assertTrue(planner.same_time_block(*scenes[:2]))
        profile = {'traits': [], 'colors': self.colors, 'inferred_colors': [], 'inferred': False}
        dragon = {'name': '巨龙形态', 'sources': ['龙形'], **profile, 'body_form': 'massive four-legged dragon',
                  'form_kind': 'nonhumanoid', 'clothing_policy': 'none'}
        child = {'name': '少年时期', 'sources': ['少年', '幼年'], **profile, 'body_form': 'slender child silhouette'}
        data = {'cards': {'洛特': {**profile, 'body_form': 'tall young adult',
                                  'default_appearance_name': '青年时期', 'default_appearance_sources': ['青年'],
                                  'appearance_versions': [dragon, child]}}}
        cards = planner.cards_for(api, evidence, self.settings)
        self.assertEqual(set(cards['洛特']['appearance_versions']), {'龙形', '少年'})
        for scene, text in zip(scenes, ('tall young adult', 'massive four-legged dragon', 'slender child silhouette',
                                         'slender child silhouette')):
            self.assertIn(text, planner.scene_styling(scene, cards)['洛特']['appearance'])
        api.ask_scene_prompts.return_value = {}
        planner.choose_prompts(api, scenes, self.book, cards, self.settings)
        frames = api.ask_scene_prompts.call_args.args[1]['scenes']
        dragon_frame = frames['c1p2']['cast'][0]
        self.assertEqual(dragon_frame['appearance_version'], '巨龙形态')
        self.assertEqual(dragon_frame['clothing_policy'], 'none')
        self.assertIn('massive four-legged dragon', dragon_frame['fixed_appearance'])
        self.assertIn('no clothing', planner.scene_styling(scenes[1], cards, settings=self.settings)['洛特']['appearance'])

        state = {'cards': cards, 'scenes': scenes, 'operation': 'review_cards'}
        historical = {'positive': 'massive four-legged dragon'}
        scenes[1]['candidates'].append(historical)
        with self.assertRaisesRegex(ValueError, '替代'):
            app.change_appearance_version(state, '洛特', '龙形', {'delete': True})
        with self.assertRaisesRegex(ValueError, '受影响'):
            app.change_appearance_version(state, '洛特', '龙形', {'delete': True, 'replacement': '少年',
                                                                    'scene_ids': [scenes[0]['id']]})
        affected = app.change_appearance_version(state, '洛特', '龙形', {'delete': True, 'replacement': '少年'})
        self.assertEqual(affected, 1)
        self.assertIn('slender child silhouette', planner.scene_styling(scenes[1], cards, settings=self.settings)['洛特']['appearance'])
        self.assertEqual(scenes[1]['candidates'][0], {'positive': 'massive four-legged dragon'})
        app.change_appearance_version(state, '洛特', '', {'delete': True, 'replacement': '少年'})
        self.assertEqual(cards['洛特']['default_appearance_name'], '少年时期')
        self.assertIn('slender child silhouette', planner.scene_styling(scenes[0], cards)['洛特']['appearance'])

    def test_stable_single_card_when_appearance_versions_are_off(self):
        self.settings['allow_appearance_versions'] = False
        api = Mock()
        profile = {'traits': [], 'colors': self.colors, 'inferred_colors': [], 'inferred': False}
        api.ask.side_effect = lambda system, payload, validate, **kwargs: validate({'cards': {'a': profile}})
        entry = {'name': 'A', 'observed_versions': {'dragon': {'name': '龙形'}}}
        card = planner.cards_for(api, {'a': entry}, self.settings)['a']
        self.assertNotIn('appearance_versions', card)
        instructions, payload = api.ask.call_args.args[:2]
        self.assertIn('one stable drawable appearance', instructions)
        self.assertNotIn('observed_versions', payload['characters']['a'])

    def test_grouped_forms_apply_shared_edits_overrides_and_their_own_wardrobe(self):
        profile = {'traits': ['black horns'], 'colors': self.colors, 'body_form': 'short silhouette'}
        dragon = {**profile, 'body_form': 'giant dragon', 'clothing_policy': 'none'}
        card = {'name': 'A', **profile, 'default_appearance_name': '成年', 'appearance_versions': {
            'winged': {'name': '银翼', 'profile': profile}, 'dragon': {'name': '巨龙', 'profile': dragon},
        }}
        app_handler = object.__new__(app.Handler)
        planner.add_form_groups(card, ['', 'winged', 'dragon'])
        groups = copy.deepcopy(card['form_groups'])
        base_id = planner.form_group_id(card, '')
        wing_id = planner.form_group_id(card, 'winged')
        groups[wing_id]['forms'].pop('winged')
        base = groups[base_id]
        horn = base['shared']['traits'][0]
        horn['text'] = 'curved black horns'
        base['shared']['colors']['hair_color'] = 'silver hair'
        base['forms']['winged'] = {'traits': ['silver wings'], 'hidden_traits': [horn['id']], 'body_form': '',
                                  'colors': {'eye_color': 'gold eyes', 'skin_color': 'not applicable'}}
        top = dict(id='a' * 32, group='top', prompt='ceremonial cloak', source='user')
        wing_top = dict(id='b' * 32, group='top', prompt='silver coat', source='user')
        base['forms']['']['wardrobe'].update(enabled=True, items=[top])
        base['forms']['winged'].update(clothing_policy='grounded',
                                       wardrobe={**wardrobe.empty_closet(), 'enabled': True, 'items': [wing_top]})
        scenes = [dict(id=version, cast=['a'], cast_versions={'a': version}, active=True, positive='', negative='',
                       candidates=[{'positive': 'historical prompt'}]) for version in ('', 'winged', 'dragon')]
        state = {'cards': {'a': card}, 'scenes': scenes, 'operation': 'review_cards', 'status': 'review_cards'}
        self.assertEqual(app_handler.edit_cards(state, {'a': {'tag': '#a', 'form_groups': groups}}), {'a'})
        self.assertEqual(planner.form_group_id(card, 'winged'), base_id)
        self.assertEqual(scenes[1]['cast_versions'], {'a': 'winged'})
        self.assertEqual(scenes[1]['candidates'], [{'positive': 'historical prompt'}])

        for scene, item in zip(scenes, (top, wing_top)):
            app_handler.edit_scene_prompt(state, scene, {'looks': {'a': [{'id': item['id']}]}})
        default, enhanced, changed_species = [planner.compose(scene, state['cards'], self.settings)[0] for scene in scenes]
        self.assertIn('short silhouette, silver hair, red eyes, brown skin, curved black horns, ceremonial cloak', default)
        self.assertIn('silver hair, gold eyes, silver wings, silver coat', enhanced)
        for excluded in ('short silhouette', 'curved black horns', 'red eyes', 'brown skin', 'ceremonial cloak'):
            self.assertNotIn(excluded, enhanced)
        self.assertIn('giant dragon, white hair', changed_species)
        self.assertIn('no clothing', changed_species)
        self.assertNotIn('ceremonial cloak', changed_species)

        app.set_scene_versions(state, scenes[1], {'a': 'dragon'})
        self.assertNotIn('a', scenes[1]['looks'])
        self.assertTrue(scenes[1]['refresh_form_wardrobe'])
        with self.assertRaisesRegex(ValueError, '未知条目'):
            app_handler.edit_scene_prompt(state, scenes[1], {'looks': {'a': [{'id': top['id']}]}})
        groups[wing_id]['forms']['winged'] = {}
        with self.assertRaisesRegex(ValueError, '唯一'):
            app_handler.edit_cards(state, {'a': {'form_groups': groups}})

    def test_group_defaults_survive_all_overrides_and_legacy_wardrobes_copy_independently(self):
        profile = {'colors': self.colors, 'traits': ['black horns'], 'form_kind': 'humanoid'}
        card = {'name': 'A', **profile, 'default_appearance_name': '默认',
                'appearance_versions': {'variant': {'name': '变体', 'profile': profile}}}
        planner.add_form_groups(card, ['', 'variant'], proposed=[{'name': '同组', 'forms': ['默认', '变体']}])
        group_id, = card['form_groups']
        group = card['form_groups'][group_id]
        horn, = group['shared']['traits']
        item = dict(id='a' * 32, group='top', prompt='wool coat')
        group['wardrobe'] = {**wardrobe.empty_closet(), 'enabled': True, 'items': [item]}
        group['shared']['clothing_policy'] = 'grounded'
        for form in group['forms'].values():
            for field in ('clothing_policy', 'wardrobe'):
                form.pop(field)
            form.update(colors={'hair_color': 'not applicable'}, hidden_traits=[horn['id']])
        self.assertEqual(planner.card_profile(planner.card_for_version(card, 'variant'))['clothing_policy'], 'grounded')
        card['form_groups'] = planner.checked_form_groups(card['form_groups'], card)
        group = card['form_groups'][group_id]
        self.assertEqual(group['shared']['colors']['hair_color'], self.colors['hair_color'])
        self.assertEqual(group['shared']['traits'], [horn])
        group['forms']['variant']['wardrobe']['items'].clear()
        group['forms']['variant']['clothing_policy'] = 'none'
        self.assertEqual(planner.card_for_version(card, '')['wardrobe']['items'][0]['id'], item['id'])
        self.assertEqual(planner.card_profile(planner.card_for_version(card, ''))['clothing_policy'], 'grounded')
        group['forms']['variant'].pop('colors')
        group['forms']['variant'].pop('hidden_traits')
        restored = planner.card_appearance(planner.card_for_version(card, 'variant'))
        self.assertIn(self.colors['hair_color'], restored)
        self.assertIn(horn['text'], restored)
        group['shared']['colors']['hair_color'] = ''
        card['form_groups'] = planner.checked_form_groups(card['form_groups'], card)
        restored = planner.card_appearance(planner.card_for_version(card, 'variant'))
        self.assertNotIn('hair', restored)
        self.assertEqual(planner.editable_card(planner.card_for_version(card, 'variant'))['colors']['hair_color'], '')

    def test_generated_groups_share_matching_features_without_overwriting_distinct_forms(self):
        common = {'traits': ['black horns'], 'colors': self.colors, 'body_form': 'adult silhouette',
                  'form_kind': 'humanoid', 'clothing_policy': 'none', 'inferred_colors': [], 'inferred': False}
        api = Mock()
        api.ask.side_effect = lambda system, payload, validate, **kwargs: validate({'cards': {'a': {
            **common, 'default_appearance_name': '成年', 'default_appearance_sources': ['adult'],
            'appearance_versions': [
                {**common, 'name': '银翼', 'sources': ['wing'], 'traits': ['silver wings'],
                 'form_kind': 'unknown', 'colors': {**self.colors, 'eye_color': 'gold eyes'}},
                {**common, 'name': '龙', 'sources': ['dragon'], 'form_kind': 'nonhumanoid', 'body_form': 'huge dragon'},
            ],
            'appearance_groups': [{'name': '不兼容', 'forms': ['成年', '龙']}, {'name': '成年形态组', 'forms': ['成年', '银翼']}],
        }}})
        observed = {key: {'name': key, 'evidence': []} for key in ('adult', 'wing', 'dragon')}
        card = planner.cards_for(api, {'a': {'name': 'A', 'observed_versions': observed}}, self.settings)['a']
        group_id = planner.form_group_id(card, '')
        self.assertEqual(planner.form_group_id(card, 'wing'), group_id)
        self.assertNotEqual(planner.form_group_id(card, 'dragon'), group_id)
        group = card['form_groups'][group_id]
        self.assertEqual(group['name'], '成年形态组')
        self.assertEqual(planner.card_profile(planner.card_for_version(card, ''))['clothing_policy'], 'auto')
        self.assertEqual(planner.card_profile(planner.card_for_version(card, 'wing'))['clothing_policy'], 'auto')
        self.assertEqual(planner.card_profile(planner.card_for_version(card, 'dragon'))['clothing_policy'], 'none')
        group['forms']['wing']['clothing_policy'] = 'none'
        self.assertEqual(planner.checked_form_groups(card['form_groups'], card)[group_id]['forms']['wing']['clothing_policy'],
                         'none')
        group['shared']['colors']['hair_color'] = 'black hair'
        wing = planner.card_appearance(planner.card_for_version(card, 'wing'))
        self.assertIn('black hair, gold eyes', wing)
        self.assertIn('silver wings', wing)
        self.assertNotIn('black horns', wing)
        self.assertIn('white hair', planner.card_appearance(planner.card_for_version(card, 'dragon')))

    def test_missing_group_partition_recovers_clear_compatible_age_groups(self):
        profile = {'traits': ['black horns'], 'colors': self.colors, 'body_form': 'tiny childlike body', 'form_kind': 'humanoid'}
        card = {'name': 'A', **profile, 'default_appearance_name': '幼年', 'appearance_versions': {
            'claw': {'name': '幼年龙爪', 'profile': {**profile, 'traits': ['black horns', 'dragon claw']}},
            'adult': {'name': '成年', 'profile': {**profile, 'body_form': 'tall adult woman'}},
            'wing': {'name': '银翼', 'profile': {**profile, 'body_form': 'tall adult woman', 'traits': ['silver wings'],
                                             'colors': {**self.colors, 'eye_color': 'violet eyes'}}},
            'drake': {'name': '巨龙', 'profile': {**profile, 'body_form': 'huge dragon', 'form_kind': 'nonhumanoid'}},
        }}
        planner.add_form_groups(card, ['', *card['appearance_versions']])
        self.assertEqual({group['name']: set(group['forms']) for group in card['form_groups'].values()},
                         {'幼年外观': {'', 'claw'}, '成年外观': {'adult', 'wing'}, '巨龙': {'drake'}})
        adult = card['form_groups'][planner.form_group_id(card, 'adult')]
        adult['shared']['body_form'] = 'tall athletic adult woman'
        wing = planner.card_appearance(planner.card_for_version(card, 'wing'))
        self.assertIn('tall athletic adult woman', wing)
        self.assertIn('violet eyes', wing)
        self.assertNotIn('black horns', wing)

    def test_form_subject_changes_expansion_and_the_prompt_payload(self):
        profile = {'colors': self.colors, 'body_form': 'elderly man', 'traits': [], 'subject_kind': 'individual',
                   'default_appearance_name': '老翁'}
        card = {'name': '梅林', **profile, 'appearance_versions': {'flock': {'name': '白鸽化', 'profile': {
            **profile, 'body_form': 'flock of white doves', 'subject_kind': 'group', 'clothing_policy': 'none'}}}}
        planner.add_form_groups(card, ['', 'flock'])
        scene = {'id': 'c1p1', 'anchor': 'c1p1', 'chapter': 0, 'title': '白鸽飞散', 'summary': '化作鸽群',
                 'cast': ['merlin'], 'cast_counts': {'merlin': 3}, 'positive': 'aerial wide shot', 'negative': '',
                 'active': True, 'candidates': [{'positive': 'old prompt'}]}
        cards = {'merlin': card}
        state = {'cards': cards, 'operation': 'review_cards', 'scenes': [scene]}
        self.assertEqual(len(wardrobe.cast_slots(scene, cards)), 3)
        app.set_scene_versions(state, scene, {'merlin': 'flock'})
        self.assertEqual(wardrobe.cast_slots(scene, cards), {'merlin': 'merlin'})
        api = Mock()
        api.ask_scene_prompts.return_value = {}
        planner.choose_prompts(api, [scene], self.book, cards, self.settings)
        frame = api.ask_scene_prompts.call_args.args[1]['scenes']['c1p1']
        self.assertEqual(frame['cast_count'], 1)
        self.assertEqual(frame['cast'][0]['subject_kind'], 'group')
        self.assertNotIn('shared_card', frame['cast'][0])
        self.assertIn('group, flock of white doves', planner.compose(scene, cards, self.settings)[0])
        app.set_scene_versions(state, scene, {'merlin': ''})
        self.assertEqual(len(wardrobe.cast_slots(scene, cards)), 3)
        self.assertNotIn('group,', planner.compose(scene, cards, self.settings)[0])
        self.assertEqual(scene['candidates'], [{'positive': 'old prompt'}])

    def test_group_classification_is_shared_and_legacy_flock_keeps_its_group(self):
        profile = {'colors': self.colors, 'traits': [], 'form_kind': 'humanoid'}
        card = {'name': '梅林', **profile, 'default_appearance_name': '老翁', 'appearance_versions': {
            'wing': {'name': '双翼', 'profile': profile},
            'flock': {'name': '白鸽化', 'profile': {**profile, 'form_kind': 'nonhumanoid'}},
        }}
        planner.add_form_groups(card, ['', 'wing', 'flock'], proposed=[{'name': '人形', 'forms': ['老翁', '双翼']}])
        flock_id = planner.form_group_id(card, 'flock')
        flock_group = card['form_groups'][flock_id]
        flock_group.pop('subject_kind')
        flock_group['forms']['flock']['subject_kind'] = 'group'
        self.assertEqual(planner.form_subject_kind(card, 'flock'), 'group')
        groups = planner.checked_form_groups(card['form_groups'], card)
        self.assertEqual(groups[flock_id]['subject_kind'], 'group')
        self.assertNotIn('subject_kind', groups[flock_id]['forms']['flock'])
        humans = groups[planner.form_group_id(card, '')]
        humans['subject_kind'] = 'group'
        humans['shared']['form_kind'] = 'nonhumanoid'
        card['form_groups'] = planner.checked_form_groups(groups, card)
        for version in ('', 'wing'):
            self.assertEqual(planner.form_subject_kind(card, version), 'group')
            self.assertEqual(planner.card_profile(planner.card_for_version(card, version))['form_kind'], 'nonhumanoid')


    def test_copy_form_wardrobe_remaps_conflicts_outfits_and_original_evidence(self):
        mantle_group, shell_group, existing_group = ('custom-' + key * 32 for key in 'abc')
        original = dict(id='a' * 32, group='shoes', prompt='bronze boots', anchor='c1p1')
        top = dict(id='b' * 32, group='top', prompt='blue tunic')
        mantle = dict(id='c' * 32, group=mantle_group, prompt='ceremonial mantle')
        existing = dict(id='d' * 32, group=existing_group, prompt='travel mantle')
        target_top = {**top, 'id': 'e' * 32}
        source = {**wardrobe.empty_closet(), 'enabled': True, 'mode': 'ai_outfit', 'required_groups': [mantle_group],
                  'groups': [dict(id=mantle_group, label='披风', conflicts=[shell_group]),
                             dict(id=shell_group, label='甲壳', conflicts=[mantle_group, 'top'])],
                  'items': [original, top, mantle], 'outfits': [dict(id='f' * 32, name='常服',
                                                                     item_ids=[top['id'], mantle['id']])]}
        target = {**wardrobe.empty_closet(), 'groups': [dict(id=existing_group, label='披风', conflicts=['headwear'])],
                  'items': [target_top, existing],
                  'outfits': [dict(id='1' * 32, name='常服', item_ids=[existing['id']])]}
        preview = wardrobe.copy_preview(source, target, [original])
        closet = preview['wardrobe']
        self.assertEqual(preview['added'], {'groups': 2, 'items': 2, 'outfits': 1})
        self.assertEqual(preview['reused'], ['blue tunic'])
        self.assertEqual({row['after'] for row in preview['renamed']}, {'披风（副本）', '常服（副本）'})
        self.assertEqual(closet['groups'][0], target['groups'][0])
        self.assertEqual(closet['outfits'][0]['item_ids'], target['outfits'][0]['item_ids'])
        copied_mantle, copied_shell = closet['groups'][1:]
        self.assertNotEqual(copied_mantle['id'], mantle_group)
        self.assertEqual(copied_mantle['conflicts'], [copied_shell['id']])
        self.assertEqual(set(copied_shell['conflicts']), {copied_mantle['id'], 'top'})
        boots, copied_item = closet['items'][2:]
        self.assertNotEqual(boots['id'], original['id'])
        self.assertEqual(boots['original_id'], original['id'])
        self.assertEqual(boots['anchor'], 'c1p1')
        self.assertEqual(copied_item['group'], copied_mantle['id'])
        self.assertEqual(closet['outfits'][1]['item_ids'], [target_top['id'], copied_item['id']])
        self.assertEqual(wardrobe.clean(closet, [original]), closet)
        repeated = wardrobe.copy_preview(source, closet, [original])
        self.assertFalse(repeated['changed'])
        self.assertEqual(repeated['wardrobe'], closet)
        self.assertEqual(repeated['renamed'], [])
        empty = wardrobe.copy_preview(source, wardrobe.empty_closet(), [original])['wardrobe']
        self.assertEqual(empty['mode'], 'ai_outfit')
        self.assertEqual(empty['required_groups'], [empty['groups'][0]['id']])
        self.assertEqual(source['outfits'][0]['item_ids'], [top['id'], mantle['id']])

    def test_repeat_copy_checks_numbered_outfits_by_notes_and_pieces(self):
        top = dict(id='a' * 32, group='top', prompt='blue shirt')
        shoes = dict(id='b' * 32, group='shoes', prompt='boots')
        outfit = dict(id='c' * 32, name='战斗服', notes='夜间', item_ids=[top['id'], shoes['id']])
        source = dict(wardrobe.empty_closet(), items=[top, shoes], outfits=[outfit])
        target = dict(wardrobe.empty_closet(), items=[top, shoes], outfits=[
            dict(outfit, id='d' * 32, notes='白天'),
            dict(outfit, id='e' * 32, name='战斗服（副本）', item_ids=[top['id']])])
        first = wardrobe.copy_preview(source, target, [])['wardrobe']
        self.assertEqual(first['outfits'][-1]['name'], '战斗服（副本 2）')
        outfit['item_ids'].reverse()
        self.assertFalse(wardrobe.copy_preview(source, first, [])['changed'])
        outfit['notes'] = '雨天'
        updated = wardrobe.copy_preview(source, first, [])['wardrobe']
        self.assertEqual(updated['outfits'][-1]['name'], '战斗服（副本 3）')
        self.assertFalse(wardrobe.copy_preview(source, updated, [])['changed'])
        outfit['name'] = '雨衣'
        self.assertEqual(wardrobe.copy_preview(source, updated, [])['added']['outfits'], 1)

    def test_merge_into_specific_form_preserves_existing_target_slots_and_historical_images(self):
        profile = {'colors': self.colors, 'traits': [], 'body_form': 'small bird'}
        bird = {'name': '青鸟', **profile, 'default_appearance_name': '小雀', 'appearance_versions': {
            'giant': {'name': '巨鸟', 'profile': {**profile, 'body_form': 'towering bird'}},
        }}
        planner.add_form_groups(bird, ['', 'giant'])
        giant_group = bird['form_groups'][planner.form_group_id(bird, 'giant')]
        armor = dict(id='a' * 32, group='top', prompt='steel bird armor')
        giant_group['forms']['giant']['wardrobe'].update(enabled=True, items=[armor])
        temporary = {'name': '青鸟', 'scope': 335, **profile}
        old_look = dict(mode='manual', items=[dict(id='old', group='top', prompt='little scarf')])
        pictures = [dict(id='historical', positive='original scene prompt', cast_slots=[('local', 'local')])]
        solo = dict(id='solo', active=True, cast=['local'], cast_counts={'local': 2}, positive='wide shot', negative='',
                    looks={'local': old_look}, candidates=copy.deepcopy(pictures))
        together = dict(id='together', active=True, cast=['bird', 'local'], cast_counts={'local': 2}, positive='',
                        negative='', looks={'bird': old_look}, candidates=copy.deepcopy(pictures),
                        plot_items={'local': [dict(id='note', kind='held', prompt='letter')]})
        unrelated = dict(id='unrelated', cast=['bird'], cast_versions={'bird': ''})
        state = {'operation': 'review_cards', 'cards': {'bird': bird, 'local': temporary},
                 'scenes': [solo, together, unrelated]}
        with self.assertRaisesRegex(ValueError, '目标形态'):
            app.merge_character(state, 'local', 'bird', 'missing')
        self.assertIn('local', state['cards'])
        app.merge_character(state, 'local', 'bird', 'giant')
        self.assertEqual(solo['cast_versions'], {'bird': 'giant', 'bird @2': 'giant'})
        self.assertEqual(together['cast_versions'], {'bird @2': 'giant'})
        self.assertEqual(unrelated['cast_versions'], {'bird': ''})
        self.assertEqual(together['plot_items']['bird'][0]['prompt'], 'letter')
        self.assertEqual(together['looks'], {'bird': old_look})
        self.assertEqual(solo['looks'], {})
        self.assertEqual(solo['candidates'], pictures)
        self.assertTrue(solo['refresh_form_wardrobe'])
        self.assertEqual(together['candidates'], pictures)
        self.assertEqual(planner.card_for_scene(solo, 'bird', 'bird', state['cards'])['wardrobe']['items'], [armor])

    def test_plot_removes_required_garment_before_filtering_and_keeps_character_colors(self):
        coat = {'id': 'coat', 'group': 'top', 'prompt': 'wool coat', 'source': 'manual'}
        boots = {'id': 'boot', 'group': 'shoes', 'prompt': 'leather boots', 'source': 'manual'}
        closet = {**wardrobe.empty_closet(), 'enabled': True, 'items': [coat, boots], 'required_groups': ['top']}
        cards = {'a': {'name': 'A', 'traits': [], 'colors': self.colors, 'wardrobe': closet}}
        scene = {'id': 'c1p1', 'anchor': 'c1p1', 'chapter': 0, 'title': '窗边', 'summary': '望向窗外',
                 'cast': ['a'], 'looks': {'a': {'mode': 'ai', 'items': [coat, boots]}}}

        class Model:
            def ask_scene_prompts(self, system, payload, validate):
                assert payload['scenes']['c1p1']['cast'][0]['wardrobe']['selected'][1]['id'] == 'boot'
                return {'c1p1': validate('c1p1', {'positive': 'waist-up', 'negative': 'duplicate people',
                    'people': {'a': {'position': 'by window', 'action': 'looks outside', 'props': [],
                        'camera_view': 'back view', 'head_view': 'back view',
                        'wardrobe_adjustments': {'boot': {'state': 'out_of_frame', 'reason': 'waist-up'},
                                                 'coat': {'state': 'not_worn', 'reason': 'laid over chair'}},
                        'plot_items': [{'kind': 'worn', 'group': 'headwear', 'prompt': 'cap',
                                       'anchor': 'c1p1', 'quote': '戴上帽子'},
                                       {'kind': 'held', 'prompt': 'coat draped over a chair',
                                        'anchor': 'c1p1', 'quote': '搭在椅背上', 'visible': True}]}}})}

        scene.update(planner.choose_prompts(Model(), [scene], self.book, cards, self.settings)['c1p1'])
        styling = planner.scene_styling(scene, cards)
        self.assertEqual([item['prompt'] for item in styling['a']['look']['items']], ['leather boots', 'cap'])
        positive, _ = planner.compose(scene, cards, self.settings, styling=styling)
        self.assertIn('back view, head facing away from the camera', positive)
        self.assertIn('red eyes', positive)
        self.assertIn('not wearing a top', positive)
        self.assertIn('coat draped over a chair', positive)
        self.assertNotIn('wool coat', positive)
        self.assertNotIn('leather boots', positive)
        self.assertNotIn('not wearing shoes', positive)
        self.assertEqual(scene['looks']['a']['items'], [coat, boots])

        disabled = {**self.settings, 'allow_model_clothing_exclusion': False}
        unfiltered, _ = planner.compose(scene, cards, disabled)
        self.assertIn('wool coat', unfiltered)
        self.assertIn('leather boots', unfiltered)
        self.assertNotIn('not wearing a top', unfiltered)
        handler = object.__new__(app.Handler)
        handler.edit_scene_prompt({'cards': cards}, scene,
                                  {'manual_wardrobe_adjustments': {'a': {'boot': 'out_of_frame', 'coat': 'visible'}}})
        edited, _ = planner.compose(scene, cards, disabled)
        self.assertIn('wool coat', edited)
        self.assertNotIn('leather boots', edited)
        self.assertIn('wool coat', planner.compose(scene, cards, self.settings)[0])

    def test_absence_stays_in_its_person_and_uses_the_custom_group_label(self):
        cloak = {'id': 'cloak', 'group': 'custom-wrap', 'prompt': 'red cape'}
        trousers = {'id': 'trousers', 'group': 'bottom', 'prompt': 'gray trousers'}
        closet = {**wardrobe.empty_closet(), 'groups': [{'id': 'custom-wrap', 'label': '仪式外搭', 'conflicts': []}]}
        cards = {key: {'name': key, 'traits': [], 'colors': self.colors, 'wardrobe': closet} for key in ('a', 'b')}
        scene = {'cast': ['a', 'b'], 'looks': {key: {'items': [cloak, trousers]} for key in cards},
                 'people': {key: {'position': 'by the doorway', 'action': 'standing', 'props': []} for key in cards},
                 'positive': 'two-shot', 'negative': '',
                 'wardrobe_adjustments': {'b': {'cloak': {'state': 'not_worn', 'reason': 'outside the ceremony'}}}}
        positive, _ = planner.compose(scene, cards, self.settings)
        first, second = positive.splitlines()[-2:]
        self.assertIn('red cape, gray trousers', first)
        self.assertIn('not wearing 仪式外搭, gray trousers', second)
        self.assertNotIn('red cape', second)
        self.assertNotIn('not wearing 仪式外搭', first)

        scene['plot_items'] = {'b': [{'id': 'replacement', 'kind': 'worn', 'group': 'custom-wrap',
                                      'prompt': 'white cape'}]}
        second = planner.compose(scene, cards, self.settings)[0].splitlines()[-1]
        self.assertIn('white cape', second)
        self.assertNotIn('not wearing 仪式外搭', second)

    def test_excluded_one_piece_describes_each_unworn_half(self):
        cards = {'a': {'name': 'A', 'traits': [], 'colors': self.colors}}
        dress = {'id': 'dress', 'group': 'one_piece', 'prompt': 'linen dress'}
        scene = {'cast': ['a'], 'positive': 'wide shot', 'negative': 'blur',
                 'looks': {'a': {'items': [dress]}},
                 'wardrobe_adjustments': {'a': {'dress': {'state': 'not_worn'}}}}

        positive, _ = planner.compose(scene, cards, self.settings)
        self.assertIn('not wearing a top, not wearing bottoms', positive)
        self.assertNotIn('not wearing a one-piece outfit', positive)

        scene['plot_items'] = {'a': [{'id': 'cape', 'kind': 'worn', 'group': 'top', 'prompt': 'blue cape'}]}
        positive, _ = planner.compose(scene, cards, self.settings)
        self.assertIn('not wearing bottoms, blue cape', positive)
        self.assertNotIn('not wearing a top', positive)

        scene.pop('plot_items')
        scene['wardrobe_adjustments']['a']['dress']['state'] = 'out_of_frame'
        positive, _ = planner.compose(scene, cards, self.settings)
        self.assertNotIn('not wearing', positive)

    def test_new_plot_group_is_written_to_the_scene_and_replaces_clashing_clothes(self):
        cards = {'a': {'name': 'A', 'traits': [], 'colors': self.colors}}
        self.book['chapters'][0]['paragraphs'][0]['text'] = '她到海边前已经换好了泳装。'
        scene = {'id': 'c1p1', 'anchor': 'c1p1', 'chapter': 0, 'title': '海边', 'summary': '走向沙滩',
                 'cast': ['a'], 'candidates': []}

        class Model:
            def ask_scene_prompts(self, system, payload, validate):
                assert 'group_conflicts' in system
                person = {'position': 'by the beach umbrella', 'action': 'waves', 'props': [],
                          'camera_view': 'side view', 'head_view': 'side view', 'wardrobe_adjustments': {},
                          'clothing': [{'group': 'top', 'prompt': 'cotton blouse'},
                                       {'group': 'bottom', 'prompt': 'gray trousers'}],
                          'plot_items': [{'kind': 'worn', 'prompt': 'blue swimwear', 'group_label': '泳衣',
                                          'group_conflicts': ['top', 'bottom', 'one_piece'],
                                          'anchor': 'c1p1', 'quote': '已经换好了泳装'}]}
                return {'c1p1': validate('c1p1', {'positive': 'beach umbrella', 'negative': 'duplicates',
                                                 'people': {'a': person}})}

        scene.update(planner.choose_prompts(Model(), [scene], self.book, cards, self.settings)['c1p1'])
        item = scene['plot_items']['a'][0]
        self.assertEqual(item['temporary_group']['label'], '泳衣')
        styling = planner.scene_styling(scene, cards)['a']
        self.assertEqual(styling['plot'][0]['status'], 'applied')
        self.assertIn('blue swimwear', styling['appearance'])
        self.assertNotIn('cotton blouse', styling['appearance'])
        self.assertNotIn('wardrobe', cards['a'])
        disabled = planner.scene_styling(scene, cards, replace_plot_clothing=False)['a']
        self.assertEqual(disabled['plot'][0]['status'], 'unmapped')
        self.assertIn('cotton blouse', disabled['appearance'])
        item['group_conflicts'] = ['missing-group']
        self.assertEqual(planner.scene_styling(scene, cards)['a']['plot'][0]['status'], 'group_conflicts_unknown')

    def test_existing_plot_group_with_no_clashing_clothes_can_be_adopted_on_redraw(self):
        clothing = {'id': 'shirt', 'group': 'top', 'prompt': 'blouse'}
        hairstyle = {'id': 'hair', 'group': 'hairstyle', 'prompt': 'ponytail'}
        scene = {'cast': ['a'], 'positive': 'beach', 'negative': '', 'candidates': [],
                 'looks': {'a': {'items': [clothing, hairstyle]}},
                 'wardrobe_adjustments': {'a': {'shirt': {'state': 'not_worn'}}},
                 'plot_items': {'a': [{'id': 'swimwear', 'kind': 'worn', 'prompt': 'blue swimsuit',
                                       'group': 'missing', 'group_label': '泳衣', 'enabled': True,
                                       'anchor': 'c1p1', 'quote': '已经换好了泳装'}]}}
        cards = {'a': {'name': 'A', 'traits': [], 'colors': self.colors}}
        app.enqueue({'settings': self.settings, 'cards': cards}, scene, 1)
        item = scene['plot_items']['a'][0]
        self.assertEqual(item['temporary_group']['label'], '泳衣')
        self.assertIn('blue swimsuit', scene['candidates'][0]['positive'])
        self.assertEqual(scene['candidates'][0]['plot_items']['a'][0]['status'], 'applied')

    def test_switch_defaults_to_on_and_ignores_unsolicited_model_exclusions_when_off(self):
        self.assertTrue(app.project_settings({})['allow_model_clothing_exclusion'])
        saved = {'settings': self.settings, 'operation': 'analyze', 'scenes': []}
        app.apply_prompt_settings(saved, {'allow_model_clothing_exclusion': False})
        self.assertFalse(saved['settings']['allow_model_clothing_exclusion'])
        cards = {'a': {'name': 'A', 'traits': [], 'colors': self.colors}}
        scene = {'id': 'c1p1', 'anchor': 'c1p1', 'chapter': 0, 'title': '窗边', 'summary': '望向窗外', 'cast': ['a']}

        class Model:
            def ask_scene_prompts(self, system, payload, validate):
                assert 'Clothing exclusion is off' in system
                person = {'position': 'by window', 'action': 'looks outside', 'props': [], 'plot_items': [],
                          'camera_view': 'side view', 'head_view': 'side view',
                          'clothing': [{'group': 'top', 'prompt': 'blue shirt', 'visible': False}],
                          'wardrobe_adjustments': {'generated:top': {'state': 'not_worn', 'reason': 'example'}}}
                return {'c1p1': validate('c1p1', {'positive': 'waist-up', 'negative': 'duplicates',
                                                 'people': {'a': person}})}

        scene.update(planner.choose_prompts(Model(), [scene], self.book, cards, saved['settings'])['c1p1'])
        self.assertEqual(scene['wardrobe_adjustments'], {'a': {}})
        self.assertIn('blue shirt', planner.compose(scene, cards, saved['settings'])[0])

    def test_shared_prompt_form_defines_the_clothing_checkbox_only_once(self):
        class Fields(HTMLParser):
            def __init__(self):
                super().__init__()
                self.section = None
                self.controls = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag in ('form', 'template'):
                    self.section = attrs.get('id')
                if tag == 'input' and attrs.get('name') == 'allow_model_clothing_exclusion':
                    self.controls.append((self.section, attrs.get('type'), 'checked' in attrs))

            def handle_endtag(self, tag):
                if tag in ('form', 'template'):
                    self.section = None

        fields = Fields()
        fields.feed((app.STATIC / 'index.html').read_text(encoding='utf-8'))
        self.assertEqual(fields.controls, [('prompt-fields', 'checkbox', True)])
        for checked in (True, False):
            saved = app.clean_settings({**self.settings, 'api_model': 'test', 'allow_model_clothing_exclusion': checked})
            self.assertIs(saved['allow_model_clothing_exclusion'], checked)

    def test_cited_context_and_exact_book_quota(self):
        settings = {**self.settings, 'mode': 'book', 'target': 200, 'analysis_batch_scene_limit': 200}
        payload = planner.analysis_batches(self.book, settings)[0]
        self.assertEqual(payload['chapters'][0]['group_target'], 200)
        self.assertNotIn('group_candidate_limit', payload['chapters'][0])

        class Model:
            def ask(self, system, payload, validate, **kwargs):
                return validate({'scenes': [{'anchor': 'c1p1', 'title': '窗边', 'summary': '望向窗外',
                    'time_block': 't1', 'kind': 'other', 'cast': ['异兽'], 'cast_counts': {'异兽': 2}, 'visual_context': {
                        'time': {'text': '深夜', 'anchor': 'c1p1', 'quote': '深夜'},
                        'lighting': {'text': '日光', 'anchor': 'c1p1', 'quote': '太阳升起来了'}}}],
                    'observations': []})

        scene = planner.extract(Model(), payload)['scenes'][0]
        self.assertEqual(scene['time_block'], 't1')
        self.assertEqual(scene['cast_counts'], {'异兽': 2})
        self.assertEqual(scene['visual_context']['time']['quote'], '深夜')
        self.assertIsNone(scene['visual_context']['lighting'])

    def test_plot_filter_runs_before_pagination(self):
        scenes = [{'id': str(i)} for i in range(25)]

        def status(scene):
            return {'a': [{'status': 'unmapped' if int(scene['id']) >= 5 else 'applied'}]}

        page, info = app.review_slice(scenes, None, {'filter': ['plot_pending'], 'page_size': ['10'],
                                                    'page': ['2']}, status)
        self.assertEqual(page[0]['id'], '15')
        self.assertEqual(info['total'], 20)

    def test_selection_uses_model_order_and_scopes_time_blocks_by_batch(self):
        self.book['chapters'][0]['paragraphs'] = [{'id': f'c1p{i}', 'text': '正文'} for i in range(1, 4)]
        scenes = [{'anchor': f'c1p{i}', 'time_block': 't1', 'cast': ['a']} for i in range(1, 4)]
        batches = {'a': {'scenes': scenes[:1]}, 'b': {'scenes': [scenes[2], scenes[1]]}}
        settings = {**self.settings, 'target': 2, 'mode': 'book'}
        _, selected = planner.select(self.book, batches, settings)
        self.assertEqual([scene['anchor'] for scene in selected if scene['active']], ['c1p1', 'c1p3'])
        self.assertEqual([scene['time_block'] for scene in selected], ['a:t1', 'b:t1'])
        self.assertFalse(planner.same_time_block(*selected))
        self.assertEqual(planner.scene_prompt_batches(selected), [selected])
        evidence = {'time': {'anchor': 'c1p1', 'quote': '当天下午'},
                    'location': {'anchor': 'c1p1', 'quote': '沙滩伞下'}}
        selected[0]['visual_context'] = evidence
        selected[1]['visual_context'] = {**evidence, 'time': {'anchor': 'c1p3', 'quote': '当天下午'}}
        self.assertFalse(planner.same_time_block(*selected))
        selected[1]['visual_context'] = evidence
        self.assertTrue(planner.same_time_block(*selected))

    def test_prompt_batches_pack_short_blocks_and_split_long_blocks_at_ten(self):
        def scene(i, block, cast):
            return {'anchor': f'c1p{i}', 'chapter': 0, 'time_block': block, 'cast': cast}

        scenes = [scene(i, 'a:t1', ['a', 'b']) for i in range(1, 6)] + [scene(6, 'a:t2', ['a', 'b'])]
        self.assertEqual(planner.scene_prompt_batches(scenes[::-1]), [scenes[:5], scenes[5:]])
        mixed = [scene(i, f't{i // 3}', []) for i in range(1, 10)]
        self.assertEqual([len(batch) for batch in planner.scene_prompt_batches(mixed)], [2, 3, 4])
        long = [scene(i, 't1', ['a', 'b', 'c', 'd']) for i in range(1, 13)]
        self.assertEqual(planner.scene_prompt_batches(long), [long[:10], long[10:]])
        missing = [scene(i, '', []) for i in range(1, 7)]
        self.assertEqual(planner.scene_prompt_batches(missing), [missing[:4], missing[4:]])
