import copy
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
import wardrobe


def completion(data, reason='stop'):
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return {'choices': [{'message': {'content': text}, 'finish_reason': reason}],
            'usage': {'prompt_tokens': 1000, 'completion_tokens': 200, 'prompt_tokens_details': {'cached_tokens': 800},
                      'cost': 0.03}}


def turns(scenes, people=None):
    """Produce the candidate/roster reply and final scene reply as separate messages."""
    plan = copy.deepcopy(people if people is not None else dict(observations=[], forms=[]))
    plan['scene_candidates'] = [dict(anchor=s['anchor'], moment=s.get('summary', '')) for s in scenes['scenes']]
    if 'skipped_scenes' in scenes:
        plan['skipped_scenes'] = scenes['skipped_scenes']
    return plan, {'scenes': scenes['scenes']}


def form(code, name, text, anchor, end='BATCH_END', **fields):
    span = {'from': anchor, 'through': end, 'quote': text}
    return dict(character_id='C1', id=code, name=name, quote=text, anchor=anchor,
                ranges=[span], **fields)


def profile(traits, eyes='brown eyes', **fields):
    return dict(traits=traits, colors=dict(hair_color='black hair', eye_color=eyes, skin_color='tan skin'),
                body_form='tall', form_kind='humanoid', inferred=False, inferred_colors=[], **fields)


class TwoTurnAnalysis(unittest.TestCase):
    """Replay the v8 interval wire format, including checkpoints and correction turns."""

    def setUp(self):
        self.enterContext(patch.object(planner, 'ANALYSIS_VERSION', 8))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.settings = dict(app.DEFAULTS, translate_features=False, mode='chapter', target=1, api_model='test', log_raw_scene_responses=False)
        self.api = providers.TextAPI(self.settings, '', scene_log_dir=self.folder)
        self.book = {'chapters': [{'title': '旅途', 'paragraphs': [
            {'id': f'c1p{i}', 'text': line} for i, line in enumerate(
                ['阿青来到海边', '她长出龙角', '左眼变蓝', '左眼恢复原色'], 1)]}]}
        self.batch, = planner.analysis_batches(self.book, self.settings)
        self.people = dict(observations=[dict(id='C1', name='阿青', anchor='c1p1', appearance='黑发')],
                           forms=[form('F1', '普通', '阿青', 'c1p1', 'c1p1'),
                                  form('F2', '半龙', '长出龙角', 'c1p2', 'c1p2', parent_id='F1'),
                                  form('F3', '异瞳', '左眼变蓝', 'c1p3', 'c1p3', parent_id='F2')])
        self.people['forms'][1]['ranges'].append({'from': 'c1p4', 'through': 'BATCH_END',
                                                  'quote': '左眼恢复原色'})
        self.scenes = {'scenes': [dict(anchor='c1p3', title='变化', summary='看海', cast=['C1'], time_block='t1',
                                       cast_versions={'C1': 'F3'}, cast_notes={'C1': {'cue': '看海'}})]}

        self.plan, self.scenes = turns(self.scenes, self.people)
        self.scenes['scenes'][0].pop('cast_versions')
        self.final = copy.deepcopy(self.scenes)
        self.final['scenes'][0]['cast_versions'] = {'C1': 'F3'}

    def run_requests(self, *replies):
        with patch('providers.request', side_effect=replies) as request:
            self.result = planner.extract(self.api, self.batch)
        return [call.args[1]['messages'] for call in request.call_args_list]

    def test_replay_validated_history_and_separate_retries(self):
        invalid = copy.deepcopy(self.final)
        invalid['scenes'][0]['cast_versions'] = {'C1': 'F99'}
        invalid_plan = copy.deepcopy(self.plan)
        del invalid_plan['observations'][0]['name']
        first, fix, second, retry = self.run_requests(*map(completion, (invalid_plan, self.plan, invalid, self.final)))
        self.assertEqual(first, fix[:2])
        self.assertEqual(first, second[:2])
        self.assertEqual(json.loads(second[2]['content']), self.plan)
        self.assertEqual(len(second), 4)
        self.assertEqual(retry[:4], second)
        self.assertIn('F99', retry[-1]['content'])
        self.assertEqual(sum(row['content'].count('阿青来到海边') for row in retry), 1)
        scene, = self.result['scenes']
        self.assertEqual(scene['cast_notes']['阿青']['cue'], '看海')
        self.assertEqual(scene['cast_versions'], {'阿青': '异瞳'})
        self.assertEqual(len(self.result['form_ranges']), 4)
        self.assertTrue(any(row['continues'] for row in self.result['form_ranges']))
        self.assertFalse((self.folder / providers.SCENE_RESPONSE_LOG).exists())
        usage = [json.loads(line) for line in (self.folder / providers.ANALYSIS_USAGE_LOG).read_text('utf8').splitlines()]
        self.assertEqual([row['phase'] for row in usage], ['candidates'] * 2 + ['scenes'] * 2)
        self.assertEqual(usage[-1]['cache_hit_ratio'], 0.8)
        self.assertEqual(usage[-1]['cost'], 0.03)
        self.assertNotIn('content', usage[0])

    def test_scene_turn_can_add_a_missing_character_and_remove_an_unused_one(self):
        plan = copy.deepcopy(self.plan)
        plan['observations'].append(dict(id='C2', name='旁人', anchor='c1p1'))
        plan['forms'].append(dict(form('F1', '普通', '阿青', 'c1p1'), character_id='C2'))
        scene = dict(self.final['scenes'][0], cast=['C1', 'C3'], cast_versions={'C1': 'F3', 'C3': 'F1'})
        added = dict(scenes=[scene], additional_observations=[dict(id='C3', name='小林', anchor='c1p3')],
                     additional_forms=[dict(form('F1', '普通', '左眼变蓝', 'c1p3'), character_id='C3')])
        first, second = self.run_requests(completion(plan), completion(added))
        self.assertIn('scene_candidates', first[0]['content'])
        self.assertIn('additional_observations', second[-1]['content'])
        self.assertIn('additional_forms', second[-1]['content'])
        self.assertNotIn('cast_map', str(second))
        self.assertEqual(json.loads(second[2]['content']), plan)
        self.assertEqual(self.result['scenes'][0]['cast'], ['阿青', '小林'])
        self.assertEqual(self.result['scenes'][0]['cast_versions'], {'阿青': '异瞳', '小林': '普通'})
        for field in ('observations', 'form_designs', 'form_ranges'):
            self.assertEqual({row['name'] for row in self.result[field]}, {'阿青', '小林'})

    def test_candidate_without_a_roster_can_still_gain_a_visible_person(self):
        plan = dict(scene_candidates=[{'anchor': 'c1p3'}], observations=[], forms=[])
        reply = dict(self.final, additional_observations=self.people['observations'], additional_forms=self.people['forms'])
        _, second = self.run_requests(completion(plan), completion(reply))
        self.assertEqual(json.loads(second[2]['content']), plan)
        self.assertEqual(self.result['scenes'][0]['cast'], ['阿青'])

    def test_second_turn_can_add_a_variant_without_overwriting_accepted_designs(self):
        plan = copy.deepcopy(self.plan)
        variant = plan['forms'].pop()
        wrong = dict(self.final, additional_forms=[dict(plan['forms'][0], appearance='different body')])
        correct = dict(self.final, additional_forms=[variant])
        _, second, retry = self.run_requests(*map(completion, (plan, wrong, correct)))
        self.assertEqual(retry[:4], second)
        self.assertIn('cannot overwrite', retry[-1]['content'])
        self.assertEqual(self.result['form_designs'][-1]['parent'], '半龙')
        self.assertEqual(self.result['scenes'][0]['cast_versions'], {'阿青': '异瞳'})

    def test_scene_turn_cannot_move_or_drop_an_anchor_or_change_skips(self):
        self.batch, = planner.analysis_batches(self.book, dict(self.settings, target=3))
        plan = dict(self.plan, scene_candidates=[dict(anchor='c1p3'), dict(anchor='c1p4')], skipped_scenes={'1': 1})
        empty = dict(anchor='c1p4', summary='海岸', cast=[])
        final = dict(scenes=[empty, *self.final['scenes']], skipped_scenes={'1': 0})
        for bad in (self.final, dict(scenes=[dict(empty, anchor='c1p1'), *self.final['scenes']])):
            _, second, retry = self.run_requests(*map(completion, (plan, bad, final)))
            self.assertEqual(retry[:4], second)
            self.assertIn('anchor', retry[-1]['content'])
            self.assertEqual([s['anchor'] for s in self.result['scenes']], ['c1p3', 'c1p4'])
            self.assertEqual(self.result['skipped_scenes'], {'1': 1})

    def test_shortfall_requests_only_missing_positions_and_additional_people(self):
        self.batch, = planner.analysis_batches(self.book, dict(self.settings, target=2))
        delta = dict(scene_candidates=[dict(anchor='c1p3', moment='ignored duplicate'), dict(anchor='c1p4')],
                     additional_observations=[dict(id='C2', name='小林', anchor='c1p4')],
                     additional_forms=[dict(form('F1', '普通', '原色', 'c1p4'), character_id='C2')])
        final = dict(scenes=[*self.final['scenes'], dict(anchor='c1p4', summary='到达', cast=['C2'])])
        _, fill, scenes = self.run_requests(*map(completion, (self.plan, delta, final)))
        self.assertIn('ONLY missing positions', fill[-1]['content'])
        combined = json.loads(scenes[2]['content'])
        self.assertEqual(combined['scene_candidates'], [*self.plan['scene_candidates'], dict(anchor='c1p4')])
        self.assertEqual([r['id'] for r in combined['observations']], ['C1', 'C2'])
        self.assertEqual(self.result['scenes'][1]['cast'], ['小林'])

    def test_one_clean_restart_for_whole_batch(self):
        requests = self.run_requests(completion(self.plan), completion('bad'), completion('bad'),
                                     completion(self.plan), completion(self.final))
        self.assertEqual(requests[0], requests[3])
        self.assertEqual(len(requests[4]), 4)
        with patch('providers.request', return_value=completion('broken')) as request:
            with self.assertRaisesRegex(providers.ProviderError, '重建会话'):
                planner.extract(self.api, self.batch)
        self.assertEqual(request.call_count, 4)

    def test_local_repair_and_truncation(self):
        valid = json.dumps(self.plan, ensure_ascii=False)
        wrapped = '```json\n' + valid[:-1] + ',}\n```'
        requests = self.run_requests(completion(wrapped), completion(self.final, 'length'), completion(self.final))
        self.assertEqual(len(requests), 3)
        self.assertIn('truncated', requests[-1][-1]['content'])
        self.assertEqual(providers._completion_json(completion(r'{"text":"x\",}","list":[1,],}')),
                         {'text': 'x",}', 'list': [1]})
        for bad in ('{"x": [1,,]}', '{"x": [,]}', '{"x": 1'):
            with self.assertRaises(ValueError):
                providers._completion_json(completion(bad))

    def test_whitespace_and_cross_turn_fields_are_cleaned_locally(self):
        def padded(value):
            if isinstance(value, str):
                return '\u3000 ' + value + '\n'
            if isinstance(value, list):
                return [padded(item) for item in value]
            if isinstance(value, dict):
                return {' ' + key + '\t': padded(item) for key, item in value.items()}
            return value

        selection = copy.deepcopy(self.plan)
        selection['scene_candidates'][0]['cast'] = ['C99']
        selection['scenes'] = 'ignore'
        stale = {'name': '旧形态', 'quote': '阿青'}
        selection['observations'][0].update(appearance_version=stale, appearance_versions=[stale])
        final = dict(copy.deepcopy(self.final), observations='ignore', skipped_scenes={'1': 1})
        final['scenes'][0]['summary'] = '海边  看海'
        wire = '\ufeff```JSON\n\ufeff' + json.dumps(padded(selection), ensure_ascii=False)[:-1] + ',}\n```'
        first, second = self.run_requests(completion(wire), completion(padded(final)))
        self.assertEqual(first, second[:2])
        self.assertEqual(json.loads(second[2]['content']), self.plan)
        scene, = self.result['scenes']
        self.assertEqual((scene['anchor'], scene['title'], scene['time_block']), ('c1p3', '变化', 't1'))
        self.assertEqual(scene['cast_versions'], {'阿青': '异瞳'})
        self.assertEqual(scene['summary'], '海边  看海')
        self.assertTrue(any(span['continues'] for span in self.result['form_ranges']))
        self.assertNotIn('旧形态', str(self.result))

    def test_trimming_key_collisions_requires_correction_instead_of_overwriting(self):
        bad = copy.deepcopy(self.final)
        bad['scenes'][0]['cast_versions'][' C1 '] = 'F1'
        _, _, retry = self.run_requests(*map(completion, (self.plan, bad, self.final)))
        self.assertIn('Duplicate JSON key', retry[-1]['content'])
        self.assertEqual(self.result['scenes'][0]['cast_versions'], {'阿青': '异瞳'})

    def test_extra_fields_do_not_substitute_for_required_arrays(self):
        for field in ('observations', 'scene_candidates'):
            with self.subTest(field=field):
                bad = {**self.plan, **self.scenes}
                del bad[field]
                _, fix, _, retry = self.run_requests(*map(completion, (bad, self.plan, self.people, self.final)))
                self.assertIn(field + ' must be an array', fix[-1]['content'])
                self.assertIn('scenes must be an array', retry[-1]['content'])

    def test_disabled_forms_ignore_unrequested_form_fields(self):
        self.batch, = planner.analysis_batches(self.book, dict(self.settings, allow_appearance_versions=False))
        messages = self.run_requests(completion(self.plan), completion(self.final))
        self.assertEqual(len(messages), 2)
        self.assertNotIn('cast_versions', self.result['scenes'][0])
        self.assertNotIn('form_ranges', self.result)

    def test_punctuation_retry_without_novel_and_unchanged_values(self):
        malformed = json.dumps(self.plan, ensure_ascii=False).replace(', "moment"', ' "moment"')
        first, correction, second = self.run_requests(completion(malformed), completion(self.plan),
                                                      completion(self.final))
        self.assertEqual(first, second[:2])
        self.assertNotIn('阿青来到海边', str(correction))
        self.assertEqual(json.loads(correction[1]['content'])['invalid_json'], malformed)
        changed = copy.deepcopy(self.plan)
        changed['scene_candidates'][0]['moment'] = '改动'
        messages = self.run_requests(*map(completion, (malformed, changed, self.plan, self.final)))
        self.assertEqual(messages[0], messages[2])
        self.assertEqual(json.loads(messages[-1][2]['content']), self.plan)
        self.assertIsNone(providers._repair_signature('{"observations":[{}'))

    def test_truncated_selection_output_reuses_original_input(self):
        first, second, scenes = self.run_requests(completion('{"partial":', 'length'), completion(self.plan),
                                                  completion(self.final))
        self.assertEqual(first[1], second[1])
        self.assertIn('truncated', second[0]['content'])
        self.assertEqual(scenes[:2], first)

    def test_resume_only_missing_scene_details(self):
        state = {'settings': self.settings}
        extra = dict(self.plan, scenes=[dict(anchor='bad')])
        extra['scene_candidates'] = [dict(self.plan['scene_candidates'][0], anchor=' c1p3 ', cast=['C99'])]
        with patch('providers.request', side_effect=[completion(extra), providers.ProviderError('offline')]):
            with self.assertRaisesRegex(providers.ProviderError, 'offline'):
                app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(app.read(self.folder, 'analysis-pending.json')['selection'], self.plan)
        self.assertFalse((self.folder / 'analysis-batches.json').exists())
        with patch('providers.request', return_value=completion(self.final)) as request:
            result = app.extract_book(self.folder, state, self.book, self.api, None)
            self.assertEqual(app.extract_book(self.folder, state, self.book, self.api, None), result)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(json.loads(request.call_args.args[1]['messages'][2]['content']), self.plan)
        self.assertFalse((self.folder / 'analysis-pending.json').exists())

    def test_legacy_pending_does_not_override_new_plan_and_completed_scopes_are_reused(self):
        old = dict(self.batch, analysis_version=6)
        pending = dict(key=app.analysis_checkpoint_key(old, None), selection=self.scenes)
        (self.folder / 'analysis-pending.json').write_text(json.dumps(pending), encoding='utf8')
        state = {'settings': self.settings}
        with patch('providers.request', side_effect=[completion(self.plan), completion(self.final)]) as req:
            result = app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(req.call_count, 2)
        self.assertEqual(json.loads(req.call_args.args[1]['messages'][2]['content']), self.plan)
        completed = {pending['key']: next(iter(result.values()))}
        (self.folder / 'analysis-batches.json').write_text(json.dumps(completed), encoding='utf8')
        with patch('providers.request', side_effect=AssertionError):
            self.assertEqual(app.extract_book(self.folder, state, self.book, self.api, None), completed)

    def test_boundary_and_repeated_ranges(self):
        self.book['chapters'].append(dict(title='继续', paragraphs=[dict(id='c2p1', text='阿青回来')]))
        self.settings['analysis_batch_scene_limit'] = 1
        continued = form('F6', '半龙', '阿青', 'c2p1')
        continued['ranges'][0]['from'] = 'BATCH_START'
        data = {'forms': [continued], 'observations': [dict(name='阿青', id='C1', anchor='c2p1')]}
        selection = {'scenes': [dict(self.scenes['scenes'][0], anchor='c2p1', cast_versions={'C1': 'F6'})]}
        with patch('providers.request', side_effect=list(map(completion, [self.plan, self.final, *turns(selection, data)]))) as req:
            results = app.extract_book(self.folder, {'settings': self.settings}, self.book, self.api, None)
        sent = json.loads(req.call_args_list[2].args[1]['messages'][1]['content'])
        prior, = sent['prior_characters']
        self.assertEqual(prior['prior_form']['name'], '半龙')
        self.assertNotIn('base_form', prior['prior_form'])
        self.assertEqual(prior['form_designs'][2]['parent_id'], 'F2')
        self.assertNotIn('form_events', list(results.values())[1])

    def test_inheritance_reaches_cards_and_survives_deletion(self):
        self.run_requests(completion(self.plan), completion(self.final))
        _, scenes = planner.select(self.book, {'x': self.result}, self.settings)
        with patch('identities.audit', return_value={}), patch('identities.review_scene_forms'):
            evidence = identities.resolve(self.book, scenes, {'x': self.result}, self.api)
        card_json = {'forms': {'F1': profile(['freckles']), 'F2': profile(['freckles', 'horns']),
                               'F3': profile([], 'different colored eyes')}}
        with patch('providers.request', return_value=completion({'cards': {'阿青': card_json}})):
            cards = planner.cards_for(self.api, evidence, self.settings)
        card = cards['阿青']
        group, = card['form_groups'].values()
        self.assertEqual(group['forms']['异瞳']['parent'], '半龙')
        self.assertNotIn('horns', planner.card_appearance(planner.card_for_version(card, '')))
        group['forms']['半龙']['traits'][0] = 'silver horns'
        card['form_groups'] = planner.checked_form_groups(card['form_groups'], card)
        app.finalize_scene_forms(scenes, cards)
        effective = planner.card_for_scene(scenes[0], '阿青', '阿青', cards)
        self.assertIn('silver horns', planner.card_appearance(effective))
        self.assertIn('different colored eyes', planner.card_appearance(effective))
        bad = copy.deepcopy(card['form_groups'])
        next(iter(bad.values()))['forms']['半龙']['parent'] = '异瞳'
        with self.assertRaisesRegex(ValueError, '循环'):
            planner.checked_form_groups(bad, card)
        app.change_appearance_version({'cards': cards, 'scenes': []}, '阿青', '半龙', {'delete': True})
        self.assertIn('silver horns', planner.card_appearance(planner.card_for_version(card, '异瞳')))
        planner.checked_form_groups(card['form_groups'], card)

    def test_prior_parent_without_new_sighting(self):
        self.book['chapters'].append(dict(title='再变', paragraphs=[dict(id='c2p1', text='阿青额头长出鳞片')]))
        self.settings['analysis_batch_scene_limit'] = 1
        child = form('F4', '额鳞', '长出鳞片', 'c2p1', parent_id='F2')
        data = {'forms': [child], 'observations': [dict(name='阿青', id='C1', anchor='c2p1')]}
        selection = {'scenes': [dict(self.scenes['scenes'][0], anchor='c2p1', cast_versions={'C1': 'F4'})]}
        invalid = dict(data, forms=[dict(child, parent_id='不存在')])
        responses = list(map(completion, [self.plan, self.final, turns(selection, invalid)[0], *turns(selection, data)]))
        with patch('providers.request', side_effect=responses) as req:
            results = app.extract_book(self.folder, {'settings': self.settings}, self.book, self.api, None)
        self.assertIn('不存在', req.call_args_list[3].args[1]['messages'][-1]['content'])
        design, = list(results.values())[1]['form_designs']
        self.assertEqual(design['parent'], '半龙')

    def test_first_single_form_defaults_are_per_owner_and_reach_card_evidence(self):
        description = '长发，琥珀色眼睛。' * 80 + '左手小指银戒'
        first = form('F1', None, '阿青', 'c1p1', appearance=description)
        extra = dict(form('F1', '精灵', '长出龙角', 'c1p2'), character_id='C2', group='  ')
        people = dict(observations=[*self.people['observations'], dict(id='C2', name='小林', anchor='c1p2')],
                      forms=[first, extra])
        scene = dict(self.scenes['scenes'][0], cast=['C1', 'C2'], cast_versions={'C1': 'F1', 'C2': 'F1'})
        _, second = self.run_requests(*map(completion, turns(dict(scenes=[scene]), people)))
        accepted = json.loads(second[2]['content'])['forms']
        self.assertEqual([(f['name'], f.get('parent_id')) for f in accepted],
                         [('普通形态', None), ('精灵', None)])
        self.assertEqual(self.result['scenes'][0]['cast_versions'], {'阿青': '普通形态', '小林': '精灵'})
        self.assertEqual(self.result['form_designs'][0]['appearance'], description)
        _, scenes = planner.select(self.book, {'x': self.result}, self.settings)
        with patch('identities.audit', return_value={}), patch('providers.request', side_effect=AssertionError):
            evidence = identities.resolve(self.book, scenes, {'x': self.result}, self.api)
        version = evidence['阿青']['observed_versions']['普通形态']
        self.assertEqual(version['evidence'][0]['description'], description)
        self.assertEqual(version['design']['appearance'], description)

    def test_later_child_can_inherit_provisional_design_and_card_keeps_tree_names(self):
        self.book['chapters'].append(dict(title='变化', paragraphs=[dict(id='c2p1', text='阿青额头长出鳞片')]))
        self.settings['analysis_batch_scene_limit'] = 1
        base = form('F1', '', '阿青', 'c1p1')
        child = form('F2', '额鳞', '长出鳞片', 'c2p1', parent_id='F1')
        replies = []
        for anchor, design in [('c1p1', base), ('c2p1', child)]:
            people = dict(observations=[dict(id='C1', name='阿青', anchor=anchor)], forms=[design])
            scene = dict(anchor=anchor, summary='海边', cast=['C1'], cast_versions={'C1': design['id']})
            replies.extend(turns(dict(scenes=[scene]), people))
        card = dict(forms={'F1': profile(['freckles']), 'F2': profile(['scales'])})
        replies.append({'cards': {'阿青': card}})
        state = {'settings': self.settings, 'cards': {}, 'scenes': []}
        with patch('providers.request', side_effect=list(map(completion, replies))) as req:
            app.analyze_book(self.folder, state, self.book, self.api, None)
        prior, = json.loads(req.call_args_list[2].args[1]['messages'][1]['content'])['prior_characters']
        self.assertEqual(prior['form_designs'][0]['label'], '普通形态')
        saved = state['cards']['阿青']
        group, = saved['form_groups'].values()
        self.assertEqual(group['name'], '普通形态')
        self.assertEqual(saved['default_appearance_name'], '普通形态')
        self.assertEqual(group['forms']['额鳞']['parent'], '')
        self.assertEqual(planner.confirmed_appearance_version(saved, '普通形态'), '')
        self.assertEqual(planner.confirmed_appearance_version(saved, '额鳞'), '额鳞')
        self.assertIn('freckles', planner.card_appearance(planner.card_for_version(saved, '额鳞')))

    def test_missing_labels_on_explicit_carry_use_existing_design(self):
        self.book['chapters'].append(dict(title='继续', paragraphs=[dict(id='c2p1', text='阿青回来')]))
        self.settings['analysis_batch_scene_limit'] = 1
        continued = form('F6', '', '阿青', 'c2p1')
        continued['ranges'][0]['from'] = 'BATCH_START'
        plan = dict(forms=[continued], observations=[dict(name='阿青', id='C1', anchor='c2p1')],
                    scene_candidates=[dict(anchor='c2p1')])
        final = dict(scenes=[dict(anchor='c2p1', summary='回来', cast=['C1'], cast_versions={'C1': 'F6'})])
        with patch('providers.request', side_effect=list(map(completion, (self.plan, self.final, plan, final)))):
            _, result = app.extract_book(self.folder, {'settings': self.settings}, self.book, self.api, None).values()
        design, = result['form_designs']
        self.assertEqual((design['label'], design['id']), ('半龙', 'F2'))
        self.assertTrue(result['form_ranges'][0]['continued_from_prior'])

    def test_identical_form_rows_consolidate_ranges_and_redirect_parent_and_donor(self):
        plan = copy.deepcopy(self.plan)
        base, dragon, child = plan['forms']
        second = dragon['ranges'].pop()
        duplicate = dict(dragon, id='F9', ranges=[dragon['ranges'][0], second])
        child['parent_id'] = 'F9'
        plan['observations'].append(dict(id='C2', name='小林', anchor='c1p3'))
        borrowed = dict(form('F9', '借身', '左眼变蓝', 'c1p3'), character_id='C2',
                        body_reference=dict(character_id='C1', form_id='F9'))
        plan['forms'].extend([borrowed, duplicate, copy.deepcopy(duplicate)])
        scene = dict(self.final['scenes'][0], cast=['C1', 'C2'], cast_versions={'C1': 'F3', 'C2': 'F9'})
        _, messages = self.run_requests(completion(plan), completion(dict(scenes=[scene])))
        saved = json.loads(messages[2]['content'])
        self.assertEqual(len(saved['forms']), 4)
        self.assertEqual(saved['forms'][1]['ranges'], self.plan['forms'][1]['ranges'])
        self.assertEqual(saved['forms'][2]['parent_id'], 'F2')
        self.assertEqual(saved['forms'][3]['body_reference']['form_id'], 'F2')
        self.assertEqual(self.result['form_designs'][2]['parent'], '半龙')
        self.assertEqual(self.result['form_designs'][3]['body_reference']['form'], '半龙')
        self.assertEqual(self.result['scenes'][0]['cast_versions']['小林'], '借身')
        self.assertEqual(len(self.result['form_ranges']), 5)
        # A checkpoint uses exactly the same IDs and intervals after revalidation.
        result = self.result
        self.run_requests(completion(saved), completion(dict(scenes=[scene])))
        self.assertEqual(self.result, result)

    def test_scene_addition_merges_identical_form_but_cannot_duplicate_a_body(self):
        duplicate = dict(self.plan['forms'][2], id='F4')
        scene = dict(self.final['scenes'][0], cast_versions={'C1': 'F4'})
        accepted = dict(scenes=[scene], additional_forms=[duplicate])
        bodies = [dict(id=fid, anchor='c1p3', quote='左眼变蓝') for fid in ('F3', 'F4')]
        bad = dict(accepted, scenes=[dict(scene, simultaneous_forms={'C1': bodies})])
        _, _, retry = self.run_requests(*map(completion, (self.plan, bad, accepted)))
        self.assertIn('invalid simultaneous forms', retry[-1]['content'])
        self.assertEqual(len(self.result['form_designs']), 3)
        self.assertEqual(self.result['scenes'][0]['cast_versions'], {'阿青': '异瞳'})

    def test_defaults_and_merges_do_not_hide_ambiguous_forms_or_overlaps(self):
        first, second, _ = self.plan['forms']
        for invalid, error in [
                ([dict(first, id=[])], 'form id'),
                ([dict(first, name=None), second], 'nonempty'),
                ([first, dict(second, parent_id='unknown')], 'unknown'),
                ([first, dict(second, id='F1', parent_id=None), dict(self.plan['forms'][2], parent_id='F1')], 'Ambiguous reference'),
                ([dict(first, id=None), dict(second, id=None, parent_id=None), self.plan['forms'][2]], 'Ambiguous reference'),
                ([first, dict(first, id='F4', appearance='不同外貌')], '同级形态重名'),
                ([first, dict(first, id='F4', quote='阿青来到海边')], '同级形态重名'),
                ([first, dict(first, id='F4', ranges=[{'from': 'c1p1', 'through': 'c1p2'}])], 'overlap')]:
            with self.subTest(error=error):
                bad = dict(self.plan, forms=invalid)
                _, fix, _ = self.run_requests(*map(completion, (bad, self.plan, self.final)))
                self.assertIn(error, fix[-1]['content'])

    def test_no_form_creates_ordinary_design_and_preserves_genuine_evidence(self):
        final = dict(scenes=[dict(self.final['scenes'][0], cast_versions={'C1': 'F1'})])
        for missing in ({}, {'forms': []}, {'forms': None}):
            plan = {**self.plan}
            plan.pop('forms')
            _, second = self.run_requests(completion({**plan, **missing}), completion(final))
            created, = json.loads(second[2]['content'])['forms']
            self.assertEqual((created['name'], created.get('parent_id'), created['id']), ('普通形态', None, 'F1'))
            self.assertIn(created['quote'], self.book['chapters'][0]['paragraphs'][0]['text'])
            self.assertEqual(self.result['scenes'][0]['cast_versions'], {'阿青': '普通形态'})
            self.assertTrue(self.result['form_designs'][0]['provisional'])
            self.assertEqual(self.result['observations'][0]['appearance'], '黑发')
        plan = dict(scene_candidates=self.plan['scene_candidates'], observations=[])
        extra = dict(final, additional_observations=self.plan['observations'])
        self.run_requests(completion(plan), completion(extra))
        self.assertEqual(self.result['form_designs'][0]['label'], '普通形态')

    def test_ids_filled_without_stealing_explicit_ids_and_repeated_ids_split(self):
        for fid in (None, '', 'F1'):
            plan = copy.deepcopy(self.plan)
            plan['forms'][0]['id'] = fid
            plan['forms'][1]['id'] = 'F1'
            plan['forms'][1].pop('parent_id')
            plan['forms'][2].pop('parent_id')
            plan['forms'][2]['id'] = 'F2'
            final = dict(scenes=[dict(self.final['scenes'][0], cast_versions={'C1': 'F2'})])
            _, second = self.run_requests(completion(plan), completion(final))
            forms = json.loads(second[2]['content'])['forms']
            self.assertEqual({d['id'] for d in forms}, {'F1', 'F2', 'F3'})
            self.assertEqual(forms[2]['id'], 'F2')
            if not fid:
                self.assertEqual(forms[1]['id'], 'F1')
            self.assertEqual(self.result['scenes'][0]['cast_versions'], {'阿青': '异瞳'})

    def test_second_turn_duplicate_form_id_uses_unique_active_interval(self):
        plan = copy.deepcopy(self.plan)
        variant = plan['forms'].pop()
        scene = dict(self.final['scenes'][0], cast_versions={'C1': 'F1'})
        reply = dict(scenes=[scene], additional_forms=[dict(variant, id='F1')])
        self.run_requests(completion(plan), completion(reply))
        self.assertEqual(self.result['scenes'][0]['cast_versions'], {'阿青': '异瞳'})
        self.assertEqual(self.result['form_designs'][-1]['parent'], '半龙')

    def test_conflicting_id_resolved_by_unique_body_evidence_only(self):
        plan = copy.deepcopy(self.plan)
        plan['forms'][1].pop('parent_id')
        plan['forms'][1]['id'] = 'F1'
        plan['forms'][2]['parent_id'] = 'F1'
        plan['observations'].append(dict(id='C2', name='小林', anchor='c1p3'))
        donor = dict(character_id='C1', form_id='F1')
        plan['forms'].append(dict(form('F1', '借身', '左眼变蓝', 'c1p3'),
                                  character_id='C2', body_reference=donor))
        bad = copy.deepcopy(plan)
        donor['form_name'] = '半龙'
        plan['forms'][2].pop('parent_id')
        scene = dict(self.final['scenes'][0], cast=['C1', 'C2'], cast_versions={'C1': 'F3', 'C2': 'F1'})
        _, fix, second = self.run_requests(*map(completion, (bad, plan, dict(scenes=[scene]))))
        self.assertIn('Ambiguous reference', fix[-1]['content'])
        forms = json.loads(second[2]['content'])['forms']
        self.assertNotEqual(forms[0]['id'], forms[1]['id'])
        self.assertNotIn('parent_id', forms[2])
        self.assertEqual(forms[3]['body_reference']['form_id'], forms[1]['id'])
        self.assertEqual(self.result['form_designs'][3]['body_reference']['form'], '半龙')

    def test_prior_roster_is_independent_of_text_budget(self):
        profiles = {str(i): dict(name=f'角色{i}', identity_kind='named', aliases=[], anchors={}, last_chapter=1)
                    for i in range(90)}
        ordered = identities.relevant_profiles(profiles, self.batch)
        self.assertEqual(len(ordered), 90)
        request = planner.with_character_profiles(self.batch, ordered, self.settings)
        self.assertEqual(len(request['prior_characters']), 90)
        small = planner.with_character_profiles(self.batch, ordered, dict(self.settings, context_window=1))
        self.assertEqual(small, request)

    def test_provisional_rename_new_form_and_ranges_only_survive_replay(self):
        self.book['chapters'].extend([dict(title='再变', paragraphs=[dict(id='c2p1', text='阿青额头长出鳞片')]),
                                      dict(title='继续', paragraphs=[dict(id='c3p1', text='阿青继续前行')])])
        self.settings['analysis_batch_scene_limit'] = 1
        state = {'settings': self.settings}
        first = dict(scene_candidates=[dict(anchor='c1p1')], observations=self.plan['observations'])
        def scene(anchor, owner, fid):
            return dict(scenes=[dict(anchor=anchor, summary='海边', cast=[owner], cast_versions={owner: fid})])
        calls = []
        def respond(url, body, *args, **kwargs):
            calls.append(body['messages'])
            step = len(calls)
            if step == 1:
                return completion(first)
            if step == 2:
                return completion(scene('c1p1', 'C1', 'F1'))
            prior, = json.loads(body['messages'][1]['content'])['prior_characters']
            owner = prior['id']
            base = prior['form_designs'][0]
            if step == 3:
                self.assertNotIn('rename_groups', body['messages'][0]['content'])
                self.assertTrue(base['provisional'])
                addition = dict(name='额鳞', parent_id=base['id'],
                                anchor='c2p1', quote='额头长出鳞片', ranges=[{'from':'c2p1','through':'BATCH_END'}])
                update = dict(character_id=owner,
                              rename_forms=[dict(id=base['id'], name='本体')], new_forms=[addition])
                return completion(dict(scene_candidates=[dict(anchor='c2p1')], updates=[update]))
            if step == 4:
                return completion(scene('c2p1', owner, 'F2'))
            base, child = prior['form_designs']
            self.assertEqual(base['label'], '本体')
            self.assertFalse(base['provisional'])
            self.assertEqual(child['parent_id'], base['id'])
            if step == 5:
                span = {'character_id':owner, 'form_id':child['id'], 'from':'BATCH_START', 'through':'BATCH_END'}
                return completion(dict(scene_candidates=[dict(anchor='c3p1')], ranges=[span]))
            return completion(scene('c3p1', owner, child['id']))
        with patch('providers.request', side_effect=respond):
            results = app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(len(calls), 6)
        first, second, last = results.values()
        self.assertEqual(first['form_designs'][0]['label'], '本体')
        self.assertNotIn('group', first['form_designs'][0])
        self.assertEqual(first['scenes'][0]['cast_versions'], {'阿青':'普通形态'})
        self.assertEqual(second['form_designs'][0]['parent'], '普通形态')
        self.assertTrue(last['form_ranges'][0]['continued_from_prior'])
        self.assertEqual(last['scenes'][0]['cast_versions'], {'阿青':'额鳞'})
        with patch('providers.request', side_effect=AssertionError):
            replay = app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(results, replay)
        _, selected = planner.select(self.book, replay, self.settings)
        with patch('providers.request', side_effect=AssertionError):
            evidence = identities.resolve(self.book, selected, replay, self.api)
        versions = evidence['阿青']['observed_versions']
        self.assertEqual(versions['普通形态']['design']['label'], '本体')
        self.assertEqual(versions['额鳞']['design']['parent_id'], 'F1')
        card_json = dict(forms={'F1': profile(['freckles']), 'F2': profile(['scales'])})
        with patch('providers.request', return_value=completion(dict(cards={'阿青':card_json}))):
            saved = planner.cards_for(self.api, evidence, self.settings)['阿青']
        self.assertEqual(saved['default_appearance_name'], '本体')
        group, = saved['form_groups'].values()
        self.assertEqual(group['name'], '本体')
        self.assertEqual(group['forms']['额鳞']['parent'], '')
        self.assertEqual(planner.confirmed_appearance_version(saved, '普通形态'), '')

    def test_rename_is_transactional_and_survives_interrupted_turn(self):
        self.book['chapters'].append(dict(title='再会', paragraphs=[dict(id='c2p1', text='阿青又来了')]))
        self.settings['analysis_batch_scene_limit'] = 1
        state = {'settings':self.settings}
        first = dict(self.plan, forms=[])
        final = dict(scenes=[dict(self.final['scenes'][0], cast_versions={'C1':'F1'})])
        with patch('providers.request', side_effect=[completion(first), completion(final), providers.ProviderError('stop')]):
            with self.assertRaisesRegex(providers.ProviderError, 'stop'):
                app.extract_book(self.folder, state, self.book, self.api, None)
        cache = app.read(self.folder, 'analysis-batches.json')
        original, = cache.values()
        # Simulate a saved project from before stable IDs were emitted.
        design, = original['form_designs']
        design.update(group='默认形态组')
        for field in ('id', 'provisional'):
            design.pop(field)
        (self.folder / 'analysis-batches.json').write_text(json.dumps(cache), encoding='utf-8')
        def rename(url, body, *args, **kwargs):
            if len(body['messages']) > 2:
                raise providers.ProviderError('offline')
            person, = json.loads(body['messages'][1]['content'])['prior_characters']
            base, = person['form_designs']
            return completion(dict(scene_candidates=[dict(anchor='c2p1')],
                                   ranges=[{'character_id':person['id'],'form_id':base['id'],
                                            'from':'c2p1','through':'c2p1'}],
                                   updates=[dict(character_id=person['id'], rename_forms=[
                                       dict(id=base['id'], name='青年')])]))
        with patch('providers.request', side_effect=rename):
            with self.assertRaisesRegex(providers.ProviderError, 'offline'):
                app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(app.read(self.folder, 'analysis-batches.json'), cache)
        pending = app.read(self.folder, 'analysis-pending.json')['selection']
        owner = pending['observations'][0]['id']
        scene = dict(anchor='c2p1', summary='再会', cast=[owner])
        with patch('providers.request', side_effect=[completion(dict(scenes=[scene]))]) as req:
            result = app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(req.call_count, 1)
        self.assertEqual([row['form_designs'][0]['label'] for row in result.values()], ['青年'] * 2)

    def test_simultaneous_citations_relocate_only_unique_nearby_quotes(self):
        bodies = [dict(id='F2', anchor='c1p3', quote='长出龙角'), dict(id='F3', anchor='c1p3', quote='左眼变蓝')]
        reply = dict(scenes=[dict(self.final['scenes'][0], simultaneous_forms={'C1': bodies})])
        self.assertEqual(len(self.run_requests(completion(self.plan), completion(reply))), 2)
        actual = self.result['scenes'][0]['simultaneous_forms']['阿青']
        self.assertEqual([item['anchor'] for item in actual], ['c1p2', 'c1p3'])
        bodies[0].update(anchor='c1p2', quote='左眼')
        _, _, retry = self.run_requests(*map(completion, (self.plan, reply, self.final)))
        self.assertIn('invalid simultaneous forms', retry[-1]['content'])

    def test_character_reveal_updates_history_and_preserves_persistent_id_on_resume(self):
        self.settings['analysis_batch_scene_limit'] = 1
        self.book['chapters'].extend([
            dict(title='揭晓', paragraphs=[dict(id='c2p1', text='老人回头。'), dict(id='c2p2', text='阿青的真名是梅林。')]),
            dict(title='再会', paragraphs=[dict(id='c3p1', text='大家又叫梅林阿青。')])])
        owner = novel_analysis.stable_id('P', '阿青')
        def pair(anchor, aliases):
            scene = dict(anchor=anchor, summary='再会', cast=[owner], cast_versions={owner:'F2'})
            obs = dict(id=owner, name='梅林', anchor=anchor, aliases=aliases)
            return turns(dict(scenes=[scene]), dict(observations=[obs], forms=[]))
        self.plan['observations'][0]['clothes'] = [dict(group='top', prompt='white shirt', form_id='F1')]
        replies = [self.plan, self.final, *pair('c2p2', [])]
        state = {'settings': self.settings}
        with patch('providers.request', side_effect=[*map(completion, replies), providers.ProviderError('offline')]):
            with self.assertRaisesRegex(providers.ProviderError, 'offline'):
                app.extract_book(self.folder, state, self.book, self.api, None)
        later, scene = pair('c3p1', ['梅林'])
        later['observations'][0]['name'] = '阿青'
        with patch('providers.request', side_effect=list(map(completion, (later, scene)))) as req:
            results = app.extract_book(self.folder, state, self.book, self.api, None)
            replay = app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(results, replay)
        prior, = json.loads(req.call_args_list[0].args[1]['messages'][1]['content'])['prior_characters']
        self.assertEqual((prior['id'], prior['name']), (owner, '梅林'))
        self.assertIn('阿青', prior['aliases'])
        first, middle, last = results.values()
        self.assertEqual(first['scenes'][0]['cast_versions'], {'梅林':'异瞳'})
        self.assertIn('梅林', first['scenes'][0]['cast_notes'])
        self.assertTrue(first['observations'][0]['clothes'])
        for batch in results.values():
            self.assertEqual(batch['scenes'][0]['cast'], ['梅林'])
            for field in ('observations', 'form_ranges', 'form_designs'):
                self.assertTrue(all(r['name'] == '梅林' for r in batch[field]))
        _, scenes = planner.select(self.book, results, self.settings)
        with patch('identities.audit', return_value={}):
            resolved = identities.resolve(self.book, scenes, results, self.api)
        self.assertEqual(list(resolved), ['梅林'])
        self.assertIn('阿青', resolved['梅林']['aliases'])
        self.assertTrue(resolved['梅林']['original_clothes'])

    def test_prior_id_reveal_with_mixed_observations_keeps_namesakes_separate(self):
        design = dict(id='F1', form='human', label='human', parent_id=None)
        self.batch['prior_characters'] = [
            dict(id=key, name=name, identity_kind='named', form_designs=[design])
            for key, name in [('P1', 'King'), ('P2', 'Merlin')]]
        plan = dict(self.plan, forms=[], observations=[
            dict(id='P1', name='King', anchor='c1p1'),
            dict(id='P1', name='Merlin', anchor='c1p2'),
            dict(id='P2', name='Merlin', anchor='c1p3')])
        final = dict(scenes=[dict(anchor='c1p3', summary='Together', cast=['P1', 'P2'])])
        self.assertEqual(len(self.run_requests(completion(plan), completion(final))), 2)
        first, second = self.result['scenes'][0]['cast']
        self.assertEqual(second, 'Merlin')
        self.assertNotEqual(first, second)
        self.assertEqual(self.result['character_renames']['P1'], dict(old='King', new=first))

    def test_incremental_rename_and_old_style_forms_keep_one_identity(self):
        design = dict(id='V1', form='普通形态', label='普通形态', group='默认形态组', group_id='G1',
                      group_provisional=True, provisional=True)
        self.batch['prior_characters'] = [dict(id='P1', name='阿青', identity_kind='named', form_designs=[design])]
        old = dict(form('V1', '普通形态', '阿青', 'c1p1'), character_id='P1')
        update = dict(character_id='P1', rename_forms=[dict(id='V1', name='人身')])
        plan = dict(self.plan, forms=[old], observations=[], updates=[update])
        final = dict(scenes=[dict(self.final['scenes'][0], cast=['P1'], cast_versions={'P1':'V1'})])
        _, second = self.run_requests(completion(plan), completion(final))
        self.assertEqual(self.result['form_designs'][0]['label'], '人身')
        self.assertNotIn('group', self.result['form_designs'][0])
        self.assertEqual(self.result['scenes'][0]['cast_versions'], {'阿青':'普通形态'})
        self.assertEqual(self.result['form_designs'][0]['id'], 'V1')
        self.assertEqual(design['label'], '普通形态')

    def test_rename_rejects_collisions_and_unproven_targets(self):
        designs = [dict(id='V1', form='普通形态', label='普通形态', group='默认形态组', group_id='G1',
                        group_provisional=True, provisional=True),
                   dict(id='V2', form='龙', label='龙', group='龙族', group_id='G2')]
        self.batch['prior_characters'] = [dict(id='P1', name='阿青', identity_kind='named', form_designs=designs)]
        plan = dict(scene_candidates=self.plan['scene_candidates'],
                    ranges=[{'character_id':'P1', 'form_id':'V1', 'from':'c1p1', 'through':'c1p4'}])
        final = dict(scenes=[dict(anchor='c1p3', cast=['P1'], summary='海边')])
        for target, label in [('V1', '龙'), ('V2', '新形态'), ('INVALID', '新形态')]:
            bad = dict(plan, updates=[dict(character_id='P1', rename_forms=[dict(id=target,name=label)])])
            _, fix, _ = self.run_requests(*map(completion, (bad, plan, final)))
            self.assertIn('Fix these errors', fix[-1]['content'])
            self.assertEqual(self.result['form_designs'][0]['label'], '普通形态')
            self.assertEqual(designs[0]['group'], '默认形态组')

    def test_correct_overlapping_intervals_before_filling_scenes(self):
        overlap = copy.deepcopy(self.plan)
        overlap['forms'][0]['ranges'][0]['through'] = 'c1p2'
        first, second = self.run_requests(*map(completion, (overlap, self.final)))
        self.assertEqual(second[:2], first)
        self.assertEqual(json.loads(second[2]['content'])['forms'], self.plan['forms'])
        self.assertEqual(self.result['form_ranges'][0]['through'], 'c1p1')

    def test_uncertain_overlap_requires_correction(self):
        for end, quote in [('c1p3', '长出龙角'), ('c1p2', '没有证据')]:
            overlap = copy.deepcopy(self.plan)
            overlap['forms'][0]['ranges'][0]['through'] = end
            overlap['forms'][1]['ranges'][0]['quote'] = quote
            _, fix, _ = self.run_requests(*map(completion, (overlap, self.plan, self.final)))
            self.assertIn('overlap', fix[-1]['content'])

    def test_distant_introduction_is_separate_from_visual_observation(self):
        self.book['chapters'][0]['paragraphs'].append(dict(id='c1p5', text='我叫阿青•梅林。'))
        self.batch, = planner.analysis_batches(self.book, self.settings)
        self.plan['observations'][0]['identity_quote'] = '我叫阿青·梅林。'
        first, second = self.run_requests(*map(completion, (self.plan, self.final)))
        visual, identity = json.loads(second[2]['content'])['observations']
        self.assertEqual((visual['anchor'], visual['appearance']), ('c1p1', '黑发'))
        self.assertNotIn('identity_quote', visual)
        self.assertEqual(identity['id'], visual['id'])
        self.assertEqual((identity['anchor'], identity['identity_quote']), ('c1p5', '我叫阿青•梅林。'))
        self.assertIn('separate observations', first[0]['content'])

    def test_selection_keeps_all_distinct_ids_and_only_their_metadata(self):
        self.batch, = planner.analysis_batches(self.book, dict(self.settings, allow_appearance_versions=False))
        self.batch['chapters'][0]['excluded_scene_anchors'] = ['c1p1']
        ids = [f'C{i}' for i in range(6)]
        scene = dict(anchor='c1p2', summary='六人相遇', cast=[ids[0], *ids],
                     cast_labels={'C0': '阿青', 'X': '路人'}, cast_notes={'C1': {'cue': '看海'}, 'X': {}},
                     cast_counts={'C2': 2, 'X': 4}, cast_versions={'C1': 'F1'}, kind='other')
        people = dict(observations=[dict(id=key, name=f'旅人{i}', anchor='c1p2') for i, key in enumerate(ids)])
        plan = dict(people, scene_candidates=[dict(anchor=k) for k in ('c1p1', 'c1p2', 'c1p2')])
        first, second = self.run_requests(completion(plan), completion(dict(scenes=[scene])))
        self.assertNotIn('four distinct', second[-1]['content'])
        self.assertNotIn('"kind"', second[-1]['content'])
        self.assertEqual(json.loads(second[2]['content'])['scene_candidates'], [dict(anchor='c1p2')])
        saved, = self.result['scenes']
        self.assertEqual(saved['cast_counts'], {'旅人2': 2})
        self.assertEqual(saved['cast_notes'], {'旅人1': {'cue': '看海'}})
        self.assertNotIn('cast_versions', saved)
        self.assertNotIn('kind', saved)
        self.assertIn('c1p2', saved['title'])
        self.assertIsNone(saved['time_block'])
        self.assertEqual(saved['cast'], [f'旅人{i}' for i in range(6)])

    def test_bad_anchor_and_empty_summary_still_require_correction(self):
        bad = dict(self.plan, scene_candidates=[dict(anchor='c1p99')])
        _, fix, _, retry = self.run_requests(*map(completion, (bad, self.plan, dict(scenes=[dict(
            self.scenes['scenes'][0], summary='  ')]), self.final)))
        self.assertIn('supplied paragraph ID', fix[-1]['content'])
        self.assertIn('nonempty summary', retry[-1]['content'])

    def test_block_aliases_preserve_continuity_without_collisions(self):
        self.batch, = planner.analysis_batches(self.book, dict(self.settings, target=4))
        def select(blocks):
            reply = dict(scenes=[dict(anchor=f'c1p{i}', summary='海边', cast=[], time_block=block)
                                 for i, block in enumerate(blocks, 1)])
            self.assertEqual(len(self.run_requests(*map(completion, turns(reply)))), 2)
            return [s['time_block'] for s in self.result['scenes']]
        self.assertEqual(select(['未知', ' null ', '', 'UNKNOWN']), [None] * 4)
        long_id = '在海边' * 30
        a, b, c, d = select([long_id, 'auto1', long_id, long_id + '2'])
        self.assertEqual(a, c)
        self.assertEqual(b, 'auto1')
        self.assertEqual(len({a, b, d}), 3)
        self.assertLessEqual(max(map(len, (a, d))), 64)

    def test_shortfall_after_filtering_is_saved_for_review_and_manual_supplement(self):
        self.settings.update(target=4)
        scene = dict(anchor='c1p1', summary='海边', cast=[])
        partial = dict(scenes=[scene, scene], skipped_scenes={'1': 99, '2': 1})
        revised = dict(scenes=[scene, dict(scene, anchor='c1p2')], skipped_scenes={'1': 1})
        state = dict(id='test', status='review_cards', stage='cards', message='', operation='review_cards',
                     chapter_count=1, cards={}, settings=self.settings, exports=[])
        (self.folder / 'book.json').write_text(json.dumps(self.book), encoding='utf8')
        delta = dict(scene_candidates=[dict(anchor='c1p2')], skipped_scenes={'1': 1})
        with patch('providers.request', side_effect=list(map(completion, [turns(partial)[0], delta, revised]))) as request:
            app.analyze_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(request.call_count, 3)
        self.assertIn('got 1 scenes and 0 skips', request.call_args_list[1].args[1]['messages'][-1]['content'])
        review = app.details(self.folder, state)
        row, = review['scene_exceptions']
        self.assertEqual((row['skipped'], row['missing']), (1, 1))
        self.assertEqual(app.supplement_requests(state, self.book), {0: {'target': 1, 'anchors': {'c1p1', 'c1p2'}}})
        with patch('providers.request', side_effect=AssertionError):
            cached = app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(len(next(iter(cached.values()))['scenes']), 2)

    def test_shortfall_can_survive_invalid_skip_and_empty_or_invalid_correction(self):
        self.batch, = planner.analysis_batches(self.book, dict(self.settings, target=2))
        for skip, correction in [(True, {'scenes': []}), (-1, 'invalid'), (2, {'scenes': [{'anchor': 'c9p9'}]})]:
            first = dict(self.plan, skipped_scenes={'1': skip})
            messages = self.run_requests(completion(first), completion(correction), completion(self.final))
            self.assertEqual(len(messages), 3)
            self.assertEqual(json.loads(messages[-1][2]['content']), self.plan)
            self.assertEqual(self.result['skipped_scenes'], {'1': 0})
            self.assertEqual(self.result['scenes'][0]['cast'], ['阿青'])

    def test_interrupted_shortfall_retry_resumes_with_saved_selection(self):
        self.settings.update(target=2)
        state = {'settings': self.settings}
        with patch('providers.request', side_effect=[completion(self.plan), providers.ProviderError('offline')]):
            with self.assertRaisesRegex(providers.ProviderError, 'offline'):
                app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(app.read(self.folder, 'analysis-pending.json')['selection'], self.plan)
        with patch('providers.request', return_value=completion(self.final)) as req:
            results = app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(req.call_count, 1)
        self.assertEqual(json.loads(req.call_args.args[1]['messages'][2]['content']), self.plan)
        self.assertEqual(planner.group_shortfalls(self.book, results, self.settings)[0]['target'], 1)

    def test_overflow_and_valid_skips_are_reconciled_by_group_before_scene_turn(self):
        self.book['chapters'].append(dict(title='继续', paragraphs=[dict(id='c2p1', text='天亮了')]))
        self.batch, = planner.analysis_batches(self.book, self.settings)
        selection = dict(scenes=[dict(anchor=f'c1p{i}', summary='海', cast=['C1'] if i == 3 else ['unused'])
                                 for i in (4, 1, 3)], skipped_scenes={'2': 1, '99': 2})
        first, second = self.run_requests(completion(turns(selection, self.people)[0]), completion(self.final))
        selected = json.loads(second[2]['content'])
        self.assertEqual([s['anchor'] for s in selected['scene_candidates']], ['c1p3'])
        self.assertEqual(selected['skipped_scenes'], {'2': 1})
        self.assertEqual(self.result['skipped_scenes'], {'1': 0, '2': 1})

    def test_strict_mode_keeps_empty_selection_as_missing_after_one_retry(self):
        self.batch, = planner.analysis_batches(self.book, dict(self.settings, allow_empty_scenes=False))
        empty = completion(dict(scene_candidates=[], observations=[], forms=[], skipped_scenes={'1': 1}))
        self.assertEqual(len(self.run_requests(empty, empty)), 2)
        self.assertEqual(self.result['skipped_scenes'], {'1': 0})
        self.assertEqual(self.result['scenes'], [])

    def test_cross_chapter_context_must_be_cited_and_reaches_prompt_writer(self):
        self.book['chapters'].append(dict(title='次日', paragraphs=[dict(id='c2p1', text='一片寂静')]))
        self.settings.update(mode='book')
        self.batch, = planner.analysis_batches(self.book, self.settings)
        location = dict(text='海岸', quote='来到海边', anchor='c1p1')
        context = dict(location=location, time=dict(location, quote='夜里'),
                       lighting=dict(location, anchor='c9p1'))
        reply = dict(scenes=[dict(anchor='c2p1', summary='海边', cast=[], visual_context=context)])
        self.run_requests(*map(completion, turns(reply)))
        _, scenes = planner.select(self.book, {'a': self.result}, self.settings)
        class Writer:
            def ask_scene_prompts(self, system, payload, validate):
                self.frame = payload['scenes']['c2p1']
                return {'c2p1': validate('c2p1', dict(positive='coast', negative='fog', people={}))}
        writer = Writer()
        planner.choose_prompts(writer, scenes, self.book, {}, self.settings)
        self.assertEqual(writer.frame['visual_context'], dict(location=location, time=None, lighting=None))
        self.assertIn('来到海边', writer.frame['passages']['c1p1'])

    def test_active_request_chain_uses_only_tree_protocol(self):
        self.book['chapters'][0]['paragraphs'][0]['text'] = '阿青和小林来到海边'
        self.plan['observations'].append(dict(id='C2', name='小林', anchor='c1p1'))
        self.plan['forms'].append(dict(form('F1', '本体', '小林', 'c1p1'), character_id='C2'))
        scene = self.final['scenes'][0]
        scene['cast'].append('C2')
        scene['cast_versions']['C2'] = 'F1'
        invalid = copy.deepcopy(self.plan)
        del invalid['observations'][0]['name']
        cards = {'阿青': dict(forms={fid: profile([fid]) for fid in ('F1', 'F2', 'F3')}),
                 '小林': dict(forms={'F1': profile(['scar'])})}
        state = dict(settings=self.settings, cards={}, scenes=[], form_tree_version=1)
        replies = [invalid, self.plan, self.final, dict(merges=[]), dict(cards=cards)]
        with patch('providers.request', side_effect=list(map(completion, replies))) as request:
            app.analyze_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(request.call_count, 5)
        with patch.object(self.api, 'ask_scene_prompts', return_value={}) as prompts:
            planner.choose_prompts(self.api, state['scenes'], self.book, state['cards'], self.settings)
        content = '\n'.join(message['content'] for call in request.call_args_list
                            for message in call.args[1]['messages'])
        content += json.dumps(prompts.call_args.args[:2], ensure_ascii=False)
        for word in ('NEVER by chronology', 'independent clones', 'Resolve duplicate cast identities',
                     'form_templates', 'fixed_appearance'):
            self.assertTrue(word in content, word)
        for old in ('form_events', 'set_base', 'appearance_groups', 'form_groups', 'group_provisional',
                    'temporary_forms', 'clone beside original', 'default_appearance_sources'):
            self.assertFalse(old in content, old)

    def test_swap_uses_original_body_and_preserves_each_identity(self):
        self.book['chapters'][0]['paragraphs'] = [dict(id='c1p1', text='阿青和小林相遇'),
                                                  dict(id='c1p2', text='阿青和小林互换身体')]
        characters = {'observations': [], 'forms': []}
        cards = {}
        for owner, other, name, trait in [('C1', 'C2', '阿青', 'freckles'), ('C2', 'C1', '小林', 'scar')]:
            characters['observations'].append(dict(id=owner, name=name, anchor='c1p1'))
            original = form('F1', '本体', name, 'c1p1', 'c1p1')
            swap = form('F2', '借身', '互换身体', 'c1p2',
                        body_reference=dict(character_id=other, form_id='F1'))
            characters['forms'].extend([dict(original, character_id=owner),
                                        dict(swap, character_id=owner, group='借入身体')])
            cards[name] = dict(forms={'F1': profile([trait]), 'F2': profile(['wrong'])})
        scenes = {'scenes': [dict(self.scenes['scenes'][0], anchor='c1p2', cast=['C1', 'C2'],
                                  cast_versions={'C1': 'F2', 'C2': 'F2'})]}
        state = {'settings': self.settings, 'cards': {}, 'scenes': []}
        replies = list(map(completion, [*turns(scenes, characters), {'cards': cards}]))
        with patch('identities.audit', return_value={}), patch('identities.review_scene_forms'), \
                patch('providers.request', side_effect=replies):
            app.analyze_book(self.folder, state, self.book, self.api, None)
        scene, = state['scenes']
        self.assertEqual(scene['cast'], ['阿青', '小林'])

        def appearance(name):
            return planner.card_appearance(planner.card_for_scene(scene, name, name, state['cards']))

        self.assertIn('scar', appearance('阿青'))
        self.assertIn('freckles', appearance('小林'))
        self.assertNotIn('wrong', appearance('小林'))
        donor = state['cards']['小林']
        check = copy.deepcopy(state['cards'])
        check['小林']['form_tree']['forms']['F1']['wardrobe'] = dict(
            enabled_here=True, items=[dict(id='donor', source='user', group='top', prompt='coat')])
        app.tree_cards.sync_bodies(check, ['阿青'])
        self.assertFalse(check['阿青']['form_tree']['forms']['F2'].get('wardrobe', {}).get('items'))
        donor['form_groups'][planner.form_group_id(donor, '')]['shared']['traits'][0]['text'] = 'later mark'
        planner.resolve_body_references(state['cards'], state['cards'])
        self.assertIn('scar', appearance('阿青'))
        self.assertNotIn('later mark', appearance('阿青'))
        state['id'] = 'swap'
        def edit(key, action, fid, **params):
            view = app.tree_editor.describe(state, key)
            result = app.tree_editor.request(state, dict(character=key, stamp=view['stamp'], draft=None,
                                                         op=dict(action=action, id=fid, **params)))
            app.tree_editor.commit(state, key, {k: result[k] for k in ('stamp', 'draft')})
            return result['focus']

        before = appearance('阿青')
        edit('小林', 'rename', 'F1', name='原身')
        self.assertEqual(appearance('阿青'), before)
        edit('小林', 'trait', 'F1', value='later mark')
        self.assertIn('later mark', appearance('阿青'))
        snapshot = appearance('阿青')
        edit('小林', 'delete', 'F1', assignments=[])
        self.assertNotIn('F1', state['cards']['小林']['form_tree']['forms'])
        self.assertNotIn('body_reference', state['cards']['阿青']['form_tree']['forms']['F2'])
        self.assertEqual(appearance('阿青'), snapshot)
        child = edit('阿青', 'add', 'F2', name='新形态')
        card = state['cards']['阿青']
        self.assertIn('scar', planner.card_appearance(planner.card_for_version(card, child)))
        with self.assertRaises(ValueError):
            edit('阿青', 'add', 'F1', name='手动借身', body_reference={'character_id': '小林'})

    def test_offscreen_body_source_does_not_start_a_timeline(self):
        self.book['chapters'][0]['paragraphs'][1]['text'] = '阿青借用了小林的身体'
        people = copy.deepcopy(self.people)
        people['observations'].append(dict(id='C2', name='小林', anchor='c1p2'))
        donor = dict(form('F1', '本体', '小林', 'c1p2'), character_id='C2', ranges=[])
        borrowed = form('F2', '借身', '借用了小林的身体', 'c1p2',
                        body_reference=dict(character_id='C2', form_id='F1'))
        people['forms'] = [people['forms'][0], dict(borrowed, group='借身'), donor]
        self.batch, = planner.analysis_batches(self.book, self.settings)
        scene = dict(self.scenes['scenes'][0], anchor='c1p2', cast_versions={'C1': 'F2'})
        self.run_requests(*map(completion, turns({'scenes': [scene]}, people)))
        self.result['analysis_scope'] = app.analysis_scope(self.batch, None)
        positions = {f'c1p{i}': (0, i-1) for i in range(1, 5)}
        _, boundary = app.boundary_forms(self.result, positions)
        self.assertNotIn('小林', boundary)
        self.assertEqual(boundary['阿青']['name'], '借身')
        _, scenes = planner.select(self.book, {'batch': self.result}, self.settings)
        with patch('identities.audit', return_value={}), patch('identities.review_scene_forms'):
            evidence = identities.resolve(self.book, scenes, {'batch': self.result}, self.api)
        self.assertIn('本体', evidence['小林']['observed_versions'])

    def test_supplement_inherits_from_edited_parent(self):
        initial = copy.deepcopy(self.people)
        initial['forms'].pop()
        initial['forms'][1]['ranges'] = [dict(initial['forms'][1]['ranges'][0], through='BATCH_END')]
        scene = dict(self.scenes['scenes'][0], anchor='c1p2', cast_versions={'C1': 'F2'})
        base = dict(forms={'F1': profile(['freckles']), 'F2': profile(['freckles', 'horns'])})
        state = {'settings': self.settings, 'cards': {}, 'scenes': []}
        replies = list(map(completion, [*turns({'scenes': [scene]}, initial), {'cards': {'阿青': base}}]))
        with patch('identities.audit', return_value={}), patch('identities.review_scene_forms'), \
                patch('providers.request', side_effect=replies):
            app.analyze_book(self.folder, state, self.book, self.api, None)
        group, = state['cards']['阿青']['form_groups'].values()
        group['forms']['半龙']['traits'][0] = 'silver horns'
        state['supplement_attempt'] = 'trial'
        state['groups'][0]['target'] = self.settings['target'] = 2
        child = profile(['freckles', 'silver horns'], 'blue eyes', name='异瞳', sources=['异瞳'])
        delta = dict(forms={'F3': child})
        replies = list(map(completion, [self.plan, self.final, {'cards': {'阿青': delta}}]))
        with patch('identities.audit', return_value={}), patch('identities.review_scene_forms'), \
                patch('providers.request', side_effect=replies) as req:
            app.supplement_scenes(self.folder, state, self.book, self.api, None)
        sent = json.loads(req.call_args.args[1]['messages'][1]['content'])['characters']['阿青']
        self.assertIn('silver horns', sent['existing_appearance']['parents']['半龙']['traits'])
        card = state['cards']['阿青']
        group, = card['form_groups'].values()
        self.assertEqual(group['forms']['异瞳']['parent'], '半龙')
        group['forms']['半龙']['traits'][0] = 'golden horns'
        appearance = planner.card_appearance(planner.card_for_scene(state['scenes'][-1], '阿青', '阿青', state['cards']))
        self.assertIn('golden horns', appearance)
        self.assertNotIn('silver horns', appearance)
        self.assertIn('blue eyes', appearance)

    def test_cross_branch_homonyms_survive_cards_selection_and_renaming(self):
        first = form('F1', '普通', '阿青', 'c1p1', 'c1p1')
        second = form('F2', '普通', '长出龙角', 'c1p2', parent_id='F1')
        people = dict(self.people, forms=[first, second])
        scene = dict(self.scenes['scenes'][0], cast_versions={})
        messages = self.run_requests(*map(completion, turns({'scenes': [scene]}, people)))
        for obsolete in ('form_events', 'set_base', 'scene_only', 'duration_hint', 'temporary_forms'):
            self.assertNotIn(obsolete, str(messages))
        self.assertIn('MUST NOT overlap', messages[0][0]['content'])
        self.assertNotIn('form_events', self.result)
        _, scenes = planner.select(self.book, {'batch': self.result}, self.settings)
        with patch('identities.audit', return_value={}), patch('identities.review_scene_forms') as legacy:
            evidence = identities.resolve(self.book, scenes, {'batch': self.result}, self.api)
            legacy.assert_not_called()
        refs = list(evidence['阿青']['observed_versions'])
        self.assertEqual(len(refs), 2)
        card = dict(forms={'F1': profile(['freckles']), 'F2': profile(['horns'])})
        with patch('providers.request', return_value=completion({'cards': {'阿青': card}})):
            cards = planner.cards_for(self.api, evidence, self.settings)
        app.finalize_scene_forms(scenes, cards)
        self.assertEqual(scenes[0]['cast_versions']['阿青'], refs[1])
        card = cards['阿青']
        self.assertEqual(len(card['form_groups']), 2)
        self.assertIn('horns', planner.card_appearance(planner.card_for_scene(scenes[0], '阿青', '阿青', cards)))
        self.assertNotIn('horns', planner.card_appearance(planner.card_for_version(card, '')))
        self.assertEqual(len(identities.card_observations(scenes, cards)[0]['known_designs']), 2)
        state = dict(cards=cards, scenes=scenes)
        app.change_appearance_version(state, '阿青', refs[1], {'name': '龙' * 105})
        app.change_appearance_version(state, '阿青', refs[1], {'name': '普通'})
        planner.checked_form_groups(card['form_groups'], card)

    def test_same_name_in_different_branches_keeps_boundary_when_order_changes(self):
        self.book['chapters'].append(dict(title='继续', paragraphs=[dict(id='c2p1', text='阿青继续前行')]))
        self.settings['analysis_batch_scene_limit'] = 1
        people = dict(self.people, forms=[form('F1', '普通', '阿青', 'c1p1', 'c1p1'),
                                         form('F2', '普通', '长出龙角', 'c1p2', parent_id='F1')])
        scene = dict(self.scenes['scenes'][0], cast_versions={'C1': 'F2'})
        carried = form('F2', '普通', '阿青', 'c2p1')
        carried['ranges'][0].update({'from': 'BATCH_START', 'through': 'c2p1'})
        more = dict(observations=[dict(id='C1', name='阿青', anchor='c2p1')], forms=[carried])
        next_scene = dict(scene, anchor='c2p1', cast_versions={'C1': 'F2'})
        replies = list(map(completion, [*turns({'scenes': [scene]}, people), *turns({'scenes': [next_scene]}, more)]))
        with patch('providers.request', side_effect=replies):
            first, second = app.extract_book(self.folder, {'settings': self.settings}, self.book, self.api, None).values()
        self.assertEqual(first['scenes'][0]['cast_versions'], second['scenes'][0]['cast_versions'])
        self.assertFalse(app.boundary_forms(second, {'c2p1': (1, 0)})[1])

    def test_single_paragraph_vision_then_gap_review_only_affects_gap(self):
        base = form('F1', '普通', '阿青', 'c1p1', 'c1p1')
        base['ranges'].append({'from': 'c1p4', 'through': 'c1p4'})
        vision = form('F2', '幻象', '她', 'c1p2', 'c1p2')
        self.settings['target'] = 4
        self.batch, = planner.analysis_batches(self.book, self.settings)
        selection = [dict(self.scenes['scenes'][0], anchor=f'c1p{i}', cast_versions={}) for i in range(1, 5)]
        self.run_requests(*map(completion, turns(dict(scenes=selection), dict(self.people, forms=[base, vision]))))
        _, scenes = planner.select(self.book, {'batch': self.result}, self.settings)
        review = dict(forms=[dict(id='0', form='幻象', anchor='c1p3', quote='左眼变蓝')])
        with patch('identities.audit', return_value={}), patch('providers.request', return_value=completion(review)) as req:
            identities.resolve(self.book, scenes, {'x': self.result}, self.api)
        self.assertEqual(req.call_count, 1)
        items = json.loads(req.call_args.args[1]['messages'][1]['content'])['items']
        self.assertEqual([item['anchor'] for item in items.values()], ['c1p3'])
        self.assertEqual([s['cast_versions']['阿青'] for s in scenes], ['普通', '幻象', '幻象', '普通'])

    def test_untruncated_names_citation_custom_groups_counts_and_bodies(self):
        name, label, group, quote = '甲' * 123, '名' * 78, '装' * 48, '文' * 234
        self.book['chapters'][0]['paragraphs'][0]['text'] = quote
        self.batch, = planner.analysis_batches(self.book, self.settings)
        clothes = [dict(group='custom', group_label=group, prompt='scarf', group_conflicts=[group + '2'])]
        people = dict(observations=[dict(id='C1', name=name, anchor='c1p1', identity_quote=quote, clothes=clothes)],
                      forms=[form('F1', label, quote, 'c1p1')])
        scene = dict(self.scenes['scenes'][0], cast_counts={'C1': 15}, cast_versions={'C1': 'F1'})
        self.run_requests(*map(completion, turns(dict(scenes=[scene]), people)))
        obs = self.result['observations'][0]
        self.assertEqual((obs['name'], obs['identity_quote']), (name, quote))
        item, = obs['clothes']
        self.assertEqual((item['group_label'], item['group_conflicts']), (group, [group + '2']))
        self.assertEqual(len(wardrobe.cast_slots(self.result['scenes'][0])), 15)
        self.assertEqual(self.result['scenes'][0]['cast_versions'][name], label)
        bodies = [dict(id='F1', anchor='c1p1', quote=quote)]
        for i in range(2, 15):
            people['forms'].append(dict(form(f'F{i}', label + str(i), quote, 'c1p1'), ranges=[]))
            bodies.append(dict(id=f'F{i}', anchor='c1p1', quote=quote))
        scene.update(cast_counts={}, simultaneous_forms={'C1': bodies})
        self.run_requests(*map(completion, turns(dict(scenes=[scene]), people)))
        self.assertEqual(len(self.result['scenes'][0]['simultaneous_forms'][name]), 14)

    def test_integer_skip_counts_in_candidate_and_shortfall_replies(self):
        self.batch, = planner.analysis_batches(self.book, dict(self.settings, target=3))
        for values in [(' 2 ',), (2.0,), ('1', '1')]:
            plan = dict(self.plan, skipped_scenes={'1': values[0]})
            extra = [dict(scene_candidates=[], skipped_scenes={'1': n}) for n in values[1:]]
            messages = self.run_requests(*map(completion, [plan, *extra, self.final]))
            self.assertEqual(len(messages), len(values) + 1)
            count = json.loads(messages[-1][2]['content'])['skipped_scenes']['1']
            self.assertIs(type(count), int)
            self.assertEqual(count, 2)
            self.assertEqual(self.result['skipped_scenes'], {'1': 2})

    def test_null_defaults_and_aliases_survive_profile_creation(self):
        aliases = [f'称呼{i}' for i in range(10)]
        obs = [dict(id='C1', name='阿青', anchor='c1p1', appearance=None, aliases=None, clothes=None),
               dict(id='C1', name='阿青', anchor='c1p2', aliases=aliases)]
        _, second = self.run_requests(completion(dict(self.plan, observations=obs)), completion(self.final))
        first = json.loads(second[2]['content'])['observations'][0]
        self.assertEqual((first['appearance'], first['aliases'], first['clothes']), ('', [], []))
        self.assertEqual(self.result['observations'][0]['identity_kind'], 'named')
        profiles = {}
        identities.add_profiles(profiles, self.result, {f'c1p{i}': (1, i) for i in range(1, 5)})
        self.assertEqual(planner.extraction_profile(profiles['阿青'])['aliases'], aliases)
        _, scenes = planner.select(self.book, {'x': self.result}, self.settings)
        with patch('providers.request', side_effect=AssertionError):
            evidence = identities.resolve(self.book, scenes, {'x': self.result}, self.api)
        self.assertEqual(evidence['阿青']['aliases'], aliases)

    def test_relocate_identity_only_with_unique_source(self):
        row = dict(id='C1', name='阿青', anchor='c9p2', identity_quote='左眼恢复原色')
        _, second = self.run_requests(completion(dict(self.plan, observations=[row])), completion(self.final))
        self.assertEqual(json.loads(second[2]['content'])['observations'][0]['anchor'], 'c1p4')
        self.assertEqual(self.result['observations'][0]['anchor'], 'c1p4')
        self.book['chapters'][0]['paragraphs'][2]['text'] += '，左眼恢复原色'
        self.batch, = planner.analysis_batches(self.book, self.settings)
        for bad in (row, dict(row, identity_quote=''), dict(row, identity_quote='左眼')):
            _, fix, _ = self.run_requests(*map(completion, (
                dict(self.plan, observations=[bad]), self.plan, self.final)))
            self.assertIn('anchor', fix[-1]['content'])

    def test_reveal_restores_exact_citation_and_preserves_narration(self):
        self.book['chapters'][0]['paragraphs'][1]['text'] = '我长出龙角。我的名字是阿青。'
        self.batch, = planner.analysis_batches(self.book, self.settings)
        for kind in ('unnamed', 'narrator'):
            rows = [dict(id='C1', name='海边旅人', anchor='c1p1', identity_kind=kind),
                    dict(id='C1', name='阿青', anchor='c1p2', identity_quote='我名字是阿青')]
            _, second = self.run_requests(completion(dict(self.plan, observations=rows)), completion(self.final))
            accepted = json.loads(second[2]['content'])['observations']
            self.assertEqual([o['name'] for o in accepted], ['阿青', '阿青'])
            first, named = self.result['observations'][:2]
            self.assertEqual(first['identity_kind'], 'named')
            self.assertEqual(first['narrates'], kind == 'narrator')
            self.assertIn('海边旅人', named['aliases'])
            self.assertEqual(named['identity_quote'], '我的名字是阿青')
            self.assertTrue(all(row['named'] for row in self.result['form_ranges']))

    def test_distinct_names_need_support_and_negative_is_not_a_typo(self):
        self.book['chapters'][0]['paragraphs'][0]['text'] = '阿青又名小青。我不是小白。'
        self.batch, = planner.analysis_batches(self.book, self.settings)
        one = dict(id='C1', name='阿青', anchor='c1p1')
        two = dict(one, name='小青')
        for bad in (two, dict(one, identity_quote='我是小白'), dict(two, id=''), dict(two, id='C9', name=''),
                    dict(two, id='C9', identity_quote='无此原文')):
            plan = dict(self.plan, observations=[one, bad])
            good = dict(self.plan, observations=[one, dict(two, identity_quote='阿青又名小青')])
            _, fix, second = self.run_requests(*map(completion, (plan, good, self.final)))
            self.assertIn('Fix these errors', fix[-1]['content'])
            self.assertEqual(json.loads(second[2]['content'])['observations'][0]['aliases'], ['小青'])
            self.assertEqual(self.result['scenes'][0]['cast'], ['阿青'])

    def test_one_missing_character_in_introduction_cannot_change_name_or_negation(self):
        for text, accepted in [('我名叫阿青', True), ('我不叫阿青', False), ('我叫王阿青', False)]:
            self.book['chapters'][0]['paragraphs'][0]['text'] = text
            self.batch, = planner.analysis_batches(self.book, self.settings)
            obs = dict(id='C1', name='阿青', anchor='c1p1', identity_quote='我叫阿青')
            plan = dict(self.plan, observations=[obs])
            replies = (plan, self.final) if accepted else (plan, self.plan, self.final)
            messages = self.run_requests(*map(completion, replies))
            if accepted:
                self.assertEqual(self.result['observations'][0]['identity_quote'], text)
            else:
                self.assertIn('identity_quote', messages[1][-1]['content'])

    def test_independent_ids_survive_same_name_alias_chains_and_titles(self):
        for other, aliases in [('阿青', []), ('小青', ['小青']), ('阿青大人', []), ('小青大人', ['小青'])]:
            people = dict(observations=[dict(id='C1', name='阿青', aliases=aliases, anchor='c1p1'),
                                        dict(id='C2', name=other, anchor='c1p2')],
                          forms=[form('F1', '普通', '阿青', 'c1p1'),
                                 dict(form('F1', '半龙', '长出龙角', 'c1p2'), character_id='C2')])
            if other == '小青大人':
                people['observations'][1]['aliases'] = ['小青']
            scene = dict(self.scenes['scenes'][0], cast=['C1', 'C2'], cast_versions={})
            first, second = self.run_requests(*map(completion, turns(dict(scenes=[scene]), people)))
            self.assertIn('honorific', first[0]['content'])
            self.assertIn('honorific', second[-1]['content'])
            self.assertIn('simultaneous_forms', second[-1]['content'])
            labels = [o['name'] for o in json.loads(second[2]['content'])['observations']]
            self.assertEqual(self.result['scenes'][0]['cast'], labels)
            self.assertEqual(len(set(labels)), 2)
            _, scenes = planner.select(self.book, {'x': self.result}, self.settings)
            with patch('identities.audit', return_value={}), patch('providers.request', side_effect=AssertionError):
                evidence = identities.resolve(self.book, scenes, {'x': self.result}, self.api)
            self.assertEqual(len(evidence), 2)
            self.assertEqual(set(scenes[0]['cast_versions'].values()), {'普通', '半龙'})

    def test_homonym_labels_survive_resume_and_unused_id_filter(self):
        plan = copy.deepcopy(self.plan)
        plan['observations'].append(dict(id='C2', name='阿青', anchor='c1p2'))
        plan['forms'].append(dict(form('F1', '普通', '左眼变蓝', 'c1p3'), character_id='C2'))
        state = {'settings': self.settings}
        with patch('providers.request', side_effect=[completion(plan), providers.ProviderError('offline')]):
            with self.assertRaisesRegex(providers.ProviderError, 'offline'):
                app.extract_book(self.folder, state, self.book, self.api, None)
        saved = app.read(self.folder, 'analysis-pending.json')['selection']
        name = saved['observations'][0]['name']
        self.assertNotEqual(name, saved['observations'][1]['name'])
        with patch('providers.request', side_effect=[completion(self.final)]) as req:
            result, = app.extract_book(self.folder, state, self.book, self.api, None).values()
        self.assertEqual(json.loads(req.call_args.args[1]['messages'][2]['content']), saved)
        self.assertEqual(result['scenes'][0]['cast'], [name])
        self.assertEqual({o['name'] for o in result['observations']}, {name})

    def test_supplement_cannot_reuse_one_card_for_two_visible_people(self):
        scenes = [dict(cast=['阿青', '小青'])]
        cards = {'阿青': dict(name='阿青', aliases=['小青'])}
        evidence = {'阿青': dict(name='阿青'), '小青': dict(name='小青')}
        new = identities.reuse_cards(scenes, evidence, cards)
        self.assertEqual(scenes[0]['cast'], ['阿青', '小青'])
        self.assertEqual(list(new), ['小青'])

    def test_narrator_scene_in_another_chapter_needs_viewpoint_confirmation_without_forms(self):
        self.book['chapters'].append(dict(title='下章', paragraphs=[dict(id='c2p1', text='我还在等船')]))
        self.settings.update(allow_appearance_versions=False)
        self.batch, = planner.analysis_batches(self.book, self.settings)
        obs = dict(id='C1', name='旅人', anchor='c1p1', identity_kind='narrator')
        scenes = [dict(anchor=a, summary='海边', cast=['C1']) for a in ('c1p1', 'c2p1')]
        plan, final = turns(dict(scenes=scenes), dict(observations=[obs]))
        extra = dict(obs, anchor='c2p1', continuous_pov=True)
        _, _, retry = self.run_requests(*map(completion, (plan, final, dict(final, additional_observations=[extra]))))
        self.assertIn('continuous_pov', retry[-1]['content'])
        self.assertEqual(self.result['identity_scopes'], {'旅人': 1})

    def test_local_identity_crosses_chapters_with_one_card_and_no_carry(self):
        self.book['chapters'].append(dict(title='下章', paragraphs=[dict(id='c2p1', text='我仍在海边')]))
        self.batch, = planner.analysis_batches(self.book, self.settings)
        scenes = [dict(anchor=a, summary='海边', cast=['C1']) for a in ('c1p1', 'c2p1')]
        for kind in ('unnamed', 'narrator'):
            obs = dict(id='C1', name='海边旅人', anchor='c1p1', identity_kind=kind)
            people = dict(observations=[obs], forms=[form('F1', '普通', '阿青', 'c1p1', 'c2p1')])
            plan, final = turns(dict(scenes=scenes), people)
            if kind == 'narrator':
                good = dict(plan, observations=[dict(obs, continuous_pov=True)])
                _, retry, _ = self.run_requests(*map(completion, (plan, good, final)))
                self.assertIn('continuous_pov', retry[-1]['content'])
            else:
                self.run_requests(*map(completion, (plan, final)))
            self.assertFalse(self.result['form_ranges'][0]['named'])
            self.assertFalse(self.result['form_ranges'][0]['continues'])
            profiles = {}
            identities.add_profiles(profiles, self.result, {'c1p1': (1, 0), 'c2p1': (2, 0)})
            self.assertEqual(list(profiles), ['海边旅人 @c1'])
            self.assertEqual(profiles['海边旅人 @c1']['last_chapter'], 2)
            _, selected = planner.select(self.book, {'x': self.result}, self.settings)
            with patch('providers.request', side_effect=AssertionError):
                evidence = identities.resolve(self.book, selected, {'x': self.result}, self.api)
            self.assertEqual(list(evidence), ['海边旅人 @c1'])
            self.assertEqual([s['cast_versions'] for s in selected], [{'海边旅人 @c1': '普通'}] * 2)

    def test_anonymous_roles_have_distinct_names_and_chapter_local_endpoints(self):
        self.book['chapters'].append(dict(title='下章', paragraphs=[dict(id='c2p1', text='散场')]))
        self.batch, = planner.analysis_batches(self.book, dict(self.settings, mode='book'))
        people = dict(observations=[dict(id=k, identity_kind='unnamed', name='unnamed', anchor='c1p1')
                                    for k in ('C1', 'C2')],
                      forms=[form('F1', '普通', '阿青', 'c1p1', 'c1p5'),
                             dict(form('F1', '普通', '长出龙角', 'c1p3', 'c1p3'), character_id='C2')])
        scene = dict(self.scenes['scenes'][0], cast=['C1', 'C2'], cast_versions={})
        self.run_requests(*map(completion, turns(dict(scenes=[scene]), people)))
        self.assertEqual(len(set(self.result['scenes'][0]['cast'])), 2)
        self.assertEqual([r['through'] for r in self.result['form_ranges']], ['c1p4', 'c1p3'])
        self.assertEqual(self.result['form_designs'][1]['anchor'], 'c1p2')

    def test_absent_character_advances_open_interval_through_checkpoint_and_resume(self):
        self.book['chapters'].extend(dict(title='旅途', paragraphs=[dict(id=f'c{i}p1', text='阿青走过湖边')])
                                     for i in (2, 3))
        self.settings['analysis_batch_scene_limit'] = 1
        empty = dict(scenes=[dict(anchor='c2p1', title='湖', kind='landscape', summary='湖面', cast=[], time_block='t1')])
        state = {'settings': self.settings}
        with patch('providers.request', side_effect=[completion(self.plan), completion(self.final),
                                                      *map(completion, turns(empty)), providers.ProviderError('stop')]) as req:
            with self.assertRaisesRegex(providers.ProviderError, 'stop'):
                app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(req.call_count, 5)
        first, second = app.read(self.folder, 'analysis-batches.json').values()
        carried, = [row for row in first['form_ranges'] if row.get('continues')]
        self.assertEqual(carried['through'], 'c2p1')
        self.assertEqual(carried['local_through'], 'c1p4')
        self.assertEqual(second['observations'], [])
        scene = dict(self.scenes['scenes'][0], anchor='c3p1')
        people = dict(observations=[dict(id='C1', name='阿青', anchor='c3p1')],
                      forms=[form('F1', '普通', '阿青', 'c3p1', 'c3p1')])
        with patch('providers.request', side_effect=list(map(completion, turns(dict(scenes=[scene]), people)))) as req:
            results = app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(len(results), 3)
        prior, = json.loads(req.call_args_list[0].args[1]['messages'][1]['content'])['prior_characters']
        self.assertEqual(prior['prior_form']['name'], '半龙')
        first = next(iter(results.values()))
        closed, = [row for row in first['form_ranges'] if row.get('end_before')]
        self.assertFalse(closed['continues'])
        self.assertEqual(closed['end_before'], 'c3p1')
        self.assertEqual(closed['through'], 'c2p1')
        self.assertEqual(closed['local_through'], 'c1p4')

    def test_unrenewed_form_ends_before_successor_first_paragraph(self):
        self.book['chapters'].extend([
            dict(title='回城', paragraphs=[dict(id='c2p1', text='阿青变回普通人'), dict(id='c2p2', text='她离开')]),
            dict(title='再会', paragraphs=[dict(id='c3p1', text='阿青回来了')])])
        self.settings['analysis_batch_scene_limit'] = 1
        state = {'settings': self.settings}
        scene = dict(self.scenes['scenes'][0], anchor='c2p1')
        ordinary = dict(observations=[dict(id='C1', name='阿青', anchor='c2p1')],
                        forms=[form('F1', '普通', '阿青', 'c2p1', 'c2p1')])
        replies = list(map(completion, [self.plan, self.final, *turns(dict(scenes=[scene]), ordinary)]))
        with patch('providers.request', side_effect=[*replies, providers.ProviderError('offline')]) as req:
            with self.assertRaisesRegex(providers.ProviderError, 'offline'):
                app.extract_book(self.folder, state, self.book, self.api, None)
        prior, = json.loads(req.call_args_list[2].args[1]['messages'][1]['content'])['prior_characters']
        self.assertEqual(prior['prior_form']['name'], '半龙')
        first, middle = app.read(self.folder, 'analysis-batches.json').values()
        closed, = [row for row in first['form_ranges'] if row.get('end_before')]
        self.assertEqual(closed['through'], 'c1p4')
        self.assertEqual(closed['end_before'], middle['form_ranges'][0]['from'])
        self.assertFalse(closed['continues'])
        self.assertEqual(middle['form_ranges'][0]['through'], 'c2p1')
        empty = dict(scenes=[dict(scene, anchor='c3p1', cast=[], cast_notes={})])
        with patch('providers.request', side_effect=list(map(completion, turns(empty)))) as req:
            results = app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(req.call_count, 2)
        prior, = json.loads(req.call_args.args[1]['messages'][1]['content'])['prior_characters']
        self.assertNotIn('prior_form', prior)
        _, scenes = planner.select(self.book, results, self.settings)
        with patch('identities.audit', return_value={}), patch('providers.request', side_effect=AssertionError):
            identities.resolve(self.book, scenes, results, self.api)
        self.assertEqual(scenes[1]['cast_versions'], {'阿青': '普通'})

    def test_replacement_has_one_shared_boundary_and_only_new_form_is_carried(self):
        self.book['chapters'].extend([
            dict(title='回城', paragraphs=[dict(id='c2p1', text='天亮了'), dict(id='c2p2', text='阿青变回普通人'),
                                         dict(id='c2p3', text='她离开')]),
            dict(title='再会', paragraphs=[dict(id='c3p1', text='阿青回来了')])])
        self.settings['analysis_batch_scene_limit'] = 1
        scene = dict(self.scenes['scenes'][0], anchor='c2p2')
        ordinary = dict(observations=[dict(id='C1', name='阿青', anchor='c2p2')],
                        forms=[form('F1', '普通', '阿青', 'c2p2')])
        empty = dict(scenes=[dict(scene, anchor='c3p1', cast=[], cast_notes={})])
        late = copy.deepcopy(ordinary)
        late['forms'][0]['ranges'][0]['from'] = 'c2p3'
        corrected = dict(scenes=[scene], additional_forms=[dict(character_id='C1', id='F1',
                                                                ranges=ordinary['forms'][0]['ranges'])])
        replies = [self.plan, self.final, *turns(dict(scenes=[scene]), late), corrected, *turns(empty)]
        with patch('providers.request', side_effect=list(map(completion, replies))) as req:
            results = app.extract_book(self.folder, {'settings': self.settings}, self.book, self.api, None)
            replay = app.extract_book(self.folder, {'settings': self.settings}, self.book, self.api, None)
        self.assertEqual(results, replay)
        first, middle, _ = results.values()
        old, = [row for row in first['form_ranges'] if row.get('end_before')]
        new, = middle['form_ranges']
        self.assertEqual((old['through'], old['end_before'], new['from']), ('c2p1', 'c2p2', 'c2p2'))
        self.assertFalse(old['continues'])
        self.assertTrue(new['continues'])
        self.assertEqual(new['through'], 'c3p1')
        self.assertIn('Start the replacement at c2p2', req.call_args_list[4].args[1]['messages'][-1]['content'])
        prior, = json.loads(req.call_args_list[5].args[1]['messages'][1]['content'])['prior_characters']
        self.assertEqual(prior['prior_form']['name'], '普通')

    def test_handoff_inside_split_paragraph_uses_the_same_character_offset(self):
        paragraph = self.book['chapters'][0]['paragraphs'][-1]
        offset = len(paragraph['text'])
        paragraph['text'] += '阿青变回普通人'
        second = copy.deepcopy(self.batch)
        second['chapters'][0]['paragraphs'] = [dict(id='c1p4', text='阿青变回普通人', offset=offset)]
        self.batch['chapters'][0]['paragraphs'][-1]['text'] = paragraph['text'][:offset]
        scene = dict(self.scenes['scenes'][0], anchor='c1p4')
        ordinary = dict(observations=[dict(id='C1', name='阿青', anchor='c1p4')],
                        forms=[form('F1', '普通', '阿青', 'c1p4')])
        replies = [self.plan, self.final, *turns(dict(scenes=[scene]), ordinary)]
        with patch('app.analysis_requests', return_value=[self.batch, second]), patch(
                'providers.request', side_effect=list(map(completion, replies))):
            first, second = app.extract_book(self.folder, {'settings': self.settings}, self.book, self.api, None).values()
        old, = [row for row in first['form_ranges'] if row.get('end_before')]
        new, = second['form_ranges']
        self.assertEqual((old['end_before'], old['end_before_offset']), ('c1p4', offset))
        self.assertEqual((new['from'], new['from_offset']), ('c1p4', offset))
        self.assertFalse(old['continues'])

    def test_explicit_end_of_carried_form_is_not_renewed(self):
        self.book['chapters'].extend(dict(title='旅途', paragraphs=[dict(id=f'c{i}p1', text='阿青在湖边')])
                                     for i in (2, 3))
        self.settings['analysis_batch_scene_limit'] = 1
        replies = [self.plan, self.final]
        for i in (2, 3):
            pid = f'c{i}p1'
            row = form('F1', '半龙' if i == 2 else '普通', '阿青', pid, pid)
            if i == 2:
                row['ranges'][0]['from'] = 'BATCH_START'
            replies += turns(dict(scenes=[dict(self.scenes['scenes'][0], anchor=pid)]),
                             dict(observations=[dict(id='C1', name='阿青', anchor=pid)], forms=[row]))
        with patch('providers.request', side_effect=list(map(completion, replies))) as req:
            results = app.extract_book(self.folder, {'settings': self.settings}, self.book, self.api, None)
        middle = list(results.values())[1]['form_ranges'][0]
        self.assertEqual(middle['through'], 'c2p1')
        self.assertTrue(middle['continued_from_prior'])
        self.assertFalse(middle['continues'])
        self.assertNotIn('prior_form', json.loads(req.call_args_list[4].args[1]['messages'][1]['content'])['prior_characters'][0])

    def test_first_selected_appearance_can_recover_earlier_clothing_by_exact_quote(self):
        self.book['chapters'][0]['paragraphs'][0]['text'] = '阿青穿着白衣来到海边'
        self.book['chapters'].append(dict(title='相见', paragraphs=[dict(id='c2p1', text='阿青回来了')]))
        self.settings.update(analysis_batch_scene_limit=1, allow_appearance_versions=False)
        empty = dict(scenes=[dict(anchor='c1p1', title='海', kind='landscape', summary='海面', cast=[], time_block=None)])
        scene = dict(self.scenes['scenes'][0], anchor='c2p1', cast_labels={'C1': '阿青'})
        earlier = dict(id='C1', anchor='c1p1', quote='穿着白衣', clothes=[dict(group='top', prompt='white shirt')])
        plan, final = turns(dict(scenes=[scene]), dict(observations=[dict(id='C1', name='阿青', anchor='c2p1')]))
        final['earlier_observations'] = [earlier, dict(earlier, quote='穿着黑衣')]
        with patch('providers.request', side_effect=list(map(completion, [*turns(empty), plan, final]))) as req:
            results = app.extract_book(self.folder, {'settings': self.settings}, self.book, self.api, None)
        self.assertEqual(req.call_count, 4)
        self.assertNotIn('穿着白衣', req.call_args_list[2].args[1]['messages'][-1]['content'])
        self.assertIn('穿着白衣', req.call_args_list[3].args[1]['messages'][-1]['content'])
        first, second = results.values()
        self.assertEqual(first['observations'], [])
        evidence, = [obs for obs in second['observations'] if obs['anchor'] == 'c1p1']
        self.assertEqual(evidence['clothes'][0]['prompt'], 'white shirt')

    def test_shared_time_block_keeps_cast_clothing_and_notes_with_direct_ids(self):
        self.settings.update(target=2, allow_appearance_versions=False)
        self.batch, = planner.analysis_batches(self.book, self.settings)
        first = dict(self.scenes['scenes'][0], anchor='c1p2')
        next_scene = dict(first, anchor='c1p4', cast_notes={'C1': {'cue': '回头'}}, cast_counts={'C1': 2})
        clothes = [{'group': 'top', 'prompt': 'white shirt'}]
        people = dict(observations=[dict(id='C1', name='阿青', aliases=['旅人'], anchor='c1p1', clothes=clothes),
                                    dict(id='C3', name='无关角色', anchor='c1p2')])
        messages = self.run_requests(*map(completion, turns(dict(scenes=[first, next_scene]), people)))
        self.assertIn('time_block', messages[1][-1]['content'])
        self.assertIn('clothing', messages[0][0]['content'])
        self.assertEqual(len(self.result['observations']), 1)
        _, scenes = planner.select(self.book, {'first': self.result}, self.settings)
        self.assertTrue(planner.same_time_block(*scenes))
        self.assertEqual(scenes[1]['cast_counts'], {'阿青': 2})
        self.assertEqual(scenes[1]['cast_notes']['阿青']['cue'], '回头')
        with patch('identities.audit', return_value={}):
            evidence = identities.resolve(self.book, scenes, {'first': self.result}, self.api,
                                          allow_appearance_versions=False)
        self.assertEqual(evidence['阿青']['original_clothes'][0]['prompt'], 'white shirt')

    def test_disabled_forms_still_split_turns(self):
        self.batch, = planner.analysis_batches(self.book, dict(self.settings, allow_appearance_versions=False))
        scenes = copy.deepcopy(self.scenes)
        messages = self.run_requests(*map(completion, turns(scenes, {'observations': self.people['observations']})))
        self.assertNotIn('parent_id', str(messages))
        self.assertNotIn('form_events', self.result)
        self.assertEqual(len(messages), 2)

    def test_tree_history_merge_insert_and_move_original(self):
        self.book['chapters'].append(dict(title='再会', paragraphs=[dict(id='c2p1', text='阿青两种龙形原是一体')]))
        self.settings['analysis_batch_scene_limit'] = 1
        self.plan['observations'][0]['clothes'] = [dict(group='top', prompt='shirt', form_id='F1')]
        owner = novel_analysis.stable_id('P', '阿青')
        def update(url, body, *args, **kwargs):
            prior, = json.loads(body['messages'][1]['content'])['prior_characters']
            self.assertEqual(owner, prior['id'])
            proof = dict(anchor='c2p1', quote='龙形原是一体')
            oid = prior['original_clothes'][0]['original_id']
            edit = dict(character_id=owner,
                        new_forms=[dict(id='F4', name='初变', parent_id='F1', **proof),
                                   dict(id='F5', name='祖形', parent_id=None, **proof)],
                        reparent=[dict(id='F2', parent_id='F4', **proof),
                                  dict(id='F1', parent_id='F5', **proof)],
                        merge_forms=[dict(source_id='F3', target_id='F2', **proof)],
                        move_originals=[dict(original_id=oid, form_id='F2', **proof)])
            span = {'character_id': owner, 'form_id': 'F2', 'from': 'BATCH_START', 'through': 'BATCH_END'}
            return completion(dict(scene_candidates=[dict(anchor='c2p1')], updates=[edit], ranges=[span]))

        final = dict(scenes=[dict(anchor='c2p1', summary='身份揭露', cast=[owner], cast_versions={owner: 'F2'})])
        cards = {'阿青': {'forms': {fid: profile([fid]) for fid in ('F1', 'F2', 'F4', 'F5')}}}
        replies = iter([completion(self.plan), completion(self.final), update, completion(final),
                        completion(dict(cards=cards))])
        def respond(*args, **kwargs):
            reply = next(replies)
            return reply(*args, **kwargs) if callable(reply) else reply
        state = dict(settings=self.settings, cards={}, scenes=[])
        with patch('providers.request', side_effect=respond):
            app.analyze_book(self.folder, state, self.book, self.api, None)
        card = state['cards']['阿青']
        self.assertEqual(card['form_tree'], card['initial_form_tree'])
        nodes = card['form_tree']['forms']
        self.assertEqual(nodes['F2']['parent_id'], 'F4')
        self.assertEqual(nodes['F1']['parent_id'], 'F5')
        self.assertEqual(card['form_tree']['default_form_id'], 'F5')
        self.assertNotIn('F3', nodes)
        self.assertEqual(nodes['F2']['original_clothes'][0]['prompt'], 'shirt')
        self.assertEqual(len(nodes['F2']['intervals']), 4)
        self.assertEqual(len({span['interval_id'] for span in nodes['F2']['intervals']}), 3)
        self.assertEqual([s['cast_versions']['阿青'] for s in state['scenes']], ['半龙', '半龙'])
        with patch('providers.request', side_effect=AssertionError):
            restored = app.extract_book(self.folder, state, self.book, self.api, None)
        self.assertEqual(next(iter(restored.values()))['scenes'][0]['cast_versions']['阿青'], '半龙')

    def test_tree_cannot_merge_coexisting_bodies_or_form_cycle(self):
        plan = copy.deepcopy(self.plan)
        scene = dict(self.final['scenes'][0], simultaneous_forms={'C1': [
            dict(id='F2', anchor='c1p2', quote='长出龙角'), dict(id='F3', anchor='c1p3', quote='左眼变蓝')]})
        self.run_requests(completion(plan), completion(dict(scenes=[scene])))
        original = copy.deepcopy(self.result)
        designs = [{k: v for k, v in row.items() if k not in ('name', 'anchor')} for row in self.result['form_designs']]
        self.batch['prior_characters'] = [dict(id='P', name='阿青', identity_kind='named', form_designs=designs)]
        proof = dict(anchor='c1p3', quote='左眼变蓝')
        for op in (dict(delete_forms=['F1']),
                   dict(merge_forms=[dict(source_id='F3', target_id='F2')]),
                   dict(reparent=[dict(id='F1', parent_id='F3', **proof)]),
                   dict(merge_forms=[dict(source_id='F3', target_id='F2', **proof)])):
            bad = dict(scene_candidates=[dict(anchor='c1p3')], updates=[dict(character_id='P', **op)])
            with patch('providers.request', return_value=completion(bad)), self.assertRaises(providers.ProviderError):
                planner.extract(self.api, self.batch, history=[self.result])
            self.assertEqual(self.result, original)

    def test_clone_not_rejoined_by_alias_or_audit(self):
        people = dict(observations=[dict(id='C1', name='阿青', anchor='c1p1'),
                                   dict(id='C2', name='另一个阿青', independent_clone=True,
                                        aliases=['阿青'], anchor='c1p2')])
        self.settings['target'] = 2
        self.batch, = planner.analysis_batches(self.book, self.settings)
        scenes = [dict(anchor='c1p1', summary='海边', cast=['C1']), dict(anchor='c1p2', summary='龙角', cast=['C2'])]
        self.run_requests(*map(completion, turns(dict(scenes=scenes), people)))
        _, selected = planner.select(self.book, {'x': self.result}, self.settings)
        with patch('identities.audit', return_value={'另一个阿青': '阿青'}):
            entries = identities.resolve(self.book, selected, {'x': self.result}, self.api)
        self.assertEqual(set(entries), {'阿青', '另一个阿青'})
