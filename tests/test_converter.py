"""Unit, GUI state, and FFmpeg integration tests for YouWav."""

from __future__ import annotations

import json
import struct
import subprocess
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest import mock

import app
from converter import (
    AudioSettings,
    ConversionCancelled,
    DiagnosticsInfo,
    MissingBinaryError,
    ToolStatus,
    TrackItem,
    _parse_yt_dlp_progress_line,
    build_yt_dlp_base_args,
    clear_last_tool_error,
    extract_urls_from_text,
    format_duration,
    get_default_output_dir,
    get_diagnostics,
    get_ffmpeg_exe,
    get_last_tool_error,
    is_bin_dir_writable,
    is_radio_mix_url,
    parse_timestamp,
    read_bundled_doc,
    record_last_tool_error,
    resolve_tool_paths,
    resolve_urls,
    sanitize_filename,
    transcode_to_wav,
    unique_output_path,
    validate_trim_range,
    validate_url,
)


class TestTimestampAndHelpers(unittest.TestCase):
    def test_parse_timestamp_formats(self) -> None:
        self.assertIsNone(parse_timestamp(""))
        self.assertIsNone(parse_timestamp("   "))
        self.assertAlmostEqual(parse_timestamp("45"), 45.0)
        self.assertAlmostEqual(parse_timestamp("1:30"), 90.0)
        self.assertAlmostEqual(parse_timestamp("01:02:03.5"), 3723.5)

    def test_parse_timestamp_invalid(self) -> None:
        for bad in ("abc", "-5", "1:75", "1:2:3:4", "0:60"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_timestamp(bad)

    def test_validate_trim_range(self) -> None:
        self.assertEqual(validate_trim_range("0:10", "0:30", 60.0), (10.0, 30.0))
        with self.assertRaises(ValueError):
            validate_trim_range("0:30", "0:10", 60.0)
        with self.assertRaises(ValueError):
            validate_trim_range("1:10", "", 60.0)

    def test_format_duration(self) -> None:
        self.assertEqual(format_duration(None), "--:--")
        self.assertEqual(format_duration(65), "1:05")
        self.assertEqual(format_duration(3661), "1:01:01")

    def test_sanitize_filename(self) -> None:
        self.assertEqual(
            sanitize_filename('My <Song>: "Live" / 2026?'), "My _Song__ _Live_ _ 2026_"
        )
        self.assertEqual(sanitize_filename("CON"), "_CON")
        self.assertEqual(sanitize_filename("   ...  "), "untitled")

    def test_unique_output_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = unique_output_path(root, "track")
            self.assertEqual(p1.name, "track.wav")
            p1.write_bytes(b"data")
            p2 = unique_output_path(root, "track")
            self.assertEqual(p2.name, "track (1).wav")

    def test_extract_urls_from_text(self) -> None:
        raw = """
        https://www.youtube.com/watch?v=abc123
        not-a-url
        https://youtu.be/xyz789 https://www.youtube.com/watch?v=abc123
        """
        self.assertEqual(
            extract_urls_from_text(raw),
            [
                "https://www.youtube.com/watch?v=abc123",
                "https://youtu.be/xyz789",
            ],
        )

    def test_parse_yt_dlp_progress_line(self) -> None:
        parsed = _parse_yt_dlp_progress_line("YT2WAV_PROG: 42.5%| 3.20MiB/s")
        self.assertIsNotNone(parsed)
        ratio, detail = parsed
        self.assertAlmostEqual(ratio, 0.425)
        self.assertIn("42%", detail)
        self.assertIn("3.20MiB/s", detail)
        self.assertIsNone(_parse_yt_dlp_progress_line("unrelated output"))

    def test_default_output_dir_is_downloads_directly(self) -> None:
        default_dir = get_default_output_dir()
        self.assertEqual(default_dir, Path.home() / "Downloads")
        self.assertNotEqual(default_dir.name.lower(), "youwav")

    def test_radio_mix_url_detection_and_safe_default_resolve(self) -> None:
        radio_urls = [
            "https://www.youtube.com/watch?v=abc12345&list=RDabc12345&start_radio=1",
            "https://www.youtube.com/watch?v=abc12345&list=RDAMVMabc12345",
            "https://www.youtube.com/watch?v=abc12345&list=RDCLAK5uy_example",
            "https://www.youtube.com/watch?v=abc12345&start_radio=1",
        ]
        for url in radio_urls:
            with self.subTest(radio=url):
                self.assertTrue(is_radio_mix_url(url))

        normal_urls = [
            "https://www.youtube.com/watch?v=abc12345",
            "https://www.youtube.com/playlist?list=PL1234567890ABCDEF",
            "https://youtu.be/abc12345",
        ]
        for url in normal_urls:
            with self.subTest(normal=url):
                self.assertFalse(is_radio_mix_url(url))

        # Verify resolve_urls defaults to expand_playlists=False (--no-playlist)
        fake_json = json.dumps({"title": "Single Song", "webpage_url": "https://www.youtube.com/watch?v=abc12345", "duration": 180})
        fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_json, stderr="")
        with mock.patch("converter.subprocess.run", return_value=fake_proc) as run_mock:
            tracks, warnings = resolve_urls([radio_urls[0]])
        self.assertEqual(warnings, [])
        self.assertEqual(len(tracks), 1)
        called_cmd = run_mock.call_args[0][0]
        self.assertIn("--no-playlist", called_cmd)
        self.assertNotIn("--flat-playlist", called_cmd)

    def test_strict_youtube_only_url_validation_and_rejection(self) -> None:
        valid_urls = [
            "https://youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "http://m.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://www.youtube.com/shorts/abc123XYZ00",
            "https://youtu.be/dQw4w9WgXcQ",
        ]
        for url in valid_urls:
            with self.subTest(valid=url):
                self.assertEqual(validate_url(url), url)

        invalid_urls = [
            "https://vimeo.com/123456789",
            "https://soundcloud.com/artist/track",
            "https://evil-youtube.com/watch?v=1",
            "https://youtube.com.evil.com/watch?v=1",
            "https://sub.youtube.com/watch?v=1",
            "http://127.0.0.1:8080/watch?v=1",
            "ftp://youtube.com/watch?v=1",
        ]
        for url in invalid_urls:
            with self.subTest(invalid=url):
                with self.assertRaises(ValueError) as ctx:
                    validate_url(url)
                self.assertTrue(
                    "Only YouTube" in str(ctx.exception)
                    or "Unsupported URL scheme" in str(ctx.exception)
                    or "local/private" in str(ctx.exception)
                )

        # resolve_urls rejects non-YouTube URLs without invoking yt-dlp
        with mock.patch("converter.subprocess.run") as run_mock:
            tracks, warnings = resolve_urls(["https://vimeo.com/123456789"])
        run_mock.assert_not_called()
        self.assertEqual(tracks, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("Only YouTube links are supported", warnings[0])

        # Non-YouTube playlist entries are skipped with warning
        mixed_playlist = json.dumps(
            {
                "_type": "playlist",
                "entries": [
                    {"title": "Good", "webpage_url": "https://www.youtube.com/watch?v=good12345"},
                    {"title": "Bad", "webpage_url": "https://vimeo.com/99999"},
                ],
            }
        )
        fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=mixed_playlist, stderr="")
        with mock.patch("converter.subprocess.run", return_value=fake_proc):
            tracks, warnings = resolve_urls(
                ["https://www.youtube.com/playlist?list=PL1234567890"],
                expand_playlists=True,
            )
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0].title, "Good")
        self.assertEqual(len(warnings), 1)
        self.assertIn("vimeo.com", warnings[0])


class TestBundledBinariesAndDiagnostics(unittest.TestCase):
    def tearDown(self) -> None:
        clear_last_tool_error()

    def test_explicit_bin_paths_and_yt_dlp_args(self) -> None:
        tools = resolve_tool_paths()
        self.assertTrue(tools.yt_dlp.is_file(), f"Missing {tools.yt_dlp}")
        self.assertTrue(tools.deno.is_file(), f"Missing {tools.deno}")
        self.assertTrue(tools.ffmpeg.is_file(), f"Missing {tools.ffmpeg}")

        args = build_yt_dlp_base_args(tools)
        self.assertEqual(args[0], str(tools.yt_dlp))
        self.assertIn("--no-js-runtimes", args)
        self.assertIn(f"deno:{tools.deno}", args)
        self.assertIn(str(tools.ffmpeg), args)

    def test_missing_binary_raises_explicit_error(self) -> None:
        with tempfile.TemporaryDirectory() as empty_dir:
            tools = resolve_tool_paths(Path(empty_dir))
            with self.assertRaises(MissingBinaryError):
                build_yt_dlp_base_args(tools)

    def test_diagnostics_includes_last_error_and_legal_docs(self) -> None:
        record_last_tool_error("yt-dlp", "ERROR: Video unavailable (private)")
        self.assertIn("Video unavailable", get_last_tool_error() or "")

        info = get_diagnostics()
        self.assertTrue(info.yt_dlp.exists)
        self.assertTrue(info.deno.exists)
        self.assertTrue(info.ffmpeg.exists)
        self.assertNotEqual(info.yt_dlp.version, "Missing")
        self.assertNotEqual(info.deno.version, "Missing")
        self.assertNotEqual(info.ffmpeg.version, "Missing")
        self.assertTrue(is_bin_dir_writable(info.bin_dir))
        self.assertIn("Video unavailable", info.last_error or "")

        report = info.to_report_text()
        self.assertIn("YouWav", report)
        self.assertIn("yt-dlp", report)
        self.assertIn("deno", report)
        self.assertIn("ffmpeg", report)
        self.assertIn("Last Tool Error:", report)
        self.assertIn("Video unavailable", report)

        self.assertIn("MIT License", read_bundled_doc("LICENSE"))
        self.assertIn("FFmpeg", read_bundled_doc("THIRD_PARTY_NOTICES.md"))
        self.assertIn("yt-dlp", read_bundled_doc("THIRD_PARTY_NOTICES.md"))


class TestAppStateAndUX(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        clear_last_tool_error()
        # Prevent background startup diagnostics thread from racing with tests
        cls._check_patch = mock.patch.object(
            app.YouTubeToWavApp, "_check_tools_status", lambda _self: None
        )
        cls._check_patch.start()
        cls.window = app.YouTubeToWavApp()
        cls.window.withdraw()
        cls._initial_expand_playlists = cls.window.expand_playlists_var.get()
        cls._initial_output_dir = cls.window.output_dir_var.get()

    @classmethod
    def tearDownClass(cls) -> None:
        clear_last_tool_error()
        if cls.window.winfo_exists():
            cls.window.destroy()
        cls._check_patch.stop()

    def setUp(self) -> None:
        clear_last_tool_error()
        self.window._is_fetching = False
        self.window._is_converting = False
        self.window._tools_error_text = None
        self.window._cancel_event.clear()
        self.window._clear_all()
        self.window.url_textbox.delete("1.0", "end")
        self.window.expand_playlists_var.set(False)
        self.window.output_dir_var.set(str(get_default_output_dir()))
        self.window._sync_busy_controls()
        self.window._update_idle_footer()

    def tearDown(self) -> None:
        clear_last_tool_error()

    def test_defaults_expand_playlists_off_direct_downloads_and_theme_kept(self) -> None:
        self.assertFalse(self._initial_expand_playlists)
        self.assertEqual(self._initial_output_dir, str(Path.home() / "Downloads"))
        self.assertEqual(self.window.theme_menu.cget("values"), ["Dark", "Light", "System"])
        self.assertEqual(
            self.window.subtitle_label.cget("text"),
            "Save YouTube videos as WAV audio files.",
        )
        self.assertNotIn("PCM", self.window.subtitle_label.cget("text"))
        self.assertFalse(hasattr(self.window, "youtube_only_cb"))
        self.assertFalse(hasattr(self.window, "youtube_only_var"))
        self.assertFalse(hasattr(self.window, "ch_menu"))
        self.assertFalse(hasattr(self.window, "channels_var"))
        self.assertFalse(hasattr(self.window, "more_options_btn"))
        self.assertEqual(self.window._get_audio_settings().channels, 2)
        self.assertEqual(
            self.window.overall_status_label.cget("text"),
            app.EMPTY_QUEUE_STATUS,
        )
        self.assertEqual(self.window.convert_btn.cget("state"), "disabled")
        self.assertFalse(bool(self.window.overall_progress.grid_info()))

    def test_tool_health_footer_formatting_hides_versions_when_healthy_and_warns_when_broken(
        self,
    ) -> None:
        base = Path(r"C:\Apps\YouWav")
        bin_dir = base / "bin"
        healthy_info = DiagnosticsInfo(
            app_name="YouWav",
            app_version="1.0.0",
            install_dir=base,
            bin_dir=bin_dir,
            bin_writable=True,
            frozen=True,
            yt_dlp=ToolStatus("yt-dlp", bin_dir / "yt-dlp.exe", True, "2026.12.12", True),
            deno=ToolStatus("deno", bin_dir / "deno.exe", True, "2.9.10", True),
            ffmpeg=ToolStatus("ffmpeg", bin_dir / "ffmpeg.exe", True, "N-130659", True),
        )
        text, is_error = app.format_tools_status(healthy_info)
        self.assertEqual(text, "")
        self.assertFalse(is_error)
        for forbidden in ("2026.12.12", "2.9.10", "N-130659", "yt-dlp", "Deno", "FFmpeg"):
            self.assertNotIn(forbidden, text)

        self.window._apply_tools_status(healthy_info)
        self.assertEqual(
            self.window.overall_status_label.cget("text"),
            app.EMPTY_QUEUE_STATUS,
        )

        # Single missing tool
        missing_ffmpeg = DiagnosticsInfo(
            app_name="YouWav",
            app_version="1.0.0",
            install_dir=base,
            bin_dir=bin_dir,
            bin_writable=True,
            frozen=True,
            yt_dlp=ToolStatus("yt-dlp", bin_dir / "yt-dlp.exe", True, "2026.12.12", True),
            deno=ToolStatus("deno", bin_dir / "deno.exe", True, "2.9.10", True),
            ffmpeg=ToolStatus("ffmpeg", bin_dir / "ffmpeg.exe", False, "Missing", False),
        )
        text, is_error = app.format_tools_status(missing_ffmpeg)
        self.assertTrue(is_error)
        self.assertEqual(text, "FFmpeg unavailable — see Diagnostics")

        self.window._apply_tools_status(missing_ffmpeg)
        self.assertEqual(
            self.window.overall_status_label.cget("text"),
            "FFmpeg unavailable — see Diagnostics",
        )

        # Multiple broken/missing tools
        broken_multi = DiagnosticsInfo(
            app_name="YouWav",
            app_version="1.0.0",
            install_dir=base,
            bin_dir=bin_dir,
            bin_writable=True,
            frozen=True,
            yt_dlp=ToolStatus("yt-dlp", bin_dir / "yt-dlp.exe", True, "Error (exit 1)", False),
            deno=ToolStatus("deno", bin_dir / "deno.exe", True, "2.9.10", True),
            ffmpeg=ToolStatus("ffmpeg", bin_dir / "ffmpeg.exe", False, "Missing", False),
        )
        text, is_error = app.format_tools_status(broken_multi)
        self.assertTrue(is_error)
        self.assertEqual(text, "yt-dlp, FFmpeg unavailable — see Diagnostics")

    def test_finish_resets_progress_bar_cleanly_with_completion_text(self) -> None:
        self.window._set_progress_visible(True)
        app.set_progress_bar(self.window.overall_progress, 0.85)
        self.window._on_batch_finished(
            total=2,
            completed=2,
            failed=0,
            output_dir=Path.home() / "Downloads",
            last_error=None,
        )
        self.assertEqual(self.window.overall_progress.get(), 0.0)
        self.assertFalse(bool(self.window.overall_progress.grid_info()))
        self.assertIn("Saved 2 WAV files", self.window.overall_status_label.cget("text"))

    def test_clear_all_resets_indeterminate_progress_and_stale_status(self) -> None:
        self.window._set_progress_visible(True)
        app.start_progress_indeterminate(self.window.overall_progress)
        self.window._on_urls_resolved(
            [
                TrackItem(url="https://youtu.be/aaa11111", title="Track 1", duration=100),
                TrackItem(url="https://youtu.be/bbb22222", title="Track 2", duration=120),
            ],
            [],
        )
        self.assertEqual(len(self.window._rows), 2)
        self.assertEqual(
            self.window.overall_status_label.cget("text"),
            "Ready to convert 2 tracks",
        )
        self.assertEqual(self.window.convert_btn.cget("state"), "normal")
        self.assertEqual(self.window.overall_progress.cget("mode"), "determinate")
        self.assertEqual(self.window.overall_progress.get(), 0.0)
        self.assertFalse(bool(self.window.overall_progress.grid_info()))

        # Simulate mid-run progress then Clear All
        self.window._set_progress_visible(True)
        app.set_progress_bar(self.window.overall_progress, 0.75)
        self.window._clear_all()
        self.assertEqual(len(self.window._rows), 0)
        self.assertEqual(self.window.overall_progress.get(), 0.0)
        self.assertFalse(bool(self.window.overall_progress.grid_info()))
        self.assertEqual(self.window.convert_btn.cget("state"), "disabled")
        self.assertEqual(
            self.window.overall_status_label.cget("text"),
            app.EMPTY_QUEUE_STATUS,
        )

    def test_zero_wav_failure_and_cancellation_reset_progress_and_surface_error(self) -> None:
        app.set_progress_bar(self.window.overall_progress, 0.5)
        with mock.patch("app.messagebox.showerror") as err_box:
            self.window._on_batch_finished(
                total=2,
                completed=0,
                failed=2,
                output_dir=Path.home() / "Downloads",
                last_error="ERROR: Sign in to confirm you're not a bot",
            )
        err_box.assert_called_once()
        self.assertEqual(self.window.overall_progress.get(), 0.0)
        status_text = self.window.overall_status_label.cget("text")
        self.assertIn("0 WAV files created", status_text)
        self.assertIn("Sign in to confirm", status_text)

        # Cancellation also cleanly resets progress to 0
        app.set_progress_bar(self.window.overall_progress, 0.6)
        self.window._cancel_event.set()
        self.window._on_batch_finished(
            total=2,
            completed=0,
            failed=0,
            output_dir=Path.home() / "Downloads",
            last_error=None,
        )
        self.assertEqual(self.window.overall_progress.get(), 0.0)
        self.assertIn("Cancelled", self.window.overall_status_label.cget("text"))

    def test_radio_mix_warning_prompts_and_falls_back_to_single_video_on_no(self) -> None:
        self.window.expand_playlists_var.set(True)
        radio_url = "https://www.youtube.com/watch?v=abc12345&list=RDabc12345&start_radio=1"
        self.window.url_textbox.insert("1.0", radio_url)

        captured: dict[str, object] = {}

        def fake_resolve(**kwargs):
            captured.update(kwargs)
            return [], []

        with (
            mock.patch("app.messagebox.askyesno", return_value=False) as ask_mock,
            mock.patch("app.resolve_urls", side_effect=fake_resolve),
            mock.patch("app.threading.Thread") as thread_cls,
        ):
            # Run target synchronously for deterministic verification
            def sync_thread(target, daemon=True):
                m = mock.MagicMock()
                m.start.side_effect = target
                return m

            thread_cls.side_effect = sync_thread
            self.window._on_add_urls()

        ask_mock.assert_called_once()
        self.assertFalse(captured["expand_playlists"])

    def test_reclick_guards_block_overlapping_fetch_and_convert(self) -> None:
        self.window._is_converting = True
        self.window._sync_busy_controls()
        self.assertEqual(self.window.add_btn.cget("state"), "disabled")
        self.assertEqual(self.window.convert_btn.cget("state"), "disabled")

        self.window.url_textbox.insert("1.0", "https://www.youtube.com/watch?v=abc12345")
        with mock.patch("app.threading.Thread") as thread_cls:
            self.window._on_add_urls()
            thread_cls.assert_not_called()

        self.window._is_converting = False
        self.window._is_fetching = True
        self.window._sync_busy_controls()
        self.assertEqual(self.window.convert_btn.cget("state"), "disabled")
        self.window._add_track_row(TrackItem(url="https://youtu.be/abc12345", title="Song"))
        with mock.patch("app.threading.Thread") as thread_cls:
            self.window._on_start_conversion()
            thread_cls.assert_not_called()

    def test_diagnostics_dialog_shows_last_error_and_copy_log_button(self) -> None:
        record_last_tool_error("ffmpeg", "FFmpeg failed (exit 1): invalid stream")
        with mock.patch.object(app.AboutDiagnosticsDialog, "refresh_diagnostics", lambda _self: None):
            dlg = app.AboutDiagnosticsDialog(self.window)
        dlg.withdraw()
        try:
            dlg._apply_diagnostics(get_diagnostics())
            log_text = dlg.get_log_text()
            self.assertIn("invalid stream", log_text)
            dlg._copy_log_output()
            self.assertIn("invalid stream", dlg.clipboard_get())
        finally:
            dlg.destroy()

    def test_reveal_file_windows_fallback_keeps_select_unquoted_for_spaced_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spaced = Path(tmp) / "Ne-Yo - Sexy Love [Official Video] [0-23_to_end].wav"
            spaced.write_bytes(b"RIFF" + b"\x00" * 64)
            with (
                mock.patch("app.ctypes.windll.shell32.ILCreateFromPathW", return_value=0),
                mock.patch("app.subprocess.Popen") as popen_mock,
            ):
                app._reveal_file_windows(spaced)
            popen_mock.assert_called_once()
            cmd = popen_mock.call_args[0][0]
            self.assertEqual(cmd[1], "/select,")
            self.assertEqual(cmd[2], str(spaced.resolve()))
            # Ensure list2cmdline does NOT wrap /select, in quotes
            cmdline = subprocess.list2cmdline(cmd)
            self.assertIn('/select, "', cmdline)


class TestFFmpegTranscode(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp_dir = Path(cls._tmp.name)
        cls.ffmpeg = get_ffmpeg_exe()
        # Generate a 5-second compressed Opus-in-WebM test audio file simulating YouTube audio
        cls.sample_input = cls.tmp_dir / "sample_youtube_audio.webm"
        subprocess.run(
            [
                cls.ffmpeg,
                "-y",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=5",
                "-ac",
                "2",
                "-c:a",
                "libopus",
                "-b:a",
                "128k",
                str(cls.sample_input),
            ],
            check=True,
            capture_output=True,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_transcode_16bit_44k_stereo(self) -> None:
        out = self.tmp_dir / "out_16_44k.wav"
        settings = AudioSettings(sample_rate=44100, bit_depth="16-bit PCM", channels=2)
        transcode_to_wav(self.sample_input, out, settings, expected_duration=5.0)

        with wave.open(str(out), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 2)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), 44100)
            duration = wf.getnframes() / wf.getframerate()
            self.assertAlmostEqual(duration, 5.0, delta=0.15)

    def test_transcode_24bit_48k_stereo_trimmed(self) -> None:
        out = self.tmp_dir / "out_24_48k_trim.wav"
        settings = AudioSettings(sample_rate=48000, bit_depth="24-bit PCM")
        transcode_to_wav(
            self.sample_input,
            out,
            settings,
            start_sec=1.0,
            end_sec=2.5,
            expected_duration=5.0,
        )

        with wave.open(str(out), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 2)
            self.assertEqual(wf.getsampwidth(), 3)
            self.assertEqual(wf.getframerate(), 48000)
            duration = wf.getnframes() / wf.getframerate()
            self.assertAlmostEqual(duration, 1.5, delta=0.1)

    def test_audio_settings_enforces_stereo_only(self) -> None:
        with self.assertRaises(ValueError):
            AudioSettings(sample_rate=44100, bit_depth="16-bit PCM", channels=1)

    def test_transcode_32bit_float_96k(self) -> None:
        out = self.tmp_dir / "out_32f_96k.wav"
        settings = AudioSettings(sample_rate=96000, bit_depth="32-bit Float", channels=2)
        transcode_to_wav(self.sample_input, out, settings, start_sec=0.0, end_sec=1.0)

        raw = out.read_bytes()
        self.assertEqual(raw[:4], b"RIFF")
        self.assertEqual(raw[8:12], b"WAVE")
        fmt_idx = raw.index(b"fmt ")
        audio_format, channels, sample_rate, _byte_rate, _block_align, bits_per_sample = struct.unpack(
            "<HHIIHH", raw[fmt_idx + 8 : fmt_idx + 24]
        )
        self.assertIn(audio_format, (3, 0xFFFE))
        if audio_format == 0xFFFE:
            sub_format = struct.unpack("<H", raw[fmt_idx + 32 : fmt_idx + 34])[0]
            self.assertEqual(sub_format, 3)
        self.assertEqual(channels, 2)
        self.assertEqual(sample_rate, 96000)
        self.assertEqual(bits_per_sample, 32)

    def test_cancel_event_stops_and_cleans_up(self) -> None:
        out = self.tmp_dir / "cancelled.wav"
        settings = AudioSettings()
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(ConversionCancelled):
            transcode_to_wav(self.sample_input, out, settings, cancel_event=cancel)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
