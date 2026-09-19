#!/bin/sh
# Launch Transcribe. Microphone and Accessibility are attributed to the app
# that runs this script (Terminal, iTerm, …), not to python3 — see README.md.
cd "$(dirname "$0")" && exec /opt/anaconda3/bin/python3 -m transcribe.main "$@"
