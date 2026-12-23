"""One whole dictation with captures, on the real everything.

Real coordinator, pill, area selector, red pointer, region frame, menu-bar
item, ScreenCaptureKit, Gemini session and pasteboard. The two stand-ins:

  * the microphone — a synthetic voice is streamed in real time instead,
    because a test cannot rely on someone talking;
  * the event tap — it needs Accessibility, so the engine is built but never
    started, and the test presses "Esc" by asking the engine what it would do.

The story: start dictating; click the pill and take a screenshot of an area;
click it again and record an area while talking; check Esc is left alone
during the recording; stop from the pill; record again and stop from the menu
bar; delete one chip; finish — and the transcript, then the files, go through
the clipboard.
"""

from __future__ import annotations

import time

import pytest

from transcribe.capture import mp4_duration
from transcribe.coordinator import CapturePhase, State
from transcribe.hotkey import (
    ESC_ACTION_GRAMMAR,
    ESC_ACTION_HOOK,
    ESC_ACTION_PASS,
    escape_action,
)
from transcribe.pill_layout import within

from .conftest import accessibility_granted, pump, wait_until
from .harness import (
    ColourWindow,
    PasteTarget,
    build_app,
    centre,
    is_magenta,
    png_pixels,
    send_click,
    send_mouse,
)

pytestmark = pytest.mark.usefixtures("needs_screen_recording")

SENTINEL = "transcribe-e2e: what was on the clipboard before"


def _click_chip(app, kind):
    send_click(app.overlay.panel, *centre(app.overlay.capsule_rect()))
    pump(0.15)
    assert app.overlay.options_open
    rect = next(rect for role, key, rect, _ in app.overlay.chip_rects() if key == kind)
    send_click(app.overlay.panel, *centre(rect))
    pump(0.15)
    assert app.coordinator.capture_phase is CapturePhase.SELECTING
    assert app.selector.active


def _drag(app, region):
    """Drag the selection out with real mouse events on the selection window."""
    panel = app.selector.panel
    x, y, width, height = region
    send_mouse(panel, "down", x, y + height)
    send_mouse(panel, "drag", x + width / 2.0, y + height / 2.0)
    send_mouse(panel, "drag", x + width, y)
    send_mouse(panel, "up", x + width, y)


def _esc(app) -> str:
    """What the event tap would do with Esc right now."""
    engine = app.engine
    return escape_action(engine._escape_policy, engine._grammar.is_idle, engine._session_active)


def test_dictate_with_a_screenshot_and_two_recordings(
    nsapp, api_key, speech_pcm, tmp_path, visible_frame, monkeypatch
):
    import AppKit
    import Quartz

    from transcribe import paste as paste_module

    vx, vy, vw, vh = visible_frame
    region = (vx + 260.0, vy + 220.0, 520.0, 300.0)
    app = build_app(tmp_path, speech_pcm, api_key)
    general = AppKit.NSPasteboard.generalPasteboard()
    saved_clipboard = paste_module._snapshot(general)
    general.clearContents()
    general.setString_forType_(SENTINEL, "public.utf8-plain-text")
    target = PasteTarget(nsapp) if accessibility_granted() else None
    if target is not None:
        target.guard(monkeypatch)
    backdrop = ColourWindow(region)
    pump(0.4)

    try:
        # -- dictation starts ---------------------------------------------------
        # Feed the grammar the way the tap would, so Esc routing is real too.
        app.press_hotkey()
        wait_until(lambda: app.coordinator.state is State.LISTENING, 10.0, "listening")
        wait_until(lambda: app.overlay._partial, 15.0, "the first live words in the pill")
        assert _esc(app) == ESC_ACTION_GRAMMAR          # Esc cancels, as always

        # -- screenshot: Esc backs out of the selection only ---------------------
        _click_chip(app, "screenshot")
        assert app.overlay.is_pinned
        assert _esc(app) == ESC_ACTION_HOOK
        app.engine._escape_hook()
        wait_until(lambda: not app.selector.active, 5.0, "the selector to close")
        assert app.coordinator.state is State.LISTENING
        assert app.coordinator.capture_phase is CapturePhase.NONE

        # -- screenshot, for real -------------------------------------------------
        _click_chip(app, "screenshot")
        _drag(app, region)
        wait_until(lambda: len(app.coordinator.attachments) == 1, 15.0, "the screenshot chip")
        shot = app.coordinator.attachments[0]
        width, height, sample = png_pixels(shot.path)
        scale = AppKit.NSScreen.mainScreen().backingScaleFactor()
        assert (width, height) == (int(region[2] * scale), int(region[3] * scale))
        assert all(is_magenta(sample(fx, fy)) for fx, fy in ((0.05, 0.05), (0.5, 0.5), (0.95, 0.95)))
        assert [key for _, key, _, _ in app.overlay.chip_rects()] == [1]

        # -- record an area while talking ----------------------------------------
        _click_chip(app, "video")
        _drag(app, region)
        wait_until(
            lambda: app.coordinator.capture_phase is CapturePhase.RECORDING, 15.0, "recording"
        )
        assert app.overlay.is_recording and app.status.recording
        assert app.frame.visible
        assert app.pointer.active and app.pointer.cursor_hidden
        assert not Quartz.CGCursorIsVisible(), "the system cursor should be hidden"
        # Esc is not ours while recording — it goes to the app being demoed.
        assert _esc(app) == ESC_ACTION_PASS
        # The pill moved out of the picture and is still fully on screen.
        pill = app.overlay.capsule_rect()
        assert within(pill, visible_frame)
        assert pill[1] + pill[3] <= region[1] or pill[1] >= region[1] + region[3]

        partial_before = app.overlay._partial
        for colour in ((0.0, 1.0, 0.0), (1.0, 0.0, 1.0)):
            pump(1.2)
            backdrop.set_colour(colour)
        assert app.coordinator.state is State.LISTENING, "dictation must survive recording"
        assert app.audio.running

        # -- stop from the pill ---------------------------------------------------
        send_click(app.overlay.panel, *centre(app.overlay.capsule_rect()))
        wait_until(lambda: len(app.coordinator.attachments) == 2, 15.0, "the recording chip")
        assert not app.pointer.active and not app.frame.visible
        assert Quartz.CGCursorIsVisible(), "the system cursor must come back"
        assert not app.status.recording
        assert _esc(app) == ESC_ACTION_GRAMMAR
        first_video = app.coordinator.attachments[1]
        duration = mp4_duration(first_video.path)
        assert duration is not None and 1.5 <= duration <= 8.0, duration
        assert app.overlay._partial != "" and len(app.overlay._partial) >= len(partial_before) - 5

        # -- record again; stop from the menu bar ---------------------------------
        _click_chip(app, "video")
        _drag(app, region)
        wait_until(
            lambda: app.coordinator.capture_phase is CapturePhase.RECORDING, 15.0, "recording #2"
        )
        pump(1.0)
        app.status._recording_item.button().performClick_(None)    # the red stop button
        wait_until(lambda: len(app.coordinator.attachments) == 3, 15.0, "the second recording chip")
        second_video = app.coordinator.attachments[2]
        assert [key for _, key, _, _ in app.overlay.chip_rects()] == [1, 2, 3]
        for rect in app.overlay.content_rects():
            assert within(rect, visible_frame)

        # -- delete one chip with its cross ----------------------------------------
        close = next(close for _, key, _, close in app.overlay.chip_rects() if key == 3)
        send_click(app.overlay.panel, *centre(close))
        pump(0.2)
        assert app.coordinator.attachments == [shot, first_video]
        assert not second_video.path.exists()

        # -- finish: transcript, then files, through the clipboard -----------------
        wait_until(app.audio.speech_done.is_set, 20.0, "the sentence to finish playing")
        pump(0.5)
        if target is not None:
            target.focus()
        seen: list[tuple[str, object]] = []

        def watch():
            files = paste_module.read_files(general)
            text = general.stringForType_("public.utf8-plain-text")
            entry = ("files", files) if files else ("text", str(text) if text is not None else None)
            if not seen or seen[-1] != entry:
                seen.append(entry)
            return entry

        watch()
        app.press_hotkey()                                         # FINALIZE
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            pump(0.02)
            if watch() == ("text", SENTINEL) and app.coordinator.state is State.IDLE and len(seen) >= 4:
                break
        print("\nclipboard went through:", seen)

        kinds = [kind for kind, _ in seen]
        assert kinds == ["text", "text", "files", "text"], seen
        assert seen[0] == ("text", SENTINEL)
        transcript = seen[1][1]
        assert "blue button" in transcript.lower() and "settings" in transcript.lower()
        assert seen[2] == ("files", [str(shot.path), str(first_video.path)])
        assert seen[3] == ("text", SENTINEL), "the user's clipboard must be restored"

        assert shot.path.exists() and first_video.path.exists()    # pasted as files: kept
        assert app.history.last().text == transcript
        assert app.coordinator.state is State.IDLE
        wait_until(lambda: not app.overlay.is_visible, 5.0, "the pill to leave")

        if target is not None:
            pump(0.5)
            pasted = target.text()
            assert "blue button" in pasted.lower(), pasted
            assert target.attachment_count() == 2 or shot.path.name in pasted
    finally:
        backdrop.close()
        if target is not None:
            target.close()
        app.close()
        general.clearContents()
        items = []
        for entry in saved_clipboard:
            item = AppKit.NSPasteboardItem.alloc().init()
            for type_name, data in entry.items():
                item.setData_forType_(data, type_name)
            items.append(item)
        if items:
            general.writeObjects_(items)


def test_esc_never_reaches_the_dictation_while_recording(nsapp, api_key, speech_pcm, tmp_path, visible_frame):
    """The rule the user asked for, on its own: recording on, Esc passes through."""
    vx, vy, vw, vh = visible_frame
    region = (vx + 260.0, vy + 220.0, 400.0, 240.0)
    app = build_app(tmp_path, speech_pcm, api_key)
    try:
        app.press_hotkey()
        wait_until(lambda: app.coordinator.state is State.LISTENING, 10.0, "listening")
        _click_chip(app, "video")
        app.selector.select(region)
        wait_until(
            lambda: app.coordinator.capture_phase is CapturePhase.RECORDING, 15.0, "recording"
        )
        assert _esc(app) == ESC_ACTION_PASS
        pump(1.0)
        assert app.coordinator.state is State.LISTENING
        assert app.coordinator.capture_phase is CapturePhase.RECORDING

        # Cancelling the dictation outright (not Esc) cleans everything up.
        app.coordinator.cancel()
        wait_until(lambda: app.coordinator.state is State.IDLE, 5.0, "idle")
        wait_until(lambda: not app.capturer.recording, 15.0, "the recording to stop")
        pump(0.3)
        assert not app.pointer.active and not app.status.recording
        assert list((tmp_path / "Captures").glob("*.mp4")) == []
    finally:
        app.close()
