"""Reproducible performance benchmark harness for YouWav.

Measures:
  1. Metadata / playlist extraction time (single video & multi-URL batch)
  2. Download phase duration (live YouTube when --live is passed, or local I/O simulation)
  3. WAV conversion & trim duration (full 5-min track + 30s trim near end of 5-min track)
  4. Multi-track queue end-to-end wall-clock time & UI callback rate
  5. Peak RAM, CPU time, and Disk I/O counters (Windows Win32 API via ctypes)

Usage:
    python scripts/benchmark.py [--live] [--json-out path/to/results.json]
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import converter  # noqa: E402
from converter import (  # noqa: E402
    AudioSettings,
    TrackItem,
    convert_track,
    get_ffmpeg_exe,
    resolve_urls,
    transcode_to_wav,
)


# --- Windows Process Resource Counters (zero external deps) ---


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


def get_process_metrics() -> dict[str, float]:
    """Return current process RAM (MB), peak RAM (MB), CPU time (s), and disk I/O (MB)."""
    cpu_s = time.process_time()
    peak_ram_mb = 0.0
    cur_ram_mb = 0.0
    read_mb = 0.0
    write_mb = 0.0

    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
            ctypes.c_ulong,
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        kernel32.GetProcessIoCounters.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_IO_COUNTERS),
        ]
        kernel32.GetProcessIoCounters.restype = ctypes.c_int

        handle = kernel32.GetCurrentProcess()
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            peak_ram_mb = pmc.PeakWorkingSetSize / (1024 * 1024)
            cur_ram_mb = pmc.WorkingSetSize / (1024 * 1024)
        io = _IO_COUNTERS()
        if kernel32.GetProcessIoCounters(handle, ctypes.byref(io)):
            read_mb = io.ReadTransferCount / (1024 * 1024)
            write_mb = io.WriteTransferCount / (1024 * 1024)

    return {
        "cpu_s": round(cpu_s, 4),
        "ram_mb": round(cur_ram_mb, 2),
        "peak_ram_mb": round(peak_ram_mb, 2),
        "io_read_mb": round(read_mb, 2),
        "io_write_mb": round(write_mb, 2),
    }


def generate_test_opus(ffmpeg_exe: str, out_path: Path, duration_sec: int) -> None:
    """Generate a realistic stereo 128 kbps Opus-in-WebM audio file (same as YouTube bestaudio)."""
    subprocess.run(
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={duration_sec}",
            "-ac",
            "2",
            "-c:a",
            "libopus",
            "-b:a",
            "128k",
            str(out_path),
        ],
        check=True,
    )


def bench_multi_url_extraction(n_urls: int = 4, simulated_net_s: float = 0.35) -> dict[str, Any]:
    """Measure resolve_urls() wall-clock time on N pasted URLs with realistic per-URL latency."""
    urls = [f"https://www.youtube.com/watch?v=bench{i:06d}" for i in range(n_urls)]

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        time.sleep(simulated_net_s)
        vid_url = cmd[-1]
        payload = {
            "webpage_url": vid_url,
            "title": f"Benchmark Track {vid_url[-6:]}",
            "channel": "Benchmark Channel",
            "duration": 240,
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    t0 = time.perf_counter()
    with mock.patch("converter.subprocess.run", side_effect=fake_run):
        tracks, warnings = resolve_urls(urls, expand_playlists=False)
    elapsed = time.perf_counter() - t0
    return {
        "n_urls": n_urls,
        "tracks_resolved": len(tracks),
        "warnings": len(warnings),
        "wall_s": round(elapsed, 4),
    }


def bench_transcode_full_and_trim(ffmpeg_exe: str, tmp_dir: Path) -> dict[str, Any]:
    """Measure full 5-min WAV transcode vs 30s trim near end (4:20-4:50) of a 5-min Opus file."""
    src_5m = tmp_dir / "sample_5min.webm"
    generate_test_opus(ffmpeg_exe, src_5m, duration_sec=300)
    settings = AudioSettings(sample_rate=48000, bit_depth="24-bit PCM")

    # 1. Full 5-minute transcode
    full_out = tmp_dir / "full_5min.wav"
    cb_full = 0

    def on_full(_r: float, _d: str) -> None:
        nonlocal cb_full
        cb_full += 1

    m0 = get_process_metrics()
    t0 = time.perf_counter()
    transcode_to_wav(
        src_5m,
        full_out,
        settings,
        expected_duration=300.0,
        progress_callback=on_full,
        ffmpeg_exe=ffmpeg_exe,
    )
    full_wall = time.perf_counter() - t0
    m1 = get_process_metrics()
    full_size_mb = full_out.stat().st_size / (1024 * 1024)
    full_out.unlink(missing_ok=True)

    # 2. Trimmed 30s clip near end of 5-min file (260s -> 290s)
    trim_out = tmp_dir / "trim_30s.wav"
    cb_trim = 0

    def on_trim(_r: float, _d: str) -> None:
        nonlocal cb_trim
        cb_trim += 1

    t1 = time.perf_counter()
    transcode_to_wav(
        src_5m,
        trim_out,
        settings,
        start_sec=260.0,
        end_sec=290.0,
        expected_duration=300.0,
        progress_callback=on_trim,
        ffmpeg_exe=ffmpeg_exe,
    )
    trim_wall = time.perf_counter() - t1
    trim_size_mb = trim_out.stat().st_size / (1024 * 1024)
    trim_out.unlink(missing_ok=True)

    return {
        "full_5min_wall_s": round(full_wall, 4),
        "full_5min_size_mb": round(full_size_mb, 2),
        "full_5min_callbacks": cb_full,
        "trim_30s_at_4m20_wall_s": round(trim_wall, 4),
        "trim_30s_size_mb": round(trim_size_mb, 2),
        "trim_30s_callbacks": cb_trim,
        "cpu_delta_s": round(m1["cpu_s"] - m0["cpu_s"], 4),
    }


def bench_queue_end_to_end(
    ffmpeg_exe: str,
    tmp_dir: Path,
    n_tracks: int = 4,
    simulated_dl_s: float = 0.40,
) -> dict[str, Any]:
    """Measure multi-track queue end-to-end wall-clock, disk staging I/O, and callback volume.

    Simulates yt-dlp writing a 2-minute Opus file with realistic download latency, then runs
    the real convert_track() transcode + staging path using current queue execution settings.
    """
    src_2m = tmp_dir / "sample_2min.webm"
    generate_test_opus(ffmpeg_exe, src_2m, duration_sec=120)
    out_dir = tmp_dir / "queue_out"
    out_dir.mkdir(exist_ok=True)
    settings = AudioSettings(sample_rate=48000, bit_depth="24-bit PCM")

    tracks = [
        TrackItem(
            url=f"https://www.youtube.com/watch?v=qtrack{i:05d}",
            title=f"Queue Track {i + 1}",
            duration=120.0,
        )
        for i in range(n_tracks)
    ]

    orig_streaming = converter._run_streaming_process

    def fake_streaming(
        cmd: list[str],
        *,
        cwd: Path,
        on_stdout_line: Any = None,
        cancel_event: Any = None,
    ) -> tuple[int, str]:
        exe_name = Path(cmd[0]).name.lower()
        if "yt-dlp" in exe_name:
            # Simulate realistic chunked download progress
            steps = 20
            for s in range(1, steps + 1):
                time.sleep(simulated_dl_s / steps)
                if on_stdout_line:
                    on_stdout_line(f"YT2WAV_PROG:{s * 5:.1f}%|2.4MiB/s\n")
            shutil.copyfile(src_2m, cwd / "source.webm")
            return 0, ""
        return orig_streaming(
            cmd,
            cwd=cwd,
            on_stdout_line=on_stdout_line,
            cancel_event=cancel_event,
        )

    callbacks = 0
    cb_lock = threading.Lock()

    def on_status(_st: str, _prog: float, _det: str) -> None:
        nonlocal callbacks
        with cb_lock:
            callbacks += 1

    # Detect whether converter exposes queue concurrency helper or default workers
    workers = getattr(converter.ConversionLimits(), "max_workers", 1)

    m0 = get_process_metrics()
    t0 = time.perf_counter()
    with mock.patch("converter._run_streaming_process", side_effect=fake_streaming):
        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [
                    pool.submit(
                        convert_track,
                        t,
                        out_dir,
                        settings,
                        on_status,
                    )
                    for t in tracks
                ]
                outputs = [f.result() for f in futs]
        else:
            outputs = [
                convert_track(t, out_dir, settings, on_status)
                for t in tracks
            ]
    wall_s = time.perf_counter() - t0
    m1 = get_process_metrics()

    total_out_mb = sum(p.stat().st_size for p in outputs) / (1024 * 1024)
    for p in outputs:
        p.unlink(missing_ok=True)

    return {
        "n_tracks": n_tracks,
        "workers": workers,
        "wall_s": round(wall_s, 4),
        "total_wav_mb": round(total_out_mb, 2),
        "status_callbacks": callbacks,
        "io_write_delta_mb": round(m1["io_write_mb"] - m0["io_write_mb"], 2),
        "peak_ram_mb": m1["peak_ram_mb"],
    }


def bench_live_youtube(tmp_dir: Path) -> dict[str, Any]:
    """Live YouTube benchmark against short standard test clip (Me at the zoo, 19s)."""
    single_url = "https://www.youtube.com/watch?v=jNQXAC9IVRw"
    settings = AudioSettings(sample_rate=48000, bit_depth="24-bit PCM")
    out_dir = tmp_dir / "live_out"
    out_dir.mkdir(exist_ok=True)

    # 1. Single-video metadata extraction
    t0 = time.perf_counter()
    tracks, warnings = resolve_urls([single_url], expand_playlists=False)
    extract_s = time.perf_counter() - t0
    if not tracks:
        return {"error": f"Extraction failed: {warnings}", "extract_single_s": round(extract_s, 3)}

    track = tracks[0]
    phase_times: dict[str, float] = {}

    def on_status(status: str, progress: float, _detail: str) -> None:
        now = time.perf_counter()
        if status == "Downloading" and "dl_start" not in phase_times:
            phase_times["dl_start"] = now
        elif status == "Converting" and "conv_start" not in phase_times:
            phase_times["conv_start"] = now
        elif status == "Done":
            phase_times["done"] = now

    t_e2e = time.perf_counter()
    out_wav = convert_track(track, out_dir, settings, status_callback=on_status)
    e2e_s = time.perf_counter() - t_e2e

    dl_s = phase_times.get("conv_start", t_e2e + e2e_s) - phase_times.get("dl_start", t_e2e)
    conv_s = phase_times.get("done", t_e2e + e2e_s) - phase_times.get("conv_start", t_e2e + e2e_s)
    size_mb = out_wav.stat().st_size / (1024 * 1024)
    out_wav.unlink(missing_ok=True)

    return {
        "video": track.title,
        "duration_s": track.duration,
        "extract_single_s": round(extract_s, 3),
        "download_s": round(dl_s, 3),
        "convert_s": round(conv_s, 3),
        "end_to_end_s": round(e2e_s, 3),
        "wav_size_mb": round(size_mb, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="YouWav reproducible performance benchmark")
    parser.add_argument("--live", action="store_true", help="Include live YouTube download/extract test")
    parser.add_argument("--json-out", type=str, default="", help="Optional path to write JSON results")
    args = parser.parse_args()

    ffmpeg_exe = get_ffmpeg_exe()
    results: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="youwav_bench_") as tmp:
        tmp_dir = Path(tmp)
        results["multi_url_extraction"] = bench_multi_url_extraction()
        results["transcode_and_trim"] = bench_transcode_full_and_trim(ffmpeg_exe, tmp_dir)
        results["queue_end_to_end"] = bench_queue_end_to_end(ffmpeg_exe, tmp_dir)
        if args.live:
            results["live_youtube"] = bench_live_youtube(tmp_dir)
        results["process_totals"] = get_process_metrics()

    text = json.dumps(results, indent=2)
    print(text)
    if args.json_out:
        Path(args.json_out).write_text(text + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
