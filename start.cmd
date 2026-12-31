@echo off
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
    python -X utf8 bot.py --setup-if-needed
) else (
    py -3 -X utf8 bot.py --setup-if-needed
)
if errorlevel 1 pause
