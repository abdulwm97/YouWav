"""Secure in-app GitHub Releases updater for YouWav (Windows Inno Setup)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

from converter import get_app_base_dir
from version import APP_GITHUB_REPO, APP_NAME, APP_VERSION


ALLOWED_UPDATE_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)

MAX_API_JSON_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_CHECKSUMS_BYTES = 256 * 1024  # 256 KiB
MAX_INSTALLER_BYTES = 350 * 1024 * 1024  # 350 MiB
HTTP_TIMEOUT_S = 20
DOWNLOAD_CHUNK_BYTES = 256 * 1024
UPDATE_TEMP_PREFIX = "youwav_update_"
UPDATE_CACHE_TTL_SECONDS = 600.0  # 10 minutes
YT_DLP_GITHUB_REPO = "yt-dlp/yt-dlp"


@dataclass
class _CachedReleaseEntry:
    checked_at: float
    etag: Optional[str]
    latest: "ReleaseInfo"


@dataclass
class _CachedTagEntry:
    checked_at: float
    etag: Optional[str]
    latest_tag: str


_UPDATE_CACHE_LOCK = threading.Lock()
_UPDATE_CACHE: dict[str, _CachedReleaseEntry] = {}
_YTDLP_CACHE: dict[str, _CachedTagEntry] = {}


def clear_update_check_cache() -> None:
    """Clear in-memory update check caches (used in tests or explicit reset)."""
    with _UPDATE_CACHE_LOCK:
        _UPDATE_CACHE.clear()
        _YTDLP_CACHE.clear()

_SEMVER_RE = re.compile(
    r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?$"
)
_YTDLP_VERSION_RE = re.compile(r"^v?(\d{4})\.(\d{1,2})\.(\d{1,2})(?:\.(\d+))?$")
_INSTALLER_NAME_RE = re.compile(
    r"^YouWav-Setup-(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?\.exe$"
)
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")


class UpdateError(RuntimeError):
    """Raised when checking, downloading, verifying, or launching an update fails."""


class UpdateCancelled(UpdateError):
    """Raised when an update download is cancelled by the user."""


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    tag_name: str
    html_url: str
    installer_name: str
    installer_url: str
    installer_size: int
    checksums_url: Optional[str]
    release_notes: str


@dataclass(frozen=True)
class UpdateCheckResult:
    update_available: bool
    current_version: str
    latest: Optional[ReleaseInfo]
    error: Optional[str] = None


@dataclass(frozen=True)
class YtDlpUpdateCheckResult:
    update_available: bool
    current_version: str
    latest_version: Optional[str]
    error: Optional[str] = None


def get_latest_release_api_url(repo: str = APP_GITHUB_REPO) -> str:
    return f"https://api.github.com/repos/{repo}/releases/latest"


def get_releases_page_url(repo: str = APP_GITHUB_REPO) -> str:
    return f"https://github.com/{repo}/releases/latest"


def parse_semver(raw: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    """Parse SemVer into a sortable tuple where stable > prerelease for same major.minor.patch."""
    match = _SEMVER_RE.fullmatch((raw or "").strip())
    if not match:
        raise ValueError(f"Invalid semantic version: {raw!r}")
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3))
    prerelease = match.group(4)
    if prerelease is None:
        return (major, minor, patch, 1, ())
    identifiers: list[tuple[int, int | str]] = []
    for part in prerelease.split("."):
        if part.isdigit():
            identifiers.append((0, int(part)))
        else:
            identifiers.append((1, part.lower()))
    return (major, minor, patch, 0, tuple(identifiers))


def is_newer_version(candidate: str, current: str = APP_VERSION) -> bool:
    """Return True strictly when candidate SemVer is greater than current."""
    return parse_semver(candidate) > parse_semver(current)


def parse_yt_dlp_version(raw: str) -> tuple[int, int, int, int]:
    """Parse yt-dlp calendar version (YYYY.MM.DD or YYYY.MM.DD.rev) into a sortable tuple."""
    match = _YTDLP_VERSION_RE.fullmatch((raw or "").strip())
    if not match:
        raise ValueError(f"Invalid yt-dlp version: {raw!r}")
    year = int(match.group(1))
    month = int(match.group(2))
    day = int(match.group(3))
    rev = int(match.group(4)) if match.group(4) is not None else 0
    return (year, month, day, rev)


def is_newer_yt_dlp_version(candidate: str, current: str) -> bool:
    """Return True strictly when candidate yt-dlp release tag is newer than current."""
    return parse_yt_dlp_version(candidate) > parse_yt_dlp_version(current)


def validate_update_url(url: str) -> str:
    """Enforce strict HTTPS and pinned GitHub release hosts for all update network calls."""
    cleaned = (url or "").strip()
    if not cleaned or any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        raise UpdateError("Invalid update URL.")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise UpdateError(f"Refused non-HTTPS update URL scheme: {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise UpdateError("Refused update URL containing embedded credentials.")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_UPDATE_HOSTS:
        raise UpdateError(f"Refused untrusted update host: {host!r}")
    return cleaned


class _PinnedHttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every HTTP redirect target against HTTPS + pinned GitHub hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_update_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_https_opener() -> urllib.request.OpenerDirector:
    ctx = ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        _PinnedHttpsRedirectHandler(),
    )


def _read_bounded_https_with_headers(
    url: str,
    *,
    max_bytes: int,
    accept: str = "application/octet-stream",
    extra_headers: Optional[dict[str, str]] = None,
    timeout: int = HTTP_TIMEOUT_S,
) -> tuple[bytes, dict[str, str]]:
    safe_url = validate_update_url(url)
    headers = {
        "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        "Accept": accept,
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(safe_url, headers=headers)
    opener = _build_https_opener()
    with opener.open(req, timeout=timeout) as resp:
        validate_update_url(resp.geturl())
        resp_headers = {
            str(k).lower(): str(v) for k, v in getattr(resp, "headers", {}).items()
        }
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise UpdateError(f"Response exceeded safety size limit ({max_bytes} bytes).")
            chunks.append(chunk)
        return b"".join(chunks), resp_headers


def _read_bounded_https(
    url: str,
    *,
    max_bytes: int,
    accept: str = "application/octet-stream",
    timeout: int = HTTP_TIMEOUT_S,
) -> bytes:
    body, _ = _read_bounded_https_with_headers(
        url, max_bytes=max_bytes, accept=accept, timeout=timeout
    )
    return body


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse SHA256SUMS.txt into a mapping of lowercase basename -> lowercase 64-hex SHA-256."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _SHA256_LINE_RE.match(stripped)
        if not match:
            continue
        digest = match.group(1).lower()
        raw_name = match.group(2).strip().replace("\\", "/")
        basename = Path(raw_name).name.lower()
        if basename:
            result[basename] = digest
    return result


def parse_release_payload(payload: dict) -> ReleaseInfo:
    """Validate and extract ReleaseInfo from GitHub /releases/latest JSON."""
    if not isinstance(payload, dict):
        raise UpdateError("Unexpected GitHub Releases API response.")
    if payload.get("draft") or payload.get("prerelease"):
        raise UpdateError("Latest GitHub release is marked draft or prerelease.")

    tag_name = str(payload.get("tag_name") or "").strip()
    if not tag_name:
        raise UpdateError("Release metadata is missing tag_name.")
    # Validate SemVer strictly
    parse_semver(tag_name)
    normalized_ver = tag_name.lstrip("v")

    html_url = validate_update_url(
        str(payload.get("html_url") or get_releases_page_url())
    )
    release_notes = str(payload.get("body") or "").strip()

    assets = payload.get("assets")
    if not isinstance(assets, list):
        assets = []

    expected_installer = f"{APP_NAME}-Setup-{normalized_ver}.exe"
    installer_asset: Optional[dict] = None
    checksums_url: Optional[str] = None

    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        dl_url = str(asset.get("browser_download_url") or "").strip()
        if not name or not dl_url:
            continue
        if name == expected_installer and _INSTALLER_NAME_RE.fullmatch(name):
            installer_asset = asset
        elif name.upper() == "SHA256SUMS.TXT":
            checksums_url = validate_update_url(dl_url)

    if installer_asset is None:
        raise UpdateError(
            f"Release {tag_name} does not include {expected_installer} yet."
        )

    installer_url = validate_update_url(
        str(installer_asset.get("browser_download_url") or "")
    )
    installer_size = int(installer_asset.get("size") or 0)
    if installer_size < 0 or installer_size > MAX_INSTALLER_BYTES:
        raise UpdateError("Release installer size is outside safe bounds.")

    return ReleaseInfo(
        version=normalized_ver,
        tag_name=tag_name,
        html_url=html_url,
        installer_name=expected_installer,
        installer_url=installer_url,
        installer_size=installer_size,
        checksums_url=checksums_url,
        release_notes=release_notes,
    )


def check_for_updates(
    *,
    current_version: str = APP_VERSION,
    repo: str = APP_GITHUB_REPO,
    force_refresh: bool = False,
    cache_ttl_seconds: float = UPDATE_CACHE_TTL_SECONDS,
) -> UpdateCheckResult:
    """Query GitHub Releases API with 10-min in-memory cache and ETag (304) rate-limit protection."""
    now = time.monotonic()
    with _UPDATE_CACHE_LOCK:
        cached = _UPDATE_CACHE.get(repo)

    if (
        not force_refresh
        and cached is not None
        and (now - cached.checked_at) < cache_ttl_seconds
    ):
        return UpdateCheckResult(
            update_available=is_newer_version(cached.latest.version, current_version),
            current_version=current_version,
            latest=cached.latest,
        )

    extra_headers: dict[str, str] = {}
    if cached is not None and cached.etag:
        extra_headers["If-None-Match"] = cached.etag

    try:
        raw, resp_headers = _read_bounded_https_with_headers(
            get_latest_release_api_url(repo),
            max_bytes=MAX_API_JSON_BYTES,
            accept="application/vnd.github+json",
            extra_headers=extra_headers,
        )
        payload = json.loads(raw.decode("utf-8"))
        latest = parse_release_payload(payload)
        etag = resp_headers.get("etag") or (cached.etag if cached is not None else None)
        with _UPDATE_CACHE_LOCK:
            _UPDATE_CACHE[repo] = _CachedReleaseEntry(
                checked_at=time.monotonic(),
                etag=etag,
                latest=latest,
            )
        available = is_newer_version(latest.version, current_version)
        return UpdateCheckResult(
            update_available=available,
            current_version=current_version,
            latest=latest,
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 304 and cached is not None:
            new_etag = None
            if getattr(exc, "headers", None):
                new_etag = exc.headers.get("ETag") or exc.headers.get("etag")
            with _UPDATE_CACHE_LOCK:
                _UPDATE_CACHE[repo] = _CachedReleaseEntry(
                    checked_at=time.monotonic(),
                    etag=new_etag or cached.etag,
                    latest=cached.latest,
                )
            return UpdateCheckResult(
                update_available=is_newer_version(cached.latest.version, current_version),
                current_version=current_version,
                latest=cached.latest,
            )
        if exc.code == 404:
            return UpdateCheckResult(
                update_available=False,
                current_version=current_version,
                latest=None,
                error="No published GitHub releases found yet.",
            )
        if exc.code == 403:
            return UpdateCheckResult(
                update_available=False,
                current_version=current_version,
                latest=None,
                error="GitHub API rate limit reached. Please try again in a few minutes.",
            )
        return UpdateCheckResult(
            update_available=False,
            current_version=current_version,
            latest=None,
            error=f"Update check failed (HTTP {exc.code}).",
        )
    except urllib.error.URLError as exc:
        return UpdateCheckResult(
            update_available=False,
            current_version=current_version,
            latest=None,
            error=f"Could not reach GitHub: {exc.reason}",
        )
    except Exception as exc:
        return UpdateCheckResult(
            update_available=False,
            current_version=current_version,
            latest=None,
            error=str(exc),
        )


def check_yt_dlp_update(
    *,
    current_version: str,
    repo: str = YT_DLP_GITHUB_REPO,
    force_refresh: bool = False,
    cache_ttl_seconds: float = UPDATE_CACHE_TTL_SECONDS,
) -> YtDlpUpdateCheckResult:
    """Read-only check against latest yt-dlp GitHub release tag with 10-min cache and ETag (304)."""
    now = time.monotonic()
    with _UPDATE_CACHE_LOCK:
        cached = _YTDLP_CACHE.get(repo)

    def _build_result(latest_tag: str) -> YtDlpUpdateCheckResult:
        try:
            newer = is_newer_yt_dlp_version(latest_tag, current_version)
        except ValueError:
            # If installed yt-dlp version is missing/unparseable, surface update as available.
            newer = True
        return YtDlpUpdateCheckResult(
            update_available=newer,
            current_version=current_version,
            latest_version=latest_tag,
        )

    if (
        not force_refresh
        and cached is not None
        and (now - cached.checked_at) < cache_ttl_seconds
    ):
        return _build_result(cached.latest_tag)

    extra_headers: dict[str, str] = {}
    if cached is not None and cached.etag:
        extra_headers["If-None-Match"] = cached.etag

    try:
        raw, resp_headers = _read_bounded_https_with_headers(
            get_latest_release_api_url(repo),
            max_bytes=MAX_API_JSON_BYTES,
            accept="application/vnd.github+json",
            extra_headers=extra_headers,
        )
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
            raise UpdateError("Unexpected yt-dlp release metadata.")
        latest_tag = str(payload.get("tag_name") or "").strip().lstrip("v")
        parse_yt_dlp_version(latest_tag)
        etag = resp_headers.get("etag") or (cached.etag if cached is not None else None)
        with _UPDATE_CACHE_LOCK:
            _YTDLP_CACHE[repo] = _CachedTagEntry(
                checked_at=time.monotonic(),
                etag=etag,
                latest_tag=latest_tag,
            )
        return _build_result(latest_tag)
    except urllib.error.HTTPError as exc:
        if exc.code == 304 and cached is not None:
            new_etag = None
            if getattr(exc, "headers", None):
                new_etag = exc.headers.get("ETag") or exc.headers.get("etag")
            with _UPDATE_CACHE_LOCK:
                _YTDLP_CACHE[repo] = _CachedTagEntry(
                    checked_at=time.monotonic(),
                    etag=new_etag or cached.etag,
                    latest_tag=cached.latest_tag,
                )
            return _build_result(cached.latest_tag)
        return YtDlpUpdateCheckResult(
            update_available=False,
            current_version=current_version,
            latest_version=None,
            error=f"yt-dlp update check failed (HTTP {exc.code}).",
        )
    except urllib.error.URLError as exc:
        return YtDlpUpdateCheckResult(
            update_available=False,
            current_version=current_version,
            latest_version=None,
            error=f"Could not reach GitHub: {exc.reason}",
        )
    except Exception as exc:
        return YtDlpUpdateCheckResult(
            update_available=False,
            current_version=current_version,
            latest_version=None,
            error=str(exc),
        )


def download_verified_installer(
    release: ReleaseInfo,
    *,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    temp_root: Optional[Path] = None,
) -> Path:
    """Download installer + SHA256SUMS.txt over pinned HTTPS and fail-closed on hash mismatch."""
    if not _INSTALLER_NAME_RE.fullmatch(release.installer_name):
        raise UpdateError(f"Refused unexpected installer filename: {release.installer_name!r}")
    if not release.checksums_url:
        raise UpdateError(
            f"Release {release.tag_name} is missing SHA256SUMS.txt; refusing unverified update."
        )

    checksums_raw = _read_bounded_https(
        release.checksums_url,
        max_bytes=MAX_CHECKSUMS_BYTES,
        accept="text/plain",
    )
    checksums = parse_sha256sums(checksums_raw.decode("utf-8", errors="replace"))
    expected_sha256 = checksums.get(release.installer_name.lower())
    if not expected_sha256:
        raise UpdateError(
            f"SHA256SUMS.txt does not contain a checksum for {release.installer_name}."
        )

    stage_dir = Path(
        tempfile.mkdtemp(
            prefix=UPDATE_TEMP_PREFIX,
            dir=str(temp_root) if temp_root is not None else None,
        )
    )
    dest = stage_dir / release.installer_name

    try:
        safe_url = validate_update_url(release.installer_url)
        req = urllib.request.Request(
            safe_url,
            headers={
                "User-Agent": f"{APP_NAME}/{APP_VERSION}",
                "Accept": "application/octet-stream",
            },
        )
        opener = _build_https_opener()
        hasher = hashlib.sha256()
        downloaded = 0

        with opener.open(req, timeout=HTTP_TIMEOUT_S) as resp:
            validate_update_url(resp.geturl())
            hdr_len = resp.headers.get("Content-Length")
            total_bytes = release.installer_size
            if hdr_len and hdr_len.isdigit():
                total_bytes = int(hdr_len)
            if total_bytes > MAX_INSTALLER_BYTES:
                raise UpdateError("Installer exceeds maximum allowed size.")

            with open(dest, "wb") as handle:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise UpdateCancelled("Update download cancelled.")
                    chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > MAX_INSTALLER_BYTES:
                        raise UpdateError("Installer download exceeded maximum allowed size.")
                    handle.write(chunk)
                    hasher.update(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded, total_bytes)

        actual_sha256 = hasher.hexdigest().lower()
        if not hmac.compare_digest(actual_sha256, expected_sha256):
            raise UpdateError(
                "Installer SHA-256 verification failed! Expected "
                f"{expected_sha256[:12]}..., got {actual_sha256[:12]}..."
            )
        return dest
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise


def is_installed_windows_app(
    *,
    base_dir: Optional[Path] = None,
    frozen: Optional[bool] = None,
    platform: Optional[str] = None,
) -> bool:
    """Return True only for a frozen Inno Setup installation (has unins000.exe)."""
    plat = platform if platform is not None else sys.platform
    if plat != "win32":
        return False
    is_frozen = frozen if frozen is not None else bool(getattr(sys, "frozen", False))
    if not is_frozen:
        return False
    install_dir = base_dir if base_dir is not None else get_app_base_dir()
    return (install_dir / "unins000.exe").is_file()


def build_silent_installer_args(installer_path: Path) -> list[str]:
    """Build strict Inno Setup silent update arguments (no shell interpolation)."""
    resolved = installer_path.resolve()
    if not _INSTALLER_NAME_RE.fullmatch(resolved.name):
        raise UpdateError(f"Refused unexpected installer filename: {resolved.name!r}")
    if resolved.is_symlink() or not resolved.is_file():
        raise UpdateError("Verified installer file is missing or invalid.")
    return [
        str(resolved),
        "/SILENT",
        "/CLOSEAPPLICATIONS",
        "/NORESTART",
        "/SP-",
    ]


def launch_silent_installer(installer_path: Path) -> subprocess.Popen:
    """Launch the verified Inno Setup installer detached so it can update and relaunch YouWav."""
    args = build_silent_installer_args(installer_path)
    creationflags = 0
    if sys.platform == "win32":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    return subprocess.Popen(
        args,
        shell=False,
        cwd=str(installer_path.parent),
        close_fds=True,
        creationflags=creationflags,
    )


def cleanup_stale_update_dirs(
    *,
    temp_root: Optional[Path] = None,
    max_age_seconds: float = 300.0,
) -> None:
    """Best-effort cleanup of old temp update staging directories left after past updates."""
    root = temp_root if temp_root is not None else Path(tempfile.gettempdir())
    now = time.time()
    try:
        for entry in root.iterdir():
            if not entry.is_dir() or not entry.name.startswith(UPDATE_TEMP_PREFIX):
                continue
            try:
                if entry.is_symlink():
                    continue
                age = now - entry.stat().st_mtime
                if age >= max_age_seconds:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                continue
    except OSError:
        pass
