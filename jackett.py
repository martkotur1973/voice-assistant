"""Клиент Jackett: поиск, жёсткие фильтры и рейтинг под Chromecast 2.

Фильтрация и рейтинг — чистые функции: сеть только в search/check.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import netutil
import storage

_VIDEO = {'x264', 'h264', 'avc'}
_AUDIO = {'aac': 15, 'mp3': 5}
_SOURCE = {'web-dl': 5, 'webdl': 5, 'webrip': 0, 'bdrip': 5}


def _secret(key: str, env: str) -> str:
    return netutil.secret(key, env)


def _safe_url(url: str) -> str:
    parsed = urlparse(url or '')
    port = f':{parsed.port}' if parsed.port else ''
    return f'{parsed.scheme}://{parsed.hostname or ""}{port}{parsed.path}'


def host_is_private(host: str) -> bool:
    return netutil.host_is_private(host)


def url_class(value: str) -> str:
    """ok | bad | public | unresolved — для кнопок проверки, без запроса наружу."""
    raw = (value or '').strip()
    if not raw or len(raw) > 300 or any(ch.isspace() for ch in raw):
        return 'bad'
    try:
        netutil.prepare_private(raw)
    except ValueError as exc:
        code = str(exc)
        return 'public' if code == 'public' else ('unresolved' if code == 'unresolved' else 'bad')
    return 'ok'


def _csv(value: str) -> list[str]:
    out = []
    for part in (value or '').lower().replace('ё', 'е').split(','):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return out


def config_from_settings() -> dict:
    def _num(key: str, default: str) -> float:
        try:
            return float(storage.get_setting(key, default) or default)
        except ValueError:
            return float(default)
    height = str(storage.get_setting('q_max_height', '1080') or '1080')
    if height not in ('720', '1080'):
        height = '1080'
    try:
        results = int(float(storage.get_setting('jk_results_max', '5') or 5))
    except ValueError:
        results = 5
    return {
        'exclude': _csv(storage.get_setting(
            'q_exclude', 'hevc,h265,x265,hdr,hdr10,dv,dolby vision,dts,10bit,av1,remux')),
        'prefer': _csv(storage.get_setting(
            'q_prefer', 'x264,h264,avc,aac,mp3,web-dl,bdrip')),
        'min_seeders': int(_num('q_min_seeders', '5')),
        'max_gb': _num('q_max_size_gb', '15'),
        'max_ep_gb': _num('q_max_size_ep_gb', '60'),
        'max_height': int(height),
        'allow_mkv': (storage.get_setting('q_allow_mkv', '1') or '1') != '0',
        'lang': _csv(storage.get_setting('q_lang_prefer', 'rus,дубляж,dub')),
        'limit': max(1, min(10, results)),
    }


def _norm_title(title: str) -> str:
    text = (title or '').lower().replace('ё', 'е')
    text = text.replace('h.265', 'h265').replace('h.264', 'h264')
    text = re.sub(r'[._+]+', ' ', text)
    text = text.replace('-', ' ')
    return re.sub(r'\s+', ' ', text)


def _has_token(text: str, token: str) -> bool:
    token = _norm_title(token)
    if not token:
        return False
    return re.search(r'(?<!\w)' + re.escape(token) + r'(?!\w)', text) is not None


def _height(title: str) -> int:
    text = _norm_title(title)
    if _has_token(text, '2160p') or _has_token(text, '2160') or _has_token(text, '4k') or _has_token(text, 'uhd'):
        return 2160
    match = re.search(r'(?<!\d)(1440|1080|720|480|360)p?(?!\d)', text)
    return int(match.group(1)) if match else 0


def _years(title: str) -> list[int]:
    return [int(x) for x in re.findall(r'(?<!\d)((?:19|20)\d{2})(?!\d)', title or '')]


def _season(title: str) -> int | None:
    match = re.search(r'(?i)(?<![a-z0-9])s(\d{1,2})(?:e\d{1,3})?(?![a-z0-9])', title or '')
    if match:
        return int(match.group(1))
    match = re.search(r'(?i)(?:сезон|season)\s*(\d{1,2})', title or '')
    if match:
        return int(match.group(1))
    match = re.search(r'(?i)(?<![a-z0-9])(\d{1,2})x(\d{1,2})(?![a-z0-9])', title or '')
    if match:
        return int(match.group(1))
    return None


def _container(title: str) -> str:
    text = _norm_title(title)
    for name in ('mkv', 'avi', 'webm', 'mp4', 'm4v'):
        if _has_token(text, name):
            return 'mkv' if name == 'mkv' else name
    return ''


def _gb(size: int) -> float:
    return float(size or 0) / (1024 ** 3)


def accept(item: dict, ctx: dict, cfg: dict, *, relax: bool = False) -> bool:
    """Жёсткие фильтры. False — раздача отбрасывается."""
    title = str(item.get('title') or '')
    if not title.strip():
        return False
    norm = _norm_title(title)
    try:
        seeders = int(item.get('seeders') or 0)
    except (TypeError, ValueError):
        seeders = 0
    if seeders < int(cfg.get('min_seeders') or 0):
        return False
    pack = bool(ctx.get('pack'))
    limit_gb = float(cfg.get('max_ep_gb') if pack else cfg.get('max_gb') or 15)
    size = int(item.get('size') or 0)
    if size and _gb(size) > limit_gb:
        return False
    exclude = list(cfg.get('exclude') or [])
    if relax:
        exclude = [tok for tok in exclude if tok not in ('dts', 'dts hd', 'dtshd')]
    for tok in exclude:
        if _has_token(norm, tok):
            return False
    height = _height(title)
    max_h = int(cfg.get('max_height') or 1080)
    if height and height > max_h:
        return False
    year = ctx.get('year')
    if year:
        years = _years(title)
        if years and not any(abs(y - int(year)) <= 1 for y in years):
            return False
    season = ctx.get('season')
    if season:
        found = _season(title)
        if found is not None and found != int(season):
            return False
    container = _container(title)
    allow_mkv = bool(cfg.get('allow_mkv', True)) or relax
    if container == 'mkv' and not allow_mkv:
        return False
    return True


def score_release(item: dict, ctx: dict, cfg: dict) -> float:
    title = str(item.get('title') or '')
    norm = _norm_title(title)
    prefer = set(cfg.get('prefer') or [])
    score = 0.0
    if prefer & _VIDEO and any(_has_token(norm, tok) for tok in _VIDEO if tok in prefer):
        score += 30
    for tok, weight in _AUDIO.items():
        if tok in prefer and _has_token(norm, tok):
            score += weight
            break
    for tok, weight in _SOURCE.items():
        if tok in prefer and weight and _has_token(norm, tok):
            score += weight
            break
    height = _height(title)
    quality = str(ctx.get('quality') or '')
    if quality and quality.isdigit() and height == int(quality):
        score += 20
    if height and height == int(cfg.get('max_height') or 0):
        score += 10
    container = _container(title)
    if container == 'mp4':
        score += 15
    elif container == 'avi':
        score -= 10
    if any(_has_token(norm, tok) for tok in (cfg.get('lang') or [])):
        score += 15
    try:
        seeders = int(item.get('seeders') or 0)
    except (TypeError, ValueError):
        seeders = 0
    score += min(seeders, 200) / 10.0
    pack = bool(ctx.get('pack'))
    limit_gb = float(cfg.get('max_ep_gb') if pack else cfg.get('max_gb') or 15)
    size_gb = _gb(int(item.get('size') or 0))
    if limit_gb and size_gb > 0.7 * limit_gb:
        score -= 15
    if _has_token(norm, '60fps') or _has_token(norm, '1080p60') or '1080p60' in norm:
        score -= 20
    if _has_token(norm, 'ac3') or _has_token(norm, 'eac3') or _has_token(norm, 'dd5'):
        score -= 10
    episode = ctx.get('episode')
    if episode and re.search(rf'(?i)e0?{int(episode)}\b', title):
        score += 10
    return score


def rank(items: list[dict], ctx: dict, cfg: dict, *, relax: bool = False) -> list[dict]:
    scored = []
    for item in items:
        if not accept(item, ctx, cfg, relax=relax):
            continue
        row = dict(item)
        row['score'] = score_release(item, ctx, cfg)
        row['height'] = _height(str(item.get('title') or ''))
        scored.append(row)
    scored.sort(key=lambda row: (row['score'], int(row.get('seeders') or 0)), reverse=True)
    limit = int(cfg.get('limit') or 5)
    return scored[:limit]


def _indexer(raw: str) -> str:
    name = (raw or 'all').strip() or 'all'
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', name):
        return 'all'
    return name


def _base() -> str:
    return (storage.get_setting('jk_url', '') or '').strip().rstrip('/')


def search(query: str) -> list[dict]:
    """Поиск раздач. Пустой адрес или ошибка сети — исключение с короткой фразой."""
    base = _base()
    if not base:
        raise RuntimeError('Адрес Jackett не задан в настройках панели')
    if url_class(base) != 'ok':
        print('[WEB] Jackett: адрес не из локальной сети')
        raise RuntimeError('Поиск не удался')
    key = _secret('jk_api_key', 'JK_API_KEY')
    if not key:
        raise RuntimeError('Ключ Jackett не задан в настройках панели')
    import requests
    indexer = _indexer(storage.get_setting('jk_indexer', 'all'))
    url = f'{base}/api/v2.0/indexers/{indexer}/results'
    try:
        target, headers = netutil.prepare_private(url)
    except ValueError:
        print('[WEB] Jackett: адрес не из локальной сети')
        raise RuntimeError('Поиск не удался') from None
    try:
        response = requests.get(
            target, params={'apikey': key, 'Query': query[:300]}, headers=headers,
            timeout=(3, 25), allow_redirects=False, stream=True)
    except Exception as exc:
        print(f'[WEB] Jackett {_safe_url(url)}: {type(exc).__name__}')
        raise RuntimeError('Поиск не удался') from None
    try:
        if response.status_code in (401, 403):
            print(f'[WEB] Jackett {_safe_url(url)}: {response.status_code}')
            raise RuntimeError('Поиск не удался')
        if response.is_redirect or response.status_code != 200:
            print(f'[WEB] Jackett {_safe_url(url)}: {response.status_code}')
            raise RuntimeError('Поиск не удался')
        blob = b''
        for chunk in response.iter_content(8192):
            if not chunk:
                continue
            blob += chunk
            if len(blob) > 2_000_000:
                print('[WEB] Jackett: ответ слишком большой')
                raise RuntimeError('Поиск не удался')
        try:
            payload = json.loads(blob.decode('utf-8', 'replace') or '{}')
        except Exception:
            print(f'[WEB] Jackett {_safe_url(url)}: не JSON')
            raise RuntimeError('Поиск не удался')
    finally:
        response.close()
    rows = payload.get('Results') if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows[:200]:
        if not isinstance(row, dict):
            continue
        title = ' '.join(str(row.get('Title') or '').split())[:300]
        magnet = str(row.get('MagnetUri') or '')
        link = str(row.get('Link') or '')
        if link.startswith('magnet:') and not magnet.startswith('magnet:'):
            magnet = link
        try:
            seeders = int(row.get('Seeders') or 0)
        except (TypeError, ValueError):
            seeders = 0
        try:
            size = int(row.get('Size') or 0)
        except (TypeError, ValueError):
            size = 0
        out.append({
            'title': title,
            'seeders': seeders,
            'size': size,
            'magnet': magnet if magnet.startswith('magnet:') else '',
            'link': '' if link.startswith('magnet:') else link[:1000],
            'tracker': str(row.get('Tracker') or '')[:80],
        })
    return out


def check() -> dict:
    base = _base()
    if not base:
        return {'ok': False, 'message': 'Адрес Jackett не задан в настройках панели'}
    kind = url_class(base)
    if kind == 'public':
        return {'ok': False, 'message': 'адрес должен быть в локальной сети'}
    if kind != 'ok':
        return {'ok': False, 'message': 'нет связи'}
    key = _secret('jk_api_key', 'JK_API_KEY')
    if not key:
        return {'ok': False, 'message': 'ошибка ключа'}
    import requests
    url = f'{base}/api/v2.0/indexers/all/results'
    try:
        target, headers = netutil.prepare_private(url)
        response = requests.get(
            target, params={'apikey': key, 'Query': 'test'}, headers=headers,
            timeout=(3, 10), allow_redirects=False, stream=True)
        try:
            if response.is_redirect or response.status_code in (301, 302, 303, 307, 308):
                print(f'[WEB] Jackett {_safe_url(url)}: redirect')
                return {'ok': False, 'message': 'нет связи'}
            if response.status_code in (401, 403):
                return {'ok': False, 'message': 'ошибка ключа'}
            if response.status_code != 200:
                print(f'[WEB] Jackett {_safe_url(url)}: {response.status_code}')
                return {'ok': False, 'message': 'нет связи'}
            blob = b''
            for chunk in response.iter_content(4096):
                blob += chunk
                if len(blob) > 65536:
                    break
        finally:
            response.close()
    except Exception as exc:
        print(f'[WEB] Jackett {_safe_url(url)}: {type(exc).__name__}')
        return {'ok': False, 'message': 'нет связи'}
    count = _indexer_count(base, key)
    if count is None:
        return {'ok': True, 'message': 'ОК'}
    return {'ok': True, 'message': f'ОК, {count} индексаторов'}


def _indexer_count(base: str, key: str) -> int | None:
    import requests
    url = f'{base}/api/v2.0/indexers'
    try:
        target, headers = netutil.prepare_private(url)
        response = requests.get(
            target, params={'apikey': key}, headers=headers,
            timeout=(3, 8), allow_redirects=False)
        try:
            if response.status_code != 200:
                return None
            data = json.loads((response.content or b'')[:65536].decode('utf-8', 'replace') or '[]')
        finally:
            response.close()
    except Exception:
        return None
    if isinstance(data, list):
        return len(data)
    return None
