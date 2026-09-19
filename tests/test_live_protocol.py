"""Frame encoding/decoding and the session's ordering guarantees.

No network: `LiveSession` is driven through a scripted fake transport.
"""

from __future__ import annotations

import asyncio
import base64
import json

import pytest

from transcribe.live_client import (
    BYTES_PER_SECOND,
    ENDPOINT,
    Failed,
    Final,
    GoAway,
    LiveError,
    LiveProtocol,
    LiveSession,
    Partial,
    PCMBuffer,
    SetupComplete,
)

# --------------------------------------------------------------------------
# Frames
# --------------------------------------------------------------------------


def test_endpoint_is_the_bidi_generate_content_socket():
    assert ENDPOINT.startswith("wss://generativelanguage.googleapis.com/ws/")
    assert ENDPOINT.endswith("GenerativeService.BidiGenerateContent")


def test_setup_frame_shape():
    frame = LiveProtocol.setup_frame()
    assert frame == {
        "setup": {
            "model": "models/gemini-3.5-transcribe-live",
            "generationConfig": {"responseModalities": ["TEXT"]},
            "inputAudioTranscription": {"mode": "SMART"},
            "realtimeInputConfig": {"automaticActivityDetection": {"disabled": True}},
        }
    }


def test_setup_frame_never_carries_language_codes():
    # Sending languageCodes next to mode:SMART silently downgrades the output
    # to VERBATIM with no error of any kind. Guard it in a test, forever.
    encoded = LiveProtocol.encode(LiveProtocol.setup_frame())
    assert "languageCodes" not in encoded
    assert "language_codes" not in encoded


def test_setup_frame_disables_automatic_activity_detection():
    detection = LiveProtocol.setup_frame()["setup"]["realtimeInputConfig"]
    assert detection["automaticActivityDetection"]["disabled"] is True


def test_audio_frame_base64_encodes_the_pcm():
    pcm = b"\x00\x01\x02\x03"
    frame = LiveProtocol.audio_frame(pcm)
    audio = frame["realtimeInput"]["audio"]
    assert base64.b64decode(audio["data"]) == pcm
    assert audio["mimeType"] == "audio/pcm;rate=16000"


def test_activity_frames():
    assert LiveProtocol.activity_start_frame() == {"realtimeInput": {"activityStart": {}}}
    assert LiveProtocol.activity_end_frame() == {"realtimeInput": {"activityEnd": {}}}


def test_encode_produces_parseable_json():
    assert json.loads(LiveProtocol.encode({"a": 1})) == {"a": 1}


# --------------------------------------------------------------------------
# decode
# --------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["setupComplete", "setup_complete"])
def test_decode_setup_complete_both_spellings(key):
    assert isinstance(LiveProtocol.decode(json.dumps({key: {}})), SetupComplete)


@pytest.mark.parametrize("outer", ["serverContent", "server_content"])
@pytest.mark.parametrize("inner", ["interimInputTranscription", "interim_input_transcription"])
def test_decode_partial_both_spellings(outer, inner):
    raw = json.dumps({outer: {inner: {"text": "hello"}}})
    assert LiveProtocol.decode(raw) == Partial("hello")


@pytest.mark.parametrize("outer", ["serverContent", "server_content"])
@pytest.mark.parametrize("inner", ["inputTranscription", "input_transcription"])
def test_decode_final_both_spellings(outer, inner):
    raw = json.dumps({outer: {inner: {"text": "hello world"}}})
    assert LiveProtocol.decode(raw) == Final("hello world")


def test_interim_is_checked_before_final():
    # One frame carrying both must decode as the PARTIAL. Treating an interim
    # as final is what puts speculative text on the user's cursor.
    raw = json.dumps(
        {
            "serverContent": {
                "interimInputTranscription": {"text": "speculative"},
                "inputTranscription": {"text": "authoritative"},
            }
        }
    )
    assert LiveProtocol.decode(raw) == Partial("speculative")


def test_decode_error_envelope():
    raw = json.dumps({"error": {"message": "quota exceeded"}})
    assert LiveProtocol.decode(raw) == Failed("quota exceeded")


def test_decode_error_envelope_without_message():
    assert LiveProtocol.decode(json.dumps({"error": {}})) == Failed("unknown live error")


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps({"goAway": {}}),
        json.dumps({"go_away": {}}),
        json.dumps({"serverContent": {"goAway": {}}}),
        json.dumps({"serverContent": {"go_away": {}}}),
    ],
)
def test_decode_go_away(raw):
    assert isinstance(LiveProtocol.decode(raw), GoAway)


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps({"somethingNew": {"nested": True}}),
        json.dumps({"serverContent": {}}),
        json.dumps({"serverContent": {"inputTranscription": {"text": ""}}}),
        json.dumps({"serverContent": {"inputTranscription": {}}}),
        json.dumps([1, 2, 3]),
        json.dumps("a string"),
        "not json at all",
        "",
        b"\xff\xfe\x00",
    ],
)
def test_unknown_or_broken_frames_decode_to_none(raw):
    assert LiveProtocol.decode(raw) is None


def test_decode_accepts_bytes():
    raw = json.dumps({"serverContent": {"inputTranscription": {"text": "bytes"}}}).encode()
    assert LiveProtocol.decode(raw) == Final("bytes")


# --------------------------------------------------------------------------
# PCMBuffer
# --------------------------------------------------------------------------


def test_buffer_keeps_order_and_counts_accepted_bytes():
    buffer = PCMBuffer(seconds=1.0)
    buffer.append(b"aa")
    buffer.append(b"bb")
    assert buffer.drain() == [b"aa", b"bb"]
    assert buffer.drain() == []
    buffer.mark_accepted(4)
    assert buffer.accepted_bytes == 4
    assert buffer.did_drop is False


def test_buffer_drops_oldest_when_full_and_says_so():
    buffer = PCMBuffer(seconds=1.0)  # 32,000 bytes
    chunk = b"\x00" * BYTES_PER_SECOND
    buffer.append(chunk)
    buffer.append(b"\x01" * 100)
    assert buffer.did_drop is True
    assert buffer.dropped_chunks == 1
    assert buffer.drain() == [b"\x01" * 100]


def test_empty_chunks_are_ignored():
    buffer = PCMBuffer()
    buffer.append(b"")
    assert buffer.drain() == []


# --------------------------------------------------------------------------
# LiveSession, over a fake transport
# --------------------------------------------------------------------------


class FakeTransport:
    """A scripted socket. Everything sent is recorded; replies are queued."""

    def __init__(self, *, answer_setup: bool = True, refuse: str | None = None) -> None:
        self.sent: list[dict] = []
        self.closed = False
        self.connected = False
        self._answer_setup = answer_setup
        self._refuse = refuse
        self._incoming: asyncio.Queue[str] = asyncio.Queue()

    async def connect(self) -> None:
        self.connected = True

    async def send(self, payload: str) -> None:
        frame = json.loads(payload)
        self.sent.append(frame)
        if "setup" in frame:
            if self._refuse is not None:
                self.push({"error": {"message": self._refuse}})
            elif self._answer_setup:
                self.push({"setupComplete": {}})

    async def recv(self) -> str:
        return await self._incoming.get()

    async def close(self) -> None:
        self.closed = True

    def push(self, frame: dict) -> None:
        self._incoming.put_nowait(json.dumps(frame))

    # -- assertions helpers ----------------------------------------------

    def kinds(self) -> list[str]:
        """The wire order, as short names: setup/start/audio/end."""
        out = []
        for frame in self.sent:
            if "setup" in frame:
                out.append("setup")
                continue
            realtime = frame.get("realtimeInput", {})
            if "activityStart" in realtime:
                out.append("start")
            elif "activityEnd" in realtime:
                out.append("end")
            elif "audio" in realtime:
                out.append("audio")
        return out


def _session(transport: FakeTransport, **kwargs) -> LiveSession:
    return LiveSession("test-key", transport_factory=lambda key: transport, **kwargs)


def test_start_sends_setup_then_activity_start():
    async def scenario():
        transport = FakeTransport()
        session = _session(transport)
        await session.start()
        session.abort()
        await asyncio.sleep(0.02)
        return transport

    transport = asyncio.run(scenario())
    assert transport.connected is True
    assert transport.kinds() == ["setup", "start"]


def test_finish_returns_the_joined_finals():
    async def scenario():
        transport = FakeTransport()
        session = _session(transport)
        await session.start()
        transport.push({"serverContent": {"inputTranscription": {"text": "Hello there."}}})
        transport.push({"serverContent": {"inputTranscription": {"text": "How are you?"}}})
        await asyncio.sleep(0.05)
        text = await session.finish(deadline=1.0)
        return text, transport

    text, transport = asyncio.run(scenario())
    assert text == "Hello there. How are you?"
    assert transport.closed is True


def test_activity_end_never_overtakes_the_audio():
    async def scenario():
        transport = FakeTransport()
        session = _session(transport)
        await session.start()
        for _ in range(3):
            session.enqueue(b"\x01\x02" * 320)
        transport.push({"serverContent": {"inputTranscription": {"text": "done"}}})
        await session.finish(deadline=1.0)
        return transport.kinds()

    kinds = asyncio.run(scenario())
    assert kinds[0] == "setup"
    assert kinds[1] == "start"
    assert kinds[-1] == "end"
    assert kinds.count("audio") == 3
    # every audio frame is ahead of the end frame
    assert kinds.index("end") == len(kinds) - 1


def test_audio_enqueued_before_setup_completes_is_buffered_not_dropped():
    async def scenario():
        transport = FakeTransport()
        session = _session(transport)
        session.enqueue(b"\x07\x08" * 320)  # before start() even runs
        await session.start()
        transport.push({"serverContent": {"inputTranscription": {"text": "ok"}}})
        await session.finish(deadline=1.0)
        return transport.kinds()

    assert asyncio.run(scenario()).count("audio") == 1


def test_partials_reach_the_callback_and_never_the_transcript():
    seen: list[str] = []

    async def scenario():
        transport = FakeTransport()
        session = _session(transport, on_partial=seen.append)
        await session.start()
        transport.push({"serverContent": {"interimInputTranscription": {"text": "spec"}}})
        transport.push({"serverContent": {"inputTranscription": {"text": "real"}}})
        await asyncio.sleep(0.05)
        return await session.finish(deadline=1.0)

    assert asyncio.run(scenario()) == "real"
    assert seen == ["spec"]


def test_finish_without_a_final_raises():
    async def scenario():
        transport = FakeTransport()
        session = _session(transport)
        await session.start()
        await session.finish(deadline=0.1)

    with pytest.raises(LiveError, match="no final transcript"):
        asyncio.run(scenario())


def test_go_away_is_a_failure():
    async def scenario():
        transport = FakeTransport()
        session = _session(transport)
        await session.start()
        transport.push({"goAway": {}})
        await asyncio.sleep(0.05)
        await session.finish(deadline=0.2)

    with pytest.raises(LiveError, match="goAway"):
        asyncio.run(scenario())


def test_setup_refusal_raises_and_reports():
    errors: list[str] = []

    async def scenario():
        transport = FakeTransport(refuse="API key not valid")
        session = _session(transport, on_error=errors.append)
        await session.start()

    with pytest.raises(LiveError, match="API key not valid"):
        asyncio.run(scenario())
    assert errors and "API key not valid" in errors[0]


def test_setup_timeout_raises_promptly():
    async def scenario():
        transport = FakeTransport(answer_setup=False)
        session = _session(transport, setup_timeout=0.1)
        await session.start()

    with pytest.raises(LiveError, match="timed out"):
        asyncio.run(scenario())


def test_dropped_audio_disqualifies_the_transcript():
    async def scenario():
        transport = FakeTransport()
        session = _session(transport, buffer_seconds=0.05)
        await session.start()
        # Overflow the buffer while the pump is not draining it.
        session.buffer.append(b"\x00" * BYTES_PER_SECOND)
        session.buffer.append(b"\x00" * BYTES_PER_SECOND)
        transport.push({"serverContent": {"inputTranscription": {"text": "truncated"}}})
        await asyncio.sleep(0.05)
        await session.finish(deadline=0.5)

    with pytest.raises(LiveError, match="truncated"):
        asyncio.run(scenario())


def test_abort_is_idempotent_and_closes_the_socket():
    async def scenario():
        transport = FakeTransport()
        session = _session(transport)
        await session.start()
        session.abort()
        session.abort()
        await asyncio.sleep(0.05)
        return transport.closed

    assert asyncio.run(scenario()) is True


def test_abort_before_start_is_harmless():
    transport = FakeTransport()
    session = _session(transport)
    session.abort()
    session.abort()
    assert transport.closed is False
