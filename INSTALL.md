# Voice assistant for raspberry — установка и эксплуатация (4.5.0-alpha.1)

Ключи API: [docs/API-KEYS.md](docs/API-KEYS.md).

## 1. Состав дистрибутива

Архив `gemini-assistant-v4-4.5.0-alpha.1.zip` содержит каталог `gemini-assistant-v4/` с кодом, тестами, installer, шаблоны `gemini-assistant.service`, `gemini-assistant-backup.*`, `tools/backup-data.sh` и документацию. **Не содержит** `.env`, SQLite, TIDAL-сессию, venv, `.pytest_cache`, CMS-ключи.

На Pi до осознанного деплоя остаётся 4.4.0-fix1 (`User=root`, каталоги в `/root`). Эта инструкция описывает переход 4.5.0. Установщик службу не перезапускает.

## 2. Обновление исходников на Pi

```bash
unzip gemini-assistant-v4-4.5.0-alpha.1.zip -d /tmp/
sudo bash /tmp/gemini-assistant-v4/tools/update-home-source.sh
```

Скрипт:

- архивирует текущий `/home/pi/gemini-assistant-v4` в `/home/pi/backups`;
- синхронизирует файлы из пакета;
- **не** трогает `.env`, БД, venv, TIDAL-сессию.

## 3. Установка кода (`/opt/gemini-assistant`) и перенос данных

```bash
sudo bash /home/pi/gemini-assistant-v4/install-update.sh
```

Если нет права execute:

```bash
sudo bash /home/pi/gemini-assistant-v4/install-update.sh
```

Скрипт:

1. Ставит системные и Python-зависимости, venv (перед `pip install` — резервная копия venv в `/home/pi/backups`).
2. Ставит `openwakeword` через `--no-deps` (ONNX, без tflite).
3. Качает модель `hey_jarvis`.
4. Запускает `py_compile` и офлайн-тесты.
5. Проверяет import.
6. Создаёт пользователя `assistant` (nologin, группа `audio`, если она есть) и каталог `/var/lib/gemini-assistant` с режимом 700.
7. Копирует из `/root/gemini-assistant` то, чего ещё нет в новом каталоге: `.env` (ключи путей `/root` переписываются, значения секретов не печатаются), SQLite через `.backup`, `tidal-session.json`, `piper/`, `vosk-model-small-ru/`, файлы `*.onnx`. Уже существующий файл не затирается. Каталог `backup/` не копируется. Старое дерево `/root` не удаляется.
8. Только после успеха копирует исходники в `/opt/gemini-assistant` (владелец root, чтение и запуск для службы).

**Обычный запуск не копирует unit в `/etc` и не перезапускает службу.**

Снимок БД — на момент копирования. Пока старая служба пишет в `/root`, новые строки в снимок сами не попадают. Если рестарт не сразу, а в `/etc` всё ещё `User=root`:

```bash
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --refresh-data
```

`--refresh-data` снова снимает SQLite и отказывается работать, если установленный unit уже `User=assistant` (чтобы не затереть новую БД старой). `.env` и TIDAL-сессия при этом не перезаписываются.

Откат кода staging из последнего tar (при наличии — и venv из последней копии venv):

```bash
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --rollback
```

### WebUI: два порта

- Админка: `WEBUI_ADMIN_PORT` (по умолчанию **80**) — все страницы и API, кроме публичного TTS на этом порту.
- Chromecast TTS: `WEBUI_TTS_PORT` (по умолчанию **8081**), только `/api/tts/last.mp3` и `last.wav`.
- В `.env` задайте `CHROMECAST_TTS_ALLOW_IP` (IP колонки). Без IP узкий порт **не слушает** (см. journal).
- Сессия входа: `WEBUI_SESSION_HOURS=24` по умолчанию.

### Ежедневный локальный снимок данных

1. Каталог по умолчанию: `/var/lib/gemini-assistant/backup` (`BACKUP_LOCAL_DIR` в `.env` при необходимости). На pi3 **не** монтируют общий NAS бэкапов. Сертификат CMS должен быть читаем пользователем `assistant`.
2. Timer `gemini-assistant-backup.timer` пишет `.env`, TIDAL-сессию и SQLite через API `.backup`; хранятся `current` и `previous`.
3. Опционально: **открытый** CMS-сертификат (`BACKUP_RECIPIENT_CERT`) — дополнительный `.tar.gz.cms` в снимке; без сертификата открытый снимок всё равно создаётся.
4. **Забор на pi4:** существующий бэкап конфигов по SSH забирает каталог снимка; учётные данные NAS только на pi4. Если каталог назначения на pi4 не готов — забор пропускается с алертом (pi3 продолжает писать локально).
5. Установить `gemini-assistant-backup.service` и `.timer` вручную; timer можно включать без CMS.

### Обновление yt-dlp (вручную)

Не чаще чем раз в 2–4 недели или при сбое поиска/воспроизведения YouTube:

1. Обновить исходники staging обычным `install-update.sh` (скрипт сохранит копию venv перед `pip install`).
2. Поднять верхнюю границу пина в `requirements-v4.txt` только после проверки совместимости.
3. Прогнать тесты `youtube_ctx` / `dist/tests/test_youtube_next.py` (и офлайн-тесты installer).
4. Откат: `install-update.sh --rollback` восстанавливает последний venv из `/home/pi/backups`.

Отдельный systemd-timer/cron для `pip install yt-dlp` **не** используется.

### journald (целевой drop-in на pi3)

Без ломания чужих настроек — свой фрагмент, после бэкапа существующих drop-in:

```ini
[Journal]
Storage=volatile
RuntimeMaxUse=32M
RuntimeKeepFree=200M
```

Суммарный бюджет tmpfs службы (TTS + `/tmp` в unit) — ориентир ≤128 МБ. В бою не включать `ASSISTANT_DEBUG=1`.

Шаблон unit лежит в дереве (`gemini-assistant.service`); в `/etc/systemd` копируется вручную (раздел 5).

Полный текст запросов/ответов в journald по умолчанию не пишется. Для отладки: `Environment=ASSISTANT_DEBUG=1` в unit.

## 4. Настройка без микрофона

Микрофон может отсутствовать: служба должна оставаться `active`, без спама в journald.

Переменная (опционально в unit):

```ini
Environment=AUDIO_RETRY_SEC=30
```

Проверки без голоса:

```bash
# секреты
sudo test -f /var/lib/gemini-assistant/.env && echo OK

# import / режим / зоны
sudo -u assistant ASSISTANT_ENV_FILE=/var/lib/gemini-assistant/.env \
  /opt/gemini-assistant/venv/bin/python - <<'PY'
import assistant, music_lms
print('mode:', assistant.get_model_mode())
print('rooms:', music_lms.rooms())
print('gemini:', bool(assistant.gemini))
PY

# статус LMS по зонам (сеть к LMS)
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

## 5. Переключение production systemd (отдельный этап)

### Предусловия

- staging установлен, тесты OK;
- LMS проверен по трём зонам;
- при наличии mic — желателен короткий голосовой E2E;
- сделан backup.

### Backup

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
sudo mkdir -p /home/pi/backups
sudo tar -czf /home/pi/backups/gemini-assistant-prod-before-v4-${STAMP}.tar.gz \
  -C /root --exclude='gemini-assistant/venv' gemini-assistant
sudo cp -a /etc/systemd/system/gemini-assistant.service \
  /home/pi/backups/gemini-assistant.service.before-v4-${STAMP}
```

Канонический unit — файл `gemini-assistant.service` в дереве (не копия ниже). Кратко: `User=assistant`, `SupplementaryGroups=audio`, `AmbientCapabilities=CAP_NET_BIND_SERVICE`, `CapabilityBoundingSet=CAP_NET_BIND_SERVICE`, `NoNewPrivileges=yes`, `WatchdogSec=180`, `Type=notify`, код `/opt/gemini-assistant`, данные `/var/lib/gemini-assistant`, `TemporaryFileSystem=/tmp`. `StartLimit*` остаются в `[Unit]`.

```bash
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --apply-unit
```

Флаг сохраняет текущие unit в `/home/pi/backups/*.before-2b-*`, копирует новые, делает `daemon-reload` и `systemd-analyze verify`. При ошибке verify возвращает файлы этого шага. **Restart не выполняет.**

Дальше вручную, когда готовы переключить бой:

```bash
sudo systemctl restart gemini-assistant.service
sudo systemctl status gemini-assistant.service --no-pager
journalctl -u gemini-assistant.service -n 50 --no-pager
```

Проверка способности занять порт 80 (после рестарта): в `CapAmb` процесса есть `cap_net_bind_service`.

```bash
pid=$(systemctl show -p MainPID --value gemini-assistant.service)
grep CapAmb /proc/"$pid"/status
```

Если WebUI не слушает 80, а в журнале отказ bind — capability не дошла; откатите unit и не оставляйте службу в этом состоянии.

### Откат на User=root

`--apply-unit` должен был сохранить прежний unit с `User=root`. Данные в `/root/gemini-assistant` и код в `/root/gemini-assistant-v4` установщик не удаляет. Записи, которые новая служба успела сделать в `/var/lib/gemini-assistant`, в старую БД сами не сливаются.

```bash
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --rollback-root
sudo systemctl restart gemini-assistant.service
```

Откат только кода в `/opt` (unit не трогает):

```bash
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --rollback
```

## 6. Обновление уже работающего V4 (патч)

После `update-home-source.sh` + `install-update.sh` либо точечно:

```bash
sudo cp /home/pi/gemini-assistant-v4/assistant.py /opt/gemini-assistant/assistant.py
sudo chown root:root /opt/gemini-assistant/assistant.py
sudo systemctl restart gemini-assistant.service
```

## 7. Чего не делать

- Не копировать `.env` / `tidal-session.json` / `*.sqlite*` в `/home/pi/gemini-assistant-v4` и в zip.
- Не удалять `/root/gemini-assistant` и `/root/gemini-assistant-v4` сразу после переключения: там прежние секреты и код для `--rollback-root`.
- Не монтировать на pi3 общий ресурс бэкапов и не привязывать WebUI к `127.0.0.1`.
- Не считать отсутствие микрофона поломкой V4, если в логе одно сообщение об ожидании устройства.


## USB-гарнитура / USB-микрофон

1. Номер карты: `arecord -l`, `aplay -l` (например, `card 1: ITROOOFJO320USB`).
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
