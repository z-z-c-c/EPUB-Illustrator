import threading
import time
import unittest
from http.client import HTTPConnection
from unittest.mock import patch

import app


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.server = app.DesktopServer(('127.0.0.1', 0), app.Handler)
        self.addCleanup(self.server.server_close)

    def test_tabs_reload_and_jobs(self):
        s = self.server
        with patch.object(app.time, 'monotonic') as clock, patch.object(s, 'shutdown') as stop:
            clock.return_value = 0
            s.touch('one', 'ping')
            s.touch('two', 'ping')
            s.touch('one', 'close')
            clock.return_value = 10
            s.service_actions()
            self.assertFalse(s.stopping)
            s.touch('two', 'close')
            clock.return_value = 12
            s.service_actions()
            self.assertFalse(s.stopping)
            s.touch('reload', 'ping')
            clock.return_value = 20
            s.service_actions()
            self.assertFalse(s.stopping)
            s.touch('reload', 'close')
            clock.return_value = 30
            with patch.dict(app.JOBS, {'task': True}):
                s.service_actions()
                self.assertFalse(s.stopping)
            s.active = 1
            s.service_actions()
            self.assertFalse(s.stopping)
            s.active = 0
            s.service_actions()
            self.assertTrue(s.stopping)

    def test_timeout_and_keep_alive(self):
        s = self.server
        s.touch('lost', 'ping')
        s.keep_alive = True
        with patch.object(app.time, 'monotonic', return_value=time.monotonic() + 181), patch.object(s, 'shutdown'):
            s.service_actions()
            self.assertFalse(s.stopping)
            s.keep_alive = False
            s.service_actions()
            self.assertTrue(s.stopping)

    def test_http_lifecycle(self):
        s = self.server
        thread = threading.Thread(target=s.serve_forever, args=(.05,), daemon=True)
        thread.start()
        self.addCleanup(s.shutdown)
        self.assertTrue(app.same_instance(s.server_port))
        with patch.object(app, 'DATA', app.DATA / 'other'):
            self.assertFalse(app.same_instance(s.server_port))
        client = HTTPConnection('127.0.0.1', s.server_port, timeout=2)
        self.addCleanup(client.close)
        for action in ('ping', 'close'):
            client.request('POST', '/api/tabs/' + 'a'*32 + '/' + action)
            response = client.getresponse()
            response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(bool(s.tabs), action == 'ping')
        with app.LOCK:
            s.deadline = 0
        thread.join(2)
        self.assertFalse(thread.is_alive())
