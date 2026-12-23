"""The real Gemini endpoint, in VERBATIM mode, through the app's own client."""

from __future__ import annotations

import re
import threading
import time

from .harness import CHUNK_BYTES, CHUNK_SECONDS


def test_real_server_returns_a_verbatim_transcript(api_key, speech_pcm):
    from transcribe.live_client import TRANSCRIPTION_MODE, LiveRunner

    assert TRANSCRIPTION_MODE == "VERBATIM"

    runner = LiveRunner()
    runner.start()
    partials: list[str] = []
    errors: list[str] = []
    done = threading.Event()
    result: dict[str, str | None] = {}
    try:
        handle = runner.start_session(api_key, partials.append, errors.append)
        # Real time, like a microphone: the server's interim hypotheses and
        # its activity handling both depend on the pacing.
        next_at = time.monotonic()
        for offset in range(0, len(speech_pcm), CHUNK_BYTES):
            handle.enqueue(speech_pcm[offset : offset + CHUNK_BYTES])
            next_at += CHUNK_SECONDS
            delay = next_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)

        def finished(text, error):
            result["text"], result["error"] = text, error
            done.set()

        handle.finish(finished)
        assert done.wait(20.0), "the live session never finished"
    finally:
        runner.stop()

    assert not errors, errors
    assert result["error"] is None, result["error"]
    text = result["text"] or ""
    lowered = text.lower()
    print(f"\ntranscript: {text!r}\npartials: {len(partials)}")

    # The content arrived ...
    assert "blue button" in lowered
    assert "settings" in lowered
    # ... live, while "speaking" ...
    assert partials, "no interim hypotheses were streamed"
    # ... and word for word: the fillers SMART mode would remove are still there.
    fillers = re.findall(r"\b(um+|uh+)\b", lowered)
    assert fillers, f"expected spoken fillers in a verbatim transcript, got {text!r}"


def test_a_turn_in_which_nobody_spoke_is_answered_at_once(api_key):
    """The next dictation's text waits for this answer, so it must not take 6 s."""
    from transcribe.live_client import LiveRunner

    runner = LiveRunner()
    runner.start()
    done = threading.Event()
    result: dict[str, object] = {}
    try:
        handle = runner.start_session(api_key, lambda text: None, lambda message: None)
        for _ in range(25):                    # one second of an open microphone
            handle.enqueue(bytes(CHUNK_BYTES))
            time.sleep(CHUNK_SECONDS)

        def finished(text, error):
            result.update(text=text, error=error, took=time.monotonic() - began)
            done.set()

        began = time.monotonic()
        handle.finish(finished)
        assert done.wait(20.0), "the live session never finished"
    finally:
        runner.stop()

    print(f"\nanswered after {result['took']:.2f} s")
    assert (result["text"], result["error"]) == ("", None)
    assert result["took"] < 3.0
