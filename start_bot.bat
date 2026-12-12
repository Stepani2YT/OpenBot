@echo off
rem Start OpenBot with a visible console (for debugging).
rem The installer ships a self-contained OpenBot.exe; a source checkout can
rem still use the private .venv or system Python.
cd /d "%~dp0"
if exist "%~dp0OpenBot.exe" (
    "%~dp0OpenBot.exe"
    goto :done
)
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" "%~dp0bot.py"
    goto :done
)
python "%~dp0bot.py"
:done
if errorlevel 1 pause
