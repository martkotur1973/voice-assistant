# Installation

Версия **4.5.0-alpha.1**. Полная инструкция — `INSTALL-RU.md` (единственный канон установки; этот файл — указатель, его требует `standards/verify_builds.py`).

Кратко: распаковать `gemini-assistant-v4-4.5.0-alpha.1.zip`, обновить `/home/pi/gemini-assistant-v4`, затем:

```bash
sudo bash /home/pi/gemini-assistant-v4/install-update.sh
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --apply-unit   # unit, без restart
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --rollback      # откат кода
sudo bash /home/pi/gemini-assistant-v4/install-update.sh --rollback-root # unit User=root
```

Restart службы эти команды не делают.

История версий — `CHANGELOG.md` в корне проекта.
