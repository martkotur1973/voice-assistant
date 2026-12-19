#!/usr/bin/env bash
set -Eeuo pipefail

# Primary install / update: copy this tree into /opt/gemini-assistant.
# Does not restart the production service and does not replace the unit
# unless --apply-unit is passed (still no restart).
#   sudo bash install-update.sh
#   sudo bash install-update.sh --rollback
#   sudo bash install-update.sh --apply-unit

SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DEST_DIR="/opt/gemini-assistant"
DATA_DIR="/var/lib/gemini-assistant"
BACKUP_DIR="/var/backups/gemini-assistant"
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

prepare_data_dir() {
  install -d -m 700 -o assistant -g assistant "${DATA_DIR}"
  secure_data_tree
}

# Дописать отсутствующие ключи RAG в существующий .env. Уже заданные строки не трогать.
# Файла нет — не создавать (его делает установка/владелец).
ensure_rag_env_keys() {
  local file="${DATA_DIR}/.env"
  [[ -f "${file}" ]] || return 0
  python3 - "${file}" <<'PY'
import sys
from pathlib import Path
path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
present = set()
for line in text.splitlines():
    body = line.split("#", 1)[0]
    if "=" in body:
        present.add(body.split("=", 1)[0].strip())
need = [
    ("RAG_ENABLED", "0"),
    ("RAG_MCP_URL", ""),
    ("RAG_TOKEN", ""),
]
add = [f"{k}={v}" for k, v in need if k not in present]
if not add:
    raise SystemExit(0)
suffix = ("\n" if text and not text.endswith("\n") else "") + "\n".join(add) + "\n"
path.write_text(text + suffix, encoding="utf-8")
print("rag_keys_appended", len(add))
PY
  chmod 600 "${file}"
  log "Проверены ключи RAG в .env (отсутствующие дописаны с RAG_ENABLED=0)"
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
      bak="${BACKUP_DIR}/${unit}.before-${stamp}"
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
        bak="${BACKUP_DIR}/${unit}.before-${stamp}"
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
  ls -1t "${BACKUP_DIR}"/gemini-assistant.service.before-* 2>/dev/null | tail -n +11 | xargs -r rm -f || true
  ls -1t "${BACKUP_DIR}"/gemini-assistant-backup.service.before-* 2>/dev/null | tail -n +11 | xargs -r rm -f || true
  ls -1t "${BACKUP_DIR}"/gemini-assistant-backup.timer.before-* 2>/dev/null | tail -n +11 | xargs -r rm -f || true
  log "Unit записан в /etc/systemd. Служба не перезапускалась."
  log "Дальше вручную: systemctl restart gemini-assistant.service"
}

[[ "${EUID}" -eq 0 ]] || die "Запустите через sudo: sudo bash ${SOURCE_DIR}/install-update.sh"

if [[ "${1:-}" == "--rollback" ]]; then
  last="$(ls -1t "${BACKUP_DIR}"/gemini-assistant-before-*.tar.gz "${BACKUP_DIR}"/gemini-assistant-v4-before-*.tar.gz 2>/dev/null | head -1 || true)"
  [[ -n "${last}" ]] || die "резервных копий в ${BACKUP_DIR} нет"
  log "Откат кода из ${last} (служба systemd не трогается)"
  tmp="$(mktemp -d)"
  tar -xzf "${last}" -C "${tmp}"
  rsync -a --delete \
    --exclude='/venv/' --exclude='/.env' --exclude='*.sqlite3' \
    --exclude='*.sqlite3-*' --exclude='*tidal-session*' \
    --exclude='__pycache__/' --exclude='*.pyc' --exclude='.pytest_cache/' \
    "${tmp}/" "${DEST_DIR}/"
  venv_bak="$(ls -1t "${BACKUP_DIR}"/gemini-assistant-venv-before-*.tar.gz "${BACKUP_DIR}"/gemini-assistant-v4-venv-before-*.tar.gz 2>/dev/null | head -1 || true)"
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

if [[ "${1:-}" == "--apply-unit" ]]; then
  apply_unit
  exit 0
fi

if [[ -n "${1:-}" ]]; then
  die "неизвестный аргумент: ${1}"
fi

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
prepare_data_dir
ensure_rag_env_keys

if [[ -d "${DEST_DIR}" ]] && find "${DEST_DIR}" -mindepth 1 -maxdepth 1 ! -name venv -print -quit | grep -q .; then
  stamp="$(date +%Y%m%d-%H%M%S)"
  backup="${BACKUP_DIR}/gemini-assistant-before-${VERSION}-${stamp}.tar.gz"
  log "Создаю резервную копию текущего кода: ${backup}"
  tar -czf "${backup}" -C "${DEST_DIR}" \
    --exclude='./venv' --exclude='./.env' --exclude='*.sqlite3' \
    --exclude='*.sqlite3-*' --exclude='*tidal-session*' \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='.pytest_cache' .
  sha256sum "${backup}" > "${backup}.sha256"
  # хранить не больше 10 копий кода
  ls -1t "${BACKUP_DIR}"/gemini-assistant-before-*.tar.gz 2>/dev/null | tail -n +11 | xargs -r rm -f
  ls -1t "${BACKUP_DIR}"/gemini-assistant-before-*.tar.gz.sha256 2>/dev/null | tail -n +11 | xargs -r rm -f
  # совместимость со старыми именами архивов в том же каталоге
  ls -1t "${BACKUP_DIR}"/gemini-assistant-v4-before-*.tar.gz 2>/dev/null | tail -n +11 | xargs -r rm -f
  ls -1t "${BACKUP_DIR}"/gemini-assistant-v4-before-*.tar.gz.sha256 2>/dev/null | tail -n +11 | xargs -r rm -f
fi

if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  log "Создаю изолированное Python-окружение"
  python3 -m venv "${VENV_DIR}"
fi

if [[ -d "${VENV_DIR}" ]] && [[ -x "${VENV_DIR}/bin/python" ]]; then
  vstamp="$(date +%Y%m%d-%H%M%S)"
  vbackup="${BACKUP_DIR}/gemini-assistant-venv-before-${VERSION}-${vstamp}.tar.gz"
  log "Резервная копия venv: ${vbackup}"
  tar -czf "${vbackup}" -C "${VENV_DIR}" .
  sha256sum "${vbackup}" > "${vbackup}.sha256"
  ls -1t "${BACKUP_DIR}"/gemini-assistant-venv-before-*.tar.gz 2>/dev/null | tail -n +6 | xargs -r rm -f
  ls -1t "${BACKUP_DIR}"/gemini-assistant-venv-before-*.tar.gz.sha256 2>/dev/null | tail -n +6 | xargs -r rm -f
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
  "${SOURCE_DIR}/rag_client.py" \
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
ASSISTANT_DB="/tmp/gemini-assistant-install-check.sqlite3" \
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
log "Код: ${DEST_DIR}. Данные: ${DATA_DIR}."
log "Применить unit: sudo bash ${SOURCE_DIR}/install-update.sh --apply-unit"
log "Затем вручную: systemctl restart gemini-assistant.service"
log "Откат кода: sudo bash ${SOURCE_DIR}/install-update.sh --rollback"
log "Исходники: ${SOURCE_DIR}"
