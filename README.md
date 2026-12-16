# Voice assistant

**Версия:** `4.5.0-alpha.1` (alpha)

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
- LMS: зоны и Player ID задаются в панели.
- YouTube, Jackett, TorrServer на телевизор Chromecast.
- Служба systemd: пользователь `assistant`, код `/opt/gemini-assistant`, данные `/var/lib/gemini-assistant`.

## Требования

| Компонент | Зачем |
|---|---|
| Raspberry Pi 3+ (или совместимый), Debian/Raspberry Pi OS | хост |
| Python 3 (venv из `requirements-v4.txt`) | рантайм |
| Микрофон / колонка (опционально) | голос; без mic служба ждёт устройство |
| LMS (опционально) | музыка по зонам |
| Ключи Gemini / Groq в `.env` на устройстве | модели |

## Установка с GitHub

Репозиторий: [martkotur1973/voice-assistant](https://github.com/martkotur1973/voice-assistant). Тег: `v4.5.0-alpha.1`.

```bash
git clone --branch v4.5.0-alpha.1 --depth 1 \
  https://github.com/martkotur1973/voice-assistant.git
cd voice-assistant

# Установка кода в /opt и подготовка данных (службу не перезапускает)
sudo bash install-update.sh

# Юнит в /etc (без restart)
sudo bash install-update.sh --apply-unit
sudo systemctl restart gemini-assistant.service
```

Альтернатива — архив релиза:

```bash
curl -fsSL -o va.tgz \
  https://github.com/martkotur1973/voice-assistant/archive/refs/tags/v4.5.0-alpha.1.tar.gz
tar -xzf va.tgz
cd voice-assistant-4.5.0-alpha.1
sudo bash install-update.sh
sudo bash install-update.sh --apply-unit
sudo systemctl restart gemini-assistant.service
```

Подробности, откат и бэкапы — в [`INSTALL.md`](INSTALL.md).  
Ключи API — в [`docs/API-KEYS.md`](docs/API-KEYS.md).

## Конфигурация

- Секреты только в `.env` на устройстве (шаблон — [`.env.example`](.env.example)).
- LMS: в WebUI раздел **«4. Настройка LMS»** — URL, псевдонимы, **Player ID**, комната по умолчанию.
- В коде поставки — заглушки идентификаторов плееров; без своих Player ID музыка на колонки не пойдёт.

## Документация

- [INSTALL.md](INSTALL.md) — установка и эксплуатация
- [docs/API-KEYS.md](docs/API-KEYS.md) — получение ключей Gemini и Groq

## После установки

```bash
journalctl -u gemini-assistant.service -f
sudo bash install-update.sh --rollback
```

## Alpha

`4.5.0-alpha.1` — пререлиз: API и пути могут уточняться до стабильного 4.5.x.

## Локальные проверки

```bash
python3 -m compileall .
python3 -m unittest discover -s tests -v
```

Версия: **4.5.0-alpha.1**.
