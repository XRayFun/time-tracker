# Installs project into isolated .venv (no global installs).
# Usage: powershell -ExecutionPolicy Bypass -File scripts\install.ps1
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvDir = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"

Write-Host "Project root: $ProjectRoot"

if (-not (Test-Path $VenvPython)) {
    Write-Host "Creating virtual environment in .venv ..."
    & python -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create venv. Is Python 3.12+ installed?" }
}

& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed" }

& $VenvPython -m pip install -e "$ProjectRoot[dev,build,sheets]"
if ($LASTEXITCODE -ne 0) { throw "Package installation failed" }

& $VenvPython -c "import time_tracker, sys; print('time_tracker OK, python', sys.version)"
Write-Host "Install complete. Use scripts\run-api.ps1 / scripts\run-ui.ps1."
