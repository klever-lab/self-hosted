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
import urllib.error
import xml.etree.ElementTree as ET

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

    def test_fetch_spotify_embed_track_count_and_non_repeating_pick(self):
        embed_payload = {
            'props': {
                'pageProps': {
                    'state': {
                        'data': {
                            'entity': {
                                'trackList': [
                                    {'uri': 'spotify:track:1111111111111111111111', 'title': 'Track One'},
                                    {'uri': 'spotify:track:2222222222222222222222', 'title': 'Track Two'},
                                    {'uri': 'spotify:track:3333333333333333333333', 'title': 'Track Three'},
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
            count = tv_server.fetch_spotify_embed_track_count('playlist', '032dDV9gW2AntcpPfOAoaS')
        self.assertEqual(count, 3)
        self.assertEqual(
            tv_server.pick_non_repeating(['a', 'b'], shuffle=True, last_item='a'),
            'b',
        )
        self.assertEqual(
            tv_server._pick_spotify_offset(2, last_item='spotify:playlist:032dDV9gW2AntcpPfOAoaS#pos:0'),
            1,
        )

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

    def test_parse_show_target_and_poster_lookup(self):
        jf = tv_server.parse_show_target('https://jellyfin.tail3a78b9.ts.net/web/#/details?id=0123456789abcdef0123456789abcdef')
        self.assertEqual((jf['app_id'], jf['content_id'], jf['media_type']), ('592369', '0123456789abcdef0123456789abcdef', 'series'))

        pv = tv_server.parse_show_target('https://www.primevideo.com/detail/B0863R383J')
        self.assertEqual((pv['app_id'], pv['content_id']), ('13', 'B0863R383J'))

        pv26 = tv_server.parse_show_target('https://www.primevideo.com/detail/0N4FTQ4SLZT4K8KO6HFP7XSI1D')
        self.assertEqual((pv26['app_id'], pv26['content_id']), ('13', '0N4FTQ4SLZT4K8KO6HFP7XSI1D'))

        pv_reg = tv_server.parse_show_target('https://www.primevideo.com/region/na/detail/0N4FTQ4SLZT4K8KO6HFP7XSI1D?jic=16')
        self.assertEqual((pv_reg['app_id'], pv_reg['content_id']), ('13', '0N4FTQ4SLZT4K8KO6HFP7XSI1D'))

        pv_slug = tv_server.parse_show_target('https://www.primevideo.com/detail/thirteen-lives/0N4FTQ4SLZT4K8KO6HFP7XSI1D')
        self.assertEqual((pv_slug['app_id'], pv_slug['content_id'], pv_slug['slug_title']), ('13', '0N4FTQ4SLZT4K8KO6HFP7XSI1D', 'Thirteen Lives'))

        pv_gp = tv_server.parse_show_target('https://www.amazon.com/gp/video/detail/B09ZT9JX77/ref=atv_dp')
        self.assertEqual((pv_gp['app_id'], pv_gp['content_id']), ('13', 'B09ZT9JX77'))

        dp = tv_server.parse_show_target('https://www.disneyplus.com/en-ca/series/the-bear/2437281')
        self.assertEqual((dp['app_id'], dp['content_id'], dp['slug_title']), ('291097', '2437281', 'The Bear'))

        at = tv_server.parse_show_target('https://tv.apple.com/us/show/severance/umc.cmc.1srk2goyh2q2zdxcx605w8vtx')
        self.assertEqual((at['app_id'], at['content_id'], at['slug_title']), ('551012', 'umc.cmc.1srk2goyh2q2zdxcx605w8vtx', 'Severance'))

        nf = tv_server.parse_show_target('https://www.netflix.com/title/80057281')
        self.assertEqual((nf['app_id'], nf['content_id']), ('12', '80057281'))

        tb = tv_server.parse_show_target('tubi:movie:600001')
        self.assertEqual((tb['app_id'], tb['content_id'], tb['media_type']), ('41468', '600001', 'movie'))

        cr = tv_server.parse_show_target('https://www.crave.ca/en/tv-shows/letterkenny')
        self.assertEqual((cr['app_id'], cr['content_id'], cr['slug_title']), ('278425', 'letterkenny', 'Letterkenny'))

        pm = tv_server.parse_show_target('https://www.paramountplus.com/shows/halo/')
        self.assertEqual((pm['app_id'], pm['content_id']), ('229863', 'halo'))

        rc_det = tv_server.parse_show_target('https://therokuchannel.roku.com/details/10e1bde7c1d956d494b83d0e54b1c962/murder-house-flip')
        self.assertEqual(
            (rc_det['app_id'], rc_det['provider'], rc_det['content_id'], rc_det['media_type'], rc_det['slug_title']),
            ('151908', 'roku', '10e1bde7c1d956d494b83d0e54b1c962', 'series', 'Murder House Flip'),
        )
        rc_det_bare = tv_server.parse_show_target('https://therokuchannel.roku.com/details/10e1bde7c1d956d494b83d0e54b1c962')
        self.assertEqual((rc_det_bare['app_id'], rc_det_bare['media_type'], rc_det_bare['slug_title']), ('151908', 'series', ''))
        rc_app = tv_server.parse_show_target('https://app.roku.com/details/c670d76bd2be57acaa8f145f53ccef38/house')
        self.assertEqual(
            (rc_app['app_id'], rc_app['provider'], rc_app['content_id'], rc_app['media_type'], rc_app['slug_title']),
            ('151908', 'roku', 'c670d76bd2be57acaa8f145f53ccef38', 'series', 'House'),
        )
        rc_www = tv_server.parse_show_target('https://www.roku.com/details/c670d76bd2be57acaa8f145f53ccef38/house')
        self.assertEqual((rc_www['app_id'], rc_www['content_id']), ('151908', 'c670d76bd2be57acaa8f145f53ccef38'))
        rc_watch = tv_server.parse_show_target('https://therokuchannel.roku.com/watch/10e1bde7c1d956d494b83d0e54b1c962')
        self.assertEqual((rc_watch['app_id'], rc_watch['provider'], rc_watch['media_type']), ('151908', 'roku', 'episode'))
        rc_live = tv_server.parse_show_target('https://therokuchannel.roku.com/live/chan001')
        self.assertEqual((rc_live['app_id'], rc_live['provider'], rc_live['media_type']), ('151908', 'roku', 'live'))
        rc_short = tv_server.parse_show_target('roku:10e1bde7c1d956d494b83d0e54b1c962')
        self.assertEqual((rc_short['app_id'], rc_short['media_type']), ('151908', 'series'))
        rc_short_m = tv_server.parse_show_target('roku:movie:abcd1234')
        self.assertEqual((rc_short_m['app_id'], rc_short_m['media_type']), ('151908', 'movie'))
        rc_short_l = tv_server.parse_show_target('roku:live:chan99')
        self.assertEqual((rc_short_l['app_id'], rc_short_l['media_type']), ('151908', 'live'))
        rc_short_e = tv_server.parse_show_target('rokuchannel:episode:ep1234')
        self.assertEqual((rc_short_e['app_id'], rc_short_e['provider'], rc_short_e['media_type']), ('151908', 'rokuchannel', 'episode'))

        with self.assertRaises(ValueError):
            tv_server.parse_show_target('https://example.com/random')

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            tvmaze_json = json.dumps({
                'name': 'Severance',
                'webChannel': {'name': 'Apple TV'},
                'image': {'medium': 'https://static.tvmaze.com/uploads/images/medium_portrait/548/1371406.jpg'},
            }).encode('utf-8')

            class FakeResp:
                def geturl(self):
                    return 'https://api.tvmaze.com/singlesearch/shows?q=Severance'
                def read(self, _n=-1):
                    return tvmaze_json
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'META_CACHE_FILE', data / 'meta_cache.json'),
                patch.object(tv_server, 'FAILED_META_CACHE', {}),
                patch.object(tv_server.urllib.request, 'urlopen', return_value=FakeResp()),
            ):
                poster = tv_server.resolve_show_poster('Severance')
            self.assertEqual(poster['title'], 'Severance')
            self.assertIn('static.tvmaze.com', poster['thumbnail'])

    def test_prime_and_roku_page_metadata_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            prime_html = (
                '<html><head>'
                '<title>Prime Video: Thirteen Lives</title>'
                '<meta property="og:image" content="https://m.media-amazon.com/images/S/pv-target-images/thirteen.jpg">'
                "</head><body><script>DVWebNode.subPageType='Movie';DVWebNode.pageTypeId='B09ZT9JX77';</script></body></html>"
            ).encode('utf-8')
            roku_html = (
                '<html><head>'
                '<meta property="og:title" content="Murder House Flip | The Roku Channel">'
                '<meta property="og:image" content="https://images.sr.roku.com/thumbs/murder.jpg">'
                '<meta property="og:type" content="video.tv_show">'
                '</head><body></body></html>'
            ).encode('utf-8')

            class FakeResp:
                def __init__(self, url, payload):
                    self._url = url
                    self._payload = payload
                def geturl(self):
                    return self._url
                def read(self, _n=-1):
                    return self._payload
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            def fake_urlopen(req, timeout=6):
                if 'primevideo.com' in req.full_url:
                    return FakeResp('https://www.primevideo.com/detail/0N4FTQ4SLZT4K8KO6HFP7XSI1D', prime_html)
                if 'enguard-test' in req.full_url:
                    return FakeResp('https://app.roku.com/enguard/en-ca', b'<title>Roku</title>')
                return FakeResp('https://therokuchannel.roku.com/details/10e1bde7c1d956d494b83d0e54b1c962/murder-house-flip', roku_html)

            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'META_CACHE_FILE', data / 'meta_cache.json'),
                patch.object(tv_server, 'FAILED_META_CACHE', {}),
                patch.object(tv_server.urllib.request, 'urlopen', side_effect=fake_urlopen),
            ):
                pv_preview = tv_server.resolve_media_preview('show', 'https://www.primevideo.com/detail/0N4FTQ4SLZT4K8KO6HFP7XSI1D')
                pv_page = tv_server.resolve_show_page_meta(tv_server.parse_show_target('https://www.primevideo.com/detail/0N4FTQ4SLZT4K8KO6HFP7XSI1D'))
                rc_guard = tv_server.resolve_show_page_meta(
                    tv_server.parse_show_target('https://therokuchannel.roku.com/details/enguard-test/house'),
                    'https://therokuchannel.roku.com/details/enguard-test/house',
                )
                rc_page = tv_server.resolve_show_page_meta(
                    tv_server.parse_show_target('https://therokuchannel.roku.com/details/10e1bde7c1d956d494b83d0e54b1c962/murder-house-flip'),
                    'https://therokuchannel.roku.com/details/10e1bde7c1d956d494b83d0e54b1c962/murder-house-flip',
                )
            self.assertEqual(pv_preview['title'], 'Thirteen Lives')
            self.assertEqual(pv_preview['kind'], 'movie')
            self.assertEqual(pv_preview['thumbnail'], 'https://m.media-amazon.com/images/S/pv-target-images/thirteen.jpg')
            self.assertEqual(pv_page['roku_content_id'], 'B09ZT9JX77')
            self.assertIsNone(rc_guard)
            self.assertEqual(rc_page['title'], 'Murder House Flip')
            self.assertEqual(rc_page['thumbnail'], 'https://images.sr.roku.com/thumbs/murder.jpg')
            self.assertEqual(rc_page['media_type'], 'series')

    def test_roku_channel_api_resolution_caching_and_deeplink(self):
        self.assertEqual(tv_server._map_show_media_type('livefeed'), 'live')

        class FakeResp:
            def __init__(self, url, payload):
                self._url = url
                self._payload = payload

            def geturl(self):
                return self._url

            def read(self, _n=-1):
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        columbo_id = '75a61723f29b5a16b9707b883c99b44b'
        columbo_url = f'https://app.roku.com/details/{columbo_id}'
        movie_id = 'b8d69a0b4a4a5e4890d56c43e1b7f210'
        movie_url = f'https://app.roku.com/details/{movie_id}'
        legacy_id = 'legacyhtml123'
        legacy_url = f'https://therokuchannel.roku.com/details/{legacy_id}/classic-show'
        spa_id = 'spashell999'
        spa_url = f'https://app.roku.com/details/{spa_id}'

        columbo_detail = json.dumps({
            'title': 'Columbo',
            'content': {'title': 'Columbo', 'meta': {'mediaType': 'series'}},
            'layout': {'assets': {'original': {'backgroundImage': 'https://images.sr.roku.com/fallback-columbo.jpg'}}},
            'collections': [{
                'meta': {'id': 'providers'},
                'view': [
                    {
                        'content': {'meta': {'id': '151908'}, 'itemId': 'deeplink'},
                        'channel': {'content': {'viewOptions': [{
                            'channelId': '151908',
                            'playId': '0322f5b9c0d954169122de194a8005ac',
                            'deeplinkMediaType': 'livefeed',
                            'isLinear': True,
                            'mvpdLivefeedId': '0322f5b9c0d954169122de194a8005ac',
                        }]}},
                    },
                    {
                        'content': {'meta': {'id': '13'}, 'itemId': 'deeplink'},
                        'channel': {'content': {'viewOptions': [{
                            'channelId': '13',
                            'playId': 'amzn1.dv.gti.ignore-me',
                        }]}},
                    },
                ],
            }],
        }).encode('utf-8')
        columbo_images = json.dumps({
            'images': [
                {'path': 'https://images.sr.roku.com/columbo-bg-169.jpg', 'type': 'Background', 'aspectRatio': '16:9', 'isPrimary': True},
                {'path': 'https://images.sr.roku.com/columbo-poster-21.jpg', 'type': 'Poster', 'aspectRatio': '2:1', 'isPrimary': True},
                {'path': 'https://images.sr.roku.com/columbo-poster-43.jpg', 'type': 'Poster', 'aspectRatio': '4:3', 'isPrimary': True},
                {'path': 'https://images.sr.roku.com/columbo-nonprimary-169.jpg', 'type': 'Poster', 'aspectRatio': '16:9', 'isPrimary': False},
            ]
        }).encode('utf-8')

        movie_detail = json.dumps({
            'title': 'The Peanuts Movie',
            'content': {'meta': {'mediaType': 'movie'}},
            'layout': {'assets': {'fhd': {'backgroundImage': 'https://images.sr.roku.com/peanuts-fhd.jpg'}}},
            'collections': [{
                'meta': {'id': 'providers'},
                'view': [
                    {
                        'content': {'meta': {'id': '151908'}, 'itemId': 'deeplink'},
                        'channel': {'content': {'viewOptions': [
                            {
                                'channelId': '151908',
                                'playId': 'ephemeral-linear-id',
                                'deeplinkMediaType': 'livefeed',
                                'isLinear': True,
                            },
                            {
                                'channelId': '151908',
                                'playId': 'vod-peanuts-movie-42',
                                'deeplinkMediaType': 'movie',
                                'isLinear': False,
                            },
                        ]}},
                    },
                ],
            }],
        }).encode('utf-8')

        legacy_html = (
            '<html><head>'
            '<meta property="og:title" content="Classic Show | The Roku Channel">'
            '<meta property="og:image" content="https://images.sr.roku.com/classic.jpg">'
            '<meta property="og:type" content="video.tv_show">'
            '</head><body></body></html>'
        ).encode('utf-8')
        spa_html = (
            '<html><head>'
            '<title>Roku</title>'
            '<meta property="og:image" content="https://www.roku.com/assets/roku-logo-purple.png">'
            '</head><body><div id="root"></div></body></html>'
        ).encode('utf-8')

        calls = []

        def fake_urlopen(req, timeout=6):
            url = req.full_url
            calls.append(url)
            if f'content-detail?contentId={columbo_id}' in url:
                return FakeResp(url, columbo_detail)
            if f'content-images?contentId={columbo_id}' in url:
                return FakeResp(url, columbo_images)
            if f'content-detail?contentId={movie_id}' in url:
                return FakeResp(url, movie_detail)
            if f'content-images?contentId={movie_id}' in url:
                raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)
            if f'content-detail?contentId={legacy_id}' in url:
                raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)
            if url == legacy_url:
                return FakeResp(legacy_url, legacy_html)
            if f'content-detail?contentId={spa_id}' in url:
                raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)
            if url == spa_url:
                return FakeResp(spa_url, spa_html)
            raise AssertionError(f'Unexpected URL requested: {url}')

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            failed_cache = {}
            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'META_CACHE_FILE', data / 'meta_cache.json'),
                patch.object(tv_server, 'FAILED_META_CACHE', failed_cache),
                patch.object(tv_server.urllib.request, 'urlopen', side_effect=fake_urlopen),
                patch.object(tv_server, 'ensure_power_on', return_value=None),
                patch.object(tv_server, 'ecp_post') as mock_ecp,
            ):
                columbo_preview = tv_server.resolve_media_preview('show', columbo_url)
                self.assertEqual(columbo_preview['title'], 'Columbo')
                self.assertEqual(columbo_preview['thumbnail'], 'https://images.sr.roku.com/columbo-poster-43.jpg')
                self.assertEqual(columbo_preview['kind'], 'series')

                # Cached in META_CACHE_FILE; second lookup must not make network calls
                calls_before_cached = len(calls)
                columbo_page = tv_server.resolve_show_page_meta(tv_server.parse_show_target(columbo_url), columbo_url)
                self.assertEqual(len(calls), calls_before_cached)
                self.assertEqual(columbo_page['roku_content_id'], '')
                cache_data = json.loads((data / 'meta_cache.json').read_text(encoding='utf-8'))
                self.assertEqual(cache_data[f'page:roku:{columbo_id}']['title'], 'Columbo')
                self.assertEqual(cache_data[f'page:roku:{columbo_id}']['roku_content_id'], '')

                # Columbo launch keeps canonical content_id rather than linear livefeed playId
                tv_server.execute_action('show', columbo_url)
                mock_ecp.assert_called_with(f'/launch/151908?contentId={columbo_id}&mediaType=series')

                # Movie resolves kind='movie', falls back to layout.assets.fhd.backgroundImage, and uses non-linear VOD playId
                movie_preview = tv_server.resolve_media_preview('show', movie_url)
                self.assertEqual(movie_preview['title'], 'The Peanuts Movie')
                self.assertEqual(movie_preview['kind'], 'movie')
                self.assertEqual(movie_preview['thumbnail'], 'https://images.sr.roku.com/peanuts-fhd.jpg')
                tv_server.execute_action('show', movie_url)
                mock_ecp.assert_called_with('/launch/151908?contentId=vod-peanuts-movie-42&mediaType=movie')

                # Legacy ID: content-detail 404 falls back to HTML scraping without poisoning FAILED_META_CACHE
                legacy_meta = tv_server.resolve_show_page_meta(tv_server.parse_show_target(legacy_url), legacy_url)
                self.assertEqual(legacy_meta['title'], 'Classic Show')
                self.assertEqual(legacy_meta['thumbnail'], 'https://images.sr.roku.com/classic.jpg')
                self.assertEqual(legacy_meta['media_type'], 'series')
                self.assertNotIn(f'page:roku:{legacy_id}', failed_cache)

                # SPA shell with generic <title>Roku</title> and roku-logo-purple.png returns None and is never cached
                spa_meta = tv_server.resolve_show_page_meta(tv_server.parse_show_target(spa_url), spa_url)
                self.assertIsNone(spa_meta)
                self.assertIn(f'page:roku:{spa_id}', failed_cache)
                cache_data = json.loads((data / 'meta_cache.json').read_text(encoding='utf-8'))
                self.assertNotIn(f'page:roku:{spa_id}', cache_data)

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
        self.assertEqual(tv_server.format_time_12h('00:00'), '12:00 AM')
        self.assertEqual(tv_server.format_time_12h('07:30'), '7:30 AM')
        self.assertEqual(tv_server.format_time_12h('12:00'), '12:00 PM')
        self.assertEqual(tv_server.format_time_12h('21:05'), '9:05 PM')
        self.assertEqual(tv_server.format_next_trigger(dt.datetime(2026, 12, 11, 7, 30, tzinfo=tv_server.TZ), ref.replace(hour=6)), 'Today 7:30 AM')
        self.assertEqual(tv_server.format_next_trigger(dt.datetime(2026, 12, 12, 7, 30, tzinfo=tv_server.TZ), ref), 'Tomorrow 7:30 AM')
        nxt_label = tv_server.format_next_trigger(nxt, ref)
        self.assertEqual(nxt_label, 'Mon 7:30 AM')
        self.assertNotIn('2026', nxt_label)

    def test_html_has_no_inline_handlers_or_styles_or_native_select(self):
        html = (ROOT / 'apps/tv/index.html').read_text(encoding='utf-8')
        self.assertIsNone(re.search(r'\son[a-z]+\s*=', html, re.I))
        self.assertIsNone(re.search(r'\sstyle\s*=', html, re.I))
        self.assertNotIn('<select', html.lower())

    def test_media_preset_form_play_precedes_save(self):
        from html.parser import HTMLParser

        html = (ROOT / 'apps/tv/index.html').read_text(encoding='utf-8')

        class PresetFormButtonParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.in_form = False
                self.form_depth = 0
                self.current_btn = None
                self.buttons = []

            def handle_starttag(self, tag, attrs):
                attr_map = dict(attrs)
                if tag == 'form' and attr_map.get('id') == 'form-preset':
                    self.in_form = True
                    self.form_depth = 1
                    return
                if self.in_form:
                    if tag == 'form':
                        self.form_depth += 1
                    elif tag == 'button':
                        self.current_btn = {'attrs': attr_map, 'text': []}

            def handle_data(self, data):
                if self.current_btn is not None:
                    self.current_btn['text'].append(data)

            def handle_endtag(self, tag):
                if self.in_form:
                    if tag == 'button' and self.current_btn is not None:
                        self.buttons.append({
                            'attrs': self.current_btn['attrs'],
                            'text': ''.join(self.current_btn['text']).strip(),
                        })
                        self.current_btn = None
                    elif tag == 'form':
                        self.form_depth -= 1
                        if self.form_depth == 0:
                            self.in_form = False

        parser = PresetFormButtonParser()
        parser.feed(html)
        by_id = {b['attrs'].get('id'): b for b in parser.buttons}
        order = [b['attrs'].get('id') for b in parser.buttons]
        self.assertEqual(order, ['btn-preset-cancel', 'btn-media-play', 'btn-preset-submit'])

        play_btn = by_id['btn-media-play']
        self.assertEqual(play_btn['attrs'].get('type'), 'button')
        self.assertIn('btn-secondary', play_btn['attrs'].get('class', '').split())
        self.assertNotIn('btn-primary', play_btn['attrs'].get('class', '').split())
        self.assertEqual(play_btn['text'], 'Play')

        save_btn = by_id['btn-preset-submit']
        self.assertEqual(save_btn['attrs'].get('type'), 'submit')
        self.assertIn('btn-primary', save_btn['attrs'].get('class', '').split())
        self.assertNotIn('btn-secondary', save_btn['attrs'].get('class', '').split())
        self.assertEqual(save_btn['text'], 'Save')

        cancel_btn = by_id['btn-preset-cancel']
        self.assertEqual(cancel_btn['attrs'].get('type'), 'button')
        self.assertIn('btn-secondary', cancel_btn['attrs'].get('class', '').split())
        self.assertIn('hidden', cancel_btn['attrs'])
        self.assertEqual(cancel_btn['text'], 'Cancel')

    def test_ensure_power_on_returns_wake_state(self):
        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server, 'ecp_post') as mock_post,
            patch.object(tv_server.time, 'sleep') as mock_sleep,
        ):
            self.assertFalse(tv_server.ensure_power_on())
            mock_post.assert_not_called()
            mock_sleep.assert_not_called()

        with (
            patch.object(
                tv_server,
                'get_device_info',
                side_effect=[{'power-mode': 'DisplayOff'}, {'power-mode': 'PowerOn'}],
            ),
            patch.object(tv_server, 'ecp_post') as mock_post,
            patch.object(tv_server.time, 'sleep'),
        ):
            self.assertTrue(tv_server.ensure_power_on())
            mock_post.assert_called_once_with('/keypress/PowerOn')

    def test_execute_action_launches_before_volume_and_waits_after_wake(self):
        for action, target, expected_launch in (
            ('spotify', 'spotify:track:2gKewcQZEV1fqoWH81RUDk', '/launch/22297?contentId=spotify%3Atrack%3A2gKewcQZEV1fqoWH81RUDk&mediaType=music'),
            ('youtube', 'dQw4w9WgXcQ', '/launch/837?contentId=dQw4w9WgXcQ'),
            ('show', 'https://www.netflix.com/title/80057281', '/launch/12?contentId=80057281&mediaType=series'),
            ('app', 'hdmi1', '/launch/tvinput.hdmi1'),
        ):
            calls = []

            def record_post(path):
                calls.append(path)

            with (
                patch.object(tv_server, 'ensure_power_on', return_value=False),
                patch.object(tv_server, 'get_apps', return_value=[{'id': 'tvinput.hdmi1', 'type': 'tvin', 'name': 'Computer'}]),
                patch.object(tv_server, 'resolve_show_page_meta', return_value=None),
                patch.object(tv_server, 'ecp_post', side_effect=record_post),
                patch.object(tv_server.time, 'sleep'),
            ):
                tv_server.execute_action(action, target, volume=5)

            self.assertEqual(calls[0], expected_launch, action)
            self.assertEqual(calls[1:36], ['/keypress/VolumeDown'] * 35, action)
            self.assertEqual(calls[36:], ['/keypress/VolumeUp'] * 5, action)

        # Spotify with verify=True: launch -> volume -> media player verification
        events = []

        def fake_post_verify(path):
            events.append(('post', path))

        def fake_player():
            events.append(('verify', 'media-player'))
            return {'state': 'play'}

        with (
            patch.object(tv_server, 'ensure_power_on', return_value=None),
            patch.object(tv_server, 'ecp_post', side_effect=fake_post_verify),
            patch.object(tv_server, 'get_media_player', side_effect=fake_player),
            patch.object(tv_server.time, 'sleep'),
        ):
            msg, picked = tv_server.execute_action(
                'spotify', 'spotify:track:2gKewcQZEV1fqoWH81RUDk', volume=4, verify=True,
            )
        self.assertIn('Spotify playing', msg)
        self.assertEqual(picked, 'spotify:track:2gKewcQZEV1fqoWH81RUDk')
        self.assertEqual(events[0][0], 'post')
        self.assertTrue(events[0][1].startswith('/launch/22297'))
        self.assertEqual(events[1:36], [('post', '/keypress/VolumeDown')] * 35)
        self.assertEqual(events[36:40], [('post', '/keypress/VolumeUp')] * 4)
        self.assertEqual(events[40], ('verify', 'media-player'))

        # Post-wake settle wait applies only when freshly woken AND volume is set,
        # subtracting time already spent on target resolution / launch.
        sleeps_woke = []
        monotonic_vals = iter([100.0, 101.2])  # woke_at=100.0, post-launch check=101.2 => 1.8s remaining
        with (
            patch.object(tv_server, 'ensure_power_on', return_value=True),
            patch.object(tv_server, 'ecp_post'),
            patch.object(tv_server.time, 'monotonic', side_effect=lambda: next(monotonic_vals)),
            patch.object(tv_server.time, 'sleep', side_effect=sleeps_woke.append),
        ):
            tv_server.execute_action('youtube', 'dQw4w9WgXcQ', volume=3)
        self.assertAlmostEqual(sleeps_woke[0], tv_server.POST_WAKE_AUDIO_SETTLE_S - 1.2, places=3)

        sleeps_already_on = []
        with (
            patch.object(tv_server, 'ensure_power_on', return_value=False),
            patch.object(tv_server, 'ecp_post'),
            patch.object(tv_server.time, 'sleep', side_effect=sleeps_already_on.append),
        ):
            tv_server.execute_action('youtube', 'dQw4w9WgXcQ', volume=3)
        self.assertTrue(all(s < 1.0 for s in sleeps_already_on))

        sleeps_no_vol = []
        with (
            patch.object(tv_server, 'ensure_power_on', return_value=True),
            patch.object(tv_server, 'ecp_post'),
            patch.object(tv_server.time, 'sleep', side_effect=sleeps_no_vol.append),
        ):
            tv_server.execute_action('youtube', 'dQw4w9WgXcQ', volume=None)
        self.assertEqual(sleeps_no_vol, [])

        sleeps_on_vol = []
        monotonic_on = iter([200.0, 200.0])
        with (
            patch.object(tv_server, 'ensure_power_on', return_value=True),
            patch.object(tv_server, 'ecp_post'),
            patch.object(tv_server.time, 'monotonic', side_effect=lambda: next(monotonic_on)),
            patch.object(tv_server.time, 'sleep', side_effect=sleeps_on_vol.append),
        ):
            msg_on, _ = tv_server.execute_action('on', volume=2)
        self.assertEqual(msg_on, 'TV powered on (volume 2)')
        self.assertAlmostEqual(sleeps_on_vol[0], tv_server.POST_WAKE_AUDIO_SETTLE_S, places=3)

    def test_set_volume_normalized_retries_transient_ecp_errors(self):
        with patch.object(tv_server, 'ecp_post') as mock_post:
            with self.assertRaises(ValueError):
                tv_server.set_volume_normalized(99)
            mock_post.assert_not_called()

        attempts = {'down': 0, 'up': 0}
        succeeded = []

        def flaky_post(path):
            if path == '/keypress/VolumeDown':
                attempts['down'] += 1
                if attempts['down'] == 2:
                    raise OSError('connection reset')
                if attempts['down'] == 5:
                    raise http.client.HTTPException('bad status')
            elif path == '/keypress/VolumeUp':
                attempts['up'] += 1
                if attempts['up'] == 1:
                    raise RuntimeError('HTTP 503')
            succeeded.append(path)

        with (
            patch.object(tv_server, 'ecp_post', side_effect=flaky_post),
            patch.object(tv_server.time, 'sleep'),
        ):
            tv_server.set_volume_normalized(6)

        self.assertEqual(succeeded.count('/keypress/VolumeDown'), 35)
        self.assertEqual(succeeded.count('/keypress/VolumeUp'), 6)

    def test_execute_action_isolates_persistent_volume_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            sent_paths = []

            def post_fail_vol(path):
                sent_paths.append(path)
                if path.startswith('/keypress/Volume'):
                    raise OSError('audio subsystem busy')

            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'EVENTS_FILE', data / 'events.json'),
                patch.object(tv_server, 'ensure_power_on', return_value=True),
                patch.object(tv_server, 'ecp_post', side_effect=post_fail_vol),
                patch.object(tv_server.time, 'sleep'),
            ):
                msg, picked = tv_server.execute_action('youtube', 'dQw4w9WgXcQ', volume=14)

            self.assertEqual(sent_paths[0], '/launch/837?contentId=dQw4w9WgXcQ')
            self.assertIn('Launched YouTube (dQw4w9WgXcQ)', msg)
            self.assertIn('volume 14 failed', msg)
            self.assertEqual(picked, 'dQw4w9WgXcQ')
            events = json.loads((data / 'events.json').read_text(encoding='utf-8'))
            vol_errors = [e for e in events if e.get('source') == 'remote:volume']
            self.assertEqual(len(vol_errors), 1)
            self.assertFalse(vol_errors[0]['ok'])
            self.assertEqual(vol_errors[0]['category'], 'remote')

    def test_fire_alarm_record_with_volume_persists_state_and_handles_volume_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            alarms_file = data / 'alarms.json'
            alarms_file.write_text(
                json.dumps({
                    'wake': {
                        'name': 'Wake',
                        'slug': 'wake',
                        'time': '07:30',
                        'days': 'daily',
                        'enabled': True,
                        'volume': 14,
                        'source_mode': 'sequence',
                        'sources': [
                            {'action': 'youtube', 'target': 'dQw4w9WgXcQ', 'shuffle': False},
                        ],
                    }
                }),
                encoding='utf-8',
            )
            calls_ok = []
            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'SPOTIFY_FILE', data / 'spotify.json'),
                patch.object(tv_server, 'ALARMS_FILE', alarms_file),
                patch.object(tv_server, 'EVENTS_FILE', data / 'events.json'),
                patch.object(tv_server, 'ensure_power_on', return_value=True),
                patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
                patch.object(tv_server, 'get_active_app', return_value={'id': '837', 'name': 'YouTube'}),
                patch.object(tv_server, 'get_media_player', return_value={'state': 'close', 'error': False}),
                patch.object(tv_server, 'ecp_post', side_effect=calls_ok.append),
                patch.object(tv_server.time, 'sleep'),
            ):
                msg_ok = tv_server.fire_alarm_record('wake', 'alarm:Wake', verify=True)

            self.assertIn('Launched YouTube (dQw4w9WgXcQ)', msg_ok)
            self.assertEqual(calls_ok[0], '/launch/837?contentId=dQw4w9WgXcQ')
            self.assertEqual(calls_ok[1:36], ['/keypress/VolumeDown'] * 35)
            self.assertEqual(calls_ok[36:], ['/keypress/VolumeUp'] * 14)
            saved = json.loads(alarms_file.read_text(encoding='utf-8'))['wake']
            self.assertEqual(saved['last_source_index'], 0)
            self.assertEqual(saved['last_items'], {'0': 'dQw4w9WgXcQ'})

            # Persistent volume failure still launches app and persists alarm rotation state
            alarms_file.write_text(
                json.dumps({
                    'wake': {
                        'name': 'Wake',
                        'slug': 'wake',
                        'time': '07:30',
                        'days': 'daily',
                        'enabled': True,
                        'volume': 10,
                        'source_mode': 'sequence',
                        'last_source_index': 0,
                        'sources': [
                            {'action': 'youtube', 'target': 'dQw4w9WgXcQ', 'shuffle': False},
                            {'action': 'spotify', 'target': 'spotify:track:2gKewcQZEV1fqoWH81RUDk', 'shuffle': False},
                        ],
                    }
                }),
                encoding='utf-8',
            )
            calls_fail = []

            def fail_vol(path):
                calls_fail.append(path)
                if path.startswith('/keypress/Volume'):
                    raise OSError('timeout')

            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'SPOTIFY_FILE', data / 'spotify.json'),
                patch.object(tv_server, 'ALARMS_FILE', alarms_file),
                patch.object(tv_server, 'EVENTS_FILE', data / 'events.json'),
                patch.object(tv_server, 'ensure_power_on', return_value=True),
                patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
                patch.object(tv_server, 'get_active_app', return_value={'id': '22297', 'name': 'Spotify Music'}),
                patch.object(tv_server, 'get_media_player', return_value={'state': 'play', 'error': False}),
                patch.object(tv_server, 'ecp_post', side_effect=fail_vol),
                patch.object(tv_server.time, 'sleep'),
            ):
                msg_fail = tv_server.fire_alarm_record('wake', 'alarm:Wake', verify=True)

            self.assertEqual(calls_fail[0], '/launch/22297?contentId=spotify%3Atrack%3A2gKewcQZEV1fqoWH81RUDk&mediaType=music')
            self.assertIn('Spotify playing', msg_fail)
            self.assertIn('volume 10 failed', msg_fail)
            saved_fail = json.loads(alarms_file.read_text(encoding='utf-8'))['wake']
            self.assertEqual(saved_fail['last_source_index'], 1)
            self.assertEqual(saved_fail['last_items'], {'1': 'spotify:track:2gKewcQZEV1fqoWH81RUDk'})


    def test_spotify_connect_shuffle_non_shuffle_and_fallback(self):
        playlist_uri = 'spotify:playlist:032dDV9gW2AntcpPfOAoaS'

        class FakeAPIResp:
            def __init__(self, url, payload, status=200):
                self._url = url
                self._payload = payload
                self.status = status
            def geturl(self):
                return self._url
            def read(self, _n=-1):
                return self._payload
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            sp_file = data / 'spotify.json'
            ev_file = data / 'events.json'
            sp_file.write_text(json.dumps({
                'client_id': 'testclient123456',
                'access_token': 'tok-access-secret',
                'refresh_token': 'tok-refresh-secret',
                'expires_at': 9999999999.0,
                'product': 'premium',
                'account_name': 'Kian',
            }), encoding='utf-8')

            # 1) Shuffled playlist with Web API track count and device poll retry
            api_calls = []
            ecp_calls = []
            device_polls = [0]

            def fake_urlopen(req, timeout=10):
                url = req.full_url
                method = req.get_method()
                body = json.loads(req.data.decode('utf-8')) if req.data else None
                api_calls.append((method, url, body))
                if '/v1/me/player/devices' in url:
                    device_polls[0] += 1
                    devs = [] if device_polls[0] == 1 else [
                        {'id': 'phone-1', 'name': 'Phone', 'type': 'Smartphone', 'is_active': False, 'is_restricted': False},
                        {'id': 'roku-tv-1', 'name': 'Living Room Roku', 'type': 'TV', 'is_active': False, 'is_restricted': False},
                    ]
                    return FakeAPIResp(url, json.dumps({'devices': devs}).encode('utf-8'))
                if '/v1/playlists/032dDV9gW2AntcpPfOAoaS' in url:
                    return FakeAPIResp(url, json.dumps({'items': {'total': 2}}).encode('utf-8'))
                if '/v1/me/player/play' in url or '/v1/me/player/shuffle' in url or '/v1/me/player/next' in url:
                    return FakeAPIResp(url, b'', status=204)
                raise AssertionError(f'Unexpected URL: {url}')

            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'SPOTIFY_FILE', sp_file),
                patch.object(tv_server, 'EVENTS_FILE', ev_file),
                patch.object(tv_server, 'ensure_power_on', return_value=False),
                patch.object(tv_server, 'get_tv_status', return_value={'reachable': True, 'name': 'Hisense Roku TV'}),
                patch.object(tv_server, 'get_media_player', return_value={'state': 'play'}),
                patch.object(tv_server, 'ecp_post', side_effect=ecp_calls.append),
                patch.object(tv_server.urllib.request, 'urlopen', side_effect=fake_urlopen),
                patch.object(tv_server.time, 'sleep'),
            ):
                msg, picked = tv_server.execute_action(
                    'spotify', playlist_uri, volume=5, verify=True, shuffle=True,
                    last_item=f'{playlist_uri}#pos:0',
                )

            self.assertIn('shuffling', msg)
            self.assertEqual(picked, f'{playlist_uri}#pos:1')
            self.assertEqual(ecp_calls[0], '/launch/22297')
            self.assertEqual(ecp_calls[1:36], ['/keypress/VolumeDown'] * 35)
            self.assertEqual(ecp_calls[36:], ['/keypress/VolumeUp'] * 5)
            play_call = next(c for c in api_calls if '/v1/me/player/play' in c[1])
            self.assertEqual(play_call[0], 'PUT')
            self.assertIn('device_id=roku-tv-1', play_call[1])
            self.assertEqual(play_call[2], {'context_uri': playlist_uri, 'offset': {'position': 1}})
            shuf_call = next(c for c in api_calls if '/v1/me/player/shuffle' in c[1])
            self.assertEqual(shuf_call[0], 'PUT')
            self.assertIn('state=true', shuf_call[1])
            self.assertIn('device_id=roku-tv-1', shuf_call[1])
            self.assertFalse(any('/v1/me/player/next' in c[1] for c in api_calls))

            # 2) Shuffled playlist fallback to POST /next when Web API 403 + embed unavailable
            api_calls_next = []

            def fake_urlopen_no_count(req, timeout=10):
                url = req.full_url
                method = req.get_method()
                body = json.loads(req.data.decode('utf-8')) if req.data else None
                api_calls_next.append((method, url, body))
                if '/v1/me/player/devices' in url:
                    return FakeAPIResp(url, json.dumps({'devices': [
                        {'id': 'roku-tv-1', 'name': 'Roku TV', 'type': 'TV', 'is_active': False, 'is_restricted': False},
                    ]}).encode('utf-8'))
                if '/v1/playlists/' in url:
                    raise urllib.error.HTTPError(url, 403, 'Forbidden', {}, io.BytesIO(b'{"error":{"status":403,"message":"Forbidden"}}'))
                if 'open.spotify.com/embed/' in url:
                    raise urllib.error.HTTPError(url, 404, 'Not Found', {}, io.BytesIO(b''))
                if '/v1/me/player/' in url:
                    return FakeAPIResp(url, b'', status=204)
                raise AssertionError(f'Unexpected URL: {url}')

            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'SPOTIFY_FILE', sp_file),
                patch.object(tv_server, 'EVENTS_FILE', ev_file),
                patch.object(tv_server, 'ensure_power_on', return_value=False),
                patch.object(tv_server, 'get_tv_status', return_value={'reachable': True, 'name': 'Roku TV'}),
                patch.object(tv_server, 'ecp_post'),
                patch.object(tv_server.urllib.request, 'urlopen', side_effect=fake_urlopen_no_count),
                patch.object(tv_server.time, 'sleep'),
            ):
                msg_n, picked_n = tv_server.execute_action('spotify', playlist_uri, shuffle=True)

            self.assertEqual(picked_n, playlist_uri)
            self.assertIn('shuffling', msg_n)
            play_n = next(c for c in api_calls_next if '/v1/me/player/play' in c[1])
            self.assertEqual(play_n[2], {'context_uri': playlist_uri})
            self.assertTrue(any('/v1/me/player/shuffle?state=true' in c[1] for c in api_calls_next))
            self.assertTrue(any(c[0] == 'POST' and '/v1/me/player/next' in c[1] for c in api_calls_next))

            # 3) Non-shuffled playlist explicitly disables shuffle
            api_calls_off = []

            def fake_urlopen_off(req, timeout=10):
                url = req.full_url
                method = req.get_method()
                body = json.loads(req.data.decode('utf-8')) if req.data else None
                api_calls_off.append((method, url, body))
                if '/v1/me/player/devices' in url:
                    return FakeAPIResp(url, json.dumps({'devices': [
                        {'id': 'roku-tv-1', 'name': 'Roku TV', 'type': 'TV', 'is_active': False, 'is_restricted': False},
                    ]}).encode('utf-8'))
                if '/v1/me/player/' in url:
                    return FakeAPIResp(url, b'', status=204)
                raise AssertionError(f'Unexpected URL: {url}')

            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'SPOTIFY_FILE', sp_file),
                patch.object(tv_server, 'EVENTS_FILE', ev_file),
                patch.object(tv_server, 'ensure_power_on', return_value=False),
                patch.object(tv_server, 'get_tv_status', return_value={'reachable': True, 'name': 'Roku TV'}),
                patch.object(tv_server, 'ecp_post'),
                patch.object(tv_server.urllib.request, 'urlopen', side_effect=fake_urlopen_off),
                patch.object(tv_server.time, 'sleep'),
            ):
                msg_off, _ = tv_server.execute_action('spotify', playlist_uri, shuffle=False)

            self.assertIn('shuffle off', msg_off)
            self.assertTrue(any('/v1/me/player/shuffle?state=false' in c[1] for c in api_calls_off))

            # 4) Fallback when device cannot be reached launches full playlist URI (never single track)
            ecp_fallback = []
            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'SPOTIFY_FILE', sp_file),
                patch.object(tv_server, 'EVENTS_FILE', ev_file),
                patch.object(tv_server, 'SPOTIFY_DEVICE_POLL_ATTEMPTS', 2),
                patch.object(tv_server, 'ensure_power_on', return_value=False),
                patch.object(tv_server, 'get_tv_status', return_value={'reachable': True, 'name': 'Roku TV'}),
                patch.object(tv_server, 'ecp_post', side_effect=ecp_fallback.append),
                patch.object(tv_server.urllib.request, 'urlopen', return_value=FakeAPIResp('https://api.spotify.com/v1/me/player/devices', b'{"devices": []}')),
                patch.object(tv_server.time, 'sleep'),
            ):
                msg_fb, picked_fb = tv_server.execute_action('spotify', playlist_uri, shuffle=True)

            self.assertEqual(picked_fb, playlist_uri)
            self.assertIn('Connect fallback', msg_fb)
            self.assertEqual(ecp_fallback[0], '/launch/22297')
            self.assertEqual(
                ecp_fallback[1],
                '/launch/22297?contentId=spotify%3Aplaylist%3A032dDV9gW2AntcpPfOAoaS&mediaType=music',
            )
            events = json.loads(ev_file.read_text(encoding='utf-8'))
            self.assertTrue(any(e.get('level') == 'warn' and e.get('source') == 'spotify:connect' for e in events))

            # 5) Unlinked Spotify launches full playlist URI directly and logs warning
            sp_file.unlink()
            ecp_unlinked = []
            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'SPOTIFY_FILE', sp_file),
                patch.object(tv_server, 'EVENTS_FILE', ev_file),
                patch.object(tv_server, 'ensure_power_on', return_value=False),
                patch.object(tv_server, 'ecp_post', side_effect=ecp_unlinked.append),
                patch.object(tv_server.time, 'sleep'),
            ):
                msg_un, picked_un = tv_server.execute_action('spotify', playlist_uri, shuffle=True)

            self.assertEqual(picked_un, playlist_uri)
            self.assertIn(playlist_uri, msg_un)
            self.assertEqual(
                ecp_unlinked,
                ['/launch/22297?contentId=spotify%3Aplaylist%3A032dDV9gW2AntcpPfOAoaS&mediaType=music'],
            )

    def test_spotify_token_refresh_rotation_and_invalid_grant(self):
        class FakeResp:
            def __init__(self, url, payload):
                self._url = url
                self._payload = payload
            def geturl(self):
                return self._url
            def read(self, _n=-1):
                return self._payload
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            sp_file = data / 'spotify.json'
            sp_file.write_text(json.dumps({
                'client_id': 'clientabc123',
                'access_token': 'old-access',
                'refresh_token': 'old-refresh',
                'expires_at': 100.0,
                'product': 'premium',
            }), encoding='utf-8')

            def fake_refresh(req, timeout=10):
                body = req.data.decode('utf-8')
                self.assertIn('grant_type=refresh_token', body)
                self.assertIn('refresh_token=old-refresh', body)
                return FakeResp(
                    'https://accounts.spotify.com/api/token',
                    json.dumps({
                        'access_token': 'new-access-secret',
                        'refresh_token': 'rotated-refresh-secret',
                        'expires_in': 3600,
                    }).encode('utf-8'),
                )

            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'SPOTIFY_FILE', sp_file),
                patch.object(tv_server.urllib.request, 'urlopen', side_effect=fake_refresh),
            ):
                tok, _ = tv_server._get_valid_spotify_token()
            self.assertEqual(tok, 'new-access-secret')
            saved = json.loads(sp_file.read_text(encoding='utf-8'))
            self.assertEqual(saved['refresh_token'], 'rotated-refresh-secret')

            # invalid_grant clears tokens, sets last_error, and playback falls back cleanly
            saved['expires_at'] = 100.0
            sp_file.write_text(json.dumps(saved), encoding='utf-8')

            def fake_invalid_grant(req, timeout=10):
                raise urllib.error.HTTPError(
                    req.full_url, 400, 'Bad Request', {},
                    io.BytesIO(b'{"error":"invalid_grant","error_description":"Refresh token revoked"}'),
                )

            ecp_calls = []
            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'SPOTIFY_FILE', sp_file),
                patch.object(tv_server, 'EVENTS_FILE', data / 'events.json'),
                patch.object(tv_server, 'ensure_power_on', return_value=False),
                patch.object(tv_server, 'ecp_post', side_effect=ecp_calls.append),
                patch.object(tv_server.urllib.request, 'urlopen', side_effect=fake_invalid_grant),
                patch.object(tv_server.time, 'sleep'),
            ):
                msg, picked = tv_server.execute_action('spotify', 'spotify:playlist:032dDV9gW2AntcpPfOAoaS', shuffle=True)
                after_revoked = tv_server.get_spotify_status()
            self.assertIn('Connect fallback', msg)
            self.assertEqual(picked, 'spotify:playlist:032dDV9gW2AntcpPfOAoaS')
            self.assertEqual(
                ecp_calls[1],
                '/launch/22297?contentId=spotify%3Aplaylist%3A032dDV9gW2AntcpPfOAoaS&mediaType=music',
            )
            self.assertFalse(after_revoked['connected'])
            self.assertTrue(after_revoked['last_error'])

    def test_verify_tv_run_success_polling_and_lock_safety(self):
        # 1) Power on polls until PowerOn and never holds ECP_LOCK
        lock_states = []
        dev_responses = iter([
            {'power-mode': 'DisplayOff'},
            {'power-mode': 'PowerOn'},
        ])

        def fake_dev_info():
            lock_states.append(tv_server.ECP_LOCK.locked())
            return next(dev_responses)

        with (
            patch.object(tv_server, 'get_device_info', side_effect=fake_dev_info),
            patch.object(tv_server.time, 'sleep'),
        ):
            res_on = tv_server.verify_tv_run('on')
        self.assertTrue(res_on['ok'])
        self.assertEqual(res_on['observed'], 'power-mode=PowerOn')
        self.assertEqual(lock_states, [False, False])

        # 2) Power off accepts DisplayOff / PowerOff
        with patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'DisplayOff'}):
            res_off = tv_server.verify_tv_run('off')
        self.assertTrue(res_off['ok'])

        # 3) App verifies PowerOn + active app ID
        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server, 'get_active_app', return_value={'id': 'tvinput.hdmi1', 'name': 'Computer'}),
        ):
            res_app = tv_server.verify_tv_run('app', expected_app_id='tvinput.hdmi1')
        self.assertTrue(res_app['ok'])

        # 4) YouTube and Show verify PowerOn + active app ID + media-player error is not True
        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server, 'get_active_app', return_value={'id': '837', 'name': 'YouTube'}),
            patch.object(tv_server, 'get_media_player', return_value={'state': 'close', 'error': False}),
        ):
            res_yt = tv_server.verify_tv_run('youtube')
        self.assertTrue(res_yt['ok'])

        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server, 'get_active_app', return_value={'id': '12', 'name': 'Netflix'}),
            patch.object(tv_server, 'get_media_player', return_value={'state': 'play', 'error': False}),
        ):
            res_show = tv_server.verify_tv_run('show', expected_app_id='12')
        self.assertTrue(res_show['ok'])

        # 5) Spotify without target (expect_playback=False) does not require state == 'play'
        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server, 'get_active_app', return_value={'id': '22297', 'name': 'Spotify Music'}),
        ):
            res_sp_app = tv_server.verify_tv_run('spotify', expect_playback=False)
        self.assertTrue(res_sp_app['ok'])

        # 6) Spotify with target (expect_playback=True) requires state == 'play' and error is False
        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server, 'get_active_app', return_value={'id': '22297', 'name': 'Spotify Music'}),
            patch.object(tv_server, 'get_media_player', return_value={'state': 'play', 'error': False}),
        ):
            res_sp_play = tv_server.verify_tv_run('spotify', expect_playback=True)
        self.assertTrue(res_sp_play['ok'])

    def test_verify_tv_run_failures_ecp_errors_and_bounded_timeout(self):
        # 1) Wrong power states
        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'DisplayOff'}),
            patch.object(tv_server.time, 'sleep'),
        ):
            res = tv_server.verify_tv_run('on')
        self.assertFalse(res['ok'])
        self.assertIn('DisplayOff', res['reason'])
        self.assertIn('PowerOn', res['expected'])

        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server.time, 'sleep'),
        ):
            res = tv_server.verify_tv_run('off')
        self.assertFalse(res['ok'])
        self.assertIn('PowerOn', res['reason'])

        # 2) Wrong active app for app/youtube/show
        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server, 'get_active_app', return_value={'id': 'Home', 'name': 'Home'}),
            patch.object(tv_server.time, 'sleep'),
        ):
            res_yt = tv_server.verify_tv_run('youtube')
            res_show = tv_server.verify_tv_run('show', expected_app_id='12')
            res_app = tv_server.verify_tv_run('app', expected_app_id='tvinput.hdmi1')
        self.assertFalse(res_yt['ok'])
        self.assertFalse(res_show['ok'])
        self.assertFalse(res_app['ok'])
        self.assertIn('837', res_yt['expected'])

        # 3) Media player error=True on youtube/show/spotify
        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server, 'get_active_app', return_value={'id': '837', 'name': 'YouTube'}),
            patch.object(tv_server, 'get_media_player', return_value={'state': 'close', 'error': True}),
            patch.object(tv_server.time, 'sleep'),
        ):
            res_err = tv_server.verify_tv_run('youtube')
        self.assertFalse(res_err['ok'])
        self.assertIn('error', res_err['reason'].lower())

        # 4) Spotify playback unconfirmed or error=True
        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server, 'get_active_app', return_value={'id': '22297', 'name': 'Spotify Music'}),
            patch.object(tv_server, 'get_media_player', return_value={'state': 'pause', 'error': False}),
            patch.object(tv_server.time, 'sleep'),
        ):
            res_sp_pause = tv_server.verify_tv_run('spotify', expect_playback=True)
        self.assertFalse(res_sp_pause['ok'])
        self.assertIn('pause', res_sp_pause['reason'])

        with (
            patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
            patch.object(tv_server, 'get_active_app', return_value={'id': '22297', 'name': 'Spotify Music'}),
            patch.object(tv_server, 'get_media_player', return_value={'state': 'play', 'error': True}),
            patch.object(tv_server.time, 'sleep'),
        ):
            res_sp_err = tv_server.verify_tv_run('spotify', expect_playback=True)
        self.assertFalse(res_sp_err['ok'])

        # 5) ECP exceptions are caught, retried, and sanitized on timeout
        for exc in (
            OSError('connection\nrefused\tby host'),
            RuntimeError('Roku ECP GET /query/device-info returned HTTP 503'),
            http.client.HTTPException('bad status line'),
            ET.ParseError('syntax error: line 1'),
        ):
            with (
                patch.object(tv_server, 'get_device_info', side_effect=exc),
                patch.object(tv_server.time, 'sleep'),
            ):
                res_exc = tv_server.verify_tv_run('on')
            self.assertFalse(res_exc['ok'])
            self.assertNotIn('\n', res_exc['reason'])
            self.assertNotIn('\t', res_exc['reason'])
            self.assertIn('ECP error', res_exc['reason'])

        # 6) Real bounded timeout never hangs
        t_start = tv_server.time.monotonic()
        with patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'DisplayOff'}):
            res_bounded = tv_server.verify_tv_run('on', timeout_s=0.05, interval_s=0.01)
        elapsed = tv_server.time.monotonic() - t_start
        self.assertFalse(res_bounded['ok'])
        self.assertLess(elapsed, 0.5)

    def test_alarm_and_timer_post_run_verification_logging(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            alarms_file = data / 'alarms.json'
            events_file = data / 'events.json'
            alarms_file.write_text(
                json.dumps({
                    'wake-sp': {
                        'name': 'Wake Spotify',
                        'slug': 'wake-sp',
                        'time': '07:30',
                        'days': 'daily',
                        'enabled': True,
                        'volume': 12,
                        'source_mode': 'sequence',
                        'sources': [
                            {'action': 'spotify', 'target': 'spotify:track:2gKewcQZEV1fqoWH81RUDk', 'shuffle': False},
                        ],
                    }
                }),
                encoding='utf-8',
            )

            # 1) Unconfirmed Spotify alarm playback after retry + volume failure logs ok=False without hiding verify error
            def post_fail_vol(path):
                if path.startswith('/keypress/Volume'):
                    raise OSError('audio busy')

            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'SPOTIFY_FILE', data / 'spotify.json'),
                patch.object(tv_server, 'ALARMS_FILE', alarms_file),
                patch.object(tv_server, 'EVENTS_FILE', events_file),
                patch.object(tv_server, 'ensure_power_on', return_value=False),
                patch.object(tv_server, 'ecp_post', side_effect=post_fail_vol),
                patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
                patch.object(tv_server, 'get_active_app', return_value={'id': '22297', 'name': 'Spotify Music'}),
                patch.object(tv_server, 'get_media_player', return_value={'state': 'close', 'error': False}),
                patch.object(tv_server.time, 'sleep'),
            ):
                msg = tv_server.fire_alarm_record('wake-sp', 'alarm:Wake Spotify', verify=True)

            self.assertIn('playback unconfirmed', msg)
            self.assertIn('volume 12 failed', msg)
            events = json.loads(events_file.read_text(encoding='utf-8'))
            alarm_ev = next(e for e in events if e['source'] == 'alarm:Wake Spotify')
            self.assertFalse(alarm_ev['ok'])
            self.assertEqual(alarm_ev['level'], 'error')
            self.assertIs(alarm_ev['details']['verified'], False)
            self.assertIn('Spotify playback unconfirmed', alarm_ev['details']['verify_reason'])
            self.assertTrue(alarm_ev['details']['expected'])
            self.assertTrue(alarm_ev['details']['observed'])
            vol_ev = next(e for e in events if e['source'] == 'remote:volume')
            self.assertFalse(vol_ev['ok'])

            # 2) Successful background timer logs ok=True with details['verified'] is True and exits thread cleanly
            events_file.write_text('[]', encoding='utf-8')
            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'EVENTS_FILE', events_file),
                patch.object(tv_server, 'ecp_post'),
                patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'DisplayOff'}),
                patch.object(tv_server.time, 'sleep'),
            ):
                th_ok = tv_server.run_background_timer({'name': 'Sleep', 'slug': 'sleep', 'action': 'off', 'target': ''})
                th_ok.join(timeout=2.0)
            self.assertFalse(th_ok.is_alive())
            timer_events = json.loads(events_file.read_text(encoding='utf-8'))
            self.assertTrue(timer_events[0]['ok'])
            self.assertEqual(timer_events[0]['level'], 'info')
            self.assertIs(timer_events[0]['details']['verified'], True)

            # 3) Failed background timer (TV stayed PowerOn after off) logs ok=False error event
            events_file.write_text('[]', encoding='utf-8')
            with (
                patch.object(tv_server, 'DATA_DIR', data),
                patch.object(tv_server, 'EVENTS_FILE', events_file),
                patch.object(tv_server, 'ecp_post'),
                patch.object(tv_server, 'get_device_info', return_value={'power-mode': 'PowerOn'}),
                patch.object(tv_server.time, 'sleep'),
            ):
                th_fail = tv_server.run_background_timer({'name': 'Sleep', 'slug': 'sleep', 'action': 'off', 'target': ''})
                th_fail.join(timeout=2.0)
            self.assertFalse(th_fail.is_alive())
            timer_fail_events = json.loads(events_file.read_text(encoding='utf-8'))
            self.assertFalse(timer_fail_events[0]['ok'])
            self.assertEqual(timer_fail_events[0]['level'], 'error')
            self.assertIs(timer_fail_events[0]['details']['verified'], False)
            self.assertIn('PowerOn', timer_fail_events[0]['details']['verify_reason'])


class TVServerHTTPAndCLITests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data = Path(self.tmp.name)

        def fake_preview(action: str, target: str, hint_name: str = ''):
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
            if action == 'show':
                info = tv_server.parse_show_target(target)
                return {
                    'title': hint_name or info['slug_title'] or info['provider_name'],
                    'author': info['provider_name'],
                    'thumbnail': 'https://static.tvmaze.com/uploads/images/medium_portrait/548/1371406.jpg',
                    'kind': info['media_type'],
                    'provider': 'show',
                    'app_id': info['app_id'],
                }
            if action == 'app':
                return {
                    'title': 'Computer',
                    'author': 'TV App',
                    'thumbnail': '/api/app-icon/tvinput.hdmi1',
                    'kind': 'app',
                    'provider': 'app',
                    'app_id': 'tvinput.hdmi1',
                }
            return None

        tv_state = {
            'power_mode': 'PowerOn',
            'active_app': {'id': '22297', 'name': 'Spotify Music'},
            'player': {'state': 'play', 'error': False, 'position_ms': 1000, 'duration_ms': 0},
        }
        self.tv_state = tv_state
        app_names = {
            '22297': 'Spotify Music',
            '837': 'YouTube',
            '551012': 'Apple TV',
            'tvinput.hdmi1': 'Computer',
            '12': 'Netflix',
            '13': 'Prime Video',
            '151908': 'The Roku Channel',
        }

        def fake_ecp_post(path: str):
            if path == '/keypress/PowerOff':
                tv_state['power_mode'] = 'DisplayOff'
            elif path == '/keypress/PowerOn':
                tv_state['power_mode'] = 'PowerOn'
            elif path.startswith('/launch/'):
                tv_state['power_mode'] = 'PowerOn'
                launched_id = path[len('/launch/'):].split('?', 1)[0]
                tv_state['active_app'] = {
                    'id': launched_id,
                    'name': app_names.get(launched_id, launched_id),
                }
                tv_state['player'] = {'state': 'play', 'error': False, 'position_ms': 1000, 'duration_ms': 0}

        patches = [
            patch.object(tv_server, 'DATA_DIR', data),
            patch.object(tv_server, 'ALARMS_FILE', data / 'alarms.json'),
            patch.object(tv_server, 'TIMERS_FILE', data / 'timers.json'),
            patch.object(tv_server, 'PRESETS_FILE', data / 'presets.json'),
            patch.object(tv_server, 'EVENTS_FILE', data / 'events.json'),
            patch.object(tv_server, 'META_CACHE_FILE', data / 'meta_cache.json'),
            patch.object(tv_server, 'SPOTIFY_FILE', data / 'spotify.json'),
            patch.object(tv_server, 'SPOTIFY_PKCE_STATES', {}),
            patch.object(tv_server, 'APP_ICON_CACHE', {}),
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
                {'id': '551012', 'type': 'appl', 'name': 'Apple TV'},
            ]),
            patch.object(tv_server, 'ensure_power_on', return_value=None),
            patch.object(tv_server, 'get_device_info', side_effect=lambda: {'power-mode': tv_state['power_mode'], 'user-device-name': 'Test TV'}),
            patch.object(tv_server, 'get_active_app', side_effect=lambda: dict(tv_state['active_app'])),
            patch.object(tv_server, 'get_media_player', side_effect=lambda: dict(tv_state['player'])),
            patch.object(tv_server, 'ecp_post', side_effect=fake_ecp_post),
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

    def test_app_icon_endpoint_validates_known_app_ids(self):
        with patch.object(tv_server, 'get_app_icon', return_value=('image/png', b'\x89PNGmockicon')) as mock_icon:
            status, headers, body = self.raw_request('GET', '/api/app-icon/551012')
            self.assertEqual(status, 200)
            self.assertEqual(headers['Content-Type'], 'image/png')
            self.assertEqual(body, b'\x89PNGmockicon')
            mock_icon.assert_called_once_with('551012')
        st_bad, _, _ = self.raw_request('GET', '/api/app-icon/not-an-installed-app')
        self.assertEqual(st_bad, 404)
        with self.assertRaises(ValueError):
            tv_server.get_app_icon('../etc/passwd')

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

        rc, _ = run(['alarm', 'test', 'Weekday Wake'])
        self.assertEqual(rc, 0)

        rc, out = run([
            'alarm', 'edit', 'Weekday Wake',
            '--name', 'Custom Mix', '--time', '08:15', '--days', 'Tue,Thu',
            '--source', 'youtube:https://www.youtube.com/watch?v=dQw4w9WgXcQ:shuffle',
            '--source', 'app:hdmi1', '--source-mode', 'sequence', '--volume', '19',
        ])
        self.assertEqual(rc, 0)
        self.assertIn('Custom Mix', out)

        rc, out = run(['alarm', 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('Custom Mix', out)
        self.assertIn('Tue,Thu @ 8:15 AM', out)
        self.assertIn('rotate(2)', out)
        self.assertIn('Morning Lo-Fi Mix', out)
        self.assertIn('vol=19', out)

        raw_alarms = json.loads((Path(self.tmp.name) / 'alarms.json').read_text(encoding='utf-8'))
        self.assertIsNone(raw_alarms['custom-mix']['last_source_index'])
        self.assertEqual(raw_alarms['custom-mix']['last_items'], {})

        rc, out = run(['preset', 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('Rap, Modern + 3', out)
        self.assertIn('[fav]', out)

        rc, out = run([
            'preset', 'add', '--action', 'show',
            '--target', 'https://tv.apple.com/us/show/severance/umc.cmc.1srk2goyh2q2zdxcx605w8vtx',
            '--favorite',
        ])
        self.assertEqual(rc, 0)
        self.assertIn("Saved preset 'Severance'", out)

        rc, out = run([
            'preset', 'add', '--action', 'spotify',
            '--target', 'https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS',
        ])
        self.assertEqual(rc, 0)
        self.assertIn("Saved preset 'Rap, Modern + 3'", out)
        rc, _ = run(['preset', 'rm', 'Rap, Modern + 3'])
        self.assertEqual(rc, 0)

        rc, out = run(['preset', 'unfavorite', 'Severance'])
        self.assertEqual(rc, 0)
        rc, out = run(['preset', 'favorite', 'Severance'])
        self.assertEqual(rc, 0)
        rc, out = run(['preset', 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('[fav] Severance', out)
        rc, _ = run(['preset', 'run', 'Severance'])
        self.assertEqual(rc, 0)

        rc, out = run([
            'preset', 'edit', 'Severance', '--name', 'Severance S2',
            '--volume', '16', '--no-favorite',
        ])
        self.assertEqual(rc, 0)
        self.assertIn('Severance S2', out)
        rc, out = run(['preset', 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('Severance S2', out)
        self.assertIn('vol=16', out)
        self.assertNotIn('[fav] Severance S2', out)

        rc, _ = run(['preset', 'rm', 'Severance S2'])
        self.assertEqual(rc, 0)

        rc, _ = run(['alarm', 'rm', 'Custom Mix'])
        self.assertEqual(rc, 0)

        rc, _ = run(['timer', 'sleep', '45m'])
        self.assertEqual(rc, 0)
        rc, out = run(['timer', 'list'])
        self.assertEqual(rc, 0)
        self.assertIn('sleep', out)
        rc, _ = run(['timer', 'cancel', 'sleep'])
        self.assertEqual(rc, 0)

    def test_preset_linked_alarm_sources_and_patch(self):
        st_pr, _, pr_body = self.raw_request(
            'POST',
            '/api/presets',
            json.dumps({
                'name': 'Wake Mix',
                'action': 'spotify',
                'target': 'https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS',
                'shuffle': True,
            }).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_pr, 200, pr_body)
        preset_slug = json.loads(pr_body)['preset']['slug']

        st_al, _, al_body = self.raw_request(
            'POST',
            '/api/alarms',
            json.dumps({
                'name': 'Preset Linked Wake',
                'time': '07:45',
                'days': 'weekdays',
                'sources': [{'preset_slug': preset_slug, 'shuffle': True}],
            }).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_al, 200, al_body)
        created = json.loads(al_body)['alarm']
        self.assertEqual(created['sources'][0]['preset_slug'], preset_slug)
        self.assertEqual(created['sources'][0]['preset_name'], 'Wake Mix')
        self.assertEqual(created['sources'][0]['action'], 'spotify')
        self.assertEqual(created['sources'][0]['target'], 'spotify:playlist:032dDV9gW2AntcpPfOAoaS')

        st_patch, _, patch_body = self.raw_request(
            'PATCH',
            f'/api/alarms/{created["slug"]}',
            json.dumps({
                'sources': [{'preset_slug': preset_slug, 'shuffle': False}],
                'volume': 18,
            }).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_patch, 200, patch_body)
        patched = json.loads(patch_body)['alarm']
        self.assertEqual(patched['sources'][0]['preset_slug'], preset_slug)
        self.assertFalse(patched['sources'][0]['shuffle'])
        self.assertEqual(patched['volume'], 18)

    def test_logs_endpoint_filtering_and_clear_csrf(self):
        status, _, body = self.raw_request(
            'POST',
            '/api/power',
            b'{"action":"on"}',
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(status, 200, body)
        status, _, err_body = self.raw_request(
            'POST',
            '/api/power',
            b'{"action":"bogus"}',
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(status, 400, err_body)

        st_all, _, raw_logs = self.raw_request('GET', '/api/logs?limit=50')
        self.assertEqual(st_all, 200, raw_logs)
        logs_payload = json.loads(raw_logs)
        self.assertGreaterEqual(logs_payload['total'], 2)
        self.assertIn('remote', logs_payload['counts'])
        remote_hits = [e for e in logs_payload['logs'] if e['source'] == 'remote:power']
        self.assertTrue(remote_hits)
        self.assertIsInstance(remote_hits[0]['duration_ms'], int)
        self.assertEqual(remote_hits[0]['details'].get('action'), 'on')

        st_err, _, raw_errs = self.raw_request('GET', '/api/logs?level=error&q=action')
        self.assertEqual(st_err, 200, raw_errs)
        err_logs = json.loads(raw_errs)['logs']
        self.assertTrue(err_logs)
        self.assertTrue(all(not e['ok'] for e in err_logs))

        st_csrf, _, _ = self.raw_request(
            'DELETE',
            '/api/logs',
            headers={'Sec-Fetch-Site': 'cross-site'},
        )
        self.assertEqual(st_csrf, 403)

        st_del, _, raw_del = self.raw_request('DELETE', '/api/logs')
        self.assertEqual(st_del, 200, raw_del)
        _, _, after_del = self.raw_request('GET', '/api/logs')
        after_payload = json.loads(after_del)
        self.assertEqual(after_payload['total'], 1)
        self.assertEqual(after_payload['logs'][0]['message'], 'Cleared logs')

    def test_detect_media_action_and_unified_play_and_preset(self):
        self.assertEqual(tv_server.detect_media_action('https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS'), 'spotify')
        self.assertEqual(tv_server.detect_media_action('spotify:track:2gKewcQZEV1fqoWH81RUDk'), 'spotify')
        self.assertEqual(tv_server.detect_media_action('https://youtu.be/dQw4w9WgXcQ'), 'youtube')
        self.assertEqual(tv_server.detect_media_action('PL1234567890abcdef'), 'youtube')
        self.assertEqual(tv_server.detect_media_action('https://www.primevideo.com/detail/0N4FTQ4SLZT4K8KO6HFP7XSI1D'), 'show')
        self.assertEqual(tv_server.detect_media_action('https://therokuchannel.roku.com/details/10e1bde7c1d956d494b83d0e54b1c962/murder-house-flip'), 'show')
        self.assertEqual(tv_server.detect_media_action('roku:10e1bde7c1d956d494b83d0e54b1c962'), 'show')
        self.assertEqual(tv_server.detect_media_action('hdmi1'), 'app')

        st_play, _, play_body = self.raw_request(
            'POST',
            '/api/play',
            json.dumps({'target': 'https://youtu.be/dQw4w9WgXcQ'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_play, 200, play_body)
        self.assertIn('YouTube', json.loads(play_body)['message'])

        st_pr, _, pr_body = self.raw_request(
            'POST',
            '/api/presets',
            json.dumps({'target': 'https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_pr, 200, pr_body)
        self.assertEqual(json.loads(pr_body)['preset']['action'], 'spotify')

    def test_search_endpoint_and_validation(self):
        with patch.object(tv_server, 'ecp_post') as mock_post:
            st, _, body = self.raw_request(
                'POST',
                '/api/search',
                json.dumps({'keyword': 'House MD'}).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(st, 200, body)
            self.assertIn("House MD", json.loads(body)['message'])
            mock_post.assert_called_with('/search/browse?keyword=House%20MD&launch=true')

        st_empty, _, _ = self.raw_request(
            'POST',
            '/api/search',
            json.dumps({'keyword': '   '}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_empty, 400)

        st_ctrl, _, _ = self.raw_request(
            'POST',
            '/api/search',
            json.dumps({'keyword': 'House\nMD'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_ctrl, 400)

        st_csrf, _, _ = self.raw_request(
            'POST',
            '/api/search',
            json.dumps({'keyword': 'House'}).encode('utf-8'),
            headers={'Content-Type': 'application/json', 'Sec-Fetch-Site': 'cross-site'},
        )
        self.assertEqual(st_csrf, 403)

    def test_spotify_oauth_pkce_endpoints_and_redaction(self):
        import urllib.parse

        # 1) Redirect URI derivation: loopback http vs ts.net / X-Forwarded-Proto https
        st_loop, _, body_loop = self.raw_request('GET', '/api/spotify/status')
        self.assertEqual(st_loop, 200)
        loop_data = json.loads(body_loop)
        self.assertTrue(loop_data['redirect_uri'].startswith('http://127.0.0.1:'))
        self.assertTrue(loop_data['redirect_uri'].endswith('/api/spotify/callback'))
        self.assertFalse(loop_data['connected'])

        st_ts, _, body_ts = self.raw_request(
            'GET', '/api/spotify/status',
            headers={'Host': 'tv.tail3a78b9.ts.net', 'X-Forwarded-Proto': 'https'},
        )
        self.assertEqual(st_ts, 200)
        self.assertEqual(json.loads(body_ts)['redirect_uri'], 'https://tv.tail3a78b9.ts.net/api/spotify/callback')

        # 2) auth/start validates client_id
        st_bad_cid, _, _ = self.raw_request(
            'POST', '/api/spotify/auth/start',
            json.dumps({'client_id': 'bad id!'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_bad_cid, 400)

        st_start, _, body_start = self.raw_request(
            'POST', '/api/spotify/auth/start',
            json.dumps({'client_id': 'spotifyclient999'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_start, 200, body_start)
        start_data = json.loads(body_start)
        auth_url = urllib.parse.urlsplit(start_data['authorize_url'])
        auth_qs = urllib.parse.parse_qs(auth_url.query)
        self.assertEqual(auth_url.netloc, 'accounts.spotify.com')
        self.assertEqual(auth_qs['client_id'], ['spotifyclient999'])
        self.assertEqual(auth_qs['code_challenge_method'], ['S256'])
        state_val = auth_qs['state'][0]
        for scope in ('user-read-playback-state', 'user-modify-playback-state', 'playlist-read-private', 'playlist-read-collaborative'):
            self.assertIn(scope, auth_qs['scope'][0].split())

        # 3) Invalid state rejected without calling token endpoint
        with patch.object(tv_server.urllib.request, 'urlopen') as mock_open:
            st_inv, hdr_inv, _ = self.raw_request('GET', '/api/spotify/callback?code=authcode123&state=wrong-state')
            self.assertEqual(st_inv, 303)
            self.assertIn('spotify_error=', hdr_inv['Location'])
            mock_open.assert_not_called()

        # 4) Valid callback exchanges code + verifier, fetches /v1/me, persists 0600 spotify.json
        class FakeResp:
            def __init__(self, url, payload):
                self._url = url
                self._payload = payload
            def geturl(self):
                return self._url
            def read(self, _n=-1):
                return self._payload
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        token_req_bodies = []

        def fake_oauth_urlopen(req, timeout=10):
            if req.full_url == tv_server.SPOTIFY_TOKEN_URL:
                token_req_bodies.append(req.data.decode('utf-8'))
                return FakeResp(req.full_url, json.dumps({
                    'access_token': 'secret-access-token-xyz',
                    'refresh_token': 'secret-refresh-token-xyz',
                    'expires_in': 3600,
                    'scope': 'user-read-playback-state user-modify-playback-state',
                }).encode('utf-8'))
            if req.full_url == 'https://api.spotify.com/v1/me':
                return FakeResp(req.full_url, json.dumps({
                    'display_name': 'Kian',
                    'product': 'premium',
                }).encode('utf-8'))
            if req.full_url == 'https://api.spotify.com/v1/me/player/devices':
                return FakeResp(req.full_url, json.dumps({
                    'devices': [
                        {'id': 'roku-123', 'name': 'Hisense Roku TV', 'type': 'TV', 'is_active': False, 'is_restricted': False, 'volume_percent': 30},
                    ]
                }).encode('utf-8'))
            raise AssertionError(f'Unexpected URL: {req.full_url}')

        with patch.object(tv_server.urllib.request, 'urlopen', side_effect=fake_oauth_urlopen):
            st_cb, hdr_cb, _ = self.raw_request('GET', f'/api/spotify/callback?code=authcode123&state={urllib.parse.quote(state_val)}')
        self.assertEqual(st_cb, 303)
        self.assertEqual(hdr_cb['Location'], '/?spotify=connected#media')
        self.assertIn('code_verifier=', token_req_bodies[0])

        sp_file = Path(self.tmp.name) / 'spotify.json'
        self.assertEqual(sp_file.stat().st_mode & 0o777, 0o600)

        # Replay of same state must be rejected
        st_replay, hdr_replay, _ = self.raw_request('GET', f'/api/spotify/callback?code=authcode123&state={urllib.parse.quote(state_val)}')
        self.assertEqual(st_replay, 303)
        self.assertIn('spotify_error=', hdr_replay['Location'])

        # Expired state must be rejected
        st_start2, _, body_start2 = self.raw_request(
            'POST', '/api/spotify/auth/start',
            json.dumps({'client_id': 'spotifyclient999'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_start2, 200)
        exp_state = urllib.parse.parse_qs(urllib.parse.urlsplit(json.loads(body_start2)['authorize_url']).query)['state'][0]
        tv_server.SPOTIFY_PKCE_STATES[exp_state]['expires_at'] = 1.0
        st_exp, hdr_exp, _ = self.raw_request('GET', f'/api/spotify/callback?code=authcode999&state={urllib.parse.quote(exp_state)}')
        self.assertEqual(st_exp, 303)
        self.assertIn('spotify_error=', hdr_exp['Location'])

        # 5) Devices & config persistence
        with patch.object(tv_server.urllib.request, 'urlopen', side_effect=fake_oauth_urlopen):
            st_dev, _, body_dev = self.raw_request('GET', '/api/spotify/devices')
        self.assertEqual(st_dev, 200)
        self.assertEqual(json.loads(body_dev)['devices'][0]['id'], 'roku-123')

        st_cfg, _, body_cfg = self.raw_request(
            'PATCH', '/api/spotify/config',
            json.dumps({'device_id': 'roku-123', 'device_name': 'Hisense Roku TV'}).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_cfg, 200, body_cfg)
        self.assertEqual(json.loads(body_cfg)['spotify']['device_id'], 'roku-123')

        # 6) Redaction: tokens, auth code, and PKCE verifiers never appear in state, status, or logs
        _, _, raw_status = self.raw_request('GET', '/api/spotify/status')
        _, _, raw_state = self.raw_request('GET', '/api/state?fast=1')
        _, _, raw_logs = self.raw_request('GET', '/api/logs')
        for secret in ('secret-access-token-xyz', 'secret-refresh-token-xyz', 'authcode123', 'code_verifier'):
            self.assertNotIn(secret, raw_status.decode('utf-8'))
            self.assertNotIn(secret, raw_state.decode('utf-8'))
            self.assertNotIn(secret, raw_logs.decode('utf-8'))
        state_sp = json.loads(raw_state)['spotify']
        self.assertTrue(state_sp['connected'])
        self.assertEqual(state_sp['account_name'], 'Kian')
        self.assertEqual(state_sp['device_id'], 'roku-123')

        # 7) Disconnect clears tokens cleanly
        st_disc, _, body_disc = self.raw_request(
            'POST', '/api/spotify/disconnect', b'{}',
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_disc, 200, body_disc)
        self.assertFalse(json.loads(body_disc)['spotify']['connected'])

        st_del, _, body_del = self.raw_request('DELETE', '/api/spotify')
        self.assertEqual(st_del, 200, body_del)
        self.assertFalse(json.loads(body_del)['spotify']['connected'])

    def test_post_run_verification_success_all_actions_and_endpoints(self):
        # Power on & off
        for act in ('on', 'off'):
            st, _, raw = self.raw_request(
                'POST', '/api/power', json.dumps({'action': act}).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(st, 200, raw)
            payload = json.loads(raw)
            self.assertTrue(payload['ok'])
            self.assertIs(payload['verified'], True)
            self.assertNotIn('verify_error', payload)

        # Direct media playback via /api/play and /api/app across app, youtube, show, spotify
        for path, body in (
            ('/api/app', {'target': 'hdmi1'}),
            ('/api/play', {'target': 'https://youtu.be/dQw4w9WgXcQ'}),
            ('/api/play', {'target': 'https://tv.apple.com/us/show/severance/umc.cmc.1srk2goyh2q2zdxcx605w8vtx'}),
            ('/api/play', {'target': 'https://open.spotify.com/playlist/032dDV9gW2AntcpPfOAoaS'}),
        ):
            st, _, raw = self.raw_request(
                'POST', path, json.dumps(body).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(st, 200, raw)
            payload = json.loads(raw)
            self.assertTrue(payload['ok'])
            self.assertIs(payload['verified'], True)

        # Preset run (default morning-spotify)
        st_pr, _, raw_pr = self.raw_request(
            'POST', '/api/presets/morning-spotify/run', b'{}',
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_pr, 200, raw_pr)
        self.assertIs(json.loads(raw_pr)['verified'], True)

        # Alarm test
        st_al, _, raw_al = self.raw_request(
            'POST', '/api/alarms',
            json.dumps({
                'name': 'Verify OK',
                'time': '08:00',
                'days': 'daily',
                'sources': [{'action': 'youtube', 'target': 'https://youtu.be/dQw4w9WgXcQ'}],
            }).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_al, 200, raw_al)
        st_test, _, raw_test = self.raw_request(
            'POST', '/api/alarms/verify-ok/test', b'{}',
            headers={'Content-Type': 'application/json'},
        )
        self.assertEqual(st_test, 200, raw_test)
        self.assertIs(json.loads(raw_test)['verified'], True)

        _, _, raw_logs = self.raw_request('GET', '/api/logs?limit=50')
        logs = json.loads(raw_logs)['logs']
        verified_runs = [e for e in logs if e.get('details') and 'verified' in e['details']]
        self.assertGreaterEqual(len(verified_runs), 8)
        self.assertTrue(all(e['ok'] and e['level'] == 'info' and e['details']['verified'] is True for e in verified_runs))

    def test_post_run_verification_failures_log_errors_across_all_endpoints(self):
        with (
            patch.object(tv_server, 'RUN_VERIFY_TIMEOUT_S', 0.02),
            patch.object(tv_server, 'RUN_VERIFY_INTERVAL_S', 0.0),
            patch.object(tv_server, 'ecp_post', return_value=None),
        ):
            # 1) TV stays DisplayOff after /api/power on
            self.tv_state['power_mode'] = 'DisplayOff'
            st, _, raw = self.raw_request(
                'POST', '/api/power', b'{"action":"on"}',
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(st, 200, raw)
            d_on = json.loads(raw)
            self.assertTrue(d_on['ok'])
            self.assertIs(d_on['verified'], False)
            self.assertIn('DisplayOff', d_on['verify_error'])

            # 2) TV stays PowerOn after /api/power off
            self.tv_state['power_mode'] = 'PowerOn'
            st, _, raw = self.raw_request(
                'POST', '/api/power', b'{"action":"off"}',
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(st, 200, raw)
            self.assertIs(json.loads(raw)['verified'], False)

            # 3) Wrong active-app after /api/play (youtube, show, app)
            self.tv_state['power_mode'] = 'PowerOn'
            self.tv_state['active_app'] = {'id': 'Home', 'name': 'Home'}
            for target in (
                'https://youtu.be/dQw4w9WgXcQ',
                'https://tv.apple.com/us/show/severance/umc.cmc.1srk2goyh2q2zdxcx605w8vtx',
                'hdmi1',
            ):
                st, _, raw = self.raw_request(
                    'POST', '/api/play', json.dumps({'target': target}).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                )
                self.assertEqual(st, 200, raw)
                d_play = json.loads(raw)
                self.assertIs(d_play['verified'], False)
                self.assertIn('Active app', d_play['verify_error'])

            # 4) media-player error=True after /api/play youtube
            self.tv_state['active_app'] = {'id': '837', 'name': 'YouTube'}
            self.tv_state['player'] = {'state': 'close', 'error': True}
            st, _, raw = self.raw_request(
                'POST', '/api/play', json.dumps({'target': 'https://youtu.be/dQw4w9WgXcQ'}).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(st, 200, raw)
            self.assertIs(json.loads(raw)['verified'], False)

            # 5) Unconfirmed Spotify playback on /api/play
            self.tv_state['active_app'] = {'id': '22297', 'name': 'Spotify Music'}
            self.tv_state['player'] = {'state': 'close', 'error': False}
            st, _, raw = self.raw_request(
                'POST', '/api/play', json.dumps({'target': 'spotify:track:2gKewcQZEV1fqoWH81RUDk'}).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(st, 200, raw)
            self.assertIs(json.loads(raw)['verified'], False)

            # 6) Preset run with ECP error during verification
            with patch.object(tv_server, 'get_device_info', side_effect=OSError('proxy unreachable')):
                st_pr, _, raw_pr = self.raw_request(
                    'POST', '/api/presets/morning-spotify/run', b'{}',
                    headers={'Content-Type': 'application/json'},
                )
            self.assertEqual(st_pr, 200, raw_pr)
            d_pr = json.loads(raw_pr)
            self.assertIs(d_pr['verified'], False)
            self.assertIn('proxy unreachable', d_pr['verify_error'])

            # 7) Alarm test with wrong active-app
            st_al, _, _ = self.raw_request(
                'POST', '/api/alarms',
                json.dumps({
                    'name': 'Verify Fail',
                    'time': '08:05',
                    'days': 'daily',
                    'sources': [{'action': 'youtube', 'target': 'https://youtu.be/dQw4w9WgXcQ'}],
                }).encode('utf-8'),
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(st_al, 200)
            self.tv_state['active_app'] = {'id': 'Home', 'name': 'Home'}
            st_test, _, raw_test = self.raw_request(
                'POST', '/api/alarms/verify-fail/test', b'{}',
                headers={'Content-Type': 'application/json'},
            )
            self.assertEqual(st_test, 200, raw_test)
            d_test = json.loads(raw_test)
            self.assertIs(d_test['verified'], False)
            self.assertIn('837', d_test['verify_error'])

        _, _, raw_errs = self.raw_request('GET', '/api/logs?level=error&limit=50')
        err_logs = json.loads(raw_errs)['logs']
        err_sources = {e['source'] for e in err_logs}
        for expected_source in ('remote:power', 'youtube', 'show', 'app', 'spotify', 'preset:Morning Spotify', 'test:verify-fail'):
            self.assertIn(expected_source, err_sources)
        for ev in err_logs:
            self.assertFalse(ev['ok'])
            self.assertEqual(ev['level'], 'error')
            self.assertIs(ev['details']['verified'], False)
            self.assertTrue(ev['details'].get('verify_reason'))
            self.assertTrue(ev['details'].get('expected'))
            self.assertTrue(ev['details'].get('observed'))
