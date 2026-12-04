# Registers per-user (HKCU) autostart of the tray application.
# No administrator rights required. Run again to re-register, use -Remove to undo.
# Removal affects future logons only and never stops running user processes.
param(
    [switch]$Remove
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$ValueName = "TimeTracker"
$LegacyValueName = "TimeTrackerBackend"
$UiExe = Join-Path $ProjectRoot "dist\ui\ui.exe"
$VenvPythonW = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"

if ($Remove) {
    foreach ($Name in @($ValueName, $LegacyValueName)) {
        if (Get-ItemProperty -Path $RunKey -Name $Name -ErrorAction SilentlyContinue) {
            Remove-ItemProperty -Path $RunKey -Name $Name
            Write-Host "Autostart entry removed ($Name)."
        }
    }
    Write-Host "Autostart is disabled for future logons. Running processes were not stopped."
    exit 0
}

if (Test-Path $UiExe) {
    $Command = "`"$UiExe`" --start-minimized"
} elseif (Test-Path $VenvPythonW) {
    $Command = "`"$VenvPythonW`" -m time_tracker.ui.__main__ --start-minimized"
} else {
    throw "Neither dist\ui\ui.exe nor .venv pythonw.exe found. Run scripts\install.ps1 or scripts\build.ps1 first."
}

New-ItemProperty -Path $RunKey -Name $ValueName -Value $Command -PropertyType String -Force | Out-Null
# Replace the previous backend-only registration only after the GUI entry exists.
if (Get-ItemProperty -Path $RunKey -Name $LegacyValueName -ErrorAction SilentlyContinue) {
    Remove-ItemProperty -Path $RunKey -Name $LegacyValueName
}

$Actual = Get-ItemPropertyValue -Path $RunKey -Name $ValueName
if ($Actual -ne $Command) {
    throw "Autostart verification failed for $ValueName"
}
Write-Host "Autostart registered (HKCU, no admin): $ValueName = $Actual"
Write-Host "At logon the app will start minimized to the system tray; GUI ensures backend availability."
