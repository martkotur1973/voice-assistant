"""Канонические пути Gemini assistant 4.5.0 (развилка 2B).

Код и данные больше не лежат в ``/root``. Каталоги переопределяются
окружением unit (``ASSISTANT_DATA_DIR``, ``ASSISTANT_CODE_DIR`` и файловые
переменные). Значения по умолчанию читаются в момент вызова, не при импорте.
"""
from __future__ import annotations

import os
from pathlib import Path

DEFAULT_DATA_DIR = '/var/lib/gemini-assistant'
DEFAULT_CODE_DIR = '/opt/gemini-assistant'
LEGACY_DATA_DIR = '/root/gemini-assistant'
LEGACY_CODE_DIR = '/root/gemini-assistant-v4'


def data_dir() -> Path:
    return Path(os.environ.get('ASSISTANT_DATA_DIR', DEFAULT_DATA_DIR))


def code_dir() -> Path:
    return Path(os.environ.get('ASSISTANT_CODE_DIR', DEFAULT_CODE_DIR))


def env_file() -> Path:
    return Path(os.environ.get('ASSISTANT_ENV_FILE', str(data_dir() / '.env')))


def db_path() -> Path:
    return Path(os.environ.get('ASSISTANT_DB', str(data_dir() / 'assistant.sqlite3')))


def tidal_session_file() -> Path:
    return Path(os.environ.get('TIDAL_SESSION_FILE', str(data_dir() / 'tidal-session.json')))


def piper_dir() -> Path:
    return Path(os.environ.get('PIPER_DIR', str(data_dir() / 'piper')))


def vosk_model_dir() -> str:
    return os.environ.get('VOSK_MODEL_DIR', str(data_dir() / 'vosk-model-small-ru'))


def _configured_dir(env_key: str, default: str) -> str:
    raw = os.environ.get(env_key, '').strip()
    return (raw or default).rstrip('/\\')


def map_legacy_path(value: str) -> str:
    """Префикс ``/root/gemini-assistant[-v4]`` → новый каталог. Иначе строка как есть.

    Каталоги из окружения остаются строками: ``pathlib`` на Windows ломает
    абсолютный Linux-путь ``/opt/...``.
    """
    pairs = (
        (LEGACY_CODE_DIR, _configured_dir('ASSISTANT_CODE_DIR', DEFAULT_CODE_DIR)),
        (LEGACY_DATA_DIR, _configured_dir('ASSISTANT_DATA_DIR', DEFAULT_DATA_DIR)),
    )
    for old, new in pairs:
        if value == old:
            return new
        prefix = old + '/'
        if value.startswith(prefix):
            rest = value[len(prefix):]
            if '\\' in new:
                return str(Path(new) / rest)
            return f'{new}/{rest}'
    return value
