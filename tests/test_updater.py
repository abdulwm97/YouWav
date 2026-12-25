"""Unit and security tests for YouWav's in-app silent updater and auto-check UI."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import app
import updater
from settings import UserSettings, save_settings


class _FakeHttpResponse:
    def __init__(
        self,
        body: bytes,
        final_url: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._buf = io.BytesIO(body)
        self._url = final_url
        self.headers = {"Content-Length": str(len(body)), **(headers or {})}

    def geturl(self) -> str:
        return self._url

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        self._buf.close()


class _FakeOpener:
    def __init__(self, routes: dict[str, tuple[bytes, str]]) -> None:
        self._routes = routes

    def open(self, req, timeout: int = 20) -> _FakeHttpResponse:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url not in self._routes:
            raise AssertionError(f"Unexpected URL requested: {url}")
        body, final_url = self._routes[url]
        return _FakeHttpResponse(body, final_url)


def _sample_release_json(version: str = "1.2.0") -> bytes:
    payload = {
        "tag_name": f"v{version}",
        "draft": False,
        "prerelease": False,
        "html_url": f"https://github.com/abdulwm97/YouWav/releases/tag/v{version}",
        "body": "Bug fixes and updater.",
        "assets": [
            {
                "name": f"YouWav-Setup-{version}.exe",
                "size": 1024,
                "browser_download_url": f"https://github.com/abdulwm97/YouWav/releases/download/v{version}/YouWav-Setup-{version}.exe",
            },
            {
                "name": "SHA256SUMS.txt",
                "size": 128,
                "browser_download_url": f"https://github.com/abdulwm97/YouWav/releases/download/v{version}/SHA256SUMS.txt",
            },
        ],
    }
    return json.dumps(payload).encode("utf-8")


class TestUpdaterCoreAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        updater.clear_update_check_cache()

    def tearDown(self) -> None:
        updater.clear_update_check_cache()

    def test_semver_comparison_and_validation(self) -> None:
        self.assertTrue(updater.is_newer_version("1.2.0", "1.1.1"))
        self.assertTrue(updater.is_newer_version("v1.1.10", "1.1.2"))
        self.assertTrue(updater.is_newer_version("1.2.0", "1.2.0-rc.1"))
        self.assertFalse(updater.is_newer_version("1.1.1", "1.1.1"))
        self.assertFalse(updater.is_newer_version("1.0.9", "1.1.1"))
        with self.assertRaises(ValueError):
            updater.parse_semver("not-a-version")

    def test_validate_update_url_enforces_https_and_pinned_hosts(self) -> None:
        for ok in (
            "https://api.github.com/repos/abdulwm97/YouWav/releases/latest",
            "https://github.com/abdulwm97/YouWav/releases/download/v1.2.0/YouWav-Setup-1.2.0.exe",
            "https://objects.githubusercontent.com/github-production-release-asset/test",
            "https://release-assets.githubusercontent.com/github-production-release-asset/test",
        ):
            self.assertEqual(updater.validate_update_url(ok), ok)

        for bad in (
            "http://github.com/abdulwm97/YouWav/releases/latest",
            "file:///C:/Windows/System32/calc.exe",
            "https://evil.example.com/YouWav-Setup-9.9.9.exe",
            "https://github.com.evil.example/YouWav-Setup-9.9.9.exe",
            "https://user:pass@github.com/abdulwm97/YouWav",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(updater.UpdateError):
                    updater.validate_update_url(bad)

    def test_redirect_handler_blocks_untrusted_redirect_target(self) -> None:
        handler = updater._PinnedHttpsRedirectHandler()
        req = mock.MagicMock()
        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(
                req, None, 302, "Found", {}, "https://attacker.example/payload.exe"
            )
        with self.assertRaises(updater.UpdateError):
            handler.redirect_request(
                req, None, 302, "Found", {}, "http://objects.githubusercontent.com/payload.exe"
            )

    def test_parse_release_payload_extracts_installer_and_checksums(self) -> None:
        payload = json.loads(_sample_release_json("1.2.0").decode("utf-8"))
        info = updater.parse_release_payload(payload)
        self.assertEqual(info.version, "1.2.0")
        self.assertEqual(info.installer_name, "YouWav-Setup-1.2.0.exe")
        self.assertTrue(info.checksums_url and info.checksums_url.endswith("SHA256SUMS.txt"))

        draft_payload = dict(payload, draft=True)
        with self.assertRaises(updater.UpdateError):
            updater.parse_release_payload(draft_payload)

    def test_cache_and_etag_304_and_force_refresh(self) -> None:
        api_url = updater.get_latest_release_api_url()
        body = _sample_release_json("1.2.0")
        seen_headers: list[dict[str, str]] = []
        call_count = [0]

        class _EtagOpener:
            def open(self, req, timeout: int = 20):
                call_count[0] += 1
                hdrs = {k.lower(): v for k, v in req.header_items()}
                seen_headers.append(hdrs)
                if call_count[0] == 1:
                    return _FakeHttpResponse(body, api_url, headers={"ETag": '"abc123"'})
                # Second network call (force_refresh or TTL expiry) receives If-None-Match -> 304
                raise urllib.error.HTTPError(
                    api_url, 304, "Not Modified", {"ETag": '"abc123"'}, None
                )

        with mock.patch("updater._build_https_opener", return_value=_EtagOpener()):
            # 1st call hits network and populates 10-min cache + ETag
            r1 = updater.check_for_updates(current_version="1.1.1")
            self.assertTrue(r1.update_available)
            self.assertEqual(r1.latest.version, "1.2.0")
            self.assertEqual(call_count[0], 1)

            # 2nd call within 10-min TTL uses cache (0 network calls!)
            r2 = updater.check_for_updates(current_version="1.2.0")
            self.assertFalse(r2.update_available)
            self.assertEqual(r2.latest.version, "1.2.0")
            self.assertEqual(call_count[0], 1)

            # 3rd call with force_refresh=True bypasses cache, sends If-None-Match, handles 304
            r3 = updater.check_for_updates(current_version="1.1.1", force_refresh=True)
            self.assertTrue(r3.update_available)
            self.assertEqual(r3.latest.version, "1.2.0")
            self.assertEqual(call_count[0], 2)
            self.assertEqual(seen_headers[1].get("if-none-match"), '"abc123"')

    def test_offline_error_returns_clean_error_without_poisoning_cache(self) -> None:
        class _OfflineOpener:
            def open(self, req, timeout: int = 20):
                raise urllib.error.URLError("Name or service not known")

        with mock.patch("updater._build_https_opener", return_value=_OfflineOpener()):
            res = updater.check_for_updates(current_version="1.1.1")
        self.assertFalse(res.update_available)
        self.assertIsNone(res.latest)
        self.assertTrue(res.error and "GitHub" in res.error)

    def test_yt_dlp_version_comparison_cache_etag_and_offline_fallback(self) -> None:
        self.assertTrue(updater.is_newer_yt_dlp_version("2026.12.25", "2026.12.12"))
        self.assertTrue(updater.is_newer_yt_dlp_version("2026.02.04.1", "2026.02.04"))
        self.assertFalse(updater.is_newer_yt_dlp_version("2026.12.12", "2026.12.12"))
        self.assertFalse(updater.is_newer_yt_dlp_version("2025.11.01", "2026.01.01"))
        with self.assertRaises(ValueError):
            updater.parse_yt_dlp_version("invalid")

        api_url = updater.get_latest_release_api_url(updater.YT_DLP_GITHUB_REPO)
        body = json.dumps({"tag_name": "2026.12.25", "draft": False, "prerelease": False}).encode(
            "utf-8"
        )
        seen_headers: list[dict[str, str]] = []
        call_count = [0]

        class _YtDlpOpener:
            def open(self, req, timeout: int = 20):
                call_count[0] += 1
                seen_headers.append({k.lower(): v for k, v in req.header_items()})
                if call_count[0] == 1:
                    return _FakeHttpResponse(body, api_url, headers={"ETag": '"ytdlp-etag"'})
                raise urllib.error.HTTPError(
                    api_url, 304, "Not Modified", {"ETag": '"ytdlp-etag"'}, None
                )

        with mock.patch("updater._build_https_opener", return_value=_YtDlpOpener()):
            r1 = updater.check_yt_dlp_update(current_version="2026.12.12")
            self.assertTrue(r1.update_available)
            self.assertEqual(r1.latest_version, "2026.12.25")
            self.assertEqual(call_count[0], 1)

            # Cached within 10-min TTL (0 extra network calls)
            r2 = updater.check_yt_dlp_update(current_version="2026.12.25")
            self.assertFalse(r2.update_available)
            self.assertEqual(r2.latest_version, "2026.12.25")
            self.assertEqual(call_count[0], 1)

            # force_refresh bypasses TTL, sends If-None-Match, handles 304
            r3 = updater.check_yt_dlp_update(current_version="2026.12.12", force_refresh=True)
            self.assertTrue(r3.update_available)
            self.assertEqual(call_count[0], 2)
            self.assertEqual(seen_headers[1].get("if-none-match"), '"ytdlp-etag"')

        # Offline fallback returns clean error without crashing
        updater.clear_update_check_cache()

        class _OfflineOpener:
            def open(self, req, timeout: int = 20):
                raise urllib.error.URLError("Offline")

        with mock.patch("updater._build_https_opener", return_value=_OfflineOpener()):
            r_err = updater.check_yt_dlp_update(current_version="2026.12.12")
        self.assertFalse(r_err.update_available)
        self.assertIsNone(r_err.latest_version)
        self.assertTrue(r_err.error and "GitHub" in r_err.error)

    def test_download_verified_installer_succeeds_and_rejects_bad_hash(self) -> None:
        installer_bytes = b"MZ" + b"fake-inno-installer-bytes" * 400
        good_sha = hashlib.sha256(installer_bytes).hexdigest()
        sums_bytes = f"{good_sha}  YouWav-Setup-1.2.0.exe\n".encode("utf-8")

        release = updater.ReleaseInfo(
            version="1.2.0",
            tag_name="v1.2.0",
            html_url="https://github.com/abdulwm97/YouWav/releases/tag/v1.2.0",
            installer_name="YouWav-Setup-1.2.0.exe",
            installer_url="https://github.com/abdulwm97/YouWav/releases/download/v1.2.0/YouWav-Setup-1.2.0.exe",
            installer_size=len(installer_bytes),
            checksums_url="https://github.com/abdulwm97/YouWav/releases/download/v1.2.0/SHA256SUMS.txt",
            release_notes="Update",
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            routes = {
                release.checksums_url: (
                    sums_bytes,
                    "https://release-assets.githubusercontent.com/SHA256SUMS.txt",
                ),
                release.installer_url: (
                    installer_bytes,
                    "https://release-assets.githubusercontent.com/YouWav-Setup-1.2.0.exe",
                ),
            }
            progress_events: list[tuple[int, int]] = []
            with mock.patch("updater._build_https_opener", return_value=_FakeOpener(routes)):
                path = updater.download_verified_installer(
                    release,
                    progress_cb=lambda d, t: progress_events.append((d, t)),
                    temp_root=tmp_path,
                )
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_bytes(), installer_bytes)
            self.assertTrue(progress_events and progress_events[-1][0] == len(installer_bytes))

            tampered_routes = dict(routes)
            tampered_routes[release.installer_url] = (
                installer_bytes + b"tampered",
                "https://release-assets.githubusercontent.com/YouWav-Setup-1.2.0.exe",
            )
            tamper_root = tmp_path / "tamper"
            tamper_root.mkdir()
            with mock.patch("updater._build_https_opener", return_value=_FakeOpener(tampered_routes)):
                with self.assertRaises(updater.UpdateError):
                    updater.download_verified_installer(release, temp_root=tamper_root)
            self.assertEqual(list(tamper_root.iterdir()), [])

            no_sums = updater.ReleaseInfo(**{**release.__dict__, "checksums_url": None})
            with self.assertRaises(updater.UpdateError):
                updater.download_verified_installer(no_sums, temp_root=tamper_root)

            cancel = threading.Event()
            cancel.set()
            with mock.patch("updater._build_https_opener", return_value=_FakeOpener(routes)):
                with self.assertRaises(updater.UpdateCancelled):
                    updater.download_verified_installer(
                        release, cancel_event=cancel, temp_root=tamper_root
                    )
            self.assertEqual(list(tamper_root.iterdir()), [])

    def test_installed_detection_and_silent_args_and_iss_relaunch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertFalse(
                updater.is_installed_windows_app(base_dir=base, frozen=False, platform="win32")
            )
            self.assertFalse(
                updater.is_installed_windows_app(base_dir=base, frozen=True, platform="win32")
            )
            (base / "unins000.exe").write_bytes(b"MZ")
            self.assertTrue(
                updater.is_installed_windows_app(base_dir=base, frozen=True, platform="win32")
            )

            exe = base / "YouWav-Setup-1.2.0.exe"
            exe.write_bytes(b"MZ")
            args = updater.build_silent_installer_args(exe)
            self.assertEqual(
                args,
                [str(exe.resolve()), "/SILENT", "/CLOSEAPPLICATIONS", "/NORESTART", "/SP-"],
            )

            bad_exe = base / "not-youwav.exe"
            bad_exe.write_bytes(b"MZ")
            with self.assertRaises(updater.UpdateError):
                updater.build_silent_installer_args(bad_exe)

        iss_text = (Path(__file__).resolve().parent.parent / "installer" / "YouWav.iss").read_text(
            encoding="utf-8"
        )
        self.assertIn("skipifnotsilent", iss_text)
        self.assertIn("CloseApplications=yes", iss_text)


class TestDiagnosticsAppUpdateUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls._settings_path = Path(cls._tmp_dir.name) / "settings.json"
        save_settings(UserSettings(theme="dark"), cls._settings_path)
        cls.window = app.YouTubeToWavApp(
            settings_path=cls._settings_path, start_hidden=True
        )

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.window.destroy()
        except Exception:
            pass
        cls._tmp_dir.cleanup()

    def test_about_dialog_four_dynamic_states_and_retry(self) -> None:
        gate = threading.Event()
        app_calls: list[bool] = []
        ytdlp_calls: list[bool] = []

        def fake_app_check(*, current_version: str = app.APP_VERSION, force_refresh: bool = False):
            app_calls.append(force_refresh)
            gate.wait(timeout=2.0)
            return updater.UpdateCheckResult(
                update_available=False,
                current_version=current_version,
                latest=None,
            )

        def fake_ytdlp_check(*, current_version: str = "", force_refresh: bool = False):
            ytdlp_calls.append(force_refresh)
            gate.wait(timeout=2.0)
            return updater.YtDlpUpdateCheckResult(
                update_available=False,
                current_version=current_version,
                latest_version="2026.12.12",
            )

        with (
            mock.patch("app.check_for_updates", side_effect=fake_app_check),
            mock.patch("app.check_yt_dlp_update", side_effect=fake_ytdlp_check),
        ):
            self.assertEqual(self.window.about_btn.cget("text"), "About")
            self.assertIsNotNone(self.window.about_btn.cget("image"))
            dialog = app.AboutDiagnosticsDialog(self.window)
            try:
                # 0. Dialog title and 3-tab progressive disclosure structure
                self.assertEqual(dialog.title(), f"About {app.APP_NAME}")
                self.assertEqual(dialog.tabs.get(), "Updates & Status")
                self.assertEqual(
                    list(dialog.tabs._segmented_button.cget("values")),
                    ["Updates & Status", "Diagnostics", "License & Notices"],
                )
                for tab_name in ("Diagnostics", "License & Notices", "Updates & Status"):
                    dialog.tabs.set(tab_name)
                    self.assertEqual(dialog.tabs.get(), tab_name)

                # 1. Initial Checking states run concurrently on open
                self.assertEqual(dialog._app_update_state, "checking")
                self.assertEqual(dialog.app_update_status_lbl.cget("text"), "Checking app updates...")
                self.assertEqual(dialog._ytdlp_update_state, "checking")
                self.assertEqual(dialog.update_ytdlp_btn.cget("text"), "Checking yt-dlp...")
                self.assertEqual(dialog.update_ytdlp_btn.cget("state"), "disabled")
                self.assertEqual(dialog.update_ytdlp_btn.cget("fg_color"), app.BTN_SEC_BG)
                self.assertEqual(dialog.version_badge_lbl.cget("text"), f"v{app.APP_VERSION}")
                self.assertFalse(dialog.app_update_action_btn.winfo_ismapped())
                self.assertFalse(dialog.app_update_error_row.winfo_ismapped())
                for btn in (
                    dialog.update_ytdlp_btn,
                    dialog.updates_refresh_btn,
                    dialog.refresh_btn,
                    dialog.copy_log_btn,
                    dialog.copy_btn,
                ):
                    self.assertIsNotNone(btn.cget("image"))

                gate.set()
                self.window.update()

                # 2. App Up to date state: clean green label, no button
                dialog._on_app_update_check_done(
                    updater.UpdateCheckResult(
                        update_available=False,
                        current_version=app.APP_VERSION,
                        latest=None,
                    )
                )
                self.assertEqual(dialog._app_update_state, "up_to_date")
                self.assertEqual(dialog.app_update_status_lbl.cget("text"), "✓ App up to date")
                self.assertEqual(dialog.app_update_action_btn.grid_info(), {})
                self.assertEqual(dialog.app_update_error_row.grid_info(), {})

                # 3. App Offline / Error state: muted text + inline Retry, NO modal popup
                with mock.patch("app.messagebox.showerror") as err_popup:
                    dialog._on_app_update_check_done(
                        updater.UpdateCheckResult(
                            update_available=False,
                            current_version=app.APP_VERSION,
                            latest=None,
                            error="Could not reach GitHub",
                        )
                    )
                    err_popup.assert_not_called()
                self.assertEqual(dialog._app_update_state, "error")
                self.assertEqual(dialog.app_update_error_lbl.cget("text"), "Couldn't check app updates")
                self.assertNotEqual(dialog.app_update_error_row.grid_info(), {})
                self.assertEqual(dialog.app_update_retry_btn.cget("text"), "Retry")

                # Clicking Retry triggers force_refresh=True
                dialog.app_update_retry_btn.invoke()
                deadline = threading.Event()
                for _ in range(30):
                    if True in app_calls:
                        break
                    deadline.wait(0.02)
                self.assertIn(True, app_calls)

                # 4. App Update available state: coral-red action button with download icon
                rel = updater.ReleaseInfo(
                    version="1.2.0",
                    tag_name="v1.2.0",
                    html_url="https://github.com/abdulwm97/YouWav/releases/tag/v1.2.0",
                    installer_name="YouWav-Setup-1.2.0.exe",
                    installer_url="https://github.com/abdulwm97/YouWav/releases/download/v1.2.0/YouWav-Setup-1.2.0.exe",
                    installer_size=100 * 1024 * 1024,
                    checksums_url="https://github.com/abdulwm97/YouWav/releases/download/v1.2.0/SHA256SUMS.txt",
                    release_notes="New in-app updater",
                )
                dialog._on_app_update_check_done(
                    updater.UpdateCheckResult(
                        update_available=True,
                        current_version=app.APP_VERSION,
                        latest=rel,
                    )
                )
                self.assertEqual(dialog._app_update_state, "update_available")
                self.assertEqual(dialog.app_update_action_btn.cget("text"), "Update App to v1.2.0")
                self.assertIsNotNone(dialog.app_update_action_btn.cget("image"))
                self.assertNotEqual(dialog.app_update_action_btn.grid_info(), {})

                # 5. yt-dlp dynamic states: Up to date, Update available, Offline fallback, and Refresh bypass
                from converter import DiagnosticsInfo, ToolStatus
                fake_diag = DiagnosticsInfo(
                    app_name="YouWav",
                    app_version=app.APP_VERSION,
                    install_dir=Path("."),
                    bin_dir=Path("."),
                    bin_writable=True,
                    frozen=False,
                    yt_dlp=ToolStatus("yt-dlp", Path("yt-dlp.exe"), True, "2026.12.12", True),
                    deno=ToolStatus("Deno", Path("deno.exe"), True, "2.9.10", True),
                    ffmpeg=ToolStatus("FFmpeg", Path("ffmpeg.exe"), True, "7.1", True),
                )
                dialog._apply_diagnostics(fake_diag)
                self.assertEqual(dialog.health_summary_lbl.cget("text"), "✓ All bundled tools ready")

                # Broken tool surfaces clear warning on System Health card
                broken_diag = DiagnosticsInfo(
                    app_name="YouWav",
                    app_version=app.APP_VERSION,
                    install_dir=Path("."),
                    bin_dir=Path("."),
                    bin_writable=True,
                    frozen=False,
                    yt_dlp=ToolStatus("yt-dlp", Path("yt-dlp.exe"), True, "2026.12.12", True),
                    deno=ToolStatus("Deno", Path("deno.exe"), True, "2.9.10", True),
                    ffmpeg=ToolStatus("FFmpeg", Path("ffmpeg.exe"), False, "Not found", False),
                )
                dialog._apply_diagnostics(broken_diag)
                self.assertIn("FFmpeg unavailable", dialog.health_summary_lbl.cget("text"))
                dialog._apply_diagnostics(fake_diag)

                # yt-dlp up to date -> (Latest) suffix on both tabs & disabled subtle checkmark button
                dialog._on_ytdlp_update_check_done(
                    updater.YtDlpUpdateCheckResult(False, "2026.12.12", "2026.12.12")
                )
                self.assertEqual(dialog._ytdlp_update_state, "up_to_date")
                self.assertEqual(dialog.update_ytdlp_btn.cget("text"), "yt-dlp up to date")
                self.assertEqual(dialog.update_ytdlp_btn.cget("state"), "disabled")
                self.assertIs(dialog.update_ytdlp_btn.cget("image"), self.window.icons.check_disabled)
                self.assertEqual(dialog.update_ytdlp_btn.cget("fg_color"), app.BTN_SEC_BG)
                self.assertEqual(dialog._tool_labels["yt_dlp"][0].cget("text"), "2026.12.12 (Latest)")
                self.assertEqual(dialog.ytdlp_overview_ver_lbl.cget("text"), "2026.12.12 (Latest)")

                # yt-dlp update available -> enabled coral-red button with latest date
                dialog._on_ytdlp_update_check_done(
                    updater.YtDlpUpdateCheckResult(True, "2026.12.12", "2026.12.25")
                )
                self.assertEqual(dialog._ytdlp_update_state, "update_available")
                self.assertEqual(dialog.update_ytdlp_btn.cget("text"), "Update yt-dlp to 2026.12.25")
                self.assertEqual(dialog.update_ytdlp_btn.cget("state"), "normal")
                self.assertEqual(dialog.update_ytdlp_btn.cget("fg_color"), app.PRIMARY_RED)
                self.assertEqual(dialog._tool_labels["yt_dlp"][0].cget("text"), "2026.12.12")
                self.assertEqual(dialog.ytdlp_overview_ver_lbl.cget("text"), "2026.12.12")

                # yt-dlp offline error -> enabled quiet secondary fallback button, no modal popup
                with mock.patch("app.messagebox.showerror") as err_popup:
                    dialog._on_ytdlp_update_check_done(
                        updater.YtDlpUpdateCheckResult(False, "2026.12.12", None, error="Offline")
                    )
                    err_popup.assert_not_called()
                self.assertEqual(dialog._ytdlp_update_state, "error")
                self.assertEqual(dialog.update_ytdlp_btn.cget("text"), "Check / Update yt-dlp")
                self.assertEqual(dialog.update_ytdlp_btn.cget("state"), "normal")
                self.assertEqual(dialog.update_ytdlp_btn.cget("fg_color"), app.BTN_SEC_BG)

                # Refresh on Updates & Status bypasses BOTH app and yt-dlp caches
                app_calls.clear()
                ytdlp_calls.clear()
                dialog._on_updates_refresh_clicked()
                for _ in range(30):
                    if True in app_calls and True in ytdlp_calls:
                        break
                    deadline.wait(0.02)
                self.assertIn(True, app_calls)
                self.assertIn(True, ytdlp_calls)

                # Clicking Update button in portable/dev mode opens release page
                with (
                    mock.patch("app.is_installed_windows_app", return_value=False),
                    mock.patch("app.messagebox.askyesno", return_value=True) as ask_mock,
                    mock.patch("app.webbrowser.open") as open_mock,
                ):
                    dialog._on_app_update_action()
                    ask_mock.assert_called_once()
                    open_mock.assert_called_once_with(rel.html_url)

                # Installed mode blocks if converting
                self.window._is_converting = True
                try:
                    with (
                        mock.patch("app.is_installed_windows_app", return_value=True),
                        mock.patch("app.messagebox.showwarning") as warn_mock,
                    ):
                        dialog._on_app_update_action()
                        warn_mock.assert_called_once()
                finally:
                    self.window._is_converting = False

                # Verified installer ready launches silent installer and schedules shutdown
                with tempfile.TemporaryDirectory() as tmp:
                    fake_exe = Path(tmp) / "YouWav-Setup-1.2.0.exe"
                    fake_exe.write_bytes(b"MZ")
                    with (
                        mock.patch("app.launch_silent_installer") as launch_mock,
                        mock.patch.object(self.window, "after") as after_mock,
                    ):
                        dialog._on_app_update_ready(rel, fake_exe)
                        launch_mock.assert_called_once_with(fake_exe)
                        after_mock.assert_called_once_with(150, self.window.destroy)
                    self.assertIn("[VERIFIED]", dialog.get_log_text())
            finally:
                gate.set()
                if dialog.winfo_exists():
                    dialog.destroy()

    def test_safe_teardown_when_dialog_closes_mid_check(self) -> None:
        started = threading.Event()
        release_worker = threading.Event()
        worker_finished = threading.Event()
        errors: list[BaseException] = []

        def slow_check(*, current_version: str = app.APP_VERSION, force_refresh: bool = False):
            started.set()
            release_worker.wait(timeout=2.0)
            try:
                return updater.UpdateCheckResult(
                    update_available=False,
                    current_version=current_version,
                    latest=None,
                )
            finally:
                worker_finished.set()

        orig_excepthook = threading.excepthook

        def capture_exc(args) -> None:
            errors.append(args.exc_value)

        threading.excepthook = capture_exc
        try:
            with (
                mock.patch("app.check_for_updates", side_effect=slow_check),
                mock.patch(
                    "app.check_yt_dlp_update",
                    side_effect=lambda **kw: (
                        release_worker.wait(timeout=2.0),
                        updater.YtDlpUpdateCheckResult(False, "2026.12.12", "2026.12.12"),
                    )[1],
                ),
            ):
                dialog = app.AboutDiagnosticsDialog(self.window)
                self.assertTrue(started.wait(timeout=2.0))
                # Close dialog BEFORE background network request completes
                dialog._on_dialog_close()
                self.window.update()
                release_worker.set()
                self.assertTrue(worker_finished.wait(timeout=2.0))
                self.window.update()
        finally:
            threading.excepthook = orig_excepthook

        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
