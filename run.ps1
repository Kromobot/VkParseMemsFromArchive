param(
    [int]$Threads = 10,
    [string]$Output = ''
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

if (-not $Output) {
    $Output = Join-Path $PSScriptRoot 'output'
}

function Stop-WithMessage([string]$Message) {
    Write-Host ""
    Write-Host $Message -ForegroundColor Red
    Read-Host "Нажмите Enter, чтобы закрыть окно"
    exit 1
}

if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
    Stop-WithMessage "Не найден Python Launcher. Установите Python 3.12 x64 с python.org."
}

& py -3.12 -c "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) else 1)"
if ($LASTEXITCODE -ne 0) {
    Stop-WithMessage "Нужен Python 3.12 x64. Другие версии намеренно не используются."
}

$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host "Создаю локальное окружение Python 3.12..." -ForegroundColor Cyan
    & py -3.12 -m venv .venv
    if ($LASTEXITCODE -ne 0) { Stop-WithMessage "Не удалось создать .venv" }
}

Write-Host "Проверяю зависимости приложения..." -ForegroundColor Cyan
& $venvPython -m pip install --disable-pip-version-check -e .
if ($LASTEXITCODE -ne 0) { Stop-WithMessage "Не удалось установить Python-зависимости" }

$missingMediaTools = -not (Get-Command ffmpeg -ErrorAction SilentlyContinue) -or -not (Get-Command ffprobe -ErrorAction SilentlyContinue)
if ($missingMediaTools) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Stop-WithMessage "Не найдены FFmpeg/FFprobe и winget. Установите FFmpeg вручную и добавьте его в PATH."
    }
    $answer = Read-Host "FFmpeg не найден. Установить Gyan.FFmpeg через winget? [Y/N]"
    if ($answer -notmatch '^[YyДд]') {
        Stop-WithMessage "Без FFmpeg невозможно проверить и сжать видео."
    }
    & winget install --id Gyan.FFmpeg --exact --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) { Stop-WithMessage "winget не смог установить FFmpeg" }
    Stop-WithMessage "FFmpeg установлен. Закройте это окно и снова запустите «Запустить.bat», чтобы обновился PATH."
}

Write-Host "Потоков одновременно: $Threads" -ForegroundColor Cyan
& $venvPython -m vk_meme_collector.app --threads $Threads --output $Output
if ($LASTEXITCODE -ne 0) {
    Stop-WithMessage "Приложение завершилось с ошибкой. Текст ошибки находится выше."
}

