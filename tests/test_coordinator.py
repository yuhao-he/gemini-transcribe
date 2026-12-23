"""The behaviour contract of PLAN.md §10, driven entirely with fakes.

No AppKit, no PortAudio, no network: the coordinator takes `call_on_main` and
`call_later` so a test can make both synchronous, which turns the whole state
machine into ordinary straight-line code. The one real collaborator is
`HistoryStore` in `tmp_path` — it is pure Python and the round trip through
JSONL is worth asserting on.
"""

from __future__ import annotations

import pytest

from transcribe.coordinator import (
    MAX_RECORDING_SECONDS,
    MSG_CAPPED,
    MSG_COPIED,
    MSG_NO_API_KEY,
    MSG_NO_HISTORY,
    DictationCoordinator,
    State,
)
from transcribe.history import HistoryStore
from transcribe.hotkey import Intent


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------


class FakeHandle:
    """A live session the test drives by hand."""

    def __init__(self, on_partial, on_error):
        self.on_partial = on_partial
        self.on_error = on_error
        self.chunks = []
        self.aborted = False
        self.finish_callback = None
        self.finish_calls = 0

    def enqueue(self, pcm):
        self.chunks.append(pcm)

    def finish(self, callback, deadline=6.0):
        self.finish_calls += 1
        self.finish_callback = callback

    def abort(self):
        self.aborted = True

    # -- test drivers ------------------------------------------------------

    def emit_partial(self, text):
        self.on_partial(text)

    def emit_error(self, message):
        self.on_error(message)

    def deliver(self, text=None, error=None):
        """Fire the `finish` callback the way the asyncio thread would."""
        assert self.finish_callback is not None, "finish() was never called"
        self.finish_callback(text, error)


class FakeRunner:
    def __init__(self, fail=None):
        self.handles = []
        self.fail = fail

    def start_session(self, api_key, on_partial=None, on_error=None, **kwargs):
        if self.fail is not None:
            raise self.fail
        self.api_key = api_key
        handle = FakeHandle(on_partial, on_error)
        self.handles.append(handle)
        return handle

    @property
    def handle(self):
        return self.handles[-1]


class FakeAudio:
    def __init__(self, error=None):
        self.running = False
        self.starts = 0
        self.stops = 0
        self.closes = 0
        self.on_chunk = None
        self.on_level = None
        self.error = error

    def start(self, on_chunk, on_level):
        if self.error is not None:
            raise self.error
        self.starts += 1
        self.running = True
        self.on_chunk = on_chunk
        self.on_level = on_level

    def stop(self):
        self.stops += 1
        self.running = False

    def close(self):
        self.closes += 1
        self.running = False


class FakeEngine:
    def __init__(self):
        self.session_active = None
        self.session_active_calls = []
        self.resets = 0
        self.assumed = 0
        self.escape_policy = "cancels"
        self.escape_hook = None
        self.escape_policies = []

    def set_session_active(self, active):
        self.session_active = active
        self.session_active_calls.append(active)

    def set_escape_policy(self, policy, hook=None):
        self.escape_policy = policy
        self.escape_hook = hook
        self.escape_policies.append(policy)

    def reset(self):
        self.resets += 1

    def assume_recording(self):
        self.assumed += 1


class FakePaste:
    def __init__(self, result=True):
        self.result = result
        self.pasted = []
        self.copied = []
        self.pasted_files = []
        self.copied_files = []

    def paste(self, text, files=()):
        self.pasted.append(text)
        self.pasted_files.append([str(path) for path in files])
        return self.result

    def copy_only(self, text, files=()):
        self.copied.append(text)
        self.copied_files.append([str(path) for path in files])


class FakeOverlay:
    """Records the call sequence; `calls` is the assertion surface."""

    def __init__(self):
        self.calls = []

    def _record(self, name, *args):
        self.calls.append((name,) + args)

    def show_listening(self):
        self._record("listening")

    def update_partial(self, text):
        self._record("partial", text)

    def update_level(self, level):
        self._record("level", level)

    def update_elapsed(self, seconds):
        self._record("elapsed", seconds)

    def show_processing(self):
        self._record("processing")

    def show_final(self, text):
        self._record("final", text)

    def show_recall(self, text):
        self._record("recall", text)

    def show_success(self):
        self._record("success")

    def show_notice(self, msg):
        self._record("notice", msg)

    def show_error(self, msg):
        self._record("error", msg)

    def hide(self, animated=True):
        self._record("hide", animated)

    def hold_still(self):
        self._record("hold")

    # -- captures ------------------------------------------------------------

    def show_hint(self, text, seconds=4.0):
        self._record("hint", text)

    def set_capturing(self, capturing):
        self._record("capturing", capturing)

    def set_recording(self, recording):
        self._record("recording", recording)

    def update_recording_elapsed(self, seconds):
        self._record("recording_elapsed", seconds)

    def add_attachment(self, attachment_id, kind, label):
        self._record("attach", attachment_id, kind, label)

    def remove_attachment(self, attachment_id):
        self._record("detach", attachment_id)

    def dock_outside(self, region):
        self._record("dock", tuple(region))
        return True

    def window_numbers(self):
        return [4242]

    # -- helpers -----------------------------------------------------------

    @property
    def names(self):
        return [call[0] for call in self.calls]

    def last(self, name):
        for call in reversed(self.calls):
            if call[0] == name:
                return call
        return None


class FakeStatus:
    def __init__(self):
        self.state = None
        self.text = None
        self.dictating = None
        self.recording = False
        self.states = []

    def set_state(self, state):
        self.state = state
        self.states.append(state)

    def set_status_text(self, text):
        self.text = text

    def set_dictating(self, dictating):
        self.dictating = dictating

    def set_recording(self, recording):
        self.recording = recording


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Harness:
    """Everything a test needs, plus the pending `call_later` queue."""

    def __init__(self, tmp_path, *, api_key="key-123", paste_result=True, audio_error=None):
        self.live = FakeRunner()
        self.audio = FakeAudio(error=audio_error)
        self.engine = FakeEngine()
        self.paste = FakePaste(result=paste_result)
        self.overlay = FakeOverlay()
        self.status = FakeStatus()
        self.history = HistoryStore(tmp_path / "history.jsonl")
        self.clock = Clock()
        self.timers = []  # (delay, callback), never fired automatically
        self.api_key = api_key

        self.coordinator = DictationCoordinator(
            live=self.live,
            audio=self.audio,
            engine=self.engine,
            paste=self.paste,
            history=self.history,
            overlay=self.overlay,
            status=self.status,
            api_key=lambda: self.api_key,
            hotkey_display="Right ⌥",
            # The hop to main is the identity function here, which is what
            # makes every transition synchronous and assertable.
            call_on_main=lambda fn, *args: fn(*args),
            call_later=lambda delay, fn: self.timers.append((delay, fn)),
            clock=self.clock,
        )

    def fire_timer(self):
        """Run the most recently scheduled tick, as the run loop would."""
        assert self.timers, "no timer is armed"
        _, callback = self.timers.pop()
        callback()

    @property
    def state(self):
        return self.coordinator.state


@pytest.fixture()
def app(tmp_path):
    return Harness(tmp_path)


# --------------------------------------------------------------------------
# The happy path
# --------------------------------------------------------------------------


def test_begin_partial_finalize_paste_and_history(app):
    app.coordinator.handle_intent(Intent.BEGIN)

    assert app.state is State.LISTENING
    assert app.audio.starts == 1
    assert app.live.api_key == "key-123"
    assert app.engine.session_active is True
    assert app.status.state == "listening"
    assert app.status.text == "Listening…"
    assert app.status.dictating is True
    assert "listening" in app.overlay.names

    # Audio flows straight into the handle without touching the coordinator.
    app.audio.on_chunk(b"\x01\x02")
    assert app.live.handle.chunks == [b"\x01\x02"]
    app.audio.on_level(0.42)
    assert app.overlay.last("level") == ("level", 0.42)

    app.live.handle.emit_partial("hello wor")
    assert app.overlay.last("partial") == ("partial", "hello wor")

    app.clock.advance(3.5)
    app.coordinator.handle_intent(Intent.FINALIZE)

    assert app.state is State.PROCESSING
    assert app.audio.stops == 1
    assert app.status.state == "processing"
    assert "processing" in app.overlay.names
    assert app.live.handle.finish_calls == 1

    app.live.handle.deliver(text="Hello, world.")

    assert app.state is State.IDLE
    assert app.paste.pasted == ["Hello, world."]
    assert app.overlay.names[-1] == "success"
    assert app.overlay.last("final") == ("final", "Hello, world.")
    assert app.engine.session_active is False
    assert app.status.state == "idle"
    assert app.status.text == "Ready — tap Right ⌥ to talk"

    records = app.history.all()
    assert len(records) == 1
    assert records[0].text == "Hello, world."
    assert records[0].duration_s == pytest.approx(3.5)
    assert app.coordinator.last_text == "Hello, world."


def test_final_text_is_stripped_and_empty_final_is_an_error(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(text="  padded  ")
    assert app.paste.pasted == ["padded"]

    app.coordinator.handle_intent(Intent.BEGIN)
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(text="   ")
    assert app.state is State.IDLE
    assert app.overlay.last("error")[1].startswith("Couldn't transcribe")
    assert len(app.history.all()) == 1  # the blank one was not recorded


def test_finalize_with_error_shows_error_and_returns_to_idle(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(error="the final transcript was empty")

    assert app.state is State.IDLE
    assert app.overlay.last("error") == (
        "error",
        "Couldn't transcribe — the final transcript was empty",
    )
    assert app.paste.pasted == []
    assert app.history.all() == []
    assert app.engine.session_active is False
    assert app.status.state == "idle"


# --------------------------------------------------------------------------
# Cancelling
# --------------------------------------------------------------------------


def test_cancel_during_listening_aborts_and_pastes_nothing(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    handle = app.live.handle

    app.coordinator.handle_intent(Intent.CANCEL)

    assert app.state is State.IDLE
    assert handle.aborted is True
    assert handle.finish_calls == 0
    assert app.audio.stops == 1
    assert app.paste.pasted == []
    assert app.history.all() == []
    assert app.overlay.names[-1] == "hide"
    assert app.engine.session_active is False


def test_cancel_during_processing_discards_the_transcript(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    handle = app.live.handle
    app.coordinator.handle_intent(Intent.FINALIZE)
    assert app.state is State.PROCESSING

    app.coordinator.handle_intent(Intent.CANCEL)
    assert app.state is State.IDLE
    assert handle.aborted is True

    # The socket answers anyway, as it will in the field.
    handle.deliver(text="something the user no longer wants")

    assert app.paste.pasted == []
    assert app.history.all() == []
    assert app.state is State.IDLE


def test_stale_finish_callback_from_an_aborted_handle_is_ignored(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    first = app.live.handle
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.coordinator.handle_intent(Intent.CANCEL)

    # A whole second dictation happens before the first one answers.
    app.coordinator.handle_intent(Intent.BEGIN)
    second = app.live.handle
    assert second is not first
    app.coordinator.handle_intent(Intent.FINALIZE)

    first.deliver(text="stale")
    assert app.paste.pasted == []
    assert app.state is State.PROCESSING  # the live session still owns the state

    second.deliver(text="fresh")
    assert app.paste.pasted == ["fresh"]
    assert [r.text for r in app.history.all()] == ["fresh"]


def test_stale_partial_is_ignored(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    handle = app.live.handle
    app.coordinator.handle_intent(Intent.CANCEL)

    handle.emit_partial("too late")
    assert app.overlay.last("partial") is None


def _hear(app, level, blocks=3):
    for _ in range(blocks):
        app.audio.on_level(level)


def test_the_pill_holds_still_from_the_first_sound(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    _hear(app, 0.0, blocks=50)
    assert "hold" not in app.overlay.names, "nothing has been said yet"

    _hear(app, 0.6)
    assert app.overlay.names[-1] == "hold"

    _hear(app, 0.6, blocks=50)
    app.live.handle.emit_partial("hello")
    assert app.overlay.names.count("hold") == 1


def test_the_first_words_hold_the_pill_if_the_voice_was_too_soft(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    app.live.handle.emit_partial(" ")
    assert "hold" not in app.overlay.names
    app.live.handle.emit_partial("hello")
    assert app.overlay.names[-1] == "hold"


def test_each_dictation_follows_the_pointer_until_it_is_spoken_into(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    first_level = app.audio.on_level
    _hear(app, 0.6)
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.coordinator.handle_intent(Intent.BEGIN)
    app.overlay.calls.clear()

    # The end of the first dictation, late: its last blocks, its words.
    for _ in range(5):
        first_level(0.6)
    app.live.handles[0].emit_partial("first words")
    assert app.overlay.names == []

    _hear(app, 0.6)
    assert app.overlay.names[-1] == "hold"


def test_late_words_of_a_soft_dictation_do_not_hold_the_next_ones_pill(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.coordinator.handle_intent(Intent.BEGIN)
    app.live.handles[0].emit_partial("first words")
    assert "hold" not in app.overlay.names


def test_abort_accidental_is_a_silent_cancel(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    handle = app.live.handle
    app.coordinator.handle_intent(Intent.ABORT_ACCIDENTAL)

    assert app.state is State.IDLE
    assert handle.aborted is True
    assert app.overlay.last("hide") == ("hide", False)  # not animated


def test_cancel_in_idle_does_nothing(app):
    app.coordinator.handle_intent(Intent.CANCEL)
    assert app.state is State.IDLE
    assert app.overlay.calls == []


# --------------------------------------------------------------------------
# Recall
# --------------------------------------------------------------------------


def test_recall_with_empty_history_shows_a_notice(app):
    app.coordinator.handle_intent(Intent.CANCEL)  # the grammar's own CANCEL
    app.coordinator.handle_intent(Intent.RECALL)

    assert app.state is State.IDLE
    assert app.overlay.last("notice") == ("notice", MSG_NO_HISTORY)


def test_recall_then_paste_recall_pastes_the_last_transcript(app):
    app.history.append("the thing I said", 2.0)

    app.coordinator.handle_intent(Intent.CANCEL)
    app.coordinator.handle_intent(Intent.RECALL)

    assert app.state is State.RECALL
    assert app.overlay.last("recall") == ("recall", "the thing I said")

    app.coordinator.handle_intent(Intent.PASTE_RECALL)

    assert app.state is State.IDLE
    assert app.paste.pasted == ["the thing I said"]
    assert app.overlay.names[-1] == "success"
    assert len(app.history.all()) == 1  # a recall does not add a record


def test_esc_during_recall_hides_and_pastes_nothing(app):
    app.history.append("kept", 1.0)
    app.coordinator.handle_intent(Intent.RECALL)
    assert app.state is State.RECALL

    app.coordinator.handle_intent(Intent.CANCEL)
    assert app.state is State.IDLE
    assert app.paste.pasted == []
    assert app.overlay.names[-1] == "hide"

    # The recalled text is forgotten: a later PASTE_RECALL cannot resurrect it.
    app.coordinator.handle_intent(Intent.PASTE_RECALL)
    assert app.paste.pasted == []


def test_recall_from_listening_tears_the_session_down_first(app):
    """If the grammar's CANCEL were ever lost, RECALL must still be safe."""
    app.history.append("older", 1.0)
    app.coordinator.handle_intent(Intent.BEGIN)
    handle = app.live.handle

    app.coordinator.handle_intent(Intent.RECALL)

    assert handle.aborted is True
    assert app.audio.running is False
    assert app.state is State.RECALL


def test_paste_recall_outside_recall_is_ignored(app):
    app.history.append("nope", 1.0)
    app.coordinator.handle_intent(Intent.PASTE_RECALL)
    assert app.paste.pasted == []
    assert app.state is State.IDLE


# --------------------------------------------------------------------------
# Refusals and fallbacks
# --------------------------------------------------------------------------


def test_begin_without_api_key_errors_and_resets_the_engine(tmp_path):
    app = Harness(tmp_path, api_key=None)
    app.coordinator.handle_intent(Intent.BEGIN)

    assert app.state is State.IDLE
    assert app.overlay.last("error") == ("error", MSG_NO_API_KEY)
    assert app.engine.resets == 1
    assert app.live.handles == []
    assert app.audio.starts == 0
    assert app.status.state == "attention"
    assert app.status.text == MSG_NO_API_KEY


def test_begin_with_a_dead_microphone_aborts_the_session_and_resets(tmp_path):
    app = Harness(tmp_path, audio_error=RuntimeError("Couldn't open the microphone — no device"))
    app.coordinator.handle_intent(Intent.BEGIN)

    assert app.state is State.IDLE
    assert app.live.handles[0].aborted is True
    assert app.engine.resets == 1
    assert app.overlay.last("error")[1].startswith("Couldn't open the microphone")


def test_paste_failure_falls_back_to_copy_only_with_a_notice(tmp_path):
    app = Harness(tmp_path, paste_result=False)
    app.coordinator.handle_intent(Intent.BEGIN)
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.live.handle.deliver(text="clipboard please")

    assert app.paste.pasted == ["clipboard please"]
    assert app.paste.copied == ["clipboard please"]
    assert app.overlay.names[-1] == "notice"
    assert app.overlay.last("notice") == ("notice", MSG_COPIED)
    assert "success" not in app.overlay.names
    assert app.state is State.IDLE
    # The transcript is in history either way.
    assert [r.text for r in app.history.all()] == ["clipboard please"]


def test_live_start_failure_is_reported_and_resets(tmp_path):
    app = Harness(tmp_path)
    app.live.fail = RuntimeError("the live runner failed to start")
    app.coordinator.handle_intent(Intent.BEGIN)

    assert app.state is State.IDLE
    assert app.engine.resets == 1
    assert app.overlay.last("error")[1].startswith("Couldn't connect")


def test_fatal_live_error_while_listening_ends_the_session(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    handle = app.live.handle

    handle.emit_error("connect failed: nodename nor servname provided")

    assert app.state is State.IDLE
    assert handle.aborted is True
    assert app.audio.stops == 1
    assert app.overlay.last("error")[1].startswith("Couldn't transcribe — connect failed")


# --------------------------------------------------------------------------
# Guards against double / out-of-order intents
# --------------------------------------------------------------------------


def test_a_second_begin_never_opens_a_second_session(app):
    app.coordinator.begin()
    app.coordinator.begin()

    assert len(app.live.handles) == 1
    assert app.audio.starts == 1
    assert app.state is State.LISTENING


def test_a_tap_while_listening_stops_even_if_the_grammar_lost_track(app):
    """The grammar thinks nothing is running, so it reports the tap as BEGIN."""
    app.coordinator.handle_intent(Intent.BEGIN)
    app.coordinator.handle_intent(Intent.BEGIN)

    assert len(app.live.handles) == 1
    assert app.state is State.PROCESSING
    assert app.live.handle.finish_calls == 1
    assert app.engine.resets == 1  # and it is told that this one is over


def test_finalize_from_idle_is_ignored(app):
    app.coordinator.handle_intent(Intent.FINALIZE)
    assert app.state is State.IDLE
    assert app.overlay.calls == []
    assert app.live.handles == []


def test_second_finalize_while_processing_is_ignored(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    app.coordinator.handle_intent(Intent.FINALIZE)
    app.coordinator.handle_intent(Intent.FINALIZE)

    assert app.live.handle.finish_calls == 1
    assert app.audio.stops == 1


def test_menu_toggle_starts_then_stops(app):
    app.coordinator.toggle_dictation()
    assert app.state is State.LISTENING
    app.coordinator.toggle_dictation()
    assert app.state is State.PROCESSING
    assert app.live.handle.finish_calls == 1


def test_menu_paste_last(app):
    app.coordinator.paste_last()
    assert app.overlay.last("notice") == ("notice", MSG_NO_HISTORY)

    app.history.append("from the menu", 1.0)
    app.coordinator.paste_last()
    assert app.paste.pasted == ["from the menu"]
    assert app.state is State.IDLE


def test_settings_window_paste_is_routed_through_the_coordinator(app):
    app.coordinator.paste_text("a row from History")
    assert app.paste.pasted == ["a row from History"]
    assert app.overlay.names[-1] == "success"


# --------------------------------------------------------------------------
# The elapsed timer and the 10-minute cap
# --------------------------------------------------------------------------


def test_elapsed_timer_ticks_while_listening_and_rearms(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    assert len(app.timers) == 1

    app.clock.advance(1.0)
    app.fire_timer()
    assert app.overlay.last("elapsed") == ("elapsed", pytest.approx(1.0))
    assert len(app.timers) == 1  # re-armed

    app.clock.advance(1.0)
    app.fire_timer()
    assert app.overlay.last("elapsed") == ("elapsed", pytest.approx(2.0))


def test_finalize_cancels_the_elapsed_timer(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    app.coordinator.handle_intent(Intent.FINALIZE)

    app.clock.advance(1.0)
    app.fire_timer()  # the pending tick fires but must be inert
    assert app.overlay.last("elapsed") == ("elapsed", 0.0)  # only the initial one
    assert app.timers == []  # and it did not re-arm


def test_cancel_stops_the_elapsed_timer(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    app.coordinator.handle_intent(Intent.CANCEL)

    app.clock.advance(5.0)
    app.fire_timer()
    assert app.timers == []
    assert app.overlay.last("elapsed") == ("elapsed", 0.0)


def test_recording_cap_finalizes_and_explains_itself(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    app.clock.advance(MAX_RECORDING_SECONDS)
    app.fire_timer()

    assert app.state is State.PROCESSING
    assert app.live.handle.finish_calls == 1
    assert app.timers == []

    app.live.handle.deliver(text="a very long monologue")
    assert app.paste.pasted == ["a very long monologue"]
    assert app.overlay.last("notice") == ("notice", MSG_CAPPED)
    assert app.state is State.IDLE


# --------------------------------------------------------------------------
# Misc
# --------------------------------------------------------------------------


def test_shutdown_aborts_a_running_session(app):
    app.coordinator.handle_intent(Intent.BEGIN)
    handle = app.live.handle

    app.coordinator.shutdown()

    assert handle.aborted is True
    assert app.audio.stops == 1
    assert app.state is State.IDLE


def test_hotkey_display_feeds_the_idle_status_line(app):
    app.coordinator.set_hotkey_display("⌃⇧Space")
    assert app.status.text == "Ready — tap ⌃⇧Space to talk"


def test_entry_points_hop_to_main(tmp_path):
    """Every off-main entry point goes through `call_on_main`, not directly."""
    app = Harness(tmp_path)
    hops = []
    app.coordinator._call_on_main = lambda fn, *args: hops.append(fn.__name__)

    app.coordinator.handle_intent(Intent.BEGIN)
    app.coordinator.begin()
    app.coordinator.finalize()
    app.coordinator.cancel()
    app.coordinator.recall()
    app.coordinator.paste_recall()
    app.coordinator.toggle_dictation()
    app.coordinator.paste_last()
    app.coordinator.paste_text("x")

    assert hops == [
        "_dispatch",
        "_begin",
        "_finalize",
        "_cancel",
        "_recall",
        "_paste_recall",
        "_toggle_dictation",
        "_paste_last",
        "_paste_text",
    ]
    assert app.state is State.IDLE  # nothing ran: the hop swallowed it
