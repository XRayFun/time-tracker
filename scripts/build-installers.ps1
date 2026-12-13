# Builds TimeTracker-Setup-<version>.exe and TimeTracker-<version>-install.sh.
# The optional Inno Setup compiler is verified and unpacked only under build/tools.
[CmdletBinding()]
param(
    [switch]$SkipBuild,
    [switch]$NoToolDownload
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$OutputDir = Join-Path $ProjectRoot "dist\installers"
$BuildDir = Join-Path $ProjectRoot "build"
$PayloadDir = Join-Path $BuildDir "installer-payload\dist"
$BuildWorkDir = Join-Path $BuildDir "installer-payload\work"
$InnoVersion = "7.1.1"
$InnoAsset = "innosetup-$InnoVersion-x64.exe"
$InnoRelease = "is-7_1_1"
$InnoUrl = "https://github.com/jrsoftware/issrc/releases/download/$InnoRelease/$InnoAsset"
$InnoSha256 = "8A5A6711C3766A6E5FB74F280BA0E3551E719CE94538D901FDBD1F8F9920B3F0"

if (-not (Test-Path -LiteralPath $VenvPython)) {
    throw "Virtual environment not found. Run scripts\install.ps1 first."
}
if (-not $SkipBuild) {
    & (Join-Path $PSScriptRoot "build.ps1") -DistDirectory $PayloadDir -WorkDirectory $BuildWorkDir
    if ($LASTEXITCODE -ne 0) { throw "Application build failed" }
}
foreach ($Component in @("backend\backend.exe", "ui\ui.exe")) {
    if (-not (Test-Path -LiteralPath (Join-Path $PayloadDir $Component))) {
        throw "Missing installer payload component $Component. Run this script without -SkipBuild."
    }
}

New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
& $VenvPython (Join-Path $PSScriptRoot "build_linux_installer.py") --output-dir $OutputDir
if ($LASTEXITCODE -ne 0) { throw "Linux installer build failed" }

function Find-InnoCompiler {
    $Candidates = @()
    if ($env:TIME_TRACKER_ISCC) { $Candidates += $env:TIME_TRACKER_ISCC }
    $Candidates += @(
        (Join-Path $BuildDir "tools\InnoSetup7\ISCC.exe"),
        "C:\Program Files\Inno Setup 7\ISCC.exe",
        "C:\Program Files (x86)\Inno Setup 7\ISCC.exe",
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
    )
    foreach ($Candidate in $Candidates) {
        if ($Candidate -and (Test-Path -LiteralPath $Candidate -PathType Leaf)) {
            return (Resolve-Path -LiteralPath $Candidate).Path
        }
    }
    return $null
}

$ISCC = Find-InnoCompiler
if (-not $ISCC) {
    if ($NoToolDownload) {
        throw "Inno Setup not found. Set TIME_TRACKER_ISCC or omit -NoToolDownload."
    }
    $DownloadDir = Join-Path $BuildDir "downloads"
    $InnoDir = Join-Path $BuildDir "tools\InnoSetup7"
    New-Item -ItemType Directory -Path $DownloadDir -Force | Out-Null
    $InstallerFile = Join-Path $DownloadDir $InnoAsset
    if (-not (Test-Path -LiteralPath $InstallerFile)) {
        Write-Host "Downloading the official signed Inno Setup $InnoVersion compiler..."
        Invoke-WebRequest -Uri $InnoUrl -OutFile $InstallerFile
    }
    $ActualHash = (Get-FileHash -LiteralPath $InstallerFile -Algorithm SHA256).Hash
    if ($ActualHash -ne $InnoSha256) {
        throw "Inno Setup hash mismatch. Expected $InnoSha256, got $ActualHash"
    }
    $Signature = Get-AuthenticodeSignature -LiteralPath $InstallerFile
    if ($Signature.Status -ne "Valid" -or $Signature.SignerCertificate.Subject -notlike "*Pyrsys B.V.*") {
        throw "Inno Setup Authenticode verification failed: $($Signature.Status)"
    }
    New-Item -ItemType Directory -Path $InnoDir -Force | Out-Null
    $PortableArgs = @(
        "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-",
        "/PORTABLE=1", "/CURRENTUSER", "/DIR=`"$InnoDir`""
    )
    $ToolProcess = Start-Process -FilePath $InstallerFile -ArgumentList $PortableArgs -Wait -PassThru
    if ($ToolProcess.ExitCode -ne 0) { throw "Portable Inno Setup extraction failed" }
    $ISCC = Find-InnoCompiler
    if (-not $ISCC) { throw "ISCC.exe was not produced by portable Inno Setup extraction" }
}

$Version = (& $VenvPython -c "import sys; sys.path.insert(0, r'$PSScriptRoot'); from build_linux_installer import read_version; print(read_version())").Trim()
if ($LASTEXITCODE -ne 0 -or -not $Version) { throw "Could not read application version" }
& $ISCC --quiet-progress --no-ide-signtools "/DAppVersion=$Version" "/DPayloadDir=$PayloadDir" (Join-Path $ProjectRoot "installer\windows.iss")
if ($LASTEXITCODE -ne 0) { throw "Windows installer compilation failed with exit code $LASTEXITCODE" }

$Artifacts = @(
    (Join-Path $OutputDir "TimeTracker-Setup-$Version.exe"),
    (Join-Path $OutputDir "TimeTracker-$Version-install.sh")
)
foreach ($Artifact in $Artifacts) {
    if (-not (Test-Path -LiteralPath $Artifact -PathType Leaf)) { throw "Missing installer artifact: $Artifact" }
    if ((Get-Item -LiteralPath $Artifact).Length -lt 1024) { throw "Installer artifact is unexpectedly small: $Artifact" }
}
$ChecksumLines = foreach ($Artifact in $Artifacts) {
    $Hash = (Get-FileHash -LiteralPath $Artifact -Algorithm SHA256).Hash.ToLowerInvariant()
    "$Hash  $(Split-Path -Leaf $Artifact)"
}
$ChecksumText = ($ChecksumLines -join "`n") + "`n"
[IO.File]::WriteAllText(
    (Join-Path $OutputDir "SHA256SUMS.txt"),
    $ChecksumText,
    (New-Object Text.UTF8Encoding($false))
)

Write-Host ""
Write-Host "Installers built:"
foreach ($Artifact in $Artifacts) {
    $Item = Get-Item -LiteralPath $Artifact
    Write-Host ("  {0} ({1:N1} MiB)" -f $Item.FullName, ($Item.Length / 1MB))
}
Write-Host "SHA-256: $(Join-Path $OutputDir 'SHA256SUMS.txt')"
