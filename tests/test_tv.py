"""Unit, API, security, and CLI tests for the self-hosted TV controller."""

import datetime as dt
import http.client
import importlib.util
import io
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tv_server = load_module('tv_server', 'apps/tv/server.py')
tv_cli = load_module('tv_cli', 'apps/tv/cli.py')


class TVServerUnitTests(unittest.TestCase):
    def test_parse_spotify_target(self):
        self.assertEqual(
            tv_server.parse_spotify_target('https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS?si=abc'),
            'spotify:playlist:032dDV9gW2AntcpPfOAoaS',
        )
        self.assertEqual(
            tv_server.parse_spotify_target('spotify:album:1234567890abcdef123456'),
            'spotify:album:1234567890abcdef123456',
        )
        with self.assertRaises(ValueError):
            tv_server.parse_spotify_target('https://example.com/not-spotify')
        with self.assertRaises(ValueError):
            tv_server.parse_spotify_target('spotify:playlist:../evil')

    def test_parse_youtube_video_urls_and_playlist_validation(self):
        self.assertEqual(tv_server.parse_youtube_target('https://www.youtube.com/watch?v=dQw4w9WgXcQ'), 'dQw4w9WgXcQ')
        self.assertEqual(tv_server.parse_youtube_target('https://youtu.be/dQw4w9WgXcQ?t=42'), 'dQw4w9WgXcQ')
        self.assertEqual(tv_server.parse_youtube_target('dQw4w9WgXcQ'), 'dQw4w9WgXcQ')
        with self.assertRaises(ValueError):
            tv_server.fetch_youtube_playlist_video('PL123&evil=1')

    def test_time_duration_and_volume_bounds(self):
        self.assertEqual(tv_server.parse_time_hhmm('07:30'), (7, 30))
        self.assertEqual(tv_server.parse_time_hhmm('7:30pm'), (19, 30))
        self.assertEqual(tv_server.parse_time_hhmm('12:00am'), (0, 0))
        self.assertEqual(tv_server.parse_duration_seconds('30'), 1800)
        self.assertEqual(tv_server.parse_duration_seconds('1h15m'), 4500)
        self.assertEqual(tv_server.parse_duration_seconds('45s'), 45)
        with self.assertRaises(ValueError):
            tv_server.parse_duration_seconds('48h')
        with self.assertRaises(ValueError):
            tv_server.parse_volume(True)
        with self.assertRaises(ValueError):
            tv_server.parse_volume(51)

    def test_send_key_and_text_reject_injection(self):
        with self.assertRaises(ValueError):
            tv_server.send_key('../launch/837')
        with self.assertRaises(ValueError):
            tv_server.send_key('Home?x=1')
        with self.assertRaises(ValueError):
            tv_server.send_text('hello\nworld')
        with self.assertRaises(ValueError):
            tv_server.send_text('x' * 201)

    def test_next_alarm_datetime_weekdays(self):
        ref = dt.datetime(2026, 12, 11, 8, 0, tzinfo=tv_server.TZ)
        nxt = tv_server.next_alarm_datetime({'time': '07:30', 'days': 'weekdays', 'enabled': True}, ref)
        self.assertEqual(nxt, dt.datetime(2026, 12, 14, 7, 30, tzinfo=tv_server.TZ))

    def test_html_has_no_inline_handlers_or_styles_or_native_select(self):
        html = (ROOT / 'apps/tv/index.html').read_text(encoding='utf-8')
        self.assertIsNone(re.search(r'\son[a-z]+\s*=', html, re.I))
        self.assertIsNone(re.search(r'\sstyle\s*=', html, re.I))
        self.assertNotIn('<select', html.lower())


class TVServerHTTPAndCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data = Path(self.tmp.name)
        patches = [
            patch.object(tv_server, 'DATA_DIR', data),
            patch.object(tv_server, 'ALARMS_FILE', data / 'alarms.json'),
            patch.object(tv_server, 'TIMERS_FILE', data / 'timers.json'),
            patch.object(tv_server, 'PRESETS_FILE', data / 'presets.json'),
            patch.object(tv_server, 'EVENTS_FILE', data / 'events.json'),
            patch.object(tv_server, 'APP_DIR', ROOT / 'apps/tv'),
            patch.object(tv_server, 'get_tv_status', return_value={
                'reachable': True, 'name': 'Test TV', 'power_mode': 'PowerOn',
                'active_app': {'id': '22297', 'name': 'Spotify Music'},
                'player': {'state': 'play', 'position_ms': 42000},
            }),
            patch.object(tv_server, 'get_apps', return_value=[
                {'id': 'tvinput.hdmi1', 'type': 'tvin', 'name': 'Computer'},
                {'id': '22297', 'type': 'appl', 'name': 'Spotify Music'},
            ]),
            patch.object(tv_server, 'ecp_post', return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        tv_server.ensure_data_dir()
        self.httpd = tv_server.ThreadingHTTPServer(('127.0.0.1', 0), tv_server.TVHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def raw_request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_static_assets_and_security_headers(self):
        for path, ctype in (('/', 'text/html'), ('/app.css', 'text/css'), ('/app.js', 'application/javascript')):
            status, headers, body = self.raw_request('GET', path)
            self.assertEqual(status, 200)
            self.assertIn(ctype, headers['Content-Type'])
            self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(headers['X-Frame-Options'], 'DENY')
            self.assertIn("script-src 'self'", headers['Content-Security-Policy'])
            self.assertGreater(len(body), 100)
        head_status, _, head_body = self.raw_request('HEAD', '/api/health')
        self.assertEqual(head_status, 200)
        self.assertEqual(head_body, b'')

    def test_csrf_protections_block_cross_site_and_non_json(self):
        status, _, _ = self.raw_request(
            'POST', '/api/power', b'{"action":"off"}',
            headers={'Content-Type': 'text/plain'},
        )
        self.assertEqual(status, 403)
        status, _, _ = self.raw_request(
            'POST', '/api/power', b'{"action":"off"}',
            headers={'Content-Type': 'application/json', 'Sec-Fetch-Site': 'cross-site'},
        )
        self.assertEqual(status, 403)
        status, _, _ = self.raw_request(
            'POST', '/api/power', b'{"action":"off"}',
            headers={'Content-Type': 'application/json', 'Origin': 'https://evil.example'},
        )
        self.assertEqual(status, 403)

    def test_cli_client_and_argparse_roundtrip(self):
        base = f'http://127.0.0.1:{self.port}'
        client = tv_cli.APIClient(base)
        self.addCleanup(client.close)

        def run(argv):
            buf = io.StringIO()
            args = tv_cli.build_parser(base).parse_args(argv)
            with patch('sys.stdout', buf):
                rc = tv_cli.run_cli(args, client)
            return rc, buf.getvalue()

        rc, out = run(['status'])
        self.assertEqual(rc, 0)
        self.assertIn('Test TV', out)

        rc, _ = run(['vol', '--', '-3'])
        self.assertEqual(rc, 0)

        rc, out = run(['alarm', 'add', 'Morning', '--time', '07:30', '--days', 'weekdays',
                       '--spotify', 'https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS', '--volume', '14'])
        self.assertEqual(rc, 0)
        self.assertIn('Morning', out)

        rc, out = run(['alarm', 'rename', 'Morning', 'Weekday Wake'])
        self.assertEqual(rc, 0)
        rc, out = run(['alarm', 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('Weekday Wake', out)

        rc, _ = run(['alarm', 'rm', 'Weekday Wake'])
        self.assertEqual(rc, 0)

        rc, _ = run(['timer', 'sleep', '45m'])
        self.assertEqual(rc, 0)
        rc, out = run(['timer', 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('sleep', out)
        rc, _ = run(['timer', 'cancel', 'sleep'])
        self.assertEqual(rc, 0)
