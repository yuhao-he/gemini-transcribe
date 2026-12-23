"""When has someone started to speak? The levels are the waveform's, 25 a second."""

from __future__ import annotations

import pytest

from transcribe.audio import SpeechOnset


def heard_after(levels) -> int | None:
    """How many blocks it took to notice speech; None if it never did."""
    onset = SpeechOnset()
    for count, level in enumerate(levels, start=1):
        if onset.feed(level):
            return count
    return None


@pytest.mark.parametrize("voice", [SpeechOnset.RISE, 0.4, 1.0])
def test_a_voice_in_a_quiet_room_takes_three_blocks(voice):
    assert heard_after([0.0] * 25 + [voice] * 10) == 28


@pytest.mark.parametrize("room", [0.0, 0.1, 0.25, 0.4])
def test_a_steady_noise_is_never_speech(room):
    assert heard_after([room, room + 0.06, room + 0.03] * 100) is None


def test_a_voice_stands_out_from_a_noisy_room():
    assert heard_after([0.3, 0.34] * 20 + [0.6] * 10) == 43


def test_key_clicks_are_too_short_to_be_speech():
    assert heard_after([0.0, 0.8, 0.5, 0.0, 0.0] * 40) is None


def test_someone_already_talking_when_the_microphone_opens_is_heard():
    """There is no quiet block to compare with, and none is needed."""
    assert heard_after([0.6] * 10) == 3
