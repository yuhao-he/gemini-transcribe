"""End-to-end tests: the real windows, the real Gemini endpoint, the real screen.

These are **opt-in**. The unit suite must stay runnable with no display, no
network and no permissions, so everything in this directory is skipped unless
`TRANSCRIBE_E2E=1`:

    tools/run_e2e.sh

which also prints the permissions the launching app has, and can be used while
Transcribe itself is running (see `transcribe_running_as_us`). What each test
needs:

  * `test_live_verbatim.py`   — network + a Gemini API key (Settings or env).
  * `test_pill_real.py`       — a display. No permissions.
  * `test_selector_real.py`   — a display. No permissions.
  * `test_hold_still_real.py` — network, a key and a display. No permissions.
  * `test_capture_real.py`    — **Screen Recording** for the app that launched
                                pytest (Terminal, iTerm, …). The tests that
                                decode recorded frames also need `ffmpeg`.
  * `test_paste_real.py`      — **Accessibility**: presses ⌘V for real and
                                reads back what landed in a text box.
  * `test_back_to_back_real.py` — network, a key and a display; with
                                **Accessibility** it also presses the real
                                hotkey, and with **Microphone** it reopens the
                                real microphone (nothing it hears is kept).
  * `test_ctrl_c_real.py`     — a display: launches ./run.sh on a terminal
                                and checks ⌃C and SIGTERM quit it cleanly.
  * `test_full_flow.py`       — all of the above. With **Accessibility** it
                                also checks the paste lands in a text view;
                                without it, only that the pasteboard carried
                                the transcript and then the files.

A test whose permission is missing is *skipped with the reason*, never passed.
While they run they put windows on screen, briefly hide the mouse cursor and
use the clipboard (which is restored).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import wave
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

E2E_ENABLED = os.environ.get("TRANSCRIBE_E2E") == "1"

#: What `clipboard` puts on the clipboard, to be found there again afterwards.
SENTINEL = "transcribe-e2e: the user's own clipboard"

#: Fillers on purpose: VERBATIM keeps them, SMART would tidy them away.
SPEECH = (
    "Um, so I think, uh, we should, you know, click the blue button "
    "and then, um, open the settings page."
)


def pytest_collection_modifyitems(config, items):
    if E2E_ENABLED:
        return
    skip = pytest.mark.skip(reason="end-to-end test: set TRANSCRIBE_E2E=1 to run")
    for item in items:
        if "tests/e2e" in str(item.fspath).replace(os.sep, "/"):
            item.add_marker(skip)


# --------------------------------------------------------------------------
# The run loop
# --------------------------------------------------------------------------


def pump(seconds: float) -> None:
    """Run the main loop for a while, as `NSApp.run()` would — events included.

    Spinning `NSRunLoop` alone services timers and redraws but never takes an
    event off the queue, so a real keystroke (the ⌘V a paste posts) would sit
    there and never reach a window. `nextEventMatchingMask:` runs the run
    loop *and* hands each event to `sendEvent:`, exactly like `NSApp.run()`.
    """
    from AppKit import NSApp, NSDefaultRunLoopMode, NSEventMaskAny
    from Foundation import NSDate, NSRunLoop

    app = NSApp()
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        until = NSDate.dateWithTimeIntervalSinceNow_(min(0.02, remaining))
        if app is None:
            NSRunLoop.currentRunLoop().runUntilDate_(until)
            continue
        event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
            NSEventMaskAny, until, NSDefaultRunLoopMode, True
        )
        if event is not None:
            app.sendEvent_(event)


def wait_until(predicate, timeout: float = 10.0, message: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        pump(0.02)
    raise AssertionError(f"timed out after {timeout:.0f}s waiting for {message}")


@pytest.fixture(scope="session")
def nsapp():
    """One accessory `NSApplication`, exactly like the real app's."""
    from AppKit import NSApplication, NSApplicationActivationPolicyAccessory

    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    app.finishLaunching()
    return app


@pytest.fixture()
def visible_frame(nsapp):
    from AppKit import NSScreen

    frame = NSScreen.mainScreen().visibleFrame()
    return (frame.origin.x, frame.origin.y, frame.size.width, frame.size.height)


class _Pointer:
    """Replaces `NSEvent` inside overlay.py so a test can place the pointer.

    Only the pointer is faked — moving the real one needs Accessibility and
    would fight whoever is using the machine. Windows, layout, hit-testing
    and event delivery are all real.
    """

    def __init__(self, x: float, y: float) -> None:
        self.x, self.y = x, y

    def mouseLocation(self):
        from Foundation import NSMakePoint

        return NSMakePoint(self.x, self.y)

    def move(self, x: float, y: float) -> None:
        self.x, self.y = x, y


@pytest.fixture()
def pointer(monkeypatch, visible_frame):
    from transcribe import overlay

    vx, vy, vw, vh = visible_frame
    pointer = _Pointer(vx + vw / 2.0, vy + vh / 2.0)
    monkeypatch.setattr(overlay, "NSEvent", pointer)
    return pointer


# --------------------------------------------------------------------------
# Permissions and credentials
# --------------------------------------------------------------------------


def screen_recording_granted() -> bool:
    import Quartz

    return bool(Quartz.CGPreflightScreenCaptureAccess())


def accessibility_granted() -> bool:
    from ApplicationServices import AXIsProcessTrusted

    return bool(AXIsProcessTrusted())


def transcribe_running_as_us() -> int | None:
    """The pid of a running Transcribe that macOS would mistake for this process.

    The system's capture service knows a program without an app bundle by the
    path of its executable. Two with the same path are one program to it, whose
    every new connection replaces the last: each side cuts the other off and
    reconnects, thousands of times a minute, and neither can capture anything.
    """
    listing = subprocess.run(
        ["/bin/ps", "-axo", "pid=,command="], capture_output=True, text=True, check=True
    ).stdout
    for line in listing.splitlines():
        pid, _, command = line.strip().partition(" ")
        executable, module, _ = command.partition(" -m transcribe.main")
        if module and os.path.realpath(executable) == os.path.realpath(sys.executable):
            return int(pid)
    return None


@pytest.fixture()
def needs_screen_recording():
    other = transcribe_running_as_us()
    if other is not None:
        pytest.skip(
            f"Transcribe is running (pid {other}) with this same python3, and macOS would "
            "mix the two up: use tools/run_e2e.sh, or quit Transcribe first"
        )
    if not screen_recording_granted():
        pytest.skip(
            "Screen Recording is not granted to the app that launched pytest "
            "(System Settings → Privacy & Security → Screen & System Audio Recording)"
        )


@pytest.fixture()
def needs_accessibility():
    if not accessibility_granted():
        pytest.skip(
            "Accessibility is not granted to the app that launched pytest, so it "
            "cannot press ⌘V (System Settings → Privacy & Security → Accessibility)"
        )


def microphone_granted() -> bool:
    """Already allowed? Only looks: opening the microphone would put up a prompt."""
    import objc

    objc.loadBundle(
        "AVFoundation", {}, bundle_path="/System/Library/Frameworks/AVFoundation.framework"
    )
    device = objc.lookUpClass("AVCaptureDevice")
    return device.authorizationStatusForMediaType_("soun") == 3  # AVMediaTypeAudio, authorized


@pytest.fixture()
def needs_microphone():
    if not microphone_granted():
        pytest.skip(
            "Microphone is not granted to the app that launched pytest "
            "(System Settings → Privacy & Security → Microphone)"
        )


# --------------------------------------------------------------------------
# Somewhere to paste, and the clipboard put back afterwards
# --------------------------------------------------------------------------


@pytest.fixture()
def clipboard():
    """The general pasteboard, holding `SENTINEL`; the real contents are put back."""
    import AppKit

    from transcribe import paste

    general = AppKit.NSPasteboard.generalPasteboard()
    saved = paste._snapshot(general)
    general.clearContents()
    general.setString_forType_(SENTINEL, "public.utf8-plain-text")
    yield general
    general.clearContents()
    items = []
    for entry in saved:
        item = AppKit.NSPasteboardItem.alloc().init()
        for type_name, data in entry.items():
            item.setData_forType_(data, type_name)
        items.append(item)
    if items:
        general.writeObjects_(items)


@pytest.fixture()
def noted_pastes(nsapp, monkeypatch):
    """The texts that would have been pasted, for tests without Accessibility.

    ⌘V is noted instead of pressed, and the clipboard is a private one.
    """
    import AppKit

    from transcribe import paste

    board = AppKit.NSPasteboard.pasteboardWithUniqueName()
    texts: list[str] = []

    def note_command_v() -> bool:
        texts.append(str(board.stringForType_("public.utf8-plain-text")))
        return True

    monkeypatch.setattr(paste, "_general_pasteboard", lambda: board)
    monkeypatch.setattr(paste, "_post_command_v", note_command_v)
    yield texts
    board.releaseGlobally()


def wait_for_the_users_clipboard(clipboard) -> None:
    from transcribe.paste import RESTORE_DELAY

    wait_until(
        lambda: clipboard.stringForType_("public.utf8-plain-text") == SENTINEL,
        RESTORE_DELAY + 3.0,
        "the clipboard to be restored",
    )


@pytest.fixture()
def target(nsapp, needs_accessibility, monkeypatch):
    """A focused text box of our own; a real ⌘V cannot land anywhere else."""
    from .harness import PasteTarget

    box = PasteTarget(nsapp)
    try:
        box.guard(monkeypatch)
        box.focus()
        yield box
    finally:
        box.close()


class _Secret(str):
    """The API key: a normal string to the code, hidden in every test report.

    pytest prints a failing test's arguments with `repr()`, which would put
    the key in the terminal — and in whatever the output is pasted into.
    """

    def __repr__(self) -> str:
        return "'<API key hidden>'"


def pytest_assertrepr_compare(config, op, left, right):
    """...and never diff the key's text into an assertion message either."""
    if isinstance(left, _Secret) or isinstance(right, _Secret):
        return [f"{left!r} {op} {right!r}", "(the API key's text is not shown)"]
    return None


@pytest.fixture(scope="session")
def api_key():
    from transcribe import config

    key = config.resolve_api_key(config.load_settings())
    if not key:
        pytest.skip("no Gemini API key in Settings or the environment")
    return _Secret(key)


# --------------------------------------------------------------------------
# Speech
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def say(tmp_path_factory):
    """`say(text)`: 16 kHz mono int16 PCM of it, spoken by macOS's `say`."""
    directory = tmp_path_factory.mktemp("speech")

    def synthesise(text: str) -> bytes:
        path = directory / f"{sum(1 for _ in directory.iterdir())}.wav"
        subprocess.run(
            ["/usr/bin/say", "-o", str(path), "--data-format=LEI16@16000", text],
            check=True,
            timeout=60,
        )
        with wave.open(str(path), "rb") as handle:
            assert handle.getframerate() == 16_000 and handle.getnchannels() == 1
            return handle.readframes(handle.getnframes())

    return synthesise


@pytest.fixture(scope="session")
def speech_pcm(say):
    return say(SPEECH)
