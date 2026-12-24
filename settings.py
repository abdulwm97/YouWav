"""Lightweight persistent user settings storage for YouWav."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from converter import BIT_DEPTHS, SAMPLE_RATES, get_default_output_dir
from version import APP_NAME

VALID_THEMES = ("dark", "light", "system")
DEFAULT_THEME = "dark"
DEFAULT_SAMPLE_RATE = "48 kHz (Studio)"
DEFAULT_BIT_DEPTH = "24-bit PCM"
MAX_SETTINGS_BYTES = 65_536

_THEME_TO_LABEL = {
    "dark": "Dark",
    "light": "Light",
    "system": "System",
}


def get_config_dir() -> Path:
    """Return the standard OS per-user config directory for YouWav."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / APP_NAME
        return Path.home() / "AppData" / "Roaming" / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg) / APP_NAME.lower()
    return Path.home() / ".config" / APP_NAME.lower()


def get_settings_path() -> Path:
    """Return the path to the persistent JSON settings file."""
    return get_config_dir() / "settings.json"


def normalize_theme(value: Any, *, default: str = DEFAULT_THEME) -> str:
    """Normalize a theme string to 'dark', 'light', or 'system'."""
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in VALID_THEMES:
            return cleaned
    return default


def theme_to_ui_label(theme: str) -> str:
    """Convert normalized theme value ('dark'|'light'|'system') to UI label."""
    return _THEME_TO_LABEL[normalize_theme(theme)]


@dataclass
class UserSettings:
    """Persisted user preferences shared cleanly in settings.json."""

    theme: str = DEFAULT_THEME
    output_dir: str = ""
    sample_rate: str = DEFAULT_SAMPLE_RATE
    bit_depth: str = DEFAULT_BIT_DEPTH

    def to_dict(self) -> dict[str, Any]:
        return {
            "theme": normalize_theme(self.theme),
            "output_dir": self.output_dir or str(get_default_output_dir()),
            "sample_rate": self.sample_rate if self.sample_rate in SAMPLE_RATES else DEFAULT_SAMPLE_RATE,
            "bit_depth": self.bit_depth if self.bit_depth in BIT_DEPTHS else DEFAULT_BIT_DEPTH,
        }


def default_settings() -> UserSettings:
    """Return a fresh UserSettings populated with safe defaults."""
    return UserSettings(
        theme=DEFAULT_THEME,
        output_dir=str(get_default_output_dir()),
        sample_rate=DEFAULT_SAMPLE_RATE,
        bit_depth=DEFAULT_BIT_DEPTH,
    )


def load_settings(path: Optional[Path] = None) -> UserSettings:
    """Load persisted settings, falling back cleanly on missing/corrupt/invalid data."""
    cfg_path = path if path is not None else get_settings_path()
    defaults = default_settings()

    try:
        if cfg_path.is_symlink():
            return defaults
        stat = cfg_path.stat()
        if stat.st_size > MAX_SETTINGS_BYTES:
            return defaults
        raw_text = cfg_path.read_text(encoding="utf-8")
    except OSError:
        return defaults

    try:
        data = json.loads(raw_text)
    except (ValueError, TypeError):
        return defaults

    if not isinstance(data, dict):
        return defaults

    theme = normalize_theme(data.get("theme"), default=defaults.theme)

    raw_out = data.get("output_dir")
    if (
        isinstance(raw_out, str)
        and raw_out.strip()
        and len(raw_out.strip()) <= 512
        and not any(ord(ch) < 32 for ch in raw_out)
    ):
        output_dir = raw_out.strip()
    else:
        output_dir = defaults.output_dir

    raw_sr = data.get("sample_rate")
    sample_rate = raw_sr if isinstance(raw_sr, str) and raw_sr in SAMPLE_RATES else defaults.sample_rate

    raw_bd = data.get("bit_depth")
    bit_depth = raw_bd if isinstance(raw_bd, str) and raw_bd in BIT_DEPTHS else defaults.bit_depth

    return UserSettings(
        theme=theme,
        output_dir=output_dir,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
    )


def save_settings(settings: UserSettings, path: Optional[Path] = None) -> bool:
    """Atomically write user settings JSON to disk. Returns True on success."""
    cfg_path = path if path is not None else get_settings_path()
    if cfg_path.is_symlink():
        return False
    payload = json.dumps(settings.to_dict(), indent=2) + "\n"
    tmp_path: Optional[Path] = None
    try:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(cfg_path.parent),
            prefix=".settings_",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(payload)
            tmp.flush()
            tmp_path = Path(tmp.name)
        os.replace(str(tmp_path), str(cfg_path))
        return True
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False
