"""Every row of the hotkey grammar table in PLAN.md §3, plus the spec helpers.

The grammar is pure and its clock is injected, so the 0.35 s double-tap
boundary and the 10 s recall timeout are exercised exactly, with no sleeping.
"""

from __future__ import annotations

import pytest

from transcribe.hotkey import (
    ACCIDENTAL_WINDOW,
    COMBO_FLAG_MASK,
    DOUBLE_TAP_WINDOW,
    FLAG_COMMAND,
    FLAG_CONTROL,
    FLAG_SECONDARY_FN,
    FLAG_SHIFT,
    KEY_FN,
    KEY_LEFT_OPTION,
    KEY_RIGHT_OPTION,
    RECALL_TIMEOUT,
    SYNTHETIC_TAG,
    GrammarEvent,
    GrammarState,
    HotkeyGrammar,
    HotkeySpec,
    Intent,
    combo_matches,
    default_spec,
    describe,
    modifier_is_down,
)


class FakeClock:
    """A monotonic clock the test advances by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def grammar(clock: FakeClock) -> HotkeyGrammar:
    return HotkeyGrammar(clock, bare_modifier=True)


def _begin(grammar: HotkeyGrammar) -> None:
    assert grammar.handle(GrammarEvent.HOTKEY_DOWN).intents == [Intent.BEGIN]


# --------------------------------------------------------------------------
# idle
# --------------------------------------------------------------------------


def test_starts_idle(grammar):
    assert grammar.state is GrammarState.IDLE
    assert grammar.is_idle is True


def test_idle_hotkey_down_begins(grammar):
    effects = grammar.handle(GrammarEvent.HOTKEY_DOWN)
    assert effects.intents == [Intent.BEGIN]
    assert grammar.state is GrammarState.RECORDING


@pytest.mark.parametrize(
    "event", [GrammarEvent.ESC_DOWN, GrammarEvent.OTHER_KEY_DOWN, GrammarEvent.TICK]
)
def test_idle_ignores_everything_else(grammar, event):
    effects = grammar.handle(event)
    assert effects.intents == []
    assert grammar.state is GrammarState.IDLE


# --------------------------------------------------------------------------
# recording
# --------------------------------------------------------------------------


def test_second_tap_inside_the_window_cancels_and_recalls(grammar, clock):
    _begin(grammar)
    clock.advance(DOUBLE_TAP_WINDOW - 0.01)
    effects = grammar.handle(GrammarEvent.HOTKEY_DOWN)
    assert effects.intents == [Intent.CANCEL, Intent.RECALL]
    assert effects.arm_timer == RECALL_TIMEOUT
    assert grammar.state is GrammarState.RECALL


def test_second_tap_exactly_at_the_boundary_finalizes(grammar, clock):
    # 0.35 s is "after the window": within means strictly less.
    _begin(grammar)
    clock.advance(DOUBLE_TAP_WINDOW)
    effects = grammar.handle(GrammarEvent.HOTKEY_DOWN)
    assert effects.intents == [Intent.FINALIZE]
    assert grammar.state is GrammarState.IDLE


def test_second_tap_after_the_window_finalizes(grammar, clock):
    _begin(grammar)
    clock.advance(5.0)
    assert grammar.handle(GrammarEvent.HOTKEY_DOWN).intents == [Intent.FINALIZE]
    assert grammar.state is GrammarState.IDLE


def test_esc_while_recording_cancels(grammar, clock):
    _begin(grammar)
    clock.advance(2.0)
    effects = grammar.handle(GrammarEvent.ESC_DOWN)
    assert effects.intents == [Intent.CANCEL]
    assert effects.disarm_timer is True
    assert grammar.state is GrammarState.IDLE


def test_other_key_inside_the_accidental_window_aborts(grammar, clock):
    _begin(grammar)
    clock.advance(ACCIDENTAL_WINDOW - 0.01)
    effects = grammar.handle(GrammarEvent.OTHER_KEY_DOWN)
    assert effects.intents == [Intent.ABORT_ACCIDENTAL]
    assert grammar.state is GrammarState.IDLE


def test_other_key_at_the_accidental_boundary_keeps_recording(grammar, clock):
    _begin(grammar)
    clock.advance(ACCIDENTAL_WINDOW)
    assert grammar.handle(GrammarEvent.OTHER_KEY_DOWN).intents == []
    assert grammar.state is GrammarState.RECORDING


def test_other_key_after_the_window_is_deliberate_typing(grammar, clock):
    _begin(grammar)
    clock.advance(3.0)
    assert grammar.handle(GrammarEvent.OTHER_KEY_DOWN).intents == []
    assert grammar.state is GrammarState.RECORDING


def test_combo_hotkeys_never_abort_on_a_chord(clock):
    # ⌃⇧Space cannot be a stray chord, so the accidental rule does not apply.
    grammar = HotkeyGrammar(clock, bare_modifier=False)
    grammar.handle(GrammarEvent.HOTKEY_DOWN)
    clock.advance(0.1)
    assert grammar.handle(GrammarEvent.OTHER_KEY_DOWN).intents == []
    assert grammar.state is GrammarState.RECORDING


def test_set_bare_modifier_switches_the_accidental_rule(grammar, clock):
    grammar.set_bare_modifier(False)
    _begin(grammar)
    clock.advance(0.1)
    assert grammar.handle(GrammarEvent.OTHER_KEY_DOWN).intents == []


def test_tick_while_recording_does_nothing(grammar, clock):
    _begin(grammar)
    clock.advance(1.0)
    assert grammar.handle(GrammarEvent.TICK).intents == []
    assert grammar.state is GrammarState.RECORDING


# --------------------------------------------------------------------------
# recall
# --------------------------------------------------------------------------


def _enter_recall(grammar: HotkeyGrammar, clock: FakeClock) -> None:
    _begin(grammar)
    clock.advance(0.1)
    grammar.handle(GrammarEvent.HOTKEY_DOWN)
    assert grammar.state is GrammarState.RECALL


def test_recall_hotkey_down_pastes(grammar, clock):
    _enter_recall(grammar, clock)
    effects = grammar.handle(GrammarEvent.HOTKEY_DOWN)
    assert effects.intents == [Intent.PASTE_RECALL]
    assert effects.disarm_timer is True
    assert grammar.state is GrammarState.IDLE


def test_recall_esc_cancels(grammar, clock):
    _enter_recall(grammar, clock)
    assert grammar.handle(GrammarEvent.ESC_DOWN).intents == [Intent.CANCEL]
    assert grammar.state is GrammarState.IDLE


def test_recall_tick_auto_dismisses(grammar, clock):
    _enter_recall(grammar, clock)
    clock.advance(RECALL_TIMEOUT)
    assert grammar.handle(GrammarEvent.TICK).intents == [Intent.CANCEL]
    assert grammar.state is GrammarState.IDLE


def test_recall_ignores_other_keys(grammar, clock):
    _enter_recall(grammar, clock)
    assert grammar.handle(GrammarEvent.OTHER_KEY_DOWN).intents == []
    assert grammar.state is GrammarState.RECALL


# --------------------------------------------------------------------------
# sequences
# --------------------------------------------------------------------------


def test_full_dictation_round_trip(grammar, clock):
    _begin(grammar)
    clock.advance(4.0)
    assert grammar.handle(GrammarEvent.HOTKEY_DOWN).intents == [Intent.FINALIZE]
    # …and the next tap starts a fresh recording.
    clock.advance(1.0)
    assert grammar.handle(GrammarEvent.HOTKEY_DOWN).intents == [Intent.BEGIN]


def test_recall_then_paste_then_new_recording(grammar, clock):
    _enter_recall(grammar, clock)
    assert grammar.handle(GrammarEvent.HOTKEY_DOWN).intents == [Intent.PASTE_RECALL]
    clock.advance(1.0)
    assert grammar.handle(GrammarEvent.HOTKEY_DOWN).intents == [Intent.BEGIN]
    assert grammar.state is GrammarState.RECORDING


def test_reset_snaps_back_to_idle(grammar, clock):
    _begin(grammar)
    effects = grammar.reset()
    assert grammar.state is GrammarState.IDLE
    assert effects.disarm_timer is True


def test_a_dictation_started_in_the_menu_is_stopped_by_the_first_tap(grammar):
    # No time passes: not a double tap, however soon it comes.
    assert grammar.assume_recording().disarm_timer is True
    assert grammar.handle(GrammarEvent.HOTKEY_DOWN).intents == [Intent.FINALIZE]
    assert grammar.is_idle


def test_typing_into_a_dictation_started_in_the_menu_is_not_a_chord(grammar):
    grammar.assume_recording()
    assert grammar.handle(GrammarEvent.OTHER_KEY_DOWN).intents == []
    assert grammar.handle(GrammarEvent.ESC_DOWN).intents == [Intent.CANCEL]


def test_explicit_now_overrides_the_clock(grammar, clock):
    grammar.handle(GrammarEvent.HOTKEY_DOWN, now=100.0)
    assert grammar.handle(GrammarEvent.HOTKEY_DOWN, now=100.1).intents == [
        Intent.CANCEL,
        Intent.RECALL,
    ]


# --------------------------------------------------------------------------
# HotkeySpec and the flag arithmetic
# --------------------------------------------------------------------------


def test_default_spec_is_right_option():
    spec = default_spec()
    assert spec.kind == "modifier"
    assert spec.key_code == KEY_RIGHT_OPTION
    assert spec.display == "Right ⌥"
    assert spec.is_bare_modifier is True


def test_spec_round_trips_through_a_dict():
    spec = HotkeySpec("combo", 49, modifiers=FLAG_CONTROL | FLAG_SHIFT)
    assert HotkeySpec.from_dict(spec.to_dict()) == spec


def test_spec_fills_in_a_display_string():
    assert HotkeySpec("combo", 49, modifiers=FLAG_CONTROL | FLAG_SHIFT).display == "⌃⇧Space"
    assert HotkeySpec("modifier", KEY_FN).display == "fn 🌐"
    assert HotkeySpec("combo", 96).display == "F5"


def test_describe_falls_back_for_unknown_keycodes():
    assert describe("combo", 999, 0) == "Key 999"
    assert describe("modifier", 999, 0) == "Key 999"


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"kind": "nonsense", "key_code": 1},
        {"kind": "modifier", "key_code": "not a number"},
        {"kind": "modifier"},
    ],
)
def test_malformed_specs_fall_back_to_the_default(data):
    assert HotkeySpec.from_dict(data) == default_spec()


def test_modifier_is_down_uses_the_device_specific_bits():
    # Right ⌥ down while Left ⌥ is also held: only the right bit may answer.
    assert modifier_is_down(KEY_RIGHT_OPTION, 0x40) is True
    assert modifier_is_down(KEY_RIGHT_OPTION, 0x20) is False
    assert modifier_is_down(KEY_LEFT_OPTION, 0x20) is True
    assert modifier_is_down(KEY_LEFT_OPTION, 0x60) is True
    assert modifier_is_down(KEY_FN, FLAG_SECONDARY_FN) is True
    assert modifier_is_down(KEY_FN, 0) is False


def test_modifier_is_down_is_false_for_non_modifier_keycodes():
    assert modifier_is_down(9, 0xFFFF_FFFF) is False


def test_combo_matches_ignores_irrelevant_flag_bits():
    spec = HotkeySpec("combo", 49, modifiers=FLAG_CONTROL | FLAG_SHIFT)
    caps_lock_and_numeric = 0x00010000 | 0x00200000
    assert combo_matches(spec, 49, FLAG_CONTROL | FLAG_SHIFT | caps_lock_and_numeric) is True
    assert combo_matches(spec, 49, FLAG_CONTROL) is False
    assert combo_matches(spec, 48, FLAG_CONTROL | FLAG_SHIFT) is False
    assert combo_matches(default_spec(), 49, 0) is False


def test_combo_flag_mask_covers_the_four_real_modifiers():
    assert COMBO_FLAG_MASK == FLAG_COMMAND | 0x00080000 | FLAG_CONTROL | FLAG_SHIFT


def test_synthetic_tag_is_the_agreed_constant():
    # paste.py imports this; the tap filters on it.
    assert SYNTHETIC_TAG == 0x54524E53


# --------------------------------------------------------------------------
# Esc policy
# --------------------------------------------------------------------------


def test_esc_belongs_to_the_app_when_nothing_is_in_flight():
    from transcribe.hotkey import (
        ESC_ACTION_PASS,
        ESC_CANCELS,
        ESC_HOOKED,
        ESC_PASSES_THROUGH,
        escape_action,
    )

    # Whatever the policy says: a stale policy must never eat a keystroke.
    for policy in (ESC_CANCELS, ESC_HOOKED, ESC_PASSES_THROUGH):
        assert escape_action(policy, grammar_idle=True, session_active=False) == ESC_ACTION_PASS


def test_esc_cancels_a_dictation_by_default():
    from transcribe.hotkey import ESC_ACTION_CANCEL, ESC_ACTION_GRAMMAR, ESC_CANCELS, escape_action

    assert escape_action(ESC_CANCELS, grammar_idle=False, session_active=True) == ESC_ACTION_GRAMMAR
    # Processing/inserting: the grammar is idle, the session is not.
    assert escape_action(ESC_CANCELS, grammar_idle=True, session_active=True) == ESC_ACTION_CANCEL


def test_esc_is_not_ours_while_the_screen_is_being_recorded():
    from transcribe.hotkey import ESC_ACTION_PASS, ESC_PASSES_THROUGH, escape_action

    # The user is demonstrating another tool; its Esc must not end the take.
    assert escape_action(ESC_PASSES_THROUGH, grammar_idle=False, session_active=True) == ESC_ACTION_PASS
    assert escape_action(ESC_PASSES_THROUGH, grammar_idle=True, session_active=True) == ESC_ACTION_PASS


def test_esc_goes_to_the_hook_while_an_area_is_being_selected():
    from transcribe.hotkey import ESC_ACTION_HOOK, ESC_HOOKED, escape_action

    assert escape_action(ESC_HOOKED, grammar_idle=False, session_active=True) == ESC_ACTION_HOOK


@pytest.mark.parametrize("release", ["lost", "late"])
def test_the_key_still_works_if_the_tap_was_off_when_it_came_up(monkeypatch, release):
    """macOS can switch the tap off while the key is held, and the key-up is lost."""
    Quartz = pytest.importorskip("Quartz")
    from transcribe.hotkey import MODIFIER_FLAG_BY_KEYCODE, EventTapEngine

    enabled = []
    monkeypatch.setattr(Quartz, "CGEventTapEnable", lambda tap, on: enabled.append((tap, on)))
    intents = []
    engine = EventTapEngine(on_intent=intents.append)
    engine._tap = "tap"
    down = MODIFIER_FLAG_BY_KEYCODE[KEY_RIGHT_OPTION]

    engine._handle_flags_changed("event", KEY_RIGHT_OPTION, down)
    engine._revive("disabled by timeout")
    assert enabled == [("tap", True)]
    if release == "late":
        engine._handle_flags_changed("event", KEY_RIGHT_OPTION, 0)
    engine._grammar._started_at -= 5.0  # it is a while later
    engine._handle_flags_changed("event", KEY_RIGHT_OPTION, down)

    assert intents == [Intent.BEGIN, Intent.FINALIZE]


def test_a_stopped_tap_is_destroyed_and_never_switched_back_on(monkeypatch):
    """macOS reports our own switching-off like any other; reviving then would
    leave a tap that nobody serves, holding on to every app's keystrokes."""
    Quartz = pytest.importorskip("Quartz")
    from transcribe.hotkey import EventTapEngine

    calls = []
    engine = EventTapEngine()

    def enable(tap, on):
        calls.append(("enable", tap, on))
        if not on:  # what the tap thread does with the report, before stop() goes on
            engine._handle_event(Quartz.kCGEventTapDisabledByUserInput, "event")

    monkeypatch.setattr(Quartz, "CGEventTapEnable", enable)
    monkeypatch.setattr(Quartz, "CFMachPortInvalidate", lambda tap: calls.append(("destroy", tap)))
    engine._tap = "tap"
    engine.stop()
    engine.stop()

    assert calls == [("enable", "tap", False), ("destroy", "tap")]


@pytest.mark.parametrize("sync", ["reset", "assume_recording"])
def test_telling_the_engine_also_calls_off_the_recall_timeout(sync):
    from transcribe.hotkey import EventTapEngine

    engine = EventTapEngine()
    engine._arm_grammar_timer(60.0)
    timer = engine._grammar_timer
    getattr(engine, sync)()
    assert engine._grammar_timer is None
    timer.join(timeout=2.0)
    assert not timer.is_alive()


def test_engine_only_keeps_a_hook_for_the_hooked_policy():
    from transcribe.hotkey import ESC_CANCELS, ESC_HOOKED, ESC_PASSES_THROUGH, EventTapEngine

    engine = EventTapEngine()
    hook = lambda: None  # noqa: E731
    engine.set_escape_policy(ESC_HOOKED, hook)
    assert engine._escape_hook is hook
    engine.set_escape_policy(ESC_PASSES_THROUGH, hook)
    assert engine._escape_hook is None and engine._escape_policy == ESC_PASSES_THROUGH
    engine.set_escape_policy(ESC_CANCELS)
    assert engine._escape_policy == ESC_CANCELS
