"""One dictation right after another: every tap of the key must count.

The bug these pin down: while a transcript was on its way back the app ignored
the key. The tap was lost, the hotkey grammar was left out of step so the next
one was lost too, and a quick retry — or just typing on — threw the finished
dictation away.

The first half drives the *real* `EventTapEngine` (its flags-changed handler,
exactly what the event tap calls; the tap itself is never started) wired to the
*real* coordinator, because the bug lived between the two. The second half
checks how overlapping dictations land, on the coordinator alone.
"""

from __future__ import annotations

import pytest

from test_coordinator import Harness
from test_coordinator_capture import CaptureHarness
from transcribe.coordinator import (
    MAX_RECORDING_SECONDS,
    MSG_CAPPED,
    MSG_COPIED,
    MSG_EARLIER_FAILED,
    CapturePhase,
    State,
)
from transcribe.hotkey import (
    ESC_ACTION_CANCEL,
    ESC_ACTION_GRAMMAR,
    ESC_ACTION_PASS,
    KEY_RIGHT_COMMAND,
    MODIFIER_FLAG_BY_KEYCODE,
    EventTapEngine,
    GrammarEvent,
    HotkeySpec,
    Intent,
    escape_action,
)


class KeyHarness(Harness):
    """The coordinator harness with the real hotkey engine in front of it."""

    def __init__(self, tmp_path, **kwargs):
        super().__init__(tmp_path, **kwargs)
        self.engine = EventTapEngine(
            spec=HotkeySpec("modifier", KEY_RIGHT_COMMAND), clock=self.clock
        )
        self.coordinator._engine = self.engine
        self.engine.on_intent = self.coordinator.handle_intent

    def tap(self, after=1.0):
        """Press and release the key, `after` seconds after whatever came before."""
        self.clock.advance(after)
        down = MODIFIER_FLAG_BY_KEYCODE[KEY_RIGHT_COMMAND]
        assert self.engine._handle_flags_changed("event", KEY_RIGHT_COMMAND, down) is None
        assert self.engine._handle_flags_changed("event", KEY_RIGHT_COMMAND, 0) is None

    def type_a_letter(self, after=0.2):
        self.clock.advance(after)
        self.engine._apply(self.engine._grammar.handle(GrammarEvent.OTHER_KEY_DOWN))

    def esc(self):
        """What the tap does with Esc; returns the action it chose."""
        action = escape_action(
            self.engine._escape_policy, self.engine._grammar.is_idle, self.engine._session_active
        )
        if action == ESC_ACTION_GRAMMAR:
            self.engine._apply(self.engine._grammar.handle(GrammarEvent.ESC_DOWN))
        elif action == ESC_ACTION_CANCEL:
            self.coordinator.handle_intent(Intent.CANCEL)
        return action

    def dictate(self, seconds=3.0):
        """Tap, talk, tap. Returns the live handle, still waiting for its text."""
        self.tap()
        assert self.state is State.LISTENING, "the start tap was ignored"
        self.tap(after=seconds)
        assert self.state is State.PROCESSING, "the stop tap was ignored"
        return self.live.handle


@pytest.fixture()
def keys(tmp_path):
    return KeyHarness(tmp_path)


@pytest.fixture()
def app(tmp_path):
    return Harness(tmp_path)


# --------------------------------------------------------------------------
# Every tap counts
# --------------------------------------------------------------------------


@pytest.mark.parametrize("gap", [0.05, 0.2, 0.4, 2.0])
def test_a_tap_right_after_stopping_starts_the_next_dictation(keys, gap):
    first = keys.dictate()

    keys.tap(after=gap)                       # the transcript is not back yet
    assert keys.state is State.LISTENING
    assert keys.audio.running
    assert keys.live.handle is not first

    first.deliver(text="First sentence.")     # ... and lands while we talk
    assert keys.paste.pasted == ["First sentence."]
    assert keys.state is State.LISTENING

    keys.tap(after=2.0)
    assert keys.state is State.PROCESSING
    keys.live.handle.deliver(text="Second sentence.")
    assert keys.paste.pasted == ["First sentence.", "Second sentence."]
    assert keys.state is State.IDLE


def test_ten_dictations_in_a_row_without_ever_waiting(keys):
    handles = [keys.dictate(seconds=0.5) for _ in range(10)]
    assert len(set(map(id, handles))) == 10
    for index, handle in enumerate(handles):
        handle.deliver(text=f"Sentence {index}.")
    assert keys.paste.pasted == [f"Sentence {index}." for index in range(10)]


def test_a_nervous_double_tap_after_stopping_does_not_lose_the_transcript(keys):
    keys.history.append("something older", 1.0)
    first = keys.dictate()

    keys.tap(after=0.2)
    keys.tap(after=0.2)                       # reads as a double tap
    assert keys.state is State.PROCESSING     # still waiting for the first one
    assert not first.aborted

    first.deliver(text="Still here.")
    assert keys.paste.pasted == ["Still here."]
    assert "recall" not in keys.overlay.names

    keys.tap()                                # and the key is not left confused
    assert keys.state is State.LISTENING


def test_typing_straight_after_a_new_start_does_not_lose_the_transcript(keys):
    first = keys.dictate()
    keys.tap(after=0.2)
    keys.type_a_letter(after=0.2)             # a chord: the new one is dropped
    assert keys.state is State.PROCESSING
    assert not first.aborted

    first.deliver(text="Still here.")
    assert keys.paste.pasted == ["Still here."]
    keys.tap()
    assert keys.state is State.LISTENING


def test_the_tap_after_a_dropped_connection_starts_again(keys):
    keys.tap()
    keys.live.handle.emit_error("connect failed: no internet connection")
    assert keys.state is State.IDLE
    assert keys.esc() == ESC_ACTION_PASS      # Esc is the front app's again

    keys.tap()
    assert keys.state is State.LISTENING


def test_the_tap_after_a_refused_start_starts_again(keys):
    keys.api_key = None
    keys.tap()
    assert keys.state is State.IDLE
    keys.api_key = "key-123"
    keys.tap()
    assert keys.state is State.LISTENING


def test_the_tap_after_the_ten_minute_cap_starts_the_next_one(keys):
    keys.tap()
    keys.clock.advance(MAX_RECORDING_SECONDS)
    keys.fire_timer()
    assert keys.state is State.PROCESSING

    keys.tap()
    assert keys.state is State.LISTENING


def test_the_menu_and_the_key_can_be_mixed(keys):
    keys.coordinator.toggle_dictation()       # start in the menu ...
    assert keys.state is State.LISTENING
    keys.tap(after=0.1)                       # ... stop with the key, even at once
    assert keys.state is State.PROCESSING

    keys.tap()                                # start with the key ...
    keys.clock.advance(3.0)
    keys.coordinator.toggle_dictation()       # ... stop in the menu
    assert keys.state is State.PROCESSING
    keys.tap()                                # and the key starts the next one
    assert keys.state is State.LISTENING


def test_typing_after_a_menu_start_is_not_a_chord(keys):
    keys.coordinator.toggle_dictation()
    keys.type_a_letter(after=0.1)
    assert keys.state is State.LISTENING


def test_the_menu_starts_a_dictation_while_the_last_one_is_offered(keys):
    keys.history.append("something older", 1.0)
    keys.tap()
    keys.tap(after=0.2)                       # a double tap: "tap to paste"
    assert keys.state is State.RECALL

    keys.coordinator.toggle_dictation()
    assert keys.state is State.LISTENING
    keys.tap(after=0.1)
    assert keys.state is State.PROCESSING     # stopped, and nothing was pasted
    assert keys.paste.pasted == []


def test_the_menu_starts_the_next_dictation_while_one_is_processing(app):
    app.coordinator.toggle_dictation()
    app.coordinator.toggle_dictation()
    assert app.state is State.PROCESSING
    app.coordinator.toggle_dictation()        # the item reads "Start Dictation"
    assert app.state is State.LISTENING
    assert len(app.live.handles) == 2


# --------------------------------------------------------------------------
# Esc
# --------------------------------------------------------------------------


def test_esc_cancels_the_new_dictation_and_leaves_the_ended_one_alone(keys):
    first = keys.dictate()
    first.emit_partial("first words")
    keys.tap(after=0.2)
    second = keys.live.handle
    second.emit_partial("second words")

    assert keys.esc() == ESC_ACTION_GRAMMAR
    assert second.aborted and not first.aborted
    assert not keys.audio.running
    # The pill goes back to what is still going on, with its own words.
    assert keys.state is State.PROCESSING
    assert keys.overlay.last("partial") == ("partial", "first words")
    # It has been spoken into, so the pill does not start to follow again.
    assert keys.overlay.names[-3:] == ["processing", "partial", "hold"]

    first.deliver(text="First sentence.")
    assert keys.paste.pasted == ["First sentence."]
    assert keys.overlay.names[-1] == "success"
    assert keys.esc() == ESC_ACTION_PASS


def test_a_second_esc_gets_out_of_everything(keys):
    first = keys.dictate()
    keys.tap(after=0.2)
    keys.esc()
    assert keys.esc() == ESC_ACTION_CANCEL

    assert first.aborted
    assert keys.state is State.IDLE
    assert keys.overlay.names[-1] == "hide"
    first.deliver(text="no longer wanted")
    assert keys.paste.pasted == [] and keys.history.all() == []


def test_esc_while_processing_drops_every_transcript_on_its_way(keys):
    first, second = keys.dictate(), keys.dictate()
    keys.esc()

    assert first.aborted and second.aborted
    assert keys.state is State.IDLE
    first.deliver(text="one")
    second.deliver(text="two")
    assert keys.paste.pasted == []


# --------------------------------------------------------------------------
# Landing
# --------------------------------------------------------------------------


def _end(app):
    app.coordinator.handle_intent(Intent.FINALIZE)
    return app.live.handle


def _start(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    return app.live.handle


def test_landing_in_the_background_leaves_the_pill_to_the_new_dictation(app):
    _start(app)
    app.clock.advance(4.0)
    first = _end(app)
    _start(app)
    app.live.handle.emit_partial("already talking")
    shown = list(app.overlay.calls)

    first.deliver(text="First sentence.")

    assert app.paste.pasted == ["First sentence."]
    assert app.overlay.calls == shown         # no checkmark over the waveform
    assert app.engine.session_active is True  # Esc still cancels
    assert app.status.state == "listening" and app.status.dictating is True
    assert app.history.last().duration_s == pytest.approx(4.0)

    app.clock.advance(1.0)
    app.fire_timer()                          # the new one's clock still runs
    assert app.overlay.last("elapsed") == ("elapsed", pytest.approx(1.0))


def test_transcripts_land_in_the_order_they_were_spoken(app):
    _start(app)
    first = _end(app)
    _start(app)
    second = _end(app)

    second.deliver(text="Second.")            # overtakes the first
    assert app.paste.pasted == []
    assert app.state is State.PROCESSING

    first.deliver(text="First.")
    assert app.paste.pasted == ["First.", "Second."]
    assert [record.text for record in app.history.all()] == ["Second.", "First."]
    assert app.overlay.names.count("success") == 1
    assert app.state is State.IDLE
    assert app.engine.session_active is False


def test_a_failure_is_mentioned_without_interrupting_the_speaker(app):
    _start(app)
    first = _end(app)
    _start(app)
    first.deliver(error="receive failed: connection reset")

    assert app.state is State.LISTENING
    assert app.overlay.last("hint") == ("hint", MSG_EARLIER_FAILED)
    assert app.overlay.last("error") is None


def test_a_failure_takes_the_pill_from_one_that_is_only_processing(app):
    _start(app)
    first = _end(app)
    _start(app)
    second = _end(app)

    first.deliver(error="receive failed: connection reset")
    assert app.overlay.last("error") == ("error", MSG_EARLIER_FAILED)

    second.deliver(text="Second.")            # lands, and leaves the error up
    assert app.paste.pasted == ["Second."]
    assert app.overlay.names[-1] == "error"
    assert app.state is State.IDLE


def test_an_accidental_empty_dictation_is_not_worth_a_word(app):
    _start(app)
    empty = _end(app)
    _start(app)
    shown = list(app.overlay.calls)
    empty.deliver(text="")                    # nobody spoke

    assert app.overlay.calls == shown
    assert app.paste.pasted == [] and app.history.all() == []
    _end(app).deliver(text="The real one.")
    assert app.paste.pasted == ["The real one."]


def test_a_failed_paste_in_the_background_says_where_the_text_is(tmp_path):
    app = Harness(tmp_path, paste_result=False)
    _start(app)
    first = _end(app)
    _start(app)
    first.deliver(text="On the clipboard.")
    assert app.paste.copied == ["On the clipboard."]
    assert app.overlay.last("hint") == ("hint", MSG_COPIED)
    assert app.state is State.LISTENING


def test_news_that_is_not_an_error_does_not_look_like_one(tmp_path):
    app = Harness(tmp_path, paste_result=False)
    _start(app)
    first = _end(app)
    _start(app)
    _end(app)
    first.deliver(text="On the clipboard.")
    assert app.overlay.names[-1] == "notice"
    assert app.overlay.last("notice") == ("notice", MSG_COPIED)
    assert app.overlay.last("error") is None


def test_words_still_trickling_in_are_there_when_the_pill_goes_back(app):
    _start(app)
    first = _end(app)
    _start(app)
    first.emit_partial("the last words of the first")
    assert app.overlay.last("partial") is None    # not on the new one's pill
    app.coordinator.handle_intent(Intent.CANCEL)
    assert app.overlay.last("partial") == ("partial", "the last words of the first")


def test_the_cap_is_explained_even_if_the_next_one_has_started(app):
    _start(app)
    app.clock.advance(MAX_RECORDING_SECONDS)
    app.fire_timer()
    capped = app.live.handle
    _start(app)
    capped.deliver(text="A very long monologue.")
    assert app.paste.pasted == ["A very long monologue."]
    assert app.overlay.last("hint") == ("hint", MSG_CAPPED)


@pytest.mark.parametrize("reason", ["no key", "no connection", "no microphone"])
def test_a_refused_start_does_not_cost_the_dictation_before_it(app, reason):
    _start(app)
    first = _end(app)
    if reason == "no key":
        app.api_key = None
    elif reason == "no connection":
        app.live.fail = RuntimeError("the live runner failed to start")
    else:
        app.audio.error = RuntimeError("Couldn't open the microphone — no device")
    app.coordinator.handle_intent(Intent.BEGIN)
    assert app.overlay.names[-1] == "error"

    first.deliver(text="First sentence.")
    assert app.paste.pasted == ["First sentence."]
    assert app.overlay.names[-1] == "error"   # why the new one did not start
    assert app.state is State.IDLE


def test_a_dropped_connection_does_not_cost_the_dictation_before_it(app):
    _start(app)
    first = _end(app)
    _start(app).emit_error("connect failed: no internet connection")
    assert not first.aborted

    first.deliver(text="First sentence.")
    assert app.paste.pasted == ["First sentence."]


def test_quitting_closes_every_connection(app):
    _start(app)
    first = _end(app)
    _start(app)
    second = _end(app)
    third = _start(app)

    app.coordinator.shutdown()

    assert first.aborted and second.aborted and third.aborted
    assert not app.audio.running
    first.deliver(text="too late")
    assert app.paste.pasted == []


# --------------------------------------------------------------------------
# Screenshots and recordings
# --------------------------------------------------------------------------


@pytest.fixture()
def screen(tmp_path):
    return CaptureHarness(tmp_path)


def test_a_recording_still_being_written_goes_to_the_dictation_it_belongs_to(screen):
    screen.listen()
    screen.start_recording()
    first = _end(screen)                      # stops the recording; the file follows
    screen.listen()
    shown = list(screen.overlay.calls)

    first.deliver(text="Look at this.")
    assert screen.paste.pasted == []          # not without its recording
    video = screen.capturer.deliver_recording()

    assert screen.paste.pasted == ["Look at this."]
    assert screen.paste.pasted_files == [[str(video.path)]]
    assert screen.coordinator.attachments == []   # the new one has none ...
    assert screen.overlay.calls == shown          # ... and its pill shows none

    second = _end(screen)
    second.deliver(text="And another thing.")
    assert screen.paste.pasted_files == [[str(video.path)], []]


def test_a_late_screenshot_goes_to_the_dictation_it_belongs_to(screen):
    screen.listen()
    screen.coordinator.capture_option("screenshot")
    screen.selector.choose()
    first = _end(screen)
    screen.listen()
    first.deliver(text="Look at this.")
    shot = screen.capturer.deliver_screenshot()
    assert screen.paste.pasted_files == [[str(shot.path)]]
    assert screen.coordinator.attachments == []


def test_a_recording_that_starts_after_its_dictation_ended_is_stopped(screen):
    screen.listen()
    screen.coordinator.capture_option("video")
    screen.selector.choose()                  # the stream is still starting
    first = _end(screen)
    assert not screen.pointer.shown and not screen.frame.shown
    screen.listen()

    screen.capturer.recording_started()       # now it is up: stop it again
    assert screen.phase is CapturePhase.NONE  # the new dictation is not recording
    assert not screen.status.recording
    assert screen.status.text == "Listening…"
    video = screen.capturer.deliver_recording(duration=0.1)
    first.deliver(text="Look at this.")
    assert screen.paste.pasted_files == [[str(video.path)]]


@pytest.mark.parametrize("ending", ["stop button", "end the dictation", "cancel", "it fails to start"])
def test_nothing_is_pasted_into_a_recording(screen, ending):
    """⌘V would go to the app being demonstrated, and show up in the video."""
    screen.listen()
    first = _end(screen)
    screen.listen()
    screen.coordinator.capture_option("video")
    screen.selector.choose()
    if ending != "it fails to start":
        screen.capturer.recording_started()
    first.deliver(text="From before.")
    assert screen.paste.pasted == []

    if ending == "stop button":
        screen.coordinator.stop_recording()
    elif ending == "end the dictation":
        _end(screen)
    elif ending == "cancel":
        screen.coordinator.cancel()
    else:
        screen.capturer.recording_started(error="the display went away")
    assert screen.paste.pasted == ["From before."]


def test_cancelling_the_new_dictation_keeps_the_earlier_ones_recording(screen):
    screen.listen()
    screen.start_recording()
    first = _end(screen)
    screen.listen()
    screen.coordinator.cancel()
    assert screen.capturer.discards == 0

    video = screen.capturer.deliver_recording()
    first.deliver(text="Look at this.")
    assert video.path.exists()
    assert screen.paste.pasted_files == [[str(video.path)]]


def test_getting_out_of_everything_deletes_the_recording_too(screen):
    screen.listen()
    screen.start_recording()
    _end(screen)
    screen.coordinator.cancel()               # processing: every transcript goes
    assert screen.capturer.discards == 1
    video = screen.capturer.deliver_recording()
    assert not video.path.exists()
    assert screen.paste.pasted == []
