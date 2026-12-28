import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import myair3_web as app


class Controller(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/getSystemData':
            self.server.reads.append(self.path)
            payload = (f'<airconOnOff>{int(self.server.on)}</airconOnOff><numberOfZones>1</numberOfZones>'
                       '<fanSpeed>1</fanSpeed><mode>1</mode><centralDesiredTemp>26</centralDesiredTemp>'
                       f'<airConErrorCode>{self.server.error}</airConErrorCode>')
        elif self.path == '/getZoneData?zone=1':
            payload = (f'<name>MASTER</name><setting>1</setting><userPercentSetting>{self.server.percent}'
                       '</userPercentSetting><userPercentAvail>1</userPercentAvail>')
        elif self.path.startswith(('/setSystemData?', '/setZoneData?')):
            self.server.writes.append(self.path)
            if self.server.fail_writes:
                return self.send_error(503)
            if self.path == '/setSystemData?airconOnOff=0':
                self.server.on = False
                self.server.off_requested.set()
            if 'userPercentSetting=' in self.path:
                self.server.percent = int(self.path.rsplit('=', 1)[1])
            payload = ''
        else:
            return self.send_error(404)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(f'<iZS10.3><authenticated>1</authenticated>{payload}</iZS10.3>'.encode())

    def log_message(self, *args):
        pass


class WebTests(unittest.TestCase):
    def start_server(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.data = Path(temp)
        self.controller = self.start_server(Controller)
        self.controller.reads, self.controller.writes = [], []
        self.controller.on, self.controller.fail_writes = True, False
        self.controller.percent, self.controller.error = 50, ''
        self.controller.off_requested = threading.Event()
        self.runtime = app.Runtime(self.data, '127.0.0.1', self.controller.server_port)
        self.enterContext(patch.object(app, 'runtime', self.runtime))
        self.enterContext(patch.object(app, '_zone_cache', {'t': 0.0, 'n': 0, 'zones': []}))
        self.server = self.start_server(app.Handler)

    def request(self, path, body=None, user_agent='Safari iPhone'):
        req = urllib.request.Request(
            f'http://127.0.0.1:{self.server.server_port}{path}',
            data=json.dumps(body).encode() if body is not None else None,
            headers={'Content-Type': 'application/json', 'User-Agent': user_agent},
        )
        try:
            response = urllib.request.urlopen(req, timeout=4)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            if response.headers['Content-Type'].startswith('text/html'):
                return response.status, response.read().decode()
            return response.status, json.load(response)

    def test_timer_defaults_to_off_and_honours_bounds_and_cancel(self):
        status, idle = self.request('/api/timer')
        self.assertEqual(status, 200)
        self.assertIsNone(idle['endsAt'])
        for minutes in (0, 29, 35, 241, 270, 30.5, True):
            self.assertEqual(self.request('/api/timer', {'minutes': minutes})[0], 400)
        for minutes in range(30, 241, 30):
            status, armed = self.request('/api/timer', {'minutes': minutes})
            self.assertEqual(status, 200)
            self.assertAlmostEqual(armed['endsAt'] - time.time(), minutes * 60, delta=2)
            self.assertEqual(armed['minutes'], minutes)
        self.assertEqual(self.controller.writes, [])
        self.assertIsNone(self.request('/api/timer', {'cancel': True})[1]['endsAt'])
        self.runtime.expire_timer(time.time() + 24 * 3600)
        self.assertEqual(self.controller.writes, [])

    def test_expiry_sends_power_off_once_even_after_a_restart(self):
        _, armed = self.request('/api/timer', {'minutes': 30})
        restarted = app.Runtime(self.data, '127.0.0.1', self.controller.server_port)
        with patch.object(app, 'runtime', restarted):
            restarted.expire_timer(armed['endsAt'] - 1)
            self.assertTrue(self.controller.on)
            restarted.expire_timer(armed['endsAt'])
            restarted.expire_timer(armed['endsAt'] + 1)
            self.assertFalse(self.controller.on)
            self.assertEqual(self.controller.writes, ['/setSystemData?airconOnOff=0'])
            self.assertIsNone(self.request('/api/timer')[1]['endsAt'])

    def test_background_scheduler_runs_with_no_browser_connected(self):
        self.runtime.save(timer={'endsAt': time.time() + 0.2, 'minutes': 30})
        env = os.environ | {
            'MYAIR3_DATA_DIR': str(self.data), 'MYAIR3_BIND': '127.0.0.1', 'MYAIR3_PORT': '0',
            'MYAIR3_HOST': '127.0.0.1', 'MYAIR3_CONTROLLER_PORT': str(self.controller.server_port),
        }
        with subprocess.Popen([sys.executable, app.__file__], env=env, stdout=subprocess.DEVNULL) as proc:
            try:
                self.assertTrue(self.controller.off_requested.wait(5), 'Timer did not send power off')
            finally:
                proc.terminate()
                proc.wait(timeout=5)
        self.assertEqual(self.controller.writes, ['/setSystemData?airconOnOff=0'])
        self.assertIsNone(json.loads((self.data / 'settings.json').read_text())['timer'])

    def test_home_contains_timer_controls_and_no_old_footer_text(self):
        status, html = self.request('/')
        self.assertEqual(status, 200)
        self.assertTrue('Sleep Timer' in html, 'Sleep Timer button missing')
        self.assertIn('30 min', html)
        self.assertIn('Cancel', html)
        self.assertNotIn('local network only', html)

    def test_history_reports_successful_actions_with_source_and_failed_writes(self):
        self.assertEqual(self.request('/api/zone', {'zone': 1, 'percent': 60})[0], 200)
        self.assertEqual(self.request('/api/system', {'fan': 1})[0], 200)
        self.controller.fail_writes = True
        self.assertEqual(self.request('/api/system', {'on': False})[0], 502)
        self.assertTrue(self.controller.on)
        status, history = self.request('/api/history')
        self.assertEqual(status, 200)
        events = history['events']
        self.assertEqual([row['event'] for row in events[1:]], ['Fan: Low', 'Master +10%: 60%'])
        self.assertEqual([row['from'] for row in events], ['127.0.0.1 (iPhone)'] * 3)
        self.assertIn('503', events[0]['event'])
        self.assertTrue(events[0]['error'])
        self.assertEqual([r['at'] for r in events], sorted((r['at'] for r in events), reverse=True))

    def test_history_records_timer_and_controller_errors_without_poll_duplicates(self):
        self.controller.error = 'E1'
        self.assertEqual(self.request('/api/state')[0], 200)
        self.assertEqual(self.request('/api/state')[0], 200)
        _, armed = self.request('/api/timer', {'minutes': 30})
        self.controller.fail_writes = True
        self.runtime.expire_timer(armed['endsAt'])
        events = self.request('/api/history')[1]['events']
        self.assertEqual([r['from'] for r in events], ['Sleep Timer', '127.0.0.1 (iPhone)', 'Controller'])
        self.assertEqual(events[2]['event'], 'Air-con error: E1')
        self.assertIn('Sleep Timer started', events[1]['event'])
        self.assertTrue(events[0]['error'])
        self.assertIn('503', events[0]['event'])

    def test_history_prunes_by_age_and_size_on_disk_and_clears(self):
        self.assertEqual(self.request('/api/history')[0], 200)
        log = self.data / 'activity.jsonl'
        old = {'at': time.time() - 31 * 86400, 'event': 'old', 'from': 'test', 'error': False}
        fresh = dict(old, at=time.time(), event='recent')
        log.write_text('\n'.join(json.dumps(row) for row in (old, fresh)) + '\n')
        self.assertEqual(self.request('/api/history')[1]['events'], [fresh])
        self.assertNotIn('"old"', log.read_text())
        # Cross the real cap, then add one event through the web API.
        big = json.dumps(dict(fresh, event='x' * 500)) + '\n'
        log.write_text(big * (1_000_000 // len(big) + 1))
        self.assertEqual(self.request('/api/timer', {'minutes': 30})[0], 200)
        self.assertLessEqual(log.stat().st_size, 1_000_000)
        self.assertIn('Sleep Timer started', self.request('/api/history')[1]['events'][0]['event'])
        self.assertEqual(self.request('/api/history/clear', {})[0], 200)
        self.assertEqual(self.request('/api/history')[1]['events'], [])
        self.assertEqual(log.stat().st_size, 0)

    def test_settings_expose_only_the_requested_date_formats_and_persist(self):
        status, settings = self.request('/api/settings')
        self.assertEqual(status, 200)
        self.assertEqual(settings, {'host': '127.0.0.1', 'port': self.controller.server_port,
                                    'dateFormat': 'yyyy-mm-dd'})
        self.assertEqual(self.request('/api/settings', settings | {'dateFormat': 'mm/dd/yyyy'})[0], 400)
        update = settings | {'dateFormat': 'dd/mm/yyyy'}
        self.assertEqual(self.request('/api/settings', update), (200, update))
        self.assertEqual(self.request('/api/history')[1]['dateFormat'], 'dd/mm/yyyy')
        self.assertEqual(self.controller.reads, [])
        restarted = app.Runtime(self.data, '192.168.50.1', 80)
        with patch.object(app, 'runtime', restarted):
            self.assertEqual(self.request('/api/settings'), (200, update))

    def test_controller_endpoint_change_is_read_only_and_uses_new_port(self):
        self.assertEqual(self.request('/api/settings')[0], 200)
        original = self.request('/api/settings')[1]
        for host in ('example.com', '8.8.8.8', '127.0.0.2', '169.254.169.254'):
            self.assertEqual(self.request('/api/settings', original | {'host': host})[0], 400)
        self.assertEqual(self.request('/api/settings', original | {'port': 65536})[0], 400)
        alternate = self.start_server(Controller)
        alternate.reads, alternate.writes = [], []
        alternate.on, alternate.error, alternate.percent = True, '', 80
        alternate.off_requested = threading.Event()
        new = original | {'port': alternate.server_port}
        with patch.object(app, 'CONTROLLER_NETWORKS', [app.ipaddress.ip_network('127.0.0.0/8')]):
            self.request('/api/timer', {'minutes': 30})
            self.assertEqual(self.request('/api/settings', new)[0], 400)
            self.assertEqual(alternate.reads, [])
            self.request('/api/timer', {'cancel': True})
            self.assertEqual(self.request('/api/settings', new), (200, new))
            self.assertEqual(alternate.reads, ['/getSystemData'])
        self.assertEqual(self.request('/api/state')[1]['zones'][0]['percent'], 80)
        self.assertEqual(self.controller.writes, [])
        self.assertEqual(alternate.writes, [])

    def test_history_and_settings_pages_are_linked(self):
        _, html = self.request('/')
        for path in ('/history', '/settings'):
            self.assertTrue(f'href="{path}"' in html, f'Footer link missing: {path}')
            self.assertEqual(self.request(path)[0], 200)
