# check.ps1 — локальная проверка проекта (Windows). SPEC §4.4.
# Читает tooling.project.json в корне проекта (если есть).
$ErrorActionPreference = 'Continue'
Set-Location $PSScriptRoot
$qa = if ($env:QA_VENV) { $env:QA_VENV } else { Join-Path $env:USERPROFILE '.venvs\qa' }
$qaPy = Join-Path $qa 'Scripts\python.exe'
if (Test-Path (Join-Path $qa 'Scripts')) {
    $env:PATH = "$(Join-Path $qa 'Scripts');$env:PATH"
}
# Предпочитаем QA-venv (PyYAML, mypy, …); иначе системный python
$Python = if (Test-Path $qaPy) { $qaPy } else { 'python' }

$fail = 0
function Step([string]$t) { Write-Host "`n== $t" }
function Run([scriptblock]$b) {
    & $b
    if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { $script:fail = 1 }
}

$cfg = @{
    compile     = @('.')
    types       = 'basedpyright'   # basedpyright | mypy-pi4 | none
    tests       = 'unittest-dist'  # unittest-dist | pi4-run | alice | pi3-venv | none
    shellRoots  = @('.')
}
$cfgPath = Join-Path $PSScriptRoot 'tooling.project.json'
if (Test-Path $cfgPath) {
    $j = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($j.compile) { $cfg.compile = @($j.compile) }
    if ($j.types) { $cfg.types = [string]$j.types }
    if ($j.tests) { $cfg.tests = [string]$j.tests }
    if ($j.shellRoots) { $cfg.shellRoots = @($j.shellRoots) }
}

Step 'Синтаксис Python'
foreach ($c in $cfg.compile) {
    if ($c -eq '.' -or (Test-Path $c)) {
        Write-Host "  compileall $c ($Python)"
        if ($c -eq '.') {
            Get-ChildItem -File -Filter '*.py' | ForEach-Object {
                Run { & $Python -m py_compile $_.FullName }
            }
        } else {
            Run { & $Python -m compileall -q $c }
        }
    } else {
        Write-Host "  ! нет пути $c"
        $fail = 1
    }
}

Step 'Ruff'
if (Get-Command ruff -ErrorAction SilentlyContinue) {
    Run { ruff check . }
} else {
    Write-Host 'ruff не найден — установите в %USERPROFILE%\.venvs\qa (см. standards/tooling/README.md)'
    $fail = 1
}

Step 'ShellCheck'
$sh = @()
foreach ($root in $cfg.shellRoots) {
    if (Test-Path $root) {
        $sh += Get-ChildItem -Path $root -Recurse -Filter *.sh -File -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -notmatch '\\(venv|\.venv|\.git)\\' }
    }
}
if ((Get-Command shellcheck -ErrorAction SilentlyContinue) -and $sh.Count -gt 0) {
    # -S warning: severity в .shellcheckrc нет (ShellCheck 0.12 → SC1107)
    Run { shellcheck -S warning @($sh.FullName) }
} else {
    Write-Host 'shellcheck не найден или нет .sh — этап пропущен'
}

Step 'Типы'
switch ($cfg.types) {
    'basedpyright' {
        if (-not (Test-Path 'pyrightconfig.json')) {
            Write-Host 'нет pyrightconfig.json — этап пропущен'
        } elseif (Get-Command basedpyright -ErrorAction SilentlyContinue) {
            Run { basedpyright }
        } else {
            Write-Host 'basedpyright не найден — этап пропущен с ошибкой'
            $fail = 1
        }
    }
    'mypy-pi4' {
        if (Test-Path 'dist\tests\run.py') {
            Push-Location dist
            Write-Host "  $Python tests\run.py"
            Run { & $Python tests\run.py }
            Pop-Location
        } else {
            Write-Host 'нет dist/tests/run.py'
            $fail = 1
        }
    }
    default { Write-Host "типы: режим $($cfg.types) — пропуск" }
}

Step 'Тесты'
switch ($cfg.tests) {
    'unittest-dist' {
        if (Test-Path 'dist\tests') {
            Push-Location dist
            Run { & $Python -m unittest discover -s tests }
            Pop-Location
        } elseif (Test-Path 'tests') {
            Run { & $Python -m unittest discover -s tests }
        } else {
            Write-Host 'нет tests/ — этап пропущен'
        }
    }
    'pi4-run' {
        Write-Host 'тесты pi4 входят в этап «Типы» (tests/run.py)'
    }
    'alice' {
        if (Test-Path 'dist\tests') {
            Push-Location dist
            Run { & $Python -m unittest discover -s tests }
            Pop-Location
        } else {
            Write-Host 'нет dist/tests — этап пропущен'
        }
    }
    'pi3-venv' {
        $py = $null
        if (Test-Path 'dist\.venv\Scripts\python.exe') { $py = (Resolve-Path 'dist\.venv\Scripts\python.exe').Path }
        elseif (Test-Path '.venv\Scripts\python.exe') { $py = (Resolve-Path '.venv\Scripts\python.exe').Path }
        elseif (Test-Path 'dist\.venv\bin\python') { $py = (Resolve-Path 'dist\.venv\bin\python').Path }
        if (-not $py) {
            Write-Host 'нет dist/.venv (requests/numpy) — тесты на ПК пропущены; полный прогон на Pi или после создания venv из requirements-v4.txt'
        } elseif (Test-Path 'dist\tests') {
            Push-Location dist
            Write-Host "  $py -m unittest discover -s tests"
            Run { & $py -m unittest discover -s tests }
            Pop-Location
        } else {
            Write-Host 'нет dist/tests'
            $fail = 1
        }
    }
    default { Write-Host "тесты: режим $($cfg.tests) — пропуск" }
}

if ($fail -eq 0) { Write-Host "`nВСЁ ПРОШЛО"; exit 0 }
Write-Host "`nЕСТЬ ОШИБКИ"; exit 1
