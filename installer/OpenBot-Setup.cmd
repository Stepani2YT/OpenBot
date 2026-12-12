@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title OpenBot Setup
set "PKG=%~dp0"
set "APP=%TEMP%\OpenBot-Setup-%RANDOM%%RANDOM%"

echo.
echo   OpenBot Setup
echo   ------------
echo.

if not exist "%PKG%app.zip" (
    echo   [x] app.zip is missing from the setup package.
    goto fail
)

echo   Unpacking application files...
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; Expand-Archive -LiteralPath '%PKG%app.zip' -DestinationPath '%APP%' -Force"
if errorlevel 1 (
    echo   [x] Could not unpack app.zip.
    goto fail
)

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%APP%\installer\install.ps1" -SourceDir "%APP%"
set "RC=%ERRORLEVEL%"

if exist "%APP%" rmdir /s /q "%APP%" >nul 2>nul

if not "%RC%"=="0" (
    echo.
    echo   Setup failed with code %RC%.
    goto fail
)

echo.
echo   Setup finished. Send /start to your bot in Telegram.
echo.
pause
exit /b 0

:fail
echo.
pause
exit /b 1
