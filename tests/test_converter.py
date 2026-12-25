"""Unit, GUI state, and FFmpeg integration tests for YouWav."""

from __future__ import annotations

import json
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest import mock

import app
from settings import (
    DEFAULT_BIT_DEPTH,
    DEFAULT_SAMPLE_RATE,
    DEFAULT_THEME,
    UserSettings,
    load_settings,
    normalize_theme,
    save_settings,
    theme_to_ui_label,
)
from converter import (
    AudioSettings,
    ConversionCancelled,
    DiagnosticsInfo,
    MissingBinaryError,
    ToolStatus,
    TrackItem,
    VideoSettings,
    _parse_yt_dlp_progress_line,
    build_ffmpeg_mp4_command,
    build_ffmpeg_wav_command,
    build_mp4_format_selector,
    build_mp4_format_sort,
    build_yt_dlp_base_args,
    clear_conversion_logs,
    clear_last_tool_error,
    convert_track,
    detect_h264_encoder,
    detect_soxr_support,
    extract_urls_from_text,
    format_duration,
    get_conversion_logs,
    get_default_output_dir,
    get_diagnostics,
    get_ffmpeg_exe,
    get_last_tool_error,
    is_bin_dir_writable,
    is_radio_mix_url,
    parse_timestamp,
    probe_media_codecs,
    read_bundled_doc,
    record_last_tool_error,
    resolve_tool_paths,
    resolve_urls,
    sanitize_filename,
    transcode_to_mp4,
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
        cls._tmp_settings = tempfile.TemporaryDirectory()
        cls._settings_path = Path(cls._tmp_settings.name) / "settings.json"
        # Prevent background startup diagnostics thread from racing with tests
        cls._check_patch = mock.patch.object(
            app.YouTubeToWavApp, "_check_tools_status", lambda _self: None
        )
        cls._check_patch.start()
        cls.window = app.YouTubeToWavApp(
            settings_path=cls._settings_path,
            start_hidden=True,
        )
        cls.window.withdraw()
        cls._initial_expand_playlists = cls.window.expand_playlists_var.get()
        cls._initial_output_dir = cls.window.output_dir_var.get()

    @classmethod
    def tearDownClass(cls) -> None:
        clear_last_tool_error()
        if cls.window.winfo_exists():
            cls.window.destroy()
        cls._check_patch.stop()
        cls._tmp_settings.cleanup()

    def setUp(self) -> None:
        clear_last_tool_error()
        self.window._is_fetching = False
        self.window._is_converting = False
        self.window._tools_error_text = None
        self.window._cancel_event.clear()
        self.window._clear_all()
        self.window._clear_url_input()
        self.window._show_url_placeholder()
        self.window.expand_playlists_var.set(False)
        self.window.output_dir_var.set(str(get_default_output_dir()))
        self.window.theme_menu.set("Dark")
        app.apply_theme_mode("dark")
        self.window.format_menu.set("WAV")
        self.window._change_output_format("wav")
        self.window._sync_busy_controls()
        self.window._update_idle_footer()

    def tearDown(self) -> None:
        clear_last_tool_error()

    def test_defaults_expand_playlists_off_direct_downloads_and_theme_kept(self) -> None:
        self.assertFalse(self._initial_expand_playlists)
        self.assertEqual(self._initial_output_dir, str(Path.home() / "Downloads"))
        self.assertEqual(self.window.title(), "YouWav - YouTube to WAV & MP4")
        self.assertEqual(self.window.theme_menu.cget("values"), ["Dark", "Light", "System"])
        self.assertEqual(self.window.format_menu.cget("values"), ["WAV", "MP4"])
        self.assertEqual(
            self.window.subtitle_label.cget("text"),
            "Save YouTube videos as WAV audio or MP4 video files.",
        )
        self.assertEqual(self.window.queue_title_label.cget("text"), "0 items")
        self.assertEqual(self.window.empty_heading_label.cget("text"), "No items in queue yet")
        self.assertNotIn("PCM", self.window.subtitle_label.cget("text"))
        self.assertFalse(hasattr(self.window, "youtube_only_cb"))
        self.assertFalse(hasattr(self.window, "youtube_only_var"))
        self.assertFalse(hasattr(self.window, "ch_menu"))
        self.assertFalse(hasattr(self.window, "channels_var"))
        self.assertFalse(hasattr(self.window, "more_options_btn"))
        self.assertEqual(self.window.sample_rate_var.get(), "48 kHz (Studio)")
        self.assertEqual(self.window.bit_depth_var.get(), "24-bit PCM")
        self.assertEqual(
            self.window._get_audio_settings(),
            AudioSettings(sample_rate=48000, bit_depth="24-bit PCM"),
        )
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
        self.assertEqual(text, "FFmpeg unavailable - see Diagnostics")

        self.window._apply_tools_status(missing_ffmpeg)
        self.assertEqual(
            self.window.overall_status_label.cget("text"),
            "FFmpeg unavailable - see Diagnostics",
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
        self.assertEqual(text, "yt-dlp, FFmpeg unavailable - see Diagnostics")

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
        self.assertEqual(self.window.queue_title_label.cget("text"), "2 items")
        self.assertEqual(
            self.window.overall_status_label.cget("text"),
            "Ready to convert 2 items",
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

    def test_empty_and_disabled_states_and_scrollbar_hidden(self) -> None:
        # Empty input & empty queue: Clear, Apply Trim, Clear Completed, Clear All, Convert all disabled
        self.assertEqual(self.window.clear_input_btn.cget("state"), "disabled")
        self.assertEqual(self.window.apply_trim_btn.cget("state"), "disabled")
        self.assertEqual(self.window.clear_done_btn.cget("state"), "disabled")
        self.assertEqual(self.window.clear_all_btn.cget("state"), "disabled")
        self.assertEqual(self.window.convert_btn.cget("state"), "disabled")
        self.assertEqual(self.window.convert_btn.cget("text_color_disabled"), app.TEXT_DISABLED)
        self.assertIs(self.window.convert_btn.cget("image"), self.window.icons.waveform_disabled)

        # Scrollbar hidden when empty
        self.window._update_queue_scrollbar()
        self.assertFalse(bool(self.window.queue_scroll._scrollbar.grid_info()))

        # Typing/pasting enables Clear button
        self.window._hide_url_placeholder()
        self.window.url_textbox.insert("1.0", "https://youtu.be/abc12345")
        self.window._sync_url_input_controls()
        self.assertEqual(self.window.clear_input_btn.cget("state"), "normal")

        # Toggle switch knob softens when off and brightens when on
        self.assertEqual(self.window.expand_playlists_cb.cget("button_color"), app.SWITCH_KNOB_OFF)
        self.window.expand_playlists_var.set(True)
        self.assertEqual(self.window.expand_playlists_cb.cget("button_color"), app.SWITCH_KNOB_ON)
        self.window.expand_playlists_var.set(False)
        self.assertEqual(self.window.expand_playlists_cb.cget("button_color"), app.SWITCH_KNOB_OFF)

        # Dropdowns use muted chevron subclass
        self.assertIsInstance(self.window.sr_menu, app.MutedChevronOptionMenu)
        self.assertIsInstance(self.window.bd_menu, app.MutedChevronOptionMenu)

    def test_completed_track_card_metadata_locked_trim_and_per_track_remove(self) -> None:
        track = TrackItem(
            url="https://youtu.be/abc12345",
            title="Ne-Yo - Sexy Love [Official Video]",
            channel="NE-YO",
            duration=244,
            trim_start="00:25",
            trim_end="",
        )
        self.window._add_track_row(track)
        self.assertEqual(self.window.apply_trim_btn.cget("state"), "normal")
        self.assertEqual(self.window.clear_all_btn.cget("state"), "normal")
        self.assertEqual(self.window.clear_done_btn.cget("state"), "disabled")
        self.assertEqual(self.window.convert_btn.cget("state"), "normal")
        self.assertIs(self.window.convert_btn.cget("image"), self.window.icons.waveform_white)

        row = self.window._rows[track.id]
        with tempfile.TemporaryDirectory() as tmp:
            wav_file = Path(tmp) / "Ne-Yo - Sexy Love [Official Video] [0-25_to_end].wav"
            wav_file.write_bytes(b"RIFF" + b"\x00" * (2 * 1024 * 1024))
            row.update_status("Done", 1.0, wav_file.name, output_path=str(wav_file))
            self.window._sync_busy_controls()

            # Concise output metadata replaces redundant filename
            self.assertEqual(row.detail_label.cget("text"), "2.0 MB · WAV")
            # Trim inputs locked & replaced with read-only summary
            self.assertEqual(row.start_entry.cget("state"), "disabled")
            self.assertEqual(row.end_entry.cget("state"), "disabled")
            self.assertFalse(bool(row.trim_edit_frame.grid_info()))
            self.assertEqual(row.trim_readonly_label.cget("text"), "Trim: 00:25 - End")
            # Show File AND per-track Remove button both available; Clear Completed now enabled
            self.assertTrue(bool(row.show_file_btn.grid_info()))
            self.assertTrue(bool(row.remove_btn.grid_info()))
            self.assertEqual(self.window.clear_done_btn.cget("state"), "normal")

            # Removing individual completed track works cleanly
            self.window._remove_track(track.id)
            self.assertEqual(len(self.window._rows), 0)
            self.assertEqual(self.window.clear_done_btn.cget("state"), "disabled")
            self.assertEqual(self.window.clear_all_btn.cget("state"), "disabled")

    def test_theme_switcher_and_conversion_settings_persist_immediately(self) -> None:
        # Clicking Light in the segmented theme switcher writes "light" immediately
        # without ever withdrawing/deiconifying the window (prevents Windows blank-screen flicker)
        with (
            mock.patch.object(app.tk.Tk, "withdraw", wraps=app.tk.Tk.withdraw) as withdraw_mock,
            mock.patch.object(app.tk.Tk, "deiconify", wraps=app.tk.Tk.deiconify) as deiconify_mock,
        ):
            self.window.theme_menu._select("Light")
            self.assertEqual(self.window.theme_menu.get(), "Light")
            self.assertEqual(app.ctk.get_appearance_mode(), "Light")
            self.window.theme_menu._select("Dark")
            self.assertEqual(self.window.theme_menu.get(), "Dark")
            self.assertEqual(app.ctk.get_appearance_mode(), "Dark")
            withdraw_mock.assert_not_called()
            deiconify_mock.assert_not_called()

        self.window.theme_menu._select("Light")
        saved = json.loads(self._settings_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["theme"], "light")

        # Clicking System writes "system" and immediately resolves OS theme
        with mock.patch.object(app.AppearanceModeTracker, "detect_appearance_mode", return_value=1):
            self.window.theme_menu._select("System")
            self.assertEqual(self.window.theme_menu.get(), "System")
            self.assertEqual(app.AppearanceModeTracker.appearance_mode_set_by, "system")
            self.assertEqual(app.ctk.get_appearance_mode(), "Dark")
        saved = json.loads(self._settings_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["theme"], "system")

        # Changing sample rate, bit depth, and output dir also persists cleanly
        self.window._on_sample_rate_change("44.1 kHz (CD Quality)")
        self.window._on_bit_depth_change("16-bit PCM")
        custom_dir = str(Path(self._tmp_settings.name) / "Exports")
        self.window.output_dir_var.set(custom_dir)
        self.window._on_output_dir_commit()

        loaded = load_settings(self._settings_path)
        self.assertEqual(loaded.theme, "system")
        self.assertEqual(loaded.sample_rate, "44.1 kHz (CD Quality)")
        self.assertEqual(loaded.bit_depth, "16-bit PCM")
        self.assertEqual(loaded.output_dir, custom_dir)

    def test_format_switcher_swaps_controls_cta_badges_and_persists(self) -> None:
        # Starts in WAV mode
        self.assertEqual(self.window.format_menu.get(), "WAV")
        self.assertTrue(bool(self.window._sr_col.grid_info()))
        self.assertTrue(bool(self.window._bd_col.grid_info()))
        self.assertFalse(bool(self.window._res_col.grid_info()))
        self.assertFalse(bool(self.window._codec_col.grid_info()))
        self.assertEqual(self.window.convert_btn.cget("text"), "Convert Queue to WAV")
        self.assertIs(self.window.convert_btn.cget("image"), self.window.icons.waveform_disabled)

        # Add a track while in WAV mode, then switch to MP4
        t1 = TrackItem(url="https://youtu.be/abc12345678", title="Clip 1", duration=90)
        self.window._add_track_row(t1)
        row = self.window._rows[t1.id]
        self.assertEqual(row.format_badge_label.cget("text"), "WAV")

        self.window.format_menu._select("MP4")
        self.assertEqual(self.window.format_menu.get(), "MP4")
        self.assertFalse(bool(self.window._sr_col.grid_info()))
        self.assertFalse(bool(self.window._bd_col.grid_info()))
        self.assertTrue(bool(self.window._res_col.grid_info()))
        self.assertTrue(bool(self.window._codec_col.grid_info()))
        self.assertEqual(self.window.convert_btn.cget("text"), "Convert Queue to MP4")
        self.assertIs(self.window.convert_btn.cget("image"), self.window.icons.video_white)
        self.assertEqual(row.format_badge_label.cget("text"), "MP4")

        # Persist MP4 resolution and video codec
        self.window._on_mp4_resolution_change("720p (HD)")
        self.window._on_mp4_codec_change("H.264 (Max Compatibility)")
        loaded = load_settings(self._settings_path)
        self.assertEqual(loaded.output_format, "mp4")
        self.assertEqual(loaded.mp4_resolution, "720p (HD)")
        self.assertEqual(loaded.mp4_video_codec, "H.264 (Max Compatibility)")

        # Completed MP4 card preserves MP4 badge and metadata even if toggle switches back to WAV
        with tempfile.TemporaryDirectory() as tmp:
            mp4_file = Path(tmp) / "Clip 1.mp4"
            mp4_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * (3 * 1024 * 1024))
            row.update_status("Done", 1.0, mp4_file.name, output_path=str(mp4_file))
            self.assertEqual(row.detail_label.cget("text"), "3.0 MB · MP4")
            self.assertEqual(row.format_badge_label.cget("text"), "MP4")

            self.window.format_menu._select("WAV")
            self.assertEqual(row.format_badge_label.cget("text"), "MP4")

            self.window._on_batch_finished(
                total=1,
                completed=1,
                failed=0,
                output_dir=Path(tmp),
                output_format="mp4",
                produced_paths=[mp4_file],
            )
            self.assertIn("Saved 1 MP4 file", self.window.overall_status_label.cget("text"))


class TestSettingsPersistence(unittest.TestCase):
    def test_missing_file_returns_safe_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "missing" / "settings.json"
            loaded = load_settings(cfg)
            self.assertEqual(loaded.theme, DEFAULT_THEME)
            self.assertEqual(loaded.output_dir, str(get_default_output_dir()))
            self.assertEqual(loaded.sample_rate, DEFAULT_SAMPLE_RATE)
            self.assertEqual(loaded.bit_depth, DEFAULT_BIT_DEPTH)

    def test_save_and_load_roundtrip_all_themes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "settings.json"
            for theme_val, expected_label in (
                ("dark", "Dark"),
                ("light", "Light"),
                ("system", "System"),
            ):
                with self.subTest(theme=theme_val):
                    s = UserSettings(
                        theme=theme_val,
                        output_dir=str(Path(tmp) / "wavs"),
                        sample_rate="96 kHz (Hi-Res)",
                        bit_depth="32-bit Float",
                    )
                    self.assertTrue(save_settings(s, cfg))
                    loaded = load_settings(cfg)
                    self.assertEqual(loaded.theme, theme_val)
                    self.assertEqual(theme_to_ui_label(loaded.theme), expected_label)
                    self.assertEqual(loaded.output_dir, str(Path(tmp) / "wavs"))
                    self.assertEqual(loaded.sample_rate, "96 kHz (Hi-Res)")
                    self.assertEqual(loaded.bit_depth, "32-bit Float")

    def test_corrupted_or_invalid_config_falls_back_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "settings.json"

            # Corrupted JSON
            cfg.write_text("{not valid json", encoding="utf-8")
            loaded = load_settings(cfg)
            self.assertEqual(loaded.theme, DEFAULT_THEME)

            # Wrong top-level JSON type
            cfg.write_text('["not", "a", "dict"]', encoding="utf-8")
            loaded = load_settings(cfg)
            self.assertEqual(loaded.theme, DEFAULT_THEME)

            # Invalid field values
            cfg.write_text(
                json.dumps(
                    {
                        "theme": "neon-rainbow",
                        "output_dir": "   ",
                        "sample_rate": "999 kHz",
                        "bit_depth": "8-bit",
                    }
                ),
                encoding="utf-8",
            )
            loaded = load_settings(cfg)
            self.assertEqual(loaded.theme, DEFAULT_THEME)
            self.assertEqual(loaded.output_dir, str(get_default_output_dir()))
            self.assertEqual(loaded.sample_rate, DEFAULT_SAMPLE_RATE)
            self.assertEqual(loaded.bit_depth, DEFAULT_BIT_DEPTH)
            self.assertEqual(normalize_theme("  LIGHT "), "light")

    def test_restart_restores_light_and_system_before_window_creation(self) -> None:
        probe_script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from unittest import mock\n"
            "import customtkinter as ctk\n"
            "import app\n"
            "cfg_path = Path(sys.argv[1])\n"
            "fake_os_mode = int(sys.argv[2])\n"
            "order = []\n"
            "orig_apply = app.apply_theme_mode\n"
            "orig_ctk_init = ctk.CTk.__init__\n"
            "def track_apply(t):\n"
            "    order.append(('apply', t))\n"
            "    return orig_apply(t)\n"
            "def track_init(self, *a, **kw):\n"
            "    order.append(('ctk_init', ctk.get_appearance_mode(), app.AppearanceModeTracker.appearance_mode_set_by))\n"
            "    return orig_ctk_init(self, *a, **kw)\n"
            "with (\n"
            "    mock.patch.object(app, 'apply_theme_mode', side_effect=track_apply),\n"
            "    mock.patch.object(ctk.CTk, '__init__', track_init),\n"
            "    mock.patch.object(app.YouTubeToWavApp, '_check_tools_status', lambda _s: None),\n"
            "    mock.patch.object(app.AppearanceModeTracker, 'detect_appearance_mode', return_value=fake_os_mode),\n"
            "):\n"
            "    win = app.YouTubeToWavApp(settings_path=cfg_path, start_hidden=True)\n"
            "    win.withdraw()\n"
            "    res = {\n"
            "        'order': order,\n"
            "        'pill': win.theme_menu.get(),\n"
            "        'mode': ctk.get_appearance_mode(),\n"
            "        'set_by': app.AppearanceModeTracker.appearance_mode_set_by,\n"
            "        'sample_rate': win.sample_rate_var.get(),\n"
            "        'bit_depth': win.bit_depth_var.get(),\n"
            "        'output_dir': win.output_dir_var.get(),\n"
            "        'format_pill': win.format_menu.get(),\n"
            "        'mp4_res': win.mp4_resolution_var.get(),\n"
            "        'mp4_codec': win.mp4_video_codec_var.get(),\n"
            "        'cta': win.convert_btn.cget('text'),\n"
            "    }\n"
            "    win.destroy()\n"
            "print(json.dumps(res))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "settings.json"
            custom_out = str(Path(tmp) / "MyWavs")

            # Case 1: Saved Light mode + MP4 mode + custom preferences restored before CTk.__init__
            save_settings(
                UserSettings(
                    theme="light",
                    output_format="mp4",
                    output_dir=custom_out,
                    sample_rate="96 kHz (Hi-Res)",
                    bit_depth="32-bit Float",
                    mp4_resolution="720p (HD)",
                    mp4_video_codec="H.264 (Max Compatibility)",
                ),
                cfg,
            )
            proc = subprocess.run(
                [sys.executable, "-c", probe_script, str(cfg), "1"],
                cwd=str(Path(__file__).resolve().parent.parent),
                capture_output=True,
                text=True,
                check=True,
            )
            res = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(res["order"][0], ["apply", "light"])
            self.assertEqual(res["order"][1][0], "ctk_init")
            self.assertEqual(res["order"][1][1], "Light")
            self.assertEqual(res["pill"], "Light")
            self.assertEqual(res["mode"], "Light")
            self.assertEqual(res["sample_rate"], "96 kHz (Hi-Res)")
            self.assertEqual(res["bit_depth"], "32-bit Float")
            self.assertEqual(res["output_dir"], custom_out)
            self.assertEqual(res["format_pill"], "MP4")
            self.assertEqual(res["mp4_res"], "720p (HD)")
            self.assertEqual(res["mp4_codec"], "H.264 (Max Compatibility)")
            self.assertEqual(res["cta"], "Convert Queue to MP4")

            # Case 2: Saved System mode resolves live OS theme (Light=0) before CTk.__init__
            save_settings(UserSettings(theme="system", output_dir=custom_out), cfg)
            proc = subprocess.run(
                [sys.executable, "-c", probe_script, str(cfg), "0"],
                cwd=str(Path(__file__).resolve().parent.parent),
                capture_output=True,
                text=True,
                check=True,
            )
            res = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(res["order"][0], ["apply", "system"])
            self.assertEqual(res["order"][1], ["ctk_init", "Light", "system"])
            self.assertEqual(res["pill"], "System")
            self.assertEqual(res["mode"], "Light")
            self.assertEqual(res["set_by"], "system")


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

    def test_mp4_format_selector_and_remux_vs_transcode_commands(self) -> None:
        # Adaptive selection never forces avc1 inside -f (so 4K/1440p never downgrades to 1080p)
        sel_1080 = build_mp4_format_selector(VideoSettings("1080p (Full HD)", "H.264 (Max Compatibility)"))
        self.assertEqual(sel_1080, "bestvideo[height<=1080]+bestaudio/best[height<=1080]")
        self.assertNotIn("avc1", sel_1080)

        sel_4k = build_mp4_format_selector(VideoSettings("2160p (4K)", "H.264 (Max Compatibility)"))
        self.assertEqual(sel_4k, "bestvideo[height<=2160]+bestaudio/best[height<=2160]")

        sel_best = build_mp4_format_selector(
            VideoSettings("Best Available", "Best Quality (VP9/AV1 + Opus)")
        )
        self.assertEqual(sel_best, "bestvideo+bestaudio/best")

        # Best Quality uses yt-dlp native quality sort (None -> no -S override forcing H.264/AAC)
        self.assertIsNone(
            build_mp4_format_sort(VideoSettings("Best Available", "Best Quality (VP9/AV1 + Opus)"))
        )
        # H.264 (Max Compatibility) puts res,fps FIRST before H.264 + AAC tie-breakers
        sort_h264 = build_mp4_format_sort(VideoSettings("2160p (4K)", "H.264 (Max Compatibility)"))
        self.assertIsNotNone(sort_h264)
        self.assertTrue(sort_h264.startswith("res,fps,vcodec:h264,acodec:aac"))

        # WAV uses soxr resampler when supported
        self.assertTrue(detect_soxr_support(self.ffmpeg))
        wav_cmd = build_ffmpeg_wav_command(
            self.ffmpeg,
            self.tmp_dir / "in.webm",
            self.tmp_dir / "out.wav",
            AudioSettings(sample_rate=48000, bit_depth="24-bit PCM"),
            use_soxr=True,
        )
        self.assertIn("-af", wav_cmd)
        self.assertIn("aresample=resampler=soxr:precision=28", wav_cmd)

        # Best Quality remuxes VP9/AV1 + Opus losslessly into MP4 (-c:v copy -c:a copy)
        cmd_best = build_ffmpeg_mp4_command(
            self.ffmpeg,
            self.tmp_dir / "in_vp9.webm",
            self.tmp_dir / "out_vp9.mp4",
            VideoSettings("Best Available", "Best Quality (VP9/AV1 + Opus)"),
            source_codecs=("vp9", "opus"),
        )
        self.assertEqual(cmd_best[cmd_best.index("-c:v") + 1], "copy")
        self.assertEqual(cmd_best[cmd_best.index("-c:a") + 1], "copy")
        self.assertIn("+faststart", cmd_best)

        # Compatible H.264 + AAC untrimmed -> lossless -c:v copy -c:a copy remux
        cmd_copy = build_ffmpeg_mp4_command(
            self.ffmpeg,
            self.tmp_dir / "in.mp4",
            self.tmp_dir / "out.mp4",
            VideoSettings("1080p (Full HD)", "H.264 (Max Compatibility)"),
            source_codecs=("h264", "aac"),
        )
        self.assertEqual(cmd_copy[cmd_copy.index("-c:v") + 1], "copy")
        self.assertEqual(cmd_copy[cmd_copy.index("-c:a") + 1], "copy")
        self.assertIn("+faststart", cmd_copy)

        # Untrimmed VP9 + AAC in H.264 (Max Compatibility) -> transcodes video with libx264 crf 18 medium,
        # and STILL stream-copies AAC audio losslessly (-c:a copy)!
        cmd_vp9_aac = build_ffmpeg_mp4_command(
            self.ffmpeg,
            self.tmp_dir / "in_4k.mp4",
            self.tmp_dir / "out_4k.mp4",
            VideoSettings("2160p (4K)", "H.264 (Max Compatibility)"),
            source_codecs=("vp9", "aac"),
            h264_encoder="libx264",
        )
        self.assertEqual(cmd_vp9_aac[cmd_vp9_aac.index("-c:v") + 1], "libx264")
        self.assertEqual(cmd_vp9_aac[cmd_vp9_aac.index("-crf") + 1], "18")
        self.assertEqual(cmd_vp9_aac[cmd_vp9_aac.index("-preset") + 1], "medium")
        self.assertEqual(cmd_vp9_aac[cmd_vp9_aac.index("-c:a") + 1], "copy")

        # Trimmed in H.264 (Max Compatibility) mode -> input-side -ss before -i + re-encode H.264 + 256k AAC
        cmd_trim = build_ffmpeg_mp4_command(
            self.ffmpeg,
            self.tmp_dir / "in.mp4",
            self.tmp_dir / "out_trim.mp4",
            VideoSettings("720p (HD)", "H.264 (Max Compatibility)"),
            start_sec=10.0,
            end_sec=25.0,
            source_codecs=("h264", "opus"),
            h264_encoder="libx264",
        )
        self.assertLess(cmd_trim.index("-ss"), cmd_trim.index("-i"))
        self.assertEqual(cmd_trim[cmd_trim.index("-t") + 1], "15.000")
        self.assertEqual(cmd_trim[cmd_trim.index("-c:v") + 1], "libx264")
        self.assertEqual(cmd_trim[cmd_trim.index("-c:a") + 1], "aac")
        self.assertEqual(cmd_trim[cmd_trim.index("-b:a") + 1], "256k")

        # Diagnostic conversion logs capture stream metadata & FFmpeg commands
        clear_conversion_logs()
        out_log_wav = self.tmp_dir / "log_check.wav"
        transcode_to_wav(self.sample_input, out_log_wav, AudioSettings(), ffmpeg_exe=self.ffmpeg)
        logs = get_conversion_logs()
        self.assertTrue(any("[ffmpeg WAV]" in line for line in logs))
        self.assertIn("Recent Stream / FFmpeg Logs:", get_diagnostics().to_report_text())

    def test_mp4_remux_trim_transcode_and_cancel_end_to_end(self) -> None:
        # Generate a 4s H.264 + AAC MP4 and a 3s VP8 + Opus WebM source
        enc = detect_h264_encoder(self.ffmpeg)
        src_mp4 = self.tmp_dir / "src_h264.mp4"
        subprocess.run(
            [
                self.ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=320x180:rate=24:duration=4",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=4",
                "-c:v",
                enc,
                "-b:v",
                "800k",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                str(src_mp4),
            ],
            check=True,
        )
        self.assertEqual(probe_media_codecs(self.ffmpeg, src_mp4), ("h264", "aac"))

        # 1. Fast remux (untrimmed H.264 + AAC)
        out_remux = self.tmp_dir / "out_remux.mp4"
        transcode_to_mp4(
            src_mp4,
            out_remux,
            VideoSettings("1080p (Full HD)", "H.264 (Max Compatibility)"),
            expected_duration=4.0,
            ffmpeg_exe=self.ffmpeg,
        )
        self.assertTrue(out_remux.is_file() and out_remux.stat().st_size > 1024)
        self.assertEqual(probe_media_codecs(self.ffmpeg, out_remux), ("h264", "aac"))

        # 2. Trimmed MP4 (1.0s to 2.5s) in H.264 (Max Compatibility) mode
        out_trim = self.tmp_dir / "out_trim.mp4"
        transcode_to_mp4(
            src_mp4,
            out_trim,
            VideoSettings("720p (HD)", "H.264 (Max Compatibility)"),
            start_sec=1.0,
            end_sec=2.5,
            expected_duration=4.0,
            ffmpeg_exe=self.ffmpeg,
        )
        self.assertTrue(out_trim.is_file() and out_trim.stat().st_size > 1024)
        self.assertEqual(probe_media_codecs(self.ffmpeg, out_trim), ("h264", "aac"))

        # 3. Cancel stops cleanly and removes partial MP4
        out_cancel = self.tmp_dir / "out_cancel.mp4"
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(ConversionCancelled):
            transcode_to_mp4(
                src_mp4,
                out_cancel,
                VideoSettings(),
                cancel_event=cancel,
                ffmpeg_exe=self.ffmpeg,
            )
        self.assertFalse(out_cancel.exists())

    def test_convert_track_mp4_uses_download_sections_for_trim_and_strict_args(self) -> None:
        captured: list[list[str]] = []

        def fake_stream(cmd: list[str], **_kwargs: object) -> tuple[int, str]:
            captured.append(list(cmd))
            return 1, "simulated stop"

        track = TrackItem(
            url="https://youtu.be/abc12345678",
            title="Trimmed MP4 Test",
            duration=300.0,
            trim_start="00:30",
            trim_end="01:00",
        )
        with mock.patch("converter._run_streaming_process", side_effect=fake_stream):
            with self.assertRaisesRegex(RuntimeError, "simulated stop"):
                convert_track(
                    track,
                    self.tmp_dir / "mp4_out",
                    AudioSettings(),
                    output_format="mp4",
                    video_settings=VideoSettings("1080p (Full HD)", "Best Quality (VP9/AV1 + Opus)"),
                )
        # First attempt uses --download-sections *30.000-60.000, NO -S override in Best Quality mode
        self.assertEqual(len(captured), 2)
        self.assertNotIn("-S", captured[0])
        self.assertIn("--download-sections", captured[0])
        self.assertIn("*30.000-60.000", captured[0])
        self.assertIn("--merge-output-format", captured[0])
        self.assertEqual(captured[0][-2], "--")
        self.assertNotIn("--download-sections", captured[1])


if __name__ == "__main__":
    unittest.main()
