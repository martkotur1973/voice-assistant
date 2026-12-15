import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

_TMP = tempfile.TemporaryDirectory()
os.environ['ASSISTANT_DB'] = str(Path(_TMP.name) / 'wake.sqlite3')

import storage
import wakeword


class FakeOwwModel:
    def __init__(self, wakeword_models, inference_framework):
        self.models = wakeword_models
    def reset(self): pass
    def predict(self, x): return {'m': 0.9}


def oww_modules():
    pkg = types.ModuleType('openwakeword')
    model = types.ModuleType('openwakeword.model')
    model.Model = FakeOwwModel
    utils = types.ModuleType('openwakeword.utils')
    utils.download_models = lambda model_names: None
    return {'openwakeword': pkg, 'openwakeword.model': model, 'openwakeword.utils': utils}


class FakeRec:
    def __init__(self, model, rate, grammar):
        self.grammar = json.loads(grammar)
        self.text = ''
    def AcceptWaveform(self, data): return True
    def Result(self): return json.dumps({'text': self.text})
    def PartialResult(self): return json.dumps({'partial': ''})
    def Reset(self): pass


def vosk_module():
    m = types.ModuleType('vosk')
    m.Model = lambda d: object()
    m.KaldiRecognizer = FakeRec
    m.SetLogLevel = lambda n: None
    return m


class WakewordTests(unittest.TestCase):
    def setUp(self):
        wakeword._detector = None
        wakeword._detector_key = None
        for k, v in (('wake_engine', 'oww'), ('wake_model', 'alexa'), ('wake_phrases', 'привет дом'),
                     ('wake_vosk_model', '/nonexistent')):
            storage.set_setting(k, v)

    def test_oww_model_from_settings(self):
        with patch.dict(sys.modules, oww_modules()):
            det = wakeword.get_detector()
        self.assertEqual(det.model.models, ['alexa'])
        self.assertEqual(det.label, 'Alexa')
        self.assertTrue(det.process(np.zeros(1280, dtype=np.int16), 0.5))

    def test_vosk_missing_model_falls_back_to_jarvis(self):
        storage.set_setting('wake_engine', 'vosk')
        with patch.dict(sys.modules, oww_modules()), \
             patch.object(wakeword, '_download_vosk_model') as dl:
            det = wakeword.get_detector()
        self.assertEqual(det.label, 'Hey Jarvis')
        self.assertIn('Vosk', wakeword.status()['error'])
        self.assertEqual(wakeword.status()['wanted'], '«привет дом»')
        dl.assert_called_once_with('/nonexistent')

    def test_failed_setting_is_retried_and_applied(self):
        storage.set_setting('wake_engine', 'vosk')
        storage.set_setting('wake_vosk_model', os.path.join(_TMP.name, 'later'))
        mods = dict(oww_modules(), vosk=vosk_module())
        with patch.dict(sys.modules, mods), patch.object(wakeword, '_download_vosk_model'):
            a = wakeword.get_detector()
            self.assertEqual(a.label, 'Hey Jarvis')
            self.assertIs(wakeword.get_detector(), a)          # до минуты — без повторов
            os.makedirs(os.path.join(_TMP.name, 'later'), exist_ok=True)  # модель «докачалась»
            wakeword._failed_at -= wakeword.RETRY_FAILED_SEC + 1
            b = wakeword.get_detector()
        self.assertEqual(b.label, '«привет дом»')
        self.assertEqual(wakeword.status()['error'], '')

    def test_vosk_phrase_detection(self):
        storage.set_setting('wake_engine', 'vosk')
        storage.set_setting('wake_phrases', 'Привет, дом!\nэй ассистент')
        storage.set_setting('wake_vosk_model', _TMP.name)
        with patch.dict(sys.modules, {'vosk': vosk_module()}):
            det = wakeword.get_detector()
        self.assertEqual(det.rec.grammar, ['привет дом', 'эй ассистент', '[unk]'])
        det.rec.text = '[unk] привет дом'
        self.assertTrue(det.process(np.zeros(1280, dtype=np.int16), 0.5))
        det.rec.text = 'привет'
        self.assertFalse(det.process(np.zeros(1280, dtype=np.int16), 0.5))

    def test_settings_change_rebuilds_detector(self):
        with patch.dict(sys.modules, oww_modules()):
            a = wakeword.get_detector()
            self.assertIs(a, wakeword.get_detector())
            storage.set_setting('wake_model', 'hey_mycroft')
            b = wakeword.get_detector()
        self.assertIsNot(a, b)
        self.assertEqual(b.label, 'Hey Mycroft')


if __name__ == '__main__':
    unittest.main()


class MeterTests(unittest.TestCase):
    def test_meter_keeps_max_until_poll(self):
        import activity
        activity.snapshot()
        activity.meter(10, 0.1, 11, 60, wake=0.35)
        activity.meter(300, 0.3)
        activity.meter(50, 0.2)
        m = activity.snapshot()['meter']
        self.assertEqual((m['level'], m['score'], m['noise'], m['threshold'], m['wake']),
                         (300.0, 0.3, 11.0, 60.0, 0.35))
        self.assertEqual(activity.snapshot()['meter']['level'], 0.0)
