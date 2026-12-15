# CHANGELOG 4.5.0-alpha.1

**Основа:** 4.5.0 (код развилки 2B)  
**Дата:** 2026-12-15  
**Статус:** alpha-публикация в приватный GitHub (**Voice assistant for raspberry**); на устройство не выкатывалась.

## Изменилось относительно 4.5.0

- Версия помечена как **4.5.0-alpha.1** (пререлиз для приватного репозитория Voice assistant for raspberry).
- В поставке для GitHub: заглушки LMS Player ID (`aa:bb:cc:00:00:0x`); реальные MAC задаются в WebUI.
- README, скриншоты панели, документация только на русском.
- Инструкции по установке с GitHub и получению ключей API (`docs/API-KEYS.md`) по образцу sb-panel.
- Убраны дубли `README-RU.md` / `INSTALL-RU.md`; канон установки — `INSTALL.md`.
- Персональные LAN-IP и домашние MAC из истории/доков убраны.

Содержимое функционала 4.5.0 (служба `assistant`, `/opt` + `/var/lib`, watchdog) — без изменений логики. Подробности базы — ниже и в корневом `CHANGELOG.md`.

## Функционал базы 4.5.0 (кратко)

- **Развилка 2B:** `User=assistant`, код `/opt/gemini-assistant`, данные `/var/lib/gemini-assistant`, `CAP_NET_BIND_SERVICE`, `WatchdogSec=180`.
- Миграция через `install-update.sh`; unit — только `--apply-unit`; restart вручную.
- Откат кода: `--rollback`; откат unit: `--rollback-root`.

## Не менялось

- WebUI `0.0.0.0`, порты 80 / 8081, сессия 24 ч.
- `install-update.sh` службу не перезапускает.

## Обновление / откат

Как в `INSTALL.md`. С GitHub: клон тега `v4.5.0-alpha.1` или архив релиза.

## Проверено

- Сборка пакета GitHub, скриншоты UI, unit-тесты LMS с заглушками.
- Секреты в дереве публикации не найдены.

## Не проверено

- Деплой alpha на Raspberry Pi.
- Голосовой E2E.
