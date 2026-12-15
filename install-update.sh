#!/usr/bin/env bash
set -Eeuo pipefail

# Install validated V4 source from /home/pi into /opt/gemini-assistant.
# Copies legacy data from /root/gemini-assistant without overwriting secrets.
# Does not restart the production service and does not replace the unit
# unless --apply-unit is passed (still no restart).
#   sudo bash install-update.sh
#   sudo bash install-update.sh --rollback
#   sudo bash install-update.sh --apply-unit
#   sudo bash install-update.sh --rollback-root
#   sudo bash install-update.sh --refresh-data

SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
EXPECTED_SOURCE="/home/pi/gemini-assistant-v4"
DEST_DIR="/opt/gemini-assistant"
DATA_DIR="/var/lib/gemini-assistant"
LEGACY_DATA="/root/gemini-assistant"
BACKUP_DIR="/home/pi/backups"
VENV_DIR="${DEST_DIR}/venv"
VERSION="$(cat "${SOURCE_DIR}/VERSION")"

log() { printf '[install %s] %s\n' "${VERSION}" "$*"; }
warn() { printf '[install %s] ! %s\n' "${VERSION}" "$*" >&2; }
die() { printf '[install ERROR] %s\n' "$*" >&2; exit 1; }

ensure_user() {
  local nologin=/usr/sbin/nologin
  [[ -x "${nologin}" ]] || nologin=/bin/false
  if ! id -u assistant >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "${DATA_DIR}" --shell "${nologin}" assistant
    log "Создан системный пользователь assistant (nologin)"
  fi
  if getent group audio >/dev/null 2>&1; then
    usermod -aG audio assistant
  else
    warn "группа audio не найдена — SupplementaryGroups=audio в unit может не сработать"
  fi
  install -d -m 700 -o assistant -g assistant "${DATA_DIR}"
}

rewrite_env_paths() {
  local file="$1"
  python3 - "${file}" <<'PY'
import sys
from pathlib import Path
path = Path(sys.argv[1])
keys = {
    "ASSISTANT_DB",
    "TIDAL_SESSION_FILE",
    "BACKUP_LOCAL_DIR",
    "PIPER_DIR",
    "ASSISTANT_ENV_FILE",
    "ASSISTANT_DATA_DIR",
    "ASSISTANT_CODE_DIR",
    "VOSK_MODEL_DIR",
}
text = path.read_text(encoding="utf-8")
out = []
for line in text.splitlines(keepends=True):
    body = line.split("#", 1)[0]
    if "=" in body:
        key = body.split("=", 1)[0].strip()
        if key in keys:
            line = line.replace("/root/gemini-assistant-v4", "/opt/gemini-assistant")
            line = line.replace("/root/gemini-assistant", "/var/lib/gemini-assistant")
    out.append(line)
path.write_text("".join(out), encoding="utf-8")
PY
  chmod 600 "${file}"
}

sqlite_backup_copy() {
  local src="$1" dest="$2"
  python3 - "${src}" "${dest}" <<'PY'
import sqlite3
import sys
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
  chmod 600 "${dest}"
}

secure_data_tree() {
  [[ -d "${DATA_DIR}" ]] || return 0
  chown -R assistant:assistant "${DATA_DIR}"
  chmod 700 "${DATA_DIR}"
  local name
  for name in .env tidal-session.json assistant.sqlite3 assistant.sqlite3-wal assistant.sqlite3-shm; do
    if [[ -f "${DATA_DIR}/${name}" ]]; then
      chmod 600 "${DATA_DIR}/${name}"
    fi
  done
  if [[ -d "${DATA_DIR}/backup" ]]; then
    chmod 700 "${DATA_DIR}/backup" || true
  fi
}

copy_sqlite_if_absent() {
  local src="${LEGACY_DATA}/assistant.sqlite3"
  local dest="${DATA_DIR}/assistant.sqlite3"
  [[ -f "${src}" ]] || return 0
  if [[ -e "${dest}" ]]; then
    warn "БД ${dest} уже есть — не затираю. Пока в /etc ещё User=root, снимок можно обновить: --refresh-data"
    return 0
  fi
  log "Копирую SQLite через .backup (файла назначения ещё нет)"
  sqlite_backup_copy "${src}" "${dest}"
}

refresh_sqlite() {
  local unit=/etc/systemd/system/gemini-assistant.service
  local src="${LEGACY_DATA}/assistant.sqlite3"
  local dest="${DATA_DIR}/assistant.sqlite3"
  if [[ -f "${unit}" ]] && grep -q '^User=assistant$' "${unit}"; then
    die "в /etc уже User=assistant — снимок из ${LEGACY_DATA} не затирает БД в ${DATA_DIR}"
  fi
  if [[ ! -f "${src}" ]]; then
    warn "старой БД нет — обновлять нечего"
    return 0
  fi
  rm -f "${dest}" "${dest}-wal" "${dest}-shm"
  log "Обновляю SQLite снимком .backup (установленный unit ещё не User=assistant)"
  sqlite_backup_copy "${src}" "${dest}"
}

migrate_data() {
  local refresh="${1:-0}"
  local f base
  install -d -m 700 -o assistant -g assistant "${DATA_DIR}"
  if [[ ! -d "${LEGACY_DATA}" ]]; then
    log "Старого каталога ${LEGACY_DATA} нет — перенос данных пропущен"
    secure_data_tree
    return 0
  fi
  if [[ -f "${LEGACY_DATA}/.env" && ! -e "${DATA_DIR}/.env" ]]; then
    cp -a "${LEGACY_DATA}/.env" "${DATA_DIR}/.env"
    rewrite_env_paths "${DATA_DIR}/.env"
    log "Скопирован .env; ключи путей /root переписаны, секреты не печатались"
  elif [[ -f "${LEGACY_DATA}/.env" ]]; then
    warn ".env в ${DATA_DIR} уже есть — не затираю"
  fi
  if [[ -f "${LEGACY_DATA}/tidal-session.json" && ! -e "${DATA_DIR}/tidal-session.json" ]]; then
    cp -a "${LEGACY_DATA}/tidal-session.json" "${DATA_DIR}/tidal-session.json"
    chmod 600 "${DATA_DIR}/tidal-session.json"
    log "Скопирована TIDAL-сессия"
  elif [[ -f "${LEGACY_DATA}/tidal-session.json" ]]; then
    warn "tidal-session.json уже есть — не затираю"
  fi
  if [[ -d "${LEGACY_DATA}/piper" && ! -e "${DATA_DIR}/piper" ]]; then
    cp -a "${LEGACY_DATA}/piper" "${DATA_DIR}/piper"
    log "Скопирован каталог piper"
  fi
  if [[ -d "${LEGACY_DATA}/vosk-model-small-ru" && ! -e "${DATA_DIR}/vosk-model-small-ru" ]]; then
    cp -a "${LEGACY_DATA}/vosk-model-small-ru" "${DATA_DIR}/vosk-model-small-ru"
    log "Скопирована модель Vosk"
  fi
  shopt -s nullglob
  for f in "${LEGACY_DATA}"/*.onnx "${LEGACY_DATA}"/*.onnx.json; do
    base="$(basename "${f}")"
    if [[ ! -e "${DATA_DIR}/${base}" ]]; then
      cp -a "${f}" "${DATA_DIR}/${base}"
    fi
  done
  shopt -u nullglob
  if [[ "${refresh}" == "1" ]]; then
    refresh_sqlite
  else
    copy_sqlite_if_absent
  fi
  secure_data_tree
  log "Старый каталог ${LEGACY_DATA} не удалён — он нужен для отката на User=root"
}

apply_unit() {
  local stamp unit src dst bak
  ensure_user
  stamp="$(date +%Y%m%d-%H%M%S)"
  mkdir -p "${BACKUP_DIR}"
  for unit in gemini-assistant.service gemini-assistant-backup.service gemini-assistant-backup.timer; do
    src="${SOURCE_DIR}/${unit}"
    dst="/etc/systemd/system/${unit}"
    [[ -f "${src}" ]] || die "нет ${src}"
    if [[ -f "${dst}" ]]; then
      bak="${BACKUP_DIR}/${unit}.before-2b-${stamp}"
      cp -a "${dst}" "${bak}"
      chmod 600 "${bak}"
    fi
    install -m 644 "${src}" "${dst}"
  done
  systemctl daemon-reload
  if command -v systemd-analyze >/dev/null 2>&1; then
    if ! systemd-analyze verify "${SOURCE_DIR}/gemini-assistant.service"; then
      warn "systemd-analyze verify не прошёл — возвращаю unit-файлы этого шага"
      for unit in gemini-assistant.service gemini-assistant-backup.service gemini-assistant-backup.timer; do
        bak="${BACKUP_DIR}/${unit}.before-2b-${stamp}"
        dst="/etc/systemd/system/${unit}"
        if [[ -f "${bak}" ]]; then
          cp -a "${bak}" "${dst}"
        else
          rm -f "${dst}"
        fi
      done
      systemctl daemon-reload
      die "unit не применён"
    fi
  else
    warn "systemd-analyze нет — verify пропущен, unit оставлен"
  fi
  ls -1t "${BACKUP_DIR}"/gemini-assistant.service.before-2b-* 2>/dev/null | tail -n +11 | xargs -r rm -f || true
  ls -1t "${BACKUP_DIR}"/gemini-assistant-backup.service.before-2b-* 2>/dev/null | tail -n +11 | xargs -r rm -f || true
  ls -1t "${BACKUP_DIR}"/gemini-assistant-backup.timer.before-2b-* 2>/dev/null | tail -n +11 | xargs -r rm -f || true
  log "Unit записан в /etc/systemd. Служба не перезапускалась."
  log "Дальше вручную: systemctl restart gemini-assistant.service"
  log "Откат unit на User=root: sudo bash ${SOURCE_DIR}/install-update.sh --rollback-root"
}

rollback_root() {
  local f picked=""
  [[ -d "${BACKUP_DIR}" ]] || die "нет каталога ${BACKUP_DIR}"
  for f in $(ls -1t "${BACKUP_DIR}"/gemini-assistant.service.before-2b-* 2>/dev/null || true); do
    if grep -q '^User=root$' "${f}"; then
      picked="${f}"
      break
    fi
  done
  [[ -n "${picked}" ]] || die "нет снимка unit с User=root в ${BACKUP_DIR}. Возьмите unit из архива 4.4.0-fix1."
  install -m 644 "${picked}" /etc/systemd/system/gemini-assistant.service
  log "Восстановлен ${picked}"
  picked=""
  for f in $(ls -1t "${BACKUP_DIR}"/gemini-assistant-backup.service.before-2b-* 2>/dev/null || true); do
    if grep -q '^User=root$' "${f}"; then
      picked="${f}"
      break
    fi
  done
  if [[ -n "${picked}" ]]; then
    install -m 644 "${picked}" /etc/systemd/system/gemini-assistant-backup.service
    log "Восстановлен ${picked}"
  else
    warn "снимка backup-service с User=root нет — файл в /etc не менялся"
  fi
  systemctl daemon-reload
  log "Unit возвращён на User=root и прежние пути из снимка. Служба не перезапускалась."
  log "Дальше вручную: systemctl restart gemini-assistant.service"
  log "Каталоги ${LEGACY_DATA} и ${DATA_DIR} не удалялись. Записи после переключения живут только в ${DATA_DIR}."
}

[[ "${EUID}" -eq 0 ]] || die "Запустите через sudo: sudo ${EXPECTED_SOURCE}/install-update.sh"

if [[ "${1:-}" == "--rollback" ]]; then
  last="$(ls -1t "${BACKUP_DIR}"/gemini-assistant-v4-before-*.tar.gz 2>/dev/null | head -1 || true)"
  [[ -n "${last}" ]] || die "резервных копий в ${BACKUP_DIR} нет"
  log "Откат кода из ${last} (служба systemd не трогается)"
  tmp="$(mktemp -d)"
  tar -xzf "${last}" -C "${tmp}"
  rsync -a --delete \
    --exclude='/venv/' --exclude='/.env' --exclude='*.sqlite3' \
    --exclude='*.sqlite3-*' --exclude='*tidal-session*' \
    --exclude='__pycache__/' --exclude='*.pyc' --exclude='.pytest_cache/' \
    "${tmp}/" "${DEST_DIR}/"
  venv_bak="$(ls -1t "${BACKUP_DIR}"/gemini-assistant-v4-venv-before-*.tar.gz 2>/dev/null | head -1 || true)"
  if [[ -n "${venv_bak}" ]]; then
    log "Восстанавливаю venv из ${venv_bak}"
    rm -rf "${VENV_DIR}"
    mkdir -p "${VENV_DIR}"
    tar -xzf "${venv_bak}" -C "${VENV_DIR}"
  fi
  rm -rf "${tmp}"
  log "Откат кода завершён. Служба не перезапускалась."
  log "Дальше вручную при необходимости: systemctl restart gemini-assistant.service"
  exit 0
fi

if [[ "${1:-}" == "--rollback-root" ]]; then
  rollback_root
  exit 0
fi

if [[ "${1:-}" == "--apply-unit" ]]; then
  apply_unit
  exit 0
fi

if [[ "${1:-}" == "--refresh-data" ]]; then
  ensure_user
  migrate_data 1
  exit 0
fi

if [[ -n "${1:-}" ]]; then
  die "неизвестный аргумент: ${1}"
fi

[[ "${SOURCE_DIR}" == "${EXPECTED_SOURCE}" ]] || die "Исходники должны находиться в ${EXPECTED_SOURCE}; сейчас: ${SOURCE_DIR}"
[[ -f "${SOURCE_DIR}/assistant.py" && -f "${SOURCE_DIR}/storage.py" && -f "${SOURCE_DIR}/music_lms.py" && -f "${SOURCE_DIR}/response_protocol.py" && -f "${SOURCE_DIR}/webui.py" ]] || die "Не найдены обязательные исходники"

export DEBIAN_FRONTEND=noninteractive
log "Устанавливаю системные зависимости"
apt-get update
apt-get install -y --no-install-recommends \
  python3 python3-venv python3-dev build-essential \
  libportaudio2 portaudio19-dev ffmpeg ca-certificates curl rsync espeak-ng
# Офлайн-голос на случай, когда Google и Edge недоступны (RHVoice — в разделе non-free)
apt-get install -y --no-install-recommends rhvoice rhvoice-russian \
  || log "RHVoice не установился (нужен non-free в sources.list) — запасным голосом будет espeak-ng"

mkdir -p "${DEST_DIR}" "${BACKUP_DIR}"
ensure_user
migrate_data 0

if [[ -d "${DEST_DIR}" ]] && find "${DEST_DIR}" -mindepth 1 -maxdepth 1 ! -name venv -print -quit | grep -q .; then
  stamp="$(date +%Y%m%d-%H%M%S)"
  backup="${BACKUP_DIR}/gemini-assistant-v4-before-${VERSION}-${stamp}.tar.gz"
  log "Создаю резервную копию текущего V4: ${backup}"
  tar -czf "${backup}" -C "${DEST_DIR}" \
    --exclude='./venv' --exclude='./.env' --exclude='*.sqlite3' \
    --exclude='*.sqlite3-*' --exclude='*tidal-session*' \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='.pytest_cache' .
  sha256sum "${backup}" > "${backup}.sha256"
  # хранить не больше 10 копий кода
  ls -1t "${BACKUP_DIR}"/gemini-assistant-v4-before-*.tar.gz 2>/dev/null | tail -n +11 | xargs -r rm -f
  ls -1t "${BACKUP_DIR}"/gemini-assistant-v4-before-*.tar.gz.sha256 2>/dev/null | tail -n +11 | xargs -r rm -f
fi

if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  log "Создаю изолированное Python-окружение"
  python3 -m venv "${VENV_DIR}"
fi

if [[ -d "${VENV_DIR}" ]] && [[ -x "${VENV_DIR}/bin/python" ]]; then
  vstamp="$(date +%Y%m%d-%H%M%S)"
  vbackup="${BACKUP_DIR}/gemini-assistant-v4-venv-before-${VERSION}-${vstamp}.tar.gz"
  log "Резервная копия venv: ${vbackup}"
  tar -czf "${vbackup}" -C "${VENV_DIR}" .
  sha256sum "${vbackup}" > "${vbackup}.sha256"
  ls -1t "${BACKUP_DIR}"/gemini-assistant-v4-venv-before-*.tar.gz 2>/dev/null | tail -n +6 | xargs -r rm -f
  ls -1t "${BACKUP_DIR}"/gemini-assistant-v4-venv-before-*.tar.gz.sha256 2>/dev/null | tail -n +6 | xargs -r rm -f
fi

log "Устанавливаю Python-зависимости"
"${VENV_DIR}/bin/python" -m pip install wheel
"${VENV_DIR}/bin/python" -m pip install -r "${SOURCE_DIR}/requirements-v4.txt"
# openwakeword is installed without optional tflite-runtime metadata, which is
# unavailable on some Raspberry Pi / Python 3.13 combinations. Runtime uses ONNX.
"${VENV_DIR}/bin/python" -m pip install --no-deps 'openwakeword>=0.6,<1'
"${VENV_DIR}/bin/python" -m pip install 'vosk>=0.3.45,<0.4' \
  || log "vosk не установился — «своя фраза активации» будет недоступна"
if [[ ! -d "${DATA_DIR}/piper" ]] || ! find "${DATA_DIR}/piper" -maxdepth 1 -name '*.onnx' -print -quit | grep -q .; then
  log "Ставлю офлайн-голос Piper (Денис и Ирина, ~130 МБ)"
  ASSISTANT_CODE_DIR="${DEST_DIR}" ASSISTANT_DATA_DIR="${DATA_DIR}" \
    bash "${SOURCE_DIR}/tools/install-piper.sh" ru_RU-denis-medium ru_RU-irina-medium \
    || log "Piper не установился — офлайн-голосом будет RHVoice/espeak-ng"
fi

log "Подготавливаю модели активации openWakeWord"
install -d -m 700 -o assistant -g assistant "${DATA_DIR}/cache"
HOME="${DATA_DIR}" XDG_CACHE_HOME="${DATA_DIR}/cache" \
  "${VENV_DIR}/bin/python" - <<'PY'
from openwakeword.utils import download_models
download_models(model_names=['hey_jarvis', 'alexa', 'hey_mycroft', 'hey_rhasspy'])
print('Wakeword model ready')
PY

log "Проверяю синтаксис и офлайн-тесты до установки файлов"
"${VENV_DIR}/bin/python" -m py_compile \
  "${SOURCE_DIR}/assistant.py" "${SOURCE_DIR}/music_lms.py" "${SOURCE_DIR}/storage.py" \
  "${SOURCE_DIR}/response_protocol.py" "${SOURCE_DIR}/webui.py" "${SOURCE_DIR}/voice_commands.py" \
  "${SOURCE_DIR}/cast_out.py" "${SOURCE_DIR}/cast_media.py" "${SOURCE_DIR}/jackett.py" \
  "${SOURCE_DIR}/torrserver.py" "${SOURCE_DIR}/media_voice.py" "${SOURCE_DIR}/tmdb.py" \
  "${SOURCE_DIR}/youtube_ctx.py" "${SOURCE_DIR}/yt_subproc.py" "${SOURCE_DIR}/yt_worker_main.py" \
  "${SOURCE_DIR}/netutil.py" \
  "${SOURCE_DIR}/audio_io.py" "${SOURCE_DIR}/wakeword.py" "${SOURCE_DIR}/activity.py" \
  "${SOURCE_DIR}/paths.py"
(
  cd "${SOURCE_DIR}"
  "${VENV_DIR}/bin/python" -m unittest discover -s tests -v
)

log "Проверяю import приложения в изолированном режиме"
ASSISTANT_DB="/tmp/gemini-assistant-v4-install-check.sqlite3" \
ASSISTANT_ENV_FILE="/nonexistent/gemini-assistant.env" \
PYTHONPATH="${SOURCE_DIR}" \
  "${VENV_DIR}/bin/python" -c "import assistant; print('assistant import: OK; mode:', assistant.get_model_mode())"

log "Устанавливаю исходники из ${SOURCE_DIR} в ${DEST_DIR}"
rsync -a --delete \
  --exclude='/venv/' --exclude='/tests/' --exclude='/.env' --exclude='*.sqlite3' \
  --exclude='*.sqlite3-*' --exclude='*tidal-session*' \
  --exclude='__pycache__/' --exclude='*.pyc' --exclude='.pytest_cache/' \
  "${SOURCE_DIR}/" "${DEST_DIR}/"
rm -rf "${DEST_DIR}/tests"
chown -R root:root "${DEST_DIR}"
chmod -R u=rwX,go=rX "${DEST_DIR}"
chmod 755 "${DEST_DIR}/install-update.sh" "${DEST_DIR}/tools/"*.sh
secure_data_tree

if [[ -f "${SOURCE_DIR}/gemini-assistant.service" ]]; then
  install -m 644 "${SOURCE_DIR}/gemini-assistant.service" "${DEST_DIR}/gemini-assistant.service"
  log "Шаблон unit: ${DEST_DIR}/gemini-assistant.service (в /etc/systemd не копируется)"
fi

log "Установка ${VERSION} завершена. Служба не перезапускалась, unit в /etc не подменялся."
log "Код: ${DEST_DIR}. Данные: ${DATA_DIR}. Старый ${LEGACY_DATA} не удалён."
log "Переключить unit: sudo bash ${EXPECTED_SOURCE}/install-update.sh --apply-unit"
log "Затем вручную: systemctl restart gemini-assistant.service"
log "Откат кода: sudo bash ${EXPECTED_SOURCE}/install-update.sh --rollback"
log "Откат unit на User=root: sudo bash ${EXPECTED_SOURCE}/install-update.sh --rollback-root"
log "Исходники: ${EXPECTED_SOURCE}"
