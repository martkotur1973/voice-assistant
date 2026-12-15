#!/usr/bin/env python3
"""Диагностика: что LMS отдаёт по TIDAL/mixes. Запуск на Pi в LAN с LMS."""
import json, os
import requests

LMS = os.getenv('LMS_URL', '').rstrip('/')

def post(pid, *cmd):
    r = requests.post(LMS + '/jsonrpc.js', timeout=15,
                      json={'id': 1, 'method': 'slim.request', 'params': [pid, list(cmd)]})
    r.raise_for_status()
    return r.json().get('result', {})

def main():
    if not LMS:
        print('Задайте LMS_URL в окружении')
        return 2
    print('LMS', LMS)
    players = post('', 'players', 0, 20).get('players_loop') or []
    print('players', [(p.get('name'), p.get('playerid')) for p in players])
    pid = players[0]['playerid'] if players else ''
    tags = ['tidal', 'TIDALExtrasmix', 'favorites']
    for tag in tags:
        for extra in [['want_url:1'], ['menu:home_heroes_mix', 'want_url:1'], ['menu:1', 'want_url:1']]:
            cmd = [tag, 'items', 0, 15] + extra
            try:
                res = post(pid, *cmd)
            except Exception as e:
                print('FAIL', cmd, e)
                continue
            loop = res.get('item_loop') or res.get('items_loop') or []
            print('OK', cmd, 'n=', len(loop), 'keys', list(res.keys())[:8])
            for it in loop[:5]:
                print('   ', json.dumps(it, ensure_ascii=False)[:400])
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
