"""Screenshots and recordings inside a dictation, driven with fakes.

Same harness idea as `test_coordinator.py`: the hop to main is the identity
function, so a whole capture — chip, area, file, paste — is straight-line
code. The devices (ScreenCaptureKit, the selection window, the red pointer)
are replaced by fakes the test resolves by hand.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from test_coordinator import Harness
from transcribe.coordinator import (
    MSG_SCREEN_PERMISSION,
    CapturePhase,
    DictationCoordinator,
    State,
)
from transcribe.hotkey import ESC_CANCELS, ESC_HOOKED, ESC_PASSES_THROUGH, Intent

AREA = (100.0, 200.0, 640.0, 360.0)


@dataclass
class FakeCaptureFile:
    kind: str
    path: Path
    duration: float = 0.0


class FakeCapturer:
    """Captures resolve only when the test says so, like the real callbacks."""

    def __init__(self, directory, allowed=True):
        self.directory = directory
        self.is_allowed = allowed
        self.requests = 0
        self.screenshots = []         # (rect, exclude, callback)
        self.recordings = []          # (rect, exclude, on_started)
        self.stop_callbacks = []
        self.discards = 0
        self.counter = 0

    def allowed(self):
        return self.is_allowed

    def request_access(self):
        self.requests += 1
        return False

    def screenshot(self, rect, exclude, on_done):
        self.screenshots.append((tuple(rect), list(exclude), on_done))

    def start_recording(self, rect, exclude, on_started):
        self.recordings.append((tuple(rect), list(exclude), on_started))

    def stop_recording(self, on_done):
        self.stop_callbacks.append(on_done)

    def discard_recording(self):
        self.discards += 1

    # -- test drivers --------------------------------------------------------

    def make(self, kind, duration=0.0):
        self.counter += 1
        path = self.directory / f"{kind}-{self.counter}.{'png' if kind == 'screenshot' else 'mp4'}"
        path.write_bytes(b"data")
        return FakeCaptureFile(kind, path, duration)

    def deliver_screenshot(self, error=None):
        _, _, callback = self.screenshots[-1]
        capture = None if error else self.make("screenshot")
        callback(capture, error)
        return capture

    def recording_started(self, error=None):
        self.recordings[-1][2](error)

    def deliver_recording(self, duration=12.0, error=None):
        callback = self.stop_callbacks.pop(0)
        capture = None if error else self.make("video", duration)
        callback(capture, error)
        return capture


class FakeSelector:
    def __init__(self):
        self.callback = None
        self.begins = 0
        self.cancels = 0

    def begin(self, on_done):
        self.begins += 1
        self.callback = on_done

    def cancel(self):
        self.cancels += 1
        callback, self.callback = self.callback, None
        if callback is not None:
            callback(None)

    def choose(self, rect=AREA):
        callback, self.callback = self.callback, None
        callback(rect)


class FakeChrome:
    """Stands in for both the pointer trail and the region frame."""

    def __init__(self):
        self.shown = False
        self.calls = []

    def start(self, point=None):
        self.shown = True
        self.calls.append(("start", point))

    def stop(self):
        self.shown = False
        self.calls.append(("stop",))

    def show(self, rect):
        self.shown = True
        self.calls.append(("show", tuple(rect)))

    def hide(self):
        self.shown = False
        self.calls.append(("hide",))

    def window_numbers(self):
        return [777] if self.shown else []


class CaptureHarness(Harness):
    def __init__(self, tmp_path, *, allowed=True, **kwargs):
        super().__init__(tmp_path, **kwargs)
        self.capturer = FakeCapturer(tmp_path, allowed=allowed)
        self.selector = FakeSelector()
        self.pointer = FakeChrome()
        self.frame = FakeChrome()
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
            api_key=lambda: self.api_key,
            hotkey_display="Right ⌥",
            call_on_main=lambda fn, *args: fn(*args),
            call_later=lambda delay, fn: self.timers.append((delay, fn)),
            clock=self.clock,
        )

    # -- scripted steps ------------------------------------------------------

    def listen(self):
        self.coordinator.handle_intent(Intent.BEGIN)
        assert self.state is State.LISTENING

    def take_screenshot(self):
        self.coordinator.capture_option("screenshot")
        self.selector.choose()
        return self.capturer.deliver_screenshot()

    def start_recording(self):
        self.coordinator.capture_option("video")
        self.selector.choose()
        self.capturer.recording_started()
        assert self.coordinator.capture_phase is CapturePhase.RECORDING

    @property
    def phase(self):
        return self.coordinator.capture_phase


@pytest.fixture()
def app(tmp_path):
    return CaptureHarness(tmp_path)


# --------------------------------------------------------------------------
# Screenshots
# --------------------------------------------------------------------------


def test_screenshot_chip_selects_an_area_then_attaches_a_chip(app):
    app.listen()
    app.coordinator.capture_option("screenshot")

    assert app.phase is CapturePhase.SELECTING
    assert app.selector.begins == 1
    assert app.overlay.last("capturing") == ("capturing", True)

    app.selector.choose()
    assert app.phase is CapturePhase.SHOOTING
    rect, exclude, _ = app.capturer.screenshots[-1]
    assert rect == AREA
    assert 4242 in exclude                  # the pill is kept out of the picture
    assert app.overlay.last("capturing") == ("capturing", False)

    capture = app.capturer.deliver_screenshot()
    assert app.phase is CapturePhase.NONE
    assert app.coordinator.attachments == [capture]
    assert app.overlay.last("attach")[2:] == ("screenshot", "Screenshot")
    assert app.state is State.LISTENING     # the dictation never stopped
    assert app.audio.running


def test_capture_options_do_nothing_outside_a_dictation(app):
    app.coordinator.capture_option("screenshot")
    assert app.selector.begins == 0


def test_a_second_capture_cannot_start_while_one_is_in_flight(app):
    app.listen()
    app.coordinator.capture_option("screenshot")
    app.coordinator.capture_option("video")
    assert app.selector.begins == 1


def test_several_captures_accumulate_in_order(app):
    app.listen()
    first = app.take_screenshot()
    second = app.take_screenshot()
    app.start_recording()
    app.coordinator.stop_recording()
    third = app.capturer.deliver_recording(duration=75)

    assert app.coordinator.attachments == [first, second, third]
    labels = [call[3] for call in app.overlay.calls if call[0] == "attach"]
    assert labels == ["Screenshot", "Screenshot", "1:15"]


def test_removing_a_chip_deletes_its_file(app):
    app.listen()
    first = app.take_screenshot()
    second = app.take_screenshot()
    first_id = [call for call in app.overlay.calls if call[0] == "attach"][0][1]

    app.coordinator.remove_attachment(first_id)

    assert app.coordinator.attachments == [second]
    assert not first.path.exists() and second.path.exists()
    assert app.overlay.last("detach") == ("detach", first_id)


def test_a_failed_screenshot_is_reported_without_ending_the_dictation(app):
    app.listen()
    app.coordinator.capture_option("screenshot")
    app.selector.choose()
    app.capturer.deliver_screenshot(error="display asleep")

    assert app.state is State.LISTENING
    assert app.phase is CapturePhase.NONE
    assert "display asleep" in app.overlay.last("hint")[1]
    assert app.coordinator.attachments == []


def test_without_screen_recording_permission_the_user_is_told_where_to_grant_it(tmp_path):
    app = CaptureHarness(tmp_path, allowed=False)
    app.listen()
    app.coordinator.capture_option("video")

    assert app.capturer.requests == 1
    assert app.selector.begins == 0
    assert app.overlay.last("hint") == ("hint", MSG_SCREEN_PERMISSION)
    assert app.state is State.LISTENING


# --------------------------------------------------------------------------
# Esc
# --------------------------------------------------------------------------


def test_esc_while_selecting_cancels_the_selection_not_the_dictation(app):
    app.listen()
    app.coordinator.capture_option("screenshot")
    assert app.engine.escape_policy == ESC_HOOKED

    app.engine.escape_hook()               # what the tap does on Esc

    assert app.selector.cancels == 1
    assert app.phase is CapturePhase.NONE
    assert app.state is State.LISTENING
    assert app.engine.escape_policy == ESC_CANCELS
    assert not app.live.handle.aborted


def test_esc_passes_through_for_the_whole_recording(app):
    app.listen()
    app.coordinator.capture_option("video")
    app.selector.choose()
    # Already while the stream is starting: the user is on their way to the demo.
    assert app.engine.escape_policy == ESC_PASSES_THROUGH
    app.capturer.recording_started()
    assert app.engine.escape_policy == ESC_PASSES_THROUGH

    app.coordinator.stop_recording()
    assert app.engine.escape_policy == ESC_CANCELS


def test_esc_cancels_again_once_the_recording_is_over(app):
    app.listen()
    app.start_recording()
    app.coordinator.stop_recording()
    capture = app.capturer.deliver_recording()

    app.coordinator.handle_intent(Intent.CANCEL)

    assert app.state is State.IDLE
    assert not capture.path.exists()       # cancelled: nothing is kept
    assert app.paste.pasted == []


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------


def test_recording_puts_up_the_pointer_the_frame_and_the_stop_buttons(app):
    app.listen()
    app.coordinator.capture_option("video")
    app.selector.choose()

    assert app.phase is CapturePhase.STARTING
    assert app.overlay.last("dock") == ("dock", AREA)
    assert app.frame.calls[-1] == ("show", AREA)
    assert app.pointer.shown
    rect, exclude, _ = app.capturer.recordings[-1]
    assert rect == AREA
    assert 4242 in exclude and 777 in exclude   # pill and frame out; pointer in

    app.capturer.recording_started()
    assert app.overlay.last("recording") == ("recording", True)
    assert app.status.recording is True
    assert app.status.text == "Recording the screen…"


def test_recording_elapsed_ticks_on_the_pill(app):
    app.listen()
    app.start_recording()
    app.clock.advance(3.0)
    app.fire_timer()
    assert app.overlay.last("recording_elapsed") == ("recording_elapsed", 3.0)


@pytest.mark.parametrize("stopper", ["pill", "menu"])
def test_either_stop_button_ends_the_recording_and_adds_a_chip(app, stopper):
    app.listen()
    app.start_recording()

    # Both the pill's stop button and the menu bar's call the same entry point.
    app.coordinator.stop_recording()

    assert app.phase is CapturePhase.STOPPING
    assert not app.pointer.shown and not app.frame.shown
    assert app.overlay.last("recording") == ("recording", False)
    assert app.status.recording is False
    assert app.state is State.LISTENING

    capture = app.capturer.deliver_recording(duration=12.4)
    assert app.phase is CapturePhase.NONE
    assert app.coordinator.attachments == [capture]
    assert app.overlay.last("attach")[2:] == ("video", "0:12")


def test_stop_is_ignored_when_nothing_is_recording(app):
    app.listen()
    app.coordinator.stop_recording()
    assert app.capturer.stop_callbacks == []


def test_a_recording_that_fails_to_start_clears_the_chrome(app):
    app.listen()
    app.coordinator.capture_option("video")
    app.selector.choose()
    app.capturer.recording_started(error="no display")

    assert app.phase is CapturePhase.NONE
    assert not app.pointer.shown and not app.frame.shown
    assert app.engine.escape_policy == ESC_CANCELS
    assert "no display" in app.overlay.last("hint")[1]
    assert app.state is State.LISTENING


# --------------------------------------------------------------------------
# Inserting
# --------------------------------------------------------------------------


def test_finalize_pastes_the_transcript_and_then_the_files(app):
    app.listen()
    shot = app.take_screenshot()
    app.start_recording()
    app.coordinator.stop_recording()
    video = app.capturer.deliver_recording()

    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(text="Look at this button.")

    assert app.paste.pasted == ["Look at this button."]
    assert app.paste.pasted_files == [[str(shot.path), str(video.path)]]
    assert shot.path.exists() and video.path.exists()   # pasted as files: kept
    assert app.state is State.IDLE
    assert app.overlay.last("success") is not None
    assert app.history.last().text == "Look at this button."


def test_finalize_while_recording_stops_it_and_waits_for_the_file(app):
    app.listen()
    app.start_recording()

    app.coordinator.handle_intent(Intent.FINALIZE)
    assert app.state is State.PROCESSING
    assert app.phase is CapturePhase.STOPPING
    assert not app.pointer.shown

    # The transcript arrives first — nothing is pasted until the movie is whole.
    app.live.handle.deliver(text="Here is the bug.")
    assert app.paste.pasted == []
    assert app.state is State.PROCESSING

    video = app.capturer.deliver_recording()
    assert app.paste.pasted == ["Here is the bug."]
    assert app.paste.pasted_files == [[str(video.path)]]
    assert app.state is State.IDLE


def test_finalize_when_the_file_arrives_before_the_transcript(app):
    app.listen()
    app.start_recording()
    app.coordinator.handle_intent(Intent.FINALIZE)
    video = app.capturer.deliver_recording()
    assert app.paste.pasted == []

    app.live.handle.deliver(text="Done.")
    assert app.paste.pasted_files == [[str(video.path)]]


def test_finalize_before_the_stream_has_started_still_captures_it(app):
    app.listen()
    app.coordinator.capture_option("video")
    app.selector.choose()
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(text="Quick one.")
    assert app.paste.pasted == []

    app.capturer.recording_started()         # ... and is stopped at once
    assert app.phase is CapturePhase.STOPPING
    video = app.capturer.deliver_recording(duration=0.4)
    assert app.paste.pasted_files == [[str(video.path)]]


def test_finalize_while_selecting_closes_the_selector(app):
    app.listen()
    app.coordinator.capture_option("screenshot")
    app.coordinator.handle_intent(Intent.FINALIZE)

    assert app.selector.cancels == 1
    app.live.handle.deliver(text="Never mind.")
    assert app.paste.pasted == ["Never mind."]
    assert app.paste.pasted_files == [[]]


def test_captures_with_no_speech_are_pasted_on_their_own(app):
    app.listen()
    shot = app.take_screenshot()
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(text="")

    assert app.paste.pasted == [""]
    assert app.paste.pasted_files == [[str(shot.path)]]
    assert app.overlay.last("success") is not None
    assert app.overlay.last("error") is None
    assert app.history.last() is None        # nothing was said: no history entry


def test_captures_survive_a_failed_transcription_and_say_so(app):
    app.listen()
    shot = app.take_screenshot()
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(error="socket closed")

    assert app.paste.pasted_files == [[str(shot.path)]]
    assert "socket closed" in app.overlay.last("error")[1]


def test_no_speech_and_no_captures_is_still_an_error(app):
    app.listen()
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(text="")
    assert app.overlay.last("error") == ("error", "Couldn't transcribe — nothing was said")
    assert app.paste.pasted == []


def test_a_failed_paste_leaves_the_captures_on_the_clipboard(tmp_path):
    app = CaptureHarness(tmp_path, paste_result=False)
    app.listen()
    shot = app.take_screenshot()
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(text="")
    assert app.paste.copied_files == [[str(shot.path)]]


# --------------------------------------------------------------------------
# Cancelling
# --------------------------------------------------------------------------


def test_cancel_while_recording_discards_everything(app):
    app.listen()
    shot = app.take_screenshot()
    app.start_recording()

    app.coordinator.handle_intent(Intent.CANCEL)   # e.g. the menu, never Esc

    assert app.state is State.IDLE
    assert app.capturer.discards == 1
    assert not app.pointer.shown and not app.frame.shown
    assert app.status.recording is False
    assert app.engine.escape_policy == ESC_CANCELS
    assert not shot.path.exists()
    assert app.paste.pasted == []


def test_a_capture_that_lands_after_cancel_deletes_its_own_file(app):
    app.listen()
    app.coordinator.capture_option("screenshot")
    app.selector.choose()
    app.coordinator.handle_intent(Intent.CANCEL)

    late = app.capturer.deliver_screenshot()
    assert not late.path.exists()
    assert app.overlay.last("attach") is None


def test_a_new_dictation_starts_with_no_attachments(app):
    app.listen()
    app.take_screenshot()
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(text="one")

    app.listen()
    assert app.coordinator.attachments == []
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(text="two")
    assert app.paste.pasted_files[-1] == []


def test_shutdown_mid_recording_restores_the_cursor(app):
    app.listen()
    app.start_recording()
    app.coordinator.shutdown()
    assert not app.pointer.shown
    assert app.capturer.discards == 1
