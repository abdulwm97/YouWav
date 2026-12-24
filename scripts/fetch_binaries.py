"""Download official Windows x64 binaries (yt-dlp, deno, ffmpeg) into bin/."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = PROJECT_ROOT / "bin"

YT_DLP_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
DENO_ZIP_URL = (
    "https://github.com/denoland/deno/releases/latest/download/"
    "deno-x86_64-pc-windows-msvc.zip"
)
FFMPEG_ZIP_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
    "ffmpeg-master-latest-win64-lgpl.zip"
)


def download_file(url: str, dest: Path) -> None:
    print(f"Downloading {url} ...")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "YouWav-BinaryFetcher/1.0"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out)
    size_mb = dest.stat().st_size / (1024 * 1024)
    print(f"  -> saved {dest.name} ({size_mb:.1f} MB)")


def extract_member_from_zip(zip_path: Path, filename: str, dest: Path) -> None:
    with zipfile.ZipFile(zip_path, "r") as zf:
        matches = [
            info
            for info in zf.infolist()
            if not info.is_dir() and Path(info.filename).name.lower() == filename.lower()
        ]
        if not matches:
            raise RuntimeError(f"Could not find {filename} inside {zip_path.name}")
        target_info = matches[0]
        with zf.open(target_info, "r") as src, dest.open("wb") as out:
            shutil.copyfileobj(src, out)
    size_mb = dest.stat().st_size / (1024 * 1024)
    print(f"  -> extracted {dest.name} ({size_mb:.1f} MB)")


def verify_binary(exe_path: Path, args: list[str]) -> str:
    proc = subprocess.run(
        [str(exe_path), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
    )
    first_line = (proc.stdout or proc.stderr or "").strip().splitlines()[0]
    return first_line


def fetch_all(bin_dir: Path = BIN_DIR, force: bool = False) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    yt_dlp_path = bin_dir / "yt-dlp.exe"
    deno_path = bin_dir / "deno.exe"
    ffmpeg_path = bin_dir / "ffmpeg.exe"

    with tempfile.TemporaryDirectory(prefix="youwav_fetch_") as tmp:
        tmp_dir = Path(tmp)

        if force or not yt_dlp_path.exists():
            download_file(YT_DLP_URL, yt_dlp_path)
        else:
            print(f"Skipping yt-dlp.exe (already exists at {yt_dlp_path})")

        if force or not deno_path.exists():
            deno_zip = tmp_dir / "deno.zip"
            download_file(DENO_ZIP_URL, deno_zip)
            extract_member_from_zip(deno_zip, "deno.exe", deno_path)
        else:
            print(f"Skipping deno.exe (already exists at {deno_path})")

        if force or not ffmpeg_path.exists():
            ffmpeg_zip = tmp_dir / "ffmpeg.zip"
            download_file(FFMPEG_ZIP_URL, ffmpeg_zip)
            extract_member_from_zip(ffmpeg_zip, "ffmpeg.exe", ffmpeg_path)
        else:
            print(f"Skipping ffmpeg.exe (already exists at {ffmpeg_path})")

    print("\nVerifying bundled binaries:")
    print("  yt-dlp :", verify_binary(yt_dlp_path, ["--version"]))
    print("  deno   :", verify_binary(deno_path, ["--version"]))
    print("  ffmpeg :", verify_binary(ffmpeg_path, ["-version"]))


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch bundled Windows binaries into bin/")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download binaries even if they already exist.",
    )
    parser.add_argument(
        "--bin-dir",
        type=Path,
        default=BIN_DIR,
        help="Destination folder for binaries (default: ./bin).",
    )
    args = parser.parse_args()
    fetch_all(bin_dir=args.bin_dir, force=args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main())
