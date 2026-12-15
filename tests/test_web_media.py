"""Страница: поле ввода, вход, настройки медиа. Без браузера."""
import os
import socket
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ['ASSISTANT_DB'] = str(Path(_TMP.name) / 'web-media.sqlite3')
os.environ['ASSISTANT_ENV_FILE'] = str(Path(_TMP.name) / '.env')

import webui


class PageMediaTests(unittest.TestCase):
    def test_chat_sends_on_enter(self):
        page = webui.PAGE_HTML
        self.assertNotIn('id="sendBtn"', page)
        self.assertIn('keydown', page)
        self.assertIn('enterkeyhint="send"', page)
        self.assertIn('5. Медиа и трансляция', page)
        self.assertIn('4. Настройка LMS', page)
        self.assertLess(page.index('4. Настройка LMS'), page.index('5. Медиа и трансляция'))
        self.assertIn('yt_favorite_channels', page)
        self.assertNotIn('tv_power_method', page)
        self.assertIn('sendQuestion', page)
        self.assertIn('!box.value.trim()', page)
        self.assertIn('!qBox.value.trim()', page)

    def test_login_matches_layout(self):
        host = socket.gethostname()
        login = webui._login_html()
        setup = webui._setup_html('Пароли не совпадают')
        for page in (login, setup):
            self.assertIn('class="card login"', page)
            self.assertIn('class="brand"', page)
            self.assertIn('name="viewport"', page)
            self.assertIn('#3b82f6', page)
            self.assertIn(host, page)
            self.assertNotIn(f'<h1>{host}</h1>', page)
        self.assertIn('>Вход</h1>', login)
        self.assertIn('>Пароль<', login)
        self.assertIn('>Войти</button>', login)
        self.assertIn('Задайте пароль', setup)
        self.assertIn('flash bad', setup)
        self.assertIn('Пароли не совпадают', setup)
        self.assertIn('action="/setpw"', setup)
        self.assertIn('action="/login"', login)

    def test_secret_mask_and_clear(self):
        webui.ASSISTANT_ENV_FILE = Path(_TMP.name) / '.env'
        os.environ['JK_API_KEY'] = 'secret-key-1234'
        shown = webui._get_settings()['jk_api_key']
        self.assertEqual(shown, '••••1234')
        self.assertNotIn('secret-key-1234', webui.PAGE_HTML)
        webui._save_settings({'jk_api_key': ''})
        self.assertEqual(os.environ.get('JK_API_KEY'), 'secret-key-1234')
        webui._save_settings({'jk_api_key_clear': '1'})
        self.assertNotIn('JK_API_KEY', os.environ)
        os.environ['TS_PASS'] = 'ab12'
        self.assertEqual(webui._get_settings()['ts_pass'], '••••')
        os.environ.pop('TS_PASS', None)

    def test_service_url_rejected(self):
        saved = webui._save_settings({'ts_url': 'javascript:alert(1)', 'jk_url': 'http://192.168.1.8:9117'})
        self.assertNotIn('ts_url', saved)
        self.assertEqual(saved.get('jk_url'), 'http://192.168.1.8:9117')


if __name__ == '__main__':
    unittest.main()
