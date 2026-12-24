"""Build script for YouWav PyInstaller --onedir bundle, portable ZIP, and Inno Setup installer."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.fetch_binaries import fetch_all, verify_locked_binaries
from version import APP_NAME, APP_VERSION

BIN_FILES = ("yt-dlp.exe", "deno.exe", "ffmpeg.exe")
DOC_FILES = ("LICENSE", "THIRD_PARTY_NOTICES.md")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$")


def validate_version(version: str) -> str:
    cleaned = version.strip()
    if not SEMVER_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid version '{version}'. Expected SemVer format such as '1.0.0' or '1.2.3-rc.1'."
        )
    return cleaned


def find_iscc() -> Path | None:
    """Locate Inno Setup Compiler (ISCC.exe), preferring trusted install paths before PATH."""
    candidates = [
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
        Path.home() / "AppData" / "Local" / "Programs" / "Inno Setup 6" / "ISCC.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    on_path = shutil.which("ISCC") or shutil.which("iscc")
    if on_path:
        return Path(on_path)
    return None


def ensure_binaries(force_fetch: bool = False) -> Path:
    bin_dir = PROJECT_ROOT / "bin"
    if force_fetch:
        fetch_all(bin_dir=bin_dir, force=True)
        return bin_dir
    try:
        verify_locked_binaries(bin_dir=bin_dir)
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"Syncing bundled binaries ({exc})...")
        fetch_all(bin_dir=bin_dir, force=False)
    return bin_dir


def build_onedir() -> Path:
    spec_file = PROJECT_ROOT / "YouWav.spec"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        str(spec_file),
    ]
    print("Running PyInstaller --onedir build...")
    subprocess.run(cmd, cwd=str(PROJECT_ROOT), check=True)

    bundle_dir = PROJECT_ROOT / "dist" / APP_NAME
    if not (bundle_dir / f"{APP_NAME}.exe").is_file():
        raise RuntimeError(f"Expected executable not found in {bundle_dir}")

    # Place verified bin/ and legal docs directly beside YouWav.exe so paths are predictable
    # and bin/yt-dlp.exe stays in a clean, user-writable location after installation.
    src_bin = ensure_binaries()
    dst_bin = bundle_dir / "bin"
    dst_bin.mkdir(parents=True, exist_ok=True)
    for filename in BIN_FILES:
        shutil.copy2(src_bin / filename, dst_bin / filename)

    for doc in DOC_FILES:
        src_doc = PROJECT_ROOT / doc
        if src_doc.is_file():
            shutil.copy2(src_doc, bundle_dir / doc)

    print(f"Built --onedir bundle at: {bundle_dir}")
    return bundle_dir


def build_portable_zip(bundle_dir: Path, version: str) -> Path:
    safe_version = validate_version(version)
    zip_path = PROJECT_ROOT / "dist" / f"{APP_NAME}-{safe_version}-win64-portable.zip"
    if zip_path.exists():
        zip_path.unlink()

    print(f"Creating portable archive: {zip_path.name} ...")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(bundle_dir.rglob("*")):
            if file_path.is_file():
                arcname = Path(APP_NAME) / file_path.relative_to(bundle_dir)
                zf.write(file_path, arcname)

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"  -> {zip_path} ({size_mb:.1f} MB)")
    return zip_path


def build_installer(version: str, *, sign_tool: str | None = None) -> Path:
    safe_version = validate_version(version)
    iscc = find_iscc()
    if iscc is None:
        raise RuntimeError(
            "Inno Setup Compiler (ISCC.exe) was not found. "
            "Install Inno Setup 6 or add ISCC.exe to PATH."
        )

    iss_file = PROJECT_ROOT / "installer" / f"{APP_NAME}.iss"
    cmd = [
        str(iscc),
        f"/DMyAppVersion={safe_version}",
    ]
    if sign_tool:
        cmd.extend(["/DEnableSignTool=1", f"/Ssigntool={sign_tool}"])
    cmd.append(str(iss_file))

    print(f"Compiling Inno Setup installer with {iscc} ...")
    subprocess.run(cmd, cwd=str(PROJECT_ROOT), check=True)

    installer_exe = PROJECT_ROOT / "dist" / "installer" / f"{APP_NAME}-Setup-{safe_version}.exe"
    if not installer_exe.is_file():
        raise RuntimeError(f"Expected installer not found at {installer_exe}")
    size_mb = installer_exe.stat().st_size / (1024 * 1024)
    print(f"  -> {installer_exe} ({size_mb:.1f} MB)")
    return installer_exe


def write_checksums(artifacts: list[Path]) -> Path:
    sums_path = PROJECT_ROOT / "dist" / "SHA256SUMS.txt"
    lines: list[str] = []
    for path in artifacts:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.name}")
    sums_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote checksums to: {sums_path}")
    return sums_path


def run_dry_run(version: str, *, want_zip: bool, want_installer: bool) -> int:
    safe_version = validate_version(version)
    print(f"[DRY RUN] YouWav build verification (version={safe_version})")

    required_files = [
        PROJECT_ROOT / "YouWav.spec",
        PROJECT_ROOT / "installer" / f"{APP_NAME}.iss",
        *(PROJECT_ROOT / doc for doc in DOC_FILES),
    ]
    for path in required_files:
        if not path.is_file():
            raise FileNotFoundError(f"Required build input missing: {path}")
        print(f"  [OK] {path.relative_to(PROJECT_ROOT)}")

    if importlib.util.find_spec("PyInstaller") is None:
        raise RuntimeError("PyInstaller is not installed in the active Python environment.")
    print("  [OK] PyInstaller module available")

    verified_bins = verify_locked_binaries(bin_dir=PROJECT_ROOT / "bin")
    for name, path in verified_bins.items():
        print(f"  [OK] bin/{path.name} ({name}) SHA-256 verified")

    iscc = find_iscc()
    print(f"  [{'OK' if iscc else 'INFO'}] Inno Setup ISCC.exe: {iscc or 'not installed locally'}")
    if want_installer and iscc is None:
        print("  [WARN] --installer requested, but ISCC.exe is not available on this host.")

    print("\nPlanned build steps:")
    print(f"  1. {sys.executable} -m PyInstaller --noconfirm --clean {PROJECT_ROOT / 'YouWav.spec'}")
    print(f"  2. Copy verified bin/{{{', '.join(BIN_FILES)}}} + legal docs into dist/{APP_NAME}/")
    if want_zip:
        print(f"  3. Create dist/{APP_NAME}-{safe_version}-win64-portable.zip")
    if want_installer:
        print(f"  4. Compile dist/installer/{APP_NAME}-Setup-{safe_version}.exe via Inno Setup")
    print("Dry run completed successfully (no build outputs modified).")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Build YouWav desktop release artifacts.")
    parser.add_argument(
        "--version",
        default=APP_VERSION,
        help=f"SemVer release version (default: {APP_VERSION}).",
    )
    parser.add_argument(
        "--force-fetch",
        action="store_true",
        help="Re-download and re-verify bundled binaries before building.",
    )
    parser.add_argument(
        "--zip",
        action="store_true",
        help="Also create a portable win64 ZIP archive.",
    )
    parser.add_argument(
        "--installer",
        action="store_true",
        help="Compile the Windows .exe installer using Inno Setup.",
    )
    parser.add_argument(
        "--sign-tool",
        default=None,
        help="Optional Inno Setup SignTool command string (disabled by default).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate inputs, version format, and pinned binary hashes without building.",
    )
    args = parser.parse_args()

    safe_version = validate_version(args.version)

    if args.dry_run:
        return run_dry_run(safe_version, want_zip=args.zip, want_installer=args.installer)

    ensure_binaries(force_fetch=args.force_fetch)
    bundle_dir = build_onedir()

    release_files: list[Path] = []
    if args.zip:
        release_files.append(build_portable_zip(bundle_dir, safe_version))
    if args.installer:
        release_files.append(build_installer(safe_version, sign_tool=args.sign_tool))
    if release_files:
        write_checksums(release_files)

    return 0


if __name__ == "__main__":
    sys.exit(main())
