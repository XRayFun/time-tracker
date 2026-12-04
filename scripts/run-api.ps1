# Starts the backend API (127.0.0.1:8765) from project .venv.
# Works from any cwd.
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $VenvPython)) {
    throw "Virtual environment not found. Run scripts\install.ps1 first."
}

Write-Host "Starting backend: http://127.0.0.1:8765"
& $VenvPython -m time_tracker.api.__main__ --host 127.0.0.1 --port 8765
exit $LASTEXITCODE
