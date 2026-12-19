"""Изолированный worker для yt-dlp и RSS (подпроцесс, nice, без кэша на SD)."""
from __future__ import annotations

import json
import re
import sys
from typing import Any, cast
from urllib.parse import quote_plus
from urllib.request import HTTPSHandler, Request, build_opener

_RSS_ENTRY_RE = re.compile(r'<entry\b[^>]*>(.*?)</entry>', re.S | re.I)
_RSS_VID_RE = re.compile(r'<yt:videoId>\s*([^<]+?)\s*</yt:videoId>', re.I)
_RSS_PUB_RE = re.compile(r'<published>\s*([^<]+?)\s*</published>', re.I)


def _nice():
    try:
        import os
        os.nice(10)
    except OSError:
        pass


def _ytdlp(url: str, opts: dict) -> dict:
    import yt_dlp
    opts = dict(opts)
    opts.setdefault('cachedir', False)
    with yt_dlp.YoutubeDL(cast(Any, opts)) as ydl:
        info = ydl.extract_info(url, download=False) or {}
    if isinstance(info, dict) and info.get('entries') is not None:
        entries = [e for e in (info.get('entries') or []) if isinstance(e, dict)]
        return {'entries': entries, 'info': None}
    return {'entries': None, 'info': info if isinstance(info, dict) else {}}


def _rss(channel_id: str, timeout: float) -> dict[str, int]:
    cid = (channel_id or '').strip()
    if not cid:
        return {}
    url = f'https://www.youtube.com/feeds/videos.xml?channel_id={quote_plus(cid)}'
    if not url.startswith('https://www.youtube.com/'):
        return {}
    req = Request(url, headers={'User-Agent': 'gemini-pi3/4.4'})
    opener = build_opener(HTTPSHandler)
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(200_000)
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


def main() -> None:
    raw = sys.stdin.read()
    req = json.loads(raw or '{}')
    kind = req.get('kind')
    try:
        if kind == 'ytdlp':
            result = _ytdlp(str(req.get('url') or ''), dict(req.get('opts') or {}))
            print(json.dumps({'ok': True, **result}, ensure_ascii=False))
            return
        if kind == 'rss':
            dates = _rss(str(req.get('channel_id') or ''), float(req.get('timeout') or 8))
            print(json.dumps({'ok': True, 'dates': dates}, ensure_ascii=False))
            return
        print(json.dumps({'ok': False, 'error': f'unknown kind: {kind!r}'}))
        sys.exit(2)
    except Exception as exc:
        print(json.dumps({'ok': False, 'error': f'{type(exc).__name__}: {exc}'}))
        sys.exit(1)


if __name__ == '__main__':
    _nice()
    main()