import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

_TMP = tempfile.TemporaryDirectory()
os.environ['ASSISTANT_DB'] = str(Path(_TMP.name) / 'audio.sqlite3')

import storage
import audio_io


class FakeStream:
    def __init__(self, samplerate, channels, dtype, blocksize, device, **kw):
        self.rate, self.block, self.device = samplerate, blocksize, device
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self, n):
        return np.ones((n, 1), dtype=np.int16) * 1000, False


def fake_sd(play_fails_at=None):
    sd = types.ModuleType('sounddevice')
    sd.calls = []
    sd.default = types.SimpleNamespace(device=(1, 1))
    devs = [{'name': 'bcm2835 Headphones', 'max_input_channels': 0, 'max_output_channels': 2, 'default_samplerate': 44100},
            {'name': 'ITROO-OF-JO320USB-M: USB Audio (hw:1,0)', 'max_input_channels': 1,
             'max_output_channels': 2, 'default_samplerate': 48000}]
    sd.query_devices = lambda i=None: devs if i is None else devs[i]
    sd.InputStream = FakeStream

    def play(data, rate, device=None):
        if play_fails_at and rate == play_fails_at:
            raise RuntimeError('Invalid sample rate')
        sd.calls.append((len(data), rate, device))
    sd.play = play
    sd.wait = lambda: None
    return sd


class AudioIoTests(unittest.TestCase):
    def setUp(self):
        audio_io._sd = None
        audio_io._sd_failed_at = 0.0
        for k in ('audio_in_device', 'audio_out_device', 'audio_in_rate', 'audio_gain',
                  'audio_threshold', 'audio_wake_threshold', 'audio_rc21_migrated'):
            storage.set_setting(k, '')
        audio_io.noise_floor = 0.0

    def tearDown(self):
        audio_io._sd = None

    def test_portaudio_failure_does_not_raise(self):
        with patch.object(audio_io.importlib, 'import_module',
                          side_effect=OSError('Error initializing PortAudio: -9999')):
            self.assertIsNone(audio_io.get_sd())
            self.assertFalse(audio_io.input_available())
            self.assertEqual(audio_io.list_devices(), [])
        self.assertIn('9999', audio_io.last_error())

    def test_device_by_name_and_48k_mic_resampled(self):
        audio_io._sd = fake_sd()
        storage.set_setting('audio_in_device', 'ITROO-OF-JO320USB-M: USB Audio (hw:1,0)')
        storage.set_setting('audio_in_rate', '48000')
        self.assertEqual(audio_io.input_device(), 1)
        with audio_io.Mic(1280) as mic:
            self.assertEqual(mic.stream.rate, 48000)
            self.assertEqual(mic.stream.block, 3840)
            self.assertEqual(mic.stream.device, 1)
            self.assertEqual(len(mic.read()), 1280)

    def test_gain_amplifies_and_clips(self):
        audio_io._sd = fake_sd()
        storage.set_setting('audio_gain', '3')
        with audio_io.Mic(1280) as mic:
            block = mic.read()
        self.assertTrue(abs(int(np.median(block)) - 3000) <= 30)
        storage.set_setting('audio_gain', '50')          # ограничено ×10, без переполнения
        with audio_io.Mic(1280) as mic:
            block = mic.read()
        self.assertTrue(int(block.max()) <= 10010)

    def test_speech_threshold_auto_and_manual(self):
        storage.set_setting('audio_threshold', '0')
        self.assertEqual(audio_io.speech_threshold(11), 60.0)     # тихий фон -> минимум 60
        self.assertEqual(audio_io.speech_threshold(100), 400.0)   # 4× фон
        audio_io.noise_floor = 30
        self.assertEqual(audio_io.speech_threshold(), 120.0)
        storage.set_setting('audio_threshold', '150')
        self.assertEqual(audio_io.speech_threshold(100), 150.0)

    def test_migrates_old_strict_defaults_once(self):
        storage.set_setting('audio_threshold', '500')
        storage.set_setting('audio_wake_threshold', '0.5')
        audio_io.migrate_settings()
        self.assertEqual(storage.get_setting('audio_threshold', ''), '0')
        self.assertEqual(storage.get_setting('audio_wake_threshold', ''), '0.35')
        storage.set_setting('audio_threshold', '500')           # пользователь задал сам — не трогаем
        audio_io.migrate_settings()
        self.assertEqual(storage.get_setting('audio_threshold', ''), '500')

    def test_play_remembers_output_rate(self):
        sd = fake_sd(play_fails_at=24000)
        audio_io._sd = sd
        audio_io._working_out_rate.clear()
        storage.set_setting('audio_out_device', 'USB Audio')
        audio_io.play(np.zeros(2400, dtype=np.int16), 24000)
        n = len(sd.calls)
        audio_io.play(np.zeros(2400, dtype=np.int16), 24000)   # сразу 48 кГц, без неудачной попытки
        self.assertEqual(sd.calls[n:], [(4800, 48000, 1)])

    def test_wake_agc_boosts_quiet_speech_not_silence(self):
        agc = audio_io.WakeAgc(0)
        rng = np.random.default_rng(1)
        quiet = (rng.standard_normal(1280) * 10).astype(np.int16)
        for _ in range(10):
            agc(quiet, 10)
        self.assertAlmostEqual(agc.gain, 1.0)
        speech = (rng.standard_normal(1280) * 600).astype(np.int16)
        for _ in range(40):
            out = agc(speech, 10)
        self.assertGreater(agc.gain, 3)
        self.assertLessEqual(agc.gain, audio_io.WakeAgc.MAX_GAIN)
        self.assertGreater(np.abs(out.astype(int)).mean(), 1500)
        fixed = audio_io.WakeAgc(2)
        self.assertEqual(int(fixed(np.full(1280, 100, np.int16), 10)[0]), 200)

    def test_mic_falls_back_to_device_rate(self):
        sd = fake_sd()

        class Strict(FakeStream):
            def __init__(self, samplerate, **kw):
                if samplerate != 48000:
                    raise RuntimeError('Invalid sample rate [PaErrorCode -9997]')
                super().__init__(samplerate, **kw)
        sd.InputStream = Strict
        audio_io._sd = sd
        audio_io._working_rate.clear()
        storage.set_setting('audio_in_rate', '16000')
        with audio_io.Mic(1280) as mic:
            self.assertEqual(mic.rate, 48000)
            self.assertEqual(len(mic.read()), 1280)
        self.assertEqual(audio_io._working_rate[None], 48000)

    def test_play_resamples_when_rate_rejected(self):
        sd = fake_sd(play_fails_at=24000)
        audio_io._sd = sd
        storage.set_setting('audio_out_device', 'USB Audio')
        audio_io.play(np.zeros(24000, dtype=np.int16), 24000)
        self.assertEqual(sd.calls, [(48000, 48000, 1)])

    def test_assistant_does_not_import_sounddevice_at_module_level(self):
        src = (Path(audio_io.__file__).with_name('assistant.py')).read_text(encoding='utf-8')
        self.assertNotIn('import sounddevice', src)


if __name__ == '__main__':
    unittest.main()
