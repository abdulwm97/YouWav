"""Security regression tests for YouWav hardening fixes (C-1, H-1..H-4, M-1..M-5, L-1..L-4)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from unittest import mock

import pytest

import app
import converter
from scripts import build as build_script
from scripts import fetch_binaries

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# --- C-1 & M-5: Pinned binaries, SHA-256 verification, HTTPS & zip safety ---


def test_locked_binaries_match_sha256() -> None:
    verified = fetch_binaries.verify_locked_binaries(bin_dir=PROJECT_ROOT / "bin")
    assert set(verified.keys()) == {"yt-dlp", "deno", "ffmpeg"}


def test_verify_locked_binaries_detects_tampering(tmp_path: Path) -> None:
    lock = fetch_binaries.load_binary_lock()
    for entry in lock.values():
        (tmp_path / entry["filename"]).write_bytes(b"tampered-bytes")
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        fetch_binaries.verify_locked_binaries(bin_dir=tmp_path)


def test_download_rejects_non_https(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="non-HTTPS"):
        fetch_binaries.download_and_verify(
            "http://example.com/yt-dlp.exe",
            tmp_path / "yt-dlp.exe",
            "0" * 64,
            max_bytes=1024,
        )


def test_zip_extraction_rejects_symlink_and_oversized_and_bad_hash(tmp_path: Path) -> None:
    # 1. Symlink entry in zip is ignored -> raises not found
    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("deno.exe")
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, "/etc/passwd")
    with pytest.raises(RuntimeError, match="Could not find regular file"):
        fetch_binaries.extract_member_from_zip(
            sym_zip, "deno.exe", tmp_path / "deno.exe", expected_sha256="0" * 64, max_bytes=1024
        )

    # 2. Oversized member rejected (zip bomb protection)
    big_zip = tmp_path / "big.zip"
    payload = b"A" * 2048
    with zipfile.ZipFile(big_zip, "w") as zf:
        zf.writestr("pkg/bin/ffmpeg.exe", payload)
    with pytest.raises(RuntimeError, match="exceeds max allowed size"):
        fetch_binaries.extract_member_from_zip(
            big_zip,
            "bin/ffmpeg.exe",
            tmp_path / "ffmpeg.exe",
            expected_sha256=hashlib.sha256(payload).hexdigest(),
            max_bytes=1024,
        )

    # 3. Bad hash rejected and leaves no temp/target file behind
    out_exe = tmp_path / "ffmpeg.exe"
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        fetch_binaries.extract_member_from_zip(
            big_zip,
            "bin/ffmpeg.exe",
            out_exe,
            expected_sha256="f" * 64,
            max_bytes=4096,
        )
    assert not out_exe.exists()
    assert not (tmp_path / "ffmpeg.exe.extract.tmp").exists()

    # 4. Valid member extracts atomically and matches SHA-256
    fetch_binaries.extract_member_from_zip(
        big_zip,
        "bin/ffmpeg.exe",
        out_exe,
        expected_sha256=hashlib.sha256(payload).hexdigest(),
        max_bytes=4096,
    )
    assert out_exe.read_bytes() == payload


# --- H-1 & H-2: SemVer validation & GitHub Actions hardening ---


def test_build_validate_version_rejects_injection() -> None:
    assert build_script.validate_version("1.0.0") == "1.0.0"
    assert build_script.validate_version("2.3.4-rc.1") == "2.3.4-rc.1"
    for bad in ('1.0.0"; whoami', r"..\evil", "1.0.0\nimport os", "v1.0.0", "1.0"):
        with pytest.raises(ValueError):
            build_script.validate_version(bad)


def test_release_workflow_pins_actions_and_avoids_inline_expression_injection() -> None:
    wf = (PROJECT_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    # All `uses:` must be pinned to 40-char commit SHAs
    uses_refs = re.findall(r"uses:\s*([^\s#]+)", wf)
    assert len(uses_refs) >= 5
    for ref in uses_refs:
        assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", ref), f"Unpinned GitHub Action: {ref}"

    # No dangerous untrusted expressions interpolated directly inside `run:` shell commands
    assert '"${{ github.ref_name }}"' not in wf
    assert '"${{ inputs.version }}"' not in wf
    assert '--version "${{ steps.meta.outputs.version }}"' not in wf

    # Least-privilege permissions & hash-verified pip install
    assert "permissions:\n  contents: read" in wf
    assert "publish-release:" in wf
    assert "--require-hashes" in wf


# --- H-3: yt-dlp config hijacking & updater verification/rollback ---


def test_yt_dlp_base_args_ignore_config_and_cookies() -> None:
    tools = converter.resolve_tool_paths()
    args = converter.build_yt_dlp_base_args(tools)
    assert "--ignore-config" in args
    assert "--no-cookies-from-browser" in args
    assert "--ies" in args
    assert "default,-generic" in args
    assert "--no-js-runtimes" in args
    assert f"deno:{tools.deno}" in args


def test_update_yt_dlp_pins_repo_and_rolls_back_on_broken_binary(tmp_path: Path) -> None:
    yt_exe = tmp_path / "yt-dlp.exe"
    backup = tmp_path / "yt-dlp.exe.old"
    yt_exe.write_bytes(b"broken-new")
    backup.write_bytes(b"good-old")

    fake_update = subprocess.CompletedProcess(args=[], returncode=0, stdout="Updated", stderr="")
    broken_probe = converter.ToolStatus(
        name="yt-dlp", path=yt_exe, exists=True, version="Error (exit 1)", ok=False
    )

    with (
        mock.patch("converter.subprocess.run", return_value=fake_update) as run_mock,
        mock.patch("converter.probe_tool_version", return_value=broken_probe),
    ):
        ok, msg = converter.update_yt_dlp(bin_dir=tmp_path)

    assert not ok
    assert "rolled back" in msg.lower()
    assert yt_exe.read_bytes() == b"good-old"

    called_cmd = run_mock.call_args[0][0]
    assert "--ignore-config" in called_cmd
    assert "--update-to" in called_cmd
    assert "yt-dlp/yt-dlp@latest" in called_cmd
    assert "yt-dlp/yt-dlp@stable" not in called_cmd
    assert run_mock.call_args.kwargs["cwd"] == str(tmp_path.resolve())


# --- H-4: URL validation, `--` delimiter, configurable allowlist, FFmpeg protocol whitelist ---


def test_validate_url_enforces_strict_youtube_only_and_blocks_flags_and_private_ips() -> None:
    for ok_url in (
        "https://youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/shorts/abc123XYZ00",
        "https://youtu.be/dQw4w9WgXcQ",
    ):
        assert converter.validate_url(ok_url) == ok_url

    for bad in (
        "--exec=calc.exe",
        "file:///C:/Windows/win.ini",
        "http://127.0.0.1:8080/secret",
        "http://localhost/admin",
        "http://169.254.169.254/latest/meta-data/",
        "https://youtube.com/watch?v=1\n--exec",
        "https://vimeo.com/12345",
        "https://evil.youtube.com/watch?v=1",
        "https://youtube.com.evil.com/watch?v=1",
    ):
        with pytest.raises(ValueError):
            converter.validate_url(bad)


def test_resolve_urls_uses_option_terminator_and_sanitizes_malicious_webpage_url() -> None:
    fake_payload = json.dumps(
        {
            "title": "Test Video",
            "webpage_url": "--exec=calc.exe",
            "duration": 60,
        }
    )
    fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_payload, stderr="")
    limits = converter.ConversionLimits(max_playlist_items=50)

    with mock.patch("converter.subprocess.run", return_value=fake_proc) as run_mock:
        tracks, warnings = converter.resolve_urls(
            ["https://www.youtube.com/watch?v=abc12345"],
            expand_playlists=True,
            limits=limits,
        )

    assert not warnings
    assert len(tracks) == 1
    # Malicious webpage_url starting with '-' was rejected and fell back to validated input URL
    assert tracks[0].url == "https://www.youtube.com/watch?v=abc12345"

    called_cmd = run_mock.call_args[0][0]
    assert "--playlist-end" in called_cmd
    assert "50" in called_cmd
    sep_idx = called_cmd.index("--")
    assert called_cmd[sep_idx + 1] == "https://www.youtube.com/watch?v=abc12345"


def test_ffmpeg_command_restricts_protocols() -> None:
    cmd = converter.build_ffmpeg_wav_command(
        "ffmpeg.exe",
        Path("in.webm"),
        Path("out.wav"),
        converter.AudioSettings(),
    )
    proto_idx = cmd.index("-protocol_whitelist")
    assert cmd[proto_idx + 1] == "file,pipe"
    assert proto_idx < cmd.index("-i")


# --- M-1: Subprocess stderr deadlock prevention & instant cancellation ---


def test_streaming_process_drains_large_stderr_without_deadlock(tmp_path: Path) -> None:
    # Child writes 64 KB to stderr (> Windows 4 KB pipe buffer) before writing stdout
    script = (
        "import sys; "
        "sys.stderr.write('E' * 65536); sys.stderr.flush(); "
        "sys.stdout.write('done\\n'); sys.stdout.flush()"
    )
    lines: list[str] = []
    rc, err = converter._run_streaming_process(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        on_stdout_line=lines.append,
    )
    assert rc == 0
    assert any("done" in ln for ln in lines)
    assert len(err) > 0


def test_streaming_process_cancels_promptly_when_stdout_silent(tmp_path: Path) -> None:
    cancel = threading.Event()
    timer = threading.Timer(0.25, cancel.set)
    timer.start()
    start = time.monotonic()
    try:
        with pytest.raises(converter.ConversionCancelled):
            converter._run_streaming_process(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=tmp_path,
                cancel_event=cancel,
            )
    finally:
        timer.cancel()
    elapsed = time.monotonic() - start
    assert elapsed < 4.0


# --- M-2: Reserved names with dots & atomic path reservation ---


def test_sanitize_filename_handles_dotted_windows_reserved_names() -> None:
    for name in ("CON", "CON.part1", "NUL.wav", "COM0.txt", "LPT1 .mix", "aux.2026"):
        sanitized = converter.sanitize_filename(name)
        assert sanitized.startswith("_"), f"Expected reserved name prefixed: {name} -> {sanitized}"


def test_reserve_unique_output_path_is_atomic_and_non_colliding(tmp_path: Path) -> None:
    p1 = converter.reserve_unique_output_path(tmp_path, "song")
    p2 = converter.reserve_unique_output_path(tmp_path, "song")
    assert p1.name == "song.wav"
    assert p2.name == "song (1).wav"
    assert p1.is_file() and p2.is_file()


# --- M-3: Explicit Explorer path & UNC detection ---


def test_windows_explorer_is_explicit_path_and_unc_detected() -> None:
    exe = app._windows_explorer_exe()
    assert Path(exe).is_absolute()
    assert exe.lower().endswith("explorer.exe")
    assert app._is_unc_path(r"\\fileserver\share\wavs")
    assert app._is_unc_path("//fileserver/share")
    assert not app._is_unc_path(r"C:\Users\Public\Music")


# --- M-4: Configurable limits & disk space check ---


def test_conversion_limits_from_env_can_disable_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YOUWAV_MAX_PLAYLIST_ITEMS", "unlimited")
    monkeypatch.setenv("YOUWAV_MAX_FILESIZE", "none")
    monkeypatch.setenv("YOUWAV_ALLOW_LIVE", "1")
    limits = converter.ConversionLimits.from_env()
    assert limits.max_playlist_items is None
    assert limits.max_filesize is None
    assert limits.allow_live_streams is True


def test_disk_space_check_rejects_oversized_wav(tmp_path: Path) -> None:
    huge = 1024**5  # 1 PiB
    with pytest.raises(RuntimeError, match="Insufficient disk space"):
        converter.check_sufficient_disk_space(tmp_path, huge)


# --- L-1..L-4: NaN/Inf timestamps, home redaction, tool health, doc allowlist ---


def test_parse_timestamp_rejects_nan_and_inf() -> None:
    for bad in ("nan", "NaN", "inf", "-inf", "1:nan", "0:inf"):
        with pytest.raises(ValueError):
            converter.parse_timestamp(bad)


def test_diagnostics_report_redacts_home_directory() -> None:
    home = Path.home()
    fake_dir = home / "AppData" / "Local" / "Programs" / "YouWav"
    info = converter.DiagnosticsInfo(
        app_name="YouWav",
        app_version="1.0.0",
        install_dir=fake_dir,
        bin_dir=fake_dir / "bin",
        bin_writable=True,
        frozen=True,
        yt_dlp=converter.ToolStatus("yt-dlp", fake_dir / "bin" / "yt-dlp.exe", True, "2026.12.12", True),
        deno=converter.ToolStatus("deno", fake_dir / "bin" / "deno.exe", True, "2.9.10", True),
        ffmpeg=converter.ToolStatus("ffmpeg", fake_dir / "bin" / "ffmpeg.exe", True, "N-130659", True),
    )
    report = info.to_report_text(redact_home=True)
    assert str(home).lower() not in report.lower()
    assert "%USERPROFILE%" in report or "~" in report


def test_probe_tool_version_marks_nonzero_exit_unhealthy(tmp_path: Path) -> None:
    status = converter.probe_tool_version(
        "yt-dlp", Path(sys.executable), ["-c", "import sys; sys.exit(2)"]
    )
    assert status.exists is True
    assert status.ok is False


def test_read_bundled_doc_enforces_allowlist() -> None:
    assert "MIT License" in converter.read_bundled_doc("LICENSE")
    with pytest.raises(ValueError, match="Unsupported bundled document"):
        converter.read_bundled_doc("../converter.py")


# --- Round 2 Security & Performance Hardening ---


def test_parse_timestamp_strict_allowlist_rejects_signs_exponents_underscores_and_huge() -> None:
    for bad in ("+5", "1e2", "00_10", "1e-3:10", "9999999:00", "01:02:03:04", "12:34.5678", "-0:10"):
        with pytest.raises(ValueError):
            converter.parse_timestamp(bad)
    assert converter.parse_timestamp("00:25") == 25.0
    assert converter.parse_timestamp("1:05:30.5") == 3930.5


def test_ffmpeg_command_uses_input_side_seeking_and_resolved_paths(tmp_path: Path) -> None:
    inp = tmp_path / "-leading_dash_in.webm"
    out = tmp_path / "-leading_dash_out.wav"
    cmd = converter.build_ffmpeg_wav_command(
        ffmpeg_exe="ffmpeg.exe",
        input_path=inp,
        output_path=out,
        settings=converter.AudioSettings(sample_rate=48000, bit_depth="24-bit PCM"),
        start_sec=120.0,
        end_sec=150.0,
    )
    ss_idx = cmd.index("-ss")
    i_idx = cmd.index("-i")
    t_idx = cmd.index("-t")
    # Fast input-side seek (-ss BEFORE -i) with exact duration (-t 30.000)
    assert ss_idx < i_idx
    assert cmd[ss_idx + 1] == "120.000"
    assert cmd[t_idx + 1] == "30.000"
    # Resolved paths never start with '-'
    assert not cmd[i_idx + 1].startswith("-")
    assert not cmd[-1].startswith("-")


def test_output_path_clamps_long_filenames_within_windows_max_path(tmp_path: Path) -> None:
    nested = tmp_path / ("a" * 35) / ("b" * 35) / ("c" * 35)
    nested.mkdir(parents=True)
    huge_title = "Very Long YouTube Video Title " * 20
    path = converter.unique_output_path(nested, huge_title, ".wav")
    assert len(str(path.resolve())) <= 255
    assert path.parent.resolve() == nested.resolve()


def test_massive_clipboard_paste_and_oversized_url_bounded() -> None:
    massive = "\n".join(f"https://www.youtube.com/watch?v=vid{i:08d}" for i in range(10_000))
    extracted = converter.extract_urls_from_text(massive)
    assert len(extracted) == converter.MAX_URLS_PER_BATCH

    oversized_url = "https://www.youtube.com/watch?v=" + ("a" * 3000)
    with pytest.raises(ValueError, match="maximum allowed length"):
        converter.validate_url(oversized_url)


def test_settings_loader_rejects_oversized_and_control_char_configs(tmp_path: Path) -> None:
    import settings as cfg_mod

    # Oversized JSON (>64 KB) falls back safely
    big = tmp_path / "big.json"
    big.write_text('{"theme": "light", "pad": "' + ("x" * 70_000) + '"}', encoding="utf-8")
    loaded = cfg_mod.load_settings(big)
    assert loaded.theme == cfg_mod.DEFAULT_THEME

    # Control chars / null byte in output_dir rejected
    ctrl = tmp_path / "ctrl.json"
    ctrl.write_text(json.dumps({"theme": "light", "output_dir": "C:\\safe\x00evil"}), encoding="utf-8")
    loaded_ctrl = cfg_mod.load_settings(ctrl)
    assert loaded_ctrl.theme == "light"
    assert "\x00" not in loaded_ctrl.output_dir


def test_record_last_tool_error_redacts_home_directory() -> None:
    home = str(Path.home())
    entry = converter.record_last_tool_error("yt-dlp", f"Failed opening {home}\\secret.wav")
    assert home.lower() not in entry.lower()
    assert "%USERPROFILE%" in entry or "~" in entry
    converter.clear_last_tool_error()


def test_resolve_urls_parallel_preserves_order_and_uses_fast_metadata_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("yt-dlp.exe", "deno.exe", "ffmpeg.exe"):
        (bin_dir / name).write_bytes(b"stub")

    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        url = cmd[-1]
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"webpage_url": url, "title": f"Title {url[-1]}", "duration": 60}),
            stderr="",
        )

    monkeypatch.setattr(converter.subprocess, "run", fake_run)
    urls = [f"https://www.youtube.com/watch?v=order00000{i}" for i in range(4)]
    tracks, warnings = converter.resolve_urls(urls, expand_playlists=False, bin_dir=bin_dir)
    assert not warnings
    assert [t.title for t in tracks] == ["Title 0", "Title 1", "Title 2", "Title 3"]
    assert all("--extractor-args" in cmd and "youtube:player_skip=js" in cmd for cmd in seen_cmds)
    assert all("--socket-timeout" in cmd for cmd in seen_cmds)


def test_convert_track_uses_strict_audio_only_format_and_workers_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("YOUWAV_MAX_WORKERS", "99")
    assert converter.ConversionLimits.from_env().max_workers == 4
    monkeypatch.setenv("YOUWAV_MAX_WORKERS", "1")
    assert converter.ConversionLimits.from_env().max_workers == 1

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("yt-dlp.exe", "deno.exe", "ffmpeg.exe"):
        (bin_dir / name).write_bytes(b"stub")

    captured_cmd: list[str] = []

    def fake_stream(cmd: list[str], **_kwargs: object) -> tuple[int, str]:
        captured_cmd.extend(cmd)
        return 1, "simulated stop"

    monkeypatch.setattr(converter, "_run_streaming_process", fake_stream)
    track = converter.TrackItem(url="https://youtu.be/abc12345678", title="Audio Only Test", duration=60)
    with pytest.raises(RuntimeError, match="simulated stop"):
        converter.convert_track(track, tmp_path / "out", converter.AudioSettings(), bin_dir=bin_dir)

    fmt_idx = captured_cmd.index("-f")
    fmt_expr = captured_cmd[fmt_idx + 1]
    assert fmt_expr == "bestaudio/best"
    assert "--print" in captured_cmd
    assert "--concurrent-fragments" in captured_cmd
    assert "--socket-timeout" in captured_cmd

