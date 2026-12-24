# YouWav — YouTube to WAV Converter

A native Windows desktop app built with Python, CustomTkinter, and self-contained, SHA-256-verified bundled binaries (`yt-dlp.exe`, `deno.exe`, and LGPL `ffmpeg.exe`).

## Features
- **Audio Settings**: Choose sample rate (`44.1 kHz`, `48 kHz`, `96 kHz`), bit depth (`16-bit PCM`, `24-bit PCM`, `32-bit Float`), and channels (`Stereo` / `Mono`).
- **Batch & Playlist Support**: Paste a single YouTube video, a playlist link, or multiple URLs (one per line) and convert the entire queue.
- **Precise Start/End Trimming**: Set default trim timestamps (`SS`, `MM:SS`, or `HH:MM:SS`) or edit start/end times per track directly in the queue.
- **Self-Contained `bin/` Binaries**: Runs pinned `bin/yt-dlp.exe`, `bin/deno.exe`, and `bin/ffmpeg.exe` via explicit file paths—no global PATH setup, Node.js, or FFmpeg installation required.
- **Diagnostics & In-App `yt-dlp` Self-Update**: Installs per-user into `%LocalAppData%\Programs\YouWav` so you can click **Diagnostics / About → Check / Update yt-dlp** (`--ignore-config --update-to yt-dlp/yt-dlp@stable`) anytime without admin prompts.

## Configurable Safety Limits
Default limits protect against accidental massive playlists, infinite live streams, and non-YouTube SSRF URLs, while remaining configurable for power users:
- **Host allowlist**: Defaults to `youtube.com` / `youtu.be`. Uncheck **YouTube links only** in the UI—or set `YOUWAV_ALLOWED_HOSTS=*` (or a comma-separated domain list)—to allow other `yt-dlp`-supported public sites (private/loopback IPs remain blocked).
- **Playlist cap**: Defaults to `200` items (`--playlist-end`). Override with `YOUWAV_MAX_PLAYLIST_ITEMS=500` or disable with `YOUWAV_MAX_PLAYLIST_ITEMS=unlimited`.
- **Max download size**: Defaults to `500M` (`--max-filesize`). Override with `YOUWAV_MAX_FILESIZE=2G` or disable with `YOUWAV_MAX_FILESIZE=unlimited`.
- **Live streams**: Blocked by default (`!is_live & !is_upcoming`). Opt in with `YOUWAV_ALLOW_LIVE=1`.

## Development Setup

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install --require-hashes --only-binary=:all: -r requirements-build.lock
.\.venv\Scripts\python.exe scripts\fetch_binaries.py
```

Run the app from source (or double-click **`Run YouTube to WAV.bat`**):

```powershell
.\.venv\Scripts\python.exe app.py
```

Run tests:

```powershell
.\.venv\Scripts\pytest.exe -v
```

## Building the Windows Release Locally

1. Run a build pre-flight dry run (validates inputs, SemVer, and pinned binary SHA-256 digests):
   ```powershell
   .\.venv\Scripts\python.exe scripts\build.py --dry-run --zip --installer
   ```
2. Build the PyInstaller `--onedir` bundle (and optional portable ZIP):
   ```powershell
   .\.venv\Scripts\python.exe scripts\build.py --zip
   ```
3. Compile the Windows `.exe` installer (requires [Inno Setup 6](https://jrsoftware.org/isinfo.php)):
   ```powershell
   .\.venv\Scripts\python.exe scripts\build.py --zip --installer
   ```
   Output files:
   - `dist\YouWav\` — `--onedir` desktop bundle with `bin\{yt-dlp.exe,deno.exe,ffmpeg.exe}`
   - `dist\YouWav-<version>-win64-portable.zip` — Portable archive
   - `dist\installer\YouWav-Setup-<version>.exe` — Per-user Windows installer (`%LocalAppData%\Programs\YouWav`)

### Optional Code Signing & SmartScreen Verification
Unsigned open-source installers trigger Windows SmartScreen warnings (*More info → Run anyway*). Every GitHub Release includes `SHA256SUMS.txt` so users can verify downloads:
```powershell
Get-FileHash YouWav-Setup-1.0.0.exe -Algorithm SHA256
```
When an Authenticode signing certificate is available, pass `--sign-tool` to `scripts/build.py` (which enables the `#ifdef EnableSignTool` hook in `installer/YouWav.iss`).

## Publishing a GitHub Release

Push a version tag matching `v*` (for example `v1.0.0`):

```powershell
git tag v1.0.0
git push origin v1.0.0
```

GitHub Actions (`.github/workflows/release.yml`) uses SHA-pinned actions and hash-verified dependencies to verify pinned binaries, run `pytest`, build the `--onedir` bundle + portable ZIP + Inno Setup `.exe` installer, generate `SHA256SUMS.txt`, and publish them via a separate least-privilege `publish-release` job.

## Licenses
YouWav is licensed under the [MIT License](LICENSE). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for license details regarding bundled FFmpeg (LGPL v2.1+), yt-dlp (Unlicense), Deno (MIT), CustomTkinter (MIT), and Pillow (MIT-CMU).
