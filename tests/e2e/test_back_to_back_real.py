"""Ending a dictation and starting the next one right away, for real.

Real coordinator, pill, hotkey engine and Gemini sessions; a synthetic voice
speaks a different sentence into each dictation. The story is told twice:

  * without permissions — the key goes straight into the hotkey grammar, and
    ⌘V is noted instead of pressed;
  * with Accessibility — the key is pressed system-wide with the event tap
    running, and both sentences are read back out of a text box.

The second one is the bug as it was reported, end to end: the start tap comes
while the first transcript is still on its way. The app's own ⌘V then passes
through the tap in the middle of the second dictation, and must not end it.
"""

from __future__ import annotations

import time

import pytest

from transcribe.coordinator import State
from transcribe.hotkey import KEY_RIGHT_CONTROL, HotkeySpec

from .conftest import pump, wait_for_the_users_clipboard, wait_until
from .harness import build_app, tap_key

FIRST = "The first sentence is about apples."
SECOND = "The second sentence is about oranges."

#: Not the default key: a copy of Transcribe that is already running on this
#: Mac would start listening too.
HOTKEY = HotkeySpec("modifier", KEY_RIGHT_CONTROL)


def _speak(app, tap) -> None:
    """Start a dictation and let its sentence play to the end."""
    tap()
    wait_until(lambda: app.coordinator.state is State.LISTENING, 5.0, "the pill to listen")
    wait_until(app.audio.speech_done.is_set, 20.0, "the sentence to be spoken")


def _dictate_twice(app, tap, landed) -> None:
    """`landed()` is all the text that has been inserted so far."""
    _speak(app, tap)
    tap()                                                  # end the first ...
    wait_until(lambda: app.coordinator.state is State.PROCESSING, 2.0, "the stop tap to count")
    pump(0.05)
    assert landed() == "", "the server beat the second tap, so this run proves nothing"
    tap()                                                  # ... and start the next
    wait_until(lambda: app.coordinator.state is State.LISTENING, 1.0, "the start tap to count")
    assert app.audio.running

    wait_until(lambda: "apples" in landed().lower(), 15.0, "the first sentence to land")
    # It landed without taking the pill or the microphone from the second.
    pump(0.3)
    assert app.coordinator.state is State.LISTENING
    assert app.audio.running
    assert app.overlay.state == "listening"

    wait_until(app.audio.speech_done.is_set, 20.0, "the second sentence to be spoken")
    assert "oranges" not in landed().lower()
    tap()
    wait_until(lambda: "oranges" in landed().lower(), 15.0, "the second sentence to land")
    text = landed().lower()
    print(f"\nlanded: {landed()!r}")
    assert text.index("apples") < text.index("oranges")
    assert text.count("apples") == 1 and text.count("oranges") == 1
    assert app.coordinator.state is State.IDLE
    assert len(app.history.all()) == 2


def test_two_dictations_in_a_row(nsapp, api_key, say, tmp_path, monkeypatch):
    import AppKit

    from transcribe import paste

    board = AppKit.NSPasteboard.pasteboardWithUniqueName()
    pasted: list[str] = []

    def note_command_v() -> bool:
        pasted.append(str(board.stringForType_("public.utf8-plain-text")))
        return True

    monkeypatch.setattr(paste, "_general_pasteboard", lambda: board)
    monkeypatch.setattr(paste, "_post_command_v", note_command_v)
    app = build_app(tmp_path, [say(FIRST), say(SECOND)], api_key)
    try:
        _dictate_twice(app, app.press_hotkey, lambda: " ".join(pasted))
    finally:
        app.close()
        board.releaseGlobally()


@pytest.fixture()
def tapped_app(target, clipboard, api_key, say, tmp_path):
    """The whole app with its event tap running and a text box in front."""
    app = build_app(tmp_path, [say(FIRST), say(SECOND)], api_key, hotkey=HOTKEY)
    try:
        assert app.engine.start(), "the event tap did not start"
        yield app
    finally:
        app.close()


def _tap() -> None:
    tap_key(KEY_RIGHT_CONTROL)


def test_two_dictations_in_a_row_with_the_real_key_and_a_real_text_box(
    tapped_app, target, clipboard
):
    _dictate_twice(tapped_app, _tap, target.text)
    wait_for_the_users_clipboard(clipboard)


def test_tapping_again_impatiently_does_not_lose_the_sentence(tapped_app, target):
    """Two quick taps read as "cancel": that must not reach the finished one."""
    _speak(tapped_app, _tap)
    _tap()
    pump(0.05)
    _tap()
    pump(0.15)
    _tap()
    wait_until(lambda: "apples" in target.text().lower(), 15.0, "the sentence to land")
    pump(1.0)
    assert target.text().lower().count("apples") == 1
    assert len(tapped_app.history.all()) == 1


def test_a_stopped_engine_lets_go_of_the_keyboard(target, clipboard):
    """Quitting used to leave a dead tap behind now and then: the next key was lost."""
    from transcribe import paste
    from transcribe.hotkey import EventTapEngine

    clipboard.clearContents()
    clipboard.setString_forType_("x", "public.utf8-plain-text")
    for attempt in range(1, 6):
        engine = EventTapEngine(spec=HOTKEY)
        assert engine.start(), "the event tap did not start"
        pump(0.1)
        engine.stop()
        assert paste._post_command_v(), target.refused
        wait_until(lambda: target.text() == "x" * attempt, 3.0, f"keystroke #{attempt} to arrive")


def test_the_microphone_can_be_reopened_at_once(needs_microphone):
    """Counts the blocks of audio that arrive; what is in them is thrown away."""
    from transcribe.audio import BLOCKSIZE, AudioCapture

    microphone = AudioCapture()
    try:
        for attempt in range(1, 4):
            blocks: list[int] = []
            began = time.monotonic()
            microphone.start(lambda pcm: blocks.append(len(pcm)), lambda level: None)
            opened = time.monotonic() - began
            time.sleep(0.5)
            microphone.stop()
            print(f"\nopening #{attempt}: {opened * 1000:.0f} ms, {len(blocks)} blocks", end="")
            assert len(blocks) >= 8, "0.5 s should bring about 12 blocks of 40 ms"
            assert set(blocks) == {BLOCKSIZE * 2}
    finally:
        microphone.close()
