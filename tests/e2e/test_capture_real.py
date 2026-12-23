"""Real screenshots and real recordings of a region of this Mac's screen.

Needs Screen Recording for the app that launched pytest. Each test puts a
flat magenta window on screen first, so the pixels that come back can be
recognised: the right colour in the right place means the region, the
coordinate conversion and the capture were all real.
"""

from __future__ import annotations

import pytest

from transcribe.capture import SCREENSHOT, VIDEO, mp4_duration, pixel_size

from .conftest import pump, wait_until
from .harness import (
    ColourWindow,
    centre,
    colour_name,
    ffmpeg_path,
    frame_colours,
    frame_pixels,
    is_magenta,
    mp4_video_track,
    open_selector,
    png_pixels,
    same_colour,
    select_by_hand,
    send_click,
)

#: Where a leftover selector would show: a pixel in from each edge (its
#: outline runs along the selection's border) and the middle (its dimming).
EDGES_AND_MIDDLE = ((0.001, 0.5), (0.999, 0.5), (0.5, 0.002), (0.5, 0.998), (0.5, 0.5))

pytestmark = pytest.mark.usefixtures("needs_screen_recording")


@pytest.fixture()
def region(visible_frame):
    vx, vy, vw, vh = visible_frame
    return (vx + 220.0, vy + 180.0, 480.0, 320.0)


@pytest.fixture()
def magenta(nsapp, region):
    window = ColourWindow(region)
    pump(0.4)                       # let the window server composite it
    yield window
    window.close()


@pytest.fixture()
def capturer(nsapp, tmp_path):
    from transcribe.capture import ScreenCapturer

    capturer = ScreenCapturer(directory=tmp_path / "Captures")
    yield capturer
    capturer.discard_recording()
    pump(0.3)


def _take(capturer, region, exclude=()):
    box: dict = {}
    capturer.screenshot(region, exclude, lambda capture, error: box.update(capture=capture, error=error))
    wait_until(lambda: box, 15.0, "the screenshot")
    assert box["error"] is None, box["error"]
    return box["capture"]


def test_screenshot_is_the_selected_region_pixel_for_pixel(capturer, region, magenta, nsapp):
    from AppKit import NSScreen

    capture = _take(capturer, region)

    assert capture.kind == SCREENSHOT
    assert capture.path.suffix == ".png" and capture.path.stat().st_size > 0
    width, height, sample = png_pixels(capture.path)
    scale = NSScreen.mainScreen().backingScaleFactor()
    assert (width, height) == (int(region[2] * scale), int(region[3] * scale))
    # Corners and centre: the picture is exactly the region, not shifted,
    # not flipped, not a different part of the screen.
    for fx, fy in ((0.02, 0.02), (0.98, 0.02), (0.02, 0.98), (0.98, 0.98), (0.5, 0.5)):
        assert is_magenta(sample(fx, fy)), f"pixel at {fx},{fy} is {sample(fx, fy)}"


def test_a_region_next_to_the_window_shows_its_edge(capturer, region, magenta):
    # Shift the region right by half its width: left half magenta, right not.
    shifted = (region[0] + region[2] / 2.0, region[1], region[2], region[3])
    _, _, sample = png_pixels(_take(capturer, shifted).path)
    assert is_magenta(sample(0.25, 0.5))
    assert not is_magenta(sample(0.75, 0.5))


def test_the_pill_is_left_out_of_the_picture(capturer, region, magenta, monkeypatch):
    from Foundation import NSMakePoint

    from transcribe import overlay as overlay_module
    from transcribe.overlay import OverlayController

    class Pointer:
        @staticmethod
        def mouseLocation():
            return NSMakePoint(region[0] + 120, region[1] + 200)

    monkeypatch.setattr(overlay_module, "NSEvent", Pointer)
    pill = OverlayController()
    try:
        pill.show_listening()
        pump(0.3)
        send_click(pill.panel, *centre(pill.capsule_rect()))   # pinned, chips open
        pump(0.5)
        cx, cy = centre(pill.capsule_rect())
        fx = (cx - region[0]) / region[2]
        fy = 1.0 - (cy - region[1]) / region[3]                # image y runs down
        assert 0 < fx < 1 and 0 < fy < 1, "the pill should be inside the region"

        # Control: without the exclusion the pill is in the shot ...
        _, _, with_pill = png_pixels(_take(capturer, region).path)
        assert not is_magenta(with_pill(fx, fy)), "expected to see the pill"
        # ... and with it, the same pixel is the window behind.
        _, _, without = png_pixels(_take(capturer, region, pill.window_numbers()).path)
        assert is_magenta(without(fx, fy))
    finally:
        pill.hide(animated=False)


def _record_colour_changes(capturer, region, window):
    """Record ~3 s while the window goes magenta → green → magenta → blue."""
    started: dict = {}
    capturer.start_recording(region, [], lambda error: started.update(error=error))
    wait_until(lambda: started, 15.0, "the recording to start")
    assert started["error"] is None, started["error"]
    assert capturer.recording

    for colour in ((0.0, 1.0, 0.0), (1.0, 0.0, 1.0), (0.0, 0.0, 1.0)):
        pump(0.9)
        window.set_colour(colour)   # something for the encoder to see change
    pump(0.3)

    done: dict = {}
    capturer.stop_recording(lambda capture, error: done.update(capture=capture, error=error))
    wait_until(lambda: done, 15.0, "the movie to be finalised")
    assert done["error"] is None, done["error"]
    return done["capture"]


def test_a_recording_is_a_finalised_mp4_of_the_right_length(capturer, region, magenta):
    from AppKit import NSScreen

    capture = _record_colour_changes(capturer, region, magenta)

    assert capture.kind == VIDEO and capture.path.suffix == ".mp4"
    # A recording of flat colours is a few tiny frames (ScreenCaptureKit only
    # sends one when the picture changes), so count frames, not bytes.
    track = mp4_video_track(capture.path)
    assert track is not None, "no video track"
    width, height, frames = track
    assert frames >= 4, f"expected a frame per colour change, got {frames}"
    scale = NSScreen.mainScreen().backingScaleFactor()
    assert (width, height) == pixel_size(region[2], region[3], scale)
    duration = mp4_duration(capture.path)
    assert duration is not None, "no moov atom: the file was not finalised"
    assert 1.5 <= duration <= 6.0, duration
    assert capture.duration == pytest.approx(duration)
    assert not capturer.recording


def test_a_recording_shows_what_was_on_screen(capturer, region, magenta):
    """Decode the movie: every colour the region showed is there, in order."""
    if ffmpeg_path() is None:
        pytest.skip("ffmpeg is not installed (brew install ffmpeg) — needed to decode frames")
    capture = _record_colour_changes(capturer, region, magenta)
    names = [colour_name(rgb) for rgb in frame_colours(capture.path)]
    shown = [name for index, name in enumerate(names) if index == 0 or name != names[index - 1]]
    assert shown == ["magenta", "green", "magenta", "blue"], names


@pytest.fixture()
def selector(nsapp, region, monkeypatch):
    """The real area selector, opened on the screen that holds the region."""
    selector = open_selector(monkeypatch, centre(region))
    yield selector
    selector.cancel()
    pump(0.1)


def test_the_selector_is_not_in_the_screenshot_it_starts(capturer, region, magenta, selector):
    """Capture the moment the selection ends, as the app does: no dimming, no outline."""
    _, _, reference = png_pixels(_take(capturer, region).path)    # nothing over the window

    box: dict = {}

    def on_area(rect):
        if rect is not None:
            capturer.screenshot(rect, [], lambda capture, error: box.update(capture=capture, error=error))

    selector.begin(on_area)
    pump(0.4)                                   # dimmed, hint showing, as a user sees it
    select_by_hand(selector, region)
    wait_until(lambda: box, 15.0, "the screenshot")
    assert box["error"] is None, box["error"]
    _, _, shot = png_pixels(box["capture"].path)
    for point in EDGES_AND_MIDDLE:
        assert same_colour(shot(*point), reference(*point)), (
            f"at {point} the screenshot is {shot(*point)}, the window is {reference(*point)}: "
            "the selector was still on screen"
        )


def _finish_recording(capturer, started, seconds):
    wait_until(lambda: started, 15.0, "the recording to start")
    assert started["error"] is None, started["error"]
    pump(seconds)
    done: dict = {}
    capturer.stop_recording(lambda capture, error: done.update(capture=capture, error=error))
    wait_until(lambda: done, 15.0, "the movie to be finalised")
    assert done["error"] is None, done["error"]
    return done["capture"].path


def test_the_selector_is_not_in_the_recording_it_starts(capturer, region, magenta, selector):
    """The very first frame is the window itself: the selector had already gone."""
    if ffmpeg_path() is None:
        pytest.skip("ffmpeg is not installed (brew install ffmpeg) — needed to decode frames")
    # Reference: the same region recorded with nothing over it. Decoded video
    # is in the display's colour space, so compare video with video.
    plain: dict = {}
    capturer.start_recording(region, [], lambda error: plain.update(error=error))
    reference = frame_pixels(_finish_recording(capturer, plain, 0.6), EDGES_AND_MIDDLE)[-1]

    started: dict = {}

    def on_area(rect):
        if rect is not None:
            capturer.start_recording(rect, [], lambda error: started.update(error=error))

    selector.begin(on_area)
    pump(0.4)                                   # dimmed, hint showing, as a user sees it
    select_by_hand(selector, region)
    first = frame_pixels(_finish_recording(capturer, started, 1.0), EDGES_AND_MIDDLE)[0]
    for point, seen, expected in zip(EDGES_AND_MIDDLE, first, reference):
        assert same_colour(seen, expected), (
            f"at {point} the first frame is {seen}, the window is {expected}: "
            "the selector was still on screen when recording began"
        )


def test_only_one_recording_at_a_time(capturer, region, magenta):
    first: dict = {}
    capturer.start_recording(region, [], lambda error: first.update(error=error))
    wait_until(lambda: first, 15.0, "the first recording")
    second: dict = {}
    capturer.start_recording(region, [], lambda error: second.update(error=error))
    wait_until(lambda: second, 5.0, "the refusal")
    assert second["error"] == "a recording is already running"


def test_a_discarded_recording_leaves_no_file(capturer, region, magenta, tmp_path):
    started: dict = {}
    capturer.start_recording(region, [], lambda error: started.update(error=error))
    wait_until(lambda: started, 15.0, "the recording to start")
    pump(1.0)
    capturer.discard_recording()
    wait_until(lambda: not capturer.recording, 15.0, "the recording to wind down")
    pump(0.3)
    assert list((tmp_path / "Captures").glob("*.mp4")) == []
