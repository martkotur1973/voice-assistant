#!/usr/bin/env bash
set -Eeuo pipefail

SOURCE_DIR="/home/pi/gemini-assistant-v4"
EXPORT_DIR="/home/pi/exports"
VERSION="$(cat "${SOURCE_DIR}/VERSION")"
STAMP="$(date +%Y%m%d-%H%M%S)"
ARCHIVE="${EXPORT_DIR}/gemini-assistant-v4-${VERSION}-${STAMP}.tar.gz"

[[ -d "${SOURCE_DIR}" ]] || { echo "Нет каталога ${SOURCE_DIR}" >&2; exit 1; }
mkdir -p "${EXPORT_DIR}"
tar -czf "${ARCHIVE}" -C "$(dirname "${SOURCE_DIR}")" \
  --exclude='gemini-assistant-v4/venv' \
  --exclude='gemini-assistant-v4/.venv' \
  --exclude='gemini-assistant-v4/.env' \
  --exclude='gemini-assistant-v4/.env.*' \
  --exclude='gemini-assistant-v4/*.sqlite3*' \
  --exclude='gemini-assistant-v4/*tidal-session*.json' \
  --exclude='gemini-assistant-v4/__pycache__' \
  --exclude='gemini-assistant-v4/*.pyc' \
  --exclude='gemini-assistant-v4/.pytest_cache' \
  gemini-assistant-v4
sha256sum "${ARCHIVE}" | tee "${ARCHIVE}.sha256"
echo "Экспорт создан: ${ARCHIVE}"
