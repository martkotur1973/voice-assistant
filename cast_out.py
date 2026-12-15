"""Прямой вывод озвучки на Chromecast / Cast-колонку (без LMS и Cast-моста).

Колонка сама скачивает mp3 с веб-сервера Pi (/api/tts/last.mp3) через
Default Media Receiver. Соединение с колонкой держится открытым между фразами,
поэтому повторная озвучка начинается за 1–2 секунды.
"""
from __future__ import annotations

import threading
import time
from uuid import UUID

import storage

_lock = threading.RLock()
_cc = None          # подключённый pychromecast.Chromecast
_cc_key = None      # (uuid, host, port) текущего подключения

CONNECT_TIMEOUT = 8.0


def _settings() -> dict:
    return {
        'uuid': storage.get_setting('tts_cast_uuid', '').strip(),
        'name': storage.get_setting('tts_cast_name', '').strip(),
        'host': storage.get_setting('tts_cast_host', '').strip(),
        'port': int(storage.get_setting('tts_cast_port', '8009') or 8009),
    }


def configured() -> bool:
    s = _settings()
    return bool(s['uuid'] or s['host'])


def discover(timeout: float = 5.0) -> list[dict]:
    """Найти Cast-устройства и группы в локальной сети (mDNS)."""
    import zeroconf
    from pychromecast.discovery import CastBrowser, SimpleCastListener

    zconf = zeroconf.Zeroconf()
    browser = CastBrowser(SimpleCastListener(), zconf)
    try:
        browser.start_discovery()
        time.sleep(max(1.0, timeout))
        devices = list(browser.devices.values())
    finally:
        try:
            browser.stop_discovery()
        finally:
            zconf.close()
    out = []
    for info in devices:
        out.append({
            'uuid': str(info.uuid),
            'name': info.friendly_name or str(info.uuid),
            'host': info.host,
            'port': info.port,
            'model': info.model_name or '',
            'type': info.cast_type or '',
        })
    out.sort(key=lambda d: d['name'].lower())
    return out


def _connect():
    """Подключиться к выбранному устройству (или вернуть уже открытое соединение)."""
    global _cc, _cc_key
    s = _settings()
    if not (s['uuid'] or s['host']):
        raise RuntimeError('Колонка Chromecast не выбрана на веб-странице')
    import pychromecast
    key = (s['uuid'], s['host'], s['port'])
    if _cc is not None and _cc_key == key:
        try:
            if _cc.socket_client.is_connected:
                return _cc
        except Exception:
            pass
        _drop()

    cc = None
    if s['host']:
        try:
            uuid = UUID(s['uuid']) if s['uuid'] else UUID(int=0)
            cc = pychromecast.get_chromecast_from_host(
                (s['host'], s['port'], uuid, None, s['name'] or None),
                tries=1, timeout=CONNECT_TIMEOUT)
            cc.wait(timeout=CONNECT_TIMEOUT)
        except Exception as exc:
            print(f'[CAST] {s["host"]}:{s["port"]} недоступен ({type(exc).__name__}) — ищу по UUID')
            try:
                if cc is not None:
                    cc.disconnect(timeout=1)
            except Exception:
                pass
            cc = None
    if cc is None and s['uuid']:
        # IP мог смениться (DHCP) — ищем по UUID и запоминаем новый адрес
        casts, browser = pychromecast.get_listed_chromecasts(
            uuids=[UUID(s['uuid'])], discovery_timeout=6)
        try:
            browser.stop_discovery()
        except Exception:
            pass
        if not casts:
            raise RuntimeError(f'Chromecast «{s["name"] or s["uuid"]}» не найден в сети')
        cc = casts[0]
        cc.wait(timeout=CONNECT_TIMEOUT)
        info = cc.cast_info
        storage.set_setting('tts_cast_host', str(info.host))
        storage.set_setting('tts_cast_port', str(info.port))
        key = (s['uuid'], str(info.host), int(info.port))
    if cc is None:
        raise RuntimeError('Не удалось подключиться к Chromecast')
    _cc, _cc_key = cc, key
    return cc


def _drop():
    global _cc, _cc_key
    try:
        if _cc is not None:
            _cc.disconnect(timeout=1)
    except Exception:
        pass
    _cc, _cc_key = None, None


APP_MEDIA_RECEIVER = 'CC1AD845'


def prepare() -> None:
    """Подключиться и заранее запустить Default Media Receiver на колонке.

    Вызывается параллельно с синтезом речи: запуск приложения на колонке
    (особенно если на ней играл Cast-мост LMS) занимает 2–4 секунды.
    """
    with _lock:
        cc = _connect()
        if cc.app_id != APP_MEDIA_RECEIVER:
            cc.start_app(APP_MEDIA_RECEIVER, timeout=10)


def play(url: str, title: str = 'Ассистент', content_type: str = 'audio/mpeg') -> str:
    """Воспроизвести аудио по URL на выбранном Chromecast. Исключение — при неудаче."""
    with _lock:
        for attempt in (1, 2):
            try:
                cc = _connect()
                mc = cc.media_controller
                mc.play_media(url, content_type, title=title, stream_type='BUFFERED')
                mc.block_until_active(timeout=10)
                return f'Озвучка на Chromecast «{cc.name or _settings()["name"]}».'
            except Exception:
                _drop()
                if attempt == 2:
                    raise
    raise RuntimeError('unreachable')


def wait_done(timeout: float = 90.0) -> None:
    """Дождаться окончания воспроизведения ответа на колонке."""
    with _lock:
        cc = _cc
    if cc is None:
        return
    t_start = time.time()
    deadline = t_start + timeout
    started = False
    while time.time() < deadline:
        with _lock:
            if cc is not _cc:
                return
        try:
            state = cc.media_controller.status.player_state
        except Exception:
            return
        if state in ('PLAYING', 'BUFFERING'):
            started = True
        elif started and state in ('IDLE', 'UNKNOWN'):
            return
        elif not started and time.time() - t_start > 15:
            return  # так и не начало играть
        time.sleep(0.3)


def release() -> None:
    """Закрыть приложение на колонке, чтобы Cast-мост LMS мог снова её занять."""
    with _lock:
        try:
            if _cc is not None and _cc.app_id == APP_MEDIA_RECEIVER:
                _cc.quit_app(timeout=5)
        except Exception as exc:
            print(f'[CAST] quit_app: {type(exc).__name__}: {exc}')


def warm_up() -> None:
    """Подключиться заранее (в фоне), чтобы первая фраза не ждала соединения."""
    def _run():
        try:
            with _lock:
                _connect()
            print('[CAST] Соединение с Chromecast установлено')
        except Exception as exc:
            print(f'[CAST] Предварительное подключение не удалось: {type(exc).__name__}: {exc}')
    if configured():
        threading.Thread(target=_run, name='cast-warmup', daemon=True).start()


def reset() -> None:
    with _lock:
        _drop()
