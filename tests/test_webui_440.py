import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import storage
import webui


class WebUiLimitsTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {'WEBUI_HANDLER_TEST': '1'})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def _handler(self):
        h = webui.Handler.__new__(webui.Handler)
        h.headers = {}
        h.rfile = io.BytesIO()
        out = {}
        h._json = lambda code, obj: out.update(code=code, obj=obj)
        h._send = lambda code, body, ct, extra=None: out.update(code=code, obj=body)
        return h, out

    def test_rejects_large_content_length(self):
        h, out = self._handler()
        h.headers = {'Content-Length': str(webui.MAX_BODY_BYTES + 1)}
        h.path = '/api/chat'
        h._do_POST()
        self.assertEqual(out['code'], 413)

    def test_sess_ttl_default_24h(self):
        with patch.dict(os.environ, {'WEBUI_SESSION_HOURS': '24'}, clear=False):
            self.assertEqual(webui._sess_ttl_sec(), 86400)


class SessionResetTests(unittest.TestCase):
    def test_clear_on_password_store(self):
        webui.SESS['tok'] = {'exp': time.time() + 999, 'csrf': 'x', 'ip': '1'}
        with patch.object(webui, '_env_set'):
            webui._store_password_hash('secret123')
        self.assertEqual(webui.SESS, {})


class StorageMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        storage.DB_PATH = Path(self.tmp.name) / 't.sqlite3'

    def tearDown(self):
        self.tmp.cleanup()

    def test_purge_old_turns(self):
        old = time.time() - 120 * 86400
        storage.add_turn('user', 'old')
        with storage._db() as con:
            con.execute('UPDATE turns SET ts=?', (old,))
        n_t, n_s = storage.purge_old_dialogue()
        self.assertEqual(n_t, 1)
        self.assertEqual(storage.recent_turns(5), [])

    def test_backup_creates_file(self):
        storage.add_turn('user', 'x')
        dest = Path(self.tmp.name) / 'snap.backup'
        storage.backup_database(dest)
        self.assertTrue(dest.is_file())
        self.assertGreater(dest.stat().st_size, 0)


class TtsHandlerRoutingTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            'WEBUI_HANDLER_TEST': '1',
            'CHROMECAST_TTS_ALLOW_IP': '192.168.0.50',
        })
        self.env.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.tts = Path(self.tmp.name) / 'last.mp3'
        self.tts.write_bytes(b'ID3')

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _tts_get(self, path: str, ip: str):
        h = webui.TtsPublicHandler.__new__(webui.TtsPublicHandler)
        h.path = path
        h.headers = {}
        h.client_address = (ip, 12345)
        h.server = object()
        sent = {}
        h.send_error = lambda code: sent.update(error=code)
        h.wfile = io.BytesIO()
        with patch.object(webui, '_tts_cache_path', return_value=self.tts):
            h._do_GET()
        return sent

    def test_forbidden_ip(self):
        sent = self._tts_get('/api/tts/last.mp3', '10.0.0.2')
        self.assertEqual(sent.get('error'), 403)

    def test_allowed_ip_serves(self):
        h = webui.TtsPublicHandler.__new__(webui.TtsPublicHandler)
        h.path = '/api/tts/last.mp3'
        h.headers = {}
        h.client_address = ('192.168.0.50', 1)
        h.server = object()
        h.wfile = io.BytesIO()
        codes = []
        h.send_response = lambda c: codes.append(c)
        h.send_header = lambda *a: None
        h.end_headers = lambda: None
        with patch.object(webui, '_tts_cache_path', return_value=self.tts):
            h._do_GET()
        self.assertEqual(codes, [200])

    def test_unknown_route_404(self):
        sent = self._tts_get('/api/health', '192.168.0.50')
        self.assertEqual(sent.get('error'), 404)


class YtSubprocessFlagTests(unittest.TestCase):
    def test_default_on(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('YT_SUBPROCESS', None)
            import yt_subproc
            import importlib
            importlib.reload(yt_subproc)
            self.assertTrue(yt_subproc.subprocess_enabled())

    def test_off(self):
        with patch.dict(os.environ, {'YT_SUBPROCESS': '0'}):
            import yt_subproc
            import importlib
            importlib.reload(yt_subproc)
            self.assertFalse(yt_subproc.subprocess_enabled())


if __name__ == '__main__':
    unittest.main()