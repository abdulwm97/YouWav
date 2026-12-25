"""Native Windows Desktop GUI for YouWav (YouTube to WAV Converter)."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Callable, Optional

import customtkinter as ctk
from customtkinter.windows.widgets.appearance_mode import AppearanceModeTracker
from customtkinter.windows.widgets.core_rendering import DrawEngine

from converter import (
    BIT_DEPTHS,
    MAX_URLS_PER_BATCH,
    MIN_PROGRESS_INTERVAL_S,
    MP4_RESOLUTIONS,
    MP4_VIDEO_CODECS,
    SAMPLE_RATES,
    AudioSettings,
    ConversionCancelled,
    ConversionLimits,
    DiagnosticsInfo,
    TrackItem,
    VideoSettings,
    _redact_user_home,
    convert_track,
    extract_urls_from_text,
    format_duration,
    get_app_base_dir,
    get_default_output_dir,
    get_diagnostics,
    harden_windows_dll_search_order,
    is_radio_mix_url,
    read_bundled_doc,
    record_last_tool_error,
    resolve_urls,
    update_yt_dlp,
    validate_trim_range,
)
from settings import (
    UserSettings,
    format_to_ui_label,
    get_settings_path,
    load_settings,
    normalize_output_format,
    normalize_theme,
    save_settings,
    theme_to_ui_label,
)
from ui_icons import IconSet
from updater import (
    ReleaseInfo,
    UpdateCancelled,
    UpdateCheckResult,
    YtDlpUpdateCheckResult,
    check_for_updates,
    check_yt_dlp_update,
    cleanup_stale_update_dirs,
    download_verified_installer,
    is_installed_windows_app,
    is_newer_yt_dlp_version,
    launch_silent_installer,
)
from version import APP_DESCRIPTION, APP_DISPLAY_NAME, APP_NAME, APP_VERSION


# Modern neutral-dark palette (with paired clean light-mode tokens)
WINDOW_BG = ("#F4F6F9", "#0E1117")
CARD_BG = ("#FFFFFF", "#161B22")
CARD_BORDER = ("#D8DEE4", "#272C35")
INNER_BG = ("#F6F8FA", "#12161D")
ROW_BG = ("#FFFFFF", "#1B2029")
INPUT_BG = ("#F8FAFC", "#1F242D")
INPUT_BORDER = ("#D0D7DE", "#30363D")
BTN_SEC_BG = ("#EEF2F6", "#1F242D")
BTN_SEC_HOVER = ("#E2E8F0", "#29303D")
BTN_SEC_BORDER = ("#CBD5E1", "#30363D")
PRIMARY_RED = ("#E53935", "#E53935")
PRIMARY_RED_HOVER = ("#D32F2F", "#EF4444")
TEXT_PRIMARY = ("#1F2328", "#F0F6FC")
TEXT_LABEL = ("#32383F", "#C9D1D9")
TEXT_MUTED = ("#6E7781", "#8B949E")
TEXT_DISABLED = ("#6E7781", "#6E7681")
TEXT_GHOST_DISABLED = ("#94A3B8", "#484F58")
TRACK_BAR_BG = ("#E2E8F0", "#21262D")
SWITCH_OFF_BG = ("#CBD5E1", "#2D333B")
SWITCH_KNOB_OFF = ("#94A3B8", "#6E7681")
SWITCH_KNOB_OFF_HOVER = ("#64748B", "#8B949E")
SWITCH_KNOB_ON = ("#FFFFFF", "#F0F6FC")
CHEVRON_COLOR = ("#6E7781", "#8B949E")

STATUS_COLORS = {
    "Queued": ("#6E7781", "#8B949E"),
    "Downloading": ("#2563EB", "#58A6FF"),
    "Converting": ("#B45309", "#D29922"),
    "Done": ("#1A7F37", "#3FB950"),
    "Error": ("#CF222E", "#F85149"),
    "Cancelled": ("#6E7781", "#8B949E"),
}

DEFAULT_STATUS_COLOR = TEXT_LABEL
ERROR_STATUS_COLOR = ("#CF222E", "#F85149")
SUCCESS_STATUS_COLOR = ("#1A7F37", "#3FB950")
ACTIVE_PROGRESS_COLOR = PRIMARY_RED
DONE_PROGRESS_COLOR = ("#1A7F37", "#3FB950")
ERROR_PROGRESS_COLOR = ("#CF222E", "#F85149")

URL_PLACEHOLDER = "Paste YouTube video or playlist links here... (one link per line)"
MAX_CLIPBOARD_PASTE_CHARS = 200_000


def _windows_explorer_exe() -> str:
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    candidate = system_root / "explorer.exe"
    return str(candidate)


def _reveal_file_windows(path: Path) -> None:
    """Open Explorer and highlight exact file via Shell API, with safe explorer.exe fallback."""
    resolved = str(path.resolve())
    try:
        ole32 = ctypes.windll.ole32
        shell32 = ctypes.windll.shell32
        shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
        shell32.ILCreateFromPathW.restype = ctypes.c_void_p
        shell32.ILFree.argtypes = [ctypes.c_void_p]
        shell32.SHOpenFolderAndSelectItems.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long

        ole32.CoInitialize(None)
        pidl = shell32.ILCreateFromPathW(resolved)
        if pidl:
            try:
                if shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0) == 0:
                    return
            finally:
                shell32.ILFree(pidl)
    except Exception:
        pass

    # Keep "/select," as a separate unquoted arg so Explorer parses paths with spaces properly.
    subprocess.Popen([_windows_explorer_exe(), "/select,", resolved])


def _is_unc_path(raw_path: str) -> bool:
    stripped = raw_path.strip()
    return stripped.startswith("\\\\") or stripped.startswith("//")


def _set_windows_app_user_model_id() -> None:
    """Give the process its own Windows taskbar identity so our .ico is used even under pythonw.exe."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("YouWav.Desktop")
    except Exception:
        pass


def _get_windows_top_hwnd(window: tk.Misc) -> int:
    """Return the native top-level Win32 HWND for a Tk/CTk window."""
    if sys.platform != "win32" or not window.winfo_exists():
        return 0
    try:
        user32 = ctypes.windll.user32
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
        wid = window.winfo_id()
        parent = user32.GetParent(wid)
        return int(parent or wid or 0)
    except Exception:
        return 0


def _hex_to_colorref(hex_color: str) -> int:
    """Convert '#RRGGBB' to Win32 COLORREF (0x00BBGGRR)."""
    h = hex_color.lstrip("#")
    r = int(h[0:2], 16)
    g = int(h[2:4], 16)
    b = int(h[4:6], 16)
    return (b << 16) | (g << 8) | r


def _dwm_flush() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.dwmapi.DwmFlush()
    except Exception:
        pass


def _set_windows_cloak(window: tk.Misc, cloaked: bool) -> bool:
    """Cloak/uncloak a Win32 window via DWMWA_CLOAK so DWM hides frame & shadow while painting."""
    if sys.platform != "win32" or not window.winfo_exists():
        return False
    try:
        hwnd = _get_windows_top_hwnd(window)
        if not hwnd:
            return False
        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        DWMWA_CLOAK = 13
        flag = ctypes.c_int(1 if cloaked else 0)
        hr = dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_CLOAK, ctypes.byref(flag), ctypes.sizeof(flag)
        )
        return hr == 0
    except Exception:
        return False


def _set_windows_titlebar_inplace(
    window: tk.Misc, color_mode: str, *, flush: bool = True
) -> None:
    """Update the Windows dark/light title bar in-place without withdraw()/deiconify()."""
    if sys.platform != "win32" or not window.winfo_exists():
        return
    mode_lower = color_mode.strip().lower()
    if mode_lower == "dark":
        value = 1
        caption_hex = WINDOW_BG[1]
        text_hex = TEXT_PRIMARY[1]
    elif mode_lower == "light":
        value = 0
        caption_hex = WINDOW_BG[0]
        text_hex = TEXT_PRIMARY[0]
    else:
        return

    try:
        hwnd = _get_windows_top_hwnd(window)
        if not hwnd:
            return

        dwmapi = ctypes.windll.dwmapi
        dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

        flag = ctypes.c_int(value)
        DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 = 19
        if (
            dwmapi.DwmSetWindowAttribute(
                hwnd,
                DWMWA_USE_IMMERSIVE_DARK_MODE,
                ctypes.byref(flag),
                ctypes.sizeof(flag),
            )
            != 0
        ):
            dwmapi.DwmSetWindowAttribute(
                hwnd,
                DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1,
                ctypes.byref(flag),
                ctypes.sizeof(flag),
            )

        # Windows 11 (22000+): explicitly set caption backdrop and text color so DWM repaints
        # both titlebar background and caption text atomically in the same frame.
        DWMWA_CAPTION_COLOR = 35
        DWMWA_TEXT_COLOR = 36
        caption_ref = ctypes.c_uint32(_hex_to_colorref(caption_hex))
        text_ref = ctypes.c_uint32(_hex_to_colorref(text_hex))
        hr_cap = dwmapi.DwmSetWindowAttribute(
            hwnd,
            DWMWA_CAPTION_COLOR,
            ctypes.byref(caption_ref),
            ctypes.sizeof(caption_ref),
        )
        dwmapi.DwmSetWindowAttribute(
            hwnd,
            DWMWA_TEXT_COLOR,
            ctypes.byref(text_ref),
            ctypes.sizeof(text_ref),
        )

        if hr_cap != 0:
            # Windows 10 fallback when DWMWA_CAPTION_COLOR is unsupported.
            user32 = ctypes.windll.user32
            user32.SendMessageW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_size_t,
                ctypes.c_ssize_t,
            ]
            user32.SendMessageW.restype = ctypes.c_ssize_t
            WM_NCACTIVATE = 0x0086
            user32.SendMessageW(hwnd, WM_NCACTIVATE, 0, 0)
            user32.SendMessageW(hwnd, WM_NCACTIVATE, 1, 0)

            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = ctypes.c_int
            SWP_FLAGS = 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020
            user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_FLAGS)

        if flush:
            _dwm_flush()
    except Exception:
        pass


_DRAW_ENGINE_CACHE_INSTALLED = False


def _install_fast_draw_engine_cache() -> None:
    """Memoize unchanged CustomTkinter rounded-rect geometry so theme switches only recolor."""
    global _DRAW_ENGINE_CACHE_INSTALLED
    if _DRAW_ENGINE_CACHE_INSTALLED:
        return
    _DRAW_ENGINE_CACHE_INSTALLED = True

    orig_rect = DrawEngine.draw_rounded_rect_with_border

    def _fast_draw_rect(
        self: DrawEngine,
        width: float,
        height: float,
        corner_radius: float,
        border_width: float,
        overwrite_preferred_drawing_method: Optional[str] = None,
    ) -> bool:
        key = (
            width,
            height,
            corner_radius,
            border_width,
            overwrite_preferred_drawing_method or self.preferred_drawing_method,
            self._round_width_to_even_numbers,
            self._round_height_to_even_numbers,
        )
        if getattr(self, "_youwav_rect_key", None) == key:
            return False
        res = orig_rect(
            self,
            width,
            height,
            corner_radius,
            border_width,
            overwrite_preferred_drawing_method,
        )
        self._youwav_rect_key = key
        return res

    DrawEngine.draw_rounded_rect_with_border = _fast_draw_rect  # type: ignore[assignment]

    orig_split = getattr(DrawEngine, "draw_rounded_rect_with_border_vertical_split", None)
    if orig_split is not None:

        def _fast_draw_split(
            self: DrawEngine,
            width: float,
            height: float,
            corner_radius: float,
            border_width: float,
            left_section_width: float,
        ) -> bool:
            key = (
                width,
                height,
                corner_radius,
                border_width,
                left_section_width,
                self.preferred_drawing_method,
                self._round_width_to_even_numbers,
                self._round_height_to_even_numbers,
            )
            if getattr(self, "_youwav_split_key", None) == key:
                return False
            res = orig_split(
                self,
                width,
                height,
                corner_radius,
                border_width,
                left_section_width,
            )
            self._youwav_split_key = key
            return res

        DrawEngine.draw_rounded_rect_with_border_vertical_split = _fast_draw_split  # type: ignore[assignment]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_long),
        ("y", ctypes.c_long),
    ]


class _FrozenWin32Overlay:
    """Fast (~10 ms) native Win32 bitmap overlay that freezes the client area during theme redraw."""

    def __init__(self, overlay_hwnd: int, hbmp: int) -> None:
        self._hwnd = overlay_hwnd
        self._hbmp = hbmp

    def destroy(self) -> None:
        if self._hwnd:
            try:
                user32 = ctypes.windll.user32
                user32.DestroyWindow.argtypes = [ctypes.c_void_p]
                user32.DestroyWindow.restype = ctypes.c_int
                user32.DestroyWindow(self._hwnd)
            except Exception:
                pass
            self._hwnd = 0
        if self._hbmp:
            try:
                gdi32 = ctypes.windll.gdi32
                gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
                gdi32.DeleteObject.restype = ctypes.c_int
                gdi32.DeleteObject(self._hbmp)
            except Exception:
                pass
            self._hbmp = 0


def _create_frozen_cover(window: tk.Misc) -> Optional[_FrozenWin32Overlay]:
    """Place a seamless native Win32 snapshot over the client area while widgets recolor."""
    if sys.platform != "win32" or not window.winfo_exists():
        return None
    hbmp = 0
    overlay_hwnd = 0
    try:
        if not window.winfo_viewable():
            return None
        client_hwnd = int(window.winfo_id())
        top_hwnd = _get_windows_top_hwnd(window)
        if not client_hwnd or not top_hwnd:
            return None

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        dwmapi = ctypes.windll.dwmapi

        user32.GetClientRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
        user32.GetClientRect.restype = ctypes.c_int
        user32.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(_POINT)]
        user32.ClientToScreen.restype = ctypes.c_int
        user32.GetDC.argtypes = [ctypes.c_void_p]
        user32.GetDC.restype = ctypes.c_void_p
        user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
        user32.PrintWindow.restype = ctypes.c_int
        user32.CreateWindowExW.argtypes = [
            ctypes.c_uint32,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        user32.CreateWindowExW.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_int
        user32.UpdateWindow.argtypes = [ctypes.c_void_p]
        user32.UpdateWindow.restype = ctypes.c_int

        gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
        gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi32.SelectObject.restype = ctypes.c_void_p
        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi32.DeleteObject.restype = ctypes.c_int
        gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        gdi32.DeleteDC.restype = ctypes.c_int

        rect = _RECT()
        if not user32.GetClientRect(client_hwnd, ctypes.byref(rect)):
            return None
        w = int(rect.right - rect.left)
        h = int(rect.bottom - rect.top)
        if w <= 0 or h <= 0:
            return None

        origin = _POINT(0, 0)
        if not user32.ClientToScreen(client_hwnd, ctypes.byref(origin)):
            return None

        window.update_idletasks()
        dc = user32.GetDC(client_hwnd)
        if not dc:
            return None
        mdc = None
        old_obj = None
        try:
            mdc = gdi32.CreateCompatibleDC(dc)
            hbmp = int(gdi32.CreateCompatibleBitmap(dc, w, h) or 0)
            if not mdc or not hbmp:
                if hbmp:
                    gdi32.DeleteObject(hbmp)
                    hbmp = 0
                return None
            old_obj = gdi32.SelectObject(mdc, hbmp)
            gdi32.BitBlt.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint32,
            ]
            gdi32.BitBlt.restype = ctypes.c_int
            SRCCOPY = 0x00CC0020
            captured = bool(gdi32.BitBlt(mdc, 0, 0, w, h, dc, 0, 0, SRCCOPY))
            if not captured:
                captured = bool(user32.PrintWindow(client_hwnd, mdc, 3))
            if not captured:
                gdi32.SelectObject(mdc, old_obj)
                old_obj = None
                gdi32.DeleteObject(hbmp)
                hbmp = 0
                return None
        finally:
            if old_obj and mdc:
                gdi32.SelectObject(mdc, old_obj)
            if mdc:
                gdi32.DeleteDC(mdc)
            user32.ReleaseDC(client_hwnd, dc)

        WS_POPUP = 0x80000000
        SS_BITMAP = 0x0000000E
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_NOACTIVATE = 0x08000000
        overlay_hwnd = int(
            user32.CreateWindowExW(
                WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
                "STATIC",
                "",
                WS_POPUP | SS_BITMAP,
                int(origin.x),
                int(origin.y),
                w,
                h,
                top_hwnd,
                0,
                0,
                0,
            )
            or 0
        )
        if not overlay_hwnd:
            gdi32.DeleteObject(hbmp)
            return None

        # Disable DWM open/close transitions on the overlay so it appears and vanishes in 1 frame.
        try:
            dwmapi.DwmSetWindowAttribute.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.c_uint,
            ]
            dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
            DWMWA_TRANSITIONS_FORCEDISABLED = 3
            disable_anim = ctypes.c_int(1)
            dwmapi.DwmSetWindowAttribute(
                overlay_hwnd,
                DWMWA_TRANSITIONS_FORCEDISABLED,
                ctypes.byref(disable_anim),
                ctypes.sizeof(disable_anim),
            )
        except Exception:
            pass

        STM_SETIMAGE = 0x0172
        IMAGE_BITMAP = 0
        SW_SHOWNOACTIVATE = 4
        user32.SendMessageW(overlay_hwnd, STM_SETIMAGE, IMAGE_BITMAP, hbmp)
        user32.ShowWindow(overlay_hwnd, SW_SHOWNOACTIVATE)
        user32.UpdateWindow(overlay_hwnd)
        _dwm_flush()
        return _FrozenWin32Overlay(overlay_hwnd, hbmp)
    except Exception:
        if overlay_hwnd or hbmp:
            _FrozenWin32Overlay(overlay_hwnd, hbmp).destroy()
        return None


def _apply_app_icon(window: tk.Misc) -> None:
    """Apply the coral-red YouWav .ico to a CTk or CTkToplevel title bar."""
    if not window.winfo_exists():
        return
    base = get_app_base_dir()
    for candidate in (
        base / "assets" / "youwav.ico",
        base / "_internal" / "assets" / "youwav.ico",
    ):
        if candidate.is_file():
            try:
                window.wm_iconbitmap(str(candidate))
            except Exception:
                pass
            return


EMPTY_QUEUE_STATUS = "Add a YouTube link to get started"


def format_tools_status(info: DiagnosticsInfo) -> tuple[str, bool]:
    """Return concise footer (warning_text, is_error) without dumping tool versions."""
    tool_display = (
        ("yt-dlp", info.yt_dlp),
        ("Deno", info.deno),
        ("FFmpeg", info.ffmpeg),
    )
    unavailable = [
        label for label, tool in tool_display if not tool.exists or not tool.ok
    ]
    if unavailable:
        return f"{', '.join(unavailable)} unavailable - see Diagnostics", True
    return "", False


class _Tooltip:
    """Lightweight hover tooltip for clarifying optional controls."""

    def __init__(self, widget: tk.Widget, text: str) -> None:
        self._widget = widget
        self._text = text
        self._tip: Optional[tk.Toplevel] = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def _show(self, _event: object = None) -> None:
        if self._tip is not None or not self._widget.winfo_exists():
            return
        x = self._widget.winfo_rootx() + 8
        y = self._widget.winfo_rooty() + self._widget.winfo_height() + 6
        tip = tk.Toplevel(self._widget)
        tip.wm_overrideredirect(True)
        tip.wm_geometry(f"+{x}+{y}")
        lbl = tk.Label(
            tip,
            text=self._text,
            background="#1F242D",
            foreground="#F0F6FC",
            relief="solid",
            borderwidth=1,
            padx=8,
            pady=4,
            font=("Segoe UI", 9),
        )
        lbl.pack()
        self._tip = tip

    def _hide(self, _event: object = None) -> None:
        if self._tip is not None:
            try:
                self._tip.destroy()
            except tk.TclError:
                pass
            self._tip = None


def format_output_metadata(
    output_path: Optional[str],
    output_format: Optional[str] = None,
) -> str:
    """Return concise completed-file metadata (e.g. '48.2 MB · WAV' or '124.5 MB · MP4')."""
    ext_label = ""
    if output_path:
        suffix = Path(output_path).suffix.lower()
        if suffix == ".mp4":
            ext_label = "MP4"
        elif suffix == ".wav":
            ext_label = "WAV"
    if not ext_label:
        ext_label = format_to_ui_label(output_format or "wav")

    if not output_path:
        return ext_label
    try:
        size = Path(output_path).stat().st_size
    except OSError:
        return ext_label
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB · {ext_label}"
    if size >= 1024:
        return f"{size / 1024:.0f} KB · {ext_label}"
    if size > 0:
        return f"{size} B · {ext_label}"
    return ext_label


def format_trim_summary(start: str, end: str) -> str:
    """Format a compact read-only trim summary for completed tracks."""
    s = start.strip()
    e = end.strip()
    if not s and not e:
        return "Full audio"
    return f"Trim: {s or '0:00'} - {e or 'End'}"


class MutedChevronOptionMenu(ctk.CTkOptionMenu):
    """CTkOptionMenu whose dropdown chevron uses a softer muted color instead of bright white."""

    def __init__(
        self,
        *args,
        arrow_color: tuple[str, str] = CHEVRON_COLOR,
        **kwargs,
    ) -> None:
        self._arrow_color = arrow_color
        super().__init__(*args, **kwargs)

    def _draw(self, no_color_updates: bool = False) -> None:
        super()._draw(no_color_updates=no_color_updates)
        if not no_color_updates:
            color = (
                self._text_color_disabled
                if self._state == tk.DISABLED
                else self._arrow_color
            )
            self._canvas.itemconfig("dropdown_arrow", fill=self._apply_appearance_mode(color))


def set_progress_bar(
    bar: ctk.CTkProgressBar,
    value: float,
    *,
    active_color: tuple[str, str] = ACTIVE_PROGRESS_COLOR,
) -> None:
    """Safely stop any indeterminate animation and set determinate progress without stuck fill."""
    try:
        bar.stop()
    except Exception:
        pass
    clamped = max(0.0, min(1.0, float(value)))
    bar.configure(mode="determinate")
    if clamped <= 0.0:
        bar.configure(progress_color=bar.cget("fg_color"))
        bar.set(0.0)
    else:
        bar.configure(progress_color=active_color)
        bar.set(clamped)


def start_progress_indeterminate(
    bar: ctk.CTkProgressBar,
    *,
    active_color: tuple[str, str] = ACTIVE_PROGRESS_COLOR,
) -> None:
    """Start a clean indeterminate animation on a CTkProgressBar."""
    bar.configure(mode="indeterminate", progress_color=active_color)
    bar.start()


def _rounded_rect_polygon(x0: float, y0: float, x1: float, y1: float, r: float) -> list[float]:
    """Return smooth-polygon vertices for a rounded rectangle on a Tk Canvas."""
    r = max(0.0, min(r, (x1 - x0) / 2.0, (y1 - y0) / 2.0))
    return [
        x0 + r, y0,
        x0 + r, y0,
        x1 - r, y0,
        x1 - r, y0,
        x1, y0,
        x1, y0 + r,
        x1, y0 + r,
        x1, y1 - r,
        x1, y1 - r,
        x1, y1,
        x1 - r, y1,
        x1 - r, y1,
        x0 + r, y1,
        x0 + r, y1,
        x0, y1,
        x0, y1 - r,
        x0, y1 - r,
        x0, y0 + r,
        x0, y0 + r,
        x0, y0,
    ]


class _CanvasSegmentedControl(ctk.CTkFrame):
    """Single-canvas icon+text segmented pill with zero Label boxes over Canvas."""

    def __init__(
        self,
        master: ctk.CTkBaseClass,
        segments: list[tuple[str, int]],
        command: Callable[[str], None],
        *,
        initial: str,
        height: int = 26,
        gap: int = 4,
    ) -> None:
        super().__init__(
            master,
            corner_radius=9,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            fg_color=CARD_BG,
        )
        self._segments = segments
        self._values = [label for label, _ in segments]
        self._command = command
        self._current = initial
        self._hovered: Optional[str] = None
        self._pressed: Optional[str] = None
        self._enabled = True
        self._seg_height = height
        self._seg_gap = gap
        self._hitboxes: list[tuple[str, float, float]] = []
        self._photo_refs: list[object] = []

        self._seg_canvas = tk.Canvas(
            self,
            highlightthickness=0,
            bd=0,
            relief="flat",
        )
        self._seg_canvas.grid(row=0, column=0, padx=3, pady=3)
        self._seg_canvas.bind("<Motion>", self._on_motion)
        self._seg_canvas.bind("<Leave>", self._on_leave)
        self._seg_canvas.bind("<ButtonPress-1>", self._on_press)
        self._seg_canvas.bind("<ButtonRelease-1>", self._on_release)

        self._redraw_segments()

    def _icon_for(self, label: str, active: bool) -> Optional[ctk.CTkImage]:
        return None

    def _resolve_color(self, color: tuple[str, str] | str) -> str:
        return self._apply_appearance_mode(color)

    def _segment_at(self, x: float) -> Optional[str]:
        for label, x0, x1 in self._hitboxes:
            if x0 <= x <= x1:
                return label
        return None

    def _on_motion(self, event: tk.Event) -> None:
        if not self._enabled:
            if self._hovered is not None:
                self._hovered = None
                self._redraw_segments()
            self._seg_canvas.configure(cursor="arrow")
            return
        hit = self._segment_at(event.x)
        self._seg_canvas.configure(cursor="hand2" if hit is not None else "arrow")
        if hit != self._hovered:
            self._hovered = hit
            self._redraw_segments()

    def _on_leave(self, _event: object = None) -> None:
        self._pressed = None
        if self._hovered is not None:
            self._hovered = None
            self._redraw_segments()

    def _on_press(self, event: tk.Event) -> None:
        if not self._enabled:
            return
        self._pressed = self._segment_at(event.x)

    def _on_release(self, event: tk.Event) -> None:
        if not self._enabled:
            self._pressed = None
            return
        target = self._segment_at(event.x)
        pressed = self._pressed
        self._pressed = None
        if target is not None and target == pressed:
            self._select(target)

    def _select(self, mode: str) -> None:
        if not self._enabled or mode == self._current:
            return
        self._current = mode
        self._command(mode)

    def set(self, value: str) -> None:
        if value in self._values:
            self._current = value
            self._redraw_segments()

    def get(self) -> str:
        return self._current

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if not enabled:
            self._hovered = None
            self._pressed = None
            self._seg_canvas.configure(cursor="arrow")
        self._redraw_segments()

    def cget(self, attribute_name: str):
        if attribute_name == "values":
            return list(self._values)
        return super().cget(attribute_name)

    def _set_appearance_mode(self, mode_string: str) -> None:
        super()._set_appearance_mode(mode_string)
        self._redraw_segments()

    def _set_scaling(self, *args, **kwargs) -> None:
        super()._set_scaling(*args, **kwargs)
        self._redraw_segments()

    def _redraw_segments(self) -> None:
        if not hasattr(self, "_seg_canvas") or not self._seg_canvas.winfo_exists():
            return
        scale = float(self._get_widget_scaling())
        mode = self._get_appearance_mode()
        gap = max(2, round(self._seg_gap * scale))
        seg_h = max(18, round(self._seg_height * scale))
        radius = max(3, round(6 * scale))
        icon_gap = max(4, round(5 * scale))
        font_px = -max(9, round(11 * scale))
        font_spec = ("Segoe UI", font_px, "bold")

        total_w = 0
        widths: list[int] = []
        for idx, (_, w_logical) in enumerate(self._segments):
            sw = max(36, round(w_logical * scale))
            widths.append(sw)
            total_w += sw + (gap if idx > 0 else 0)

        bg_hex = self._resolve_color(CARD_BG)
        self._seg_canvas.configure(width=total_w, height=seg_h, bg=bg_hex)
        self._seg_canvas.delete("all")
        self._hitboxes = []
        self._photo_refs = []

        active_fill = self._resolve_color(("#E2E8F0", "#2A313C"))
        active_hover = self._resolve_color(("#D8DEE4", "#323A46"))
        inactive_hover = self._resolve_color(("#EEF2F6", "#1F242D"))
        active_text = self._resolve_color(TEXT_PRIMARY)
        inactive_text = self._resolve_color(TEXT_MUTED)
        disabled_text = self._resolve_color(TEXT_DISABLED)

        x = 0
        cy = seg_h / 2.0
        for (label, _), sw in zip(self._segments, widths):
            x0, x1 = float(x), float(x + sw)
            self._hitboxes.append((label, x0, x1))
            is_active = label == self._current
            is_hovered = self._enabled and (label == self._hovered)

            if is_active:
                fill = active_hover if is_hovered else active_fill
                text_color = active_text if self._enabled else disabled_text
            else:
                fill = inactive_hover if is_hovered else ""
                text_color = inactive_text if self._enabled else disabled_text

            if fill:
                pts = _rounded_rect_polygon(x0, 0.0, x1, float(seg_h), float(radius))
                self._seg_canvas.create_polygon(pts, smooth=True, fill=fill, outline="")

            ctk_img = self._icon_for(label, is_active)
            photo = None
            icon_w = 0
            if ctk_img is not None:
                photo = ctk_img.create_scaled_photo_image(scale, mode)
                self._photo_refs.append(photo)
                icon_w = photo.width()

            # Measure text width on canvas to center icon + text as one crisp group.
            txt_id = self._seg_canvas.create_text(
                0, cy, text=label, font=font_spec, fill=text_color, anchor="w"
            )
            bbox = self._seg_canvas.bbox(txt_id)
            text_w = (bbox[2] - bbox[0]) if bbox else 0
            group_w = icon_w + (icon_gap if photo is not None else 0) + text_w
            start_x = x0 + (sw - group_w) / 2.0

            if photo is not None:
                self._seg_canvas.create_image(
                    start_x + icon_w / 2.0, cy, image=photo, anchor="center"
                )
                text_x = start_x + icon_w + icon_gap
            else:
                text_x = start_x
            self._seg_canvas.coords(txt_id, text_x, cy)

            x += sw + gap


class ThemeSegmentedControl(_CanvasSegmentedControl):
    """Compact icon-enabled segmented pill for Dark / Light / System theme selection."""

    def __init__(
        self,
        master: ctk.CTkBaseClass,
        icons: IconSet,
        command: Callable[[str], None],
    ) -> None:
        self._icon_map = {
            "Dark": icons.moon,
            "Light": icons.sun,
            "System": icons.monitor,
        }
        super().__init__(
            master,
            segments=[("Dark", 68), ("Light", 68), ("System", 76)],
            command=command,
            initial="Dark",
        )

    def _icon_for(self, label: str, active: bool) -> Optional[ctk.CTkImage]:
        return self._icon_map.get(label)


class FormatSegmentedControl(_CanvasSegmentedControl):
    """Compact icon-enabled segmented toggle for WAV / MP4 output format selection."""

    def __init__(
        self,
        master: ctk.CTkBaseClass,
        icons: IconSet,
        command: Callable[[str], None],
    ) -> None:
        self._active_icons = {
            "WAV": icons.waveform_active,
            "MP4": icons.video_active,
        }
        self._muted_icons = {
            "WAV": icons.waveform_muted,
            "MP4": icons.video_muted,
        }
        super().__init__(
            master,
            segments=[("WAV", 68), ("MP4", 68)],
            command=command,
            initial="WAV",
        )

    def _icon_for(self, label: str, active: bool) -> Optional[ctk.CTkImage]:
        return self._active_icons.get(label) if active else self._muted_icons.get(label)

    def _select(self, mode: str) -> None:
        if not self._enabled or mode == self._current:
            return
        self.set(mode)
        self._command(mode)

    def set(self, value: str) -> None:
        upper = value.strip().upper()
        if upper in self._values:
            self._current = upper
            self._redraw_segments()


class AboutDiagnosticsDialog(ctk.CTkToplevel):
    """Modal window showing bundled tool versions, yt-dlp self-updater, last error, and licenses."""

    def _windows_set_titlebar_color(self, color_mode: str) -> None:
        _set_windows_titlebar_inplace(self, color_mode)

    def _sync_windows_titlebar(self) -> None:
        if self.winfo_exists():
            _set_windows_titlebar_inplace(self, ctk.get_appearance_mode())

    def __init__(self, master: YouTubeToWavApp) -> None:
        super().__init__(master)
        self._parent_app = master
        self.title(f"About {APP_NAME}")
        self.geometry("740x580")
        self.minsize(660, 500)
        self.configure(fg_color=WINDOW_BG)
        self.transient(master)
        self.update_idletasks()
        _apply_app_icon(self)
        self._sync_windows_titlebar()
        self.after(50, self._sync_windows_titlebar)
        self.after(250, lambda: _apply_app_icon(self))
        self.grab_set()

        self._diagnostics: Optional[DiagnosticsInfo] = None
        self._is_updating = False
        self._is_checking_app_update = False
        self._is_app_updating = False
        self._is_checking_ytdlp_update = False
        self._dialog_closed = False
        self._app_update_state = "checking"
        self._ytdlp_update_state = "checking"
        self._ytdlp_latest_version: Optional[str] = None
        self._ytdlp_check_error: Optional[str] = None
        self._pending_release: Optional[ReleaseInfo] = None
        self._app_update_cancel = threading.Event()
        self._custom_log_active = False

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Header
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(16, 6))
        header.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            header,
            text="",
            image=master.icons.app_logo,
        ).grid(row=0, column=0, rowspan=2, padx=(0, 12), sticky="w")

        title_row = ctk.CTkFrame(header, fg_color="transparent")
        title_row.grid(row=0, column=1, sticky="w")

        ctk.CTkLabel(
            title_row,
            text=APP_NAME,
            font=ctk.CTkFont(family="Segoe UI", size=19, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        self.version_badge_lbl = ctk.CTkLabel(
            title_row,
            text=f"v{APP_VERSION}",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
            fg_color=("#E5EBF2", "#1F242D"),
            corner_radius=6,
            padx=8,
            pady=2,
        )
        self.version_badge_lbl.grid(row=0, column=1, sticky="w", padx=(8, 0), pady=(2, 0))

        ctk.CTkLabel(
            header,
            text=APP_DESCRIPTION,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
            anchor="w",
        ).grid(row=1, column=1, sticky="w")

        self.update_slot = ctk.CTkFrame(header, fg_color="transparent", height=32)
        self.update_slot.grid(row=0, column=2, rowspan=2, sticky="e", padx=(12, 0))
        self.update_slot.grid_rowconfigure(0, minsize=32)

        # States 1 & 2: Checking ("Checking app updates...") / Up to date ("✓ App up to date")
        self.app_update_status_lbl = ctk.CTkLabel(
            self.update_slot,
            text="Checking app updates...",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
            anchor="e",
        )

        # State 3: Update available ("Update App to vX.Y.Z" with download icon)
        self.app_update_action_btn = ctk.CTkButton(
            self.update_slot,
            text="Update App",
            image=master.icons.download_white,
            compound="left",
            height=32,
            corner_radius=8,
            fg_color=PRIMARY_RED,
            hover_color=PRIMARY_RED_HOVER,
            border_width=0,
            text_color="#FFFFFF",
            text_color_disabled="#FFFFFF",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._on_app_update_action,
        )

        # State 4: Offline / Error ("Couldn't check app updates" + inline Retry)
        self.app_update_error_row = ctk.CTkFrame(self.update_slot, fg_color="transparent")
        self.app_update_error_lbl = ctk.CTkLabel(
            self.app_update_error_row,
            text="Couldn't check app updates",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
            anchor="e",
        )
        self.app_update_error_lbl.grid(row=0, column=0, sticky="e", padx=(0, 8))

        self.app_update_retry_btn = ctk.CTkButton(
            self.app_update_error_row,
            text="Retry",
            width=54,
            height=26,
            corner_radius=6,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_PRIMARY,
            text_color_disabled=TEXT_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=lambda: self._start_app_update_check(force_refresh=True),
        )
        self.app_update_retry_btn.grid(row=0, column=1, sticky="e")

        self._render_update_slot_state("checking")
        self.protocol("WM_DELETE_WINDOW", self._on_dialog_close)

        # Tabs
        self.tabs = ctk.CTkTabview(
            self,
            corner_radius=10,
            fg_color=CARD_BG,
            border_width=1,
            border_color=CARD_BORDER,
            segmented_button_fg_color=INPUT_BG,
            segmented_button_selected_color=("#E2E8F0", "#2A313C"),
            segmented_button_selected_hover_color=("#D8DEE4", "#323A46"),
            segmented_button_unselected_color=INPUT_BG,
            segmented_button_unselected_hover_color=BTN_SEC_HOVER,
            text_color=TEXT_PRIMARY,
        )
        self.tabs.grid(row=1, column=0, sticky="nsew", padx=18, pady=(4, 12))
        self.updates_tab = self.tabs.add("Updates & Status")
        self.diag_tab = self.tabs.add("Diagnostics")
        self.legal_tab = self.tabs.add("License & Notices")

        self._build_updates_tab()
        self._build_diagnostics_tab()
        self._build_legal_tab()
        self.tabs.set("Updates & Status")

        # Footer close button
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 14))
        footer.grid_columnconfigure(0, weight=1)

        ctk.CTkButton(
            footer,
            text="Close",
            width=96,
            height=32,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._on_dialog_close,
        ).grid(row=0, column=1, sticky="e")

        self.refresh_diagnostics()
        self._start_app_update_check(force_refresh=False)
        self._start_ytdlp_update_check(force_refresh=False)

    def _build_updates_tab(self) -> None:
        self.updates_tab.grid_columnconfigure(0, weight=1)

        # Card 1: System Health summary (no raw paths or build hashes)
        health_card = ctk.CTkFrame(
            self.updates_tab,
            corner_radius=10,
            border_width=1,
            border_color=CARD_BORDER,
            fg_color=INNER_BG,
        )
        health_card.grid(row=0, column=0, sticky="ew", padx=6, pady=(8, 12))
        health_card.grid_columnconfigure(0, weight=1)

        health_top = ctk.CTkFrame(health_card, fg_color="transparent")
        health_top.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        health_top.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            health_top,
            text="System Health",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        self.health_summary_lbl = ctk.CTkLabel(
            health_top,
            text="Checking bundled tools...",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_MUTED,
            anchor="e",
        )
        self.health_summary_lbl.grid(row=0, column=1, sticky="e")

        self.health_detail_lbl = ctk.CTkLabel(
            health_card,
            text="Verifying bundled yt-dlp, Deno, and FFmpeg components...",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
            anchor="w",
            justify="left",
        )
        self.health_detail_lbl.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))

        # Card 2: YouTube Engine (yt-dlp)
        engine_card = ctk.CTkFrame(
            self.updates_tab,
            corner_radius=10,
            border_width=1,
            border_color=CARD_BORDER,
            fg_color=INNER_BG,
        )
        engine_card.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 12))
        engine_card.grid_columnconfigure(0, weight=1)

        engine_top = ctk.CTkFrame(engine_card, fg_color="transparent")
        engine_top.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        engine_top.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            engine_top,
            text="YouTube Engine (yt-dlp)",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        self.ytdlp_overview_ver_lbl = ctk.CTkLabel(
            engine_top,
            text="Checking...",
            font=ctk.CTkFont(family="Consolas", size=11),
            text_color=TEXT_MUTED,
            anchor="e",
        )
        self.ytdlp_overview_ver_lbl.grid(row=0, column=1, sticky="e")

        ctk.CTkLabel(
            engine_card,
            text="Keeps YouTube extraction working smoothly when YouTube changes stream formats.",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
            anchor="w",
            justify="left",
        ).grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))

        engine_actions = ctk.CTkFrame(engine_card, fg_color="transparent")
        engine_actions.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 12))
        engine_actions.grid_columnconfigure(2, weight=1)

        self.update_ytdlp_btn = ctk.CTkButton(
            engine_actions,
            text="Checking yt-dlp...",
            image=self._parent_app.icons.download_disabled,
            compound="left",
            width=212,
            height=32,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_DISABLED,
            text_color_disabled=TEXT_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            state="disabled",
            command=self._on_update_ytdlp,
        )
        self.update_ytdlp_btn.grid(row=0, column=0, padx=(0, 8), sticky="w")

        self.updates_refresh_btn = ctk.CTkButton(
            engine_actions,
            text="Refresh",
            image=self._parent_app.icons.refresh,
            compound="left",
            width=96,
            height=32,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_PRIMARY,
            text_color_disabled=TEXT_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._on_updates_refresh_clicked,
        )
        self.updates_refresh_btn.grid(row=0, column=1, sticky="w")

        # Live progress/status area shown only during active app downloads or yt-dlp updates
        self.updates_activity_frame = ctk.CTkFrame(
            self.updates_tab, fg_color="transparent"
        )
        self.updates_activity_frame.grid_columnconfigure(0, weight=1)

        self.updates_activity_lbl = ctk.CTkLabel(
            self.updates_activity_frame,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.updates_activity_lbl.grid(row=0, column=0, sticky="ew", pady=(0, 6))

        self.app_update_progress = ctk.CTkProgressBar(
            self.updates_activity_frame,
            height=6,
            corner_radius=3,
            fg_color=TRACK_BAR_BG,
            progress_color=ACTIVE_PROGRESS_COLOR,
        )
        set_progress_bar(self.app_update_progress, 0.0)
        self.app_update_progress.grid(row=1, column=0, sticky="ew")

    def _build_diagnostics_tab(self) -> None:
        self.diag_tab.grid_columnconfigure(0, weight=1)
        self.diag_tab.grid_rowconfigure(2, weight=1)

        env_card = ctk.CTkFrame(
            self.diag_tab,
            corner_radius=8,
            border_width=1,
            border_color=CARD_BORDER,
            fg_color=INNER_BG,
        )
        env_card.grid(row=0, column=0, sticky="ew", padx=6, pady=(6, 10))
        env_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            env_card,
            text="Install Folder:",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_MUTED,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=(12, 8), pady=(10, 4))
        self.install_dir_lbl = ctk.CTkLabel(
            env_card,
            text="Checking...",
            font=ctk.CTkFont(family="Consolas", size=11),
            text_color=TEXT_LABEL,
            anchor="w",
        )
        self.install_dir_lbl.grid(row=0, column=1, sticky="ew", padx=(0, 12), pady=(10, 4))

        ctk.CTkLabel(
            env_card,
            text="Bundled bin/:",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_MUTED,
            anchor="w",
        ).grid(row=1, column=0, sticky="w", padx=(12, 8), pady=(2, 10))
        self.bin_dir_lbl = ctk.CTkLabel(
            env_card,
            text="Checking...",
            font=ctk.CTkFont(family="Consolas", size=11),
            text_color=TEXT_LABEL,
            anchor="w",
        )
        self.bin_dir_lbl.grid(row=1, column=1, sticky="ew", padx=(0, 12), pady=(2, 10))

        self.writable_badge = ctk.CTkLabel(
            env_card,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        )
        self.writable_badge.grid(row=1, column=2, sticky="e", padx=(0, 12), pady=(2, 10))

        tools_card = ctk.CTkFrame(
            self.diag_tab,
            corner_radius=8,
            border_width=1,
            border_color=CARD_BORDER,
            fg_color=INNER_BG,
        )
        tools_card.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 10))
        tools_card.grid_columnconfigure(2, weight=1)

        col_pads = ((14, 16), (4, 28), (4, 14))
        for col, (text, pad) in enumerate(
            zip(("Component", "Version", "Resolved Path"), col_pads)
        ):
            ctk.CTkLabel(
                tools_card,
                text=text,
                font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                text_color=TEXT_MUTED,
                anchor="w",
            ).grid(row=0, column=col, sticky="w", padx=pad, pady=(10, 4))

        self._tool_labels: dict[str, tuple[ctk.CTkLabel, ctk.CTkLabel]] = {}
        for idx, (key, display) in enumerate(
            [("yt_dlp", "yt-dlp"), ("deno", "Deno"), ("ffmpeg", "FFmpeg")], start=1
        ):
            ctk.CTkLabel(
                tools_card,
                text=display,
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                text_color=TEXT_PRIMARY,
                anchor="w",
            ).grid(row=idx, column=0, sticky="w", padx=col_pads[0], pady=5)

            ver_lbl = ctk.CTkLabel(
                tools_card,
                text="Checking...",
                font=ctk.CTkFont(family="Consolas", size=11),
                anchor="w",
            )
            ver_lbl.grid(row=idx, column=1, sticky="w", padx=col_pads[1], pady=5)

            path_lbl = ctk.CTkLabel(
                tools_card,
                text="",
                font=ctk.CTkFont(family="Consolas", size=10),
                text_color=TEXT_MUTED,
                anchor="w",
            )
            path_lbl.grid(row=idx, column=2, sticky="ew", padx=col_pads[2], pady=5)
            self._tool_labels[key] = (ver_lbl, path_lbl)

        ctk.CTkFrame(tools_card, height=4, fg_color="transparent").grid(
            row=4, column=0, columnspan=3
        )

        actions = ctk.CTkFrame(self.diag_tab, fg_color="transparent")
        actions.grid(row=2, column=0, sticky="nsew", padx=6, pady=(0, 4))
        actions.grid_columnconfigure(0, weight=1)
        actions.grid_rowconfigure(1, weight=1)

        btn_row = ctk.CTkFrame(actions, fg_color="transparent")
        btn_row.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        btn_row.grid_columnconfigure(3, weight=1)

        self.refresh_btn = ctk.CTkButton(
            btn_row,
            text="Refresh",
            image=self._parent_app.icons.refresh,
            compound="left",
            width=94,
            height=32,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_PRIMARY,
            text_color_disabled=TEXT_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._on_refresh_clicked,
        )
        self.refresh_btn.grid(row=0, column=0, padx=(0, 8))

        self.copy_log_btn = ctk.CTkButton(
            btn_row,
            text="Copy Log / Error",
            image=self._parent_app.icons.clipboard,
            compound="left",
            width=144,
            height=32,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_LABEL,
            text_color_disabled=TEXT_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._copy_log_output,
        )
        self.copy_log_btn.grid(row=0, column=1, padx=(0, 8))

        self.copy_btn = ctk.CTkButton(
            btn_row,
            text="Copy Report",
            image=self._parent_app.icons.file_text,
            compound="left",
            width=120,
            height=32,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_LABEL,
            text_color_disabled=TEXT_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._copy_report,
        )
        self.copy_btn.grid(row=0, column=2)

        self.update_log = ctk.CTkTextbox(
            actions,
            height=105,
            corner_radius=8,
            fg_color=INPUT_BG,
            border_width=1,
            border_color=INPUT_BORDER,
            text_color=TEXT_LABEL,
            font=ctk.CTkFont(family="Consolas", size=11),
            wrap="word",
        )
        self.update_log.grid(row=1, column=0, sticky="nsew")
        self._set_log_text(
            "Bundled binaries are resolved explicitly from bin/ without relying on system PATH.\n"
            "yt-dlp updates automatically check yt-dlp/yt-dlp@latest."
        )

    def _build_legal_tab(self) -> None:
        self.legal_tab.grid_columnconfigure(0, weight=1)
        self.legal_tab.grid_rowconfigure(0, weight=1)

        license_text = read_bundled_doc("LICENSE")
        notices_text = read_bundled_doc("THIRD_PARTY_NOTICES.md")
        combined = (
            f"=== {APP_NAME} LICENSE ===\n\n"
            f"{license_text.strip()}\n\n"
            f"{'=' * 60}\n\n"
            f"{notices_text.strip()}\n"
        )

        self.legal_box = ctk.CTkTextbox(
            self.legal_tab,
            corner_radius=8,
            fg_color=INPUT_BG,
            border_width=1,
            border_color=INPUT_BORDER,
            text_color=TEXT_LABEL,
            font=ctk.CTkFont(family="Consolas", size=11),
            wrap="word",
        )
        self.legal_box.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        self.legal_box.insert("1.0", combined)
        self.legal_box.configure(state="disabled")

    def _set_log_text(self, text: str) -> None:
        self.update_log.configure(state="normal")
        self.update_log.delete("1.0", "end")
        self.update_log.insert("1.0", text)
        self.update_log.configure(state="disabled")

    def get_log_text(self) -> str:
        return self.update_log.get("1.0", "end").strip()

    def refresh_diagnostics(self) -> None:
        self.refresh_btn.configure(state="disabled")
        self.updates_refresh_btn.configure(state="disabled")

        def worker() -> None:
            info = get_diagnostics()
            self._safe_after(lambda: self._apply_diagnostics(info))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_diagnostics(self, info: DiagnosticsInfo) -> None:
        if not self.winfo_exists():
            return
        self._diagnostics = info
        self.refresh_btn.configure(state="normal")
        self.updates_refresh_btn.configure(state="normal")

        self.install_dir_lbl.configure(text=str(info.install_dir))
        self.bin_dir_lbl.configure(text=str(info.bin_dir))
        if info.bin_writable:
            self.writable_badge.configure(
                text="Writable ✓", text_color=SUCCESS_STATUS_COLOR
            )
        else:
            self.writable_badge.configure(
                text="Read-only ✗", text_color=ERROR_STATUS_COLOR
            )

        unavailable: list[str] = []
        for key, tool in (
            ("yt_dlp", info.yt_dlp),
            ("deno", info.deno),
            ("ffmpeg", info.ffmpeg),
        ):
            ver_lbl, path_lbl = self._tool_labels[key]
            healthy = tool.exists and tool.ok
            if not healthy:
                unavailable.append(tool.name)
            ver_color = SUCCESS_STATUS_COLOR if healthy else ERROR_STATUS_COLOR
            ver_lbl.configure(text=tool.version, text_color=ver_color)
            path_lbl.configure(text=str(tool.path))

        # Update System Health summary card on Updates & Status tab
        if not unavailable and info.bin_writable:
            self.health_summary_lbl.configure(
                text="✓ All bundled tools ready",
                text_color=SUCCESS_STATUS_COLOR,
            )
            self.health_detail_lbl.configure(
                text="yt-dlp, Deno, and FFmpeg are installed and ready for WAV and MP4 conversions.",
                text_color=TEXT_MUTED,
            )
        elif unavailable:
            self.health_summary_lbl.configure(
                text=f"⚠ {', '.join(unavailable)} unavailable",
                text_color=ERROR_STATUS_COLOR,
            )
            self.health_detail_lbl.configure(
                text="Some bundled components could not be verified. Open the Diagnostics tab for details.",
                text_color=TEXT_MUTED,
            )
        else:
            self.health_summary_lbl.configure(
                text="⚠ Bundled folder is read-only",
                text_color=("#B45309", "#D29922"),
            )
            self.health_detail_lbl.configure(
                text="Conversions work, but in-app yt-dlp updates need write access. Open Diagnostics for details.",
                text_color=TEXT_MUTED,
            )

        self._reconcile_ytdlp_update_ui()

        if not self._custom_log_active:
            sections: list[str] = []
            if info.last_error:
                sections.append(f"Last yt-dlp / FFmpeg Error:\n{info.last_error}")
            if info.recent_logs:
                recent_block = "\n".join(info.recent_logs[-8:])
                sections.append(f"Recent Stream & FFmpeg Logs:\n{recent_block}")
            if sections:
                self._set_log_text("\n\n".join(sections))
            else:
                self._set_log_text(
                    "No tool errors or conversions recorded in this session.\n"
                    "Bundled binaries are resolved explicitly from bin/ without relying on system PATH."
                )

    def _safe_after(self, callback: Callable[[], None]) -> None:
        """Schedule a UI callback only while the dialog is still alive."""
        if self._dialog_closed:
            return
        try:
            if not self.winfo_exists():
                return
            self.after(0, self._run_if_alive, callback)
        except (tk.TclError, RuntimeError):
            pass

    def _run_if_alive(self, callback: Callable[[], None]) -> None:
        if self._dialog_closed:
            return
        try:
            if not self.winfo_exists():
                return
            callback()
        except tk.TclError:
            pass

    def destroy(self) -> None:
        self._dialog_closed = True
        self._app_update_cancel.set()
        super().destroy()

    def _on_dialog_close(self) -> None:
        self.destroy()

    def _set_app_update_progress_visible(
        self,
        visible: bool,
        *,
        status_text: str = "",
        color: tuple[str, str] = TEXT_MUTED,
    ) -> None:
        if visible:
            self.updates_activity_lbl.configure(text=status_text, text_color=color)
            self.updates_activity_frame.grid(row=2, column=0, sticky="ew", padx=6, pady=(0, 8))
        else:
            set_progress_bar(self.app_update_progress, 0.0)
            self.updates_activity_lbl.configure(text="")
            self.updates_activity_frame.grid_remove()

    def _render_update_slot_state(
        self,
        state: str,
        *,
        release: Optional[ReleaseInfo] = None,
    ) -> None:
        """Switch the header update slot cleanly between Checking, Up to date, Update available, and Error."""
        if self._dialog_closed or not self.winfo_exists():
            return
        self._app_update_state = state
        self.app_update_status_lbl.grid_remove()
        self.app_update_action_btn.grid_remove()
        self.app_update_error_row.grid_remove()

        if state == "checking":
            self.app_update_status_lbl.configure(
                text="Checking app updates...",
                font=ctk.CTkFont(family="Segoe UI", size=12),
                text_color=TEXT_MUTED,
            )
            self.app_update_status_lbl.grid(row=0, column=0, sticky="e")
        elif state == "up_to_date":
            self.app_update_status_lbl.configure(
                text="✓ App up to date",
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                text_color=SUCCESS_STATUS_COLOR,
            )
            self.app_update_status_lbl.grid(row=0, column=0, sticky="e")
        elif state == "update_available":
            target = release or self._pending_release
            label = f"Update App to v{target.version}" if target is not None else "Update App"
            self.app_update_action_btn.configure(
                state="normal",
                text=label,
                image=self._parent_app.icons.download_white,
            )
            self.app_update_action_btn.grid(row=0, column=0, sticky="e")
        else:
            self.app_update_error_row.grid(row=0, column=0, sticky="e")

    def _start_app_update_check(self, *, force_refresh: bool = False) -> None:
        if self._dialog_closed or self._is_checking_app_update or self._is_app_updating:
            return
        self._is_checking_app_update = True
        self._render_update_slot_state("checking")

        def worker() -> None:
            result = check_for_updates(
                current_version=APP_VERSION,
                force_refresh=force_refresh,
            )
            self._safe_after(lambda r=result: self._on_app_update_check_done(r))

        threading.Thread(target=worker, daemon=True).start()

    def _on_app_update_check_done(self, result: UpdateCheckResult) -> None:
        if self._dialog_closed or not self.winfo_exists():
            return
        self._is_checking_app_update = False

        if result.error:
            self._pending_release = None
            self._render_update_slot_state("error")
            return

        if not result.update_available or result.latest is None:
            self._pending_release = None
            self._render_update_slot_state("up_to_date")
            return

        self._pending_release = result.latest
        self._render_update_slot_state("update_available", release=result.latest)

    def _on_app_update_action(self) -> None:
        if self._is_app_updating or self._is_updating or self._pending_release is None:
            return
        self._prompt_and_start_app_update(self._pending_release)

    def _prompt_and_start_app_update(self, release: ReleaseInfo) -> None:
        if not is_installed_windows_app():
            open_page = messagebox.askyesno(
                "Update Available",
                f"{APP_NAME} v{release.version} is available (current: v{APP_VERSION}).\n\n"
                "This copy is running in portable or development mode rather than an installed app.\n"
                "Open the GitHub Releases page in your browser to download it?",
            )
            if open_page:
                webbrowser.open(release.html_url)
            return

        if self._parent_app._is_converting or self._parent_app._is_fetching:
            messagebox.showwarning(
                "Busy",
                f"{APP_NAME} v{release.version} is available, but metadata fetching or conversions are still running.\n\n"
                "Wait for them to finish, then click 'Update to v"
                f"{release.version}' to install.",
            )
            return

        proceed = messagebox.askyesno(
            "Update Available",
            f"{APP_NAME} v{release.version} is available (installed: v{APP_VERSION}).\n\n"
            "Download, verify SHA-256, install silently, and relaunch YouWav now?",
        )
        if proceed:
            self._start_app_update_download(release)

    def _start_app_update_download(self, release: ReleaseInfo) -> None:
        if self._is_app_updating or self._is_updating:
            return
        if self._parent_app._is_converting or self._parent_app._is_fetching:
            messagebox.showwarning(
                "Busy",
                "Please wait for active metadata fetching or conversions to finish before updating.",
            )
            return

        self._is_app_updating = True
        self._custom_log_active = True
        self._app_update_cancel.clear()
        self.tabs.set("Updates & Status")
        self.app_update_action_btn.configure(state="disabled", text="Downloading...")
        self.update_ytdlp_btn.configure(state="disabled")
        self._set_app_update_progress_visible(
            True,
            status_text=f"Downloading {APP_NAME} v{release.version}...",
        )
        set_progress_bar(self.app_update_progress, 0.0)
        self._set_log_text(
            f"Downloading {release.installer_name} and SHA256SUMS.txt from GitHub Releases...\n"
        )

        last_ui_tick = [0.0]

        def on_progress(done_bytes: int, total_bytes: int) -> None:
            now = time.monotonic()
            if total_bytes > 0 and done_bytes < total_bytes and (now - last_ui_tick[0]) < 0.1:
                return
            last_ui_tick[0] = now
            frac = (done_bytes / total_bytes) if total_bytes > 0 else 0.0
            done_mb = done_bytes / (1024 * 1024)
            total_mb = total_bytes / (1024 * 1024) if total_bytes > 0 else 0.0

            def _apply() -> None:
                if not self._is_app_updating:
                    return
                if total_bytes > 0:
                    set_progress_bar(self.app_update_progress, frac)
                    pct = int(min(100, round(frac * 100)))
                    self.app_update_action_btn.configure(text=f"Downloading {pct}%")
                    self.updates_activity_lbl.configure(
                        text=f"Downloading {APP_NAME} v{release.version}: {done_mb:.1f} / {total_mb:.1f} MB ({pct}%)"
                    )
                    self._set_log_text(
                        f"Downloading {release.installer_name}: {done_mb:.1f} / {total_mb:.1f} MB ({pct}%)..."
                    )
                else:
                    self.updates_activity_lbl.configure(
                        text=f"Downloading {APP_NAME} v{release.version}: {done_mb:.1f} MB..."
                    )
                    self._set_log_text(
                        f"Downloading {release.installer_name}: {done_mb:.1f} MB..."
                    )

            self._safe_after(_apply)

        def worker() -> None:
            try:
                installer_path = download_verified_installer(
                    release,
                    progress_cb=on_progress,
                    cancel_event=self._app_update_cancel,
                )
                self._safe_after(lambda p=installer_path: self._on_app_update_ready(release, p))
            except UpdateCancelled:
                self._safe_after(self._on_app_update_cancelled)
            except Exception as exc:
                msg = _redact_user_home(str(exc))
                self._safe_after(lambda m=msg: self._on_app_update_failed(m))

        threading.Thread(target=worker, daemon=True).start()

    def _on_app_update_ready(self, release: ReleaseInfo, installer_path: Path) -> None:
        if self._dialog_closed or not self.winfo_exists():
            return
        set_progress_bar(self.app_update_progress, 1.0, active_color=DONE_PROGRESS_COLOR)
        self.app_update_action_btn.configure(state="disabled", text="Installing...")
        self._set_app_update_progress_visible(
            True,
            status_text=f"Verified! Installing {APP_NAME} v{release.version} and relaunching...",
            color=SUCCESS_STATUS_COLOR,
        )
        self._set_log_text(
            f"[VERIFIED]\n"
            f"SHA-256 checksum verified for {release.installer_name}.\n"
            f"Starting silent installer and closing {APP_NAME} to complete update..."
        )
        try:
            launch_silent_installer(installer_path)
        except Exception as exc:
            self._on_app_update_failed(_redact_user_home(str(exc)))
            return
        # Close YouWav promptly so Inno Setup can replace files and relaunch the updated build.
        self._parent_app.after(150, self._parent_app.destroy)

    def _on_app_update_cancelled(self) -> None:
        if self._dialog_closed or not self.winfo_exists():
            return
        self._is_app_updating = False
        self._set_app_update_progress_visible(False)
        self._render_update_slot_state("update_available")
        self._reconcile_ytdlp_update_ui()
        self._set_log_text("[CANCELLED]\nApp update download was cancelled.")

    def _on_app_update_failed(self, error_text: str) -> None:
        if self._dialog_closed or not self.winfo_exists():
            return
        self._is_app_updating = False
        self._set_app_update_progress_visible(False)
        self._render_update_slot_state("update_available")
        self._reconcile_ytdlp_update_ui()
        self._set_log_text(f"[FAILED]\n{error_text}")

    def _on_updates_refresh_clicked(self) -> None:
        self.refresh_diagnostics()
        self._start_app_update_check(force_refresh=True)
        self._start_ytdlp_update_check(force_refresh=True)

    def _on_refresh_clicked(self) -> None:
        self.refresh_diagnostics()
        self._start_ytdlp_update_check(force_refresh=True)

    def _start_ytdlp_update_check(self, *, force_refresh: bool = False) -> None:
        if self._dialog_closed or self._is_checking_ytdlp_update or self._is_updating:
            return
        self._is_checking_ytdlp_update = True
        self._ytdlp_check_error = None
        self._ytdlp_latest_version = None
        self._render_ytdlp_update_state("checking")

        current_ver = (
            self._diagnostics.yt_dlp.version if self._diagnostics is not None else ""
        )

        def worker() -> None:
            result = check_yt_dlp_update(
                current_version=current_ver,
                force_refresh=force_refresh,
            )
            self._safe_after(lambda r=result: self._on_ytdlp_update_check_done(r))

        threading.Thread(target=worker, daemon=True).start()

    def _on_ytdlp_update_check_done(self, result: YtDlpUpdateCheckResult) -> None:
        if self._dialog_closed or not self.winfo_exists():
            return
        self._is_checking_ytdlp_update = False
        if result.error or not result.latest_version:
            self._ytdlp_latest_version = None
            self._ytdlp_check_error = result.error or "Unavailable"
        else:
            self._ytdlp_latest_version = result.latest_version
            self._ytdlp_check_error = None
        self._reconcile_ytdlp_update_ui()

    def _reconcile_ytdlp_update_ui(self) -> None:
        if self._dialog_closed or not self.winfo_exists() or self._is_updating:
            return
        if self._is_checking_ytdlp_update:
            self._render_ytdlp_update_state("checking")
            return
        if self._ytdlp_check_error is not None or not self._ytdlp_latest_version:
            self._render_ytdlp_update_state("error")
            return
        if self._diagnostics is None:
            self._render_ytdlp_update_state("checking")
            return

        installed = self._diagnostics.yt_dlp.version
        latest = self._ytdlp_latest_version
        try:
            needs_update = is_newer_yt_dlp_version(latest, installed)
        except ValueError:
            needs_update = True

        if needs_update:
            self._render_ytdlp_update_state("update_available", latest_version=latest)
        else:
            self._render_ytdlp_update_state("up_to_date", latest_version=latest)

    def _render_ytdlp_update_state(
        self,
        state: str,
        *,
        latest_version: Optional[str] = None,
    ) -> None:
        if self._dialog_closed or not self.winfo_exists():
            return
        self._ytdlp_update_state = state

        # Update yt-dlp version label on both Updates & Status and Diagnostics tabs cleanly
        if self._diagnostics is not None and "yt_dlp" in self._tool_labels:
            tool = self._diagnostics.yt_dlp
            ver_lbl, _ = self._tool_labels["yt_dlp"]
            healthy = tool.exists and tool.ok
            ver_color = SUCCESS_STATUS_COLOR if healthy else ERROR_STATUS_COLOR
            display_ver = f"{tool.version} (Latest)" if (state == "up_to_date" and healthy) else tool.version
            ver_lbl.configure(text=display_ver, text_color=ver_color)
            self.ytdlp_overview_ver_lbl.configure(text=display_ver, text_color=ver_color)

        if self._is_updating:
            return

        btn_state = "disabled" if self._is_app_updating else "normal"
        if state == "checking":
            self.update_ytdlp_btn.configure(
                state="disabled",
                text="Checking yt-dlp...",
                image=self._parent_app.icons.download_disabled,
                fg_color=BTN_SEC_BG,
                hover_color=BTN_SEC_HOVER,
                border_width=1,
                border_color=BTN_SEC_BORDER,
                text_color=TEXT_DISABLED,
                text_color_disabled=TEXT_DISABLED,
            )
        elif state == "up_to_date":
            self.update_ytdlp_btn.configure(
                state="disabled",
                text="yt-dlp up to date",
                image=self._parent_app.icons.check_disabled,
                fg_color=BTN_SEC_BG,
                hover_color=BTN_SEC_HOVER,
                border_width=1,
                border_color=BTN_SEC_BORDER,
                text_color=TEXT_DISABLED,
                text_color_disabled=TEXT_DISABLED,
            )
        elif state == "update_available":
            ver = latest_version or self._ytdlp_latest_version or ""
            label = f"Update yt-dlp to {ver}" if ver else "Update yt-dlp"
            self.update_ytdlp_btn.configure(
                state=btn_state,
                text=label,
                image=self._parent_app.icons.download_white,
                fg_color=PRIMARY_RED,
                hover_color=PRIMARY_RED_HOVER,
                border_width=0,
                text_color="#FFFFFF",
                text_color_disabled="#FFFFFF",
            )
        else:
            self.update_ytdlp_btn.configure(
                state=btn_state,
                text="Check / Update yt-dlp",
                image=self._parent_app.icons.download,
                fg_color=BTN_SEC_BG,
                hover_color=BTN_SEC_HOVER,
                border_width=1,
                border_color=BTN_SEC_BORDER,
                text_color=TEXT_PRIMARY,
                text_color_disabled=TEXT_DISABLED,
            )

    def _on_update_ytdlp(self) -> None:
        if self._is_updating or self._is_app_updating:
            return
        if self._parent_app._is_converting or self._parent_app._is_fetching:
            messagebox.showwarning(
                "Busy",
                "Please wait for active metadata fetching or conversions to finish before updating yt-dlp.",
            )
            return

        self._is_updating = True
        self._custom_log_active = True
        self.update_ytdlp_btn.configure(state="disabled", text="Updating yt-dlp...")
        self._set_log_text(
            "Running bundled bin/yt-dlp.exe --ignore-config --update-to yt-dlp/yt-dlp@latest ...\n"
        )

        def worker() -> None:
            ok, output = update_yt_dlp()
            self._safe_after(lambda: self._on_update_finished(ok, output))

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_finished(self, ok: bool, output: str) -> None:
        if self._dialog_closed or not self.winfo_exists():
            return
        self._is_updating = False
        prefix = "[OK]\n" if ok else "[FAILED]\n"
        self._set_log_text(prefix + output)
        self.refresh_diagnostics()
        self._start_ytdlp_update_check(force_refresh=True)
        self._parent_app._check_tools_status()

    def _copy_log_output(self) -> None:
        text = self.get_log_text()
        if not text:
            return
        self.clipboard_clear()
        self.clipboard_append(_redact_user_home(text))
        self.copy_log_btn.configure(text="Copied!")
        self.after(
            1500,
            lambda: self.winfo_exists() and self.copy_log_btn.configure(text="Copy Log / Error"),
        )

    def _copy_report(self) -> None:
        if not self._diagnostics:
            return
        self.clipboard_clear()
        self.clipboard_append(self._diagnostics.to_report_text(redact_home=True))
        self.copy_btn.configure(text="Copied!")
        self.after(
            1500, lambda: self.winfo_exists() and self.copy_btn.configure(text="Copy Report")
        )


class TrackRow(ctk.CTkFrame):
    """Single track card inside the batch conversion queue."""

    def __init__(
        self,
        master: ctk.CTkBaseClass,
        track: TrackItem,
        on_remove: Callable[[str], None],
        on_reveal: Callable[[str], None],
        icons: Optional[IconSet] = None,
    ) -> None:
        super().__init__(
            master,
            corner_radius=10,
            border_width=1,
            border_color=CARD_BORDER,
            fg_color=ROW_BG,
        )
        self.track = track
        self._on_remove = on_remove
        self._on_reveal = on_reveal

        self.grid_columnconfigure(0, weight=1)

        top_frame = ctk.CTkFrame(self, fg_color="transparent")
        top_frame.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 4))
        top_frame.grid_columnconfigure(0, weight=1)

        meta_frame = ctk.CTkFrame(top_frame, fg_color="transparent")
        meta_frame.grid(row=0, column=0, sticky="ew", padx=(0, 10))
        meta_frame.grid_columnconfigure(0, weight=1)

        self.title_label = ctk.CTkLabel(
            meta_frame,
            text=track.title,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        )
        self.title_label.grid(row=0, column=0, sticky="ew")

        subtitle_row = ctk.CTkFrame(meta_frame, fg_color="transparent")
        subtitle_row.grid(row=1, column=0, sticky="ew", pady=(2, 0))

        self.format_badge_label = ctk.CTkLabel(
            subtitle_row,
            text=format_to_ui_label(track.output_format),
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            fg_color=("#E8EEF5", "#21262D"),
            text_color=TEXT_LABEL,
            corner_radius=5,
            padx=6,
            pady=1,
        )
        self.format_badge_label.grid(row=0, column=0, padx=(0, 8), sticky="w")

        subtitle_parts = []
        if track.channel:
            subtitle_parts.append(track.channel)
        subtitle_parts.append(f"Duration: {format_duration(track.duration)}")
        self.meta_label = ctk.CTkLabel(
            subtitle_row,
            text="  •  ".join(subtitle_parts),
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.meta_label.grid(row=0, column=1, sticky="w")

        # Trim container: editable entries while queued, static read-only label when Done
        trim_container = ctk.CTkFrame(top_frame, fg_color="transparent")
        trim_container.grid(row=0, column=1, sticky="e", padx=(0, 8))

        self.trim_edit_frame = ctk.CTkFrame(trim_container, fg_color="transparent")
        self.trim_edit_frame.grid(row=0, column=0)

        ctk.CTkLabel(
            self.trim_edit_frame,
            text="Trim:",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
        ).grid(row=0, column=0, padx=(0, 4))

        self.start_entry = ctk.CTkEntry(
            self.trim_edit_frame,
            width=64,
            height=26,
            corner_radius=6,
            fg_color=INPUT_BG,
            border_width=1,
            border_color=INPUT_BORDER,
            text_color=TEXT_PRIMARY,
            placeholder_text="0:00",
            placeholder_text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=11),
        )
        self.start_entry.grid(row=0, column=1)
        if track.trim_start:
            self.start_entry.insert(0, track.trim_start)

        ctk.CTkLabel(
            self.trim_edit_frame,
            text="–",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
        ).grid(row=0, column=2, padx=3)

        self.end_entry = ctk.CTkEntry(
            self.trim_edit_frame,
            width=64,
            height=26,
            corner_radius=6,
            fg_color=INPUT_BG,
            border_width=1,
            border_color=INPUT_BORDER,
            text_color=TEXT_PRIMARY,
            placeholder_text="End",
            placeholder_text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=11),
        )
        self.end_entry.grid(row=0, column=3)
        if track.trim_end:
            self.end_entry.insert(0, track.trim_end)

        self.trim_readonly_label = ctk.CTkLabel(
            trim_container,
            text="",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
            anchor="e",
        )
        # Hidden until status == "Done"

        # Action cluster: Show File (when Done) + subtle per-track remove (×) button
        action_frame = ctk.CTkFrame(top_frame, fg_color="transparent")
        action_frame.grid(row=0, column=2, sticky="e")

        self.show_file_btn = ctk.CTkButton(
            action_frame,
            text="Show File",
            width=76,
            height=26,
            corner_radius=6,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            fg_color=("#DCFCE7", "#143521"),
            hover_color=("#BBF7D0", "#1B4A2E"),
            border_width=1,
            border_color=("#86EFAC", "#2EA043"),
            text_color=("#14532D", "#3FB950"),
            command=self._handle_reveal,
        )
        # Shown only when status == "Done"

        self.remove_btn = ctk.CTkButton(
            action_frame,
            text="" if icons else "×",
            image=icons.close_x if icons else None,
            width=28,
            height=26,
            corner_radius=6,
            fg_color="transparent",
            hover_color=("#FEE2E2", "#2C181C"),
            border_width=0,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            command=lambda: self._on_remove(self.track.id),
        )
        self.remove_btn.grid(row=0, column=1, sticky="e")
        _Tooltip(self.remove_btn, "Remove from queue")
        # Back-compat alias
        self.action_btn = self.show_file_btn

        bottom_frame = ctk.CTkFrame(self, fg_color="transparent")
        bottom_frame.grid(row=1, column=0, sticky="ew", padx=12, pady=(2, 10))
        bottom_frame.grid_columnconfigure(1, weight=1)

        self.status_label = ctk.CTkLabel(
            bottom_frame,
            text=track.status,
            width=92,
            anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=STATUS_COLORS["Queued"],
        )
        self.status_label.grid(row=0, column=0, sticky="w")

        self.progress_bar = ctk.CTkProgressBar(
            bottom_frame,
            height=6,
            corner_radius=3,
            fg_color=TRACK_BAR_BG,
            progress_color=ACTIVE_PROGRESS_COLOR,
        )
        self.progress_bar.grid(row=0, column=1, sticky="ew", padx=(6, 10))
        set_progress_bar(self.progress_bar, track.progress)

        self.detail_label = ctk.CTkLabel(
            bottom_frame,
            text="Ready",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
            anchor="e",
            width=160,
        )
        self.detail_label.grid(row=0, column=2, sticky="e")

    def _handle_reveal(self) -> None:
        if self.track.output_path:
            self._on_reveal(self.track.output_path)

    def sync_trim_to_track(self) -> None:
        self.track.trim_start = self.start_entry.get().strip()
        self.track.trim_end = self.end_entry.get().strip()

    def set_trim_values(self, start: str, end: str) -> None:
        if self.track.status == "Done" or self.start_entry.cget("state") == "disabled":
            return
        self.start_entry.delete(0, "end")
        if start:
            self.start_entry.insert(0, start)
        self.end_entry.delete(0, "end")
        if end:
            self.end_entry.insert(0, end)
        self.sync_trim_to_track()

    def set_format_badge(self, fmt: str) -> None:
        normalized = normalize_output_format(fmt)
        self.track.output_format = normalized
        self.format_badge_label.configure(text=format_to_ui_label(normalized))

    def set_locked(self, locked: bool) -> None:
        if self.track.status == "Done":
            self.start_entry.configure(state="disabled")
            self.end_entry.configure(state="disabled")
            self.show_file_btn.configure(state="normal")
            self.remove_btn.configure(state="disabled" if locked else "normal")
            return
        state = "disabled" if locked else "normal"
        self.start_entry.configure(state=state)
        self.end_entry.configure(state=state)
        self.remove_btn.configure(state=state)

    def update_status(
        self,
        status: str,
        progress: float,
        detail: str = "",
        output_path: Optional[str] = None,
    ) -> None:
        self.track.status = status
        self.track.progress = progress
        if output_path is not None:
            self.track.output_path = output_path

        color = STATUS_COLORS.get(status, STATUS_COLORS["Queued"])
        self.status_label.configure(text=status, text_color=color)

        if status == "Done":
            self.sync_trim_to_track()
            if self.track.output_path:
                suffix = Path(self.track.output_path).suffix.lower()
                if suffix == ".mp4":
                    self.set_format_badge("mp4")
                elif suffix == ".wav":
                    self.set_format_badge("wav")
            meta_text = format_output_metadata(
                self.track.output_path,
                output_format=self.track.output_format,
            )
            self.track.detail = meta_text
            self.detail_label.configure(text=meta_text, text_color=TEXT_MUTED)
            set_progress_bar(self.progress_bar, 1.0, active_color=DONE_PROGRESS_COLOR)

            # Lock & replace trim entries with read-only summary
            self.start_entry.configure(state="disabled")
            self.end_entry.configure(state="disabled")
            self.trim_edit_frame.grid_remove()
            self.trim_readonly_label.configure(
                text=format_trim_summary(self.track.trim_start, self.track.trim_end)
            )
            self.trim_readonly_label.grid(row=0, column=0, sticky="e")

            # Show green Show File pill alongside the subtle remove button
            self.show_file_btn.grid(row=0, column=0, padx=(0, 6))
        elif status == "Error":
            self.track.detail = detail
            display_detail = detail if len(detail) <= 38 else f"{detail[:35]}..."
            self.detail_label.configure(
                text=display_detail or status,
                text_color=ERROR_STATUS_COLOR,
            )
            set_progress_bar(self.progress_bar, 0.0, active_color=ERROR_PROGRESS_COLOR)
            self.show_file_btn.grid_remove()
        elif status == "Cancelled":
            self.track.detail = detail
            self.detail_label.configure(text=detail or status, text_color=TEXT_MUTED)
            set_progress_bar(self.progress_bar, 0.0)
            self.show_file_btn.grid_remove()
        else:
            self.track.detail = detail
            display_detail = detail if len(detail) <= 38 else f"{detail[:35]}..."
            self.detail_label.configure(
                text=display_detail or status,
                text_color=TEXT_MUTED,
            )
            set_progress_bar(self.progress_bar, progress, active_color=ACTIVE_PROGRESS_COLOR)
            self.show_file_btn.grid_remove()


def apply_theme_mode(theme: str) -> str:
    """Apply 'dark', 'light', or 'system' appearance mode immediately."""
    normalized = normalize_theme(theme)
    ctk.set_appearance_mode(theme_to_ui_label(normalized))
    if normalized == "system":
        AppearanceModeTracker.init_appearance_mode()
    return normalized


class YouTubeToWavApp(ctk.CTk):
    """Main desktop application window."""

    def __init__(
        self,
        settings_path: Optional[Path] = None,
        *,
        start_hidden: bool = False,
    ) -> None:
        harden_windows_dll_search_order()
        _set_windows_app_user_model_id()
        _install_fast_draw_engine_cache()

        self._settings_path: Path = (
            settings_path if settings_path is not None else get_settings_path()
        )
        self._settings: UserSettings = load_settings(self._settings_path)

        # Apply saved theme BEFORE creating the native window so title bar and
        # background render directly in the restored theme with no visual flash.
        ctk.set_default_color_theme("dark-blue")
        self._settings.theme = apply_theme_mode(self._settings.theme)

        self._startup_done = False
        self._defer_titlebar_mode: Optional[str] = None
        self._in_theme_switch = False
        super().__init__(fg_color=WINDOW_BG)

        self.title(APP_DISPLAY_NAME)
        self.geometry("980x780")
        self.minsize(860, 660)

        self.icons = IconSet()

        self._rows: dict[str, TrackRow] = {}
        self._row_order: list[str] = []
        self._is_fetching = False
        self._is_converting = False
        self._cancel_event = threading.Event()
        self._about_dialog: Optional[AboutDiagnosticsDialog] = None
        self._tools_error_text: Optional[str] = None
        self._url_placeholder_active = False

        self.output_dir_var = tk.StringVar(
            value=self._settings.output_dir or str(get_default_output_dir())
        )
        self.expand_playlists_var = tk.BooleanVar(value=False)
        self.output_format_var = tk.StringVar(
            value=normalize_output_format(self._settings.output_format)
        )
        self.sample_rate_var = tk.StringVar(value=self._settings.sample_rate)
        self.bit_depth_var = tk.StringVar(value=self._settings.bit_depth)
        self.mp4_resolution_var = tk.StringVar(value=self._settings.mp4_resolution)
        self.mp4_video_codec_var = tk.StringVar(value=self._settings.mp4_video_codec)

        self._apply_window_icon()
        self.after(250, self._apply_window_icon)
        self._build_ui()
        self._sync_busy_controls()
        self._update_idle_footer()
        self._check_tools_status()
        threading.Thread(target=cleanup_stale_update_dirs, daemon=True).start()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._startup_done = True
        if not start_hidden:
            self._reveal_startup_window()

    def _reveal_startup_window(self) -> None:
        """Paint the initial widget tree while cloaked, then reveal in a single frame."""
        self.update_idletasks()
        self._apply_window_icon()
        _set_windows_titlebar_inplace(
            self, ctk.get_appearance_mode(), flush=False
        )
        cloaked = _set_windows_cloak(self, True)
        if not cloaked:
            try:
                self.attributes("-alpha", 0.0)
            except Exception:
                pass
        self.deiconify()
        self._window_exists = True
        tk.Tk.update(self)
        if cloaked:
            _set_windows_cloak(self, False)
            _dwm_flush()
        else:
            try:
                self.attributes("-alpha", 1.0)
            except Exception:
                pass

    def _apply_window_icon(self) -> None:
        _apply_app_icon(self)

    def _windows_set_titlebar_color(self, color_mode: str) -> None:
        if not getattr(self, "_startup_done", False):
            # Stay hidden during CTk.__init__ while _build_ui() runs (prevents ghost window).
            try:
                tk.Tk.withdraw(self)
            except Exception:
                pass
            return
        if getattr(self, "_in_theme_switch", False):
            # Defer title bar flip until all widgets finish recoloring behind the cover.
            self._defer_titlebar_mode = color_mode
            return
        _set_windows_titlebar_inplace(self, color_mode)

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        # 1. Header Bar
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=22, pady=(18, 10))
        header.grid_columnconfigure(0, weight=1)

        brand_row = ctk.CTkFrame(header, fg_color="transparent")
        brand_row.grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            brand_row,
            text="",
            image=self.icons.app_logo,
        ).grid(row=0, column=0, rowspan=2, padx=(0, 12), sticky="w")

        ctk.CTkLabel(
            brand_row,
            text=APP_NAME,
            font=ctk.CTkFont(family="Segoe UI", size=22, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=1, sticky="w")

        self.subtitle_label = ctk.CTkLabel(
            brand_row,
            text=APP_DESCRIPTION,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
        )
        self.subtitle_label.grid(row=1, column=1, sticky="w")

        header_controls = ctk.CTkFrame(header, fg_color="transparent")
        header_controls.grid(row=0, column=1, sticky="e")

        self.about_btn = ctk.CTkButton(
            header_controls,
            text="About",
            image=self.icons.info,
            compound="left",
            width=88,
            height=32,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._open_about_dialog,
        )
        self.about_btn.grid(row=0, column=0, padx=(0, 10))

        self.theme_menu = ThemeSegmentedControl(
            header_controls,
            icons=self.icons,
            command=self._change_theme,
        )
        self.theme_menu.set(theme_to_ui_label(self._settings.theme))
        self.theme_menu.grid(row=0, column=1)

        # 2. Card 1: Paste YouTube links
        url_card = ctk.CTkFrame(
            self,
            corner_radius=12,
            border_width=1,
            border_color=CARD_BORDER,
            fg_color=CARD_BG,
        )
        url_card.grid(row=1, column=0, sticky="ew", padx=22, pady=(4, 12))
        url_card.grid_columnconfigure(0, weight=1)

        url_top = ctk.CTkFrame(url_card, fg_color="transparent")
        url_top.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 8))
        url_top.grid_columnconfigure(0, weight=1)

        url_heading = ctk.CTkFrame(url_top, fg_color="transparent")
        url_heading.grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            url_heading,
            text="",
            image=self.icons.link,
        ).grid(row=0, column=0, padx=(0, 8))

        ctk.CTkLabel(
            url_heading,
            text="Paste YouTube links",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=1, sticky="w")

        expand_box = ctk.CTkFrame(url_top, fg_color="transparent")
        expand_box.grid(row=0, column=1, sticky="e")

        ctk.CTkLabel(
            expand_box,
            text="Expand playlists",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_LABEL,
        ).grid(row=0, column=0, padx=(0, 8))

        self.expand_playlists_cb = ctk.CTkSwitch(
            expand_box,
            text="",
            variable=self.expand_playlists_var,
            width=40,
            switch_width=36,
            switch_height=20,
            fg_color=SWITCH_OFF_BG,
            progress_color=PRIMARY_RED,
            button_color=SWITCH_KNOB_OFF,
            button_hover_color=SWITCH_KNOB_OFF_HOVER,
            border_width=1,
            border_color=INPUT_BORDER,
            command=self._sync_expand_switch_style,
        )
        self.expand_playlists_cb.grid(row=0, column=1)
        self.expand_playlists_var.trace_add("write", lambda *_a: self._sync_expand_switch_style())

        self.url_textbox = ctk.CTkTextbox(
            url_card,
            height=72,
            corner_radius=8,
            fg_color=INPUT_BG,
            border_width=1,
            border_color=INPUT_BORDER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            wrap="word",
        )
        self.url_textbox.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 12))
        self.url_textbox.bind("<Control-Return>", lambda _e: self._on_add_urls())
        self.url_textbox.bind("<FocusIn>", self._on_url_focus_in)
        self.url_textbox.bind("<FocusOut>", self._on_url_focus_out)
        self.url_textbox.bind("<KeyRelease>", lambda _e: self._sync_url_input_controls())
        self._show_url_placeholder()

        url_actions = ctk.CTkFrame(url_card, fg_color="transparent")
        url_actions.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 14))
        url_actions.grid_columnconfigure(2, weight=1)

        self.paste_btn = ctk.CTkButton(
            url_actions,
            text="Paste Clipboard",
            image=self.icons.clipboard,
            compound="left",
            width=134,
            height=34,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._paste_clipboard,
        )
        self.paste_btn.grid(row=0, column=0, padx=(0, 8))

        self.clear_input_btn = ctk.CTkButton(
            url_actions,
            text="Clear",
            image=self.icons.trash_muted,
            compound="left",
            width=84,
            height=34,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_PRIMARY,
            text_color_disabled=TEXT_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            state="disabled",
            command=self._clear_url_input,
        )
        self.clear_input_btn.grid(row=0, column=1)

        self.fetch_hint_label = ctk.CTkLabel(
            url_actions,
            text="Ctrl+Enter to add",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
            anchor="e",
        )
        self.fetch_hint_label.grid(row=0, column=2, sticky="ew", padx=12)

        self.add_btn = ctk.CTkButton(
            url_actions,
            text="Add to Queue",
            image=self.icons.plus_white,
            compound="left",
            width=134,
            height=34,
            corner_radius=8,
            fg_color=PRIMARY_RED,
            hover_color=PRIMARY_RED_HOVER,
            text_color="#FFFFFF",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._on_add_urls,
        )
        self.add_btn.grid(row=0, column=3, sticky="e")

        # 3. Card 2: Conversion Settings
        settings_card = ctk.CTkFrame(
            self,
            corner_radius=12,
            border_width=1,
            border_color=CARD_BORDER,
            fg_color=CARD_BG,
        )
        settings_card.grid(row=2, column=0, sticky="ew", padx=22, pady=(0, 12))
        settings_card.grid_columnconfigure((0, 1, 2), weight=1, uniform="settings_cols")

        settings_hdr = ctk.CTkFrame(settings_card, fg_color="transparent")
        settings_hdr.grid(row=0, column=0, columnspan=3, sticky="ew", padx=16, pady=(14, 10))
        settings_hdr.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            settings_hdr,
            text="",
            image=self.icons.gear,
        ).grid(row=0, column=0, padx=(0, 8))

        ctk.CTkLabel(
            settings_hdr,
            text="Conversion Settings",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).grid(row=0, column=1, sticky="w")

        self.format_menu = FormatSegmentedControl(
            settings_hdr,
            icons=self.icons,
            command=self._change_output_format,
        )
        self.format_menu.set(format_to_ui_label(self.output_format_var.get()))
        self.format_menu.grid(row=0, column=2, sticky="e")

        # Row 1 (WAV mode): Sample Rate | Bit Depth | Default Trim
        # Sample Rate (bordered dark neutral dropdown with leading waveform icon)
        self._sr_col = ctk.CTkFrame(settings_card, fg_color="transparent")
        self._sr_col.grid(row=1, column=0, sticky="ew", padx=(16, 10), pady=(0, 10))
        self._sr_col.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self._sr_col,
            text="Sample Rate",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_LABEL,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", pady=(0, 5))

        sr_shell = ctk.CTkFrame(
            self._sr_col,
            height=34,
            corner_radius=8,
            border_width=1,
            border_color=INPUT_BORDER,
            fg_color=INPUT_BG,
        )
        sr_shell.grid(row=1, column=0, sticky="ew")
        sr_shell.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            sr_shell,
            text="",
            image=self.icons.waveform_muted,
        ).grid(row=0, column=0, padx=(10, 4), pady=4)

        self.sr_menu = MutedChevronOptionMenu(
            sr_shell,
            values=list(SAMPLE_RATES.keys()),
            variable=self.sample_rate_var,
            height=30,
            corner_radius=6,
            fg_color=INPUT_BG,
            button_color=INPUT_BG,
            button_hover_color=BTN_SEC_HOVER,
            dropdown_fg_color=CARD_BG,
            dropdown_hover_color=BTN_SEC_HOVER,
            dropdown_text_color=TEXT_PRIMARY,
            text_color=TEXT_PRIMARY,
            arrow_color=CHEVRON_COLOR,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._on_sample_rate_change,
        )
        self.sr_menu.grid(row=0, column=1, sticky="ew", padx=(0, 2), pady=2)

        # Bit Depth (bordered dark neutral dropdown)
        self._bd_col = ctk.CTkFrame(settings_card, fg_color="transparent")
        self._bd_col.grid(row=1, column=1, sticky="ew", padx=10, pady=(0, 10))
        self._bd_col.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self._bd_col,
            text="Bit Depth",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_LABEL,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", pady=(0, 5))

        bd_shell = ctk.CTkFrame(
            self._bd_col,
            height=34,
            corner_radius=8,
            border_width=1,
            border_color=INPUT_BORDER,
            fg_color=INPUT_BG,
        )
        bd_shell.grid(row=1, column=0, sticky="ew")
        bd_shell.grid_columnconfigure(0, weight=1)

        self.bd_menu = MutedChevronOptionMenu(
            bd_shell,
            values=list(BIT_DEPTHS.keys()),
            variable=self.bit_depth_var,
            height=30,
            corner_radius=6,
            fg_color=INPUT_BG,
            button_color=INPUT_BG,
            button_hover_color=BTN_SEC_HOVER,
            dropdown_fg_color=CARD_BG,
            dropdown_hover_color=BTN_SEC_HOVER,
            dropdown_text_color=TEXT_PRIMARY,
            text_color=TEXT_PRIMARY,
            arrow_color=CHEVRON_COLOR,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._on_bit_depth_change,
        )
        self.bd_menu.grid(row=0, column=0, sticky="ew", padx=2, pady=2)

        # Row 1 (MP4 mode): Resolution | Video Codec (swapped into columns 0 & 1 cleanly)
        self._res_col = ctk.CTkFrame(settings_card, fg_color="transparent")
        self._res_col.grid(row=1, column=0, sticky="ew", padx=(16, 10), pady=(0, 10))
        self._res_col.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self._res_col,
            text="Resolution",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_LABEL,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", pady=(0, 5))

        res_shell = ctk.CTkFrame(
            self._res_col,
            height=34,
            corner_radius=8,
            border_width=1,
            border_color=INPUT_BORDER,
            fg_color=INPUT_BG,
        )
        res_shell.grid(row=1, column=0, sticky="ew")
        res_shell.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            res_shell,
            text="",
            image=self.icons.video_muted,
        ).grid(row=0, column=0, padx=(10, 4), pady=4)

        self.res_menu = MutedChevronOptionMenu(
            res_shell,
            values=list(MP4_RESOLUTIONS.keys()),
            variable=self.mp4_resolution_var,
            height=30,
            corner_radius=6,
            fg_color=INPUT_BG,
            button_color=INPUT_BG,
            button_hover_color=BTN_SEC_HOVER,
            dropdown_fg_color=CARD_BG,
            dropdown_hover_color=BTN_SEC_HOVER,
            dropdown_text_color=TEXT_PRIMARY,
            text_color=TEXT_PRIMARY,
            arrow_color=CHEVRON_COLOR,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._on_mp4_resolution_change,
        )
        self.res_menu.grid(row=0, column=1, sticky="ew", padx=(0, 2), pady=2)

        self._codec_col = ctk.CTkFrame(settings_card, fg_color="transparent")
        self._codec_col.grid(row=1, column=1, sticky="ew", padx=10, pady=(0, 10))
        self._codec_col.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            self._codec_col,
            text="Video Codec",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_LABEL,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", pady=(0, 5))

        codec_shell = ctk.CTkFrame(
            self._codec_col,
            height=34,
            corner_radius=8,
            border_width=1,
            border_color=INPUT_BORDER,
            fg_color=INPUT_BG,
        )
        codec_shell.grid(row=1, column=0, sticky="ew")
        codec_shell.grid_columnconfigure(0, weight=1)

        self.codec_menu = MutedChevronOptionMenu(
            codec_shell,
            values=list(MP4_VIDEO_CODECS.keys()),
            variable=self.mp4_video_codec_var,
            height=30,
            corner_radius=6,
            fg_color=INPUT_BG,
            button_color=INPUT_BG,
            button_hover_color=BTN_SEC_HOVER,
            dropdown_fg_color=CARD_BG,
            dropdown_hover_color=BTN_SEC_HOVER,
            dropdown_text_color=TEXT_PRIMARY,
            text_color=TEXT_PRIMARY,
            arrow_color=CHEVRON_COLOR,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._on_mp4_codec_change,
        )
        self.codec_menu.grid(row=0, column=0, sticky="ew", padx=2, pady=2)

        self._apply_format_row_visibility()

        # Default Trim
        trim_col = ctk.CTkFrame(settings_card, fg_color="transparent")
        trim_col.grid(row=1, column=2, sticky="ew", padx=(10, 16), pady=(0, 10))
        trim_col.grid_columnconfigure((0, 1), weight=1)

        trim_hdr = ctk.CTkFrame(trim_col, fg_color="transparent")
        trim_hdr.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 5))
        trim_hdr.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            trim_hdr,
            text="Default Trim",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_LABEL,
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            trim_hdr,
            text="mm:ss or hh:mm:ss",
            font=ctk.CTkFont(family="Segoe UI", size=10),
            text_color=TEXT_MUTED,
            anchor="e",
        ).grid(row=0, column=1, sticky="e")

        start_shell = ctk.CTkFrame(
            trim_col,
            height=34,
            corner_radius=8,
            border_width=1,
            border_color=INPUT_BORDER,
            fg_color=INPUT_BG,
        )
        start_shell.grid(row=1, column=0, sticky="ew", padx=(0, 6))
        start_shell.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            start_shell,
            text="",
            image=self.icons.clock,
        ).grid(row=0, column=0, padx=(9, 2), pady=4)

        self.default_start_entry = ctk.CTkEntry(
            start_shell,
            height=30,
            border_width=0,
            fg_color="transparent",
            text_color=TEXT_PRIMARY,
            placeholder_text="Start (0:00)",
            placeholder_text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.default_start_entry.grid(row=0, column=1, sticky="ew", padx=(0, 6), pady=2)

        self.default_end_entry = ctk.CTkEntry(
            trim_col,
            height=34,
            corner_radius=8,
            fg_color=INPUT_BG,
            border_width=1,
            border_color=INPUT_BORDER,
            text_color=TEXT_PRIMARY,
            placeholder_text="End (Optional)",
            placeholder_text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.default_end_entry.grid(row=1, column=1, sticky="ew", padx=(6, 0))

        trim_tip = "Optional clip range in mm:ss or hh:mm:ss (e.g. 0:30 or 1:05:00). Leave blank for full audio."
        _Tooltip(self.default_start_entry, trim_tip)
        _Tooltip(self.default_end_entry, trim_tip)

        # Row 2: Output Folder
        out_block = ctk.CTkFrame(settings_card, fg_color="transparent")
        out_block.grid(row=2, column=0, columnspan=3, sticky="ew", padx=16, pady=(2, 14))
        out_block.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            out_block,
            text="Output Folder",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=TEXT_LABEL,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", pady=(0, 5))

        out_row = ctk.CTkFrame(out_block, fg_color="transparent")
        out_row.grid(row=1, column=0, sticky="ew")
        out_row.grid_columnconfigure(0, weight=1)

        out_shell = ctk.CTkFrame(
            out_row,
            height=34,
            corner_radius=8,
            border_width=1,
            border_color=INPUT_BORDER,
            fg_color=INPUT_BG,
        )
        out_shell.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        out_shell.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            out_shell,
            text="",
            image=self.icons.folder_muted,
        ).grid(row=0, column=0, padx=(10, 4), pady=4)

        self.output_entry = ctk.CTkEntry(
            out_shell,
            textvariable=self.output_dir_var,
            height=30,
            border_width=0,
            fg_color="transparent",
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.output_entry.grid(row=0, column=1, sticky="ew", padx=(0, 8), pady=2)
        self.output_entry.bind("<FocusOut>", lambda _e: self._on_output_dir_commit())
        self.output_entry.bind("<Return>", lambda _e: self._on_output_dir_commit())

        self.browse_btn = ctk.CTkButton(
            out_row,
            text="Browse...",
            image=self.icons.folder,
            compound="left",
            width=102,
            height=34,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._browse_output_folder,
        )
        self.browse_btn.grid(row=0, column=1, padx=(0, 8))

        self.open_folder_btn = ctk.CTkButton(
            out_row,
            text="Open Folder",
            image=self.icons.external_link,
            compound="left",
            width=116,
            height=34,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_PRIMARY,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._open_output_folder,
        )
        self.open_folder_btn.grid(row=0, column=2)

        # 4. Card 3: Queue Panel
        queue_card = ctk.CTkFrame(
            self,
            corner_radius=12,
            border_width=1,
            border_color=CARD_BORDER,
            fg_color=CARD_BG,
        )
        queue_card.grid(row=3, column=0, sticky="nsew", padx=22, pady=(0, 12))
        queue_card.grid_columnconfigure(0, weight=1)
        queue_card.grid_rowconfigure(1, weight=1)

        q_header = ctk.CTkFrame(queue_card, fg_color="transparent")
        q_header.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 6))
        q_header.grid_columnconfigure(1, weight=1)

        q_left = ctk.CTkFrame(q_header, fg_color="transparent")
        q_left.grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            q_left,
            text="Queue",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=TEXT_PRIMARY,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=(0, 8))

        self.queue_title_label = ctk.CTkLabel(
            q_left,
            text="0 items",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
            fg_color=INPUT_BG,
            corner_radius=6,
            padx=8,
            pady=2,
        )
        self.queue_title_label.grid(row=0, column=1, sticky="w")

        q_actions = ctk.CTkFrame(q_header, fg_color="transparent")
        q_actions.grid(row=0, column=2, sticky="e")

        self.apply_trim_btn = ctk.CTkButton(
            q_actions,
            text="Apply Trim",
            width=78,
            height=26,
            corner_radius=6,
            fg_color="transparent",
            hover_color=BTN_SEC_HOVER,
            text_color=TEXT_MUTED,
            text_color_disabled=TEXT_GHOST_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._apply_default_trim_to_queue,
        )
        self.apply_trim_btn.grid(row=0, column=0, padx=(0, 4))
        _Tooltip(self.apply_trim_btn, "Apply default start/end trim to all queued items.")

        self.clear_done_btn = ctk.CTkButton(
            q_actions,
            text="Clear Completed",
            width=106,
            height=26,
            corner_radius=6,
            fg_color="transparent",
            hover_color=BTN_SEC_HOVER,
            text_color=TEXT_MUTED,
            text_color_disabled=TEXT_GHOST_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._clear_completed,
        )
        self.clear_done_btn.grid(row=0, column=1, padx=(0, 4))

        self.clear_all_btn = ctk.CTkButton(
            q_actions,
            text="Clear All",
            width=66,
            height=26,
            corner_radius=6,
            fg_color="transparent",
            hover_color=("#FEE2E2", "#2C181C"),
            text_color=TEXT_MUTED,
            text_color_disabled=TEXT_GHOST_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._clear_all,
        )
        self.clear_all_btn.grid(row=0, column=2)

        self.queue_scroll = ctk.CTkScrollableFrame(
            queue_card,
            corner_radius=8,
            fg_color=CARD_BG,
            scrollbar_button_color=("#CBD5E1", "#2A313C"),
            scrollbar_button_hover_color=("#94A3B8", "#3A4352"),
        )
        self.queue_scroll.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))
        self.queue_scroll.grid_columnconfigure(0, weight=1)
        self.queue_scroll._parent_canvas.bind(
            "<Configure>", lambda _e: self._schedule_scrollbar_check(), add="+"
        )
        self.queue_scroll.bind(
            "<Configure>", lambda _e: self._schedule_scrollbar_check(), add="+"
        )
        self.queue_scroll._scrollbar.grid_remove()

        # Centered empty state matching mockup
        self.empty_label = ctk.CTkFrame(self.queue_scroll, fg_color="transparent")
        self.empty_label.grid(row=0, column=0, pady=(20, 12))

        ctk.CTkLabel(
            self.empty_label,
            text="",
            image=self.icons.empty_queue,
        ).grid(row=0, column=0, pady=(0, 6))

        self.empty_heading_label = ctk.CTkLabel(
            self.empty_label,
            text="No items in queue yet",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"),
            text_color=TEXT_PRIMARY,
        )
        self.empty_heading_label.grid(row=1, column=0, pady=(0, 3))

        ctk.CTkLabel(
            self.empty_label,
            text='Paste a YouTube link above and click "+ Add to Queue" to get started.',
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
        ).grid(row=2, column=0)

        # 5. Bottom Footer / Conversion Controls
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=4, column=0, sticky="ew", padx=22, pady=(0, 18))
        footer.grid_columnconfigure(0, weight=1)

        status_col = ctk.CTkFrame(footer, fg_color="transparent")
        status_col.grid(row=0, column=0, sticky="ew", padx=(0, 16))
        status_col.grid_columnconfigure(1, weight=1)

        self.status_dot_label = ctk.CTkLabel(
            status_col,
            text="",
            image=self.icons.dot_idle,
            width=10,
        )
        self.status_dot_label.grid(row=0, column=0, padx=(0, 7), pady=(0, 2), sticky="w")

        self.overall_status_label = ctk.CTkLabel(
            status_col,
            text=EMPTY_QUEUE_STATUS,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.overall_status_label.grid(row=0, column=1, sticky="ew", pady=(0, 2))

        self.overall_progress = ctk.CTkProgressBar(
            status_col,
            height=6,
            corner_radius=3,
            fg_color=TRACK_BAR_BG,
            progress_color=ACTIVE_PROGRESS_COLOR,
        )
        set_progress_bar(self.overall_progress, 0.0)
        # Hidden while idle; shown only while fetching or converting.

        self.cancel_btn = ctk.CTkButton(
            footer,
            text="Cancel",
            width=92,
            height=38,
            corner_radius=8,
            fg_color=BTN_SEC_BG,
            hover_color=BTN_SEC_HOVER,
            border_width=1,
            border_color=BTN_SEC_BORDER,
            text_color=TEXT_PRIMARY,
            text_color_disabled=TEXT_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            state="disabled",
            command=self._on_cancel,
        )
        self.cancel_btn.grid(row=0, column=1, padx=(0, 10))

        self.convert_btn = ctk.CTkButton(
            footer,
            text="Convert Queue to WAV",
            image=self.icons.waveform_disabled,
            compound="left",
            width=196,
            height=38,
            corner_radius=8,
            fg_color=("#E2E8F0", "#21262D"),
            hover_color=PRIMARY_RED_HOVER,
            border_width=1,
            border_color=("#CBD5E1", "#30363D"),
            text_color=TEXT_DISABLED,
            text_color_disabled=TEXT_DISABLED,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            state="disabled",
            command=self._on_start_conversion,
        )
        self.convert_btn.grid(row=0, column=2)

    # --- URL Textbox Placeholder & Scrollbar Helpers ---

    def _has_url_input(self) -> bool:
        if self._url_placeholder_active:
            return False
        return bool(self.url_textbox.get("1.0", "end").strip())

    def _sync_url_input_controls(self) -> None:
        if not hasattr(self, "clear_input_btn"):
            return
        can_clear = (not self._is_fetching) and (not self._is_converting) and self._has_url_input()
        self.clear_input_btn.configure(
            state="normal" if can_clear else "disabled",
            image=self.icons.trash if can_clear else self.icons.trash_muted,
            text_color=TEXT_PRIMARY if can_clear else TEXT_DISABLED,
        )

    def _sync_expand_switch_style(self) -> None:
        if not hasattr(self, "expand_playlists_cb"):
            return
        if self.expand_playlists_var.get():
            self.expand_playlists_cb.configure(
                button_color=SWITCH_KNOB_ON,
                button_hover_color=("#FFFFFF", "#FFFFFF"),
            )
        else:
            self.expand_playlists_cb.configure(
                button_color=SWITCH_KNOB_OFF,
                button_hover_color=SWITCH_KNOB_OFF_HOVER,
            )

    def _schedule_scrollbar_check(self) -> None:
        if self.winfo_exists():
            self.after_idle(self._update_queue_scrollbar)

    def _update_queue_scrollbar(self) -> None:
        if not self.winfo_exists() or not hasattr(self, "queue_scroll"):
            return
        scrollbar = self.queue_scroll._scrollbar
        canvas = self.queue_scroll._parent_canvas
        if not self._row_order:
            scrollbar.grid_remove()
            canvas.yview_moveto(0.0)
            return
        canvas.update_idletasks()
        top, bottom = canvas.yview()
        if top <= 0.0 and bottom >= 1.0:
            scrollbar.grid_remove()
            canvas.yview_moveto(0.0)
        else:
            scrollbar.grid()

    def _show_url_placeholder(self) -> None:
        self.url_textbox.delete("1.0", "end")
        self.url_textbox.insert("1.0", URL_PLACEHOLDER)
        self.url_textbox.configure(text_color=TEXT_MUTED)
        self._url_placeholder_active = True
        self._sync_url_input_controls()

    def _hide_url_placeholder(self) -> None:
        if self._url_placeholder_active:
            self.url_textbox.delete("1.0", "end")
            self.url_textbox.configure(text_color=TEXT_PRIMARY)
            self._url_placeholder_active = False
        self._sync_url_input_controls()

    def _on_url_focus_in(self, _event: object = None) -> None:
        self._hide_url_placeholder()

    def _on_url_focus_out(self, _event: object = None) -> None:
        if not self.url_textbox.get("1.0", "end").strip():
            self._show_url_placeholder()
        else:
            self._sync_url_input_controls()

    def _clear_url_input(self) -> None:
        self._hide_url_placeholder()
        self.url_textbox.delete("1.0", "end")
        if self.focus_get() != self.url_textbox._textbox:
            self._show_url_placeholder()
        else:
            self._sync_url_input_controls()

    # --- Status & Busy State Helpers ---

    def _set_status(
        self,
        text: str,
        *,
        color: tuple[str, str] = DEFAULT_STATUS_COLOR,
        dot: str = "idle",
    ) -> None:
        self.overall_status_label.configure(text=text, text_color=color)
        dot_img = {
            "idle": self.icons.dot_idle,
            "ready": self.icons.dot_ready,
            "active": self.icons.dot_active,
            "error": self.icons.dot_error,
        }.get(dot, self.icons.dot_idle)
        self.status_dot_label.configure(image=dot_img)

    def _set_progress_visible(self, visible: bool) -> None:
        if visible:
            self.overall_progress.grid(
                row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0)
            )
        else:
            set_progress_bar(self.overall_progress, 0.0)
            self.overall_progress.grid_remove()

    def _pending_track_count(self) -> int:
        return sum(
            1
            for tid in self._row_order
            if self._rows[tid].track.status in ("Queued", "Error", "Cancelled")
        )

    def _update_idle_footer(self) -> None:
        """Update footer status based on tool health and queued track count."""
        self._set_progress_visible(False)
        if self._tools_error_text:
            self._set_status(self._tools_error_text, color=ERROR_STATUS_COLOR, dot="error")
            return
        pending = self._pending_track_count()
        if pending > 0:
            self._set_status(
                f"Ready to convert {pending} {'item' if pending == 1 else 'items'}",
                color=DEFAULT_STATUS_COLOR,
                dot="ready",
            )
        else:
            self._set_status(EMPTY_QUEUE_STATUS, color=TEXT_MUTED, dot="idle")

    def _reset_progress_and_status(self, status_text: Optional[str] = None) -> None:
        if status_text is not None:
            self._set_progress_visible(False)
            self._set_status(status_text, color=DEFAULT_STATUS_COLOR, dot="idle")
        else:
            self._update_idle_footer()

    def _done_track_count(self) -> int:
        return sum(
            1 for tid in self._row_order if self._rows[tid].track.status == "Done"
        )

    def _sync_busy_controls(self) -> None:
        busy = self._is_fetching or self._is_converting
        idle_state = "disabled" if busy else "normal"
        total_tracks = len(self._row_order)
        pending_tracks = self._pending_track_count()
        done_tracks = self._done_track_count()
        can_convert = (not busy) and (pending_tracks > 0)
        is_mp4 = self._current_output_format() == "mp4"
        cta_text = "Convert Queue to MP4" if is_mp4 else "Convert Queue to WAV"
        active_icon = self.icons.video_white if is_mp4 else self.icons.waveform_white
        disabled_icon = self.icons.video_disabled if is_mp4 else self.icons.waveform_disabled

        self.add_btn.configure(
            state=idle_state,
            text="Fetching..." if self._is_fetching else "Add to Queue",
        )
        if can_convert or self._is_converting:
            self.convert_btn.configure(
                state="normal" if can_convert else "disabled",
                text="Converting..." if self._is_converting else cta_text,
                fg_color=PRIMARY_RED,
                border_width=0,
                text_color="#FFFFFF",
                text_color_disabled="#FFFFFF",
                image=active_icon,
            )
        else:
            self.convert_btn.configure(
                state="disabled",
                text=cta_text,
                fg_color=("#E2E8F0", "#21262D"),
                border_width=1,
                border_color=("#CBD5E1", "#30363D"),
                text_color=TEXT_DISABLED,
                text_color_disabled=TEXT_DISABLED,
                image=disabled_icon,
            )

        self.apply_trim_btn.configure(
            state="normal" if (not busy and pending_tracks > 0) else "disabled"
        )
        self.clear_done_btn.configure(
            state="normal" if (not busy and done_tracks > 0) else "disabled"
        )
        self.clear_all_btn.configure(
            state="normal" if (not busy and total_tracks > 0) else "disabled"
        )
        self.expand_playlists_cb.configure(state=idle_state)
        self._sync_url_input_controls()

        conv_state = "disabled" if self._is_converting else "normal"
        self.format_menu.set_enabled(not self._is_converting)
        self.sr_menu.configure(state=conv_state)
        self.bd_menu.configure(state=conv_state)
        self.res_menu.configure(state=conv_state)
        self.codec_menu.configure(state=conv_state)
        self.output_entry.configure(state=conv_state)
        self.browse_btn.configure(state=conv_state)

        for row in self._rows.values():
            row.set_locked(self._is_converting)

        if self._is_converting:
            self.cancel_btn.configure(state="normal", text="Cancel")
        else:
            self.cancel_btn.configure(state="disabled", text="Cancel")

    def _current_limits(self) -> ConversionLimits:
        return ConversionLimits.from_env()

    def _check_tools_status(self) -> None:
        def worker() -> None:
            info = get_diagnostics()
            self.after(0, lambda: self._apply_tools_status(info))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_tools_status(self, info: DiagnosticsInfo) -> None:
        if not self.winfo_exists():
            return
        warning_text, is_error = format_tools_status(info)
        self._tools_error_text = warning_text if is_error else None
        if not self._is_converting and not self._is_fetching:
            self._update_idle_footer()

    def _open_about_dialog(self) -> None:
        if self._about_dialog is not None and self._about_dialog.winfo_exists():
            self._about_dialog.focus()
            return
        self._about_dialog = AboutDiagnosticsDialog(self)

    def _persist_settings(self) -> None:
        save_settings(self._settings, self._settings_path)

    def _change_theme(self, mode: str) -> None:
        normalized = normalize_theme(mode)
        prev_effective = ctk.get_appearance_mode()

        # Predict if the effective light/dark palette will actually change.
        if normalized == "system":
            needs_recolor = True
        else:
            needs_recolor = normalized != prev_effective.strip().lower()

        cover = _create_frozen_cover(self) if needs_recolor else None
        self._in_theme_switch = True
        self._defer_titlebar_mode = None
        pending_titlebar: Optional[str] = None
        try:
            normalized = apply_theme_mode(normalized)
            self.theme_menu.set(theme_to_ui_label(normalized))
            if needs_recolor:
                self.update_idletasks()
            pending_titlebar = self._defer_titlebar_mode
            self._defer_titlebar_mode = None
        finally:
            self._in_theme_switch = False
            if pending_titlebar is not None:
                _set_windows_titlebar_inplace(
                    self, pending_titlebar, flush=(cover is None)
                )
            if cover is not None:
                try:
                    cover.destroy()
                except Exception:
                    pass
                if self.winfo_exists():
                    self.update_idletasks()
                    _dwm_flush()

        self._settings.theme = normalized
        self._persist_settings()

    def _current_output_format(self) -> str:
        return normalize_output_format(self.output_format_var.get())

    def _apply_format_row_visibility(self) -> None:
        if self._current_output_format() == "mp4":
            self._sr_col.grid_remove()
            self._bd_col.grid_remove()
            self._res_col.grid()
            self._codec_col.grid()
        else:
            self._res_col.grid_remove()
            self._codec_col.grid_remove()
            self._sr_col.grid()
            self._bd_col.grid()

    def _change_output_format(self, mode: str) -> None:
        if self._is_converting:
            return
        normalized = normalize_output_format(mode)
        self.output_format_var.set(normalized)
        self._settings.output_format = normalized
        self._apply_format_row_visibility()
        # Update queued/pending track badges to reflect the newly selected target format
        for row in self._rows.values():
            if row.track.status in ("Queued", "Error", "Cancelled"):
                row.set_format_badge(normalized)
        self._sync_busy_controls()
        self._persist_settings()

    def _on_sample_rate_change(self, value: str) -> None:
        if value in SAMPLE_RATES:
            self._settings.sample_rate = value
            self._persist_settings()

    def _on_bit_depth_change(self, value: str) -> None:
        if value in BIT_DEPTHS:
            self._settings.bit_depth = value
            self._persist_settings()

    def _on_mp4_resolution_change(self, value: str) -> None:
        if value in MP4_RESOLUTIONS:
            self._settings.mp4_resolution = value
            self._persist_settings()

    def _on_mp4_codec_change(self, value: str) -> None:
        if value in MP4_VIDEO_CODECS:
            self._settings.mp4_video_codec = value
            self._persist_settings()

    def _on_output_dir_commit(self) -> None:
        raw = self.output_dir_var.get().strip()
        if raw and raw != self._settings.output_dir:
            self._settings.output_dir = raw
            self._persist_settings()

    def _paste_clipboard(self) -> None:
        try:
            clip = self.clipboard_get()
        except tk.TclError:
            return
        if clip:
            if len(clip) > MAX_CLIPBOARD_PASTE_CHARS:
                clip = clip[:MAX_CLIPBOARD_PASTE_CHARS]
            self._hide_url_placeholder()
            current = self.url_textbox.get("1.0", "end").strip()
            if current:
                self.url_textbox.insert("end", "\n" + clip.strip())
            else:
                self.url_textbox.delete("1.0", "end")
                self.url_textbox.insert("1.0", clip.strip())
            self._sync_url_input_controls()

    def _browse_output_folder(self) -> None:
        initial = self.output_dir_var.get().strip() or str(get_default_output_dir())
        chosen = filedialog.askdirectory(
            title="Select Output Folder",
            initialdir=initial if Path(initial).exists() else str(Path.home()),
        )
        if chosen:
            self.output_dir_var.set(chosen)
            self._on_output_dir_commit()

    def _open_output_folder(self) -> None:
        raw_dir = self.output_dir_var.get().strip() or str(get_default_output_dir())
        if _is_unc_path(raw_dir):
            if not messagebox.askyesno(
                "Open Network Folder?",
                f"This path points to a network share:\n{raw_dir}\n\nOpen it anyway?",
            ):
                return
        folder = Path(raw_dir).resolve()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if not folder.is_dir():
                raise OSError(f"Not a directory: {folder}")
            if sys.platform == "win32":
                subprocess.Popen([_windows_explorer_exe(), str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except OSError as exc:
            messagebox.showerror("Cannot Open Folder", f"Could not open folder:\n{exc}")

    def _reveal_file(self, file_path: str) -> None:
        path = Path(file_path)
        if not path.is_file():
            messagebox.showwarning("File Not Found", f"The file no longer exists:\n{file_path}")
            return
        try:
            if sys.platform == "win32":
                _reveal_file_windows(path)
            else:
                subprocess.Popen(["xdg-open", str(path.parent)])
        except OSError as exc:
            messagebox.showerror("Cannot Open File Location", str(exc))

    def _apply_default_trim_to_queue(self) -> None:
        start = self.default_start_entry.get().strip()
        end = self.default_end_entry.get().strip()
        try:
            validate_trim_range(start, end)
        except ValueError as exc:
            messagebox.showerror("Invalid Trim Range", str(exc))
            return

        updated = 0
        for tid in self._row_order:
            row = self._rows[tid]
            if row.track.status in ("Queued", "Error", "Cancelled"):
                row.set_trim_values(start, end)
                updated += 1
        self._set_status(
            f"Applied trim range to {updated} queued {'item' if updated == 1 else 'items'}."
        )

    def _on_add_urls(self) -> None:
        if self._is_fetching or self._is_converting:
            return

        raw = self.url_textbox.get("1.0", "end")
        urls = extract_urls_from_text(raw)
        if not urls:
            messagebox.showinfo(
                "No URLs Found",
                "Please paste at least one valid YouTube link (starting with http:// or https://).",
            )
            return

        default_start = self.default_start_entry.get().strip()
        default_end = self.default_end_entry.get().strip()
        try:
            validate_trim_range(default_start, default_end)
        except ValueError as exc:
            messagebox.showerror("Invalid Trim Range", str(exc))
            return

        expand_playlists = self.expand_playlists_var.get()
        radio_urls = [u for u in urls if is_radio_mix_url(u)]
        if expand_playlists and radio_urls:
            expand_mix = messagebox.askyesno(
                "YouTube Radio / Mix Link Detected",
                "One or more URLs appear to be an auto-generated YouTube Radio/Mix "
                "playlist (list=RD... or start_radio=1), which can queue up to 200 items.\n\n"
                "Expand the entire Radio/Mix anyway?\n"
                "Choose 'No' to add only the single linked video.",
            )
            if not expand_mix:
                expand_playlists = False

        limits = self._current_limits()
        self._is_fetching = True
        self._sync_busy_controls()
        self.fetch_hint_label.configure(text=f"Loading {len(urls)} link(s)...")
        self._set_status("Fetching item info...", dot="active")
        self._set_progress_visible(True)
        start_progress_indeterminate(self.overall_progress)

        def worker() -> None:
            tracks, warnings = resolve_urls(
                urls=urls,
                expand_playlists=expand_playlists,
                default_trim_start=default_start,
                default_trim_end=default_end,
                limits=limits,
            )
            self.after(0, lambda: self._on_urls_resolved(tracks, warnings))

        threading.Thread(target=worker, daemon=True).start()

    def _on_urls_resolved(self, tracks: list[TrackItem], warnings: list[str]) -> None:
        self._is_fetching = False
        self.fetch_hint_label.configure(text="Ctrl+Enter to add")
        self._set_progress_visible(False)

        if tracks:
            self._clear_url_input()
            for track in tracks:
                self._add_track_row(track, reflow=False)
            self._reflow_queue()
            self._sync_busy_controls()
            self._update_idle_footer()
        elif warnings:
            self._sync_busy_controls()
            self._set_status(
                f"Failed to load URL metadata: {warnings[0][:90]}  (see Diagnostics)",
                color=ERROR_STATUS_COLOR,
                dot="error",
            )
        else:
            self._sync_busy_controls()
            self._update_idle_footer()

        if warnings:
            summary = "\n".join(warnings[:5])
            if len(warnings) > 5:
                summary += f"\n...and {len(warnings) - 5} more warning(s)."
            messagebox.showwarning("Some URLs Could Not Be Loaded", summary)

    def _add_track_row(self, track: TrackItem, *, reflow: bool = True) -> None:
        if self.empty_label.winfo_ismapped():
            self.empty_label.grid_forget()

        if track.status in ("Queued", "Error", "Cancelled"):
            track.output_format = self._current_output_format()

        row = TrackRow(
            self.queue_scroll,
            track=track,
            on_remove=self._remove_track,
            on_reveal=self._reveal_file,
            icons=self.icons,
        )
        self._rows[track.id] = row
        self._row_order.append(track.id)
        if reflow:
            self._reflow_queue()
            self._sync_busy_controls()
            if not self._is_converting and not self._is_fetching:
                self._update_idle_footer()

    def _remove_track(self, track_id: str) -> None:
        if self._is_converting or self._is_fetching:
            return
        row = self._rows.pop(track_id, None)
        if row:
            row.destroy()
        if track_id in self._row_order:
            self._row_order.remove(track_id)
        self._reflow_queue()
        self._sync_busy_controls()
        self._update_idle_footer()

    def _clear_completed(self) -> None:
        if self._is_converting or self._is_fetching:
            return
        to_remove = [
            tid for tid in self._row_order if self._rows[tid].track.status == "Done"
        ]
        for tid in to_remove:
            self._rows.pop(tid).destroy()
            self._row_order.remove(tid)
        self._reflow_queue()
        self._sync_busy_controls()
        self._update_idle_footer()

    def _clear_all(self) -> None:
        if self._is_converting or self._is_fetching:
            return
        for row in self._rows.values():
            row.destroy()
        self._rows.clear()
        self._row_order.clear()
        self._reflow_queue()
        self._sync_busy_controls()
        self._update_idle_footer()

    def _reflow_queue(self) -> None:
        for idx, tid in enumerate(self._row_order):
            self._rows[tid].grid(row=idx, column=0, sticky="ew", padx=4, pady=4)

        count = len(self._row_order)
        self.queue_title_label.configure(
            text=f"{count} {'item' if count == 1 else 'items'}"
        )
        if count == 0:
            self.empty_label.grid(row=0, column=0, pady=(20, 12))
        self._schedule_scrollbar_check()

    def _get_audio_settings(self) -> AudioSettings:
        return AudioSettings(
            sample_rate=SAMPLE_RATES[self.sample_rate_var.get()],
            bit_depth=self.bit_depth_var.get(),
        )

    def _get_video_settings(self) -> VideoSettings:
        return VideoSettings(
            resolution=self.mp4_resolution_var.get(),
            video_codec=self.mp4_video_codec_var.get(),
        )

    def _on_start_conversion(self) -> None:
        if self._is_converting or self._is_fetching:
            return

        pending_ids = [
            tid
            for tid in self._row_order
            if self._rows[tid].track.status in ("Queued", "Error", "Cancelled")
        ]
        if not pending_ids:
            messagebox.showinfo("Nothing to Convert", "Add items to the queue first.")
            return

        for tid in pending_ids:
            row = self._rows[tid]
            row.sync_trim_to_track()
            try:
                validate_trim_range(
                    row.track.trim_start,
                    row.track.trim_end,
                    row.track.duration,
                )
            except ValueError as exc:
                messagebox.showerror(
                    "Invalid Trim Timestamp",
                    f"Item: {row.track.title}\n\n{exc}",
                )
                return

        raw_out = self.output_dir_var.get().strip() or str(get_default_output_dir())
        output_dir = Path(raw_out)
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            if not output_dir.is_dir():
                raise OSError(f"Not a directory: {output_dir}")
        except OSError as exc:
            messagebox.showerror("Invalid Output Folder", f"Could not create folder:\n{exc}")
            return

        active_format = self._current_output_format()
        settings = self._get_audio_settings()
        video_settings = self._get_video_settings()
        limits = self._current_limits()
        self._cancel_event.clear()
        self._is_converting = True
        self._sync_busy_controls()
        self._set_progress_visible(True)
        set_progress_bar(self.overall_progress, 0.0)

        for tid in pending_ids:
            self._rows[tid].update_status("Queued", 0.0, "Waiting...")

        def batch_worker() -> None:
            total = len(pending_ids)
            workers = max(1, min(4, limits.max_workers, total))
            state_lock = threading.Lock()
            track_progress: dict[str, float] = {tid: 0.0 for tid in pending_ids}
            produced_files: list[Path] = []
            failed = 0
            completed_count = 0
            last_error_msg: Optional[str] = None
            last_footer_ts = 0.0

            def schedule_footer(phase: str, title: str, *, force: bool = False) -> None:
                nonlocal last_footer_ts
                now = time.monotonic()
                with state_lock:
                    if not force and (now - last_footer_ts) < MIN_PROGRESS_INTERVAL_S:
                        return
                    last_footer_ts = now
                    overall = sum(track_progress.values()) / total
                    done_so_far = completed_count
                if workers > 1 and total > 1:
                    label = f"{phase}... ({min(done_so_far + 1, total)} of {total}): {title[:44]}"
                else:
                    label = f"{phase}... ({min(done_so_far + 1, total)} of {total}): {title[:48]}"
                self.after(
                    0,
                    lambda ov=overall, txt=label: (
                        set_progress_bar(self.overall_progress, ov),
                        self._set_status(txt, dot="active"),
                    ),
                )

            def process_one(tid: str) -> None:
                nonlocal failed, completed_count, last_error_msg
                row = self._rows.get(tid)
                if not row:
                    return
                track = row.track

                if self._cancel_event.is_set():
                    self.after(
                        0,
                        lambda r=row: r.update_status("Cancelled", 0.0, "Cancelled"),
                    )
                    return

                schedule_footer("Downloading", track.title, force=True)

                def on_track_update(
                    status: str,
                    progress: float,
                    detail: str,
                    *,
                    target_row: TrackRow = row,
                    track_id: str = tid,
                    track_title: str = track.title,
                ) -> None:
                    with state_lock:
                        track_progress[track_id] = max(0.0, min(1.0, progress))
                    self.after(
                        0,
                        lambda: target_row.update_status(status, progress, detail),
                    )
                    if status in ("Downloading", "Converting"):
                        schedule_footer(status, track_title, force=(progress <= 0.05))

                try:
                    out_path = convert_track(
                        track=track,
                        output_dir=output_dir,
                        settings=settings,
                        status_callback=on_track_update,
                        cancel_event=self._cancel_event,
                        limits=limits,
                        output_format=active_format,
                        video_settings=video_settings,
                    )
                    min_size = 256 if active_format == "mp4" else 44
                    if not out_path.is_file() or out_path.stat().st_size <= min_size:
                        raise RuntimeError(
                            f"Conversion produced no valid {active_format.upper()} file at {out_path}"
                        )
                    with state_lock:
                        produced_files.append(out_path)
                        track_progress[tid] = 1.0
                        completed_count += 1
                        overall_now = sum(track_progress.values()) / total
                    self.after(
                        0,
                        lambda r=row, p=str(out_path), ov=overall_now: (
                            r.update_status("Done", 1.0, Path(p).name, output_path=p),
                            set_progress_bar(self.overall_progress, ov),
                        ),
                    )
                except ConversionCancelled:
                    self.after(
                        0,
                        lambda r=row: r.update_status("Cancelled", 0.0, "Cancelled"),
                    )
                except Exception as exc:
                    err_msg = str(exc).strip() or "Unknown conversion error"
                    with state_lock:
                        failed += 1
                        completed_count += 1
                        track_progress[tid] = 1.0
                        last_error_msg = err_msg
                    track.error = err_msg
                    record_last_tool_error("conversion", err_msg)
                    self.after(
                        0,
                        lambda r=row, msg=err_msg: r.update_status("Error", 0.0, msg),
                    )

            if workers == 1:
                for tid in pending_ids:
                    process_one(tid)
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(process_one, tid) for tid in pending_ids]
                    for fut in futures:
                        fut.result()

            self.after(
                0,
                lambda: self._on_batch_finished(
                    total=total,
                    completed=len(produced_files),
                    failed=failed,
                    output_dir=output_dir,
                    last_error=last_error_msg,
                    output_format=active_format,
                    produced_paths=list(produced_files),
                ),
            )

        threading.Thread(target=batch_worker, daemon=True).start()

    def _on_batch_finished(
        self,
        *,
        total: int,
        completed: int,
        failed: int,
        output_dir: Path,
        last_error: Optional[str] = None,
        output_format: str = "wav",
        produced_paths: Optional[list[Path]] = None,
    ) -> None:
        self._is_converting = False
        self._sync_busy_controls()
        self._set_progress_visible(False)

        fmt_label = format_to_ui_label(output_format)
        if produced_paths:
            exts = {p.suffix.lower() for p in produced_paths}
            if exts == {".mp4"}:
                file_noun = "MP4 file" if completed == 1 else "MP4 files"
            elif exts == {".wav"}:
                file_noun = "WAV file" if completed == 1 else "WAV files"
            else:
                file_noun = "file" if completed == 1 else "files"
        else:
            file_noun = f"{fmt_label} {'file' if completed == 1 else 'files'}"

        if self._cancel_event.is_set():
            if completed > 0:
                msg = f"Cancelled - saved {completed} of {total} {file_noun}."
            else:
                msg = "Cancelled."
            self._set_status(msg, color=TEXT_MUTED, dot="idle")
            return

        if completed == 0:
            reason = last_error or f"No {fmt_label} files were created."
            short_reason = reason if len(reason) <= 95 else f"{reason[:92]}..."
            self._set_status(
                f"Conversion failed (0 {fmt_label} files created): {short_reason}",
                color=ERROR_STATUS_COLOR,
                dot="error",
            )
            messagebox.showerror(
                "Conversion Failed",
                f"No {fmt_label} files were created ({failed or total} of {total} failed).\n\n"
                f"Last error:\n{reason}\n\n"
                "Open 'About' (Diagnostics tab) to copy the full error log.",
            )
            return

        if failed > 0:
            reason = last_error or "One or more items failed."
            short_reason = reason if len(reason) <= 80 else f"{reason[:77]}..."
            self._set_status(
                f"Finished with {failed} error(s) - saved {completed} of {total} ({short_reason})",
                color=ERROR_STATUS_COLOR,
                dot="error",
            )
            messagebox.showwarning(
                "Completed With Errors",
                f"Saved {completed} of {total} {fmt_label} file(s) to:\n{output_dir}\n\n"
                f"{failed} {'item' if failed == 1 else 'items'} failed. Last error:\n{reason}\n\n"
                "Open 'About' (Diagnostics tab) to copy the full error log.",
            )
            return

        self._set_status(
            f"Saved {completed} {file_noun} to {output_dir}.",
            color=SUCCESS_STATUS_COLOR,
            dot="ready",
        )

    def _on_cancel(self) -> None:
        if not self._is_converting:
            return
        self._cancel_event.set()
        self.cancel_btn.configure(state="disabled", text="Stopping...")
        self._set_status("Cancelling current conversion...", dot="active")

    def _on_close(self) -> None:
        if self._is_converting:
            if not messagebox.askyesno(
                "Conversion In Progress",
                "A conversion is currently running. Cancel it and exit?",
            ):
                return
            self._cancel_event.set()
        self._on_output_dir_commit()
        self.destroy()


def main() -> None:
    harden_windows_dll_search_order()
    _set_windows_app_user_model_id()
    app = YouTubeToWavApp()
    app.mainloop()


if __name__ == "__main__":
    main()
