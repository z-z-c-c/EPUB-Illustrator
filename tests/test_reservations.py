import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import providers


URL = 'https://example.invalid/chat/completions'
PENDING = {'error': 'Insufficient balance', 'code': 'insufficient_balance',
           'balanceBeforePendingReservations': 5.00701651, 'requiredBalance': 0.04132116,
           'availableBalance': 0.01487803, 'pendingReservationsBalance': 4.99213848,
           'reason': 'pending_reservations', 'retry_advice': 'wait_for_completion'}


def rejection(body, status=402, headers=None):
    raw = json.dumps(body).encode()
    with patch('providers.build_opener') as opener:
        opener.return_value.open.side_effect = HTTPError(URL, status, 'error', headers or {}, io.BytesIO(raw))
        try:
            providers.request(URL)
        except providers.ProviderError as error:
            return error
    raise AssertionError('expected rejection')


class ReservationTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.limit = providers._SceneRequestLimit(16, None)
        for mock in (patch('providers.monotonic', side_effect=lambda: self.now),
                     patch('providers.random.uniform', return_value=0),
                     patch.object(self.limit.condition, 'wait', side_effect=self.advance)):
            mock.start()
            self.addCleanup(mock.stop)

    def advance(self, timeout):
        self.now = self.limit.blocked_until

    def test_waits_for_settlement_and_capacity(self):
        limit = self.limit
        epoch = limit.acquire()
        for _ in range(7):
            limit.acquire()
        error = rejection({**PENDING, 'message': 'x' * 1200}, headers={'Retry-After': '9'})
        waits = []

        def wait(timeout):
            waits.append(self.now)
            self.assertEqual(limit.active, 8)
            self.assertEqual(limit.width, 8)
            if self.now == 0:
                self.assertIn('预占', limit.wait_message())
                self.advance(timeout)
            else:
                self.assertEqual(self.now, 9)
                limit.release(epoch, True)

        with patch.object(limit.condition, 'wait', side_effect=wait), patch(
                'providers.request', side_effect=[error, 'ok']) as send:
            self.assertEqual(limit.send(URL, {'request': 1}, ''), 'ok')
            self.assertEqual(send.call_args_list[0], send.call_args_list[1])
        self.assertEqual(waits, [0, 9])
        self.assertEqual(limit.active, 7)

    def test_real_or_unclassified_balance_failure_stops_immediately(self):
        for body in ({'code': 'insufficient_balance'}, {**PENDING, 'requiredBalance': 8},
                     {'error': 'pending_reservations'}, {**PENDING, 'code': 'billing_hard_limit_reached'}):
            limit = providers._SceneRequestLimit(8, None)
            with patch('providers.request', side_effect=rejection(body)) as send:
                with self.assertRaises(providers.ProviderError):
                    limit.send(URL, {}, '')
                self.assertEqual(send.call_count, 1)
                self.assertIsNotNone(limit.stopped)
                self.assertEqual(limit.active, 0)

    def test_bounded_retries(self):
        error = rejection({'error': {'balanceReason': 'pending_reservations'}})
        with patch('providers.request', side_effect=error) as send:
            with self.assertRaisesRegex(providers.ProviderError, '已重试 6 次'):
                self.limit.send(URL, {}, '')
            self.assertEqual(send.call_count, 7)
        self.assertEqual(self.now, 90)
        self.assertEqual(self.limit.width, 1)
        self.assertEqual(self.limit.active, 0)

    def test_429_has_separate_budget(self):
        rate = rejection({}, 429)
        with patch('providers.request', side_effect=[rate, rejection(PENDING), rate, 'ok']):
            self.assertEqual(self.limit.send(URL, {}, ''), 'ok')
        self.assertEqual(self.now, 5)

    def test_base_request_reduces_width_and_recovers_slowly(self):
        body = {'code': 'insufficient_balance', 'balanceReason': 'base_request',
                'availableBalance': 0.00576282, 'pendingReservationsBalance': 3.49985202,
                'requiredBalance': 0.17193528, 'estimatedOutputTokens': 256000}
        with patch('providers.request', side_effect=[rejection(body), 'ok']):
            self.assertEqual(self.limit.send(URL, {}, ''), 'ok')
        self.assertEqual(self.limit.width, 8)
        self.assertEqual(self.now, 2)
        for now, expected in [(61, 8), (62, 9), (91, 9), (92, 10)]:
            self.now = now
            for _ in range(50):
                self.limit.release(self.limit.acquire(), True)
            self.assertEqual(self.limit.width, expected)

    def test_amounts_must_explain_the_shortfall(self):
        values = {'code': 'insufficient_balance', 'available_balance': '0.01',
                  'pending_reservations_balance': '3', 'required_balance': '0.1'}
        self.assertTrue(rejection({'error': values}).pending_reservations)
        for held in ('0', '0.01', None, 'bad', 'Infinity'):
            self.assertFalse(rejection({**values, 'pending_reservations_balance': held}).pending_reservations)
        self.assertFalse(rejection({**values, 'balanceBeforePendingReservations': 0.05}).pending_reservations)

    def test_simultaneous_rejections_reduce_once(self):
        error = rejection(PENDING)
        calls = []
        def request(*args, **kwargs):
            calls.append(self.limit.width)
            if len(calls) == 1:
                self.limit.send(URL, {}, '')
                raise error
            if len(calls) == 2:
                raise error
            return 'ok'
        with patch('providers.request', side_effect=request):
            self.limit.send(URL, {}, '')
        self.assertEqual(calls, [16, 16, 8, 8])
        self.assertEqual(self.limit.active, 0)

    def test_cancel_during_settlement(self):
        def check():
            if self.limit.blocked_until:
                raise InterruptedError
        self.limit.check_cancel = check
        with patch('providers.request', side_effect=rejection(PENDING)) as send:
            with self.assertRaises(InterruptedError):
                self.limit.send(URL, {}, '')
            self.assertEqual(send.call_count, 1)
        self.assertEqual(self.limit.active, 0)


class PromptOutputTests(unittest.TestCase):
    def setUp(self):
        self.api = providers.TextAPI({'api_url': 'https://example.invalid', 'api_model': 'test'}, '')
        self.ok = {'choices': [{'finish_reason': 'stop', 'message': {'content': '{"prompts":{"s":"ok"}}'}}]}

    def test_automatic_ceiling_and_manual_setting(self):
        self.assertEqual(self.api.scene_limit.maximum, 32)
        manual = providers.TextAPI({'api_url': 'https://example.invalid', 'api_model': 'test',
                                    'prompt_concurrency_mode': 'manual', 'prompt_concurrency': 50}, '')
        self.assertEqual(manual.scene_limit.parallelism(), 50)

    def test_limit_grows_only_for_truncated_batch(self):
        with patch('providers.request', side_effect=[
                {'choices': [{'finish_reason': 'length'}]}, self.ok, self.ok, self.ok]) as send:
            for _ in range(2):
                result = self.api.ask_scene_prompts('test', {'scenes': {'s': {}}}, lambda _, value: value)
                self.assertEqual(result, {'s': 'ok'})
            self.api._complete([], 120)
        self.assertEqual([call.args[1].get('max_tokens') for call in send.call_args_list],
                         [8192, 16384, 8192, None])

    def test_output_limit_uses_the_pending_scene_count(self):
        scenes = {key: {'cast_count': 4} for key in ('s', 't', 'u')}
        remaining = {'choices': [{'finish_reason': 'stop', 'message': {'content': '{"prompts":{"t":"ok","u":"ok"}}'}}]}
        with patch('providers.request', side_effect=[self.ok, {'choices': [{'finish_reason': 'length'}]}, remaining]) as send:
            result = self.api.ask_scene_prompts('test', {'scenes': scenes}, lambda _, value: value)
        self.assertEqual(set(result), set(scenes))
        self.assertEqual([call.args[1]['max_tokens'] for call in send.call_args_list], [16384, 12288, 24576])

    def test_retry_rewrites_only_incomplete_time_blocks_and_unrelated_failures(self):
        scenes = {key: {'time_block': block} for key, block in
                  [('a', 't1'), ('b', 't1'), ('c', 't2'), ('d', None), ('e', None)]}
        replies = [{'a': 'old', 'b': 'invalid', 'c': 'saved', 'd': 'independent'},
                   {'a': 'new', 'b': 'matching', 'e': 'retried'}]

        def validate(key, value):
            if value == 'invalid':
                raise ValueError('invalid clothing')
            return value

        responses = [{'choices': [{'message': {'content': json.dumps({'prompts': row})}}]} for row in replies]
        with patch('providers.request', side_effect=responses) as send:
            result = self.api.ask_scene_prompts('test', {'scenes': scenes}, validate)
        self.assertEqual(result, dict(a='new', b='matching', c='saved', d='independent', e='retried'))
        retry = send.call_args_list[1].args[1]['messages']
        self.assertEqual([m['role'] for m in retry], ['system', 'user'])
        payload = json.loads(retry[1]['content'])
        self.assertEqual(list(payload['scenes']), ['a', 'b', 'e'])
        self.assertIn('invalid clothing', payload['retry_errors'])
        self.assertEqual(send.call_args_list[1].args[1]['max_tokens'], 16384)

    def test_incomplete_block_never_combines_attempts_or_leaks_partial_results(self):
        scenes = {'a': {'time_block': 't1'}, 'b': {'time_block': 't1'}, 's': {'time_block': 't2'}}
        responses = [{'choices': [{'message': {'content': json.dumps({'prompts': row})}}]}
                     for row in [{'a': 'first', 's': 'saved'}, {'b': 'second'}, {'a': 'third'}]]
        for last in (responses[-1], providers.ProviderError('HTTP 502', 502)):
            with patch('providers.request', side_effect=[*responses[:2], last]) as send:
                with self.assertRaises(providers.ScenePromptError) as caught:
                    self.api.ask_scene_prompts('test', {'scenes': scenes}, lambda _, value: value)
            self.assertEqual(caught.exception.results, {'s': 'saved'})
            self.assertEqual(caught.exception.scene_ids, ['a', 'b'])
            for call in send.call_args_list[1:]:
                self.assertEqual(list(json.loads(call.args[1]['messages'][1]['content'])['scenes']), ['a', 'b'])

    def test_custom_base_and_per_scene_limit_double_after_each_truncation(self):
        api = providers.TextAPI({'api_url': 'https://example.invalid', 'api_model': 'test',
                                 'scene_output_base_tokens': 512, 'scene_output_tokens_per_scene': 3072}, '')
        truncated = {'choices': [{'finish_reason': 'length'}]}
        complete = {'choices': [{'finish_reason': 'stop', 'message': {'content': '{"prompts":{"s":"ok","t":"ok"}}'}}]}
        with patch('providers.request', side_effect=[truncated, truncated, complete]) as send:
            result = api.ask_scene_prompts('test', {'scenes': {'s': {}, 't': {}}}, lambda _, value: value)
        self.assertEqual(result, {'s': 'ok', 't': 'ok'})
        self.assertEqual([call.args[1]['max_tokens'] for call in send.call_args_list], [6656, 13312, 26624])

    def test_disabled_output_limit_omits_token_cap_even_after_truncation(self):
        api = providers.TextAPI({'api_url': 'https://example.invalid', 'api_model': 'test',
                                 'limit_scene_output': False}, '')
        truncated = {'choices': [{'finish_reason': 'length'}]}
        with patch('providers.request', side_effect=[truncated, self.ok]) as send:
            result = api.ask_scene_prompts('test', {'scenes': {'s': {}}}, lambda _, value: value)
        self.assertEqual(result, {'s': 'ok'})
        self.assertEqual(send.call_count, 2)
        for call in send.call_args_list:
            self.assertTrue({'max_tokens', 'max_completion_tokens'}.isdisjoint(call.args[1]))

    def test_keep_limit_on_compatibility_retries(self):
        with patch('providers.request', side_effect=[
                providers.ProviderError('use max_completion_tokens instead of max_tokens', 400),
                providers.ProviderError('response_format unsupported', 422), self.ok, self.ok]) as send:
            for _ in range(2):
                self.api._complete([], 120, scene_prompt=True)
        first, second, third, fourth = [call.args[1] for call in send.call_args_list]
        self.assertEqual(first['max_tokens'], 8192)
        for body in (second, third, fourth):
            self.assertNotIn('max_tokens', body)
            self.assertEqual(body['max_completion_tokens'], 8192)
        self.assertNotIn('response_format', third)
