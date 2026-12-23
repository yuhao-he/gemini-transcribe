"""The pill follows the pointer until you speak, and then stays put. For real.

The whole app with a real Gemini session. A synthetic voice says nothing for a
moment and then a sentence, while the (faked) pointer never stops moving, as if
the user were pointing at things the whole time.
"""

from __future__ import annotations

import math

from transcribe.coordinator import State
from transcribe.pill_layout import Metrics

from .conftest import pump, wait_until
from .harness import CHUNK_BYTES, CHUNK_SECONDS, build_app

SENTENCE = "The pill stays exactly where it is."
SILENT_CHUNKS = 30          # 1.2 s


def _first_sound(pcm: bytes) -> int:
    """The number of the first 40 ms chunk in which anything can be heard."""
    from transcribe.audio import level_from_pcm

    chunks = (pcm[i : i + CHUNK_BYTES] for i in range(0, len(pcm), CHUNK_BYTES))
    return next(number for number, chunk in enumerate(chunks) if level_from_pcm(chunk) > 0)


def test_the_pill_follows_until_the_first_sound_and_then_stays(
    nsapp, pointer, api_key, say, tmp_path, noted_pastes
):
    speech = bytes(SILENT_CHUNKS * CHUNK_BYTES) + say(SENTENCE)
    first_sound = _first_sound(speech)
    home = (pointer.x, pointer.y)
    steps = began = 0

    def circle(until) -> list:
        """Keep the pointer moving; where it and the pill were, and at which chunk."""
        nonlocal steps
        seen = []
        while not until():
            steps += 1
            angle = steps / 10.0
            pointer.move(home[0] + 220 * math.cos(angle), home[1] + 140 * math.sin(angle))
            pump(0.025)
            x, y, _, height = app.overlay.capsule_rect()
            at_pointer = (
                abs(x - pointer.x - Metrics.ANCHOR_DX) < 1
                and abs(y + height - pointer.y + Metrics.ANCHOR_DY) < 1
            )
            seen.append((app.audio.chunks_sent - began, (x, y), at_pointer))
        return seen

    app = build_app(tmp_path, speech, api_key)
    try:
        for number in (1, 2):                  # the second one starts over
            began = app.audio.chunks_sent
            app.press_hotkey()
            wait_until(lambda: app.coordinator.state is State.LISTENING, 5.0, "the pill to listen")
            seen = circle(app.audio.speech_done.is_set)

            silent = [at_pointer for chunk, _, at_pointer in seen if chunk < first_sound]
            assert len(silent) > 20 and all(silent), "it must follow while nothing is said"
            spot = seen[-1][1]
            still_from = next(chunk for chunk, place, _ in seen if place == spot)
            delay = (still_from - first_sound) * CHUNK_SECONDS
            print(f"\ndictation {number}: held still {delay * 1000:.0f} ms after the first sound")
            assert 0 <= delay <= 0.5
            assert all(place == spot for chunk, place, _ in seen if chunk > still_from)

            app.press_hotkey()                 # transcribed and inserted: same spot
            seen = circle(lambda: len(noted_pastes) == number)
            seen += circle(lambda: not app.overlay.is_visible)[:-1]
            assert {place for _, place, _ in seen} == {spot}
            assert "stays" in noted_pastes[-1].lower()
    finally:
        app.close()
