"""Download and SHA-256-verify pinned Windows x64 binaries (yt-dlp, deno, ffmpeg) into bin/."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import ssl
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = PROJECT_ROOT / "bin"
LOCK_FILE = Path(__file__).resolve().parent / "binaries.lock.json"
CHUNK_SIZE = 1024 * 1024  # 1 MiB


def load_binary_lock(lock_path: Path = LOCK_FILE) -> dict[str, dict]:
    if not lock_path.is_file():
        raise FileNotFoundError(f"Binary lockfile not found: {lock_path}")
    return json.loads(lock_path.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def verify_sha256(path: Path, expected_sha256: str) -> None:
    actual = sha256_file(path)
    if actual != expected_sha256.lower():
        raise RuntimeError(
            f"SHA-256 mismatch for {path.name}: expected {expected_sha256.lower()}, got {actual}"
        )


def download_and_verify(
    url: str,
    dest: Path,
    expected_sha256: str,
    *,
    max_bytes: int,
) -> None:
    if not url.startswith("https://"):
        raise ValueError(f"Refusing non-HTTPS download URL: {url}")

    print(f"Downloading {url} ...")
    ctx = ssl.create_default_context()
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "YouWav-BinaryFetcher/1.0"},
    )
    tmp_dest = dest.with_name(f"{dest.name}.download.tmp")
    digest = hashlib.sha256()
    total_read = 0

    try:
        with urllib.request.urlopen(req, timeout=180, context=ctx) as resp:
            final_url = resp.geturl()
            if not final_url.startswith("https://"):
                raise RuntimeError(f"Refusing non-HTTPS redirect target: {final_url}")

            with tmp_dest.open("wb") as out:
                while True:
                    chunk = resp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > max_bytes:
                        raise RuntimeError(
                            f"Download for {dest.name} exceeded max size ({max_bytes} bytes)."
                        )
                    digest.update(chunk)
                    out.write(chunk)

        actual = digest.hexdigest().lower()
        if actual != expected_sha256.lower():
            raise RuntimeError(
                f"SHA-256 mismatch for {dest.name}: expected {expected_sha256.lower()}, got {actual}"
            )
        os.replace(tmp_dest, dest)
    except Exception:
        tmp_dest.unlink(missing_ok=True)
        raise

    size_mb = dest.stat().st_size / (1024 * 1024)
    print(f"  -> verified {dest.name} ({size_mb:.1f} MB, sha256 ok)")


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    return stat.S_ISLNK(mode)


def extract_member_from_zip(
    zip_path: Path,
    member_suffix: str,
    dest: Path,
    *,
    expected_sha256: str,
    max_bytes: int,
) -> None:
    normalized_suffix = member_suffix.replace("\\", "/").lstrip("/").lower()
    tmp_dest = dest.with_name(f"{dest.name}.extract.tmp")

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            matches: list[zipfile.ZipInfo] = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if _is_zip_symlink(info):
                    continue
                norm = info.filename.replace("\\", "/").lstrip("/").lower()
                if norm == normalized_suffix or norm.endswith("/" + normalized_suffix):
                    matches.append(info)

            if not matches:
                raise RuntimeError(
                    f"Could not find regular file matching '{member_suffix}' inside {zip_path.name}"
                )
            if len(matches) > 1:
                raise RuntimeError(
                    f"Ambiguous matches for '{member_suffix}' inside {zip_path.name}: "
                    f"{[m.filename for m in matches]}"
                )

            target_info = matches[0]
            if target_info.file_size > max_bytes:
                raise RuntimeError(
                    f"Archive member '{target_info.filename}' exceeds max allowed size ({max_bytes} bytes)."
                )

            digest = hashlib.sha256()
            total_read = 0
            with zf.open(target_info, "r") as src, tmp_dest.open("wb") as out:
                while True:
                    chunk = src.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > max_bytes:
                        raise RuntimeError(
                            f"Extracted bytes for '{target_info.filename}' exceeded limit ({max_bytes} bytes)."
                        )
                    digest.update(chunk)
                    out.write(chunk)

        actual = digest.hexdigest().lower()
        if actual != expected_sha256.lower():
            raise RuntimeError(
                f"SHA-256 mismatch for extracted {dest.name}: "
                f"expected {expected_sha256.lower()}, got {actual}"
            )
        os.replace(tmp_dest, dest)
    except Exception:
        tmp_dest.unlink(missing_ok=True)
        raise

    size_mb = dest.stat().st_size / (1024 * 1024)
    print(f"  -> extracted & verified {dest.name} ({size_mb:.1f} MB, sha256 ok)")


def verify_binary(exe_path: Path, args: list[str]) -> str:
    proc = subprocess.run(
        [str(exe_path), *args],
        cwd=str(exe_path.parent),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
    )
    first_line = (proc.stdout or proc.stderr or "").strip().splitlines()[0]
    return first_line


def verify_locked_binaries(bin_dir: Path = BIN_DIR, lock_path: Path = LOCK_FILE) -> dict[str, Path]:
    """Verify all pinned binaries exist in bin_dir and match binaries.lock.json SHA-256 digests."""
    lock = load_binary_lock(lock_path)
    verified: dict[str, Path] = {}
    for tool_name, entry in lock.items():
        target = bin_dir / entry["filename"]
        if not target.is_file():
            raise FileNotFoundError(f"Missing bundled binary: {target}")
        verify_sha256(target, entry["sha256"])
        verified[tool_name] = target
    return verified


def fetch_all(
    bin_dir: Path = BIN_DIR,
    force: bool = False,
    lock_path: Path = LOCK_FILE,
) -> None:
    lock = load_binary_lock(lock_path)
    bin_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="youwav_fetch_") as tmp:
        tmp_dir = Path(tmp)

        for tool_name, entry in lock.items():
            dest = bin_dir / entry["filename"]
            expected_sha = entry["sha256"]
            max_bytes = int(entry["max_bytes"])

            if not force and dest.is_file():
                try:
                    verify_sha256(dest, expected_sha)
                    print(f"Skipping {dest.name} (already present and SHA-256 verified)")
                    continue
                except RuntimeError as exc:
                    print(f"Re-fetching {dest.name}: {exc}")

            if entry.get("archive"):
                archive_path = tmp_dir / f"{tool_name}.zip"
                download_and_verify(
                    entry["url"],
                    archive_path,
                    entry["archive_sha256"],
                    max_bytes=max_bytes + 64 * 1024 * 1024,
                )
                extract_member_from_zip(
                    archive_path,
                    entry["archive_member_suffix"],
                    dest,
                    expected_sha256=expected_sha,
                    max_bytes=max_bytes,
                )
            else:
                download_and_verify(
                    entry["url"],
                    dest,
                    expected_sha,
                    max_bytes=max_bytes,
                )

    print("\nVerifying bundled binaries (after SHA-256 validation):")
    print("  yt-dlp :", verify_binary(bin_dir / "yt-dlp.exe", ["--ignore-config", "--version"]))
    print("  deno   :", verify_binary(bin_dir / "deno.exe", ["--version"]))
    print("  ffmpeg :", verify_binary(bin_dir / "ffmpeg.exe", ["-version"]))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch and SHA-256-verify pinned Windows binaries into bin/"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download binaries even if verified copies already exist.",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify existing binaries against binaries.lock.json without downloading.",
    )
    parser.add_argument(
        "--bin-dir",
        type=Path,
        default=BIN_DIR,
        help="Destination folder for binaries (default: ./bin).",
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=LOCK_FILE,
        help="Path to binaries.lock.json.",
    )
    args = parser.parse_args()
    if args.verify_only:
        verify_locked_binaries(bin_dir=args.bin_dir, lock_path=args.lock_file)
        print("All bundled binaries match binaries.lock.json.")
        return 0
    fetch_all(bin_dir=args.bin_dir, force=args.force, lock_path=args.lock_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
