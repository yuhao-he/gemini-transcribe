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
