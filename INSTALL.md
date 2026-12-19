# Voice assistant — установка и эксплуатация

Ключи API: [docs/API-KEYS.md](docs/API-KEYS.md).

## 1. Состав пакета

В репозитории / архиве релиза: код, тесты, `install-update.sh`, шаблоны `gemini-assistant.service`, `gemini-assistant-backup.*`, `tools/backup-data.sh`, документация. **Не содержит** `.env`, SQLite, TIDAL-сессию, venv, CMS-ключи.

Установщик службу не перезапускает, пока вы сами не выполните `systemctl restart`.

## 2. Первая установка

На целевом хосте (Raspberry Pi OS / Debian), из клона или распакованного архива:

```bash
sudo bash install-update.sh
sudo bash install-update.sh --apply-unit
sudo systemctl restart gemini-assistant.service
```

Скрипт `install-update.sh`:

1. Ставит системные и Python-зависимости, создаёт venv (перед `pip install` — резервная копия venv в `/var/backups/gemini-assistant`).
2. Ставит `openwakeword` через `--no-deps` (ONNX, без tflite).
3. Качает модели wake word (в т.ч. `hey_jarvis`).
4. Запускает `py_compile` и офлайн-тесты.
5. Создаёт пользователя `assistant` (nologin, группа `audio`, если она есть) и каталог `/var/lib/gemini-assistant` с режимом 700.
6. Копирует исходники в `/opt/gemini-assistant` (владелец root, чтение и запуск для службы).

`--apply-unit` сохраняет текущие unit (если были) в `/var/backups/gemini-assistant/`, копирует новые, делает `daemon-reload` и `systemd-analyze verify`. При ошибке verify возвращает файлы этого шага. **Restart не выполняет.**

Создайте `.env` из шаблона, если его ещё нет:

```bash
sudo cp /opt/gemini-assistant/.env.example /var/lib/gemini-assistant/.env
sudo chown assistant:assistant /var/lib/gemini-assistant/.env
sudo chmod 600 /var/lib/gemini-assistant/.env
# впишите ключи — см. docs/API-KEYS.md
sudo systemctl restart gemini-assistant.service
```

### WebUI: два порта

- Админка: `WEBUI_ADMIN_PORT` (по умолчанию **80**) — все страницы и API, кроме публичного TTS на этом порту.
- Chromecast TTS: `WEBUI_TTS_PORT` (по умолчанию **8081**), только `/api/tts/last.mp3` и `last.wav`.
- В `.env` задайте `CHROMECAST_TTS_ALLOW_IP` (IP колонки). Без IP узкий порт **не слушает** (см. journal).
- Сессия входа: `WEBUI_SESSION_HOURS=24` по умолчанию.

### Ежедневный локальный снимок данных

1. Каталог по умолчанию: `/var/lib/gemini-assistant/backup` (`BACKUP_LOCAL_DIR` в `.env` при необходимости).
2. Timer `gemini-assistant-backup.timer` пишет `.env`, TIDAL-сессию и SQLite через API `.backup`; хранятся `current` и `previous`.
3. Опционально: **открытый** CMS-сертификат (`BACKUP_RECIPIENT_CERT`) — дополнительный `.tar.gz.cms` в снимке; без сертификата открытый снимок всё равно создаётся.
4. Установите `gemini-assistant-backup.service` и `.timer` вручную (`--apply-unit` копирует их вместе с основным unit); timer можно включать без CMS.

### Обновление yt-dlp

Не чаще чем раз в 2–4 недели или при сбое поиска/воспроизведения YouTube: обновите пакет обычным `install-update.sh` (скрипт сохранит копию venv перед `pip install`). Отдельный timer/cron для `pip install yt-dlp` не используется.

### journald (рекомендуемый drop-in)

Без ломания чужих настроек — свой фрагмент:

```ini
[Journal]
Storage=volatile
RuntimeMaxUse=32M
RuntimeKeepFree=200M
```

Суммарный бюджет tmpfs службы (TTS + `/tmp` в unit) — ориентир ≤128 МБ. В бою не включать `ASSISTANT_DEBUG=1`.

Полный текст запросов/ответов в journald по умолчанию не пишется. Для отладки: `Environment=ASSISTANT_DEBUG=1` в unit.

## 3. Настройка без микрофона

Микрофон может отсутствовать: служба должна оставаться `active`, без спама в journald.

Переменная (опционально в unit):

```ini
Environment=AUDIO_RETRY_SEC=30
```

Проверки без голоса:

```bash
sudo test -f /var/lib/gemini-assistant/.env && echo OK

sudo -u assistant ASSISTANT_ENV_FILE=/var/lib/gemini-assistant/.env \
  /opt/gemini-assistant/venv/bin/python - <<'PY'
import assistant, music_lms
print('mode:', assistant.get_model_mode())
print('rooms:', music_lms.rooms())
print('gemini:', bool(assistant.gemini))
PY

sudo -u assistant ASSISTANT_ENV_FILE=/var/lib/gemini-assistant/.env \
  /opt/gemini-assistant/venv/bin/python - <<'PY'
import music_lms as m
for room in ('hall', 'kitchen', 'office'):
    print(room, m.dispatch('music_status', {'room': room}))
PY
```

После подключения микрофона:

```bash
arecord -l
sudo systemctl restart gemini-assistant.service
```

## 4. Проверка после запуска

```bash
sudo systemctl status gemini-assistant.service --no-pager
journalctl -u gemini-assistant.service -n 50 --no-pager

pid=$(systemctl show -p MainPID --value gemini-assistant.service)
grep CapAmb /proc/"$pid"/status
```

В `CapAmb` процесса должен быть `cap_net_bind_service` (порт 80). Если WebUI не слушает 80 — capability не дошла; проверьте unit и не оставляйте службу в этом состоянии.

Канонический unit: `User=assistant`, `SupplementaryGroups=audio`, `AmbientCapabilities=CAP_NET_BIND_SERVICE`, `WatchdogSec=180`, `Type=notify`, код `/opt/gemini-assistant`, данные `/var/lib/gemini-assistant`.

## 5. Обновление и откат

Из нового клона / распакованного релиза той же структуры:

```bash
sudo bash install-update.sh
sudo systemctl restart gemini-assistant.service
```

Откат кода в `/opt` из последнего tar в `/var/backups/gemini-assistant` (unit не трогает):

```bash
sudo bash install-update.sh --rollback
sudo systemctl restart gemini-assistant.service
```

## 6. Чего не делать

- Не копировать `.env` / `tidal-session.json` / `*.sqlite*` в git и в архивы релиза.
- Не привязывать WebUI к `127.0.0.1` без необходимости — админка рассчитана на LAN + пароль/CSRF.
- Не считать отсутствие микрофона поломкой, если в логе одно сообщение об ожидании устройства.
- Не включать `RAG_ENABLED=1`, пока служба поиска документов не принята. В шаблоне флаг `0`; адрес MCP — только HTTP в локальной сети.

## RAG (поиск документов)

Раздел панели **«9. RAG»**: `RAG_ENABLED`, `RAG_MCP_URL`, `RAG_TOKEN` в `.env`. Пока флаг выключен, ассистент документы не ищет. `install-update.sh` дописывает отсутствующие ключи RAG в уже существующий `.env` и не затирает заданные значения.

## USB-гарнитура / USB-микрофон

1. Номер карты: `arecord -l`, `aplay -l` (например, `card 1: …`).
2. Проверка: `arecord -D plughw:1,0 -f S16_LE -r 16000 -c 1 -d 5 /tmp/t.wav && aplay -D plughw:1,0 /tmp/t.wav`.
3. Уровни: `alsamixer -c 1` (F4 — запись, M — mute), сохранить: `sudo alsactl store`.
4. Устройство по умолчанию (необязательно, если выбрать устройство на странице) — файл `/etc/asound.conf`:

```
pcm.!default {
    type asym
    playback.pcm "plughw:1,0"
    capture.pcm  "plughw:1,0"
}
ctl.!default {
    type hw
    card 1
}
```

   Если после этого PortAudio выдаёт ошибку -9999 — `sudo rm /etc/asound.conf`.
5. На странице, «Настройка аудио»: «Обновить список устройств», выбрать микрофон и динамик.
   Для hw-устройства USB укажите «Частота входа» = 48000.
