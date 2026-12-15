#!/usr/bin/env bash
# Установка Vosk (офлайн-распознавание) для своей фразы активации на русском.
# Запуск на Pi: sudo bash /opt/gemini-assistant/tools/install-vosk.sh
set -Eeuo pipefail
VENV="${ASSISTANT_CODE_DIR:-/opt/gemini-assistant}/venv"
DEST="${ASSISTANT_DATA_DIR:-/var/lib/gemini-assistant}"
MODEL="vosk-model-small-ru-0.22"
[[ "${EUID}" -eq 0 ]] || { echo "Запустите через sudo" >&2; exit 1; }
"${VENV}/bin/python" -m pip install 'vosk>=0.3.45,<0.4'
mkdir -p "${DEST}"
if [[ ! -d "${DEST}/vosk-model-small-ru" ]]; then
  tmp="$(mktemp -d)"
  curl -fL "https://alphacephei.com/vosk/models/${MODEL}.zip" -o "${tmp}/m.zip"
  apt-get install -y --no-install-recommends unzip >/dev/null
  unzip -q "${tmp}/m.zip" -d "${tmp}"
  mv "${tmp}/${MODEL}" "${DEST}/vosk-model-small-ru"
  rm -rf "${tmp}"
fi
if id -u assistant >/dev/null 2>&1; then
  chown -R assistant:assistant "${DEST}/vosk-model-small-ru"
fi
echo "Готово: модель ${DEST}/vosk-model-small-ru"
echo "На странице: «Слово активации» -> «Своя фраза (Vosk)», впишите фразу, сохраните."
