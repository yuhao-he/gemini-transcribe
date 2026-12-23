"""Microphone capture: 16 kHz mono int16 in 40 ms blocks.

PLAN.md §2. One `sounddevice.RawInputStream` feeds two callbacks: raw PCM for
the live socket and a 0…1 level for the waveform. The level curve is this
app's own (a linear dBFS ramp) rather than Jot's compressive
`AudioLevelCurve` (`reference/jot/JotCore/Sources/AudioEngine/AudioLevelCurve.swift`):
equal steps are equal differences in loudness, which `SpeechOnset` relies on to
tell a voice from the room it is in.

`sounddevice` (and therefore PortAudio) is imported lazily inside `start()`,
so importing this module costs nothing and works on a machine with no audio
stack — which is what lets the test suite import the package.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any, Callable

log = logging.getLogger("transcribe.audio")

SAMPLE_RATE = 16_000
CHANNELS = 1
DTYPE = "int16"
#: 640 frames = 40 ms at 16 kHz, so levels arrive at 25 Hz.
BLOCKSIZE = 640

#: Linear dBFS→level ramp (PLAN.md §2).
LEVEL_FLOOR_DB = -50.0
LEVEL_CEILING_DB = -10.0

#: If opening the stream takes longer than this, keep it alive between
#: dictations instead of paying the cost again.
SLOW_START_SECONDS = 0.150

_FULL_SCALE = 32768.0

ChunkCallback = Callable[[bytes], None]
LevelCallback = Callable[[float], None]


class AudioError(Exception):
    """The microphone could not be opened or read. The message is user-facing."""


def level_from_dbfs(dbfs: float) -> float:
    """Map dBFS onto 0…1, linearly from −50 dB to −10 dB, clamped."""
    if dbfs <= LEVEL_FLOOR_DB:
        return 0.0
    if dbfs >= LEVEL_CEILING_DB:
        return 1.0
    return (dbfs - LEVEL_FLOOR_DB) / (LEVEL_CEILING_DB - LEVEL_FLOOR_DB)


def level_from_pcm(pcm: bytes) -> float:
    """RMS of a little-endian int16 block, as a 0…1 level.

    Called on PortAudio's thread 25 times a second, so it uses numpy for the
    sum of squares rather than a Python loop over 640 samples.
    """
    import numpy  # noqa: PLC0415 - kept out of module import for symmetry with sounddevice

    if len(pcm) < 2:
        return 0.0
    samples = numpy.frombuffer(pcm, dtype="<i2")
    if samples.size == 0:
        return 0.0
    rms = float(numpy.sqrt(numpy.mean(numpy.square(samples.astype("float32"))))) / _FULL_SCALE
    if rms <= 0.0:
        return 0.0
    return level_from_dbfs(20.0 * math.log10(rms))


class SpeechOnset:
    """Notices that someone has started to talk, from the level of each block.

    Loud is relative: what counts is a rise above the quietest block so far,
    so a fan or a café is not speech, and a soft voice in a quiet room is. It
    also has to last: a key click fills one or two blocks, a syllable more.
    """

    #: How far a voice stands out from the room, on the 0…1 ramp (6 dB).
    RISE = 0.15
    #: For how many blocks in a row (120 ms).
    BLOCKS = 3
    #: No room is taken to be louder than this (−36 dBFS), so that someone who
    #: is already talking when the microphone opens is noticed as well.
    LOUDEST_ROOM = 0.35

    def __init__(self) -> None:
        self._room = self.LOUDEST_ROOM
        self._loud_blocks = 0

    def feed(self, level: float) -> bool:
        """Take the next block's level. True when that makes it speech."""
        self._room = min(self._room, level)
        loud = level >= self._room + self.RISE
        self._loud_blocks = self._loud_blocks + 1 if loud else 0
        return self._loud_blocks >= self.BLOCKS


class AudioCapture:
    """One microphone stream, started and stopped per dictation.

    Threading: `on_chunk` and `on_level` are called from **PortAudio's own
    thread**, roughly every 40 ms. They must not block and must not touch
    AppKit; `on_chunk` goes straight into `LiveHandle.enqueue` (which only
    appends to a buffer) and `on_level` hops to main.

    `start()`/`stop()` are called from the main thread. The callback reads the
    two callback slots without taking the lock — plain attribute reads are
    atomic, and taking a lock the main thread holds would stall the audio
    device.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stream: Any = None
        self._on_chunk: ChunkCallback | None = None
        self._on_level: LevelCallback | None = None
        self._running = False
        #: Set once we have measured a slow open; see SLOW_START_SECONDS.
        self._keep_stream_open = False

    @property
    def running(self) -> bool:
        return self._running

    def start(self, on_chunk: ChunkCallback, on_level: LevelCallback) -> None:
        """Begin capturing. Raises `AudioError` if the device refuses.

        The stream is opened lazily here — the first dictation pays for
        PortAudio's initialisation, not app launch.
        """
        with self._lock:
            if self._running:
                return
            if self._stream is None:
                self._stream = self._open_stream()
            stream = self._stream
            self._on_chunk = on_chunk
            self._on_level = on_level
        try:
            stream.start()
        except Exception as exc:
            self._on_chunk = None
            self._on_level = None
            self._discard_stream()
            raise AudioError(f"Couldn't start the microphone — {exc}") from exc
        self._running = True

    def stop(self) -> None:
        """Stop capturing. Returns once PortAudio has delivered its last block.

        Safe to call when not running.
        """
        with self._lock:
            stream = self._stream
            self._running = False
            self._on_chunk = None
            self._on_level = None
        if stream is None:
            return
        try:
            stream.stop()
        except Exception as exc:  # pragma: no cover - device unplugged mid-stream
            log.warning("stopping the audio stream failed: %s", exc)
        if not self._keep_stream_open:
            self._discard_stream()

    def close(self) -> None:
        """Release the device entirely (app teardown)."""
        self.stop()
        self._discard_stream()

    # -- internals --------------------------------------------------------

    def _open_stream(self) -> Any:
        """Create the RawInputStream. Lock held; raises `AudioError`."""
        try:
            import sounddevice  # noqa: PLC0415 - lazy: needs PortAudio present
        except Exception as exc:  # ImportError, OSError from a missing PortAudio
            raise AudioError(f"Audio support is unavailable — {exc}") from exc

        began = time.monotonic()
        try:
            stream = sounddevice.RawInputStream(
                samplerate=SAMPLE_RATE,
                channels=CHANNELS,
                dtype=DTYPE,
                blocksize=BLOCKSIZE,
                callback=self._stream_callback,
            )
        except Exception as exc:  # sounddevice.PortAudioError and friends
            raise AudioError(f"Couldn't open the microphone — {exc}") from exc
        elapsed = time.monotonic() - began
        self._keep_stream_open = elapsed > SLOW_START_SECONDS
        log.info(
            "audio stream opened in %.0f ms (%s between dictations)",
            elapsed * 1000,
            "cached" if self._keep_stream_open else "recreated",
        )
        return stream

    def _discard_stream(self) -> None:
        with self._lock:
            stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.close()
        except Exception as exc:  # pragma: no cover
            log.warning("closing the audio stream failed: %s", exc)

    def _stream_callback(self, indata: Any, frames: int, time_info: Any, status: Any) -> None:
        """PortAudio's callback. **Runs on PortAudio's thread**, every 40 ms.

        Must never raise: an exception here aborts the stream and the user
        loses the rest of the sentence with no message.
        """
        try:
            if status:
                log.debug("audio status: %s", status)
            on_chunk = self._on_chunk
            if on_chunk is None:
                return
            pcm = bytes(indata)
            on_chunk(pcm)
            on_level = self._on_level
            if on_level is not None:
                on_level(level_from_pcm(pcm))
        except Exception:  # pragma: no cover - the stream must survive
            log.exception("audio callback failed")
