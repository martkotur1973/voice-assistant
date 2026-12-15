"""Клиент TorrServer (MatriX): список, добавление, удаление, ссылка потока.

Схема вызовов — публичный API /torrents, /stream, /echo, /ffp.
Пароль в журнал и в фразы пользователю не попадает.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import quote, urlparse

import netutil
import storage

VIDEO_EXT = {'.mp4', '.mkv', '.avi', '.m4v', '.webm', '.ts'}
_LOCAL = {'localhost', '127.0.0.1', '::1'}
_EP_SE = re.compile(r'(?i)(?<![A-Za-z0-9])S(\d{1,2})E(\d{1,3})(?![A-Za-z0-9])')
_EP_X = re.compile(r'(?i)(?<![A-Za-z0-9])(\d{1,2})x(\d{1,2})(?![A-Za-z0-9])')
_EP_WORD = re.compile(r'(?i)(?<![A-Za-z0-9])(?:ep|e)(\d{1,3})(?![A-Za-z0-9])')
_EP_RU = re.compile(r'(?i)(?:(\d{1,3})\s*сери[яи]|сери[яи]\s*(\d{1,3}))')

NO_ADDRESS = 'Адрес торрсервера не задан в настройках панели'
NEED_LAN = 'в настройках нужен сетевой адрес TorrServer'
DOWN = 'Торрсервер недоступен'
ADD_FAIL = 'Не получилось добавить'


def _secret(key: str, env: str) -> str:
    return netutil.secret(key, env)


def _safe_url(url: str) -> str:
    parsed = urlparse(url or '')
    port = f':{parsed.port}' if parsed.port else ''
    return f'{parsed.scheme}://{parsed.hostname or ""}{port}{parsed.path}'


def _host_private(host: str) -> bool:
    return netutil.host_is_private(host)


def _url_ok(value: str) -> str:
    raw = (value or '').strip()
    if not raw:
        return 'empty'
    try:
        netutil.prepare_private(raw)
    except ValueError as exc:
        code = str(exc)
        if code == 'public':
            host = (urlparse(raw).hostname or '').lower()
            return 'local' if host in _LOCAL else 'public'
        return code if code in ('bad', 'unresolved', 'empty') else 'bad'
    host = (urlparse(raw).hostname or '').lower()
    return 'local' if host in _LOCAL else 'ok'


def base_url() -> str:
    return (storage.get_setting('ts_url', '') or '').strip().rstrip('/')


def _auth():
    user = (storage.get_setting('ts_user', '') or '').strip()
    password = _secret('ts_pass', 'TS_PASS')
    if user or password:
        return (user, password)
    return None


def _http_timeout(read: float) -> tuple:
    try:
        import media_voice
        left = media_voice.seconds_left()
    except Exception:
        left = None
    if left is not None and left <= 0.3:
        raise RuntimeError('Команда заняла слишком много времени.')
    if left is None:
        return (3, read)
    return (min(3.0, left), min(float(read), max(0.3, left)))


def _request(method: str, path: str, payload: dict | None = None, timeout=(3, 10),
             max_bytes: int = 1_000_000):
    import requests
    url = base_url()
    if not url:
        raise RuntimeError(NO_ADDRESS)
    try:
        target, headers = netutil.prepare_private(url + path)
    except ValueError as exc:
        if str(exc) == 'empty':
            raise RuntimeError(NO_ADDRESS) from None
        print(f'[WEB] TorrServer: адрес {exc}')
        raise RuntimeError(DOWN) from None
    full = url + path
    try:
        timeout = _http_timeout(timeout[1] if isinstance(timeout, tuple) else float(timeout))
        response = requests.request(
            method, target, json=payload, auth=_auth(), timeout=timeout,
            headers=headers, allow_redirects=False, stream=True)
    except RuntimeError:
        raise
    except Exception as exc:
        print(f'[WEB] TorrServer {_safe_url(full)}: {type(exc).__name__}')
        raise RuntimeError(DOWN) from None
    if response.is_redirect or response.status_code in (301, 302, 303, 307, 308):
        print(f'[WEB] TorrServer {_safe_url(full)}: redirect')
        response.close()
        raise RuntimeError(DOWN)
    if response.status_code in (401, 403):
        print(f'[WEB] TorrServer {_safe_url(full)}: {response.status_code}')
        response.close()
        raise RuntimeError('неверный пароль')
    blob = b''
    truncated = False
    try:
        for chunk in response.iter_content(4096):
            if not chunk:
                continue
            blob += chunk
            if len(blob) >= max_bytes:
                truncated = True
                break
    finally:
        response.close()
    if truncated:
        print(f'[WEB] TorrServer {_safe_url(full)}: ответ больше {max_bytes} байт')
        raise RuntimeError('ответ слишком большой')
    if response.status_code >= 400:
        print(f'[WEB] TorrServer {_safe_url(full)}: {response.status_code} {blob[:120]!r}')
        raise RuntimeError(DOWN)
    text = blob.decode('utf-8', 'replace')
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        data = text
    return response.status_code, data, text


def echo() -> str:
    _code, data, text = _request('GET', '/echo', timeout=(3, 8))
    if isinstance(data, dict):
        for key in ('version', 'Version', 'ver'):
            if data.get(key):
                ver = str(data[key])[:40]
                return '?' if '<' in ver else ver
    ver = (text or '').strip().splitlines()[0][:40] if text else '?'
    return '?' if '<' in ver else (ver or '?')


def check() -> dict:
    if not base_url():
        return {'ok': False, 'message': NO_ADDRESS}
    kind = _url_ok(base_url())
    if kind == 'public':
        return {'ok': False, 'message': 'адрес должен быть в локальной сети'}
    if kind in ('bad', 'unresolved', 'empty'):
        return {'ok': False, 'message': 'ошибка: нет связи'}
    try:
        version = echo()
        _request('POST', '/torrents', {'action': 'list'}, max_bytes=4_000_000)
    except RuntimeError as exc:
        text = str(exc)
        if text == 'неверный пароль':
            return {'ok': False, 'message': 'ошибка: неверный пароль'}
        if text == NO_ADDRESS:
            return {'ok': False, 'message': NO_ADDRESS}
        return {'ok': False, 'message': 'ошибка: нет связи'}
    return {'ok': True, 'message': f'ОК, версия {version}'}


def _torrents(data) -> list[dict]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ('torrents', 'items', 'list'):
            if isinstance(data.get(key), list):
                return [x for x in data[key] if isinstance(x, dict)]
        if data.get('hash') or data.get('title'):
            return [data]
    return []


def list_torrents() -> list[dict]:
    _code, data, _text = _request('POST', '/torrents', {'action': 'list'}, max_bytes=4_000_000)
    out = []
    for row in _torrents(data):
        out.append({
            'hash': str(row.get('hash') or ''),
            'title': ' '.join(str(row.get('title') or '').split())[:300],
            'stat': row.get('stat') if isinstance(row.get('stat'), dict) else {},
        })
    return [row for row in out if row['hash']]


def add(link: str, title: str, poster: str = '') -> dict:
    save = (storage.get_setting('ts_save_to_db', '1') or '1') != '0'
    body = {
        'action': 'add',
        'link': link,
        'title': title[:300],
        'poster': poster[:500],
        'save_to_db': save,
    }
    try:
        _code, data, _text = _request('POST', '/torrents', body, timeout=(3, 20))
    except RuntimeError as exc:
        if str(exc) in (DOWN, 'неверный пароль', NO_ADDRESS):
            raise RuntimeError(ADD_FAIL if str(exc) == DOWN else str(exc)) from None
        raise
    rows = _torrents(data)
    if rows:
        return rows[0]
    if isinstance(data, dict):
        return data
    return {'title': title}


def remove(file_hash: str) -> None:
    _request('POST', '/torrents', {'action': 'rem', 'hash': file_hash})


def get_torrent(file_hash: str, wait: bool = True) -> dict:
    try:
        import media_voice
        left = media_voice.seconds_left()
    except Exception:
        left = None
    budget = 12.0 if left is None else max(0.0, min(12.0, left))
    deadline = time.time() + (budget if wait else 0)
    while True:
        _code, data, _text = _request('POST', '/torrents', {'action': 'get', 'hash': file_hash})
        rows = _torrents(data)
        row = rows[0] if rows else (data if isinstance(data, dict) else {})
        stats = row.get('file_stats') if isinstance(row, dict) else None
        if isinstance(stats, list) and stats:
            return row
        if time.time() >= deadline:
            return row if isinstance(row, dict) else {}
        time.sleep(1)


def file_rows(row: dict) -> list[dict]:
    stats = row.get('file_stats') if isinstance(row, dict) else None
    if not isinstance(stats, list):
        return []
    out = []
    for item in stats:
        if not isinstance(item, dict):
            continue
        path = str(item.get('path') or item.get('name') or '')
        try:
            length = int(item.get('length') or item.get('size') or 0)
        except (TypeError, ValueError):
            length = 0
        out.append({'id': item.get('id', item.get('index')), 'path': path, 'length': length})
    return out


def parse_episode(path: str) -> tuple[int | None, int | None]:
    """Сезон и серия из пути. (None, None), если номера нет."""
    match = _EP_SE.search(path or '')
    if match:
        return int(match.group(1)), int(match.group(2))
    match = _EP_X.search(path or '')
    if match:
        return int(match.group(1)), int(match.group(2))
    match = _EP_RU.search(path or '')
    if match:
        return None, int(match.group(1) or match.group(2))
    match = _EP_WORD.search(path or '')
    if match:
        return None, int(match.group(1))
    return None, None


def _video_files(file_stats: list[dict]) -> list[dict]:
    out = []
    for item in file_stats:
        path = str(item.get('path') or '')
        low = path.lower()
        if 'sample' in low or 'trailer' in low:
            continue
        if Path(path).suffix.lower() not in VIDEO_EXT:
            continue
        out.append(item)
    return out


def pick_file(file_stats: list[dict], season: int | None = None, episode: int | None = None) -> dict | None:
    """Видеофайл для фильма (самый большой) или серии."""
    files = _video_files(file_stats or [])
    if not files:
        return None
    if season is None and episode is None:
        return max(files, key=lambda item: int(item.get('length') or 0))
    matched = []
    for item in files:
        got_s, got_e = parse_episode(str(item.get('path') or ''))
        if season is not None and got_s is not None and got_s != int(season):
            continue
        if episode is not None and got_e is not None and got_e == int(episode):
            if season is None or got_s in (None, int(season)):
                matched.append(item)
    if matched:
        return max(matched, key=lambda item: int(item.get('length') or 0))
    if episode is not None:
        pool = []
        for item in files:
            got_s, _got_e = parse_episode(str(item.get('path') or ''))
            if got_s is not None and (season is None or got_s != int(season)):
                continue
            pool.append(item)
        ordered = sorted(pool, key=lambda item: str(item.get('path') or '').lower())
        index = int(episode) - 1
        if pool and 0 <= index < len(ordered):
            return ordered[index]
    if season is not None:
        same = []
        for item in files:
            got_s, _got_e = parse_episode(str(item.get('path') or ''))
            if got_s == int(season):
                same.append(item)
        if same and episode is None:
            return sorted(same, key=lambda item: str(item.get('path') or '').lower())[0]
    return None


def stream_host() -> str:
    raw = (storage.get_setting('ts_stream_host', '') or '').strip().rstrip('/')
    return raw or base_url()


def build_stream_url(file_hash: str, file_id, name: str, base: str | None = None,
                     user: str | None = None, password: str | None = None) -> str:
    """Ссылка, которую откроет Chromecast. localhost для потока не годится."""
    root = (base if base is not None else stream_host()).strip().rstrip('/')
    parsed = urlparse(root)
    host = (parsed.hostname or '').lower()
    if host in _LOCAL or not host:
        raise RuntimeError(NEED_LAN)
    if user is None:
        user = (storage.get_setting('ts_user', '') or '').strip()
    if password is None:
        password = _secret('ts_pass', 'TS_PASS')
    if user and password:
        netloc = f'{quote(user, safe="")}:{quote(password, safe="")}@{parsed.hostname}'
        if parsed.port:
            netloc += f':{parsed.port}'
        root = f'{parsed.scheme}://{netloc}'
    filename = quote(Path(str(name or 'video.mp4')).name)
    return f'{root}/stream/{filename}?link={quote(str(file_hash))}&index={quote(str(file_id))}&play'


def probe_codecs(file_hash: str, file_id) -> dict | None:
    try:
        _code, data, _text = _request('GET', f'/ffp/{file_hash}/{file_id}', timeout=(3, 8))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def codec_warning(path: str, probe: dict | None) -> str | None:
    blob = (path or '').lower()
    if probe:
        try:
            blob += ' ' + json.dumps(probe, ensure_ascii=False).lower()
        except (TypeError, ValueError):
            pass
    if any(tok in blob for tok in ('hevc', 'h265', 'h.265', 'x265', ' dts', 'dts-', 'dts_')):
        return 'Файл может не воспроизвестись на Chromecast, всё равно включить?'
    return None


def _download_private(link: str) -> str | bytes:
    """Magnet, публичная ссылка для TorrServer или байты .torrent."""
    import requests
    try:
        target, headers = netutil.prepare_private(link)
    except ValueError as exc:
        if str(exc) == 'public':
            return link[:1000]
        raise RuntimeError(ADD_FAIL) from None
    try:
        response = requests.get(
            target, headers=headers, timeout=_http_timeout(15),
            allow_redirects=False, stream=True)
    except RuntimeError:
        raise
    except Exception as exc:
        print(f'[WEB] torrent: {type(exc).__name__}')
        raise RuntimeError(ADD_FAIL) from None
    if response.is_redirect or response.status_code in (301, 302, 303, 307, 308):
        loc = response.headers.get('Location') or ''
        response.close()
        if loc.startswith('magnet:'):
            return loc.split()[0][:2000]
        print('[WEB] torrent: redirect')
        raise RuntimeError(ADD_FAIL)
    blob = b''
    try:
        for chunk in response.iter_content(8192):
            blob += chunk
            if len(blob) > 2 * 1024 * 1024:
                print('[WEB] torrent: больше 2 МБ')
                raise RuntimeError(ADD_FAIL)
    finally:
        response.close()
    if response.status_code != 200 or not blob:
        raise RuntimeError(ADD_FAIL)
    if blob.startswith(b'magnet:'):
        return blob.decode('latin1', 'replace').split()[0][:2000]
    if blob.startswith(b'd') and b'announce' in blob[:400]:
        return blob
    print('[WEB] torrent: не magnet и не torrent')
    raise RuntimeError(ADD_FAIL)


def upload(blob: bytes, title: str, poster: str = '') -> dict:
    """Файл .torrent в TorrServer. В поле link base64 не кладётся: MatriX читает его как хеш."""
    import requests
    url = base_url()
    if not url:
        raise RuntimeError(NO_ADDRESS)
    try:
        target, headers = netutil.prepare_private(url + '/torrent/upload')
    except ValueError as exc:
        if str(exc) == 'empty':
            raise RuntimeError(NO_ADDRESS) from None
        raise RuntimeError(ADD_FAIL) from None
    save = (storage.get_setting('ts_save_to_db', '1') or '1') != '0'
    try:
        response = requests.post(
            target, headers=headers, auth=_auth(), timeout=_http_timeout(20),
            allow_redirects=False,
            data={'title': title[:300], 'poster': poster[:500], 'save': 'true' if save else ''},
            files={'file': ('release.torrent', blob, 'application/x-bittorrent')})
    except RuntimeError:
        raise
    except Exception as exc:
        print(f'[WEB] TorrServer upload: {type(exc).__name__}')
        raise RuntimeError(ADD_FAIL) from None
    try:
        if response.is_redirect or response.status_code in (301, 302, 303, 307, 308):
            raise RuntimeError(ADD_FAIL)
        if response.status_code in (401, 403):
            raise RuntimeError('неверный пароль')
        if response.status_code >= 400:
            print(f'[WEB] TorrServer upload: {response.status_code}')
            raise RuntimeError(ADD_FAIL)
        try:
            data = response.json()
        except Exception:
            data = {}
    finally:
        response.close()
    rows = _torrents(data)
    if rows:
        return rows[0]
    if isinstance(data, dict):
        return data
    return {'title': title}


def add_item(item: dict, title: str, poster: str = '') -> dict:
    magnet = str(item.get('magnet') or '')
    if magnet.startswith('magnet:'):
        return add(magnet, title, poster)
    link = str(item.get('link') or '')
    if link.startswith('magnet:'):
        return add(link, title, poster)
    if not link.startswith('http://') and not link.startswith('https://'):
        raise RuntimeError(ADD_FAIL)
    payload = _download_private(link)
    if isinstance(payload, bytes):
        return upload(payload, title, poster)
    return add(str(payload), title, poster)


def resolve_link(item: dict) -> str:
    """Magnet или http-ссылка. Файл .torrent сюда не возвращается — его забирает add_item."""
    magnet = str(item.get('magnet') or '')
    if magnet.startswith('magnet:'):
        return magnet
    link = str(item.get('link') or '')
    if link.startswith('magnet:'):
        return link
    if not link.startswith('http://') and not link.startswith('https://'):
        raise RuntimeError(ADD_FAIL)
    payload = _download_private(link)
    if isinstance(payload, bytes):
        raise RuntimeError(ADD_FAIL)
    return str(payload)


_last_lock = __import__('threading').Lock()
_last_play: dict = {}


def remember_play(info: dict) -> None:
    with _last_lock:
        _last_play.clear()
        _last_play.update(info)


def last_play() -> dict:
    with _last_lock:
        return dict(_last_play)
