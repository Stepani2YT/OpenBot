#requires -Version 5.1
<#
.SYNOPSIS
    OpenBot installer for Windows.

.DESCRIPTION
    Per-user installation: no administrator rights required. Copies the app,
    creates a private virtualenv, writes the Telegram/provider configuration,
    creates Startup and Start Menu shortcuts, registers an uninstaller, and
    optionally starts the bot.

    Run it from the release folder (next to bot.py) or from installer\ in a
    source checkout.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "Programs\OpenBot"),
    [string]$SourceDir,
    [string]$TelegramToken,
    [ValidateSet("openrouter", "ollama", "pollinations", "mixed")]
    [string]$Provider,
    [string]$OpenRouterKey,
    [string]$Model,
    [switch]$Unattended,
    [switch]$Force,
    [switch]$NoStartup,
    [switch]$NoShortcuts,
    [switch]$NoStart,
    [switch]$SkipModel,
    [switch]$SkipTokenCheck,
    [switch]$Start
)

$ErrorActionPreference = "Stop"
$Version = "1.0.0"

function Write-Banner {
    Write-Host ""
    Write-Host "  +--------------------------------------------------+" -ForegroundColor Cyan
    Write-Host "  |   OpenBot $Version - Windows installer" -ForegroundColor Cyan
    Write-Host "  |   per-user install, no administrator rights       |" -ForegroundColor Cyan
    Write-Host "  +--------------------------------------------------+" -ForegroundColor Cyan
    Write-Host ""
}

function Write-Step {
    param([string]$Text)
    Write-Host ""
    Write-Host "  $Text" -ForegroundColor Cyan
}

function Write-Ok {
    param([string]$Text)
    Write-Host "    [ok] $Text" -ForegroundColor Green
}

function Write-Warn {
    param([string]$Text)
    Write-Host "    [!]  $Text" -ForegroundColor Yellow
}

function Fail {
    param([string]$Text)
    Write-Host "    [x]  $Text" -ForegroundColor Red
    exit 1
}

function Read-Input {
    param(
        [string]$Prompt,
        [string]$Default = "",
        [switch]$Secret
    )
    if ($Unattended) { return $Default }
    if ($Secret) {
        $secure = Read-Host -Prompt $Prompt -AsSecureString
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        try {
            return [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
        }
        finally {
            [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
        }
    }
    $value = Read-Host -Prompt $Prompt
    if ([string]::IsNullOrWhiteSpace($value)) { return $Default }
    return $value.Trim()
}

function Read-Confirm {
    param([string]$Prompt, [bool]$Default = $true)
    if ($Unattended) { return $Default }
    $suffix = "[Y/n]"
    if (-not $Default) { $suffix = "[y/N]" }
    while ($true) {
        $answer = Read-Host -Prompt "$Prompt $suffix"
        if ([string]::IsNullOrWhiteSpace($answer)) { return $Default }
        switch ($answer.Trim().ToLowerInvariant()) {
            "y" { return $true }
            "yes" { return $true }
            "n" { return $false }
            "no" { return $false }
            default { Write-Host "    Please answer y or n." -ForegroundColor Yellow }
        }
    }
}

function Get-PythonExe {
    $candidates = @()
    foreach ($version in @("3.14", "3.13", "3.12", "3.11")) {
        $candidates += @{ File = "py"; Args = @("-$version") }
    }
    $candidates += @{ File = "py"; Args = @("-3") }
    $candidates += @{ File = "python"; Args = @() }

    foreach ($candidate in $candidates) {
        $command = Get-Command $candidate.File -ErrorAction SilentlyContinue
        if (-not $command) { continue }
        try {
            $exeOutput = & $command.Source @($candidate.Args) -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -ne 0 -or -not $exeOutput) { continue }
            $exe = ($exeOutput | Select-Object -First 1).Trim()
            if (-not (Test-Path $exe)) { continue }
            $versionText = & $exe -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
            if (-not $versionText) { continue }
            if ([version]$versionText.Trim() -ge [version]"3.11") { return $exe }
        }
        catch {
            # try the next launcher
        }
    }
    return $null
}

function Find-InstalledPython {
    $root = Join-Path $env:LOCALAPPDATA "Programs\Python"
    if (-not (Test-Path $root)) { return $null }
    $dirs = Get-ChildItem -Path $root -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending
    foreach ($dir in $dirs) {
        $exe = Join-Path $dir.FullName "python.exe"
        if (Test-Path $exe) {
            $versionText = & $exe -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
            if ($versionText -and ([version]$versionText.Trim() -ge [version]"3.11")) {
                return $exe
            }
        }
    }
    return $null
}

function Get-OllamaExe {
    $command = Get-Command ollama -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $candidate = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
    if (Test-Path $candidate) { return $candidate }
    return $null
}

function Test-OllamaUp {
    try {
        Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/version" -TimeoutSec 3 | Out-Null
        return $true
    }
    catch {
        return $false
    }
}

function Start-Ollama {
    param([string]$Exe)
    if (Test-OllamaUp) { return }
    Start-Process -FilePath $Exe -ArgumentList "serve" -WindowStyle Hidden
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Seconds 1
        if (Test-OllamaUp) { return }
    }
    Fail "Ollama did not start. Run 'ollama serve' once and rerun the installer."
}

function Install-LocalModel {
    param([string]$InstallDir)

    $ollamaExe = Get-OllamaExe
    if (-not $ollamaExe) {
        Write-Warn "Ollama is not installed."
        if ($Unattended) {
            Fail "Install Ollama from https://ollama.com/download and rerun."
        }
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            Fail "Install Ollama from https://ollama.com/download and rerun."
        }
        if (Read-Confirm "Install Ollama with winget now?" $true) {
            & winget install --id Ollama.Ollama --silent --accept-package-agreements --accept-source-agreements
            $ollamaExe = Get-OllamaExe
        }
    }
    if (-not $ollamaExe) {
        Fail "Ollama is required for the local model."
    }
    Start-Ollama $ollamaExe
    Write-Ok "Ollama is running."

    if (-not $SkipModel -and (Read-Confirm "Download the local Qwen3 8B model now (~5 GB)?" $true)) {
        & $ollamaExe pull qwen3:8b
        if ($LASTEXITCODE -ne 0) { Write-Warn "ollama pull failed; the bot will report it at startup." }
        & $ollamaExe create openbot-qwen3 -f (Join-Path $InstallDir "ollama\Modelfile")
        if ($LASTEXITCODE -ne 0) { Write-Warn "ollama create failed; run it again manually." }
        else { Write-Ok "Local model openbot-qwen3 created." }
    }
    return $ollamaExe
}

function New-ShortcutFile {
    param(
        [string]$Path,
        [string]$Target,
        [string]$Arguments,
        [string]$WorkingDirectory,
        [string]$Description,
        [string]$Icon
    )
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($Path)
    $shortcut.TargetPath = $Target
    $shortcut.Arguments = $Arguments
    $shortcut.WorkingDirectory = $WorkingDirectory
    $shortcut.Description = $Description
    if ($Icon) { $shortcut.IconLocation = $Icon }
    $shortcut.Save()
}

function Stop-BotInDirectory {
    param([string]$Directory)
    $full = [IO.Path]::GetFullPath($Directory).TrimEnd("\")
    Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='pyw.exe' OR Name='OpenBot.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($full, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and ($_.Name -eq "OpenBot.exe" -or $_.CommandLine -like "*bot.py*") } |
        ForEach-Object {
            try {
                Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
            }
            catch {
                # already gone
            }
        }
}

try {
    Write-Banner

    if (-not $IsWindows -and $PSVersionTable.PSEdition -eq "Core") {
        Fail "This installer is for Windows."
    }
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
        Fail "This installer is for Windows."
    }

    # -- source files ---------------------------------------------------
    if (-not $SourceDir) {
        $parent = Split-Path -Parent $PSScriptRoot
        if (Test-Path (Join-Path $parent "bot.py")) { $SourceDir = $parent }
        else { $SourceDir = $PSScriptRoot }
    }
    $SourceDir = (Resolve-Path -LiteralPath $SourceDir).Path
    $frozen = Test-Path (Join-Path $SourceDir "OpenBot.exe")
    if (-not $frozen -and -not (Test-Path (Join-Path $SourceDir "bot.py"))) {
        Fail "OpenBot files were not found in $SourceDir. Run the installer from the release folder."
    }

    $InstallDir = [IO.Path]::GetFullPath($InstallDir)
    $envPath = Join-Path $InstallDir ".env"
    $tokenPath = Join-Path $InstallDir "tgbot_token.txt"
    $existingConfig = (Test-Path $envPath) -and (Test-Path $tokenPath)
    $existingInstall = (Test-Path (Join-Path $InstallDir "OpenBot.exe")) -or (Test-Path (Join-Path $InstallDir "bot.py"))

    if ($existingInstall -and -not $Unattended -and -not $Force) {
        Write-Warn "An OpenBot installation already exists in $InstallDir."
        if (-not (Read-Confirm "Upgrade it (your data and settings are kept)?" $true)) {
            Fail "Installation cancelled."
        }
    }
    if ($existingInstall) {
        Write-Step "Stopping any running OpenBot..."
        Stop-BotInDirectory $InstallDir
        Start-Sleep -Milliseconds 500
        Write-Ok "Existing instance stopped."
    }

    # -- runtime --------------------------------------------------------
    if ($frozen) {
        Write-Step "Checking the bundled runtime..."
        Write-Ok "OpenBot.exe includes Python and all dependencies (nothing to install)."
    }
    else {
        Write-Step "Checking Python 3.11+..."
        $python = Get-PythonExe
        if (-not $python) {
            $python = Find-InstalledPython
        }
        if (-not $python) {
            Write-Warn "Python 3.11 or newer was not found."
            if ($Unattended) {
                Fail "Install Python 3.11+ from https://python.org and rerun the installer."
            }
            if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
                Fail "winget is not available. Install Python 3.11+ from https://python.org and rerun."
            }
            if (Read-Confirm "Install Python 3.12 with winget now?" $true) {
                & winget install --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
                $python = Get-PythonExe
                if (-not $python) { $python = Find-InstalledPython }
            }
        }
        if (-not $python) {
            Fail "Python is still unavailable. Install it from https://python.org and rerun the installer."
        }
        $pythonVersion = (& $python -c "import sys; print('%d.%d.%d' % sys.version_info[:3])").Trim()
        Write-Ok "Python $pythonVersion ($python)"
    }

    # -- copy files -----------------------------------------------------
    Write-Step "Installing OpenBot to $InstallDir ..."
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    if ($frozen) {
        $appItems = @(
            "OpenBot.exe",
            "_internal",
            "Bot.md",
            "start_openbot.vbs",
            "start_bot.bat",
            "README.md",
            "LICENSE"
        )
    }
    else {
        $appItems = @(
            "bot.py",
            "openbot",
            "Bot.md",
            "start_openbot.vbs",
            "start_bot.bat",
            "requirements.txt",
            "README.md",
            "LICENSE"
        )
    }
    foreach ($item in $appItems) {
        $source = Join-Path $SourceDir $item
        if (Test-Path $source) {
            Copy-Item -Path $source -Destination $InstallDir -Recurse -Force
        }
        else {
            Write-Warn "Missing: $source"
        }
    }

    # Copy only ollama\Modelfile: ollama\models contains multi-gigabyte weights
    # that must never be copied from a source checkout.
    $modelfile = Join-Path $SourceDir "ollama\Modelfile"
    if (Test-Path $modelfile) {
        New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir "ollama") | Out-Null
        Copy-Item -LiteralPath $modelfile -Destination (Join-Path $InstallDir "ollama\Modelfile") -Force
    }
    else {
        Write-Warn "Missing: $modelfile"
    }

    # The uninstaller must live next to the app so the Start Menu shortcut and
    # the HKCU uninstall entry can always find it, even after the setup
    # package's temporary folder is deleted.
    foreach ($script in @("uninstall.ps1", "install.ps1")) {
        $candidate = Join-Path $SourceDir (Join-Path "installer" $script)
        if (-not (Test-Path $candidate)) {
            $candidate = Join-Path $PSScriptRoot $script
        }
        if (Test-Path $candidate) {
            Copy-Item -LiteralPath $candidate -Destination (Join-Path $InstallDir $script) -Force
        }
    }
    Get-ChildItem -Path $InstallDir -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    Get-ChildItem -Path $InstallDir -Recurse -File -Include "*.pyc" -ErrorAction SilentlyContinue |
        Remove-Item -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir "data") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir "workspace") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir "workspace\inbox") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $InstallDir "workspace\screenshots") | Out-Null
    Write-Ok "Application files copied."

    # -- virtualenv -----------------------------------------------------
    if (-not $frozen) {
        Write-Step "Creating the private Python environment..."
        $venv = Join-Path $InstallDir ".venv"
        $venvPython = Join-Path $venv "Scripts\python.exe"
        if (-not (Test-Path $venvPython)) {
            & $python -m venv $venv
            if ($LASTEXITCODE -ne 0) { Fail "Could not create the virtual environment." }
        }
        Write-Ok "Virtual environment ready."

        Write-Step "Installing dependencies (aiogram, httpx)..."
        & $venvPython -m pip install --upgrade pip --disable-pip-version-check --no-input
        & $venvPython -m pip install -r (Join-Path $InstallDir "requirements.txt") --disable-pip-version-check --no-input
        if ($LASTEXITCODE -ne 0) {
            Fail "Dependency installation failed. Check your internet connection and try again."
        }
        Write-Ok "Dependencies installed."
    }

    # -- Telegram token -------------------------------------------------
    Write-Step "Configuring Telegram..."
    $token = $TelegramToken
    if (-not $token -and -not $Force -and (Test-Path $tokenPath)) {
        $existingToken = (Get-Content -LiteralPath $tokenPath -TotalCount 1 -ErrorAction SilentlyContinue)
        if ($existingToken) { $existingToken = $existingToken.Trim() }
        if ($existingToken -and (Read-Confirm "Keep the existing Telegram bot token?" $true)) {
            $token = $existingToken
        }
    }
    while (-not $token -or $token -notmatch '^\d{6,}:[A-Za-z0-9_-]{25,}$') {
        if ($Unattended) {
            Fail "A valid Telegram bot token is required (-TelegramToken)."
        }
        if ($token) { Write-Warn "That does not look like a bot token (expected 123456789:AA...)." }
        $token = Read-Input "Telegram bot token from @BotFather" ""
    }
    $token = $token.Trim()
    [IO.File]::WriteAllText($tokenPath, $token + "`r`n", (New-Object Text.UTF8Encoding($false)))
    Write-Ok "Token saved to tgbot_token.txt."

    if (-not $SkipTokenCheck) {
        try {
            $me = Invoke-RestMethod -Uri ("https://api.telegram.org/bot" + $token + "/getMe") -TimeoutSec 15
            if ($me.ok) {
                Write-Ok "Telegram bot: @$($me.result.username)"
            }
            else {
                Write-Warn "Telegram did not accept the token."
            }
        }
        catch {
            Write-Warn "Could not verify the token (offline or invalid). The bot will try at startup."
        }
    }

    # -- provider -------------------------------------------------------
    Write-Step "Configuring the AI provider..."
    $keepConfig = $false
    if ($existingConfig -and -not $Force -and -not $Unattended) {
        $keepConfig = Read-Confirm "Keep the existing provider settings in .env?" $true
    }

    $selectedProvider = $Provider
    $selectedModel = $Model
    $selectedKey = $OpenRouterKey
    $mixedMode = $false

    if ($keepConfig) {
        Write-Ok "Existing .env kept."
    }
    else {
        if (-not $selectedProvider) {
            Write-Host ""
            Write-Host "    1) OpenRouter   fast free cloud model, needs a free API key  [default]" -ForegroundColor White
            Write-Host "    2) Ollama       local model, works offline (~5 GB download)" -ForegroundColor White
            Write-Host "    3) Mixed        OpenRouter for chat, Ollama for files/commands" -ForegroundColor White
            Write-Host "    4) Pollinations keyless cloud, slow (one reply per ~45 s)" -ForegroundColor White
            $choice = Read-Input "Choose 1, 2, 3 or 4" "1"
            switch ($choice.Trim()) {
                "1" { $selectedProvider = "openrouter" }
                "2" { $selectedProvider = "ollama" }
                "3" { $selectedProvider = "mixed" }
                "4" { $selectedProvider = "pollinations" }
                default { $selectedProvider = "openrouter" }
            }
        }

        switch ($selectedProvider) {
            "openrouter" {
                if (-not $selectedKey) {
                    $selectedKey = Read-Input "OpenRouter API key (sk-or-...), Enter to skip" "" -Secret
                }
                if (-not $selectedKey) {
                    Fail "OpenRouter needs an API key. Create one at https://openrouter.ai/keys, or choose Ollama/Pollinations."
                }
                if (-not $selectedKey.StartsWith("sk-or-")) {
                    Write-Warn "The key does not start with sk-or-; continuing anyway."
                }
                try {
                    Invoke-RestMethod -Uri "https://openrouter.ai/api/v1/key" -Headers @{ Authorization = "Bearer $selectedKey" } -TimeoutSec 15 | Out-Null
                    Write-Ok "OpenRouter key accepted."
                }
                catch {
                    Write-Warn "Could not verify the OpenRouter key: $($_.Exception.Message)"
                }
                if (-not $selectedModel) { $selectedModel = "nvidia/nemotron-3.5-lightning:free" }
            }
            "ollama" {
                Install-LocalModel -InstallDir $InstallDir | Out-Null
                if (-not $selectedModel) { $selectedModel = "openbot-qwen3" }
            }
            "mixed" {
                $mixedMode = $true
                if (-not $selectedKey) {
                    $selectedKey = Read-Input "OpenRouter API key (sk-or-...), Enter to skip" "" -Secret
                }
                if (-not $selectedKey) {
                    Fail "Mixed mode needs an OpenRouter API key. Create one at https://openrouter.ai/keys, or choose Ollama."
                }
                if (-not $selectedKey.StartsWith("sk-or-")) {
                    Write-Warn "The key does not start with sk-or-; continuing anyway."
                }
                try {
                    Invoke-RestMethod -Uri "https://openrouter.ai/api/v1/key" -Headers @{ Authorization = "Bearer $selectedKey" } -TimeoutSec 15 | Out-Null
                    Write-Ok "OpenRouter key accepted."
                }
                catch {
                    Write-Warn "Could not verify the OpenRouter key: $($_.Exception.Message)"
                }
                if (-not $selectedModel) { $selectedModel = "nvidia/nemotron-3.5-lightning:free" }
                Write-Step "Setting up the local model for file and command tasks..."
                Install-LocalModel -InstallDir $InstallDir | Out-Null
            }
            "pollinations" {
                if (-not $selectedModel) { $selectedModel = "openai-fast" }
            }
        }

        $envProvider = $selectedProvider
        $envLines = @(
            "OPENBOT_PROVIDER=$envProvider",
            "OPENBOT_MODEL=$selectedModel",
            "OLLAMA_URL=http://127.0.0.1:11434/v1",
            "OLLAMA_FALLBACK_MODEL=openbot-qwen3",
            "OLLAMA_KEEP_ALIVE=30m",
            "OPENBOT_OLLAMA_REASONING=none",
            "OPENBOT_CLOUD_REASONING=none"
        )
        if ($mixedMode) {
            # The cloud provider is OpenRouter; Ollama handles file and
            # command tasks and stays available as the fallback.
            $envLines[0] = "OPENBOT_PROVIDER=openrouter"
            $envLines += "OPENBOT_MIXED_MODE=1"
            $envLines += "OPENBOT_LOCAL_MODEL=openbot-qwen3"
        }
        if ($selectedKey -and ($selectedProvider -eq "openrouter" -or $mixedMode)) {
            $envLines += "OPENROUTER_API_KEY=$selectedKey"
        }
        [IO.File]::WriteAllText($envPath, ($envLines -join "`r`n") + "`r`n", (New-Object Text.UTF8Encoding($false)))
        if ($mixedMode) {
            Write-Ok "Mixed mode configured: OpenRouter / $selectedModel for chat, Ollama / openbot-qwen3 for files and commands."
        }
        else {
            Write-Ok "Provider configured: $selectedProvider / $selectedModel."
        }
    }

    # Make sure upgrades pick up the speed settings.
    if (Test-Path $envPath) {
        $envText = Get-Content -LiteralPath $envPath -Raw
        $defaults = @(
            "OLLAMA_KEEP_ALIVE=30m",
            "OPENBOT_OLLAMA_REASONING=none",
            "OPENBOT_CLOUD_REASONING=none"
        )
        foreach ($line in $defaults) {
            $name = $line.Split("=")[0]
            if ($envText -notmatch ("(?m)^" + [regex]::Escape($name) + "=")) {
                $envText = $envText.TrimEnd() + "`r`n" + $line + "`r`n"
            }
        }
        [IO.File]::WriteAllText($envPath, $envText, (New-Object Text.UTF8Encoding($false)))
    }

    # -- shortcuts ------------------------------------------------------
    $wscript = Join-Path $env:WINDIR "System32\wscript.exe"
    $vbs = Join-Path $InstallDir "start_openbot.vbs"
    $icon = Join-Path $env:WINDIR "System32\shell32.dll,13"

    if (-not $NoStartup) {
        Write-Step "Enabling autostart at logon..."
        $startup = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
        New-Item -ItemType Directory -Force -Path $startup | Out-Null
        New-ShortcutFile -Path (Join-Path $startup "OpenBot.lnk") -Target $wscript -Arguments ('"' + $vbs + '"') -WorkingDirectory $InstallDir -Description "OpenBot - Telegram AI assistant" -Icon $icon
        Write-Ok "Startup shortcut created."
    }

    if (-not $NoShortcuts) {
        Write-Step "Creating Start Menu shortcuts..."
        $programs = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
        $folder = Join-Path $programs "OpenBot"
        New-Item -ItemType Directory -Force -Path $folder | Out-Null
        New-ShortcutFile -Path (Join-Path $folder "OpenBot.lnk") -Target $wscript -Arguments ('"' + $vbs + '"') -WorkingDirectory $InstallDir -Description "OpenBot - Telegram AI assistant" -Icon $icon
        New-ShortcutFile -Path (Join-Path $folder "OpenBot (console).lnk") -Target (Join-Path $env:WINDIR "System32\cmd.exe") -Arguments ('/c "' + (Join-Path $InstallDir "start_bot.bat") + '"') -WorkingDirectory $InstallDir -Description "OpenBot with a visible console" -Icon $icon
        New-ShortcutFile -Path (Join-Path $folder "Uninstall OpenBot.lnk") -Target "powershell.exe" -Arguments ('-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $InstallDir "uninstall.ps1") + '"') -WorkingDirectory $InstallDir -Description "Uninstall OpenBot" -Icon (Join-Path $env:WINDIR "System32\shell32.dll,131")
        Write-Ok "Start Menu folder: OpenBot"
    }

    # -- add/remove programs -------------------------------------------
    Write-Step "Registering the uninstaller..."
    $registry = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\OpenBot"
    New-Item -Path $registry -Force | Out-Null
    Set-ItemProperty -Path $registry -Name DisplayName -Value "OpenBot"
    Set-ItemProperty -Path $registry -Name DisplayVersion -Value $Version
    Set-ItemProperty -Path $registry -Name Publisher -Value "OpenBot"
    Set-ItemProperty -Path $registry -Name InstallLocation -Value $InstallDir
    Set-ItemProperty -Path $registry -Name DisplayIcon -Value $icon
    $uninstallCommand = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $InstallDir "uninstall.ps1") + '"'
    Set-ItemProperty -Path $registry -Name UninstallString -Value $uninstallCommand
    Set-ItemProperty -Path $registry -Name QuietUninstallString -Value ($uninstallCommand + " -Force")
    Set-ItemProperty -Path $registry -Name NoModify -Value 1 -Type DWord
    Set-ItemProperty -Path $registry -Name NoRepair -Value 1 -Type DWord
    Write-Ok "OpenBot appears in Settings > Apps."

    # -- summary --------------------------------------------------------
    $finalProvider = $selectedProvider
    $finalModel = $selectedModel
    $finalMixed = $false
    $finalLocal = ""
    if (Test-Path $envPath) {
        $text = Get-Content -LiteralPath $envPath -Raw
        if ($text -match "(?m)^OPENBOT_PROVIDER=(.+?)\r?$") { $finalProvider = $Matches[1].Trim() }
        if ($text -match "(?m)^OPENBOT_MODEL=(.+?)\r?$") { $finalModel = $Matches[1].Trim() }
        if ($text -match "(?m)^OPENBOT_MIXED_MODE=(1|true|yes|on)\r?$") { $finalMixed = $true }
        if ($text -match "(?m)^OPENBOT_LOCAL_MODEL=(.+?)\r?$") { $finalLocal = $Matches[1].Trim() }
    }

    Write-Host ""
    Write-Host "  OpenBot is installed." -ForegroundColor Green
    Write-Host "  Folder:   $InstallDir"
    if ($frozen) { Write-Host "  Runtime:  bundled (Python is not required)" }
    if ($finalMixed) {
        $finalLocal = if ($finalLocal) { $finalLocal } else { "openbot-qwen3" }
        Write-Host "  Mode:     mixed (cloud for chat, local for files and commands)"
        Write-Host "  Chat:     $finalProvider / $finalModel"
        Write-Host "  Local:    ollama / $finalLocal"
    }
    else {
        Write-Host "  Provider: $finalProvider / $finalModel"
    }
    if (-not $NoStartup) { Write-Host "  Autostart: on (starts at every logon)" }
    Write-Host ""
    Write-Host "  Next: open Telegram, send /start to your bot." -ForegroundColor Cyan
    Write-Host "  Logs: $(Join-Path $InstallDir 'data\openbot.log')"
    Write-Host ""

    # -- start ----------------------------------------------------------
    $startNow = $Start.IsPresent
    if (-not $NoStart -and -not $startNow) {
        if ($Unattended) { $startNow = $false }
        else { $startNow = Read-Confirm "Start OpenBot now?" $true }
    }
    if ($startNow -and -not $NoStart) {
        Start-Process -FilePath $wscript -ArgumentList ('"' + $vbs + '"')
        Write-Ok "OpenBot started. Send /start in Telegram."
    }
}
catch {
    Write-Host ""
    Write-Host "  Installation failed: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host ""
    exit 1
}
