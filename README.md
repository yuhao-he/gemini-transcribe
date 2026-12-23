# Transcribe

A menu-bar dictation app for macOS, in Python. Tap a key, speak, and watch the
live transcript in a small pill that appears next to your mouse; tap again and
the text is pasted wherever your cursor is. Transcription is always Gemini 3.5
Transcribe Live in VERBATIM mode: what you said, word for word.

While you talk you can also **show**: click the pill to take a screenshot or
record an area of the screen, and the captures are pasted as files right
after the transcript — ready to be attached by whatever AI tool you are
talking to.

There is no Dock icon and no window in your way — just a waveform glyph in the
menu bar, the pill while you talk, and a Settings window when you want it.

## Requirements

- macOS 13 or newer.
- `/opt/anaconda3/bin/python3` (3.12) with the packages in `requirements.txt`:

  ```sh
  /opt/anaconda3/bin/python3 -m pip install -r requirements.txt
  ```

  `sounddevice` needs PortAudio (`brew install portaudio`). PyObjC (Cocoa,
  Quartz, ScreenCaptureKit and CoreMedia, all at the same version) is the only
  GUI dependency — everything visual is AppKit. Screen recording needs
  macOS 15 or newer.
- A Gemini API key. Paste it into **Settings → General → Gemini API key**
  (saved as you type to `settings.json`, file mode 0600), or export it as
  `GEMINI_API_KEY` / `GOOGLE_API_KEY` before launching. A key pasted into
  Settings wins over the environment. Without one the app still launches,
  the menu-bar glyph shows the attention badge, and the menu says
  “Add your Gemini API key in Settings”.

## Permissions — read this part

Transcribe needs two macOS permissions, and a third for captures:

- **Microphone**, to hear you.
- **Accessibility**, to watch for your dictation key system-wide and to send
  the synthetic ⌘V that pastes the transcript.
- **Screen Recording** (“Screen & System Audio Recording”), only if you use
  the Screenshot / Record chips. The first time you pick one, macOS shows its
  prompt and the pill says where to grant it; relaunch Transcribe afterwards.

Because this is a bare Python process rather than a signed `.app` bundle,
macOS attributes all of them to **the terminal application that launches
it** — Terminal, iTerm2, or the Claude desktop app — not to `python3` and not
to Transcribe. Grant them to that app in
**System Settings → Privacy & Security → Accessibility**, **→ Microphone**
and **→ Screen & System Audio Recording**.

Transcribe never prompts for Accessibility. **Settings → General →
Accessibility** shows whether it is granted and has an “Open System Settings…”
button that lands on the right pane; the card updates by itself once you
switch the app on. The microphone prompt is macOS’s own and appears the first
time you dictate. If the keyboard listener still cannot be created after
granting, relaunch Transcribe — macOS sometimes only re-reads the list for new
processes. Until then the app runs, the menu says “Accessibility needed — see
Settings”, and the dictation key does nothing.

## Running it

```sh
export GEMINI_API_KEY=your-key-here
./run.sh
```

`run.sh` is just `cd` into the project and
`exec /opt/anaconda3/bin/python3 -m transcribe.main`. Quit from the menu-bar
menu (⌘Q), with ⌃C in the terminal, or with `pkill -f transcribe.main`; all
three release the microphone, the event tap and any recording. If quitting
ever hangs, a second ⌃C ends it on the spot (and it is forced after 5 s
anyway). Set `TRANSCRIBE_LOG=DEBUG` for verbose logging.

## The hotkey grammar

The default key is **Right ⌥** (Right Option). Change it in
**Settings → General → Record Shortcut…**; any key or bare modifier is
allowed.

| gesture | what happens |
|---|---|
| **tap** | starts listening — the pill appears next to your pointer |
| **tap again** | stops, transcribes, and pastes at your cursor |
| **double-tap** (within 0.35 s) | discards that recording and recalls your last transcript in the pill |
| **tap while recalling** | pastes the recalled transcript |
| **Esc** | cancels what the pill is showing — nothing is pasted (except while the screen is being recorded: see below) |

**The pill holds still once you speak.** It follows your pointer only until the
first sound, then stays where it is until that dictation is done, so you can
read along and point at things. You can still drag it out of the way.

**You do not have to wait for the text.** Tap again the moment you have
stopped, and the next dictation starts; the one before it lands at your cursor
when it is ready, always in the order you spoke. Esc (or a double-tap) then
drops only the dictation you are in the middle of. If the last one could not be
transcribed, the pill says so beside the waveform. While you are recording the
screen, finished text waits until the recording stops, so that it is not typed
into the app you are showing.

Key-*up* is ignored entirely: this is a tap grammar, not push-to-talk, so you
can let go of the key and keep talking. Pressing another key within half a
second of a bare-modifier tap (⌥-e, say) is treated as a chord you meant, and
the recording is silently abandoned. Recording stops automatically at 10
minutes and tells you so.

## Screenshots and screen recordings

While the pill is listening it is also a button.

0. **Drag the pill anywhere** — press on it and move. It stays where you drop
   it (a drag is never taken as a click).
1. **Click the pill.** If you have not said anything yet it still trails the
   pointer: stop for a moment, and it lets you walk onto it. The click fixes it
   where it is and opens two chips: **Screenshot** and **Record**. Click the
   pill again to fold them away.
2. **Pick one, then drag out an area** (or click once for the whole screen;
   Esc backs out of the selection without ending the dictation).
   - *Screenshot* is taken as soon as you let go.
   - *Record* starts recording that area. The pill moves just outside it, a
     red frame marks what is in the picture, and the mouse cursor becomes a
     **red dot with a trailing tail** — in the recording too — so viewers can
     follow where you point. Keep talking: dictation carries on.
3. **Stop the recording** by clicking the pill (it shows a red stop button and
   a timer), or the red stop button that appears in the menu bar, or
   *Stop Screen Recording* in the menu. Finishing the dictation stops it too.
4. Every capture becomes a **chip** under the pill, with a small ✕ to delete
   it. Take as many as you like.
5. **Tap your key to finish.** The transcript is pasted, then — a moment
   later — the captures, as files, so a chat box attaches them.

**Esc does not cancel while a recording is rolling.** You are demonstrating
some other tool at that point, and that tool's Esc must not throw the take
away — the key is passed straight through to it. Stop the recording first if
you want Esc to cancel the dictation again.

The pill and its chips never leave the screen: pinned near an edge, the tray
flips above the pill or aligns to its other side. The pill itself is kept out
of every capture.

Captures are written to `~/Library/Application Support/Transcribe/Captures/`
(PNG and H.264 MP4) and deleted after a week, or at once if you cancel the
dictation or delete the chip. Recordings have no audio track — your words are
the transcript.

The menu-bar menu does the same things: Start/Stop Dictation, Paste Last
Transcript, History…, Settings… (⌘, while the menu is open), Quit.

If you pick a bare `fn` as your key, also set **Keyboard → Press 🌐 key to →
Do Nothing** in System Settings, or macOS will open the emoji picker on top of
your dictation.

## Where your data lives

`~/Library/Application Support/Transcribe/`

- `settings.json` — your hotkey and the Settings window frame.
- `history.jsonl` — one JSON object per transcript (`id`, `ts`, `text`,
  `duration_s`), newest last. Browse, copy, re-paste, or delete entries in
  **Settings → History**.

- `Captures/` — screenshots and recordings you took while dictating, kept
  for a week so the apps you pasted them into can still read them.

Nothing else is written, no audio is kept, and nothing leaves your machine
except the audio stream to the Gemini endpoint while you are dictating.
Captures are never uploaded by Transcribe; they go wherever you paste them.
Transcripts are put on the clipboard marked transient so clipboard managers
skip them, and your previous clipboard contents are restored 2.5 s after a
paste.

## Checking the API contract

`tools/probe_live.py` is a standalone CLI for the transcription endpoint —
useful when a dictation fails and you want to know whether the problem is the
app or the API:

```sh
export GEMINI_API_KEY=your-key-here
/opt/anaconda3/bin/python3 tools/probe_live.py --seconds 5     # from the mic
/opt/anaconda3/bin/python3 tools/probe_live.py --wav clip.wav  # from a file
```

It prints partials as `~ text`, finals as `= text`, plus timings.

## Tests

```sh
/opt/anaconda3/bin/python3 -m pytest -q tests
```

They need no network, no microphone, no permissions and no API key: the live
protocol, the hotkey grammar, the paste logic, the history store, the pill's
placement arithmetic and the whole coordinator state machine — captures
included — are pure and are driven with fakes.

### End-to-end tests

`tests/e2e/` runs the real thing on this Mac and is opt-in:

```sh
tools/run_e2e.sh            # Transcribe itself may be running meanwhile
```

| file | what is real | needs |
|---|---|---|
| `test_live_verbatim.py` | the Gemini endpoint, with a synthetic voice | network, API key |
| `test_pill_real.py` | the pill window: clicks, chips, every screen edge | a display |
| `test_hold_still_real.py` | the pill following the pointer until the first sound of a dictation and staying put after it, in the whole app with a Gemini session | network, API key, a display |
| `test_selector_real.py` | the area selector; the area is reported only once the selector has left the screen | a display |
| `test_capture_real.py` | ScreenCaptureKit stills and recordings, checked pixel by pixel and frame by frame; the selector never shows up in them | Screen Recording; `ffmpeg` to decode frames (`brew install ffmpeg`), else those two tests skip |
| `test_paste_real.py` | ⌘V into a focused text box; reads back the transcript and the attached files | Accessibility |
| `test_back_to_back_real.py` | ending a dictation and starting the next at once: the hotkey pressed system-wide, two Gemini sessions, both sentences read back from a text box | network, API key; Accessibility for the real key; Microphone for the test that reopens it |
| `test_ctrl_c_real.py` | launches `./run.sh` on a terminal, types ⌃C (and sends SIGTERM); the app must quit cleanly | a display |
| `test_full_flow.py` | a whole dictation with a screenshot and two recordings, pasted through the clipboard | all of the above; Accessibility to also check the paste lands |

The permissions belong to the app that launches the tests. A test whose
permission is missing is **skipped with the reason**, never passed, and the
script prints what is granted before it starts. They take over the screen for
about two minutes, so leave the Mac alone meanwhile: they put windows on
screen, hide the mouse cursor for a few seconds, press keys, and use the
clipboard, which is restored.

`tools/ui_smoke.py` is the visual counterpart — it cycles the pill through
every state, opens the Settings window and shows the menu-bar item for about
eight seconds, without needing any permissions.

## Known limitations

- **⌘V assumes QWERTY.** The paste keystroke uses virtual keycode 9, which is
  `v` on QWERTY but not on Dvorak or AZERTY. Looking the keycode up for the
  active layout is a TODO in `paste.py`.
- **No `.app` bundle.** Hence the permissions story above: the permissions
  belong to whichever terminal launches the process, there is no icon to drag
  into Applications, and launch-at-login is not offered.
- **No paste receipt.** macOS gives no confirmation that the frontmost app
  acted on ⌘V. If a paste does not land, the transcript is still on the
  clipboard and in History.
- **Google Sans Flex is not bundled.** The design tokens ask for it and fall
  back to the system font, so the typography is close to the reference design
  but not identical.
- **No sounds.** There are no earcons for start, stop or errors — the pill and
  the menu-bar glyph are the only feedback. Also out of scope: onboarding, a
  custom vocabulary, launch-at-login, secure-field detection, and per-app
  tone.
- **One language model, one mode.** VERBATIM mode is hard-coded and no
  language code is ever sent.
- **Captures are one display at a time.** The area you drag is on the screen
  the pointer is on; a recording cannot span two displays.
- **The red pointer relies on a private switch.** Hiding the real cursor from
  a background app uses an undocumented window-server property (the one
  macOS's own `screencapture` uses). If a future macOS removes it you will
  see the arrow next to the red dot; recordings still show only the dot.
