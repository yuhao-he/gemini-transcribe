# Transcribe

A menu-bar dictation app for macOS, in Python. Tap a key, speak, and watch the
live transcript in a small pill that follows your mouse; tap again and the
polished text is pasted wherever your cursor is. Transcription is always
Gemini 3.5 Transcribe Live in SMART mode, so the text arrives punctuated and
tidied rather than as a raw stream of words.

There is no Dock icon and no window in your way — just a waveform glyph in the
menu bar, the pill while you talk, and a Settings window when you want it.

## Requirements

- macOS 13 or newer.
- `/opt/anaconda3/bin/python3` (3.12) with the packages in `requirements.txt`:

  ```sh
  /opt/anaconda3/bin/python3 -m pip install -r requirements.txt
  ```

  `sounddevice` needs PortAudio (`brew install portaudio`). PyObjC (Cocoa and
  Quartz) is the only GUI dependency — everything visual is AppKit.
- A Gemini API key. Paste it into **Settings → General → Gemini API key**
  (saved as you type to `settings.json`, file mode 0600), or export it as
  `GEMINI_API_KEY` / `GOOGLE_API_KEY` before launching. A key pasted into
  Settings wins over the environment. Without one the app still launches,
  the menu-bar glyph shows the attention badge, and the menu says
  “Add your Gemini API key in Settings”.

## Permissions — read this part

Transcribe needs two macOS permissions:

- **Microphone**, to hear you.
- **Accessibility**, to watch for your dictation key system-wide and to send
  the synthetic ⌘V that pastes the transcript.

Because this is a bare Python process rather than a signed `.app` bundle,
macOS attributes both permissions to **the terminal application that launches
it** — Terminal, iTerm2, or the Claude desktop app — not to `python3` and not
to Transcribe. Grant them to that app in
**System Settings → Privacy & Security → Accessibility** and
**→ Microphone**.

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
menu (⌘Q) or with ⌃C in the terminal; both release the microphone and the
event tap. Set `TRANSCRIBE_LOG=DEBUG` for verbose logging.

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
| **Esc** | cancels at any point — nothing is pasted |

Key-*up* is ignored entirely: this is a tap grammar, not push-to-talk, so you
can let go of the key and keep talking. Pressing another key within half a
second of a bare-modifier tap (⌥-e, say) is treated as a chord you meant, and
the recording is silently abandoned. Recording stops automatically at 10
minutes and tells you so.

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

Nothing else is written, no audio is kept, and nothing leaves your machine
except the audio stream to the Gemini endpoint while you are dictating.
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

They need no display, no network, no microphone and no API key: the live
protocol, the hotkey grammar, the paste decision logic, the history store and
the whole coordinator state machine are all pure and are driven with fakes.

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
- **One language model, one mode.** SMART mode is hard-coded and no language
  code is ever sent (sending one silently disables SMART).
