import copy
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import app


class ReadyCardsTest(unittest.TestCase):
    def test_single_form_wardrobe_edit_marks_only_affected_scenes(self):
        state = dict(settings=dict(app.DEFAULTS, allow_appearance_versions=False),
                     cards={'alice': dict(name='Alice', traits=['black hair'])},
                     scenes=[dict(id='one', active=True, cast=['alice'], looks={'alice': {}}),
                             dict(id='two', active=True, cast=[])])
        handler = object.__new__(app.Handler)
        closet = dict(app.wardrobe.empty_closet(), enabled=True, items=[
            dict(id='a' * 32, group='top', prompt='green shirt', source='user')])
        changes = {'alice': dict(tag='', traits=['black hair'], wardrobe=closet)}
        affected = app.tree_scenes.affected_scenes(state, changes, handler.edit_cards)
        self.assertEqual(affected, ['one'])
        self.assertEqual(state['cards']['alice']['wardrobe']['items'][0]['prompt'], 'green shirt')
        self.assertNotIn('alice', state['scenes'][0]['looks'])
        self.assertNotIn('form_tree', state['cards']['alice'])

    def test_save_then_rerender_one_scene(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(app, 'DATA', Path(tmp)):
            state = app.create_project(b'Chapter one.', settings={'translate_features': False}, source_format='txt')
            folder = app.DATA / state['id']
            state.update(status='ready', operation='render_initial',
                         cards={'a': {'name': 'Alice', 'traits': ['blue hair']}},
                         exports=[{'filename': 'original-result.epub'}])
            for key in ('one', 'two'):
                state['scenes'].append(dict(id=key, cast=['a'], active=True, skipped=False,
                                             positive='room', negative='', selected=key,
                                             people={'a': dict(position='center', action='standing')},
                                             candidates=[dict(id=key, status='done', positive='blue hair')]))
            app.save(folder, state)
            self.assertTrue(app.summary(state)['can_edit_cards'])
            self.assertFalse(app.summary(state)['can_edit_paused_cards'])
            with app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                conn = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                try:
                    payload = {'cards': {'a': {'tag': '#alice', 'traits': ['green hair']}}}
                    conn.request('POST', '/api/projects/' + state['id'] + '/cards',
                                 json.dumps(payload), {'Content-Type': 'application/json'})
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200, response.read())
                finally:
                    conn.close()
                    server.shutdown()
                    thread.join()
            saved = app.read(folder)
            for field in ('status', 'exports', 'scenes'):
                self.assertEqual(saved[field], state[field])
            original = copy.deepcopy(saved['scenes'])
            with patch.object(app, 'ComfyAPI'), patch.object(app, 'start'):
                app.Handler.rerender(object.__new__(app.Handler), folder, saved,
                                     {'ids': ['one'], 'count': 1}, '')
            first, second = saved['scenes']
            self.assertEqual(second, original[1])
            self.assertEqual(first['candidates'][:-1], original[0]['candidates'])
            self.assertIn('#alice, green hair', first['candidates'][-1]['positive'])

    def test_card_redraw_and_latest_batch_selection(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(app, 'DATA', Path(tmp)):
            state = app.create_project(b'Chapter one.', settings={'candidate_count': 2, 'translate_features': False}, source_format='txt')
            folder = app.DATA / state['id']
            state.update(status='ready', operation='idle',
                         cards={k: dict(name=k, traits=['blue hair']) for k in 'abc'})
            for key, cast in [('both', 'ab'), ('skip', 'a'), ('other', 'c'), ('inactive', 'b')]:
                state['scenes'].append(dict(id=key, title=key, cast=list(cast), active=key != 'inactive',
                                             skipped=key == 'skip', positive='room', negative='', selected='old',
                                             manual_selection=True,
                                             people={k: dict(position='center', action='standing') for k in cast},
                                             candidates=[dict(id='old', status='done', file='old.png', hq=.99)]))
            app.save(folder, state)
            with app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler) as server, \
                    patch.object(app, 'ComfyAPI'), patch.object(app, 'start', side_effect=lambda f,s,k: app.save(f,s)) as start:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    payload = {'cards': {k: {'tag': '', 'traits': ['red hair']} for k in 'ab'},
                               'redraw_changes': True}
                    for expected in (1, 0):
                        conn = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                        conn.request('POST', '/api/projects/' + state['id'] + '/cards',
                                     json.dumps(payload), {'Content-Type': 'application/json'})
                        response = conn.getresponse()
                        result = json.loads(response.read())
                        conn.close()
                        self.assertEqual(result['redraw_count'], expected)
                    start.assert_called_once()
                finally:
                    server.shutdown()
                    thread.join()
            saved = app.read(folder)
            self.assertEqual(saved['rerender_ids'], ['both'])
            self.assertEqual(saved['scenes'][1:], state['scenes'][1:])
            scene = saved['scenes'][0]
            old, first, best = scene['candidates']
            self.assertEqual(first['positive'].count('red hair'), 2)
            app.select_image(folder, saved, scene)
            self.assertEqual(scene['selected'], old['id'])
            self.assertTrue(scene['manual_selection'])
            first.update(status='done', file='first.png')
            app.select_image(folder, saved, scene)
            self.assertEqual(scene['selected'], first['id'])
            self.assertFalse(scene.get('manual_selection'))
            best.update(status='done', file='best.png')
            scores = {'first.png': .45, 'best.png': .72}
            app.review_scenes(folder, saved, [scene], None, scores.__getitem__, [])
            self.assertEqual(scene['selected'], best['id'])
            scene['selected'] = old['id']
            self.assertEqual(app.apply_hq(saved), 1)
            self.assertEqual(scene['selected'], best['id'])
            for scope, score in [('batch', False), ('scene', True)]:
                with patch.object(app, 'ComfyAPI'), patch.object(app, 'start'):
                    app.Handler.rerender(object.__new__(app.Handler), folder, saved,
                                         {'scope': scope, 'ids': ['both'], 'count': 1, 'score': score}, '')
                self.assertIs(saved['rerender_score'], score)
                self.assertIsNone(app.hq_winner(scene))
                latest = scene['candidates'][-1]
                latest.update(status='done', file='latest.png', hq=.1)
                self.assertEqual(app.hq_winner(scene)['id'], latest['id'])
