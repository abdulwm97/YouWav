"""Unit and FFmpeg integration tests for YouWav converter engine."""

from __future__ import annotations

import struct
import subprocess
import tempfile
import threading
import unittest
import wave
from pathlib import Path

from converter import (
    AudioSettings,
    ConversionCancelled,
    MissingBinaryError,
    _parse_yt_dlp_progress_line,
    build_yt_dlp_base_args,
    extract_urls_from_text,
    format_duration,
    get_diagnostics,
    get_ffmpeg_exe,
    is_bin_dir_writable,
    parse_timestamp,
    read_bundled_doc,
    resolve_tool_paths,
    sanitize_filename,
    transcode_to_wav,
    unique_output_path,
    validate_trim_range,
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


class TestBundledBinariesAndDiagnostics(unittest.TestCase):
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

    def test_diagnostics_and_legal_docs(self) -> None:
        info = get_diagnostics()
        self.assertTrue(info.yt_dlp.exists)
        self.assertTrue(info.deno.exists)
        self.assertTrue(info.ffmpeg.exists)
        self.assertNotEqual(info.yt_dlp.version, "Missing")
        self.assertNotEqual(info.deno.version, "Missing")
        self.assertNotEqual(info.ffmpeg.version, "Missing")
        self.assertTrue(is_bin_dir_writable(info.bin_dir))

        report = info.to_report_text()
        self.assertIn("YouWav", report)
        self.assertIn("yt-dlp", report)
        self.assertIn("deno", report)
        self.assertIn("ffmpeg", report)

        self.assertIn("MIT License", read_bundled_doc("LICENSE"))
        self.assertIn("FFmpeg", read_bundled_doc("THIRD_PARTY_NOTICES.md"))
        self.assertIn("yt-dlp", read_bundled_doc("THIRD_PARTY_NOTICES.md"))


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

    def test_transcode_24bit_48k_mono_trimmed(self) -> None:
        out = self.tmp_dir / "out_24_48k_trim.wav"
        settings = AudioSettings(sample_rate=48000, bit_depth="24-bit PCM", channels=1)
        transcode_to_wav(
            self.sample_input,
            out,
            settings,
            start_sec=1.0,
            end_sec=2.5,
            expected_duration=5.0,
        )

        with wave.open(str(out), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 3)
            self.assertEqual(wf.getframerate(), 48000)
            duration = wf.getnframes() / wf.getframerate()
            self.assertAlmostEqual(duration, 1.5, delta=0.1)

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
