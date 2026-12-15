import json
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_TMP = tempfile.TemporaryDirectory()
os.environ['ASSISTANT_DB'] = str(Path(_TMP.name) / 'cast-media.sqlite3')

import storage
import cast_media


class CastMediaTests(unittest.TestCase):
    def setUp(self):
        cast_media.reset()
        for key, value in (
            ('media_cast_uuid', '11111111-2222-3333-4444-555555555555'),
            ('media_cast_name', 'TV'),
            ('media_cast_host', '192.168.1.40'),
            ('media_cast_port', '8009'),
            ('media_cast_devices', '[]'),
            ('yt_enabled', '1'),
            ('yt_safe_search', '1'),
            ('yt_max_duration_min', '0'),
            ('yt_search_max', '3'),
        ):
            storage.set_setting(key, value)

    def tearDown(self):
        cast_media.reset()

    def test_play_url_reuses_connection(self):
        cc = MagicMock()
        cc.socket_client.is_connected = True
        fake = types.SimpleNamespace(get_chromecast_from_host=MagicMock(return_value=cc))
        with patch.dict(sys.modules, {'pychromecast': fake}):
            msg = cast_media.play_url('http://192.168.1.9/a.mp4', 'video/mp4', 'Фильм')
            cast_media.play_url('http://192.168.1.9/b.mkv', 'video/x-matroska', 'Серия')
        self.assertIn('Фильм', msg)
        self.assertEqual(fake.get_chromecast_from_host.call_count, 1)
        self.assertEqual(cc.media_controller.play_media.call_args_list[0].args[1], 'video/mp4')

    def test_not_selected(self):
        storage.set_setting('media_cast_uuid', '')
        storage.set_setting('media_cast_host', '')
        storage.set_setting('media_cast_devices', '[]')
        self.assertIn('не выбран', cast_media.play_youtube('коты'))

    def test_resolve_device_by_alias_and_default(self):
        storage.set_setting('media_cast_devices', json.dumps([
            {'uuid': 'aaa', 'name': 'TV1', 'host': '192.168.1.10', 'port': '8009',
             'alias': 'большой', 'default': False},
            {'uuid': 'bbb', 'name': 'TV2', 'host': '192.168.1.11', 'port': '8009',
             'alias': 'спальня', 'default': True},
        ], ensure_ascii=False))
        self.assertEqual(cast_media.resolve_device(None)['uuid'], 'bbb')
        self.assertEqual(cast_media.resolve_device('большой')['uuid'], 'aaa')
        self.assertEqual(cast_media.resolve_device('спальня')['host'], '192.168.1.11')
        self.assertIsNone(cast_media.resolve_device('неттакого'))

    def test_public_host_is_refused(self):
        storage.set_setting('media_cast_host', '8.8.8.8')
        self.assertEqual(cast_media.check(), cast_media.NOT_RESPONDING)

    def test_youtube_filters(self):
        entries = [
            {'id': 'aaa', 'title': 'длинный', 'duration': 10000, 'age_limit': 0},
            {'id': 'bbb', 'title': 'взрослый', 'duration': 30, 'age_limit': 18},
            {'id': 'ccc', 'title': 'короткий', 'duration': 40, 'age_limit': 0},
        ]
        storage.set_setting('yt_max_duration_min', '5')

        def details(video_id):
            return next(item for item in entries if item['id'] == video_id)

        with patch.object(cast_media, '_yt_search_entries', return_value=entries), \
             patch.object(cast_media, '_yt_details', side_effect=details):
            found = cast_media.youtube_find('коты')
        self.assertEqual(found['id'], 'ccc')

    def test_age_limit_comes_from_full_info(self):
        flat = [{'id': 'adult', 'title': 'скрытый', 'duration': 30}]
        with patch.object(cast_media, '_yt_search_entries', return_value=flat), \
             patch.object(cast_media, '_yt_details', return_value={'age_limit': 18, 'title': 'скрытый', 'duration': 30}):
            with self.assertRaises(RuntimeError):
                cast_media.youtube_find('коты')

    def test_quick_play_uses_media_id(self):
        cc = types.SimpleNamespace()
        quick = MagicMock()
        youtube = types.SimpleNamespace(YouTubeController=MagicMock(side_effect=RuntimeError('no controller')))
        fake = types.SimpleNamespace(quick_play=types.SimpleNamespace(quick_play=quick))
        with patch.dict(sys.modules, {
            'pychromecast': fake,
            'pychromecast.controllers': types.SimpleNamespace(youtube=youtube),
            'pychromecast.controllers.youtube': youtube,
        }):
            cast_media._play_youtube_on(cc, 'abc123')
        quick.assert_called_once_with(cc, 'youtube', {'media_id': 'abc123'})

    def test_is_active_does_not_wait_for_lock(self):
        cast_media._lock.acquire()
        box = {}
        try:
            worker = threading.Thread(target=lambda: box.update(active=cast_media.is_active()))
            worker.start()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertTrue(box.get('active'))
        finally:
            cast_media._lock.release()

    def test_mime(self):
        self.assertEqual(cast_media.mime_for('http://h/a.m3u8'), 'application/x-mpegURL')
        self.assertEqual(cast_media.mime_for('http://h/a.mkv'), 'video/x-matroska')
        self.assertEqual(cast_media.mime_for('http://h/a.mp4'), 'video/mp4')


if __name__ == '__main__':
    unittest.main()
