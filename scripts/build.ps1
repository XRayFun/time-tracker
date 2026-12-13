# Builds standalone backend.exe and ui.exe with PyInstaller.
# tzdata is bundled as a hidden import; runtime data stays outside the exe
# (project root / TIME_TRACKER_HOME: data\, reports\).
[CmdletBinding()]
param(
    [string]$DistDirectory = "",
    [string]$WorkDirectory = ""
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$DistDir = if ($DistDirectory) {
    if ([IO.Path]::IsPathRooted($DistDirectory)) { $DistDirectory } else { Join-Path $ProjectRoot $DistDirectory }
} else { Join-Path $ProjectRoot "dist" }
$BuildWorkDir = if ($WorkDirectory) {
    if ([IO.Path]::IsPathRooted($WorkDirectory)) { $WorkDirectory } else { Join-Path $ProjectRoot $WorkDirectory }
} else { Join-Path $ProjectRoot "build" }
$IconFile = Join-Path $ProjectRoot "assets\time-tracker.ico"

if (-not (Test-Path $VenvPython)) {
    throw "Virtual environment not found. Run scripts\install.ps1 first."
}
if (-not (Test-Path $IconFile)) {
    throw "Icon not found. Run .venv\Scripts\python.exe scripts\generate_icons.py first."
}
New-Item -ItemType Directory -Path $DistDir -Force | Out-Null
New-Item -ItemType Directory -Path $BuildWorkDir -Force | Out-Null

# Ensure build tooling, icon conversion support and tzdata are present in the venv.
& $VenvPython -m pip install --quiet "pyinstaller>=6.10,<7" "tzdata>=2025.2" "Pillow>=11,<13"
if ($LASTEXITCODE -ne 0) { throw "Failed to install build dependencies" }

Push-Location $ProjectRoot
try {
    & $VenvPython -m PyInstaller `
        --noconfirm `
        --clean `
        --distpath $DistDir `
        --workpath $BuildWorkDir `
        --name backend `
        --paths src `
        --hidden-import tzdata `
        --hidden-import time_tracker.api.__main__ `
        src\time_tracker\api\__main__.py
    if ($LASTEXITCODE -ne 0) { throw "Backend build failed" }

    & $VenvPython -m PyInstaller `
        --noconfirm `
        --clean `
        --distpath $DistDir `
        --workpath $BuildWorkDir `
        --windowed `
        --name ui `
        --icon $IconFile `
        --add-data "$IconFile;assets" `
        --paths src `
        --hidden-import tzdata `
        --hidden-import time_tracker.ui.__main__ `
        src\time_tracker\ui\__main__.py
    if ($LASTEXITCODE -ne 0) { throw "UI build failed" }
} finally {
    Pop-Location
}

Write-Host ""
Write-Host "Build complete:"
Write-Host "  $DistDir\backend\backend.exe"
Write-Host "  $DistDir\ui\ui.exe"
Write-Host "Runtime data (data\, reports\) is shared in $DistDir (or TIME_TRACKER_HOME), outside both executables."
