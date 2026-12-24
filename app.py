"""Native Windows Desktop GUI for YouWav (YouTube to WAV Converter)."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Callable, Optional

import customtkinter as ctk

from converter import (
    BIT_DEPTHS,
    CHANNELS,
    SAMPLE_RATES,
    AudioSettings,
    ConversionCancelled,
    ConversionLimits,
    DiagnosticsInfo,
    TrackItem,
    convert_track,
    extract_urls_from_text,
    format_duration,
    get_diagnostics,
    harden_windows_dll_search_order,
    read_bundled_doc,
    resolve_urls,
    update_yt_dlp,
    validate_trim_range,
)
from version import APP_DESCRIPTION, APP_DISPLAY_NAME, APP_NAME, APP_VERSION


STATUS_COLORS = {
    "Queued": ("#64748B", "#94A3B8"),
    "Downloading": ("#2563EB", "#60A5FA"),
    "Converting": ("#D97706", "#FBBF24"),
    "Done": ("#15803D", "#4ADE80"),
    "Error": ("#DC2626", "#F87171"),
    "Cancelled": ("#6B7280", "#9CA3AF"),
}


def _windows_explorer_exe() -> str:
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    candidate = system_root / "explorer.exe"
    return str(candidate)


def _is_unc_path(raw_path: str) -> bool:
    stripped = raw_path.strip()
    return stripped.startswith("\\\\") or stripped.startswith("//")


class AboutDiagnosticsDialog(ctk.CTkToplevel):
    """Modal window showing bundled tool versions, yt-dlp self-updater, and licenses."""

    def __init__(self, master: YouTubeToWavApp) -> None:
        super().__init__(master)
        self._parent_app = master
        self.title(f"About & Diagnostics — {APP_NAME}")
        self.geometry("680x540")
        self.minsize(600, 460)
        self.transient(master)
        self.grab_set()

        self._diagnostics: Optional[DiagnosticsInfo] = None
        self._is_updating = False

        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Header
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=18, pady=(16, 6))
        header.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            header,
            text=f"{APP_NAME}  v{APP_VERSION}",
            font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            header,
            text=APP_DESCRIPTION,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=("#64748B", "#94A3B8"),
            anchor="w",
        ).grid(row=1, column=0, sticky="w")

        # Tabs
        self.tabs = ctk.CTkTabview(self, corner_radius=10)
        self.tabs.grid(row=1, column=0, sticky="nsew", padx=18, pady=(4, 12))
        self.diag_tab = self.tabs.add("Diagnostics")
        self.legal_tab = self.tabs.add("License & Notices")

        self._build_diagnostics_tab()
        self._build_legal_tab()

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
            fg_color=("#E2E8F0", "#2A3444"),
            hover_color=("#CBD5E1", "#3A465A"),
            text_color=("#1E293B", "#E2E8F0"),
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self.destroy,
        ).grid(row=0, column=1, sticky="e")

        self.refresh_diagnostics()

    def _build_diagnostics_tab(self) -> None:
        self.diag_tab.grid_columnconfigure(0, weight=1)
        self.diag_tab.grid_rowconfigure(2, weight=1)

        env_card = ctk.CTkFrame(
            self.diag_tab,
            corner_radius=8,
            border_width=1,
            border_color=("#D5DCE6", "#2B3445"),
            fg_color=("#FFFFFF", "#161D2A"),
        )
        env_card.grid(row=0, column=0, sticky="ew", padx=6, pady=(6, 10))
        env_card.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            env_card,
            text="Install Folder:",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=("#475569", "#94A3B8"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=(12, 8), pady=(10, 4))
        self.install_dir_lbl = ctk.CTkLabel(
            env_card,
            text="Checking...",
            font=ctk.CTkFont(family="Consolas", size=11),
            anchor="w",
        )
        self.install_dir_lbl.grid(row=0, column=1, sticky="ew", padx=(0, 12), pady=(10, 4))

        ctk.CTkLabel(
            env_card,
            text="Bundled bin/:",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=("#475569", "#94A3B8"),
            anchor="w",
        ).grid(row=1, column=0, sticky="w", padx=(12, 8), pady=(2, 10))
        self.bin_dir_lbl = ctk.CTkLabel(
            env_card,
            text="Checking...",
            font=ctk.CTkFont(family="Consolas", size=11),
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
            border_color=("#D5DCE6", "#2B3445"),
            fg_color=("#FFFFFF", "#161D2A"),
        )
        tools_card.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 10))
        tools_card.grid_columnconfigure(2, weight=1)

        for col, text in enumerate(("Component", "Version", "Resolved Path")):
            ctk.CTkLabel(
                tools_card,
                text=text,
                font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
                text_color=("#475569", "#94A3B8"),
                anchor="w",
            ).grid(row=0, column=col, sticky="w", padx=12, pady=(10, 4))

        self._tool_labels: dict[str, tuple[ctk.CTkLabel, ctk.CTkLabel]] = {}
        for idx, (key, display) in enumerate(
            [("yt_dlp", "yt-dlp"), ("deno", "Deno"), ("ffmpeg", "FFmpeg")], start=1
        ):
            ctk.CTkLabel(
                tools_card,
                text=display,
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                anchor="w",
            ).grid(row=idx, column=0, sticky="w", padx=12, pady=5)

            ver_lbl = ctk.CTkLabel(
                tools_card,
                text="Checking...",
                font=ctk.CTkFont(family="Consolas", size=11),
                anchor="w",
            )
            ver_lbl.grid(row=idx, column=1, sticky="w", padx=12, pady=5)

            path_lbl = ctk.CTkLabel(
                tools_card,
                text="",
                font=ctk.CTkFont(family="Consolas", size=10),
                text_color=("#64748B", "#94A3B8"),
                anchor="w",
            )
            path_lbl.grid(row=idx, column=2, sticky="ew", padx=12, pady=5)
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

        self.update_ytdlp_btn = ctk.CTkButton(
            btn_row,
            text="Check / Update yt-dlp",
            width=165,
            height=30,
            corner_radius=8,
            fg_color=("#E11D48", "#E11D48"),
            hover_color=("#BE123C", "#F43F5E"),
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._on_update_ytdlp,
        )
        self.update_ytdlp_btn.grid(row=0, column=0, padx=(0, 8))

        self.refresh_btn = ctk.CTkButton(
            btn_row,
            text="Refresh",
            width=82,
            height=30,
            corner_radius=8,
            fg_color=("#E2E8F0", "#242F42"),
            hover_color=("#CBD5E1", "#324059"),
            text_color=("#1E293B", "#E2E8F0"),
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self.refresh_diagnostics,
        )
        self.refresh_btn.grid(row=0, column=1, padx=(0, 8))

        self.copy_btn = ctk.CTkButton(
            btn_row,
            text="Copy Report",
            width=102,
            height=30,
            corner_radius=8,
            fg_color="transparent",
            border_width=1,
            border_color=("#CBD5E1", "#334155"),
            hover_color=("#E2E8F0", "#242F42"),
            text_color=("#475569", "#CBD5E1"),
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._copy_report,
        )
        self.copy_btn.grid(row=0, column=2)

        self.update_log = ctk.CTkTextbox(
            actions,
            height=90,
            corner_radius=8,
            border_width=1,
            border_color=("#CBD5E1", "#2D394E"),
            font=ctk.CTkFont(family="Consolas", size=11),
        )
        self.update_log.grid(row=1, column=0, sticky="nsew")
        self._set_log_text(
            "Bundled binaries are resolved explicitly from bin/ without relying on system PATH.\n"
            "Use 'Check / Update yt-dlp' to update yt-dlp.exe from yt-dlp/yt-dlp@stable."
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
            border_width=1,
            border_color=("#CBD5E1", "#2D394E"),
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

    def refresh_diagnostics(self) -> None:
        self.refresh_btn.configure(state="disabled")

        def worker() -> None:
            info = get_diagnostics()
            self.after(0, lambda: self._apply_diagnostics(info))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_diagnostics(self, info: DiagnosticsInfo) -> None:
        if not self.winfo_exists():
            return
        self._diagnostics = info
        self.refresh_btn.configure(state="normal")

        self.install_dir_lbl.configure(text=str(info.install_dir))
        self.bin_dir_lbl.configure(text=str(info.bin_dir))
        if info.bin_writable:
            self.writable_badge.configure(
                text="Writable ✓", text_color=("#15803D", "#4ADE80")
            )
        else:
            self.writable_badge.configure(
                text="Read-only ✗", text_color=("#DC2626", "#F87171")
            )

        for key, tool in (
            ("yt_dlp", info.yt_dlp),
            ("deno", info.deno),
            ("ffmpeg", info.ffmpeg),
        ):
            ver_lbl, path_lbl = self._tool_labels[key]
            healthy = tool.exists and tool.ok
            ver_color = ("#15803D", "#4ADE80") if healthy else ("#DC2626", "#F87171")
            ver_lbl.configure(text=tool.version, text_color=ver_color)
            path_lbl.configure(text=str(tool.path))

    def _on_update_ytdlp(self) -> None:
        if self._is_updating:
            return
        if self._parent_app._is_converting or self._parent_app._is_fetching:
            messagebox.showwarning(
                "Busy",
                "Please wait for active metadata fetching or conversions to finish before updating yt-dlp.",
            )
            return

        self._is_updating = True
        self.update_ytdlp_btn.configure(state="disabled", text="Updating...")
        self._set_log_text(
            "Running bundled bin/yt-dlp.exe --ignore-config --update-to yt-dlp/yt-dlp@stable ...\n"
        )

        def worker() -> None:
            ok, output = update_yt_dlp()
            self.after(0, lambda: self._on_update_finished(ok, output))

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_finished(self, ok: bool, output: str) -> None:
        if not self.winfo_exists():
            return
        self._is_updating = False
        self.update_ytdlp_btn.configure(state="normal", text="Check / Update yt-dlp")
        prefix = "[OK]\n" if ok else "[FAILED]\n"
        self._set_log_text(prefix + output)
        self.refresh_diagnostics()
        self._parent_app._check_tools_status()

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
    ) -> None:
        super().__init__(
            master,
            corner_radius=10,
            border_width=1,
            border_color=("#D5DCE6", "#2B3445"),
            fg_color=("#FFFFFF", "#1B2230"),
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
            anchor="w",
        )
        self.title_label.grid(row=0, column=0, sticky="ew")

        subtitle_parts = []
        if track.channel:
            subtitle_parts.append(track.channel)
        subtitle_parts.append(f"Duration: {format_duration(track.duration)}")
        self.meta_label = ctk.CTkLabel(
            meta_frame,
            text="  •  ".join(subtitle_parts),
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=("#64748B", "#94A3B8"),
            anchor="w",
        )
        self.meta_label.grid(row=1, column=0, sticky="ew")

        trim_frame = ctk.CTkFrame(top_frame, fg_color="transparent")
        trim_frame.grid(row=0, column=1, sticky="e", padx=(0, 8))

        ctk.CTkLabel(
            trim_frame,
            text="Trim:",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=("#64748B", "#94A3B8"),
        ).grid(row=0, column=0, padx=(0, 4))

        self.start_entry = ctk.CTkEntry(
            trim_frame,
            width=64,
            height=26,
            placeholder_text="0:00",
            font=ctk.CTkFont(family="Segoe UI", size=11),
        )
        self.start_entry.grid(row=0, column=1)
        if track.trim_start:
            self.start_entry.insert(0, track.trim_start)

        ctk.CTkLabel(
            trim_frame,
            text="–",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=("#64748B", "#94A3B8"),
        ).grid(row=0, column=2, padx=3)

        self.end_entry = ctk.CTkEntry(
            trim_frame,
            width=64,
            height=26,
            placeholder_text="End",
            font=ctk.CTkFont(family="Segoe UI", size=11),
        )
        self.end_entry.grid(row=0, column=3)
        if track.trim_end:
            self.end_entry.insert(0, track.trim_end)

        self.action_btn = ctk.CTkButton(
            top_frame,
            text="Remove",
            width=72,
            height=26,
            corner_radius=6,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            fg_color=("#E2E8F0", "#2A3444"),
            hover_color=("#CBD5E1", "#3A465A"),
            text_color=("#1E293B", "#E2E8F0"),
            command=self._handle_action,
        )
        self.action_btn.grid(row=0, column=2, sticky="e")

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
            height=8,
            corner_radius=4,
            progress_color=("#E11D48", "#F43F5E"),
        )
        self.progress_bar.grid(row=0, column=1, sticky="ew", padx=(6, 10))
        self.progress_bar.set(track.progress)

        self.detail_label = ctk.CTkLabel(
            bottom_frame,
            text="Ready",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=("#64748B", "#94A3B8"),
            anchor="e",
            width=190,
        )
        self.detail_label.grid(row=0, column=2, sticky="e")

    def _handle_action(self) -> None:
        if self.track.status == "Done" and self.track.output_path:
            self._on_reveal(self.track.output_path)
        else:
            self._on_remove(self.track.id)

    def sync_trim_to_track(self) -> None:
        self.track.trim_start = self.start_entry.get().strip()
        self.track.trim_end = self.end_entry.get().strip()

    def set_trim_values(self, start: str, end: str) -> None:
        if self.start_entry.cget("state") == "disabled":
            return
        self.start_entry.delete(0, "end")
        if start:
            self.start_entry.insert(0, start)
        self.end_entry.delete(0, "end")
        if end:
            self.end_entry.insert(0, end)
        self.sync_trim_to_track()

    def set_locked(self, locked: bool) -> None:
        state = "disabled" if locked else "normal"
        self.start_entry.configure(state=state)
        self.end_entry.configure(state=state)
        if locked and self.track.status != "Done":
            self.action_btn.configure(state="disabled")
        else:
            self.action_btn.configure(state="normal")

    def update_status(
        self,
        status: str,
        progress: float,
        detail: str = "",
        output_path: Optional[str] = None,
    ) -> None:
        self.track.status = status
        self.track.progress = progress
        self.track.detail = detail
        if output_path is not None:
            self.track.output_path = output_path

        color = STATUS_COLORS.get(status, STATUS_COLORS["Queued"])
        self.status_label.configure(text=status, text_color=color)
        self.progress_bar.set(max(0.0, min(1.0, progress)))
        display_detail = detail if len(detail) <= 36 else f"{detail[:33]}..."
        self.detail_label.configure(text=display_detail or status)

        if status == "Done":
            self.progress_bar.configure(progress_color=("#16A34A", "#22C55E"))
            self.action_btn.configure(
                text="Show File",
                state="normal",
                fg_color=("#DCFCE7", "#14532D"),
                hover_color=("#BBF7D0", "#166534"),
                text_color=("#14532D", "#DCFCE7"),
            )
            self.start_entry.configure(state="disabled")
            self.end_entry.configure(state="disabled")
        elif status == "Error":
            self.progress_bar.configure(progress_color=("#DC2626", "#EF4444"))
            self.action_btn.configure(text="Remove", state="normal")
        elif status == "Cancelled":
            self.progress_bar.configure(progress_color=("#6B7280", "#9CA3AF"))
            self.action_btn.configure(text="Remove", state="normal")
        else:
            self.progress_bar.configure(progress_color=("#E11D48", "#F43F5E"))


class YouTubeToWavApp(ctk.CTk):
    """Main desktop application window."""

    def __init__(self) -> None:
        harden_windows_dll_search_order()
        super().__init__()

        ctk.set_appearance_mode("Dark")
        ctk.set_default_color_theme("blue")

        self.title(APP_DISPLAY_NAME)
        self.geometry("960x760")
        self.minsize(840, 640)

        self._rows: dict[str, TrackRow] = {}
        self._row_order: list[str] = []
        self._is_fetching = False
        self._is_converting = False
        self._cancel_event = threading.Event()
        self._about_dialog: Optional[AboutDiagnosticsDialog] = None

        default_out = Path.home() / "Downloads" / "YouWav"
        self.output_dir_var = tk.StringVar(value=str(default_out))
        self.expand_playlists_var = tk.BooleanVar(value=True)
        self.youtube_only_var = tk.BooleanVar(value=True)
        self.sample_rate_var = tk.StringVar(value="44.1 kHz (CD)")
        self.bit_depth_var = tk.StringVar(value="16-bit PCM")
        self.channels_var = tk.StringVar(value="Stereo (2 ch)")

        self._build_ui()
        self._check_tools_status()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        # 1. Header Bar
        header = ctk.CTkFrame(self, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 8))
        header.grid_columnconfigure(0, weight=1)

        title_col = ctk.CTkFrame(header, fg_color="transparent")
        title_col.grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            title_col,
            text=APP_NAME,
            font=ctk.CTkFont(family="Segoe UI", size=22, weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkLabel(
            title_col,
            text=APP_DESCRIPTION,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=("#64748B", "#94A3B8"),
        ).grid(row=1, column=0, sticky="w")

        header_controls = ctk.CTkFrame(header, fg_color="transparent")
        header_controls.grid(row=0, column=1, sticky="e")

        self.about_btn = ctk.CTkButton(
            header_controls,
            text="Diagnostics / About",
            width=136,
            height=28,
            corner_radius=7,
            fg_color="transparent",
            border_width=1,
            border_color=("#CBD5E1", "#334155"),
            hover_color=("#E2E8F0", "#242F42"),
            text_color=("#334155", "#CBD5E1"),
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._open_about_dialog,
        )
        self.about_btn.grid(row=0, column=0, padx=(0, 12))

        ctk.CTkLabel(
            header_controls,
            text="Theme",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=("#64748B", "#94A3B8"),
        ).grid(row=0, column=1, padx=(0, 6))

        self.theme_menu = ctk.CTkSegmentedButton(
            header_controls,
            values=["Dark", "Light", "System"],
            command=self._change_theme,
            height=28,
            font=ctk.CTkFont(family="Segoe UI", size=11),
        )
        self.theme_menu.set("Dark")
        self.theme_menu.grid(row=0, column=2)

        # 2. URL Input Card
        url_card = ctk.CTkFrame(
            self,
            corner_radius=12,
            border_width=1,
            border_color=("#D5DCE6", "#263042"),
            fg_color=("#F8FAFC", "#141A26"),
        )
        url_card.grid(row=1, column=0, sticky="ew", padx=20, pady=(4, 10))
        url_card.grid_columnconfigure(0, weight=1)

        url_top = ctk.CTkFrame(url_card, fg_color="transparent")
        url_top.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))
        url_top.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            url_top,
            text="YouTube URLs or Playlist Links (one per line for batch)",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
        ).grid(row=0, column=0, sticky="w")

        self.youtube_only_cb = ctk.CTkCheckBox(
            url_top,
            text="YouTube links only",
            variable=self.youtube_only_var,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            checkbox_width=18,
            checkbox_height=18,
        )
        self.youtube_only_cb.grid(row=0, column=1, sticky="e", padx=(0, 12))

        self.expand_playlists_cb = ctk.CTkCheckBox(
            url_top,
            text="Expand playlists",
            variable=self.expand_playlists_var,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            checkbox_width=18,
            checkbox_height=18,
        )
        self.expand_playlists_cb.grid(row=0, column=2, sticky="e")

        self.url_textbox = ctk.CTkTextbox(
            url_card,
            height=68,
            corner_radius=8,
            border_width=1,
            border_color=("#CBD5E1", "#2D394E"),
            font=ctk.CTkFont(family="Consolas", size=12),
        )
        self.url_textbox.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 8))
        self.url_textbox.bind("<Control-Return>", lambda _e: self._on_add_urls())

        url_actions = ctk.CTkFrame(url_card, fg_color="transparent")
        url_actions.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 12))
        url_actions.grid_columnconfigure(2, weight=1)

        self.paste_btn = ctk.CTkButton(
            url_actions,
            text="Paste Clipboard",
            width=116,
            height=32,
            corner_radius=8,
            fg_color=("#E2E8F0", "#242F42"),
            hover_color=("#CBD5E1", "#324059"),
            text_color=("#1E293B", "#E2E8F0"),
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._paste_clipboard,
        )
        self.paste_btn.grid(row=0, column=0, padx=(0, 8))

        self.clear_input_btn = ctk.CTkButton(
            url_actions,
            text="Clear",
            width=70,
            height=32,
            corner_radius=8,
            fg_color="transparent",
            border_width=1,
            border_color=("#CBD5E1", "#334155"),
            hover_color=("#E2E8F0", "#242F42"),
            text_color=("#475569", "#CBD5E1"),
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=lambda: self.url_textbox.delete("1.0", "end"),
        )
        self.clear_input_btn.grid(row=0, column=1)

        self.fetch_hint_label = ctk.CTkLabel(
            url_actions,
            text="Tip: Ctrl+Enter adds URLs to queue",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=("#64748B", "#94A3B8"),
            anchor="e",
        )
        self.fetch_hint_label.grid(row=0, column=2, sticky="ew", padx=12)

        self.add_btn = ctk.CTkButton(
            url_actions,
            text="+ Add to Queue",
            width=140,
            height=32,
            corner_radius=8,
            fg_color=("#E11D48", "#E11D48"),
            hover_color=("#BE123C", "#F43F5E"),
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._on_add_urls,
        )
        self.add_btn.grid(row=0, column=3, sticky="e")

        # 3. Settings & Trim Row
        settings_card = ctk.CTkFrame(
            self,
            corner_radius=12,
            border_width=1,
            border_color=("#D5DCE6", "#263042"),
            fg_color=("#F8FAFC", "#141A26"),
        )
        settings_card.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 10))
        settings_card.grid_columnconfigure((0, 1, 2, 3), weight=1)

        # Sample Rate
        sr_col = ctk.CTkFrame(settings_card, fg_color="transparent")
        sr_col.grid(row=0, column=0, sticky="ew", padx=(14, 8), pady=(10, 6))
        sr_col.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            sr_col,
            text="Sample Rate",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=("#475569", "#CBD5E1"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w", pady=(0, 3))
        self.sr_menu = ctk.CTkOptionMenu(
            sr_col,
            values=list(SAMPLE_RATES.keys()),
            variable=self.sample_rate_var,
            height=30,
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.sr_menu.grid(row=1, column=0, sticky="ew")

        # Bit Depth
        bd_col = ctk.CTkFrame(settings_card, fg_color="transparent")
        bd_col.grid(row=0, column=1, sticky="ew", padx=8, pady=(10, 6))
        bd_col.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            bd_col,
            text="Bit Depth",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=("#475569", "#CBD5E1"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w", pady=(0, 3))
        self.bd_menu = ctk.CTkOptionMenu(
            bd_col,
            values=list(BIT_DEPTHS.keys()),
            variable=self.bit_depth_var,
            height=30,
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.bd_menu.grid(row=1, column=0, sticky="ew")

        # Channels
        ch_col = ctk.CTkFrame(settings_card, fg_color="transparent")
        ch_col.grid(row=0, column=2, sticky="ew", padx=8, pady=(10, 6))
        ch_col.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            ch_col,
            text="Channels",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=("#475569", "#CBD5E1"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w", pady=(0, 3))
        self.ch_menu = ctk.CTkOptionMenu(
            ch_col,
            values=list(CHANNELS.keys()),
            variable=self.channels_var,
            height=30,
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.ch_menu.grid(row=1, column=0, sticky="ew")

        # Default Trim Timestamps
        trim_col = ctk.CTkFrame(settings_card, fg_color="transparent")
        trim_col.grid(row=0, column=3, sticky="ew", padx=(8, 14), pady=(10, 6))
        trim_col.grid_columnconfigure((0, 2), weight=1)

        trim_lbl_row = ctk.CTkFrame(trim_col, fg_color="transparent")
        trim_lbl_row.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 3))
        trim_lbl_row.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            trim_lbl_row,
            text="Default Trim (mm:ss)",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=("#475569", "#CBD5E1"),
            anchor="w",
        ).grid(row=0, column=0, sticky="w")

        self.apply_trim_btn = ctk.CTkButton(
            trim_lbl_row,
            text="Apply to queued",
            width=92,
            height=20,
            corner_radius=5,
            fg_color="transparent",
            hover_color=("#E2E8F0", "#242F42"),
            text_color=("#2563EB", "#60A5FA"),
            font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"),
            command=self._apply_default_trim_to_queue,
        )
        self.apply_trim_btn.grid(row=0, column=1, sticky="e")

        self.default_start_entry = ctk.CTkEntry(
            trim_col,
            height=30,
            placeholder_text="Start (0:00)",
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.default_start_entry.grid(row=1, column=0, sticky="ew")

        ctk.CTkLabel(
            trim_col,
            text="–",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=("#64748B", "#94A3B8"),
        ).grid(row=1, column=1, padx=4)

        self.default_end_entry = ctk.CTkEntry(
            trim_col,
            height=30,
            placeholder_text="End",
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.default_end_entry.grid(row=1, column=2, sticky="ew")

        # Output folder selector
        out_row = ctk.CTkFrame(settings_card, fg_color="transparent")
        out_row.grid(row=1, column=0, columnspan=4, sticky="ew", padx=14, pady=(4, 12))
        out_row.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            out_row,
            text="Output Folder:",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=("#475569", "#CBD5E1"),
        ).grid(row=0, column=0, padx=(0, 8))

        self.output_entry = ctk.CTkEntry(
            out_row,
            textvariable=self.output_dir_var,
            height=30,
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.output_entry.grid(row=0, column=1, sticky="ew", padx=(0, 8))

        self.browse_btn = ctk.CTkButton(
            out_row,
            text="Browse...",
            width=86,
            height=30,
            corner_radius=8,
            fg_color=("#E2E8F0", "#242F42"),
            hover_color=("#CBD5E1", "#324059"),
            text_color=("#1E293B", "#E2E8F0"),
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._browse_output_folder,
        )
        self.browse_btn.grid(row=0, column=2, padx=(0, 6))

        self.open_folder_btn = ctk.CTkButton(
            out_row,
            text="Open Folder",
            width=96,
            height=30,
            corner_radius=8,
            fg_color="transparent",
            border_width=1,
            border_color=("#CBD5E1", "#334155"),
            hover_color=("#E2E8F0", "#242F42"),
            text_color=("#475569", "#CBD5E1"),
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._open_output_folder,
        )
        self.open_folder_btn.grid(row=0, column=3)

        # 4. Queue Panel
        queue_card = ctk.CTkFrame(
            self,
            corner_radius=12,
            border_width=1,
            border_color=("#D5DCE6", "#263042"),
            fg_color=("#F8FAFC", "#141A26"),
        )
        queue_card.grid(row=3, column=0, sticky="nsew", padx=20, pady=(0, 10))
        queue_card.grid_columnconfigure(0, weight=1)
        queue_card.grid_rowconfigure(1, weight=1)

        q_header = ctk.CTkFrame(queue_card, fg_color="transparent")
        q_header.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 6))
        q_header.grid_columnconfigure(0, weight=1)

        self.queue_title_label = ctk.CTkLabel(
            q_header,
            text="Queue (0 tracks)",
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            anchor="w",
        )
        self.queue_title_label.grid(row=0, column=0, sticky="w")

        self.clear_done_btn = ctk.CTkButton(
            q_header,
            text="Clear Completed",
            width=112,
            height=26,
            corner_radius=6,
            fg_color="transparent",
            hover_color=("#E2E8F0", "#242F42"),
            text_color=("#64748B", "#94A3B8"),
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._clear_completed,
        )
        self.clear_done_btn.grid(row=0, column=1, padx=(0, 6))

        self.clear_all_btn = ctk.CTkButton(
            q_header,
            text="Clear All",
            width=74,
            height=26,
            corner_radius=6,
            fg_color="transparent",
            hover_color=("#FEE2E2", "#3B1D24"),
            text_color=("#DC2626", "#F87171"),
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._clear_all,
        )
        self.clear_all_btn.grid(row=0, column=2)

        self.queue_scroll = ctk.CTkScrollableFrame(
            queue_card,
            corner_radius=8,
            fg_color=("#F1F5F9", "#0F141E"),
        )
        self.queue_scroll.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
        self.queue_scroll.grid_columnconfigure(0, weight=1)

        self.empty_label = ctk.CTkLabel(
            self.queue_scroll,
            text="No tracks in queue yet.\nPaste a YouTube video, playlist, or list of URLs above and click '+ Add to Queue'.",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=("#64748B", "#64748B"),
            justify="center",
        )
        self.empty_label.grid(row=0, column=0, pady=60)

        # 5. Bottom Footer / Conversion Controls
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=4, column=0, sticky="ew", padx=20, pady=(2, 16))
        footer.grid_columnconfigure(0, weight=1)

        status_col = ctk.CTkFrame(footer, fg_color="transparent")
        status_col.grid(row=0, column=0, sticky="ew", padx=(0, 14))
        status_col.grid_columnconfigure(0, weight=1)

        self.overall_status_label = ctk.CTkLabel(
            status_col,
            text="Checking bundled binaries...",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=("#475569", "#CBD5E1"),
            anchor="w",
        )
        self.overall_status_label.grid(row=0, column=0, sticky="ew", pady=(0, 4))

        self.overall_progress = ctk.CTkProgressBar(
            status_col,
            height=10,
            corner_radius=5,
            progress_color=("#E11D48", "#F43F5E"),
        )
        self.overall_progress.grid(row=1, column=0, sticky="ew")
        self.overall_progress.set(0)

        self.cancel_btn = ctk.CTkButton(
            footer,
            text="Cancel",
            width=96,
            height=38,
            corner_radius=8,
            fg_color=("#E2E8F0", "#2A3444"),
            hover_color=("#CBD5E1", "#3A465A"),
            text_color=("#1E293B", "#E2E8F0"),
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            state="disabled",
            command=self._on_cancel,
        )
        self.cancel_btn.grid(row=0, column=1, padx=(0, 8))

        self.convert_btn = ctk.CTkButton(
            footer,
            text="Convert Queue to WAV",
            width=190,
            height=38,
            corner_radius=8,
            fg_color=("#E11D48", "#E11D48"),
            hover_color=("#BE123C", "#F43F5E"),
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=self._on_start_conversion,
        )
        self.convert_btn.grid(row=0, column=2)

    def _current_limits(self) -> ConversionLimits:
        return ConversionLimits.from_env(allow_other_hosts=not self.youtube_only_var.get())

    def _check_tools_status(self) -> None:
        def worker() -> None:
            info = get_diagnostics()
            self.after(0, lambda: self._apply_tools_status(info))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_tools_status(self, info: DiagnosticsInfo) -> None:
        if not self.winfo_exists():
            return
        missing = [
            tool.name
            for tool in (info.yt_dlp, info.deno, info.ffmpeg)
            if not tool.exists
        ]
        unhealthy = [
            tool.name
            for tool in (info.yt_dlp, info.deno, info.ffmpeg)
            if tool.exists and not tool.ok
        ]
        if missing:
            self.overall_status_label.configure(
                text=f"Missing bundled binaries in bin/: {', '.join(missing)}  (see Diagnostics)"
            )
        elif unhealthy:
            self.overall_status_label.configure(
                text=f"Bundled tool error: {', '.join(unhealthy)} failed health check  (see Diagnostics)"
            )
        else:
            self.overall_status_label.configure(
                text=f"Ready  •  yt-dlp {info.yt_dlp.version}  •  Deno {info.deno.version}  •  FFmpeg ready"
            )

    def _open_about_dialog(self) -> None:
        if self._about_dialog is not None and self._about_dialog.winfo_exists():
            self._about_dialog.focus()
            return
        self._about_dialog = AboutDiagnosticsDialog(self)

    def _change_theme(self, mode: str) -> None:
        ctk.set_appearance_mode(mode)

    def _paste_clipboard(self) -> None:
        try:
            clip = self.clipboard_get()
        except tk.TclError:
            return
        if clip:
            current = self.url_textbox.get("1.0", "end").strip()
            if current:
                self.url_textbox.insert("end", "\n" + clip.strip())
            else:
                self.url_textbox.delete("1.0", "end")
                self.url_textbox.insert("1.0", clip.strip())

    def _browse_output_folder(self) -> None:
        initial = self.output_dir_var.get().strip() or str(Path.home() / "Downloads")
        chosen = filedialog.askdirectory(
            title="Select Output Folder for WAV Files",
            initialdir=initial if Path(initial).exists() else str(Path.home()),
        )
        if chosen:
            self.output_dir_var.set(chosen)

    def _open_output_folder(self) -> None:
        raw_dir = self.output_dir_var.get().strip() or str(Path.home() / "Downloads")
        if _is_unc_path(raw_dir):
            if not messagebox.askyesno(
                "Open Network Folder?",
                f"This path points to a network share:\n{raw_dir}\n\nOpen it anyway?",
            ):
                return
        folder = Path(raw_dir)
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
                subprocess.Popen([_windows_explorer_exe(), f"/select,{path}"])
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
        self.overall_status_label.configure(
            text=f"Applied trim range to {updated} queued track(s)."
        )

    def _on_add_urls(self) -> None:
        if self._is_fetching:
            return

        raw = self.url_textbox.get("1.0", "end")
        urls = extract_urls_from_text(raw)
        if not urls:
            messagebox.showinfo(
                "No URLs Found",
                "Please paste at least one valid URL (starting with http:// or https://).",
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
        limits = self._current_limits()
        self._is_fetching = True
        self.add_btn.configure(state="disabled", text="Fetching...")
        self.fetch_hint_label.configure(text=f"Reading metadata for {len(urls)} link(s)...")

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
        self.add_btn.configure(state="normal", text="+ Add to Queue")
        self.fetch_hint_label.configure(text="Tip: Ctrl+Enter adds URLs to queue")

        if tracks:
            self.url_textbox.delete("1.0", "end")
            for track in tracks:
                self._add_track_row(track, reflow=False)
            self._reflow_queue()
            self.overall_status_label.configure(
                text=f"Added {len(tracks)} track(s) to queue."
            )

        if warnings:
            summary = "\n".join(warnings[:5])
            if len(warnings) > 5:
                summary += f"\n...and {len(warnings) - 5} more warning(s)."
            messagebox.showwarning("Some URLs Could Not Be Loaded", summary)

    def _add_track_row(self, track: TrackItem, *, reflow: bool = True) -> None:
        if self.empty_label.winfo_ismapped():
            self.empty_label.grid_forget()

        row = TrackRow(
            self.queue_scroll,
            track=track,
            on_remove=self._remove_track,
            on_reveal=self._reveal_file,
        )
        self._rows[track.id] = row
        self._row_order.append(track.id)
        if reflow:
            self._reflow_queue()

    def _remove_track(self, track_id: str) -> None:
        if self._is_converting:
            return
        row = self._rows.pop(track_id, None)
        if row:
            row.destroy()
        if track_id in self._row_order:
            self._row_order.remove(track_id)
        self._reflow_queue()

    def _clear_completed(self) -> None:
        if self._is_converting:
            return
        to_remove = [
            tid for tid in self._row_order if self._rows[tid].track.status == "Done"
        ]
        for tid in to_remove:
            self._rows.pop(tid).destroy()
            self._row_order.remove(tid)
        self._reflow_queue()

    def _clear_all(self) -> None:
        if self._is_converting:
            return
        for row in self._rows.values():
            row.destroy()
        self._rows.clear()
        self._row_order.clear()
        self.overall_progress.set(0)
        self._reflow_queue()

    def _reflow_queue(self) -> None:
        for idx, tid in enumerate(self._row_order):
            self._rows[tid].grid(row=idx, column=0, sticky="ew", padx=4, pady=4)

        count = len(self._row_order)
        self.queue_title_label.configure(
            text=f"Queue ({count} {'track' if count == 1 else 'tracks'})"
        )
        if count == 0:
            self.empty_label.grid(row=0, column=0, pady=60)

    def _get_audio_settings(self) -> AudioSettings:
        return AudioSettings(
            sample_rate=SAMPLE_RATES[self.sample_rate_var.get()],
            bit_depth=self.bit_depth_var.get(),
            channels=CHANNELS[self.channels_var.get()],
        )

    def _on_start_conversion(self) -> None:
        if self._is_converting:
            return

        pending_ids = [
            tid
            for tid in self._row_order
            if self._rows[tid].track.status in ("Queued", "Error", "Cancelled")
        ]
        if not pending_ids:
            messagebox.showinfo("Nothing to Convert", "Add tracks to the queue first.")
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
                    f"Track: {row.track.title}\n\n{exc}",
                )
                return

        raw_out = self.output_dir_var.get().strip() or str(Path.home() / "Downloads" / "YouWav")
        output_dir = Path(raw_out)
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            if not output_dir.is_dir():
                raise OSError(f"Not a directory: {output_dir}")
        except OSError as exc:
            messagebox.showerror("Invalid Output Folder", f"Could not create folder:\n{exc}")
            return

        settings = self._get_audio_settings()
        limits = self._current_limits()
        self._cancel_event.clear()
        self._set_converting_state(True)
        self.overall_progress.set(0)

        for tid in pending_ids:
            self._rows[tid].update_status("Queued", 0.0, "Waiting...")

        def batch_worker() -> None:
            total = len(pending_ids)
            completed = 0
            failed = 0

            for idx, tid in enumerate(pending_ids):
                row = self._rows.get(tid)
                if not row:
                    continue
                track = row.track

                if self._cancel_event.is_set():
                    self.after(
                        0,
                        lambda r=row: r.update_status("Cancelled", 0.0, "Cancelled"),
                    )
                    continue

                self.after(
                    0,
                    lambda i=idx, t=track: self.overall_status_label.configure(
                        text=f"Processing {i + 1} of {total}: {t.title[:50]}"
                    ),
                )

                def on_track_update(
                    status: str,
                    progress: float,
                    detail: str,
                    *,
                    target_row: TrackRow = row,
                    track_index: int = idx,
                ) -> None:
                    overall = (track_index + progress) / total
                    self.after(
                        0,
                        lambda: (
                            target_row.update_status(status, progress, detail),
                            self.overall_progress.set(overall),
                        ),
                    )

                try:
                    out_path = convert_track(
                        track=track,
                        output_dir=output_dir,
                        settings=settings,
                        status_callback=on_track_update,
                        cancel_event=self._cancel_event,
                        limits=limits,
                    )
                    completed += 1
                    self.after(
                        0,
                        lambda r=row, p=str(out_path): r.update_status(
                            "Done", 1.0, Path(p).name, output_path=p
                        ),
                    )
                except ConversionCancelled:
                    self.after(
                        0,
                        lambda r=row: r.update_status("Cancelled", 0.0, "Cancelled"),
                    )
                    for rem_tid in pending_ids[idx + 1 :]:
                        rem_row = self._rows.get(rem_tid)
                        if rem_row:
                            self.after(
                                0,
                                lambda r=rem_row: r.update_status(
                                    "Cancelled", 0.0, "Cancelled"
                                ),
                            )
                    break
                except Exception as exc:
                    failed += 1
                    err_msg = str(exc)
                    track.error = err_msg
                    self.after(
                        0,
                        lambda r=row, msg=err_msg: r.update_status("Error", 0.0, msg),
                    )

            self.after(
                0,
                lambda: self._on_batch_finished(total, completed, failed),
            )

        threading.Thread(target=batch_worker, daemon=True).start()

    def _on_batch_finished(self, total: int, completed: int, failed: int) -> None:
        self._set_converting_state(False)
        if self._cancel_event.is_set():
            self.overall_status_label.configure(
                text=f"Cancelled  •  {completed} of {total} completed."
            )
        elif failed > 0:
            self.overall_progress.set(1.0)
            self.overall_status_label.configure(
                text=f"Finished with {failed} error(s)  •  {completed} of {total} converted."
            )
        else:
            self.overall_progress.set(1.0)
            self.overall_status_label.configure(
                text=f"All done! Converted {completed} {'file' if completed == 1 else 'files'} to WAV."
            )

    def _on_cancel(self) -> None:
        if not self._is_converting:
            return
        self._cancel_event.set()
        self.cancel_btn.configure(state="disabled", text="Stopping...")
        self.overall_status_label.configure(text="Cancelling current conversion...")

    def _set_converting_state(self, converting: bool) -> None:
        self._is_converting = converting
        state = "disabled" if converting else "normal"
        self.convert_btn.configure(state=state)
        self.sr_menu.configure(state=state)
        self.bd_menu.configure(state=state)
        self.ch_menu.configure(state=state)
        self.output_entry.configure(state=state)
        self.browse_btn.configure(state=state)
        self.clear_all_btn.configure(state=state)
        self.clear_done_btn.configure(state=state)
        self.apply_trim_btn.configure(state=state)

        for row in self._rows.values():
            row.set_locked(converting)

        if converting:
            self.cancel_btn.configure(state="normal", text="Cancel")
        else:
            self.cancel_btn.configure(state="disabled", text="Cancel")

    def _on_close(self) -> None:
        if self._is_converting:
            if not messagebox.askyesno(
                "Conversion In Progress",
                "A conversion is currently running. Cancel it and exit?",
            ):
                return
            self._cancel_event.set()
        self.destroy()


def main() -> None:
    harden_windows_dll_search_order()
    app = YouTubeToWavApp()
    app.mainloop()


if __name__ == "__main__":
    main()
