"""Unit tests for the self-hosted TV controller server and parsers."""

import datetime as dt
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('tv_server', ROOT / 'apps/tv/server.py')
tv_server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tv_server)


class TVServerTests(unittest.TestCase):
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

    def test_parse_youtube_video_urls(self):
        self.assertEqual(tv_server.parse_youtube_target('https://www.youtube.com/watch?v=dQw4w9WgXcQ'), 'dQw4w9WgXcQ')
        self.assertEqual(tv_server.parse_youtube_target('https://youtu.be/dQw4w9WgXcQ?t=42'), 'dQw4w9WgXcQ')
        self.assertEqual(tv_server.parse_youtube_target('dQw4w9WgXcQ'), 'dQw4w9WgXcQ')

    def test_time_and_duration_parsing(self):
        self.assertEqual(tv_server.parse_time_hhmm('07:30'), (7, 30))
        self.assertEqual(tv_server.parse_time_hhmm('7:30pm'), (19, 30))
        self.assertEqual(tv_server.parse_time_hhmm('12:00am'), (0, 0))
        self.assertEqual(tv_server.parse_duration_seconds('30'), 1800)
        self.assertEqual(tv_server.parse_duration_seconds('1h15m'), 4500)
        self.assertEqual(tv_server.parse_duration_seconds('45s'), 45)
        with self.assertRaises(ValueError):
            tv_server.parse_duration_seconds('nope')

    def test_next_alarm_datetime_weekdays(self):
        # Friday 2026-12-11 at 08:00 EST -> next weekday 07:30 alarm is Monday 2026-12-14
        ref = dt.datetime(2026, 12, 11, 8, 0, tzinfo=tv_server.TZ)
        nxt = tv_server.next_alarm_datetime({'time': '07:30', 'days': 'weekdays', 'enabled': True}, ref)
        self.assertEqual(nxt, dt.datetime(2026, 12, 14, 7, 30, tzinfo=tv_server.TZ))

    def test_default_presets_seed_in_temp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            with patch.object(tv_server, 'DATA_DIR', data), \
                 patch.object(tv_server, 'PRESETS_FILE', data / 'presets.json'):
                tv_server.ensure_data_dir()
                presets = tv_server.list_presets()
                self.assertEqual(len(presets), 1)
                self.assertEqual(presets[0]['slug'], 'morning-spotify')
