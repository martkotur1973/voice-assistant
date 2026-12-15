"""Настраиваемые голосовые команды: выбор ассистента (модели), движка TTS и голоса,
перенос музыки между комнатами.

Фразы хранятся в SQLite (settings.voice_commands, JSON) и редактируются на веб-странице.
Команда срабатывает, если фраза целиком входит в распознанный текст
(без учёта регистра, «ё», знаков препинания).
"""
from __future__ import annotations

import json
import re

import storage

SETTING_KEY = 'voice_commands'

# Описание команд для веб-страницы: ключ -> (раздел, подпись)
COMMANDS = {
    'model_auto':     ('Ассистент', 'Авто (Gemini основной, Groq резервный)'),
    'model_gemini':   ('Ассистент', 'Только Gemini (Google)'),
    'model_groq':     ('Ассистент', 'Только Groq'),
    'model_status':   ('Ассистент', 'Какой ассистент сейчас'),
    'tts_local':      ('TTS', 'Локальный TTS (Edge-TTS)'),
    'tts_google':     ('TTS', 'Google TTS (Gemini)'),
    'tts_status':     ('TTS', 'Какой голос сейчас'),
    'voice_set':      ('Голос', 'Сменить голос: фраза + имя голоса из таблицы ниже'),
    'music_transfer': ('Музыка', 'Перенести музыку: фраза + «из <комнаты> в <комнату>»'),
    'tv_pause': ('Телевизор', 'Пауза на телевизоре'),
    'tv_resume': ('Телевизор', 'Продолжить на телевизоре'),
    'tv_stop': ('Телевизор', 'Стоп на телевизоре'),
    'tv_louder': ('Телевизор', 'Громче на телевизоре'),
    'tv_quieter': ('Телевизор', 'Тише на телевизоре'),
    'tv_mute': ('Телевизор', 'Выключить звук на телевизоре'),
    'tv_volume': ('Телевизор', 'Громкость на телевизоре: фраза + число 0–100'),
    'tv_seek': ('Телевизор', 'Перемотать на телевизоре: фраза + минуты'),
    'tv_status': ('Телевизор', 'Что играет на телевизоре'),
    'tv_next': ('Телевизор', 'Следующая серия'),
    'yt_next': ('YouTube', 'Следующее видео автора (новее по дате)'),
    'yt_prev': ('YouTube', 'Предыдущее видео автора (старее по дате)'),
}

DEFAULT_COMMANDS: dict = {
    'model_auto': ['автоматический режим', 'режим авто', 'включи автоматический выбор модели'],
    'model_gemini': ['переключись на gemini', 'работай через gemini', 'включи gemini',
                     'переключись на джемини', 'включи гугл ассистента'],
    'model_groq': ['переключись на groq', 'работай через groq', 'включи groq', 'переключись на грок'],
    'model_status': ['какая модель сейчас активна', 'какая модель активна', 'какой ассистент сейчас'],
    'tts_local': ['включи локальный голос', 'локальный синтез', 'голос edge', 'голос эдж'],
    'tts_google': ['включи голос google', 'включи голос гугл', 'гугл синтез', 'голос гугл'],
    'tts_status': ['какой голос сейчас', 'какой сейчас голос'],
    'voice_set': ['включи голос', 'смени голос на', 'поменяй голос на', 'говори голосом'],
    'music_transfer': ['переведи музыку', 'перенеси музыку', 'перекинь музыку', 'перемести музыку'],
    'tv_pause': ['пауза на телевизоре', 'пауза на тв'],
    'tv_resume': ['продолжи на телевизоре', 'продолжи на тв'],
    'tv_stop': ['стоп на телевизоре', 'останови телевизор', 'останови на тв'],
    'tv_louder': ['погромче на телевизоре', 'погромче на тв'],
    'tv_quieter': ['потише на телевизоре', 'потише на тв'],
    'tv_mute': ['убери звук на телевизоре', 'выключи звук на телевизоре'],
    'tv_volume': ['громкость на телевизоре', 'громкость на тв'],
    'tv_seek': ['перемотай на телевизоре', 'перемотай на тв'],
    'tv_status': ['что играет на телевизоре', 'что играет на тв'],
    'tv_next': ['следующая серия'],
    'yt_next': ['следующее видео', 'следующее видео этого автора', 'следующее видео автора'],
    'yt_prev': ['предыдущее видео', 'предыдущее видео этого автора'],
    # имя голоса (как его произносить) -> engine:voice
    'voices': {
        'дмитрий': 'local:ru-RU-DmitryNeural',
        'светлана': 'local:ru-RU-SvetlanaNeural',
        'кора': 'google:Kore',
        'пак': 'google:Puck',
        'харон': 'google:Charon',
        'фенрир': 'google:Fenrir',
        'аэда': 'google:Aoede',
        'леда': 'google:Leda',
        'орус': 'google:Orus',
        'зефир': 'google:Zephyr',
    },
}

_MODEL_REPLIES = {
    'auto': 'Автоматический режим включён: Gemini основной, Groq резервный.',
    'gemini': 'Переключился на Gemini.',
    'groq': 'Хорошо, теперь работаю через Groq.',
}
_MODEL_STATUS = {
    'auto': 'Сейчас автоматический режим: Gemini основной, Groq резервный.',
    'gemini': 'Сейчас работает только Gemini.',
    'groq': 'Сейчас работает только Groq.',
}


def norm(text: str) -> str:
    t = str(text or '').lower().replace('ё', 'е')
    t = re.sub(r'[^\w\s:-]', ' ', t)
    return re.sub(r'\s+', ' ', t).strip()


def _clean_phrases(value) -> list[str]:
    if isinstance(value, str):
        value = re.split(r'[\n;]', value)
    if not isinstance(value, list):
        return []
    out = []
    for p in value:
        p = norm(p)
        if p and p not in out:
            out.append(p)
    return out


def validate(data) -> dict:
    """Привести JSON с веб-страницы к безопасному виду (неизвестные ключи отбрасываются)."""
    if isinstance(data, str):
        data = json.loads(data or '{}')
    if not isinstance(data, dict):
        raise ValueError('Ожидался объект JSON')
    clean: dict = {}
    for key in COMMANDS:
        if key in data:
            clean[key] = _clean_phrases(data[key])
    voices = data.get('voices')
    if isinstance(voices, dict):
        vclean = {}
        for name, target in voices.items():
            name, target = norm(name), str(target or '').strip()
            engine, _, voice = target.partition(':')
            if name and engine in ('local', 'google') and re.fullmatch(r'[A-Za-z0-9-]{2,64}', voice):
                vclean[name] = f'{engine}:{voice}'
        clean['voices'] = vclean
    return clean


def load() -> dict:
    """Действующие команды: значения по умолчанию + сохранённые на веб-странице."""
    merged = {k: list(v) if isinstance(v, list) else dict(v) for k, v in DEFAULT_COMMANDS.items()}
    try:
        saved = validate(storage.get_setting(SETTING_KEY, '') or '{}')
    except Exception:
        saved = {}
    for k, v in saved.items():
        if k == 'voices':
            if v:
                merged['voices'] = v
        elif v:
            merged[k] = v
    return merged


def _has(text: str, phrases) -> bool:
    return any(p and p in text for p in phrases)


def _voice_label(engine: str, voice: str, voices: dict) -> str:
    for name, target in voices.items():
        if target == f'{engine}:{voice}':
            return name.capitalize()
    return voice


def _find_voice(text: str, voices: dict):
    # длинные имена первыми; плюс английские имена голосов (kore, svetlana…)
    candidates = dict(voices)
    for target in voices.values():
        engine, _, voice = target.partition(':')
        short = voice.split('-')[-1].replace('Neural', '').lower()
        candidates.setdefault(short, target)
    for name in sorted(candidates, key=len, reverse=True):
        if re.search(rf'(^|\s){re.escape(name)}', text):
            return candidates[name]
    return None


def handle(text: str, *, set_model_mode=None, get_model_mode=None):
    """Вернуть ответ, если текст — настраиваемая команда, иначе None."""
    t = norm(text)
    if not t:
        return None
    cmds = load()

    # Голос: «включи голос светлана» — раньше общих «включи голос гугл»
    if _has(t, cmds['voice_set']):
        target = _find_voice(t, cmds['voices'])
        if target:
            engine, _, voice = target.partition(':')
            storage.set_setting('tts_engine', engine)
            storage.set_setting('tts_voice_local' if engine == 'local' else 'tts_voice_google', voice)
            return f'Теперь говорю голосом {_voice_label(engine, voice, cmds["voices"])}.'

    if _has(t, cmds['tts_google']):
        storage.set_setting('tts_engine', 'google')
        return 'Переключил озвучку на Google.'
    if _has(t, cmds['tts_local']):
        storage.set_setting('tts_engine', 'local')
        return 'Переключил озвучку на локальный голос.'
    if _has(t, cmds['tts_status']):
        engine = storage.get_setting('tts_engine', 'local')
        if engine == 'gcloud':
            return 'Сейчас озвучка Google Cloud, голос ' + storage.get_setting('tts_gcloud_voice', 'ru-RU-Chirp3-HD-Charon').split('-')[-1] + '.'
        if engine == 'yandex':
            return 'Сейчас озвучка Яндекса, голос ' + storage.get_setting('tts_yandex_voice', 'alexander') + '.'
        if engine == 'google':
            voice = storage.get_setting('tts_voice_google', 'Kore')
            return f'Сейчас озвучка Google, голос {_voice_label("google", voice, cmds["voices"])}.'
        voice = storage.get_setting('tts_voice_local', 'ru-RU-DmitryNeural')
        return f'Сейчас локальная озвучка, голос {_voice_label("local", voice, cmds["voices"])}.'

    if set_model_mode is not None:
        for mode in ('groq', 'gemini', 'auto'):
            if _has(t, cmds[f'model_{mode}']):
                set_model_mode(mode)
                return _MODEL_REPLIES[mode]
    if get_model_mode is not None and _has(t, cmds['model_status']):
        return _MODEL_STATUS.get(get_model_mode(), _MODEL_STATUS['auto'])

    if _has(t, cmds['music_transfer']):
        import music_lms
        src, dst = music_lms.parse_transfer_rooms(t)
        if not dst:
            return 'Куда перенести музыку: в зал, на кухню или в кабинет?'
        return music_lms.transfer_music(dst, src or '')

    def _tv(command: str, value=None):
        import media_voice
        args = {'command': command}
        if value is not None:
            args['value'] = value
        return media_voice.run_bounded('tv_control', args)

    if _has(t, cmds.get('tv_pause', [])):
        return _tv('pause')
    if _has(t, cmds.get('tv_resume', [])):
        return _tv('resume')
    if _has(t, cmds.get('tv_stop', [])):
        return _tv('stop')
    if _has(t, cmds.get('tv_louder', [])):
        return _tv('volume_up')
    if _has(t, cmds.get('tv_quieter', [])):
        return _tv('volume_down')
    if _has(t, cmds.get('tv_mute', [])):
        return _tv('mute')
    if _has(t, cmds.get('tv_status', [])):
        return _tv('status')
    if _has(t, cmds.get('yt_next', [])):
        return _tv('next_video')
    if _has(t, cmds.get('yt_prev', [])):
        return _tv('prev_video')
    if _has(t, cmds.get('tv_next', [])):
        return _tv('next_episode')
    if _has(t, cmds.get('tv_volume', [])):
        found = re.search(r'(\d{1,3})', t)
        if not found:
            return 'Какая громкость на телевизоре, от 0 до 100?'
        return _tv('volume_set', int(found.group(1)))
    if _has(t, cmds.get('tv_seek', [])):
        found = re.search(r'(\d+)', t)
        if not found:
            return 'На сколько минут перемотать?'
        return _tv('seek', int(found.group(1)) * 60)
    return None


def describe() -> list[dict]:
    """Для веб-страницы: список команд с текущими фразами."""
    cmds = load()
    return [
        {'key': k, 'group': g, 'label': label, 'phrases': cmds.get(k, [])}
        for k, (g, label) in COMMANDS.items()
    ]
