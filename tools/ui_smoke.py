#!/usr/bin/env python3
"""UI smoke test — render every overlay state, the settings window and the
status item without any permissions, network or core modules.

    /opt/anaconda3/bin/python3 tools/ui_smoke.py

Cycles the pill through its states over ~6 s, opens Settings against a fake
history store, shows the menu-bar item, and quits after 8 s.
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from AppKit import NSApplication, NSApplicationActivationPolicyAccessory  # noqa: E402
from PyObjCTools import AppHelper  # noqa: E402

from transcribe.overlay import OverlayController  # noqa: E402
from transcribe.settings_window import SettingsWindowController  # noqa: E402
from transcribe.statusbar import LISTENING, PROCESSING, StatusItemController  # noqa: E402


class FakeRecord:
    def __init__(self, text, minutes_ago, duration_s):
        self.id = str(uuid.uuid4())
        self.ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
        self.text = text
        self.duration_s = duration_s


class FakeHistory:
    def __init__(self):
        self._records = [
            FakeRecord("Hello, world.", 2, 1.4),
            FakeRecord("Remind me to buy oat milk on the way home.", 17, 3.2),
            FakeRecord("The quick brown fox jumps over the lazy dog, repeatedly.", 140, 5.0),
        ]
        self._listeners = []

    def all(self):
        return list(self._records)

    def delete(self, record_id):
        self._records = [r for r in self._records if r.id != record_id]
        for listener in self._listeners:
            listener()

    def add_listener(self, fn):
        self._listeners.append(fn)

    def last(self):
        return self._records[0] if self._records else None


class FakeSpec:
    kind = "modifier"
    key_code = 61
    modifiers = 0
    display = "Right ⌥"

    def to_dict(self):
        return {
            "kind": self.kind,
            "key_code": self.key_code,
            "modifiers": self.modifiers,
            "display": self.display,
        }


def main():
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    overlay = OverlayController()
    history = FakeHistory()

    settings = SettingsWindowController(
        history=history,
        begin_capture=lambda cb: print("[smoke] begin_capture (not exercised)"),
        end_capture=lambda: print("[smoke] end_capture"),
        on_hotkey_changed=lambda spec: print("[smoke] hotkey changed:", spec),
        on_paste=lambda text: print("[smoke] paste:", text),
        hotkey_display=FakeSpec.display,
    )
    settings.set_api_key_status("settings")
    settings.set_accessibility_status(False)
    settings.set_hotkey_display(FakeSpec.display, FakeSpec())

    status = StatusItemController(
        on_toggle_dictation=lambda: print("[smoke] toggle dictation"),
        on_paste_last=lambda: print("[smoke] paste last"),
        on_open_history=lambda: settings.show("history"),
        on_open_settings=lambda: settings.show("general"),
        on_quit=lambda: AppHelper.stopEventLoop(),
    )
    status.set_status_text("Ready — tap Right ⌥ to talk")

    steps = [
        (0.3, "show_listening", lambda: overlay.show_listening()),
        (0.8, "update_partial", lambda: overlay.update_partial("hello world")),
        (1.1, "update_level", lambda: overlay.update_level(0.6)),
        (1.4, "elapsed", lambda: overlay.update_elapsed(12.0)),
        (1.6, "status listening", lambda: status.set_state(LISTENING)),
        (1.7, "dictating", lambda: status.set_dictating(True)),
        (2.2, "show_processing", lambda: overlay.show_processing()),
        (2.3, "status processing", lambda: status.set_state(PROCESSING)),
        (3.0, "show_final", lambda: overlay.show_final("Hello, world.")),
        (4.0, "show_success", lambda: overlay.show_success()),
        (4.9, "hide", lambda: overlay.hide()),
        (5.2, "show_recall", lambda: overlay.show_recall("Last thing I said")),
        (6.0, "show_error", lambda: overlay.show_error("Couldn't transcribe")),
        (6.6, "settings", lambda: settings.show("history")),
        (7.2, "settings general", lambda: settings.show("general")),
    ]

    def run(name, action):
        def wrapped():
            print("[smoke] %s" % name)
            action()

        return wrapped

    for delay, name, action in steps:
        AppHelper.callLater(delay, run(name, action))

    AppHelper.callLater(8.0, lambda: (print("[smoke] done"), AppHelper.stopEventLoop()))
    AppHelper.runEventLoop(installInterrupt=True)


if __name__ == "__main__":
    main()
