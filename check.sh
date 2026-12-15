#!/usr/bin/env bash
# check.sh — локальная проверка проекта (Linux/Pi). SPEC §4.4.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
QA="${QA_VENV:-$HOME/.venvs/qa}"
PATH="$QA/bin:$PATH"
fail=0
step() { printf '\n== %s\n' "$1"; }
run()  { "$@" || fail=1; }

# tooling.project.json → простые значения (без jq): python3
read_cfg() {
  python3 - <<'PY'
import json, os
from pathlib import Path
p = Path("tooling.project.json")
cfg = {
  "compile": ["dist"],
  "types": "basedpyright",
  "tests": "unittest-dist",
  "shellRoots": ["."],
}
if p.is_file():
    j = json.loads(p.read_text(encoding="utf-8"))
    cfg.update({k: j[k] for k in cfg if k in j})
print(json.dumps(cfg, ensure_ascii=False))
PY
}
CFG_JSON=$(read_cfg)
cfg_get() { python3 -c 'import json,sys; print(json.dumps(json.loads(sys.argv[1])[sys.argv[2]]))' "$CFG_JSON" "$1"; }

step "Синтаксис Python"
while IFS= read -r c; do
  [ -n "$c" ] || continue
  if [ "$c" = "." ]; then
    echo "  py_compile *.py (корень)"
    for f in ./*.py; do
      [ -f "$f" ] || continue
      run python3 -m py_compile "$f"
    done
  elif [ -d "$c" ] || [ -f "$c" ]; then
    echo "  compileall $c"
    run python3 -m compileall -q "$c"
  else
    echo "  ! нет пути $c"; fail=1
  fi
done < <(python3 -c 'import json,sys; print("\n".join(json.loads(sys.argv[1])))' "$(cfg_get compile)")

step "Ruff"
if command -v ruff >/dev/null 2>&1; then
  run ruff check .
else
  echo "ruff не найден — см. standards/tooling/README.md"; fail=1
fi

step "ShellCheck"
sh_files=()
while IFS= read -r root; do
  [ -n "$root" ] || continue
  [ -e "$root" ] || continue
  while IFS= read -r -d '' f; do sh_files+=("$f"); done < <(
    find "$root" -name '*.sh' -not -path './venv/*' -not -path './.venv/*' -not -path './.git/*' -print0 2>/dev/null
  )
done < <(python3 -c 'import json,sys; print("\n".join(json.loads(sys.argv[1])))' "$(cfg_get shellRoots)")
if command -v shellcheck >/dev/null 2>&1 && [ "${#sh_files[@]}" -gt 0 ]; then
  # -S warning: директивы severity в .shellcheckrc нет (ShellCheck 0.12 → SC1107)
  run shellcheck -S warning "${sh_files[@]}"
else
  echo "shellcheck не найден или нет .sh — этап пропущен"
fi

PY="${QA}/bin/python3"
[ -x "$PY" ] || PY=python3

TYPES=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]))' "$(cfg_get types)")
step "Типы"
case "$TYPES" in
  basedpyright)
    if [ ! -f pyrightconfig.json ]; then
      echo "нет pyrightconfig.json — этап пропущен"
    elif command -v basedpyright >/dev/null 2>&1; then
      run basedpyright
    else
      echo "basedpyright не найден"; fail=1
    fi
    ;;
  mypy-pi4)
    if [ -f dist/tests/run.py ]; then
      echo "  $PY tests/run.py"
      (cd dist && run "$PY" tests/run.py) || fail=1
    else
      echo "нет dist/tests/run.py"; fail=1
    fi
    ;;
  *) echo "типы: режим $TYPES — пропуск" ;;
esac

TESTS=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]))' "$(cfg_get tests)")
step "Тесты"
case "$TESTS" in
  unittest-dist|alice)
    if [ -d dist/tests ]; then
      (cd dist && run "$PY" -m unittest discover -s tests) || fail=1
    elif [ -d tests ]; then
      run "$PY" -m unittest discover -s tests || fail=1
    else
      echo "нет tests/ — этап пропущен"
    fi
    ;;
  pi4-run)
    echo "тесты pi4 входят в этап «Типы» (tests/run.py)"
    ;;
  pi3-venv)
    if [ -x dist/.venv/bin/python ]; then
      VPY=dist/.venv/bin/python
    elif [ -x .venv/bin/python ]; then
      VPY=.venv/bin/python
    else
      echo "нет dist/.venv (requests/numpy) — тесты пропущены; полный прогон на Pi или после создания venv из requirements-v4.txt"
      VPY=""
    fi
    if [ -n "$VPY" ]; then
      if [ -d dist/tests ]; then
        (cd dist && run "$VPY" -m unittest discover -s tests) || fail=1
      else
        echo "нет dist/tests"; fail=1
      fi
    fi
    ;;
  *) echo "тесты: режим $TESTS — пропуск" ;;
esac

if [ "$fail" -eq 0 ]; then echo; echo "ВСЁ ПРОШЛО"; exit 0; fi
echo; echo "ЕСТЬ ОШИБКИ"; exit 1
