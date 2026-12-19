"""Контекст YouTube: текущий ролик, канал по дате, избранные каналы."""
from __future__ import annotations

import difflib
import json
import os
import re
import threading
import time
from typing import Any, cast
from urllib.parse import quote_plus

import storage

_lock = threading.RLock()
_mem: dict[str, dict] = {}
_channel_cache: dict[str, tuple[float, list[dict]]] = {}
_rss_cache: dict[str, tuple[float, dict[str, int]]] = {}
_CHANNEL_CACHE_SEC = float(os.getenv('YT_CHANNEL_CACHE_SEC', str(8 * 3600)))
_RSS_CACHE_SEC = float(os.getenv('YT_RSS_CACHE_SEC', str(30 * 60)))

_NO_CTX = 'Не помню, какое видео на ютубе включено. Скажите, что включить.'
_NO_CHANNEL = 'Не понял, чей это канал.'
_NO_DATE = 'Не могу определить, какое видео следующее по дате.'
_RSS_ENTRY_RE = re.compile(r'<entry\b[^>]*>(.*?)</entry>', re.S | re.I)
_RSS_VID_RE = re.compile(r'<yt:videoId>\s*([^<]+?)\s*</yt:videoId>', re.I)
_RSS_PUB_RE = re.compile(r'<published>\s*([^<]+?)\s*</published>', re.I)


def _rss_dates_from_atom(data: bytes) -> dict[str, int]:
    """Даты роликов из Atom RSS YouTube без xml.etree (внешние сущности не разбираются)."""
    text = data.decode('utf-8', errors='replace')
    upper = text.upper()
    if '<!DOCTYPE' in upper or '<!ENTITY' in upper:
        return {}
    from datetime import datetime
    out: dict[str, int] = {}
    for block in _RSS_ENTRY_RE.findall(text):
        vid_m = _RSS_VID_RE.search(block)
        pub_m = _RSS_PUB_RE.search(block)
        if not vid_m or not pub_m:
            continue
        vid = vid_m.group(1).strip()
        published = pub_m.group(1).strip()
        if not vid or not published:
            continue
        try:
            ts = datetime.fromisoformat(published.replace('Z', '+00:00')).timestamp()
            out[vid] = int(ts)
        except (TypeError, ValueError):
            continue
    return out


def _int(value, default=None):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _device_key(device: str | None = None) -> str:
    import cast_media
    hint = (device or '').strip()
    found = cast_media.resolve_device(hint or None)
    if found and found.get('uuid'):
        return str(found['uuid'])
    return (storage.get_setting('media_cast_uuid', '') or '').strip() or 'default'


def _persist_enabled() -> bool:
    return (storage.get_setting('yt_context_persist', '1') or '1') != '0'


def _load_all() -> dict[str, dict]:
    if not _persist_enabled():
        return {}
    try:
        raw = json.loads(storage.get_setting('yt_context', '{}') or '{}')
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_all(data: dict[str, dict]) -> None:
    if not _persist_enabled():
        return
    storage.set_setting('yt_context', json.dumps(data, ensure_ascii=False))


def get_context(device: str | None = None) -> dict:
    key = _device_key(device)
    with _lock:
        if key in _mem:
            return dict(_mem[key])
        stored = _load_all().get(key) or {}
        if stored:
            _mem[key] = dict(stored)
            return dict(stored)
        return {}


def set_context(info: dict, device: str | None = None) -> None:
    key = _device_key(device or info.get('device'))
    row = {
        'video_id': str(info.get('video_id') or '').strip(),
        'title': str(info.get('title') or '').strip()[:200],
        'channel_id': str(info.get('channel_id') or '').strip(),
        'channel_name': str(info.get('channel_name') or info.get('channel') or '').strip()[:120],
        'query': str(info.get('query') or '').strip()[:200],
        'published_ts': _int(info.get('published_ts')),
        'published_accuracy': str(info.get('published_accuracy') or 'unknown'),
        'source': str(info.get('source') or 'pi3'),
        'started_at': float(info.get('started_at') or time.time()),
        'device': key,
        'interrupted': bool(info.get('interrupted')),
    }
    with _lock:
        _mem[key] = row
        all_rows = _load_all()
        all_rows[key] = row
        _save_all(all_rows)


def mark_interrupted(device: str | None = None) -> None:
    ctx = get_context(device)
    if not ctx.get('video_id'):
        return
    ctx['interrupted'] = True
    set_context(ctx, device)


def remember_play(video: dict, *, query: str = '', source: str = 'pi3', device: str | None = None) -> None:
    ts = video.get('timestamp')
    if ts is None and video.get('upload_date'):
        try:
            raw = str(video['upload_date'])
            if len(raw) >= 8 and raw[:8].isdigit():
                from datetime import datetime, timezone
                ts = int(datetime.strptime(raw[:8], '%Y%m%d').replace(tzinfo=timezone.utc).timestamp())
        except Exception:
            ts = None
    accuracy = 'exact' if ts is not None and video.get('published_accuracy') == 'exact' else (
        'approx' if ts is not None else 'unknown')
    if video.get('published_accuracy') in ('exact', 'approx', 'unknown'):
        accuracy = video['published_accuracy']
    set_context({
        'video_id': video.get('id') or video.get('video_id'),
        'title': video.get('title'),
        'channel_id': video.get('channel_id'),
        'channel_name': video.get('channel') or video.get('channel_name') or video.get('uploader'),
        'query': query,
        'published_ts': ts,
        'published_accuracy': accuracy,
        'source': source,
        'interrupted': False,
        'device': device,
    }, device)


def favorites() -> list[dict]:
    try:
        raw = json.loads(storage.get_setting('yt_favorite_channels', '[]') or '[]')
    except Exception:
        raw = []
    out = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if isinstance(item, str) and '|' in item:
            name, _, cid = item.partition('|')
            item = {'name': name.strip(), 'id': cid.strip()}
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '').strip()
        cid = str(item.get('id') or item.get('url') or item.get('channel_id') or '').strip()
        if name and cid:
            out.append({'name': name[:80], 'id': cid[:120]})
    return out


def _norm(text: str) -> str:
    t = (text or '').casefold().replace('ё', 'е')
    return re.sub(r'\s+', ' ', t).strip()


def match_favorites(name: str) -> list[dict]:
    q = _norm(name)
    if not q:
        return []
    rows = favorites()
    exact = [r for r in rows if _norm(r['name']) == q or q in _norm(r['name'])]
    if exact:
        return exact[:4]
    names = [r['name'] for r in rows]
    close = difflib.get_close_matches(name, names, n=3, cutoff=0.55)
    return [r for r in rows if r['name'] in close]


def search_channels(query: str, limit: int = 5) -> list[dict]:
    """Поиск каналов через yt-dlp (без аккаунта)."""
    import cast_media
    query = ' '.join((query or '').split())[:120]
    if not query:
        return []
    url = 'https://www.youtube.com/results?search_query=' + quote_plus(query) + '&sp=EgIQAg%253D%253D'

    def _run():
        opts: dict[str, object] = {
            'quiet': True, 'no_warnings': True, 'extract_flat': True,
            'skip_download': True, 'socket_timeout': 10, 'playlistend': limit,
            'cachedir': False,
        }
        import yt_subproc
        if yt_subproc.subprocess_enabled():
            return yt_subproc.ytdlp_extract(url, opts, timeout=15.0)
        import yt_dlp
        with yt_dlp.YoutubeDL(cast(Any, opts)) as ydl:
            info = ydl.extract_info(url, download=False) or {}
        return [e for e in (info.get('entries') or []) if isinstance(e, dict)]

    try:
        entries = cast_media.yt_gated(_run, wait=15.0) or []
    except Exception as exc:
        print(f'[YT] поиск каналов: {type(exc).__name__}')
        return []
    out = []
    for entry in entries:
        cid = str(entry.get('channel_id') or entry.get('id') or '').strip()
        name = str(entry.get('channel') or entry.get('title') or entry.get('uploader') or '').strip()
        if cid and name:
            out.append({'id': cid, 'name': name[:120]})
        if len(out) >= limit:
            break
    return out


def find_channel(name: str) -> list[dict]:
    hits = match_favorites(name)
    if hits:
        return hits
    return search_channels(name)


def _rss_dates(channel_id: str) -> dict[str, int]:
    cid = (channel_id or '').strip()
    if not cid:
        return {}
    with _lock:
        hit = _rss_cache.get(cid)
        if hit and time.monotonic() - hit[0] < _RSS_CACHE_SEC:
            return dict(hit[1])
    try:
        import yt_subproc
        if yt_subproc.subprocess_enabled():
            out = yt_subproc.rss_dates(cid, timeout=8.0)
        else:
            from urllib.request import HTTPSHandler, Request, build_opener
            url = f'https://www.youtube.com/feeds/videos.xml?channel_id={quote_plus(cid)}'
            if not url.startswith('https://www.youtube.com/'):
                return {}
            req = Request(url, headers={'User-Agent': 'gemini-pi3/4.4'})
            opener = build_opener(HTTPSHandler)
            with opener.open(req, timeout=8) as resp:
                data = resp.read(200_000)
            out = _rss_dates_from_atom(data)
    except Exception as exc:
        print(f'[YT] rss: {type(exc).__name__}')
        return {}
    with _lock:
        _rss_cache[cid] = (time.monotonic(), dict(out))
    return out


def _entry_ts(entry: dict) -> int | None:
    for key in ('timestamp', 'release_timestamp'):
        val = _int(entry.get(key))
        if val:
            return val
    raw = str(entry.get('upload_date') or '')
    if len(raw) >= 8 and raw[:8].isdigit():
        try:
            from datetime import datetime, timezone
            return int(datetime.strptime(raw[:8], '%Y%m%d').replace(tzinfo=timezone.utc).timestamp())
        except Exception:
            return None
    return None


def _is_short(entry: dict) -> bool:
    url = str(entry.get('url') or entry.get('webpage_url') or '')
    if '/shorts/' in url:
        return True
    try:
        dur = float(entry.get('duration') or 0)
    except (TypeError, ValueError):
        dur = 0
    return 0 < dur <= 60


def _is_live(entry: dict) -> bool:
    return str(entry.get('live_status') or '') in ('is_live', 'is_upcoming')


def accept_entry(entry: dict) -> dict | None:
    video_id = str(entry.get('id') or '').strip()
    if not video_id or video_id.startswith('ytsearch'):
        return None
    skip_shorts = (storage.get_setting('yt_skip_shorts', '1') or '1') != '0'
    skip_live = (storage.get_setting('yt_skip_live', '1') or '1') != '0'
    if skip_shorts and _is_short(entry):
        return None
    if skip_live and _is_live(entry):
        return None
    try:
        max_min = int(float(storage.get_setting('yt_max_duration_min', '0') or 0))
    except ValueError:
        max_min = 0
    if max_min > 0:
        try:
            if float(entry.get('duration') or 0) > max_min * 60:
                return None
        except (TypeError, ValueError):
            pass
    ts = _entry_ts(entry)
    return {
        'id': video_id,
        'title': str(entry.get('title') or video_id).strip()[:200],
        'channel_id': str(entry.get('channel_id') or '').strip(),
        'channel': str(entry.get('channel') or entry.get('uploader') or '').strip()[:120],
        'duration': entry.get('duration'),
        'live_status': entry.get('live_status'),
        'timestamp': ts,
        'published_accuracy': 'exact' if entry.get('_rss') else ('approx' if ts else 'unknown'),
    }


def channel_videos(channel_id: str, limit: int | None = None) -> list[dict]:
    import cast_media
    cid = (channel_id or '').strip()
    if not cid:
        return []
    try:
        size = int(float(storage.get_setting('yt_channel_list_size', '50') or 50))
    except ValueError:
        size = 50
    size = max(5, min(100, limit or size))
    with _lock:
        hit = _channel_cache.get(cid)
        if hit and time.monotonic() - hit[0] < _CHANNEL_CACHE_SEC and len(hit[1]) >= min(size, len(hit[1])):
            return list(hit[1][:size])

    def _run():
        url = f'https://www.youtube.com/channel/{cid}/videos'
        opts: dict[str, object] = {
            'quiet': True, 'no_warnings': True, 'extract_flat': True,
            'skip_download': True, 'socket_timeout': 10, 'playlistend': size,
            'extractor_args': {'youtubetab': {'approximate_date': ['']}},
            'cachedir': False,
        }
        import yt_subproc
        if yt_subproc.subprocess_enabled():
            return yt_subproc.ytdlp_extract(url, opts, timeout=15.0)
        import yt_dlp
        with yt_dlp.YoutubeDL(cast(Any, opts)) as ydl:
            info = ydl.extract_info(url, download=False) or {}
        return [e for e in (info.get('entries') or []) if isinstance(e, dict)]

    try:
        entries = cast_media.yt_gated(_run, wait=15.0) or []
    except Exception as exc:
        print(f'[YT] список канала: {type(exc).__name__}')
        return []
    rss = _rss_dates(cid)
    out = []
    for entry in entries:
        if rss.get(entry.get('id')):
            entry = dict(entry)
            entry['timestamp'] = rss[entry['id']]
            entry['_rss'] = True
        row = accept_entry(entry)
        if row:
            if not row.get('channel_id'):
                row['channel_id'] = cid
            out.append(row)
    with _lock:
        _channel_cache[cid] = (time.monotonic(), out)
    return list(out[:size])


def pick_neighbor(videos: list[dict], video_id: str, published_ts: int | None, direction: str) -> dict | None:
    """videos: новые → старые. newer = индекс меньше, older = индекс больше."""
    if not videos:
        return None
    ids = [v.get('id') for v in videos]
    idx = ids.index(video_id) if video_id in ids else -1
    if idx < 0 and published_ts is not None:
        idx = 0
        for i, row in enumerate(videos):
            ts = row.get('timestamp')
            if ts is None:
                continue
            if ts <= published_ts:
                idx = i
                break
            idx = i + 1
        # вставили «между»; для newer берём idx-1, для older — idx
        if direction == 'newer':
            return videos[idx - 1] if idx > 0 else None
        return videos[idx] if 0 <= idx < len(videos) else None
    if idx < 0:
        return None
    if direction == 'newer':
        return videos[idx - 1] if idx > 0 else None
    return videos[idx + 1] if idx + 1 < len(videos) else None


def enrich_from_details(video_id: str) -> dict:
    import cast_media
    try:
        details = cast_media.yt_gated(lambda: cast_media._yt_details(video_id), wait=12.0) or {}
    except Exception as exc:
        print(f'[YT] детали: {type(exc).__name__}')
        return {}
    ts = _entry_ts(details)
    return {
        'id': video_id,
        'title': str(details.get('title') or '').strip(),
        'channel_id': str(details.get('channel_id') or '').strip(),
        'channel': str(details.get('channel') or details.get('uploader') or '').strip(),
        'timestamp': ts,
        'published_accuracy': 'exact' if ts is not None else 'unknown',
        'duration': details.get('duration'),
        'live_status': details.get('live_status'),
    }


def resolve_current(device: str | None = None) -> tuple[dict | None, str | None]:
    """Вернуть (контекст/ролик, ошибка-фраза)."""
    import cast_media
    ctx = get_context(device)
    live_id = cast_media.youtube_content_id()
    if live_id and live_id != ctx.get('video_id'):
        details = enrich_from_details(live_id)
        if details.get('id'):
            remember_play(details, source='external', device=device)
            ctx = get_context(device)
    if not ctx.get('video_id'):
        return None, _NO_CTX
    if ctx.get('interrupted') and not live_id:
        # торрент прервал, но без слова «ютуб» — пусть вызывающий решает
        pass
    if not ctx.get('channel_id') or ctx.get('published_ts') is None:
        details = enrich_from_details(ctx['video_id'])
        if details.get('channel_id'):
            ctx['channel_id'] = details['channel_id']
            ctx['channel_name'] = details.get('channel') or ctx.get('channel_name')
        if details.get('timestamp') is not None:
            ctx['published_ts'] = details['timestamp']
            ctx['published_accuracy'] = details.get('published_accuracy') or 'exact'
        if details.get('title'):
            ctx['title'] = details['title']
        set_context(ctx, device)
    if not ctx.get('channel_id'):
        return None, _NO_CHANNEL
    if ctx.get('published_ts') is None and ctx.get('published_accuracy') == 'unknown':
        # ещё раз — если даты нет
        details = enrich_from_details(ctx['video_id'])
        if details.get('timestamp') is not None:
            ctx['published_ts'] = details['timestamp']
            ctx['published_accuracy'] = 'exact'
            set_context(ctx, device)
        else:
            print('[YT] дата ролика неизвестна')
            return None, _NO_DATE
    return ctx, None


def neighbor_video(direction: str, device: str | None = None) -> tuple[dict | None, str]:
    ctx, err = resolve_current(device)
    if err:
        return None, err
    if ctx is None:
        return None, _NO_CTX
    videos = channel_videos(ctx['channel_id'])
    if not videos:
        return None, 'Не нашёл ролик'
    # отфильтровать текущего, если он short/live — соседи уже без них
    picked = pick_neighbor(videos, ctx['video_id'], ctx.get('published_ts'), direction)
    channel = ctx.get('channel_name') or 'канала'
    if not picked:
        if direction == 'newer':
            return None, f'Новее у автора {channel} ничего нет.'
        return None, f'Старее у автора {channel} ничего нет.'
    return picked, ''


def music_exclude_tokens() -> list[str]:
    raw = storage.get_setting('yt_music_exclude', 'lyrics,live,reaction,cover,karaoke') or ''
    return [x.strip().casefold() for x in raw.split(',') if x.strip()]


def score_music_video(title: str) -> int:
    t = (title or '').casefold()
    score = 0
    for word in ('official video', 'music video', 'официальный клип', 'клип'):
        if word in t:
            score += 20
    for bad in music_exclude_tokens():
        if bad and bad in t:
            score -= 30
    return score

