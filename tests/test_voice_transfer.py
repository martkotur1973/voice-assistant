import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
os.environ['ASSISTANT_DB'] = str(Path(_TMP.name) / 'vc.sqlite3')

import storage
import music_lms
import voice_commands as vc

HALL = music_lms.ROOMS['hall']['playerid']
KITCHEN = music_lms.ROOMS['kitchen']['playerid']
OFFICE = music_lms.ROOMS['office']['playerid']


class VoiceCommandTests(unittest.TestCase):
    def setUp(self):
        storage.set_setting('voice_commands', '{}')
        storage.set_setting('tts_engine', 'local')
        self.mode = {'v': 'auto'}

    def run_cmd(self, text):
        return vc.handle(text, set_model_mode=lambda m: self.mode.update(v=m),
                         get_model_mode=lambda: self.mode['v'])

    def test_model_switch_defaults(self):
        self.assertIn('Groq', self.run_cmd('Переключись на Groq!'))
        self.assertEqual(self.mode['v'], 'groq')
        self.assertIn('Gemini', self.run_cmd('работай через gemini'))
        self.assertEqual(self.mode['v'], 'gemini')

    def test_custom_phrase_from_settings(self):
        storage.set_setting('voice_commands', '{"model_groq": ["быстрый режим"]}')
        self.assertIsNotNone(self.run_cmd('Включи быстрый режим'))
        self.assertEqual(self.mode['v'], 'groq')

    def test_voice_set_by_name(self):
        msg = self.run_cmd('Включи голос Светлана')
        self.assertIn('Светлана', msg)
        self.assertEqual(storage.get_setting('tts_engine', ''), 'local')
        self.assertEqual(storage.get_setting('tts_voice_local', ''), 'ru-RU-SvetlanaNeural')
        self.run_cmd('смени голос на кора')
        self.assertEqual(storage.get_setting('tts_engine', ''), 'google')
        self.assertEqual(storage.get_setting('tts_voice_google', ''), 'Kore')

    def test_tts_engine_switch(self):
        self.run_cmd('включи голос гугл')
        self.assertEqual(storage.get_setting('tts_engine', ''), 'google')
        self.run_cmd('включи локальный голос')
        self.assertEqual(storage.get_setting('tts_engine', ''), 'local')

    def test_ordinary_text_is_not_a_command(self):
        self.assertIsNone(self.run_cmd('какая погода завтра'))

    def test_validate_drops_bad_voices(self):
        clean = vc.validate({'voices': {'x': 'evil:rm -rf', 'ок': 'google:Kore'}, 'junk': 1})
        self.assertEqual(clean, {'voices': {'ок': 'google:Kore'}})


class ChatSpeakTests(unittest.TestCase):
    def _chat(self):
        import io, json, os, sys, types
        import webui
        os.environ['WEBUI_HANDLER_TEST'] = '1'
        fake = types.ModuleType('assistant')
        fake.spoken = []
        fake.handle_text = lambda t: 'ответ'
        fake.get_model_mode = lambda: 'auto'
        fake._reply_get = lambda key, default=None: default
        fake.speak_reply = lambda t: fake.spoken.append(t)
        h = webui.Handler.__new__(webui.Handler)
        h.path = '/api/chat'
        body = json.dumps({'text': 'привет'}).encode()
        h.headers = {'Content-Length': str(len(body)), 'Content-Type': 'application/json'}
        h.rfile = io.BytesIO(body)
        out = {}
        h._json = lambda code, obj: out.update(code=code, obj=obj)
        with patch.dict(sys.modules, {'assistant': fake}), \
             patch('threading.Thread') as th:
            th.return_value.start = lambda: th.call_args.kwargs['target']()
            h.do_POST()
        return out, fake.spoken

    def test_screen_only(self):
        storage.set_setting('chat_speak', '0')
        out, spoken = self._chat()
        self.assertFalse(out['obj']['spoken'])
        self.assertEqual(spoken, [])

    def test_screen_and_voice(self):
        storage.set_setting('chat_speak', '1')
        out, spoken = self._chat()
        self.assertTrue(out['obj']['spoken'])
        self.assertEqual(spoken, ['ответ'])


class TransferTests(unittest.TestCase):
    def test_parse_rooms(self):
        with patch.object(music_lms, '_setting', side_effect=lambda k, d='': d):
            self.assertEqual(music_lms.parse_transfer_rooms('переведи музыку из зала на кухню'), ('hall', 'kitchen'))
            self.assertEqual(music_lms.parse_transfer_rooms('перенеси музыку в кабинет с кухни'), ('kitchen', 'office'))
            self.assertEqual(music_lms.parse_transfer_rooms('перекинь музыку на кухню'), (None, 'kitchen'))

    def _lms(self, playing):
        calls = []

        def post(pid, *cmd):
            calls.append((pid,) + cmd)
            if cmd[:1] == ('players',):
                return {'players_loop': [{'playerid': p} for p in (HALL, KITCHEN, OFFICE)]}
            if cmd[:1] == ('status',):
                if pid == playing:
                    return {'mode': 'play', 'playlist_tracks': 10, 'playlist_cur_index': 3, 'time': 42}
                synced = any(c[0] == pid and c[1:] == ('sync', playing) for c in calls)
                return {'mode': 'play', 'playlist_tracks': 10} if synced else {'mode': 'stop', 'playlist_tracks': 0}
            return {}
        return calls, post

    def test_transfer_stops_source(self):
        calls, post = self._lms(HALL)
        with patch.object(music_lms, '_post', side_effect=post), \
             patch.object(music_lms, '_setting', side_effect=lambda k, d='': d), \
             patch.object(music_lms.time, 'sleep'):
            msg = music_lms.dispatch('transfer_music', {'room': 'кухня', 'from_room': 'зал'})
        self.assertIn('Перенёс', msg)
        self.assertIn((KITCHEN, 'sync', HALL), calls)
        self.assertIn((HALL, 'sync', '-'), calls)
        self.assertIn((HALL, 'stop'), calls)

    def test_transfer_autodetects_source(self):
        calls, post = self._lms(OFFICE)
        with patch.object(music_lms, '_post', side_effect=post), \
             patch.object(music_lms, '_setting', side_effect=lambda k, d='': d), \
             patch.object(music_lms.time, 'sleep'):
            msg = music_lms.transfer_music('зал')
        self.assertIn('кабинет → зал', msg)
        self.assertIn((OFFICE, 'stop'), calls)


if __name__ == '__main__':
    unittest.main()
