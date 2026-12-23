"""Screenshots and screen recordings of a region, via ScreenCaptureKit.

A dictation can carry *attachments*: stills and videos of a region the user
dragged out while talking. This module is the device that makes them — the
order they are made in lives in `coordinator.py`, the UI in `overlay.py` and
`screen_ui.py`.

Why ScreenCaptureKit rather than `/usr/sbin/screencapture`:

  * the pill can be **excluded** from the picture (`SCContentFilter`), so a
    region that happens to contain it does not record our own chrome;
  * the system cursor can be left out (`showsCursor = False`) while our own
    red pointer-and-trail window stays in, which is the pointer the user asked
    to see in recordings;
  * `SCRecordingOutput` writes the movie itself, so no frame ever crosses into
    Python.

Everything ScreenCaptureKit calls back arrives on a private queue; every
callback this module hands out is hopped to the main thread through
`call_on_main` first. The geometry and the file naming are pure functions so
they are testable without the permission.

Screen Recording is a TCC permission and, like Microphone and Accessibility,
it belongs to the app that launched this process (README "Permissions").
"""

from __future__ import annotations

import logging
import struct
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from transcribe import config

log = logging.getLogger("transcribe.capture")

__all__ = [
    "Capture",
    "CaptureError",
    "ScreenCapturer",
    "SCREENSHOT",
    "VIDEO",
    "captures_dir",
    "capture_path",
    "display_rect",
    "pixel_size",
    "prune_captures",
    "mp4_duration",
    "screen_recording_allowed",
    "request_screen_recording",
]

SCREENSHOT = "screenshot"
VIDEO = "video"

CAPTURES_DIRNAME = "Captures"
#: Captures are pasted as *files*, so they have to outlive the paste; they are
#: swept at launch once they are this old.
CAPTURE_MAX_AGE_SECONDS = 7 * 24 * 3600.0

VIDEO_FPS = 30
#: How long to wait for the movie file to be finalised after `stopCapture`.
FINISH_TIMEOUT = 5.0

MSG_NO_PERMISSION = "Allow Screen Recording in System Settings, then relaunch"

_EXTENSION = {SCREENSHOT: "png", VIDEO: "mp4"}
_TITLE = {SCREENSHOT: "Screenshot", VIDEO: "Screen Recording"}


class CaptureError(Exception):
    """A capture could not be made. The message is shown in the pill."""


@dataclass(frozen=True)
class Capture:
    """One finished attachment."""

    kind: str
    path: Path
    #: Seconds of video; 0 for a still.
    duration: float = 0.0


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


def captures_dir() -> Path:
    return config.data_dir() / CAPTURES_DIRNAME


def capture_path(kind: str, when: datetime | None = None, directory: Path | None = None) -> Path:
    """A fresh, human-readable path: ``Screenshot 2026-12-20 at 21.03.11.png``.

    A numeric suffix is added rather than overwriting: two stills inside one
    second are easy to take.
    """
    directory = directory if directory is not None else captures_dir()
    when = when or datetime.now()
    stem = f"{_TITLE[kind]} {when.strftime('%Y-%m-%d at %H.%M.%S')}"
    extension = _EXTENSION[kind]
    candidate = directory / f"{stem}.{extension}"
    counter = 2
    while candidate.exists():
        candidate = directory / f"{stem} ({counter}).{extension}"
        counter += 1
    return candidate


def display_rect(
    cocoa_rect: tuple[float, float, float, float],
    primary_height: float,
    display_bounds: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """A Cocoa screen rect as a rect inside one display, origin top-left.

    AppKit measures from the bottom-left of the primary screen with y up;
    ScreenCaptureKit's `sourceRect` is in the captured display's own space,
    origin top-left, y down. ``display_bounds`` is `CGDisplayBounds` (global,
    top-left). The result is clipped to the display.
    """
    x, y, width, height = cocoa_rect
    dx, dy, dw, dh = display_bounds
    left = x - dx
    top = (primary_height - (y + height)) - dy
    right = min(dw, left + width)
    bottom = min(dh, top + height)
    left = max(0.0, left)
    top = max(0.0, top)
    return (left, top, max(0.0, right - left), max(0.0, bottom - top))


def pixel_size(width: float, height: float, scale: float) -> tuple[int, int]:
    """Output size in pixels. Even numbers: H.264 refuses odd dimensions."""
    def even(value: float) -> int:
        pixels = max(2, int(round(value * scale)))
        return pixels - (pixels % 2)

    return even(width), even(height)


def prune_captures(
    directory: Path | None = None,
    max_age: float = CAPTURE_MAX_AGE_SECONDS,
    now: float | None = None,
) -> int:
    """Delete captures older than ``max_age``. Returns how many went."""
    directory = directory if directory is not None else captures_dir()
    now = time.time() if now is None else now
    removed = 0
    try:
        entries = list(directory.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if entry.suffix.lstrip(".") not in _EXTENSION.values():
            continue
        try:
            if now - entry.stat().st_mtime > max_age:
                entry.unlink()
                removed += 1
        except OSError:  # pragma: no cover - a locked file is not our problem
            continue
    return removed


def mp4_duration(path: Path) -> float | None:
    """Seconds of movie, read from the `mvhd` atom; None if it is not there.

    Stdlib only, so a test (and the chip label) can check a recording without
    AVFoundation. A file with no `moov` atom was never finalised.
    """
    try:
        with open(path, "rb") as handle:
            moov = _find_atom(handle, b"moov", 0, path.stat().st_size)
            if moov is None:
                return None
            mvhd = _find_atom(handle, b"mvhd", moov[0], moov[1])
            if mvhd is None:
                return None
            handle.seek(mvhd[0])
            version = handle.read(4)[0]
            if version == 1:
                handle.read(16)
                timescale, duration = struct.unpack(">IQ", handle.read(12))
            else:
                handle.read(8)
                timescale, duration = struct.unpack(">II", handle.read(8))
            return duration / timescale if timescale else None
    except (OSError, struct.error, IndexError):
        return None


def _find_atom(handle: Any, name: bytes, start: int, end: int) -> tuple[int, int] | None:
    """(payload start, payload end) of the first ``name`` atom in a range."""
    offset = start
    while offset + 8 <= end:
        handle.seek(offset)
        header = handle.read(8)
        if len(header) < 8:
            return None
        size, kind = struct.unpack(">I4s", header)
        header_size = 8
        if size == 1:
            size = struct.unpack(">Q", handle.read(8))[0]
            header_size = 16
        elif size == 0:
            size = end - offset
        if size < header_size:
            return None
        if kind == name:
            return offset + header_size, offset + size
        offset += size
    return None


# --------------------------------------------------------------------------
# Permission
# --------------------------------------------------------------------------


def screen_recording_allowed() -> bool:
    """`CGPreflightScreenCaptureAccess` — never prompts."""
    try:
        import Quartz  # noqa: PLC0415 - lazy so pytest imports this module bare

        return bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception as exc:  # pragma: no cover - very old macOS
        log.warning("cannot check Screen Recording access: %s", exc)
        return True


def request_screen_recording() -> bool:
    """Ask macOS to show its Screen Recording prompt (once per app)."""
    try:
        import Quartz  # noqa: PLC0415

        return bool(Quartz.CGRequestScreenCaptureAccess())
    except Exception as exc:  # pragma: no cover
        log.warning("cannot request Screen Recording access: %s", exc)
        return False


# --------------------------------------------------------------------------
# ScreenCapturer
# --------------------------------------------------------------------------

ScreenshotCallback = Callable[["Capture | None", "str | None"], None]
StartedCallback = Callable[["str | None"], None]


def _default_call_on_main(function: Callable[..., None], *args: Any) -> None:
    from PyObjCTools import AppHelper  # noqa: PLC0415

    AppHelper.callAfter(function, *args)


def _default_call_later(delay: float, function: Callable[[], None]) -> None:
    from PyObjCTools import AppHelper  # noqa: PLC0415

    AppHelper.callLater(delay, function)


class _Recording:
    """State of the one recording in flight. Main thread only."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.stream: Any = None
        self.output: Any = None
        self.delegate: Any = None
        self.started_at = 0.0
        self.stopped_at = 0.0
        self.failed: str | None = None
        self.finished = False
        self.on_done: ScreenshotCallback | None = None
        self.delivered = False


class ScreenCapturer:
    """Stills and one recording at a time. **Call from the main thread.**

    Every callback is delivered on the main thread, exactly once.
    """

    def __init__(
        self,
        *,
        directory: Path | None = None,
        call_on_main: Callable[..., None] | None = None,
        call_later: Callable[[float, Callable[[], None]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._directory = directory
        self._call_on_main = call_on_main or _default_call_on_main
        self._call_later = call_later or _default_call_later
        self._clock = clock
        self._recording: _Recording | None = None

    # -- introspection ------------------------------------------------------

    @property
    def recording(self) -> bool:
        return self._recording is not None

    def allowed(self) -> bool:
        return screen_recording_allowed()

    def request_access(self) -> bool:
        return request_screen_recording()

    def prune(self) -> int:
        return prune_captures(self._directory)

    # -- stills -------------------------------------------------------------

    def screenshot(
        self,
        rect: tuple[float, float, float, float],
        exclude_windows: Iterable[int],
        on_done: ScreenshotCallback,
    ) -> None:
        """Capture ``rect`` (Cocoa screen coordinates) to a PNG."""
        path = self._new_path(SCREENSHOT)
        excluded = {int(number) for number in exclude_windows}

        def with_content(content: Any, error: Any) -> None:
            try:
                filter_, configuration = self._plan(content, error, rect, excluded)
            except CaptureError as exc:
                self._call_on_main(on_done, None, str(exc))
                return
            import ScreenCaptureKit as SCK  # noqa: PLC0415

            def with_image(image: Any, image_error: Any) -> None:
                if image is None or image_error is not None:
                    message = _describe(image_error) or "the screenshot came back empty"
                    self._call_on_main(on_done, None, message)
                    return
                try:
                    _write_png(image, path)
                except CaptureError as exc:
                    self._call_on_main(on_done, None, str(exc))
                    return
                self._call_on_main(on_done, Capture(SCREENSHOT, path), None)

            SCK.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
                filter_, configuration, with_image
            )

        self._fetch_content(with_content)

    # -- video --------------------------------------------------------------

    def start_recording(
        self,
        rect: tuple[float, float, float, float],
        exclude_windows: Iterable[int],
        on_started: StartedCallback,
    ) -> None:
        """Begin recording ``rect``. ``on_started(error)``; error None = rolling."""
        if self._recording is not None:
            self._call_on_main(on_started, "a recording is already running")
            return
        recording = _Recording(self._new_path(VIDEO))
        self._recording = recording
        excluded = {int(number) for number in exclude_windows}

        def fail(message: str) -> None:
            if self._recording is recording:
                self._recording = None
            on_started(message)

        def with_content(content: Any, error: Any) -> None:
            try:
                filter_, configuration = self._plan(content, error, rect, excluded, video=True)
                self._open_stream(recording, filter_, configuration)
            except CaptureError as exc:
                self._call_on_main(fail, str(exc))
                return

            def started(start_error: Any) -> None:
                if start_error is not None:
                    self._call_on_main(fail, _describe(start_error) or "could not start recording")
                    return
                recording.started_at = self._clock()
                self._call_on_main(on_started, None)

            recording.stream.startCaptureWithCompletionHandler_(started)

        self._fetch_content(with_content)

    def stop_recording(self, on_done: ScreenshotCallback) -> None:
        """Stop and finalise. ``on_done(capture, error)`` once the file is whole."""
        recording = self._recording
        if recording is None:
            self._call_on_main(on_done, None, "no recording is running")
            return
        if recording.on_done is not None:
            return  # already stopping; the first caller gets the result
        recording.on_done = on_done
        recording.stopped_at = self._clock()

        def stopped(error: Any) -> None:
            if error is not None and recording.failed is None:
                recording.failed = _describe(error)
            # `recordingOutputDidFinishRecording` is the real "file is whole"
            # signal; this timer is only for the day it never arrives.
            self._call_on_main(self._await_finish, recording, self._clock() + FINISH_TIMEOUT)

        stream = recording.stream
        if stream is None:
            self._finish(recording)
            return
        try:
            stream.stopCaptureWithCompletionHandler_(stopped)
        except Exception as exc:  # pragma: no cover - defensive
            recording.failed = str(exc)
            self._finish(recording)

    def discard_recording(self) -> None:
        """Stop without wanting the file (CANCEL, quit)."""
        recording = self._recording
        if recording is None:
            return
        if recording.on_done is None:
            self.stop_recording(lambda capture, error: _unlink(capture.path) if capture else None)
        else:
            original = recording.on_done

            def discard(capture: Capture | None, error: str | None) -> None:
                if capture is not None:
                    _unlink(capture.path)
                original(None, "cancelled")

            recording.on_done = discard

    # -- recording internals -----------------------------------------------

    def _open_stream(self, recording: _Recording, filter_: Any, configuration: Any) -> None:
        import ScreenCaptureKit as SCK  # noqa: PLC0415
        from Foundation import NSURL  # noqa: PLC0415

        delegate = _delegate_class().alloc().initWithOwner_recording_(self, recording)
        stream = SCK.SCStream.alloc().initWithFilter_configuration_delegate_(
            filter_, configuration, delegate
        )
        if stream is None:
            raise CaptureError("could not create the capture stream")

        output_configuration = SCK.SCRecordingOutputConfiguration.alloc().init()
        output_configuration.setOutputURL_(NSURL.fileURLWithPath_(str(recording.path)))
        output_configuration.setVideoCodecType_("avc1")          # AVVideoCodecTypeH264
        output_configuration.setOutputFileType_("public.mpeg-4")  # AVFileTypeMPEG4
        output = SCK.SCRecordingOutput.alloc().initWithConfiguration_delegate_(
            output_configuration, delegate
        )
        ok, error = stream.addRecordingOutput_error_(output, None)
        if not ok:
            raise CaptureError(_describe(error) or "could not attach the movie writer")
        recording.stream = stream
        recording.output = output
        recording.delegate = delegate

    def _recording_finished(self, recording: _Recording) -> None:
        """Delegate: the movie file is complete. Main thread."""
        recording.finished = True
        if recording.on_done is not None:
            self._finish(recording)

    def _recording_failed(self, recording: _Recording, message: str) -> None:
        """Delegate: the stream or the writer died. Main thread."""
        log.warning("screen recording failed: %s", message)
        if recording.failed is None:
            recording.failed = message
        if recording.on_done is not None:
            self._finish(recording)

    def _await_finish(self, recording: _Recording, deadline: float) -> None:
        if recording.delivered:
            return
        if recording.finished or recording.failed or self._clock() >= deadline:
            self._finish(recording)
            return
        self._call_later(0.05, lambda: self._await_finish(recording, deadline))

    def _finish(self, recording: _Recording) -> None:
        if recording.delivered:
            return
        recording.delivered = True
        if self._recording is recording:
            self._recording = None
        on_done = recording.on_done
        recording.stream = None
        recording.output = None
        if on_done is None:
            return
        path = recording.path
        usable = path.exists() and path.stat().st_size > 0
        if not usable:
            on_done(None, recording.failed or "the recording produced no file")
            return
        duration = mp4_duration(path)
        if duration is None:
            duration = max(0.0, recording.stopped_at - recording.started_at)
        on_done(Capture(VIDEO, path, duration), None)

    # -- shared plumbing ----------------------------------------------------

    def _new_path(self, kind: str) -> Path:
        directory = self._directory if self._directory is not None else captures_dir()
        directory.mkdir(parents=True, exist_ok=True)
        return capture_path(kind, directory=directory)

    def _fetch_content(self, handler: Callable[[Any, Any], None]) -> None:
        import ScreenCaptureKit as SCK  # noqa: PLC0415

        SCK.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
            False, True, handler
        )

    def _plan(
        self,
        content: Any,
        error: Any,
        rect: tuple[float, float, float, float],
        excluded: set[int],
        video: bool = False,
    ) -> tuple[Any, Any]:
        """The filter and configuration for ``rect``. Any thread."""
        import Quartz  # noqa: PLC0415
        import ScreenCaptureKit as SCK  # noqa: PLC0415

        if content is None or error is not None:
            if not screen_recording_allowed():
                raise CaptureError(MSG_NO_PERMISSION)
            raise CaptureError(_describe(error) or "the screen is not available")

        display = _display_for(content.displays() or [], rect)
        if display is None:
            raise CaptureError("no display under that area")
        display_id = int(display.displayID())
        bounds = Quartz.CGDisplayBounds(display_id)
        primary_height = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID()).size.height
        left, top, width, height = display_rect(
            rect,
            primary_height,
            (bounds.origin.x, bounds.origin.y, bounds.size.width, bounds.size.height),
        )
        if width < 2 or height < 2:
            raise CaptureError("that area is too small to capture")

        windows = [
            window for window in (content.windows() or []) if int(window.windowID()) in excluded
        ]
        filter_ = SCK.SCContentFilter.alloc().initWithDisplay_excludingWindows_(display, windows)

        mode = Quartz.CGDisplayCopyDisplayMode(display_id)
        scale = 1.0
        if mode is not None and Quartz.CGDisplayModeGetWidth(mode):
            scale = Quartz.CGDisplayModeGetPixelWidth(mode) / float(Quartz.CGDisplayModeGetWidth(mode))
        pixel_width, pixel_height = pixel_size(width, height, scale)

        configuration = SCK.SCStreamConfiguration.alloc().init()
        configuration.setSourceRect_(Quartz.CGRectMake(left, top, width, height))
        configuration.setWidth_(pixel_width)
        configuration.setHeight_(pixel_height)
        # The system cursor stays out of the picture: in a recording the red
        # pointer window stands in for it, and in a still it is just in the way.
        configuration.setShowsCursor_(False)
        if video:
            import CoreMedia  # noqa: PLC0415

            configuration.setMinimumFrameInterval_(CoreMedia.CMTimeMake(1, VIDEO_FPS))
            configuration.setQueueDepth_(6)
        return filter_, configuration


# --------------------------------------------------------------------------
# ScreenCaptureKit glue
# --------------------------------------------------------------------------

_DELEGATE_CLASS: Any = None


def _delegate_class() -> Any:
    """The Objective-C delegate, built on first use so pytest needs no AppKit."""
    global _DELEGATE_CLASS
    if _DELEGATE_CLASS is not None:
        return _DELEGATE_CLASS

    import objc  # noqa: PLC0415
    from Foundation import NSObject  # noqa: PLC0415

    protocols = []
    for name in ("SCStreamDelegate", "SCRecordingOutputDelegate"):
        try:
            protocols.append(objc.protocolNamed(name))
        except objc.ProtocolError:  # pragma: no cover - older macOS
            pass

    class _CaptureDelegate(NSObject, protocols=protocols):
        """Called on ScreenCaptureKit's queue; hops everything to main."""

        def initWithOwner_recording_(self, owner, recording):
            self = objc.super(_CaptureDelegate, self).init()
            if self is None:
                return None
            self._owner = owner
            self._recording = recording
            return self

        def stream_didStopWithError_(self, stream, error):
            if error is None:
                return
            self._owner._call_on_main(
                self._owner._recording_failed, self._recording, _describe(error) or "stream stopped"
            )

        def recordingOutputDidStartRecording_(self, output):
            log.debug("recording output started")

        def recordingOutput_didFailWithError_(self, output, error):
            self._owner._call_on_main(
                self._owner._recording_failed, self._recording, _describe(error) or "recording failed"
            )

        def recordingOutputDidFinishRecording_(self, output):
            self._owner._call_on_main(self._owner._recording_finished, self._recording)

    _DELEGATE_CLASS = _CaptureDelegate
    return _DELEGATE_CLASS


def _display_for(displays: Any, rect: tuple[float, float, float, float]) -> Any:
    """The display holding the centre of ``rect`` (Cocoa coordinates)."""
    import Quartz  # noqa: PLC0415

    if not displays:
        return None
    x, y, width, height = rect
    primary_height = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID()).size.height
    centre_x = x + width / 2.0
    centre_y = primary_height - (y + height / 2.0)
    for display in displays:
        bounds = Quartz.CGDisplayBounds(int(display.displayID()))
        if (
            bounds.origin.x <= centre_x < bounds.origin.x + bounds.size.width
            and bounds.origin.y <= centre_y < bounds.origin.y + bounds.size.height
        ):
            return display
    return displays[0]


def _write_png(image: Any, path: Path) -> None:
    import Quartz  # noqa: PLC0415
    from Foundation import NSURL  # noqa: PLC0415

    destination = Quartz.CGImageDestinationCreateWithURL(
        NSURL.fileURLWithPath_(str(path)), "public.png", 1, None
    )
    if destination is None:
        raise CaptureError("could not create the screenshot file")
    Quartz.CGImageDestinationAddImage(destination, image, None)
    if not Quartz.CGImageDestinationFinalize(destination):
        raise CaptureError("could not write the screenshot file")


def _describe(error: Any) -> str | None:
    if error is None:
        return None
    try:
        return str(error.localizedDescription())
    except Exception:  # pragma: no cover
        return str(error)


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
