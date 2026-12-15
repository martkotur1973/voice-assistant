# Голосовой ассистент

**Версия:** `4.5.0-alpha.1` (alpha)  
Изменения релиза — [`CHANGELOG-4.5.0-alpha.1.md`](CHANGELOG-4.5.0-alpha.1.md), история — [`CHANGELOG.md`](CHANGELOG.md).  
Состояние — [`CONTEXT.md`](CONTEXT.md), установка — [`INSTALL-RU.md`](INSTALL-RU.md), ограничения — [`CONSTRAINTS.md`](CONSTRAINTS.md).

Голосовой ассистент для Raspberry Pi 3+: Gemini (основная в `auto`), Groq (резерв / STT), озвучка, wake word, музыка через Logitech Media Server, YouTube и торренты на Chromecast.

Документация только на русском. Репозиторий **приватный**.

## Скриншоты

| Вход | Чат и режимы | LMS |
|---|---|---|
| ![Вход](docs/screenshots/login.jpg) | ![Обзор](docs/screenshots/overview.jpg) | ![LMS](docs/screenshots/lms.jpg) |

## Возможности

- WebUI настроек (порт **80**): чат, режимы auto / Google / Groq, TTS, LMS, медиа, HA, промпт.
- Порт **8081** — только последний TTS для Chromecast (`CHROMECAST_TTS_ALLOW_IP`).
- История и воспоминания в SQLite; Edge-TTS основной, Gemini TTS и др. — по настройке.
- LMS: три зоны (зал / кухня / кабинет); Player ID задаются в панели.
- YouTube, Jackett, TorrServer на телевизор Chromecast.
- Служба systemd: пользователь `assistant`, код `/opt/gemini-assistant`, данные `/var/lib/gemini-assistant` (целевое состояние 4.5.x).

## Требования

| Компонент | Зачем |
|---|---|
| Raspberry Pi 3+ (или совместимый), Debian/Raspberry Pi OS | хост |
| Python 3 (venv из `requirements-v4.txt`) | рантайм |
| Микрофон / колонка (опционально) | голос; без mic служба ждёт устройство |
| LMS (опционально) | музыка по зонам |
| Ключи Gemini / Groq в `.env` на устройстве | модели |

## Быстрая установка

```bash
unzip gemini-assistant-v4-4.5.0-alpha.1.zip -d /tmp/
sudo bash /tmp/gemini-assistant-v4/tools/update-home-source.sh
sudo bash /home/pi/gemini-assistant-v4/install-update.sh
# unit (без restart):
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --apply-unit
sudo systemctl restart gemini-assistant.service
```

Подробности, откат и бэкапы — в [`INSTALL-RU.md`](INSTALL-RU.md).

## Конфигурация

- Секреты только в `.env` на Pi (шаблон — [`.env.example`](.env.example)).
- LMS: в WebUI раздел **«4. Настройка LMS»** — URL, псевдонимы, **Player ID**, комната по умолчанию.
- В коде поставки — заглушки MAC; без своих Player ID музыка на колонки не пойдёт.

## Alpha

`4.5.0-alpha.1` — пререлиз: API и пути могут уточняться до стабильного 4.5.x. На прод-Pi ставьте осознанно; откат — `install-update.sh --rollback` / `--rollback-root`.

## Локальные проверки

```bash
python3 -m compileall .
python3 -m unittest discover -s tests -v
```

Или `./check.sh` / `check.ps1` (см. `tooling.project.json`).
