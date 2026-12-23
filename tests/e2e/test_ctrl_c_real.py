"""The real app, launched with ./run.sh, quits on a real Ctrl+C.

The app is started on a pseudo-terminal and the ^C character is typed into
it, so the terminal driver sends SIGINT to the foreground process group —
the same path as pressing Ctrl+C in Terminal. Needs a display; no permissions
(without Accessibility the app just runs without its hotkey).

It launches the real app with your real settings, so a menu-bar icon appears
for a few seconds. Nothing is written.
"""

from __future__ import annotations

import os
import pty
import select
import signal
import time
import warnings

from .conftest import ROOT

STARTED = b"entering the run loop"


class _Launched:
    def __init__(self) -> None:
        self.output = b""
        self.status = None
        # Everything is prepared before the fork, so the child does nothing
        # but exec — which is what makes forking a threaded test process safe.
        env = dict(os.environ, TRANSCRIBE_LOG="INFO")
        argv = ["/bin/sh", "-c", 'cd "$1" && exec ./run.sh', "sh", str(ROOT)]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            self.pid, self.fd = pty.fork()
        if self.pid == 0:  # pragma: no cover - the child
            try:
                os.execve("/bin/sh", argv, env)
            finally:
                os._exit(127)

    def read(self, seconds: float, until: bytes | None = None) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            ready, _, _ = select.select([self.fd], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(self.fd, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    return False
                self.output += chunk
                if until is not None and until in self.output:
                    return True
            if self.exited():
                return False
        return False

    def exited(self) -> bool:
        if self.status is None:
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                self.status = status
        return self.status is not None

    def wait_exit(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.exited():
                return True
            self.read(0.05)
        return self.exited()

    def kill(self) -> None:
        if not self.exited():
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        os.close(self.fd)

    def text(self) -> str:
        return self.output.decode(errors="replace")


def _launch() -> _Launched:
    app = _Launched()
    assert app.read(60.0, STARTED), "the app did not start:\n" + app.text()
    time.sleep(1.0)            # idle in the run loop, as it is between dictations
    return app


def test_ctrl_c_in_the_terminal_quits_the_app_cleanly():
    app = _launch()
    try:
        os.write(app.fd, b"\x03")          # ^C, through the terminal driver
        assert app.wait_exit(5.0), "still running 5 s after Ctrl+C:\n" + app.text()
        app.read(0.3)
        assert os.WIFEXITED(app.status) and os.WEXITSTATUS(app.status) == 0, app.status
        assert "SIGINT received" in app.text() and "shutting down" in app.text(), app.text()
        assert "forcing it" not in app.text()
    finally:
        app.kill()


def test_a_plain_kill_quits_the_app_cleanly():
    app = _launch()
    try:
        os.kill(app.pid, signal.SIGTERM)    # what `pkill -f transcribe.main` sends
        assert app.wait_exit(5.0), "still running 5 s after SIGTERM:\n" + app.text()
        app.read(0.3)
        assert os.WIFEXITED(app.status) and os.WEXITSTATUS(app.status) == 0, app.status
        assert "SIGTERM received" in app.text() and "shutting down" in app.text(), app.text()
    finally:
        app.kill()
