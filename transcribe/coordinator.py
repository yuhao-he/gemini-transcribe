"""The state machine that turns intents into dictations (PLAN.md §10).

Everything else in this package is a device: a socket, a microphone, an event
tap, a pill. This module is the only place that knows the *order* they run in,
and it is deliberately a plain Python class — no AppKit base class, no
globals — so the whole contract can be driven by `tests/test_coordinator.py`
with fakes.

Threading is the reason most of this file exists:

  * intents arrive on the **event-tap thread**,
  * `on_partial` / the `finish` callback arrive on the **asyncio thread**,
  * audio levels arrive on **PortAudio's thread**,
  * menus and the overlay are **main-thread only**.

So every public entry point hops to the main thread through `call_on_main`
(`AppHelper.callAfter` in the app, a straight call in tests) and then runs a
private `_`-prefixed method that may assume it is on main. The hop is also
what serialises the state machine: because every transition runs on the same
run loop, no transition can interleave with another.

Dictations overlap. The transcript arrives a moment after the user stops, or
seconds after on a bad connection, and people do not wait for it before they
start the next sentence. So the microphone and the pill always belong to the
newest dictation (`_session`), while the ones already ended wait in `_pending`
and are inserted as they complete, strictly in the order they were spoken. A
tap of the key therefore always does something: it stops the dictation that is
listening, or else it starts one.

A dictation can also carry *attachments*. Clicking the pill offers a
screenshot or a screen recording of an area the user drags out; each finished
capture becomes a chip on the pill, and FINALIZE pastes the transcript and
then the captures as files. A recording changes one rule on purpose: while it
is rolling, Esc is not ours. The user is demonstrating some other tool and
that tool's Esc must not throw the take away, so the tap lets it through and
the only ways to stop are the pill, the menu bar, or finishing the dictation.

Stale callbacks are the other hazard. A session that the user cancelled can
still deliver a partial or a final seconds later; every callback captures the
`_Session` token it was created for and returns immediately unless that token
is still on the pill or in the queue, which is the handle-identity check
PLAN.md §10 asks for (the token owns the handle 1:1 and exists before
`start_session` returns, which a bare handle reference cannot).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from transcribe import config
from transcribe.audio import SpeechOnset
from transcribe.hotkey import ESC_CANCELS, ESC_HOOKED, ESC_PASSES_THROUGH, Intent
from transcribe.pill_layout import format_clock

log = logging.getLogger("transcribe.coordinator")

__all__ = ["State", "CapturePhase", "DictationCoordinator", "MAX_RECORDING_SECONDS"]

#: PLAN.md §10: the Live session has its own cap, so stop before it does.
MAX_RECORDING_SECONDS = 600.0

#: How often the elapsed readout ticks while listening.
ELAPSED_INTERVAL = 1.0

# Menu/overlay copy, in one place so main.py and the tests agree.
MSG_NO_API_KEY = "Add your Gemini API key in Settings"
MSG_NO_HISTORY = "No transcript yet"
MSG_COPIED = "Copied — press ⌘V to paste"
MSG_CAPPED = "Stopped at 10 minutes"
MSG_SCREEN_PERMISSION = "Allow Screen Recording in System Settings, then relaunch"
MSG_NOTHING_SAID = "nothing was said"
MSG_EARLIER_FAILED = "Last dictation wasn't transcribed"
STATUS_LISTENING = "Listening…"
STATUS_PROCESSING = "Processing…"
STATUS_RECORDING = "Recording the screen…"

#: How long a capture problem stays in the pill before the transcript returns.
HINT_SECONDS = 4.0

SCREENSHOT = "screenshot"
VIDEO = "video"
CHIP_LABEL_SCREENSHOT = "Screenshot"


class CapturePhase(str, Enum):
    """Where the session's one capture-in-progress is. `NONE` = free to start."""

    NONE = "none"
    SELECTING = "selecting"      # the area selector is up
    SHOOTING = "shooting"        # a still has been requested
    STARTING = "starting"        # a recording has been requested
    RECORDING = "recording"      # frames are being written
    STOPPING = "stopping"        # waiting for the movie file to be finalised


class State(str, Enum):
    """PLAN.md §10: what the pill is showing.

    `PROCESSING` does not keep the next dictation waiting. `INSERTING` is
    transient: it spans one `paste()` call.
    """

    IDLE = "idle"
    LISTENING = "listening"
    PROCESSING = "processing"
    INSERTING = "inserting"
    RECALL = "recall"


@dataclass(eq=False)
class _Session:
    """One dictation, from BEGIN until its text has landed.

    Identity is the guard: a callback holding a token that is neither
    `self._session` nor in `self._pending` belongs to a session the user
    already abandoned.
    """

    generation: int
    handle: Any = None
    started_at: float = 0.0
    duration: float = 0.0
    #: Set when the 10-minute cap, rather than the user, ended the recording.
    capped: bool = False
    partials: list[str] = field(default_factory=list)
    #: The user has said something: the pill no longer follows the pointer.
    spoke: bool = False
    onset: SpeechOnset = field(default_factory=SpeechOnset)
    #: Finished captures, in the order they were taken: `(id, Capture)`.
    attachments: list[tuple[int, Any]] = field(default_factory=list)
    capture_phase: CapturePhase = CapturePhase.NONE
    recording_started_at: float = 0.0
    #: The transcript once it is back: `(text, error)`. Insertion also waits
    #: for a capture that is still being written, and for earlier dictations.
    result: tuple[str | None, str | None] | None = None


def _default_call_on_main(function: Callable[..., None], *args: Any) -> None:
    from PyObjCTools import AppHelper  # noqa: PLC0415 - lazy so pytest needs no AppKit

    AppHelper.callAfter(function, *args)


def _default_call_later(delay: float, function: Callable[[], None]) -> None:
    from PyObjCTools import AppHelper  # noqa: PLC0415

    AppHelper.callLater(delay, function)


class DictationCoordinator:
    """Wires the hotkey grammar, the live socket, the mic, the pill and paste.

    Collaborators are injected; the defaults are only the two main-thread
    hops, so a test can construct this with fakes and no AppKit at all.
    """

    def __init__(
        self,
        *,
        live,
        audio,
        engine,
        paste,
        history,
        overlay,
        status=None,
        settings_window=None,
        capture=None,
        selector=None,
        pointer=None,
        region_frame=None,
        api_key: Callable[[], str | None] = config.api_key,
        hotkey_display: str = "",
        call_on_main: Callable[..., None] | None = None,
        call_later: Callable[[float, Callable[[], None]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._live = live
        self._audio = audio
        self._engine = engine
        self._paste = paste
        self._history = history
        self._overlay = overlay
        self._status = status
        self._settings_window = settings_window
        #: The capture devices are optional as a set: without `capture` and
        #: `selector` the pill's chips simply do nothing.
        self._capture = capture
        self._selector = selector
        self._pointer = pointer
        self._region_frame = region_frame
        self._attachment_ids = 0
        self._api_key = api_key
        self._hotkey_display = hotkey_display
        self._call_on_main = call_on_main or _default_call_on_main
        self._call_later = call_later or _default_call_later
        self._clock = clock

        self._state = State.IDLE
        #: The dictation on the pill: listening, or the last one to end.
        self._session: _Session | None = None
        #: Ended dictations whose text has not landed yet, oldest first.
        self._pending: list[_Session] = []
        self._generation = 0
        #: Bumped whenever the elapsed timer must stop; a tick whose token is
        #: stale returns without re-arming (`callLater` cannot be cancelled).
        self._timer_generation = 0
        self._recall_text = ""
        self._last_text = ""
        self._shutting_down = False

    # -- introspection (tests and the menu) --------------------------------

    @property
    def state(self) -> State:
        return self._state

    @property
    def last_text(self) -> str:
        return self._last_text

    @property
    def capture_phase(self) -> CapturePhase:
        session = self._session
        return session.capture_phase if session is not None else CapturePhase.NONE

    @property
    def attachments(self) -> list[Any]:
        """The current session's finished captures. For tests and the menu."""
        session = self._session
        return [capture for _, capture in session.attachments] if session is not None else []

    @property
    def session_handle(self) -> Any:
        """The live handle of the running session, or None. For tests."""
        return self._session.handle if self._session is not None else None

    def set_hotkey_display(self, display: str) -> None:
        """Keep the idle status line in step with a re-recorded shortcut."""
        self._hotkey_display = display or ""
        if self._state is State.IDLE:
            self._publish_idle_status()

    def refresh_status(self) -> None:
        """Re-publish the idle status line (the API key or hotkey changed)."""
        if self._state is State.IDLE:
            self._call_on_main(self._publish_idle_status)

    # -- entry points: every one of these may be called off the main thread -

    def handle_intent(self, intent: Intent) -> None:
        """The engine's intent callback. **Runs on the event-tap thread.**"""
        self._call_on_main(self._dispatch, intent)

    def begin(self) -> None:
        self._call_on_main(self._begin)

    def finalize(self) -> None:
        self._call_on_main(self._finalize)

    def cancel(self) -> None:
        self._call_on_main(self._cancel, False)

    def recall(self) -> None:
        self._call_on_main(self._recall)

    def paste_recall(self) -> None:
        self._call_on_main(self._paste_recall)

    def toggle_dictation(self) -> None:
        """Menu "Start/Stop Dictation"."""
        self._call_on_main(self._toggle_dictation)

    def paste_last(self) -> None:
        """Menu "Paste Last Transcript"."""
        self._call_on_main(self._paste_last)

    def paste_text(self, text: str) -> None:
        """The History table's "Paste" button."""
        self._call_on_main(self._paste_text, text)

    def capture_option(self, kind: str) -> None:
        """The pill's "Screenshot" / "Record" chip."""
        self._call_on_main(self._capture_option, kind)

    def stop_recording(self) -> None:
        """The pill's stop button, or the menu bar's."""
        self._call_on_main(self._stop_recording)

    def remove_attachment(self, attachment_id: int) -> None:
        """The × on a capture's chip."""
        self._call_on_main(self._remove_attachment, attachment_id)

    def start(self) -> None:
        """Publish the opening status line once the app is up."""
        self._call_on_main(self._publish_idle_status)

    def shutdown(self) -> None:
        """Tear down every running session. Main thread, on quit."""
        self._shutting_down = True
        pending, self._pending = self._pending, []
        for session in pending:
            self._abandon(session)
        self._teardown_session(silent=True)

    # -- dispatch -----------------------------------------------------------

    def _dispatch(self, intent: Intent) -> None:
        if intent is Intent.BEGIN:
            if self._state is State.LISTENING:
                # The grammar lost track of this one. What the user did is tap
                # the key while the pill was listening, and that means stop.
                self._end_without_key()
            else:
                self._begin()
        elif intent is Intent.FINALIZE:
            self._finalize()
        elif intent is Intent.CANCEL:
            self._cancel(False)
        elif intent is Intent.ABORT_ACCIDENTAL:
            # Same teardown, no animation: the user was chording, not dictating.
            self._cancel(True)
        elif intent is Intent.RECALL:
            self._recall()
        elif intent is Intent.PASTE_RECALL:
            self._paste_recall()
        else:  # pragma: no cover - the enum is closed
            log.warning("unknown intent %r", intent)

    # -- BEGIN --------------------------------------------------------------

    def _begin(self) -> None:
        if self._state in (State.LISTENING, State.INSERTING):
            # Already listening: a second socket would orphan the first one's
            # audio.
            log.debug("ignoring BEGIN in state %s", self._state)
            return
        # PROCESSING is no reason to wait. The dictation being transcribed is
        # done with the microphone and is safe in `_pending`; it only gives up
        # the pill. RECALL gives it up too: its offer is off the table.
        self._recall_text = ""

        key = self._api_key()
        if not key:
            self._refuse(MSG_NO_API_KEY)
            return

        self._generation += 1
        session = _Session(generation=self._generation)
        # Published before `start_session` so the callbacks it may fire
        # immediately (a refused handshake) are not seen as stale.
        self._session = session

        try:
            session.handle = self._live.start_session(
                key,
                lambda text: self._on_partial_offmain(session, text),
                lambda message: self._on_live_error_offmain(session, message),
            )
        except Exception as exc:
            log.exception("could not start the live session")
            self._refuse(f"Couldn't connect — {exc}")
            return

        try:
            self._audio.start(
                session.handle.enqueue, lambda level: self._level_offmain(session, level)
            )
        except Exception as exc:  # AudioError and anything PortAudio throws
            log.exception("could not start the microphone")
            session.handle.abort()
            self._refuse(str(exc))
            return

        session.started_at = self._clock()
        self._state = State.LISTENING
        self._overlay.show_listening()
        self._overlay.update_elapsed(0.0)
        self._set_status("listening", STATUS_LISTENING, dictating=True)
        self._engine.set_session_active(True)
        self._arm_elapsed(session)

    def _refuse(self, message: str) -> None:
        """BEGIN could not proceed: show why and snap the grammar back to idle.

        Without the `reset()` the grammar would sit in `recording` and the
        user's next tap would read as FINALIZE — one dead tap for every failed
        start (PLAN.md §10.1). An earlier dictation still being transcribed is
        not affected: it lands without the pill, which has this to say.
        """
        self._session = None
        self._overlay.show_error(message)
        self._engine.reset()
        self._state = State.IDLE
        self._engine.set_session_active(False)
        self._publish_idle_status()

    # -- FINALIZE -----------------------------------------------------------

    def _finalize(self) -> None:
        if self._state is not State.LISTENING:
            # FINALIZE from IDLE/PROCESSING/INSERTING/RECALL is a stale or
            # duplicated intent; there is nothing to finish.
            log.debug("ignoring FINALIZE in state %s", self._state)
            return
        session = self._session
        if session is None or session.handle is None:  # pragma: no cover - defensive
            self._cancel(True)
            return

        self._cancel_elapsed()
        self._wind_down_capture(session)
        # Returns once PortAudio has delivered its last block, so the tail of
        # the sentence is queued before `finish` sends activityEnd.
        try:
            self._audio.stop()
        except Exception:  # pragma: no cover - a dead device must not lose the take
            log.exception("stopping audio failed")
        session.duration = max(0.0, self._clock() - session.started_at)

        self._pending.append(session)
        self._state = State.PROCESSING
        self._overlay.show_processing()
        self._set_status("processing", STATUS_PROCESSING, dictating=False)
        session.handle.finish(
            lambda text, error: self._on_done_offmain(session, text, error)
        )
        # An earlier one may have been waiting for this one's recording to end.
        self._insert_ready()

    def _end_without_key(self) -> None:
        """FINALIZE that the grammar did not ask for: the menu, the cap.

        It still thinks it is recording, and would spend the user's next tap on
        stopping a dictation that is already over.
        """
        self._finalize()
        self._engine.reset()

    # -- callbacks from other threads ---------------------------------------

    def _is_wanted(self, session: _Session) -> bool:
        """False once the user has cancelled it (or it has already landed)."""
        return session is self._session or session in self._pending

    def _level_offmain(self, session: _Session, level: float) -> None:
        """PortAudio's thread, 25 Hz."""
        self._call_on_main(self._on_level, session, level)

    def _on_level(self, session: _Session, level: float) -> None:
        if session is not self._session:
            return  # the last blocks of the dictation before this one
        if self._state in (State.LISTENING, State.PROCESSING):
            self._overlay.update_level(level)
        if not session.spoke and session.onset.feed(level):
            self._on_speech(session)

    def _on_speech(self, session: _Session) -> None:
        """The first sound of a dictation, or its first words.

        From here on the user reads along, or points at what they are talking
        about, and neither works with the pill in tow. It holds still until the
        next dictation; it can still be clicked and dragged.
        """
        if session.spoke:
            return
        session.spoke = True
        if session is self._session:
            self._overlay.hold_still()

    def _on_partial_offmain(self, session: _Session, text: str) -> None:
        """The asyncio thread."""
        self._call_on_main(self._on_partial, session, text)

    def _on_partial(self, session: _Session, text: str) -> None:
        if not self._is_wanted(session):
            return  # a cancelled session still draining
        session.partials.append(text)
        if session is self._session:
            self._overlay.update_partial(text)
        if text.strip():
            self._on_speech(session)  # said too softly for the level to show it

    def _on_live_error_offmain(self, session: _Session, message: str) -> None:
        """The asyncio thread. Only fatal start failures reach this."""
        self._call_on_main(self._on_live_error, session, message)

    def _on_live_error(self, session: _Session, message: str) -> None:
        if session is not self._session:
            return
        if self._state is not State.LISTENING:
            # In PROCESSING the pending `finish` will report the same failure
            # with a better message; let it.
            return
        log.warning("live session failed while listening: %s", message)
        self._teardown_session(silent=True)
        self._engine.reset()  # the key did not end it; see `_end_without_key`
        self._overlay.show_error(f"Couldn't transcribe — {message}")
        self._publish_idle_status()
        self._insert_ready()

    def _on_done_offmain(self, session: _Session, text: str | None, error: str | None) -> None:
        """The asyncio thread, from `LiveHandle.finish`."""
        self._call_on_main(self._on_done, session, text, error)

    def _on_done(self, session: _Session, text: str | None, error: str | None) -> None:
        if session not in self._pending:
            return  # aborted: the transcript is not wanted
        session.result = (text, error)
        self._insert_ready()

    # -- landing ------------------------------------------------------------

    def _insert_ready(self) -> None:
        """Insert the ended dictations that are complete, in the order spoken.

        Called whenever something they might be waiting for has happened. A
        dictation that overtakes an earlier one waits for it: sentences landing
        out of order would have to be untangled by hand.
        """
        while self._pending:
            session = self._pending[0]
            if session.result is None or session.capture_phase is not CapturePhase.NONE:
                # Still being transcribed, or a recording is still being
                # written; pasting now would leave it out.
                return
            if self.capture_phase in (CapturePhase.STARTING, CapturePhase.RECORDING):
                # The next dictation is already recording the screen. A ⌘V now
                # would go to the app being demonstrated, and into the video.
                return
            del self._pending[0]
            self._complete(session, *session.result)

    def _complete(self, session: _Session, text: str | None, error: str | None) -> None:
        """Transcript and captures are both in hand: insert them.

        The pill reports the outcome only if this dictation still has it. If a
        newer one does, the text appearing at the cursor says it landed, and
        only a problem is worth a word.
        """
        on_pill = session is self._session
        cleaned = (text or "").strip()
        files = [capture.path for _, capture in session.attachments]

        if cleaned:
            if on_pill:
                self._overlay.show_final(cleaned)
            try:
                self._history.append(cleaned, session.duration)
            except Exception:  # pragma: no cover - a full disk must not eat the paste
                log.exception("could not append to history")
            self._last_text = cleaned

        pasted = False
        if cleaned or files:
            if on_pill:
                self._state = State.INSERTING
            pasted = self._insert(cleaned, files)

        if not on_pill:
            if error and not cleaned:
                log.warning("an earlier dictation was not transcribed: %s", error)
                self._report_earlier(MSG_EARLIER_FAILED, self._overlay.show_error)
            elif (cleaned or files) and not pasted:
                self._report_earlier(MSG_COPIED, self._overlay.show_notice)
            elif session.capped:
                self._report_earlier(MSG_CAPPED, self._overlay.show_notice)
            return

        self._finish_session()
        if not cleaned and not files:
            self._overlay.show_error(f"Couldn't transcribe — {error or MSG_NOTHING_SAID}")
        elif not pasted:
            self._overlay.show_notice(MSG_COPIED)
        elif not cleaned and error:
            # The captures went in; the words did not. Say so rather than
            # showing a checkmark over half a result.
            self._overlay.show_error(f"Captures attached — couldn't transcribe: {error}")
        elif session.capped:
            # PLAN.md §10: say why the recording stopped. Shown after the
            # insertion so it is the message left on screen — a notice fired
            # at the 10-minute mark would be painted over by `show_processing`
            # in the same run-loop turn.
            self._overlay.show_notice(MSG_CAPPED)
        else:
            self._overlay.show_success()

    def _report_earlier(self, message: str, show: Callable[[str], None]) -> None:
        """An earlier dictation has news and a newer one has the pill."""
        if self._state is State.LISTENING:
            # Someone is talking: say it beside the waveform, do not take over.
            self._overlay.show_hint(message, HINT_SECONDS)
            return
        # The pill was only saying "processing", and this matters more. The
        # newer dictation still lands, without the pill.
        self._finish_session()
        show(message)

    def _finish_session(self) -> None:
        """Back to rest after a dictation ran to completion."""
        self._session = None
        self._state = State.IDLE
        self._engine.set_session_active(False)
        self._clear_capture_chrome()
        self._publish_idle_status()

    # -- insertion ----------------------------------------------------------

    def _insert(self, text: str, files: list[Any] | None = None) -> bool:
        """Paste, falling back to the clipboard. Returns True if ⌘V was sent.

        False means the content is on the clipboard instead, and the caller
        says so (`MSG_COPIED`). `files` are the session's captures; they follow
        the text as a second paste (see `paste.py`).
        """
        files = list(files or [])
        if not text and not files:
            return False
        try:
            if files:
                pasted = bool(self._paste.paste(text, files))
            else:
                pasted = bool(self._paste.paste(text))
        except Exception:  # pragma: no cover - defensive
            log.exception("paste failed")
            pasted = False
        if pasted:
            return True
        try:
            if files:
                self._paste.copy_only(text, files)
            else:
                self._paste.copy_only(text)
        except Exception:  # pragma: no cover
            log.exception("copy_only failed")
        return False

    # -- CANCEL -------------------------------------------------------------

    def _cancel(self, silent: bool) -> None:
        """Esc, a double tap, or a chord: drop what the pill is showing.

        While listening that is only the dictation being spoken — the user
        ended the earlier ones on purpose, so they still land. While processing
        it is every transcript on its way: the user asked to get out.
        """
        if self._state is State.IDLE:
            return  # Esc in IDLE never reaches us, but menus might
        was_listening = self._state is State.LISTENING
        self._abort_current()
        if was_listening and self._pending:
            self._show_pending()
        else:
            self._overlay.hide(animated=not silent)
            self._publish_idle_status()
        self._insert_ready()

    def _show_pending(self) -> None:
        """The newer dictation is gone: the pill goes back to the one before."""
        session = self._pending[-1]
        self._session = session
        self._state = State.PROCESSING
        self._overlay.show_listening()  # a clean pill: no words or chips left over
        self._overlay.show_processing()
        if session.partials:
            self._overlay.update_partial(session.partials[-1])
        if session.spoke:
            self._overlay.hold_still()
        self._set_status("processing", STATUS_PROCESSING, dictating=False)
        self._engine.set_session_active(True)

    def _teardown_session(self, *, silent: bool) -> None:
        """Abort what the pill is showing and put it away. Pastes nothing."""
        self._abort_current()
        self._overlay.hide(animated=not silent)

    def _abort_current(self) -> None:
        """Abort what the pill is showing, leaving the pill itself to the caller."""
        self._cancel_elapsed()
        doomed: list[_Session] = []
        if self._state is State.PROCESSING:
            doomed, self._pending = self._pending, []
        elif self._session is not None:
            doomed = [self._session]
        self._session = None
        self._recall_text = ""
        for session in doomed:
            self._abandon(session)
        try:
            self._audio.stop()
        except Exception:  # pragma: no cover
            log.exception("stopping audio failed")
        self._state = State.IDLE
        self._engine.set_session_active(False)

    def _abandon(self, session: _Session) -> None:
        """Close one dictation's socket and delete its captures.

        The caller has already let go of the session, so every callback still
        in flight finds it unwanted.
        """
        self._abandon_capture(session)
        if session.handle is None:
            return
        try:
            session.handle.abort()
        except Exception:  # pragma: no cover - the mic must still be freed
            log.exception("aborting the live session failed")

    # -- captures -----------------------------------------------------------

    def _capture_option(self, kind: str) -> None:
        """A capture chip was clicked: ask for an area."""
        session = self._session
        if self._capture is None or self._selector is None:
            return
        if self._state is not State.LISTENING or session is None:
            return
        if session.capture_phase is not CapturePhase.NONE:
            log.debug("ignoring capture option in phase %s", session.capture_phase)
            return
        if kind not in (SCREENSHOT, VIDEO):
            return
        try:
            allowed = bool(self._capture.allowed())
        except Exception:  # pragma: no cover - defensive
            allowed = True
        if not allowed:
            # The system prompt appears once per app; after that the user has
            # to visit Settings, so say where.
            self._capture.request_access()
            self._overlay.show_hint(MSG_SCREEN_PERMISSION, HINT_SECONDS)
            return

        session.capture_phase = CapturePhase.SELECTING
        self._overlay.set_capturing(True)
        # A window that never becomes key sees no Esc, so the tap delivers it.
        self._engine.set_escape_policy(
            ESC_HOOKED, lambda: self._call_on_main(self._cancel_selection, session)
        )
        self._selector.begin(lambda rect: self._on_area(session, kind, rect))

    def _cancel_selection(self, session: _Session) -> None:
        """Esc while selecting: back to listening, the dictation carries on."""
        if session is not self._session or session.capture_phase is not CapturePhase.SELECTING:
            return
        self._selector.cancel()

    def _on_area(self, session: _Session, kind: str, rect: Any) -> None:
        """The selector finished; `rect` is None if it was cancelled."""
        if session is not self._session or session.capture_phase is not CapturePhase.SELECTING:
            return
        self._overlay.set_capturing(False)
        self._engine.set_escape_policy(ESC_CANCELS)
        if rect is None:
            session.capture_phase = CapturePhase.NONE
            return

        exclude = list(self._overlay.window_numbers())
        if kind == SCREENSHOT:
            session.capture_phase = CapturePhase.SHOOTING
            self._capture.screenshot(
                rect, exclude, lambda capture, error: self._on_screenshot(session, capture, error)
            )
            return

        session.capture_phase = CapturePhase.STARTING
        # From here Esc belongs to whatever the user is demonstrating.
        self._engine.set_escape_policy(ESC_PASSES_THROUGH)
        self._overlay.dock_outside(rect)
        if self._region_frame is not None:
            self._region_frame.show(rect)
            exclude.extend(self._region_frame.window_numbers())
        if self._pointer is not None:
            self._pointer.start((rect[0] + rect[2] / 2.0, rect[1] + rect[3] / 2.0))
        self._capture.start_recording(
            rect, exclude, lambda error: self._on_recording_started(session, error)
        )

    def _on_screenshot(self, session: _Session, capture: Any, error: str | None) -> None:
        if not self._is_wanted(session):
            _discard(capture)
            return
        session.capture_phase = CapturePhase.NONE
        if capture is None:
            self._capture_failed(f"Screenshot failed — {error or 'unknown error'}")
        else:
            self._attach(session, capture, CHIP_LABEL_SCREENSHOT)
        self._insert_ready()

    def _on_recording_started(self, session: _Session, error: str | None) -> None:
        if not self._is_wanted(session):
            if error is None:
                self._capture.discard_recording()
            return
        ended = session in self._pending
        if error is not None:
            session.capture_phase = CapturePhase.NONE
            if not ended:
                self._clear_capture_chrome()
            self._capture_failed(f"Recording failed — {error}")
            self._insert_ready()
            return
        session.capture_phase = CapturePhase.RECORDING
        session.recording_started_at = self._clock()
        if ended:
            # FINALIZE arrived while the stream was still starting.
            self._finish_recording(session)
            return
        self._overlay.set_recording(True)
        self._overlay.update_recording_elapsed(0.0)
        self._set_recording_status(True)
        self._set_status("listening", STATUS_RECORDING, dictating=True)

    def _stop_recording(self) -> None:
        """A stop button, on the pill or in the menu bar."""
        session = self._session
        if session is None or session.capture_phase is not CapturePhase.RECORDING:
            return
        self._clear_capture_chrome()
        if self._state is State.LISTENING:
            self._set_status("listening", STATUS_LISTENING, dictating=True)
        self._finish_recording(session)
        self._insert_ready()

    def _finish_recording(self, session: _Session) -> None:
        """Stop the stream; the file follows in `_on_recording_done`."""
        session.capture_phase = CapturePhase.STOPPING
        self._capture.stop_recording(
            lambda capture, error: self._on_recording_done(session, capture, error)
        )

    def _on_recording_done(self, session: _Session, capture: Any, error: str | None) -> None:
        if not self._is_wanted(session):
            _discard(capture)
            return
        session.capture_phase = CapturePhase.NONE
        if capture is None:
            self._capture_failed(f"Recording failed — {error or 'unknown error'}")
        else:
            self._attach(session, capture, format_clock(getattr(capture, "duration", 0.0)))
        self._insert_ready()

    def _attach(self, session: _Session, capture: Any, label: str) -> None:
        self._attachment_ids += 1
        attachment_id = self._attachment_ids
        session.attachments.append((attachment_id, capture))
        if session is self._session:
            self._overlay.add_attachment(attachment_id, capture.kind, label)

    def _remove_attachment(self, attachment_id: int) -> None:
        session = self._session
        if session is None or self._state is not State.LISTENING:
            return
        for index, (existing_id, capture) in enumerate(session.attachments):
            if existing_id == attachment_id:
                del session.attachments[index]
                _discard(capture)
                self._overlay.remove_attachment(attachment_id)
                return

    def _capture_failed(self, message: str) -> None:
        log.warning("%s", message)
        if self._state is State.LISTENING:
            self._overlay.show_hint(message, HINT_SECONDS)

    def _wind_down_capture(self, session: _Session) -> None:
        """FINALIZE: close the selector, stop the recording, keep the results.

        Everything on screen goes now, so that it is never still there when the
        next dictation starts. The files may follow later: STARTING is stopped
        in `_on_recording_started`, SHOOTING and STOPPING are already on their
        way, and `_insert_ready` waits for all three.
        """
        if session.capture_phase is CapturePhase.SELECTING and self._selector is not None:
            self._selector.cancel()
        elif session.capture_phase is CapturePhase.STARTING:
            self._clear_capture_chrome()
        elif session.capture_phase is CapturePhase.RECORDING:
            self._clear_capture_chrome()
            self._finish_recording(session)

    def _abandon_capture(self, session: _Session) -> None:
        """CANCEL: stop everything and delete what this session captured.

        Called once the session is no longer wanted, so every capture callback
        still in flight discards its own file.
        """
        phase, session.capture_phase = session.capture_phase, CapturePhase.NONE
        if phase is CapturePhase.SELECTING and self._selector is not None:
            try:
                self._selector.cancel()
            except Exception:  # pragma: no cover - teardown must finish
                log.exception("closing the area selector failed")
        if phase in (CapturePhase.STARTING, CapturePhase.RECORDING, CapturePhase.STOPPING):
            try:
                self._capture.discard_recording()
            except Exception:  # pragma: no cover
                log.exception("discarding the recording failed")
        self._clear_capture_chrome()
        for _, capture in session.attachments:
            _discard(capture)
        session.attachments = []

    def _clear_capture_chrome(self) -> None:
        """Pointer, frame, stop buttons and the Esc rule back to normal."""
        self._engine.set_escape_policy(ESC_CANCELS)
        for name, device, action in (
            ("pointer", self._pointer, "stop"),
            ("region frame", self._region_frame, "hide"),
        ):
            if device is None:
                continue
            try:
                getattr(device, action)()
            except Exception:  # pragma: no cover - the cursor must come back
                log.exception("could not reset the %s", name)
        if self._capture is not None:
            self._overlay.set_recording(False)
        self._set_recording_status(False)

    def _set_recording_status(self, recording: bool) -> None:
        if self._status is None:
            return
        try:
            self._status.set_recording(recording)
        except Exception:  # pragma: no cover - the menu bar must not break a capture
            log.exception("updating the recording status failed")

    # -- RECALL -------------------------------------------------------------

    def _recall(self) -> None:
        # The grammar emits CANCEL immediately before RECALL, so we are not
        # normally LISTENING here; be tolerant if that CANCEL was lost.
        if self._state is State.LISTENING:
            self._cancel(True)
        if self._pending:
            # The last transcript is the one still on its way, and it pastes
            # itself. Offering the one before it would only be confusing.
            log.debug("ignoring RECALL: the last dictation has not landed yet")
            self._engine.reset()
            return

        record = self._history.last()
        text = getattr(record, "text", "") if record is not None else ""
        if not text:
            self._state = State.IDLE
            self._overlay.show_notice(MSG_NO_HISTORY)
            self._publish_idle_status()
            return

        self._recall_text = text
        self._state = State.RECALL
        self._overlay.show_recall(text)
        self._publish_idle_status()

    def _paste_recall(self) -> None:
        if self._state is not State.RECALL:
            log.debug("ignoring PASTE_RECALL in state %s", self._state)
            return
        text, self._recall_text = self._recall_text, ""
        self._state = State.INSERTING
        self._overlay.hide()
        pasted = self._insert(text)
        self._state = State.IDLE
        self._engine.set_session_active(False)
        self._publish_idle_status()
        self._show_pasted(pasted)

    def _show_pasted(self, pasted: bool) -> None:
        if pasted:
            self._overlay.show_success()
        else:
            self._overlay.show_notice(MSG_COPIED)

    # -- menu commands ------------------------------------------------------

    def _toggle_dictation(self) -> None:
        if self._state is State.LISTENING:
            self._end_without_key()
            return
        self._begin()
        if self._state is State.LISTENING:
            # The grammar saw no key; tell it, or the tap meant to stop this
            # would be read as a start.
            self._engine.assume_recording()

    def _paste_last(self) -> None:
        if self._state is State.RECALL:
            self._paste_recall()
            return
        if self._state is not State.IDLE:
            return
        record = self._history.last()
        text = getattr(record, "text", "") if record is not None else ""
        if not text:
            self._overlay.show_notice(MSG_NO_HISTORY)
            return
        self._paste_text(text)

    def _paste_text(self, text: str) -> None:
        if self._state not in (State.IDLE, State.RECALL):
            return
        self._state = State.INSERTING
        pasted = self._insert(text)
        self._state = State.IDLE
        self._publish_idle_status()
        self._show_pasted(pasted)

    # -- the elapsed timer and the 10-minute cap ----------------------------

    def _arm_elapsed(self, session: _Session) -> None:
        self._timer_generation += 1
        token = self._timer_generation
        self._schedule_tick(session, token)

    def _schedule_tick(self, session: _Session, token: int) -> None:
        self._call_later(ELAPSED_INTERVAL, lambda: self._elapsed_tick(session, token))

    def _cancel_elapsed(self) -> None:
        """Invalidate any pending tick (the token check does the cancelling)."""
        self._timer_generation += 1

    def _elapsed_tick(self, session: _Session, token: int) -> None:
        """1 Hz while listening. Already on main: `call_later` schedules there."""
        if token != self._timer_generation:
            return  # cancelled by FINALIZE/CANCEL/teardown
        if self._state is not State.LISTENING or session is not self._session:
            return
        elapsed = self._clock() - session.started_at
        self._overlay.update_elapsed(elapsed)
        if session.capture_phase is CapturePhase.RECORDING:
            self._overlay.update_recording_elapsed(self._clock() - session.recording_started_at)
        if elapsed >= MAX_RECORDING_SECONDS:
            log.info("recording cap reached — finalising")
            session.capped = True
            self._end_without_key()
            return
        self._schedule_tick(session, token)

    # -- status line --------------------------------------------------------

    def _publish_idle_status(self) -> None:
        if self._status is None or self._shutting_down:
            return
        if not self._api_key():
            self._set_status("attention", MSG_NO_API_KEY, dictating=False)
            return
        display = self._hotkey_display or "your key"
        self._set_status("idle", f"Ready — tap {display} to talk", dictating=False)

    def _set_status(self, state: str, text: str, *, dictating: bool) -> None:
        if self._status is None:
            return
        try:
            self._status.set_state(state)
            self._status.set_status_text(text)
            self._status.set_dictating(dictating)
        except Exception:  # pragma: no cover - the menu bar must not break a dictation
            log.exception("updating the status item failed")


def _discard(capture: Any) -> None:
    """Delete a capture's file: its session was cancelled or the chip removed."""
    path = getattr(capture, "path", None)
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass
