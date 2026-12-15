#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

# Safely update the canonical source tree on the Pi from this extracted release.
PACKAGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="/home/pi/gemini-assistant-v4"
BACKUP_DIR="/home/pi/backups"
STAMP="$(date +%Y%m%d-%H%M%S)"

[[ "${EUID}" -eq 0 ]] || { echo "Запустите через sudo: sudo bash $0" >&2; exit 1; }
for f in assistant.py storage.py music_lms.py response_protocol.py webui.py requirements-v4.txt install-update.sh VERSION; do
  [[ -f "${PACKAGE_DIR}/${f}" ]] || { echo "В пакете отсутствует ${f}" >&2; exit 2; }
done

export DEBIAN_FRONTEND=noninteractive
if ! command -v rsync >/dev/null 2>&1; then
  apt-get update
  apt-get install -y --no-install-recommends rsync
fi

mkdir -p "${TARGET}" "${BACKUP_DIR}"
if find "${TARGET}" -mindepth 1 -maxdepth 1 -print -quit | grep -q .; then
  BACKUP="${BACKUP_DIR}/gemini-assistant-v4-source-before-$(cat "${PACKAGE_DIR}/VERSION")-${STAMP}.tar.gz"
  echo "Создаю резервную копию исходников: ${BACKUP}"
  tar -czf "${BACKUP}" -C "${TARGET}" \
    --exclude='./venv' --exclude='./.venv' --exclude='./.env' --exclude='./.env.*' \
    --exclude='./*.sqlite*' --exclude='./*.db' --exclude='./*tidal-session*.json' \
    --exclude='./__pycache__' --exclude='./*.pyc' .
  sha256sum "${BACKUP}" > "${BACKUP}.sha256"
fi

# Preserve local runtime-only files; replace tracked source/docs/tests with this release.
rsync -a --delete \
  --exclude='/venv/' --exclude='/.venv/' --exclude='/.env' --include='/.env.example' --exclude='/.env.*' \
  --exclude='/*.sqlite*' --exclude='/*.db' --exclude='/*tidal-session*.json' \
  --exclude='/__pycache__/' --exclude='*.pyc' \
  "${PACKAGE_DIR}/" "${TARGET}/"
chown -R pi:pi "${TARGET}"
chmod 750 "${TARGET}"
echo "Исходники $(cat "${PACKAGE_DIR}/VERSION") установлены в ${TARGET}"
echo "Резервные копии: ${BACKUP_DIR}"
echo "Следующий шаг: sudo ${TARGET}/install-update.sh"
