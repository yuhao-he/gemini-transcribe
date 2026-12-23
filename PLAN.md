# Transcribe — Python macOS dictation app (spec)

A menu-bar dictation app for macOS in Python. Tap a hotkey, speak, watch the live
transcript in a pill next to the mouse, tap again to paste the polished text
at the cursor. Always uses Gemini 3.5 Transcribe Live in VERBATIM mode.

Design (colors, geometry, motion) is ported from the Jot reference app; the
relevant Jot sources are checked out at `reference/jot/` (read-only, Apache-2.0).
When this spec and Jot disagree on *behaviour*, this spec wins. When it is
silent on *visuals*, copy Jot.

## 0. Runtime and constraints

- Python: `/opt/anaconda3/bin/python3` (3.12). Already installed there: `pyobjc` 11.1
  (Cocoa + Quartz), `websockets` 14.1, `pynput`. Must install: `sounddevice`
  (PortAudio is present via Homebrew). Do NOT add other GUI toolkits; everything
  visual is AppKit via PyObjC. No `rumps`.
- One process. AppKit runs on the main thread (`NSApplication` run loop,
  `NSApplicationActivationPolicyAccessory` so there is no Dock icon). A single
  background thread owns an `asyncio` loop for the WebSocket. The audio callback
  runs on PortAudio's thread. Global hotkeys run a `CGEventTap` on their own
  thread. All UI mutation must hop to the main thread
  (`PyObjCTools.AppHelper.callAfter`).
- API key: read `GEMINI_API_KEY`, falling back to `GOOGLE_API_KEY`. If neither is
  set, the app still launches, the menu-bar icon shows the attention state, the
  status line says "Set GEMINI_API_KEY and relaunch", and dictation shows the
  error pill. Never prompt for the key in-app.
- Permissions: the process needs Microphone and Accessibility (for the event tap
  and synthetic ⌘V). Because this is a bare Python process, macOS attributes the
  permission to the terminal app that launched it. The README must say this.
  Detect missing Accessibility via `AXIsProcessTrustedWithOptions` and, when it
  is missing, show a one-time `NSAlert` explaining what to grant, then continue
  (the app is useless without it but must not crash).
- Data dir: `~/Library/Application Support/Transcribe/` with `settings.json`
  and `history.jsonl`.
- Repo layout (package `transcribe/` under the project root, plus `tests/`,
  `tools/`, `run.sh`, `requirements.txt`, `README.md`):

```
transcribe/
  __init__.py
  main.py            entry: builds everything, runs NSApplication
  config.py          paths, Settings dataclass, load/save JSON, api key lookup
  design.py          tokens: colors, fonts, radii, spacing, motion
  live_client.py     LiveProtocol (pure) + LiveSession (asyncio) + LiveRunner (thread)
  audio.py           AudioCapture (sounddevice) → pcm chunks + level
  hotkey.py          HotkeySpec, HotkeyGrammar (pure), EventTapEngine (CGEventTap)
  paste.py           PasteInserter (clipboard swap + ⌘V + timed restore)
  history.py         HistoryStore (jsonl)
  overlay.py         OverlayController (NSPanel next to the mouse) + views
  statusbar.py       StatusItemController (NSStatusItem + menu + animated glyph)
  settings_window.py SettingsWindowController (hotkey recorder + history table)
  coordinator.py     DictationCoordinator: the state machine that wires it all
tests/
  test_live_protocol.py
  test_hotkey_grammar.py
  test_paste.py       (pure parts only)
  test_history.py
tools/
  probe_live.py      CLI: stream a WAV or the mic to the live API, print events
```

## 1. Transcription client (`live_client.py`)

Port of Jot's `LiveProtocol` + `LiveTranscriptionSession` + `WebSocketTransport`
(`reference/jot/JotCore/Sources/TranscriptionClient/Live/`). Read those three
files before writing this module.

### LiveProtocol (pure functions, unit-tested)

- `ENDPOINT = "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"`
- `MODEL = "gemini-3.5-transcribe-live"`; `AUDIO_MIME = "audio/pcm;rate=16000"`.
- `setup_frame() -> dict`:
  ```json
  {"setup": {"model": "models/gemini-3.5-transcribe-live",
             "generationConfig": {"responseModalities": ["TEXT"]},
             "inputAudioTranscription": {"mode": "VERBATIM"},
             "realtimeInputConfig": {"automaticActivityDetection": {"disabled": true}}}}
  ```
  VERBATIM is hard-coded: the transcript is what was said. **Never add
  `languageCodes`** (Jot found it silently changes the mode).
- `audio_frame(pcm: bytes) -> dict` → `{"realtimeInput": {"audio": {"data": b64, "mimeType": AUDIO_MIME}}}`
- `activity_start_frame()` / `activity_end_frame()` → `{"realtimeInput": {"activityStart": {}}}` / `{"activityEnd": {}}`
- `decode(raw: str|bytes) -> LiveEvent | None` where `LiveEvent` is a small
  dataclass/enum: `SetupComplete`, `Partial(text)`, `Final(text)`, `TurnOver`,
  `GoAway`, `Failed(message)`. Accept both camelCase and snake_case keys. Check
  `interimInputTranscription` **before** `inputTranscription`, and
  `voiceActivity: ACTIVITY_END` (`TurnOver`) last. Unknown frames → `None`
  (never raise).

### LiveSession (asyncio, one WebSocket per dictation)

- `websockets.connect(ENDPOINT, additional_headers={"x-goog-api-key": key}, max_size=None)`
  (websockets 14 API; header form, never `?key=`).
- `async start(setup_timeout=5.0)`: connect, send setup, wait for
  `SetupComplete` racing a deadline, then send `activityStart`, then start a
  send pump and a receive pump. Raise `LiveError` on refusal or timeout.
- `enqueue(pcm: bytes)`: thread-safe, non-blocking (called from the audio
  thread via `loop.call_soon_threadsafe`). Audio enqueued before setup completes
  is buffered, not dropped. Cap the buffer at ~60s of audio; if exceeded, set a
  `dropped` flag.
- Send pump: drains the queue in order; a sentinel `END` item sends
  `activityEnd` **after** all audio queued before it (never lets activityEnd
  overtake audio).
- Receive pump: on `Partial` → `on_partial(text)`; on `Final` → append to
  `finals`; on `GoAway`/`Failed`/socket close → record failure.
- `async finish(deadline=6.0) -> str`: enqueue `END`, wait for it to flush
  (≤2s), then wait until at least one final arrives or the deadline passes;
  close; return `" ".join(finals).strip()`. Raise `LiveError` with a
  human-readable reason if nothing usable arrived or audio was dropped.
  A turn without speech gets no final, only `TurnOver`: if no partial was ever
  heard, return `""` 0.5 s after it instead of waiting out the deadline.
- `abort()`: idempotent teardown without waiting.
- Callbacks (`on_partial`, `on_error`) are invoked on the asyncio thread; the
  coordinator hops to main.

### LiveRunner

Owns the background thread + event loop. Exposes synchronous, thread-safe
wrappers the coordinator uses:
- `start_session(api_key, on_partial, on_error) -> LiveHandle` (returns
  immediately; connection happens in the background; audio may be enqueued
  right away).
- `handle.enqueue(pcm)`, `handle.finish(callback)` (callback gets
  `(text, error)`, always and exactly once), `handle.abort()`.

## 2. Audio (`audio.py`)

- `sounddevice.RawInputStream(samplerate=16000, channels=1, dtype='int16', blocksize=640)` (40 ms).
- `AudioCapture.start(on_chunk: Callable[[bytes], None], on_level: Callable[[float], None])`,
  `stop()`. Level = RMS in dBFS mapped linearly from −50 dB…−10 dB to 0…1,
  clamped. Deliver level on every chunk (25 Hz is enough for the waveform).
- Open the stream lazily at the first dictation; keep the `InputStream` object
  cached between dictations if starting is slow (>150 ms), otherwise recreate.
  Handle `PortAudioError` by surfacing an error string.

## 3. Hotkey (`hotkey.py`)

Read `reference/jot/JotCore/Sources/HotkeyEngine/EventTapEngine.swift`,
`HotkeyKey.swift`, and `HotkeyProcessor.swift` first.

### HotkeySpec (serialisable)

```python
@dataclass
class HotkeySpec:
    kind: Literal["modifier", "combo"]
    key_code: int            # CG virtual keycode (fn=63, rcmd=54, ropt=61, rctl=62, lcmd=55, lopt=58, lctl=59, lshift=56, rshift=60)
    modifiers: int = 0       # CGEventFlags mask, only for kind == "combo" (cmd/opt/ctrl/shift bits, device-independent)
    display: str = ""        # e.g. "Right ⌥", "⌃⇧Space", "F5"
```
Default: `HotkeySpec("modifier", 61, display="Right ⌥")`.

Bare modifiers are detected from `kCGEventFlagsChanged` using the
device-specific bits Jot lists (`NX_DEVICERCMDKEYMASK 0x10`, `RALT 0x40`,
`RCTL 0x2000`, left twins `0x08`, `0x20`, `0x01`, shifts `0x02`/`0x04`, fn via
`kCGEventFlagMaskSecondaryFn`). Combos are detected from `kCGEventKeyDown` with
the keycode and the masked modifier flags (mask out caps-lock/numeric/fn/etc.
before comparing).

### HotkeyGrammar (pure, unit-tested; clock is injected)

Inputs: `hotkey_down`, `esc_down`, `other_key_down`, `tick` (a timer callback
the engine arms when the grammar asks). Output: a list of intents.

Intents: `BEGIN`, `FINALIZE`, `RECALL`, `PASTE_RECALL`, `CANCEL`, `ABORT_ACCIDENTAL`.

State and rules (user's grammar, **not** Jot's push-to-talk):

| state | event | effect |
|---|---|---|
| idle | hotkey_down | → `recording(started_at=now, taps=1)`, emit `BEGIN` |
| recording | hotkey_down within `DOUBLE_TAP_WINDOW = 0.35 s` of `started_at` | → `recall`, emit `CANCEL`, `RECALL` (the sub-350 ms recording is discarded; recording started on the first tap so no audio is lost when it *is* a single tap) |
| recording | hotkey_down after the window | → `idle`, emit `FINALIZE` |
| recording | other_key_down within `ACCIDENTAL_WINDOW = 0.5 s` of `started_at` and the hotkey is a bare modifier | → `idle`, emit `ABORT_ACCIDENTAL` (the user was chording, e.g. ⌥-e) |
| recording | esc_down | → `idle`, emit `CANCEL` |
| recall | hotkey_down | → `idle`, emit `PASTE_RECALL` |
| recall | esc_down | → `idle`, emit `CANCEL` |
| recall | tick (recall auto-dismiss, `RECALL_TIMEOUT = 10 s`) | → `idle`, emit `CANCEL` |
| idle | esc_down / other | nothing (Esc passes through to the app) |

Key-up events of the hotkey are ignored entirely (tap semantics). The
coordinator also tells the engine `set_session_active(bool)` while it is in
processing/inserting so Esc is still intercepted and routed as `CANCEL` then.

### EventTapEngine

- Dedicated thread with its own `CFRunLoop`; `CGEventTapCreate(kCGSessionEventTap, kCGHeadInsertEventTap, kCGEventTapOptionDefault, mask(keyDown | flagsChanged), callback, None)`.
- **Swallow** (return `None`) the hotkey's own events and Esc key-downs only
  while the grammar is not idle or the session is active; pass everything else
  through unchanged.
- Ignore events whose `kCGEventSourceUserData == SYNTHETIC_TAG` (our own ⌘V).
- Re-enable on `kCGEventTapDisabledByTimeout` / `ByUserInput`; poll
  `CGEventTapIsEnabled` every 5 s. The hotkey counts as released afterwards:
  its key-up may have been missed.
- `stop()` destroys the tap (`CFMachPortInvalidate`). macOS reports our own
  disabling as `ByUserInput` too, and a tap that is revived with nobody serving
  it swallows the next keystroke in any app.
- The grammar only sees keys, so it is told when a dictation starts or ends
  without one: `reset()` (refused start, connection error, menu, 10-minute cap)
  and `assume_recording()` (menu). Otherwise the next tap would do nothing.
- Intents are delivered via a callback on the tap thread; the coordinator hops
  to main.
- `start() -> bool` returns False when the tap could not be created
  (Accessibility not granted).
- **Capture mode** for the Settings recorder: `begin_capture(callback)`; the
  next gesture is reported as a `HotkeySpec` and swallowed: a modifier pressed
  and released with no other key → `modifier`; a non-modifier key-down →
  `combo` with the current modifier mask. Esc cancels capture. `end_capture()`.
- `set_spec(spec)` hot-swaps the hotkey.

## 4. Paste (`paste.py`)

Read `reference/jot/JotCore/Sources/InsertionEngine/PasteInserter.swift`.

`PasteInserter.paste(text) -> bool`, main thread:
1. Snapshot every item/type on `NSPasteboard.generalPasteboard()` (skip items
   carrying our own marker type from a previous paste whose restore hasn't run).
2. Write one `NSPasteboardItem` with `public.utf8-plain-text` = text plus
   marker types `com.transcribe.transient`, `org.nspasteboard.TransientType`,
   `org.nspasteboard.AutoGeneratedType`. Record `changeCount`.
3. Post ⌘V: `CGEventCreateKeyboardEvent(source, 9, True/False)` with
   `kCGEventFlagMaskCommand`, `CGEventSetIntegerValueField(ev, kCGEventSourceUserData, SYNTHETIC_TAG)`,
   post to `kCGHIDEventTap`, 10 ms between down and up. (Keycode 9 is `v` on
   QWERTY; add a TODO for layout lookup.)
4. Schedule restore after **2.5 s** (`RESTORE_DELAY = 2.5`): restore the
   snapshot only if `changeCount` is unchanged and our marker is still present.
   A new `paste()` cancels a pending restore and takes over its snapshot, so
   the user's own clipboard comes back after the last of several.
5. ⌘Vs are at least 0.6 s apart (`PASTE_GAP`); a `paste()` that comes sooner
   waits its turn. The next write would otherwise replace the last before the
   app has read it.
- `copy_only(text)` for the fallback ("Copied — press ⌘V").

## 5. History (`history.py`)

`HistoryStore` over `history.jsonl`: `append(text, duration_s) -> Record`,
`all() -> list[Record]` (newest first), `delete(id)`, `last() -> Record|None`.
`Record = {id: uuid, ts: iso8601, text, duration_s}`. Load lazily, keep in
memory, rewrite the file on delete. Emit a change notification the settings
window can observe (simple callback list).

## 6. Design tokens (`design.py`)

Port `reference/jot/App/Sources/DesignSystem/DesignTokens.swift` and
`MotionTokens.swift`. Colors are (light, dark) hex pairs resolved at draw time
from `NSApp.effectiveAppearance.bestMatchFromAppearancesWithNames_(["NSAppearanceNameAqua","NSAppearanceNameDarkAqua"])`.

Colors: primary 0B57D0/A8C7FA, onPrimary FFFFFF/062E6F, surface FFFFFF/1E1F20,
surfaceContainer F0F4F9/28292A, windowBackground F8FAFD/131314, onSurface
1F1F1F/E3E3E3, onSurfaceVariant 444746/C4C7C5, outline 747775/8E918F,
outlineVariant C4C7C5/444746, error B3261E/F2B8B5, errorContainer F9DEDC/8C1D18,
onErrorContainer 410E0B/F9DEDC, success 146C2E/6DD58C. Brand quad (waveform /
processing only): 4285F4, EA4335, FBBC04, 34A853. Gemini sweep stops: 4285F4,
9B72CB, D96570, 4285F4.

Type: use "Google Sans Flex" if `NSFont.fontWithName_size_` finds it, else the
system font. Sizes/weights: title 16/medium, body 14/regular, bodyLarge
16/regular, label 12/medium, labelSmall 11/medium, numeric = label with
monospaced digits, code 13 monospaced.

Radius 4/8/12/16/28, spacing 4/8/12/16/20/24/32/40, state layers hover .08 /
pressed .10.

Motion (as `CAMediaTimingFunction` control points + durations, and
`CASpringAnimation` params where noted):
- `emphasized_decelerate` (enters) = (0.05, 0.7, 0.1, 1.0), 300 ms
- `emphasized_accelerate` (exits) = (0.3, 0.0, 0.8, 0.15), 150 ms
- `expressive_default_spatial` spring: response 0.32, damping 0.8 →
  `CASpringAnimation` with `mass=1, stiffness=(2π/0.32)², damping=2·0.8·√stiffness`
- `default_spatial`: response 0.24, damping 0.9; `fast_spatial`: 0.17, 0.9
- `fast_effects` 100 ms, `default_effects` 160 ms — plain ease, no bounce, for
  opacity/color.

## 7. Overlay (`overlay.py`)

Read `reference/jot/App/Sources/HUD/PillHUDController.swift`, `PillView.swift`,
`WaveformView.swift`, `GeminiSweep.swift`.

### Panel

- `NSPanel` with style `NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel`,
  `setLevel_(kCGScreenSaverWindowLevel)` (1000), `setFloatingPanel_(True)`,
  `setCollectionBehavior_(canJoinAllSpaces | fullScreenAuxiliary | stationary)`,
  transparent background, `setHasShadow_(False)` (the pill draws its own),
  `setHidesOnDeactivate_(False)`, **`setIgnoresMouseEvents_(True)`** — it sits
  next to the cursor and must never eat a click.
- Content: a root `NSView` (`wantsLayer`) hosting one capsule view. Fixed
  panel size 600×96; the capsule animates its own bounds inside it (Jot's
  approach, avoids window-frame animation jank).
- **Follows the mouse** until the user speaks (§13). A 60 Hz `NSTimer` reads
  `NSEvent.mouseLocation()` and places the capsule's anchor at
  `(mouse.x + 18, mouse.y - 18 - 48)` (below-right of the pointer; Cocoa
  coordinates, origin bottom-left). Clamp the capsule rectangle inside the
  `visibleFrame` of the screen that contains the mouse, flipping to the left of
  the pointer when it would overflow the right edge. Move the *panel* frame
  origin directly (no easing) so it tracks 1:1; the capsule's internal
  size/opacity are what animate.

### Capsule states (mirror `PillState`)

`hidden`, `listening(partial, level, elapsed)`, `processing(partial)`,
`recall(text)`, `success`, `notice(msg)`, `error(msg)`.

Geometry: height 48, capsule radius 24, horizontal padding 16, content spacing
12. Width: listening with no text 200; with text 520 (max); processing with
text 520; recall = hug text up to 560; notice = hug text up to 560; success
48×48 circle; error = hug up to 560.

Surface: `NSVisualEffectView` with material `NSVisualEffectMaterialHUDWindow`,
blending behind-window, state active, masked to the capsule (`maskImage` or a
`CAShapeLayer` mask), plus a shadow layer (black 20 %, radius 12, y offset 2).
Error state tints the surface with `errorContainer` at 85 %.

Content:
- Waveform (`WaveformView`, `NSView` drawn in `drawRect_` on a 24 Hz timer while
  listening, 12 Hz while processing): 5 bars, width 6, gap 4, corner 3,
  heights 6…38, vertically centered, Google Blue. Per-bar weights
  `[0.6, 0.88, 1.0, 0.8, 0.55]`, phases `[0, 0.9, 1.7, 2.6, 3.4]`. Target =
  `level * weight * (1 + 0.35·sin(t·2π·(2.4+i·0.55) + phase·2))`; smoother
  attack coefficient 0.38, release 0.09; idle breathing `2·sin(t·2π·0.8 + phase)`.
  Processing: heights `16 + 6·sin(t·2π/1.4 + phase)` and colors cycle the
  brand quad with a 1.2 s left-to-right sweep (`hue = (i/5 + t%1.2/1.2) % 1`,
  color = quad[int(hue·4)]).
- Partial text: `labelSmall` (11 pt medium) in `onSurfaceVariant`, single line,
  **head-truncated** (`NSLineBreakByTruncatingHead`) so the newest words stay
  visible, right-aligned in the remaining width. Do not animate text changes.
- Timer `m:ss` in `numeric` style at the left once `elapsed >= 10 s`.
- Recall: a leading SF Symbol `arrow.uturn.backward` (11 pt, onSurfaceVariant)
  then the text in `label` (12 pt) `onSurface`, head-truncated; a trailing hint
  "tap to paste · esc" in `labelSmall` onSurfaceVariant.
- Success: 48×48 circle with a checkmark path stroked 2.5 pt in `success`,
  drawn on with a `strokeEnd` animation 250 ms `emphasized_decelerate`; hold
  350 ms; then fade out. Total ≈ 700 ms.
- Error: `exclamationmark.circle.fill` 13 pt + message `label` in
  `onErrorContainer`; entry shake ±4 pt, 3 cycles, 250 ms; auto-dismiss 6 s.
- Notice: message in `label` `onSurface`; auto-dismiss 2.5 s.
- Gemini sweep (stretch goal, do last): when the final text replaces the
  partial, run a `CAGradientLayer` (stops above, angle 100°, 260 % width)
  masked by the text, translating from 140 % to −20 % over 1.5 s with timing
  (0.3, 0.5, 0.2, 1.0), then remove. Skip under Reduce Motion
  (`NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceMotion()`).

Transitions: appear = scale 0.6→1 + opacity 0→1 with
`expressive_default_spatial` spring on scale and `default_effects` on opacity;
width changes = `default_spatial` spring on bounds; dismiss (Esc) =
`emphasized_accelerate` 150 ms scale to 0.9 + fade. Under Reduce Motion use
150 ms linear for everything.

### API

```python
class OverlayController:
    def show_listening(self): ...
    def update_partial(self, text: str): ...
    def update_level(self, level: float): ...
    def update_elapsed(self, seconds: float): ...
    def show_processing(self): ...
    def show_final(self, text: str): ...        # replaces partial, triggers sweep
    def show_recall(self, text: str): ...
    def show_success(self): ...                 # auto-hides
    def show_notice(self, msg: str): ...        # auto-hides 2.5 s
    def show_error(self, msg: str): ...         # auto-hides 6 s
    def hide(self, animated=True): ...
```
All main-thread only.

## 8. Menu bar (`statusbar.py`)

Read `reference/jot/App/Sources/StatusItem/StatusItemController.swift`.

- `NSStatusItem` square length; template image drawn in code: an 18×18 pill
  outline containing 3 bars. States: `idle` static; `listening` bars animate at
  ~8 fps; `processing` sequential opacity pulse at 4 fps; `attention` 40 %
  opacity + dot badge.
- Menu: status line (disabled) → "Ready — tap Right ⌥ to talk" / "Listening…" /
  "Processing…" / "Set GEMINI_API_KEY and relaunch"; "Start Dictation" /
  "Stop Dictation" (toggles by state); "Paste Last Transcript"; separator;
  "History…" (opens Settings on the History tab); "Settings…" (⌘,);
  separator; "Quit Transcribe" (⌘Q).
- Callbacks injected by the coordinator.

## 9. Settings window (`settings_window.py`)

One `NSWindow` (titled "Transcribe", 640×480, `windowBackground` color,
remembers frame) with an `NSTabView` or a left sidebar with two sections:

**General**
- "Dictation key" row: a label showing the current `HotkeySpec.display` and a
  "Record Shortcut…" button. Clicking it puts the button into a recording state
  ("Press a key…", primary tint) and calls `engine.begin_capture`. On capture,
  save the spec, update the label, and hot-swap the engine. Esc cancels. Any
  key or bare modifier is allowed (that is the point); warn inline if the user
  picks a bare `fn` ("macOS may also open emoji or Dictation on fn; set
  'Press 🌐 key to' → Do Nothing in Keyboard settings").
- Read-only "Gemini API key" row: "Found in GEMINI_API_KEY" / "Not set" with a
  green/red dot.
- Help text: "Tap to start. Tap again to stop and paste. Double-tap to recall
  the last transcript, then tap to paste it. Esc cancels."

**History**
- `NSTableView` (newest first): time column (relative, e.g. "2 min ago"),
  transcript column (single line, tail-truncated). Row height 44, `bodyLarge`
  for text. Selection + toolbar buttons or context menu: "Copy", "Paste"
  (hides the window then pastes via `PasteInserter`), "Delete". Empty state:
  "Nothing here yet" / "Tap your key and say hello." Live-updates from the
  store's change callback.

Materials: use system controls; colors from `design.py`; spacing on the 4-pt
grid; corner radius 12 for grouped boxes.

## 10. Coordinator (`coordinator.py`) — the behaviour contract

States: `IDLE`, `LISTENING`, `PROCESSING`, `INSERTING`, `RECALL`. They describe
the pill, which belongs to the newest dictation.

**Dictations overlap.** FINALIZE puts a dictation in a queue (`_pending`) until
its text has landed, and the next may start at once. The invariants:

- *Every tap counts.* A tap stops the dictation that is listening, or else it
  starts one. BEGIN is accepted in every state but LISTENING, where it means
  that the grammar lost track, and stops.
- *Ended means kept.* Only Esc or a cancel while the pill says "processing"
  discards ended dictations (all of them). Cancelling the one being spoken, a
  refused start or a dropped connection never does.
- *In the order spoken.* A transcript that overtakes an earlier one waits.
- *Quietly.* A dictation that lands while a newer one has the pill leaves the
  pill alone; only bad news is shown, as a hint beside the waveform.
- *Not into a recording.* While the newer one is recording the screen, finished
  text waits for the recording to stop.

- `BEGIN` (from grammar) or menu "Start Dictation":
  1. If no API key → `overlay.show_error("Set GEMINI_API_KEY and relaunch")`; stay IDLE; tell engine `reset()`.
  2. `handle = live.start_session(key, on_partial, on_error)`; start audio with
     `on_chunk=handle.enqueue`, `on_level=overlay.update_level` (its first sound
     also calls `overlay.hold_still()`, §13);
     `overlay.show_listening()`; status `listening`; start a 1 Hz elapsed
     timer; `engine.set_session_active(True)`. → LISTENING.
- `on_partial(text)` (hop to main): `overlay.update_partial(text)` if LISTENING or PROCESSING.
- `FINALIZE` or menu "Stop Dictation" in LISTENING: stop audio (wait for the
  stream's last callback, ≤160 ms), `overlay.show_processing()`, status
  `processing`, `handle.finish(on_done)`. → PROCESSING.
- `on_done(text, error)` (hop to main):
  - error or empty text → `overlay.show_error("Couldn't transcribe — <reason>")`, → IDLE.
  - else → `overlay.show_final(text)`; `history.append(text, duration)`;
    `last_text = text`; → INSERTING; `paste.paste(text)`; on True →
    `overlay.show_success()` else `paste.copy_only(text)` +
    `overlay.show_notice("Copied — press ⌘V to paste")`; → IDLE;
    `engine.set_session_active(False)`.
- `RECALL` (grammar, after its own `CANCEL`): ignored while a transcript is
  pending, since that is the last one and it is about to land by itself;
  otherwise `text = history.last()`; if none →
  `overlay.show_notice("No transcript yet")`, → IDLE; else
  `overlay.show_recall(text)`, → RECALL.
- `PASTE_RECALL` in RECALL: `overlay.hide()`, `paste.paste(text)`, success
  badge, → IDLE. Menu "Paste Last Transcript" does the same from IDLE.
- `CANCEL` (Esc) in any non-idle state: abort audio + `handle.abort()`, cancel
  timers, `overlay.hide()`, status `idle`, → IDLE. In PROCESSING this discards
  the pending transcripts (the user asked to get out). Nothing is pasted. In
  LISTENING with earlier dictations pending, the pill goes back to those.
- `ABORT_ACCIDENTAL`: same as CANCEL but silent (no animation hold).
- Recording cap: at 10 min elapsed, auto-`FINALIZE` (the Live session's own
  cap) and show notice "Stopped at 10 minutes".
- All handler entry points assert the expected state and ignore stale
  callbacks from an aborted handle (compare handle identity).

## 11. Tools and tests

- `tools/probe_live.py [--wav file.wav | --seconds 5]` connects with the env
  key, streams 16 kHz PCM (resample with `audioop`/numpy if needed), prints
  partials as `~ text`, finals as `= text`, and the timing. This is the only
  way to verify the API contract; the implementer cannot run it here (no key
  in this environment) so it must be simple and obviously correct.
- `tests/` run with `python3 -m pytest -q` and need no display, no network,
  no PortAudio: protocol encode/decode (both key spellings, partial-before-final
  ordering, unknown frame → None), grammar table above (every row, including
  the 0.35 s boundary and the 10 s recall timeout), history round-trip in a
  temp dir, paste snapshot/restore decision logic factored into a pure helper.
- `run.sh`: `exec /opt/anaconda3/bin/python3 -m transcribe.main "$@"` from the
  project root.
- `README.md`: what it does, requirements, the permissions paragraph
  (Microphone + Accessibility granted to the terminal that runs it), how to run,
  the hotkey grammar, where data lives, known limitations (QWERTY ⌘V keycode,
  no app bundle yet).

## 12. Out of scope (do not build)

Sounds/earcons, onboarding, dictionary/custom vocabulary, launch-at-login,
batch fallback via FLAC, secure-field detection, per-app tone, a .app bundle.


## 13. Captures (added after the original spec)

Supersedes §7 where they disagree: the pill is compact (28 pt tall, chips 22 pt),
takes clicks, and can be dragged: a press that moves more than 4 pt pins the
pill and carries it with the pointer, and its release is not a click.

- **Holding still** (`hold_still()`). The pill follows the pointer only until
  the first sound of a dictation, and then stays put until the next one: the
  user reads along, or points at things. `audio.SpeechOnset` decides, from the
  waveform's levels: 6 dB above the quietest block so far, for 120 ms, which is
  longer than a key click. The first partial with words in it counts as well,
  for a voice too soft to show. Nothing opens, and it can still be clicked and
  dragged.
- **Pill as a control** (`overlay.py`, arithmetic in `pill_layout.py`). The
  panel ignores mouse events except while the pointer is over the capsule or a
  chip. While it follows, the pill *rests* after the pointer has been still
  0.18 s so it can be reached, and a click *pins* it. Pinned, it opens a tray
  of chips: the options **Screenshot** / **Record**, plus one removable chip
  per finished capture. The tray goes below the capsule, above it when there is
  no room, and re-aligns horizontally — nothing may ever be clipped by a screen
  edge.
- **Area selection** (`screen_ui.AreaSelector`): a dimmed, non-activating
  window on the pointer's screen; drag for a rectangle, click for the whole
  screen. Esc is delivered by the event tap (`ESC_HOOKED`).
- **Capture** (`capture.py`): ScreenCaptureKit. Stills via
  `SCScreenshotManager`, video via `SCStream` + `SCRecordingOutput` (H.264
  MP4, 30 fps, no audio). The pill's window is excluded; the system cursor is
  left out (`showsCursor = False`).
- **Recording chrome**: a red frame outside the region (`RegionFrame`) and a
  red dot with a fading tail in place of the cursor (`PointerTrail`), which
  *is* captured. The pill docks outside the region and shows a stop button and
  timer; the menu bar gains a red stop item. Any of them, or FINALIZE, stops.
- **Esc while recording passes through** to the frontmost app
  (`ESC_PASSES_THROUGH`); it never cancels. Before and after, Esc cancels as
  in §10, and a cancel deletes the session's captures.
- **Insertion** (`paste.py`): the transcript's ⌘V, then 0.6 s later a second
  ⌘V with the captures as `public.file-url` items; the clipboard is restored
  2.5 s after the last one. FINALIZE waits for a recording's file to be
  finalised before pasting. Captures with no speech paste on their own. A
  capture belongs to the dictation it was made in, even if its file is only
  ready once the next one has started.
- **Tests**: `tests/test_pill_layout.py`, `test_capture.py`,
  `test_coordinator_capture.py`, `test_screen_ui.py`; real-device tests in
  `tests/e2e/` (opt-in, `tools/run_e2e.sh`).
