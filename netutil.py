"""Общие проверки локального адреса, секрет из .env и зонд своего IP.

Имя разрешается один раз и с таймаутом. Для http запрос уходит на этот IP.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import threading
from urllib.parse import urlparse, urlunparse


def probe_host() -> str:
    return (os.getenv('NET_PROBE_HOST', '') or '192.168.0.1').strip() or '192.168.0.1'


def local_ip() -> str:
    host = '127.0.0.1'
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(0.4)
        sock.connect((probe_host(), 9))
        host = sock.getsockname()[0]
    except OSError:
        pass
    finally:
        sock.close()
    return host


def _literal(host: str):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _private_ip(ip) -> bool:
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def resolve_ips(host: str, timeout: float = 2.0) -> list[str] | None:
    """IP имени. None — пустое имя, таймаут DNS или ошибка."""
    host = (host or '').strip().lower().rstrip('.')
    if not host:
        return None
    if host == 'localhost':
        return ['127.0.0.1']
    literal = _literal(host)
    if literal is not None:
        return [str(literal)]
    box: dict = {}

    def _run() -> None:
        try:
            box['infos'] = socket.getaddrinfo(host, None)
        except OSError as exc:
            box['err'] = exc

    worker = threading.Thread(target=_run, name='dns', daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive() or box.get('err') is not None:
        return None
    found: list[str] = []
    for info in box.get('infos') or []:
        try:
            found.append(str(ipaddress.ip_address(info[4][0])))
        except ValueError:
            return None
    return found or None


def ips_private(ips: list[str]) -> bool:
    if not ips:
        return False
    for raw in ips:
        ip = _literal(raw)
        if ip is None or not _private_ip(ip):
            return False
    return True


def host_is_private(host: str, timeout: float = 2.0) -> bool:
    ips = resolve_ips(host, timeout)
    return bool(ips) and ips_private(ips)


def prepare_private(url: str) -> tuple[str, dict]:
    """Адрес для запроса в локальную сеть.

    ValueError: empty | bad | public | unresolved.
    Для http имя заменяется на уже проверенный IP, исходное имя уходит в Host.
    """
    raw = (url or '').strip()
    if not raw:
        raise ValueError('empty')
    parsed = urlparse(raw)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username:
        raise ValueError('bad')
    host = parsed.hostname
    ips = resolve_ips(host)
    if ips is None:
        raise ValueError('unresolved')
    if not ips_private(ips):
        raise ValueError('public')
    if parsed.scheme != 'http' or _literal(host) is not None:
        return raw, {}
    ip = ips[0]
    netloc = f'[{ip}]' if ':' in ip else ip
    headers = {'Host': host}
    if parsed.port:
        netloc += f':{parsed.port}'
        headers['Host'] = f'{host}:{parsed.port}'
    return urlunparse(parsed._replace(netloc=netloc)), headers


def secret(key: str, env: str = '') -> str:
    names = {
        'tts_gcloud_key': ('TTS_GCLOUD_KEY', 'GOOGLE_TTS_API_KEY'),
        'tts_yandex_key': ('TTS_YANDEX_KEY', 'YANDEX_TTS_API_KEY'),
        'ha_token': ('HA_TOKEN',),
        'jk_api_key': ('JK_API_KEY',),
        'ts_pass': ('TS_PASS',),
        'tmdb_key': ('TMDB_KEY',),
    }.get(key, ((env,) if env else ()))
    for name in names:
        if not name:
            continue
        value = os.getenv(name, '').strip()
        if value:
            return value
    import storage
    return (storage.get_setting(key, '') or '').strip()
