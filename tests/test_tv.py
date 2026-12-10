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
        self.assertEqual(tv_server.parse_youtube_descriptor('https://www.youtube.com/watch?v=dQw4w9WgXcQ'), ('video', 'dQw4w9WgXcQ'))
        self.assertEqual(
            tv_server.parse_youtube_descriptor('https://www.youtube.com/playlist?list=PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI'),
            ('playlist', 'PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI'),
        )
        with self.assertRaises(ValueError):
            tv_server.fetch_youtube_playlist_video('PL123&evil=1')
        with self.assertRaises(ValueError):
            tv_server.parse_youtube_descriptor('https://example.com/not-youtube')

    def test_sanitize_thumbnail_url(self):
        self.assertEqual(
            tv_server.sanitize_thumbnail_url('https://image-cdn-ak.spotifycdn.com/image/abc'),
            'https://image-cdn-ak.spotifycdn.com/image/abc',
        )
        self.assertEqual(
            tv_server.sanitize_thumbnail_url('https://i.scdn.co/image/abc'),
            'https://i.scdn.co/image/abc',
        )
        self.assertEqual(
            tv_server.sanitize_thumbnail_url('https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg'),
            'https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg',
        )
        self.assertEqual(tv_server.sanitize_thumbnail_url('http://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg'), '')
        self.assertEqual(tv_server.sanitize_thumbnail_url('https://evilscdn.co/a.png'), '')
        self.assertEqual(tv_server.sanitize_thumbnail_url('https://evil.example/a.png'), '')

    def test_fetch_spotify_playlist_track_and_non_repeating_pick(self):
        embed_payload = {
            'props': {
                'pageProps': {
                    'state': {
                        'data': {
                            'entity': {
                                'trackList': [
                                    {'uri': 'spotify:track:1111111111111111111111', 'title': 'Track One'},
                                    {'uri': 'spotify:track:2222222222222222222222', 'title': 'Track Two'},
                                ]
                            }
                        }
                    }
                }
            }
        }
        fake_html = (
            '<html><script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(embed_payload)
            + '</script></html>'
        ).encode('utf-8')

        class FakeResp:
            def geturl(self):
                return 'https://open.spotify.com/embed/playlist/032dDV9gW2AntcpPfOAoaS'
            def read(self, _n=-1):
                return fake_html
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        with patch.object(tv_server.urllib.request, 'urlopen', return_value=FakeResp()):
            uri, title = tv_server.fetch_spotify_playlist_track(
                '032dDV9gW2AntcpPfOAoaS', last_uri='spotify:track:1111111111111111111111',
            )
        self.assertEqual(uri, 'spotify:track:2222222222222222222222')
        self.assertEqual(title, 'Track Two')

    def test_pick_alarm_source_shuffle_and_sequence(self):
        alarm = {
            'source_mode': 'shuffle',
            'last_source_index': 0,
            'sources': [
                {'action': 'spotify', 'target': 'spotify:playlist:1111111111111111111111', 'shuffle': True},
                {'action': 'youtube', 'target': 'dQw4w9WgXcQ', 'shuffle': False},
            ],
        }
        idx, src = tv_server.pick_alarm_source(alarm)
        self.assertEqual(idx, 1)
        self.assertEqual(src['action'], 'youtube')

        seq_alarm = {
            'source_mode': 'sequence',
            'last_source_index': 1,
            'sources': [
                {'action': 'on', 'target': '', 'shuffle': False},
                {'action': 'app', 'target': 'hdmi1', 'shuffle': False},
                {'action': 'off', 'target': '', 'shuffle': False},
            ],
        }
        idx2, src2 = tv_server.pick_alarm_source(seq_alarm)
        self.assertEqual(idx2, 2)
        self.assertEqual(src2['action'], 'off')

    def test_cli_parse_source_spec(self):
        self.assertEqual(
            tv_cli.parse_source_spec('spotify:https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS:shuffle'),
            {'action': 'spotify', 'target': 'https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS', 'shuffle': True},
        )
        self.assertEqual(
            tv_cli.parse_source_spec('spotify:playlist:032dDV9gW2AntcpPfOAoaS', default_shuffle=True),
            {'action': 'spotify', 'target': 'spotify:playlist:032dDV9gW2AntcpPfOAoaS', 'shuffle': True},
        )
        self.assertEqual(
            tv_cli.parse_source_spec('youtube:https://www.youtube.com/playlist?list=PL1234567890:noshuffle', default_shuffle=True),
            {'action': 'youtube', 'target': 'https://www.youtube.com/playlist?list=PL1234567890', 'shuffle': False},
        )
        self.assertEqual(
            tv_cli.parse_source_spec('app:hdmi1', default_shuffle=True),
            {'action': 'app', 'target': 'hdmi1', 'shuffle': False},
        )
        self.assertEqual(tv_cli.parse_source_spec('on'), {'action': 'on', 'target': '', 'shuffle': False})

    def test_resolve_media_preview_caches_oembed(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            oembed_json = json.dumps({
                'title': 'Rick Astley - Never Gonna Give You Up',
                'author_name': 'Rick Astley',
                'thumbnail_url': 'https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg',
            }).encode('utf-8')
            calls = []

            class FakeResp:
                def geturl(self):
                    return 'https://www.youtube.com/oembed?format=json'
                def read(self, _n=-1):
                    return oembed_json
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            def fake_urlopen(req, timeout=6):
                calls.append(req.full_url)
                return FakeResp()

            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'META_CACHE_FILE', data / 'meta_cache.json'),
                patch.object(tv_server, 'FAILED_META_CACHE', {}),
                patch.object(tv_server.urllib.request, 'urlopen', side_effect=fake_urlopen),
            ):
                m1 = tv_server.resolve_media_preview('youtube', 'https://youtu.be/dQw4w9WgXcQ')
                m2 = tv_server.resolve_media_preview('youtube', 'dQw4w9WgXcQ')
            self.assertEqual(len(calls), 1)
            self.assertEqual(m1['title'], 'Rick Astley - Never Gonna Give You Up')
            self.assertEqual(m1['author'], 'Rick Astley')
            self.assertEqual(m2['thumbnail'], 'https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg')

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

        def fake_preview(action: str, target: str):
            if action == 'spotify':
                return {
                    'title': 'Rap, Modern + 3',
                    'author': '',
                    'thumbnail': 'https://image-cdn-ak.spotifycdn.com/image/ab67706c0000da84af4d79211c4cc6c461ed949d',
                    'kind': 'playlist',
                    'provider': 'spotify',
                }
            if action == 'youtube':
                return {
                    'title': 'Morning Lo-Fi Mix',
                    'author': 'Lofi Girl',
                    'thumbnail': 'https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg',
                    'kind': 'video',
                    'provider': 'youtube',
                }
            return None

        patches = [
            patch.object(tv_server, 'DATA_DIR', data),
            patch.object(tv_server, 'ALARMS_FILE', data / 'alarms.json'),
            patch.object(tv_server, 'TIMERS_FILE', data / 'timers.json'),
            patch.object(tv_server, 'PRESETS_FILE', data / 'presets.json'),
            patch.object(tv_server, 'EVENTS_FILE', data / 'events.json'),
            patch.object(tv_server, 'META_CACHE_FILE', data / 'meta_cache.json'),
            patch.object(tv_server, 'APP_DIR', ROOT / 'apps/tv'),
            patch.object(tv_server, 'resolve_media_preview', side_effect=fake_preview),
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
        for path, ctype in (
            ('/', 'text/html'),
            ('/app.css', 'text/css'),
            ('/app.js', 'application/javascript'),
            ('/favicon.svg', 'image/svg+xml'),
            ('/favicon.ico', 'image/svg+xml'),
        ):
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

    def test_preview_endpoint_returns_resolved_metadata(self):
        status, _, body = self.raw_request(
            'GET',
            '/api/preview?action=spotify&target=https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS',
        )
        self.assertEqual(status, 200)
        payload = json.loads(body.decode('utf-8'))
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['preview']['title'], 'Rap, Modern + 3')
        self.assertIn('spotifycdn.com', payload['preview']['thumbnail'])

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
                       '--source', 'spotify:https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS:shuffle',
                       '--source', 'youtube:https://www.youtube.com/watch?v=dQw4w9WgXcQ',
                       '--source-mode', 'shuffle', '--volume', '14'])
        self.assertEqual(rc, 0)
        self.assertIn('2 sources', out)

        rc, out = run(['alarm', 'rename', 'Morning', 'Weekday Wake'])
        self.assertEqual(rc, 0)
        rc, out = run(['alarm', 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('Weekday Wake', out)
        self.assertIn('Rap, Modern + 3', out)
        self.assertIn('Morning Lo-Fi Mix', out)
        self.assertIn('[shuffle]', out)

        rc, out = run(['preset', 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('Rap, Modern + 3', out)

        rc, _ = run(['alarm', 'rm', 'Weekday Wake'])
        self.assertEqual(rc, 0)

        rc, _ = run(['timer', 'sleep', '45m'])
        self.assertEqual(rc, 0)
        rc, out = run(['timer', 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('sleep', out)
        rc, _ = run(['timer', 'cancel', 'sleep'])
        self.assertEqual(rc, 0)
