"""Запуск yt_worker_main в подпроцессе с таймаутом и kill process group."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path


def subprocess_enabled() -> bool:
    val = os.getenv('YT_SUBPROCESS', '1').strip().lower()
    return val not in ('0', 'false', 'no')


def run_worker(payload: dict, *, timeout: float) -> dict:
    root = Path(__file__).resolve().parent
    cmd = [sys.executable, '-m', 'yt_worker_main']
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(root),
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(json.dumps(payload).encode('utf-8'), timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            proc.kill()
        proc.communicate()
        raise TimeoutError(f'yt worker timeout {timeout}s') from None
    if proc.returncode != 0:
        msg = (err or out).decode('utf-8', errors='replace').strip()[:300]
        raise RuntimeError(msg or f'worker exit {proc.returncode}')
    try:
        return json.loads(out.decode('utf-8') or '{}')
    except json.JSONDecodeError as exc:
        raise RuntimeError('worker returned invalid JSON') from exc


def ytdlp_extract(url: str, opts: dict, *, timeout: float = 15.0) -> list[dict]:
    resp = run_worker({'kind': 'ytdlp', 'url': url, 'opts': opts}, timeout=timeout)
    if not resp.get('ok'):
        raise RuntimeError(str(resp.get('error') or 'ytdlp failed'))
    if resp.get('entries') is not None:
        return list(resp['entries'])
    info = resp.get('info') or {}
    return [info] if info else []


def rss_dates(channel_id: str, *, timeout: float = 8.0) -> dict[str, int]:
    resp = run_worker(
        {'kind': 'rss', 'channel_id': channel_id, 'timeout': timeout},
        timeout=timeout + 2.0,
    )
    if not resp.get('ok'):
        raise RuntimeError(str(resp.get('error') or 'rss failed'))
    dates = resp.get('dates') or {}
    return {str(k): int(v) for k, v in dates.items()}