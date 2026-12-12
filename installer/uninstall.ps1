#requires -Version 5.1
<#
.SYNOPSIS
    Removes OpenBot from the current user's account.

.DESCRIPTION
    Stops the bot, removes the Startup and Start Menu shortcuts and the
    Add/Remove Programs entry. By default it keeps conversations and files in
    data\ and workspace\ so an accidental uninstall does not destroy them.
#>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "Programs\OpenBot"),
    [switch]$KeepData,
    [switch]$Force
)

$ErrorActionPreference = "Stop"

function Read-Confirm {
    param([string]$Prompt, [bool]$Default = $true)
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

try {
    Write-Host ""
    Write-Host "  OpenBot uninstaller" -ForegroundColor Cyan
    Write-Host ""

    $InstallDir = [IO.Path]::GetFullPath($InstallDir)
    $keep = $KeepData.IsPresent

    if (-not $Force) {
        if (-not (Read-Confirm "Remove OpenBot from $InstallDir?" $false)) {
            Write-Host "  Nothing changed."
            exit 0
        }
        $keep = Read-Confirm "Keep conversations and workspace files (data\ and workspace\)?" $true
    }

    Write-Step "Stopping OpenBot..."
    $full = $InstallDir.TrimEnd("\")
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
    Start-Sleep -Milliseconds 500
    Write-Ok "Bot stopped."

    Write-Step "Removing shortcuts..."
    $startupLink = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\OpenBot.lnk"
    if (Test-Path $startupLink) {
        Remove-Item -LiteralPath $startupLink -Force -ErrorAction SilentlyContinue
    }
    $startMenuFolder = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\OpenBot"
    if (Test-Path $startMenuFolder) {
        Remove-Item -LiteralPath $startMenuFolder -Recurse -Force -ErrorAction SilentlyContinue
    }
    Write-Ok "Shortcuts removed."

    Write-Step "Removing the Add/Remove Programs entry..."
    $registry = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\OpenBot"
    if (Test-Path $registry) {
        Remove-Item -Path $registry -Recurse -Force -ErrorAction SilentlyContinue
    }
    Write-Ok "Registry entry removed."

    Write-Step "Removing application files..."
    if (-not (Test-Path $InstallDir)) {
        Write-Ok "The install folder is already gone."
    }
    elseif ($keep) {
        $keepNames = @("data", "workspace")
        Get-ChildItem -LiteralPath $InstallDir -Force -ErrorAction SilentlyContinue |
            Where-Object { $keepNames -notcontains $_.Name } |
            ForEach-Object {
                try {
                    Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction Stop
                }
                catch {
                    Write-Warn "Could not remove $($_.FullName): $($_.Exception.Message)"
                }
            }
        Write-Ok "Application removed."
        Write-Host ""
        Write-Host "  Your data was kept in:" -ForegroundColor Yellow
        Write-Host "    $(Join-Path $InstallDir 'data')"
        Write-Host "    $(Join-Path $InstallDir 'workspace')"
    }
    else {
        Set-Location $env:TEMP
        try {
            Remove-Item -LiteralPath $InstallDir -Recurse -Force -ErrorAction Stop
            Write-Ok "Install folder removed."
        }
        catch {
            Write-Warn "Could not remove everything: $($_.Exception.Message)"
            Write-Warn "Close any open files and delete $InstallDir manually."
        }
    }

    Write-Host ""
    Write-Host "  OpenBot has been uninstalled." -ForegroundColor Green
    Write-Host ""
}
catch {
    Write-Host ""
    Write-Host "  Uninstall failed: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host ""
    exit 1
}
