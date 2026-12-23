"""Gemini Live transcription over one WebSocket per dictation.

Three layers, in increasing impurity:

  * `LiveProtocol` — frame construction and decoding as pure functions over
    dicts/bytes. Every one of them is testable without a socket.
  * `LiveSession`  — the asyncio state machine for one dictation: connect,
    handshake, send pump, receive pump, finish, abort.
  * `LiveRunner`   — owns the background thread and its event loop, and hands
    the coordinator a synchronous, thread-safe `LiveHandle`.

Ported from Jot:
  reference/jot/JotCore/Sources/TranscriptionClient/Live/LiveProtocol.swift
  reference/jot/JotCore/Sources/TranscriptionClient/Live/LiveTranscriptionSession.swift
  reference/jot/JotCore/Sources/TranscriptionClient/Live/WebSocketTransport.swift
  reference/jot/JotCore/Sources/TranscriptionClient/Live/PCMRing.swift

Two invariants carried over verbatim because breaking either one loses the
user's words silently:

  1. `activityEnd` must never overtake the audio in front of it. The server
     finalizes on what it has received, so an end signal that jumps the queue
     truncates the last sentence. Control items therefore travel *in band*
     through the same queue as the audio wakeups, and the send pump drains the
     buffer completely before acting on one.
  2. `interimInputTranscription` is decoded **before** `inputTranscription`.
     A single frame may carry both, and treating an interim as final is the
     one mistake in this file that puts speculative text on the user's cursor.

No AppKit here. Callbacks (`on_partial`, `on_error`, and the `finish`
completion) are invoked **on the asyncio thread**; the coordinator hops to
main.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import socket
import threading
from dataclasses import dataclass
from typing import Any, Callable, Coroutine, Protocol

log = logging.getLogger("transcribe.live_client")

ENDPOINT = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
MODEL = "gemini-3.5-transcribe-live"
AUDIO_MIME = "audio/pcm;rate=16000"
#: Word-for-word output; the server's other mode, SMART, rewrites for polish.
TRANSCRIPTION_MODE = "VERBATIM"

#: 16 kHz mono int16.
BYTES_PER_SECOND = 32_000
#: How much audio may sit unsent before the oldest is dropped (PLAN.md §1).
BUFFER_SECONDS = 60.0

#: How long to go on listening for text after the server says the turn is over.
#: The text has always come first, in the same burst; this is only margin.
TURN_OVER_GRACE = 0.5


class LiveError(Exception):
    """The session produced nothing usable. The message is user-facing-ish."""


# --------------------------------------------------------------------------
# Events
# --------------------------------------------------------------------------


class LiveEvent:
    """Base for everything the server can say that we act on."""


@dataclass(frozen=True)
class SetupComplete(LiveEvent):
    """The credential was accepted. Audio sent before this is buffered, not lost."""


@dataclass(frozen=True)
class Partial(LiveEvent):
    """A speculative hypothesis. **Display only** — never the transcript."""

    text: str


@dataclass(frozen=True)
class Final(LiveEvent):
    """Authoritative text for a finished segment (verbatim: as spoken)."""

    text: str


@dataclass(frozen=True)
class TurnOver(LiveEvent):
    """The server is done with the turn we ended: any text has already been sent.

    When nobody spoke this is the *only* answer — there is no empty transcript.
    """


@dataclass(frozen=True)
class GoAway(LiveEvent):
    """The server is closing the session (the 10-minute cap, or its own reasons)."""


@dataclass(frozen=True)
class Failed(LiveEvent):
    """An error envelope. Terminal for the session."""

    message: str


# --------------------------------------------------------------------------
# LiveProtocol (pure)
# --------------------------------------------------------------------------


class LiveProtocol:
    """Frame construction and decoding. Every method is pure and static."""

    ENDPOINT = ENDPOINT
    MODEL = MODEL
    AUDIO_MIME = AUDIO_MIME

    @staticmethod
    def setup_frame(model: str = MODEL) -> dict[str, Any]:
        """The ONLY place a setup frame is constructed.

        VERBATIM is hard-coded: the transcript is what was said, word for
        word, with no rewriting. Dictation here often narrates a screen
        recording, and a model that tidies the sentence can also drop the
        half-sentence that explained the click.

        **Do not add `languageCodes` here.** Omitting the field is what the
        docs prescribe for automatic language detection, and Jot found that
        sending it changes the transcription mode silently (HTTP 200, no error).

        Manual VAD is not optional: turn boundaries come from the hotkey, so
        server-side voice detection would cut turns whenever the user pauses
        to think.
        """
        return {
            "setup": {
                "model": f"models/{model}",
                "generationConfig": {"responseModalities": ["TEXT"]},
                "inputAudioTranscription": {"mode": TRANSCRIPTION_MODE},
                "realtimeInputConfig": {"automaticActivityDetection": {"disabled": True}},
            }
        }

    @staticmethod
    def audio_frame(pcm: bytes) -> dict[str, Any]:
        return {
            "realtimeInput": {
                "audio": {
                    "data": base64.b64encode(pcm).decode("ascii"),
                    "mimeType": AUDIO_MIME,
                }
            }
        }

    @staticmethod
    def activity_start_frame() -> dict[str, Any]:
        return {"realtimeInput": {"activityStart": {}}}

    @staticmethod
    def activity_end_frame() -> dict[str, Any]:
        return {"realtimeInput": {"activityEnd": {}}}

    @staticmethod
    def encode(frame: dict[str, Any]) -> str:
        """One frame as the text payload the socket takes."""
        return json.dumps(frame)

    @staticmethod
    def decode(raw: str | bytes | bytearray) -> LiveEvent | None:
        """Decode one server frame; None for anything unrecognised.

        Returning None rather than raising is deliberate: an unknown message
        is not a reason to tear down a session that is otherwise transcribing
        someone's sentence.

        Both camelCase and snake_case spellings are accepted because the two
        documented clients disagree about which the socket speaks, and
        guessing wrong looks exactly like a model that transcribes nothing.
        """
        if isinstance(raw, (bytes, bytearray)):
            try:
                raw = bytes(raw).decode("utf-8")
            except UnicodeDecodeError:
                return None
        try:
            root = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(root, dict):
            return None

        if "setupComplete" in root or "setup_complete" in root:
            return SetupComplete()

        error = root.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            return Failed(message if isinstance(message, str) else "unknown live error")

        content = root.get("serverContent", root.get("server_content"))
        if isinstance(content, dict):
            if "goAway" in content or "go_away" in content:
                return GoAway()
            # Order matters — see the module docstring.
            text = _transcript_text(content, "interimInputTranscription", "interim_input_transcription")
            if text is not None:
                return Partial(text)
            text = _transcript_text(content, "inputTranscription", "input_transcription")
            if text is not None:
                return Final(text)

        if "goAway" in root or "go_away" in root:
            return GoAway()

        # Last: a frame that also carries text is that text, first and foremost.
        activity = root.get("voiceActivity", root.get("voice_activity"))
        if isinstance(activity, dict) and activity.get("type") == "ACTIVITY_END":
            return TurnOver()
        return None


def _transcript_text(content: dict[str, Any], camel: str, snake: str) -> str | None:
    node = content.get(camel, content.get(snake))
    if not isinstance(node, dict):
        return None
    text = node.get("text")
    if not isinstance(text, str) or not text:
        return None
    return text


# --------------------------------------------------------------------------
# Audio buffer
# --------------------------------------------------------------------------


class PCMBuffer:
    """The buffer between the audio thread and the socket.

    It exists because those two run at different speeds and only one of them
    is allowed to be slow. The socket never back-pressures the audio callback:
    when it stalls, audio is dropped here, from the oldest end, and *counted*.

    A dropped chunk means the transcript is missing words and no amount of
    reading it would reveal that — a transcript missing its opening seconds is
    perfectly fluent. Counting is what makes it checkable.

    Thread-safe; `append` is called from PortAudio's thread.
    """

    def __init__(self, seconds: float = BUFFER_SECONDS) -> None:
        self._capacity = max(BYTES_PER_SECOND, int(seconds * BYTES_PER_SECOND))
        self._lock = threading.Lock()
        self._chunks: list[bytes] = []
        self._queued = 0
        self._accepted = 0
        self._dropped = 0
        self._dropped_chunks = 0

    def append(self, chunk: bytes) -> None:
        """Never blocks. Drop-oldest: the newest audio is what is being spoken."""
        if not chunk:
            return
        with self._lock:
            self._chunks.append(chunk)
            self._queued += len(chunk)
            while self._queued > self._capacity and self._chunks:
                evicted = self._chunks.pop(0)
                self._queued -= len(evicted)
                self._dropped += len(evicted)
                self._dropped_chunks += 1

    def drain(self) -> list[bytes]:
        """Everything waiting, in order, leaving the buffer empty."""
        with self._lock:
            out = self._chunks
            self._chunks = []
            self._queued = 0
        return out

    def mark_accepted(self, byte_count: int) -> None:
        """Recorded only after `send` returned without raising."""
        with self._lock:
            self._accepted += byte_count

    @property
    def accepted_bytes(self) -> int:
        with self._lock:
            return self._accepted

    @property
    def did_drop(self) -> bool:
        with self._lock:
            return self._dropped > 0

    @property
    def dropped_chunks(self) -> int:
        with self._lock:
            return self._dropped_chunks

    def summary(self) -> str:
        with self._lock:
            seconds = self._dropped / BYTES_PER_SECOND
            return (
                f"accepted={self._accepted}B dropped={self._dropped}B "
                f"({seconds:.2f}s, {self._dropped_chunks} chunks)"
            )


# --------------------------------------------------------------------------
# Transport
# --------------------------------------------------------------------------


class Transport(Protocol):
    """The socket, behind a protocol so every failure mode is fakeable."""

    async def connect(self) -> None: ...
    async def send(self, payload: str) -> None: ...
    async def recv(self) -> str | bytes: ...
    async def close(self) -> None: ...


class WebSocketTransport:
    """The real socket (websockets 14 asyncio client).

    The credential goes in the `x-goog-api-key` HEADER, never `?key=`. The
    query form works, but a TLS-terminating proxy logs the request line,
    query string included, which writes the user's long-lived API key into
    whatever keeps those logs.
    """

    def __init__(self, api_key: str, endpoint: str = ENDPOINT, open_timeout: float = 10.0) -> None:
        self._api_key = api_key
        self._endpoint = endpoint
        self._open_timeout = open_timeout
        self._socket: Any = None

    async def connect(self) -> None:
        import websockets  # noqa: PLC0415 - keeps import cost off the app launch path

        self._socket = await websockets.connect(
            self._endpoint,
            additional_headers={"x-goog-api-key": self._api_key},
            max_size=None,
            open_timeout=self._open_timeout,
        )

    async def send(self, payload: str) -> None:
        if self._socket is None:
            raise LiveError("socket is not connected")
        await self._socket.send(payload)

    async def recv(self) -> str | bytes:
        if self._socket is None:
            raise LiveError("socket is not connected")
        return await self._socket.recv()

    async def close(self) -> None:
        socket, self._socket = self._socket, None
        if socket is not None:
            try:
                await socket.close()
            except Exception:  # pragma: no cover - closing a dead socket
                log.debug("socket close raised", exc_info=True)


TransportFactory = Callable[[str], Transport]


# --------------------------------------------------------------------------
# LiveSession
# --------------------------------------------------------------------------

_AUDIO_WAKE = "audio"
_END = "end"


class LiveSession:
    """One live transcription over one WebSocket. Lives on the asyncio loop.

    `enqueue` is the only method safe to call from another thread, and it is
    non-blocking by construction: it appends to `PCMBuffer` and pokes the
    loop. Everything else is a coroutine that runs on the loop.
    """

    def __init__(
        self,
        api_key: str,
        on_partial: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        *,
        transport_factory: TransportFactory | None = None,
        buffer_seconds: float = BUFFER_SECONDS,
        setup_timeout: float = 5.0,
    ) -> None:
        self._api_key = api_key
        self._on_partial = on_partial
        self._on_error = on_error
        self._transport_factory = transport_factory or (lambda key: WebSocketTransport(key))
        self._transport: Transport | None = None
        self._setup_timeout = setup_timeout

        self.buffer = PCMBuffer(buffer_seconds)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._commands: asyncio.Queue[str] | None = None

        self._send_task: asyncio.Task[None] | None = None
        self._receive_task: asyncio.Task[None] | None = None

        self._finals: list[str] = []
        self._failure: str | None = None
        self._did_setup = False
        self._activity_end_flushed = False
        #: Any words at all have come back, however tentative.
        self._heard_words = False
        #: Loop time at which the server closed a turn without a word in it.
        self._turn_over_at: float | None = None
        self._closed = False
        #: Set once `start()` has resolved, either way. `finish()` waits on it
        #: so a stop that lands mid-handshake does not report "no setup".
        self._ready = asyncio.Event()

    # -- from other threads -----------------------------------------------

    def enqueue(self, pcm: bytes) -> None:
        """Buffer audio. Called from PortAudio's thread. Never blocks or awaits.

        Audio enqueued before setup completes is buffered, not dropped.
        """
        self.buffer.append(pcm)
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._wake)
        except RuntimeError:  # loop shut down between the check and the call
            pass

    def _wake(self) -> None:
        """Poke the send pump. Runs on the asyncio thread."""
        if self._commands is not None and not self._closed:
            self._commands.put_nowait(_AUDIO_WAKE)

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        """Connect, handshake, and open the pumps. Raises `LiveError` on refusal."""
        self._loop = asyncio.get_running_loop()
        self._commands = asyncio.Queue()
        try:
            await self._start_inner()
        except LiveError as exc:
            self._record_failure(str(exc))
            await self._close()
            self._ready.set()
            self._report_error(str(exc))
            raise
        except Exception as exc:  # network, DNS, TLS, protocol
            if isinstance(exc, socket.gaierror):
                # DNS could not resolve the endpoint: the Mac is offline (or
                # its resolver is down), which reads better than errno 8.
                message = "connect failed: no internet connection"
            else:
                message = f"connect failed: {exc}"
            self._record_failure(message)
            await self._close()
            self._ready.set()
            self._report_error(message)
            raise LiveError(message) from exc
        self._ready.set()

    async def _start_inner(self) -> None:
        transport = self._transport_factory(self._api_key)
        self._transport = transport
        await transport.connect()
        await transport.send(LiveProtocol.encode(LiveProtocol.setup_frame()))

        # Wait for setupComplete, racing the clock on *each* receive. Checking
        # the deadline only between receives would bound nothing: a socket
        # that connects and then says nothing — a proxy holding the upgrade —
        # would park here for the transport's own timeout.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._setup_timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise LiveError("live setup timed out")
            try:
                frame = await asyncio.wait_for(transport.recv(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise LiveError("live setup timed out") from exc
            event = LiveProtocol.decode(frame)
            if isinstance(event, SetupComplete):
                self._did_setup = True
                break
            if isinstance(event, Failed):
                raise LiveError(f"live setup refused: {event.message}")
            if isinstance(event, GoAway):
                raise LiveError("server closed the session during setup")

        await transport.send(LiveProtocol.encode(LiveProtocol.activity_start_frame()))
        self._send_task = asyncio.create_task(self._run_send_pump())
        self._receive_task = asyncio.create_task(self._run_receive_pump())
        # Anything the audio thread buffered during the handshake goes now.
        self._wake()

    async def _run_send_pump(self) -> None:
        """Drain the buffer on every wake; `END` only after the audio ahead of it."""
        assert self._commands is not None
        transport = self._transport
        while not self._closed and transport is not None:
            command = await self._commands.get()
            if self._closed:
                return
            # Drain FIRST, on every command. This is what keeps activityEnd
            # behind the audio it must not overtake.
            for chunk in self.buffer.drain():
                try:
                    await transport.send(LiveProtocol.encode(LiveProtocol.audio_frame(chunk)))
                except Exception as exc:
                    self._record_failure(f"send failed: {exc}")
                    return
                self.buffer.mark_accepted(len(chunk))
            if command == _END:
                try:
                    await transport.send(LiveProtocol.encode(LiveProtocol.activity_end_frame()))
                except Exception as exc:
                    self._record_failure(f"activityEnd failed: {exc}")
                self._activity_end_flushed = True
                return

    async def _run_receive_pump(self) -> None:
        transport = self._transport
        while not self._closed and transport is not None:
            try:
                frame = await transport.recv()
            except Exception as exc:
                if not self._closed:
                    self._record_failure(f"receive failed: {exc}")
                return
            event = LiveProtocol.decode(frame)
            if event is None or isinstance(event, SetupComplete):
                continue
            if isinstance(event, Partial):
                self._heard_words = True
                self._emit_partial(event.text)
            elif isinstance(event, Final):
                self._finals.append(event.text)
            elif isinstance(event, TurnOver):
                # Taken to mean "nobody spoke" only as the answer to our own
                # activityEnd, and only if no words were heard. Otherwise a
                # transcript is due, and this must not cut the wait for it short.
                if self._activity_end_flushed and not self._heard_words:
                    self._turn_over_at = asyncio.get_running_loop().time()
            elif isinstance(event, GoAway):
                self._record_failure("server sent goAway")
                return
            elif isinstance(event, Failed):
                self._record_failure(event.message)
                return

    async def finish(self, deadline: float = 6.0) -> str:
        """End the turn and wait for the server's last word.

        Returns "" when the server heard the whole turn and nobody spoke.

        Call only after the audio capture has stopped — key-up is not the end
        of speech and the tail is still being delivered.
        """
        # A stop that lands mid-handshake must wait for it rather than report
        # "setup never completed" on a session that was about to work.
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=self._setup_timeout)
        except asyncio.TimeoutError:
            pass

        if not self._did_setup:
            reason = self._failure or "setup never completed"
            await self._close()
            raise LiveError(reason)
        if self._failure:
            reason = self._failure
            await self._close()
            raise LiveError(reason)

        assert self._commands is not None
        self._commands.put_nowait(_END)

        loop = asyncio.get_running_loop()
        flush_deadline = loop.time() + 2.0
        while (
            not self._activity_end_flushed
            and self._failure is None
            and loop.time() < flush_deadline
        ):
            await asyncio.sleep(0.02)
        if self._failure:
            reason = self._failure
            await self._close()
            raise LiveError(reason)
        if not self._activity_end_flushed:
            await self._close()
            raise LiveError("activityEnd never flushed")

        # A final may already have arrived. Otherwise wait, briefly.
        final_deadline = loop.time() + deadline
        while not self._finals and self._failure is None and loop.time() < final_deadline:
            if self._turn_over_at is not None:
                # Nothing was said. Waiting out the deadline would hold up the
                # next dictation's text for seconds, for nothing.
                final_deadline = min(final_deadline, self._turn_over_at + TURN_OVER_GRACE)
            await asyncio.sleep(0.03)
        dropped = self.buffer.did_drop
        dropped_chunks = self.buffer.dropped_chunks
        log.info("live session ended: %s", self.buffer.summary())
        failure = self._failure
        finals = list(self._finals)
        await self._close()

        if failure:
            raise LiveError(failure)
        if not finals and self._turn_over_at is None:
            raise LiveError("no final transcript before deadline")
        if dropped:
            raise LiveError(f"dropped {dropped_chunks} audio chunks — the stream is truncated")
        if not finals:
            return ""
        joined = " ".join(finals).strip()
        if not joined:
            raise LiveError("the final transcript was empty")
        return joined

    def abort(self) -> None:
        """Tear down without waiting. Idempotent — several paths call it twice.

        Runs on the asyncio thread; schedules the socket close as a task.
        """
        if self._closed:
            return
        self._closed = True
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        loop.create_task(self._close())

    async def _close(self) -> None:
        """Cancel the pumps and close the socket. Safe to call repeatedly."""
        self._closed = True
        for task in (self._send_task, self._receive_task):
            if task is not None and not task.done():
                task.cancel()
        self._send_task = None
        self._receive_task = None
        if self._commands is not None:
            # Unblock a send pump parked on get() so cancellation lands fast.
            self._commands.put_nowait(_END)
        transport, self._transport = self._transport, None
        if transport is not None:
            await transport.close()
        self._ready.set()

    # -- callbacks (asyncio thread) ---------------------------------------

    def _emit_partial(self, text: str) -> None:
        if self._on_partial is None:
            return
        try:
            self._on_partial(text)
        except Exception:  # pragma: no cover
            log.exception("on_partial callback failed")

    def _report_error(self, message: str) -> None:
        if self._on_error is None:
            return
        try:
            self._on_error(message)
        except Exception:  # pragma: no cover
            log.exception("on_error callback failed")

    def _record_failure(self, why: str) -> None:
        if self._failure is None:
            self._failure = why
            log.warning("live session failure: %s", why)


# --------------------------------------------------------------------------
# LiveRunner / LiveHandle
# --------------------------------------------------------------------------

FinishCallback = Callable[[str | None, str | None], None]


class LiveHandle:
    """A running session, seen from the main thread. Every method is thread-safe."""

    def __init__(self, session: LiveSession, loop: asyncio.AbstractEventLoop) -> None:
        self._session = session
        self._loop = loop

    def enqueue(self, pcm: bytes) -> None:
        """Called from the audio thread; non-blocking."""
        self._session.enqueue(pcm)

    def finish(self, callback: FinishCallback, deadline: float = 6.0) -> None:
        """Ask for the final transcript.

        `callback(text, error)` — exactly one of the two is None — is invoked
        **on the asyncio thread**; the coordinator hops to main. It is always
        invoked, exactly once: later dictations wait their turn behind this one.
        """

        async def run() -> None:
            try:
                text = await self._session.finish(deadline)
            except LiveError as exc:
                _safe_call(callback, None, str(exc))
            except Exception as exc:  # pragma: no cover - defensive
                log.exception("live finish failed")
                _safe_call(callback, None, str(exc))
            else:
                _safe_call(callback, text, None)

        if not self._schedule(run()):
            _safe_call(callback, None, "the connection is gone")

    def abort(self) -> None:
        """Tear down now. Idempotent and safe after `finish`."""
        try:
            self._loop.call_soon_threadsafe(self._session.abort)
        except RuntimeError:
            pass

    def _schedule(self, coro: Coroutine[Any, Any, None]) -> bool:
        """Run ``coro`` on the live loop. False if that loop no longer exists."""
        try:
            asyncio.run_coroutine_threadsafe(coro, self._loop)
        except RuntimeError:
            log.warning("live loop is gone; dropping request")
            coro.close()
            return False
        return True


def _safe_call(callback: FinishCallback, text: str | None, error: str | None) -> None:
    try:
        callback(text, error)
    except Exception:  # pragma: no cover
        log.exception("live finish callback failed")


class LiveRunner:
    """Owns the one background thread and event loop the sockets live on.

    `start_session` returns immediately with a `LiveHandle`; the connection
    happens in the background and audio may be enqueued right away.
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def start(self) -> None:
        """Spawn the loop thread. Idempotent."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._thread_main, name="transcribe.live", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()
                self._loop = None

    def stop(self, timeout: float = 2.0) -> None:
        loop, self._loop = self._loop, None
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=timeout)

    def start_session(
        self,
        api_key: str,
        on_partial: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        *,
        transport_factory: TransportFactory | None = None,
    ) -> LiveHandle:
        """Open a session. Returns at once; the handshake runs in the background.

        `on_partial` and `on_error` are invoked on the asyncio thread.
        """
        self.start()
        loop = self._loop
        if loop is None:
            raise LiveError("the live runner failed to start")
        session = LiveSession(
            api_key,
            on_partial=on_partial,
            on_error=on_error,
            transport_factory=transport_factory,
        )
        # The session must know its loop before any audio arrives, and
        # `enqueue` may be called before `start()` has run on the loop.
        session._loop = loop  # noqa: SLF001 - same module, deliberate handoff

        async def run_start() -> None:
            try:
                await session.start()
            except LiveError as exc:
                log.warning("live session did not start: %s", exc)

        asyncio.run_coroutine_threadsafe(run_start(), loop)
        return LiveHandle(session, loop)
