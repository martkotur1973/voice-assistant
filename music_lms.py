"""Strict LMS routing for the three approved rooms.

Комната по умолчанию (lms_default_room) используется только если в команде
зону не назвали. Иначе по-прежнему нужны hall / kitchen / office.
"""
from __future__ import annotations
import os, re, threading, time
from pathlib import Path
import requests

import paths

LMS = os.getenv('LMS_URL', '').rstrip('/')
SESSION_FILE = paths.tidal_session_file()
TIMEOUT = 10

# Примерные Player ID (заглушки для публикации). На устройстве задайте реальные
# MAC через WebUI (lms_player_*) или правкой ROOMS. Не подставлять чужие плееры.
ROOMS = {
    'hall': {'name': 'Hall', 'playerid': 'aa:bb:cc:00:00:01',
             'aliases': ('зал', 'зале', 'в зал', 'в зале', 'hall')},
    'kitchen': {'name': 'Kitchen', 'playerid': 'aa:bb:cc:00:00:02',
                'aliases': ('кухня', 'кухне', 'на кухню', 'на кухне', 'kitchen')},
    'office': {'name': 'Office', 'playerid': 'aa:bb:cc:00:00:03',
               'aliases': ('кабинет', 'кабинете', 'в кабинет', 'в кабинете', 'office')},
}

_session = None
_session_lock = threading.RLock()
_session_state = {
    'loaded_at': 0.0,      # когда сессия успешно загружена
    'checked_at': 0.0,     # последняя проверка check_login()
    'failed_at': 0.0,      # последняя неудачная попытка загрузки
    'file_mtime': None,    # mtime файла, из которого загружена сессия
    'saved_token': None,   # access_token, записанный в файл
    'error': '',
}
# Повторная попытка после неудачи (сек). Раньше неудача кэшировалась навсегда
# до перезапуска службы — после tidal-login.py ассистент сессию не видел.
TIDAL_RETRY_SEC = max(10, int(os.getenv('TIDAL_RETRY_SEC', '60')))
# Как часто проверять живость уже загруженной сессии (сек).
TIDAL_RECHECK_SEC = max(60, int(os.getenv('TIDAL_RECHECK_SEC', '900')))


def _file_mtime():
    try:
        return SESSION_FILE.stat().st_mtime
    except OSError:
        return None


def _persist_tidal_session(session) -> None:
    """Сохранить обновлённый (refresh) access_token обратно в файл.

    tidalapi обновляет токен только в памяти; без этого после рестарта
    службы каждый раз используется протухший access_token.
    """
    token = getattr(session, 'access_token', None)
    if not token or token == _session_state.get('saved_token'):
        return
    import json, tempfile
    data = {
        'token_type': {'data': getattr(session, 'token_type', None) or 'Bearer'},
        'session_id': {'data': getattr(session, 'session_id', None)},
        'access_token': {'data': token},
        'refresh_token': {'data': getattr(session, 'refresh_token', None)},
        'is_pkce': {'data': bool(getattr(session, 'is_pkce', False))},
    }
    if not data['refresh_token']['data']:
        return
    try:
        SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.tidal-session-', dir=str(SESSION_FILE.parent))
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(data, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, SESSION_FILE)
        _session_state['saved_token'] = token
        _session_state['file_mtime'] = _file_mtime()
    except Exception as exc:
        print(f'[LMS] TIDAL: не удалось сохранить обновлённый токен: {type(exc).__name__}: {exc}')


def _load_tidal_session_from_file():
    """Одна попытка загрузить сессию из файла. Возвращает (session|None, error)."""
    if not SESSION_FILE.is_file():
        return None, f'нет файла {SESSION_FILE}'
    try:
        import json
        import tidalapi
    except ImportError:
        return None, 'пакет tidalapi не установлен'

    try:
        raw = json.loads(SESSION_FILE.read_text(encoding='utf-8'))
    except Exception as exc:
        return None, f'файл сессии повреждён: {exc}'
    if not isinstance(raw, dict):
        return None, 'файл сессии повреждён'

    def _d(key, default=None):
        v = raw.get(key, default)
        if isinstance(v, dict) and 'data' in v:
            return v.get('data')
        return v

    token_type = _d('token_type') or 'Bearer'
    access = _d('access_token')
    refresh = _d('refresh_token')
    is_pkce = bool(_d('is_pkce') or False)
    if not access and not refresh:
        return None, 'в файле нет access_token/refresh_token'

    session = tidalapi.Session()
    ok = False
    first_error = ''
    try:
        # Правильная сигнатура tidalapi 0.8.x:
        # load_oauth_session(token_type, access_token, refresh_token, expiry_time, is_pkce)
        ok = bool(session.load_oauth_session(token_type, access or '', refresh, None, is_pkce))
    except Exception as exc:
        first_error = f'{type(exc).__name__}: {exc}'
    if not ok and refresh:
        # tidalapi обновляет токен сам только если TIDAL ответил текстом
        # «The token has expired.»; при любом другом 401 — обновляем явно.
        try:
            session.is_pkce = is_pkce
            if session.token_refresh(refresh):
                ok = bool(session.load_oauth_session(
                    session.token_type or token_type, session.access_token, refresh, None, is_pkce))
        except Exception as exc:
            # AuthenticationError: refresh_token отозван/просрочен -> нужен новый вход
            return None, f'refresh не удался: {type(exc).__name__}: {exc}'
    if not ok:
        return None, first_error or 'TIDAL отклонил токены (нужен повторный вход)'
    try:
        if not session.check_login():
            return None, 'check_login() = False (нужен повторный вход)'
    except Exception as exc:
        return None, f'check_login: {type(exc).__name__}: {exc}'
    _session_state['saved_token'] = access
    return session, ''


def reset_tidal_session() -> None:
    """Сбросить кэш, следующая операция перечитает tidal-session.json."""
    global _session
    with _session_lock:
        _session = None
        _session_state.update(loaded_at=0.0, checked_at=0.0, failed_at=0.0,
                              file_mtime=None, error='')


def _get_tidal_session():
    """TIDAL-сессия из файла (без интерактивного OAuth — это tools/tidal-login.py).

    - неудача не кэшируется навсегда: повтор через TIDAL_RETRY_SEC;
    - если файл сессии изменился (повторный вход), он перечитывается;
    - живость загруженной сессии периодически проверяется;
    - обновлённый токен записывается обратно в файл.
    """
    global _session
    with _session_lock:
        now = time.time()
        mtime = _file_mtime()
        if _session is not None:
            if mtime is not None and mtime != _session_state['file_mtime']:
                print('[LMS] TIDAL: файл сессии изменился — перечитываю')
                _session = None
            elif now - _session_state['checked_at'] > TIDAL_RECHECK_SEC:
                alive = False
                try:
                    alive = bool(_session.check_login())
                except Exception as exc:
                    print(f'[LMS] TIDAL check_login: {type(exc).__name__}: {exc}')
                _session_state['checked_at'] = now
                if not alive and getattr(_session, 'refresh_token', None):
                    try:
                        alive = bool(_session.token_refresh(_session.refresh_token)) and bool(_session.check_login())
                    except Exception as exc:
                        print(f'[LMS] TIDAL token_refresh: {type(exc).__name__}: {exc}')
                if alive:
                    _persist_tidal_session(_session)
                    return _session
                print('[LMS] TIDAL: сессия больше не действительна — перечитываю файл')
                _session = None
            else:
                return _session

        # не долбим TIDAL при каждой команде, если файл не менялся
        if (_session_state['failed_at'] and now - _session_state['failed_at'] < TIDAL_RETRY_SEC
                and mtime == _session_state['file_mtime']):
            return None

        session, error = _load_tidal_session_from_file()
        _session_state['file_mtime'] = mtime
        if session is None:
            _session_state['failed_at'] = now
            _session_state['error'] = error
            print(f'[LMS] TIDAL: сессия недоступна ({error}) — запустите tools/tidal-login.py')
            return None
        _session = session
        _session_state.update(loaded_at=now, checked_at=now, failed_at=0.0, error='')
        _persist_tidal_session(session)
        print('[LMS] TIDAL-сессия загружена')
        return _session


def tidal_status(reload: bool = False) -> dict:
    """Диагностика для веб-страницы: /api/tidal/status[?reload=1]."""
    if reload:
        reset_tidal_session()
    session = _get_tidal_session()
    user = getattr(session, 'user', None) if session is not None else None
    return {
        'ok': session is not None,
        'session_file': str(SESSION_FILE),
        'file_exists': SESSION_FILE.is_file(),
        'is_pkce': bool(getattr(session, 'is_pkce', False)) if session is not None else None,
        'user_id': getattr(user, 'id', None),
        'country': getattr(session, 'country_code', None) if session is not None else None,
        'error': _session_state.get('error') or '',
        'hint': '' if session is not None else
                'Выполните на Pi от пользователя assistant: '
                f'{paths.code_dir()}/venv/bin/python {paths.code_dir()}/tools/tidal-login.py',
    }

def _norm(value: str) -> str:
    if not isinstance(value, str):
        return ''
    return re.sub(r'\s+', ' ', value.strip().lower())


def _setting(key: str, default: str = '') -> str:
    try:
        import storage
        value = storage.get_setting(key, default)
        return str(value).strip() if value is not None else default
    except Exception:
        return default


_MAC_RE = re.compile(r'^[0-9a-f]{2}(:[0-9a-f]{2}){5}$', re.I)


def _room_alias(key: str) -> str:
    """Псевдоним колонки из настроек веб-страницы («зал», «кухня», «кабинет»)."""
    alias = _setting(f'lms_alias_{key}', '')
    return alias or ROOMS[key]['aliases'][0]


def _room_playerid(key: str) -> str:
    pid = _setting(f'lms_player_{key}', '')
    return pid.lower() if _MAC_RE.match(pid) else ROOMS[key]['playerid']


def rooms() -> dict[str, str]:
    """Return the three approved logical zones and their current LMS names."""
    return {key: data['name'] for key, data in ROOMS.items()}


def default_room() -> str | None:
    """Комната по умолчанию из настроек LMS (hall|kitchen|office)."""
    value = (_setting('lms_default_room', '') or '').strip()
    return value if value in ROOMS else None


def resolve_room(room: str | None) -> tuple[str | None, str | None]:
    if not isinstance(room, str) or not room.strip():
        return None, None
    value = _norm(room)
    for key, data in ROOMS.items():
        options = {_norm(key), _norm(data['name']), _norm(_room_alias(key)),
                   *(_norm(x) for x in data['aliases'])}
        if value in options:
            return key, _room_playerid(key)
    # Accept natural-language strings only when they unambiguously contain one alias.
    matches = []
    for key, data in ROOMS.items():
        if any(alias in value for alias in data['aliases'] if len(alias) >= 4):
            matches.append(key)
    if len(set(matches)) == 1:
        key = matches[0]
        return key, _room_playerid(key)
    return None, None


def _any_playerid() -> str:
    """Любой онлайн-плеер для меню TIDAL/Material (needsPlayer)."""
    try:
        result = _post('', 'players', 0, 50)
        for p in result.get('players_loop', []) or []:
            pid = p.get('playerid')
            if pid:
                return str(pid)
    except Exception:
        pass
    # fallback на известные зоны
    for data in ROOMS.values():
        return data['playerid']
    return ''


def _lms_base() -> str:
    base = (_setting('lms_url', '') or LMS).strip().rstrip('/')
    if not base:
        raise RuntimeError('LMS_URL не задан — укажите в .env или в настройках WebUI.')
    if not base.startswith(('http://', 'https://')):
        raise RuntimeError('LMS URL должен начинаться с http:// или https://')
    return base


def _post(pid: str, *cmd):
    base = _lms_base()
    response = requests.post(
        base + '/jsonrpc.js', timeout=TIMEOUT,
        json={'id': 1, 'method': 'slim.request', 'params': [pid, list(cmd)]})
    response.raise_for_status()
    payload = response.json()
    if payload.get('error'):
        raise RuntimeError(str(payload['error']))
    return payload.get('result', {})


def _target(room: str | None):
    key, pid = resolve_room(room)
    if not pid:
        raise ValueError('Уточни колонку: в зале, на кухне или в кабинете.')
    # Verify exact playerid is currently present; never fall back to another player.
    result = _post('', 'players', 0, 50)
    live = {p.get('playerid'): p.get('name') for p in result.get('players_loop', [])}
    if pid not in live:
        raise RuntimeError(f"Колонка «{_room_alias(key)}» сейчас не найдена в LMS.")
    return key, pid


def _load_playlist_aliases() -> dict:
    """Псевдонимы плейлистов из SQLite (настройки веб-UI).

    Формат JSON:
    {
      "утро": {"source": "tidal", "id": "uuid-или-id", "label": "Morning"},
      "джаз": {"source": "lms", "id": "42", "label": "Jazz LMS"}
    }
    source: tidal | lms
    """
    try:
        import storage
        raw = storage.get_setting('lms_playlists', '{}')
        data = __import__('json').loads(raw or '{}')
        if not isinstance(data, dict):
            return {}
        clean = {}
        for alias, meta in data.items():
            if not isinstance(alias, str) or not alias.strip():
                continue
            if not isinstance(meta, dict):
                continue
            source = str(meta.get('source', 'tidal')).lower().strip()
            if source == 'tidal_mix':
                source = 'tidal'
                meta = dict(meta)
                meta['kind'] = meta.get('kind') or 'mix'
            pid = str(meta.get('id') or meta.get('playlist_id') or '').strip()
            if source not in ('tidal', 'lms') or not pid:
                continue
            clean[_norm(alias)] = {
                'alias': alias.strip(),
                'source': source,
                'id': pid,
                'label': str(meta.get('label') or meta.get('title') or alias).strip(),
                'kind': str(meta.get('kind') or ('mix' if 'mix' in str(meta.get('label','')).lower() else 'playlist')),
                'play_url': str(meta.get('play_url') or '').strip(),
            }
        return clean
    except Exception as exc:
        print(f'[LMS] Псевдонимы плейлистов недоступны: {type(exc).__name__}')
        return {}


def resolve_playlist_alias(query: str) -> dict | None:
    """Найти плейлист по псевдониму (точное совпадение после нормализации)."""
    if not isinstance(query, str) or not query.strip():
        return None
    aliases = _load_playlist_aliases()
    return aliases.get(_norm(query))


def list_lms_playlists(limit: int = 200) -> list[dict]:
    """Плейлисты LMS + TIDAL Custom mixes через плагин TIDAL в LMS."""
    limit = max(1, min(500, int(limit)))
    out: list[dict] = []
    errors: list[str] = []

    try:
        result = _post('', 'playlists', 0, limit)
        loop = result.get('playlists_loop') or result.get('playlist_loop') or []
        for item in loop:
            pl_id = item.get('id') if item.get('id') is not None else item.get('playlist_id')
            name = item.get('playlist') or item.get('name') or ''
            if pl_id is None and not name:
                continue
            out.append({
                'source': 'lms',
                'kind': 'playlist',
                'id': str(pl_id) if pl_id is not None else name,
                'label': str(name or pl_id),
                'tracks': item.get('playlist_count') or item.get('count'),
            })
    except Exception as exc:
        errors.append(f'playlists: {exc}')

    try:
        out.extend(_list_lms_tidal_mixes(limit))
    except Exception as exc:
        errors.append(f'tidal mixes: {exc}')

    seen = set()
    unique = []
    for item in out:
        key = (item.get('source'), item.get('id'))
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    unique.sort(key=lambda x: (0 if x.get('kind') == 'mix' else 1, x['label'].lower()))
    if not unique and errors:
        raise RuntimeError('Каталог LMS пуст: ' + '; '.join(errors[:3]))
    return unique[:limit]


# Названия пунктов «My Mixes» в меню плагина TIDAL для LMS (разные языки).
_MY_MIXES_MENU_NAMES = ('my mix', 'my mixes', 'мои микс', 'мой микс', 'mes mix', 'meine mix', 'mijn mix')

# Голосовые синонимы -> англ. названия миксов TIDAL.
_MIX_SYNONYMS = {
    'мой микс': 'my mix',
    'мои миксы': 'my mix',
    'дейли дискавери': 'my daily discovery',
    'дэйли дискавери': 'my daily discovery',
    'ежедневные открытия': 'my daily discovery',
    'ежедневное открытие': 'my daily discovery',
    'daily discovery': 'my daily discovery',
    'нью эрайвалс': 'my new arrivals',
    'новинки для меня': 'my new arrivals',
    'мои новинки': 'my new arrivals',
    'new arrivals': 'my new arrivals',
}

_MIX_URL_RE = re.compile(r'tidal://mix:?([0-9a-z]+)', re.I)


def _mix_query(query: str) -> str:
    qn = _norm(query)
    for k, v in _MIX_SYNONYMS.items():
        if k in qn:
            return v
    return qn


def _looks_like_mix(query: str) -> bool:
    qn = _norm(query)
    return ('mix' in qn or 'микс' in qn or 'discovery' in qn or 'дискавери' in qn
            or any(k in qn for k in _MIX_SYNONYMS))


def _match_score(query: str, label: str) -> int:
    """0 — нет совпадения, 3 — точное, 2 — подстрока, 1 — все слова запроса есть."""
    q, l = _mix_query(query), _norm(label)
    if not q or not l:
        return 0
    if q == l:
        return 3
    if q in l or l in q:
        return 2
    words = [w for w in re.split(r'\W+', q) if len(w) > 2 and w != 'my']
    if words and all(w in l for w in words):
        return 1
    return 0


def _find_tidal_urls(obj, depth: int = 0) -> list[str]:
    """Все строки tidal://… внутри элемента ответа LMS (url, presetParams, actions…)."""
    found: list[str] = []
    if depth > 6:
        return found
    if isinstance(obj, str):
        if 'tidal://' in obj or 'wimp://' in obj:
            found.append(obj.strip())
    elif isinstance(obj, dict):
        for v in obj.values():
            found.extend(_find_tidal_urls(v, depth + 1))
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            found.extend(_find_tidal_urls(v, depth + 1))
    return found


def _item_name(item: dict) -> str:
    return str(item.get('name') or item.get('text') or item.get('title')
               or item.get('playlist') or '').split('\n')[0].strip()


def _item_menu_id(item: dict):
    """id пункта меню XMLBrowser (обычный режим: id; menu-режим: actions.go.params.item_id)."""
    if item.get('id') is not None and not str(item.get('id')).startswith('tidal://'):
        return item.get('id')
    for key in ('actions', 'commonParams'):
        block = item.get(key) or {}
        if key == 'commonParams' and isinstance(block, dict) and block.get('item_id') is not None:
            return block.get('item_id')
        if isinstance(block, dict):
            for act in ('go', 'play', 'add'):
                params = (block.get(act) or {}).get('params') if isinstance(block.get(act), dict) else None
                if isinstance(params, dict) and params.get('item_id') is not None:
                    return params.get('item_id')
    return None


def _list_lms_tidal_mixes(limit: int = 100) -> list[dict]:
    """TIDAL «My Mixes» (My Daily Discovery, My Mix 1…, New Arrivals) через плагин LMS.

    Раньше код обходил ВСЁ меню TIDAL на 5 уровней (сотни запросов, таймауты веб-страницы)
    и искал tidal://mix: только в полях url/actions. В menu-режиме CLI ссылка лежит
    в presetParams.favorites_url, а в обычном режиме её нет совсем — поэтому миксы
    не находились. Теперь опрашивается только раздел My Mixes и ссылка ищется везде.
    """
    collected: list[dict] = []
    seen: set[str] = set()
    player = _any_playerid()

    def _add(item: dict):
        name = _item_name(item)
        for url in _find_tidal_urls(item):
            m = _MIX_URL_RE.search(url)
            if not m:
                continue
            mix_id = m.group(1)
            if mix_id in seen:
                return
            seen.add(mix_id)
            collected.append({
                'source': 'lms',
                'kind': 'mix',
                'id': mix_id,
                'label': name or mix_id,
                'play_url': f'tidal://mix:{mix_id}',
            })
            return

    def _items(result: dict) -> list:
        if not isinstance(result, dict):
            return []
        return result.get('item_loop') or result.get('items_loop') or result.get('loop_loop') or []

    def _query(*cmd) -> list:
        try:
            return _items(_post(player, *cmd))
        except Exception:
            return []

    # 1) Раздел My Mixes напрямую (так его открывает Material Home Extras)
    for cmd in (
        ('tidal', 'items', 0, 100, 'menu:home_heroes_mix', 'want_url:1'),
        ('TIDALExtrasmix', 'items', 0, 100, 'menu:1', 'want_url:1'),
    ):
        for it in _query(*cmd):
            if isinstance(it, dict):
                _add(it)
        if collected:
            break

    # 2) Главное меню плагина -> пункт «My Mixes» -> его содержимое
    if not collected:
        top = [it for it in _query('tidal', 'items', 0, 50, 'want_url:1') if isinstance(it, dict)]
        target = None
        for it in top:
            if any(n in _norm(_item_name(it)) for n in _MY_MIXES_MENU_NAMES):
                target = _item_menu_id(it)
                break
        if target is None and len(top) >= 3:
            target = _item_menu_id(top[2])  # Home, Features, My Mixes — порядок плагина
        if target is not None:
            for cmd in (
                ('tidal', 'items', 0, 100, f'item_id:{target}', 'want_url:1'),
                ('tidal', 'items', 0, 100, f'item_id:{target}', 'menu:tidal', 'want_url:1'),
            ):
                for it in _query(*cmd):
                    if isinstance(it, dict):
                        _add(it)
                if collected:
                    break

    # 3) Избранное LMS (миксы, добавленные в Favorites)
    for it in _query('favorites', 'items', 0, 200, 'want_url:1'):
        if isinstance(it, dict):
            _add(it)

    return collected[:limit]


def find_mix(query: str) -> dict | None:
    """Найти микс TIDAL по названию: сначала в LMS (плагин), потом через tidalapi."""
    best, best_score = None, 0
    candidates: list[dict] = []
    try:
        candidates.extend(_list_lms_tidal_mixes(100))
    except Exception:
        pass
    if not any(_match_score(query, c.get('label') or '') >= 2 for c in candidates):
        try:
            if _get_tidal_session() is not None:
                candidates.extend(x for x in list_tidal_playlists(150) if x.get('kind') == 'mix')
        except Exception:
            pass
    for c in candidates:
        score = _match_score(query, c.get('label') or '')
        if score > best_score:
            best, best_score = c, score
    return best


def search_playlists(query: str, limit: int = 30) -> list[dict]:
    """Поиск плейлистов/mixes по подстроке в LMS и (если есть сессия) TIDAL."""
    if not isinstance(query, str) or not query.strip():
        return []
    q = query.strip()
    qn = _norm(q)
    limit = max(1, min(100, int(limit)))
    out: list[dict] = []
    seen: set[str] = set()

    def _push(item: dict):
        key = f"{item.get('source')}:{item.get('kind')}:{item.get('id')}"
        if key in seen:
            return
        seen.add(key)
        out.append(item)

    # 1) локальный фильтр по уже известным спискам
    try:
        for item in list_lms_playlists(300):
            if qn in _norm(item.get('label') or '') or qn in _norm(str(item.get('id'))):
                _push(item)
    except Exception:
        pass

    # 2) LMS search (серверный)
    try:
        result = _post('', 'search', 0, limit, f'term:{q}')
        # playlist_loop / contributions_loop etc
        for loop_key in (
            'playlist_loop', 'playlists_loop',
            'contrib_loop', 'contributions_loop',
            'album_loop',  # ignore albums later
        ):
            for item in result.get(loop_key) or []:
                name = item.get('playlist') or item.get('name') or item.get('title') or ''
                pid = item.get('id') if item.get('id') is not None else item.get('playlist_id')
                if not name:
                    continue
                # только похожие на плейлисты
                if loop_key.startswith('album'):
                    continue
                _push({
                    'source': 'lms',
                    'kind': 'playlist',
                    'id': str(pid if pid is not None else name),
                    'label': str(name),
                    'tracks': item.get('playlist_count') or item.get('count'),
                })
    except Exception:
        pass

    # 3) поиск в меню TIDAL-плагина по имени (с голосовыми синонимами)
    try:
        for item in _list_lms_tidal_mixes(100):
            if _match_score(q, item.get('label') or ''):
                _push(item)
    except Exception:
        pass

    # 4) TIDAL API search (если сессия)
    session = _get_tidal_session()
    if session is not None:
        try:
            result = session.search(q, models=['playlists'], limit=limit)
            for pl in result.get('playlists') or []:
                pid = getattr(pl, 'id', None)
                name = getattr(pl, 'name', None) or pid
                _push({
                    'source': 'tidal',
                    'kind': 'playlist',
                    'id': str(pid),
                    'label': str(name),
                    'tracks': getattr(pl, 'num_tracks', None),
                })
        except Exception:
            pass
        try:
            # mixes по названию из session.mixes page
            for item in list_tidal_playlists(100):
                if item.get('kind') == 'mix' and _match_score(q, item.get('label') or ''):
                    _push(item)
        except Exception:
            pass

    out.sort(key=lambda x: (-_match_score(q, x.get('label') or ''), x.get('label') or ''))
    return out[:limit]


def list_tidal_playlists(limit: int = 100) -> list[dict]:
    """Плейлисты пользователя + Custom mixes (My Daily Discovery и т.п.)."""
    session = _get_tidal_session()
    if session is None:
        raise RuntimeError('TIDAL-сессия недоступна (нет tidal-session.json или ошибка входа).')
    limit = max(1, min(300, int(limit)))
    out: list[dict] = []
    seen: set[str] = set()
    errors: list[str] = []

    def _add(item_id, label, *, kind: str, tracks=None):
        if item_id is None:
            return
        key = f'{kind}:{item_id}'
        if key in seen:
            return
        seen.add(key)
        out.append({
            'source': 'tidal',
            'kind': kind,  # playlist | mix
            'id': str(item_id),
            'label': str(label or item_id),
            'tracks': tracks,
        })

    def _extend_playlists(items):
        if not items:
            return
        for pl in items:
            pid = getattr(pl, 'id', None) or (pl.get('id') if isinstance(pl, dict) else None)
            name = getattr(pl, 'name', None) or (pl.get('name') if isinstance(pl, dict) else None) or str(pid)
            num = getattr(pl, 'num_tracks', None)
            if num is None and isinstance(pl, dict):
                num = pl.get('num_tracks') or pl.get('numberOfTracks')
            _add(pid, name, kind='playlist', tracks=num)

    def _extend_mixes(items):
        if not items:
            return
        for mx in items:
            # Mix / MixV2 / dict / Page items
            mid = getattr(mx, 'id', None)
            title = getattr(mx, 'title', None) or getattr(mx, 'name', None)
            if mid is None and isinstance(mx, dict):
                mid = mx.get('id')
                title = mx.get('title') or mx.get('name')
            # Иногда в page лежит вложенный object
            if mid is None:
                inner = getattr(mx, 'mix', None) or getattr(mx, 'item', None)
                if inner is not None:
                    mid = getattr(inner, 'id', None)
                    title = getattr(inner, 'title', None) or getattr(inner, 'name', None) or title
            if mid is None:
                continue
            _add(mid, title or mid, kind='mix')

    def _walk_page(page_obj):
        if page_obj is None:
            return
        cats = getattr(page_obj, 'categories', None) or []
        for cat in cats:
            items = getattr(cat, 'items', None) or getattr(cat, 'playlists', None) or []
            # отличить mix от playlist по типу/атрибутам
            for it in items:
                if getattr(it, 'mix_type', None) is not None or type(it).__name__ in ('Mix', 'MixV2'):
                    _extend_mixes([it])
                elif getattr(it, 'id', None) and (getattr(it, 'title', None) or getattr(it, 'name', None)):
                    # page modules may mix types
                    if hasattr(it, 'items') and not hasattr(it, 'num_tracks'):
                        _extend_mixes([it])
                    else:
                        _extend_playlists([it])
                else:
                    _extend_mixes([it])

    # 1) обычные плейлисты пользователя
    try:
        user = getattr(session, 'user', None)
        if user is not None:
            for attr in ('playlists', 'playlist'):
                meth = getattr(user, attr, None)
                if callable(meth):
                    try:
                        _extend_playlists(list(meth())[:limit])
                    except Exception as exc:
                        errors.append(f'user.{attr}: {exc}')
            fav = getattr(user, 'favorites', None)
            if fav is not None:
                if callable(getattr(fav, 'playlists', None)):
                    try:
                        _extend_playlists(list(fav.playlists())[:limit])
                    except Exception as exc:
                        errors.append(f'favorites.playlists: {exc}')
                if callable(getattr(fav, 'mixes', None)):
                    try:
                        _extend_mixes(list(fav.mixes())[:limit])
                    except Exception as exc:
                        errors.append(f'favorites.mixes: {exc}')
        if hasattr(session, 'get_user_playlists') and callable(session.get_user_playlists):
            try:
                _extend_playlists(list(session.get_user_playlists())[:limit])
            except Exception as exc:
                errors.append(f'get_user_playlists: {exc}')
    except Exception as exc:
        errors.append(f'playlists: {exc}')

    # 2) Custom mixes / My Daily Discovery — pages/my_collection_my_mixes
    try:
        if hasattr(session, 'mixes') and callable(session.mixes):
            page = session.mixes()
            # Page object
            _walk_page(page)
            # иногда mixes() уже list
            if isinstance(page, list):
                _extend_mixes(page)
            elif hasattr(page, 'categories') is False and hasattr(page, '__iter__'):
                try:
                    _extend_mixes(list(page)[:limit])
                except Exception:
                    pass
    except Exception as exc:
        errors.append(f'session.mixes: {exc}')

    # 3) home page modules (Custom mixes for you)
    try:
        if hasattr(session, 'home') and callable(session.home):
            _walk_page(session.home())
    except Exception as exc:
        errors.append(f'session.home: {exc}')

    # 4) прямой page API, если доступен
    try:
        page_api = getattr(session, 'page', None)
        if page_api is not None and hasattr(page_api, 'get'):
            for path in (
                'pages/my_collection_my_mixes',
                'pages/mixes',
                'pages/home',
            ):
                try:
                    _walk_page(page_api.get(path))
                except Exception as exc:
                    errors.append(f'page.{path}: {exc}')
    except Exception as exc:
        errors.append(f'page: {exc}')

    out.sort(key=lambda x: (0 if x.get('kind') == 'mix' else 1, x['label'].lower()))
    if not out and errors:
        raise RuntimeError('TIDAL каталог пуст: ' + '; '.join(errors[:4]))
    return out[:limit]


def _tidal_mix_by_id(mix_id: str, pid: str, label: str = '') -> str:
    session = _get_tidal_session()
    if session is None:
        return 'TIDAL-сессия недоступна.'
    label = label or mix_id
    try:
        mix = None
        if hasattr(session, 'mix') and callable(session.mix):
            mix = session.mix(mix_id)
        elif hasattr(session, 'mixv2') and callable(session.mixv2):
            mix = session.mixv2(mix_id)
        if mix is None:
            return f'Не удалось открыть mix «{label}».'
        items = []
        if hasattr(mix, 'items') and callable(mix.items):
            items = list(mix.items())
        elif hasattr(mix, 'items') and isinstance(mix.items, list):
            items = list(mix.items)
        tracks = []
        for it in items:
            # Track objects only
            if getattr(it, 'id', None) is None:
                continue
            # skip pure Video if distinguishable
            tname = type(it).__name__.lower()
            if 'video' in tname and 'track' not in tname:
                continue
            tracks.append(it)
        return _play_track_ids_tidal(tracks[:80], pid, label)
    except Exception as exc:
        return f'Не удалось включить mix TIDAL «{label}»: {exc}'



def verify_playlist(source: str, playlist_id: str) -> dict:
    """Проверить доступность плейлиста без привязки к колонке."""
    source = (source or '').lower().strip()
    playlist_id = (playlist_id or '').strip()
    if source not in ('tidal', 'lms') or not playlist_id:
        return {'ok': False, 'error': 'Нужны source=tidal|lms и id'}
    try:
        if source == 'tidal':
            session = _get_tidal_session()
            if session is None:
                return {'ok': False, 'error': 'TIDAL-сессия недоступна'}
            # 1) обычный playlist
            try:
                pl = session.playlist(playlist_id)
                tracks = list(pl.tracks())
                name = getattr(pl, 'name', None) or playlist_id
                return {
                    'ok': True,
                    'source': 'tidal',
                    'kind': 'playlist',
                    'id': str(getattr(pl, 'id', playlist_id)),
                    'label': str(name),
                    'tracks': len(tracks),
                }
            except Exception:
                pass
            # 2) Custom mix (My Daily Discovery и др.)
            try:
                mix = None
                if hasattr(session, 'mix') and callable(session.mix):
                    mix = session.mix(playlist_id)
                elif hasattr(session, 'mixv2') and callable(session.mixv2):
                    mix = session.mixv2(playlist_id)
                if mix is not None:
                    items = list(mix.items()) if callable(getattr(mix, 'items', None)) else []
                    name = getattr(mix, 'title', None) or getattr(mix, 'name', None) or playlist_id
                    return {
                        'ok': True,
                        'source': 'tidal',
                        'kind': 'mix',
                        'id': str(getattr(mix, 'id', playlist_id)),
                        'label': str(name),
                        'tracks': len(items),
                    }
            except Exception:
                pass
            # 3) поиск плейлиста по имени
            try:
                result = session.search(playlist_id, models=['playlists'], limit=5)
                playlists = result.get('playlists') or []
                if playlists:
                    pl = playlists[0]
                    tracks = list(pl.tracks())
                    return {
                        'ok': True,
                        'source': 'tidal',
                        'kind': 'playlist',
                        'id': str(getattr(pl, 'id', playlist_id)),
                        'label': str(getattr(pl, 'name', playlist_id)),
                        'tracks': len(tracks),
                        'note': 'найдено поиском по имени',
                    }
            except Exception:
                pass
            return {'ok': False, 'error': f'TIDAL playlist/mix «{playlist_id}» не найден'}
        # LMS
        result = _post('', 'playlists', 0, 300)
        loop = result.get('playlists_loop') or result.get('playlist_loop') or []
        needle = _norm(playlist_id)
        match = None
        for item in loop:
            pl_id = str(item.get('id') if item.get('id') is not None else item.get('playlist_id') or '')
            name = str(item.get('playlist') or item.get('name') or '')
            if pl_id == playlist_id or _norm(name) == needle or needle in _norm(name):
                match = item
                break
        if match is None:
            # прямой load-тест недоступен без player — считаем не найденным
            return {'ok': False, 'error': f'Плейлист LMS «{playlist_id}» не найден'}
        pl_id = match.get('id') if match.get('id') is not None else match.get('playlist_id')
        name = match.get('playlist') or match.get('name') or playlist_id
        return {
            'ok': True,
            'source': 'lms',
            'id': str(pl_id),
            'label': str(name),
            'tracks': match.get('playlist_count') or match.get('count'),
        }
    except Exception as exc:
        return {'ok': False, 'error': str(exc)}


def _play_track_ids_tidal(tracks, pid: str, label: str) -> str:
    if not tracks:
        return 'В плейлисте TIDAL нет треков.'
    _post(pid, 'power', 1)
    _post(pid, 'playlist', 'clear')
    for track in tracks:
        tid = getattr(track, 'id', None) or (track.get('id') if isinstance(track, dict) else None)
        if tid is None:
            continue
        _post(pid, 'playlist', 'add', f'tidal://{tid}.flac')
    _post(pid, 'play')
    return f'Включил плейлист TIDAL «{label}».'


def _tidal_play(query: str, kind: str, pid: str) -> str:
    session = _get_tidal_session()
    if session is None:
        return 'В LMS ничего не найдено, а TIDAL-сессия недоступна.'
    if kind == 'playlist':
        return _tidal_playlist_by_id(query, pid, label=query)
    result = session.search(query, limit=5)
    if kind == 'artist' and result.get('artists'):
        tracks = result['artists'][0].get_top_tracks(limit=20)
    elif kind == 'album' and result.get('albums'):
        tracks = result['albums'][0].tracks()
    elif result.get('tracks'):
        tracks = result['tracks'][:5]
    else:
        return 'В TIDAL ничего не найдено.'
    if not tracks:
        return 'В TIDAL не нашлось композиций.'
    _post(pid, 'power', 1)
    _post(pid, 'playlist', 'clear')
    for track in tracks:
        _post(pid, 'playlist', 'add', f'tidal://{track.id}.flac')
    _post(pid, 'play')
    return 'Включил TIDAL.'


def _tidal_playlist_by_id(playlist_id: str, pid: str, label: str = '') -> str:
    session = _get_tidal_session()
    if session is None:
        return 'TIDAL-сессия недоступна.'
    label = label or playlist_id
    try:
        playlist = session.playlist(playlist_id)
        tracks = list(playlist.tracks())[:80]
        return _play_track_ids_tidal(tracks, pid, label)
    except Exception as exc:
        # поиск плейлиста по имени, если передан не UUID
        try:
            result = session.search(playlist_id, models=['playlists'], limit=5)
            playlists = result.get('playlists') or []
            if not playlists:
                return f'Плейлист TIDAL «{label}» не найден: {exc}'
            pl = playlists[0]
            tracks = list(pl.tracks())[:80]
            title = getattr(pl, 'name', None) or label
            return _play_track_ids_tidal(tracks, pid, title)
        except Exception as exc2:
            return f'Не удалось открыть плейлист TIDAL «{label}»: {exc2}'


def _wait_playlist_loaded(pid: str, timeout: float = 6.0) -> bool:
    """LMS раскрывает tidal://mix:/playlist: асинхронно и не сообщает об ошибке.
    Ждём, пока в очереди появятся треки."""
    deadline = time.time() + timeout
    while True:
        try:
            st = _post(pid, 'status', '-', 1)
            if int(st.get('playlist_tracks') or 0) > 0:
                return True
        except Exception:
            pass
        if time.time() >= deadline:
            return False
        time.sleep(0.5)


def _play_mix(mix: dict, pid: str) -> str:
    label = mix.get('label') or mix.get('id')
    mix_id = str(mix.get('id') or '')
    url = mix.get('play_url') or f'tidal://mix:{mix_id}'
    msg = _lms_playlist_by_id(url, pid, label=label)
    if msg.startswith('Включил'):
        return msg
    if _get_tidal_session() is not None and mix_id:
        return _tidal_mix_by_id(mix_id, pid, label=label)
    return msg


def _lms_playlist_by_id(playlist_id: str, pid: str, label: str = '') -> str:
    label = label or playlist_id
    try:
        _post(pid, 'power', 1)
        # TIDAL mix / URL через плагин LMS (Custom mixes на скрине Material)
        if str(playlist_id).startswith('tidal://'):
            _post(pid, 'playlist', 'clear')
            _post(pid, 'playlist', 'play', playlist_id)
            if not _wait_playlist_loaded(pid):
                return f'Не удалось включить {label}: плагин TIDAL в LMS вернул пустой список (проверьте вход в TIDAL в настройках LMS).'
            return f'Включил {label} через LMS TIDAL.'
        if str(playlist_id).startswith('mix:') or (
            len(str(playlist_id)) >= 8 and not str(playlist_id).isdigit()
            and ' ' not in str(playlist_id)
        ):
            # id микса без префикса — пробуем tidal://mix:
            try:
                url = f"tidal://mix:{str(playlist_id).split('mix:')[-1]}"
                _post(pid, 'playlist', 'clear')
                _post(pid, 'playlist', 'play', url)
                if _wait_playlist_loaded(pid):
                    return f'Включил mix «{label}» через LMS TIDAL.'
            except Exception:
                pass
        # Сначала как числовой/строковый playlist_id LMS
        try:
            _post(pid, 'playlistcontrol', 'cmd:load', f'playlist_id:{playlist_id}')
            _post(pid, 'play')
            return f'Включил плейлист LMS «{label}».'
        except Exception:
            pass
        # Поиск по имени среди playlists
        result = _post('', 'playlists', 0, 200, f'search:{playlist_id}')
        loop = result.get('playlists_loop') or result.get('playlist_loop') or []
        match = None
        needle = _norm(playlist_id)
        for item in loop:
            name = str(item.get('playlist') or item.get('name') or '')
            if _norm(name) == needle or needle in _norm(name):
                match = item
                break
        if match is None and loop:
            match = loop[0]
        if match is None:
            return f'Плейлист LMS «{label}» не найден.'
        pl_id = match.get('id') or match.get('playlist_id')
        title = match.get('playlist') or match.get('name') or label
        if pl_id is None:
            return f'У плейлиста LMS «{title}» нет id.'
        _post(pid, 'playlistcontrol', 'cmd:load', f'playlist_id:{pl_id}')
        _post(pid, 'play')
        return f'Включил плейлист LMS «{title}».'
    except Exception as exc:
        return f'Не удалось включить плейлист LMS «{label}»: {exc}'


def play_playlist_alias(query: str, room: str = '') -> str | None:
    """Если query — известный псевдоним, включить плейлист. Иначе None."""
    meta = resolve_playlist_alias(query)
    if not meta:
        return None
    key, pid = _target(room)
    label = meta['label']
    play_url = meta.get('play_url') or ''
    if meta['source'] == 'lms':
        # предпочесть play_url от плагина TIDAL (mix)
        target = play_url or meta['id']
        kind = str(meta.get('kind') or '')
        if kind == 'mix':
            mix_id = str(meta['id']).split('tidal://mix:')[-1]
            return _play_mix({'id': mix_id, 'label': label,
                              'play_url': target if str(target).startswith('tidal://') else f'tidal://mix:{mix_id}'}, pid)
        return _lms_playlist_by_id(target, pid, label=label)
    if meta['source'] == 'tidal':
        kind = str(meta.get('kind') or 'playlist').lower()
        if kind == 'mix':
            # сначала через LMS-плагин (у вас mixes уже видны в UI), потом tidalapi
            return _play_mix({'id': meta['id'], 'label': label,
                              'play_url': play_url or f'tidal://mix:{meta["id"]}'}, pid)
        msg = _tidal_playlist_by_id(meta['id'], pid, label=label)
        if isinstance(msg, str) and (
            msg.startswith('Не удалось') or 'недоступна' in msg.lower() or 'не найден' in msg.lower()
        ):
            return _tidal_mix_by_id(meta['id'], pid, label=label)
        return msg
    return _lms_playlist_by_id(meta['id'], pid, label=label)


def play_url(url: str, room: str = '') -> str:
    """Play a single HTTP(S) audio URL on an approved LMS player (for TTS output)."""
    if not isinstance(url, str) or not url.strip():
        return 'Пустой URL для озвучки.'
    url = url.strip()
    if not (url.startswith('http://') or url.startswith('https://')):
        return 'URL озвучки должен начинаться с http:// или https://'
    try:
        key, pid = _target(room)
        _post(pid, 'power', 1)
        _post(pid, 'playlist', 'clear')
        _post(pid, 'playlist', 'add', url)
        _post(pid, 'play')
        return f"Озвучка на колонке {_room_alias(key)}."
    except Exception as exc:
        return f'Не удалось вывести голос на колонку: {exc}'


def play_music(query: str, kind: str = 'track', room: str = '') -> str:
    """Play track/artist/album/playlist in an explicitly named room: hall, kitchen or office."""
    if not isinstance(query, str) or not query.strip():
        return 'Не расслышал название музыки.'
    try:
        # Псевдонимы плейлистов (в т.ч. TIDAL) — приоритет над обычным поиском
        if kind in ('track', 'playlist', ''):
            aliased = play_playlist_alias(query, room=room)
            if aliased is not None:
                return aliased
        if kind == 'playlist' or (kind in ('track', '') and _looks_like_mix(query)):
            key, pid = _target(room)
            # My Daily Discovery / My Mix / New Arrivals — это миксы, не плейлисты
            mix = find_mix(query)
            if mix is not None:
                return _play_mix(mix, pid)
        if kind == 'playlist':
            key, pid = _target(room)
            # явный kind=playlist без псевдонима: TIDAL по id/имени, затем LMS
            msg = _tidal_playlist_by_id(query, pid, label=query)
            if msg.startswith('Не удалось') or 'не найден' in msg.lower() or 'недоступна' in msg.lower():
                return _lms_playlist_by_id(query, pid, label=query)
            return msg

        key, pid = _target(room)
        result = _post(pid, 'search', 0, 5, 'term:' + query)
        if kind == 'artist' and result.get('contributors_loop'):
            artist = result['contributors_loop'][0]
            _post(pid, 'power', 1)
            _post(pid, 'playlistcontrol', 'cmd:load', 'artist_id:' + str(artist['contributor_id']))
            return f"Включил {artist.get('contributor', query)} — {_room_alias(key)}."
        if kind == 'album' and result.get('albums_loop'):
            album = result['albums_loop'][0]
            _post(pid, 'power', 1)
            _post(pid, 'playlistcontrol', 'cmd:load', 'album_id:' + str(album['album_id']))
            return f"Включил альбом {album.get('album', query)} — {_room_alias(key)}."
        if result.get('tracks_loop'):
            track = result['tracks_loop'][0]
            _post(pid, 'power', 1)
            _post(pid, 'playlistcontrol', 'cmd:load', 'track_id:' + str(track['track_id']))
            return f"Включил {track.get('track', query)} — {_room_alias(key)}."
        return _tidal_play(query, kind, pid)
    except Exception as exc:
        return f'Не удалось включить музыку: {exc}'


# Основы слов для поиска комнаты в любой форме: «из зала», «на кухню», «в кабинете».
_ROOM_STEMS = {'hall': ('зал', 'hall', 'zal'), 'kitchen': ('кухн', 'kitchen'), 'office': ('кабинет', 'office')}
_FROM_WORDS = ('из', 'с', 'со', 'от')
_TO_WORDS = ('в', 'во', 'на', 'к', 'ко')


def parse_transfer_rooms(text: str) -> tuple[str | None, str | None]:
    """«переведи музыку из зала на кухню» -> ('hall', 'kitchen').
    Комната после из/с — источник, после в/на — цель. Одна комната без предлога — цель."""
    words = re.findall(r'\w+', str(text or '').lower().replace('ё', 'е'))
    src = dst = None
    loose = []
    for i, w in enumerate(words):
        key = None
        for k, stems in _ROOM_STEMS.items():
            alias = _norm(_room_alias(k)).replace('ё', 'е')
            alias_stem = alias[:max(3, len(alias) - 1)] if alias else ''
            if any(w.startswith(st) for st in stems) or (alias_stem and w.startswith(alias_stem)):
                key = k
                break
        if key is None:
            continue
        prev = words[i - 1] if i else ''
        if prev in _FROM_WORDS and src is None:
            src = key
        elif prev in _TO_WORDS and dst is None:
            dst = key
        else:
            loose.append(key)
    for key in loose:
        if dst is None and key != src:
            dst = key
        elif src is None and key != dst:
            src = key
    return src, dst


def _player_status(pid: str) -> dict:
    try:
        return _post(pid, 'status', '-', 1) or {}
    except Exception:
        return {}


def transfer_music(room: str, from_room: str = '') -> str:
    """Перенести текущую музыку в комнату room и выключить её там, откуда переносим."""
    try:
        dst_key, dst = _target(room)
        if from_room:
            src_key, src = _target(from_room)
        else:
            playing = []
            for key in ROOMS:
                if key == dst_key:
                    continue
                pid = _room_playerid(key)
                if str(_player_status(pid).get('mode')) == 'play':
                    playing.append((key, pid))
            if not playing:
                return 'Не нашёл, где сейчас играет музыка. Скажи, откуда перенести.'
            if len(playing) > 1:
                names = ', '.join(_room_alias(k) for k, _ in playing)
                return f'Музыка играет в нескольких местах ({names}). Откуда перенести?'
            src_key, src = playing[0]
        if src == dst:
            return f'Музыка уже играет — {_room_alias(dst_key)}.'
        st = _player_status(src)
        if int(st.get('playlist_tracks') or 0) <= 0:
            return f'В «{_room_alias(src_key)}» сейчас нечего переносить.'
        index = int(st.get('playlist_cur_index') or 0)
        position = float(st.get('time') or 0)

        # 1) Штатный способ LMS: цель присоединяется к источнику (получает очередь
        #    и позицию), затем источник выходит из группы и останавливается.
        moved = False
        try:
            _post(dst, 'sync', '-')
            _post(dst, 'power', 1)
            _post(dst, 'sync', src)
            time.sleep(0.5)
            _post(src, 'sync', '-')
            _post(src, 'stop')
            for _ in range(6):
                d = _player_status(dst)
                if int(d.get('playlist_tracks') or 0) > 0:
                    if str(d.get('mode')) != 'play':
                        _post(dst, 'play')
                    moved = True
                    break
                time.sleep(0.5)
        except Exception as exc:
            print(f'[LMS] transfer через sync не удался: {exc}')

        # 2) Запасной путь: скопировать очередь по URL и продолжить с той же позиции.
        if not moved:
            full = _post(src, 'status', 0, 500, 'tags:u')
            urls = [it.get('url') for it in full.get('playlist_loop') or [] if it.get('url')]
            if not urls:
                return f'Не удалось прочитать очередь в «{_room_alias(src_key)}».'
            _post(dst, 'power', 1)
            _post(dst, 'playlist', 'clear')
            for url in urls:
                _post(dst, 'playlist', 'add', url)
            _post(dst, 'playlist', 'index', min(index, len(urls) - 1))
            if position > 1:
                _post(dst, 'time', int(position))
            _post(dst, 'play')
            _post(src, 'stop')
        return f'Перенёс музыку: {_room_alias(src_key)} → {_room_alias(dst_key)}. Там, откуда перенёс, выключил.'
    except Exception as exc:
        return f'Не удалось перенести музыку: {exc}'


def pause_room_if_playing(key: str) -> bool:
    """Поставить на паузу музыку в комнате (для голосового ответа на ту же колонку)."""
    if key not in ROOMS:
        return False
    pid = _room_playerid(key)
    if str(_player_status(pid).get('mode')) != 'play':
        return False
    _post(pid, 'pause', 1)
    return True


def resume_room(key: str) -> None:
    """Продолжить музыку после голосового ответа."""
    if key not in ROOMS:
        return
    pid = _room_playerid(key)
    _post(pid, 'pause', 0)
    for _ in range(8):
        time.sleep(0.5)
        if str(_player_status(pid).get('mode')) == 'play':
            return
    _post(pid, 'play')


def _simple(label: str, room: str, *command) -> str:
    try:
        key, pid = _target(room)
        _post(pid, *command)
        return f'{label} — {_room_alias(key)}.'
    except Exception as exc:
        return f'Не удалось выполнить команду: {exc}'


def stop_music(room: str = '') -> str:
    """Stop playback in the explicitly named room."""
    return _simple('Остановил музыку', room, 'stop')


def pause_music(room: str = '') -> str:
    """Pause playback in the explicitly named room."""
    return _simple('Поставил на паузу', room, 'pause', 1)


def resume_music(room: str = '') -> str:
    """Resume playback in the explicitly named room."""
    return _simple('Продолжил воспроизведение', room, 'pause', 0)


def next_track(room: str = '') -> str:
    """Skip to the next track in the explicitly named room."""
    return _simple('Переключил на следующий трек', room, 'playlist', 'index', '+1')


def set_music_volume(percent: int, room: str = '') -> str:
    """Set volume 0..100 in the explicitly named room."""
    try:
        key, pid = _target(room)
        value = max(0, min(100, int(percent)))
        _post(pid, 'mixer', 'volume', value)
        return f'Громкость {value} процентов — {_room_alias(key)}.'
    except Exception as exc:
        return f'Не удалось изменить громкость: {exc}'


def status(room: str = '') -> str:
    try:
        key, pid = _target(room)
        result = _post(pid, 'status', '-', 1, 'tags:al')
        track = result.get('playlist_loop', [{}])[0].get('track', 'ничего не играет')
        return f"{_room_alias(key).capitalize()}: {track}."
    except Exception as exc:
        return f'Не удалось получить статус: {exc}'


def dispatch(name: str, args: dict) -> str:
    """Validate a model-produced command before allowing any LMS side effect."""
    allowed = {
        'play_music': (play_music, {'room', 'query', 'kind'}),
        'stop_music': (stop_music, {'room'}),
        'pause_music': (pause_music, {'room'}),
        'resume_music': (resume_music, {'room'}),
        'next_track': (next_track, {'room'}),
        'set_music_volume': (set_music_volume, {'room', 'percent'}),
        'music_status': (status, {'room'}),
        'transfer_music': (transfer_music, {'room', 'from_room'}),
    }
    if not isinstance(name, str) or name not in allowed:
        return 'Эта музыкальная команда не поддерживается.'
    if not isinstance(args, dict):
        return 'Не удалось разобрать параметры музыкальной команды.'
    fn, accepted = allowed[name]
    if set(args) - accepted:
        return 'В команде есть неподдерживаемые параметры; ничего не выполнено.'
    room = args.get('room')
    if not isinstance(room, str) or not room.strip():
        fallback = default_room()
        if not fallback:
            return 'На какой колонке выполнить команду: в зале, на кухне или в кабинете?'
        room = fallback
    if resolve_room(room)[0] is None:
        return 'Не узнал колонку. Выбери зал, кухню или кабинет.'
    clean = dict(args)
    clean['room'] = room
    if name == 'transfer_music':
        src = clean.get('from_room')
        if src in (None, ''):
            clean.pop('from_room', None)
        elif not isinstance(src, str) or resolve_room(src)[0] is None:
            return 'Не узнал, откуда перенести музыку. Выбери зал, кухню или кабинет.'
    if name == 'play_music':
        query = clean.get('query')
        kind = clean.get('kind', 'track')
        if not isinstance(query, str) or not query.strip():
            return 'Не расслышал название музыки.'
        if kind not in ('track', 'artist', 'album', 'playlist'):
            return 'Тип музыкального запроса не поддерживается.'
        clean['query'] = query.strip()
        clean['kind'] = kind
    elif name == 'set_music_volume':
        percent = clean.get('percent')
        if isinstance(percent, bool):
            return 'Громкость должна быть целым числом от 0 до 100.'
        try:
            # Модели часто отдают 50.0 вместо 50
            percent = int(round(float(percent)))
        except (TypeError, ValueError):
            return 'Громкость должна быть целым числом от 0 до 100.'
        if not 0 <= percent <= 100:
            return 'Громкость должна быть целым числом от 0 до 100.'
        clean['percent'] = percent
    return fn(**clean)
