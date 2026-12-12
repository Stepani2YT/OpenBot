#requires -Version 5.1
<#
.SYNOPSIS
    Builds the OpenBot release: a portable ZIP and a single-file setup EXE.

.DESCRIPTION
    Builds a self-contained OpenBot.exe (PyInstaller bundles Python and the
    dependencies), then creates dist\OpenBot-<version>.zip and
    dist\OpenBot-Setup-<version>.exe. The target PC does not need Python.

.PARAMETER Version
    Overrides the version taken from openbot\__init__.py.

.PARAMETER NoZip
    Skips the portable ZIP.

.PARAMETER NoExe
    Skips the single-file setup EXE.
#>
[CmdletBinding()]
param(
    [string]$Version,
    [switch]$NoZip,
    [switch]$NoExe
)

$ErrorActionPreference = "Stop"

function Write-Step {
    param([string]$Text)
    Write-Host ""
    Write-Host "  $Text" -ForegroundColor Cyan
}

function Write-Ok {
    param([string]$Text)
    Write-Host "    [ok] $Text" -ForegroundColor Green
}

function Reset-Directory {
    param([string]$Path)
    if (Test-Path $Path) {
        Remove-Item -LiteralPath $Path -Recurse -Force
    }
    New-Item -ItemType Directory -Force -Path $Path | Out-Null
}

$root = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path (Join-Path $root "bot.py"))) {
    throw "Run this script from the OpenBot installer folder (bot.py was not found in $root)."
}

if (-not $Version) {
    $init = Join-Path $root "openbot\__init__.py"
    $match = Select-String -LiteralPath $init -Pattern '__version__\s*=\s*"([^"]+)"'
    if (-not $match) {
        throw "Could not read __version__ from $init."
    }
    $Version = $match.Matches[0].Groups[1].Value.Trim()
}

$dist = Join-Path $root "dist"
$stage = Join-Path $dist "OpenBot-$Version"
$zipPath = Join-Path $dist "OpenBot-$Version.zip"
$exePath = Join-Path $dist "OpenBot-Setup-$Version.exe"
$pkg = Join-Path $dist "_iexpress"
$sedPath = Join-Path $pkg "OpenBot-Setup.sed"

Write-Host ""
Write-Host "  Building OpenBot $Version" -ForegroundColor Cyan

# -- build the self-contained executable --------------------------------
Write-Step "Looking for Python and PyInstaller..."
$python = $null
$pyLauncher = Get-Command py -ErrorAction SilentlyContinue
if ($pyLauncher) {
    $probe = & $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null
    if ($LASTEXITCODE -eq 0 -and $probe) {
        $python = ($probe | Select-Object -First 1).Trim()
    }
}
if (-not $python) {
    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCommand) { $python = $pythonCommand.Source }
}
if (-not $python) {
    throw "Python 3.11+ is required to BUILD the release (it is not needed on the target PC)."
}
$versionText = (& $python -c "import sys; print('%d.%d' % sys.version_info[:2])").Trim()
Write-Ok "Build Python $versionText"

& $python -m PyInstaller --version *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Step "Installing PyInstaller..."
    & $python -m pip install --upgrade pyinstaller --disable-pip-version-check --no-input
    if ($LASTEXITCODE -ne 0) {
        throw "Could not install PyInstaller."
    }
}

$buildRoot = Join-Path $root "build"
$pyiDist = Join-Path $buildRoot "pyinstaller"
$pyiWork = Join-Path $buildRoot "work"
New-Item -ItemType Directory -Force -Path $buildRoot | Out-Null

Write-Step "Building OpenBot.exe with Python and dependencies bundled..."
& $python -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --console `
    --name OpenBot `
    --distpath $pyiDist `
    --workpath $pyiWork `
    --specpath $buildRoot `
    (Join-Path $root "bot.py")
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed."
}
$frozenDir = Join-Path $pyiDist "OpenBot"
if (-not (Test-Path (Join-Path $frozenDir "OpenBot.exe"))) {
    throw "PyInstaller did not produce OpenBot.exe."
}
Write-Ok "Self-contained executable ready"

# -- stage the application files ----------------------------------------
Write-Step "Staging application files..."
Reset-Directory $stage

Copy-Item -LiteralPath (Join-Path $frozenDir "OpenBot.exe") -Destination $stage -Force
Copy-Item -LiteralPath (Join-Path $frozenDir "_internal") -Destination $stage -Recurse -Force
$appItems = @(
    "Bot.md",
    "start_openbot.vbs",
    "start_bot.bat",
    "README.md",
    "LICENSE"
)
foreach ($item in $appItems) {
    $source = Join-Path $root $item
    if (Test-Path $source) {
        Copy-Item -LiteralPath $source -Destination $stage -Recurse -Force
    }
    else {
        Write-Warning "Missing app item: $source"
    }
}

# Only the Modelfile belongs in the release: ollama\models holds multi-gigabyte
# weights and may even contain locked partial downloads while Ollama is running.
$modelfile = Join-Path $root "ollama\Modelfile"
if (Test-Path $modelfile) {
    $ollamaStage = Join-Path $stage "ollama"
    New-Item -ItemType Directory -Force -Path $ollamaStage | Out-Null
    Copy-Item -LiteralPath $modelfile -Destination $ollamaStage -Force
}
else {
    Write-Warning "Missing app item: $modelfile"
}

$installerDir = Join-Path $stage "installer"
New-Item -ItemType Directory -Force -Path $installerDir | Out-Null
foreach ($file in @("install.ps1", "uninstall.ps1", "README-INSTALL.txt")) {
    $source = Join-Path $PSScriptRoot $file
    if (Test-Path $source) {
        Copy-Item -LiteralPath $source -Destination $installerDir -Force
    }
    else {
        Write-Warning "Missing installer file: $source"
    }
}

# Never ship caches or personal data.
Get-ChildItem -Path $stage -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem -Path $stage -Recurse -File -Include "*.pyc", "*.pyo" -ErrorAction SilentlyContinue |
    Remove-Item -Force -ErrorAction SilentlyContinue
foreach ($unwanted in @(".env", "tgbot_token.txt", "data", "workspace", ".venv")) {
    $path = Join-Path $stage $unwanted
    if (Test-Path $path) {
        Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction SilentlyContinue
    }
}
Write-Ok "Staged in $stage"

# -- portable ZIP -------------------------------------------------------
if (-not $NoZip) {
    Write-Step "Creating the portable ZIP..."
    if (Test-Path $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
    Compress-Archive -Path $stage -DestinationPath $zipPath -CompressionLevel Optimal
    Write-Ok $zipPath
}

# -- single-file setup EXE ----------------------------------------------
if ($NoExe) {
    Write-Host ""
    Write-Host "  Done (EXE skipped)." -ForegroundColor Green
    exit 0
}

$iexpress = Join-Path $env:WINDIR "System32\iexpress.exe"
if (-not (Test-Path $iexpress)) {
    Write-Warning "IExpress was not found; skipping the setup EXE."
    exit 0
}

Write-Step "Preparing the single-file setup EXE..."
Reset-Directory $pkg

# app.zip keeps the folder structure (IExpress alone flattens directories).
$appZip = Join-Path $pkg "app.zip"
Compress-Archive -Path (Join-Path $stage "*") -DestinationPath $appZip -CompressionLevel Optimal
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "OpenBot-Setup.cmd") -Destination $pkg -Force
$readme = Join-Path $PSScriptRoot "README-INSTALL.txt"
if (Test-Path $readme) {
    Copy-Item -LiteralPath $readme -Destination $pkg -Force
}

if (Test-Path $exePath) { Remove-Item -LiteralPath $exePath -Force }

# The SED file is IExpress' build recipe. Paths must be absolute; keep the
# build folder free of spaces (IExpress does not quote them reliably).
$sed = @"
[Version]
Class=IEXPRESS
SEDVersion=3
[Options]
PackagePurpose=InstallApp
ShowInstallProgramWindow=0
HideExtractAnimation=1
UseLongFileName=1
InsideCompressed=0
CAB_FixedSize=0
CAB_ResvCodeSigning=0
RebootMode=N
InstallPrompt=
DisplayLicense=
FinishMessage=
TargetName=$exePath
FriendlyName=OpenBot Setup
AppLaunched=OpenBot-Setup.cmd
PostInstallCmd=<None>
AdminQuietInstCmd=
UserQuietInstCmd=
SourceFiles=SourceFiles
[Strings]
FILE0="app.zip"
FILE1="OpenBot-Setup.cmd"
FILE2="README-INSTALL.txt"
[SourceFiles]
SourceFiles0=$pkg\
[SourceFiles0]
%FILE0%=
%FILE1%=
%FILE2%=
"@
Set-Content -LiteralPath $sedPath -Value $sed -Encoding ASCII

# iexpress.exe is a GUI app: start it explicitly and wait for it to finish,
# otherwise the build continues before the EXE is fully written.
$iexpressProcess = Start-Process -FilePath $iexpress -ArgumentList @("/N", "/Q", $sedPath) -Wait -PassThru
if ($iexpressProcess.ExitCode -ne 0) {
    throw "IExpress failed with exit code $($iexpressProcess.ExitCode)."
}

# IExpress may return before the file is flushed to disk.
for ($i = 0; $i -lt 60; $i++) {
    if (Test-Path $exePath) { break }
    Start-Sleep -Milliseconds 500
}
if (-not (Test-Path $exePath)) {
    throw "The setup EXE was not created. Check the IExpress build output."
}
Write-Ok $exePath

Write-Host ""
Write-Host "  Build complete." -ForegroundColor Green
if (-not $NoZip) { Write-Host "  ZIP: $zipPath" }
Write-Host "  EXE: $exePath"
Write-Host ""
