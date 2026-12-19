"""Голосовые и текстовые действия: YouTube, TorrServer, Jackett, диалог подтверждения.

Состояние диалога только в памяти, один диалог, 120 секунд.
"""
from __future__ import annotations

import contextvars
import difflib
import re
import threading
import time

import cast_media
import jackett
import torrserver
import tmdb
from voice_commands import norm

# Хвост релиз-тегов: резолюция, кодек, источник — не озвучиваем.
_TECH_TAIL = re.compile(
    r'(?i)\s*(?:'
    r'[\[({]|'
    r',\s*(?=[Ss]\d)|'
    r'\bS\d{1,2}(?:E\d{1,3})?(?:\s*-\s*\d+)?\b|'
    r'\b\d{1,2}x\d{1,3}\b|'
    r'\b(?:720|1080|1440|2160|480|360)p\b|'
    r'\b(?:web[\s.-]?dl|webrip|bdrip|bluray|blu[\s.-]?ray|hdtv|dvdrip|hdrip|remux)\b|'
    r'\b(?:x264|x265|h\.?264|h\.?265|avc|hevc|xvid|av1)\b|'
    r'\b(?:aac|ac3|dts|truehd|flac|mp3|opus)\b|'
    r'\b(?:mkv|mp4|avi|m4v)\b|'
    r'\b(?:of\s+\d+)\b'
    r').*'
)

ACTION_NAMES = frozenset({
    'youtube_play', 'torrent_add', 'torrent_list', 'torrent_remove',
    'torrent_play', 'tv_control',
})
_TV = {
    'pause', 'resume', 'stop', 'volume_set', 'volume_up', 'volume_down',
    'mute', 'seek', 'next_episode', 'next_video', 'prev_video', 'status',
}
_YES = {'да', 'добавь', 'давай', 'ага', 'хорошо', 'конечно', 'угу'}
_YES_PLAY = _YES | {'включи', 'включай'}
_NEXT = {'другой', 'следующий', 'дальше'}
_PREV = {'предыдущий', 'назад'}
_NO = {'нет', 'отмена', 'стоп', 'не надо', 'не нужно'}

_lock = threading.Lock()
_dialog: dict | None = None
TOO_LONG = 'Команда заняла слишком много времени.'
_budget_var: contextvars.ContextVar = contextvars.ContextVar('media_budget', default=None)


class _Budget:
    def __init__(self, seconds: float):
        self.deadline = time.monotonic() + seconds
        self.cancel = threading.Event()

    def expired(self) -> bool:
        return self.cancel.is_set() or time.monotonic() >= self.deadline

    def left(self) -> float:
        return self.deadline - time.monotonic()


def seconds_left() -> float | None:
    budget = _budget_var.get()
    if budget is None:
        return None
    return budget.left()


def timed_out() -> bool:
    budget = _budget_var.get()
    return bool(budget and budget.expired())


def _stop_if_late() -> str | None:
    if not timed_out():
        return None
    reset_dialog()
    return TOO_LONG


def _run_with_budget(fn, seconds: float, *, empty):
    budget = _Budget(seconds)
    box: dict = {}

    def _go() -> None:
        token = _budget_var.set(budget)
        try:
            box['r'] = fn()
            box['set'] = True
        except Exception as exc:
            print('[CAST]', type(exc).__name__)
            box['r'] = 'Не получилось выполнить команду.'
            box['set'] = True
        finally:
            _budget_var.reset(token)

    worker = threading.Thread(target=_go, name='media-action', daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        budget.cancel.set()
        reset_dialog()
        print('[CAST] медиа-команда дольше 40 с')
        return TOO_LONG
    if not box.get('set'):
        return empty
    return box.get('r')


def run_bounded(name: str, args: dict, seconds: float = 40.0) -> str:
    """Медиа-команда не дольше 40 с: по истечении срока add/play/диалог не выполняются."""
    result = _run_with_budget(lambda: dispatch(name, args), seconds, empty='Не получилось выполнить команду.')
    return result or 'Не получилось выполнить команду.'


def run_reply(text: str, seconds: float = 40.0):
    """Ответ в диалоге с тем же пределом. None — диалога нет."""
    return _run_with_budget(lambda: handle_reply(text), seconds, empty=None)


def reset_dialog() -> None:
    global _dialog
    with _lock:
        _dialog = None


def _clip(text: object, limit: int = 120) -> str:
    return ' '.join(str(text or '').split())[:limit]


def _human_title(raw: str, preferred: str = '') -> str:
    """Короткое имя для озвучки: без английского дубля после /, без WEB-DL/AVC и т.п."""
    text = ' '.join(str(raw or '').split())
    if ' / ' in text:
        text = text.split(' / ', 1)[0]
    elif ' | ' in text:
        text = text.split(' | ', 1)[0]
    cut = _TECH_TAIL.search(text)
    if cut:
        text = text[:cut.start()]
    text = re.sub(r'\s*[\(\[](?:19|20)\d{2}[\)\]]\s*$', '', text)
    text = text.strip(' -._,;:/')
    if ' ' not in text and ('.' in text or '_' in text):
        text = re.sub(r'[._]+', ' ', text).strip()
    if len(text) >= 2:
        return _clip(text, 80)
    if preferred and str(preferred).strip():
        return _clip(preferred, 80)
    return _clip(raw or 'раздача', 80)


def _speak_title(
    raw: str,
    *,
    preferred: str = '',
    year=None,
    season=None,
) -> str:
    """Название, год и сезон (для сериалов) — без полной строки релиза."""
    name = _human_title(raw, preferred)
    bits = [name]
    yr = year
    if yr is None:
        years = jackett._years(str(raw or ''))
        yr = years[-1] if years else None
    if yr is not None:
        try:
            yr_i = int(yr)
        except (TypeError, ValueError):
            yr_i = None
        if yr_i is not None:
            name = re.sub(rf'\s*\(?{yr_i}\)?\s*$', '', name).strip(' -._')
            if name:
                bits[0] = name
            bits.append(str(yr_i))
    sn = season if season is not None else jackett._season(str(raw or ''))
    if sn is not None:
        try:
            bits.append(f'сезон {int(sn)}')
        except (TypeError, ValueError):
            pass
    return ', '.join(bits)


def _active() -> dict | None:
    global _dialog
    with _lock:
        if not _dialog:
            return None
        if time.time() > float(_dialog.get('until') or 0):
            _dialog = None
            return None
        return dict(_dialog)


def _save(state: dict | None) -> None:
    global _dialog
    with _lock:
        _dialog = state


def _open(kind: str, question: str, **extra) -> str:
    late = _stop_if_late()
    if late:
        return late
    state = {'kind': kind, 'question': question, 'repeats': 0, 'until': time.time() + 120}
    state.update(extra)
    _save(state)
    return question


def _touch(state: dict) -> None:
    state['until'] = time.time() + 120
    _save(state)


def _unknown(state: dict) -> str:
    if int(state.get('repeats') or 0) >= 1:
        _save(None)
        return 'Хорошо, отменил.'
    state['repeats'] = 1
    _touch(state)
    return str(state.get('question') or 'Повторите: да, другой или нет.')


def _gb(size: int) -> str:
    value = float(size or 0) / (1024 ** 3)
    if value <= 0:
        return ''
    text = f'{value:.0f}' if value >= 10 else f'{value:.1f}'
    return f'{text} гигабайт'


def _offer(item: dict, pending: dict | None = None) -> str:
    pending = pending or {}
    raw = item.get('title') or 'раздача'
    year = item.get('year') if item.get('year') is not None else pending.get('year')
    season = pending.get('season')
    if season is None:
        season = jackett._season(str(raw))
    bits = [_speak_title(raw, preferred=str(pending.get('title') or ''), year=year, season=season)]
    height = item.get('height') or 0
    if height:
        bits.append(f'{height}p')
    size = _gb(int(item.get('size') or 0))
    if size:
        bits.append(size)
    bits.append(f'{int(item.get("seeders") or 0)} сидов')
    return 'Нашёл: ' + ', '.join(bits) + '. Добавить?'


def _int(value, default=None):
    if value is None or value == '':
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def dispatch(name: str, args: dict) -> str:
    """Белый список действий модели. Чужие поля не исполняются."""
    if name not in ACTION_NAMES:
        return 'Эта команда не поддерживается.'
    if not isinstance(args, dict):
        return 'Не удалось разобрать параметры команды.'
    allowed = {
        'youtube_play': {
            'query', 'kind', 'sort', 'subscription', 'show', 'guest', 'device',
        },
        'torrent_add': {'title', 'year', 'type', 'season', 'episode', 'quality', 'device'},
        'torrent_list': set(),
        'torrent_remove': {'title'},
        'torrent_play': {'title', 'season', 'episode', 'device'},
        'tv_control': {'command', 'value', 'device'},
    }[name]
    extra = set(args) - allowed
    if extra:
        print(f'[CAST] {name}: пропускаю поля {", ".join(sorted(extra))}')
        args = {key: value for key, value in args.items() if key in allowed}
    late = _stop_if_late()
    if late:
        return late
    device = args.get('device')
    if device is not None and not isinstance(device, str):
        device = None
    token = cast_media.set_device(device)
    try:
        if name == 'youtube_play':
            return _youtube(args)
        if name == 'torrent_add':
            return _torrent_add(args)
        if name == 'torrent_list':
            return _torrent_list()
        if name == 'torrent_remove':
            return _torrent_remove(args)
        if name == 'torrent_play':
            return _torrent_play(args)
        return _tv(args)
    except Exception as exc:
        print(f'[CAST] {name}: {type(exc).__name__}')
        return 'Не получилось выполнить команду.'
    finally:
        cast_media.reset_device(token)


def _youtube(args: dict) -> str:
    import youtube_ctx
    kind = str(args.get('kind') or 'video').strip() or 'video'
    if kind not in ('video', 'music_video'):
        return 'Тип ролика должен быть video или music_video.'
    sort = str(args.get('sort') or 'relevance').strip() or 'relevance'
    if sort not in ('relevance', 'latest'):
        return 'Сортировка должна быть relevance или latest.'
    subscription = args.get('subscription')
    show = args.get('show')
    guest = args.get('guest')
    query = args.get('query')
    if isinstance(subscription, str) and subscription.strip():
        return _youtube_subscription(subscription.strip(), sort=sort)
    if isinstance(show, str) and show.strip():
        return _youtube_show_guest(
            show.strip(),
            guest.strip() if isinstance(guest, str) else '',
            query.strip() if isinstance(query, str) else '',
        )
    if kind == 'music_video':
        return _youtube_music(query.strip() if isinstance(query, str) else '')
    if not isinstance(query, str) or not query.strip():
        return 'Что включить на ютубе?'
    late = _stop_if_late()
    if late:
        return late
    if sort == 'latest':
        return _youtube_latest_query(query.strip())
    return cast_media.play_youtube(query.strip())


def _youtube_subscription(name: str, *, sort: str = 'latest') -> str:
    import youtube_ctx
    late = _stop_if_late()
    if late:
        return late
    channels = youtube_ctx.find_channel(name)
    if not channels:
        return f'Не нашёл канал {name}.'
    if len(channels) > 1:
        names = ', '.join(_clip(c.get('name')) for c in channels[:4])
        return _open(
            'yt_channel', f'Нашёл несколько каналов: {names}. Какой?',
            choices=channels, pending={'sort': sort})
    channel = channels[0]
    videos = youtube_ctx.channel_videos(channel['id'])
    if not videos:
        return 'Не нашёл ролик'
    video = videos[0]
    phrase = cast_media.play_youtube_id(video['id'], video.get('title') or '', meta=video)
    if phrase.startswith('Включаю'):
        return f"Включаю последнее видео канала {_clip(channel.get('name'))}: {_clip(video.get('title'))}."
    return phrase


def _youtube_show_guest(show: str, guest: str, query: str) -> str:
    import youtube_ctx
    late = _stop_if_late()
    if late:
        return late
    channels = youtube_ctx.find_channel(show)
    if channels:
        channel = channels[0]
        videos = youtube_ctx.channel_videos(channel['id'])
        if guest:
            g = norm(guest)
            matched = [v for v in videos if g and g in norm(v.get('title') or '')]
        else:
            matched = list(videos)
        if matched:
            video = matched[0]
            return cast_media.play_youtube_id(video['id'], video.get('title') or '', meta=video, query=query or show)
    q = query or f'{show} {guest}'.strip()
    return _youtube_latest_query(q)


def _youtube_latest_query(query: str) -> str:
    import storage
    import youtube_ctx
    late = _stop_if_late()
    if late:
        return late
    try:
        limit = max(5, min(20, int(float(storage.get_setting('yt_search_max', '5') or 5)) * 3))
    except ValueError:
        limit = 15

    def _run():
        return cast_media._yt_search_entries(query, limit)

    try:
        entries = cast_media.yt_gated(_run, wait=15.0) or []
    except Exception:
        return 'Не нашёл ролик'
    try:
        max_min = int(float(storage.get_setting('yt_max_duration_min', '0') or 0))
    except ValueError:
        max_min = 0
    safe = (storage.get_setting('yt_safe_search', '1') or '1') != '0'
    rows = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        accepted = youtube_ctx.accept_entry(entry)
        if not accepted:
            accepted = cast_media._accept_youtube(entry, max_min, safe)
        if accepted:
            rows.append(accepted)
    if not rows:
        return 'Не нашёл ролик'
    rows.sort(key=lambda r: int(r.get('timestamp') or 0), reverse=True)
    video = rows[0]
    return cast_media.play_youtube_id(video['id'], video.get('title') or '', meta=video, query=query)


def _youtube_music(query: str) -> str:
    import youtube_ctx
    late = _stop_if_late()
    if late:
        return late
    artist = query
    if not artist:
        ctx = youtube_ctx.get_context()
        artist = ctx.get('channel_name') or ''
    if not artist:
        return 'Какого исполнителя включить?'
    # канал исполнителя
    channels = youtube_ctx.find_channel(artist)
    candidates = []
    if channels:
        candidates = youtube_ctx.channel_videos(channels[0]['id'])
    if not candidates:
        try:
            found = cast_media.youtube_find(f'{artist} official video')
            return cast_media.play_youtube_id(found['id'], found.get('title') or '', meta=found, query=artist)
        except Exception:
            return 'Не нашёл ролик'
    candidates.sort(key=lambda v: youtube_ctx.score_music_video(v.get('title') or ''), reverse=True)
    video = candidates[0]
    return cast_media.play_youtube_id(video['id'], video.get('title') or '', meta=video, query=artist)


def _torrent_add(args: dict) -> str:
    if _active():
        return 'Сначала ответьте на предыдущий вопрос: да, другой или нет.'
    title = args.get('title')
    if not isinstance(title, str) or not title.strip():
        return 'Какой фильм или сериал добавить?'
    kind = args.get('type') or 'film'
    if kind not in ('film', 'series'):
        return 'Тип должен быть фильм или сериал.'
    year = _int(args.get('year'))
    season = _int(args.get('season'))
    episode = _int(args.get('episode'))
    quality = str(args.get('quality') or '').strip()
    if quality and quality not in ('720', '1080', '720p', '1080p'):
        quality = ''
    quality = quality.replace('p', '')
    pending = {
        'title': _clip(title, 200), 'year': year, 'type': kind,
        'season': season, 'episode': episode, 'quality': quality, 'poster': '',
        'original': '',
    }
    looked = tmdb.lookup(pending['title'], year, kind)
    if looked.get('status') == 'many':
        choices = looked.get('choices') or []
        names = ', '.join(
            _clip(c.get('title')) + (f" {c['year']}" if c.get('year') else '') for c in choices)
        return _open('tmdb', f'Нашёл несколько: {names}. Какую?', choices=choices, pending=pending)
    if looked.get('status') == 'one':
        item = looked['item']
        pending['title'] = item.get('title') or pending['title']
        pending['original'] = item.get('original') or ''
        pending['year'] = item.get('year') or pending['year']
        pending['poster'] = item.get('poster') or ''
    return _search_offer(pending, relax=False)


def _search_offer(pending: dict, relax: bool) -> str:
    queries = [pending['title']]
    original = (pending.get('original') or '').strip()
    if original and norm(original) != norm(pending['title']):
        queries.append(original)
    year = pending.get('year')
    season = pending.get('season')
    episode = pending.get('episode')
    suffix = f' {year}' if year else ''
    if season and episode:
        suffix = f' S{int(season):02d}E{int(episode):02d}'
    elif season:
        suffix = f' S{int(season):02d}'
    found: list[dict] = []
    seen = set()
    try:
        for query in queries:
            for row in jackett.search((query + suffix).strip()):
                key = (row.get('title'), row.get('size'))
                if key in seen:
                    continue
                seen.add(key)
                found.append(row)
    except RuntimeError as exc:
        return str(exc)
    ctx = {
        'year': year, 'season': season, 'episode': episode,
        'quality': pending.get('quality') or '',
        'pack': bool(season) and not episode,
    }
    ranked = jackett.rank(found, ctx, jackett.config_from_settings(), relax=relax)
    if not ranked:
        if relax:
            _save(None)
            return 'Больше вариантов нет.'
        return _open('relax', 'Подходящих раздач не нашёл. Могу ослабить фильтры?', pending=pending, raw=found)
    for row in ranked:
        row['year'] = year
    return _open(
        'add', _offer(ranked[0], pending), items=ranked, index=0, pending=pending, raw=found)


def _torrent_list() -> str:
    try:
        rows = torrserver.list_torrents()
    except RuntimeError as exc:
        text = str(exc)
        return text if text == torrserver.NO_ADDRESS else torrserver.DOWN
    if not rows:
        return 'В торрсервере пусто.'
    names = [_speak_title(r.get('title') or 'без названия') for r in rows[:5]]
    more = len(rows) - len(names)
    text = 'В торрсервере: ' + ', '.join(names) + '.'
    if more > 0:
        text += f' Ещё {more}.'
    return text


def _matches(query: str, rows: list[dict]) -> list[dict]:
    q = norm(query)
    if not q:
        return []
    exact, soft = [], []
    titles = []
    for row in rows:
        title = row.get('title') or ''
        titles.append(title)
        nt = norm(title)
        if not nt:
            continue
        if q == nt or q in nt or nt in q:
            exact.append(row)
    if len(exact) == 1:
        return exact
    if len(exact) > 1:
        return exact[:4]
    close = difflib.get_close_matches(query, [t for t in titles if t], n=3, cutoff=0.55)
    for name in close:
        for row in rows:
            if row.get('title') == name and row not in soft:
                soft.append(row)
    return soft


def _torrent_remove(args: dict) -> str:
    if _active():
        return 'Сначала ответьте на предыдущий вопрос: да, другой или нет.'
    title = args.get('title')
    if not isinstance(title, str) or not title.strip():
        return 'Что удалить из торрсервера?'
    try:
        rows = torrserver.list_torrents()
    except RuntimeError as exc:
        return str(exc) if str(exc) == torrserver.NO_ADDRESS else torrserver.DOWN
    hits = _matches(title, rows)
    if not hits:
        return f'В торрсервере нет «{_clip(title)}».'
    if len(hits) > 1:
        names = ', '.join(_speak_title(h.get('title') or '') for h in hits)
        return _open('remove_pick', f'Нашёл несколько: {names}. Какую удалить?', hits=hits)
    name = _speak_title(hits[0].get('title') or '')
    return _open('remove', f'Удалить {name}? Да или нет.', hits=hits)


def _torrent_play(args: dict) -> str:
    if _active():
        return 'Сначала ответьте на предыдущий вопрос: да, другой или нет.'
    title = args.get('title')
    if not isinstance(title, str) or not title.strip():
        return 'Что поставить на телевизор?'
    season = _int(args.get('season'))
    episode = _int(args.get('episode'))
    try:
        rows = torrserver.list_torrents()
    except RuntimeError as exc:
        return str(exc) if str(exc) == torrserver.NO_ADDRESS else torrserver.DOWN
    hits = _matches(title, rows)
    if not hits:
        return f'В торрсервере нет «{_clip(title)}».'
    if len(hits) > 1:
        names = ', '.join(_speak_title(h.get('title') or '', season=season) for h in hits)
        return _open(
            'play_pick', f'Нашёл несколько: {names}. Какую включить?',
            hits=hits, season=season, episode=episode)
    return _play_hash(hits[0], season, episode)


def _play_hash(row: dict, season: int | None, episode: int | None) -> str:
    late = _stop_if_late()
    if late:
        return late
    file_hash = str(row.get('hash') or '')
    raw_title = row.get('raw_title') or row.get('title') or 'видео'
    title = _speak_title(raw_title, season=season if season is not None else _int(row.get('season')))
    try:
        info = torrserver.get_torrent(file_hash, wait=True)
        chosen = torrserver.pick_file(torrserver.file_rows(info), season, episode)
    except RuntimeError as exc:
        return str(exc) if str(exc) == torrserver.NO_ADDRESS else torrserver.DOWN
    if not chosen:
        rows = torrserver.file_rows(info)
        seasons = set()
        for item in rows:
            got_s, _got_e = torrserver.parse_episode(str(item.get('path') or ''))
            if got_s is not None:
                seasons.add(got_s)
        if episode is not None and seasons and (season is None or int(season) not in seasons):
            return 'Такой серии в раздаче нет'
        return 'Не нашёл подходящий видеофайл.'
    path = str(chosen.get('path') or raw_title)
    warn = torrserver.codec_warning(path, torrserver.probe_codecs(file_hash, chosen.get('id')))
    pending = {
        'hash': file_hash, 'id': chosen.get('id'), 'path': path,
        'title': title, 'raw_title': raw_title, 'season': season, 'episode': episode,
    }
    if warn:
        return _open('codec', warn, pending=pending)
    return _start_file(pending)


def _start_file(pending: dict) -> str:
    late = _stop_if_late()
    if late:
        return late
    try:
        url = torrserver.build_stream_url(pending['hash'], pending.get('id'), pending.get('path') or 'video.mp4')
    except RuntimeError as exc:
        return str(exc)
    mime = cast_media.mime_for(pending.get('path') or url)
    label = pending.get('title') or _speak_title(pending.get('raw_title') or 'видео', season=pending.get('season'))
    phrase = cast_media.play_url(url, mime, label)
    if phrase.startswith('Включаю'):
        got_s, got_e = torrserver.parse_episode(str(pending.get('path') or ''))
        torrserver.remember_play({
            'hash': pending['hash'],
            'title': pending.get('raw_title') or pending.get('title') or '',
            'season': pending.get('season') if pending.get('season') is not None else got_s,
            'episode': pending.get('episode') if pending.get('episode') is not None else got_e,
        })
    _save(None)
    return phrase


def _add_current(state: dict) -> str:
    items = state.get('items') or []
    index = int(state.get('index') or 0)
    if not items or not (0 <= index < len(items)):
        _save(None)
        return 'Больше вариантов нет.'
    item = items[index]
    pending = state.get('pending') or {}
    late = _stop_if_late()
    if late:
        return late
    try:
        added = torrserver.add_item(
            item, _clip(item.get('title') or pending.get('title') or 'торрент', 300),
            pending.get('poster') or '')
    except RuntimeError as exc:
        text = str(exc)
        if text == torrserver.NO_ADDRESS:
            return text
        return torrserver.ADD_FAIL if text != 'неверный пароль' else torrserver.DOWN
    file_hash = str((added or {}).get('hash') or '')
    raw_title = item.get('title') or pending.get('title') or 'торрент'
    title = _speak_title(
        raw_title, preferred=str(pending.get('title') or ''),
        year=pending.get('year'), season=pending.get('season'))
    question = 'Добавил. Включить на телевизоре?'
    return _open('play_after', question, pending={
        'hash': file_hash, 'title': title, 'raw_title': raw_title,
        'season': pending.get('season'), 'episode': pending.get('episode'),
    }, title_query=raw_title)


def _tv(args: dict) -> str:
    command = args.get('command')
    if command not in _TV:
        return 'Такая команда для телевизора не поддерживается.'
    value = args.get('value')
    if command == 'pause':
        return cast_media.pause()
    if command == 'resume':
        return cast_media.resume()
    if command == 'stop':
        return cast_media.stop()
    if command == 'status':
        return cast_media.now_playing()
    if command == 'mute':
        return cast_media.mute(True)
    if command == 'volume_up':
        return cast_media.volume(delta=10)
    if command == 'volume_down':
        return cast_media.volume(delta=-10)
    if command == 'volume_set':
        level = _int(value)
        if level is None or not 0 <= level <= 100:
            return 'Какая громкость на телевизоре, от 0 до 100?'
        return cast_media.volume(level=level)
    if command == 'seek':
        seconds = _int(value)
        if seconds is None:
            return 'На сколько перемотать?'
        return cast_media.seek(seconds, relative=True)
    if command == 'next_video':
        return _yt_neighbor('newer')
    if command == 'prev_video':
        return _yt_neighbor('older')
    return _next_episode()


def _yt_neighbor(direction: str) -> str:
    import youtube_ctx
    late = _stop_if_late()
    if late:
        return late
    video, err = youtube_ctx.neighbor_video(direction)
    if err:
        return err
    if video is None:
        return 'Не нашёл ролик'
    phrase = cast_media.play_youtube_id(video['id'], video.get('title') or '', meta=video)
    if not phrase.startswith('Включаю'):
        return phrase
    channel = video.get('channel') or youtube_ctx.get_context().get('channel_name') or 'канала'
    title = _clip(video.get('title'))
    if direction == 'newer':
        return f'Следующее видео {channel}: {title}.'
    return f'Предыдущее видео {channel}: {title}.'


def _next_episode() -> str:
    last = torrserver.last_play()
    if not last.get('hash'):
        return 'Не помню, что сейчас включено.'
    episode = _int(last.get('episode'))
    if episode is None:
        return 'Не понял номер серии.'
    return _play_hash(
        {'hash': last['hash'], 'title': last.get('title') or ''},
        _int(last.get('season')), episode + 1)


def handle_reply(text: str):
    """Короткий ответ в активном диалоге. None — диалога нет, фразу обрабатывают дальше."""
    state = _active()
    if not state:
        return None
    token = norm(text)
    if not token:
        return None
    if token in _NO or any(token == item or token.startswith(item + ' ') for item in ('нет', 'отмена', 'стоп')):
        if token in _NO or token.split()[0] in _NO:
            _save(None)
            return 'Хорошо, отменил.'
    kind = state.get('kind')
    if kind == 'add':
        return _reply_add(state, token)
    if kind == 'play_after':
        return _reply_play_after(state, token)
    if kind == 'relax':
        if token in _YES:
            return _search_offer(state.get('pending') or {}, relax=True)
        if token in _NO:
            _save(None)
            return 'Хорошо, отменил.'
        return _unknown(state)
    if kind == 'remove':
        if token in _YES or token == 'удали':
            return _do_remove((state.get('hits') or [None])[0])
        if token in _NO:
            _save(None)
            return 'Хорошо, отменил.'
        return _unknown(state)
    if kind in ('remove_pick', 'play_pick', 'tmdb', 'yt_channel'):
        return _reply_pick(state, token)
    if kind == 'codec':
        if token in _YES_PLAY or token in ('все равно', 'всё равно'):
            return _start_file(state.get('pending') or {})
        if token in _NO:
            _save(None)
            return 'Хорошо, не включаю.'
        return _unknown(state)
    _save(None)
    return None


def _reply_add(state: dict, token: str) -> str:
    items = state.get('items') or []
    index = int(state.get('index') or 0)
    if token in _YES:
        return _add_current(state)
    if token in _NEXT:
        index += 1
        if index >= len(items):
            _save(None)
            return 'Больше вариантов нет.'
        state['index'] = index
        state['repeats'] = 0
        state['question'] = _offer(items[index], state.get('pending') or {})
        _touch(state)
        return state['question']
    if token in _PREV:
        index = max(0, index - 1)
        state['index'] = index
        state['repeats'] = 0
        state['question'] = _offer(items[index], state.get('pending') or {})
        _touch(state)
        return state['question']
    if token in _NO:
        _save(None)
        return 'Хорошо, отменил.'
    return _unknown(state)


def _reply_play_after(state: dict, token: str) -> str:
    if token in _YES_PLAY:
        pending = state.get('pending') or {}
        if pending.get('hash'):
            return _play_hash(pending, _int(pending.get('season')), _int(pending.get('episode')))
        _save(None)
        return 'Добавил, но включить сразу не получилось.'
    if token in _NO:
        _save(None)
        return 'Хорошо, оставил в списке.'
    return _unknown(state)


def _reply_pick(state: dict, token: str) -> str:
    rows = state.get('hits') or state.get('choices') or []
    chosen = _choice(token, rows)
    if not chosen:
        return _unknown(state)
    kind = state.get('kind')
    if kind == 'tmdb':
        pending = dict(state.get('pending') or {})
        pending['title'] = chosen.get('title') or pending.get('title')
        pending['original'] = chosen.get('original') or ''
        pending['year'] = chosen.get('year') or pending.get('year')
        pending['poster'] = chosen.get('poster') or ''
        return _search_offer(pending, relax=False)
    if kind == 'remove_pick':
        name = _speak_title(chosen.get('title') or '')
        return _open('remove', f'Удалить {name}? Да или нет.', hits=[chosen])
    if kind == 'yt_channel':
        videos = __import__('youtube_ctx').channel_videos(chosen.get('id') or '')
        if not videos:
            _save(None)
            return 'Не нашёл ролик'
        video = videos[0]
        _save(None)
        phrase = cast_media.play_youtube_id(video['id'], video.get('title') or '', meta=video)
        if phrase.startswith('Включаю'):
            return (
                f"Включаю последнее видео канала {_clip(chosen.get('name'))}: "
                f"{_clip(video.get('title'))}."
            )
        return phrase
    return _play_hash(chosen, _int(state.get('season')), _int(state.get('episode')))


def _choice(token: str, rows: list[dict]):
    if not rows:
        return None
    ordinals = {
        '1': 0, 'первая': 0, 'первый': 0, 'первую': 0,
        '2': 1, 'вторая': 1, 'второй': 1, 'вторую': 1,
        '3': 2, 'третья': 2, 'третий': 2, 'третью': 2,
        '4': 3, 'четвертая': 3, 'четвертый': 3,
    }
    if token in ordinals and ordinals[token] < len(rows):
        return rows[ordinals[token]]
    for row in rows:
        title = norm(row.get('title') or row.get('name') or '')
        year = str(row.get('year') or '')
        if year and year in token:
            return row
        if title and (title in token or token in title):
            return row
    return None


def _do_remove(row: dict | None) -> str:
    if not row or not row.get('hash'):
        _save(None)
        return 'Не нашёл, что удалить.'
    name = _speak_title(row.get('title') or 'торрент')
    late = _stop_if_late()
    if late:
        return late
    try:
        torrserver.remove(str(row['hash']))
    except RuntimeError:
        _save(None)
        return 'Не получилось удалить.'
    _save(None)
    return f'Удалил {name}.'
