"""Фильтры Jackett, выбор серии и диалог. Сеть не используется."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
os.environ['ASSISTANT_DB'] = str(Path(_TMP.name) / 'media.sqlite3')

import jackett
import media_voice
import tmdb
import torrserver


def _cfg(**extra):
    cfg = {
        'exclude': ['hevc', 'h265', 'x265', 'hdr', 'hdr10', 'dv', 'dolby vision', 'dts', '10bit', 'av1', 'remux'],
        'prefer': ['x264', 'h264', 'avc', 'aac', 'mp3', 'web-dl', 'bdrip'],
        'min_seeders': 5,
        'max_gb': 15,
        'max_ep_gb': 60,
        'max_height': 1080,
        'allow_mkv': True,
        'lang': ['rus', 'дубляж', 'dub'],
        'limit': 5,
    }
    cfg.update(extra)
    return cfg


def _item(title, seeders=20, size_gb=4, magnet='magnet:?xt=urn:btih:abc'):
    return {'title': title, 'seeders': seeders, 'size': int(size_gb * 1024 ** 3), 'magnet': magnet, 'link': ''}


class JackettRankTests(unittest.TestCase):
    def test_drops_hevc_hdr_dts_4k_and_low_seeders(self):
        items = [
            _item('Дюна 2024 1080p WEB-DL x264 AAC Rus'),
            _item('Дюна 2024 2160p HDR HEVC'),
            _item('Дюна 2024 1080p DTS-HD x264'),
            _item('Дюна 2024 1080p x264 AAC', seeders=2),
            _item('Дюна 2024 1080p x264 AAC', size_gb=20),
            _item('Дюна 1999 1080p x264 AAC'),
        ]
        ranked = jackett.rank(items, {'year': 2024, 'season': None, 'episode': None, 'quality': '1080', 'pack': False}, _cfg())
        titles = [row['title'] for row in ranked]
        self.assertEqual(titles, ['Дюна 2024 1080p WEB-DL x264 AAC Rus'])

    def test_mp4_ranks_above_mkv(self):
        items = [
            _item('Film 2024 1080p x264 AAC MKV'),
            _item('Film 2024 1080p x264 AAC MP4'),
        ]
        ranked = jackett.rank(items, {'year': 2024}, _cfg())
        self.assertTrue(ranked[0]['title'].endswith('MP4'))
        self.assertGreater(ranked[0]['score'], ranked[1]['score'])

    def test_mkv_dropped_when_disabled(self):
        items = [_item('Film 2024 1080p x264 AAC MKV')]
        ranked = jackett.rank(items, {'year': 2024}, _cfg(allow_mkv=False))
        self.assertEqual(ranked, [])

    def test_relax_keeps_dts_and_mkv(self):
        items = [_item('Film 2024 1080p DTS MKV x264')]
        strict = jackett.rank(items, {'year': 2024}, _cfg())
        relaxed = jackett.rank(items, {'year': 2024}, _cfg(), relax=True)
        self.assertEqual(strict, [])
        self.assertEqual(len(relaxed), 1)


class EpisodePickTests(unittest.TestCase):
    def test_picks_episode_and_skips_sample(self):
        files = [
            {'id': 1, 'path': 'Show/sample.mkv', 'length': 999},
            {'id': 2, 'path': 'Show/Show.S02E03.mkv', 'length': 100},
            {'id': 3, 'path': 'Show/Show.S02E04.mkv', 'length': 100},
        ]
        chosen = torrserver.pick_file(files, 2, 3)
        self.assertEqual(chosen['id'], 2)

    def test_movie_is_largest_video(self):
        files = [
            {'id': 1, 'path': 'Movie/trailer.mp4', 'length': 50},
            {'id': 2, 'path': 'Movie/movie.mkv', 'length': 500},
            {'id': 3, 'path': 'Movie/note.txt', 'length': 9000},
        ]
        chosen = torrserver.pick_file(files)
        self.assertEqual(chosen['id'], 2)

    def test_russian_episode_and_ordinal(self):
        files = [
            {'id': 1, 'path': 'Serial/1 серия.mp4', 'length': 10},
            {'id': 2, 'path': 'Serial/2 серия.avi', 'length': 10},
        ]
        self.assertEqual(torrserver.pick_file(files, None, 2)['id'], 2)
        plain = [
            {'id': 7, 'path': 'Serial/a.mp4', 'length': 1},
            {'id': 8, 'path': 'Serial/b.mp4', 'length': 1},
        ]
        self.assertEqual(torrserver.pick_file(plain, None, 2)['id'], 8)

    def test_other_season_is_not_used(self):
        files = [{'id': i, 'path': f'Show/Show.S01E0{i}.mkv', 'length': 10} for i in range(1, 6)]
        self.assertIsNone(torrserver.pick_file(files, 2, 3))

    def test_episode_words_and_codec_token(self):
        self.assertEqual(torrserver.parse_episode('Серия 05.mp4'), (None, 5))
        self.assertEqual(torrserver.parse_episode('Film.2x264.mkv'), (None, None))
        self.assertEqual(torrserver.parse_episode('Show.2x03.mkv'), (2, 3))
        self.assertIsNone(jackett._season('Movie DTS5.1 1080p'))
        self.assertEqual(jackett._season('Show.S02E01.mkv'), 2)

    def test_stream_url_rejects_localhost_and_hides_password_from_phrase(self):
        with self.assertRaises(RuntimeError) as ctx:
            torrserver.build_stream_url('abc', 1, 'a.mp4', base='http://127.0.0.1:8090', user='', password='')
        self.assertIn('сетевой адрес', str(ctx.exception))
        url = torrserver.build_stream_url(
            'abc', 2, 'Episode 1.mp4', base='http://192.168.1.9:8090', user='me', password='secret')
        self.assertIn('me:secret@192.168.1.9:8090', url)
        self.assertIn('index=2', url)
        self.assertNotIn('secret', torrserver.NEED_LAN)


class SpeakTitleTests(unittest.TestCase):
    def test_series_keeps_name_year_season(self):
        raw = 'Мистер и миссис Смит / Mr. & Mrs. Smith, S1E1-8 of 8 (2024) WEB-DL-AVC'
        spoken = media_voice._speak_title(raw, year=2024)
        self.assertEqual(spoken, 'Мистер и миссис Смит, 2024, сезон 1')
        self.assertNotIn('WEB-DL', spoken)
        self.assertNotIn('Mrs', spoken)
        self.assertNotIn('of 8', spoken)

    def test_film_strips_release_tags(self):
        spoken = media_voice._speak_title('Дюна 2024 1080p WEB-DL x264 AAC Rus', year=2024)
        self.assertEqual(spoken, 'Дюна, 2024')
        self.assertNotIn('1080', spoken)

    def test_offer_uses_short_title(self):
        item = _item('Мистер и миссис Смит / Mr. & Mrs. Smith, S1E1-8 of 8 (2024) WEB-DL-AVC', size_gb=12)
        item['height'] = 1080
        item['year'] = 2024
        phrase = media_voice._offer(item, {'title': 'Мистер и миссис Смит', 'year': 2024, 'season': 1})
        self.assertIn('Мистер и миссис Смит, 2024, сезон 1', phrase)
        self.assertNotIn('WEB-DL', phrase)
        self.assertNotIn('Mr.', phrase)
        self.assertIn('1080p', phrase)
        self.assertIn('Добавить?', phrase)


class DialogTests(unittest.TestCase):
    def tearDown(self):
        media_voice.reset_dialog()

    def test_other_then_yes(self):
        items = [
            _item('Дюна часть первая 2024 1080p WEB-DL x264 AAC'),
            _item('Дюна часть вторая 2024 1080p x264 AAC'),
        ]
        with patch.object(jackett, 'search', return_value=items), \
             patch.object(tmdb, 'lookup', return_value={'status': 'skip'}):
            first = media_voice.dispatch('torrent_add', {'title': 'Дюна', 'year': 2024, 'type': 'film'})
        self.assertIn('Добавить?', first)
        self.assertIn('часть первая', first)
        self.assertNotIn('WEB-DL', first)
        second = media_voice.handle_reply('другой')
        self.assertIn('часть вторая', second)
        with patch.object(torrserver, 'resolve_link', return_value='magnet:?xt=urn:btih:abc'), \
             patch.object(torrserver, 'add', return_value={'hash': 'abc'}):
            added = media_voice.handle_reply('да')
        self.assertIn('Включить на телевизоре?', added)
        self.assertNotIn('magnet:', added)

    def test_empty_offers_relax(self):
        bad = [_item('Дюна 2024 2160p HEVC HDR')]
        with patch.object(jackett, 'search', return_value=bad), \
             patch.object(tmdb, 'lookup', return_value={'status': 'skip'}):
            phrase = media_voice.dispatch('torrent_add', {'title': 'Дюна', 'type': 'film'})
        self.assertIn('ослабить фильтры', phrase)


class CastPhraseTests(unittest.TestCase):
    def _clear_tv(self):
        import cast_media
        import storage
        cast_media.reset()
        storage.set_setting('media_cast_uuid', '')
        storage.set_setting('media_cast_host', '')
        storage.set_setting('media_cast_name', '')
        storage.set_setting('media_cast_devices', '[]')

    def test_youtube_without_device(self):
        self._clear_tv()
        self.assertIn('не выбран', media_voice.dispatch('youtube_play', {'query': 'коты'}))

    def test_unknown_args_are_ignored(self):
        self._clear_tv()
        self.assertIn('не выбран', media_voice.dispatch('youtube_play', {'query': 'a', 'shell': 'rm'}))

    def test_expired_budget_does_not_open_dialog(self):
        media_voice.reset_dialog()
        token = media_voice._budget_var.set(media_voice._Budget(-1))
        try:
            phrase = media_voice._open('add', 'Добавить?')
        finally:
            media_voice._budget_var.reset(token)
        self.assertIn('слишком много', phrase)
        self.assertIsNone(media_voice._active())

    def test_torrent_file_is_uploaded(self):
        import storage
        from unittest.mock import MagicMock
        storage.set_setting('ts_url', 'http://192.168.1.9:8090')
        blob = b'd8:announce13:tracker.local'
        response = MagicMock()
        response.is_redirect = False
        response.status_code = 200
        response.headers = {}
        response.iter_content = lambda _n: [blob]
        response.close = MagicMock()
        uploaded = MagicMock()
        uploaded.is_redirect = False
        uploaded.status_code = 200
        uploaded.json = lambda: {'hash': 'ABC', 'title': 'Фильм'}
        uploaded.close = MagicMock()

        def post(url, **kwargs):
            self.assertIn('/torrent/upload', url)
            self.assertIn('file', kwargs.get('files') or {})
            self.assertNotIn('link', kwargs.get('data') or {})
            return uploaded

        with patch('requests.get', return_value=response), patch('requests.post', side_effect=post):
            added = torrserver.add_item(
                {'link': 'http://192.168.1.9:9117/dl/1', 'magnet': ''}, 'Фильм', '')
        self.assertEqual(added.get('hash'), 'ABC')
