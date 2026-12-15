"""Изолированный worker для yt-dlp и RSS (подпроцесс, nice, без кэша на SD)."""
from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus
from urllib.request import Request, urlopen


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
    with yt_dlp.YoutubeDL(opts) as ydl:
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
    req = Request(url, headers={'User-Agent': 'gemini-pi3/4.4'})
    with urlopen(req, timeout=timeout) as resp:
        data = resp.read(200_000)
    root = ET.fromstring(data)
    ns = {'atom': 'http://www.w3.org/2005/Atom', 'yt': 'http://www.youtube.com/xml/schemas/2015'}
    out: dict[str, int] = {}
    from datetime import datetime
    for entry in root.findall('atom:entry', ns):
        vid = entry.findtext('yt:videoId', default='', namespaces=ns) or ''
        published = entry.findtext('atom:published', default='', namespaces=ns) or ''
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