@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    echo Virtual environment not found. Creating .venv and installing dependencies...
    python -m venv .venv
    .venv\Scripts\pip.exe install -r requirements.txt
)

if not exist "bin\yt-dlp.exe" (
    echo Downloading bundled yt-dlp, deno, and ffmpeg binaries...
    .venv\Scripts\python.exe scripts\fetch_binaries.py
)

start "" ".venv\Scripts\pythonw.exe" "%~dp0app.py"
