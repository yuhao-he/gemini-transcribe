"""Global hotkey: spec, pure grammar, and the CGEventTap engine.

This module is what makes a *bare modifier* (Right ⌥, fn, …) usable as the
dictation key: `RegisterEventHotKey` and every high-level shortcut API refuse
bare modifiers, so the only way to see them is a session-level `CGEventTap`.

Ported from Jot:
  reference/jot/JotCore/Sources/HotkeyEngine/EventTapEngine.swift
  reference/jot/JotCore/Sources/HotkeyEngine/HotkeyKey.swift
  reference/jot/JotCore/Sources/HotkeyEngine/HotkeyProcessor.swift

The *grammar* here is NOT Jot's push-to-talk grammar. PLAN.md §3 specifies a
tap grammar (tap to start, tap to stop, double-tap to recall) and that spec
wins; only the plumbing — thread + CFRunLoop, device-specific modifier bits,
swallow rules, synthetic-event tag, self-healing — is ported.

Layering rule: everything above `EventTapEngine` is pure Python and imports
cleanly with no display, no Accessibility permission and no PyObjC. Quartz is
imported lazily inside `EventTapEngine` so `import transcribe.hotkey` is safe
in a test runner.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Literal

log = logging.getLogger("transcribe.hotkey")

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

#: Stamped into `kCGEventSourceUserData` on every CGEvent we synthesize (the
#: ⌘V in `paste.py`) so our own tap never feeds its own keystrokes back into
#: the grammar. Ported from Jot's `SyntheticEventTag.magic`; the value is
#: "TRNS" in ASCII. `paste.py` imports this constant from here.
SYNTHETIC_TAG = 0x54524E53

# CG virtual keycodes for the modifier keys (PLAN.md §3).
KEY_FN = 63
KEY_RIGHT_COMMAND = 54
KEY_RIGHT_OPTION = 61
KEY_RIGHT_CONTROL = 62
KEY_LEFT_COMMAND = 55
KEY_LEFT_OPTION = 58
KEY_LEFT_CONTROL = 59
KEY_LEFT_SHIFT = 56
KEY_RIGHT_SHIFT = 60

KEY_ESCAPE = 53

#: Device-*specific* modifier bits (the `NX_DEVICE*KEYMASK` family). The
#: generic masks (`kCGEventFlagMaskCommand` …) stay set while the opposite-side
#: twin is held, which makes a release of the configured side invisible — Jot's
#: audit L4. fn has no device bit and uses `kCGEventFlagMaskSecondaryFn`.
FLAG_SECONDARY_FN = 0x00800000  # kCGEventFlagMaskSecondaryFn

MODIFIER_FLAG_BY_KEYCODE: dict[int, int] = {
    KEY_FN: FLAG_SECONDARY_FN,
    KEY_RIGHT_COMMAND: 0x10,  # NX_DEVICERCMDKEYMASK
    KEY_RIGHT_OPTION: 0x40,  # NX_DEVICERALTKEYMASK
    KEY_RIGHT_CONTROL: 0x2000,  # NX_DEVICERCTLKEYMASK
    KEY_LEFT_COMMAND: 0x08,  # NX_DEVICELCMDKEYMASK
    KEY_LEFT_OPTION: 0x20,  # NX_DEVICELALTKEYMASK
    KEY_LEFT_CONTROL: 0x01,  # NX_DEVICELCTLKEYMASK
    KEY_LEFT_SHIFT: 0x02,  # NX_DEVICELSHIFTKEYMASK
    KEY_RIGHT_SHIFT: 0x04,  # NX_DEVICERSHIFTKEYMASK
}

# Device-independent flags, used for combo hotkeys. Everything outside this
# mask (caps lock, numeric pad, help, the fn bit, the device bits) is noise for
# comparison purposes and is masked away before matching.
FLAG_COMMAND = 0x00100000
FLAG_OPTION = 0x00080000
FLAG_CONTROL = 0x00040000
FLAG_SHIFT = 0x00020000
COMBO_FLAG_MASK = FLAG_COMMAND | FLAG_OPTION | FLAG_CONTROL | FLAG_SHIFT

#: Grammar tuning (PLAN.md §3). Module constants, never mutated.
DOUBLE_TAP_WINDOW = 0.35
ACCIDENTAL_WINDOW = 0.5
RECALL_TIMEOUT = 10.0

_MODIFIER_SYMBOL = {
    FLAG_CONTROL: "⌃",
    FLAG_OPTION: "⌥",
    FLAG_SHIFT: "⇧",
    FLAG_COMMAND: "⌘",
}

_MODIFIER_DISPLAY: dict[int, str] = {
    KEY_FN: "fn 🌐",
    KEY_RIGHT_COMMAND: "Right ⌘",
    KEY_RIGHT_OPTION: "Right ⌥",
    KEY_RIGHT_CONTROL: "Right ⌃",
    KEY_LEFT_COMMAND: "Left ⌘",
    KEY_LEFT_OPTION: "Left ⌥",
    KEY_LEFT_CONTROL: "Left ⌃",
    KEY_LEFT_SHIFT: "Left ⇧",
    KEY_RIGHT_SHIFT: "Right ⇧",
}

#: Enough of the QWERTY virtual-keycode table to label a recorded combo.
#: Purely cosmetic: matching is done on the numeric keycode.
_KEY_DISPLAY: dict[int, str] = {
    0: "A", 1: "S", 2: "D", 3: "F", 4: "H", 5: "G", 6: "Z", 7: "X", 8: "C",
    9: "V", 11: "B", 12: "Q", 13: "W", 14: "E", 15: "R", 16: "Y", 17: "T",
    18: "1", 19: "2", 20: "3", 21: "4", 22: "6", 23: "5", 24: "=", 25: "9",
    26: "7", 27: "-", 28: "8", 29: "0", 30: "]", 31: "O", 32: "U", 33: "[",
    34: "I", 35: "P", 36: "Return", 37: "L", 38: "J", 39: "'", 40: "K",
    41: ";", 42: "\\", 43: ",", 44: "/", 45: "N", 46: "M", 47: ".",
    48: "Tab", 49: "Space", 50: "`", 51: "Delete", 53: "Esc",
    64: "F17", 65: "Keypad .", 67: "Keypad *", 69: "Keypad +",
    71: "Clear", 75: "Keypad /", 76: "Enter", 78: "Keypad -", 79: "F18",
    80: "F19", 81: "Keypad =", 82: "Keypad 0", 83: "Keypad 1",
    84: "Keypad 2", 85: "Keypad 3", 86: "Keypad 4", 87: "Keypad 5",
    88: "Keypad 6", 89: "Keypad 7", 91: "Keypad 8", 92: "Keypad 9",
    96: "F5", 97: "F6", 98: "F7", 99: "F3", 100: "F8", 101: "F9",
    103: "F11", 105: "F13", 107: "F14", 109: "F10", 111: "F12",
    113: "F15", 114: "Help", 115: "Home", 116: "Page Up",
    117: "Forward Delete", 118: "F4", 119: "End", 120: "F2",
    121: "Page Down", 122: "F1", 123: "←", 124: "→", 125: "↓", 126: "↑",
}


# --------------------------------------------------------------------------
# HotkeySpec
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class HotkeySpec:
    """Which gesture starts dictation. Serialisable into `settings.json`.

    `kind == "modifier"` means a *bare* modifier tap, detected from
    `kCGEventFlagsChanged` using the device-specific bit for `key_code`.
    `kind == "combo"` means a normal key-down with `modifiers` held, compared
    after masking with `COMBO_FLAG_MASK`.
    """

    kind: Literal["modifier", "combo"]
    key_code: int
    modifiers: int = 0
    display: str = ""

    def __post_init__(self) -> None:
        if not self.display:
            object.__setattr__(self, "display", describe(self.kind, self.key_code, self.modifiers))

    @property
    def is_bare_modifier(self) -> bool:
        return self.kind == "modifier"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "key_code": self.key_code,
            "modifiers": self.modifiers,
            "display": self.display,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HotkeySpec":
        """Rebuild a spec, falling back to the default on anything malformed."""
        try:
            kind = data["kind"]
            if kind not in ("modifier", "combo"):
                raise ValueError(f"unknown hotkey kind {kind!r}")
            return cls(
                kind=kind,
                key_code=int(data["key_code"]),
                modifiers=int(data.get("modifiers", 0)),
                display=str(data.get("display", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("ignoring malformed hotkey spec %r (%s)", data, exc)
            return default_spec()


def default_spec() -> HotkeySpec:
    """Right ⌥ — reachable with the right thumb, unused by most apps."""
    return HotkeySpec("modifier", KEY_RIGHT_OPTION, display="Right ⌥")


def describe(kind: str, key_code: int, modifiers: int) -> str:
    """Human label for a spec, e.g. "Right ⌥", "⌃⇧Space", "F5"."""
    if kind == "modifier":
        return _MODIFIER_DISPLAY.get(key_code, f"Key {key_code}")
    prefix = "".join(sym for bit, sym in _MODIFIER_SYMBOL.items() if modifiers & bit)
    return prefix + _KEY_DISPLAY.get(key_code, f"Key {key_code}")


def modifier_is_down(key_code: int, flags: int) -> bool:
    """Is the bare modifier `key_code` held, per a flagsChanged event's flags?

    Pure, so the sided-modifier arithmetic is testable without an event tap.
    """
    bit = MODIFIER_FLAG_BY_KEYCODE.get(key_code)
    if bit is None:
        return False
    return bool(flags & bit)


def combo_matches(spec: HotkeySpec, key_code: int, flags: int) -> bool:
    """Does this key-down match a combo spec, ignoring irrelevant flag bits?"""
    if spec.kind != "combo" or key_code != spec.key_code:
        return False
    return (flags & COMBO_FLAG_MASK) == (spec.modifiers & COMBO_FLAG_MASK)


# --------------------------------------------------------------------------
# HotkeyGrammar (pure)
# --------------------------------------------------------------------------


class Intent(str, Enum):
    """What the coordinator should do. Delivered off the main thread."""

    BEGIN = "BEGIN"
    FINALIZE = "FINALIZE"
    RECALL = "RECALL"
    PASTE_RECALL = "PASTE_RECALL"
    CANCEL = "CANCEL"
    ABORT_ACCIDENTAL = "ABORT_ACCIDENTAL"


class GrammarEvent(str, Enum):
    HOTKEY_DOWN = "hotkey_down"
    ESC_DOWN = "esc_down"
    OTHER_KEY_DOWN = "other_key_down"
    TICK = "tick"


class GrammarState(str, Enum):
    IDLE = "idle"
    RECORDING = "recording"
    RECALL = "recall"


@dataclass
class Effects:
    """What the engine must do after feeding the grammar one event."""

    intents: list[Intent] = field(default_factory=list)
    #: Arm the grammar's timer to fire `tick` after this many seconds.
    arm_timer: float | None = None
    disarm_timer: bool = False


class HotkeyGrammar:
    """The tap grammar from PLAN.md §3. Pure: the clock is injected.

    Key-*up* events of the hotkey are ignored entirely — this is a tap
    grammar, not push-to-talk. The engine never feeds them in.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *,
        bare_modifier: bool = True,
    ) -> None:
        self._clock = clock
        self._bare_modifier = bare_modifier
        self._state = GrammarState.IDLE
        self._started_at = 0.0

    # -- introspection ----------------------------------------------------

    @property
    def state(self) -> GrammarState:
        return self._state

    @property
    def is_idle(self) -> bool:
        return self._state is GrammarState.IDLE

    def set_bare_modifier(self, value: bool) -> None:
        """Tell the grammar whether the hotkey is a bare modifier.

        Only the ABORT_ACCIDENTAL rule cares: a chord like ⌥-e is a plausible
        mistake with a bare modifier and impossible with, say, ⌃⇧Space.
        """
        self._bare_modifier = value

    def reset(self) -> Effects:
        """Snap back to idle (the coordinator refused a BEGIN, or bailed out)."""
        self._state = GrammarState.IDLE
        self._started_at = 0.0
        return Effects(disarm_timer=True)

    def assume_recording(self) -> Effects:
        """A dictation was started without the key (the menu): the next tap ends it.

        It "started" infinitely long ago, so that tap is never read as the
        second half of a double tap, nor the next letter as a chord.
        """
        self._state = GrammarState.RECORDING
        self._started_at = float("-inf")
        return Effects(disarm_timer=True)

    # -- the table --------------------------------------------------------

    def handle(self, event: GrammarEvent, now: float | None = None) -> Effects:
        """Feed one event; return the intents and timer work it produced."""
        at = self._clock() if now is None else now
        if self._state is GrammarState.IDLE:
            return self._handle_idle(event, at)
        if self._state is GrammarState.RECORDING:
            return self._handle_recording(event, at)
        return self._handle_recall(event)

    def _handle_idle(self, event: GrammarEvent, now: float) -> Effects:
        if event is GrammarEvent.HOTKEY_DOWN:
            self._state = GrammarState.RECORDING
            self._started_at = now
            return Effects(intents=[Intent.BEGIN], disarm_timer=True)
        # Esc and everything else pass through untouched while idle.
        return Effects()

    def _handle_recording(self, event: GrammarEvent, now: float) -> Effects:
        elapsed = now - self._started_at
        if event is GrammarEvent.HOTKEY_DOWN:
            if elapsed < DOUBLE_TAP_WINDOW:
                # A double tap. Recording started on the first tap so that a
                # *single* tap loses no audio; the sub-350 ms recording is
                # simply discarded here.
                self._state = GrammarState.RECALL
                return Effects(
                    intents=[Intent.CANCEL, Intent.RECALL],
                    arm_timer=RECALL_TIMEOUT,
                )
            self._state = GrammarState.IDLE
            return Effects(intents=[Intent.FINALIZE], disarm_timer=True)

        if event is GrammarEvent.ESC_DOWN:
            self._state = GrammarState.IDLE
            return Effects(intents=[Intent.CANCEL], disarm_timer=True)

        if event is GrammarEvent.OTHER_KEY_DOWN:
            if self._bare_modifier and elapsed < ACCIDENTAL_WINDOW:
                # The user was chording (⌥-e), not dictating.
                self._state = GrammarState.IDLE
                return Effects(intents=[Intent.ABORT_ACCIDENTAL], disarm_timer=True)
            return Effects()

        return Effects()  # a stray tick while recording

    def _handle_recall(self, event: GrammarEvent) -> Effects:
        if event is GrammarEvent.HOTKEY_DOWN:
            self._state = GrammarState.IDLE
            return Effects(intents=[Intent.PASTE_RECALL], disarm_timer=True)
        if event in (GrammarEvent.ESC_DOWN, GrammarEvent.TICK):
            self._state = GrammarState.IDLE
            return Effects(intents=[Intent.CANCEL], disarm_timer=True)
        return Effects()


# --------------------------------------------------------------------------
# Esc policy (pure)
# --------------------------------------------------------------------------

#: Esc cancels the dictation (the rule everywhere except the two below).
ESC_CANCELS = "cancels"
#: Esc is not ours at all: it goes to the app the user is working in. Used
#: while the screen is being recorded — the user is demonstrating some other
#: tool, and that tool's Esc must not throw the recording away.
ESC_PASSES_THROUGH = "passes_through"
#: Esc is swallowed and handed to a hook instead of the grammar. Used while
#: an area is being selected: Esc backs out of the selection, not the session.
ESC_HOOKED = "hooked"

ESC_ACTION_PASS = "pass"
ESC_ACTION_HOOK = "hook"
ESC_ACTION_GRAMMAR = "grammar"
ESC_ACTION_CANCEL = "cancel"


def escape_action(policy: str, grammar_idle: bool, session_active: bool) -> str:
    """What one Esc key-down should do. Pure, so the rule is testable.

    With nothing in flight Esc always belongs to the frontmost app, whatever
    the policy says — a stale policy must never eat a keystroke.
    """
    if grammar_idle and not session_active:
        return ESC_ACTION_PASS
    if policy == ESC_PASSES_THROUGH:
        return ESC_ACTION_PASS
    if policy == ESC_HOOKED:
        return ESC_ACTION_HOOK
    # The grammar is idle but we are processing/inserting: deliver CANCEL
    # directly so Esc still gets the user out.
    return ESC_ACTION_CANCEL if grammar_idle else ESC_ACTION_GRAMMAR


# --------------------------------------------------------------------------
# EventTapEngine
# --------------------------------------------------------------------------

CaptureCallback = Callable[[HotkeySpec | None], None]
IntentCallback = Callable[[Intent], None]


class EventTapEngine:
    """Owns the system-wide CGEventTap on its own thread with its own CFRunLoop.

    Threading, all documented because every callback here is off-main:
      * `start()` spawns the tap thread and blocks (≤2 s) until it reports
        whether `CGEventTapCreate` succeeded.
      * The tap callback runs on the tap thread. It classifies the event, runs
        the pure grammar under a lock (microseconds), and calls `on_intent`
        **on that thread** — the coordinator hops to main.
      * `on_intent`, `on_tap_revived` and the capture callback are ALL invoked
        off the main thread.
      * A health thread re-enables the tap every 5 s if macOS disabled it; a
        non-None tap is not a healthy tap.

    Quartz is imported inside the methods that need it so that importing this
    module costs nothing and needs no permissions.
    """

    def __init__(
        self,
        spec: HotkeySpec | None = None,
        on_intent: IntentCallback | None = None,
        on_tap_revived: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self._spec = spec or default_spec()
        self._grammar = HotkeyGrammar(clock, bare_modifier=self._spec.is_bare_modifier)
        self.on_intent = on_intent
        self.on_tap_revived = on_tap_revived

        self._key_is_down = False
        self._session_active = False
        self._escape_policy = ESC_CANCELS
        self._escape_hook: Callable[[], None] | None = None
        self._running = False
        self._permission_denied = False

        self._tap: Any = None
        self._run_loop: Any = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._tap_ready = threading.Event()

        self._grammar_timer: threading.Timer | None = None
        self._health_thread: threading.Thread | None = None

        self._capture_cb: CaptureCallback | None = None
        self._capture_mod_keycode: int | None = None
        self._capture_saw_other_key = False

        # Held so PyObjC does not collect the C callback trampoline.
        self._callback_ref: Any = None

    # -- lifecycle --------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._running

    @property
    def permission_denied(self) -> bool:
        """True when `CGEventTapCreate` was refused (no Accessibility trust)."""
        return self._permission_denied

    def start(self) -> bool:
        """Start the tap. False means Accessibility is not granted."""
        if self._thread is not None and self._thread.is_alive():
            return self._running
        self._permission_denied = False
        self._stop_event.clear()
        self._tap_ready.clear()
        thread = threading.Thread(target=self._thread_main, name="transcribe.eventtap", daemon=True)
        self._thread = thread
        thread.start()
        self._tap_ready.wait(timeout=2.0)
        if self._running:
            self._start_health_thread()
        return self._running

    def stop(self) -> None:
        """Stop the tap thread and cancel every timer. Safe to call twice.

        The tap is destroyed, not just disabled. Every keystroke on the Mac
        passes through it, so one left enabled with nobody serving it swallows
        whatever the user types next, in any app.
        """
        self._stop_event.set()  # first: from here on `_revive` leaves it off
        self._cancel_grammar_timer()
        with self._lock:
            tap, run_loop = self._tap, self._run_loop
        if tap is not None or run_loop is not None:
            import Quartz  # noqa: PLC0415 - lazy: needs no import at module load

            if tap is not None:
                Quartz.CGEventTapEnable(tap, False)
                Quartz.CFMachPortInvalidate(tap)
            if run_loop is not None:
                Quartz.CFRunLoopStop(run_loop)
        with self._lock:
            self._tap = None
            self._run_loop = None
            self._running = False
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    # -- configuration ----------------------------------------------------

    def set_spec(self, spec: HotkeySpec) -> None:
        """Hot-swap the hotkey. Safe to call from the main thread while running."""
        with self._lock:
            if spec == self._spec:
                return
            self._spec = spec
            # Reset the edge detector: the old key's release will never arrive.
            self._key_is_down = False
            self._grammar.set_bare_modifier(spec.is_bare_modifier)
        log.info("hotkey set to %s", spec.display)

    def set_session_active(self, active: bool) -> None:
        """Tell the tap a session is in flight beyond the grammar's view.

        While processing/inserting the grammar is already idle, but Esc must
        still be intercepted and routed as CANCEL (Jot audit L8/L13).
        """
        with self._lock:
            self._session_active = active

    def set_escape_policy(self, policy: str, hook: Callable[[], None] | None = None) -> None:
        """Choose what Esc does while a session is in flight (see `escape_action`).

        `hook` is only used with `ESC_HOOKED` and runs ON THE TAP THREAD.
        """
        with self._lock:
            self._escape_policy = policy
            self._escape_hook = hook if policy == ESC_HOOKED else None

    # The grammar only sees keys. When a dictation starts or ends some other way
    # it has to be told, or the user's next tap is read against a state that is
    # no longer true and does nothing.

    def reset(self) -> None:
        """No dictation is running, whatever the grammar thinks.

        For a refused BEGIN, and for a dictation that ended without the key:
        a connection error, the menu, the 10-minute cap.
        """
        with self._lock:
            self._grammar.reset()
        self._cancel_grammar_timer()

    def assume_recording(self) -> None:
        """A dictation is running that the key did not start (the menu)."""
        with self._lock:
            self._grammar.assume_recording()
        self._cancel_grammar_timer()

    # -- capture mode (the settings recorder) -----------------------------

    def begin_capture(self, callback: CaptureCallback) -> None:
        """Report the next gesture as a HotkeySpec and swallow it.

        A modifier pressed and released with no other key in between becomes a
        `modifier` spec; any non-modifier key-down becomes a `combo` spec with
        the modifiers held at that moment. Esc cancels and calls back None.
        The callback runs ON THE TAP THREAD.
        """
        with self._lock:
            self._capture_cb = callback
            self._capture_mod_keycode = None
            self._capture_saw_other_key = False

    def end_capture(self) -> None:
        with self._lock:
            self._capture_cb = None
            self._capture_mod_keycode = None
            self._capture_saw_other_key = False

    # -- tap thread -------------------------------------------------------

    def _thread_main(self) -> None:
        import Quartz  # noqa: PLC0415 - lazy: keeps the module import pure

        mask = (1 << Quartz.kCGEventKeyDown) | (1 << Quartz.kCGEventFlagsChanged)
        self._callback_ref = self._tap_callback
        tap = Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionDefault,
            mask,
            self._callback_ref,
            None,
        )
        if tap is None:
            log.error("event tap creation failed — Accessibility not granted")
            self._permission_denied = True
            self._tap_ready.set()
            return

        source = Quartz.CFMachPortCreateRunLoopSource(None, tap, 0)
        run_loop = Quartz.CFRunLoopGetCurrent()
        Quartz.CFRunLoopAddSource(run_loop, source, Quartz.kCFRunLoopCommonModes)
        Quartz.CGEventTapEnable(tap, True)
        with self._lock:
            self._tap = tap
            self._run_loop = run_loop
            self._running = True
        log.info("event tap running (key=%s)", self._spec.display)
        self._tap_ready.set()
        Quartz.CFRunLoopRun()
        log.info("event tap run loop exited")
        with self._lock:
            self._running = False

    def _tap_callback(self, proxy: Any, event_type: int, event: Any, refcon: Any) -> Any:
        """The CGEventTap callback. Runs on the tap thread.

        Returns the event to pass it through, or None to swallow it. Never
        raises: an exception here would tear down the run loop and leave the
        user with a dead hotkey and no message.
        """
        try:
            return self._handle_event(event_type, event)
        except Exception:  # pragma: no cover - defensive, tap must survive
            log.exception("event tap callback failed")
            return event

    def _handle_event(self, event_type: int, event: Any) -> Any:
        import Quartz  # noqa: PLC0415

        if event_type in (
            Quartz.kCGEventTapDisabledByTimeout,
            Quartz.kCGEventTapDisabledByUserInput,
        ):
            self._revive("disabled by timeout/user input")
            return event

        if (
            Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData)
            == SYNTHETIC_TAG
        ):
            # Our own ⌘V. Never feeds the grammar, never aborts a session.
            return event

        key_code = int(Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventKeycode))
        flags = int(Quartz.CGEventGetFlags(event))

        with self._lock:
            capturing = self._capture_cb is not None
        if capturing:
            return self._handle_capture(event_type, event, key_code, flags)

        if event_type == Quartz.kCGEventFlagsChanged:
            return self._handle_flags_changed(event, key_code, flags)
        if event_type == Quartz.kCGEventKeyDown:
            return self._handle_key_down(event, key_code, flags)
        return event

    def _handle_flags_changed(self, event: Any, key_code: int, flags: int) -> Any:
        with self._lock:
            spec = self._spec
            if not spec.is_bare_modifier or key_code != spec.key_code:
                return event
            is_down = modifier_is_down(key_code, flags)
            if is_down == self._key_is_down:
                return None  # a repeat edge for our key; still ours to swallow
            self._key_is_down = is_down
            effects = (
                self._grammar.handle(GrammarEvent.HOTKEY_DOWN)
                if is_down
                else Effects()  # key-ups are ignored entirely (tap semantics)
            )
        self._apply(effects)
        return None  # consume: this key is ours

    def _handle_key_down(self, event: Any, key_code: int, flags: int) -> Any:
        import Quartz  # noqa: PLC0415

        if Quartz.CGEventGetIntegerValueField(event, Quartz.kCGKeyboardEventAutorepeat) != 0:
            # Autorepeats are echoes, not intent (Jot audit #14).
            return event

        hook: Callable[[], None] | None = None
        with self._lock:
            spec = self._spec
            grammar_idle = self._grammar.is_idle
            session_active = self._session_active

            if combo_matches(spec, key_code, flags):
                effects = self._grammar.handle(GrammarEvent.HOTKEY_DOWN)
                swallow = True
            elif key_code == KEY_ESCAPE:
                action = escape_action(self._escape_policy, grammar_idle, session_active)
                if action == ESC_ACTION_PASS:
                    return event  # Esc belongs to the app
                if action == ESC_ACTION_HOOK:
                    hook = self._escape_hook
                    effects = Effects()
                else:
                    effects = (
                        self._grammar.handle(GrammarEvent.ESC_DOWN)
                        if action == ESC_ACTION_GRAMMAR
                        else Effects(intents=[Intent.CANCEL])
                    )
                swallow = True
            else:
                if grammar_idle:
                    return event
                effects = self._grammar.handle(GrammarEvent.OTHER_KEY_DOWN)
                swallow = False  # typing always passes through
        if hook is not None:
            try:
                hook()
            except Exception:  # pragma: no cover - a bad hook must not kill the tap
                log.exception("escape hook failed")
        self._apply(effects)
        return None if swallow else event

    def _handle_capture(self, event_type: int, event: Any, key_code: int, flags: int) -> Any:
        """Settings recorder. Runs on the tap thread; swallows the gesture."""
        import Quartz  # noqa: PLC0415

        if event_type == Quartz.kCGEventFlagsChanged:
            if key_code not in MODIFIER_FLAG_BY_KEYCODE:
                return None
            if modifier_is_down(key_code, flags):
                with self._lock:
                    self._capture_mod_keycode = key_code
                    self._capture_saw_other_key = False
                return None
            with self._lock:
                pending = self._capture_mod_keycode
                clean = not self._capture_saw_other_key
                self._capture_mod_keycode = None
            if pending == key_code and clean:
                self._finish_capture(HotkeySpec("modifier", key_code))
            return None

        if event_type != Quartz.kCGEventKeyDown:
            return event

        if key_code == KEY_ESCAPE:
            self._finish_capture(None)
            return None

        with self._lock:
            self._capture_saw_other_key = True
        self._finish_capture(
            HotkeySpec("combo", key_code, modifiers=flags & COMBO_FLAG_MASK)
        )
        return None

    def _finish_capture(self, spec: HotkeySpec | None) -> None:
        with self._lock:
            callback = self._capture_cb
            self._capture_cb = None
            self._capture_mod_keycode = None
            self._capture_saw_other_key = False
        if callback is not None:
            callback(spec)

    # -- effects ----------------------------------------------------------

    def _apply(self, effects: Effects) -> None:
        """Run a grammar result: timers first, then intents. Tap thread."""
        if effects.disarm_timer or effects.arm_timer is not None:
            self._cancel_grammar_timer()
        if effects.arm_timer is not None:
            self._arm_grammar_timer(effects.arm_timer)
        callback = self.on_intent
        if callback is None:
            return
        for intent in effects.intents:
            try:
                callback(intent)
            except Exception:  # pragma: no cover - a bad listener must not kill the tap
                log.exception("intent callback failed for %s", intent)

    def _arm_grammar_timer(self, delay: float) -> None:
        timer = threading.Timer(delay, self._on_grammar_tick)
        timer.daemon = True
        with self._lock:
            self._grammar_timer = timer
        timer.start()

    def _cancel_grammar_timer(self) -> None:
        with self._lock:
            timer, self._grammar_timer = self._grammar_timer, None
        if timer is not None:
            timer.cancel()

    def _on_grammar_tick(self) -> None:
        """The recall auto-dismiss fired. Runs on a threading.Timer thread."""
        with self._lock:
            self._grammar_timer = None
            effects = self._grammar.handle(GrammarEvent.TICK)
        self._apply(effects)

    # -- health -----------------------------------------------------------

    def _start_health_thread(self) -> None:
        if self._health_thread is not None and self._health_thread.is_alive():
            return
        thread = threading.Thread(target=self._health_loop, name="transcribe.eventtap.health", daemon=True)
        self._health_thread = thread
        thread.start()

    def _health_loop(self) -> None:
        import Quartz  # noqa: PLC0415

        while not self._stop_event.wait(5.0):
            with self._lock:
                tap = self._tap
            if tap is None:
                return
            if not Quartz.CGEventTapIsEnabled(tap):
                self._revive("health poll found tap disabled")

    def _revive(self, why: str) -> None:
        import Quartz  # noqa: PLC0415

        with self._lock:
            tap = self._tap
            # The key may have come up while the tap was off. Remembered as
            # still down, its next press would pass for a repeat and be ignored.
            self._key_is_down = False
        if tap is None or self._stop_event.is_set():
            return  # `stop()` switched it off; macOS reports that here as well
        Quartz.CGEventTapEnable(tap, True)
        log.warning("event tap %s — re-enabled", why)
        if self.on_tap_revived is not None:
            try:
                self.on_tap_revived()
            except Exception:  # pragma: no cover
                log.exception("tap-revived callback failed")
