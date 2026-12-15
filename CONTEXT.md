# Voice assistant for raspberry — контекст

Актуально на 15.12.2026, версия **4.5.0-alpha.1** (alpha, код в корне этого пакета). На типичном стенде Pi 3 может стоять более ранняя сборка; этот alpha **не выкатывался** как прод. Целевое состояние 4.5.x: `User=assistant`, `/opt` + `/var/lib`, `CAP_NET_BIND_SERVICE`, `WatchdogSec=180`. Узкий TTS-порт не слушает, пока в `.env` пуст `CHROMECAST_TTS_ALLOW_IP`.

## Что это

Голосовой ассистент для Raspberry Pi 3+ (**Voice assistant for raspberry**): Gemini и Groq, озвучка, wake word, колонки LMS, WebUI.
YouTube и торренты на отдельный Chromecast телевизора (Jackett, TorrServer, по желанию TMDB).

Секреты только в `.env` на устройстве. Ключи: [docs/API-KEYS.md](docs/API-KEYS.md).

## WebUI

- Админка: `0.0.0.0` + `WEBUI_ADMIN_PORT` (по умолчанию **80**), все маршруты, пароль/CSRF/Host/Origin.
- TTS для колонки: отдельный порт `WEBUI_TTS_PORT` (по умолчанию **8081**), только `GET/HEAD /api/tts/last.mp3|.wav`, allowlist `CHROMECAST_TTS_ALLOW_IP`. Пустой allowlist — узкий порт не слушает.
- Сессия cookie: **24 ч** (`WEBUI_SESSION_HOURS`).
- `GET /api/health` на админ-порте: версия, uptime, `db_ok`, статус листенеров, `audio_loop_unix`.

## Данные и хранение

- Целевое состояние 4.5.0: служба `assistant` (nologin, группа `audio`), порт 80 через `CAP_NET_BIND_SERVICE`. Код `/opt/gemini-assistant`, данные `/var/lib/gemini-assistant` (каталог 700, `.env` 600).
- На устройстве сейчас (4.4.0-fix1): код и данные ещё в деревьях `/root` (см. `INSTALL.md`).
- БД: `assistant.sqlite3`, WAL + `synchronous=NORMAL` (после 4.5.0 — `/var/lib/gemini-assistant/…`).
- История диалога (`turns`/`summaries`): автоудаление старше **90** суток раз в сутки.
- Суточный **локальный** снимок: `.env`, TIDAL-сессия, SQLite через `.backup` в `BACKUP_LOCAL_DIR`, кольцо `current`/`previous`. Опционально CMS открытым ключом владельца. pi4 забирает каталог по SSH (учётные данные NAS только на pi4); общий NAS на pi3 **не** монтируется.
- В 4.5.0: `WatchdogSec=180`, пинг из главного цикла; `audio_loop_unix` в `/api/health` обновляется не реже чем примерно раз в 30 с, пока цикл жив.

## YouTube

- yt-dlp/RSS в подпроцессе по умолчанию (`YT_SUBPROCESS=1`), откат флагом `0`.
- Кэш списка канала в RAM (часы), RSS — 30 мин; без кэша yt-dlp на SD.

## Замеры SSH 12.12.2026 (pi3)

| Параметр | Значение |
|---|---|
| Версия на устройстве | 4.4.0-fix1 (после деплоя фикса; до 4.4.0 было 4.3.0-fix1) |
| RSS python ≈ | 112 МБ |
| RAM | 904 Mi total, ~643 available |
| Swap | zram ~903 Mi; **дисковый swap не отключаем** (dphys-swapfile / файловая подкачка сохраняется) |
| SQLite на устройстве | 116K, turns 371, summaries 12 |
| WebUI | `0.0.0.0:80` |

## Установка

1. Архив `gemini-assistant-v4-4.5.0-alpha.1.zip` (каталог `gemini-assistant-v4/` внутри) или это дерево исходников.
2. `update-home-source.sh` → `install-update.sh` (код в `/opt`, данные копируются в `/var/lib`, старый `/root` не удаляется).
3. `--refresh-data` → `--apply-unit` → вручную `systemctl restart`. Откат кода: `--rollback`. Откат unit на `User=root`: `--rollback-root`.
4. Установщик службу не перезапускает.

## Проверено / нет

Локально: unittest в `tests/` (в т.ч. пути 4.5.0, unit, sd_notify). Деплой **4.5.0** на Pi 3 **не выполнялся**.

Дополнительная защита админки по HTTP (allowlist источников админ-порта или TLS-прокси на pi4) **не требуется** — решение владельца 12.12.2026; политика LAN + пароль/CSRF/Host/Origin без изменений.

## Открытые пункты приёмки (не бэклог)

Согласовано с `CONSTRAINTS.md` («Открыто»):

- Голосовой E2E — **на паузе** (ожидание микрофона).
- TIDAL — плейлисты OK; треки и альбомы не проверены.
- Выключение ТВ (Broadlink / HA / розетка) и HA как хаб — **не актуально**, с повестки снято.
- Узкий TTS-порт Chromecast — при пустом allowlist порт не слушает (на 4.4.0-fix1 проверено для пустого `CHROMECAST_TTS_ALLOW_IP`).
- Запасной SMB — только если SSH-забор снимка с pi4 невозможен.
- Приёмка 4.5.0 на железе: `CapAmb`, микрофон от группы `audio`, забор снимка pi4 после смены каталога данных.

## yt-dlp

Пин в `requirements-v4.txt`. Обновление вручную раз в 2–4 недели или при сбое YouTube: резервная копия venv (`install-update.sh` делает это перед `pip`), правка верхней границы пина, прогон тестов `youtube_ctx`, откат venv через `--rollback`. Автотаймер `pip` не используется.