"""Слово активации: openWakeWord (готовые/свои модели) или своя фраза через Vosk.

openWakeWord слушает только те фразы, на которые обучена модель:
готовые — «Hey Jarvis», «Alexa», «Hey Mycroft», «Hey Rhasspy»; любую другую фразу
можно использовать, только обучив свою модель (.onnx) и указав путь к файлу.

Vosk (локальное распознавание речи, офлайн) позволяет задать любую русскую фразу
текстом, например «привет дом». Нужен пакет vosk и модель vosk-model-small-ru
(tools/install-vosk.sh). Точнее и быстрее на Pi 3 — openWakeWord.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

import numpy as np

import paths
import storage

OWW_MODELS = {
    'hey_jarvis': 'Hey Jarvis',
    'alexa': 'Alexa',
    'hey_mycroft': 'Hey Mycroft',
    'hey_rhasspy': 'Hey Rhasspy',
}
DEFAULT_VOSK_MODEL = paths.vosk_model_dir()

_lock = threading.Lock()
_detector = None
_detector_key = None
_status = {'engine': '', 'label': '', 'error': '', 'wanted': ''}
_failed_at = 0.0
RETRY_FAILED_SEC = 60
VOSK_MODEL_URL = 'https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip'
_vosk_dl = {'running': False, 'error': ''}


def _download_vosk_model(dest: str) -> None:
    """Фоновая загрузка русской модели Vosk (~45 МБ), если выбрана «своя фраза», а модели нет."""
    if _vosk_dl['running'] or os.path.isdir(dest):
        return
    _vosk_dl.update(running=True, error='')

    def _run():
        import shutil, tempfile, zipfile
        try:
            import requests
            print('[WAKE] Скачиваю модель Vosk для своей фразы (~45 МБ)…')
            tmp = tempfile.mkdtemp()
            zpath = os.path.join(tmp, 'm.zip')
            with requests.get(VOSK_MODEL_URL, stream=True, timeout=60) as r:
                r.raise_for_status()
                with open(zpath, 'wb') as f:
                    for part in r.iter_content(1 << 20):
                        f.write(part)
            with zipfile.ZipFile(zpath) as z:
                z.extractall(tmp)
            inner = next(os.path.join(tmp, d) for d in os.listdir(tmp)
                         if d.startswith('vosk-model') and os.path.isdir(os.path.join(tmp, d)))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.move(inner, dest)
            shutil.rmtree(tmp, ignore_errors=True)
            print('[WAKE] Модель Vosk установлена:', dest)
        except Exception as exc:
            _vosk_dl['error'] = f'{type(exc).__name__}: {exc}'
            print('[WAKE] Не удалось скачать модель Vosk:', _vosk_dl['error'])
        finally:
            _vosk_dl['running'] = False
    threading.Thread(target=_run, name='vosk-download', daemon=True).start()


def _get(key: str, default: str) -> str:
    try:
        v = storage.get_setting(key, default)
        return str(v).strip() if v is not None and str(v).strip() else default
    except Exception:
        return default


def norm(text: str) -> str:
    t = str(text or '').lower().replace('ё', 'е')
    return re.sub(r'\s+', ' ', re.sub(r'[^\w\s]', ' ', t)).strip()


def config() -> dict:
    phrases = [norm(p) for p in re.split(r'[\n;]', _get('wake_phrases', 'привет дом'))]
    return {
        'engine': 'vosk' if _get('wake_engine', 'oww') == 'vosk' else 'oww',
        'model': _get('wake_model', os.getenv('WAKE_MODEL', 'hey_jarvis')),
        'model_path': _get('wake_model_path', ''),
        'phrases': [p for p in phrases if p],
        'vosk_model': _get('wake_vosk_model', DEFAULT_VOSK_MODEL),
    }


class OwwDetector:
    def __init__(self, model: str, model_path: str):
        from openwakeword.model import Model
        if model == 'custom':
            if not model_path or not os.path.isfile(model_path):
                raise FileNotFoundError(f'файл модели не найден: {model_path or "(не задан)"}')
            target, self.label = model_path, os.path.basename(model_path)
        else:
            if model not in OWW_MODELS:
                model = 'hey_jarvis'
            try:
                from openwakeword.utils import download_models
                download_models(model_names=[model])
            except Exception as exc:
                print(f'[WAKE] Загрузка модели {model}: {type(exc).__name__}: {exc}')
            target, self.label = model, OWW_MODELS[model]
        self.model = Model(wakeword_models=[target], inference_framework='onnx')

    def reset(self):
        if hasattr(self.model, 'reset'):
            self.model.reset()

    def process(self, chunk: np.ndarray, threshold: float) -> bool:
        scores = self.model.predict(chunk)
        self.last_score = float(max(scores.values())) if scores else 0.0
        return self.last_score > threshold


class VoskDetector:
    def __init__(self, model_dir: str, phrases: list[str]):
        if not phrases:
            raise ValueError('не задана ни одна фраза активации')
        if not os.path.isdir(model_dir):
            raise FileNotFoundError(f'модель Vosk не найдена: {model_dir} (запустите tools/install-vosk.sh)')
        from vosk import KaldiRecognizer, Model, SetLogLevel
        SetLogLevel(-1)
        self.phrases = phrases
        self.model = Model(model_dir)
        grammar = json.dumps(phrases + ['[unk]'], ensure_ascii=False)
        self.rec = KaldiRecognizer(self.model, 16000, grammar)
        self.label = ' / '.join(f'«{p}»' for p in phrases)

    def reset(self):
        self.rec.Reset()

    def _hit(self, text: str) -> bool:
        t = norm(text)
        return any(p and p in t for p in self.phrases)

    def process(self, chunk: np.ndarray, threshold: float) -> bool:
        data = np.asarray(chunk, dtype=np.int16).tobytes()
        if self.rec.AcceptWaveform(data):
            hit = self._hit(json.loads(self.rec.Result()).get('text', ''))
        else:
            hit = self._hit(json.loads(self.rec.PartialResult()).get('partial', ''))
        if hit:
            self.rec.Reset()
        return hit


def get_detector():
    """Детектор по текущим настройкам; пересоздаётся, если настройки изменились.
    При ошибке — запасной openWakeWord «Hey Jarvis», чтобы ассистент не «оглох»."""
    global _detector, _detector_key, _failed_at
    cfg = config()
    key = json.dumps(cfg, sort_keys=True, ensure_ascii=False)
    with _lock:
        if _detector is not None and key == _detector_key:
            # неудачную настройку пробуем снова раз в минуту (например, модель Vosk докачалась)
            if not _status.get('error') or time.time() - _failed_at < RETRY_FAILED_SEC:
                return _detector
        wanted = (' / '.join(f'«{p}»' for p in cfg['phrases']) if cfg['engine'] == 'vosk'
                  else (cfg['model_path'] if cfg['model'] == 'custom' else OWW_MODELS.get(cfg['model'], cfg['model'])))
        _status['wanted'] = wanted
        try:
            if cfg['engine'] == 'vosk':
                det = VoskDetector(cfg['vosk_model'], cfg['phrases'])
            else:
                det = OwwDetector(cfg['model'], cfg['model_path'])
            _status.update(engine=cfg['engine'], label=det.label, error='')
        except Exception as exc:
            err = f'{type(exc).__name__}: {exc}'
            if isinstance(exc, ImportError) and cfg['engine'] == 'vosk':
                err = (
                    'не установлен пакет vosk — запустите: sudo bash '
                    f'{paths.code_dir()}/tools/install-vosk.sh'
                )
            elif cfg['engine'] == 'vosk' and not os.path.isdir(cfg['vosk_model']):
                _download_vosk_model(cfg['vosk_model'])
                err = ('модель Vosk скачивается, фраза включится сама через 1–2 минуты'
                       if _vosk_dl['running'] else f'модель Vosk не скачалась: {_vosk_dl["error"]}')
            _failed_at = time.time()
            if _detector is not None and _detector_key == key and _status.get('error'):
                _status['error'] = err          # повтор не удался — остаёмся на запасном
                return _detector
            print(f'[WAKE] Настройка «{wanted}» не применена ({err}) — пока слушаю «Hey Jarvis»')
            det = OwwDetector('hey_jarvis', '')
            _status.update(engine='oww', label=det.label, error=err)
        _detector, _detector_key = det, key
        print(f'[WAKE] Слово активации: {det.label}')
        return det


def status() -> dict:
    return dict(_status)
