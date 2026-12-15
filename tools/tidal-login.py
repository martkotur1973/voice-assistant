#!/usr/bin/env python3
"""Вход в TIDAL и сохранение tidal-session.json для ассистента.

Запуск на Pi от пользователя службы (не root — файл сессии должен быть ему доступен):
  sudo -u assistant /opt/gemini-assistant/venv/bin/python /opt/gemini-assistant/tools/tidal-login.py
Ключи:
  --fresh   не пытаться использовать старый файл, сразу новый вход
  --pkce    вход PKCE (нужно вставить URL из адресной строки после входа;
            даёт Hi-Res). По умолчанию — вход по ссылке/коду устройства.
  --check   только проверить текущий файл

Файл: /var/lib/gemini-assistant/tidal-session.json (или TIDAL_SESSION_FILE).
Служба ассистента подхватывает новый файл сама, перезапуск не нужен.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


def _save(session, path: Path) -> None:
    data = {
        'token_type': {'data': session.token_type},
        'session_id': {'data': session.session_id},
        'access_token': {'data': session.access_token},
        'refresh_token': {'data': session.refresh_token},
        'is_pkce': {'data': bool(getattr(session, 'is_pkce', False))},
    }
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data), encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _try_existing(tidalapi, path: Path):
    if not path.is_file():
        return None, 'файла нет'
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        g = lambda k: (raw.get(k) or {}).get('data') if isinstance(raw.get(k), dict) else raw.get(k)
        s = tidalapi.Session()
        is_pkce = bool(g('is_pkce'))
        ok = False
        try:
            ok = s.load_oauth_session(g('token_type') or 'Bearer', g('access_token') or '',
                                      g('refresh_token'), None, is_pkce)
        except Exception:
            ok = False
        if not ok and g('refresh_token'):
            s.is_pkce = is_pkce
            if s.token_refresh(g('refresh_token')):
                ok = s.load_oauth_session(s.token_type, s.access_token, g('refresh_token'), None, is_pkce)
        if ok and s.check_login():
            return s, ''
        return None, 'TIDAL не принял токены'
    except Exception as exc:
        return None, f'{type(exc).__name__}: {exc}'


def main(argv: list[str]) -> int:
    try:
        import tidalapi
    except ImportError:
        print('Пакет tidalapi не установлен. В venv: pip install -U "tidalapi>=0.8,<1"', file=sys.stderr)
        return 1
    print(f'tidalapi {getattr(tidalapi, "__version__", "?")}')

    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        print('Запустите от пользователя assistant, не от root '
              '(sudo -u assistant …). Иначе файл сессии останется недоступен службе.',
              file=sys.stderr)
        return 1
    path = Path(os.getenv('TIDAL_SESSION_FILE', '/var/lib/gemini-assistant/tidal-session.json'))
    path.parent.mkdir(parents=True, exist_ok=True)
    print(f'Файл сессии: {path}')

    session = None
    if '--fresh' not in argv:
        session, err = _try_existing(tidalapi, path)
        if session is not None:
            print('Текущая сессия рабочая.')
            _save(session, path)  # записать обновлённый токен
        else:
            print(f'Текущая сессия не подходит: {err}')
    if '--check' in argv:
        return 0 if session is not None else 3

    if session is None:
        if path.is_file():
            backup = path.with_name(f'{path.name}.bad-{time.strftime("%Y%m%d-%H%M%S")}')
            path.replace(backup)
            print(f'Старый файл сохранён как {backup}')
        session = tidalapi.Session()
        try:
            if '--pkce' in argv:
                print('\nPKCE: откройте ссылку, войдите, затем СКОПИРУЙТЕ ПОЛНЫЙ URL из адресной строки\n'
                      '(страница «Oops/Not found» — это нормально) и вставьте его сюда.\n')
                session.login_pkce()
            else:
                print('\nОткройте ссылку ниже в браузере и подтвердите вход (ожидание до 5 минут):\n')
                session.login_oauth_simple()
        except Exception as exc:
            print(f'Вход не удался: {type(exc).__name__}: {exc}', file=sys.stderr)
            print('Если ошибка про client_id / invalid_client — обновите tidalapi: '
                  'pip install -U "tidalapi>=0.8,<1"', file=sys.stderr)
            return 2
        if not session.check_login():
            print('Вход не подтверждён.', file=sys.stderr)
            return 3
        _save(session, path)

    user = getattr(session, 'user', None)
    print(f'OK: вход выполнен (user_id={getattr(user, "id", None)}, pkce={getattr(session, "is_pkce", False)}).')
    try:
        page = session.mixes()
        names = []
        for cat in getattr(page, 'categories', None) or []:
            for it in getattr(cat, 'items', None) or []:
                t = getattr(it, 'title', None)
                if t:
                    names.append(f'{t} [{getattr(it, "id", "")}]')
        print('Ваши миксы:', '; '.join(names[:10]) or '(не найдены)')
    except Exception as exc:
        print(f'Предупреждение при чтении миксов: {exc}')
    print('\nДальше: веб-страница → «Загрузить из TIDAL (плейлисты + mixes)». Проверка: /api/tidal/status')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
