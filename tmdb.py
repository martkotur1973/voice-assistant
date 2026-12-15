"""Необязательное уточнение названия через TMDB. Без ключа шаг пропускается."""
from __future__ import annotations

import storage


def _key() -> str:
    import netutil
    return netutil.secret('tmdb_key', 'TMDB_KEY')


def _lang() -> str:
    lang = (storage.get_setting('tmdb_lang', 'ru-RU') or 'ru-RU').strip()
    return lang or 'ru-RU'


def lookup(title: str, year: int | None = None, kind: str = 'film') -> dict:
    """skip | one | many. Сеть только при заданном ключе."""
    key = _key()
    title = ' '.join((title or '').split())[:200]
    if not key or not title:
        return {'status': 'skip'}
    import requests
    path = 'tv' if kind == 'series' else 'movie'
    params = {'api_key': key, 'query': title, 'language': _lang()}
    if year:
        params['year' if kind != 'series' else 'first_air_date_year'] = int(year)
    try:
        response = requests.get(
            f'https://api.themoviedb.org/3/search/{path}',
            params=params, timeout=(3, 10), allow_redirects=False)
        if response.status_code in (401, 403):
            print('[WEB] TMDB: ошибка ключа')
            return {'status': 'skip'}
        if response.status_code != 200:
            print(f'[WEB] TMDB: {response.status_code}')
            return {'status': 'skip'}
        payload = response.json()
    except Exception as exc:
        print(f'[WEB] TMDB: {type(exc).__name__}')
        return {'status': 'skip'}
    rows = payload.get('results') if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        return {'status': 'skip'}
    choices = []
    for row in rows[:5]:
        if not isinstance(row, dict):
            continue
        name = row.get('title') or row.get('name') or ''
        original = row.get('original_title') or row.get('original_name') or ''
        date = str(row.get('release_date') or row.get('first_air_date') or '')
        got_year = int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None
        poster = row.get('poster_path') or ''
        if poster and str(poster).startswith('/'):
            poster = 'https://image.tmdb.org/t/p/w300' + str(poster)
        try:
            pop = float(row.get('popularity') or 0)
        except (TypeError, ValueError):
            pop = 0.0
        choices.append({
            'title': ' '.join(str(name).split())[:120],
            'original': ' '.join(str(original).split())[:120],
            'year': got_year,
            'poster': poster if isinstance(poster, str) else '',
            'popularity': pop,
        })
    choices = [c for c in choices if c['title']]
    if not choices:
        return {'status': 'skip'}
    if year:
        exact = [c for c in choices if c['year'] and abs(int(c['year']) - int(year)) <= 1]
        if len(exact) == 1:
            return {'status': 'one', 'item': exact[0]}
    if len(choices) == 1:
        return {'status': 'one', 'item': choices[0]}
    top = choices[0]['popularity'] or 1.0
    close = [c for c in choices if c['popularity'] >= 0.6 * top]
    if len(close) == 1:
        return {'status': 'one', 'item': close[0]}
    return {'status': 'many', 'choices': close[:4]}
