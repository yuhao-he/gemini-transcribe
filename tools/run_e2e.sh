#!/bin/sh
# Run the end-to-end tests on this Mac (tests/e2e/conftest.py explains them).
#
#   tools/run_e2e.sh                 # everything
#   tools/run_e2e.sh -k capture      # extra arguments go to pytest
#
# The permissions belong to the app that runs this script (Terminal, iTerm, …).
# They take over the screen for about two minutes: leave the Mac alone meanwhile.
cd "$(dirname "$0")/.." || exit 1

# The tests run under a copy of the interpreter, so that macOS can tell them
# from a Transcribe that is running: `transcribe_running_as_us` in
# tests/e2e/conftest.py says what happens otherwise.
COPY=$(mktemp -d "${TMPDIR:-/tmp}/transcribe-e2e.XXXXXX") || exit 1
trap 'rm -rf "$COPY"' EXIT
/opt/anaconda3/bin/python3 -m venv --copies --without-pip --system-site-packages "$COPY" || exit 1
PY="$COPY/bin/python3"

"$PY" - <<'PYEOF'
import sys

import Quartz
from ApplicationServices import AXIsProcessTrusted

sys.path[:0] = [".", "tests"]
from e2e.conftest import microphone_granted
from transcribe import config

def mark(ok): return "granted" if ok else "NOT granted"
print("Screen Recording :", mark(Quartz.CGPreflightScreenCaptureAccess()),
      "  (capture and full-flow tests are skipped without it)")
print("Accessibility    :", mark(AXIsProcessTrusted()),
      "  (the tests that press real keys are skipped without it)")
print("Microphone       :", mark(microphone_granted()),
      "  (one test reopens the microphone; it keeps nothing)")
print("Gemini API key   :", "found" if config.resolve_api_key(config.load_settings()) else "MISSING")
PYEOF
TRANSCRIBE_E2E=1 "$PY" -m pytest -v -rs tests/e2e "$@"
