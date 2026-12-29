import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import providers


def manual(count):
    return {'prompt_concurrency_mode': 'manual', 'prompt_concurrency': count}


class LiveConcurrencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.job = app.JobStop()
        self.limit = self.job.scene_limit = providers._SceneRequestLimit(1, None)
        self.state = dict(id=self.folder.name, status='running', settings=manual(1))
        app.JOBS[self.folder.name] = self.job
        self.addCleanup(app.JOBS.pop, self.folder.name, None)
        app.save(self.folder, self.state)

    def change(self, body):
        return app.change_running_concurrency(self.folder, app.read(self.folder), body)

    def test_live_raise_during_generation(self):
        started = threading.Event()
        second = threading.Event()
        finish = threading.Event()
        calls = []

        def choose(api, scenes, *args):
            calls.append(scenes)
            (second if len(calls) > 1 else started).set()
            finish.wait(5)
            return {s['id']: {'positive': 'drawing'} for s in scenes}

        scenes = [dict(id=str(i), chapter=1, anchor=f'c1p{i}') for i in range(8)]
        self.state.update(cards={}, scenes=scenes)
        with patch.object(app.planner, 'choose_prompts', side_effect=choose):
            thread = threading.Thread(target=app.write_scene_prompts,
                                      args=(self.folder, self.state, {}, self.job, scenes))
            thread.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertFalse(second.is_set())
                self.change(manual(2))
                self.assertTrue(second.wait(3))
            finally:
                finish.set()
                thread.join(5)
        saved = app.read(self.folder)
        self.assertEqual(saved['settings'], manual(2))
        self.assertTrue(all(s.get('positive') for s in saved['scenes']))

    def test_reduce_waits_for_inflight_requests(self):
        self.change(manual(2))
        epoch = self.limit.acquire()
        self.limit.acquire()
        self.change(manual(1))
        self.assertEqual(self.limit.active, 2)
        with patch.object(self.limit.condition, 'wait', side_effect=lambda **kw: self.limit.release(epoch, True)) as wait:
            self.limit.acquire()
        self.assertEqual(wait.call_count, 2)
        self.assertEqual(self.limit.active, 1)

    def test_card_concurrency_can_increase_while_the_first_batch_is_running(self):
        started, second, finish = (threading.Event() for _ in range(3))
        self.state.update(stage='character_cards', cards={}, scenes=[])
        self.state['settings'].update(card_concurrency=1, cards_per_batch=1)
        evidence = {'a': {}, 'b': {}}

        def generate(api, entries, settings, *, batch_number, **kwargs):
            (started if batch_number == 1 else second).set()
            finish.wait(5)
            return entries

        with patch.object(app.planner, 'cards_for', side_effect=generate):
            thread = threading.Thread(target=app.collect_character_cards,
                                      args=(self.folder, self.state, None, self.job, evidence))
            thread.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertFalse(second.is_set())
                with self.assertRaisesRegex(ValueError, '阶段'):
                    self.change({'stage': 'identity_audit', 'identity_concurrency': 2})
                self.change({'stage': 'character_cards', 'card_concurrency': 2})
                self.assertTrue(second.wait(3))
            finally:
                finish.set()
                thread.join(5)
        saved = app.read(self.folder)
        self.assertEqual(saved['settings']['card_concurrency'], 2)
        self.assertEqual(saved['cards'], evidence)

    def test_identity_concurrency_preserves_settings_from_other_stages(self):
        self.change(manual(6))
        self.state['stage'] = 'identity_audit'
        app.save(self.folder, self.state)
        self.change({'stage': 'identity_audit', 'identity_concurrency': 3})
        app.save(self.folder, self.state)
        self.assertEqual(app.read(self.folder)['settings'], {**manual(6), 'identity_concurrency': 3})

    def test_cooldown_and_auto_switch(self):
        self.limit.grow_after = providers.monotonic() + 60
        self.change(manual(100))
        self.assertEqual(self.limit.width, 1)
        self.assertEqual(self.limit.maximum, 100)
        self.change({'prompt_concurrency_mode': 'auto'})
        self.assertEqual(self.limit.maximum, providers.AUTO_PROMPT_MAX)
        self.assertEqual(self.limit.width, 1)

    def test_queued_and_validation(self):
        self.job.scene_limit = None
        self.state['status'] = 'queued'
        app.save(self.folder, self.state)
        self.change(manual(7))
        for value in (True, 0, 257, '2'):
            with self.assertRaises(ValueError):
                self.change(manual(value))
        self.job.set()
        with self.assertRaises(ValueError):
            self.change(manual(4))
        self.assertEqual(app.read(self.folder)['settings'], manual(7))
