"""Клиент MCP RAG pi4 для Gemini pi3 (stdlib, без пакета mcp)."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlparse

UNAVAILABLE = 'Поиск по документам сейчас недоступен'
_COLLECTION_RE = re.compile(r'^[a-z0-9][a-z0-9-]{1,31}$')
_MARKERS = ('<<<RAG_DATA>>>', '<<<END_RAG_DATA>>>')
_LINE_BREAKS = ('\r', '\n', '\u2028', '\u2029')
_MAX_BODY = 64 * 1024
_HTTP_TIMEOUT = 3.0
_DNS_TIMEOUT = 2.0


@dataclass(frozen=True)
class McpTarget:
    connect_ip: str
    host_header: str
    port: int
    path: str


@dataclass(frozen=True)
class RagHit:
    text: str
    collection: str
    file: str
    section: str
    page: str


class RagError(Exception):
    """Отказ клиента без деталей для пользователя."""

    def __init__(self, kind: str = 'error', http_status: int | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.http_status = http_status


def _private_ipv4(ip: ipaddress.IPv4Address) -> bool:
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def _resolve_ipv4(host: str, timeout: float = _DNS_TIMEOUT) -> list[str] | None:
    host = (host or '').strip().lower().rstrip('.')
    if not host or '%' in host:
        return None
    if host == 'localhost':
        return ['127.0.0.1']
    try:
        lit = ipaddress.ip_address(host)
    except ValueError:
        lit = None
    if lit is not None:
        if isinstance(lit, ipaddress.IPv6Address):
            return None
        return [str(lit)]
    box: dict[str, Any] = {}

    def _run() -> None:
        try:
            box['infos'] = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        except OSError as exc:
            box['err'] = exc

    worker = threading.Thread(target=_run, name='rag-dns', daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive() or box.get('err') is not None:
        return None
    found: list[str] = []
    for info in box.get('infos') or []:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except (ValueError, IndexError, TypeError):
            return None
        if not isinstance(ip, ipaddress.IPv4Address):
            continue
        found.append(str(ip))
    return found or None


def validate_mcp_url(url: str, *, expect_path: str = '/mcp') -> McpTarget:
    """Проверка URL MCP/health. ValueError при отказе (сокет не открывать)."""
    raw = url or ''
    if any(ch.isspace() for ch in raw) or len(raw) > 300:
        raise ValueError('bad')
    raw = raw.strip()
    if not raw:
        raise ValueError('empty')
    parsed = urlparse(raw)
    if parsed.scheme != 'http':
        raise ValueError('bad')
    if parsed.username is not None or parsed.password is not None:
        raise ValueError('bad')
    # urlparse может оставить userinfo в netloc как user@host
    if '@' in (parsed.netloc or ''):
        raise ValueError('bad')
    if parsed.query or parsed.fragment:
        raise ValueError('bad')
    host = parsed.hostname
    if not host or '%' in host:
        raise ValueError('bad')
    try:
        lit = ipaddress.ip_address(host)
        if isinstance(lit, ipaddress.IPv6Address):
            raise ValueError('bad')
    except ValueError as exc:
        if str(exc) == 'bad':
            raise
    if parsed.port is None:
        raise ValueError('bad')
    port = int(parsed.port)
    if not (1 <= port <= 65535):
        raise ValueError('bad')
    path = unquote(parsed.path or '')
    if path != expect_path:
        raise ValueError('bad')
    if '.' in path.split('/') or '..' in path.split('/'):
        raise ValueError('bad')
    ips = _resolve_ipv4(host)
    if ips is None:
        raise ValueError('unresolved')
    for item in ips:
        ip = ipaddress.ip_address(item)
        if not isinstance(ip, ipaddress.IPv4Address) or not _private_ipv4(ip):
            raise ValueError('public')
    connect_ip = ips[0]
    host_header = f'{host}:{port}'
    return McpTarget(connect_ip=connect_ip, host_header=host_header, port=port, path=path)


def health_url_from_mcp(mcp_url: str) -> str:
    target = validate_mcp_url(mcp_url, expect_path='/mcp')
    # Собираем URL с тем же хостом (из Host без порта если стандарт — но порт обязателен)
    host = target.host_header.rsplit(':', 1)[0]
    return f'http://{host}:{target.port}/health'


def rag_token() -> str | None:
    """Токен только из os.environ['RAG_TOKEN']. None — токена нет."""
    if 'RAG_TOKEN' not in os.environ:
        return None
    value = os.environ['RAG_TOKEN'].strip()
    if not value:
        return None
    if any(ch.isspace() for ch in value):
        return None
    return value


def client_enabled() -> bool:
    flag = (os.environ.get('RAG_ENABLED', '') or '').strip().lower()
    if flag not in ('1', 'true', 'yes', 'on'):
        return False
    url = (os.environ.get('RAG_MCP_URL', '') or '').strip()
    if not url:
        return False
    try:
        validate_mcp_url(url, expect_path='/mcp')
    except ValueError:
        return False
    return rag_token() is not None


def sanitize_field(value: str, *, max_text: int | None = None) -> str:
    text = value if isinstance(value, str) else ''
    for marker in _MARKERS:
        if marker in text:
            text = text.replace(marker, ' ' * len(marker))
    for br in _LINE_BREAKS:
        text = text.replace(br, ' ')
    if max_text is not None and len(text) > max_text:
        text = text[: max_text - 1] + '…'
    return text


def _normalize_query(query: str) -> str:
    text = unicodedata.normalize('NFC', (query or '').strip())
    if not (1 <= len(text) <= 512):
        raise RagError('bad_query')
    return text


def _parse_top_k(raw: Any) -> int:
    if raw is None:
        return 3
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise RagError('bad_top_k')
    if not (1 <= raw <= 10):
        raise RagError('bad_top_k')
    return raw


def _parse_collection(raw: Any) -> str | None:
    if raw is None or raw == '':
        return None
    if not isinstance(raw, str) or not _COLLECTION_RE.fullmatch(raw):
        raise RagError('bad_collection')
    return raw


def _budget_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise RagError('timeout')
    return left


def _http_exchange(
    method: str,
    target: McpTarget,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = _HTTP_TIMEOUT,
) -> tuple[int, bytes]:
    hdrs = dict(headers or {})
    hdrs['Host'] = target.host_header
    hdrs.setdefault('Connection', 'close')
    if body is not None:
        hdrs['Content-Length'] = str(len(body))
    # Один monotonic-бюджет на connect/send/recv после DNS (SPEC §4.3 / §5.3).
    deadline = time.monotonic() + timeout
    try:
        sock = socket.create_connection(
            (target.connect_ip, target.port), timeout=_budget_left(deadline),
        )
    except socket.timeout as exc:
        raise RagError('timeout') from exc
    try:
        sock.settimeout(_budget_left(deadline))
        lines = [f'{method} {target.path} HTTP/1.1']
        for key, value in hdrs.items():
            lines.append(f'{key}: {value}')
        lines.append('')
        lines.append('')
        payload = '\r\n'.join(lines[:-1]).encode('ascii') + b'\r\n'
        if body:
            payload += body
        try:
            sock.sendall(payload)
        except socket.timeout as exc:
            raise RagError('timeout') from exc
        chunks: list[bytes] = []
        total = 0
        while total < _MAX_BODY + 4096:
            try:
                sock.settimeout(_budget_left(deadline))
                part = sock.recv(4096)
            except socket.timeout as exc:
                raise RagError('timeout') from exc
            if not part:
                break
            chunks.append(part)
            total += len(part)
            if total > _MAX_BODY + 8192:
                break
        raw = b''.join(chunks)
    finally:
        try:
            sock.close()
        except OSError:
            pass
    if b'\r\n\r\n' not in raw:
        raise RagError('bad_response')
    head, rest = raw.split(b'\r\n\r\n', 1)
    head_lines = head.split(b'\r\n')
    if not head_lines:
        raise RagError('bad_response')
    status_line = head_lines[0].decode('latin-1', errors='replace')
    parts = status_line.split(' ', 2)
    if len(parts) < 2 or not parts[1].isdigit():
        raise RagError('bad_response')
    status = int(parts[1])
    if status in (301, 302, 303, 307, 308):
        raise RagError('redirect', http_status=status)
    resp_headers: dict[str, str] = {}
    for line in head_lines[1:]:
        if b':' not in line:
            continue
        k, v = line.split(b':', 1)
        resp_headers[k.decode('latin-1').strip().lower()] = v.decode('latin-1').strip()
    if resp_headers.get('transfer-encoding', '').lower() == 'chunked':
        raise RagError('bad_response', http_status=status)
    length = resp_headers.get('content-length')
    if length is not None and length.isdigit():
        need = int(length)
        if need > _MAX_BODY:
            raise RagError('too_large', http_status=status)
        body_out = rest[:need]
    else:
        body_out = rest[:_MAX_BODY + 1]
    if len(body_out) > _MAX_BODY:
        raise RagError('too_large', http_status=status)
    return status, body_out


def _rpc_post(mcp_url: str, payload: dict[str, Any], token: str) -> dict[str, Any]:
    target = validate_mcp_url(mcp_url, expect_path='/mcp')
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(body) > _MAX_BODY:
        raise RagError('too_large')
    status, raw = _http_exchange(
        'POST',
        target,
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        },
        body=body,
    )
    if status != 200:
        raise RagError('http', http_status=status)
    if raw.lstrip().startswith(b'event:'):
        raise RagError('sse')
    try:
        data = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RagError('bad_json') from exc
    if not isinstance(data, dict):
        raise RagError('bad_json')
    if data.get('id') != payload.get('id'):
        raise RagError('bad_id')
    if 'error' in data:
        raise RagError('rpc_error', http_status=status)
    result = data.get('result')
    if not isinstance(result, dict):
        raise RagError('bad_result')
    if result.get('isError') is True:
        raise RagError('tool_error', http_status=status)
    return result


@dataclass(frozen=True)
class SearchOutcome:
    hits: list[RagHit]
    skipped: list[dict[str, str]]


def search(query: str, *, collection: Any = None, top_k: Any = None) -> SearchOutcome | None:
    """Успех — SearchOutcome (hits может быть пустым). None — неудача (фраза UNAVAILABLE)."""
    if not client_enabled():
        return None
    try:
        q = _normalize_query(query)
        k = _parse_top_k(top_k)
        coll = _parse_collection(collection)
        token = rag_token()
        url = (os.environ.get('RAG_MCP_URL', '') or '').strip()
        if token is None:
            return None
        args: dict[str, Any] = {'query': q, 'top_k': k}
        if coll is not None:
            args['collection'] = coll
        result = _rpc_post(
            url,
            {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'tools/call',
                'params': {'name': 'search', 'arguments': args},
            },
            token,
        )
        structured = result.get('structuredContent')
        if not isinstance(structured, dict):
            return None
        results = structured.get('results')
        if not isinstance(results, list):
            return None
        hits: list[RagHit] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            text = item.get('text')
            if not isinstance(text, str):
                continue
            source = item.get('source')
            file_s = section_s = page_s = ''
            if isinstance(source, dict):
                file_raw = source.get('file')
                section_raw = source.get('section')
                page_raw = source.get('page')
                if isinstance(file_raw, str):
                    file_s = file_raw
                if isinstance(section_raw, str):
                    section_s = section_raw
                if isinstance(page_raw, int) and not isinstance(page_raw, bool):
                    page_s = str(page_raw)
            coll_raw = item.get('collection')
            coll_s = coll_raw if isinstance(coll_raw, str) else ''
            hits.append(
                RagHit(
                    text=sanitize_field(text, max_text=1500),
                    collection=sanitize_field(coll_s),
                    file=sanitize_field(file_s),
                    section=sanitize_field(section_s),
                    page=sanitize_field(page_s),
                )
            )
        skipped: list[dict[str, str]] = []
        raw_skipped = structured.get('skipped_collections')
        if isinstance(raw_skipped, list):
            for item in raw_skipped:
                if not isinstance(item, dict):
                    continue
                cid = item.get('id')
                st = item.get('status')
                if isinstance(cid, str) and isinstance(st, str):
                    skipped.append({'id': cid, 'status': st})
        return SearchOutcome(hits=hits, skipped=skipped)
    except (RagError, ValueError, OSError, TimeoutError) as exc:
        status = getattr(exc, 'http_status', None)
        if status is not None:
            print(f'[RAG] search {type(exc).__name__} http={status}')
        else:
            print(f'[RAG] search {type(exc).__name__}')
        return None


def format_rag_block(hits: list[RagHit], skipped: list[dict[str, str]] | None = None) -> str:
    lines = ['<<<RAG_DATA>>>']
    if not hits:
        lines.append('фрагментов нет')
    else:
        for i, hit in enumerate(hits, 1):
            lines.append(
                f'[{i}] collection={hit.collection} file={hit.file} '
                f'section={hit.section} page={hit.page}'
            )
            lines.append(hit.text)
    if skipped:
        parts = []
        for item in skipped:
            cid = sanitize_field(str(item.get('id') or ''))
            st = sanitize_field(str(item.get('status') or ''))
            parts.append(f'{cid}:{st}')
        if parts:
            lines.append('не участвовала: ' + ', '.join(parts))
    lines.append('<<<END_RAG_DATA>>>')
    return '\n'.join(lines)


def health(mcp_url: str | None = None) -> str:
    """ok | degraded | down | unreachable."""
    url = (mcp_url if mcp_url is not None else os.environ.get('RAG_MCP_URL', '') or '').strip()
    if not url:
        return 'unreachable'
    try:
        health_u = health_url_from_mcp(url)
        target = validate_mcp_url(health_u, expect_path='/health')
        status, raw = _http_exchange(
            'GET',
            target,
            headers={'Accept': 'application/json'},
        )
        # 503 с JSON status — down; не-JSON (в том числе при 503) — unreachable.
        try:
            data = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 'unreachable'
        if not isinstance(data, dict):
            return 'unreachable'
        st = str(data.get('status') or '').strip().lower()
        if st in ('ok', 'degraded', 'down'):
            return st
        if status == 503:
            return 'down'
        if status != 200:
            return 'unreachable'
        return 'unreachable'
    except (RagError, ValueError, OSError, TimeoutError) as exc:
        print(f'[RAG] health {type(exc).__name__}')
        return 'unreachable'


def list_collections(mcp_url: str | None = None) -> list[dict[str, str]] | None:
    """Список {id, status} или None при ошибке."""
    token = rag_token()
    if token is None:
        return None
    url = (mcp_url if mcp_url is not None else os.environ.get('RAG_MCP_URL', '') or '').strip()
    if not url:
        return None
    try:
        result = _rpc_post(
            url,
            {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'tools/call',
                'params': {'name': 'list_collections', 'arguments': {}},
            },
            token,
        )
        structured = result.get('structuredContent')
        if not isinstance(structured, dict):
            return None
        collections = structured.get('collections')
        if not isinstance(collections, list):
            return None
        out: list[dict[str, str]] = []
        for item in collections:
            if not isinstance(item, dict):
                continue
            cid = item.get('id')
            st = item.get('status')
            if isinstance(cid, str) and isinstance(st, str):
                out.append({'id': sanitize_field(cid), 'status': sanitize_field(st)})
        return out
    except (RagError, ValueError, OSError, TimeoutError) as exc:
        status = getattr(exc, 'http_status', None)
        if status is not None:
            print(f'[RAG] list_collections {type(exc).__name__} http={status}')
        else:
            print(f'[RAG] list_collections {type(exc).__name__}')
        return None
