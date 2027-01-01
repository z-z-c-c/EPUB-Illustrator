import json
import tempfile
import threading
import unittest
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch

import app
import identities
import planner
from providers import ProviderError, SCENE_ERROR_LOG, SCENE_RESPONSE_LOG, TextAPI


def response(value):
    content = json.dumps(value, ensure_ascii=False)
    return {'choices': [{'message': {'content': content}, 'finish_reason': 'stop'}]}


def merge(source='S01', target='T01', quote='我叫阿青'):
    return {'source': source, 'target': target, 'anchor': 'c1p1', 'quote': quote}


class IdentityAuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.api = TextAPI({'api_url': 'https://example.invalid', 'api_model': 'test',
                            'log_raw_scene_responses': True}, '', scene_log_dir=self.folder)
        self.book = {'chapters': [
            {'paragraphs': [{'id': 'c1p1', 'text': '我叫阿青。'}]},
            {'paragraphs': [{'id': 'c2p1', 'text': '阿青见到了小林。'}]}]}
        self.scenes = [{'anchor': 'c1p1', 'cast': ['作者 @c1'], 'cast_notes': {'作者 @c1': {'cue': '微笑'}}},
                       {'anchor': 'c2p1', 'cast': ['阿青', '小林']}]
        self.result = {'observations': [{'name': '作者@c1 @c1', 'identity_kind': 'narrator',
                                         'anchor': 'c1p1', 'aliases': [], 'appearance': '短发'}],
                       'scenes': self.scenes}

    def resolve(self):
        return identities.resolve(self.book, self.scenes, {'batch': self.result}, self.api)

    def test_all_named_targets_and_ordered_merge_after_parallel_replies(self):
        named = {'b'} | {f'character-{i}' for i in range(125)}
        records = {key: {'name': key} for key in named | {'a', 'c'}}
        appearances = {'a': ['c1p1'], 'c': ['c1p1'], 'b': ['c2p1']}
        second_completed = threading.Event()

        class Model:
            def ask(self, system, payload, validate, *, identity_batch):
                assert len(payload['sources']) == 1
                assert len(payload['named_targets']) == len(named)
                if identity_batch == 1:
                    assert second_completed.wait(5)
                    return {'a': 'b'}
                if identity_batch == 2:
                    second_completed.set()
                    return {'c': 'b'}
                return {}

        positions = {'c1p1': (0, 0), 'c2p1': (1, 0)}
        result = identities.audit(self.book, Model(), records, named, appearances, {}, positions,
                                  batch_size=1, limit=lambda: 2)
        self.assertEqual(result, {'a': 'b'})

    def test_form_audit_binds_merged_temporary_role_per_scene_and_checks_missing_transform(self):
        book = {'chapters': [{'paragraphs': [
            {'id': 'c1p1', 'text': '青鸟像小雀一样停在窗台。'},
            {'id': 'c1p2', 'text': '青鸟身躯瞬间变大，化作铺天盖地的巨鸟，冲进晨雾。'},
        ]}, {'paragraphs': [
            {'id': 'c2p1', 'text': '守门人认出了青鸟。那只巨鸟张开双翼，挡住整扇门。'},
            {'id': 'c2p2', 'text': '那只鸟变回小雀，停在他的肩头。'},
            {'id': 'c2p3', 'text': '他的呼喊被风声淹没，远处传来鸟鸣。'},
        ]}]}
        scenes = [dict(anchor=anchor, title=title, summary=title, cast=[role]) for anchor, title, role in [
            ('c1p1', '窗台', '青鸟'), ('c1p2', '巨鸟冲雾', '青鸟'), ('c2p1', '飞鸟挡门', '飞鸟'),
            ('c2p2', '落回肩头', '飞鸟'), ('c2p3', '听见鸟鸣', '飞鸟'),
        ]]
        scenes[0]['cast_versions'] = {'青鸟': '小雀'}
        scenes[1]['cast_notes'] = {'青鸟': {'cue': 'expands into a giant bird', 'anchor': 'c1p2'}}
        result = {'observations': [
            dict(name='青鸟', anchor='c1p1', aliases=[], appearance='青色小雀',
                 appearance_version={'name': '小雀', 'quote': '青鸟像小雀一样'}),
            dict(name='飞鸟', anchor='c2p1', aliases=[], appearance='大得挡住门的鸟', identity_kind='unnamed',
                 appearance_version={'name': '巨鸟', 'quote': '那只巨鸟张开双翼，挡住整扇门'}),
        ], 'scenes': scenes}

        class Model:
            def ask(self, system, payload, validate, **kwargs):
                if 'sources' in payload:
                    sid = next(sid for sid, row in payload['sources'].items() if row['name'] == '飞鸟')
                    tid = next(tid for tid, row in payload['named_targets'].items() if row['name'] == '青鸟')
                    assert payload['sources'][sid]['observed_forms'] == ['巨鸟']
                    return validate({'merges': [dict(source=sid, target=tid, anchor='c2p1', quote='守门人认出了青鸟')]})
                assert kwargs['diagnostic']['stage'] == 'appearance_audit'
                occurrences = payload['occurrences']
                assert {row['scene_anchor'] for row in occurrences.values()} == {'c1p2', 'c2p2', 'c2p3'}
                assert {row['character'] for row in occurrences.values()} == {'青鸟'}
                forms = {row['name']: vid for vid, row in payload['known_forms']['青鸟'].items()}
                answers = {'c1p2': ('巨鸟', '化作铺天盖地的巨鸟'), 'c2p1': ('巨鸟', '那只巨鸟张开双翼'),
                           'c2p2': ('小雀', '那只鸟变回小雀')}
                return validate({'forms': [dict(id=oid, form=forms[answers[row['scene_anchor']][0]],
                                                anchor=row['scene_anchor'], quote=answers[row['scene_anchor']][1])
                                           for oid, row in occurrences.items() if row['scene_anchor'] in answers]})

        evidence = identities.resolve(book, scenes, {'batch': result}, Model())
        self.assertEqual(list(evidence), ['青鸟'])
        self.assertTrue(all(scene['cast'] == ['青鸟'] for scene in scenes))
        card = {'name': '青鸟', 'traits': ['green sparrow'], 'default_appearance_name': '小雀',
                'appearance_version_aliases': {'小雀': '', '巨鸟': 'large'},
                'appearance_versions': {'large': {'name': '巨鸟形态', 'profile': {'traits': ['gigantic wings']}}}}
        cards = {'青鸟': card}
        self.assertTrue(app.finalize_scene_forms(scenes, cards))
        self.assertEqual([scene.get('cast_versions', {}).get('青鸟') for scene in scenes], ['', 'large', 'large', '', None])
        self.assertEqual(scenes[1]['cast_form_evidence']['青鸟']['anchor'], 'c1p2')
        self.assertIn('青鸟', scenes[4]['cast_form_fallback'])
        self.assertIn('gigantic wings', planner.card_appearance(planner.card_for_scene(scenes[1], '青鸟', '青鸟', cards)))
        app.set_scene_versions({'cards': cards}, scenes[4], {'青鸟': ''})
        self.assertNotIn('cast_form_fallback', scenes[4])
        self.assertEqual(scenes[4]['cast_versions'], {'青鸟': ''})

    def test_form_audit_discovers_new_form_and_rejects_a_misattributed_quote(self):
        book = {'chapters': [{'paragraphs': [
            {'id': 'c1p1', 'text': '阿青化作一条金色的龙。'},
            {'id': 'c1p2', 'text': '她变回人形。'},
        ]}]}
        scenes = [{'anchor': anchor, 'cast': ['阿青']} for anchor in ('c1p1', 'c1p2')]

        class Model:
            def ask(self, system, payload, validate, **kwargs):
                return validate({'forms': [dict(id='F1', form='new', name='金龙', description='gold dragon scales',
                                               anchor='c1p1', quote='化作一条金色的龙'),
                                           dict(id='F2', form='default', anchor='c1p2', quote='她穿上礼服')]})

        evidence = identities.resolve(book, scenes, {'batch': {'observations': []}}, Model())
        self.assertEqual(evidence['阿青']['observed_versions']['金龙']['evidence'][0]['anchor'], 'c1p1')
        self.assertEqual(scenes[0]['cast_versions'], {'阿青': '金龙'})
        self.assertIn('阿青', scenes[1]['cast_form_fallback'])

    def test_supplement_audits_saved_form_with_earlier_local_appearance_evidence(self):
        book = {'chapters': [{'paragraphs': [
            {'id': 'c1p1', 'text': '巨大的青鸟降落在众人面前。'},
            {'id': 'c1p2', 'text': '旅人纷纷走出山洞。'},
            {'id': 'c1p3', 'text': '乌云渐渐聚拢。'},
            {'id': 'c1p4', 'text': '风从山谷吹过。'},
            {'id': 'c1p5', 'text': '巨翼载着守卫穿过晨雾。'},
        ]}]}
        scenes = [{'anchor': 'c1p5', 'cast': ['巨翼'], 'title': '穿雾', 'summary': '守卫骑鸟穿雾'}]
        results = {'batch': {'observations': [dict(name='巨翼', identity_kind='unnamed', anchor='c1p1', aliases=[],
                                                  appearance='体型巨大的青鸟')]}}
        cards = {'青鸟': {'name': '青鸟', 'default_appearance_name': '小雀',
                       'appearance_versions': {'saved-giant': {'name': '巨鸟形态', 'profile': {'traits': ['huge wings']}}}}}

        class Model:
            def ask(self, system, payload, validate, **kwargs):
                if 'sources' in payload:
                    return validate({'merges': [dict(source='S01', target='T01', anchor='c1p1', quote='巨大的青鸟')]})
                self_occurrence = payload['occurrences']['F1']
                assert self_occurrence['character'] == '青鸟'
                assert 'c1p1' in self_occurrence['paragraph_ids']
                code = next(code for code, entry in payload['known_forms']['青鸟'].items() if entry['name'] == '巨鸟形态')
                return validate({'forms': [dict(id='F1', form=code, anchor='c1p1', quote='巨大的青鸟')]})

        evidence = identities.resolve(book, scenes, results, Model(), known_cards=cards)
        self.assertIn('青鸟', evidence)
        self.assertEqual(scenes[0]['cast_versions'], {'青鸟': 'saved-giant'})
        self.assertEqual(scenes[0]['cast_form_evidence']['青鸟']['anchor'], 'c1p1')

    def test_ordinary_scene_without_form_clues_uses_default_without_audit(self):
        book = {'chapters': [{'paragraphs': [{'id': 'c1p1', 'text': '飞鸟化作巨鹰。'}]},
                             {'paragraphs': [{'id': 'c2p1', 'text': '飞鸟敲响了门。'}]}]}
        scenes = [{'anchor': 'c1p1', 'cast': ['飞鸟'], 'cast_versions': {'飞鸟': '巨鹰'}},
                  {'anchor': 'c2p1', 'cast': ['飞鸟']}]
        row = dict(name='飞鸟', anchor='c1p1', aliases=[], appearance='巨鹰',
                   appearance_version={'name': '巨鹰', 'quote': '化作巨鹰'})
        results = {'batch': {'observations': [row]}}
        with patch.object(self.api, 'ask', side_effect=AssertionError('ordinary scene should not be audited')):
            identities.resolve(book, scenes, results, self.api)
        self.assertNotIn('cast_form_pending', scenes[1])
        self.assertNotIn('cast_versions', scenes[1])

    @patch.object(planner, "ANALYSIS_VERSION", 8)
    def test_form_continuity_resumes_across_batches_and_does_not_spread_a_flashback(self):
        chapters = [
            ('少年赫宇坐在台阶上。', '他拆开信封。'),
            ('他读到信的最后一行。', '他把信交给管家。'),
            ('多年后，成年赫宇再度进城。', '他推开城门。'),
            ('叙述回到童年，少年赫宇还住在旧宅。', '他跑去看花。'),
            ('回到进城后的主线。', '他沿街走去。'),
            ('另一段记忆浮现。', '赫宇回忆起旧事。'),
        ]
        book = {'chapters': [{'title': str(chapter), 'paragraphs': [
            {'id': f'c{chapter}p{paragraph}', 'text': text}
            for paragraph, text in enumerate(lines, 1)]}
            for chapter, lines in enumerate(chapters, 1)]}
        state = {'settings': dict(app.DEFAULTS, mode='chapter', target=1, analysis_batch_scene_limit=1)}
        requests = []

        class Model:
            def ask(self, system, payload, validate, **kwargs):
                if kwargs.get('diagnostic', {}).get('stage') == 'appearance_audit':
                    assert [item['scene_anchor'] for item in payload['occurrences'].values()] == ['c6p2']
                    return validate({'forms': []})
                chapter, = payload['chapters']
                number = chapter['number']
                requests.append(number)
                start, end = (row['id'] for row in chapter['paragraphs'])
                result = {'scenes': [dict(anchor=end, title='出场', summary='赫宇行动', cast=['赫宇'],
                                         kind='other', time_block=None)], 'observations': []}
                if number == 6:
                    return validate(result)
                if number in (1, 3, 4):
                    source, form = start, '成年' if number == 3 else '幼年'
                    result['observations'].append(dict(anchor=start, name='赫宇', appearance=form,
                                                       appearance_version=dict(name=form, quote=chapters[number - 1][0])))
                else:
                    prior, = payload['prior_characters']
                    if number == 2:
                        assert prior['appearance_versions'] == ['幼年']
                        assert prior['prior_form'] == {'name': '幼年', 'anchor': 'c1p1',
                                                       'quote': chapters[0][0], 'at_boundary': True}
                        form, source = '幼年', 'c1p1'
                    else:
                        assert prior['prior_form']['name'] == '幼年'
                        assert prior['form_history'][0]['anchor'] == 'c3p1'
                        form, source = '成年', 'c3p1'
                result['form_ranges'] = [dict(name='赫宇', form=form, source=source, **{'from': start, 'through': end})]
                return validate(result)

        model = Model()
        ask = model.ask

        def fail_second(*args, **kwargs):
            if args[1]['chapters'][0]['number'] == 2:
                raise ProviderError('interrupted')
            return ask(*args, **kwargs)

        with patch.object(model, 'ask', side_effect=fail_second):
            with self.assertRaisesRegex(ProviderError, 'interrupted'):
                app.extract_book(self.folder, state, book, model, None)
        results = app.extract_book(self.folder, state, book, model, None)
        self.assertEqual(requests, [1, 2, 3, 4, 5, 6])
        _, scenes = planner.select(book, results, state['settings'])
        evidence = identities.resolve(book, scenes, results, model)
        self.assertEqual(set(evidence['赫宇']['observed_versions']), {'幼年', '成年'})
        self.assertEqual([scene.get('cast_versions', {}).get('赫宇') for scene in scenes],
                         ['幼年', '幼年', '成年', '幼年', '成年', None])
        self.assertEqual(scenes[4]['cast_form_evidence']['赫宇']['anchor'], 'c3p1')
        self.assertEqual(scenes[5]['cast_form_fallback'], {'赫宇': True})

    def test_form_ranges_require_evidence_for_the_same_character_and_form(self):
        payload = self.analysis_payload()
        payload['scene_request']['appearance_versions'] = True
        payload['prior_characters'] = [{
            'name': '阿青', 'aliases': [], 'prior_form': {'name': '少年', 'anchor': 'c0p1', 'quote': '少年阿青'},
        }]
        rows = [
            dict(name='阿青', form='少年', source='c0p1', **{'from': 'c1p1', 'through': 'c1p1'}),
            dict(name='小林', form='少年', source='c0p1', **{'from': 'c1p1', 'through': 'c1p1'}),
            dict(name='阿青', form='成年', source='c0p1', **{'from': 'c1p1', 'through': 'c1p1'}),
            dict(name='阿青', form='少年', source='c0p1', **{'from': 'c1p1', 'through': 'c2p1'}),
        ]
        with patch('providers.request', return_value=response({'scenes': [], 'observations': [], 'form_ranges': rows})):
            result = planner.extract(self.api, payload)
        self.assertEqual([row['quote'] for row in result['form_ranges']], ['少年阿青'])

    def test_one_supported_form_is_saved_as_the_single_default(self):
        form = {'traits': ['short human silhouette'], 'colors': dict.fromkeys(planner.CARD_COLORS, 'not applicable'),
                'body_form': 'short human silhouette', 'form_kind': 'humanoid', 'clothing_policy': 'auto',
                'inferred': False, 'inferred_colors': []}
        row = {**form, 'default_appearance_name': '普通', 'default_appearance_sources': [],
               'appearance_versions': [{**form, 'name': '幼年', 'sources': ['幼年']}]}
        with patch('providers.request', return_value=response({'cards': {'赫宇': row}})):
            cards = planner.cards_for(self.api, {'赫宇': {'observed_versions': {'幼年': {'evidence': []}}}}, dict(app.DEFAULTS, translate_features=False))
        self.assertEqual(cards['赫宇']['default_appearance_name'], '幼年')
        self.assertEqual(cards['赫宇']['appearance_version_aliases'], {'幼年': ''})
        self.assertFalse(cards['赫宇']['appearance_versions'])
        group, = cards['赫宇']['form_groups'].values()
        self.assertEqual(list(group['forms']), [''])
        self.assertEqual(group['shared']['body_form'], form['body_form'])

    def log(self, name):
        return [json.loads(line) for line in (self.folder / name).read_text('utf8').splitlines()]

    def analysis_payload(self):
        return {'scene_request': {}, 'chapters': [{'number': 1, 'scene_group': 1, 'group_target': 3,
                              'paragraphs': self.book['chapters'][0]['paragraphs']}]}

    @patch('providers.request')
    def test_analysis_logs_bad_row_and_successful_retry(self, request):
        bad = {'scenes': ['c1p1'], 'observations': []}
        valid = {'scenes': [{'anchor': 'c1p1', 'title': '初遇', 'summary': '相遇', 'cast': [], 'kind': 'other',
                             'time_block': None}],
                 'observations': []}
        request.side_effect = [response(bad), response(valid)]
        payload = self.analysis_payload()
        result = planner.extract(self.api, payload, batch_number=2, batch_total=4)
        self.assertEqual(len(result['scenes']), 1)
        messages = request.call_args.args[1]['messages']
        self.assertEqual(json.loads(messages[1]['content']), dict(payload, scene_request={'batch_target': 3}))
        self.assertIn('Never return more than 3 scenes', messages[3]['content'])
        self.assertEqual(messages[2], {'role': 'assistant', 'content': json.dumps(bad, ensure_ascii=False)})
        self.assertIn('scenes[0] must be an object', messages[3]['content'])
        self.assertIn('Return the complete valid JSON object', messages[3]['content'])
        first, second = self.log(SCENE_RESPONSE_LOG)
        self.assertEqual(first['batch_id'], second['batch_id'])
        self.assertEqual([first['attempt'], second['attempt']], [1, 2])
        self.assertEqual((first['stage'], first['batch_number'], first['batch_total']), ('novel_analysis', 2, 4))
        self.assertEqual(first['chapter_numbers'], [1])
        self.assertEqual(first['scene_target'], 3)
        self.assertEqual(first['failure_stage'], 'validation')
        self.assertIn('scenes[0] must be an object', first['error'])
        self.assertEqual(json.loads(first['content']), bad)
        self.assertEqual(second['outcome'], 'success')
        self.assertNotIn('content', self.log(SCENE_ERROR_LOG)[0])

    @patch('providers.request')
    def test_truncated_analysis_retries_original_batch(self, request):
        truncated = {'choices': [{'message': {'content': '{"scenes": ['}, 'finish_reason': 'length'}]}
        valid = {'scenes': [], 'observations': []}
        request.side_effect = [truncated, response(valid)]
        payload = self.analysis_payload()
        result = planner.extract(self.api, payload)
        self.assertEqual(result['scenes'], [])
        messages = request.call_args.args[1]['messages']
        self.assertEqual(json.loads(messages[1]['content']), dict(payload, scene_request={'batch_target': 3}))
        self.assertIn('Never return more than 3 scenes', messages[3]['content'])
        self.assertEqual(messages[2], {'role': 'assistant', 'content': '{"scenes": ['})
        self.assertIn('Return the complete valid JSON object', messages[3]['content'])
        first, _ = self.log(SCENE_RESPONSE_LOG)
        self.assertEqual((first['finish_reason'], first['failure_stage']), ('length', 'completion_json'))

    @patch('providers.request')
    def test_analysis_retries_missing_cast_with_previous_reply_even_with_diagnostics_off(self, request):
        self.api.log_raw_scene_responses = False
        scene = {'anchor': 'c1p1', 'title': '初遇', 'summary': '相遇', 'kind': 'other', 'time_block': None}
        bad = {'scenes': [scene], 'observations': []}
        good = {'scenes': [{**scene, 'cast': ['阿青']}], 'observations': []}
        request.side_effect = [response(bad), response(good)]
        result = planner.extract(self.api, self.analysis_payload())
        self.assertEqual(result['scenes'][0]['cast'], ['阿青'])
        initial, retried = [call.args[1]['messages'] for call in request.call_args_list]
        self.assertEqual(retried[:2], initial)
        self.assertEqual(json.loads(retried[2]['content']), bad)
        self.assertIn('scenes[0] (c1p1) is missing required fields: cast', retried[3]['content'])
        self.assertFalse((self.folder / SCENE_RESPONSE_LOG).exists())

    @patch('providers.request')
    def test_analysis_accepts_missing_time_block_as_unknown(self, request):
        scene = {'anchor': 'c1p1', 'title': '初遇', 'summary': '相遇', 'cast': [], 'kind': 'other'}
        request.return_value = response({'scenes': [scene], 'observations': []})
        result = planner.extract(self.api, self.analysis_payload())
        self.assertIsNone(result['scenes'][0]['time_block'])
        self.assertEqual(request.call_count, 1)
        self.assertFalse(planner.same_time_block(result['scenes'][0], {}))

    @patch('providers.request')
    def test_supplement_request_error_logs_raw_only_when_enabled_and_redacts_key(self, request):
        self.api.key = 'private-key'
        payload = {**self.analysis_payload(), 'supplement': True}
        request.side_effect = ProviderError('HTTP 502 private-key', 502, response_body='upstream private-key')
        self.api.log_raw_scene_responses = False
        with self.assertRaises(ProviderError):
            planner.extract(self.api, payload)
        self.assertFalse((self.folder / SCENE_RESPONSE_LOG).exists())
        first, = self.log(SCENE_ERROR_LOG)
        self.assertEqual((first['stage'], first['outcome'], first['http_status']),
                         ('scene_supplement', 'request_failed', 502))
        self.assertNotIn('private-key', first['error'])
        self.assertNotIn('response_body', first)
        self.api.log_raw_scene_responses = True
        with self.assertRaises(ProviderError):
            planner.extract(self.api, payload)
        raw, = self.log(SCENE_RESPONSE_LOG)
        self.assertEqual(raw['response_body'], 'upstream [API Key]')

    @patch('providers.request')
    def test_character_card_errors_have_character_ids(self, request):
        request.return_value = response({'cards': {'阿青': {'traits': []}}})
        with self.assertRaisesRegex(ProviderError, 'inferred_colors'):
            planner.cards_for(self.api, {'阿青': {'name': '阿青'}}, {'guide': '', 'preferences': ''},
                              batch_number=1, batch_total=1)
        first, second = self.log(SCENE_ERROR_LOG)
        self.assertEqual(first['batch_id'], second['batch_id'])
        self.assertEqual((first['stage'], first['character_ids']), ('character_cards', ['阿青']))

    @patch('providers.build_opener')
    def test_incomplete_analysis_body_is_logged_as_transport_failure(self, build_opener):
        response = build_opener.return_value.open.return_value.__enter__.return_value
        response.status = 200
        response.read.side_effect = IncompleteRead(b'{"choices": [123')
        with self.assertRaisesRegex(ProviderError, 'IncompleteRead'):
            planner.extract(self.api, self.analysis_payload(), batch_number=1, batch_total=1)
        row, = self.log(SCENE_ERROR_LOG)
        self.assertEqual((row['outcome'], row['http_status'], row['transport_error']),
                         ('request_failed', 200, 'IncompleteRead'))
        self.assertTrue(row['response_truncated'])
        self.assertNotIn('response_body', row)
        self.assertEqual(self.log(SCENE_RESPONSE_LOG)[0]['response_body'], '{"choices": [123')

    def test_extraction_profiles_keep_quotes_but_not_previous_paragraph_ids(self):
        profiles = {}
        previous = {'observations': [{'name': '阿青', 'aliases': ['青姐'], 'anchor': 'c1p1',
                                      'identity_kind': 'named', 'narrates': True, 'identity_quote': '我叫阿青'}],
                    'scenes': [{'anchor': 'c1p2', 'cast': ['阿青', '小林']}]}
        identities.add_profiles(profiles, previous, {'c1p1': (1, 0), 'c1p2': (1, 1)})
        payload = {'chapters': [{'number': 2, 'title': '同行', **self.book['chapters'][1]}]}
        roster = identities.relevant_profiles(profiles, payload)
        request = planner.with_character_profiles(payload, roster, {})
        self.assertEqual(request['chapters'], payload['chapters'])
        self.assertEqual(request['prior_characters'], [
            {'name': '阿青', 'identity_kind': 'named', 'aliases': ['青姐'], 'last_chapter': 1,
             'narrated_before': True, 'identity_evidence': '我叫阿青'},
            {'name': '小林', 'identity_kind': 'named', 'aliases': [], 'last_chapter': 1,
             'narrated_before': False}])
        self.assertEqual(profiles['阿青']['anchors'], {'first': 'c1p1', 'latest': 'c1p2', 'narration': 'c1p1'})
        self.assertEqual(profiles['阿青']['identity_evidence']['anchor'], 'c1p1')
        self.assertNotIn('prior_characters', payload)
        self.assertEqual(planner.with_character_profiles(payload, roster, {'context_window': 1}), request)

    def test_profile_does_not_leak_chapter_id(self):
        profiles = {}
        identities.add_profiles(profiles, self.result, {'c1p1': (1, 0), 'c2p1': (2, 0)})
        self.assertEqual(set(profiles), {'作者 @c1', '阿青', '小林'})
        self.assertEqual(profiles['作者 @c1']['name'], '作者')
        self.assertNotIn('id', profiles['作者 @c1'])
        self.assertEqual(identities.character_name('甲 @c12', 1), '甲 @c12')

    @patch('providers.request')
    def test_original_group_conflicts_survive_cross_batch_deduplication(self, request):
        mask = {'group': 'custom', 'group_label': '面罩', 'prompt': '贴脸密封面罩'}
        goggles = {'group': 'custom', 'group_label': '护目镜', 'prompt': '宽框护目镜'}
        first_row = {'name': '阿青', 'anchor': 'c1p1', 'clothes': [mask]}
        second_row = {'name': '阿青', 'anchor': 'c2p1', 'clothes': [
            {**mask, 'group_conflicts': ['护目镜', ' 面罩 ', 'top', None]}, goggles]}
        request.side_effect = [response({'scenes': [], 'observations': [row]})
                               for row in (first_row, second_row)]

        first = planner.extract(self.api, self.analysis_payload())
        profiles = {}
        identities.add_profiles(profiles, first, {'c1p1': (1, 0)})
        second_payload = self.analysis_payload()
        second_payload['chapters'] = [{'number': 2, 'scene_group': 2, 'group_target': 3,
                                      'paragraphs': self.book['chapters'][1]['paragraphs']}]
        second_payload = planner.with_character_profiles(second_payload, list(profiles.values()), {})
        self.assertEqual(second_payload['prior_characters'][0]['custom_clothing_groups'], ['面罩'])
        instructions = request.call_args.args[1]['messages'][0]['content']
        self.assertIn('内裤、平角内裤等贴身衣物应单独分组', instructions)
        second = planner.extract(self.api, second_payload)

        scenes = [{'anchor': 'c2p1', 'cast': ['阿青']}]
        with patch.object(identities, 'audit', return_value={}):
            cards = identities.resolve(self.book, scenes, {'first': first, 'second': second}, self.api)
        original_mask, original_goggles = cards['阿青']['original_clothes']
        self.assertEqual(original_mask['anchor'], 'c1p1')
        self.assertEqual(original_mask['group_conflicts'], ['护目镜', 'top'])
        self.assertEqual(original_goggles['group_label'], '护目镜')

    @patch('providers.request')
    def test_retry_then_merge_and_preserve_scene_notes(self, request):
        messages = []

        def reply(url, body, *args, **kwargs):
            messages.append(list(body['messages']))
            data = json.loads(messages[-1][1]['content'])
            self.assertEqual(data['sources']['S01']['name'], '作者')
            self.assertEqual(data['sources']['S01']['scope'], 1)
            target = data['sources']['S02']['self_target']
            if len(messages) == 1:
                return response({'merges': [merge('作者 @c1', 'T99')]})
            if len(messages) == 2:
                return response({'merges': [merge('S02', target), merge('S01', target, quote='无此原文')]})
            return response({'merges': [merge('S02', target), merge('S01', target)]})

        request.side_effect = reply
        records = self.resolve()
        self.assertEqual(set(records), {'阿青', '小林'})
        self.assertEqual(self.scenes[0]['cast_notes'], {'阿青': {'cue': '微笑'}})
        self.assertEqual(records['阿青']['evidence'][0]['description'], '短发')
        self.assertEqual(len(messages), 3)
        self.assertIn("source='作者 @c1'", messages[1][-1]['content'])
        self.assertIn("target='T99'", messages[1][-1]['content'])
        self.assertIn('exact passage', messages[2][-1]['content'])
        self.assertNotIn('self-merge', messages[2][-1]['content'])
        raw = self.log(SCENE_RESPONSE_LOG)
        self.assertEqual([r['attempt'] for r in raw], [1, 2, 3])
        self.assertEqual(len({r['batch_id'] for r in raw}), 1)
        self.assertEqual(raw[-1]['stage'], 'identity_audit')
        self.assertEqual(raw[-1]['outcome'], 'success')
        self.assertEqual(raw[-1]['identity_map']['S01']['name'], '作者')
        self.assertEqual(len(self.log(SCENE_ERROR_LOG)), 2)

    @patch('providers.request')
    def test_self_matches_only_do_not_retry(self, request):
        def reply(url, body, *args, **kwargs):
            sources = json.loads(body['messages'][1]['content'])['sources']
            return response({'merges': [{'source': sid, 'target': row['self_target']}
                                        for sid, row in sources.items() if 'self_target' in row]})

        request.side_effect = reply
        self.assertEqual(set(self.resolve()), {'作者 @c1', '阿青', '小林'})
        self.assertEqual(request.call_count, 1)
        self.assertFalse((self.folder / SCENE_ERROR_LOG).exists())

    @patch('providers.request')
    def test_explicit_narrator_name_uses_global_record_before_audit(self, request):
        self.scenes[0].update(cast=['阿青'], cast_notes={'阿青': {'cue': '微笑'}})
        self.result['observations'][0]['name'] = '阿青'
        self.result['observations'].append(dict(name='阿青', identity_kind='named',
                                               anchor='c2p1', aliases=[], appearance='棕眼'))
        request.return_value = response({'merges': []})
        records = self.resolve()
        self.assertEqual(set(records), {'阿青', '小林'})
        self.assertEqual([e['description'] for e in records['阿青']['evidence']], ['短发', '棕眼'])
        sources = json.loads(request.call_args.args[1]['messages'][1]['content'])['sources']
        self.assertEqual(sum(s['name'] == '阿青' for s in sources.values()), 1)
        self.assertEqual(self.scenes[0]['cast_notes']['阿青']['cue'], '微笑')

    def test_narrator_match_requires_clear_identity(self):
        positions = {'a': (0, 0), 'b': (1, 0)}
        for name, kind, conflict, expected in [
            ('阿青', 'narrator', '', True), ('我', 'narrator', '', False),
            ('旁白', 'narrator', '', False), ('少女', 'unnamed', '', False),
            ('阿青', 'narrator', 'alias', False), ('阿青', 'narrator', 'same scene', False),
            ('阿青', 'narrator', 'no name', False)]:
            with self.subTest(name=name, kind=kind, conflict=conflict):
                local = name + ' @c1'
                cards = {name: dict(name=name), local: dict(name=name, scope=1)}
                observations = [dict(name=name, anchor='a', identity_kind=kind)]
                if conflict != 'no name':
                    observations.append(dict(name=name, anchor='b', identity_kind='named'))
                if conflict == 'alias':
                    observations.append(dict(name='小林', aliases=[name], anchor='b'))
                scenes = [{'cast': [name, local]}] if conflict == 'same scene' else []
                self.assertEqual(identities.narrator_matches(cards, scenes, observations, positions),
                                 {local: name} if expected else {})

    def test_ignore_self_match_before_and_after_real_merge(self):
        redundant = {'source': 'S03', 'target': 'T42'}
        result = identities.validate_merges(
            {'merges': [redundant, merge('S03', 'T01'), redundant]},
            {'S03': 'alias'}, {'T42': 'alias', 'T01': 'name'},
            {'c1p1': '我叫阿青。'}, {'c1p1': {'alias'}}, {'alias': ['c1p1']})
        self.assertEqual(result, {'alias': 'name'})

    @patch('providers.request')
    def test_three_failures_without_raw_logging(self, request):
        self.api.log_raw_scene_responses = False
        request.return_value = response({'merges': [merge(quote='无此原文')]})
        with self.assertRaisesRegex(ProviderError, 'exact passage'):
            self.resolve()
        self.assertEqual(request.call_count, 3)
        self.assertFalse((self.folder / SCENE_RESPONSE_LOG).exists())
        errors = self.log(SCENE_ERROR_LOG)
        self.assertEqual(len(errors), 3)
        for row in errors:
            self.assertNotIn('identity_map', row)
            self.assertNotIn('content', row)

    @patch('providers.request')
    def test_same_scene_cannot_merge(self, request):
        def reply(url, body, *args, **kwargs):
            sources = json.loads(body['messages'][1]['content'])['sources']
            self.assertIn(sources['S03']['self_target'], sources['S02']['seen_together'])
            self.assertIn('seen_together', body['messages'][0]['content'])
            return response({'merges': [merge('S02', sources['S03']['self_target'])]})

        request.side_effect = reply
        self.assertEqual(set(self.resolve()), {'作者 @c1', '阿青', '小林'})
        self.assertEqual(request.call_count, 1)
