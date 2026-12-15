"""Звук: микрофон и динамик Pi через sounddevice (PortAudio/ALSA).

- PortAudio инициализируется лениво: если ALSA/PortAudio сломаны
  (например, ошибка в /etc/asound.conf -> PaErrorCode -9999), служба не падает —
  веб-страница и музыка работают, голосовой контур ждёт и пробует снова.
- Микрофон и динамик выбираются на веб-странице (по имени устройства).
- Частота захвата, порог, паузы и порог wakeword берутся из настроек страницы.
- Внутри ассистента звук всегда 16 кГц моно (нужно wakeword и STT);
  если микрофон работает на другой частоте (часто 48 кГц у USB), звук пересэмплируется.
"""
from __future__ import annotations

import importlib
import os
import sys
import time
from math import gcd

import numpy as np

import storage

PROC_RATE = 16000  # частота обработки (openwakeword, STT)

_sd = None
_sd_error = ''
_sd_failed_at = 0.0


def get_sd(retry_sec: float = 10.0):
    """Модуль sounddevice или None, если PortAudio не инициализировался."""
    global _sd, _sd_error, _sd_failed_at
    if _sd is not None:
        return _sd
    if _sd_failed_at and time.time() - _sd_failed_at < retry_sec:
        return None
    try:
        _sd = importlib.import_module('sounddevice')
        _sd_error = ''
        _sd_failed_at = 0.0
        return _sd
    except Exception as exc:  # OSError (нет libportaudio), PortAudioError (-9999) и т.п.
        sys.modules.pop('sounddevice', None)
        if _sd_error != f'{type(exc).__name__}: {exc}':
            print(f'[AUDIO] PortAudio недоступен: {type(exc).__name__}: {str(exc)[:300]}. '
                  'Проверьте /etc/asound.conf (arecord -l / aplay -L). Веб и музыка работают.')
        _sd_error = f'{type(exc).__name__}: {exc}'
        _sd_failed_at = time.time()
        return None


def last_error() -> str:
    return _sd_error


def _reset_out_rates():
    _working_out_rate.clear()


def refresh() -> None:
    """Перечитать список устройств (после подключения USB-гарнитуры)."""
    _working_out_rate.clear()
    sd = get_sd(0)
    if sd is None:
        return
    try:
        sd._terminate()
        sd._initialize()
    except Exception as exc:
        print(f'[AUDIO] Не удалось перечитать устройства: {type(exc).__name__}: {exc}')


def _setting(key: str, default: str) -> str:
    try:
        v = storage.get_setting(key, default)
        return str(v).strip() if v is not None and str(v).strip() != '' else default
    except Exception:
        return default


def _float(key: str, default: float, lo: float, hi: float) -> float:
    try:
        return max(lo, min(hi, float(_setting(key, str(default)).replace(',', '.'))))
    except ValueError:
        return default


def params() -> dict:
    """Действующие аудиопараметры (страница «Настройка аудио»)."""
    return {
        'in_rate': int(_float('audio_in_rate', 16000, 8000, 96000)),
        'threshold': _float('audio_threshold', 0, 0, 30000),   # 0 = авто по фону
        'gain': _float('audio_gain', 1.0, 0.5, 10.0),
        'wake_gain': _float('audio_wake_gain', 0.0, 0.0, 10.0),   # 0 = авто (АРУ) только для слова активации
        'silence_sec': _float('audio_silence_sec', 1.2, 0.3, 5),
        'max_sec': _float('audio_max_sec', 15, 2, 60),
        'wake_threshold': _float('audio_wake_threshold', float(os.getenv('WAKE_THRESHOLD', '0.35')), 0.05, 0.99),
        'retry_sec': _float('audio_retry_sec', float(os.getenv('AUDIO_RETRY_SEC', '30')), 5, 600),
        'in_device': _setting('audio_in_device', ''),
        'out_device': _setting('audio_out_device', ''),
    }


def list_devices() -> list[dict]:
    sd = get_sd(0)
    if sd is None:
        return []
    out = []
    try:
        for i, d in enumerate(sd.query_devices()):
            out.append({
                'index': i,
                'name': str(d.get('name', '')),
                'in': int(d.get('max_input_channels') or 0),
                'out': int(d.get('max_output_channels') or 0),
                'rate': int(d.get('default_samplerate') or 0),
            })
    except Exception as exc:
        print(f'[AUDIO] query_devices: {type(exc).__name__}: {exc}')
    return out


def _resolve(name: str, kind: str):
    """Имя устройства из настроек -> индекс PortAudio (None = по умолчанию)."""
    if not name:
        return None
    key = 'in' if kind == 'input' else 'out'
    devices = [d for d in list_devices() if d[key] > 0]
    for d in devices:
        if d['name'] == name:
            return d['index']
    low = name.lower()
    for d in devices:
        if low in d['name'].lower():
            return d['index']
    return None  # устройство пропало -> системное по умолчанию


def input_device():
    return _resolve(params()['in_device'], 'input')


def output_device():
    return _resolve(params()['out_device'], 'output')


def input_available() -> bool:
    sd = get_sd()
    if sd is None:
        return False
    try:
        idx = input_device()
        if idx is None:
            dev = sd.default.device
            idx = dev[0] if isinstance(dev, (list, tuple)) else dev
        if idx is None or int(idx) < 0:
            return False
        return int(sd.query_devices(int(idx)).get('max_input_channels') or 0) > 0
    except Exception:
        return False


class _Decimator:
    """Потоковое понижение частоты в целое число раз (48000 -> 16000 = 3:1).

    Фильтр хранит состояние между блоками: раньше каждый блок пересчитывался
    отдельно (resample_poly), и на стыках блоков появлялись щелчки, которые
    мешали слову активации и распознаванию.
    """

    def __init__(self, factor: int, rate: int):
        from scipy.signal import firwin, lfilter_zi
        self.factor = factor
        self.taps = firwin(63, 0.9 * (rate / factor) / 2, fs=rate)
        self.zi = lfilter_zi(self.taps, 1.0) * 0.0
        self.phase = 0

    def __call__(self, x):
        from scipy.signal import lfilter
        y, self.zi = lfilter(self.taps, 1.0, np.asarray(x, dtype=np.float64), zi=self.zi)
        out = y[self.phase::self.factor]
        self.phase = (self.phase - len(y)) % self.factor
        return np.clip(np.round(out), -32768, 32767).astype(np.int16)


def _resampler(src_rate: int, dst_rate: int, stream: bool = False):
    if src_rate == dst_rate:
        return lambda x: x
    if stream and src_rate % dst_rate == 0:
        return _Decimator(src_rate // dst_rate, src_rate)
    from scipy.signal import resample_poly
    g = gcd(src_rate, dst_rate)
    up, down = dst_rate // g, src_rate // g

    def _conv(x):
        y = resample_poly(x.astype(np.float32), up, down)
        return np.clip(y, -32768, 32767).astype(np.int16)
    return _conv


_working_out_rate: dict = {}  # динамик -> частота воспроизведения, которую он принял
_working_rate: dict = {}   # устройство -> частота, которую оно реально приняло
noise_floor = 0.0          # медианный уровень фона (обновляется в ожидании слова активации)


class WakeAgc:
    """Автоусиление для детектора слова активации.

    Пиковый уровень речи за последние ~3 с приводится к целевому (2500), усиление
    меняется плавно и только когда есть речь (пик заметно выше фона), чтобы не
    раздувать тишину. Значение >0 в настройке — фиксированное усиление."""

    TARGET = 2500.0
    MAX_GAIN = 6.0

    def __init__(self, fixed: float = 0.0):
        from collections import deque
        self.fixed = fixed
        self.gain = fixed if fixed > 0 else 1.0
        self.levels = deque(maxlen=37)    # ~3 с по 80 мс

    def __call__(self, chunk: np.ndarray, noise: float) -> np.ndarray:
        lvl = float(np.abs(chunk.astype(np.int32)).mean())
        if self.fixed <= 0:
            self.levels.append(lvl)
            peak = max(self.levels)
            if peak > max(40.0, 4.0 * (noise or 10.0)):
                want = max(1.0, min(self.MAX_GAIN, self.TARGET / max(peak, 1.0)))
                self.gain += (want - self.gain) * 0.15
        if abs(self.gain - 1.0) < 0.02:
            return chunk
        return np.clip(chunk.astype(np.float32) * self.gain, -32768, 32767).astype(np.int16)


def migrate_settings() -> None:
    """Однократно: старые значения по умолчанию (порог 500, wakeword 0.5) были
    слишком строгими для USB-гарнитур — переводим их на авто-порог и 0.35."""
    try:
        import storage
        if storage.get_setting('audio_rc21_migrated', '') == '1':
            return
        if storage.get_setting('audio_threshold', '') == '500':
            storage.set_setting('audio_threshold', '0')
            print('[AUDIO] Порог громкости 500 → авто (по фону микрофона)')
        if storage.get_setting('audio_wake_threshold', '') in ('0.5', '0.50'):
            storage.set_setting('audio_wake_threshold', '0.35')
            print('[AUDIO] Порог слова активации 0.5 → 0.35')
        storage.set_setting('audio_rc21_migrated', '1')
    except Exception as exc:
        print('[AUDIO] Миграция настроек не выполнена:', exc)


def speech_threshold(noise: float | None = None) -> float:
    """Порог начала речи: из настроек или авто (4× фон, не ниже 60)."""
    p = params()
    if p['threshold'] > 0:
        return p['threshold']
    n = noise if noise is not None else noise_floor
    return max(60.0, 4.0 * (n or 15.0))


def _candidate_rates(sd, device, wanted: int) -> list[int]:
    rates = [wanted]
    try:
        info = sd.query_devices(device if device is not None else sd.default.device[0])
        rates.append(int(info.get('default_samplerate') or 0))
    except Exception:
        pass
    rates += [48000, 44100, 32000, 16000]
    out = []
    for r in rates:
        if r and r not in out:
            out.append(r)
    return out


class Mic:
    """Поток с микрофона, отдающий блоки 16 кГц int16 нужного размера.

    Если устройство не принимает частоту из настроек (PaErrorCode -9997,
    у USB-гарнитур часто только 48 кГц), перебираются частота устройства
    по умолчанию, 48000, 44100, 32000, 16000; найденная запоминается.
    """

    def __init__(self, block: int):
        sd = get_sd()
        if sd is None:
            raise RuntimeError('PortAudio недоступен: ' + _sd_error)
        self.block = block
        device = input_device()
        wanted = _working_rate.get(device) or params()['in_rate']
        last_exc = None
        for rate in _candidate_rates(sd, device, wanted):
            dev_block = max(1, int(round(block * rate / PROC_RATE)))
            try:
                stream = sd.InputStream(samplerate=rate, channels=1, dtype='int16',
                                        blocksize=dev_block, device=device, latency='high')
            except Exception as exc:
                last_exc = exc
                continue
            if rate != params()['in_rate'] and _working_rate.get(device) != rate:
                print(f'[AUDIO] Микрофон не принял {params()["in_rate"]} Гц, работаю на {rate} Гц '
                      f'(пересчёт в {PROC_RATE} Гц)')
            _working_rate[device] = rate
            self.rate, self.dev_block, self.stream = rate, dev_block, stream
            self.conv = _resampler(rate, PROC_RATE, stream=True)
            self.gain = params()['gain']
            # первые ~150 мс после открытия USB-микрофона часто содержат щелчок
            self._skip = max(1, int(0.15 * PROC_RATE / block))
            return
        raise last_exc or RuntimeError('Не удалось открыть микрофон')

    def __enter__(self):
        self.stream.__enter__()
        for _ in range(self._skip):
            try:
                self.read()
            except Exception:
                break
        return self

    def __exit__(self, *exc):
        return self.stream.__exit__(*exc)

    STALL_SEC = 3.0

    def read(self) -> np.ndarray:
        """Блок 16 кГц. Если микрофон перестал отдавать данные (зависание ALSA/USB
        после воспроизведения на той же гарнитуре), через 3 с — исключение,
        и главный цикл переоткрывает устройство вместо вечного ожидания."""
        avail = getattr(self.stream, 'read_available', None)
        if isinstance(avail, int):
            t0 = time.monotonic()
            while self.stream.read_available < self.dev_block:
                if time.monotonic() - t0 > self.STALL_SEC:
                    raise RuntimeError('Микрофон перестал отдавать звук (зависание потока) — переоткрываю')
                time.sleep(0.01)
        data, overflowed = self.stream.read(self.dev_block)
        if overflowed:
            self.overflows = getattr(self, 'overflows', 0) + 1
        out = self.conv(np.asarray(data).reshape(-1))
        g = getattr(self, 'gain', 1.0)
        if g != 1.0:
            out = np.clip(out.astype(np.int32) * g, -32768, 32767).astype(np.int16)
        return out


def play(data: np.ndarray, rate: int) -> None:
    """Воспроизвести int16 моно на выбранном динамике (с пересэмплированием при отказе)."""
    sd = get_sd()
    if sd is None:
        raise RuntimeError('PortAudio недоступен: ' + _sd_error)
    dev = output_device()
    known = _working_out_rate.get(dev)
    if known and known != rate:          # уже знаем, что устройство берёт только эту частоту
        sd.play(_resampler(rate, known)(np.asarray(data)), known, device=dev)
        sd.wait()
        return
    try:
        sd.play(data, rate, device=dev)
        sd.wait()
        _working_out_rate[dev] = rate
        return
    except Exception as exc:
        # USB-гарнитуры часто принимают только 48 кГц на hw-устройстве
        try:
            info = sd.query_devices(dev if dev is not None else sd.default.device[1])
            dev_rate = int(info.get('default_samplerate') or 48000)
        except Exception:
            dev_rate = 48000
        if dev_rate == rate:
            raise
        print(f'[AUDIO] {rate} Гц не принято ({type(exc).__name__}), играю на {dev_rate} Гц')
    sd.play(_resampler(rate, dev_rate)(np.asarray(data)), dev_rate, device=dev)
    sd.wait()
    _working_out_rate[dev] = dev_rate
