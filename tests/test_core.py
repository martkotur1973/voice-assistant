"""Offline regression tests. No API calls, audio hardware or live LMS required."""
from __future__ import annotations
import atexit
import importlib
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

TMP = tempfile.TemporaryDirectory(prefix='gemini-v4-tests-')
atexit.register(TMP.cleanup)
os.environ['ASSISTANT_DB'] = str(Path(TMP.name) / 'test.sqlite3')
os.environ.pop('GEMINI_API_KEY', None)
os.environ.pop('GROQ_API_KEY', None)

# Stub optional hardware and Google SDK so the suite can run on a laptop/CI host.
sd = types.ModuleType('sounddevice')
sd.play = lambda *a, **k: None
sd.wait = lambda *a, **k: None
sd.InputStream = object
sys.modules['sounddevice'] = sd
oww = types.ModuleType('openwakeword')
oww_model = types.ModuleType('openwakeword.model')
class DummyWakeModel:
    def __init__(self, *a, **k): pass
    def reset(self): pass
    def predict(self, audio): return {'hey_jarvis': 0.0}
oww_model.Model = DummyWakeModel
sys.modules['openwakeword'] = oww
sys.modules['openwakeword.model'] = oww_model
# Simulate missing Gemini SDK: Groq-only must still import.
google = types.ModuleType('google')
sys.modules['google'] = google
sys.modules.pop('google.genai', None)
sys.modules.pop('google.genai.types', None)

import storage
import music_lms
import assistant


class StorageTests(unittest.TestCase):
    def setUp(self):
        storage.clear_current_topic()

    def test_settings_and_history(self):
        storage.set_setting('model_mode', 'groq')
        self.assertEqual(storage.get_setting('model_mode', 'auto'), 'groq')
        storage.add_turn('user', 'привет')
        storage.add_turn('assistant', 'здравствуй')
        self.assertEqual(len(storage.recent_turns(2)), 2)

    def test_clear_topic_keeps_explicit_memories(self):
        storage.add_turn('user', 'текущая тема')
        storage.save_memory('предпочитаю джаз')
        storage.save_summary(1, 'сводка')
        storage.clear_current_topic()
        self.assertEqual(storage.recent_turns(), [])
        self.assertEqual(storage.latest_summary(), '')
        self.assertEqual(storage.find_memories('джаз'), ['предпочитаю джаз'])


class ModelTests(unittest.TestCase):
    def test_groq_only_import_without_gemini_key_or_sdk(self):
        self.assertIsNone(assistant.gemini)
        with self.assertRaisesRegex(RuntimeError, 'Gemini недоступен'):
            assistant._gemini_reply(b'not-a-real-wav', '')

    def test_json_extraction(self):
        data = assistant._extract_json('```json\n{"heard":"тест","say":"готово","action":null}\n```')
        self.assertEqual(data['say'], 'готово')
        plain = assistant._extract_json('это не json, но нормальный ответ')
        self.assertEqual(plain['say'], 'это не json, но нормальный ответ')
        self.assertIsNone(plain.get('action'))


    def test_local_model_switch_command(self):
        answer = assistant._local_command('Переключись на Groq')
        self.assertIn('Groq', answer)
        self.assertEqual(assistant.get_model_mode(), 'groq')

    def test_groq_summary_does_not_call_gemini(self):
        for i in range(30):
            storage.add_turn('user' if i % 2 == 0 else 'assistant', f'реплика {i}')
        fake_response = types.SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {'choices': [{'message': {'content': 'краткая сводка'}}]})
        with patch.object(assistant, 'GROQ_API_KEY', 'test-key'), \
             patch.object(assistant.requests, 'post', return_value=fake_response) as post, \
             patch.object(assistant, 'gemini', None):
            assistant._maybe_summarize('Groq')
        post.assert_called_once()
        self.assertEqual(storage.latest_summary(), 'краткая сводка')

    def test_auto_fallback_executes_action_once(self):
        storage.set_setting('model_mode', 'auto')
        result = {'heard':'включи музыку', 'say':'',
                  'action':{'name':'pause_music', 'args':{'room':'hall'}}}
        with patch.object(assistant, '_gemini_reply', side_effect=RuntimeError('Gemini down')), \
             patch.object(assistant, '_groq_transcribe', return_value='поставь музыку на паузу'), \
             patch.object(assistant, '_groq_reply', return_value=result), \
             patch.object(assistant, '_context', return_value=''), \
             patch.object(assistant.music, 'dispatch', return_value='Пауза') as dispatch, \
             patch.object(assistant, '_maybe_summarize'):
            answer = assistant.handle_audio(b'fake wav')
        self.assertEqual(answer, 'Пауза')
        dispatch.assert_called_once_with('pause_music', {'room':'hall'})


class LmsTests(unittest.TestCase):
    def test_exact_room_allowlist(self):
        valid = {'зал': 'hall', 'Hall': 'hall', 'в зале': 'hall',
                 'кухня': 'kitchen', 'Kitchen': 'kitchen',
                 'кабинет': 'office', 'Office': 'office'}
        for room, expected in valid.items():
            self.assertEqual(music_lms.resolve_room(room)[0], expected)
        for room in ('', 'Tv zal', 'гостиная', 'кухня и кабинет', None, 123):
            self.assertEqual(music_lms.resolve_room(room), (None, None))

    def test_dispatch_rejects_unexpected_arguments_without_exception(self):
        result = music_lms.dispatch('pause_music', {'room':'hall', 'unexpected':'x'})
        self.assertIn('неподдерживаемые параметры', result)

    def test_dispatch_requires_explicit_valid_room(self):
        storage.set_setting('lms_default_room', '')
        self.assertIn('На какой колонке', music_lms.dispatch('pause_music', {}))
        self.assertIn('Не узнал колонку', music_lms.dispatch('pause_music', {'room': 'Tv zal'}))

    def test_dispatch_uses_default_room_when_missing(self):
        storage.set_setting('lms_default_room', 'kitchen')
        calls = []

        def fake_post(pid, *cmd):
            calls.append((pid, cmd))
            if cmd[:1] == ('players',):
                return {'players_loop': [
                    {'playerid': d['playerid'], 'name': d['name']} for d in music_lms.ROOMS.values()
                ]}
            return {}

        with patch.object(music_lms, '_post', side_effect=fake_post):
            result = music_lms.dispatch('pause_music', {})
        self.assertIn('паузу', result.casefold())
        self.assertTrue(any(pid == music_lms.ROOMS['kitchen']['playerid'] for pid, _ in calls))
        storage.set_setting('lms_default_room', '')

    def test_dispatch_validates_volume_type(self):
        result = music_lms.dispatch('set_music_volume', {'room':'hall', 'percent':True})
        self.assertIn('числом', result)

    def test_valid_play_uses_only_allowlisted_player(self):
        calls = []
        def fake_post(pid, *cmd):
            calls.append((pid, cmd))
            if cmd[:1] == ('players',):
                return {'players_loop':[{'playerid':d['playerid'], 'name':d['name']} for d in music_lms.ROOMS.values()]}
            if cmd[:1] == ('search',):
                return {'tracks_loop':[{'track_id':123, 'track':'Тест'}]}
            return {}
        with patch.object(music_lms, '_post', side_effect=fake_post):
            result = music_lms.dispatch('play_music', {'room':'hall', 'query':'Тест', 'kind':'track'})
        self.assertIn('Включил Тест', result)
        self.assertTrue(any(pid == music_lms.ROOMS['hall']['playerid'] for pid, _ in calls))

    def test_no_result_does_not_power_on_player(self):
        calls = []
        def fake_post(pid, *cmd):
            calls.append((pid, cmd))
            if cmd[:1] == ('players',):
                return {'players_loop':[{'playerid':d['playerid'], 'name':d['name']} for d in music_lms.ROOMS.values()]}
            if cmd[:1] == ('search',):
                return {}
            return {}
        with patch.object(music_lms, '_post', side_effect=fake_post), \
             patch.object(music_lms, '_get_tidal_session', return_value=None):
            result = music_lms.dispatch('play_music', {'room':'hall', 'query':'неизвестный трек', 'kind':'track'})
        self.assertIn('TIDAL-сессия недоступна', result)
        self.assertFalse(any(cmd[:1] == ('power',) for _, cmd in calls))


if __name__ == '__main__':
    unittest.main(verbosity=2)


class SpeakFlowTests(unittest.TestCase):
    def test_successful_music_command_is_silent_by_default(self):
        storage.set_setting('tts_music_confirm', 'none')
        assistant._last_reply.update(action='play_music', music_ok=True)
        with patch.object(assistant, 'speak') as sp:
            assistant.speak_reply('Включил джаз — зал.')
        sp.assert_not_called()

    def test_fast_confirmation_uses_edge(self):
        storage.set_setting('tts_music_confirm', 'fast')
        assistant._last_reply.update(action='play_music', music_ok=True)
        with patch.object(assistant, 'speak') as sp:
            assistant.speak_reply('Включил джаз — зал.')
        sp.assert_called_once_with('Включил джаз — зал.', fast=True)

    def test_music_error_is_spoken(self):
        storage.set_setting('tts_music_confirm', 'none')
        assistant._last_reply.update(action='', music_ok=False)
        with patch.object(assistant, 'speak') as sp:
            assistant.speak_reply('Не удалось включить музыку')
        sp.assert_called_once()

    def test_run_action_marks_success(self):
        with patch.object(music_lms, 'dispatch', return_value='Включил X — зал.'):
            assistant._run_action({'name': 'play_music', 'args': {}})
        self.assertTrue(assistant._last_reply['music_ok'])
        with patch.object(music_lms, 'dispatch', return_value='Не удалось включить музыку: x'):
            assistant._run_action({'name': 'play_music', 'args': {}})
        self.assertFalse(assistant._last_reply['music_ok'])

    def test_cast_reply_pauses_and_resumes_music(self):
        import cast_out
        storage.set_setting('tts_output', 'cast')
        storage.set_setting('tts_engine', 'google')
        storage.set_setting('tts_cast_room', 'hall')
        storage.set_setting('tts_public_base', 'http://pi')
        with patch.object(assistant, '_synthesize', return_value=assistant.TTS_CACHE_WAV), \
             patch.object(music_lms, 'pause_room_if_playing', return_value=True) as pause, \
             patch.object(cast_out, 'prepare') as prep, \
             patch.object(cast_out, 'play', return_value='ok') as play, \
             patch.object(assistant, '_resume_after') as resume:
            assistant.speak('Сейчас плюс пять.')
        pause.assert_called_once_with('hall')
        prep.assert_called_once()
        url = play.call_args.args[0]
        self.assertTrue(url.startswith('http://pi/api/tts/last.wav?t='), url)
        self.assertEqual(play.call_args.kwargs['content_type'], 'audio/wav')
        resume.assert_called_once_with('hall', wait_cast=True)
        storage.set_setting('tts_output', 'local')


class TtsLatencyTests(unittest.TestCase):
    def test_split_first_part_short(self):
        text = 'Первое предложение. ' + ' '.join(f'Предложение номер {i}.' for i in range(30))
        parts = assistant._split_for_tts(text)
        self.assertGreater(len(parts), 2)
        self.assertLessEqual(len(parts[0]), 140)
        self.assertEqual(' '.join(parts).split(), text.split())
        self.assertEqual(assistant._split_for_tts('Коротко.'), ['Коротко.'])

    def test_slow_gemini_falls_back_fast(self):
        import time as _t
        storage.set_setting('tts_google_timeout', '3')
        assistant._gemini_tts_blocked_until = 0.0
        old = (assistant.gemini, assistant.types)
        assistant.gemini, assistant.types = object(), object()
        try:
            with patch.object(assistant, '_gemini_tts_timeout', return_value=0.2), \
                 patch.object(assistant, '_render_gemini_wav_blocking', side_effect=lambda *a: _t.sleep(1) or True):
                t0 = _t.monotonic()
                self.assertFalse(assistant._render_gemini_wav('текст'))
                self.assertLess(_t.monotonic() - t0, 0.8)
            self.assertGreater(assistant._gemini_tts_blocked_until, _t.time())
        finally:
            assistant.gemini, assistant.types = old
            assistant._gemini_tts_blocked_until = 0.0

    def test_local_pipeline_plays_all_parts_in_order(self):
        storage.set_setting('tts_output', 'local')
        played = []
        text = 'Раз. ' * 40 + 'Конец.'
        with patch.object(assistant, '_synthesize_to', side_effect=lambda t, e, i, *a: Path(f'/x/{len(played)}{t[:3]}.wav')), \
             patch.object(assistant, '_play_local_file', side_effect=lambda p: played.append(p)):
            assistant.speak(text)
        self.assertEqual(len(played), len(assistant._split_for_tts(text)))


class TtsFallbackTests(unittest.TestCase):
    def setUp(self):
        import sys, types
        assistant._edge_blocked_until = 0.0
        assistant._gemini_tts_blocked_until = 0.0
        p = patch.dict(sys.modules, {'edge_tts': types.ModuleType('edge_tts')})
        p.start()
        self.addCleanup(p.stop)

    def test_edge_retries_then_alt_voice(self):
        storage.set_setting('tts_voice_local', 'ru-RU-DmitryNeural')
        calls = []

        def once(text, voice, dest, timeout=12.0):
            calls.append(voice)
            if len(calls) < 3:
                raise RuntimeError('close code 1006')
            dest.write_bytes(b'mp3')
        with tempfile.TemporaryDirectory() as d, patch.object(assistant, '_edge_once', side_effect=once), \
             patch.object(assistant.time, 'sleep'):
            self.assertTrue(assistant._render_edge_mp3('текст', Path(d) / 'a.mp3'))
        self.assertEqual(calls, ['ru-RU-DmitryNeural', 'ru-RU-DmitryNeural', 'ru-RU-SvetlanaNeural'])

    def test_edge_down_is_skipped_for_a_while(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(assistant, '_edge_once', side_effect=RuntimeError('1006')) as once, \
             patch.object(assistant.time, 'sleep'):
            self.assertFalse(assistant._render_edge_mp3('т', Path(d) / 'a.mp3'))
            self.assertFalse(assistant._render_edge_mp3('т', Path(d) / 'a.mp3'))
        self.assertEqual(once.call_count, 3)

    def test_offline_voice_is_last_resort(self):
        with patch.object(assistant, '_render_gemini_wav', return_value=False), \
             patch.object(assistant, '_render_edge_mp3', return_value=False), \
             patch.object(assistant, '_render_offline_wav', return_value=True) as off, \
             patch.object(assistant, '_engine_configured', return_value=(True, '')):
            path = assistant._synthesize_to('текст', 'google', 0)
        self.assertEqual(path.suffix, '.wav')
        off.assert_called_once()

    def test_offline_espeak_command(self):
        # не зависеть от того, что реально стоит на машине (Piper/RHVoice на Pi)
        with tempfile.TemporaryDirectory() as d, \
             patch.object(assistant, 'offline_tts_engine', return_value='espeak-ng'), \
             patch.object(assistant.subprocess, 'run', side_effect=lambda cmd, **kw: Path(cmd[cmd.index('-w') + 1]).write_bytes(b'x' * 100)) as run:
            self.assertTrue(assistant._render_offline_wav('привет', Path(d) / 'o.wav'))
        self.assertEqual(run.call_args.args[0][:3], ['espeak-ng', '-v', 'ru'])


class TtsEnginesTests(unittest.TestCase):
    def tearDown(self):
        for k in ('tts_order', 'tts_gcloud_key', 'tts_yandex_key'):
            storage.set_setting(k, '')

    def test_order_from_settings(self):
        storage.set_setting('tts_order', 'gcloud,edge,bogus,yandex')
        self.assertEqual(assistant._synth_order('google'), ['google', 'gcloud', 'edge', 'yandex', 'offline'])
        self.assertEqual(assistant._synth_order('local')[0], 'edge')
        storage.set_setting('tts_order', '')
        self.assertEqual(assistant._synth_order('yandex'), ['yandex', 'edge', 'google', 'gcloud', 'offline'])

    def test_gcloud_request_and_wav(self):
        import base64, io as _io, wave as _wave
        buf = _io.BytesIO()
        with _wave.open(buf, 'wb') as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(b'\0\0' * 100)
        resp = types.SimpleNamespace(status_code=200, text='',
                                     json=lambda: {'audioContent': base64.b64encode(buf.getvalue()).decode()})
        storage.set_setting('tts_gcloud_key', 'K')
        storage.set_setting('tts_gcloud_voice', 'ru-RU-Chirp3-HD-Kore')
        with tempfile.TemporaryDirectory() as d, patch.object(assistant.requests, 'post', return_value=resp) as post:
            dest = Path(d) / 'g.wav'
            self.assertTrue(assistant._render_gcloud_wav('Привет', dest))
            self.assertEqual(dest.read_bytes()[:4], b'RIFF')
        body = post.call_args.kwargs['json']
        self.assertEqual(body['voice'], {'languageCode': 'ru-RU', 'name': 'ru-RU-Chirp3-HD-Kore'})
        self.assertEqual(post.call_args.kwargs['params'], {'key': 'K'})

    def test_yandex_stream_parsed(self):
        import base64, json as _json
        body = '\n'.join(_json.dumps({'result': {'audioChunk': {'data': base64.b64encode(b'\1\0' * n).decode()}}})
                         for n in (10, 20))
        resp = types.SimpleNamespace(status_code=200, text=body)
        storage.set_setting('tts_yandex_key', 'Y')
        with tempfile.TemporaryDirectory() as d, patch.object(assistant.requests, 'post', return_value=resp) as post:
            dest = Path(d) / 'y.wav'
            self.assertTrue(assistant._render_yandex_wav('Привет', dest))
            import wave as _wave
            with _wave.open(str(dest)) as w:
                self.assertEqual(w.getnframes(), 30)
        self.assertEqual(post.call_args.kwargs['headers']['Authorization'], 'Api-Key Y')

    def test_no_key_skips_instantly(self):
        with patch.object(assistant.requests, 'post') as post, \
             patch.dict(os.environ, {'GOOGLE_TTS_API_KEY': '', 'YANDEX_TTS_API_KEY': ''}):
            self.assertFalse(assistant._render_gcloud_wav('x', Path('/tmp/x.wav')))
            self.assertFalse(assistant._render_yandex_wav('x', Path('/tmp/x.wav')))
        post.assert_not_called()

    def test_piper_preferred_offline(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'ru_RU-irina-medium.onnx').write_bytes(b'x')
            with patch.object(assistant, 'PIPER_DIR', Path(d)), \
                 patch.object(assistant, '_piper_bin', return_value='/v/piper'):
                self.assertEqual(assistant.offline_tts_engine(), 'piper')
                self.assertEqual(assistant._piper_model().name, 'ru_RU-irina-medium.onnx')


class TtsStatusTests(unittest.TestCase):
    def setUp(self):
        import sys as _sys
        p = patch.dict(_sys.modules, {'edge_tts': types.ModuleType('edge_tts')})
        p.start(); self.addCleanup(p.stop)
        assistant._edge_blocked_until = 0.0
        for st in assistant._tts_state.values():
            st.update(ok=None, last_ok=0.0, error='', error_at=0.0, msg='')

    def _st(self, eng):
        return next(x for x in assistant.tts_status() if x['engine'] == eng)

    def test_error_recorded_with_reason(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(assistant, '_edge_once', side_effect=RuntimeError('close code 1006')), \
             patch.object(assistant.time, 'sleep'):
            self.assertIsNone(assistant._render_any('edge', 'т', Path(d) / 'a.wav', Path(d) / 'a.mp3'))
        st = self._st('edge')
        self.assertEqual(st['state'], 'paused')           # после 3 неудач — пауза 2 мин
        self.assertIn('1006', st['error'])
        self.assertGreater(st['paused_sec'], 100)

    def test_success_and_not_configured(self):
        def once(text, voice, dest, timeout=8.0):
            dest.write_bytes(b'mp3')
        with tempfile.TemporaryDirectory() as d, patch.object(assistant, '_edge_once', side_effect=once):
            r = assistant.tts_test('edge')
        self.assertTrue(r['ok'])
        self.assertEqual(self._st('edge')['state'], 'ok')
        with patch.dict(os.environ, {'GOOGLE_TTS_API_KEY': ''}):
            storage.set_setting('tts_gcloud_key', '')
            st = self._st('gcloud')
        self.assertEqual((st['state'], st['note']), ('off', 'не задан API-ключ'))

    def test_test_clears_pause(self):
        assistant._edge_blocked_until = assistant.time.time() + 100
        with patch.object(assistant, '_edge_once', side_effect=lambda t, v, d, timeout=8.0: d.write_bytes(b'x')):
            self.assertTrue(assistant.tts_test('edge')['ok'])
        self.assertEqual(assistant._edge_blocked_until, 0.0)


class TtsStickyTests(unittest.TestCase):
    def test_parts_keep_engine_that_worked(self):
        calls = []

        def render(eng, text, wav, mp3):
            calls.append(eng)
            return None if eng == 'edge' and len(calls) == 1 else wav
        storage.set_setting('tts_order', 'edge,google,offline')
        used = {}
        with patch.object(assistant, '_render_any', side_effect=render):
            assistant._synthesize_to('раз', 'local', 0, used)
            assistant._synthesize_to('два', 'local', 1, used)
        self.assertEqual(calls, ['edge', 'google', 'google'])   # вторая часть — тем же голосом
        storage.set_setting('tts_order', '')

    def test_edge_timeout_grows_with_text(self):
        self.assertEqual(assistant._edge_timeout(''), 8.0)
        self.assertGreater(assistant._edge_timeout('я' * 320), 20)


class PersonaAndAttemptsTests(unittest.TestCase):
    def tearDown(self):
        for k in ('persona_gemini', 'persona_groq', 'tts_attempts'):
            storage.set_setting(k, '')

    def test_persona_default_and_custom(self):
        self.assertIn('Формат ответа', assistant.system_prompt())
        self.assertTrue(assistant.system_prompt().startswith(assistant.DEFAULT_PERSONA))
        storage.set_setting('persona_gemini', 'Ты строгий дворецкий.')
        self.assertTrue(assistant.system_prompt('gemini').startswith('Ты строгий дворецкий.'))
        self.assertTrue(assistant.system_prompt('groq').startswith('Ты строгий дворецкий.'))
        storage.set_setting('persona_groq', 'Ты пират.')
        self.assertTrue(assistant.system_prompt('groq').startswith('Ты пират.'))
        self.assertTrue(assistant.persona('Groq').startswith('Ты пират.'))
        self.assertIn('Формат ответа', assistant.system_prompt('groq'))   # протокол всегда на месте

    def test_attempts_setting_drives_edge(self):
        import sys as _sys
        storage.set_setting('tts_attempts', '1')
        assistant._edge_blocked_until = 0.0
        with patch.dict(_sys.modules, {'edge_tts': types.ModuleType('edge_tts')}), \
             tempfile.TemporaryDirectory() as d, \
             patch.object(assistant, '_edge_once', side_effect=RuntimeError('x')) as once, \
             patch.object(assistant.time, 'sleep'):
            assistant._render_edge_mp3('т', Path(d) / 'a.mp3')
        self.assertEqual(once.call_count, 1)
        assistant._edge_blocked_until = 0.0

    def test_cloud_retry_but_not_on_bad_key(self):
        storage.set_setting('tts_attempts', '3')
        calls = []

        def fail(text, wav, msg):
            calls.append(1)
            assistant._tlog('gcloud', msg)
            return False
        with patch.object(assistant, '_render_gcloud_wav', side_effect=lambda t, w: fail(t, w, '[TTS] Google Cloud TTS ошибка: timeout')), \
             patch.object(assistant.time, 'sleep'):
            assistant._render_any_raw('gcloud', 'т', Path('/tmp/a.wav'), Path('/tmp/a.mp3'))
        self.assertEqual(len(calls), 3)
        calls.clear()
        with patch.object(assistant, '_render_gcloud_wav', side_effect=lambda t, w: fail(t, w, '[TTS] Google Cloud TTS 400: API key not valid')):
            assistant._render_any_raw('gcloud', 'т', Path('/tmp/a.wav'), Path('/tmp/a.mp3'))
        self.assertEqual(len(calls), 1)


class CueAndActivityTests(unittest.TestCase):
    def test_cue_respects_setting(self):
        import audio_io
        storage.set_setting('sound_cue_wake', '0')
        with patch.object(audio_io, 'play') as play:
            assistant.play_cue('listen')
        play.assert_not_called()
        storage.set_setting('sound_cue_wake', '1')
        storage.set_setting('sound_cue_volume', '50')
        with patch.object(audio_io, 'play') as play:
            assistant.play_cue('listen')
        data, rate = play.call_args.args
        self.assertEqual(rate, assistant.TTS_RATE)
        self.assertLessEqual(int(abs(data).max()), 13000)
        self.assertLess(len(data) / rate, 0.4)

    def test_activity_feed(self):
        import activity
        start = activity.snapshot()['last_id']
        activity.add('voice', 'включи джаз в зале', 'Включил джаз — зал.', 'Gemini')
        snap = activity.snapshot(start)
        self.assertEqual(len(snap['items']), 1)
        self.assertEqual(snap['items'][0]['source'], 'voice')
        self.assertEqual(activity.snapshot(snap['last_id'])['items'], [])

    def test_handle_text_is_recorded(self):
        import activity
        start = activity.snapshot()['last_id']
        assistant.handle_text('какая модель активна')
        items = activity.snapshot(start)['items']
        self.assertEqual(items[-1]['source'], 'text')
        self.assertEqual(items[-1]['heard'], 'какая модель активна')


class RecordPhraseTests(unittest.TestCase):
    def _fake_mic(self, levels):
        import numpy as np
        seq = iter(levels)

        class M:
            def __init__(self, block): self.block = block
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self_inner):
                return (np.ones(self_inner.block, dtype=np.int16) * next(seq))
        return M

    def test_preroll_and_hysteresis(self):
        import audio_io
        storage.set_setting('audio_threshold', '500')
        storage.set_setting('audio_silence_sec', '0.5')
        # фон 100, речь 2000 с тихим провалом 400 (выше 0,6·порога) — не обрывать
        levels = [100] * 5 + [2000] * 5 + [400] * 3 + [2000] * 3 + [100] * 6
        with patch.object(audio_io, 'Mic', self._fake_mic(levels)), \
             patch.object(assistant, '_wait_until_input_available'):
            wav = assistant.record_phrase(wait_timeout=5)
        import io, wave
        with wave.open(io.BytesIO(wav)) as w:
            seconds = w.getnframes() / w.getframerate()
        # 0,3 с предзаписи + 1,1 с речи + 0,5 с тишины
        self.assertAlmostEqual(seconds, 1.9, delta=0.21)

    def test_mic_stall_raises(self):
        import audio_io

        class Stuck:
            read_available = 0
        mic = audio_io.Mic.__new__(audio_io.Mic)
        mic.stream, mic.dev_block = Stuck(), 1600
        mic.STALL_SEC = 0.05
        with self.assertRaises(RuntimeError):
            mic.read()


class GeminiRetryTests(unittest.TestCase):
    def setUp(self):
        self._gemini = assistant.gemini
        self._types = assistant.types
        assistant.gemini = object()
        assistant.types = object()
        assistant._gemini_tts_blocked_until = 0.0
        storage.set_setting('tts_attempts', '3')
        assistant._tts_state['google'] = {'ok': None, 'msg': '', 'kind': '', 'error': '', 'error_at': 0.0}

    def tearDown(self):
        assistant.gemini = self._gemini
        assistant.types = self._types
        assistant._gemini_tts_blocked_until = 0.0
        storage.set_setting('tts_attempts', '3')
        storage.set_setting('tts_output', 'local')
        storage.set_setting('tts_cast_uuid', '')
        storage.set_setting('media_cast_uuid', '')

    def _status(self):
        return next(x for x in assistant.tts_status() if x['engine'] == 'google')

    def test_readerror_once_is_recovered(self):
        calls = {'n': 0}

        def fake(text, dest=assistant.TTS_CACHE_WAV):
            calls['n'] += 1
            if calls['n'] == 1:
                assistant._tts_set('google', kind='transient', kind_name='ReadError')
                return False
            assistant._tts_set('google', kind='ok', kind_name='')
            return True

        with patch.object(assistant, '_render_gemini_wav', side_effect=fake), \
             patch.object(assistant.time, 'sleep'):
            path = assistant._render_any_raw('google', 'привет', Path('a.wav'), Path('a.mp3'))
        self.assertEqual(path, Path('a.wav'))
        self.assertEqual(calls['n'], 2)
        st = self._status()
        self.assertTrue(st['recovered'])
        self.assertEqual(st['recover_n'], 2)

    def test_readerror_every_time_then_edge(self):
        def render(eng, text, wav, mp3):
            if eng == 'google':
                assistant._tts_set('google', kind='transient', kind_name='ReadError')
                return None
            if eng == 'edge':
                return mp3
            return None
        with patch.object(assistant, '_render_any', side_effect=render):
            path = assistant._synthesize('текст', 'google')
        self.assertEqual(path.suffix, '.mp3')
        self.assertEqual(self._status()['fallback'], 'edge')

    def test_no_retry_on_400_429_or_timeout(self):
        for kind in ('bad_request', 'quota', 'timeout'):
            calls = {'n': 0}

            def fake(text, dest=assistant.TTS_CACHE_WAV, kind=kind):
                calls['n'] += 1
                assistant._tts_set('google', kind=kind, kind_name=kind)
                return False

            with patch.object(assistant, '_render_gemini_wav', side_effect=fake), \
                 patch.object(assistant.time, 'sleep'):
                self.assertIsNone(assistant._render_any_raw('google', 'т', Path('a.wav'), Path('a.mp3')))
            self.assertEqual(calls['n'], 1, kind)

    def test_read_timeout_is_not_transient(self):
        class ReadTimeout(Exception):
            pass
        self.assertEqual(assistant._gemini_fail_kind(ReadTimeout('timed out'))[0], 'timeout')
        self.assertEqual(assistant._gemini_fail_kind(ConnectionResetError())[0], 'transient')

    def test_retry_budget_caps_attempt(self):
        assistant._gemini_retry_left = 4
        try:
            with patch.object(assistant, '_gemini_tts_timeout', return_value=20):
                self.assertEqual(assistant._gemini_attempt_limit('текст'), 4)
        finally:
            assistant._gemini_retry_left = None

    def test_cast_parts_keep_order_past_five(self):
        import wave as _wave
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)

            def fake(text, engine, idx, used=None, folder=None, stick=False):
                dest_dir = Path(folder) if folder else root
                dest_dir.mkdir(parents=True, exist_ok=True)
                path = dest_dir / f'part{idx}.wav'
                with _wave.open(str(path), 'wb') as handle:
                    handle.setnchannels(1)
                    handle.setsampwidth(2)
                    handle.setframerate(24000)
                    handle.writeframes(b'\x01\x00' * (idx + 1))
                if used is not None:
                    used['engine'] = 'offline'
                return path

            dest = root / 'last.wav'
            with patch.object(assistant, '_synthesize_to', side_effect=fake), \
                 patch.object(assistant, 'TTS_CACHE_WAV', dest), \
                 patch.object(assistant, 'TTS_CACHE_DIR', root):
                out = assistant._synthesize_for_cast([f'часть {i}.' for i in range(7)], 'local')
            self.assertEqual(out, dest)
            with _wave.open(str(dest)) as handle:
                self.assertEqual(handle.getnframes(), sum(range(1, 8)))

    def test_same_device_video_uses_speaker(self):
        storage.set_setting('tts_output', 'cast')
        storage.set_setting('tts_cast_uuid', 'same-device')
        storage.set_setting('media_cast_uuid', 'same-device')
        with patch.object(assistant, '_speak_local_pipeline') as local, \
             patch('cast_media.is_active', return_value=True), \
             patch.object(assistant, '_synthesize') as synth:
            assistant.speak('Привет.')
        local.assert_called_once()
        synth.assert_not_called()

    def test_concat_wav_parts(self):
        import wave as _wave
        with tempfile.TemporaryDirectory() as folder:
            paths = []
            for name, count in (('a.wav', 10), ('b.wav', 11)):
                path = Path(folder) / name
                with _wave.open(str(path), 'wb') as handle:
                    handle.setnchannels(1)
                    handle.setsampwidth(2)
                    handle.setframerate(24000)
                    handle.writeframes(b'\x01\x00' * count)
                paths.append(path)
            dest = Path(folder) / 'out.wav'
            self.assertTrue(assistant._concat_wavs(paths, dest))
            with _wave.open(str(dest)) as handle:
                self.assertEqual(handle.getnframes(), 21)

    def test_youtube_action_does_not_call_music(self):
        import media_voice
        with patch.object(media_voice, 'dispatch', return_value='Включаю: кот') as media, \
             patch.object(music_lms, 'dispatch') as music:
            text = assistant._run_action({'name': 'youtube_play', 'args': {'query': 'кот'}})
        self.assertEqual(text, 'Включаю: кот')
        media.assert_called_once()
        music.assert_not_called()
        self.assertFalse(assistant._last_reply['music_ok'])

    def test_dialog_yes_is_local(self):
        import media_voice
        media_voice.reset_dialog()
        media_voice._open('add', 'Добавить?', items=[{'title': 'A', 'seeders': 10, 'size': 1}], index=0, pending={})
        with patch.object(media_voice, '_add_current', return_value='Добавил. Включить на телевизоре?'):
            self.assertIn('Добавил', assistant._local_command('да'))
        media_voice.reset_dialog()
