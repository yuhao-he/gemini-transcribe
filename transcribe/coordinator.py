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

Stale callbacks are the other hazard. A session that the user cancelled can
still deliver a partial or a final seconds later; every callback captures the
`_Session` token it was created for and returns immediately unless that token
is still the current one, which is the handle-identity check PLAN.md §10 asks
for (the token owns the handle 1:1 and exists before `start_session` returns,
which a bare handle reference cannot).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from transcribe import config
from transcribe.hotkey import Intent

log = logging.getLogger("transcribe.coordinator")

__all__ = ["State", "DictationCoordinator", "MAX_RECORDING_SECONDS"]

#: PLAN.md §10: the Live session has its own cap, so stop before it does.
MAX_RECORDING_SECONDS = 600.0

#: How often the elapsed readout ticks while listening.
ELAPSED_INTERVAL = 1.0

# Menu/overlay copy, in one place so main.py and the tests agree.
MSG_NO_API_KEY = "Add your Gemini API key in Settings"
MSG_NO_HISTORY = "No transcript yet"
MSG_COPIED = "Copied — press ⌘V to paste"
MSG_CAPPED = "Stopped at 10 minutes"
STATUS_LISTENING = "Listening…"
STATUS_PROCESSING = "Processing…"


class State(str, Enum):
    """PLAN.md §10. `INSERTING` is transient: it spans one `paste()` call."""

    IDLE = "idle"
    LISTENING = "listening"
    PROCESSING = "processing"
    INSERTING = "inserting"
    RECALL = "recall"


@dataclass
class _Session:
    """One dictation, from BEGIN to the final callback.

    Identity is the guard: a callback holding a token that is no longer
    `self._session` belongs to a session the user already abandoned.
    """

    generation: int
    handle: Any = None
    started_at: float = 0.0
    duration: float = 0.0
    #: Set when the 10-minute cap, rather than the user, ended the recording.
    capped: bool = False
    partials: list[str] = field(default_factory=list)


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
        self._api_key = api_key
        self._hotkey_display = hotkey_display
        self._call_on_main = call_on_main or _default_call_on_main
        self._call_later = call_later or _default_call_later
        self._clock = clock

        self._state = State.IDLE
        self._session: _Session | None = None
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

    def start(self) -> None:
        """Publish the opening status line once the app is up."""
        self._call_on_main(self._publish_idle_status)

    def shutdown(self) -> None:
        """Tear down any running session. Main thread, on quit."""
        self._shutting_down = True
        self._teardown_session(silent=True)

    # -- dispatch -----------------------------------------------------------

    def _dispatch(self, intent: Intent) -> None:
        if intent is Intent.BEGIN:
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
        if self._state is not State.IDLE:
            # A second BEGIN with a session already running: the grammar can
            # only produce this if an intent was dropped, and starting a
            # second socket would orphan the first one's audio.
            log.debug("ignoring BEGIN in state %s", self._state)
            return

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
            self._session = None
            self._refuse(f"Couldn't connect — {exc}")
            return

        try:
            self._audio.start(session.handle.enqueue, self._level_offmain)
        except Exception as exc:  # AudioError and anything PortAudio throws
            log.exception("could not start the microphone")
            session.handle.abort()
            self._session = None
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
        start (PLAN.md §10.1).
        """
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
        # Returns once PortAudio has delivered its last block, so the tail of
        # the sentence is queued before `finish` sends activityEnd.
        try:
            self._audio.stop()
        except Exception:  # pragma: no cover - a dead device must not lose the take
            log.exception("stopping audio failed")
        session.duration = max(0.0, self._clock() - session.started_at)

        self._state = State.PROCESSING
        self._overlay.show_processing()
        self._set_status("processing", STATUS_PROCESSING, dictating=False)
        session.handle.finish(
            lambda text, error: self._on_done_offmain(session, text, error)
        )

    # -- callbacks from other threads ---------------------------------------

    def _level_offmain(self, level: float) -> None:
        """PortAudio's thread, 25 Hz."""
        self._call_on_main(self._on_level, level)

    def _on_level(self, level: float) -> None:
        if self._state in (State.LISTENING, State.PROCESSING):
            self._overlay.update_level(level)

    def _on_partial_offmain(self, session: _Session, text: str) -> None:
        """The asyncio thread."""
        self._call_on_main(self._on_partial, session, text)

    def _on_partial(self, session: _Session, text: str) -> None:
        if session is not self._session:
            return  # a cancelled session still draining
        if self._state not in (State.LISTENING, State.PROCESSING):
            return
        session.partials.append(text)
        self._overlay.update_partial(text)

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
        self._overlay.show_error(f"Couldn't transcribe — {message}")
        self._publish_idle_status()

    def _on_done_offmain(self, session: _Session, text: str | None, error: str | None) -> None:
        """The asyncio thread, from `LiveHandle.finish`."""
        self._call_on_main(self._on_done, session, text, error)

    def _on_done(self, session: _Session, text: str | None, error: str | None) -> None:
        if session is not self._session:
            return  # aborted: the transcript is not wanted
        if self._state is not State.PROCESSING:
            return
        self._session = None
        self._cancel_elapsed()

        cleaned = (text or "").strip()
        if error or not cleaned:
            reason = error or "nothing was said"
            self._finish_session()
            self._overlay.show_error(f"Couldn't transcribe — {reason}")
            return

        self._overlay.show_final(cleaned)
        try:
            self._history.append(cleaned, session.duration)
        except Exception:  # pragma: no cover - a full disk must not eat the paste
            log.exception("could not append to history")
        self._last_text = cleaned

        self._state = State.INSERTING
        pasted = self._insert(cleaned)
        self._finish_session()
        if not pasted:
            # `_insert` already put "Copied — press ⌘V" up, which is the more
            # actionable message; leave it.
            return
        if session.capped:
            # PLAN.md §10: say why the recording stopped. Shown after the
            # insertion so it is the message left on screen — a notice fired
            # at the 10-minute mark would be painted over by `show_processing`
            # in the same run-loop turn.
            self._overlay.show_notice(MSG_CAPPED)
        else:
            self._overlay.show_success()

    def _finish_session(self) -> None:
        """Back to rest after a dictation ran to completion."""
        self._session = None
        self._state = State.IDLE
        self._engine.set_session_active(False)
        self._publish_idle_status()

    # -- insertion ----------------------------------------------------------

    def _insert(self, text: str) -> bool:
        """Paste, falling back to the clipboard. Returns True if ⌘V was sent."""
        if not text:
            return False
        try:
            pasted = bool(self._paste.paste(text))
        except Exception:  # pragma: no cover - defensive
            log.exception("paste failed")
            pasted = False
        if pasted:
            return True
        try:
            self._paste.copy_only(text)
        except Exception:  # pragma: no cover
            log.exception("copy_only failed")
        self._overlay.show_notice(MSG_COPIED)
        return False

    # -- CANCEL -------------------------------------------------------------

    def _cancel(self, silent: bool) -> None:
        if self._state is State.IDLE:
            return  # Esc in IDLE never reaches us, but menus might
        self._teardown_session(silent=silent)
        self._publish_idle_status()

    def _teardown_session(self, *, silent: bool) -> None:
        """Abort everything in flight and return to IDLE. Pastes nothing."""
        self._cancel_elapsed()
        session, self._session = self._session, None
        self._recall_text = ""
        if session is not None and session.handle is not None:
            try:
                session.handle.abort()
            except Exception:  # pragma: no cover - the mic must still be freed
                log.exception("aborting the live session failed")
        try:
            self._audio.stop()
        except Exception:  # pragma: no cover
            log.exception("stopping audio failed")
        self._state = State.IDLE
        self._overlay.hide(animated=not silent)
        self._engine.set_session_active(False)

    # -- RECALL -------------------------------------------------------------

    def _recall(self) -> None:
        # The grammar emits CANCEL immediately before RECALL, so we are
        # normally IDLE here; be tolerant if that CANCEL was lost.
        if self._state not in (State.IDLE, State.RECALL):
            self._teardown_session(silent=True)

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
        if pasted:
            self._overlay.show_success()

    # -- menu commands ------------------------------------------------------

    def _toggle_dictation(self) -> None:
        if self._state is State.LISTENING:
            self._finalize()
        elif self._state is State.IDLE:
            self._begin()
        else:
            log.debug("ignoring toggle in state %s", self._state)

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
        if pasted:
            self._overlay.show_success()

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
        if elapsed >= MAX_RECORDING_SECONDS:
            log.info("recording cap reached — finalising")
            session.capped = True
            self._finalize()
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
