# Voice assistant for raspberry

**Версия:** `4.5.0-alpha.1` (alpha)  
Изменения релиза — [`CHANGELOG-4.5.0-alpha.1.md`](CHANGELOG-4.5.0-alpha.1.md), история — [`CHANGELOG.md`](CHANGELOG.md).  
Состояние — [`CONTEXT.md`](CONTEXT.md), установка — [`INSTALL.md`](INSTALL.md), ограничения — [`CONSTRAINTS.md`](CONSTRAINTS.md).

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

## Установка / обновление с GitHub

Репозиторий: [martkotur1973/golosovoy-assistant](https://github.com/martkotur1973/golosovoy-assistant). Тег: `v4.5.0-alpha.1`.

```bash
# Клон тега на машину сборки / на Pi
git clone --branch v4.5.0-alpha.1 --depth 1 \
  https://github.com/martkotur1973/golosovoy-assistant.git
cd golosovoy-assistant

# Обновить дерево исходников на Pi (staging)
sudo bash tools/update-home-source.sh

# Установка / обновление кода в /opt (службу не перезапускает)
sudo bash /home/pi/gemini-assistant-v4/install-update.sh

# Юнит в /etc (без restart)
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --apply-unit
sudo systemctl restart gemini-assistant.service
```

Альтернатива — архив релиза с GitHub:

```bash
curl -fsSL -o ga.tgz \
  https://github.com/martkotur1973/golosovoy-assistant/archive/refs/tags/v4.5.0-alpha.1.tar.gz
tar -xzf ga.tgz
sudo bash golosovoy-assistant-4.5.0-alpha.1/tools/update-home-source.sh
sudo bash /home/pi/gemini-assistant-v4/install-update.sh
```

Подробности, откат и бэкапы — в [`INSTALL.md`](INSTALL.md).  
Ключи API — в [`docs/API-KEYS.md`](docs/API-KEYS.md).

## Конфигурация

- Секреты только в `.env` на Pi (шаблон — [`.env.example`](.env.example)).
- LMS: в WebUI раздел **«4. Настройка LMS»** — URL, псевдонимы, **Player ID**, комната по умолчанию.
- В коде поставки — заглушки MAC; без своих Player ID музыка на колонки не пойдёт.

## Документация

- [INSTALL.md](INSTALL.md) — установка и эксплуатация
- [docs/API-KEYS.md](docs/API-KEYS.md) — получение ключей Gemini и Groq
- [CHANGELOG.md](CHANGELOG.md) · [CONSTRAINTS.md](CONSTRAINTS.md) · [CONTEXT.md](CONTEXT.md)

## После установки

```bash
journalctl -u gemini-assistant.service -f
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --rollback
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --rollback-root
```

## Alpha

`4.5.0-alpha.1` — пререлиз: API и пути могут уточняться до стабильного 4.5.x. На прод-Pi ставьте осознанно; откат — `install-update.sh --rollback` / `--rollback-root`.

## Локальные проверки

```bash
python3 -m compileall .
python3 -m unittest discover -s tests -v
```

Версия: **4.5.0-alpha.1**.
