"""Видео на Chromecast телевизора.

Соединение и настройки media_cast_* отдельные от колонки ответов (cast_out).
Обнаружение устройств — cast_out.discover.
До двух телевизоров в media_cast_devices; media_cast_* — устройство по умолчанию.
"""
from __future__ import annotations

import contextvars
import json
import threading
from urllib.parse import urlparse
from uuid import UUID

import netutil
import storage

_lock = threading.RLock()
_cc = None
_cc_key = None
_device_hint: contextvars.ContextVar[str | None] = contextvars.ContextVar('media_device', default=None)

NOT_SELECTED = 'Chromecast с телевизором не выбран на странице настроек'
NOT_RESPONDING = 'Chromecast не отвечает'
NOT_FOUND = 'Не нашёл ролик'
YT_OFF = 'YouTube выключен в настройках панели'
BAD_DEVICE = 'Не узнал телевизор. Выберите устройство в настройках или назовите псевдоним.'


def discover(timeout: float = 5.0) -> list[dict]:
    from cast_out import discover as find
    return find(timeout)


def set_device(hint: str | None):
    """Выбрать телевизор по псевдониму/uuid на время команды. Возвращает token ContextVar."""
    return _device_hint.set((hint or '').strip() or None)


def reset_device(token) -> None:
    _device_hint.reset(token)


def list_devices() -> list[dict]:
    try:
        raw = json.loads(storage.get_setting('media_cast_devices', '[]') or '[]')
    except Exception:
        raw = []
    out = []
    if isinstance(raw, list):
        for item in raw[:2]:
            if not isinstance(item, dict):
                continue
            uuid = str(item.get('uuid') or '').strip()
            if not uuid:
                continue
            out.append({
                'uuid': uuid,
                'name': str(item.get('name') or uuid).strip(),
                'host': str(item.get('host') or '').strip(),
                'port': str(item.get('port') or '8009').strip() or '8009',
                'alias': str(item.get('alias') or '').strip(),
                'default': bool(item.get('default')),
            })
    if out:
        return out
    uuid = (storage.get_setting('media_cast_uuid', '') or '').strip()
    if not uuid:
        return []
    return [{
        'uuid': uuid,
        'name': (storage.get_setting('media_cast_name', '') or uuid).strip(),
        'host': (storage.get_setting('media_cast_host', '') or '').strip(),
        'port': (storage.get_setting('media_cast_port', '8009') or '8009').strip(),
        'alias': '',
        'default': True,
    }]


def _norm(text: str) -> str:
    return ' '.join((text or '').casefold().replace('ё', 'е').split())


def resolve_device(hint: str | None = None) -> dict | None:
    """Найти устройство по псевдониму, uuid или имени. Пустой hint — устройство по умолчанию."""
    devices = list_devices()
    if not devices:
        return None
    value = _norm(hint or '')
    if not value:
        for item in devices:
            if item.get('default'):
                return item
        return devices[0]
    for item in devices:
        options = {_norm(item['uuid']), _norm(item['name']), _norm(item.get('alias') or '')}
        options.discard('')
        if value in options:
            return item
    return None


def _settings() -> dict:
    try:
        timeout_s = float(storage.get_setting('cast_timeout_s', '8') or 8)
    except ValueError:
        timeout_s = 8.0
    hint = _device_hint.get()
    device = resolve_device(hint)
    if hint and device is None:
        raise RuntimeError(BAD_DEVICE)
    if device is None:
        uuid = (storage.get_setting('media_cast_uuid', '') or '').strip()
        name = (storage.get_setting('media_cast_name', '') or '').strip()
        host = (storage.get_setting('media_cast_host', '') or '').strip()
        port_s = (storage.get_setting('media_cast_port', '8009') or '8009').strip()
    else:
        uuid, name, host, port_s = device['uuid'], device['name'], device['host'], device['port']
    try:
        port = int(port_s or 8009)
    except ValueError:
        port = 8009
    return {
        'uuid': uuid,
        'name': name,
        'host': host,
        'port': port,
        'timeout': max(3.0, min(60.0, timeout_s)),
        'volume': (storage.get_setting('cast_default_volume', '') or '').strip(),
    }


def configured() -> bool:
    try:
        s = _settings()
    except RuntimeError:
        return False
    return bool(s['uuid'] or s['host'])


def _host_is_private(host: str) -> bool:
    return netutil.host_is_private(host)


def _disconnect(cc) -> None:
    try:
        if cc is not None:
            cc.disconnect(timeout=1)
    except Exception:
        pass


def _drop() -> None:
    global _cc, _cc_key
    try:
        if _cc is not None:
            _cc.disconnect(timeout=1)
    except Exception:
        pass
    _cc, _cc_key = None, None


def _connect():
    """Своё соединение с телевизором, не cast_out._cc."""
    global _cc, _cc_key
    s = _settings()
    if not (s['uuid'] or s['host']):
        raise RuntimeError(NOT_SELECTED)
    if s['host'] and not _host_is_private(s['host']):
        print('[CAST] адрес телевизора вне локальной сети')
        raise RuntimeError(NOT_RESPONDING)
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
    timeout = s['timeout']
    if s['host']:
        try:
            uuid = UUID(s['uuid']) if s['uuid'] else UUID(int=0)
            cc = pychromecast.get_chromecast_from_host(
                (s['host'], s['port'], uuid, None, s['name'] or None),
                tries=1, timeout=timeout)
            cc.wait(timeout=timeout)
        except Exception as exc:
            print(f'[CAST] телевизор недоступен ({type(exc).__name__}) — ищу по UUID')
            try:
                if cc is not None:
                    cc.disconnect(timeout=1)
            except Exception:
                pass
            cc = None
    if cc is None and s['uuid']:
        casts, browser = pychromecast.get_listed_chromecasts(
            uuids=[UUID(s['uuid'])], discovery_timeout=min(6.0, timeout))
        try:
            browser.stop_discovery()
        except Exception:
            pass
        if not casts:
            print('[CAST] телевизор не найден по UUID')
            raise RuntimeError(NOT_RESPONDING)
        cc = casts[0]
        try:
            cc.wait(timeout=timeout)
            info = cc.cast_info
            host = str(info.host)
            if host and not _host_is_private(host):
                print('[CAST] адрес телевизора вне локальной сети')
                raise RuntimeError(NOT_RESPONDING)
            storage.set_setting('media_cast_host', host)
            storage.set_setting('media_cast_port', str(info.port))
            key = (s['uuid'], host, int(info.port))
        except Exception:
            _disconnect(cc)
            cc = None
            raise
    if cc is None:
        raise RuntimeError(NOT_RESPONDING)
    _cc, _cc_key = cc, key
    return cc


def _budget_left() -> float | None:
    try:
        import media_voice
        return media_voice.seconds_left()
    except Exception:
        return None


def _call(fn):
    if not configured():
        raise RuntimeError(NOT_SELECTED)
    with _lock:
        for attempt in (1, 2):
            if attempt == 2:
                left = _budget_left()
                if left is not None and left < 3:
                    raise RuntimeError(NOT_RESPONDING)
            try:
                cc = _connect()
                return fn(cc)
            except RuntimeError as exc:
                if str(exc) in (NOT_SELECTED, BAD_DEVICE):
                    raise
                print(f'[CAST] {type(exc).__name__}')
                _drop()
                if attempt == 2:
                    raise RuntimeError(NOT_RESPONDING) from None
            except Exception as exc:
                print(f'[CAST] {type(exc).__name__}')
                _drop()
                if attempt == 2:
                    raise RuntimeError(NOT_RESPONDING) from None
    raise RuntimeError(NOT_RESPONDING)


def _phrase(exc: BaseException) -> str:
    text = str(exc)
    if text in (NOT_SELECTED, NOT_RESPONDING, NOT_FOUND, YT_OFF, BAD_DEVICE):
        return text
    return NOT_RESPONDING


def _apply_volume(cc) -> None:
    raw = _settings()['volume']
    if not raw:
        return
    try:
        level = float(raw)
    except ValueError:
        return
    try:
        cc.set_volume(max(0.0, min(1.0, level / 100.0)))
    except Exception as exc:
        print(f'[CAST] громкость: {type(exc).__name__}')


def _playing(cc) -> bool:
    if cc is None:
        return False
    try:
        state = cc.media_controller.status.player_state
    except Exception:
        return False
    return state in ('PLAYING', 'BUFFERING', 'PAUSED')


def is_active() -> bool:
    """Идёт ли видео. Долгую команду не ждёт: если соединение занято, считает, что видео идёт.

    Новое соединение не открывает: второй клиент Chromecast оборвал бы ролик.
    Видно только соединение ассистента или колонки ответов.
    """
    if not _lock.acquire(timeout=0.2):
        return True
    try:
        cc = _cc
    finally:
        _lock.release()
    if _playing(cc):
        return True
    try:
        import cast_out
        return _playing(getattr(cast_out, '_cc', None))
    except Exception:
        return False


def check() -> str:
    if not configured():
        return NOT_SELECTED
    try:
        cc = _call(lambda cast: cast)
        name = getattr(cc, 'name', '') or _settings()['name'] or 'Chromecast'
        return f'найден: {name}'
    except Exception as exc:
        print(f'[CAST] проверка телевизора: {type(exc).__name__}')
        return NOT_RESPONDING if str(exc) != NOT_SELECTED else NOT_SELECTED


def _yt_search_entries(query: str, limit: int) -> list[dict]:
    import yt_dlp
    opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': True,
        'skip_download': True,
        'socket_timeout': 10,
        'noplaylist': True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f'ytsearch{limit}:{query}', download=False) or {}
    entries = info.get('entries') or []
    return [e for e in entries if isinstance(e, dict)]


def _yt_details(video_id: str) -> dict:
    import yt_dlp
    opts = {
        'quiet': True, 'no_warnings': True, 'skip_download': True,
        'socket_timeout': 10, 'noplaylist': True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(video_id, download=False) or {}
    return info if isinstance(info, dict) else {}


def _accept_youtube(entry: dict, max_min: int, safe: bool) -> dict | None:
    video_id = str(entry.get('id') or '').strip()
    if not video_id or video_id.startswith('ytsearch'):
        return None
    details = entry
    if safe:
        try:
            details = _yt_details(video_id) or entry
        except Exception as exc:
            print(f'[CAST] yt-dlp возраст: {type(exc).__name__}')
            return None
        try:
            age = int(details.get('age_limit') or 0)
        except (TypeError, ValueError):
            age = 0
        if age >= 18 or details.get('availability') == 'needs_auth':
            return None
    duration = details.get('duration')
    if duration is None:
        duration = entry.get('duration')
    if max_min > 0:
        try:
            if float(duration or 0) > max_min * 60:
                return None
        except (TypeError, ValueError):
            pass
    title = str(details.get('title') or entry.get('title') or video_id).strip()
    channel = str(details.get('channel') or entry.get('channel') or details.get('uploader') or entry.get('uploader') or '').strip()
    channel_id = str(details.get('channel_id') or entry.get('channel_id') or '').strip()
    ts = details.get('timestamp')
    if ts is None:
        ts = entry.get('timestamp')
    if ts is None and details.get('upload_date'):
        try:
            raw = str(details.get('upload_date'))
            if len(raw) >= 8 and raw[:8].isdigit():
                from datetime import datetime, timezone
                ts = int(datetime.strptime(raw[:8], '%Y%m%d').replace(tzinfo=timezone.utc).timestamp())
        except Exception:
            ts = None
    try:
        ts_i = int(ts) if ts is not None else None
    except (TypeError, ValueError):
        ts_i = None
    return {
        'id': video_id,
        'title': title or video_id,
        'channel': channel,
        'channel_id': channel_id,
        'duration': details.get('duration', entry.get('duration')),
        'live_status': details.get('live_status') or entry.get('live_status'),
        'timestamp': ts_i,
        'published_accuracy': 'exact' if ts_i is not None and details is not entry else (
            'approx' if ts_i is not None else 'unknown'),
    }


_yt_gate = threading.Lock()
_yt_busy = False


def yt_gated(fn, wait: float = 15.0):
    """Один yt-dlp за раз, как youtube_find."""
    global _yt_busy
    with _yt_gate:
        if _yt_busy:
            print('[CAST] yt-dlp: поиск уже идёт')
            raise RuntimeError(NOT_FOUND)
        _yt_busy = True
    box: dict = {}

    def _run() -> None:
        global _yt_busy
        try:
            box['r'] = fn()
        except Exception as exc:
            box['err'] = exc
        finally:
            with _yt_gate:
                _yt_busy = False

    th = threading.Thread(target=_run, name='yt-gated', daemon=True)
    th.start()
    left = _budget_left()
    if left is not None:
        wait = min(wait, max(0.2, left))
    th.join(wait)
    if th.is_alive():
        print('[YT] yt-dlp: таймаут')
        raise RuntimeError(NOT_FOUND)
    if box.get('err') is not None:
        print(f'[CAST] yt-dlp: {type(box["err"]).__name__}')
        raise RuntimeError(NOT_FOUND)
    return box.get('r')


def youtube_find(query: str) -> dict:
    """Найти ролик через yt-dlp. Исключение, если ничего не подошло."""
    if (storage.get_setting('yt_enabled', '1') or '1') == '0':
        raise RuntimeError(YT_OFF)
    query = ' '.join((query or '').split())[:200]
    if not query:
        raise RuntimeError(NOT_FOUND)
    try:
        limit = int(storage.get_setting('yt_search_max', '1') or 1)
    except ValueError:
        limit = 1
    limit = max(1, min(10, limit))
    try:
        max_min = int(float(storage.get_setting('yt_max_duration_min', '0') or 0))
    except ValueError:
        max_min = 0
    safe = (storage.get_setting('yt_safe_search', '1') or '1') != '0'

    def _run():
        return _yt_search_entries(query, limit)

    entries = yt_gated(_run, wait=15.0) or []
    found = None
    for entry in entries:
        if isinstance(entry, dict):
            found = _accept_youtube(entry, max_min, safe)
            if found:
                break
    if not found:
        raise RuntimeError(NOT_FOUND)
    if found and not found.get('channel_id'):
        try:
            details = yt_gated(lambda: _yt_details(found['id']), wait=10.0) or {}
            found['channel_id'] = str(details.get('channel_id') or '').strip()
            found['channel'] = found.get('channel') or str(details.get('channel') or details.get('uploader') or '').strip()
            if details.get('timestamp') is not None:
                found['timestamp'] = int(details['timestamp'])
                found['published_accuracy'] = 'exact'
        except Exception as exc:
            print(f'[CAST] yt канал: {type(exc).__name__}')
    return found


def _youtube_controller(cc):
    ctrl = getattr(cc, '_pi_youtube', None)
    if ctrl is not None:
        return ctrl
    from pychromecast.controllers.youtube import YouTubeController
    ctrl = YouTubeController()
    cc.register_handler(ctrl)
    cc._pi_youtube = ctrl
    return ctrl


def _play_youtube_on(cc, video_id: str) -> None:
    import pychromecast
    timeout = _settings()['timeout']
    try:
        ctrl = _youtube_controller(cc)
        ctrl.play_video(video_id)
        if hasattr(ctrl, 'block_until_active'):
            ctrl.block_until_active(timeout=timeout)
        _apply_volume(cc)
        return
    except Exception as exc:
        print(f'[CAST] YouTubeController: {type(exc).__name__}')
    quick = getattr(getattr(pychromecast, 'quick_play', None), 'quick_play', None)
    if quick is None:
        raise RuntimeError(NOT_RESPONDING)
    quick(cc, 'youtube', {'media_id': video_id})
    _apply_volume(cc)


def play_youtube_id(video_id: str, title: str = '', *, meta: dict | None = None, query: str = '') -> str:
    if not configured():
        return NOT_SELECTED
    video_id = str(video_id or '').strip()
    if not video_id:
        return NOT_FOUND
    try:
        _call(lambda cc: _play_youtube_on(cc, video_id))
    except Exception as exc:
        print(f'[CAST] youtube id: {type(exc).__name__}')
        return _phrase(exc)
    row = dict(meta or {})
    row.setdefault('id', video_id)
    row.setdefault('title', title or video_id)
    try:
        import youtube_ctx
        youtube_ctx.remember_play(row, query=query, source='pi3')
    except Exception as exc:
        print(f'[YT] контекст: {type(exc).__name__}')
    label = ' '.join(str(row.get('title') or 'ролик').split())[:120]
    return f'Включаю: {label}'


def play_youtube(query: str) -> str:
    if not configured():
        return NOT_SELECTED
    try:
        found = youtube_find(query)
        phrase = play_youtube_id(found['id'], found.get('title') or '', meta=found, query=query)
    except Exception as exc:
        print(f'[CAST] youtube: {type(exc).__name__}')
        return _phrase(exc)
    return phrase


def youtube_content_id() -> str | None:
    """ID ролика YouTube из уже открытого соединения; новое не открываем."""
    import re
    if not _lock.acquire(timeout=0.2):
        return None
    try:
        cc = _cc
    finally:
        _lock.release()
    if cc is None:
        return None
    try:
        st = cc.media_controller.status
        content_id = str(getattr(st, 'content_id', '') or '').strip()
        content_type = str(getattr(st, 'content_type', '') or '').lower()
        app_id = str(getattr(cc, 'app_id', '') or '')
        if not content_id or not re.fullmatch(r'[A-Za-z0-9_-]{11}', content_id):
            return None
        if 'youtube' in content_type or 'youtube' in app_id.lower() or content_type.startswith('x-youtube'):
            return content_id
        # часть прошивок не заполняет content_type — 11-символьный id всё равно принимаем
        return content_id
    except Exception:
        return None


def mime_for(url: str) -> str:
    path = urlparse(url or '').path.lower()
    if path.endswith('.m3u8'):
        return 'application/x-mpegURL'
    if path.endswith('.mkv'):
        return 'video/x-matroska'
    if path.endswith('.webm'):
        return 'video/webm'
    return 'video/mp4'


def _safe_host(url: str) -> str:
    parsed = urlparse(url or '')
    host = parsed.hostname or ''
    port = f':{parsed.port}' if parsed.port else ''
    return f'{parsed.scheme}://{host}{port}'


def play_url(url: str, mime: str, title: str) -> str:
    if not configured():
        return NOT_SELECTED
    title = ' '.join(str(title or 'видео').split())[:120]
    mime = mime or mime_for(url)

    def _play(cc) -> None:
        mc = cc.media_controller
        mc.play_media(url, mime, title=title, stream_type='BUFFERED')
        mc.block_until_active(timeout=_settings()['timeout'])
        _apply_volume(cc)

    try:
        _call(_play)
    except Exception as exc:
        print(f'[CAST] поток {_safe_host(url)}: {type(exc).__name__}')
        return _phrase(exc)
    try:
        import youtube_ctx
        youtube_ctx.mark_interrupted()
    except Exception:
        pass
    return f'Включаю: {title}'


def pause() -> str:
    try:
        _call(lambda cc: cc.media_controller.pause())
    except Exception as exc:
        return _phrase(exc)
    return 'Пауза на телевизоре.'


def resume() -> str:
    try:
        _call(lambda cc: cc.media_controller.play())
    except Exception as exc:
        return _phrase(exc)
    return 'Продолжаю на телевизоре.'


def stop() -> str:
    def _stop(cc) -> None:
        try:
            cc.media_controller.stop()
        finally:
            cc.quit_app()
    try:
        _call(_stop)
    except Exception as exc:
        return _phrase(exc)
    return 'Остановил на телевизоре.'


def seek(seconds: float, *, relative: bool = True) -> str:
    def _seek(cc) -> None:
        pos = float(seconds)
        if relative:
            pos += float(getattr(cc.media_controller.status, 'current_time', 0) or 0)
        cc.media_controller.seek(max(0.0, pos))
    try:
        _call(_seek)
    except Exception as exc:
        return _phrase(exc)
    return 'Перемотал.'


def volume(level: int | None = None, delta: int | None = None) -> str:
    def _vol(cc) -> int:
        cur = float(getattr(cc.status, 'volume_level', 0) or 0)
        if level is not None:
            new = max(0.0, min(1.0, int(level) / 100.0))
        else:
            new = max(0.0, min(1.0, cur + int(delta or 0) / 100.0))
        cc.set_volume(new)
        return int(round(new * 100))
    try:
        value = _call(_vol)
    except Exception as exc:
        return _phrase(exc)
    return f'Громкость на телевизоре {value}.'


def mute(on: bool = True) -> str:
    try:
        _call(lambda cc: cc.set_volume_muted(bool(on)))
    except Exception as exc:
        return _phrase(exc)
    return 'Звук на телевизоре выключен.' if on else 'Звук на телевизоре включен.'


def _minutes(n: int) -> str:
    n = abs(int(n))
    if 11 <= n % 100 <= 14:
        word = 'минут'
    elif n % 10 == 1:
        word = 'минуту'
    elif 2 <= n % 10 <= 4:
        word = 'минуты'
    else:
        word = 'минут'
    return f'{n} {word}'


def now_playing() -> str:
    def _read(cc) -> str:
        st = cc.media_controller.status
        state = getattr(st, 'player_state', '') or ''
        if state in ('IDLE', 'UNKNOWN', '', None):
            return 'На телевизоре сейчас ничего не играет.'
        title = ' '.join(str(getattr(st, 'title', '') or 'видео').split())[:120]
        cur = int(float(getattr(st, 'current_time', 0) or 0) // 60)
        dur = int(float(getattr(st, 'duration', 0) or 0) // 60)
        if dur > 0:
            return f'Сейчас играет: {title}, прошло {_minutes(cur)} из {dur}.'
        return f'Сейчас играет: {title}.'
    try:
        return _call(_read)
    except Exception as exc:
        return _phrase(exc)


def reset() -> None:
    with _lock:
        _drop()
