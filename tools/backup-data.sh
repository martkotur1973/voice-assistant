#!/usr/bin/env bash
# Ежедневный локальный снимок данных ассистента (опционально CMS). Без mount NAS на pi3.
set -Eeuo pipefail

DATA_DIR="${ASSISTANT_DATA_DIR:-/var/lib/gemini-assistant}"
ENV_FILE="${ASSISTANT_ENV_FILE:-${DATA_DIR}/.env}"
DB_PATH="${ASSISTANT_DB:-${DATA_DIR}/assistant.sqlite3}"
TIDAL_FILE="${TIDAL_SESSION_FILE:-${DATA_DIR}/tidal-session.json}"

if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
  set +a
fi

LOCAL_ROOT="${BACKUP_LOCAL_DIR:-${DATA_DIR}/backup}"
RECIPIENT="${BACKUP_RECIPIENT_CERT:-}"
STAMP="$(date +%Y%m%d-%H%M%S)"
WORKDIR="$(mktemp -d)"
trap 'rm -rf "${WORKDIR}"' EXIT

log() { printf '[backup-data] %s\n' "$*"; }
warn() { printf '[backup-data] ! %s\n' "$*" >&2; }

umask 077
mkdir -p "${LOCAL_ROOT}"
chmod 700 "${LOCAL_ROOT}" 2>/dev/null || true

mkdir -p "${WORKDIR}/payload"
[[ -f "${ENV_FILE}" ]] && cp -a "${ENV_FILE}" "${WORKDIR}/payload/.env"
[[ -f "${TIDAL_FILE}" ]] && cp -a "${TIDAL_FILE}" "${WORKDIR}/payload/tidal-session.json"

if [[ -f "${DB_PATH}" ]]; then
  python3 - <<PY
import sqlite3, sys
from pathlib import Path
src, dst = Path(sys.argv[1]), Path(sys.argv[2])
dst.parent.mkdir(parents=True, exist_ok=True)
s = sqlite3.connect(src, timeout=30)
try:
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
        d.commit()
    finally:
        d.close()
finally:
    s.close()
PY
  "${DB_PATH}" "${WORKDIR}/payload/assistant.sqlite3.backup"
else
  warn "БД ${DB_PATH} не найдена"
fi

if [[ ! -f "${WORKDIR}/payload/.env" && ! -f "${WORKDIR}/payload/assistant.sqlite3.backup" ]]; then
  warn 'Нечего бэкапить'
  exit 0
fi

STAGING="${LOCAL_ROOT}/.staging-${STAMP}"
mkdir -p "${STAGING}"
cp -a "${WORKDIR}/payload/." "${STAGING}/"

if [[ -n "${RECIPIENT}" && -f "${RECIPIENT}" ]]; then
  ARCHIVE="${WORKDIR}/bundle-${STAMP}.tar.gz"
  tar -czf "${ARCHIVE}" -C "${STAGING}" .
  CMS_OUT="${STAGING}/gemini-assistant-${STAMP}.tar.gz.cms"
  openssl cms -encrypt -binary -aes-256-cbc -stream -in "${ARCHIVE}" -out "${CMS_OUT}" \
    -outform DER "${RECIPIENT}"
  chmod 600 "${CMS_OUT}" 2>/dev/null || true
  log "CMS: ${CMS_OUT}"
elif [[ -n "${RECIPIENT}" ]]; then
  warn "BACKUP_RECIPIENT_CERT задан, но файл не найден — только открытый снимок"
else
  warn 'BACKUP_RECIPIENT_CERT не задан — только открытый локальный снимок'
fi

if [[ -d "${LOCAL_ROOT}/current" ]]; then
  rm -rf "${LOCAL_ROOT}/previous"
  mv "${LOCAL_ROOT}/current" "${LOCAL_ROOT}/previous"
fi
mv "${STAGING}" "${LOCAL_ROOT}/current"
chmod 700 "${LOCAL_ROOT}/current" 2>/dev/null || true
log "Локальный снимок: ${LOCAL_ROOT}/current"
exit 0