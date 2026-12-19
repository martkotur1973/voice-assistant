"""Локальная веб-страница настроек и текстового чата (порт 80, иначе 8080)."""
from __future__ import annotations

import hashlib
import hmac
import html
import http.cookies
import ipaddress
import json
import os
import re
import secrets
import socket
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import activity
import paths
import storage

HOST = os.getenv('WEBUI_HOST', '0.0.0.0')
ASSISTANT_ENV_FILE = paths.env_file()
SESSION_COOKIE = 'gaw'


def _sess_ttl_sec() -> int:
    try:
        hours = float(os.getenv('WEBUI_SESSION_HOURS', '24'))
    except ValueError:
        hours = 24.0
    return max(3600, int(hours * 3600))


SESS_TTL = _sess_ttl_sec()
MAX_BODY_BYTES = 64 * 1024
READ_TIMEOUT_SEC = 30
WEBUI_MAX_CONNECTIONS = max(4, min(32, int(os.getenv('WEBUI_MAX_CONNECTIONS', '8') or 8)))
FAIL_MAX = 8
FAIL_BLOCK = 15 * 60
INTERNAL_ERROR = 'внутренняя ошибка'
SESS_LOCK = threading.Lock()
SETPW_LOCK = threading.Lock()
SESS: dict[str, dict] = {}
FAILS: dict[str, list] = {}

SECRET_ENV = {
    'tts_gcloud_key': 'TTS_GCLOUD_KEY',
    'tts_yandex_key': 'TTS_YANDEX_KEY',
    'ha_token': 'HA_TOKEN',
    'jk_api_key': 'JK_API_KEY',
    'ts_pass': 'TS_PASS',
    'tmdb_key': 'TMDB_KEY',
    'rag_token': 'RAG_TOKEN',
}

# Несекретные ключи RAG тоже в .env (не в SQLite).
RAG_ENV = {
    'rag_enabled': 'RAG_ENABLED',
    'rag_mcp_url': 'RAG_MCP_URL',
}


def _env_set(key: str, value: str) -> None:
    """Безопасно обновить или добавить key=value в ASSISTANT_ENV_FILE."""
    path = ASSISTANT_ENV_FILE
    lines: list[str] = []
    try:
        if path.is_file():
            lines = path.read_text(encoding='utf-8').splitlines()
    except OSError as exc:
        print(f'[WEB] .env не прочитан: {exc}')
        lines = []
    rx = re.compile(r'^\s*' + re.escape(key) + r'\s*=')
    quoted = value if re.fullmatch(r'[\w.@+-]+', value) else repr(value)
    new_line = f'{key}={quoted}'
    replaced = False
    for i, line in enumerate(lines):
        if rx.match(line):
            lines[i] = new_line
            replaced = True
            break
    if not replaced:
        lines.append(new_line)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.env-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(lines).rstrip() + '\n')
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def pw_hash(pw: str, salt: str | None = None, it: int = 200_000) -> str:
    salt = salt or secrets.token_hex(16)
    return f'pbkdf2_sha256${it}${salt}${hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), it).hex()}'


def pw_check(pw: str, stored: str) -> bool:
    try:
        alg, it_s, salt, _h = stored.split('$', 3)
        return alg == 'pbkdf2_sha256' and hmac.compare_digest(pw_hash(pw, salt, int(it_s)), stored)
    except (ValueError, TypeError):
        return False


def _password_hash_stored() -> str:
    h = os.getenv('WEBUI_PASSWORD_HASH', '').strip()
    if h:
        return h
    return (storage.get_setting('webui_password_hash', '') or '').strip()


def _password_configured() -> bool:
    if os.getenv('WEBUI_PASSWORD', '').strip():
        return True
    return bool(_password_hash_stored())


def _verify_password(pw: str) -> bool:
    stored = os.getenv('WEBUI_PASSWORD_HASH', '').strip()
    if stored:
        return pw_check(pw, stored)
    plain = os.getenv('WEBUI_PASSWORD', '')
    if plain:
        return hmac.compare_digest(pw, plain)
    stored = _password_hash_stored()
    return bool(stored) and pw_check(pw, stored)


def clear_all_sessions() -> None:
    with SESS_LOCK:
        SESS.clear()


def _store_password_hash(pw: str) -> None:
    h = pw_hash(pw)
    storage.set_setting('webui_password_hash', h)
    clear_all_sessions()
    try:
        _env_set('WEBUI_PASSWORD_HASH', h)
    except OSError as exc:
        print(f'[WEB] не записал WEBUI_PASSWORD_HASH в .env: {exc}')


def _web_hosts_extra() -> set[str]:
    raw = os.getenv('WEBUI_HOSTS', '')
    return {h.strip().lower() for h in raw.split(',') if h.strip()}


def _local_ips() -> set[str]:
    ips: set[str] = {'127.0.0.1', '::1'}
    try:
        host = socket.gethostname().lower()
        for name in (host, f'{host}.local', f'{host}.lan', f'{host}.home', f'{host}.home.arpa'):
            try:
                for info in socket.getaddrinfo(name, None, socket.AF_UNSPEC, socket.SOCK_STREAM):
                    addr = info[4][0]
                    if addr:
                        ips.add(addr.lower())
            except OSError:
                pass
    except OSError:
        pass
    try:
        import netutil
        ips.add(netutil.local_ip().lower())
    except OSError:
        pass
    return ips


_FAVICON = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E"
    "%3Crect width='32' height='32' rx='8' fill='%233b82f6'/%3E"
    "%3Cpath d='M8 16.5 l5 5 11-11' fill='none' stroke='white' stroke-width='3' "
    "stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E"
)
_AUTH_CSS = '''
:root { color-scheme: dark; --bg:#0f1419; --card:#1a2332; --line:#2d3a4d; --text:#e7ecf3; --muted:#8b9bb4; }
html, body { margin:0; background:var(--bg); color:var(--text);
  font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; }
.top { display:flex; align-items:center; gap:14px; padding:10px 20px; background:var(--card);
  border-bottom:1px solid var(--line); position:sticky; top:0; z-index:5; flex-wrap:wrap; }
.brand { display:flex; align-items:center; gap:10px; color:var(--text); font-weight:650; font-size:16px; }
.logo { width:26px; height:26px; border-radius:8px; background:linear-gradient(135deg,#3b82f6,#60a5fa);
  box-shadow:0 0 0 3px #3b82f633; }
.login-wrap { display:flex; justify-content:center; padding:6vh 16px 24px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:12px; }
.card.login { width:100%; max-width:360px; display:flex; flex-direction:column; gap:14px; padding:26px; box-sizing:border-box; }
.card.login h1 { margin:0 0 4px; font-size:20px; font-weight:650; }
.sub { margin:0; color:var(--muted); font-size:12.5px; }
label { display:flex; flex-direction:column; gap:5px; color:var(--muted); font-size:12.5px; }
input { font:inherit; color:var(--text); background:#0c1118; border:1px solid var(--line); border-radius:8px;
  padding:8px 10px; width:100%; box-sizing:border-box; }
input:focus { outline:none; border-color:#3b82f6; box-shadow:0 0 0 3px #3b82f633; }
.btn { display:inline-flex; align-items:center; justify-content:center; gap:6px; border:0; padding:7px 14px;
  border-radius:8px; font:inherit; font-weight:600; cursor:pointer; }
.btn.primary { background:#3b82f6; color:#fff; width:100%; }
.btn.primary:hover { background:#2563eb; }
.flash { padding:10px 14px; border-radius:10px; border:1px solid; }
.flash.bad { background:#ef444414; border-color:#ef444455; color:#fecaca; }
@media (max-width:860px) { .top { padding:10px 12px; } }
'''


def _auth_page(title: str, heading: str, subtitle: str, action: str, fields: str, button: str, err: str = '') -> str:
    host = html.escape(socket.gethostname())
    flash = f'<div class="flash bad">{html.escape(err)}</div>' if err else ''
    return f'''<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="{_FAVICON}">
<title>{html.escape(title)}</title>
<style>{_AUTH_CSS}</style></head><body>
<header class="top"><div class="brand"><span class="logo"></span><span class="brand-name">{host}</span></div></header>
<div class="login-wrap"><form class="card login" method="post" action="{action}" autocomplete="on">
<h1>{heading}</h1><p class="sub">{subtitle}</p>{flash}
{fields}
<button class="btn primary" type="submit">{button}</button>
</form></div></body></html>'''


def _login_html(err: str = '') -> str:
    fields = (
        '<label>Пароль<input type="password" name="password" autocomplete="current-password" '
        'required autofocus maxlength="128"></label>'
    )
    return _auth_page('Вход', 'Вход', 'Домашний ассистент — войдите в настройки',
                      '/login', fields, 'Войти', err)


def _setup_html(err: str = '') -> str:
    """Пароль ещё не задан — пользователь придумывает его при первом открытии страницы."""
    fields = (
        '<label>Новый пароль<input type="password" name="password" autocomplete="new-password" '
        'required autofocus maxlength="128"></label>'
        '<label>Ещё раз<input type="password" name="password2" autocomplete="new-password" '
        'required maxlength="128"></label>'
    )
    return _auth_page(
        'Пароль', 'Задайте пароль',
        'Пароль ещё не задан. Придумайте его — им вы будете входить в настройки.',
        '/setpw', fields, 'Задать пароль', err)
PREFERRED_PORTS = (80, 8080)

# Голоса Gemini TTS (фиксированный список API)
GEMINI_VOICES = ['Kore', 'Puck', 'Charon', 'Fenrir', 'Aoede', 'Leda', 'Orus', 'Zephyr']

DEFAULT_SETTINGS = {
    'model_mode': 'auto',
    'tts_engine': 'local',  # local (Edge) | google (Gemini) | gcloud (Google Cloud TTS) | yandex (SpeechKit)
    'tts_gcloud_key': '',
    'tts_gcloud_voice': 'ru-RU-Chirp3-HD-Charon',
    'tts_yandex_key': '',
    'tts_yandex_folder': '',
    'tts_yandex_voice': 'alexander',
    'tts_order': 'edge,google,gcloud,yandex,offline',  # очерёдность запасных движков
    'tts_piper_voice': 'ru_RU-denis-medium',
    'tts_voice_local': os.getenv('EDGE_TTS_VOICE', 'ru-RU-DmitryNeural'),
    'tts_voice_google': os.getenv('GEMINI_TTS_VOICE', 'Kore'),
    'tts_output': 'local',  # local (динамик Pi) | cast (Chromecast). LMS — только музыка.
    'tts_cast_uuid': '',
    'tts_cast_name': '',
    'tts_cast_host': '',
    'tts_cast_port': '8009',
    'tts_cast_room': '',  # комната LMS, где стоит колонка ответов: музыка там встаёт на паузу
    'tts_music_confirm': 'none',  # none | fast | full — голос после успешной музыкальной команды
    'tts_output_room': 'hall',  # hall | kitchen | office
    'tts_public_base': '',  # http://192.168.x.x — как LMS видит Pi
    'audio_in_rate': '16000',
    'audio_threshold': '0',     # 0 = авто (4× фон микрофона)
    'audio_gain': '1',
    'audio_wake_gain': '0',     # усиление только для слова активации, 0 = авто (АРУ)          # цифровое усиление микрофона, ×1..×10
    'audio_silence_sec': '1.2',
    'audio_max_sec': '15',
    'audio_wake_threshold': '0.35',
    'audio_retry_sec': '30',
    'sound_cue_wake': '1',     # сигнал «слушаю» после слова активации
    'sound_cue_accept': '1',   # сигнал «принято» после команды
    'sound_cue_volume': '35',  # 0..100
    'wake_engine': 'oww',          # oww (openWakeWord) | vosk (своя фраза)
    'wake_model': os.getenv('WAKE_MODEL', 'hey_jarvis'),  # hey_jarvis|alexa|hey_mycroft|hey_rhasspy|custom
    'wake_model_path': '',         # свой .onnx для wake_model=custom
    'wake_phrases': 'привет дом',  # для Vosk, по одной на строку
    'wake_vosk_model': paths.vosk_model_dir(),
    'audio_in_device': '',   # имя устройства PortAudio; пусто = системное по умолчанию
    'audio_out_device': '',
    'tts_google_model': os.getenv('GEMINI_TTS_MODEL', 'gemini-2.5-flash-preview-tts'),
    'tts_google_timeout': '8',  # с: дольше — озвучка через Edge
    'lms_url': os.getenv('LMS_URL', ''),
    'lms_alias_hall': 'зал',
    'lms_alias_kitchen': 'кухня',
    'lms_alias_office': 'кабинет',
    'lms_default_room': '',  # hall|kitchen|office|'' — музыка без зоны
    # Player ID — только в локальных настройках / fallback ROOMS в music_lms.py
    'lms_player_hall': '',
    'lms_player_kitchen': '',
    'lms_player_office': '',
    'lms_playlists': '{}',
    'ha_url': '',
    'ha_token': '',
    'ha_aliases': '{}',  # JSON object alias -> entity_id
    'persona_gemini': '',  # характер ассистента; пусто = встроенный по умолчанию
    'persona_groq': '',    # отдельный характер для Groq; пусто = как у Gemini
    'tts_attempts': '3',   # попыток онлайн-TTS до перехода к следующему движку
    'voice_commands': '',  # JSON, см. voice_commands.py; пусто = значения по умолчанию
    'chat_speak': '0',  # 1 = ответ из текстового чата ещё и озвучивать (куда — см. «Вывод голоса»)
    'media_cast_uuid': '',
    'media_cast_name': '',
    'media_cast_host': '',
    'media_cast_port': '8009',
    # JSON: [{uuid,name,host,port,alias,default}] — до 2 телевизоров; media_cast_* = устройство по умолчанию
    'media_cast_devices': '[]',
    'cast_default_volume': '',
    'cast_timeout_s': '8',
    'yt_enabled': '1',
    'yt_search_max': '1',
    'yt_max_duration_min': '0',
    'yt_safe_search': '1',
    'yt_favorite_channels': '[]',
    'yt_context_persist': '1',
    'yt_skip_shorts': '1',
    'yt_skip_live': '1',
    'yt_channel_list_size': '50',
    'yt_music_exclude': 'lyrics,live,reaction,cover,karaoke',
    'yt_context': '{}',
    'ts_url': '',
    'ts_user': '',
    'ts_pass': '',
    'ts_save_to_db': '1',
    'ts_stream_host': '',
    'jk_url': '',
    'jk_api_key': '',
    'jk_indexer': 'all',
    'q_max_height': '1080',
    'q_exclude': 'hevc,h265,x265,hdr,hdr10,dv,dolby vision,dts,10bit,av1,remux',
    'q_prefer': 'x264,h264,avc,aac,mp3,web-dl,bdrip',
    'q_min_seeders': '5',
    'q_max_size_gb': '15',
    'q_max_size_ep_gb': '60',
    'q_allow_mkv': '1',
    'q_lang_prefer': 'rus,дубляж,dub',
    'jk_results_max': '5',
    'tmdb_key': '',
    'tmdb_lang': 'ru-RU',
    'rag_enabled': '0',
    'rag_mcp_url': '',
    'rag_token': '',
}


PAGE_HTML = r'''<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%233b82f6'/%3E%3Cpath d='M8 16.5 l5 5 11-11' fill='none' stroke='white' stroke-width='3' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E">
<meta name="csrf" content="__CSRF__">
<title>Ассистент — настройки</title>
<style>
  :root {
    --bg: #0f1419; --card: #1a2332; --border: #2d3a4d;
    --text: #e7ecf3; --muted: #8b9bb4; --accent: #3b82f6;
    --ok: #22c55e; --danger: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.45;
  }
  .wrap { max-width: 720px; margin: 0 auto; padding: 1rem 1rem 3rem; }
  h1 { font-size: 1.25rem; margin: 0 0 1rem; font-weight: 600; }
  .card {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 12px; padding: 1rem; margin-bottom: 1rem;
  }
  label { display: block; font-size: 0.85rem; color: var(--muted); margin-bottom: 0.35rem; }
  textarea, input, select {
    width: 100%; background: #0c1118; color: var(--text);
    border: 1px solid var(--border); border-radius: 8px;
    padding: 0.65rem 0.75rem; font: inherit;
  }
  textarea { min-height: 5.5rem; resize: vertical; }
  textarea[readonly] { opacity: 0.95; }
  .row { display: flex; gap: 0.5rem; flex-wrap: wrap; margin-top: 0.75rem; }
  button {
    background: var(--accent); color: #fff; border: 0; border-radius: 8px;
    padding: 0.6rem 1rem; font: inherit; cursor: pointer; font-weight: 600;
  }
  button.secondary { background: #334155; }
  button:disabled { opacity: 0.5; cursor: wait; }
  .modes { display: flex; gap: 0.5rem; flex-wrap: wrap; margin: 0.75rem 0; }
  .modes label {
    display: flex; align-items: center; gap: 0.4rem; margin: 0;
    padding: 0.45rem 0.75rem; border: 1px solid var(--border);
    border-radius: 999px; color: var(--text); cursor: pointer; font-size: 0.9rem;
  }
  .modes input { width: auto; }
  .modes label:has(input:checked) { border-color: var(--accent); background: #1e3a5f; }
  details {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 12px; margin-bottom: 0.75rem; padding: 0 0.85rem;
  }
  summary {
    cursor: pointer; padding: 0.85rem 0.15rem; font-weight: 600;
    list-style: none; user-select: none;
  }
  summary::-webkit-details-marker { display: none; }
  summary::before { content: "▸ "; color: var(--muted); }
  details[open] summary::before { content: "▾ "; }
  .panel { padding: 0 0 1rem; }
  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 0.75rem; }
  @media (max-width: 560px) { .grid2 { grid-template-columns: 1fr; } }
  .hint { font-size: 0.8rem; color: var(--muted); margin-top: 0.35rem; }
  label.check {
    display: flex; align-items: center; gap: 0.45rem;
    margin: 0.15rem 0 0.75rem; color: var(--muted); font-size: 0.8rem; cursor: pointer;
  }
  label.check input { width: auto; margin: 0; flex: 0 0 auto; }
  .dev-list { display: flex; flex-direction: column; gap: 0.5rem; margin: 0.35rem 0 0.75rem; }
  .dev-row {
    display: grid; grid-template-columns: 1fr 8rem auto auto; gap: 0.4rem; align-items: center;
    padding: 0.55rem 0.65rem; border: 1px solid var(--border); border-radius: 8px; background: #0c1118;
  }
  @media (max-width: 560px) {
    .dev-row { grid-template-columns: 1fr 1fr; }
  }
  .dev-row .name { font-size: 0.9rem; color: var(--text); }
  .dev-row .host { font-size: 0.75rem; color: var(--muted); }
  .dev-row label.def { display: flex; align-items: center; gap: 0.35rem; margin: 0; font-size: 0.8rem; color: var(--muted); }
  .dev-row label.def input { width: auto; margin: 0; }
  .dev-row input.alias { margin: 0; padding: 0.4rem 0.55rem; }
  .status { font-size: 0.85rem; color: var(--muted); min-height: 1.2em; margin-top: 0.5rem; }
  .status.ok { color: var(--ok); }
  .status.err { color: var(--danger); }
  .status.busy { color: var(--muted); }
  .status.flash { animation: flash 0.9s ease-out; }
  @keyframes flash { from { background: rgba(59,130,246,.25); } to { background: transparent; } }
  button:disabled { opacity: 0.6; cursor: progress; }
  .field { margin-bottom: 0.75rem; }
  footer { color: var(--muted); font-size: 0.75rem; text-align: center; margin-top: 1.5rem; }
</style>
</head>
<body>
<div class="wrap">
  <h1>Домашний ассистент</h1>

  <div class="card">
    <div class="field">
      <label for="answer">Ответ ассистента</label>
      <textarea id="answer" readonly placeholder="Ответ появится здесь"></textarea>
    </div>
    <div class="field">
      <label for="question">Вопрос ассистенту</label>
      <textarea id="question" enterkeyhint="send" placeholder="Напишите текст и нажмите Enter (Shift+Enter — новая строка)"></textarea>
    </div>
    <div class="modes">
      <label><input type="radio" name="mode" value="auto"> Авто</label>
      <label><input type="radio" name="mode" value="gemini"> Google</label>
      <label><input type="radio" name="mode" value="groq"> Groq</label>
    </div>
    <div class="field">
      <label for="chat_speak">Куда выводить ответ</label>
      <select id="chat_speak">
        <option value="0">Только на экран</option>
        <option value="1">На экран и голосом (динамик Pi или Chromecast — раздел 2)</option>
      </select>
    </div>
    <div class="row">
      <button id="clearBtn" type="button" class="secondary">Очистить поля</button>
    </div>
    <div id="chatStatus" class="status"></div>
    <div id="liveState" class="hint" style="margin-top:0.4rem"></div>
    <details id="historyBox" style="margin-top:0.75rem">
      <summary style="font-size:0.9rem">История (голос и текст)</summary>
      <div id="history" style="font-size:0.9rem;margin-top:0.5rem"></div>
    </details>
  </div>

  <details>
    <summary>1. TTS и голос</summary>
    <div class="panel">
      <div class="field">
        <label for="tts_engine">Движок TTS</label>
        <select id="tts_engine">
          <option value="local">Локальная (Edge-TTS)</option>
          <option value="google">Google (Gemini TTS)</option>
          <option value="gcloud">Google Cloud TTS (Chirp 3 HD) — бесплатно до 1 млн символов/мес</option>
          <option value="yandex">Яндекс SpeechKit — платно, ~0,16 ₽ за ответ</option>
        </select>
      </div>
      <div id="tts_gcloud_wrap" class="grid2">
        <div class="field"><label for="tts_gcloud_key">API-ключ Google Cloud</label>
          <input id="tts_gcloud_key" type="password" autocomplete="off" placeholder="AIza…"></div>
        <div class="field"><label for="tts_gcloud_voice">Голос Google Cloud</label>
          <select id="tts_gcloud_voice">
            <option value="ru-RU-Chirp3-HD-Charon">Charon (муж.)</option>
            <option value="ru-RU-Chirp3-HD-Orus">Orus (муж.)</option>
            <option value="ru-RU-Chirp3-HD-Puck">Puck (муж.)</option>
            <option value="ru-RU-Chirp3-HD-Fenrir">Fenrir (муж.)</option>
            <option value="ru-RU-Chirp3-HD-Kore">Kore (жен.)</option>
            <option value="ru-RU-Chirp3-HD-Aoede">Aoede (жен.)</option>
            <option value="ru-RU-Chirp3-HD-Leda">Leda (жен.)</option>
            <option value="ru-RU-Chirp3-HD-Zephyr">Zephyr (жен.)</option>
            <option value="ru-RU-Wavenet-D">WaveNet D (муж., до 4 млн симв.)</option>
            <option value="ru-RU-Wavenet-E">WaveNet E (жен., до 4 млн симв.)</option>
          </select></div>
      </div>
      <div id="tts_yandex_wrap" class="grid2">
        <div class="field"><label for="tts_yandex_key">API-ключ Яндекс Облака (сервисный аккаунт)</label>
          <input id="tts_yandex_key" type="password" autocomplete="off" placeholder="AQVN…"></div>
        <div class="field"><label for="tts_yandex_voice">Голос Яндекса</label>
          <select id="tts_yandex_voice">
            <option value="alexander">Александр (муж.)</option>
            <option value="kirill">Кирилл (муж.)</option>
            <option value="anton">Антон (муж.)</option>
            <option value="filipp">Филипп (муж.)</option>
            <option value="ermil">Ермил (муж.)</option>
            <option value="dasha">Даша (жен.)</option>
            <option value="julia">Юлия (жен.)</option>
            <option value="masha">Маша (жен.)</option>
            <option value="marina">Марина (жен.)</option>
            <option value="jane">Джейн (жен.)</option>
          </select></div>
        <div class="field"><label for="tts_yandex_folder">ID каталога (если ключ не сервисного аккаунта)</label>
          <input id="tts_yandex_folder" type="text" placeholder="b1g…"></div>
      </div>
      <div class="field">
        <label>Состояние движков</label>
        <div id="ttsEngines" style="font-size:0.92rem"></div>
      </div>
      <div class="field">
        <label>Очерёдность, если выбранный движок не ответил</label>
        <input id="tts_order" type="hidden">
        <div id="ttsOrderList"></div>
        <div class="hint">Движки без ключа пропускаются мгновенно. Офлайн-голос на Pi (Piper → RHVoice → espeak-ng) всегда остаётся последней страховкой. Если нужен тот же голос, что у Gemini, поставьте Google Cloud выше Edge: имена Chirp3 HD совпадают (например, Leda). Ключи хранятся на Pi. На странице у длинного ключа видны только последние 4 символа, короткий пароль не показывается.</div>
      </div>
      <div class="field">
        <label for="tts_piper_voice">Офлайн-голос Piper</label>
        <select id="tts_piper_voice">
          <option value="ru_RU-denis-medium">Денис (муж.)</option>
          <option value="ru_RU-dmitri-medium">Дмитрий (муж.)</option>
          <option value="ru_RU-ruslan-medium">Руслан (муж.)</option>
          <option value="ru_RU-irina-medium">Ирина (жен.)</option>
        </select>
        <div class="hint">Установщик ставит Дениса и Ирину; остальные: sudo bash tools/install-piper.sh ru_RU-dmitri-medium ru_RU-ruslan-medium</div>
      </div>
      <div class="field">
        <label for="tts_voice_local">Голос Edge-TTS (русские)</label>
        <select id="tts_voice_local"></select>
        <div class="hint">Список загружается с сервера (edge-tts).</div>
      </div>
      <div class="field">
        <label for="tts_voice_google">Голос Google / Gemini</label>
        <select id="tts_voice_google"></select>
      </div>
      <div class="field">
        <label for="tts_google_model">Модель Google TTS</label>
        <input id="tts_google_model" type="text" placeholder="gemini-2.5-flash-preview-tts">
        <div class="hint">При ошибке 400/429 ответ автоматически озвучивается через Edge.</div>
      </div>
      <div class="field">
        <label for="tts_attempts">Попыток подключения к онлайн-TTS</label>
        <input id="tts_attempts" type="number" min="1" max="5" step="1">
        <div class="hint">Сколько раз пробовать Gemini TTS (при обрыве связи), Edge, Google Cloud и Яндекс, прежде чем перейти к следующему движку (1–5). Ошибку ключа, квоту и таймаут Gemini не повторяем.</div>
      </div>
      <div class="field">
        <label for="tts_google_timeout">Ждать Google TTS не дольше, с</label>
        <input id="tts_google_timeout" type="number" min="3" max="60" step="1">
        <div class="hint">Плюс 1 с на каждые 40 символов. Не уложился — ответ звучит голосом Edge, Google пропускается 5 минут.</div>
      </div>
      <div class="row">
        <button type="button" class="secondary" id="saveTts">Сохранить TTS</button>
      </div>
      <div id="ttsStatus" class="status"></div>
    </div>
  </details>

  <details>
    <summary>2. Колонка для ответов (Chromecast)</summary>
    <div class="panel">
      <div class="hint" style="margin-bottom:0.75rem">Голосовые ответы идут напрямую на Chromecast-колонку
        или на динамик Pi. LMS используется только для музыки.</div>
      <div class="field">
        <label for="tts_output">Куда говорить ответы</label>
        <select id="tts_output">
          <option value="local">Динамик Pi (локально / HDMI)</option>
          <option value="cast">Колонка Chromecast</option>
        </select>
      </div>
      <div class="field" id="tts_cast_wrap">
        <label for="tts_cast_pick">Колонка Chromecast</label>
        <div class="row" style="margin-top:0">
          <select id="tts_cast_pick" style="flex:1 1 16rem;width:auto"></select>
          <button type="button" class="secondary" id="castFind">Найти колонки</button>
        </div>
        <input id="tts_cast_uuid" type="hidden"><input id="tts_cast_name" type="hidden">
        <input id="tts_cast_host" type="hidden"><input id="tts_cast_port" type="hidden">
        <div class="hint">Если колонка недоступна, ответ прозвучит из динамика Pi.
          Ответ прерывает то, что сейчас играет на этой колонке.</div>
      </div>
      <div class="field" id="tts_room_wrap">
        <label for="tts_cast_room">Где стоит эта колонка в LMS</label>
        <select id="tts_cast_room">
          <option value="">Не связана с LMS</option>
          <option value="hall">Зал</option>
          <option value="kitchen">Кухня</option>
          <option value="office">Кабинет</option>
        </select>
        <div class="hint">Если там играет музыка, на время ответа она встаёт на паузу и потом продолжается.</div>
      </div>
      <div class="field" id="tts_public_wrap">
        <label for="tts_public_base">Адрес Pi для колонки</label>
        <input id="tts_public_base" type="text" placeholder="http://IP-устройства">
        <div class="hint">С этого адреса колонка скачивает mp3 ответа. Порт 80 можно не указывать. Если пусто — определяется автоматически.</div>
      </div>
      <div class="field">
        <label for="tts_music_confirm">Голос после музыкальной команды</label>
        <select id="tts_music_confirm">
          <option value="none">Не говорить — музыка и есть ответ (ошибки и вопросы озвучиваются)</option>
          <option value="fast">Коротко, быстрым голосом Edge (~1 с)</option>
          <option value="full">Обычным голосом (Google TTS — 5–10 с)</option>
        </select>
      </div>
      <div class="row">
        <button type="button" class="secondary" id="saveCast">Сохранить</button>
        <button type="button" class="secondary" id="ttsTest">Проверить озвучку</button>
      </div>
      <div id="castStatus" class="status"></div>
    </div>
  </details>

  <details>
    <summary>3. Настройка аудио</summary>
    <div class="panel">
      <div class="grid2">
        <div class="field"><label for="audio_in_device">Микрофон</label><select id="audio_in_device"></select></div>
        <div class="field"><label for="audio_out_device">Динамик (ответы на Pi)</label><select id="audio_out_device"></select></div>
      </div>
      <div class="hint" style="margin-bottom:0.75rem">Для USB-гарнитуры обычно выбирают «…USB Audio (hw:1,0)».
        Частота входа — та, на которой работает микрофон (у многих USB — 48000); ассистент сам пересчитает в 16 кГц.</div>
      <div class="grid2">
        <div class="field"><label>Частота входа (Гц)</label><input id="audio_in_rate" type="number"></div>
        <div class="field"><label>Порог громкости (0 = авто)</label><input id="audio_threshold" type="number" min="0"></div>
        <div class="field"><label>Усиление микрофона ×</label><input id="audio_gain" type="number" min="1" max="10" step="0.5"></div>
        <div class="field"><label>Усиление для слова активации × (0 = авто)</label><input id="audio_wake_gain" type="number" min="0" max="10" step="0.5"></div>
        <div class="field"><label>Тишина до конца фразы (с)</label><input id="audio_silence_sec" type="number" step="0.1"></div>
        <div class="field"><label>Макс. длина фразы (с)</label><input id="audio_max_sec" type="number"></div>
        <div class="field"><label for="wake_preset">Чувствительность слова активации</label>
          <select id="wake_preset">
            <option value="">— вручную (поля ниже) —</option>
            <option value="max">Максимальная: порог 0.12, усиление ×5</option>
            <option value="high">Высокая: порог 0.18, усиление ×3</option>
            <option value="mid">Средняя: порог 0.25, усиление авто</option>
            <option value="low">Низкая (меньше ложных): порог 0.4, авто</option>
          </select>
          <div class="hint">Готовые фразы (Jarvis, Alexa…) — английские модели, к русскому произношению они менее чувствительны.
            Если и «Максимальная» требует громкого голоса — выберите ниже «Своя фраза на русском (Vosk)».</div></div>
        <div class="field"><label>Порог слова активации (0.1–0.6)</label><input id="audio_wake_threshold" type="number" step="0.05"></div>
        <div class="field"><label>Пауза без микрофона (с)</label><input id="audio_retry_sec" type="number"></div>
      </div>
      <div style="font-weight:600;margin:0.5rem 0">Индикатор микрофона</div>
      <div class="hint" style="margin-bottom:0.3rem">Скажите что-нибудь у микрофона: полоса должна заходить за отметку порога речи.
        «Слово активации» показывает, насколько близко было срабатывание (нужно дойти до порога).</div>
      <div style="display:grid;grid-template-columns:9rem 1fr 7rem;gap:0.4rem 0.6rem;align-items:center;margin-bottom:0.8rem">
        <span>Уровень</span>
        <div style="position:relative;height:12px;background:rgba(127,127,127,.2);border-radius:6px;overflow:hidden">
          <div id="mLevel" style="height:100%;width:0;background:#3b82f6;transition:width .3s"></div>
          <div id="mThr" style="position:absolute;top:0;bottom:0;width:2px;background:#ef4444;left:0"></div>
        </div>
        <span id="mLevelTxt" style="color:var(--muted)">—</span>
        <span>Слово активации</span>
        <div style="position:relative;height:12px;background:rgba(127,127,127,.2);border-radius:6px;overflow:hidden">
          <div id="mScore" style="height:100%;width:0;background:#22c55e;transition:width .3s"></div>
          <div id="mWake" style="position:absolute;top:0;bottom:0;width:2px;background:#ef4444;left:0"></div>
        </div>
        <span id="mScoreTxt" style="color:var(--muted)">—</span>
      </div>
      <div style="font-weight:600;margin:0.5rem 0">Звуковые сигналы</div>
      <div class="grid2">
        <div class="field">
          <label for="sound_cue_wake">Сигнал «слушаю» (после слова активации)</label>
          <select id="sound_cue_wake"><option value="1">Включён</option><option value="0">Выключен</option></select>
        </div>
        <div class="field">
          <label for="sound_cue_accept">Сигнал «принято» (после команды)</label>
          <select id="sound_cue_accept"><option value="1">Включён</option><option value="0">Выключен</option></select>
        </div>
        <div class="field">
          <label for="sound_cue_volume">Громкость сигналов, %</label>
          <input id="sound_cue_volume" type="number" min="0" max="100" step="5">
        </div>
        <div class="field">
          <label>&nbsp;</label>
          <div class="row" style="margin-top:0">
            <button type="button" class="secondary" data-cue="listen">▶ «слушаю»</button>
            <button type="button" class="secondary" data-cue="accept">▶ «принято»</button>
          </div>
        </div>
      </div>
      <div class="hint" style="margin-bottom:0.75rem">Сигналы звучат из динамика Pi/гарнитуры — рядом с микрофоном и без задержки Chromecast.</div>
      <div style="font-weight:600;margin:0.5rem 0">Слово активации</div>
      <div class="grid2">
        <div class="field">
          <label for="wake_engine">Способ</label>
          <select id="wake_engine">
            <option value="oww">Готовая фраза (openWakeWord) — точнее</option>
            <option value="vosk">Своя фраза на русском (Vosk)</option>
          </select>
        </div>
        <div class="field" id="wake_oww_wrap">
          <label for="wake_model">Фраза</label>
          <select id="wake_model">
            <option value="hey_jarvis">«Hey Jarvis» (Хэй, Джарвис)</option>
            <option value="alexa">«Alexa» (Алекса)</option>
            <option value="hey_mycroft">«Hey Mycroft» (Хэй, Майкрофт)</option>
            <option value="hey_rhasspy">«Hey Rhasspy» (Хэй, Распи)</option>
            <option value="custom">Своя обученная модель (.onnx)</option>
          </select>
        </div>
      </div>
      <div class="field" id="wake_path_wrap">
        <label for="wake_model_path">Путь к своей модели openWakeWord</label>
        <input id="wake_model_path" type="text" placeholder="/var/lib/gemini-assistant/privet_dom.onnx">
      </div>
      <div id="wake_vosk_wrap">
        <div class="field">
          <label for="wake_phrases">Фразы активации (по одной на строку)</label>
          <textarea id="wake_phrases" rows="2" placeholder="привет дом"></textarea>
          <div class="hint">Лучше 2–3 слова, которые редко звучат в разговоре. Нужна установка:
            <code>sudo bash /opt/gemini-assistant/tools/install-vosk.sh</code></div>
        </div>
        <div class="field">
          <label for="wake_vosk_model">Папка модели Vosk</label>
          <input id="wake_vosk_model" type="text">
        </div>
      </div>
      <div class="hint" id="wakeStatus" style="margin-bottom:0.75rem"></div>
      <div class="field">
        <label>Устройства (справочно)</label>
        <textarea id="audio_devices" readonly rows="4"></textarea>
      </div>
      <div class="row">
        <button type="button" class="secondary" id="saveAudio">Сохранить аудио</button>
        <button type="button" class="secondary" id="refreshAudio">Обновить список устройств</button>
      </div>
      <div id="audioStatus" class="status"></div>
    </div>
  </details>

  <details>
    <summary>4. Настройка LMS (музыка)</summary>
    <div class="panel">
      <div class="field">
        <label for="lms_url">URL LMS</label>
        <input id="lms_url" type="text" placeholder="http://lms-host:9000">
      </div>
      <div class="grid2">
        <div class="field"><label>Псевдоним «зал»</label><input id="lms_alias_hall" type="text"></div>
        <div class="field"><label>Player ID зал</label><input id="lms_player_hall" type="text"></div>
        <div class="field"><label>Псевдоним «кухня»</label><input id="lms_alias_kitchen" type="text"></div>
        <div class="field"><label>Player ID кухня</label><input id="lms_player_kitchen" type="text"></div>
        <div class="field"><label>Псевдоним «кабинет»</label><input id="lms_alias_office" type="text"></div>
        <div class="field"><label>Player ID кабинет</label><input id="lms_player_office" type="text"></div>
      </div>
      <div class="field">
        <label for="lms_default_room">Комната по умолчанию</label>
        <select id="lms_default_room">
          <option value="">Не задана — спрашивать</option>
          <option value="hall">Зал</option>
          <option value="kitchen">Кухня</option>
          <option value="office">Кабинет</option>
        </select>
        <div class="hint">Если в команде не названа колонка («включи музыку»), играет здесь.</div>
      </div>
      <div class="field">
        <label for="pl_search">Плейлисты TIDAL и LMS — поиск плейлиста / mix</label>
        <div class="row" style="margin-top:0">
          <input id="pl_search" type="text" placeholder="My Daily Discovery, My Mix 1…" style="flex:1 1 14rem;width:auto">
          <button type="button" class="secondary" id="searchPl">Найти</button>
        </div>
        <div class="row">
          <button type="button" class="secondary" id="loadTidalPl" title="Плейлисты и mixes из TIDAL">Загрузить из TIDAL</button>
          <button type="button" class="secondary" id="loadLmsPl" title="Плейлисты LMS + TIDAL mixes">Загрузить из LMS (+ mixes)</button>
        </div>
        <select id="playlist_pick" size="8" style="margin-top:0.5rem;min-height:9rem"></select>
        <div class="hint">Выберите плейлист из списка после загрузки.</div>
      </div>
      <div class="grid2">
        <div class="field">
          <label for="pl_alias">Голосовой псевдоним</label>
          <input id="pl_alias" type="text" placeholder="утро">
        </div>
        <div class="field">
          <label for="pl_label">Подпись</label>
          <input id="pl_label" type="text" placeholder="Morning mix">
        </div>
      </div>
      <div class="row">
        <button type="button" class="secondary" id="verifyPl">Проверить плейлист</button>
        <button type="button" id="addPlAlias">Добавить псевдоним</button>
      </div>
      <div id="plCheckStatus" class="status"></div>
      <div class="field" style="margin-top:0.75rem">
        <label for="lms_playlists">Текущие псевдонимы (JSON)</label>
        <textarea id="lms_playlists" rows="6" placeholder='{}'></textarea>
        <div class="hint">Можно править вручную. Кнопка «Добавить псевдоним» дописывает выбранный плейлист без ручного JSON.</div>
      </div>
      <div class="hint">Изменение player ID требует согласованности с live LMS. Псевдонимы хранятся в SQLite и используются сразу.</div>
      <button type="button" class="secondary" id="saveLms">Сохранить LMS</button>
      <div id="lmsStatus" class="status"></div>
    </div>
  </details>

  <details>
    <summary>5. Медиа и трансляция</summary>
    <div class="panel">
      <div class="hint" style="margin-bottom:0.75rem">Телевизоры с Chromecast — отдельно от колонки ответов (до двух устройств).
        Громкость и таймаут общие. Пока на том же устройстве, что колонка ответов, идёт видео — ответ звучит из динамика Pi.</div>
      <div id="mediaSameHint" class="hint"></div>
      <div class="field">
        <label>Телевизоры</label>
        <div id="mediaDevList" class="dev-list"></div>
        <div class="hint">Псевдоним — для голоса («на большом тв»). Устройство по умолчанию используется, если телевизор в команде не назван.</div>
      </div>
      <div class="field">
        <label for="media_cast_pick">Добавить телевизор</label>
        <div class="row" style="margin-top:0">
          <select id="media_cast_pick" style="flex:1 1 16rem;width:auto"></select>
          <button type="button" class="secondary" id="mediaFind">Найти устройства</button>
        </div>
        <div class="grid2" style="margin-top:0.5rem">
          <div class="field"><label for="media_cast_alias">Псевдоним</label>
            <input id="media_cast_alias" type="text" placeholder="гостиная" maxlength="40"></div>
          <div class="field"><label>&nbsp;</label>
            <button type="button" class="secondary" id="mediaAddDev" style="width:100%">Добавить</button></div>
        </div>
        <input id="media_cast_devices" type="hidden" value="[]">
        <input id="media_cast_uuid" type="hidden"><input id="media_cast_name" type="hidden">
        <input id="media_cast_host" type="hidden"><input id="media_cast_port" type="hidden">
      </div>
      <div class="grid2">
        <div class="field"><label for="cast_default_volume">Громкость по умолчанию, 0–100</label>
          <input id="cast_default_volume" type="number" min="0" max="100" placeholder="не менять"></div>
        <div class="field"><label for="cast_timeout_s">Таймаут подключения, с</label>
          <input id="cast_timeout_s" type="number" min="3" max="60"></div>
      </div>
      <div class="field"><label for="yt_enabled">YouTube</label>
        <select id="yt_enabled"><option value="1">Включён</option><option value="0">Выключен</option></select></div>
      <div class="grid2">
        <div class="field"><label for="yt_search_max">Сколько роликов проверять</label>
          <input id="yt_search_max" type="number" min="1" max="10"></div>
        <div class="field"><label for="yt_max_duration_min">Не длиннее, мин (0 = без лимита)</label>
          <input id="yt_max_duration_min" type="number" min="0" max="600"></div>
      </div>
      <div class="field"><label for="yt_safe_search">Пропускать ролики с возрастным ограничением</label>
        <select id="yt_safe_search"><option value="1">Да</option><option value="0">Нет</option></select></div>
      <div class="grid2">
        <div class="field"><label for="yt_skip_shorts">Пропускать Shorts</label>
          <select id="yt_skip_shorts"><option value="1">Да</option><option value="0">Нет</option></select></div>
        <div class="field"><label for="yt_skip_live">Пропускать трансляции</label>
          <select id="yt_skip_live"><option value="1">Да</option><option value="0">Нет</option></select></div>
      </div>
      <div class="grid2">
        <div class="field"><label for="yt_channel_list_size">Роликов канала для «следующего»</label>
          <input id="yt_channel_list_size" type="number" min="5" max="100"></div>
        <div class="field"><label for="yt_context_persist">Помнить ролик после перезапуска</label>
          <select id="yt_context_persist"><option value="1">Да</option><option value="0">Нет</option></select></div>
      </div>
      <div class="field"><label for="yt_music_exclude">Исключения для «музыкального видео»</label>
        <input id="yt_music_exclude" type="text" placeholder="lyrics,live,reaction,cover,karaoke"></div>
      <div class="field"><label for="yt_favorite_channels">Избранные каналы (JSON)</label>
        <textarea id="yt_favorite_channels" rows="4" placeholder='[{"name":"Мафия","id":"UCxxxx"}]'></textarea>
        <div class="hint">Без аккаунта YouTube: название и ID/адрес канала. Для «из подписки …».</div></div>
      <div class="field"><label for="ts_url">Адрес TorrServer</label>
        <input id="ts_url" type="text" placeholder="http://IP:8090"></div>
      <div class="grid2">
        <div class="field"><label for="ts_user">Логин TorrServer</label>
          <input id="ts_user" type="text" autocomplete="off"></div>
        <div class="field"><label for="ts_pass">Пароль TorrServer</label>
          <input id="ts_pass" type="password" autocomplete="off"></div>
      </div>
      <label class="check" for="ts_pass_clear"><input type="checkbox" id="ts_pass_clear"> Удалить ключ</label>
      <div class="field"><label for="ts_save_to_db">Сохранять торренты в списке</label>
        <select id="ts_save_to_db"><option value="1">Да</option><option value="0">Нет</option></select></div>
      <div class="field"><label for="ts_stream_host">Адрес потока для телевизора</label>
        <input id="ts_stream_host" type="text" placeholder="пусто = как адрес TorrServer">
        <div class="hint">Если на TorrServer включён пароль, ссылка потока для Chromecast содержит логин и пароль. На странице и в журнале она не показывается. Нужен сетевой адрес, не localhost.</div></div>
      <div class="field"><label for="jk_url">Адрес Jackett</label>
        <input id="jk_url" type="text" placeholder="http://IP:9117"></div>
      <div class="grid2">
        <div class="field"><label for="jk_api_key">Ключ API Jackett</label>
          <input id="jk_api_key" type="password" autocomplete="off"></div>
        <div class="field"><label for="jk_indexer">Индексатор</label>
          <input id="jk_indexer" type="text" placeholder="all"></div>
      </div>
      <label class="check" for="jk_api_key_clear"><input type="checkbox" id="jk_api_key_clear"> Удалить ключ</label>
      <div class="grid2">
        <div class="field"><label for="q_max_height">Максимальное разрешение</label>
          <select id="q_max_height"><option value="1080">1080</option><option value="720">720</option></select></div>
        <div class="field"><label for="q_min_seeders">Минимум сидов</label>
          <input id="q_min_seeders" type="number" min="0" max="100000"></div>
        <div class="field"><label for="q_max_size_gb">Максимальный размер фильма, ГБ</label>
          <input id="q_max_size_gb" type="number" min="1" max="2000" step="0.5"></div>
        <div class="field"><label for="q_max_size_ep_gb">Максимальный размер сезона, ГБ</label>
          <input id="q_max_size_ep_gb" type="number" min="1" max="2000" step="0.5"></div>
      </div>
      <div class="field"><label for="q_exclude">Исключить (через запятую)</label>
        <input id="q_exclude" type="text"></div>
      <div class="field"><label for="q_prefer">Предпочитать (через запятую)</label>
        <input id="q_prefer" type="text"></div>
      <div class="grid2">
        <div class="field"><label for="q_allow_mkv">Разрешать MKV</label>
          <select id="q_allow_mkv"><option value="1">Да, ниже MP4</option><option value="0">Нет</option></select></div>
        <div class="field"><label for="jk_results_max">Сколько вариантов предлагать</label>
          <input id="jk_results_max" type="number" min="1" max="10"></div>
      </div>
      <div class="field"><label for="q_lang_prefer">Предпочитать озвучку</label>
        <input id="q_lang_prefer" type="text"></div>
      <div class="grid2">
        <div class="field"><label for="tmdb_key">Ключ TMDB (необязательно)</label>
          <input id="tmdb_key" type="password" autocomplete="off"></div>
        <div class="field"><label for="tmdb_lang">Язык TMDB</label>
          <input id="tmdb_lang" type="text" placeholder="ru-RU"></div>
      </div>
      <label class="check" for="tmdb_key_clear"><input type="checkbox" id="tmdb_key_clear"> Удалить ключ</label>
      <div class="row">
        <button type="button" class="secondary" id="saveMedia">Сохранить</button>
        <button type="button" class="secondary" id="mediaCastCheck">Проверить Chromecast</button>
        <button type="button" class="secondary" id="mediaTsCheck">Проверить TorrServer</button>
        <button type="button" class="secondary" id="mediaJkCheck">Проверить Jackett</button>
      </div>
      <div id="mediaStatus" class="status"></div>
    </div>
  </details>

  <details>
    <summary>6. Настройка Home Assistant</summary>
    <div class="panel">
      <div class="field">
        <label for="ha_url">URL Home Assistant</label>
        <input id="ha_url" type="text" placeholder="http://192.168.x.x:8123">
      </div>
      <div class="field">
        <label for="ha_token">Long-Lived Access Token</label>
        <input id="ha_token" type="password" placeholder="токен (хранится локально)">
      </div>
      <div class="field">
        <label for="ha_aliases">Псевдонимы устройств (JSON)</label>
        <textarea id="ha_aliases" rows="5" placeholder='{"лампа зал":"light.zal","шторы":"cover.living"}'></textarea>
        <div class="hint">HA в runtime V4 пока отложен: настройки сохраняются для будущего подключения.</div>
      </div>
      <button type="button" class="secondary" id="saveHa">Сохранить HA</button>
      <div id="haStatus" class="status"></div>
    </div>
  </details>

  <details>
    <summary>7. Голосовые команды</summary>
    <div class="panel">
      <div class="hint" style="margin-bottom:0.75rem">Команда срабатывает, если фраза входит в сказанное
        (регистр, «ё» и знаки препинания не важны). Одна фраза на строку.</div>
      <div id="vcList"></div>
      <div class="field">
        <label>Голоса для команды «сменить голос»</label>
        <div class="hint">Пример: «<span id="vcExample">включи голос светлана</span>».</div>
        <div id="vcVoices"></div>
        <div class="row"><button type="button" class="secondary" id="vcAddVoice">+ Голос</button></div>
      </div>
      <div class="row">
        <button type="button" class="secondary" id="saveVc">Сохранить команды</button>
        <button type="button" class="secondary" id="resetVc">Вернуть по умолчанию</button>
      </div>
      <div id="vcStatus" class="status"></div>
    </div>
  </details>

  <details>
    <summary>8. Характер ассистента (промпт)</summary>
    <div class="panel">
      <div class="hint" style="margin-bottom:0.75rem">Как ассистент разговаривает: тон, длина ответов, манера.
        Формат ответа и управление музыкой добавляются автоматически — их здесь писать не нужно.</div>
      <div class="field">
        <label for="persona_gemini">Характер (Gemini)</label>
        <textarea id="persona_gemini" rows="12" style="width:100%;font-family:inherit"></textarea>
      </div>
      <div class="field">
        <label for="persona_groq">Характер для Groq (пусто — как у Gemini)</label>
        <textarea id="persona_groq" rows="6" style="width:100%;font-family:inherit"></textarea>
      </div>
      <div class="row">
        <button type="button" id="savePersona">Сохранить</button>
        <button type="button" class="secondary" id="cancelPersona">Отменить</button>
        <button type="button" class="secondary" id="defaultPersona">По умолчанию</button>
      </div>
      <div id="personaStatus" class="status"></div>
    </div>
  </details>

  <details>
    <summary>9. RAG (документы pi4)</summary>
    <div class="panel">
      <div class="field">
        <label for="rag_enabled">Поиск документов</label>
        <select id="rag_enabled">
          <option value="0">Выключен</option>
          <option value="1">Включён</option>
        </select>
      </div>
      <div class="field">
        <label for="rag_mcp_url">Адрес MCP</label>
        <input id="rag_mcp_url" type="text" maxlength="300" inputmode="url"
          autocapitalize="off" autocorrect="off" spellcheck="false"
          placeholder="http://&lt;LAN-адрес-pi4&gt;:8765/mcp">
      </div>
      <div class="field">
        <label for="rag_token">Токен</label>
        <input id="rag_token" type="password" autocomplete="off" placeholder="токен (хранится локально)">
      </div>
      <label class="check" for="rag_token_clear"><input type="checkbox" id="rag_token_clear"> Удалить ключ</label>
      <div class="hint">Служба на pi4, порт 8765, путь /mcp.
        Включать после приёмки RAG; пока выключено — ассистент документы не ищет.
        «Проверить» смотрит уже сохранённые адрес и токен, несохранённый ввод не используется.</div>
      <div class="row">
        <button type="button" class="secondary" id="saveRag">Сохранить</button>
        <button type="button" class="secondary" id="ragCheck">Проверить</button>
      </div>
      <div id="ragStatus" class="status" style="overflow-wrap:anywhere" aria-live="polite"></div>
    </div>
  </details>

  <footer id="footer">Загрузка…</footer>
</div>
<script>
function csrfToken() {
  const m = document.querySelector('meta[name=csrf]');
  return m ? (m.getAttribute('content') || '') : '';
}
async function api(path, opts) {
  opts = opts || {};
  const headers = Object.assign({}, opts.headers || {});
  const token = csrfToken();
  if (token) headers['X-CSRF'] = token;
  if (opts.body && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
  const r = await fetch(path, Object.assign({credentials: 'same-origin'}, opts, {headers}));
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || r.statusText || 'ошибка');
  return data;
}
const _statusTimers = {};
function setStatus(id, text, ok) {
  // ok=true/false — результат: время, вспышка; успех гаснет через 8 с. Иначе — «в процессе».
  const el = document.getElementById(id);
  if (!el) return;
  clearTimeout(_statusTimers[id]);
  const stamp = (ok === true || ok === false) && text
    ? ' · ' + new Date().toLocaleTimeString('ru-RU', {hour: '2-digit', minute: '2-digit', second: '2-digit'}) : '';
  el.textContent = (ok === true ? '✓ ' : ok === false ? '✗ ' : (text ? '⏳ ' : '')) + (text || '') + stamp;
  el.className = 'status' + (ok === true ? ' ok' : ok === false ? ' err' : ' busy');
  el.classList.remove('flash'); void el.offsetWidth; el.classList.add('flash');
  if (ok === true) _statusTimers[id] = setTimeout(() => { el.textContent = ''; }, 8000);
}
// Кнопка на время запроса недоступна и показывает «…»
async function withBusy(btn, fn) {
  if (btn && btn.disabled) return;
  const label = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = label + ' …'; }
  try { return await fn(); } finally { if (btn) { btn.disabled = false; btn.textContent = label; } }
}
function val(id) { return document.getElementById(id).value; }
function setVal(id, v) { const el = document.getElementById(id); if (el) el.value = v ?? ''; }

function collectTts() {
  return {
    tts_engine: val('tts_engine'),
    tts_voice_local: val('tts_voice_local'),
    tts_voice_google: val('tts_voice_google'),
    tts_google_model: val('tts_google_model'),
    tts_google_timeout: val('tts_google_timeout'),
    tts_gcloud_key: val('tts_gcloud_key'),
    tts_gcloud_voice: val('tts_gcloud_voice'),
    tts_yandex_key: val('tts_yandex_key'),
    tts_yandex_folder: val('tts_yandex_folder'),
    tts_yandex_voice: val('tts_yandex_voice'),
    tts_order: val('tts_order'),
    tts_attempts: val('tts_attempts'),
    tts_piper_voice: val('tts_piper_voice'),
  };
}
function collectCast() {
  return {
    tts_output: val('tts_output'),
    tts_public_base: val('tts_public_base'),
    tts_cast_uuid: val('tts_cast_uuid'),
    tts_cast_name: val('tts_cast_name'),
    tts_cast_host: val('tts_cast_host'),
    tts_cast_port: val('tts_cast_port') || '8009',
    tts_cast_room: val('tts_cast_room'),
    tts_music_confirm: val('tts_music_confirm'),
  };
}
function syncTtsOutputUi() {
  const cast = val('tts_output') === 'cast';
  document.getElementById('tts_public_wrap').style.display = cast ? '' : 'none';
  document.getElementById('tts_cast_wrap').style.display = cast ? '' : 'none';
  document.getElementById('tts_room_wrap').style.display = cast ? '' : 'none';
}
let _castDevices = [];
function renderCastPick() {
  const sel = document.getElementById('tts_cast_pick');
  sel.innerHTML = '';
  const cur = val('tts_cast_uuid');
  if (cur && !_castDevices.some(d => d.uuid === cur)) {
    _castDevices.unshift({ uuid: cur, name: val('tts_cast_name') || cur,
                           host: val('tts_cast_host'), port: val('tts_cast_port') || 8009, model: '' });
  }
  if (!_castDevices.length) {
    const o = document.createElement('option'); o.value = ''; o.textContent = '— нажмите «Найти устройства» —';
    sel.appendChild(o); return;
  }
  _castDevices.forEach(d => {
    const o = document.createElement('option'); o.value = d.uuid;
    o.textContent = d.name + (d.model ? ' (' + d.model + ')' : '') + (d.host ? ' — ' + d.host : '');
    sel.appendChild(o);
  });
  sel.value = cur || _castDevices[0].uuid;
  applyCastPick();
}
function applyCastPick() {
  const d = _castDevices.find(x => x.uuid === val('tts_cast_pick'));
  if (!d) return;
  setVal('tts_cast_uuid', d.uuid); setVal('tts_cast_name', d.name);
  setVal('tts_cast_host', d.host || ''); setVal('tts_cast_port', String(d.port || 8009));
  mediaSameHint();
}
let _mediaDevices = [];
function mediaDevList() {
  try {
    const raw = JSON.parse(val('media_cast_devices') || '[]');
    return Array.isArray(raw) ? raw.filter(d => d && d.uuid) : [];
  } catch (e) { return []; }
}
function writeMediaDevList(list) {
  const clean = (list || []).slice(0, 2).map(d => ({
    uuid: String(d.uuid || ''),
    name: String(d.name || ''),
    host: String(d.host || ''),
    port: String(d.port || 8009),
    alias: String(d.alias || '').trim(),
    default: !!d.default,
  })).filter(d => d.uuid);
  if (clean.length && !clean.some(d => d.default)) clean[0].default = true;
  setVal('media_cast_devices', JSON.stringify(clean));
  const def = clean.find(d => d.default) || clean[0];
  if (def) {
    setVal('media_cast_uuid', def.uuid); setVal('media_cast_name', def.name);
    setVal('media_cast_host', def.host || ''); setVal('media_cast_port', String(def.port || 8009));
  } else {
    setVal('media_cast_uuid', ''); setVal('media_cast_name', '');
    setVal('media_cast_host', ''); setVal('media_cast_port', '8009');
  }
  renderMediaDevList();
  mediaSameHint();
}
function renderMediaDevList() {
  const box = document.getElementById('mediaDevList');
  if (!box) return;
  const list = mediaDevList();
  box.innerHTML = '';
  if (!list.length) {
    box.innerHTML = '<div class="hint">Пока пусто — найдите Chromecast и нажмите «Добавить».</div>';
    return;
  }
  list.forEach((d, idx) => {
    const row = document.createElement('div');
    row.className = 'dev-row';
    row.innerHTML =
      '<div><div class="name"></div><div class="host"></div></div>' +
      '<input class="alias" type="text" maxlength="40" placeholder="псевдоним">' +
      '<label class="def"><input type="radio" name="media_cast_default"> по умолч.</label>' +
      '<button type="button" class="secondary">Удалить</button>';
    row.querySelector('.name').textContent = d.name || d.uuid;
    row.querySelector('.host').textContent = (d.host || '') + (d.port ? ':' + d.port : '');
    const alias = row.querySelector('input.alias');
    alias.value = d.alias || '';
    alias.addEventListener('change', () => {
      const cur = mediaDevList();
      if (!cur[idx]) return;
      cur[idx].alias = alias.value.trim();
      writeMediaDevList(cur);
    });
    const radio = row.querySelector('input[type=radio]');
    radio.checked = !!d.default;
    radio.addEventListener('change', () => {
      const cur = mediaDevList().map((x, i) => Object.assign({}, x, {default: i === idx}));
      writeMediaDevList(cur);
    });
    row.querySelector('button').onclick = () => {
      writeMediaDevList(mediaDevList().filter((_, i) => i !== idx));
    };
    box.appendChild(row);
  });
}
function renderMediaPick() {
  const sel = document.getElementById('media_cast_pick');
  if (!sel) return;
  sel.innerHTML = '';
  if (!_mediaDevices.length) {
    const o = document.createElement('option'); o.value = ''; o.textContent = '— нажмите «Найти устройства» —';
    sel.appendChild(o); return;
  }
  _mediaDevices.forEach(d => {
    const o = document.createElement('option'); o.value = d.uuid;
    o.textContent = d.name + (d.model ? ' — ' + d.model : '') + (d.host ? ' — ' + d.host : '');
    sel.appendChild(o);
  });
  sel.value = _mediaDevices[0].uuid;
}
function mediaSameHint() {
  const el = document.getElementById('mediaSameHint');
  if (!el) return;
  const sameUuid = val('tts_cast_uuid') && val('tts_cast_uuid') === val('media_cast_uuid');
  const sameHost = val('tts_cast_host') && val('tts_cast_host') === val('media_cast_host');
  el.textContent = (sameUuid || sameHost)
    ? 'Телевизор по умолчанию и колонка ответов — одно устройство: пока идёт видео, ответы звучат из динамика Pi.'
    : '';
}
function seedMediaDevicesFromLegacy() {
  let list = mediaDevList();
  const uuid = val('media_cast_uuid');
  if (!list.length && uuid) {
    list = [{
      uuid, name: val('media_cast_name') || uuid,
      host: val('media_cast_host') || '', port: val('media_cast_port') || '8009',
      alias: '', default: true,
    }];
    writeMediaDevList(list);
  } else {
    renderMediaDevList();
    mediaSameHint();
  }
}
function collectMedia() {
  const flag = id => document.getElementById(id).checked ? '1' : '0';
  writeMediaDevList(mediaDevList());
  return {
    media_cast_uuid: val('media_cast_uuid'), media_cast_name: val('media_cast_name'),
    media_cast_host: val('media_cast_host'), media_cast_port: val('media_cast_port') || '8009',
    media_cast_devices: val('media_cast_devices') || '[]',
    cast_default_volume: val('cast_default_volume'), cast_timeout_s: val('cast_timeout_s'),
    yt_enabled: val('yt_enabled'), yt_search_max: val('yt_search_max'),
    yt_max_duration_min: val('yt_max_duration_min'), yt_safe_search: val('yt_safe_search'),
    yt_skip_shorts: val('yt_skip_shorts'), yt_skip_live: val('yt_skip_live'),
    yt_channel_list_size: val('yt_channel_list_size'), yt_context_persist: val('yt_context_persist'),
    yt_music_exclude: val('yt_music_exclude'), yt_favorite_channels: val('yt_favorite_channels'),
    ts_url: val('ts_url'), ts_user: val('ts_user'), ts_pass: val('ts_pass'),
    ts_pass_clear: flag('ts_pass_clear'), ts_save_to_db: val('ts_save_to_db'),
    ts_stream_host: val('ts_stream_host'), jk_url: val('jk_url'), jk_api_key: val('jk_api_key'),
    jk_api_key_clear: flag('jk_api_key_clear'), jk_indexer: val('jk_indexer'),
    q_max_height: val('q_max_height'), q_exclude: val('q_exclude'), q_prefer: val('q_prefer'),
    q_min_seeders: val('q_min_seeders'), q_max_size_gb: val('q_max_size_gb'),
    q_max_size_ep_gb: val('q_max_size_ep_gb'), q_allow_mkv: val('q_allow_mkv'),
    q_lang_prefer: val('q_lang_prefer'), jk_results_max: val('jk_results_max'),
    tmdb_key: val('tmdb_key'), tmdb_key_clear: flag('tmdb_key_clear'), tmdb_lang: val('tmdb_lang'),
  };
}
function collectAudio() {
  return {
    audio_in_rate: val('audio_in_rate'),
    audio_threshold: val('audio_threshold'),
    audio_gain: val('audio_gain'),
    audio_wake_gain: val('audio_wake_gain'),
    audio_silence_sec: val('audio_silence_sec'),
    audio_max_sec: val('audio_max_sec'),
    audio_wake_threshold: val('audio_wake_threshold'),
    audio_retry_sec: val('audio_retry_sec'),
    audio_in_device: val('audio_in_device'),
    sound_cue_wake: val('sound_cue_wake'),
    sound_cue_accept: val('sound_cue_accept'),
    sound_cue_volume: val('sound_cue_volume'),
    wake_engine: val('wake_engine'),
    wake_model: val('wake_model'),
    wake_model_path: val('wake_model_path'),
    wake_phrases: val('wake_phrases'),
    wake_vosk_model: val('wake_vosk_model'),
    audio_out_device: val('audio_out_device'),
  };
}
function collectLms() {
  return {
    lms_url: val('lms_url'),
    lms_alias_hall: val('lms_alias_hall'),
    lms_alias_kitchen: val('lms_alias_kitchen'),
    lms_alias_office: val('lms_alias_office'),
    lms_default_room: val('lms_default_room'),
    lms_player_hall: val('lms_player_hall'),
    lms_player_kitchen: val('lms_player_kitchen'),
    lms_player_office: val('lms_player_office'),
    lms_playlists: val('lms_playlists'),
  };
}
function collectHa() {
  return { ha_url: val('ha_url'), ha_token: val('ha_token'), ha_aliases: val('ha_aliases') };
}

async function savePartial(payload, statusId) {
  const btn = document.activeElement && document.activeElement.tagName === 'BUTTON' ? document.activeElement : null;
  setStatus(statusId, 'Сохраняю…');
  return withBusy(btn, () => _savePartial(payload, statusId));
}
async function _savePartial(payload, statusId) {
  try {
    const r = await api('/api/settings', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    // показать то, что реально сохранено на сервере (а не то, что осталось в форме)
    const st = (r && r.settings) || {};
    const rejected = [];
    Object.keys(payload).forEach(k => {
      if (!(k in st)) return;
      if (!(r.saved && k in r.saved)) rejected.push(k);
      const el = document.getElementById(k);
      if (el && el.tagName !== 'TEXTAREA') setVal(k, st[k]);
    });
    if (typeof syncWakeUi === 'function') syncWakeUi();
    const summary = ('wake_model' in payload || 'wake_engine' in payload)
      ? ' · слово активации применится за 5 с (см. «Сейчас слушаю»)' : '';
    setStatus(statusId, rejected.length ? 'Сохранено, кроме: ' + rejected.join(', ') + ' (неверное значение)'
                                         : 'Сохранено' + summary, rejected.length === 0);
  } catch (e) {
    setStatus(statusId, String(e.message || e), false);
  }
}

let _voiceOptions = [];
function vcVoiceRow(name, target) {
  const row = document.createElement('div');
  row.className = 'row vc-voice';
  row.style.marginTop = '0.4rem';
  const inp = document.createElement('input');
  inp.type = 'text'; inp.value = name || ''; inp.placeholder = 'имя (как произносить)';
  inp.style.flex = '1 1 9rem'; inp.style.width = 'auto';
  const sel = document.createElement('select');
  sel.style.flex = '2 1 14rem'; sel.style.width = 'auto';
  _voiceOptions.forEach(([v, t]) => {
    const o = document.createElement('option'); o.value = v; o.textContent = t; sel.appendChild(o);
  });
  if (target && !_voiceOptions.some(([v]) => v === target)) {
    const o = document.createElement('option'); o.value = target; o.textContent = target; sel.appendChild(o);
  }
  sel.value = target || (_voiceOptions[0] || [''])[0];
  const del = document.createElement('button');
  del.type = 'button'; del.className = 'secondary'; del.textContent = '✕';
  del.onclick = () => row.remove();
  row.append(inp, sel, del);
  document.getElementById('vcVoices').appendChild(row);
}
function renderVoiceCommands(info, edgeVoices, googleVoices) {
  _voiceOptions = []
    .concat((edgeVoices || []).map(v => ['local:' + v.ShortName, 'Edge: ' + v.ShortName]))
    .concat((googleVoices || []).map(n => ['google:' + n, 'Google: ' + n]));
  const list = document.getElementById('vcList');
  list.innerHTML = '';
  let group = '';
  (info.commands || []).forEach(c => {
    if (c.group !== group) {
      group = c.group;
      const h = document.createElement('div');
      h.textContent = group; h.style.fontWeight = '600'; h.style.margin = '0.75rem 0 0.4rem';
      list.appendChild(h);
    }
    const f = document.createElement('div'); f.className = 'field';
    const l = document.createElement('label'); l.textContent = c.label; l.htmlFor = 'vc_' + c.key;
    const t = document.createElement('textarea');
    t.id = 'vc_' + c.key; t.dataset.key = c.key; t.className = 'vc-phrases';
    t.rows = Math.max(2, Math.min(5, (c.phrases || []).length));
    t.value = (c.phrases || []).join('\n');
    f.append(l, t); list.appendChild(f);
  });
  document.getElementById('vcVoices').innerHTML = '';
  Object.entries(info.voices || {}).forEach(([n, v]) => vcVoiceRow(n, v));
  const first = Object.keys(info.voices || {})[0];
  const vs = (info.commands || []).find(c => c.key === 'voice_set');
  if (first && vs && vs.phrases.length) document.getElementById('vcExample').textContent = vs.phrases[0] + ' ' + first;
}
function collectVoiceCommands() {
  const out = { voices: {} };
  document.querySelectorAll('.vc-phrases').forEach(t => {
    out[t.dataset.key] = t.value.split('\n').map(x => x.trim()).filter(Boolean);
  });
  document.querySelectorAll('.vc-voice').forEach(r => {
    const name = r.querySelector('input').value.trim().toLowerCase();
    const target = r.querySelector('select').value;
    if (name && target) out.voices[name] = target;
  });
  return { voice_commands: JSON.stringify(out) };
}

const TTS_NAMES = { edge: 'Edge (бесплатно)', google: 'Gemini TTS', gcloud: 'Google Cloud TTS',
                    yandex: 'Яндекс SpeechKit', offline: 'Офлайн-голос на Pi' };
function renderTtsOrder() {
  const box = document.getElementById('ttsOrderList');
  let order = (val('tts_order') || '').split(',').map(x => x.trim()).filter(x => TTS_NAMES[x]);
  Object.keys(TTS_NAMES).forEach(k => { if (!order.includes(k)) order.push(k); });
  box.innerHTML = '';
  order.forEach((k, i) => {
    const row = document.createElement('div');
    row.className = 'row'; row.style.margin = '0.2rem 0'; row.style.alignItems = 'center';
    const up = document.createElement('button'); up.type = 'button'; up.className = 'secondary'; up.textContent = '↑';
    const dn = document.createElement('button'); dn.type = 'button'; dn.className = 'secondary'; dn.textContent = '↓';
    up.disabled = i === 0; dn.disabled = i === order.length - 1;
    const move = d => { const o = order.slice(); [o[i], o[i + d]] = [o[i + d], o[i]]; setVal('tts_order', o.join(',')); renderTtsOrder(); };
    up.onclick = () => move(-1); dn.onclick = () => move(1);
    const lab = document.createElement('span'); lab.textContent = (i + 1) + '. ' + TTS_NAMES[k];
    row.append(up, dn, lab); box.appendChild(row);
  });
  setVal('tts_order', order.join(','));
}
const TTS_STATE = { ok: ['✅', 'работает'], error: ['❌', 'ошибка'], paused: ['⏸', 'пропускается'],
                    off: ['⚪', 'не настроен'], unknown: ['…', 'ещё не использовался'] };
function ago(ts, now) {
  if (!ts) return '';
  const d = Math.max(0, Math.round(now - ts));
  const t = new Date(ts * 1000).toLocaleTimeString('ru-RU', {hour: '2-digit', minute: '2-digit', second: '2-digit'});
  return t + (d < 3600 ? ' (' + (d < 60 ? d + ' с' : Math.round(d / 60) + ' мин') + ' назад)' : '');
}
async function loadTtsEngines() {
  const box = document.getElementById('ttsEngines');
  try {
    const r = await api('/api/tts/engines');
    box.innerHTML = '';
    (r.engines || []).forEach(e => {
      const [icon, word] = TTS_STATE[e.state] || ['?', e.state];
      const row = document.createElement('div');
      row.style.cssText = 'display:grid;grid-template-columns:1fr auto;gap:0.2rem 0.6rem;align-items:center;' +
                          'padding:0.4rem 0;border-bottom:1px solid rgba(127,127,127,.2)';
      let html = '<div><b>' + icon + ' ' + esc(TTS_NAMES[e.engine] || e.engine) + '</b>' +
        (e.detail ? ' <span style="color:var(--muted)">(' + esc(e.detail) + ')</span>' : '') +
        ' — ' + word;
      if (e.state === 'paused') html += ' ещё ' + e.paused_sec + ' с';
      if (e.state === 'off' && e.note) html += ': ' + esc(e.note);
      if (e.state === 'ok' && e.seconds) html += ', ' + e.seconds + ' с';
      if (e.last_ok) html += '<br><span style="color:var(--muted)">успешно: ' + ago(e.last_ok, r.now) + '</span>';
      if (e.error) {
        const fresh = e.error_at > e.last_ok || e.state !== 'ok';
        html += '<br><span style="color:' + (fresh ? 'var(--danger)' : 'var(--muted)') + '">последняя ошибка ' +
                esc(ago(e.error_at, r.now)) + ': ' + esc(e.error) + '</span>';
      }
      const short = { edge: 'Edge', google: 'Gemini TTS', gcloud: 'Google Cloud', yandex: 'Яндекс', offline: 'офлайн' };
      if (e.recovered && e.recover_n > 1) {
        html += '<br><span style="color:var(--ok)">восстановлено повтором (' + e.recover_n + ')</span>';
      }
      if (e.fallback) {
        html += '<br><span style="color:var(--muted)">ответил запасной движок (' +
                esc(short[e.fallback] || e.fallback) + ')' +
                (e.fallback_at ? ' ' + esc(ago(e.fallback_at, r.now)) : '') + '</span>';
      }
      html += '</div>';
      row.innerHTML = html;
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'secondary'; b.textContent = 'Проверить';
      b.disabled = e.state === 'off';
      b.onclick = async () => {
        b.disabled = true; b.textContent = '…';
        try {
          const t = await api('/api/tts/engine_test', { method: 'POST', headers: {'Content-Type': 'application/json'},
                                                         body: JSON.stringify({ engine: e.engine }) });
          setStatus('ttsStatus', (TTS_NAMES[e.engine] || e.engine) + ': ' +
                    (t.ok ? 'работает, ' + t.seconds + ' с' : 'ошибка — ' + (t.error || '?')), t.ok);
        } catch (err) { setStatus('ttsStatus', String(err.message || err), false); }
        loadTtsEngines();
      };
      row.appendChild(b);
      box.appendChild(row);
    });
  } catch (err) { box.textContent = 'Состояние недоступно: ' + (err.message || err); }
}
setInterval(() => {
  const el = document.getElementById('ttsEngines');
  if (el && el.offsetParent !== null) loadTtsEngines();
}, 5000);
const WAKE_PRESETS = { max: ['0.12', '5'], high: ['0.18', '3'], mid: ['0.25', '0'], low: ['0.4', '0'] };
function applyWakePreset() {
  const p = WAKE_PRESETS[val('wake_preset')];
  if (!p) return;
  setVal('audio_wake_threshold', p[0]); setVal('audio_wake_gain', p[1]);
  setStatus('audioStatus', 'Нажмите «Сохранить аудио», чтобы применить', true);
}
function syncWakePreset() {
  const t = parseFloat(val('audio_wake_threshold')), g = parseFloat(val('audio_wake_gain'));
  const hit = Object.keys(WAKE_PRESETS).find(k => Math.abs(parseFloat(WAKE_PRESETS[k][0]) - t) < 0.001 &&
                                                  Math.abs(parseFloat(WAKE_PRESETS[k][1]) - g) < 0.001);
  setVal('wake_preset', hit || '');
}
let _defaultPersona = '';
let _personaSaved = { persona_gemini: '', persona_groq: '' };
function fillPersona(s) {
  _personaSaved = { persona_gemini: s.persona_gemini || '', persona_groq: s.persona_groq || '' };
  setVal('persona_gemini', _personaSaved.persona_gemini || _defaultPersona);
  setVal('persona_groq', _personaSaved.persona_groq);
}
function syncTtsEngineUi() {
  const e = val('tts_engine');
  document.getElementById('tts_gcloud_wrap').style.display = e === 'gcloud' ? '' : 'none';
  document.getElementById('tts_yandex_wrap').style.display = e === 'yandex' ? '' : 'none';
}
function syncWakeUi() {
  const vosk = val('wake_engine') === 'vosk';
  document.getElementById('wake_oww_wrap').style.display = vosk ? 'none' : '';
  document.getElementById('wake_vosk_wrap').style.display = vosk ? '' : 'none';
  document.getElementById('wake_path_wrap').style.display = (!vosk && val('wake_model') === 'custom') ? '' : 'none';
}
function showWakeStatus(st) {
  const el = document.getElementById('wakeStatus');
  if (!st || !st.label) { el.textContent = 'Применяется при следующем ожидании слова активации (до 5 с).'; return; }
  el.textContent = 'Сейчас слушаю: ' + st.label +
    (st.error ? ' — выбранное «' + (st.wanted || '?') + '» не включилось: ' + st.error : '');
  el.style.color = st.error ? 'var(--danger)' : '';
}
function fillAudioDevices(list, s) {
  const devs = (list && list.devices) || [];
  [['audio_in_device', 'in'], ['audio_out_device', 'out']].forEach(([id, key]) => {
    const sel = document.getElementById(id);
    const cur = (s && s[id] !== undefined) ? s[id] : sel.value;
    sel.innerHTML = '';
    const d0 = document.createElement('option'); d0.value = ''; d0.textContent = 'Системное по умолчанию';
    sel.appendChild(d0);
    devs.filter(d => d[key] > 0).forEach(d => {
      const o = document.createElement('option'); o.value = d.name;
      o.textContent = d.name + ' (' + d.rate + ' Гц)'; sel.appendChild(o);
    });
    if (cur && !devs.some(d => d.name === cur)) {
      const o = document.createElement('option'); o.value = cur; o.textContent = cur + ' — не найдено'; sel.appendChild(o);
    }
    sel.value = cur || '';
  });
  if (list && list.error) setStatus('audioStatus', 'PortAudio: ' + list.error, false);
}

async function loadAll() {
  const data = await api('/api/settings');
  const s = data.settings || {};
  const mode = s.model_mode || 'auto';
  document.querySelectorAll('input[name=mode]').forEach(r => { r.checked = r.value === mode; });

  const localSel = document.getElementById('tts_voice_local');
  localSel.innerHTML = '';
  (data.edge_voices || []).forEach(v => {
    const o = document.createElement('option');
    o.value = v.ShortName; o.textContent = v.ShortName + ' — ' + (v.FriendlyName || '');
    localSel.appendChild(o);
  });
  const googleSel = document.getElementById('tts_voice_google');
  googleSel.innerHTML = '';
  (data.google_voices || []).forEach(name => {
    const o = document.createElement('option');
    o.value = name; o.textContent = name;
    googleSel.appendChild(o);
  });

  setVal('tts_engine', s.tts_engine || 'local');
  setVal('tts_voice_local', s.tts_voice_local);
  setVal('tts_voice_google', s.tts_voice_google);
  setVal('tts_output', s.tts_output === 'cast' ? 'cast' : 'local');
  setVal('tts_public_base', s.tts_public_base || '');
  Object.keys(s).forEach(k => {
    if (document.getElementById(k)) setVal(k, s[k]);
  });
  try {
    const pl = JSON.parse(s.lms_playlists || '{}');
    setVal('lms_playlists', JSON.stringify(pl, null, 2));
  } catch (e) { setVal('lms_playlists', s.lms_playlists || '{}'); }
  setVal('audio_devices', (data.audio_devices || []).join('\n') || 'нет данных');
  fillAudioDevices(data.audio_device_list, s);
  syncWakeUi();
  syncTtsEngineUi();
  renderTtsOrder();
  _defaultPersona = data.default_persona || '';
  fillPersona(s);
  loadTtsEngines();
  syncWakePreset();
  showWakeStatus(data.wake_status);
  syncTtsOutputUi();
  renderCastPick();
  seedMediaDevicesFromLegacy();
  renderVoiceCommands(data.voice_commands || {}, data.edge_voices, data.google_voices);
  document.getElementById('footer').textContent =
    'V' + (data.version || '?') + ' · порт ' + (data.port || '?') + ' · режим ' + mode;
}

let _sending = false;
async function sendQuestion() {
  if (_sending) return;
  const box = document.getElementById('question');
  const raw = box.value;
  const q = raw.trim();
  if (!q) { setStatus('chatStatus', 'Введите вопрос', false); return; }
  _sending = true;
  box.value = '';
  box.focus();
  const mode = document.querySelector('input[name=mode]:checked')?.value || 'auto';
  setStatus('chatStatus', 'Думаю…');
  try {
    await api('/api/settings', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ model_mode: mode, chat_speak: val('chat_speak') }),
    });
    const res = await api('/api/chat', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ text: q }),
    });
    setVal('answer', res.answer || '');
    setStatus('chatStatus', 'Ответ от ' + (res.provider || 'модели') + (res.spoken ? ' · озвучиваю' : ''), true);
  } catch (e) {
    if (!box.value.trim()) box.value = raw;
    box.focus();
    setStatus('chatStatus', String(e.message || e), false);
  } finally {
    _sending = false;
  }
}
document.getElementById('question').addEventListener('keydown', (event) => {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
  event.preventDefault();
  sendQuestion();
});
document.getElementById('clearBtn').onclick = () => {
  setVal('question', ''); setVal('answer', ''); setStatus('chatStatus', '');
};
document.getElementById('tts_output').addEventListener('change', syncTtsOutputUi);
document.getElementById('tts_cast_pick').addEventListener('change', applyCastPick);
document.getElementById('castFind').onclick = async () => {
  setStatus('castStatus', 'Ищу Chromecast в сети (5 с)…');
  try {
    const data = await api('/api/cast/devices');
    _castDevices = data.items || [];
    renderCastPick();
    setStatus('castStatus', 'Найдено колонок: ' + _castDevices.length, _castDevices.length > 0);
  } catch (e) { setStatus('castStatus', String(e.message || e), false); }
};
document.getElementById('ttsTest').onclick = async () => {
  setStatus('castStatus', 'Сохраняю и озвучиваю тестовую фразу…');
  try {
    await api('/api/settings', { method: 'POST', headers: {'Content-Type': 'application/json'},
                                 body: JSON.stringify(Object.assign(collectTts(), collectCast())) });
    const r = await api('/api/tts/test', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
    setStatus('castStatus', 'Готово за ' + r.seconds + ' с (вывод: ' + (r.output === 'cast' ? 'Chromecast' : 'динамик Pi') + ')', true);
  } catch (e) { setStatus('castStatus', String(e.message || e), false); }
};
document.getElementById('tts_engine').addEventListener('change', syncTtsEngineUi);
document.getElementById('savePersona').onclick = async () => {
  await savePartial({ persona_gemini: val('persona_gemini'), persona_groq: val('persona_groq') }, 'personaStatus');
  _personaSaved = { persona_gemini: val('persona_gemini'), persona_groq: val('persona_groq') };
};
document.getElementById('cancelPersona').onclick = () => {
  setVal('persona_gemini', _personaSaved.persona_gemini || _defaultPersona);
  setVal('persona_groq', _personaSaved.persona_groq);
  setStatus('personaStatus', 'Изменения отменены — показан сохранённый текст', true);
};
document.getElementById('defaultPersona').onclick = () => {
  setVal('persona_gemini', _defaultPersona);
  setVal('persona_groq', '');
  setStatus('personaStatus', 'Подставлен текст по умолчанию. Нажмите «Сохранить», чтобы применить', true);
};
document.getElementById('wake_preset').addEventListener('change', applyWakePreset);
document.getElementById('saveTts').onclick = () => savePartial(collectTts(), 'ttsStatus');
document.getElementById('saveCast').onclick = () => savePartial(collectCast(), 'castStatus');
document.getElementById('mediaFind').onclick = async () => {
  setStatus('mediaStatus', 'Ищу устройства (5 с)…');
  try {
    const data = await api('/api/cast/devices');
    _mediaDevices = data.items || [];
    renderMediaPick();
    setStatus('mediaStatus', 'Найдено устройств: ' + _mediaDevices.length, _mediaDevices.length > 0);
  } catch (e) { setStatus('mediaStatus', String(e.message || e), false); }
};
document.getElementById('mediaAddDev').onclick = () => {
  const d = _mediaDevices.find(x => x.uuid === val('media_cast_pick'));
  if (!d) { setStatus('mediaStatus', 'Сначала найдите и выберите устройство', false); return; }
  const list = mediaDevList();
  if (list.some(x => x.uuid === d.uuid)) { setStatus('mediaStatus', 'Это устройство уже в списке', false); return; }
  if (list.length >= 2) { setStatus('mediaStatus', 'Можно добавить не больше двух телевизоров', false); return; }
  list.push({
    uuid: d.uuid, name: d.name || d.uuid, host: d.host || '', port: String(d.port || 8009),
    alias: val('media_cast_alias').trim(), default: list.length === 0,
  });
  setVal('media_cast_alias', '');
  writeMediaDevList(list);
  setStatus('mediaStatus', 'Телевизор добавлен', true);
};
async function mediaProbe(path) {
  await savePartial(collectMedia(), 'mediaStatus');
  ['ts_pass_clear', 'jk_api_key_clear', 'tmdb_key_clear'].forEach(id => {
    const el = document.getElementById(id); if (el) el.checked = false;
  });
  const r = await api(path, { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
  setStatus('mediaStatus', r.message || '', !!r.ok);
}
document.getElementById('saveMedia').onclick = async () => {
  await savePartial(collectMedia(), 'mediaStatus');
  ['ts_pass_clear', 'jk_api_key_clear', 'tmdb_key_clear'].forEach(id => {
    const el = document.getElementById(id); if (el) el.checked = false;
  });
};
document.getElementById('mediaCastCheck').onclick = () => mediaProbe('/api/media/cast_check').catch(e => setStatus('mediaStatus', String(e.message || e), false));
document.getElementById('mediaTsCheck').onclick = () => mediaProbe('/api/media/torrserver_check').catch(e => setStatus('mediaStatus', String(e.message || e), false));
document.getElementById('mediaJkCheck').onclick = () => mediaProbe('/api/media/jackett_check').catch(e => setStatus('mediaStatus', String(e.message || e), false));
document.getElementById('chat_speak').addEventListener('change', () =>
  savePartial({ chat_speak: val('chat_speak') }, 'chatStatus'));
document.getElementById('saveAudio').onclick = () => savePartial(collectAudio(), 'audioStatus');
document.getElementById('wake_engine').addEventListener('change', syncWakeUi);
document.getElementById('wake_model').addEventListener('change', syncWakeUi);
document.getElementById('refreshAudio').onclick = async () => {
  setStatus('audioStatus', 'Обновляю…');
  try {
    const r = await api('/api/audio/devices');
    setVal('audio_devices', (r.lines || []).join('\n'));
    fillAudioDevices(r, null);
    if (!r.error) setStatus('audioStatus', 'Устройств: ' + (r.devices || []).length, true);
  } catch (e) { setStatus('audioStatus', String(e.message || e), false); }
};
document.getElementById('vcAddVoice').onclick = () => vcVoiceRow('', '');
document.getElementById('saveVc').onclick = () => savePartial(collectVoiceCommands(), 'vcStatus');
document.getElementById('resetVc').onclick = async () => {
  await savePartial({ voice_commands: '{}' }, 'vcStatus');
  const data = await api('/api/settings');
  renderVoiceCommands(data.voice_commands || {}, data.edge_voices, data.google_voices);
};

let _playlistCatalog = [];
function fillPlaylistSelect(items) {
  _playlistCatalog = items || [];
  const sel = document.getElementById('playlist_pick');
  sel.innerHTML = '';
  _playlistCatalog.forEach((p, i) => {
    const o = document.createElement('option');
    o.value = String(i);
    const tr = (p.tracks != null) ? (' · ' + p.tracks + ' тр.') : '';
    o.textContent = '[' + p.source + (p.kind ? '/' + p.kind : '') + '] ' + p.label + ' (' + p.id + ')' + tr;
    sel.appendChild(o);
  });
  if (!_playlistCatalog.length) {
    const o = document.createElement('option');
    o.textContent = 'Список пуст';
    o.disabled = true;
    sel.appendChild(o);
  }
}
function selectedPlaylist() {
  const sel = document.getElementById('playlist_pick');
  const i = parseInt(sel.value, 10);
  if (Number.isNaN(i) || !_playlistCatalog[i]) return null;
  return _playlistCatalog[i];
}
document.getElementById('playlist_pick').addEventListener('change', () => {
  const p = selectedPlaylist();
  if (!p) return;
  if (!val('pl_label')) setVal('pl_label', p.label || '');
});
document.getElementById('loadTidalPl').onclick = async () => {
  setStatus('plCheckStatus', 'Загрузка TIDAL…');
  try {
    const data = await api('/api/playlists/tidal');
    fillPlaylistSelect(data.items || []);
    setStatus('plCheckStatus', 'TIDAL: ' + (data.items || []).length + ' плейлистов', true);
  } catch (e) {
    setStatus('plCheckStatus', String(e.message || e), false);
  }
};
document.getElementById('loadLmsPl').onclick = async () => {
  setStatus('plCheckStatus', 'Загрузка LMS…');
  try {
    const data = await api('/api/playlists/lms');
    fillPlaylistSelect(data.items || []);
    setStatus('plCheckStatus', 'LMS: ' + (data.items || []).length + ' плейлистов', true);
  } catch (e) {
    setStatus('plCheckStatus', String(e.message || e), false);
  }
};
document.getElementById('verifyPl').onclick = async () => {
  const p = selectedPlaylist();
  if (!p) { setStatus('plCheckStatus', 'Сначала выберите плейлист', false); return; }
  setStatus('plCheckStatus', 'Проверка…');
  try {
    const data = await api('/api/playlists/verify', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ source: p.source, id: p.id }),
    });
    if (data.ok) {
      setStatus('plCheckStatus',
        'OK: ' + data.label + ' · id=' + data.id +
        (data.tracks != null ? (' · треков: ' + data.tracks) : '') +
        (data.note ? (' · ' + data.note) : ''), true);
      setVal('pl_label', data.label || val('pl_label'));
    } else {
      setStatus('plCheckStatus', data.error || 'недоступен', false);
    }
  } catch (e) {
    setStatus('plCheckStatus', String(e.message || e), false);
  }
};
document.getElementById('addPlAlias').onclick = async () => {
  const p = selectedPlaylist();
  const alias = val('pl_alias').trim();
  if (!p) { setStatus('plCheckStatus', 'Выберите плейлист', false); return; }
  if (!alias) { setStatus('plCheckStatus', 'Укажите голосовой псевдоним', false); return; }
  try {
    const data = await api('/api/playlists/alias', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        alias: alias,
        source: p.source,
        id: p.id,
        label: val('pl_label').trim() || p.label || alias,
        kind: p.kind || 'playlist',
        play_url: p.play_url || '',
      }),
    });
    setVal('lms_playlists', JSON.stringify(data.playlists || {}, null, 2));
    setStatus('plCheckStatus', 'Псевдоним «' + alias + '» добавлен', true);
    setVal('pl_alias', '');
  } catch (e) {
    setStatus('plCheckStatus', String(e.message || e), false);
  }
};
document.getElementById('saveLms').onclick = () => savePartial(collectLms(), 'lmsStatus');

document.getElementById('saveHa').onclick = () => savePartial(collectHa(), 'haStatus');

function collectRag() {
  const clear = document.getElementById('rag_token_clear');
  return {
    rag_enabled: val('rag_enabled'),
    rag_mcp_url: val('rag_mcp_url'),
    rag_token: val('rag_token'),
    rag_token_clear: clear && clear.checked ? '1' : '0',
  };
}
function setRagStatus(text, kind) {
  // kind: ok | err | busy | muted | ''
  const el = document.getElementById('ragStatus');
  if (!el) return;
  clearTimeout(_statusTimers['ragStatus']);
  const prefix = kind === 'ok' ? '✓ ' : kind === 'err' ? '✗ ' : kind === 'busy' ? '⏳ ' : '';
  el.textContent = prefix + (text || '');
  el.className = 'status' + (kind === 'ok' ? ' ok' : kind === 'err' ? ' err' : kind === 'busy' ? ' busy' : '');
  el.classList.remove('flash'); void el.offsetWidth; el.classList.add('flash');
  if (kind === 'ok' && text && text.indexOf('Сохранено') === 0) {
    _statusTimers['ragStatus'] = setTimeout(() => { el.textContent = ''; }, 8000);
  }
}
document.getElementById('saveRag').onclick = async () => {
  const btn = document.getElementById('saveRag');
  const checkBtn = document.getElementById('ragCheck');
  const payload = collectRag();
  await withBusy(btn, async () => {
    if (checkBtn) checkBtn.disabled = true;
    try {
      setRagStatus('Сохраняю…', 'busy');
      const r = await api('/api/settings', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(payload),
      });
      const saved = (r && r.saved) || {};
      const st = (r && r.settings) || {};
      if (st.rag_enabled !== undefined) setVal('rag_enabled', st.rag_enabled);
      if (st.rag_mcp_url !== undefined) setVal('rag_mcp_url', st.rag_mcp_url);
      if (st.rag_token !== undefined) setVal('rag_token', st.rag_token);
      const clear = document.getElementById('rag_token_clear');
      if (clear) clear.checked = false;
      let msg = '';
      let kind = 'ok';
      if (saved.rag_mcp_url === '_reject_url_') {
        msg = 'Адрес не сохранён: только локальная сеть и http. Прежний адрес не изменён.';
        kind = 'err';
        if (saved.rag_enabled !== undefined || saved.rag_token === '••••' || saved.rag_token === '') {
          msg += ' Остальные поля записаны.';
        }
      } else if (saved.rag_token === '_reject_token_') {
        msg = 'Токен не сохранён: пробелы внутри недопустимы.';
        kind = 'err';
      } else if (payload.rag_token_clear === '1') {
        msg = 'Сохранено. Токен удалён';
        if (payload.rag_token && !payload.rag_token.startsWith('••••')) {
          msg += ', набранный текст не записан';
        }
        msg += '.';
        if (payload.rag_enabled === '0') msg = 'Сохранено. Поиск ассистентом выключен. Токен удалён.';
      } else if (payload.rag_enabled === '0') {
        msg = 'Сохранено. Поиск ассистентом выключен.';
      } else {
        msg = 'Сохранено';
      }
      setRagStatus(msg, kind);
    } catch (e) {
      setRagStatus(String(e.message || e), 'err');
    } finally {
      if (checkBtn) checkBtn.disabled = false;
    }
  });
};
document.getElementById('ragCheck').onclick = async () => {
  const btn = document.getElementById('ragCheck');
  const saveBtn = document.getElementById('saveRag');
  await withBusy(btn, async () => {
    if (saveBtn) saveBtn.disabled = true;
    try {
      setRagStatus('Проверяю…', 'busy');
      const r = await api('/api/rag/check', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          rag_mcp_url: val('rag_mcp_url'),
          rag_token: val('rag_token'),
        }),
      });
      const health = r.health || 'unreachable';
      let text = r.message || '';
      let kind = 'err';
      if (health === 'ok') kind = 'ok';
      else if (health === 'degraded') kind = 'muted';
      else if (health === 'down' || health === 'unreachable') kind = 'err';
      if (r.assistant_off) text += (text ? ' ' : '') + 'Ассистент документы не ищет.';
      if (r.no_token) text += (text ? ' ' : '') + 'Токен не задан, список коллекций не запрашивался.';
      if (r.collections_note) text += (text ? ' ' : '') + r.collections_note;
      if (r.dirty_url) text += (text ? ' ' : '') + 'В поле несохранённый адрес, он не проверялся.';
      if (r.dirty_token) text += (text ? ' ' : '') + 'В поле несохранённый токен, он не проверялся.';
      setRagStatus(text || 'Нет связи.', kind);
    } catch (e) {
      setRagStatus('Нет связи.', 'err');
    } finally {
      if (saveBtn) saveBtn.disabled = false;
    }
  });
};

document.querySelectorAll('input[name=mode]').forEach(r => {
  r.addEventListener('change', async () => {
    try {
      await api('/api/settings', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ model_mode: r.value }),
      });
      setStatus('chatStatus', 'Режим: ' + r.value, true);
    } catch (e) {
      setStatus('chatStatus', String(e.message || e), false);
    }
  });
});

document.querySelectorAll('[data-cue]').forEach(b => b.onclick = async () => {
  try {
    await api('/api/settings', { method: 'POST', headers: {'Content-Type': 'application/json'},
                                 body: JSON.stringify(collectAudio()) });
    await api('/api/cue/test', { method: 'POST', headers: {'Content-Type': 'application/json'},
                                 body: JSON.stringify({ kind: b.dataset.cue }) });
  } catch (e) { setStatus('audioStatus', String(e.message || e), false); }
});

// Лента: голосовые запросы появляются в полях «Вопрос/Ответ», как при ручном вводе
let _lastActivity = 0;
let _activityPrimed = false;
const _stateText = { listening: '🎙 Слушаю…', thinking: '⏳ Думаю…', speaking: '🔊 Отвечаю…', idle: '' };
function esc(t) { const d = document.createElement('div'); d.textContent = t; return d.innerHTML; }
function addHistory(it) {
  const box = document.getElementById('history');
  const row = document.createElement('div');
  row.style.margin = '0 0 0.6rem';
  row.innerHTML = '<span style="color:var(--muted)">' + esc(it.time) + ' · ' +
    (it.source === 'voice' ? '🎤 голосом' : '⌨ текстом') + (it.provider ? ' · ' + esc(it.provider) : '') +
    '</span><br><b>' + esc(it.heard) + '</b><br>' + esc(it.answer);
  box.prepend(row);
  while (box.children.length > 15) box.lastChild.remove();
}
function showMeter(m) {
  if (!m) return;
  const $ = id => document.getElementById(id);
  // шкала уровня логарифмическая: 1 … 10000
  const lg = v => Math.max(0, Math.min(100, Math.log10(Math.max(1, v)) / 4 * 100));
  $('mLevel').style.width = lg(m.level) + '%';
  $('mThr').style.left = lg(m.threshold) + '%';
  $('mLevelTxt').textContent = Math.round(m.level) + ' / порог ' + Math.round(m.threshold) + ' · фон ' + Math.round(m.noise);
  $('mScore').style.width = Math.min(100, m.score * 100) + '%';
  $('mWake').style.left = Math.min(100, (m.wake || 0) * 100) + '%';
  $('mScoreTxt').textContent = m.score.toFixed(2) + ' / ' + (m.wake || 0).toFixed(2);
  $('mScore').style.background = (m.wake && m.score >= m.wake) ? '#16a34a' : '#22c55e';
}
async function pollActivity() {
  try {
    const r = await api('/api/activity?since=' + _lastActivity);
    (r.items || []).forEach(it => {
      addHistory(it);
      if (_activityPrimed && it.source === 'voice') {
        const qBox = document.getElementById('question');
        if (qBox && !qBox.value.trim()) setVal('question', it.heard);
        setVal('answer', it.answer);
        setStatus('chatStatus', '🎤 Голосом в ' + it.time + (it.provider ? ' · ' + it.provider : ''), true);
      }
    });
    _lastActivity = r.last_id || _lastActivity;
    _activityPrimed = true;
    document.getElementById('liveState').textContent = _stateText[r.state] || '';
    showMeter(r.meter);
    if (r.wake_status) showWakeStatus(r.wake_status);
  } catch (e) { /* служба перезапускается — попробуем позже */ }
  setTimeout(pollActivity, 1500);
}

loadAll().catch(e => {
  document.getElementById('footer').textContent = 'Ошибка загрузки: ' + e;
});
pollActivity();
</script>
</body>
</html>
'''

_server = None
_tts_server = None
_port = None
_tts_port: int | None = None
_start_time = time.time()
_lock = threading.Lock()


SECRET_KEYS = ('tts_gcloud_key', 'tts_yandex_key', 'ha_token', 'jk_api_key', 'ts_pass', 'tmdb_key', 'rag_token')
SECRET_MASK = '••••'


def _valid_http_url(value: str) -> bool:
    v = (value or '').strip()
    return v.startswith('http://') or v.startswith('https://')


def _valid_service_url(value: str) -> bool:
    """http(s)://host[:port] без логина в адресе и без чужих схем."""
    raw = (value or '').strip()
    if not raw or len(raw) > 300 or any(ch.isspace() for ch in raw):
        return False
    parsed = urlparse(raw)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    return True


def _valid_play_url(value: str) -> bool:
    v = (value or '').strip()
    return _valid_http_url(v) or v.startswith('tidal://')


def _default_persona() -> str:
    try:
        import assistant as asst
        return asst.DEFAULT_PERSONA.strip()
    except Exception:
        return ''


def _mask_secret(value: str) -> str:
    if not value:
        return ''
    if len(value) < 12:
        return SECRET_MASK
    return SECRET_MASK + value[-4:]


def _secret_raw(key: str) -> str:
    env_key = SECRET_ENV.get(key, '')
    if env_key:
        v = os.getenv(env_key, '').strip()
        if v:
            return v
        # RAG_TOKEN — только из окружения, без запасного пути через SQLite.
        if key == 'rag_token':
            return ''
    return (storage.get_setting(key, '') or '').strip()


def _rag_env_get(key: str, default: str = '') -> str:
    env_key = RAG_ENV.get(key, '')
    if env_key:
        return (os.environ.get(env_key, '') or '').strip() or default
    return default


def _get_settings() -> dict:
    out = dict(DEFAULT_SETTINGS)
    out['model_mode'] = storage.get_setting('model_mode', 'auto')
    for key, default in DEFAULT_SETTINGS.items():
        if key == 'model_mode':
            continue
        if key in RAG_ENV:
            out[key] = _rag_env_get(key, default)
            continue
        out[key] = storage.get_setting(key, default)
    for key in SECRET_KEYS:           # ключи не уходят в браузер
        v = _secret_raw(key)
        out[key] = _mask_secret(v)
    # Флаг и URL RAG — только из .env
    enabled = _rag_env_get('rag_enabled', '0').lower()
    out['rag_enabled'] = '1' if enabled in ('1', 'true', 'yes', 'on') else '0'
    out['rag_mcp_url'] = _rag_env_get('rag_mcp_url', '')
    return out


def _save_settings(payload: dict) -> dict:
    allowed = set(DEFAULT_SETTINGS) | {'model_mode'}
    saved = {}
    for sec in SECRET_KEYS:
        flag = str(payload.get(sec + '_clear', '')).strip().lower()
        if flag not in ('1', 'true', 'on'):
            continue
        env_key = SECRET_ENV.get(sec, '')
        try:
            if env_key:
                _env_set(env_key, '')
                os.environ.pop(env_key, None)
            storage.set_setting(sec, '')
            saved[sec] = ''
        except OSError as exc:
            print(f'[WEB] не очищен {env_key}: {exc}')
    for key, value in payload.items():
        if key not in allowed:
            continue
        if not isinstance(value, str):
            value = str(value)
        if key.startswith('audio_') and key not in ('audio_in_device', 'audio_out_device'):
            value = value.strip().replace(',', '.')
            try:
                float(value)
            except ValueError:
                continue
        if key == 'model_mode' and value not in ('auto', 'gemini', 'groq'):
            continue
        if key == 'tts_engine' and value not in ('local', 'google', 'gcloud', 'yandex'):
            continue
        if key == 'tts_attempts' and not (value.strip().isdigit() and 1 <= int(value) <= 5):
            continue
        if key in ('persona_gemini', 'persona_groq'):
            value = value.replace('\r\n', '\n').strip()
            if len(value) > 6000:
                continue
            if key == 'persona_gemini' and value == _default_persona():
                value = ''          # совпадает со встроенным — хранить пустым (обновления по умолчанию подхватятся)
        if key == 'tts_order' and not all(x.strip() in ('edge', 'google', 'gcloud', 'yandex', 'offline')
                                          for x in value.split(',') if x.strip()):
            continue
        if key == 'tts_piper_voice' and not re.fullmatch(r'[a-zA-Z_]+-[a-z0-9_]+-(x_low|low|medium|high)', value):
            continue
        if key in SECRET_KEYS and str(payload.get(key + '_clear', '')).strip().lower() in ('1', 'true', 'on'):
            saved[key] = ''
            continue
        if key in SECRET_KEYS and (value.startswith(SECRET_MASK) or not value.strip()):
            saved[key] = SECRET_MASK  # маска или пусто — ключ не меняется
            continue
        if key in SECRET_KEYS and value.strip():
            cleaned = value.strip()
            if key == 'rag_token' and any(ch.isspace() for ch in cleaned):
                saved[key] = '_reject_token_'
                continue
            env_key = SECRET_ENV[key]
            try:
                _env_set(env_key, cleaned)
                os.environ[env_key] = cleaned
                storage.set_setting(key, '')
                saved[key] = SECRET_MASK
            except OSError as exc:
                print(f'[WEB] не сохранён {env_key}: {exc}')
            continue
        if key == 'rag_enabled':
            flag = '1' if value.strip() in ('1', 'true', 'yes', 'on') else '0'
            try:
                _env_set('RAG_ENABLED', flag)
                os.environ['RAG_ENABLED'] = flag
                saved[key] = flag
            except OSError as exc:
                print(f'[WEB] не сохранён RAG_ENABLED: {exc}')
            continue
        if key == 'rag_mcp_url':
            url = value.strip()
            if url:
                try:
                    import rag_client
                    rag_client.validate_mcp_url(url, expect_path='/mcp')
                except Exception:
                    saved[key] = '_reject_url_'
                    continue
            try:
                _env_set('RAG_MCP_URL', url)
                if url:
                    os.environ['RAG_MCP_URL'] = url
                else:
                    os.environ.pop('RAG_MCP_URL', None)
                saved[key] = url
            except OSError as exc:
                print(f'[WEB] не сохранён RAG_MCP_URL: {exc}')
            continue
        if key in ('sound_cue_wake', 'sound_cue_accept') and value not in ('0', '1'):
            continue
        if key == 'sound_cue_volume' and not (value.strip().isdigit() and 0 <= int(value) <= 100):
            continue
        if key == 'wake_engine' and value not in ('oww', 'vosk'):
            continue
        if key == 'wake_model' and value not in ('hey_jarvis', 'alexa', 'hey_mycroft', 'hey_rhasspy', 'custom'):
            continue
        if key in ('wake_model_path', 'wake_vosk_model') and value.strip() and not value.strip().startswith('/'):
            continue
        if key == 'chat_speak' and value not in ('0', '1'):
            continue
        if key == 'tts_output' and value not in ('local', 'cast'):
            continue
        if key == 'tts_cast_room' and value not in ('', 'hall', 'kitchen', 'office'):
            continue
        if key == 'tts_music_confirm' and value not in ('none', 'fast', 'full'):
            continue
        if key == 'tts_cast_port' and not value.strip().isdigit():
            continue
        if key == 'tts_cast_host' and value.strip() and not all(
                c.isalnum() or c in '.-:' for c in value.strip()):
            continue
        if key in ('lms_url', 'ha_url', 'tts_public_base') and value.strip() and not _valid_http_url(value):
            continue
        if key == 'tts_output_room' and value not in ('hall', 'kitchen', 'office'):
            continue
        if key == 'lms_default_room' and value not in ('', 'hall', 'kitchen', 'office'):
            continue
        if key == 'media_cast_devices':
            try:
                raw = json.loads(value or '[]')
            except Exception:
                continue
            if not isinstance(raw, list) or len(raw) > 2:
                continue
            clean = []
            for item in raw:
                if not isinstance(item, dict):
                    continue
                uuid = str(item.get('uuid') or '').strip()
                if not uuid:
                    continue
                host = str(item.get('host') or '').strip()
                if host and not all(c.isalnum() or c in '.-:' for c in host):
                    continue
                port = str(item.get('port') or '8009').strip()
                if not port.isdigit():
                    continue
                alias = str(item.get('alias') or '').strip()[:40]
                clean.append({
                    'uuid': uuid,
                    'name': str(item.get('name') or uuid)[:80],
                    'host': host,
                    'port': port,
                    'alias': alias,
                    'default': bool(item.get('default')),
                })
            if clean and not any(x.get('default') for x in clean):
                clean[0]['default'] = True
            value = json.dumps(clean, ensure_ascii=False)
            storage.set_setting(key, value)
            saved[key] = value
            if clean:
                def_dev = next((x for x in clean if x.get('default')), clean[0])
                for field, src in (
                    ('media_cast_uuid', 'uuid'),
                    ('media_cast_name', 'name'),
                    ('media_cast_host', 'host'),
                    ('media_cast_port', 'port'),
                ):
                    storage.set_setting(field, str(def_dev.get(src) or ''))
                    saved[field] = str(def_dev.get(src) or '')
            continue
        if key in (
            'yt_enabled', 'yt_safe_search', 'yt_skip_shorts', 'yt_skip_live',
            'yt_context_persist', 'ts_save_to_db', 'q_allow_mkv',
        ) and value not in ('0', '1'):
            continue
        if key == 'yt_channel_list_size' and not (value.strip().isdigit() and 5 <= int(value) <= 100):
            continue
        if key == 'yt_favorite_channels':
            try:
                raw = json.loads(value or '[]')
            except Exception:
                continue
            if not isinstance(raw, list) or len(raw) > 40:
                continue
            clean_fav = []
            for item in raw:
                if isinstance(item, dict):
                    name = str(item.get('name') or '').strip()[:80]
                    cid = str(item.get('id') or item.get('url') or item.get('channel_id') or '').strip()[:120]
                    if name and cid:
                        clean_fav.append({'name': name, 'id': cid})
            value = json.dumps(clean_fav, ensure_ascii=False)
        if key == 'yt_search_max' and not (value.strip().isdigit() and 1 <= int(value) <= 10):
            continue
        if key == 'yt_max_duration_min' and not (value.strip().isdigit() and 0 <= int(value) <= 600):
            continue
        if key == 'cast_timeout_s' and not (value.strip().isdigit() and 3 <= int(value) <= 60):
            continue
        if key == 'cast_default_volume' and value.strip() and not (value.strip().isdigit() and 0 <= int(value) <= 100):
            continue
        if key == 'media_cast_port' and not value.strip().isdigit():
            continue
        if key == 'media_cast_host' and value.strip() and not all(
                c.isalnum() or c in '.-:' for c in value.strip()):
            continue
        if key == 'q_max_height' and value not in ('720', '1080'):
            continue
        if key == 'q_min_seeders' and not (value.strip().isdigit() and 0 <= int(value) <= 100000):
            continue
        if key in ('q_max_size_gb', 'q_max_size_ep_gb'):
            if not re.fullmatch(r'\d+(\.\d+)?', value.strip() or ''):
                continue
            if not 1 <= float(value) <= 2000:
                continue
        if key == 'jk_results_max' and not (value.strip().isdigit() and 1 <= int(value) <= 10):
            continue
        if key == 'jk_indexer' and value.strip() and not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', value.strip()):
            continue
        if key == 'tmdb_lang' and value.strip() and not re.fullmatch(r'[A-Za-z]{2}(-[A-Za-z]{2})?', value.strip()):
            continue
        if key in ('q_exclude', 'q_prefer', 'q_lang_prefer', 'ts_user') and (
                len(value) > 400 or any(ord(ch) < 32 for ch in value)):
            continue
        if key in ('ts_url', 'jk_url', 'ts_stream_host') and value.strip() and not _valid_service_url(value):
            continue
        if key == 'voice_commands':
            try:
                import voice_commands as vc
                value = json.dumps(vc.validate(value), ensure_ascii=False)
            except Exception:
                continue
        if key == 'lms_playlists':
            try:
                parsed = json.loads(value or '{}')
                if not isinstance(parsed, dict):
                    continue
                value = json.dumps(parsed, ensure_ascii=False)
            except Exception:
                continue
        storage.set_setting(key, value.strip() if isinstance(value, str) else value)
        saved[key] = value
        if key == 'model_mode':
            try:
                import assistant as asst
                asst.set_model_mode(value)
            except Exception:
                pass
    return saved


_EDGE_VOICES_CACHE: list[dict] | None = None
_EDGE_VOICES_AT = 0.0
_EDGE_VOICES_TTL = 86400.0
_EDGE_VOICES_FALLBACK = [{'ShortName': 'ru-RU-DmitryNeural', 'FriendlyName': 'Dmitry', 'Locale': 'ru-RU'}]


def _edge_voices() -> list[dict]:
    global _EDGE_VOICES_CACHE, _EDGE_VOICES_AT
    now = time.time()
    if _EDGE_VOICES_CACHE is not None and now - _EDGE_VOICES_AT < _EDGE_VOICES_TTL:
        return _EDGE_VOICES_CACHE
    try:
        import asyncio
        import edge_tts

        async def _list():
            return await asyncio.wait_for(edge_tts.list_voices(), timeout=10.0)

        voices = asyncio.run(_list())
        ru = [v for v in voices if str(v.get('Locale', '')).startswith('ru')]
        ru.sort(key=lambda v: v.get('ShortName', ''))
        out = [
            {
                'ShortName': v.get('ShortName', ''),
                'FriendlyName': v.get('FriendlyName', ''),
                'Locale': v.get('Locale', ''),
            }
            for v in ru
        ]
        _EDGE_VOICES_CACHE = out or list(_EDGE_VOICES_FALLBACK)
        _EDGE_VOICES_AT = now
        return _EDGE_VOICES_CACHE
    except Exception as exc:
        print('[WEB] edge-tts list_voices:', type(exc).__name__, exc)
        return list(_EDGE_VOICES_FALLBACK)


def _audio_devices() -> list[str]:
    try:
        import audio_io
        devs = audio_io.list_devices()
        if not devs:
            err = audio_io.last_error()
            return [f'PortAudio недоступен: {err}' if err else 'устройства не найдены']
        return [f"{d['index']}: {d['name']}  in={d['in']} out={d['out']} {d['rate']} Гц" for d in devs]
    except Exception as exc:
        return [f'недоступно: {type(exc).__name__}']


def _wake_status() -> dict:
    try:
        import wakeword
        return wakeword.status()
    except Exception as exc:
        return {'error': f'{type(exc).__name__}: {exc}'}


def _audio_device_list() -> dict:
    try:
        import audio_io
        return {'devices': audio_io.list_devices(), 'error': audio_io.last_error()}
    except Exception as exc:
        return {'devices': [], 'error': f'{type(exc).__name__}: {exc}'}


def _voice_commands_info() -> dict:
    try:
        import voice_commands as vc
        cmds = vc.load()
        return {'commands': vc.describe(), 'voices': cmds.get('voices', {})}
    except Exception as exc:
        return {'commands': [], 'voices': {}, 'error': str(exc)}


def _version() -> str:
    try:
        return Path(__file__).with_name('VERSION').read_text(encoding='utf-8').strip()
    except Exception:
        return 'unknown'


def _handler_test_mode() -> bool:
    return os.getenv('WEBUI_HANDLER_TEST', '').strip() == '1'


def _chromecast_allow_ips() -> set[str]:
    raw = os.getenv('CHROMECAST_TTS_ALLOW_IP', '').strip()
    if not raw:
        return set()
    return {p.strip() for p in raw.split(',') if p.strip()}


def _health_payload() -> dict:
    db_ok = False
    try:
        with storage._db() as con:
            con.execute('SELECT 1').fetchone()
        db_ok = True
    except Exception:
        pass
    return {
        'ok': bool(db_ok),
        'version': _version(),
        'uptime_sec': int(time.time() - _start_time),
        'db_ok': db_ok,
        'admin_port': _port,
        'admin_listener': _server is not None,
        'tts_port': _tts_port,
        'tts_listener': _tts_server is not None,
        'audio_loop_unix': activity.audio_loop_unix(),
    }


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """Ограничение одновременных соединений без внешних зависимостей."""

    def __init__(self, *args, max_workers: int | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._max_workers = max_workers or WEBUI_MAX_CONNECTIONS
        self._sem = threading.BoundedSemaphore(self._max_workers)

    def process_request(self, request, client_address):
        if not self._sem.acquire(blocking=False):
            try:
                close = getattr(request, 'close', None)
                if callable(close):
                    close()
            except OSError:
                pass
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._sem.release()


def _tts_cache_path(wav: bool) -> Path:
    try:
        import assistant as _a
        return Path(_a.TTS_CACHE_WAV if wav else _a.TTS_CACHE_MP3)
    except Exception:
        try:
            import assistant as _a2
            base = Path(_a2.TTS_CACHE_DIR)
        except Exception:
            base = Path(os.getenv('TTS_CACHE_DIR', '/run/gemini-assistant/tts'))
        return base / ('last.wav' if wav else 'last.mp3')


def _send_tts_file(handler: BaseHTTPRequestHandler, path: str) -> None:
    wav = path.endswith('.wav')
    f = _tts_cache_path(wav)
    if not f.is_file():
        data = json.dumps({'error': 'Файл озвучки ещё не создан'}, ensure_ascii=False).encode('utf-8')
        handler.send_response(404)
        handler.send_header('Content-Type', 'application/json; charset=utf-8')
        handler.send_header('Content-Length', str(len(data)))
        handler.send_header('Cache-Control', 'no-store')
        handler.end_headers()
        handler.wfile.write(data)
        return
    data = f.read_bytes()
    handler.send_response(200)
    handler.send_header('Content-Type', 'audio/wav' if wav else 'audio/mpeg')
    handler.send_header('Content-Length', str(len(data)))
    handler.send_header('Cache-Control', 'no-store')
    handler.end_headers()
    handler.wfile.write(data)


class Handler(BaseHTTPRequestHandler):
    server_version = 'GeminiAssistantWebUI/1.0'
    listener_mode = 'admin'

    def log_message(self, fmt, *args):
        print('[WEB]', self.address_string(), fmt % args)

    def handle(self):
        try:
            if self.connection:
                self.connection.settimeout(READ_TIMEOUT_SEC)
            super().handle()
        except (TimeoutError, socket.timeout):
            try:
                self.close_connection = True
            except Exception:
                pass

    def _handler_incomplete(self) -> bool:
        if not _handler_test_mode():
            return False
        return not hasattr(self, 'server') or self.server is None

    def _reject_oversized_body(self) -> bool:
        hdrs = getattr(self, 'headers', None)
        try:
            length = int((hdrs.get('Content-Length') if hdrs else None) or 0)
        except (TypeError, ValueError, AttributeError):
            length = 0
        if length > MAX_BODY_BYTES:
            self._json(413, {'error': f'Тело запроса больше {MAX_BODY_BYTES} байт'})
            return True
        return False

    def _client_ip(self) -> str:
        if self._handler_incomplete():
            return '127.0.0.1'
        addr = self.client_address[0]
        return addr[7:] if isinstance(addr, str) and addr.startswith('::ffff:') else str(addr)

    def _host_ok(self) -> bool:
        if self._handler_incomplete():
            return True
        h = (self.headers.get('Host') or '').strip().lower()
        if h.startswith('[') and ']' in h:
            h = h[1:h.index(']')]
        elif h.count(':') == 1:
            h = h.rsplit(':', 1)[0]
        try:
            ipaddress.ip_address(h)
            return True
        except ValueError:
            pass
        n = socket.gethostname().lower()
        allowed = {n, f'{n}.local', f'{n}.lan', f'{n}.home', f'{n}.home.arpa', 'localhost'} | _web_hosts_extra()
        if h in allowed:
            return True
        return h in _local_ips()

    def _same_origin(self) -> bool:
        if self._handler_incomplete():
            return True
        origin = self.headers.get('Origin')
        if not origin:
            return True
        return urlparse(origin).netloc == self.headers.get('Host', '')

    def _session(self) -> dict | None:
        if self._handler_incomplete():
            return {'csrf': 'test', 'exp': time.time() + SESS_TTL}
        if not _password_configured():
            return None
        ck = http.cookies.SimpleCookie()
        try:
            ck.load(self.headers.get('Cookie', ''))
        except http.cookies.CookieError:
            return None
        token = ck[SESSION_COOKIE].value if SESSION_COOKIE in ck else ''
        now_ = time.time()
        with SESS_LOCK:
            sess = SESS.get(token)
            if sess and sess['exp'] > now_:
                return sess
            SESS.pop(token, None)
        return None

    def _public_api(self, path: str, method: str) -> bool:
        if self.listener_mode == 'tts':
            return False
        if method == 'GET' and path == '/api/health':
            return True
        return False

    def _send(self, code: int, body: bytes, content_type: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict, extra: dict | None = None):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self._send(code, data, 'application/json; charset=utf-8', extra)

    def _json_internal_error(self, exc: BaseException) -> None:
        traceback.print_exception(type(exc), exc, exc.__traceback__)
        self._json(500, {'error': INTERNAL_ERROR})

    def _read_json(self) -> dict:
        length = int(self.headers.get('Content-Length') or 0)
        if length > MAX_BODY_BYTES:
            raise ValueError(f'Тело запроса больше {MAX_BODY_BYTES} байт')
        raw = self.rfile.read(length) if length else b'{}'
        try:
            data = json.loads(raw.decode('utf-8') or '{}')
        except json.JSONDecodeError:
            raise ValueError('Некорректный JSON')
        if not isinstance(data, dict):
            raise ValueError('Ожидался объект JSON')
        return data

    def do_GET(self):
        try:
            self._do_GET()
        except Exception as exc:
            try:
                self._json_internal_error(exc)
            except Exception:
                pass

    def _do_GET(self):
        if self._reject_oversized_body():
            return
        path = urlparse(self.path).path
        if not self._host_ok():
            self._json(403, {'error': 'неизвестное имя хоста'})
            return
        if (not self._handler_incomplete() and not self._public_api(path, 'GET')
                and path.startswith('/api/')):
            if not _password_configured():
                self._json(401, {'error': 'сначала задайте пароль WebUI'})
                return
            if not self._session():
                self._json(401, {'error': 'нужен вход'})
                return
        if path in ('/', '/index.html'):
            if not _password_configured():
                body = _setup_html().encode('utf-8')
                self._send(200, body, 'text/html; charset=utf-8')
                return
            sess = self._session()
            if not sess:
                body = _login_html().encode('utf-8')
                self._send(200, body, 'text/html; charset=utf-8')
                return
            page = PAGE_HTML.replace('__CSRF__', html.escape(sess.get('csrf', '')))
            body = page.encode('utf-8')
            self._send(200, body, 'text/html; charset=utf-8')
            return
        if path == '/api/settings':
            self._json(200, {
                'settings': _get_settings(),
                'edge_voices': _edge_voices(),
                'google_voices': GEMINI_VOICES,
                'audio_devices': _audio_devices(),
                'audio_device_list': _audio_device_list(),
                'wake_status': _wake_status(),
                'version': _version(),
                'port': _port,
                'voice_commands': _voice_commands_info(),
                'default_persona': _default_persona(),
            })
            return
        if path == '/api/tts/engines':
            try:
                import assistant as asst
                self._json(200, {'engines': asst.tts_status(), 'now': time.time()})
            except Exception as exc:
                self._json_internal_error(exc)
            return
        if path == '/api/health':
            self._json(200, _health_payload())
            return
        if path == '/api/playlists/search':
            try:
                qs = parse_qs(urlparse(self.path).query)
                q = (qs.get('q') or [''])[0]
                import music_lms as m
                items = m.search_playlists(q)
                self._json(200, {'items': items, 'query': q})
            except Exception as exc:
                self._json_internal_error(exc)
            return
        if path == '/api/playlists/lms':
            try:
                import music_lms as m
                items = m.list_lms_playlists()
                self._json(200, {'items': items, 'count': len(items)})
            except Exception as exc:
                self._json_internal_error(exc)
            return
        if path == '/api/playlists/tidal':
            try:
                import music_lms as m
                items = m.list_tidal_playlists()
                self._json(200, {'items': items, 'count': len(items)})
            except Exception as exc:
                self._json_internal_error(exc)
            return
        if path == '/api/tidal/status':
            import music_lms as m
            self._json(200, m.tidal_status(reload=('reload=1' in (urlparse(self.path).query or ''))))
            return
        if path == '/api/activity':
            import activity
            qs = parse_qs(urlparse(self.path).query)
            try:
                since = int((qs.get('since') or ['0'])[0])
            except ValueError:
                since = 0
            snap = activity.snapshot(since)
            snap['wake_status'] = _wake_status()
            self._json(200, snap)
            return
        if path == '/api/audio/devices':
            import audio_io
            audio_io.refresh()
            self._json(200, {'lines': _audio_devices(), **_audio_device_list()})
            return
        if path == '/api/cast/devices':
            try:
                import cast_out
                items = cast_out.discover(5.0)
                self._json(200, {'items': items, 'count': len(items)})
            except Exception as exc:
                self._json_internal_error(exc)
            return
        if path in ('/api/tts/last.mp3', '/api/tts/last.wav'):
            if self.listener_mode == 'admin':
                self._json(404, {'error': 'not found'})
                return
            _send_tts_file(self, path)
            return
        self._json(404, {'error': 'not found'})

    def do_POST(self):
        try:
            self._do_POST()
        except Exception as exc:
            try:
                self._json_internal_error(exc)
            except Exception:
                pass

    def _read_form(self) -> dict[str, list[str]]:
        length = int(self.headers.get('Content-Length') or 0)
        if length > MAX_BODY_BYTES:
            self._json(413, {'error': f'Тело запроса больше {MAX_BODY_BYTES} байт'})
            return {}
        raw = self.rfile.read(length) if length else b''
        return parse_qs(raw.decode('utf-8', errors='replace'))

    def _set_session_cookie(self, token: str) -> dict[str, str]:
        return {'Set-Cookie': f'{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESS_TTL}'}

    def _do_POST(self):
        if self._reject_oversized_body():
            return
        path = urlparse(self.path).path
        if not self._host_ok():
            self._json(403, {'error': 'неизвестное имя хоста'})
            return
        if path in ('/login', '/setpw'):
            if not self._same_origin():
                self._send(403, 'чужой Origin'.encode('utf-8'), 'text/plain; charset=utf-8')
                return
        elif not self._same_origin():
            self._json(403, {'error': 'чужой Origin'})
            return
        if path == '/login':
            ip, now_ = self._client_ip(), time.time()
            with SESS_LOCK:
                f = FAILS.get(ip)
            if f and f[0] >= FAIL_MAX and f[1] > now_:
                body = _login_html(f'Слишком много попыток — подождите {int(f[1] - now_) // 60 + 1} мин')
                self._send(429, body.encode('utf-8'), 'text/html; charset=utf-8')
                return
            q = self._read_form()
            pw = (q.get('password') or [''])[0]
            if not _password_configured():
                self._send(303, b'', 'text/html; charset=utf-8', {'Location': '/'})
                return
            if pw and _verify_password(pw):
                token = secrets.token_urlsafe(24)
                with SESS_LOCK:
                    FAILS.pop(ip, None)
                    for k in [k for k, v in SESS.items() if v['exp'] < now_]:
                        SESS.pop(k, None)
                    SESS[token] = {'exp': now_ + SESS_TTL, 'csrf': secrets.token_urlsafe(24), 'ip': ip}
                self._send(303, b'', 'text/html; charset=utf-8', {'Location': '/', **self._set_session_cookie(token)})
                return
            n = (f[0] if f and f[1] > now_ else 0) + 1
            with SESS_LOCK:
                FAILS[ip] = [n, now_ + FAIL_BLOCK]
            self._send(403, _login_html('Неверный пароль').encode('utf-8'), 'text/html; charset=utf-8')
            return
        if path == '/setpw':
            with SETPW_LOCK:
                if _password_configured():
                    self._send(403, _login_html('Пароль уже задан — войдите').encode('utf-8'), 'text/html; charset=utf-8')
                    return
                q = self._read_form()
                pw = (q.get('password') or [''])[0]
                pw2 = (q.get('password2') or [''])[0]
                if len(pw) < 6:
                    self._send(400, _setup_html('Пароль короче 6 символов').encode('utf-8'), 'text/html; charset=utf-8')
                    return
                if pw != pw2:
                    self._send(400, _setup_html('Пароли не совпадают').encode('utf-8'), 'text/html; charset=utf-8')
                    return
                _store_password_hash(pw)
            now_ = time.time()
            token = secrets.token_urlsafe(24)
            with SESS_LOCK:
                SESS[token] = {'exp': now_ + SESS_TTL, 'csrf': secrets.token_urlsafe(24), 'ip': self._client_ip()}
            self._send(303, b'', 'text/html; charset=utf-8', {'Location': '/', **self._set_session_cookie(token)})
            return
        ctype = (self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
        if ctype != 'application/json':
            self._json(415, {'error': 'Нужен Content-Type: application/json'})
            return
        if not self._handler_incomplete():
            if not _password_configured():
                self._json(401, {'error': 'сначала задайте пароль WebUI'})
                return
            sess = self._session()
            if not sess:
                self._json(401, {'error': 'нужен вход'})
                return
        else:
            sess = self._session()
        if not self._handler_incomplete() and not hmac.compare_digest(self.headers.get('X-CSRF', ''), sess.get('csrf', '')):
            self._json(403, {'error': 'неверный CSRF-токен'})
            return
        try:
            payload = self._read_json()
        except ValueError as exc:
            self._json(400, {'error': str(exc)})
            return
        if path == '/api/settings':
            saved = _save_settings(payload)
            self._json(200, {'ok': True, 'saved': saved, 'settings': _get_settings()})
            return
        if path == '/api/chat':
            text = str(payload.get('text') or '').strip()
            if not text:
                self._json(400, {'error': 'Пустой текст'})
                return
            try:
                import assistant as asst
                answer = asst.handle_text(text)
                spoken = storage.get_setting('chat_speak', '0') == '1'
                if spoken:
                    def _say(ans=answer):
                        try:
                            asst.speak_reply(ans)
                        except Exception as exc:
                            print('[WEB] Озвучка ответа не удалась:', type(exc).__name__, exc)
                    threading.Thread(target=_say, name='chat-speak', daemon=True).start()
                reply_get = getattr(asst, '_reply_get', None)
                provider = (reply_get('provider') if callable(reply_get) else None) or 'команда'
                self._json(200, {
                    'spoken': spoken,
                    'answer': answer,
                    'provider': provider,
                    'mode': asst.get_model_mode(),
                })
            except Exception as exc:
                self._json_internal_error(exc)
            return
        if path == '/api/tts/engine_test':
            try:
                import assistant as asst
                self._json(200, asst.tts_test(str(payload.get('engine') or '')))
            except Exception as exc:
                self._json_internal_error(exc)
            return
        if path == '/api/cue/test':
            try:
                import assistant as asst
                kind = str(payload.get('kind') or 'listen')
                asst.play_cue(kind if kind in ('listen', 'accept', 'error') else 'listen')
                self._json(200, {'ok': True})
            except Exception as exc:
                self._json_internal_error(exc)
            return
        if path == '/api/media/cast_check':
            try:
                import cast_media
                msg = cast_media.check()
                self._json(200, {'ok': msg.startswith('найден'), 'message': msg})
            except Exception as exc:
                print('[WEB] проверка Chromecast:', type(exc).__name__)
                self._json(200, {'ok': False, 'message': 'Chromecast не отвечает'})
            return
        if path == '/api/media/torrserver_check':
            try:
                import torrserver
                self._json(200, torrserver.check())
            except Exception as exc:
                print('[WEB] проверка TorrServer:', type(exc).__name__)
                self._json(200, {'ok': False, 'message': 'ошибка: нет связи'})
            return
        if path == '/api/media/jackett_check':
            try:
                import jackett
                self._json(200, jackett.check())
            except Exception as exc:
                print('[WEB] проверка Jackett:', type(exc).__name__)
                self._json(200, {'ok': False, 'message': 'нет связи'})
            return
        if path == '/api/rag/check':
            try:
                import rag_client
                saved_url = (os.environ.get('RAG_MCP_URL', '') or '').strip()
                form_url = str(payload.get('rag_mcp_url') or '').strip()
                form_token = str(payload.get('rag_token') or '')
                dirty_url = bool(form_url) and form_url != saved_url
                mask = SECRET_MASK
                dirty_token = bool(form_token.strip()) and not form_token.startswith(mask)
                out: dict = {
                    'ok': False,
                    'health': 'unreachable',
                    'message': '',
                    'assistant_off': not rag_client.client_enabled(),
                    'no_token': rag_client.rag_token() is None,
                    'collections_note': '',
                    'dirty_url': dirty_url,
                    'dirty_token': dirty_token,
                }
                if not saved_url:
                    out['message'] = 'Укажите адрес и сохраните.'
                    print('[WEB] проверка RAG: empty')
                    self._json(200, out)
                    return
                try:
                    rag_client.validate_mcp_url(saved_url, expect_path='/mcp')
                except ValueError:
                    out['message'] = 'Адрес только в локальной сети, по http.'
                    print('[WEB] проверка RAG: bad_url')
                    self._json(200, out)
                    return
                health = rag_client.health(saved_url)
                out['health'] = health
                if health == 'ok':
                    out['ok'] = True
                    out['message'] = 'Поиск доступен.'
                elif health == 'degraded':
                    out['ok'] = True
                    out['message'] = 'Поиск частично доступен.'
                elif health == 'down':
                    out['message'] = 'Поиск недоступен.'
                else:
                    out['message'] = 'Нет связи.'
                print(f'[WEB] проверка RAG: health={health}')
                if health in ('ok', 'degraded', 'down') and rag_client.rag_token() is not None:
                    cols = rag_client.list_collections(saved_url)
                    if cols is None:
                        out['collections_note'] = 'Список коллекций недоступен.'
                    elif not cols:
                        out['collections_note'] = 'Коллекций нет.'
                    else:
                        parts = [f"{c['id']} ({c['status']})" for c in cols]
                        out['collections_note'] = 'Коллекции: ' + ', '.join(parts) + '.'
                self._json(200, out)
            except Exception as exc:
                print('[WEB] проверка RAG:', type(exc).__name__)
                self._json(200, {
                    'ok': False,
                    'health': 'unreachable',
                    'message': 'Нет связи.',
                    'assistant_off': False,
                    'no_token': False,
                    'collections_note': '',
                    'dirty_url': False,
                    'dirty_token': False,
                })
            return
        if path == '/api/tts/test':
            text = str(payload.get('text') or 'Проверка связи. Слышно меня?').strip()[:300]
            try:
                import assistant as asst
                import cast_out
                cast_out.reset()
                t0 = time.monotonic()
                asst.speak(text)
                self._json(200, {'ok': True, 'seconds': round(time.monotonic() - t0, 1),
                                 'output': asst._tts_output()})
            except Exception as exc:
                self._json_internal_error(exc)
            return
        if path == '/api/playlists/verify':
            try:
                import music_lms as m
                result = m.verify_playlist(
                    str(payload.get('source') or ''),
                    str(payload.get('id') or ''),
                )
                self._json(200 if result.get('ok') else 400, result)
            except Exception as exc:
                self._json_internal_error(exc)
            return
        if path == '/api/playlists/alias':
            alias = str(payload.get('alias') or '').strip()
            source = str(payload.get('source') or '').strip().lower()
            pid = str(payload.get('id') or '').strip()
            label = str(payload.get('label') or alias).strip()
            if not alias or source not in ('tidal', 'lms') or not pid:
                self._json(400, {'error': 'Нужны alias, source=tidal|lms и id'})
                return
            try:
                raw = storage.get_setting('lms_playlists', '{}')
                data = json.loads(raw or '{}')
                if not isinstance(data, dict):
                    data = {}
                kind = str(payload.get('kind') or 'playlist').lower()
                if kind not in ('playlist', 'mix'):
                    kind = 'playlist'
                entry = {'source': source, 'id': pid, 'label': label, 'kind': kind}
                play_url = str(payload.get('play_url') or '').strip()
                if play_url:
                    if not _valid_play_url(play_url):
                        self._json(400, {'error': 'play_url должен начинаться с http(s):// или tidal://'})
                        return
                    entry['play_url'] = play_url
                elif kind == 'mix' and source == 'lms':
                    entry['play_url'] = f'tidal://mix:{pid}'
                data[alias] = entry
                storage.set_setting('lms_playlists', json.dumps(data, ensure_ascii=False))
                self._json(200, {'ok': True, 'playlists': data})
            except Exception as exc:
                self._json_internal_error(exc)
            return
        self._json(404, {'error': 'not found'})


class TtsPublicHandler(Handler):
    """Узкий порт: только last.mp3/wav для Chromecast (по allowlist IP)."""
    server_version = 'GeminiAssistantTTS/1.0'
    listener_mode = 'tts'

    def _ip_allowed(self) -> bool:
        ip = self._client_ip()
        allowed = _chromecast_allow_ips()
        if not allowed:
            return False
        return ip in allowed

    def _do_GET(self):
        if self._reject_oversized_body():
            return
        path = urlparse(self.path).path
        if path not in ('/api/tts/last.mp3', '/api/tts/last.wav'):
            self.send_error(404)
            return
        if not self._ip_allowed():
            self.send_error(403)
            return
        _send_tts_file(self, path)

    def do_HEAD(self):
        try:
            path = urlparse(self.path).path
            if path not in ('/api/tts/last.mp3', '/api/tts/last.wav'):
                self.send_error(404)
                return
            if not self._ip_allowed():
                self.send_error(403)
                return
            wav = path.endswith('.wav')
            f = _tts_cache_path(wav)
            if not f.is_file():
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'audio/wav' if wav else 'audio/mpeg')
            self.send_header('Content-Length', str(f.stat().st_size))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
        except Exception:
            pass

    def do_POST(self):
        self.send_error(405)

    def _host_ok(self) -> bool:
        return True

    def _same_origin(self) -> bool:
        return True


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((HOST, port))
            return True
        except OSError:
            return False


def choose_port() -> int:
    for key in ('WEBUI_ADMIN_PORT', 'WEBUI_PORT'):
        raw = os.getenv(key, '').strip()
        if raw.isdigit():
            p = int(raw)
            if _port_free(p):
                return p
    for port in PREFERRED_PORTS:
        if _port_free(port):
            return port
    raise RuntimeError('Порты 80 и 8080 заняты')


def _tts_port_default() -> int:
    raw = os.getenv('WEBUI_TTS_PORT', '8081').strip()
    return int(raw) if raw.isdigit() else 8081


def start_server(port: int | None = None) -> BoundedThreadingHTTPServer:
    global _server, _port
    with _lock:
        if _server is not None:
            return _server
        _port = port or choose_port()
        BoundedThreadingHTTPServer.allow_reuse_address = True
        _server = BoundedThreadingHTTPServer((HOST, _port), Handler)
        print(f'[WEB] Интерфейс настроек: http://0.0.0.0:{_port}/  (LAN: порт {_port})')
        return _server


def start_tts_server(port: int | None = None) -> BoundedThreadingHTTPServer | None:
    global _tts_server, _tts_port
    allow = _chromecast_allow_ips()
    if not allow:
        print('[WEB] Узкий порт TTS не запущен: CHROMECAST_TTS_ALLOW_IP пуст')
        return None
    with _lock:
        if _tts_server is not None:
            return _tts_server
        _tts_port = port if port is not None else _tts_port_default()
        if not _port_free(_tts_port):
            print(f'[WEB] Узкий порт TTS {_tts_port} занят — не запущен')
            return None
        BoundedThreadingHTTPServer.allow_reuse_address = True
        _tts_server = BoundedThreadingHTTPServer((HOST, _tts_port), TtsPublicHandler)
        ips = ', '.join(sorted(allow))
        print(f'[WEB] TTS для Chromecast: http://0.0.0.0:{_tts_port}/api/tts/last.mp3  (IP: {ips})')
        return _tts_server


def serve_forever(port: int | None = None) -> None:
    srv = start_server(port)
    srv.serve_forever()


def _serve_tts_forever(port: int | None = None) -> None:
    srv = start_tts_server(port)
    if srv is not None:
        srv.serve_forever()


def start_in_thread(port: int | None = None) -> threading.Thread:
    def _run_admin():
        try:
            serve_forever(port)
        except Exception as exc:
            print('[WEB] Поток админ WebUI завершился:', type(exc).__name__, str(exc)[:300])

    def _run_tts():
        try:
            _serve_tts_forever()
        except Exception as exc:
            print('[WEB] Поток TTS WebUI завершился:', type(exc).__name__, str(exc)[:300])

    t = threading.Thread(target=_run_admin, name='webui-admin', daemon=True)
    t.start()
    threading.Thread(target=_run_tts, name='webui-tts', daemon=True).start()
    import time as _time
    _time.sleep(0.3)
    if _port:
        print(f'[WEB] Откройте в браузере: http://<IP-Raspberry>:{_port}/')
    return t


if __name__ == '__main__':
    serve_forever()
