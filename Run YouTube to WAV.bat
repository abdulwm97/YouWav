@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    echo Virtual environment not found. Creating .venv and installing dependencies...
    python -m venv .venv || (
        echo Failed to create virtual environment. Ensure Python 3.13+ is installed.
        pause
        exit /b 1
    )
    ".venv\Scripts\pip.exe" install -r requirements.txt || (
        echo Failed to install Python dependencies.
        pause
        exit /b 1
    )
)

if not exist "bin\yt-dlp.exe" (
    echo Downloading and verifying bundled yt-dlp, deno, and ffmpeg binaries...
    ".venv\Scripts\python.exe" scripts\fetch_binaries.py || (
        echo Failed to download or verify bundled binaries.
        pause
        exit /b 1
    )
)

start "" /d "%~dp0" ".venv\Scripts\pythonw.exe" "%~dp0app.py"
