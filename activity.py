"""Лента диалога для веб-страницы: голосовые и текстовые запросы, текущее состояние.

Плюс sd_notify (READY/WATCHDOG) без пакета systemd: датаграмма в NOTIFY_SOCKET.
"""
from __future__ import annotations

import os
import socket
import threading
import time
from collections import deque

_lock = threading.Lock()
_items: deque = deque(maxlen=30)
_seq = 0
_state = {'state': 'idle', 'since': time.time()}  # idle | listening | thinking | speaking
_meter = {'level': 0.0, 'score': 0.0, 'noise': 0.0, 'threshold': 0.0, 'wake': 0.0}
_audio_loop_unix = 0
_sd_ready_sent = False
_sd_last_ping = 0.0


def sd_notify(message: str) -> bool:
    """Одно уведомление systemd. Без NOTIFY_SOCKET — no-op (тесты и запуск вручную)."""
    addr = os.environ.get('NOTIFY_SOCKET', '').strip()
    payload = (message or '').strip()
    if not addr or not payload:
        return False
    if addr.startswith('@'):
        addr = '\0' + addr[1:]
    data = payload.encode('utf-8')
    if not data.endswith(b'\n'):
        data += b'\n'
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            sock.sendto(data, addr)
        finally:
            sock.close()
    except (OSError, AttributeError):
        return False
    return True


def ping_watchdog(*, ready: bool = False, min_interval: float = 30.0) -> None:
    """WATCHDOG из главного цикла. Интервал короче половины WatchdogSec.

    Заодно обновляет ``audio_loop_unix``, чтобы тихое ожидание слова активации
    не выглядело зависшим циклом. ``ready=True`` шлёт READY=1 один раз.
    """
    global _sd_ready_sent, _sd_last_ping
    now = time.monotonic()
    if ready and not _sd_ready_sent:
        sd_notify('READY=1')
        _sd_ready_sent = True
        _sd_last_ping = 0.0
    if now - _sd_last_ping < min_interval:
        return
    _sd_last_ping = now
    touch_audio_loop()
    sd_notify('WATCHDOG=1')


def touch_audio_loop() -> None:
    global _audio_loop_unix
    with _lock:
        _audio_loop_unix = int(time.time())


def audio_loop_unix() -> int:
    with _lock:
        return int(_audio_loop_unix)


def meter(level: float, score: float | None = None, noise: float | None = None,
          threshold: float | None = None, wake: float | None = None) -> None:
    """Индикатор для страницы: максимум уровня/оценки с прошлого опроса."""
    with _lock:
        _meter['level'] = max(_meter['level'], float(level))
        if score is not None:
            _meter['score'] = max(_meter['score'], float(score))
        if noise is not None:
            _meter['noise'] = float(noise)
        if threshold is not None:
            _meter['threshold'] = float(threshold)
        if wake is not None:
            _meter['wake'] = float(wake)


def add(source: str, heard: str, answer: str, provider: str = '') -> dict:
    global _seq
    with _lock:
        _seq += 1
        item = {
            'id': _seq,
            'source': source,          # voice | text
            'heard': heard or '',
            'answer': answer or '',
            'provider': provider or '',
            'time': time.strftime('%H:%M:%S'),
        }
        _items.append(item)
        return dict(item)


def set_state(state: str) -> None:
    with _lock:
        _state.update(state=state, since=time.time())


def snapshot(since: int = 0) -> dict:
    with _lock:
        snap = {
            'items': [dict(x) for x in _items if x['id'] > since],
            'last_id': _seq,
            'state': _state['state'],
            'meter': dict(_meter),
        }
        _meter['level'] = 0.0
        _meter['score'] = 0.0
        return snap
