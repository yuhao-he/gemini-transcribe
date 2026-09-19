"""Paths, persisted settings, and the API-key lookup.

Everything the app remembers between launches lives in
`~/Library/Application Support/Transcribe/`: `settings.json` (this module) and
`history.jsonl` (`history.py`). Loosely corresponds to Jot's
`JotCore/Sources/Support/FileLayout.swift` + `Settings/SettingsStore.swift`,
but trimmed to the two things PLAN.md §0 says we persist.

Pure Python: no AppKit, no network, importable anywhere.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from transcribe.hotkey import HotkeySpec, default_spec

log = logging.getLogger("transcribe.config")

APP_NAME = "Transcribe"
SETTINGS_FILENAME = "settings.json"
HISTORY_FILENAME = "history.jsonl"

#: Checked in order; the first non-empty value wins (PLAN.md §0).
API_KEY_ENV_VARS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")


def data_dir() -> Path:
    """`~/Library/Application Support/Transcribe`, created if missing."""
    path = Path.home() / "Library" / "Application Support" / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def settings_path() -> Path:
    return data_dir() / SETTINGS_FILENAME


def history_path() -> Path:
    return data_dir() / HISTORY_FILENAME


def api_key() -> str | None:
    """`GEMINI_API_KEY`, falling back to `GOOGLE_API_KEY`. Never prompts.

    Returns None when neither is set; the app still launches and says so in
    the menu bar.
    """
    for name in API_KEY_ENV_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def api_key_source() -> str | None:
    """Which env var supplied the key, for the Settings status row."""
    for name in API_KEY_ENV_VARS:
        if os.environ.get(name, "").strip():
            return name
    return None


def resolve_api_key(settings: "Settings | None") -> str | None:
    """The key the app should use: the one pasted into Settings, else the env.

    Settings wins because it is the more deliberate act — someone who pastes
    a key into the app expects that key to be used even if a stale one is
    still exported in their shell.
    """
    if settings is not None and settings.api_key:
        return settings.api_key
    return api_key()


def resolved_api_key_source(settings: "Settings | None") -> str | None:
    """`"settings"`, the env var name, or None. Mirrors `resolve_api_key`."""
    if settings is not None and settings.api_key:
        return "settings"
    return api_key_source()


@dataclass
class Settings:
    """Everything the user can change. Serialised to `settings.json`."""

    hotkey: HotkeySpec = field(default_factory=default_spec)
    #: `NSWindow.stringWithSavedFrame()` for the settings window, or None the
    #: first time it opens. Opaque to this module by design.
    settings_frame: str | None = None
    #: A Gemini API key pasted into Settings. None means "use the env var".
    #: It is a secret, which is why `save_settings` writes the file 0600.
    api_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hotkey": self.hotkey.to_dict(),
            "settings_frame": self.settings_frame,
            "api_key": self.api_key,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Settings":
        """Build from parsed JSON, defaulting every field we cannot read.

        A settings file written by a newer build, or corrupted, must never
        stop the app from starting — the hotkey is the only thing in here and
        a default hotkey beats no app.
        """
        hotkey_data = data.get("hotkey")
        hotkey = HotkeySpec.from_dict(hotkey_data) if isinstance(hotkey_data, dict) else default_spec()
        frame = data.get("settings_frame")
        key = data.get("api_key")
        key = key.strip() if isinstance(key, str) else ""
        return cls(
            hotkey=hotkey,
            settings_frame=frame if isinstance(frame, str) else None,
            api_key=key or None,
        )


def load_settings(path: Path | None = None) -> Settings:
    """Read `settings.json`. Returns defaults if it is missing or unreadable."""
    target = path or settings_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Settings()
    except OSError as exc:
        log.warning("could not read %s: %s", target, exc)
        return Settings()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        log.warning("settings.json is not valid JSON (%s) — using defaults", exc)
        return Settings()
    if not isinstance(data, dict):
        log.warning("settings.json is not an object — using defaults")
        return Settings()
    return Settings.from_dict(data)


def save_settings(settings: Settings, path: Path | None = None) -> None:
    """Write `settings.json` atomically (temp file + replace)."""
    target = path or settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(settings.to_dict(), indent=2) + "\n", encoding="utf-8")
        tmp.chmod(0o600)  # the file may hold the API key
        tmp.replace(target)
    except OSError as exc:
        log.error("could not write %s: %s", target, exc)
        tmp.unlink(missing_ok=True)
