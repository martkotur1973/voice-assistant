#!/usr/bin/env bash
# Piper — нейросетевой офлайн-голос на Pi (запасной, когда облачные TTS недоступны).
# Запуск: sudo bash /opt/gemini-assistant/tools/install-piper.sh [голос ...]
# Голоса: ru_RU-denis-medium ru_RU-dmitri-medium ru_RU-ruslan-medium ru_RU-irina-medium
set -Eeuo pipefail
VENV="${ASSISTANT_CODE_DIR:-/opt/gemini-assistant}/venv"
DEST="${ASSISTANT_DATA_DIR:-/var/lib/gemini-assistant}/piper"
BASE="https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/ru/ru_RU"
[[ "${EUID}" -eq 0 ]] || { echo "Запустите через sudo" >&2; exit 1; }
VOICES=("$@")
[[ ${#VOICES[@]} -gt 0 ]] || VOICES=(ru_RU-denis-medium ru_RU-dmitri-medium ru_RU-ruslan-medium ru_RU-irina-medium)
"${VENV}/bin/python" -m pip install 'piper-tts>=1.2,<2'
mkdir -p "${DEST}"
for v in "${VOICES[@]}"; do
  speaker="$(echo "$v" | cut -d- -f2)"; quality="$(echo "$v" | cut -d- -f3)"
  for ext in onnx onnx.json; do
    [[ -s "${DEST}/${v}.${ext}" ]] && continue
    curl -fL "${BASE}/${speaker}/${quality}/${v}.${ext}" -o "${DEST}/${v}.${ext}.part"
    mv "${DEST}/${v}.${ext}.part" "${DEST}/${v}.${ext}"
  done
  echo "Голос ${v} установлен"
done
if id -u assistant >/dev/null 2>&1; then
  chown -R assistant:assistant "${DEST}"
fi
echo "Проверка:"
echo "Привет, я офлайн-голос." | "${VENV}/bin/piper" -m "${DEST}/${VOICES[0]}.onnx" -f /tmp/piper-test.wav && echo "OK: /tmp/piper-test.wav"
