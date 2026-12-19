"""Strict JSON contract validation for Gemini/Groq assistant responses."""
from __future__ import annotations
import json
import re

ALLOWED_ACTIONS = {
    'play_music', 'pause_music', 'resume_music', 'stop_music',
    'next_track', 'set_music_volume', 'music_status', 'transfer_music',
    'youtube_play', 'torrent_add', 'torrent_list', 'torrent_remove',
    'torrent_play', 'tv_control',
    'rag_search',
}


def parse_rag_say(text: str) -> str | None:
    """Строгий разбор второго прохода RAG. None — фраза недоступности.

    Не использовать extract_model_json: та функция принимает обычный текст как say.
    """
    raw = (text or '').strip()
    raw = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw, flags=re.I).strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    say = data.get('say')
    if not isinstance(say, str):
        return None
    say = say.strip()
    action = data.get('action', None)
    if action is not None:
        if not say:
            return None
        return say
    if not say:
        return None
    return say


def extract_model_json(text: str) -> dict:
    text = (text or '').strip()
    text = re.sub(r'^```(?:json)?\s*|\s*```$', '', text, flags=re.I)
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end <= start:
        # Модель ответила обычным текстом — принимаем как say без action
        if text:
            return {'heard': '', 'say': text, 'action': None}
        raise ValueError('Модель вернула ответ не в JSON')
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        if text:
            return {'heard': '', 'say': text, 'action': None}
        raise ValueError('Модель вернула ответ не в JSON')
    if not isinstance(data, dict):
        raise ValueError('Некорректный формат ответа модели')
    # Иногда модели кладут ответ в content/text вместо say
    if not isinstance(data.get('say'), str):
        for key in ('content', 'text', 'answer', 'message'):
            if isinstance(data.get(key), str) and data[key].strip():
                data['say'] = data[key]
                break
        else:
            data['say'] = ''
    if not isinstance(data.get('say'), str):
        raise ValueError('Некорректный формат ответа модели')
    action = data.get('action')
    if action is not None:
        if not isinstance(action, dict):
            raise ValueError('Некорректное поле action')
        if action.get('name') not in ALLOWED_ACTIONS or not isinstance(action.get('args', {}), dict):
            raise ValueError('Некорректная команда')
    if not data['say'].strip() and action is None:
        raise ValueError('Модель вернула пустой ответ')
    return data
