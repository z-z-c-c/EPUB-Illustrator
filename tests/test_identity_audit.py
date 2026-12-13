import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def log(self, name):
        return [json.loads(line) for line in (self.folder / name).read_text('utf8').splitlines()]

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
        self.assertEqual(planner.with_character_profiles(payload, roster, {'context_window': 1}), payload)

    def test_profile_does_not_leak_chapter_id(self):
        profiles = {}
        identities.add_profiles(profiles, self.result, {'c1p1': (1, 0), 'c2p1': (2, 0)})
        self.assertEqual(set(profiles), {'作者 @c1', '阿青', '小林'})
        self.assertEqual(profiles['作者 @c1']['name'], '作者')
        self.assertNotIn('id', profiles['作者 @c1'])
        self.assertEqual(identities.character_name('甲 @c12', 1), '甲 @c12')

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
                return response({'merges': [merge('S02', target)]})
            return response({'merges': [merge('S01', target)]})

        request.side_effect = reply
        records = self.resolve()
        self.assertEqual(set(records), {'阿青', '小林'})
        self.assertEqual(self.scenes[0]['cast_notes'], {'阿青': {'cue': '微笑'}})
        self.assertEqual(records['阿青']['evidence'][0]['description'], '短发')
        self.assertEqual(len(messages), 3)
        self.assertIn("source='作者 @c1'", messages[1][-1]['content'])
        self.assertIn("target='T99'", messages[1][-1]['content'])
        self.assertIn('self-merge', messages[2][-1]['content'])
        raw = self.log(SCENE_RESPONSE_LOG)
        self.assertEqual([r['attempt'] for r in raw], [1, 2, 3])
        self.assertEqual(len({r['batch_id'] for r in raw}), 1)
        self.assertEqual(raw[-1]['stage'], 'identity_audit')
        self.assertEqual(raw[-1]['outcome'], 'success')
        self.assertEqual(raw[-1]['identity_map']['S01']['name'], '作者')
        self.assertEqual(len(self.log(SCENE_ERROR_LOG)), 2)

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
            return response({'merges': [merge('S02', sources['S03']['self_target'])]})

        request.side_effect = reply
        self.assertEqual(set(self.resolve()), {'作者 @c1', '阿青', '小林'})
        self.assertEqual(request.call_count, 1)
