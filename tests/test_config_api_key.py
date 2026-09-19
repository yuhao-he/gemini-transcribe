"""The API key pasted into Settings: persistence, precedence, file mode."""

import json
import os
import stat

from transcribe import config
from transcribe.config import Settings, load_settings, save_settings


def test_api_key_round_trips_through_settings_json(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(Settings(api_key="  abc123  "), path)
    assert json.loads(path.read_text())["api_key"] == "  abc123  "
    assert load_settings(path).api_key == "abc123"


def test_settings_file_is_private(tmp_path):
    path = tmp_path / "settings.json"
    save_settings(Settings(api_key="secret"), path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_blank_saved_key_means_none(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"api_key": "   "}))
    assert load_settings(path).api_key is None


def test_settings_key_wins_over_environment(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "from-env")
    assert config.resolve_api_key(Settings(api_key="from-settings")) == "from-settings"
    assert config.resolved_api_key_source(Settings(api_key="from-settings")) == "settings"


def test_environment_is_the_fallback(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "from-google")
    assert config.resolve_api_key(Settings()) == "from-google"
    assert config.resolved_api_key_source(Settings()) == "GOOGLE_API_KEY"
    assert config.resolve_api_key(None) == "from-google"


def test_no_key_anywhere(monkeypatch):
    for name in config.API_KEY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    assert config.resolve_api_key(Settings()) is None
    assert config.resolved_api_key_source(Settings()) is None
