# Starts the PySide6 GUI from project .venv. Works from any cwd.
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $VenvPython)) {
    throw "Virtual environment not found. Run scripts\install.ps1 first."
}

& $VenvPython -m time_tracker.ui.__main__
exit $LASTEXITCODE
