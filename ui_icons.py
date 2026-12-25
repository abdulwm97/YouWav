"""Supersampled vector-style monochrome icons and logo rendered via Pillow for CustomTkinter."""

from __future__ import annotations

import math
from typing import Callable

import customtkinter as ctk
from PIL import Image, ImageDraw

SS = 4  # 4x supersampling for crisp antialiased edges


def _render_pair(
    size: tuple[int, int],
    draw_fn: Callable[[ImageDraw.ImageDraw, int, int, str], None],
    *,
    light_color: str = "#424A53",
    dark_color: str = "#C9D1D9",
) -> ctk.CTkImage:
    w, h = size
    sw, sh = w * SS, h * SS

    img_light = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    draw_fn(ImageDraw.Draw(img_light), sw, sh, light_color)
    img_light = img_light.resize((w, h), Image.Resampling.LANCZOS)

    img_dark = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    draw_fn(ImageDraw.Draw(img_dark), sw, sh, dark_color)
    img_dark = img_dark.resize((w, h), Image.Resampling.LANCZOS)

    return ctk.CTkImage(light_image=img_light, dark_image=img_dark, size=(w, h))


def _render_single(
    size: tuple[int, int],
    draw_fn: Callable[[ImageDraw.ImageDraw, int, int, str], None],
    color: str,
) -> ctk.CTkImage:
    return _render_pair(size, draw_fn, light_color=color, dark_color=color)


def _rounded_bar(
    d: ImageDraw.ImageDraw, cx: float, cy: float, width: float, height: float, color: str
) -> None:
    x0 = cx - width / 2
    y0 = cy - height / 2
    x1 = cx + width / 2
    y1 = cy + height / 2
    d.rounded_rectangle([x0, y0, x1, y1], radius=width / 2, fill=color)


def _draw_app_logo(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    # 6 audio waveform bars with a subtle play-triangle notch at bottom right
    cy = h * 0.50
    bar_w = w * 0.095
    heights = [0.24, 0.48, 0.80, 0.62, 0.38, 0.20]
    xs = [0.14, 0.27, 0.40, 0.53, 0.66, 0.79]
    for rx, rh in zip(xs, heights):
        _rounded_bar(d, w * rx, cy, bar_w, h * rh, color)
    # Small coral play triangle overlay on lower-right
    tri = [
        (w * 0.64, h * 0.58),
        (w * 0.64, h * 0.88),
        (w * 0.90, h * 0.73),
    ]
    d.polygon(tri, fill="#F87171")


def _draw_waveform(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    cy = h * 0.50
    bar_w = max(2.0, w * 0.10)
    heights = [0.28, 0.62, 0.86, 0.54, 0.30]
    xs = [0.16, 0.33, 0.50, 0.67, 0.84]
    for rx, rh in zip(xs, heights):
        _rounded_bar(d, w * rx, cy, bar_w, h * rh, color)


def _draw_info(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.085))
    pad = int(w * 0.10)
    d.ellipse([pad, pad, w - pad, h - pad], outline=color, width=lw)
    cx = w / 2
    # Dot
    r = w * 0.055
    d.ellipse([cx - r, h * 0.27 - r, cx + r, h * 0.27 + r], fill=color)
    # Stem
    d.line([(cx, h * 0.44), (cx, h * 0.72)], fill=color, width=lw)


def _draw_moon(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.09))
    # Crescent drawn by subtracting an offset circle on a mask
    mask = Image.new("L", (w, h), 0)
    md = ImageDraw.Draw(mask)
    pad = int(w * 0.12)
    md.ellipse([pad, pad, w - pad, h - pad], fill=255)
    # Inner cutout to make ring, then offset cutout for crescent
    md.ellipse([int(w * 0.36), int(h * 0.04), int(w * 1.06), int(h * 0.74)], fill=0)
    # Draw crescent silhouette softly outlined by pasting filled crescent
    colored = Image.new("RGBA", (w, h), color)
    d._image.paste(colored, (0, 0), mask)
    _ = lw


def _draw_sun(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.085))
    cx, cy = w / 2, h / 2
    r = w * 0.20
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=color, width=lw)
    for deg in range(0, 360, 45):
        rad = math.radians(deg)
        x0 = cx + math.cos(rad) * (w * 0.31)
        y0 = cy + math.sin(rad) * (h * 0.31)
        x1 = cx + math.cos(rad) * (w * 0.43)
        y1 = cy + math.sin(rad) * (h * 0.43)
        d.line([(x0, y0), (x1, y1)], fill=color, width=lw)


def _draw_monitor(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.085))
    d.rounded_rectangle(
        [w * 0.10, h * 0.16, w * 0.90, h * 0.68],
        radius=w * 0.08,
        outline=color,
        width=lw,
    )
    d.line([(w * 0.50, h * 0.68), (w * 0.50, h * 0.84)], fill=color, width=lw)
    d.line([(w * 0.30, h * 0.84), (w * 0.70, h * 0.84)], fill=color, width=lw)


def _draw_link(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.09))
    # Draw two interlocked diagonal capsules cleanly
    d.arc([w * 0.40, h * 0.10, w * 0.90, h * 0.60], start=225, end=45, fill=color, width=lw)
    d.arc([w * 0.10, h * 0.40, w * 0.60, h * 0.90], start=45, end=225, fill=color, width=lw)
    d.line([(w * 0.34, h * 0.66), (w * 0.66, h * 0.34)], fill=color, width=lw)
    d.line([(w * 0.44, h * 0.16), (w * 0.28, h * 0.32)], fill=color, width=lw)
    d.line([(w * 0.84, h * 0.56), (w * 0.68, h * 0.72)], fill=color, width=lw)
    d.line([(w * 0.16, h * 0.44), (w * 0.32, h * 0.28)], fill=color, width=lw)
    d.line([(w * 0.56, h * 0.84), (w * 0.72, h * 0.68)], fill=color, width=lw)


def _draw_clipboard(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.085))
    d.rounded_rectangle(
        [w * 0.18, h * 0.20, w * 0.82, h * 0.90],
        radius=w * 0.09,
        outline=color,
        width=lw,
    )
    d.rounded_rectangle(
        [w * 0.34, h * 0.10, w * 0.66, h * 0.28],
        radius=w * 0.06,
        fill=color,
    )


def _draw_trash(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.085))
    d.line([(w * 0.16, h * 0.26), (w * 0.84, h * 0.26)], fill=color, width=lw)
    d.rounded_rectangle(
        [w * 0.36, h * 0.12, w * 0.64, h * 0.26],
        radius=w * 0.04,
        outline=color,
        width=lw,
    )
    d.rounded_rectangle(
        [w * 0.24, h * 0.26, w * 0.76, h * 0.88],
        radius=w * 0.07,
        outline=color,
        width=lw,
    )
    d.line([(w * 0.42, h * 0.42), (w * 0.42, h * 0.74)], fill=color, width=lw)
    d.line([(w * 0.58, h * 0.42), (w * 0.58, h * 0.74)], fill=color, width=lw)


def _draw_plus(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.11))
    d.line([(w * 0.50, h * 0.18), (w * 0.50, h * 0.82)], fill=color, width=lw)
    d.line([(w * 0.18, h * 0.50), (w * 0.82, h * 0.50)], fill=color, width=lw)


def _draw_gear(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.085))
    cx, cy = w / 2, h / 2
    r_inner = w * 0.16
    r_outer = w * 0.30
    d.ellipse([cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner], outline=color, width=lw)
    d.ellipse([cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer], outline=color, width=lw)
    for deg in range(0, 360, 45):
        rad = math.radians(deg)
        x0 = cx + math.cos(rad) * (w * 0.29)
        y0 = cy + math.sin(rad) * (h * 0.29)
        x1 = cx + math.cos(rad) * (w * 0.44)
        y1 = cy + math.sin(rad) * (h * 0.44)
        d.line([(x0, y0), (x1, y1)], fill=color, width=max(2, int(lw * 1.25)))


def _draw_clock(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.085))
    pad = int(w * 0.12)
    d.ellipse([pad, pad, w - pad, h - pad], outline=color, width=lw)
    cx, cy = w / 2, h / 2
    d.line([(cx, cy), (cx, h * 0.28)], fill=color, width=lw)
    d.line([(cx, cy), (w * 0.68, cy + h * 0.10)], fill=color, width=lw)


def _draw_folder(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.085))
    pts = [
        (w * 0.12, h * 0.24),
        (w * 0.40, h * 0.24),
        (w * 0.48, h * 0.34),
        (w * 0.88, h * 0.34),
        (w * 0.88, h * 0.82),
        (w * 0.12, h * 0.82),
    ]
    d.polygon(pts, outline=color)
    # Thicken polygon edges cleanly
    for i in range(len(pts)):
        d.line([pts[i], pts[(i + 1) % len(pts)]], fill=color, width=lw)


def _draw_external_link(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.085))
    # Open box (bottom-left)
    d.line([(w * 0.48, h * 0.20), (w * 0.16, h * 0.20)], fill=color, width=lw)
    d.line([(w * 0.16, h * 0.20), (w * 0.16, h * 0.84)], fill=color, width=lw)
    d.line([(w * 0.16, h * 0.84), (w * 0.80, h * 0.84)], fill=color, width=lw)
    d.line([(w * 0.80, h * 0.84), (w * 0.80, h * 0.52)], fill=color, width=lw)
    # Arrow top-right
    d.line([(w * 0.46, h * 0.54), (w * 0.84, h * 0.16)], fill=color, width=lw)
    d.line([(w * 0.58, h * 0.16), (w * 0.84, h * 0.16)], fill=color, width=lw)
    d.line([(w * 0.84, h * 0.16), (w * 0.84, h * 0.42)], fill=color, width=lw)


def _draw_empty_queue(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    # Left waveform + right playlist lines (matching mockup empty state)
    cy = h * 0.42
    bar_w = max(2.0, w * 0.055)
    for rx, rh in [(0.14, 0.22), (0.24, 0.46), (0.34, 0.68), (0.44, 0.42), (0.54, 0.20)]:
        _rounded_bar(d, w * rx, cy, bar_w, h * rh, color)
    lw = max(2, int(h * 0.065))
    for ry in (0.52, 0.68, 0.84):
        d.line([(w * 0.54, h * ry), (w * 0.88, h * ry)], fill=color, width=lw)
        r = lw * 0.55
        d.ellipse([w * 0.44 - r, h * ry - r, w * 0.44 + r, h * ry + r], fill=color)


def _draw_dot(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    pad = int(w * 0.12)
    d.ellipse([pad, pad, w - pad, h - pad], fill=color)


def _draw_close_x(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    lw = max(2, int(w * 0.11))
    pad = w * 0.24
    d.line([(pad, pad), (w - pad, h - pad)], fill=color, width=lw)
    d.line([(w - pad, pad), (pad, h - pad)], fill=color, width=lw)


def _draw_video_camera(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    """Crisp Lucide-style video camera line icon (rounded body + right lens triangle)."""
    lw = max(2, int(w * 0.085))
    # Camera body on the left
    d.rounded_rectangle(
        [w * 0.08, h * 0.22, w * 0.64, h * 0.78],
        radius=w * 0.10,
        outline=color,
        width=lw,
    )
    # Lens triangle on the right
    pts = [
        (w * 0.64, h * 0.43),
        (w * 0.90, h * 0.26),
        (w * 0.90, h * 0.74),
        (w * 0.64, h * 0.57),
    ]
    for i in range(len(pts)):
        d.line([pts[i], pts[(i + 1) % len(pts)]], fill=color, width=lw)


def _draw_download(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    """Lucide-style download icon (downward arrow into open tray)."""
    lw = max(2, int(w * 0.085))
    cx = w * 0.50
    # Vertical shaft + arrowhead
    d.line([(cx, h * 0.14), (cx, h * 0.64)], fill=color, width=lw)
    d.line([(w * 0.30, h * 0.46), (cx, h * 0.66)], fill=color, width=lw)
    d.line([(w * 0.70, h * 0.46), (cx, h * 0.66)], fill=color, width=lw)
    # Open tray
    d.line([(w * 0.16, h * 0.64), (w * 0.16, h * 0.84)], fill=color, width=lw)
    d.line([(w * 0.16, h * 0.84), (w * 0.84, h * 0.84)], fill=color, width=lw)
    d.line([(w * 0.84, h * 0.84), (w * 0.84, h * 0.64)], fill=color, width=lw)


def _draw_check(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    """Lucide-style subtle checkmark line icon."""
    lw = max(2, int(w * 0.095))
    d.line([(w * 0.18, h * 0.54), (w * 0.41, h * 0.76)], fill=color, width=lw)
    d.line([(w * 0.41, h * 0.76), (w * 0.84, h * 0.28)], fill=color, width=lw)


def _draw_arrow_up_circle(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    """Lucide-style arrow-up-circle icon for app update checks."""
    lw = max(2, int(w * 0.085))
    pad = int(w * 0.10)
    d.ellipse([pad, pad, w - pad, h - pad], outline=color, width=lw)
    cx = w * 0.50
    d.line([(cx, h * 0.70), (cx, h * 0.30)], fill=color, width=lw)
    d.line([(w * 0.32, h * 0.46), (cx, h * 0.29)], fill=color, width=lw)
    d.line([(w * 0.68, h * 0.46), (cx, h * 0.29)], fill=color, width=lw)


def _draw_refresh(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    """Lucide-style clockwise refresh arc with crisp arrowhead."""
    lw = max(2, int(w * 0.085))
    pad = int(w * 0.14)
    d.arc([pad, pad, w - pad, h - pad], start=35, end=325, fill=color, width=lw)
    # Arrowhead at top-right end of arc
    d.line([(w * 0.84, h * 0.16), (w * 0.84, h * 0.40)], fill=color, width=lw)
    d.line([(w * 0.60, h * 0.40), (w * 0.84, h * 0.40)], fill=color, width=lw)


def _draw_file_text(d: ImageDraw.ImageDraw, w: int, h: int, color: str) -> None:
    """Lucide-style document outline with folded corner and text lines."""
    lw = max(2, int(w * 0.085))
    pts = [
        (w * 0.20, h * 0.12),
        (w * 0.60, h * 0.12),
        (w * 0.82, h * 0.34),
        (w * 0.82, h * 0.88),
        (w * 0.20, h * 0.88),
    ]
    for i in range(len(pts)):
        d.line([pts[i], pts[(i + 1) % len(pts)]], fill=color, width=lw)
    # Folded corner inner lines
    d.line([(w * 0.60, h * 0.12), (w * 0.60, h * 0.34)], fill=color, width=lw)
    d.line([(w * 0.60, h * 0.34), (w * 0.82, h * 0.34)], fill=color, width=lw)
    # Text lines
    d.line([(w * 0.34, h * 0.54), (w * 0.68, h * 0.54)], fill=color, width=lw)
    d.line([(w * 0.34, h * 0.70), (w * 0.68, h * 0.70)], fill=color, width=lw)


def render_app_logo_pil(size: int) -> Image.Image:
    """Render the coral-red YouWav waveform logo as a crisp supersampled RGBA PIL Image."""
    sw = size * SS
    img = Image.new("RGBA", (sw, sw), (0, 0, 0, 0))
    _draw_app_logo(ImageDraw.Draw(img), sw, sw, "#E53935")
    return img.resize((size, size), Image.Resampling.LANCZOS)


def save_app_ico(dest: str) -> None:
    """Generate a multi-resolution Windows .ico file for the titlebar, EXE, and installer."""
    sizes = [16, 24, 32, 48, 64, 128, 256]
    base = render_app_logo_pil(256)
    base.save(dest, format="ICO", sizes=[(s, s) for s in sizes])


class IconSet:
    """Lazy-cached icon bundle bound to the active Tk root."""

    def __init__(self) -> None:
        self.app_logo = _render_single((34, 34), _draw_app_logo, "#E53935")
        self.info = _render_pair((15, 15), _draw_info, light_color="#424A53", dark_color="#C9D1D9")
        self.moon = _render_pair((13, 13), _draw_moon, light_color="#424A53", dark_color="#C9D1D9")
        self.sun = _render_pair((13, 13), _draw_sun, light_color="#424A53", dark_color="#8B949E")
        self.monitor = _render_pair(
            (13, 13), _draw_monitor, light_color="#424A53", dark_color="#8B949E"
        )
        self.link = _render_pair((15, 15), _draw_link, light_color="#57606A", dark_color="#8B949E")
        self.clipboard = _render_pair(
            (14, 14), _draw_clipboard, light_color="#424A53", dark_color="#C9D1D9"
        )
        self.trash = _render_pair(
            (14, 14), _draw_trash, light_color="#424A53", dark_color="#C9D1D9"
        )
        self.trash_muted = _render_pair(
            (14, 14), _draw_trash, light_color="#94A3B8", dark_color="#484F58"
        )
        self.close_x = _render_pair(
            (13, 13), _draw_close_x, light_color="#6E7781", dark_color="#8B949E"
        )
        self.plus_white = _render_single((13, 13), _draw_plus, "#FFFFFF")
        self.gear = _render_pair((15, 15), _draw_gear, light_color="#57606A", dark_color="#8B949E")
        self.waveform_muted = _render_pair(
            (15, 15), _draw_waveform, light_color="#57606A", dark_color="#8B949E"
        )
        self.waveform_active = _render_pair(
            (14, 14), _draw_waveform, light_color="#1F2328", dark_color="#F0F6FC"
        )
        self.waveform_white = _render_single((15, 15), _draw_waveform, "#FFFFFF")
        self.waveform_disabled = _render_pair(
            (15, 15), _draw_waveform, light_color="#6E7781", dark_color="#6E7681"
        )
        self.video_muted = _render_pair(
            (15, 15), _draw_video_camera, light_color="#57606A", dark_color="#8B949E"
        )
        self.video_active = _render_pair(
            (15, 15), _draw_video_camera, light_color="#1F2328", dark_color="#F0F6FC"
        )
        self.video_white = _render_single((15, 15), _draw_video_camera, "#FFFFFF")
        self.video_disabled = _render_pair(
            (15, 15), _draw_video_camera, light_color="#6E7781", dark_color="#6E7681"
        )
        self.clock = _render_pair(
            (14, 14), _draw_clock, light_color="#57606A", dark_color="#8B949E"
        )
        self.folder = _render_pair(
            (14, 14), _draw_folder, light_color="#424A53", dark_color="#C9D1D9"
        )
        self.folder_muted = _render_pair(
            (14, 14), _draw_folder, light_color="#57606A", dark_color="#8B949E"
        )
        self.external_link = _render_pair(
            (14, 14), _draw_external_link, light_color="#424A53", dark_color="#C9D1D9"
        )
        self.download = _render_pair(
            (14, 14), _draw_download, light_color="#424A53", dark_color="#C9D1D9"
        )
        self.download_disabled = _render_pair(
            (14, 14), _draw_download, light_color="#6E7781", dark_color="#6E7681"
        )
        self.check_disabled = _render_pair(
            (14, 14), _draw_check, light_color="#6E7781", dark_color="#6E7681"
        )
        self.download_white = _render_single((14, 14), _draw_download, "#FFFFFF")
        self.update_app = _render_pair(
            (14, 14), _draw_arrow_up_circle, light_color="#424A53", dark_color="#C9D1D9"
        )
        self.update_app_white = _render_single((14, 14), _draw_arrow_up_circle, "#FFFFFF")
        self.refresh = _render_pair(
            (14, 14), _draw_refresh, light_color="#424A53", dark_color="#C9D1D9"
        )
        self.file_text = _render_pair(
            (14, 14), _draw_file_text, light_color="#424A53", dark_color="#C9D1D9"
        )
        self.empty_queue = _render_pair(
            (46, 40), _draw_empty_queue, light_color="#94A3B8", dark_color="#6E7681"
        )
        self.dot_idle = _render_single((9, 9), _draw_dot, "#6E7681")
        self.dot_ready = _render_single((9, 9), _draw_dot, "#3FB950")
        self.dot_active = _render_single((9, 9), _draw_dot, "#D29922")
        self.dot_error = _render_single((9, 9), _draw_dot, "#F85149")
