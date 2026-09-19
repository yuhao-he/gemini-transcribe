#!/usr/bin/env python3
"""Stream a WAV file or the microphone to the Gemini Live API and print events.

PLAN.md §11. This is the only way to verify the API contract end to end, so it
is deliberately small and linear: connect, handshake, stream, end the turn,
wait for finals, print timings.

It imports `LiveProtocol` from the app rather than re-implementing the frames —
probing a *copy* of the protocol would verify nothing about what ships.

    python3 tools/probe_live.py --seconds 5
    python3 tools/probe_live.py --wav sample.wav
    python3 tools/probe_live.py --wav sample.wav --fast

Output:
    ~ partial hypothesis     (display only)
    = final transcript       (authoritative)
    # notes, timings, errors

Needs `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) in the environment; `--seconds`
also needs `sounddevice`. Everything else is stdlib + `websockets`.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from transcribe.live_client import (  # noqa: E402
    ENDPOINT,
    Failed,
    Final,
    GoAway,
    LiveProtocol,
    Partial,
    SetupComplete,
)

SAMPLE_RATE = 16_000
CHUNK_FRAMES = 640  # 40 ms
CHUNK_BYTES = CHUNK_FRAMES * 2
FINAL_WAIT = 6.0
SETUP_TIMEOUT = 10.0


def note(message: str) -> None:
    print(f"# {message}", flush=True)


# --------------------------------------------------------------------------
# PCM sources
# --------------------------------------------------------------------------


def pcm_from_wav(path: Path) -> bytes:
    """Read a WAV file as 16 kHz mono little-endian int16, resampling if needed."""
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    note(f"{path.name}: {rate} Hz, {channels} ch, {width * 8}-bit, {len(frames)} bytes")
    if width != 2:
        raise SystemExit(f"only 16-bit WAV files are supported (this one is {width * 8}-bit)")
    if channels == 1 and rate == SAMPLE_RATE:
        return frames

    import numpy  # only needed when a conversion is actually required

    samples = numpy.frombuffer(frames, dtype="<i2").astype(numpy.float32)
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    if rate != SAMPLE_RATE:
        target_len = int(round(len(samples) * SAMPLE_RATE / rate))
        source_x = numpy.arange(len(samples), dtype=numpy.float64)
        target_x = numpy.linspace(0, len(samples) - 1, target_len, dtype=numpy.float64)
        samples = numpy.interp(target_x, source_x, samples)
    note(f"resampled to {SAMPLE_RATE} Hz mono ({len(samples)} samples)")
    return numpy.clip(samples, -32768, 32767).astype("<i2").tobytes()


def pcm_from_microphone(seconds: float) -> bytes:
    """Record from the default input device. Needs sounddevice + Microphone access."""
    import sounddevice

    note(f"recording {seconds:g}s from the default microphone — speak now")
    recording = sounddevice.rec(
        int(seconds * SAMPLE_RATE), samplerate=SAMPLE_RATE, channels=1, dtype="int16"
    )
    sounddevice.wait()
    note("recording finished")
    return recording.tobytes()


def chunks(pcm: bytes) -> list[bytes]:
    return [pcm[i : i + CHUNK_BYTES] for i in range(0, len(pcm), CHUNK_BYTES)]


# --------------------------------------------------------------------------
# The probe
# --------------------------------------------------------------------------


async def receive_loop(socket, state: dict) -> None:
    """Print every event until the socket closes or the server says goodbye."""
    while True:
        try:
            frame = await socket.recv()
        except Exception as exc:
            note(f"socket closed: {exc}")
            return
        event = LiveProtocol.decode(frame)
        if isinstance(event, Partial):
            print(f"~ {event.text}", flush=True)
        elif isinstance(event, Final):
            if state["first_final_at"] is None:
                state["first_final_at"] = time.monotonic()
            state["finals"].append(event.text)
            print(f"= {event.text}", flush=True)
        elif isinstance(event, GoAway):
            note("server sent goAway")
            return
        elif isinstance(event, Failed):
            note(f"server error: {event.message}")
            state["error"] = event.message
            return
        elif event is None:
            note(f"unrecognised frame: {str(frame)[:200]}")


async def run(pcm: bytes, api_key: str, pace: bool) -> int:
    import websockets

    blocks = chunks(pcm)
    duration = len(pcm) / (SAMPLE_RATE * 2)
    note(f"{len(blocks)} chunks, {duration:.2f}s of audio")
    note(f"connecting to {ENDPOINT}")

    began = time.monotonic()
    async with websockets.connect(
        ENDPOINT,
        additional_headers={"x-goog-api-key": api_key},
        max_size=None,
        open_timeout=SETUP_TIMEOUT,
    ) as socket:
        note(f"connected in {(time.monotonic() - began) * 1000:.0f} ms")

        await socket.send(LiveProtocol.encode(LiveProtocol.setup_frame()))
        setup_began = time.monotonic()
        while True:
            frame = await asyncio.wait_for(socket.recv(), timeout=SETUP_TIMEOUT)
            event = LiveProtocol.decode(frame)
            if isinstance(event, SetupComplete):
                break
            if isinstance(event, Failed):
                note(f"setup refused: {event.message}")
                return 1
        note(f"setupComplete in {(time.monotonic() - setup_began) * 1000:.0f} ms")

        state: dict = {"finals": [], "error": None, "first_final_at": None}
        receiver = asyncio.create_task(receive_loop(socket, state))

        await socket.send(LiveProtocol.encode(LiveProtocol.activity_start_frame()))
        send_began = time.monotonic()
        for index, block in enumerate(blocks):
            await socket.send(LiveProtocol.encode(LiveProtocol.audio_frame(block)))
            if pace:
                # Keep wall-clock pace with the audio so the server sees a
                # realistic stream instead of a burst.
                target = send_began + (index + 1) * (CHUNK_FRAMES / SAMPLE_RATE)
                delay = target - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
        note(f"sent {len(blocks)} chunks in {time.monotonic() - send_began:.2f}s")

        await socket.send(LiveProtocol.encode(LiveProtocol.activity_end_frame()))
        end_at = time.monotonic()
        note("activityEnd sent — waiting for finals")

        deadline = end_at + FINAL_WAIT
        while not state["finals"] and state["error"] is None and time.monotonic() < deadline:
            if receiver.done():
                break
            await asyncio.sleep(0.05)
        receiver.cancel()

    if state["first_final_at"] is not None:
        note(f"first final {state['first_final_at'] - end_at:.2f}s after activityEnd")
    if state["error"]:
        note(f"FAILED: {state['error']}")
        return 1
    if not state["finals"]:
        note("FAILED: no final transcript arrived before the deadline")
        return 1
    transcript = " ".join(state["finals"]).strip()
    note("transcript:")
    print(transcript, flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--wav", type=Path, help="16-bit WAV file to stream")
    source.add_argument(
        "--seconds", type=float, default=5.0, help="record this long from the mic (default 5)"
    )
    parser.add_argument(
        "--fast", action="store_true", help="send as fast as possible instead of in real time"
    )
    args = parser.parse_args(argv)

    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        note("set GEMINI_API_KEY (or GOOGLE_API_KEY) and try again")
        return 2

    try:
        pcm = pcm_from_wav(args.wav) if args.wav else pcm_from_microphone(args.seconds)
    except FileNotFoundError:
        note(f"no such file: {args.wav}")
        return 2
    if not pcm:
        note("no audio to send")
        return 2

    try:
        return asyncio.run(run(pcm, api_key, pace=not args.fast))
    except KeyboardInterrupt:
        note("interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
