#!/usr/bin/env bash
set -Eeuo pipefail

# Run ON the Raspberry Pi. Snapshot the real runtime tree without secrets,
# then establish /home/pi/gemini-assistant-v4 only if it does not yet exist.
if [[ -f /opt/gemini-assistant/assistant.py ]]; then
  RUNTIME="/opt/gemini-assistant"
else
  RUNTIME="/root/gemini-assistant-v4"
fi
SOURCE="/home/pi/gemini-assistant-v4"
BACKUPS="/home/pi/backups"
EXPORTS="/home/pi/exports"
STAMP="$(date +%Y%m%d-%H%M%S)"
SNAPSHOT="/home/pi/gemini-assistant-v4-runtime-snapshot-${STAMP}"
ARCHIVE="${EXPORTS}/gemini-assistant-v4-runtime-snapshot-${STAMP}.tar.gz"

[[ "${EUID}" -eq 0 ]] || { echo "Запустите: sudo bash $0" >&2; exit 1; }
[[ -d "${RUNTIME}" ]] || { echo "Не найден runtime-каталог ${RUNTIME}" >&2; exit 1; }
mkdir -p "${BACKUPS}" "${EXPORTS}" "${SNAPSHOT}"

# Copy only source/config examples/docs. Runtime data and credentials are excluded.
tar -C "${RUNTIME}" -cf - \
  --exclude='./venv' --exclude='./.venv' --exclude='./.env' \
  --exclude='./*.sqlite3' --exclude='./*.sqlite3-*' \
  --exclude='./*tidal-session*.json' --exclude='./__pycache__' \
  --exclude='./*.pyc' --exclude='./logs' --exclude='./backups' . \
  | tar -C "${SNAPSHOT}" -xf -

if [[ ! -d "${SOURCE}" ]] || [[ -z "$(find "${SOURCE}" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]]; then
  mkdir -p "${SOURCE}"
  cp -a "${SNAPSHOT}/." "${SOURCE}/"
  echo "Создан канонический исходный каталог: ${SOURCE}"
else
  DIFF_FILE="${EXPORTS}/source-vs-runtime-${STAMP}.diff.txt"
  diff -qr --exclude=venv --exclude=.venv --exclude=.env \
    --exclude='*.sqlite3*' --exclude='*tidal-session*.json' \
    --exclude=__pycache__ --exclude='*.pyc' \
    "${SOURCE}" "${SNAPSHOT}" > "${DIFF_FILE}" || true
  echo "Каталог ${SOURCE} уже существует — не перезаписывал его."
  echo "Сверка сохранена: ${DIFF_FILE}"
fi

tar -czf "${ARCHIVE}" -C /home/pi "$(basename "${SNAPSHOT}")"
sha256sum "${ARCHIVE}" | tee "${ARCHIVE}.sha256"
echo "Чистый снимок текущей V4: ${ARCHIVE}"
