"""Core YouTube-to-WAV extraction and FFmpeg transcoding engine.

Uses bundled binaries from the local ``bin/`` directory (``yt-dlp.exe``,
``deno.exe``, and ``ffmpeg.exe``) via explicit file paths without relying on
system PATH.
"""

from __future__ import annotations

import ctypes
import ipaddress
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlparse

from version import APP_NAME, APP_VERSION


OUTPUT_FORMATS = ("wav", "mp4")

SAMPLE_RATES = {
    "44.1 kHz (CD Quality)": 44100,
    "48 kHz (Studio)": 48000,
    "96 kHz (Hi-Res)": 96000,
}

BIT_DEPTHS = {
    "16-bit PCM": "pcm_s16le",
    "24-bit PCM": "pcm_s24le",
    "32-bit Float": "pcm_f32le",
}

BYTES_PER_SAMPLE = {
    "16-bit PCM": 2,
    "24-bit PCM": 3,
    "32-bit Float": 4,
}

MP4_RESOLUTIONS: dict[str, Optional[int]] = {
    "Best Available": None,
    "2160p (4K)": 2160,
    "1440p (2K)": 1440,
    "1080p (Full HD)": 1080,
    "720p (HD)": 720,
    "480p (SD)": 480,
}

MP4_VIDEO_CODECS: dict[str, str] = {
    "Best Quality (VP9/AV1 + Opus)": "best",
    "H.264 (Max Compatibility)": "h264",
}

MP4_REMUX_VIDEO_CODECS = frozenset({"h264", "hevc", "vp9", "av1", "mpeg4"})
MP4_REMUX_AUDIO_CODECS = frozenset({"aac", "mp3", "opus", "alac", "ac3", "eac3"})

STEREO_CHANNELS = 2

WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(0, 10)),
        *(f"LPT{i}" for i in range(0, 10)),
    }
)

YOUTUBE_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    }
)

BUNDLED_DOC_ALLOWLIST: frozenset[str] = frozenset(
    {
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
    }
)

PROGRESS_PREFIX = "YT2WAV_PROG:"
STREAM_META_PREFIX = "YT2WAV_META:"
STREAM_META_PRINT_TEMPLATE = (
    f"before_dl:{STREAM_META_PREFIX}"
    "%(format_id)s|%(resolution)s|%(fps)s|%(vcodec)s|%(acodec)s|%(tbr)s|%(abr)s|%(ext)s"
)
MAX_STDERR_LINES = 500
MAX_STDERR_BYTES = 65536
MAX_CONVERSION_LOGS = 40
MAX_URL_LENGTH = 2048
MAX_URLS_PER_BATCH = 200
MAX_RAW_URL_TEXT_CHARS = 500_000
MAX_TRIM_SECONDS = 7 * 86400  # 7 days upper bound
MIN_PROGRESS_INTERVAL_S = 0.075
WINDOWS_SAFE_MAX_PATH = 248

_TRIM_ALLOWLIST_RE = re.compile(
    r"^(?:(?:\d{1,3}:)?\d{1,2}:)?\d{1,5}(?:\.\d{1,3})?$",
    re.ASCII,
)

_last_error_lock = threading.Lock()
_last_tool_error: Optional[str] = None
_conversion_logs_lock = threading.Lock()
_conversion_logs: list[str] = []


def record_conversion_log(message: str) -> str:
    """Append a home-redacted stream/FFmpeg diagnostic line to the session ring buffer."""
    entry = _redact_user_home(message.strip())
    if not entry:
        return ""
    with _conversion_logs_lock:
        _conversion_logs.append(entry)
        if len(_conversion_logs) > MAX_CONVERSION_LOGS:
            del _conversion_logs[:-MAX_CONVERSION_LOGS]
    return entry


def get_conversion_logs() -> tuple[str, ...]:
    """Return recent stream-selection and FFmpeg diagnostic lines."""
    with _conversion_logs_lock:
        return tuple(_conversion_logs)


def clear_conversion_logs() -> None:
    """Clear recorded session stream/FFmpeg diagnostic logs."""
    with _conversion_logs_lock:
        _conversion_logs.clear()


def record_last_tool_error(tool: str, reason: str) -> str:
    """Store the most recent yt-dlp/ffmpeg failure message for diagnostics (home-redacted)."""
    global _last_tool_error
    cleaned = _redact_user_home(reason.strip() or "Unknown error")
    entry = f"[{tool}] {cleaned}"
    with _last_error_lock:
        _last_tool_error = entry
    return entry


def get_last_tool_error() -> Optional[str]:
    """Return the most recent recorded yt-dlp/ffmpeg error, if any."""
    with _last_error_lock:
        return _last_tool_error


def clear_last_tool_error() -> None:
    """Clear the stored last tool error."""
    global _last_tool_error
    with _last_error_lock:
        _last_tool_error = None


def get_default_output_dir() -> Path:
    """Return the default WAV output directory (directly inside user's Downloads)."""
    return Path.home() / "Downloads"


def is_radio_mix_url(url: str) -> bool:
    """Return True if URL points to an auto-generated YouTube Radio/Mix playlist.

    Detects ``list=RD...`` (including RDAMVM, RDCLAK, RDMM, RDEM) and ``start_radio=1``.
    """
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    params = parse_qs(parsed.query, keep_blank_values=False)
    for list_id in params.get("list", []):
        if list_id.strip().upper().startswith("RD"):
            return True
    for radio_val in params.get("start_radio", []):
        if radio_val.strip().lower() in ("1", "true", "yes"):
            return True
    return False


class ConversionCancelled(Exception):
    """Raised when a download or FFmpeg conversion is cancelled by the user."""


class MissingBinaryError(FileNotFoundError):
    """Raised when a required bundled binary is missing from bin/."""


@dataclass(frozen=True)
class ConversionLimits:
    """Configurable safety and resource limits (set individual caps to None to disable)."""

    max_playlist_items: Optional[int] = 200
    max_filesize: Optional[str] = "500M"
    allow_live_streams: bool = False
    min_free_disk_headroom_bytes: int = 50 * 1024 * 1024
    max_workers: int = 2

    @classmethod
    def from_env(cls) -> ConversionLimits:
        """Build limits with optional environment variable overrides."""
        playlist_raw = os.environ.get("YOUWAV_MAX_PLAYLIST_ITEMS", "").strip().lower()
        max_playlist: Optional[int] = cls.max_playlist_items
        if playlist_raw in ("0", "none", "unlimited"):
            max_playlist = None
        elif playlist_raw.isdigit():
            max_playlist = int(playlist_raw)

        size_raw = os.environ.get("YOUWAV_MAX_FILESIZE", "").strip()
        max_size: Optional[str] = cls.max_filesize
        if size_raw.lower() in ("0", "none", "unlimited"):
            max_size = None
        elif size_raw and re.fullmatch(r"\d+(\.\d+)?[KMGTP]?i?B?", size_raw, re.IGNORECASE):
            max_size = size_raw

        allow_live = os.environ.get("YOUWAV_ALLOW_LIVE", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )

        workers_raw = os.environ.get("YOUWAV_MAX_WORKERS", "").strip()
        max_workers = cls.max_workers
        if workers_raw.isdigit():
            max_workers = max(1, min(4, int(workers_raw)))

        return cls(
            max_playlist_items=max_playlist,
            max_filesize=max_size,
            allow_live_streams=allow_live,
            max_workers=max_workers,
        )


@dataclass(frozen=True)
class ToolPaths:
    bin_dir: Path
    yt_dlp: Path
    deno: Path
    ffmpeg: Path


@dataclass(frozen=True)
class ToolStatus:
    name: str
    path: Path
    exists: bool
    version: str
    ok: bool = True


def _redact_user_home(value: str) -> str:
    """Replace the local user home directory prefix with %USERPROFILE% / ~ for privacy."""
    home = str(Path.home())
    if not home:
        return value
    replacement = "%USERPROFILE%" if sys.platform == "win32" else "~"
    if sys.platform == "win32":
        pattern = re.compile(re.escape(home), re.IGNORECASE)
        return pattern.sub(lambda _m: replacement, value)
    return value.replace(home, replacement)


@dataclass(frozen=True)
class DiagnosticsInfo:
    app_name: str
    app_version: str
    install_dir: Path
    bin_dir: Path
    bin_writable: bool
    frozen: bool
    yt_dlp: ToolStatus
    deno: ToolStatus
    ffmpeg: ToolStatus
    last_error: Optional[str] = None
    recent_logs: tuple[str, ...] = ()

    def to_report_text(self, *, redact_home: bool = True) -> str:
        fmt = _redact_user_home if redact_home else (lambda s: s)
        lines = [
            f"{self.app_name} v{self.app_version}",
            f"Install Dir : {fmt(str(self.install_dir))}",
            f"Bin Dir     : {fmt(str(self.bin_dir))} ({'Writable' if self.bin_writable else 'Read-only'})",
            f"Packaged    : {'Yes (frozen exe)' if self.frozen else 'No (source/dev)'}",
            "",
            "Bundled Tools:",
            f"  yt-dlp : {self.yt_dlp.version} (ok={self.yt_dlp.ok}) [{fmt(str(self.yt_dlp.path))}]",
            f"  deno   : {self.deno.version} (ok={self.deno.ok}) [{fmt(str(self.deno.path))}]",
            f"  ffmpeg : {self.ffmpeg.version} (ok={self.ffmpeg.ok}) [{fmt(str(self.ffmpeg.path))}]",
        ]
        if self.last_error:
            lines.extend(["", "Last Tool Error:", f"  {fmt(self.last_error)}"])
        if self.recent_logs:
            lines.append("")
            lines.append("Recent Stream / FFmpeg Logs:")
            for entry in self.recent_logs[-12:]:
                lines.append(f"  {fmt(entry)}")
        return "\n".join(lines)


@dataclass(frozen=True)
class AudioSettings:
    sample_rate: int = 48000
    bit_depth: str = "24-bit PCM"
    channels: int = STEREO_CHANNELS

    def __post_init__(self) -> None:
        if self.channels != STEREO_CHANNELS:
            raise ValueError(f"Only stereo ({STEREO_CHANNELS} channels) output is supported.")

    @property
    def ffmpeg_codec(self) -> str:
        if self.bit_depth not in BIT_DEPTHS:
            raise ValueError(f"Unsupported bit depth: {self.bit_depth}")
        return BIT_DEPTHS[self.bit_depth]

    @property
    def bytes_per_sample(self) -> int:
        if self.bit_depth not in BYTES_PER_SAMPLE:
            raise ValueError(f"Unsupported bit depth: {self.bit_depth}")
        return BYTES_PER_SAMPLE[self.bit_depth]


@dataclass(frozen=True)
class VideoSettings:
    resolution: str = "1080p (Full HD)"
    video_codec: str = "Best Quality (VP9/AV1 + Opus)"

    def __post_init__(self) -> None:
        if self.resolution not in MP4_RESOLUTIONS:
            raise ValueError(f"Unsupported MP4 resolution: {self.resolution}")
        if self.video_codec not in MP4_VIDEO_CODECS:
            raise ValueError(f"Unsupported MP4 video codec: {self.video_codec}")

    @property
    def max_height(self) -> Optional[int]:
        return MP4_RESOLUTIONS[self.resolution]

    @property
    def codec_mode(self) -> str:
        return MP4_VIDEO_CODECS[self.video_codec]


@dataclass
class TrackItem:
    url: str
    title: str
    channel: str = ""
    duration: Optional[float] = None
    trim_start: str = ""
    trim_end: str = ""
    status: str = "Queued"
    progress: float = 0.0
    detail: str = ""
    output_path: Optional[str] = None
    output_format: str = "wav"
    error: Optional[str] = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])


def harden_windows_dll_search_order() -> None:
    """Remove the current working directory from the Windows DLL search path."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.kernel32.SetDllDirectoryW("")
    except Exception:
        pass


def _subprocess_creationflags() -> int:
    return subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def get_app_base_dir() -> Path:
    """Return the root application directory (next to .exe when frozen, repo root in dev)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_bin_dir(base_dir: Optional[Path] = None) -> Path:
    """Return the bundled bin/ folder next to the app (or inside _internal if present)."""
    root = base_dir or get_app_base_dir()
    direct = root / "bin"
    if direct.exists():
        return direct
    internal = root / "_internal" / "bin"
    if internal.exists():
        return internal
    return direct


def resolve_tool_paths(bin_dir: Optional[Path] = None) -> ToolPaths:
    """Resolve explicit binary paths inside bin/ without consulting PATH."""
    target_bin = (bin_dir or get_bin_dir()).resolve()
    ext = ".exe" if sys.platform == "win32" else ""
    return ToolPaths(
        bin_dir=target_bin,
        yt_dlp=target_bin / f"yt-dlp{ext}",
        deno=target_bin / f"deno{ext}",
        ffmpeg=target_bin / f"ffmpeg{ext}",
    )


def require_tool(path: Path, name: str) -> Path:
    if not path.is_file():
        raise MissingBinaryError(
            f"Bundled {name} binary not found at: {path}\n"
            "Run 'python scripts/fetch_binaries.py' (in dev) or reinstall the application."
        )
    return path


def get_ffmpeg_exe(bin_dir: Optional[Path] = None) -> str:
    """Return explicit path to bundled ffmpeg.exe inside bin/."""
    tools = resolve_tool_paths(bin_dir)
    return str(require_tool(tools.ffmpeg, "ffmpeg"))


def get_yt_dlp_exe(bin_dir: Optional[Path] = None) -> str:
    """Return explicit path to bundled yt-dlp.exe inside bin/."""
    tools = resolve_tool_paths(bin_dir)
    return str(require_tool(tools.yt_dlp, "yt-dlp"))


def get_deno_exe(bin_dir: Optional[Path] = None) -> str:
    """Return explicit path to bundled deno.exe inside bin/."""
    tools = resolve_tool_paths(bin_dir)
    return str(require_tool(tools.deno, "deno"))


def is_bin_dir_writable(bin_dir: Optional[Path] = None) -> bool:
    """Check whether the bundled bin/ folder is writable (needed for yt-dlp self-updates)."""
    target = bin_dir or get_bin_dir()
    if not target.exists():
        return False
    probe = target / f".write_test_{uuid.uuid4().hex[:8]}.tmp"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        try:
            if probe.exists():
                probe.unlink()
        except OSError:
            pass
        return False


def probe_tool_version(name: str, exe_path: Path, args: list[str]) -> ToolStatus:
    """Query a bundled binary for its version string without relying on PATH."""
    if not exe_path.is_file():
        return ToolStatus(name=name, path=exe_path, exists=False, version="Missing", ok=False)

    try:
        proc = subprocess.run(
            [str(exe_path), *args],
            cwd=str(exe_path.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_subprocess_creationflags(),
        )
        raw = (proc.stdout or proc.stderr or "").strip()
        first_line = raw.splitlines()[0].strip() if raw else "Unknown"
        if proc.returncode != 0:
            return ToolStatus(
                name=name,
                path=exe_path,
                exists=True,
                version=f"Error (exit {proc.returncode}: {first_line[:60]})",
                ok=False,
            )
        if name == "ffmpeg" and first_line.lower().startswith("ffmpeg version "):
            parts = first_line.split()
            if len(parts) >= 3:
                first_line = parts[2]
        elif name == "deno" and first_line.lower().startswith("deno "):
            first_line = first_line.split()[1]
        return ToolStatus(name=name, path=exe_path, exists=True, version=first_line, ok=True)
    except Exception as exc:
        return ToolStatus(
            name=name, path=exe_path, exists=True, version=f"Error ({exc})", ok=False
        )


def get_diagnostics(bin_dir: Optional[Path] = None) -> DiagnosticsInfo:
    """Collect app metadata, bundled binary paths, versions, and writeability."""
    base_dir = get_app_base_dir()
    tools = resolve_tool_paths(bin_dir)
    return DiagnosticsInfo(
        app_name=APP_NAME,
        app_version=APP_VERSION,
        install_dir=base_dir,
        bin_dir=tools.bin_dir,
        bin_writable=is_bin_dir_writable(tools.bin_dir),
        frozen=bool(getattr(sys, "frozen", False)),
        yt_dlp=probe_tool_version("yt-dlp", tools.yt_dlp, ["--ignore-config", "--version"]),
        deno=probe_tool_version("deno", tools.deno, ["--version"]),
        ffmpeg=probe_tool_version("ffmpeg", tools.ffmpeg, ["-version"]),
        last_error=get_last_tool_error(),
        recent_logs=get_conversion_logs(),
    )


def update_yt_dlp(bin_dir: Optional[Path] = None) -> tuple[bool, str]:
    """Run pinned in-app self-update on bundled bin/yt-dlp.exe with verification and rollback."""
    tools = resolve_tool_paths(bin_dir)
    yt_dlp_exe = require_tool(tools.yt_dlp, "yt-dlp")

    if not is_bin_dir_writable(tools.bin_dir):
        return (
            False,
            f"Cannot self-update yt-dlp because {tools.bin_dir} is read-only. "
            "Install YouWav to a user-writable folder (e.g. %LocalAppData%\\Programs\\YouWav).",
        )

    try:
        proc = subprocess.run(
            [str(yt_dlp_exe), "--ignore-config", "--update-to", "yt-dlp/yt-dlp@stable"],
            cwd=str(tools.bin_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            creationflags=_subprocess_creationflags(),
        )
        output = "\n".join(
            part.strip() for part in (proc.stdout, proc.stderr) if part and part.strip()
        ).strip()
        if proc.returncode != 0:
            msg = output or f"yt-dlp exited with code {proc.returncode}."
            record_last_tool_error("yt-dlp -U", msg)
            return False, msg

        check = probe_tool_version("yt-dlp", yt_dlp_exe, ["--ignore-config", "--version"])
        if not check.ok:
            backup = yt_dlp_exe.with_name(yt_dlp_exe.name + ".old")
            if backup.is_file():
                try:
                    os.replace(backup, yt_dlp_exe)
                    return (
                        False,
                        f"Updated yt-dlp failed health check ({check.version}); rolled back to previous version.",
                    )
                except OSError as exc:
                    return (
                        False,
                        f"Updated yt-dlp failed health check ({check.version}) and rollback failed: {exc}",
                    )
            return False, f"Updated yt-dlp failed health check: {check.version}"

        return True, output or f"yt-dlp is ready ({check.version})."
    except Exception as exc:
        return False, f"Failed to run yt-dlp update: {exc}"


def read_bundled_doc(filename: str) -> str:
    """Read an allowlisted bundled documentation/license file safely."""
    if filename not in BUNDLED_DOC_ALLOWLIST:
        raise ValueError(f"Unsupported bundled document: {filename}")
    base = get_app_base_dir().resolve()
    for candidate in (base / filename, base / "_internal" / filename):
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(base) and resolved.is_file():
            return resolved.read_text(encoding="utf-8", errors="replace")
    return f"{filename} not found in {base}."


def parse_timestamp(value: str) -> Optional[float]:
    """Parse a timestamp string ('SS', 'MM:SS', 'HH:MM:SS', optional decimals) into seconds.

    Validates against a strict ASCII allowlist regex before parsing.
    Returns None for empty/whitespace-only input. Raises ValueError for invalid formats.
    """
    cleaned = value.strip()
    if not cleaned:
        return None

    if len(cleaned) > 16 or not _TRIM_ALLOWLIST_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid timestamp '{value}'. Use digits only in SS, MM:SS, or HH:MM:SS format."
        )

    parts = cleaned.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(
            f"Invalid timestamp '{value}'. Use numbers in SS, MM:SS, or HH:MM:SS format."
        ) from exc

    if any(not math.isfinite(n) or n < 0 for n in nums):
        raise ValueError(f"Timestamp '{value}' must be a finite non-negative number.")

    if len(parts) == 1:
        total = nums[0]
    elif len(parts) == 2:
        minutes, seconds = nums
        if not minutes.is_integer() or seconds >= 60:
            raise ValueError(
                f"Invalid timestamp '{value}'. Seconds must be < 60 in MM:SS format."
            )
        total = minutes * 60 + seconds
    else:
        hours, minutes, seconds = nums
        if not hours.is_integer() or not minutes.is_integer() or minutes >= 60 or seconds >= 60:
            raise ValueError(
                f"Invalid timestamp '{value}'. Minutes and seconds must be < 60 in HH:MM:SS format."
            )
        total = hours * 3600 + minutes * 60 + seconds

    if total > MAX_TRIM_SECONDS:
        raise ValueError(f"Timestamp '{value}' exceeds the maximum allowed trim duration.")
    return total


def validate_trim_range(
    start_str: str,
    end_str: str,
    duration: Optional[float] = None,
) -> tuple[Optional[float], Optional[float]]:
    """Validate start/end timestamp strings and return (start_sec, end_sec)."""
    start_sec = parse_timestamp(start_str)
    end_sec = parse_timestamp(end_str)

    if start_sec is not None and end_sec is not None and end_sec <= start_sec:
        raise ValueError("End timestamp must be greater than start timestamp.")

    if duration is not None and duration > 0:
        if start_sec is not None and start_sec >= duration:
            raise ValueError(
                f"Start timestamp ({format_duration(start_sec)}) exceeds video length ({format_duration(duration)})."
            )

    return start_sec, end_sec


def format_duration(seconds: Optional[float]) -> str:
    """Format seconds as MM:SS or HH:MM:SS."""
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return "--:--"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def sanitize_filename(name: str, max_length: int = 120) -> str:
    """Sanitize a string into a safe Windows/cross-platform filename stem."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "untitled"

    cleaned = cleaned[:max_length].rstrip(" .") or "untitled"

    # Windows reserves device names even with extensions or trailing spaces before a dot
    # (e.g. CON, CON.part1, NUL .txt, COM1.wav).
    device_part = cleaned.split(".", 1)[0].rstrip(" ").upper()
    if device_part in WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"[:max_length].rstrip(" .") or "untitled"

    return cleaned


def _verify_path_within_dir(output_dir: Path, target: Path) -> None:
    resolved_dir = output_dir.resolve()
    if target.is_symlink():
        raise OSError(f"Refusing to write through symlink: {target}")
    if target.parent.resolve() != resolved_dir:
        raise OSError(f"Output path escapes target directory: {target}")


def _clamp_stem_for_output_dir(
    output_dir: Path,
    stem: str,
    suffix: str,
    max_stem: int = 150,
) -> str:
    """Clamp filename stem so the full output path stays safely within Windows MAX_PATH."""
    dir_len = len(str(output_dir.resolve())) + 1  # +1 for path separator
    # Reserve room for suffix and collision suffix like " (999)"
    budget = WINDOWS_SAFE_MAX_PATH - dir_len - len(suffix) - 8
    effective_max = max(16, min(max_stem, budget))
    return sanitize_filename(stem, max_length=effective_max)


def unique_output_path(output_dir: Path, stem: str, suffix: str = ".wav") -> Path:
    """Return a non-colliding file path strictly inside output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = _clamp_stem_for_output_dir(output_dir, stem, suffix)
    candidate = output_dir / f"{safe_stem}{suffix}"
    _verify_path_within_dir(output_dir, candidate)
    if not candidate.exists():
        return candidate
    counter = 1
    while True:
        candidate = output_dir / f"{safe_stem} ({counter}){suffix}"
        _verify_path_within_dir(output_dir, candidate)
        if not candidate.exists():
            return candidate
        counter += 1


def reserve_unique_output_path(output_dir: Path, stem: str, suffix: str = ".wav") -> Path:
    """Atomically reserve a unique non-colliding file path in output_dir (O_CREAT|O_EXCL)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = _clamp_stem_for_output_dir(output_dir, stem, suffix)
    counter = 0
    while True:
        name = f"{safe_stem}{suffix}" if counter == 0 else f"{safe_stem} ({counter}){suffix}"
        candidate = output_dir / name
        _verify_path_within_dir(output_dir, candidate)
        try:
            fd = os.open(str(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return candidate
        except FileExistsError:
            counter += 1


def _is_private_or_local_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if host in ("localhost", "ip6-localhost", "ip6-loopback") or host.endswith(
        (".localhost", ".local", ".internal")
    ):
        return True
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def validate_url(url: str) -> str:
    """Validate URL scheme, syntax, option-injection safety, and strict YouTube host allowlist."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("URL cannot be empty.")
    if len(cleaned) > MAX_URL_LENGTH:
        raise ValueError(f"URL exceeds maximum allowed length ({MAX_URL_LENGTH} characters).")
    if cleaned.startswith("-"):
        raise ValueError(f"Invalid URL (starts with '-'): {cleaned}")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"Invalid URL (contains whitespace or control characters): {cleaned}")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme '{parsed.scheme}': only http/https allowed.")
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise ValueError(f"URL is missing a hostname: {cleaned}")

    if _is_private_or_local_host(hostname):
        raise ValueError(f"Refusing local/private network URL: {hostname}")

    if hostname not in YOUTUBE_ALLOWED_HOSTS:
        raise ValueError(
            f"Only YouTube links are supported (youtube.com, youtu.be, music.youtube.com). "
            f"Unsupported host: '{hostname}'."
        )

    return cleaned


def extract_urls_from_text(
    raw_text: str,
    *,
    max_urls: int = MAX_URLS_PER_BATCH,
) -> list[str]:
    """Extract cleaned HTTP(S) URLs from multi-line or space-separated text (bounded against DoS)."""
    bounded_text = raw_text[:MAX_RAW_URL_TEXT_CHARS]
    urls: list[str] = []
    seen: set[str] = set()
    for line in bounded_text.splitlines():
        for token in line.strip().split():
            token = token.strip()
            if not token or len(token) > MAX_URL_LENGTH:
                continue
            if token.startswith(("http://", "https://")) and token not in seen:
                seen.add(token)
                urls.append(token)
                if len(urls) >= max_urls:
                    return urls
    return urls


def build_yt_dlp_base_args(tools: ToolPaths) -> list[str]:
    """Build common yt-dlp CLI arguments using explicit bundled binary paths."""
    yt_dlp_exe = require_tool(tools.yt_dlp, "yt-dlp")
    deno_exe = require_tool(tools.deno, "deno")
    ffmpeg_exe = require_tool(tools.ffmpeg, "ffmpeg")
    return [
        str(yt_dlp_exe),
        "--ignore-config",
        "--no-cookies-from-browser",
        "--ies",
        "default,-generic",
        "--no-js-runtimes",
        "--js-runtimes",
        f"deno:{deno_exe}",
        "--ffmpeg-location",
        str(ffmpeg_exe),
    ]


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate a subprocess and any child processes cleanly (no orphaned deno/ffmpeg)."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        taskkill = system_root / "System32" / "taskkill.exe"
        if taskkill.is_file():
            try:
                subprocess.run(
                    [str(taskkill), "/T", "/F", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=5,
                    creationflags=_subprocess_creationflags(),
                )
            except Exception:
                pass
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


def _run_streaming_process(
    cmd: list[str],
    *,
    cwd: Path,
    on_stdout_line: Optional[Callable[[str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[int, str]:
    """Run a subprocess draining stderr concurrently and supporting immediate cancellation."""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_subprocess_creationflags(),
    )

    stderr_chunks: list[str] = []
    stderr_bytes = 0

    def _drain_stderr() -> None:
        nonlocal stderr_bytes
        assert proc.stderr is not None
        for line in proc.stderr:
            if len(stderr_chunks) < MAX_STDERR_LINES and stderr_bytes < MAX_STDERR_BYTES:
                stderr_chunks.append(line)
                stderr_bytes += len(line)

    done_event = threading.Event()

    def _watch_cancel() -> None:
        assert cancel_event is not None
        while not done_event.is_set():
            if cancel_event.wait(timeout=0.05):
                _terminate_process_tree(proc)
                break

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()
    cancel_thread: Optional[threading.Thread] = None
    if cancel_event is not None:
        cancel_thread = threading.Thread(target=_watch_cancel, daemon=True)
        cancel_thread.start()

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if cancel_event and cancel_event.is_set():
                raise ConversionCancelled("Operation cancelled by user.")
            if on_stdout_line:
                on_stdout_line(raw_line)

        return_code = proc.wait()
        if cancel_event and cancel_event.is_set():
            raise ConversionCancelled("Operation cancelled by user.")
        return return_code, "".join(stderr_chunks)
    finally:
        done_event.set()
        _terminate_process_tree(proc)
        err_thread.join(timeout=3)
        if cancel_thread is not None:
            cancel_thread.join(timeout=1)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


def _resolve_single_url(
    raw_url: str,
    *,
    base_cmd: list[str],
    bin_dir: Path,
    expand_playlists: bool,
    default_trim_start: str,
    default_trim_end: str,
    active_limits: ConversionLimits,
) -> tuple[list[TrackItem], list[str]]:
    """Resolve one video or playlist URL into (tracks, warnings)."""
    tracks: list[TrackItem] = []
    warnings: list[str] = []

    try:
        url = validate_url(raw_url)
    except ValueError as exc:
        return [], [str(exc)]

    cmd = [
        *base_cmd,
        "--dump-single-json",
        "--no-warnings",
        "--ignore-errors",
        "--skip-download",
        "--socket-timeout",
        "15",
        "--no-cache-dir",
    ]
    if expand_playlists:
        cmd.append("--flat-playlist")
        if active_limits.max_playlist_items is not None:
            cmd.extend(["--playlist-end", str(active_limits.max_playlist_items)])
    else:
        cmd.extend(["--no-playlist", "--extractor-args", "youtube:player_skip=js"])
    cmd.extend(["--", url])

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(bin_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            creationflags=_subprocess_creationflags(),
        )
    except Exception as exc:
        record_last_tool_error("yt-dlp", str(exc))
        return [], [f"Could not read {url}: {exc}"]

    stdout = (proc.stdout or "").strip()
    if not stdout:
        err_detail = (proc.stderr or "").strip().splitlines()
        reason = err_detail[-1] if err_detail else f"exit code {proc.returncode}"
        record_last_tool_error("yt-dlp", (proc.stderr or "").strip() or reason)
        return [], [f"Could not read {url}: {reason}"]

    try:
        info = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return [], [f"Invalid metadata returned for {url}: {exc}"]

    if not info:
        return [], [f"No video information found for {url}."]

    if info.get("_type") == "playlist" or "entries" in info:
        entries = list(info.get("entries") or [])
        if not entries:
            return [], [f"Playlist appears empty: {url}"]
        for entry in entries:
            if not entry:
                continue
            entry_url = entry.get("webpage_url") or entry.get("url")
            if entry_url and not entry_url.startswith(("http://", "https://")):
                entry_id = entry.get("id") or entry_url
                if re.fullmatch(r"[A-Za-z0-9_-]{6,32}", str(entry_id)):
                    entry_url = f"https://www.youtube.com/watch?v={entry_id}"
                else:
                    continue
            if not entry_url:
                continue
            try:
                safe_entry_url = validate_url(entry_url)
            except ValueError as exc:
                warnings.append(f"Skipped non-YouTube playlist item: {exc}")
                continue
            tracks.append(
                TrackItem(
                    url=safe_entry_url,
                    title=entry.get("title") or "Untitled Video",
                    channel=entry.get("channel") or entry.get("uploader") or "",
                    duration=entry.get("duration"),
                    trim_start=default_trim_start,
                    trim_end=default_trim_end,
                )
            )
    else:
        raw_video_url = info.get("webpage_url") or url
        try:
            video_url = validate_url(raw_video_url)
        except ValueError:
            video_url = url
        tracks.append(
            TrackItem(
                url=video_url,
                title=info.get("title") or "Untitled Video",
                channel=info.get("channel") or info.get("uploader") or "",
                duration=info.get("duration"),
                trim_start=default_trim_start,
                trim_end=default_trim_end,
            )
        )

    return tracks, warnings


def resolve_urls(
    urls: list[str],
    expand_playlists: bool = False,
    default_trim_start: str = "",
    default_trim_end: str = "",
    bin_dir: Optional[Path] = None,
    limits: Optional[ConversionLimits] = None,
) -> tuple[list[TrackItem], list[str]]:
    """Resolve one or more video/playlist URLs into TrackItem entries.

    Invokes bundled ``bin/yt-dlp.exe`` with explicit ``deno.exe`` and ``ffmpeg.exe`` paths.
    Uses bounded parallelism when multiple URLs are pasted while preserving input order.
    Returns ``(tracks, warnings)``.
    """
    if not urls:
        return [], []

    active_limits = limits or ConversionLimits()
    bounded_urls = urls[:MAX_URLS_PER_BATCH]

    try:
        tools = resolve_tool_paths(bin_dir)
        base_cmd = build_yt_dlp_base_args(tools)
    except MissingBinaryError as exc:
        return [], [str(exc)]

    def _job(u: str) -> tuple[list[TrackItem], list[str]]:
        return _resolve_single_url(
            u,
            base_cmd=base_cmd,
            bin_dir=tools.bin_dir,
            expand_playlists=expand_playlists,
            default_trim_start=default_trim_start,
            default_trim_end=default_trim_end,
            active_limits=active_limits,
        )

    tracks: list[TrackItem] = []
    warnings: list[str] = []
    if len(urls) > MAX_URLS_PER_BATCH:
        warnings.append(
            f"Input exceeded {MAX_URLS_PER_BATCH} URLs; only the first {MAX_URLS_PER_BATCH} were processed."
        )

    if len(bounded_urls) == 1:
        t_list, w_list = _job(bounded_urls[0])
        tracks.extend(t_list)
        warnings.extend(w_list)
    else:
        workers = min(4, len(bounded_urls))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for t_list, w_list in pool.map(_job, bounded_urls):
                tracks.extend(t_list)
                warnings.extend(w_list)

    return tracks, warnings


def _safe_ffmpeg_path_arg(path: Path) -> str:
    """Resolve path to an absolute filesystem path that can never be parsed as an FFmpeg option."""
    resolved = str(path.resolve())
    if resolved.startswith("-"):
        resolved = f"./{resolved}"
    return resolved


_soxr_support_cache: dict[str, bool] = {}
_soxr_support_lock = threading.Lock()


def detect_soxr_support(ffmpeg_exe: str) -> bool:
    """Detect whether ffmpeg_exe supports high-precision SoX audio resampling (cached)."""
    with _soxr_support_lock:
        if ffmpeg_exe in _soxr_support_cache:
            return _soxr_support_cache[ffmpeg_exe]

    supported = False
    try:
        proc = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-h", "filter=aresample"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=_subprocess_creationflags(),
        )
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        supported = bool(re.search(r"\bsoxr\b", out))
    except Exception:
        supported = False

    with _soxr_support_lock:
        _soxr_support_cache[ffmpeg_exe] = supported
    return supported


def build_ffmpeg_wav_command(
    ffmpeg_exe: str,
    input_path: Path,
    output_path: Path,
    settings: AudioSettings,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    *,
    use_soxr: Optional[bool] = None,
) -> list[str]:
    """Construct an FFmpeg command that decodes local input audio to uncompressed PCM WAV.

    Uses fast input-side seeking (-ss before -i) with -t duration and high-precision
    SoX resampling (aresample=resampler=soxr:precision=28) when supported by ffmpeg_exe.
    """
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file,pipe",
    ]

    # Fast input-side seek before -i avoids decoding discarded prefix audio on long files.
    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", f"{start_sec:.3f}"])

    cmd.extend(["-i", _safe_ffmpeg_path_arg(input_path)])

    if end_sec is not None:
        clip_duration = max(0.001, end_sec - (start_sec or 0.0))
        cmd.extend(["-t", f"{clip_duration:.3f}"])

    soxr_enabled = detect_soxr_support(ffmpeg_exe) if use_soxr is None else use_soxr

    cmd.append("-vn")
    if soxr_enabled:
        cmd.extend(["-af", "aresample=resampler=soxr:precision=28"])

    cmd.extend(
        [
            "-acodec",
            settings.ffmpeg_codec,
            "-ar",
            str(settings.sample_rate),
            "-ac",
            str(settings.channels),
            "-progress",
            "pipe:1",
            "-nostats",
            _safe_ffmpeg_path_arg(output_path),
        ]
    )
    return cmd


def transcode_to_wav(
    input_path: Path,
    output_path: Path,
    settings: AudioSettings,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    expected_duration: Optional[float] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    ffmpeg_exe: Optional[str] = None,
    bin_dir: Optional[Path] = None,
) -> Path:
    """Transcode a local audio/media file to WAV with optional trimming and progress."""
    if cancel_event and cancel_event.is_set():
        raise ConversionCancelled("Conversion cancelled by user.")

    ffmpeg = ffmpeg_exe or get_ffmpeg_exe(bin_dir)
    cmd = build_ffmpeg_wav_command(
        ffmpeg_exe=ffmpeg,
        input_path=input_path,
        output_path=output_path,
        settings=settings,
        start_sec=start_sec,
        end_sec=end_sec,
    )
    record_conversion_log(f"[ffmpeg WAV] {subprocess.list2cmdline(cmd)}")

    target_duration = expected_duration
    if start_sec is not None or end_sec is not None:
        eff_start = start_sec or 0.0
        if end_sec is not None:
            target_duration = max(0.1, end_sec - eff_start)
        elif expected_duration is not None:
            target_duration = max(0.1, expected_duration - eff_start)

    def handle_stdout(raw_line: str) -> None:
        line = raw_line.strip()
        if line.startswith("out_time_us=") and target_duration and target_duration > 0:
            val = line.split("=", 1)[1]
            if val.isdigit():
                elapsed_sec = int(val) / 1_000_000.0
                ratio = min(0.99, max(0.0, elapsed_sec / target_duration))
                if progress_callback:
                    progress_callback(ratio, f"Converting {int(ratio * 100)}%")
        elif line == "progress=end":
            if progress_callback:
                progress_callback(1.0, "Finalizing WAV...")

    try:
        return_code, stderr_output = _run_streaming_process(
            cmd,
            cwd=input_path.parent,
            on_stdout_line=handle_stdout,
            cancel_event=cancel_event,
        )
        if return_code != 0:
            msg = f"FFmpeg failed (exit {return_code}): {stderr_output.strip() or 'no stderr output'}"
            record_last_tool_error("ffmpeg", msg)
            raise RuntimeError(msg)
        if not output_path.exists() or output_path.stat().st_size <= 44:
            msg = "FFmpeg completed but produced an empty or invalid WAV file."
            record_last_tool_error("ffmpeg", msg)
            raise RuntimeError(msg)
        return output_path
    except Exception:
        if output_path.exists():
            try:
                output_path.unlink()
            except OSError:
                pass
        raise


def _parse_yt_dlp_progress_line(line: str) -> Optional[tuple[float, str]]:
    """Parse ``YT2WAV_PROG:<percent>|<speed>`` into ``(ratio_0_to_1, detail_str)``."""
    if not line.startswith(PROGRESS_PREFIX):
        return None
    payload = line[len(PROGRESS_PREFIX) :]
    pct_str, _, speed_str = payload.partition("|")
    pct_clean = pct_str.strip().rstrip("%")
    try:
        pct = max(0.0, min(100.0, float(pct_clean)))
    except ValueError:
        return None
    if not math.isfinite(pct):
        return None
    speed_clean = speed_str.strip()
    if speed_clean and speed_clean.upper() not in ("N/A", "NA", "UNKNOWN"):
        detail = f"Downloading {int(pct)}% • {speed_clean}"
    else:
        detail = f"Downloading {int(pct)}%"
    return pct / 100.0, detail


def _parse_yt_dlp_meta_line(line: str) -> Optional[str]:
    """Parse ``YT2WAV_META:<fmt>|<res>|<fps>|<vcodec>|<acodec>|<tbr>|<abr>|<ext>`` for logs."""
    if not line.startswith(STREAM_META_PREFIX):
        return None
    parts = line[len(STREAM_META_PREFIX) :].split("|")
    while len(parts) < 8:
        parts.append("NA")
    fmt_id, res, fps, vcodec, acodec, tbr, abr, ext = [p.strip() or "NA" for p in parts[:8]]
    return (
        f"id={fmt_id}, res={res}, fps={fps}, vcodec={vcodec}, "
        f"acodec={acodec}, tbr={tbr}k, abr={abr}k, ext={ext}"
    )


_h264_encoder_cache: dict[str, str] = {}
_h264_encoder_lock = threading.Lock()


def _probe_encoder_usable(ffmpeg_exe: str, encoder: str) -> bool:
    """Verify an encoder actually initializes on this host (important for MediaFoundation on CI)."""
    try:
        proc = subprocess.run(
            [
                ffmpeg_exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=64x64:d=0.05",
                "-c:v",
                encoder,
                "-pix_fmt",
                "yuv420p",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=_subprocess_creationflags(),
        )
        return proc.returncode == 0
    except Exception:
        return False


def detect_h264_encoder(ffmpeg_exe: str) -> str:
    """Detect the best working H.264 encoder in ffmpeg_exe (cached).

    Preference order:
      1. libx264 (highest quality CRF 18 preset medium, when GPL FFmpeg is present)
      2. h264_mf (Windows Media Foundation quality VBR when usable on this host)
      3. libopenh264 (reliable LGPL software fallback everywhere)
    """
    with _h264_encoder_lock:
        cached = _h264_encoder_cache.get(ffmpeg_exe)
        if cached:
            return cached

    chosen = "libopenh264"
    try:
        proc = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=_subprocess_creationflags(),
        )
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if re.search(r"\blibx264\b", out):
            chosen = "libx264"
        elif re.search(r"\bh264_mf\b", out) and _probe_encoder_usable(ffmpeg_exe, "h264_mf"):
            chosen = "h264_mf"
        elif re.search(r"\blibopenh264\b", out):
            chosen = "libopenh264"
    except Exception:
        chosen = "libopenh264"

    with _h264_encoder_lock:
        _h264_encoder_cache[ffmpeg_exe] = chosen
    return chosen


def probe_media_codecs(
    ffmpeg_exe: str,
    media_path: Path,
) -> tuple[Optional[str], Optional[str]]:
    """Probe primary (video_codec, audio_codec) of a local media file using ffmpeg -i."""
    try:
        proc = subprocess.run(
            [
                ffmpeg_exe,
                "-hide_banner",
                "-protocol_whitelist",
                "file,pipe",
                "-i",
                _safe_ffmpeg_path_arg(media_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_subprocess_creationflags(),
        )
        info = proc.stderr or ""
    except Exception:
        return None, None

    v_match = re.search(r"Stream #\d+:\d+[^:]*: Video:\s*([A-Za-z0-9_]+)", info)
    a_match = re.search(r"Stream #\d+:\d+[^:]*: Audio:\s*([A-Za-z0-9_]+)", info)
    v_codec = v_match.group(1).lower() if v_match else None
    a_codec = a_match.group(1).lower() if a_match else None
    return v_codec, a_codec


def build_mp4_format_selector(video_settings: VideoSettings) -> str:
    """Build a strictly adaptive height-bounded yt-dlp -f selector without downgrading resolution.

    Always prioritizes adaptive bestvideo+bestaudio up to the selected resolution cap so
    4K / 1440p / 1080p60 videos are never silently downgraded to lower-resolution streams.
    Codec/container preference is applied via build_mp4_format_sort() (-S) as a tie-breaker
    AFTER resolution and frame rate.
    """
    if video_settings.max_height is not None:
        h = video_settings.max_height
        return f"bestvideo[height<={h}]+bestaudio/best[height<={h}]"
    return "bestvideo+bestaudio/best"


def build_mp4_format_sort(video_settings: VideoSettings) -> Optional[str]:
    """Return yt-dlp -S format sort string, or None to use yt-dlp's native quality sort.

    - Best Quality (VP9/AV1 + Opus): returns None so yt-dlp keeps its native quality
      priority (res, fps, av01/vp9 > h264, opus > aac) without downgrading to legacy H.264/AAC.
    - H.264 (Max Compatibility): prioritizes res & fps first, then H.264 + AAC tie-breakers.
    """
    if video_settings.codec_mode == "h264":
        return "res,fps,vcodec:h264,acodec:aac,ext:mp4:m4a"
    return None


def _target_video_bitrate(max_height: Optional[int]) -> str:
    """High-quality video bitrate targets when using bitrate-mode software H.264 fallback."""
    if max_height is None or max_height >= 2160:
        return "35000k"
    if max_height >= 1440:
        return "20000k"
    if max_height >= 1080:
        return "12000k"
    if max_height >= 720:
        return "6500k"
    return "3000k"


def build_ffmpeg_mp4_command(
    ffmpeg_exe: str,
    input_path: Path,
    output_path: Path,
    video_settings: VideoSettings,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    *,
    source_codecs: tuple[Optional[str], Optional[str]] = (None, None),
    h264_encoder: Optional[str] = None,
) -> list[str]:
    """Construct an FFmpeg command that remuxes or transcodes a local media file to MP4.

    - Lossless stream-copy (-c:v copy -c:a copy -movflags +faststart) whenever source
      streams already satisfy the requested mode and no local re-encode trim is needed.
    - High-quality fallback when re-encoding is required:
        * Video: libx264 -crf 18 -preset medium (or h264_mf quality=90 / high-bitrate libopenh264)
        * Audio: -c:a copy if already AAC (and not locally trimmed), else -c:a aac -b:a 256k
    """
    v_codec, a_codec = source_codecs
    has_trim = (start_sec is not None and start_sec > 0) or (end_sec is not None)

    if video_settings.codec_mode == "best":
        can_copy_video = v_codec in MP4_REMUX_VIDEO_CODECS or (
            v_codec is None and input_path.suffix.lower() == ".mp4"
        )
        can_copy_audio = a_codec in MP4_REMUX_AUDIO_CODECS or (
            a_codec is None and input_path.suffix.lower() == ".mp4"
        )
    else:
        # H.264 (Max Compatibility): copy streams that are already H.264 / AAC when not locally trimming.
        can_copy_video = (not has_trim) and (v_codec == "h264")
        can_copy_audio = (not has_trim) and (a_codec == "aac")

    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "file,pipe",
    ]

    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", f"{start_sec:.3f}"])

    cmd.extend(["-i", _safe_ffmpeg_path_arg(input_path)])

    if end_sec is not None:
        clip_duration = max(0.001, end_sec - (start_sec or 0.0))
        cmd.extend(["-t", f"{clip_duration:.3f}"])

    if can_copy_video:
        cmd.extend(["-c:v", "copy"])
    else:
        encoder = h264_encoder or detect_h264_encoder(ffmpeg_exe)
        if encoder == "libx264":
            cmd.extend(["-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p"])
        elif encoder == "h264_mf":
            cmd.extend(["-c:v", "h264_mf", "-rate_control", "quality", "-quality", "90", "-pix_fmt", "yuv420p"])
        else:
            bitrate = _target_video_bitrate(video_settings.max_height)
            cmd.extend(["-c:v", encoder, "-b:v", bitrate, "-pix_fmt", "yuv420p"])

    if can_copy_audio:
        cmd.extend(["-c:a", "copy"])
    else:
        cmd.extend(["-c:a", "aac", "-b:a", "256k"])

    if has_trim:
        cmd.extend(["-avoid_negative_ts", "make_zero"])

    cmd.extend(
        [
            "-movflags",
            "+faststart",
            "-progress",
            "pipe:1",
            "-nostats",
            _safe_ffmpeg_path_arg(output_path),
        ]
    )
    return cmd


def transcode_to_mp4(
    input_path: Path,
    output_path: Path,
    video_settings: VideoSettings,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    expected_duration: Optional[float] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    ffmpeg_exe: Optional[str] = None,
    bin_dir: Optional[Path] = None,
) -> Path:
    """Remux or transcode a local video/media file to MP4 with optional trimming."""
    if cancel_event and cancel_event.is_set():
        raise ConversionCancelled("Conversion cancelled by user.")

    ffmpeg = ffmpeg_exe or get_ffmpeg_exe(bin_dir)
    source_codecs = probe_media_codecs(ffmpeg, input_path)
    cmd = build_ffmpeg_mp4_command(
        ffmpeg_exe=ffmpeg,
        input_path=input_path,
        output_path=output_path,
        video_settings=video_settings,
        start_sec=start_sec,
        end_sec=end_sec,
        source_codecs=source_codecs,
    )
    record_conversion_log(
        f"[ffmpeg MP4] source_codecs={source_codecs} cmd={subprocess.list2cmdline(cmd)}"
    )

    target_duration = expected_duration
    if start_sec is not None or end_sec is not None:
        eff_start = start_sec or 0.0
        if end_sec is not None:
            target_duration = max(0.1, end_sec - eff_start)
        elif expected_duration is not None:
            target_duration = max(0.1, expected_duration - eff_start)

    def handle_stdout(raw_line: str) -> None:
        line = raw_line.strip()
        if line.startswith("out_time_us=") and target_duration and target_duration > 0:
            val = line.split("=", 1)[1]
            if val.isdigit():
                elapsed_sec = int(val) / 1_000_000.0
                ratio = min(0.99, max(0.0, elapsed_sec / target_duration))
                if progress_callback:
                    progress_callback(ratio, f"Processing MP4 {int(ratio * 100)}%")
        elif line == "progress=end":
            if progress_callback:
                progress_callback(1.0, "Finalizing MP4...")

    try:
        return_code, stderr_output = _run_streaming_process(
            cmd,
            cwd=input_path.parent,
            on_stdout_line=handle_stdout,
            cancel_event=cancel_event,
        )
        if return_code != 0:
            msg = f"FFmpeg MP4 failed (exit {return_code}): {stderr_output.strip() or 'no stderr output'}"
            record_last_tool_error("ffmpeg", msg)
            raise RuntimeError(msg)
        if not output_path.exists() or output_path.stat().st_size <= 256:
            msg = "FFmpeg completed but produced an empty or invalid MP4 file."
            record_last_tool_error("ffmpeg", msg)
            raise RuntimeError(msg)
        return output_path
    except Exception:
        if output_path.exists():
            try:
                output_path.unlink()
            except OSError:
                pass
        raise


def estimate_mp4_bytes(
    duration_sec: Optional[float],
    video_settings: VideoSettings,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
) -> Optional[int]:
    """Estimate MP4 output size in bytes for disk-space pre-checking."""
    eff_start = start_sec or 0.0
    if end_sec is not None:
        eff_duration = max(0.0, end_sec - eff_start)
    elif duration_sec is not None and math.isfinite(duration_sec) and duration_sec > 0:
        eff_duration = max(0.0, duration_sec - eff_start)
    else:
        return None
    h = video_settings.max_height
    if h is None or h >= 2160:
        kbps = 16000
    elif h >= 1440:
        kbps = 10000
    elif h >= 1080:
        kbps = 5500
    elif h >= 720:
        kbps = 3200
    else:
        kbps = 1800
    return int(eff_duration * (kbps * 1000 / 8)) + 65536


def estimate_wav_bytes(
    duration_sec: Optional[float],
    settings: AudioSettings,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
) -> Optional[int]:
    """Estimate uncompressed PCM WAV output size in bytes when duration is known."""
    eff_start = start_sec or 0.0
    if end_sec is not None:
        eff_duration = max(0.0, end_sec - eff_start)
    elif duration_sec is not None and math.isfinite(duration_sec) and duration_sec > 0:
        eff_duration = max(0.0, duration_sec - eff_start)
    else:
        return None
    return int(eff_duration * settings.sample_rate * settings.bytes_per_sample * settings.channels) + 4096


def check_sufficient_disk_space(
    output_dir: Path,
    estimated_bytes: Optional[int],
    headroom_bytes: int = 50 * 1024 * 1024,
) -> None:
    """Raise RuntimeError if output_dir lacks estimated space plus safety headroom."""
    if estimated_bytes is None:
        return
    output_dir.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(output_dir).free
    required = estimated_bytes + max(0, headroom_bytes)
    if free_bytes < required:
        need_mb = required / (1024 * 1024)
        free_mb = free_bytes / (1024 * 1024)
        raise RuntimeError(
            f"Insufficient disk space in {output_dir}: need ~{need_mb:.0f} MB, only {free_mb:.0f} MB free."
        )


def convert_track(
    track: TrackItem,
    output_dir: Path,
    settings: AudioSettings,
    status_callback: Optional[Callable[[str, float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    bin_dir: Optional[Path] = None,
    limits: Optional[ConversionLimits] = None,
    *,
    output_format: str = "wav",
    video_settings: Optional[VideoSettings] = None,
) -> Path:
    """Download and convert a YouTube track to WAV audio or MP4 video.

    status_callback receives (status_label, overall_progress_0_to_1, detail_text).
    """
    fmt = output_format.strip().lower() if isinstance(output_format, str) else "wav"
    if fmt == "mp4":
        return convert_track_mp4(
            track=track,
            output_dir=output_dir,
            video_settings=video_settings or VideoSettings(),
            status_callback=status_callback,
            cancel_event=cancel_event,
            bin_dir=bin_dir,
            limits=limits,
        )
    if fmt != "wav":
        raise ValueError(f"Unsupported output format: {output_format}")

    if cancel_event and cancel_event.is_set():
        raise ConversionCancelled("Cancelled before starting.")

    active_limits = limits or ConversionLimits()
    safe_url = validate_url(track.url)
    tools = resolve_tool_paths(bin_dir)
    base_cmd = build_yt_dlp_base_args(tools)
    start_sec, end_sec = validate_trim_range(track.trim_start, track.trim_end, track.duration)

    est_bytes = estimate_wav_bytes(track.duration, settings, start_sec, end_sec)
    check_sufficient_disk_space(
        output_dir, est_bytes, headroom_bytes=active_limits.min_free_disk_headroom_bytes
    )

    last_emit_status = ""
    last_emit_ts = 0.0

    def emit(status: str, progress: float, detail: str = "", *, force: bool = False) -> None:
        nonlocal last_emit_status, last_emit_ts
        if not status_callback:
            return
        now = time.monotonic()
        if (
            not force
            and status == last_emit_status
            and progress < 1.0
            and (now - last_emit_ts) < MIN_PROGRESS_INTERVAL_S
        ):
            return
        last_emit_status = status
        last_emit_ts = now
        status_callback(status, progress, detail)

    emit("Downloading", 0.02, "Fetching best audio stream...", force=True)

    with tempfile.TemporaryDirectory(prefix="yt2wav_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        out_template = str(tmp_path / "source.%(ext)s")

        dl_cmd = [
            *base_cmd,
            "-f",
            "bestaudio/best",
            "--no-playlist",
            "--no-warnings",
            "--no-cache-dir",
            "--concurrent-fragments",
            "4",
            "--socket-timeout",
            "15",
            "--retries",
            "3",
            "--fragment-retries",
            "3",
            "--print",
            STREAM_META_PRINT_TEMPLATE,
            "--newline",
            "--progress",
            "--progress-template",
            f"download:{PROGRESS_PREFIX}%(progress._percent_str)s|%(progress._speed_str)s",
            "-o",
            out_template,
        ]
        if not active_limits.allow_live_streams:
            dl_cmd.extend(["--match-filter", "!is_live & !is_upcoming"])
        if active_limits.max_filesize:
            dl_cmd.extend(["--max-filesize", active_limits.max_filesize])
        dl_cmd.extend(["--", safe_url])

        def on_dl_stdout(raw_line: str) -> None:
            stripped = raw_line.strip()
            meta = _parse_yt_dlp_meta_line(stripped)
            if meta is not None:
                record_conversion_log(f"[yt-dlp WAV] '{track.title[:60]}' -> {meta}")
                return
            parsed = _parse_yt_dlp_progress_line(stripped)
            if parsed is not None:
                dl_ratio, detail = parsed
                emit("Downloading", 0.05 + dl_ratio * 0.60, detail)

        return_code, stderr_output = _run_streaming_process(
            dl_cmd,
            cwd=tmp_path,
            on_stdout_line=on_dl_stdout,
            cancel_event=cancel_event,
        )
        if return_code != 0:
            err_lines = [ln.strip() for ln in stderr_output.splitlines() if ln.strip()]
            err_summary = err_lines[-1] if err_lines else f"yt-dlp exited with code {return_code}"
            record_last_tool_error("yt-dlp", "\n".join(err_lines[-6:]) or err_summary)
            raise RuntimeError(err_summary)

        candidates = [
            p
            for p in tmp_path.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl"))
        ]
        if not candidates:
            msg = "No audio stream downloaded (video may be a live stream, filtered out, or exceed max filesize)."
            record_last_tool_error("yt-dlp", msg)
            raise RuntimeError(msg)
        downloaded_file = candidates[0]

        if cancel_event and cancel_event.is_set():
            raise ConversionCancelled("Cancelled after download.")

        stem = sanitize_filename(track.title, max_length=120)
        if start_sec is not None or end_sec is not None:
            s_tag = format_duration(start_sec or 0.0).replace(":", "-")
            e_tag = format_duration(end_sec).replace(":", "-") if end_sec is not None else "end"
            stem = sanitize_filename(f"{stem} [{s_tag}_to_{e_tag}]", max_length=150)

        sr_khz = (
            settings.sample_rate // 1000
            if settings.sample_rate % 1000 == 0
            else settings.sample_rate / 1000
        )
        emit("Converting", 0.70, f"Encoding {settings.bit_depth} @ {sr_khz} kHz...", force=True)

        def on_ffmpeg_progress(ratio: float, detail: str) -> None:
            emit("Converting", 0.70 + ratio * 0.29, detail)

        # Stage WAV directly inside output_dir under a unique temporary name so final placement
        # is always a zero-copy O(1) same-filesystem atomic rename (no cross-volume copy I/O).
        output_dir.mkdir(parents=True, exist_ok=True)
        staged_wav = output_dir / f".youwav_tmp_{uuid.uuid4().hex}.wav"
        _verify_path_within_dir(output_dir, staged_wav)
        try:
            transcode_to_wav(
                input_path=downloaded_file,
                output_path=staged_wav,
                settings=settings,
                start_sec=start_sec,
                end_sec=end_sec,
                expected_duration=track.duration,
                progress_callback=on_ffmpeg_progress,
                cancel_event=cancel_event,
                ffmpeg_exe=str(tools.ffmpeg),
            )

            final_path = reserve_unique_output_path(output_dir, stem, ".wav")
            try:
                os.replace(str(staged_wav), str(final_path))
            except Exception:
                try:
                    final_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        finally:
            try:
                staged_wav.unlink(missing_ok=True)
            except OSError:
                pass

        if not final_path.is_file() or final_path.stat().st_size <= 44:
            msg = f"Expected WAV output was not created or is empty: {final_path.name}"
            record_last_tool_error("ffmpeg", msg)
            raise RuntimeError(msg)

        track.output_format = "wav"
        emit("Done", 1.0, final_path.name, force=True)
        return final_path


def convert_track_mp4(
    track: TrackItem,
    output_dir: Path,
    video_settings: VideoSettings,
    status_callback: Optional[Callable[[str, float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    bin_dir: Optional[Path] = None,
    limits: Optional[ConversionLimits] = None,
) -> Path:
    """Download best matching video+audio stream and produce a compatible MP4 file.

    Prefers native H.264 + AAC streams so FFmpeg can fast-remux without CPU re-encoding.
    Uses --download-sections for trimmed clips when supported, falling back cleanly to
    local input-side seeking (-ss before -i) if needed.
    """
    if cancel_event and cancel_event.is_set():
        raise ConversionCancelled("Cancelled before starting.")

    active_limits = limits or ConversionLimits()
    safe_url = validate_url(track.url)
    tools = resolve_tool_paths(bin_dir)
    base_cmd = build_yt_dlp_base_args(tools)
    start_sec, end_sec = validate_trim_range(track.trim_start, track.trim_end, track.duration)
    has_trim = (start_sec is not None and start_sec > 0) or (end_sec is not None)

    est_bytes = estimate_mp4_bytes(track.duration, video_settings, start_sec, end_sec)
    check_sufficient_disk_space(
        output_dir, est_bytes, headroom_bytes=active_limits.min_free_disk_headroom_bytes
    )

    last_emit_status = ""
    last_emit_ts = 0.0

    def emit(status: str, progress: float, detail: str = "", *, force: bool = False) -> None:
        nonlocal last_emit_status, last_emit_ts
        if not status_callback:
            return
        now = time.monotonic()
        if (
            not force
            and status == last_emit_status
            and progress < 1.0
            and (now - last_emit_ts) < MIN_PROGRESS_INTERVAL_S
        ):
            return
        last_emit_status = status
        last_emit_ts = now
        status_callback(status, progress, detail)

    emit("Downloading", 0.02, f"Fetching {video_settings.resolution} video...", force=True)

    fmt_selector = build_mp4_format_selector(video_settings)
    fmt_sort = build_mp4_format_sort(video_settings)

    with tempfile.TemporaryDirectory(prefix="yt2mp4_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        out_template = str(tmp_path / "source.%(ext)s")

        def _build_dl_cmd(*, use_sections: bool) -> list[str]:
            cmd = [
                *base_cmd,
                "-f",
                fmt_selector,
            ]
            if fmt_sort:
                cmd.extend(["-S", fmt_sort])
            cmd.extend(
                [
                    "--merge-output-format",
                    "mp4",
                    "--no-playlist",
                    "--no-warnings",
                    "--no-cache-dir",
                    "--concurrent-fragments",
                    "4",
                    "--socket-timeout",
                    "15",
                    "--retries",
                    "3",
                    "--fragment-retries",
                    "3",
                    "--print",
                    STREAM_META_PRINT_TEMPLATE,
                    "--newline",
                    "--progress",
                    "--progress-template",
                    f"download:{PROGRESS_PREFIX}%(progress._percent_str)s|%(progress._speed_str)s",
                    "-o",
                    out_template,
                ]
            )
            if use_sections:
                s_val = f"{start_sec or 0.0:.3f}"
                e_val = f"{end_sec:.3f}" if end_sec is not None else "inf"
                cmd.extend(["--download-sections", f"*{s_val}-{e_val}"])
            if not active_limits.allow_live_streams:
                cmd.extend(["--match-filter", "!is_live & !is_upcoming"])
            if active_limits.max_filesize:
                cmd.extend(["--max-filesize", active_limits.max_filesize])
            cmd.extend(["--", safe_url])
            return cmd

        def on_dl_stdout(raw_line: str) -> None:
            stripped = raw_line.strip()
            meta = _parse_yt_dlp_meta_line(stripped)
            if meta is not None:
                record_conversion_log(
                    f"[yt-dlp MP4 {video_settings.resolution}] '{track.title[:60]}' -> {meta}"
                )
                return
            parsed = _parse_yt_dlp_progress_line(stripped)
            if parsed is not None:
                dl_ratio, detail = parsed
                emit("Downloading", 0.05 + dl_ratio * 0.60, detail)

        def _find_downloaded() -> Optional[Path]:
            files = [
                p
                for p in tmp_path.iterdir()
                if p.is_file() and not p.name.endswith((".part", ".ytdl"))
            ]
            if not files:
                return None
            # Prefer merged .mp4 if present, else largest media file
            mp4s = [p for p in files if p.suffix.lower() == ".mp4"]
            pool = mp4s or files
            return max(pool, key=lambda p: p.stat().st_size)

        trimmed_during_download = False
        downloaded_file: Optional[Path] = None
        last_rc = 0
        last_stderr = ""

        if has_trim:
            last_rc, last_stderr = _run_streaming_process(
                _build_dl_cmd(use_sections=True),
                cwd=tmp_path,
                on_stdout_line=on_dl_stdout,
                cancel_event=cancel_event,
            )
            if last_rc == 0:
                downloaded_file = _find_downloaded()
                if downloaded_file is not None and downloaded_file.stat().st_size > 256:
                    trimmed_during_download = True
                else:
                    downloaded_file = None

            if downloaded_file is None and not (cancel_event and cancel_event.is_set()):
                # Fallback to full download + local input-side seek trim
                for leftover in list(tmp_path.iterdir()):
                    if leftover.is_file():
                        try:
                            leftover.unlink(missing_ok=True)
                        except OSError:
                            pass

        if downloaded_file is None:
            last_rc, last_stderr = _run_streaming_process(
                _build_dl_cmd(use_sections=False),
                cwd=tmp_path,
                on_stdout_line=on_dl_stdout,
                cancel_event=cancel_event,
            )
            if last_rc != 0:
                err_lines = [ln.strip() for ln in last_stderr.splitlines() if ln.strip()]
                err_summary = err_lines[-1] if err_lines else f"yt-dlp exited with code {last_rc}"
                record_last_tool_error("yt-dlp", "\n".join(err_lines[-6:]) or err_summary)
                raise RuntimeError(err_summary)
            downloaded_file = _find_downloaded()

        if downloaded_file is None:
            msg = "No video stream downloaded (video may be a live stream, filtered out, or exceed max filesize)."
            record_last_tool_error("yt-dlp", msg)
            raise RuntimeError(msg)

        if cancel_event and cancel_event.is_set():
            raise ConversionCancelled("Cancelled after download.")

        stem = sanitize_filename(track.title, max_length=120)
        if start_sec is not None or end_sec is not None:
            s_tag = format_duration(start_sec or 0.0).replace(":", "-")
            e_tag = format_duration(end_sec).replace(":", "-") if end_sec is not None else "end"
            stem = sanitize_filename(f"{stem} [{s_tag}_to_{e_tag}]", max_length=150)

        emit(
            "Converting",
            0.70,
            f"Preparing MP4 ({video_settings.video_codec})...",
            force=True,
        )

        def on_ffmpeg_progress(ratio: float, detail: str) -> None:
            emit("Converting", 0.70 + ratio * 0.29, detail)

        output_dir.mkdir(parents=True, exist_ok=True)
        staged_mp4 = output_dir / f".youwav_tmp_{uuid.uuid4().hex}.mp4"
        _verify_path_within_dir(output_dir, staged_mp4)
        try:
            transcode_to_mp4(
                input_path=downloaded_file,
                output_path=staged_mp4,
                video_settings=video_settings,
                start_sec=None if trimmed_during_download else start_sec,
                end_sec=None if trimmed_during_download else end_sec,
                expected_duration=(
                    max(0.1, (end_sec or track.duration or 1.0) - (start_sec or 0.0))
                    if trimmed_during_download
                    else track.duration
                ),
                progress_callback=on_ffmpeg_progress,
                cancel_event=cancel_event,
                ffmpeg_exe=str(tools.ffmpeg),
            )

            final_path = reserve_unique_output_path(output_dir, stem, ".mp4")
            try:
                os.replace(str(staged_mp4), str(final_path))
            except Exception:
                try:
                    final_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
        finally:
            try:
                staged_mp4.unlink(missing_ok=True)
            except OSError:
                pass

        if not final_path.is_file() or final_path.stat().st_size <= 256:
            msg = f"Expected MP4 output was not created or is empty: {final_path.name}"
            record_last_tool_error("ffmpeg", msg)
            raise RuntimeError(msg)

        track.output_format = "mp4"
        emit("Done", 1.0, final_path.name, force=True)
        return final_path
