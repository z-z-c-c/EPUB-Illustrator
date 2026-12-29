import json
from contextlib import ExitStack
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request, urlopen

import app
import scoring_client


class ShadowTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.release = stack.enter_context(patch.object(app.ComfyAPI, 'release_if_idle', return_value=True))
        self.unload = stack.enter_context(patch.object(scoring_client, 'unload'))
        stack.enter_context(patch.object(app.time, 'sleep'))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / ('a' * 32)
        (self.folder / 'images').mkdir(parents=True)
        self.scene = dict(id='s', title='scene', active=True, skipped=False, selected='0', candidates=[
            dict(id=str(i), file=str(i)*32 + '.png', status='done') for i in range(3)])
        self.state = dict(settings={}, scenes=[self.scene], status='ready')
        app.save(self.folder, self.state)

    def test_single_new_candidate_skips_auto_score_only(self):
        self.scene['card_revision'] = 1
        self.scene['candidates'][-1]['card_revision'] = 1
        app.save(self.folder, self.state)
        with patch.object(scoring_client, 'score', return_value=.6) as score:
            app.review_hq(self.folder, self.state, None)
            score.assert_not_called()
            self.release.assert_not_called()
            self.unload.assert_not_called()
            app.fill_hq(self.folder)
            score.assert_called_once()

    def test_rerender_can_skip_auto_scoring_and_still_allow_manual_scoring(self):
        self.state.update(operation='rerender', rerender_ids=['s'], rerender_score=False)
        self.scene['candidates'][0]['hq'] = .9
        app.save(self.folder, self.state)
        with patch.object(scoring_client, 'score', return_value=.6) as score:
            app.review_hq(self.folder, app.read(self.folder), None)
            score.assert_not_called()
            self.release.assert_not_called()
            self.unload.assert_not_called()
            self.assertEqual(app.read(self.folder)['scenes'][0]['candidates'][0]['hq'], .9)
            app.fill_hq(self.folder)
            self.assertEqual(score.call_count, 2)

    def test_select_and_cache(self):
        with patch.object(scoring_client, 'score', side_effect=[0, .4, .8]) as call:
            app.review_hq(self.folder, self.state, None)
            state = app.read(self.folder)
            self.assertEqual(state['scenes'][0]['selected'], '2')
            app.review_hq(self.folder, state, None)
            self.assertEqual(call.call_count, 3)
        self.release.assert_called_once()
        self.unload.assert_called_once_with(scoring_client.DEFAULT_URL)

    def test_independent_unload_switches(self):
        self.state['settings'].update(unload_comfy=False)
        with patch.object(scoring_client, 'score', return_value=.4):
            app.review_hq(self.folder, self.state, None)
        self.release.assert_not_called()
        self.unload.assert_called_once()
        self.state['settings'].update(unload_comfy=True, unload_scorer=False)
        self.scene['candidates'][0].pop('hq')
        app.save(self.folder, self.state)
        with patch.object(scoring_client, 'score', return_value=.5):
            app.fill_hq(self.folder)
        self.release.assert_called_once()
        self.unload.assert_called_once()

    def test_unload_failure_preserves_scores(self):
        self.unload.side_effect = scoring_client.Unavailable('unsupported')
        self.release.side_effect = app.ProviderError('offline')
        with patch.object(scoring_client, 'score', return_value=.5):
            reply = app.fill_hq(self.folder)
        self.assertEqual(len(reply['scores']), 3)
        self.assertIn('unsupported', reply['warning'])
        self.assertIn('offline', reply['warning'])
        self.assertEqual(app.read(self.folder)['scenes'][0]['candidates'][0]['hq'], .5)

    def test_cancel_after_first_score(self):
        with patch.object(scoring_client, 'score', side_effect=[.4, app.TaskCancelled()]):
            with self.assertRaises(app.TaskCancelled):
                app.review_hq(self.folder, self.state, None)
        self.unload.assert_called_once()

    def test_manual_lock_and_old_revision(self):
        self.scene.update(card_revision=1, manual_selection=True)
        for c in self.scene['candidates'][1:]:
            c['card_revision'] = 1
        self.scene['candidates'][0]['hq'] = 1
        with patch.object(scoring_client, 'score', side_effect=[.5, .8]):
            app.review_hq(self.folder, self.state, None)
        self.assertEqual(self.scene['selected'], '0')
        self.assertEqual(app.hq_winner(self.scene)['id'], '2')
        self.assertEqual(app.apply_hq(self.state), 0)

    def test_service_outage_preserves_selection(self):
        with patch.object(scoring_client, 'score', side_effect=[.9, scoring_client.Unavailable('offline')]):
            app.review_hq(self.folder, self.state, None)
        self.unload.assert_called_once()
        self.assertIn('offline', self.state['hq_warning'])
        self.assertEqual(self.scene['selected'], '0')
        self.assertIsNone(app.hq_winner(self.scene))
        with patch.object(scoring_client, 'score', side_effect=[.8, .99]):
            app.fill_hq(self.folder)
        state = app.read(self.folder)
        self.assertNotIn('hq_warning', state)
        self.assertEqual(state['scenes'][0]['selected'], '0')
        self.assertEqual(app.apply_hq(state), 1)

    def test_ties_skips_and_quota(self):
        for c in self.scene['candidates']:
            c['hq'] = .7
        self.scene['selected'] = '2'
        self.assertEqual(app.hq_winner(self.scene)['id'], '2')
        self.scene.update(skipped=True)
        self.scene['candidates'][1]['hq'] = .9
        self.assertEqual(app.apply_hq(self.state), 0)
        self.scene.update(selected=None, skipped=False)
        self.assertEqual(app.apply_hq(self.state), 0)

    def test_invalid_responses_and_paths(self):
        for value in [True, '1', -1, None, float('nan'), 1.1]:
            self.assertFalse(scoring_client.valid(value))
        with self.assertRaises(scoring_client.Unavailable):
            scoring_client.score(self.folder, '../project.json')
        name = '1'*32 + '.png'
        (self.folder / 'images' / name).write_bytes(b'image')
        with patch.object(scoring_client, 'HTTPConnection') as client:
            response = client.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"model":"another","score":9}'
            with self.assertRaises(scoring_client.Unavailable):
                scoring_client.score(self.folder, name)
            self.assertEqual(client.return_value.request.call_args.args[2], b'image')

    def test_scoring_defaults_and_addresses(self):
        url = 'http://192.168.1.20:8782/v1'
        settings = app.clean_settings(dict(api_model='test', hq_url=url + '/score/', hq_enabled=False))
        with patch.object(app, 'DATA', self.folder.parent):
            app.remember_defaults(settings)
            self.assertEqual(app.hq_config(app.load_defaults()), dict(hq_url=url, hq_enabled=False, unload_comfy=True, unload_scorer=True))
        for invalid in ['https://example.com', 'http://127.0.0.1:0', 'http://user@localhost',
                        'http://169.254.169.254', 'file:///tmp', 'http://localhost/?key=a']:
            with self.assertRaises(ValueError):
                scoring_client.normalize(invalid)

    def test_switch_and_disable(self):
        candidate = self.scene['candidates'][0]
        candidate['hq'] = .6
        app.change_hq(self.state, dict(hq_enabled=False))
        with patch.object(scoring_client, 'score') as score:
            app.review_hq(self.folder, self.state, None)
            score.assert_not_called()
        self.release.assert_not_called()
        self.unload.assert_not_called()
        self.assertEqual(candidate['hq'], .6)
        app.change_hq(self.state, dict(hq_enabled=True, hq_url='http://localhost:9999'))
        self.assertNotIn('hq', candidate)
        candidate['hq'] = .1
        app.change_hq(self.state, dict(hq_url=scoring_client.DEFAULT_URL))
        self.assertEqual(candidate['hq'], .6)
        self.assertEqual(self.scene['selected'], '0')

    def test_lazy_service_health(self):
        info = dict(model='Aesthetic-Shadow-V2', state='sleeping')
        with patch.object(scoring_client, 'call', return_value=info):
            self.assertTrue(scoring_client.health('http://127.0.0.1:9932')['ready'])
            info['ready'] = False
            with self.assertRaises(scoring_client.Unavailable):
                scoring_client.health('http://127.0.0.1:9932')

    def test_generic_service(self):
        name = '1'*32 + '.png'
        (self.folder / 'images' / name).write_bytes(b'image')
        with patch.object(scoring_client, 'HTTPConnection') as client:
            response = client.return_value.getresponse.return_value
            response.status = 200
            response.read.side_effect = [b'{"model":"custom","ready":true}', b'{"score":0.65}']
            url = 'http://localhost:9988/v1'
            self.assertEqual(scoring_client.health(url)['model'], 'custom')
            client.return_value.request.assert_called_once_with('GET', '/v1/health')
            self.assertEqual(scoring_client.score(self.folder, name, url), .65)
            client.return_value.request.assert_called_with('POST', '/v1/score', b'image', {'Content-Type': 'image/png'})

    def test_http_fill_and_apply(self):
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        def post(action, **values):
            url = f'http://127.0.0.1:{server.server_port}/api/projects/{self.folder.name}/{action}'
            req = Request(url, json.dumps(values).encode(), {'Content-Type': 'application/json'})
            with urlopen(req, timeout=5) as res:
                return json.load(res)

        with patch.object(app, 'DATA', self.folder.parent), patch.object(scoring_client, 'score', side_effect=[.2,.5,.1]):
            url = 'http://localhost:8888'
            with patch.object(scoring_client, 'health', return_value={'model': 'test', 'ready': True}):
                self.assertTrue(post('hq-test', hq_url=url)['ready'])
                self.assertEqual(app.read(self.folder)['settings'], {})
            self.assertEqual(post('hq-settings', hq_url=url + '/')['hq_url'], url)
            self.assertEqual(app.read(self.folder)['settings']['hq_url'], url)
            self.assertEqual(len(post('hq')['scores']), 3)
            self.assertEqual(post('apply-hq')['changed'], 1)
            self.assertEqual(app.read(self.folder)['scenes'][0]['selected'], '1')


class ReleaseTests(unittest.TestCase):
    def test_release_only_if_known_idle(self):
        comfy = app.ComfyAPI(dict(comfy_url='http://127.0.0.1:8188'))
        with patch('providers.request') as request:
            for running, pending in [([1], []), ([], [1]), ([], [])]:
                request.reset_mock()
                request.return_value = dict(queue_running=running, queue_pending=pending)
                idle = not (running or pending)
                self.assertEqual(comfy.release_if_idle(), idle)
                self.assertEqual(request.call_count, 2 if idle else 1)
            self.assertEqual(request.call_args.args, (comfy.url + '/free',
                                                      dict(unload_models=True, free_memory=True)))
            request.reset_mock()
            request.return_value = {}
            with self.assertRaises(app.ProviderError):
                comfy.release_if_idle()
            request.assert_called_once()

    def test_unload_endpoint(self):
        with patch.object(scoring_client, 'HTTPConnection') as client:
            response = client.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"unloaded":true}'
            scoring_client.unload('http://localhost:9932/v1')
            client.return_value.request.assert_called_once_with('POST', '/v1/unload', b'')
