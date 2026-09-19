"""Entry point: build everything, wire it together, run the app.

    /opt/anaconda3/bin/python3 -m transcribe.main      (or ./run.sh)

This module is deliberately the only place that touches process-wide state —
`NSApplication`, the Accessibility prompt, the run loop — so every other
module stays constructible in a test. It owns no behaviour: the order of
operations in a dictation lives in `coordinator.py`.

Startup order matters in two places:

  * the coordinator must exist before the event tap starts, or an intent can
    arrive with nothing to deliver it to;
  * the Accessibility check runs *before* `engine.start()`, so the one-time
    prompt explains the failure the user is about to see rather than
    following it.
"""

from __future__ import annotations

import logging
import os
import sys

from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
from PyObjCTools import AppHelper

from transcribe import config
from transcribe.audio import AudioCapture
from transcribe.coordinator import DictationCoordinator
from transcribe.history import HistoryStore
from transcribe.hotkey import EventTapEngine, HotkeySpec
from transcribe.live_client import LiveRunner
from transcribe.overlay import OverlayController
from transcribe.paste import PasteInserter
from transcribe.settings_window import SettingsWindowController
from transcribe.statusbar import ATTENTION, StatusItemController

log = logging.getLogger("transcribe.main")

NO_ACCESS_STATUS = "Accessibility needed — see Settings"

# --------------------------------------------------------------------------
# Permissions
# --------------------------------------------------------------------------


def accessibility_trusted(prompt: bool = False) -> bool:
    """`AXIsProcessTrustedWithOptions`, with the system prompt (PLAN.md §0).

    Returns True when the launching app is trusted. Never raises: an old
    PyObjC without the symbol must not stop the app from starting.
    """
    try:
        from ApplicationServices import (  # noqa: PLC0415
            AXIsProcessTrustedWithOptions,
            kAXTrustedCheckOptionPrompt,
        )
    except Exception as exc:  # pragma: no cover - very old pyobjc
        log.warning("cannot check Accessibility trust: %s", exc)
        return True
    try:
        return bool(AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: prompt}))
    except Exception as exc:  # pragma: no cover
        log.warning("AXIsProcessTrustedWithOptions failed: %s", exc)
        return True


# --------------------------------------------------------------------------
# The app
# --------------------------------------------------------------------------


class App:
    """Holds strong references to everything so PyObjC does not collect it."""

    def __init__(self) -> None:
        self.settings = config.load_settings()
        self.history = HistoryStore(config.history_path())

        self.live = LiveRunner()
        self.audio = AudioCapture()
        self.paste = PasteInserter()
        self.overlay = OverlayController()

        self.engine = EventTapEngine(spec=self.settings.hotkey)

        self.status = StatusItemController()
        self.settings_window = SettingsWindowController(
            history=self.history,
            begin_capture=self.engine.begin_capture,
            end_capture=self.engine.end_capture,
            on_hotkey_changed=self._on_hotkey_changed,
            on_paste=self._on_paste_from_history,
            hotkey_display=self.settings.hotkey.display,
            on_api_key_changed=self._on_api_key_changed,
            api_key_initial=self.settings.api_key or "",
            accessibility_trusted=self._check_accessibility,
        )
        self.settings_window.set_api_key_status(config.resolved_api_key_source(self.settings))

        self.coordinator = DictationCoordinator(
            live=self.live,
            audio=self.audio,
            engine=self.engine,
            paste=self.paste,
            history=self.history,
            overlay=self.overlay,
            status=self.status,
            settings_window=self.settings_window,
            hotkey_display=self.settings.hotkey.display,
            api_key=lambda: config.resolve_api_key(self.settings),
        )

        # Wired after construction: each side needs the other.
        self.engine.on_intent = self.coordinator.handle_intent
        self.status.set_callbacks(
            on_toggle_dictation=self.coordinator.toggle_dictation,
            on_paste_last=self.coordinator.paste_last,
            on_open_history=lambda: self.open_settings("history"),
            on_open_settings=lambda: self.open_settings("general"),
            on_quit=self.quit,
        )

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        """Start the background machinery and publish the first status line.

        Nothing here prompts. Accessibility is checked silently; the result
        shows in the menu status line and on the Settings → General card,
        which is also where the "Open System Settings…" button lives.
        """
        self.live.start()

        if not accessibility_trusted():
            log.warning("Accessibility access has not been granted")
        if config.resolve_api_key(self.settings) is None:
            log.warning("no API key in Settings or the environment")

        if not self.engine.start():
            log.error("the event tap could not be created")
            # A dead hotkey outranks a missing key in the status line: without
            # the tap nothing can start a dictation at all.
            self.status.set_state(ATTENTION)
            self.status.set_status_text(NO_ACCESS_STATUS)
            return

        # Publishes "Ready — tap <key> to talk", or the attention state and
        # the missing-key message.
        self.coordinator.start()

    def _check_accessibility(self) -> bool:
        """Polled by the Settings window. Also revives the tap once trusted."""
        trusted = accessibility_trusted()
        if trusted and not self.engine.running:
            if self.engine.start():
                log.info("event tap created after Accessibility was granted")
                self.coordinator.start()
            else:
                self.status.set_status_text(NO_ACCESS_STATUS)
        return trusted

    def quit(self) -> None:
        """Menu "Quit Transcribe" (⌘Q). Main thread."""
        log.info("shutting down")
        try:
            self.coordinator.shutdown()
        finally:
            self.shutdown()
        # Terminate directly. `AppHelper.stopEventLoop` goes through a
        # zero-delay NSTimer, and a timer never fires while a modal dialog
        # or a menu-tracking loop is running — which is exactly when someone
        # picks Quit from the status menu.
        NSApplication.sharedApplication().terminate_(None)

    def shutdown(self) -> None:
        """Release the devices. Safe to call twice."""
        for name, action in (
            ("event tap", self.engine.stop),
            ("audio", self.audio.close),
            ("live runner", self.live.stop),
            ("status item", self.status.teardown),
        ):
            try:
                action()
            except Exception:  # pragma: no cover - teardown must not raise
                log.exception("could not stop the %s", name)

    # -- callbacks ----------------------------------------------------------

    def open_settings(self, section: str) -> None:
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        self.settings_window.show(section)

    def _on_hotkey_changed(self, spec_dict) -> None:
        """The Settings recorder captured a new gesture. Main thread."""
        spec = spec_dict if isinstance(spec_dict, HotkeySpec) else HotkeySpec.from_dict(spec_dict)
        self.settings.hotkey = spec
        config.save_settings(self.settings)
        self.engine.set_spec(spec)
        self.coordinator.set_hotkey_display(spec.display)
        log.info("hotkey changed to %s", spec.display)

    def _on_api_key_changed(self, text: str) -> None:
        """The Settings key field changed. Main thread. Saves as you type."""
        self.settings.api_key = text or None
        config.save_settings(self.settings)
        self.settings_window.set_api_key_status(config.resolved_api_key_source(self.settings))
        self.coordinator.refresh_status()

    def _on_paste_from_history(self, text: str) -> None:
        self.coordinator.paste_text(text)


# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("TRANSCRIBE_LOG", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    app = NSApplication.sharedApplication()
    # Accessory: menu bar only, no Dock icon, and the overlay can appear over
    # another app without stealing focus (PLAN.md §0).
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

    instance = App()
    instance.start()

    # `installInterrupt=True` makes ⌃C in the launching terminal unwind the
    # run loop, so the `finally` below releases the tap and the microphone.
    log.info("entering the run loop")
    try:
        AppHelper.runEventLoop(installInterrupt=True)
    finally:
        instance.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
