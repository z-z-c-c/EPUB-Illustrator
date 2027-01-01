import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import form_timeline
import identities
import planner
from providers import ProviderError


def novel(*chapters):
    return {'chapters': [{'title': str(n), 'paragraphs': [
        {'id': f'c{n}p{i}', 'text': text} for i, text in enumerate(lines, 1)]}
        for n, lines in enumerate(chapters, 1)]}


def event(anchor, action, form='', **extra):
    return dict(anchor=anchor, action=action, form=form, name='阿青', **extra)


def scene(anchor, block=None):
    return dict(anchor=anchor, title='行进', summary='阿青前行', cast=['阿青'], kind='other', time_block=block)


class FormTimelineTests(unittest.TestCase):
    def setUp(self):
        self.settings = dict(app.DEFAULTS, translate_features=False, mode='chapter', target=12, allow_appearance_versions=True)
        self.reviews = []
        self.review_prompts = []
        self.transitions = []
        self.responses = {}

    def ask(self, system, payload, validate, **kwargs):
        if 'sources' in payload:
            return validate({'merges': []})
        if 'transitions' in payload:
            self.transitions.append(payload['transitions'])
            if self.responses.get('offline'):
                raise ProviderError('offline')
            return validate({'decisions': self.responses.get('decisions', [])})
        if 'occurrences' in payload:
            self.reviews.append(payload)
            self.review_prompts.append(system)
            return validate({'forms': self.responses.get('forms', [])})
        return validate(self.responses['novel'])

    def run_book(self, lines, events, scenes, observations=None):
        book = novel(lines)
        self.responses['novel'] = dict(scenes=scenes, observations=observations or [], form_events=events)
        payload, = planner.analysis_batches(book, self.settings)
        for row in events:
            if isinstance(row, dict) and 'quote' not in row:
                row['quote'] = lines[int(row['anchor'].split('p')[1]) - 1]
        result = planner.extract(self, payload)
        _, scenes = planner.select(book, {'a': result}, self.settings)
        self.evidence = identities.resolve(book, scenes, {'a': result}, self,
                                           allow_appearance_versions=self.settings['allow_appearance_versions'])
        self.result = result
        self.scenes = scenes
        return [s.get('cast_versions', {}).get('阿青') for s in scenes]

    def test_plural_forms_find_unique_paragraphs_and_do_not_duplicate_the_identity(self):
        lines = ['阿青第一次走进大厅', '阿青头发半白', '她的头发全白', '她离开大厅']
        obs = dict(name='阿青', anchor='c1p1', appearance='ordinary visitor',
                   appearance_versions=[dict(name='半白', quote='头发半白'),
                                        dict(name='全白', quote='头发全白', anchor='c1p3'),
                                        dict(name='半白', quote='头发半白'), dict(name='含混', quote='头发'),
                                        dict(name='错引', quote='头发半白', anchor='c1p1'),
                                        dict(name='虚构', quote='长出翅膀'), None])
        self.run_book(lines, [], [scene('c1p2'), scene('c1p3')], [obs])
        self.assertEqual([(r['anchor'], r['form']) for r in self.result['form_events']],
                         [('c1p2', '半白'), ('c1p3', '全白')])
        self.assertEqual(len(self.evidence['阿青']['evidence']), 1)
        self.assertEqual(set(self.evidence['阿青']['observed_versions']), {'半白', '全白'})

    def test_plural_and_singular_accept_only_local_evidence_for_unnamed_roles(self):
        row = dict(name='卫兵', anchor='a', identity_kind='unnamed',
                   appearance_version=dict(name='年轻', quote='年轻的卫兵'),
                   appearance_versions=[dict(name='年轻', quote='年轻的卫兵'),
                                        dict(name='年迈', quote='年迈的卫兵')])
        forms = list(planner.observation_forms(row, {'a': ['年轻的卫兵'], 'b': ['年迈的卫兵']}, {'a': 1, 'b': 2}))
        self.assertEqual(forms, [dict(name='年轻', quote='年轻的卫兵', anchor='a')])

    def test_unlabelled_earlier_body_survives_one_labelled_change(self):
        lines = ['阿青挥动双翼', '阿青左翼被齐根斩断', '阿青走开']
        self.run_book(lines, [event('c1p2', 'set_base', '断翼')], [scene('c1p1'), scene('c1p3')])
        self.assertEqual(self.evidence['阿青']['earlier_scene']['anchor'], 'c1p1')
        normal = dict(traits=['two wings'], colors=dict.fromkeys(planner.CARD_COLORS, 'not applicable'),
                      body_form='bird', form_kind='nonhumanoid', clothing_policy='grounded',
                      inferred=False, inferred_colors=[])
        other = dict(normal, name='断翼', sources=['断翼'], traits=['one wing'])
        self.responses['novel'] = {'cards': {'阿青': dict(normal, default_appearance_name='双翼',
                                    default_appearance_sources=[], appearance_versions=[other])}}
        cards = planner.cards_for(self, self.evidence, self.settings)
        app.finalize_scene_forms(self.scenes, cards)
        self.assertNotIn('earlier_scene', cards['阿青'])
        before, after = [planner.card_appearance(planner.card_for_scene(s, '阿青', '阿青', cards))
                         for s in self.scenes]
        self.assertIn('two wings', before)
        self.assertIn('one wing', after)
        self.assertNotIn('two wings', after)

    def test_separate_ordinary_evidence_survives_even_if_only_the_swapped_form_has_an_id(self):
        original = dict(traits=['cat ears'], colors=dict.fromkeys(planner.CARD_COLORS, 'not applicable'),
                        body_form='human', form_kind='humanoid', clothing_policy='auto', inferred=False, inferred_colors=[])
        swapped = dict(original, name='公主身体', sources=['换身'], traits=['pink hair'])
        self.responses['novel'] = {'cards': {'叶落': dict(original, default_appearance_name='女仆',
                                    default_appearance_sources=[], appearance_versions=[swapped])}}
        record = dict(name='叶落', evidence=[dict(anchor='c1p1', description='maid with cat ears')],
                      observed_versions={'换身': dict(name='公主身体', evidence=[dict(anchor='c9p1', quote='互换身体')])})
        cards = planner.cards_for(self, {'叶落': record}, self.settings)
        self.assertEqual(cards['叶落']['default_appearance_name'], '女仆')
        self.assertEqual(cards['叶落']['appearance_version_aliases'], {'换身': '换身'})
        self.assertIn('pink hair', planner.card_appearance(planner.card_for_version(cards['叶落'], '换身')))

    def test_invalid_or_merged_simultaneous_forms_do_not_multiply_the_cast(self):
        lines = ['阿青站在窗前', '窗后另有分身']
        bodies = [dict(name='本体', anchor='c1p1', quote=lines[0]),
                  dict(name='化身', anchor='c1p2', quote='伪造的原文')]
        shot = dict(scene('c1p1'), simultaneous_forms={'阿青': bodies})
        self.run_book(lines, [], [shot])
        self.assertNotIn('simultaneous_forms', self.scenes[0])
        bodies[1]['quote'] = lines[1]
        self.run_book(lines, [], [shot])
        card = dict(name='阿青', appearance_version_aliases={'本体': '', '化身': ''})
        app.finalize_scene_forms(self.scenes, {'阿青': card})
        self.assertFalse(self.scenes[0].get('cast_counts'))
        self.assertEqual(self.scenes[0]['cast_versions'], {'阿青': ''})

    def test_extra_future_excerpt_cannot_be_used_as_a_current_form(self):
        lines = ['阿青是少年', '阿青的眼睛变成灰色', '前进', '休息', '走路', '瞳子转变回红色']
        changes = [event('c1p1', 'set_base', '少年')]
        self.responses['forms'] = [dict(id='F1', form='new', name='红瞳', description='red eyes',
                                        scope='ongoing', anchor='c1p6', quote=lines[5])]
        self.assertEqual(self.run_book(lines, changes, [scene('c1p2')]), ['少年'])
        self.assertIn('c1p6', self.reviews[0]['occurrences']['F1']['end_only_ids'])
        self.assertNotIn('红瞳', self.evidence['阿青']['observed_versions'])

    def test_missed_onset_between_shots_uses_first_confirmed_change(self):
        lines = ['阿青有双翼', '阿青左翼被齐根斩断', '她喝水', '她出门', '她上车', '她休息', '伤口已愈合']
        changes = [event('c1p1', 'set_base', '双翼')]
        self.responses['forms'] = [dict(id='F1', form='new', name='断翼', description='only one wing',
                                        scope='ongoing', change_at='c1p2', anchor='c1p2', quote=lines[1])]
        self.assertEqual(self.run_book(lines, changes, [scene('c1p1'), scene('c1p5'), scene('c1p6')]),
                         ['双翼', '断翼', '断翼'])
        self.assertIn('c1p2', self.reviews[0]['occurrences']['F1']['paragraph_ids'])
        for s in self.scenes[1:]:
            self.assertEqual(s['cast_form_evidence']['阿青']['effective_from'], 'c1p2')

    def test_review_can_end_a_temporary_change_between_unillustrated_paragraphs(self):
        lines = ['阿青已成年', '阿青的眼睛变成灰色', '起身', '前进', '休息', '瞳子从灰色向红色转变', '回家']
        changes = [event('c1p1', 'set_base', '成年')]
        decision = dict(id='F1', form='new', name='灰瞳', description='gray eye', scope='ongoing',
                        temporary=True, anchor='c1p2', quote=lines[1], end=dict(anchor='c1p6', quote=lines[5]))
        self.responses['forms'] = [decision]
        shots = [scene('c1p2'), scene('c1p4'), scene('c1p7')]
        self.assertEqual(self.run_book(lines, changes, shots), ['灰瞳', '灰瞳', '成年'])
        self.assertIn('c1p6', self.reviews[0]['occurrences']['F1']['paragraph_ids'])
        decision['end']['quote'] = '不存在'
        self.assertEqual(self.run_book(lines, changes, shots), ['灰瞳', '成年', '成年'])

    def test_two_simultaneous_bodies_have_separate_prompt_slots_without_a_timeline_switch(self):
        lines = ['阿青的分身站在水晶前', '水晶里的本体睁开了眼睛', '分身走开了']
        bodies = [dict(name='分身', anchor='c1p1', quote='分身站在水晶前'),
                  dict(name='本体', anchor='c1p2', quote='水晶里的本体')]
        self.run_book(lines, [event('c1p1', 'set_base', '分身')],
                      [dict(scene('c1p2'), simultaneous_forms={'阿青': bodies}), scene('c1p3')])
        original = dict(traits=['short hair'], colors=dict.fromkeys(planner.CARD_COLORS, 'not applicable'),
                        body_form='human', form_kind='humanoid', clothing_policy='auto', inferred=False, inferred_colors=[])
        variant = dict(original, name='本体', sources=['本体'], traits=['long hair'])
        self.responses['novel'] = {'cards': {'阿青': dict(original, default_appearance_name='分身',
                                    default_appearance_sources=['分身'], appearance_versions=[variant])}}
        cards = planner.cards_for(self, self.evidence, self.settings)
        self.assertTrue(app.finalize_scene_forms(self.scenes, cards))
        self.assertFalse(app.finalize_scene_forms(self.scenes, cards))
        self.assertEqual(self.scenes[0]['cast_versions'], {'阿青': '', '阿青 @2': '本体'})
        self.assertEqual(self.scenes[1]['cast_versions'], {'阿青': ''})
        model = unittest.mock.Mock()
        model.ask_scene_prompts.return_value = {}
        planner.choose_prompts(model, self.scenes[:1], novel(lines), cards, self.settings)
        entries = model.ask_scene_prompts.call_args.args[1]['scenes']['c1p2']['cast']
        self.assertEqual([entry['appearance_version'] for entry in entries], ['分身', '本体'])
        self.assertEqual([entry['staging_hint']['cue'] for entry in entries], [b['quote'] for b in bodies])
        self.assertIn('short hair', entries[0]['fixed_appearance'])
        self.assertIn('long hair', entries[1]['fixed_appearance'])

    def test_growth_nested_layers_flashback_and_single_scene_do_not_overwrite_base(self):
        lines = ['阿青还是幼童', '阿青已经长大', '展开羽翼', '她飞走了', '披上金甲龙鳞', '她降落了',
                 '她梦回童年', '推门', '回到现实', '收起鳞甲', '回想着童年', '出门', '落地收翼', '抵达']
        events = [event('c1p1', 'set_base', '幼年'), event('c1p2', 'set_base', '成年'),
                  event('c1p3', 'enter', '银翼'), event('c1p5', 'enter', '龙'),
                  event('c1p7', 'flashback', '幼年'), event('c1p9', 'resume'),
                  event('c1p10', 'exit', '龙'), event('c1p11', 'scene_only', '幼年'),
                  event('c1p13', 'exit', '银翼')]
        shots = [scene(f'c1p{i}') for i in (1, 2, 4, 6, 8, 9, 10, 11, 12, 14)]
        self.assertEqual(self.run_book(lines, events[::-1], shots),
                         ['幼年', '成年', '银翼', '龙', '幼年', '龙', '银翼', '幼年', '银翼', '成年'])
        self.assertEqual(self.reviews, [])
        self.assertEqual(set(self.evidence['阿青']['observed_versions']), {'幼年', '成年', '龙', '银翼'})

    @patch.object(planner, "ANALYSIS_VERSION", 8)
    def test_cross_batch_resume_after_absence_and_recovery(self):
        book = novel(['阿青已经成年', '长出银翼'], ['远方传来风声'], ['穿云而过'], ['双翼消散', '下山'])
        state = {'settings': dict(self.settings, target=1, analysis_batch_scene_limit=1)}
        requests = []
        interrupted = False
        outer = self

        class Model:
            def ask(self, system, payload, validate, **kwargs):
                nonlocal interrupted
                chapter, = payload['chapters']
                n = chapter['number']
                requests.append(n)
                rows = []
                if n == 1:
                    rows = [event('c1p1', 'set_base', '成年', quote='阿青已经成年'),
                            event('c1p2', 'enter', '银翼', quote='长出银翼', duration_hint='短时技能')]
                elif n == 3:
                    if not interrupted:
                        interrupted = True
                        raise ProviderError('offline')
                    prior = payload['prior_characters'][0]['prior_form']
                    outer.assertEqual(prior['name'], '银翼')
                    outer.assertNotIn('base_form', prior)
                    outer.assertNotIn('temporary_forms', prior)
                elif n == 4:
                    rows = [event('c4p1', 'exit', '银翼', quote='双翼消散')]
                scenes = [scene(chapter['paragraphs'][-1]['id'])] if n != 2 else []
                return validate(dict(scenes=scenes, observations=[], form_events=rows))

        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ProviderError):
                app.extract_book(Path(temp), state, book, Model(), None)
            results = app.extract_book(Path(temp), state, book, Model(), None)
        self.assertEqual(requests, [1, 2, 3, 3, 4])
        _, scenes = planner.select(book, results, self.settings)
        identities.resolve(book, scenes, results, self)
        self.assertEqual([row['cast_versions']['阿青'] for row in scenes], ['银翼', '银翼', '成年'])
        self.assertEqual(self.reviews[0]['occurrences']['F1']['scene_anchor'], 'c3p1')

    def test_unillustrated_reversal_revises_inheritance_until_next_explicit_event(self):
        lines = ['阿青已成年', '阿青长出双翼', '阿青收起双翼', '石阶', '云雾', '月亮', '拂晓',
                 '城堡', '阿青又长出双翼', '月色']
        changes = [event('c1p1', 'set_base', '成年'), event('c1p2', 'enter', '银翼'),
                   event('c1p9', 'enter', '银翼')]
        self.responses['forms'] = [dict(id='F1', form='V1', anchor='c1p3', quote=lines[2], restore_from='c1p3')]
        versions = self.run_book(lines, changes, [scene(f'c1p{i}') for i in (2, 7, 8, 10)])
        self.assertIn('c1p3', self.reviews[0]['passages'])
        self.assertEqual(versions, ['银翼', '成年', '成年', '银翼'])
        self.assertEqual(self.scenes[2]['cast_form_evidence']['阿青']['effective_from'], 'c1p3')

    def test_restore_can_correct_intervening_inherited_scenes(self):
        lines = ['阿青是成年人', '阿青长出双翼', '她的人类身躯完整如初', '晨光', '早餐', '出发']
        changes = [event('c1p1', 'set_base', '成年'), event('c1p2', 'enter', '银翼')]
        self.responses['forms'] = [dict(id='F1', form='V1', anchor='c1p3', quote=lines[2], restore_from='c1p3')]
        shots = [scene('c1p2', 'a'), scene('c1p3', 'b'), scene('c1p5', 'c'), scene('c1p6', 'c')]
        shots[1]['cast_versions'] = {'阿青': '银翼'}
        self.assertEqual(self.run_book(lines, changes, shots), ['银翼', '成年', '成年', '成年'])
        self.assertEqual(self.reviews[0]['occurrences']['F1']['scene_anchor'], 'c1p5')

    def test_invalid_events_do_not_change_the_stack_and_elapsed_time_never_pops_it(self):
        lines = ['阿青是成年人', '长出龙鳞', '次日', '乌云', '晴空']
        changes = [event('c1p1', 'set_base', '成年'), event('c1p2', 'enter', '龙'),
                   event('c1p2', 'enter', '龙'), event('c1p3', 'exit', '银翼'),
                   event('c1p4', 'exit', '龙', quote='不存在'), event('c1p4', 'bad', '龙'),
                   event('c1p4', 'replace'), event('invalid', 'reset', quote='晴空'), 12]
        self.assertEqual(self.run_book(lines, changes, [scene('c1p3'), scene('c1p5')]), ['龙', '龙'])
        self.assertEqual(len(self.result['form_events']), 3)
        self.assertTrue(self.reviews)
        self.assertNotIn('cast_form_fallback', self.scenes[0])

    def test_confirm_reverts_and_inferred_return_is_audited(self):
        lines = ['阿青成年', '化身为龙', '龙鳞已经消失', '晚餐']
        changes = [event('c1p1', 'set_base', '成年'), event('c1p2', 'enter', '龙'),
                   event('c1p3', 'confirm', '成年', inferred=True)]
        self.assertEqual(self.run_book(lines, changes, [scene('c1p4')]), ['成年'])
        self.assertEqual(self.reviews[0]['occurrences']['F1']['review_reason'], 'uncertain change')

    def test_rejected_inferred_return_does_not_spread(self):
        lines = ['阿青成年', '化身为龙', '阿青回家吃饭', '阿青的鳞片仍在发光', '她出门了']
        changes = [event('c1p1', 'set_base', '成年'), event('c1p2', 'enter', '龙'),
                   event('c1p3', 'reset', inferred=True)]
        self.responses['forms'] = [dict(id='F1', form='V2', anchor='c1p4', quote=lines[3])]
        self.assertEqual(self.run_book(lines, changes, [scene('c1p4'), scene('c1p5')]), ['龙', '龙'])

    def test_failed_review_preserves_stack_and_next_explicit_exit(self):
        lines = ['阿青已成年', '阿青披上鳞片', '次日', '解除龙化', '晨光']
        changes = [event('c1p1', 'set_base', '成年'), event('c1p2', 'enter', '龙'),
                   event('c1p4', 'exit', '龙')]
        ask = self.ask

        def fail_review(system, payload, validate, **options):
            if 'occurrences' in payload:
                self.reviews.append(payload)
                raise ProviderError('offline')
            return ask(system, payload, validate, **options)

        with patch.object(self, 'ask', side_effect=fail_review):
            self.assertEqual(self.run_book(lines, changes, [scene('c1p3'), scene('c1p5')]), ['龙', '成年'])
        self.assertEqual(len(self.reviews), 1)
        cards = {'阿青': dict(name='阿青', default_appearance_name='幼年',
                            appearance_version_aliases={'成年': 'adult', '龙': 'dragon'},
                            appearance_versions={'adult': {'name': '成年'}, 'dragon': {'name': '龙'}})}
        app.finalize_scene_forms(self.scenes, cards)
        self.assertEqual([s['cast_versions']['阿青'] for s in self.scenes], ['dragon', 'adult'])

    def test_merged_temporary_role_updates_the_correct_character(self):
        lines = ['阿青成年', '来客张开巨翼', '她站起身', '阿青走入山谷']
        changes = [event('c1p1', 'set_base', '成年'),
                   dict(event('c1p2', 'enter', '翼人'), name='来客')]
        obs = [dict(name='来客', anchor='c1p2', identity_kind='unnamed', appearance='双翼')]
        scenes = [dict(scene('c1p3'), cast=['来客']), scene('c1p4')]
        with patch.object(identities, 'audit', return_value={'来客 @c1': '阿青'}):
            self.assertEqual(self.run_book(lines, changes, scenes, obs), ['翼人', '翼人'])
        self.assertFalse(self.result['form_events'][1]['named'])

    def test_replace_reset_and_confirmation(self):
        state = form_timeline.State()
        for i, (action, form) in enumerate([('set_base', '成年'), ('enter', '银翼'), ('enter', '火龙'),
                                            ('replace', '冰龙'), ('confirm', '冰龙')], 1):
            state = state.advance(event(f'c1p{i}', action, form, quote=form))
        self.assertEqual([layer['form'] for layer in state.stack], ['银翼', '冰龙'])
        self.assertEqual(state.stack[-1]['entered_at'], 'c1p4')
        self.assertEqual(state.advance(event('c1p6', 'reset')).current['form'], '成年')

    def test_verified_return_from_an_unmarked_observation_repairs_later_scenes(self):
        lines = ['阿青成年', '阿青伸展双翼', '阿青恢复普通人的模样', '向前走']
        events = [event('c1p1', 'set_base', '成年'), event('c1p2', 'enter', '银翼')]
        obs = [dict(name='阿青', anchor='c1p3', appearance_version=dict(name='成年', quote=lines[2]))]
        self.responses['forms'] = [dict(id='F1', form='V1', anchor='c1p3', quote=lines[2], restore_from='c1p3')]
        shots = [dict(scene('c1p3'), cast_versions={'阿青': '成年'}), scene('c1p4')]
        self.assertEqual(self.run_book(lines, events, shots, obs), ['成年', '成年'])

    def test_rebirth_reclassifies_source_and_survives_checkpoint_reload(self):
        book = novel(['阿青还是少年'], ['阿青转生成为精灵', '走出森林'], ['她走过山谷'], ['她继续赶路'],
                     ['又过了很久'], ['阿青变成巨龙', '她化为冰龙'], ['龙鳞消散', '精灵醒来'], ['她返回家乡'])
        changes = [event('c1p1', 'set_base', '少年'), event('c2p1', 'replace', '精灵'),
                   event('c6p1', 'enter', '巨龙'), event('c6p2', 'replace', '冰龙'), event('c7p1', 'reset')]
        for row in changes:
            chapter = book['chapters'][int(row['anchor'][1]) - 1]
            row['quote'] = chapter['paragraphs'][int(row['anchor'][-1]) - 1]['text']
        self.responses.update(novel=dict(observations=[], form_events=changes, scenes=[
            scene(pid) for pid in ('c1p1', 'c2p2', 'c6p2', 'c7p2', 'c8p1')]),
            decisions=[dict(id='E1', action='set_base', anchor='c2p1', quote='转生成为精灵')])
        settings = dict(self.settings, target=1)
        payload, = planner.analysis_batches(book, settings)
        result = planner.extract(self, payload)
        results = {'first': result}
        _, scenes = planner.select(book, results, settings)
        state = dict(settings=settings, cards={})
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            path = folder / 'analysis-batches.json'
            path.write_text(json.dumps(dict(results, unrelated={'other': 1})), encoding='utf-8')
            app.resolve_scene_identities(folder, state, book, scenes, results, self, None)
            saved = app.read(folder, path.name)
        self.assertEqual(saved['unrelated'], {'other': 1})
        edited = saved['first']['form_events'][1]
        self.assertEqual(edited['action'], 'set_base')
        self.assertEqual(edited['transition_review']['original_action'], 'replace')
        self.assertEqual(edited['transition_review']['quote'], '转生成为精灵')
        self.assertEqual(len(self.transitions), 1)
        self.assertEqual(set(self.transitions[0]), {'E1'})
        case = self.transitions[0]['E1']
        self.assertEqual(case['reasons'], ['replace_without_temporary_form', 'return_to_long_absent_base'])
        self.assertEqual(case['base']['form'], '少年')
        self.assertEqual(case['return_scene'], 'c7p2')
        self.assertIn('c7p2', case['passages'])
        self.assertEqual([s['cast_versions']['阿青'] for s in scenes], ['少年', '精灵', '冰龙', '精灵', '精灵'])
        _, rerun = planner.select(book, {'first': saved['first']}, settings)
        identities.resolve(book, rerun, {'first': saved['first']}, self)
        self.assertEqual(len(self.transitions), 1)
        self.assertEqual(rerun[-1]['cast_versions']['阿青'], '精灵')

    def test_suspect_replace_is_provisional_at_the_batch_boundary(self):
        state = form_timeline.State().advance(event('c1p1', 'set_base', '少年', quote='少年'))
        state = state.advance(event('c2p1', 'replace', '精灵', quote='成为精灵'))
        self.assertEqual(state.context()['needs_check'], 'c2p1')
        self.assertFalse(state.context()['at_boundary'])
        self.assertEqual(state.context()['base_form'], '少年')

    def test_unknown_replace_is_not_automatically_permanent(self):
        lines = ['阿青成年', '阿青暂时化作巨龙', '鳞片消失', '出门']
        changes = [event('c1p1', 'set_base', '成年'), event('c1p2', 'replace', '巨龙'), event('c1p3', 'reset')]
        decision = dict(id='E1', action='set_base', anchor='c1p2', quote=lines[1])
        for decisions, expected in [
                ([dict(decision, action='enter')], 'enter'), ([], 'replace'),
                ([dict(decision, quote='虚构的依据')], 'replace'), ([decision, decision], 'replace'),
                ([dict(decision, anchor='c9p1')], 'replace'), ([dict(decision, action='reset')], 'replace')]:
            with self.subTest(decisions=decisions):
                self.responses['decisions'] = decisions
                self.assertEqual(self.run_book(lines, changes, [scene('c1p2'), scene('c1p4')]), ['巨龙', '成年'])
                self.assertEqual(self.result['form_events'][1]['action'], expected)
        self.responses['offline'] = True
        self.assertEqual(self.run_book(lines, changes, [scene('c1p4')]), ['成年'])
        self.assertEqual(self.result['form_events'][1]['action'], 'replace')

    def test_long_curse_is_checked_without_promoting_it_or_changing_nested_switches(self):
        book = novel(['阿青成年', '中咒化成白龙'], ['她变为金龙'], ['风雪'], ['远行'], ['古堡'],
                     ['诅咒解除', '阿青恢复成年时的身体'])
        self.responses.update(novel=dict(observations=[], scenes=[scene('c1p1'), scene('c2p1'), scene('c6p2')],
            form_events=[event('c1p1', 'set_base', '成年', quote='阿青成年'),
                         event('c1p2', 'enter', '白龙', quote='中咒化成白龙'),
                         event('c2p1', 'replace', '金龙', quote='她变为金龙'),
                         event('c6p1', 'exit', '金龙', quote='诅咒解除')]),
            decisions=[dict(id='E1', action='enter', anchor='c1p2', quote='中咒化成白龙')])
        payload, = planner.analysis_batches(book, self.settings)
        result = planner.extract(self, payload)
        _, scenes = planner.select(book, {'batch': result}, self.settings)
        identities.resolve(book, scenes, {'batch': result}, self)
        self.assertEqual(self.transitions[0]['E1']['reasons'], ['return_to_long_absent_base'])
        self.assertEqual(len(self.transitions[0]), 1)
        self.assertEqual(result['form_events'][2]['action'], 'replace')
        self.assertEqual([s['cast_versions']['阿青'] for s in scenes], ['成年', '金龙', '成年'])

    def test_shared_features_and_hidden_scales_leave_tracked_form_intact(self):
        lines = ['阿青白发', '背部长出了灰色鳞片', '白发女仆鞠躬', '她的背部被衣服挡住', '她走出了门']
        events = [event('c1p1', 'set_base', '普通'), event('c1p2', 'enter', '灰鳞')]
        shots = [dict(scene('c1p3'), cast_versions={'阿青': '普通'}), scene('c1p4'), scene('c1p5')]
        self.assertEqual(self.run_book(lines, events, shots), ['灰鳞'] * 3)
        occurrence = self.reviews[0]['occurrences']['F1']
        self.assertEqual(occurrence['form_state']['predicted_id'], 'V2')
        self.assertIn('Features shared by', self.review_prompts[0])
        self.assertIn('scales on the character', self.review_prompts[0])
        self.assertIn('outside the frame', self.review_prompts[0])
        self.assertEqual(self.scenes[-1]['cast_form_evidence']['阿青']['anchor'], 'c1p2')

    def test_ongoing_hair_change_starts_at_reviewed_scene_and_survives_until_new_base(self):
        lines = ['阿青是黑发中年人', '阿青已有半头白发', '他坐下', '他起身', '他走出宫殿',
                 '一半脸变为骷髅', '他走进密室']
        events = [event('c1p1', 'set_base', '中年'), event('c1p6', 'set_base', '半面骷髅')]
        obs = [dict(name='阿青', anchor='c1p2', appearance_version=dict(name='花白发', quote=lines[1]))]
        self.responses['forms'] = [dict(id='F1', form='V2', scope='ongoing', anchor='c1p2', quote=lines[1])]
        shots = [scene(f'c1p{i}') for i in (1, 3, 4, 5, 7)]
        self.assertEqual(self.run_book(lines, events, shots, obs),
                         ['中年', '花白发', '花白发', '花白发', '半面骷髅'])
        self.assertEqual(self.reviews[0]['occurrences']['F1']['form_state']['conflicting_observation']['form'], '花白发')
        for s in self.scenes[1:4]:
            proof = s['cast_form_evidence']['阿青']
            self.assertEqual((proof['anchor'], proof['effective_from'], proof['scope']), ('c1p2', 'c1p3', 'ongoing'))

    def test_scene_only_or_invalid_scope_cannot_reset_an_active_layer(self):
        lines = ['阿青成年', '阿青长出双翼', '镜中映出过去的她', '她飞走了']
        events = [event('c1p1', 'set_base', '成年'), event('c1p2', 'enter', '银翼')]
        for scope in ('scene', 'typo', None):
            with self.subTest(scope=scope):
                self.responses['forms'] = [dict(id='F1', form='V1', scope=scope, anchor='c1p3',
                                                quote=lines[2], restore_from='c1p3')]
                shots = [dict(scene('c1p3'), cast_versions={'阿青': '成年'}), scene('c1p4')]
                self.assertEqual(self.run_book(lines, events, shots), ['成年', '银翼'])
                self.assertEqual(self.scenes[0]['cast_form_evidence']['阿青']['scope'], 'scene')

    def test_scene_scope_cannot_reject_an_inferred_return_for_other_scenes(self):
        lines = ['阿青成年', '阿青化龙', '她回家了', '墙上浮现龙影', '她吃早餐']
        changes = [event('c1p1', 'set_base', '成年'), event('c1p2', 'enter', '龙'),
                   event('c1p3', 'reset', inferred=True)]
        self.responses['forms'] = [dict(id='F1', form='V2', anchor='c1p4', quote=lines[3], scope='scene')]
        self.assertEqual(self.run_book(lines, changes, [scene('c1p4'), scene('c1p5')]), ['龙', '成年'])

    def test_new_temporary_form_can_carry_then_exit_to_previous_body(self):
        lines = ['阿青已经成年', '她化作金龙', '腾空', '龙身消散', '她继续赶路']
        events = [event('c1p1', 'set_base', '成年'), event('c1p4', 'exit', '金龙')]
        self.responses['forms'] = [dict(id='F1', form='new', name='金龙', description='golden dragon',
                                        scope='ongoing', temporary=True, anchor='c1p2', quote=lines[1])]
        self.assertEqual(self.run_book(lines, events, [scene('c1p2'), scene('c1p3'), scene('c1p5')]),
                         ['金龙', '金龙', '成年'])
        self.assertIn('金龙', self.evidence['阿青']['observed_versions'])

    def test_flashbacks_and_future_evidence_do_not_propagate(self):
        lines = ['阿青是少年', '他已成年', '他回忆起旧事', '他推开房门', '回到现在', '他在书房看书']
        changes = [event('c1p1', 'set_base', '少年'), event('c1p2', 'set_base', '成年'),
                   event('c1p3', 'flashback', '少年'), event('c1p5', 'resume')]
        self.responses['forms'] = [dict(id='F1', form='V2', scope='ongoing', anchor='c1p3', quote=lines[2])]
        shots = [dict(scene('c1p3'), cast_versions={'阿青': '成年'}), scene('c1p4'), scene('c1p6')]
        self.assertEqual(self.run_book(lines, changes, shots), ['成年', '少年', '成年'])
        self.responses['forms'] = [dict(id='F1', form='V1', scope='ongoing', anchor='c1p4', quote=lines[3])]
        shots = [dict(scene('c1p3'), cast_versions={'阿青': '少年'}), scene('c1p4')]
        self.assertEqual(self.run_book(lines, changes[:2], shots), ['少年', '成年'])

    def test_new_ongoing_form_replaces_unresolved_slots_without_a_prior_timeline(self):
        lines = ['阿青变成白狐', '她踏上石桥']
        self.responses['forms'] = [dict(id='F1', form='new', name='白狐', description='white fox',
                                        scope='ongoing', anchor='c1p1', quote=lines[0])]
        self.assertEqual(self.run_book(lines, [], [scene('c1p1'), scene('c1p2')]), ['白狐', '白狐'])
        self.assertNotIn('cast_form_fallback', self.scenes[1])

    def test_ongoing_across_audit_batches_respects_an_independent_scene_choice(self):
        lines = ['阿青是少年', '阿青已经成年', '阿青出门', '旧日的影像', '穿过院门', '她走远了']
        book = novel(lines)
        shots = [dict(scene('c1p3'), cast_versions={'阿青': '成年'}),
                 dict(scene('c1p4'), cast_versions={'阿青': '成年'}), scene('c1p5'), scene('c1p6')]
        self.responses['novel'] = dict(scenes=shots, observations=[
            dict(name='阿青', anchor='c1p2', appearance_version=dict(name='成年', quote=lines[1]))],
            form_events=[event('c1p1', 'set_base', '少年', quote=lines[0])])
        payload, = planner.analysis_batches(book, self.settings)
        result = planner.extract(self, payload)
        _, scenes = planner.select(book, {'batch': result}, self.settings)

        class Model:
            def ask(self, system, payload, validate, **kwargs):
                a = payload['occurrences']['F1']['scene_anchor']
                if a == 'c1p3':
                    return validate({'forms': [dict(id='F1', form='V2', scope='ongoing', anchor='c1p2', quote=lines[1])]})
                return validate({'forms': [dict(id='F1', form='V1', scope='scene', anchor='c1p4', quote=lines[3])]})

        identities.resolve(book, scenes, {'batch': result}, Model(), batch_size=1, limit=lambda: 2)
        self.assertEqual([s['cast_versions']['阿青'] for s in scenes], ['成年', '少年', '成年', '成年'])

    def test_disabled_setting_does_not_send_or_bind_events(self):
        self.settings['allow_appearance_versions'] = False
        with patch.object(identities, 'review_scene_forms') as review:
            self.assertEqual(self.run_book(['阿青成年'], [event('c1p1', 'set_base', '成年')], [scene('c1p1')]), [None])
        review.assert_not_called()
        self.assertNotIn('form_events', self.result)
        self.assertNotIn('form_events', planner.extraction_instructions({'scene_request': {}}))
