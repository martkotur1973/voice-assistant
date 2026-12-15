"""Контекст YouTube и соседи по дате — без сети."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
os.environ['ASSISTANT_DB'] = str(Path(_TMP.name) / 'yt.sqlite3')

import cast_media
import media_voice
import response_protocol
import storage
import voice_commands
import youtube_ctx


def _videos():
    # новые → старые
    return [
        {'id': 'new1', 'title': 'Новое', 'channel': 'Автор', 'channel_id': 'UC1', 'timestamp': 300},
        {'id': 'cur', 'title': 'Текущее', 'channel': 'Автор', 'channel_id': 'UC1', 'timestamp': 200},
        {'id': 'old1', 'title': 'Старое', 'channel': 'Автор', 'channel_id': 'UC1', 'timestamp': 100},
    ]


class ContextTests(unittest.TestCase):
    def setUp(self):
        storage.set_setting('yt_context_persist', '1')
        storage.set_setting('yt_context', '{}')
        storage.set_setting('media_cast_uuid', 'tv-a')
        youtube_ctx._mem.clear()

    def test_persist_and_restore(self):
        youtube_ctx.remember_play({
            'id': 'abc12345678', 'title': 'Ролик', 'channel_id': 'UC1',
            'channel': 'Канал', 'timestamp': 123, 'published_accuracy': 'exact',
        }, query='тест')
        youtube_ctx._mem.clear()
        ctx = youtube_ctx.get_context()
        self.assertEqual(ctx.get('video_id'), 'abc12345678')
        self.assertEqual(ctx.get('channel_id'), 'UC1')
        self.assertEqual(ctx.get('published_ts'), 123)
        self.assertEqual(ctx.get('source'), 'pi3')

    def test_two_devices(self):
        storage.set_setting('media_cast_devices',
                            '[{"uuid":"tv-a","name":"A","default":true},{"uuid":"tv-b","name":"B","alias":"большой"}]')
        with patch.object(cast_media, 'resolve_device', side_effect=lambda h=None: (
                {'uuid': 'tv-b'} if h == 'большой' else {'uuid': 'tv-a'})):
            youtube_ctx.remember_play({'id': 'aaaaaaaaaaa', 'title': 'A', 'channel_id': '1'}, device='tv-a')
            youtube_ctx.remember_play({'id': 'bbbbbbbbbbb', 'title': 'B', 'channel_id': '2'}, device='большой')
            self.assertEqual(youtube_ctx.get_context().get('video_id'), 'aaaaaaaaaaa')
            self.assertEqual(youtube_ctx.get_context('большой').get('video_id'), 'bbbbbbbbbbb')


class NeighborTests(unittest.TestCase):
    def test_newer_and_older(self):
        rows = _videos()
        self.assertEqual(youtube_ctx.pick_neighbor(rows, 'cur', 200, 'newer')['id'], 'new1')
        self.assertEqual(youtube_ctx.pick_neighbor(rows, 'cur', 200, 'older')['id'], 'old1')
        self.assertIsNone(youtube_ctx.pick_neighbor(rows, 'new1', 300, 'newer'))
        self.assertIsNone(youtube_ctx.pick_neighbor(rows, 'old1', 100, 'older'))

    def test_skip_shorts(self):
        storage.set_setting('yt_skip_shorts', '1')
        storage.set_setting('yt_skip_live', '1')
        self.assertIsNone(youtube_ctx.accept_entry({'id': 's', 'title': 'x', 'duration': 30}))
        self.assertIsNone(youtube_ctx.accept_entry({'id': 'l', 'title': 'x', 'live_status': 'is_live', 'duration': 600}))
        ok = youtube_ctx.accept_entry({'id': 'v', 'title': 'ok', 'duration': 200, 'timestamp': 1})
        self.assertEqual(ok['id'], 'v')

    def test_missing_context_phrase(self):
        youtube_ctx._mem.clear()
        storage.set_setting('yt_context', '{}')
        with patch.object(cast_media, 'youtube_content_id', return_value=None):
            video, err = youtube_ctx.neighbor_video('newer')
        self.assertIsNone(video)
        self.assertIn('Не помню', err)


class ProtocolTests(unittest.TestCase):
    def test_new_actions(self):
        data = response_protocol.extract_model_json(
            '{"heard":"x","say":"","action":{"name":"youtube_play","args":{"query":"тест"}}}')
        self.assertEqual(data['action']['name'], 'youtube_play')
        data = response_protocol.extract_model_json(
            '{"heard":"x","say":"","action":{"name":"tv_control","args":{"command":"next_video"}}}')
        self.assertEqual(data['action']['args']['command'], 'next_video')

    def test_browse_rejected(self):
        with self.assertRaises(ValueError):
            response_protocol.extract_model_json(
                '{"heard":"x","say":"","action":{"name":"youtube_browse","args":{"mode":"open"}}}')

    def test_unknown_kind(self):
        with patch.object(cast_media, 'configured', return_value=True):
            phrase = media_voice.dispatch('youtube_play', {'query': 'a', 'kind': 'clip'})
        self.assertIn('video или music_video', phrase)


class VoicePriorityTests(unittest.TestCase):
    def tearDown(self):
        media_voice.reset_dialog()

    def test_torrent_dialog_keeps_next(self):
        media_voice._open('add', 'Добавить?', items=[{'title': 'A', 'seeders': 1, 'size': 1}], index=0, pending={})
        with patch.object(media_voice, '_offer', return_value='Следующий вариант?'):
            # «дальше» в диалоге — не youtube
            ans = media_voice.handle_reply('дальше')
        self.assertIsNotNone(ans)

    def test_mute_not_power(self):
        with patch.object(media_voice, 'run_bounded', return_value='mute-ok') as run:
            ans = voice_commands.handle('выключи звук на телевизоре')
        self.assertEqual(ans, 'mute-ok')
        self.assertEqual(run.call_args.args[1]['command'], 'mute')


class FavoritesTests(unittest.TestCase):
    def test_favorite_first(self):
        storage.set_setting('yt_favorite_channels', '[{"name":"Мафия","id":"UCm"}]')
        hits = youtube_ctx.find_channel('мафия')
        self.assertEqual(hits[0]['id'], 'UCm')
        with patch.object(youtube_ctx, 'search_channels', return_value=[{'id': 'other', 'name': 'X'}]) as search:
            youtube_ctx.find_channel('мафия')
            search.assert_not_called()


if __name__ == '__main__':
    unittest.main()
