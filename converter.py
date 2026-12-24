"""Core YouTube-to-WAV extraction and FFmpeg transcoding engine.

Uses bundled binaries from the local ``bin/`` directory (``yt-dlp.exe``,
``deno.exe``, and ``ffmpeg.exe``) via explicit file paths without relying on
system PATH.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from version import APP_NAME, APP_VERSION


SAMPLE_RATES = {
    "44.1 kHz (CD)": 44100,
    "48 kHz (Studio)": 48000,
    "96 kHz (Hi-Res)": 96000,
}

BIT_DEPTHS = {
    "16-bit PCM": "pcm_s16le",
    "24-bit PCM": "pcm_s24le",
    "32-bit Float": "pcm_f32le",
}

CHANNELS = {
    "Stereo (2 ch)": 2,
    "Mono (1 ch)": 1,
}

WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

PROGRESS_PREFIX = "YT2WAV_PROG:"


class ConversionCancelled(Exception):
    """Raised when a download or FFmpeg conversion is cancelled by the user."""


class MissingBinaryError(FileNotFoundError):
    """Raised when a required bundled binary is missing from bin/."""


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

    def to_report_text(self) -> str:
        lines = [
            f"{self.app_name} v{self.app_version}",
            f"Install Dir : {self.install_dir}",
            f"Bin Dir     : {self.bin_dir} ({'Writable' if self.bin_writable else 'Read-only'})",
            f"Packaged    : {'Yes (frozen exe)' if self.frozen else 'No (source/dev)'}",
            "",
            "Bundled Tools:",
            f"  yt-dlp : {self.yt_dlp.version} [{self.yt_dlp.path}]",
            f"  deno   : {self.deno.version} [{self.deno.path}]",
            f"  ffmpeg : {self.ffmpeg.version} [{self.ffmpeg.path}]",
        ]
        return "\n".join(lines)


@dataclass(frozen=True)
class AudioSettings:
    sample_rate: int = 44100
    bit_depth: str = "16-bit PCM"
    channels: int = 2

    @property
    def ffmpeg_codec(self) -> str:
        if self.bit_depth not in BIT_DEPTHS:
            raise ValueError(f"Unsupported bit depth: {self.bit_depth}")
        return BIT_DEPTHS[self.bit_depth]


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
    error: Optional[str] = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])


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
    target_bin = bin_dir or get_bin_dir()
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
        return ToolStatus(name=name, path=exe_path, exists=False, version="Missing")

    try:
        proc = subprocess.run(
            [str(exe_path), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_subprocess_creationflags(),
        )
        raw = (proc.stdout or proc.stderr or "").strip()
        first_line = raw.splitlines()[0].strip() if raw else "Unknown"
        if name == "ffmpeg" and first_line.lower().startswith("ffmpeg version "):
            # Condense e.g. "ffmpeg version N-12345-... Copyright ..." -> "N-12345-..."
            parts = first_line.split()
            if len(parts) >= 3:
                first_line = parts[2]
        elif name == "deno" and first_line.lower().startswith("deno "):
            first_line = first_line.split()[1]
        return ToolStatus(name=name, path=exe_path, exists=True, version=first_line)
    except Exception as exc:
        return ToolStatus(name=name, path=exe_path, exists=True, version=f"Error ({exc})")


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
        yt_dlp=probe_tool_version("yt-dlp", tools.yt_dlp, ["--version"]),
        deno=probe_tool_version("deno", tools.deno, ["--version"]),
        ffmpeg=probe_tool_version("ffmpeg", tools.ffmpeg, ["-version"]),
    )


def update_yt_dlp(bin_dir: Optional[Path] = None) -> tuple[bool, str]:
    """Run in-app self-update on bundled bin/yt-dlp.exe via ``yt-dlp -U``."""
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
            [str(yt_dlp_exe), "-U"],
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
        if proc.returncode == 0:
            return True, output or "yt-dlp update check completed."
        return False, output or f"yt-dlp exited with code {proc.returncode}."
    except Exception as exc:
        return False, f"Failed to run yt-dlp update: {exc}"


def read_bundled_doc(filename: str) -> str:
    """Read a bundled documentation/license file (e.g. LICENSE, THIRD_PARTY_NOTICES.md)."""
    base = get_app_base_dir()
    for candidate in (base / filename, base / "_internal" / filename):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8", errors="replace")
    return f"{filename} not found in {base}."


def parse_timestamp(value: str) -> Optional[float]:
    """Parse a timestamp string ('SS', 'MM:SS', 'HH:MM:SS', optional decimals) into seconds.

    Returns None for empty/whitespace-only input. Raises ValueError for invalid formats.
    """
    cleaned = value.strip()
    if not cleaned:
        return None

    parts = cleaned.split(":")
    if len(parts) > 3:
        raise ValueError(f"Invalid timestamp '{value}'. Use SS, MM:SS, or HH:MM:SS.")

    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(
            f"Invalid timestamp '{value}'. Use numbers in SS, MM:SS, or HH:MM:SS format."
        ) from exc

    if any(n < 0 for n in nums):
        raise ValueError(f"Timestamp '{value}' cannot be negative.")

    if len(parts) == 1:
        return nums[0]

    if len(parts) == 2:
        minutes, seconds = nums
        if not minutes.is_integer() or seconds >= 60:
            raise ValueError(
                f"Invalid timestamp '{value}'. Seconds must be < 60 in MM:SS format."
            )
        return minutes * 60 + seconds

    hours, minutes, seconds = nums
    if not hours.is_integer() or not minutes.is_integer() or minutes >= 60 or seconds >= 60:
        raise ValueError(
            f"Invalid timestamp '{value}'. Minutes and seconds must be < 60 in HH:MM:SS format."
        )
    return hours * 3600 + minutes * 60 + seconds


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
    if seconds is None or seconds < 0:
        return "--:--"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def sanitize_filename(name: str, max_length: int = 160) -> str:
    """Sanitize a string into a safe Windows/cross-platform filename stem."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = "untitled"
    if cleaned.upper() in WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned[:max_length].rstrip(" .") or "untitled"


def unique_output_path(output_dir: Path, stem: str, suffix: str = ".wav") -> Path:
    """Return a non-colliding file path in output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    candidate = output_dir / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate
    counter = 1
    while True:
        candidate = output_dir / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def extract_urls_from_text(raw_text: str) -> list[str]:
    """Extract cleaned URLs from multi-line or space-separated text."""
    urls: list[str] = []
    seen: set[str] = set()
    for line in raw_text.splitlines():
        for token in line.strip().split():
            token = token.strip()
            if not token:
                continue
            if token.startswith(("http://", "https://")) and token not in seen:
                seen.add(token)
                urls.append(token)
    return urls


def build_yt_dlp_base_args(tools: ToolPaths) -> list[str]:
    """Build common yt-dlp CLI arguments using explicit bundled binary paths."""
    yt_dlp_exe = require_tool(tools.yt_dlp, "yt-dlp")
    deno_exe = require_tool(tools.deno, "deno")
    ffmpeg_exe = require_tool(tools.ffmpeg, "ffmpeg")
    return [
        str(yt_dlp_exe),
        "--no-js-runtimes",
        "--js-runtimes",
        f"deno:{deno_exe}",
        "--ffmpeg-location",
        str(ffmpeg_exe),
    ]


def resolve_urls(
    urls: list[str],
    expand_playlists: bool = True,
    default_trim_start: str = "",
    default_trim_end: str = "",
    bin_dir: Optional[Path] = None,
) -> tuple[list[TrackItem], list[str]]:
    """Resolve one or more YouTube video/playlist URLs into TrackItem entries.

    Invokes bundled ``bin/yt-dlp.exe`` with explicit ``deno.exe`` and ``ffmpeg.exe`` paths.
    Returns ``(tracks, warnings)``.
    """
    tracks: list[TrackItem] = []
    warnings: list[str] = []

    try:
        tools = resolve_tool_paths(bin_dir)
        base_cmd = build_yt_dlp_base_args(tools)
    except MissingBinaryError as exc:
        return [], [str(exc)]

    for url in urls:
        cmd = [
            *base_cmd,
            "--dump-single-json",
            "--no-warnings",
            "--ignore-errors",
            "--skip-download",
        ]
        if expand_playlists:
            cmd.append("--flat-playlist")
        else:
            cmd.append("--no-playlist")
        cmd.append(url)

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                creationflags=_subprocess_creationflags(),
            )
        except Exception as exc:
            warnings.append(f"Could not read {url}: {exc}")
            continue

        stdout = (proc.stdout or "").strip()
        if not stdout:
            err_detail = (proc.stderr or "").strip().splitlines()
            reason = err_detail[-1] if err_detail else f"exit code {proc.returncode}"
            warnings.append(f"Could not read {url}: {reason}")
            continue

        try:
            info = json.loads(stdout)
        except json.JSONDecodeError as exc:
            warnings.append(f"Invalid metadata returned for {url}: {exc}")
            continue

        if not info:
            warnings.append(f"No video information found for {url}.")
            continue

        if info.get("_type") == "playlist" or "entries" in info:
            entries = list(info.get("entries") or [])
            if not entries:
                warnings.append(f"Playlist appears empty: {url}")
                continue
            for entry in entries:
                if not entry:
                    continue
                entry_url = entry.get("webpage_url") or entry.get("url")
                if entry_url and not entry_url.startswith(("http://", "https://")):
                    entry_id = entry.get("id") or entry_url
                    entry_url = f"https://www.youtube.com/watch?v={entry_id}"
                if not entry_url:
                    continue
                tracks.append(
                    TrackItem(
                        url=entry_url,
                        title=entry.get("title") or "Untitled Video",
                        channel=entry.get("channel") or entry.get("uploader") or "",
                        duration=entry.get("duration"),
                        trim_start=default_trim_start,
                        trim_end=default_trim_end,
                    )
                )
        else:
            video_url = info.get("webpage_url") or url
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


def build_ffmpeg_wav_command(
    ffmpeg_exe: str,
    input_path: Path,
    output_path: Path,
    settings: AudioSettings,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
) -> list[str]:
    """Construct an FFmpeg command that decodes input audio to uncompressed PCM WAV."""
    cmd = [ffmpeg_exe, "-y", "-hide_banner", "-loglevel", "error", "-i", str(input_path)]

    # Placing -ss and -to after -i gives sample-accurate trimming on local audio files.
    if start_sec is not None:
        cmd.extend(["-ss", f"{start_sec:.3f}"])
    if end_sec is not None:
        cmd.extend(["-to", f"{end_sec:.3f}"])

    cmd.extend(
        [
            "-vn",
            "-acodec",
            settings.ffmpeg_codec,
            "-ar",
            str(settings.sample_rate),
            "-ac",
            str(settings.channels),
            "-progress",
            "pipe:1",
            "-nostats",
            str(output_path),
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
    ffmpeg = ffmpeg_exe or get_ffmpeg_exe(bin_dir)
    cmd = build_ffmpeg_wav_command(
        ffmpeg_exe=ffmpeg,
        input_path=input_path,
        output_path=output_path,
        settings=settings,
        start_sec=start_sec,
        end_sec=end_sec,
    )

    target_duration = expected_duration
    if start_sec is not None or end_sec is not None:
        eff_start = start_sec or 0.0
        if end_sec is not None:
            target_duration = max(0.1, end_sec - eff_start)
        elif expected_duration is not None:
            target_duration = max(0.1, expected_duration - eff_start)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_subprocess_creationflags(),
    )

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if cancel_event and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise ConversionCancelled("Conversion cancelled by user.")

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

        stderr_output = proc.stderr.read() if proc.stderr else ""
        return_code = proc.wait()

        if cancel_event and cancel_event.is_set():
            raise ConversionCancelled("Conversion cancelled by user.")

        if return_code != 0:
            raise RuntimeError(f"FFmpeg failed (exit {return_code}): {stderr_output.strip()}")

        if not output_path.exists() or output_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg completed but produced an empty WAV file.")

        return output_path
    except Exception:
        if output_path.exists():
            try:
                output_path.unlink()
            except OSError:
                pass
        raise
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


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
    speed_clean = speed_str.strip()
    if speed_clean and speed_clean.upper() not in ("N/A", "NA", "UNKNOWN"):
        detail = f"Downloading {int(pct)}% • {speed_clean}"
    else:
        detail = f"Downloading {int(pct)}%"
    return pct / 100.0, detail


def convert_track(
    track: TrackItem,
    output_dir: Path,
    settings: AudioSettings,
    status_callback: Optional[Callable[[str, float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    bin_dir: Optional[Path] = None,
) -> Path:
    """Download best audio stream using bundled yt-dlp.exe + deno.exe and convert via ffmpeg.exe.

    status_callback receives (status_label, overall_progress_0_to_1, detail_text).
    """
    if cancel_event and cancel_event.is_set():
        raise ConversionCancelled("Cancelled before starting.")

    tools = resolve_tool_paths(bin_dir)
    base_cmd = build_yt_dlp_base_args(tools)
    start_sec, end_sec = validate_trim_range(track.trim_start, track.trim_end, track.duration)

    def emit(status: str, progress: float, detail: str = "") -> None:
        if status_callback:
            status_callback(status, progress, detail)

    emit("Downloading", 0.02, "Fetching best audio stream...")

    with tempfile.TemporaryDirectory(prefix="yt2wav_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        out_template = str(tmp_path / "source.%(ext)s")

        dl_cmd = [
            *base_cmd,
            "-f",
            "bestaudio/best",
            "--no-playlist",
            "--no-warnings",
            "--newline",
            "--progress",
            "--progress-template",
            f"download:{PROGRESS_PREFIX}%(progress._percent_str)s|%(progress._speed_str)s",
            "-o",
            out_template,
            track.url,
        ]

        proc = subprocess.Popen(
            dl_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_subprocess_creationflags(),
        )

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if cancel_event and cancel_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    raise ConversionCancelled("Download cancelled by user.")

                line = raw_line.strip()
                parsed = _parse_yt_dlp_progress_line(line)
                if parsed is not None:
                    dl_ratio, detail = parsed
                    emit("Downloading", 0.05 + dl_ratio * 0.60, detail)

            stderr_output = proc.stderr.read() if proc.stderr else ""
            return_code = proc.wait()

            if cancel_event and cancel_event.is_set():
                raise ConversionCancelled("Download cancelled by user.")

            if return_code != 0:
                err_lines = [ln.strip() for ln in stderr_output.splitlines() if ln.strip()]
                err_summary = err_lines[-1] if err_lines else f"yt-dlp exited with code {return_code}"
                raise RuntimeError(err_summary)
        finally:
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        candidates = [
            p
            for p in tmp_path.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl"))
        ]
        if not candidates:
            raise RuntimeError("Downloaded audio file could not be located.")
        downloaded_file = candidates[0]

        if cancel_event and cancel_event.is_set():
            raise ConversionCancelled("Cancelled after download.")

        stem = sanitize_filename(track.title)
        if start_sec is not None or end_sec is not None:
            s_tag = format_duration(start_sec or 0.0).replace(":", "-")
            e_tag = format_duration(end_sec).replace(":", "-") if end_sec is not None else "end"
            stem = f"{stem} [{s_tag}_to_{e_tag}]"

        final_path = unique_output_path(output_dir, stem, ".wav")
        sr_khz = (
            settings.sample_rate // 1000
            if settings.sample_rate % 1000 == 0
            else settings.sample_rate / 1000
        )
        emit("Converting", 0.70, f"Encoding {settings.bit_depth} @ {sr_khz} kHz...")

        def on_ffmpeg_progress(ratio: float, detail: str) -> None:
            emit("Converting", 0.70 + ratio * 0.29, detail)

        transcode_to_wav(
            input_path=downloaded_file,
            output_path=final_path,
            settings=settings,
            start_sec=start_sec,
            end_sec=end_sec,
            expected_duration=track.duration,
            progress_callback=on_ffmpeg_progress,
            cancel_event=cancel_event,
            ffmpeg_exe=str(tools.ffmpeg),
        )

        emit("Done", 1.0, final_path.name)
        return final_path
