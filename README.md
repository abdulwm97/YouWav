# YouWav — YouTube to WAV Converter

A native Windows desktop app built with Python, CustomTkinter, and self-contained bundled binaries (`yt-dlp.exe`, `deno.exe`, and LGPL `ffmpeg.exe`).

## Features
- **Audio Settings**: Choose sample rate (`44.1 kHz`, `48 kHz`, `96 kHz`), bit depth (`16-bit PCM`, `24-bit PCM`, `32-bit Float`), and channels (`Stereo` / `Mono`).
- **Batch & Playlist Support**: Paste a single YouTube video, a playlist link, or multiple URLs (one per line) and convert the entire queue.
- **Precise Start/End Trimming**: Set default trim timestamps (`SS`, `MM:SS`, or `HH:MM:SS`) or edit start/end times per track directly in the queue.
- **Self-Contained `bin/` Binaries**: Runs bundled `bin/yt-dlp.exe`, `bin/deno.exe`, and `bin/ffmpeg.exe` via explicit file paths—no global PATH setup, Node.js, or FFmpeg installation required.
- **Diagnostics & In-App `yt-dlp` Self-Update**: Installs per-user into `%LocalAppData%\Programs\YouWav` so you can click **Diagnostics / About → Check / Update yt-dlp** anytime without admin prompts.

## Development Setup

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements-build.txt
.\.venv\Scripts\python.exe scripts\fetch_binaries.py
```

Run the app from source (or double-click **`Run YouTube to WAV.bat`**):

```powershell
.\.venv\Scripts\python.exe app.py
```

Run tests:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Building the Windows Release Locally

1. Build the PyInstaller `--onedir` bundle (and optional portable ZIP):
   ```powershell
   .\.venv\Scripts\python.exe scripts\build.py --zip
   ```
2. Compile the Windows `.exe` installer (requires [Inno Setup 6](https://jrsoftware.org/isinfo.php)):
   ```powershell
   .\.venv\Scripts\python.exe scripts\build.py --zip --installer
   ```
   Output files:
   - `dist\YouWav\` — `--onedir` desktop bundle with `bin\{yt-dlp.exe,deno.exe,ffmpeg.exe}`
   - `dist\YouWav-<version>-win64-portable.zip` — Portable archive
   - `dist\installer\YouWav-Setup-<version>.exe` — Per-user Windows installer (`%LocalAppData%\Programs\YouWav`)

## Publishing a GitHub Release

Push a version tag matching `v*` (for example `v1.0.0`):

```powershell
git tag v1.0.0
git push origin v1.0.0
```

GitHub Actions (`.github/workflows/release.yml`) automatically fetches the latest Windows binaries, runs the test suite, builds the `--onedir` bundle + portable ZIP + Inno Setup `.exe` installer, generates `SHA256SUMS.txt`, and attaches them to the GitHub Release.

## Licenses
YouWav is licensed under the [MIT License](LICENSE). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for license details regarding bundled FFmpeg (LGPL v2.1+), yt-dlp (Unlicense), Deno (MIT), CustomTkinter (MIT), and Pillow (MIT-CMU).
