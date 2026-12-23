"""Shared machinery for the end-to-end tests."""

from __future__ import annotations

import threading
import time

CHUNK_BYTES = 640 * 2      # 40 ms of 16 kHz int16, the app's own block size
CHUNK_SECONDS = 0.040


class SpeechAudio:
    """Stands in for the microphone: plays PCM into the session in real time.

    Everything downstream of the audio callback is real. A synthetic voice is
    used instead of the mic because a test cannot rely on someone talking.
    After the speech it keeps sending silence, like an open microphone, until
    `stop()`. Given several clips, each dictation speaks the next one.
    """

    def __init__(self, *clips: bytes) -> None:
        self._clips = list(clips)
        self._pcm = b""
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.running = False
        self.speech_done = threading.Event()
        self.chunks_sent = 0

    def start(self, on_chunk, on_level) -> None:
        self._pcm = self._clips.pop(0) if len(self._clips) > 1 else self._clips[0]
        self._stop.clear()
        self.speech_done.clear()
        self.running = True

        def run() -> None:
            from transcribe.audio import level_from_pcm

            offset = 0
            next_at = time.monotonic()
            silence = bytes(CHUNK_BYTES)
            while not self._stop.is_set():
                chunk = self._pcm[offset : offset + CHUNK_BYTES]
                offset += CHUNK_BYTES
                if not chunk:
                    self.speech_done.set()
                    chunk = silence
                on_chunk(chunk)
                on_level(level_from_pcm(chunk))
                self.chunks_sent += 1
                next_at += CHUNK_SECONDS
                delay = next_at - time.monotonic()
                if delay > 0:
                    time.sleep(delay)

        self._thread = threading.Thread(target=run, name="e2e.speech", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2.0)
        self.running = False

    def close(self) -> None:
        self.stop()


def tap_key(key_code: int) -> None:
    """Press and release a modifier key, system-wide. Needs Accessibility.

    The events enter where the keyboard's own do, so an event tap sees exactly
    what it would see from a finger.
    """
    import Quartz

    from transcribe.hotkey import MODIFIER_FLAG_BY_KEYCODE

    source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStatePrivate)
    for flags in (MODIFIER_FLAG_BY_KEYCODE[key_code], 0):
        event = Quartz.CGEventCreateKeyboardEvent(source, key_code, bool(flags))
        Quartz.CGEventSetType(event, Quartz.kCGEventFlagsChanged)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        time.sleep(0.03)


def send_click(panel, screen_x: float, screen_y: float) -> None:
    """Deliver a real left-mouse-down `NSEvent` to a window at a screen point.

    This is the path a physical click takes from `-[NSWindow sendEvent:]`
    onward — hit-testing, `acceptsFirstMouse`, the responder chain — without
    needing Accessibility to post events through the window server.
    """
    send_mouse(panel, "down", screen_x, screen_y)
    send_mouse(panel, "up", screen_x, screen_y)


def send_mouse(panel, phase: str, screen_x: float, screen_y: float) -> None:
    from AppKit import (
        NSEvent,
        NSEventTypeLeftMouseDown,
        NSEventTypeLeftMouseDragged,
        NSEventTypeLeftMouseUp,
    )
    from Foundation import NSMakePoint

    kind = {
        "down": NSEventTypeLeftMouseDown,
        "drag": NSEventTypeLeftMouseDragged,
        "up": NSEventTypeLeftMouseUp,
    }[phase]
    origin = panel.frame().origin
    event = NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
        kind,
        NSMakePoint(screen_x - origin.x, screen_y - origin.y),
        0,
        time.monotonic(),
        panel.windowNumber(),
        None,
        0,
        1,
        1.0 if phase != "up" else 0.0,
    )
    panel.sendEvent_(event)


def centre(rect):
    return (rect[0] + rect[2] / 2.0, rect[1] + rect[3] / 2.0)


def open_selector(monkeypatch, point):
    """A real `AreaSelector` that opens on the screen holding ``point``.

    It picks the screen under the pointer; only that lookup is faked, so the
    test does not depend on where the real mouse happens to be.
    """
    from Foundation import NSMakePoint

    from transcribe import screen_ui

    class Pointer:
        @staticmethod
        def mouseLocation():
            return NSMakePoint(*point)

    monkeypatch.setattr(screen_ui, "NSEvent", Pointer)
    return screen_ui.AreaSelector()


def select_by_hand(selector, region):
    """Drag ``region`` out at a human pace, so the selector draws its outline."""
    from .conftest import pump

    panel = selector.panel
    x, y, width, height = region
    send_mouse(panel, "down", x, y + height)
    pump(0.05)
    for step in range(1, 6):
        send_mouse(panel, "drag", x + width * step / 5.0, y + height - height * step / 5.0)
        pump(0.05)
    send_mouse(panel, "up", x + width, y)


def on_screen(window_number) -> bool:
    """Is this window in the window server's on-screen list right now?"""
    import Quartz

    windows = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID
    ) or []
    return any(int(info.get("kCGWindowNumber", -1)) == int(window_number) for info in windows)


class ColourWindow:
    """A borderless window of one flat colour, on top of everything else.

    Gives the capture tests pixels they can recognise: if the screenshot of a
    region is this colour, the region, the coordinates and the capture are all
    real.
    """

    def __init__(self, rect, rgb=(1.0, 0.0, 1.0)) -> None:
        from AppKit import (
            NSBackingStoreBuffered,
            NSWindow,
            NSWindowStyleMaskBorderless,
        )
        from Foundation import NSMakeRect
        from Quartz import kCGScreenSaverWindowLevel

        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(*rect), NSWindowStyleMaskBorderless, NSBackingStoreBuffered, False
        )
        self.window.setReleasedWhenClosed_(False)
        # Below the pill and the recording chrome, above every ordinary window.
        self.window.setLevel_(kCGScreenSaverWindowLevel - 5)
        self.window.setOpaque_(True)
        self.window.setHasShadow_(False)
        self.window.setIgnoresMouseEvents_(True)
        self.set_colour(rgb)
        self.window.orderFrontRegardless()

    def set_colour(self, rgb) -> None:
        from AppKit import NSColor

        self.window.setBackgroundColor_(
            NSColor.colorWithSRGBRed_green_blue_alpha_(rgb[0], rgb[1], rgb[2], 1.0)
        )
        self.window.display()

    def close(self) -> None:
        self.window.orderOut_(None)


def png_pixels(path):
    """`(width, height, sample(x_fraction, y_fraction) -> (r, g, b))` of a PNG."""
    from AppKit import NSBitmapImageRep, NSColorSpace

    rep = NSBitmapImageRep.imageRepWithContentsOfFile_(str(path))
    assert rep is not None, f"{path} is not a readable image"
    width, height = int(rep.pixelsWide()), int(rep.pixelsHigh())

    def sample(fx: float, fy: float):
        colour = rep.colorAtX_y_(
            min(width - 1, int(fx * width)), min(height - 1, int(fy * height))
        ).colorUsingColorSpace_(NSColorSpace.sRGBColorSpace())
        return (colour.redComponent(), colour.greenComponent(), colour.blueComponent())

    return width, height, sample


def is_magenta(rgb) -> bool:
    red, green, blue = rgb
    return red > 0.75 and blue > 0.75 and green < 0.35


#: The flat colours the tests paint, as drawn (sRGB).
TEST_COLOURS = {"magenta": (1.0, 0.0, 1.0), "green": (0.0, 1.0, 0.0), "blue": (0.0, 0.0, 1.0)}


def colour_name(rgb) -> str:
    """Name a flat test colour (components 0–1): the nearest of `TEST_COLOURS`.

    Recorded frames come back in the display's colour space, where sRGB green
    on a P3 screen reads about (0.46, 0.99, 0.30) — so nearest, not fixed
    thresholds. Anything far from all three is "other".
    """
    import math

    name, distance = min(
        ((name, math.dist(rgb, reference)) for name, reference in TEST_COLOURS.items()),
        key=lambda item: item[1],
    )
    return name if distance < 0.75 else "other"


# --------------------------------------------------------------------------
# Movies
# --------------------------------------------------------------------------


def mp4_video_track(path):
    """``(width, height, frames)`` of the first video track, from the boxes.

    ScreenCaptureKit only sends a frame when the picture changes, so a
    recording of flat colours is a handful of tiny frames — the file size
    says nothing. The frame count and the frame size do.
    """
    import struct

    data = path.read_bytes()

    def boxes(start, end):
        offset = start
        while offset + 8 <= end:
            size, kind = struct.unpack(">I4s", data[offset : offset + 8])
            header = 8
            if size == 1:
                size = struct.unpack(">Q", data[offset + 8 : offset + 16])[0]
                header = 16
            elif size == 0:
                size = end - offset
            if size < header:
                return
            yield kind, offset + header, offset + size
            offset += size

    def find(start, end, *path_kinds):
        if not path_kinds:
            return (start, end)
        for kind, body, stop in boxes(start, end):
            if kind == path_kinds[0]:
                found = find(body, stop, *path_kinds[1:])
                if found is not None:
                    return found
        return None

    moov = find(0, len(data), b"moov")
    if moov is None:
        return None
    for kind, body, stop in boxes(*moov):
        if kind != b"trak":
            continue
        hdlr = find(body, stop, b"mdia", b"hdlr")
        if hdlr is None or data[hdlr[0] + 8 : hdlr[0] + 12] != b"vide":
            continue
        tkhd = find(body, stop, b"tkhd")
        version = data[tkhd[0]]
        # width and height are the last two 16.16 fields of tkhd, any version
        width, height = struct.unpack(">II", data[tkhd[1] - 8 : tkhd[1]])
        assert version in (0, 1)
        stsz = find(body, stop, b"mdia", b"minf", b"stbl", b"stsz")
        frames = struct.unpack(">I", data[stsz[0] + 8 : stsz[0] + 12])[0]
        return (width >> 16, height >> 16, frames)
    return None


def ffmpeg_path():
    import shutil

    for candidate in (shutil.which("ffmpeg"), "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if candidate:
            from pathlib import Path

            if Path(candidate).exists():
                return candidate
    return None


def frame_pixels(path, points):
    """Per decoded frame, the colour (0–1 components) at each fractional point.

    Points are ``(x_fraction, y_fraction)`` with y running down the image, as
    in `png_pixels`.
    """
    import subprocess

    width, height, _ = mp4_video_track(path)
    raw = subprocess.run(
        [
            ffmpeg_path(), "-v", "error", "-i", str(path), "-fps_mode", "passthrough",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        check=True,
        capture_output=True,
        timeout=60,
    ).stdout
    size = width * height * 3
    frames = []
    for offset in range(0, len(raw) - size + 1, size):
        values = []
        for fx, fy in points:
            x = min(width - 1, max(0, int(fx * width)))
            y = min(height - 1, max(0, int(fy * height)))
            index = offset + (y * width + x) * 3
            values.append(tuple(byte / 255.0 for byte in raw[index : index + 3]))
        frames.append(values)
    return frames


def same_colour(a, b, tolerance: float = 0.03) -> bool:
    return all(abs(x - y) <= tolerance for x, y in zip(a, b))


def frame_colours(path):
    """The centre colour of every frame, decoded by ffmpeg (0–1 components)."""
    import subprocess

    raw = subprocess.run(
        [
            ffmpeg_path(), "-v", "error", "-i", str(path), "-fps_mode", "passthrough",
            "-vf", "crop=2:2:iw/2:ih/2,scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        check=True,
        capture_output=True,
        timeout=60,
    ).stdout
    return [tuple(byte / 255.0 for byte in raw[i : i + 3]) for i in range(0, len(raw) - 2, 3)]


# --------------------------------------------------------------------------
# The whole app, wired as `transcribe.main.App` wires it
# --------------------------------------------------------------------------


class E2EApp:
    """The real components, with a synthetic voice in place of the microphone.

    ``speech`` is what each dictation says: one clip, or a list of them.
    """

    def __init__(self, tmp_path, speech, api_key, capturer=None, hotkey=None) -> None:
        from transcribe.capture import ScreenCapturer
        from transcribe.coordinator import DictationCoordinator
        from transcribe.history import HistoryStore
        from transcribe.hotkey import EventTapEngine
        from transcribe.live_client import LiveRunner
        from transcribe.overlay import OverlayController
        from transcribe.paste import PasteInserter
        from transcribe.screen_ui import AreaSelector, PointerTrail, RegionFrame
        from transcribe.statusbar import StatusItemController

        self.history = HistoryStore(tmp_path / "history.jsonl")
        self.live = LiveRunner()
        self.audio = SpeechAudio(*([speech] if isinstance(speech, bytes) else speech))
        self.paste = PasteInserter()
        self.overlay = OverlayController()
        self.capturer = capturer or ScreenCapturer(directory=tmp_path / "Captures")
        self.selector = AreaSelector()
        self.pointer = PointerTrail()
        self.frame = RegionFrame()
        # Built but not started: the tap needs Accessibility, so a test that
        # has it calls `engine.start()`. Without it the engine still owns the
        # grammar and the Esc policy, which is what the tests ask it about.
        self.engine = EventTapEngine(spec=hotkey)
        self.status = StatusItemController()
        self.coordinator = DictationCoordinator(
            live=self.live,
            audio=self.audio,
            engine=self.engine,
            paste=self.paste,
            history=self.history,
            overlay=self.overlay,
            status=self.status,
            capture=self.capturer,
            selector=self.selector,
            pointer=self.pointer,
            region_frame=self.frame,
            hotkey_display="Right ⌥",
            api_key=lambda: api_key,
        )
        self.engine.on_intent = self.coordinator.handle_intent
        self.status.set_callbacks(
            on_toggle_dictation=self.coordinator.toggle_dictation,
            on_stop_recording=self.coordinator.stop_recording,
        )
        self.overlay.set_callbacks(
            on_capture_option=self.coordinator.capture_option,
            on_stop_recording=self.coordinator.stop_recording,
            on_remove_attachment=self.coordinator.remove_attachment,
        )
        self.live.start()
        self.coordinator.start()

    def press_hotkey(self) -> None:
        """One tap of the dictation key, as the event tap would report it."""
        from transcribe.hotkey import GrammarEvent

        with self.engine._lock:
            effects = self.engine._grammar.handle(GrammarEvent.HOTKEY_DOWN)
        self.engine._apply(effects)

    def close(self) -> None:
        from .conftest import pump

        self.engine.stop()
        try:
            self.coordinator.shutdown()
        finally:
            self.pointer.stop()
            self.frame.hide()
            self.selector.cancel()
            self.capturer.discard_recording()
            self.audio.close()
            self.overlay.hide(animated=False)
            pump(0.5)
            self.live.stop()
            self.status.teardown()


def build_app(tmp_path, speech, api_key, capturer=None, hotkey=None) -> E2EApp:
    return E2EApp(tmp_path, speech, api_key, capturer, hotkey)


def _front_app() -> str:
    from AppKit import NSWorkspace

    front = NSWorkspace.sharedWorkspace().frontmostApplication()
    return str(front.localizedName()) if front is not None else "nothing"


class PasteTarget:
    """A text view of our own to paste into, when Accessibility allows ⌘V.

    Without it the synthetic ⌘V would land in whatever app is frontmost —
    the terminal running the tests.
    """

    def __init__(self, nsapp) -> None:
        from AppKit import (
            NSBackingStoreBuffered,
            NSMenu,
            NSMenuItem,
            NSScrollView,
            NSTextView,
            NSWindow,
            NSWindowStyleMaskTitled,
        )
        from Foundation import NSMakeRect

        self._app = nsapp
        # ⌘V is a key equivalent: without an Edit ▸ Paste item nothing handles it.
        menubar = NSMenu.alloc().init()
        edit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Edit", None, "")
        edit = NSMenu.alloc().initWithTitle_("Edit")
        edit.addItem_(NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Paste", b"paste:", "v"))
        edit_item.setSubmenu_(edit)
        menubar.addItem_(edit_item)
        nsapp.setMainMenu_(menubar)

        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(80, 120, 420, 220), NSWindowStyleMaskTitled, NSBackingStoreBuffered, False
        )
        self.window.setReleasedWhenClosed_(False)
        self.window.setTitle_("Transcribe e2e paste target")
        scroll = NSScrollView.alloc().initWithFrame_(NSMakeRect(0, 0, 420, 220))
        self.view = NSTextView.alloc().initWithFrame_(NSMakeRect(0, 0, 420, 220))
        self.view.setRichText_(True)
        self.view.setImportsGraphics_(True)
        scroll.setDocumentView_(self.view)
        self.window.setContentView_(scroll)

        #: Why a ⌘V was not pressed, if one was held back (see `guard`).
        self.refused = ""

    def guard(self, monkeypatch) -> None:
        """From here on ⌘V is pressed only while this text box is in front.

        ⌘V goes to whichever app is frontmost, and `focus()` can only speak for
        the moment it returns: a dictation pastes seconds later. Pressed after
        another app has taken the front, it would paste into that app.
        """
        from transcribe import paste

        press = paste._post_command_v

        def press_only_here() -> bool:
            if self.is_front():
                return press()
            self.refused = f"{_front_app()} had taken the front, so ⌘V was not pressed"
            return False

        monkeypatch.setattr(paste, "_post_command_v", press_only_here)

    def is_front(self) -> bool:
        import os

        from AppKit import NSWorkspace

        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        return bool(
            self._app.isActive()
            and self.window.isKeyWindow()
            and front is not None
            and front.processIdentifier() == os.getpid()
        )

    def focus(self) -> None:
        """Bring the text box to the front and see that it stays there.

        "Stays", because closing the previous test's window makes macOS hand
        the front to another app, and it does so a moment later.
        """
        from .conftest import pump

        deadline = time.monotonic() + 5.0
        steady_since = None
        while time.monotonic() < deadline:
            if not self.is_front():
                steady_since = None
                self._app.activateIgnoringOtherApps_(True)
                self.window.makeKeyAndOrderFront_(None)
                self.window.makeFirstResponder_(self.view)
            elif steady_since is None:
                steady_since = time.monotonic()
            elif time.monotonic() - steady_since >= 0.4:
                return
            pump(0.05)
        raise AssertionError(
            f"could not bring the paste target to the front ({_front_app()} still is), "
            "so a real ⌘V would land in that app instead; not pressing it"
        )

    def text(self) -> str:
        assert not self.refused, self.refused
        return str(self.view.string())

    def attachment_count(self) -> int:
        return str(self.view.string()).count("\ufffc")

    def close(self) -> None:
        self.window.orderOut_(None)
