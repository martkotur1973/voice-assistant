# Получение API-ключей Gemini и Groq

Ключи нужны для файла `.env` на Raspberry Pi (целевой путь после 4.5.x: `/var/lib/gemini-assistant/.env`).  
В репозиторий кладётся только [`.env.example`](../.env.example) без секретов.

## 1. Google Gemini

1. Откройте [Google AI Studio](https://aistudio.google.com/apikey) (нужен аккаунт Google).
2. Создайте API key.
3. Впишите в `.env`:

```bash
GEMINI_API_KEY=ваш_ключ_gemini
GEMINI_MODEL=gemini-2.5-flash
```

Опционально для озвучки Gemini TTS:

```bash
GEMINI_TTS_MODEL=gemini-2.5-flash-preview-tts
GEMINI_TTS_VOICE=Kore
```

С российских IP Gemini часто недоступен — Pi/маршрут исходящего трафика должны позволять доступ к API, либо используйте доступный вам канал до Google.

## 2. Groq

1. Откройте [Groq Console](https://console.groq.com/keys).
2. Создайте API key.
3. Впишите в `.env`:

```bash
GROQ_API_KEY=ваш_ключ_groq
GROQ_MODEL=openai/gpt-oss-20b
GROQ_STT_MODEL=whisper-large-v3-turbo
```

Groq используется как резервная текстовая модель и для STT (распознавание речи), в зависимости от режима в WebUI.

## 3. Права и перезапуск

```bash
sudo chown assistant:assistant /var/lib/gemini-assistant/.env   # после перехода на User=assistant
sudo chmod 600 /var/lib/gemini-assistant/.env
sudo systemctl restart gemini-assistant.service
```

На стенде, который ещё на `User=root` и дереве `/root/gemini-assistant`, правьте `.env` там и перезапускайте ту же службу.

## 4. Проверка без микрофона

```bash
sudo -u assistant ASSISTANT_ENV_FILE=/var/lib/gemini-assistant/.env \
  /opt/gemini-assistant/venv/bin/python - <<'PY'
import assistant
print('mode:', assistant.get_model_mode())
print('gemini:', bool(assistant.gemini))
PY
```

Подробная установка — [`INSTALL.md`](../INSTALL.md).
