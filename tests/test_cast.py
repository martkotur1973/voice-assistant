import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

_TMP = tempfile.TemporaryDirectory()
os.environ['ASSISTANT_DB'] = str(Path(_TMP.name) / 'cast.sqlite3')

import storage
import cast_out


class CastOutTests(unittest.TestCase):
    def setUp(self):
        cast_out.reset()
        for k, v in (('tts_cast_uuid', '11111111-2222-3333-4444-555555555555'),
                     ('tts_cast_name', 'Speaker Test'), ('tts_cast_host', '192.0.2.50'),
                     ('tts_cast_port', '8009')):
            storage.set_setting(k, v)

    def tearDown(self):
        cast_out.reset()

    def test_play_casts_mp3_and_reuses_connection(self):
        cc = MagicMock()
        cc.name = 'Speaker Test'
        cc.socket_client.is_connected = True
        fake = types.SimpleNamespace(get_chromecast_from_host=MagicMock(return_value=cc))
        with patch.dict(sys.modules, {'pychromecast': fake}):
            msg = cast_out.play('http://pi/api/tts/last.mp3?t=1')
            cast_out.play('http://pi/api/tts/last.mp3?t=2')
        self.assertIn('Speaker Test', msg)
        self.assertEqual(fake.get_chromecast_from_host.call_count, 1)
        args = cc.media_controller.play_media.call_args
        self.assertEqual(args.args[1], 'audio/mpeg')

    def test_not_configured_raises(self):
        storage.set_setting('tts_cast_uuid', '')
        storage.set_setting('tts_cast_host', '')
        with self.assertRaises(RuntimeError):
            cast_out.play('http://pi/x.mp3')


if __name__ == '__main__':
    unittest.main()
