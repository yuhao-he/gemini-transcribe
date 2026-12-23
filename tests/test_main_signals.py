"""Ctrl+C and SIGTERM quit the app like the Quit menu item (`main.install_quit_signals`).

The registration is injected, so no real signal is sent here; the end-to-end
check that a real ^C typed into a terminal quits the real app is
`tests/e2e/test_ctrl_c_real.py`.
"""

from __future__ import annotations

import signal
import time

import pytest

from transcribe import main as main_module
from transcribe.main import QUIT_SIGNALS, install_quit_signals


@pytest.fixture(autouse=True)
def restore_dispositions():
    """The handler resets SIGINT/SIGTERM to SIG_DFL; give pytest its own back."""
    saved = {each: signal.getsignal(each) for each in QUIT_SIGNALS}
    yield
    for each, handler in saved.items():
        signal.signal(each, handler)


class Harness:
    def __init__(self, grace=30.0):
        self.registered = {}
        self.quits = 0
        self.exits = []
        self.handler = install_quit_signals(
            self.quit,
            register=lambda signum, handler: self.registered.__setitem__(signum, handler),
            grace=grace,
            force_exit=self.exits.append,
        )

    def quit(self):
        self.quits += 1


def test_ctrl_c_and_sigterm_are_both_registered():
    harness = Harness()
    assert set(harness.registered) == {signal.SIGINT, signal.SIGTERM}
    assert all(handler is harness.handler for handler in harness.registered.values())


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_the_first_signal_quits_cleanly(signum):
    harness = Harness()
    harness.registered[signum](signum)
    assert harness.quits == 1
    assert harness.exits == [], "a clean quit must not be forced straight away"


def test_after_the_first_signal_the_next_one_kills_outright():
    harness = Harness()
    harness.handler(signal.SIGINT)
    # The OS-level disposition is back to the default, so a second Ctrl+C
    # ends the process without waiting for the run loop at all...
    assert signal.getsignal(signal.SIGINT) == signal.SIG_DFL
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    # ...and one that was already queued forces the exit instead of quitting twice.
    harness.handler(signal.SIGINT)
    assert harness.quits == 1
    assert harness.exits == [128 + signal.SIGINT]


def test_a_quit_that_hangs_is_forced_after_the_grace_period():
    harness = Harness(grace=0.05)
    harness.handler(signal.SIGTERM)      # quit() returns without exiting: "hung"
    deadline = time.monotonic() + 2.0
    while not harness.exits and time.monotonic() < deadline:
        time.sleep(0.01)
    assert harness.exits == [128 + signal.SIGTERM]


def test_the_app_installs_it_before_the_run_loop(monkeypatch):
    """`main()` wires Ctrl+C to the same quit as the menu, then runs the loop."""
    calls = []

    class FakeApp:
        def __init__(self):
            calls.append("construct")

        def start(self):
            calls.append("start")

        def quit(self):
            calls.append("quit")

        def shutdown(self):
            calls.append("shutdown")

    def fake_install(quit):
        calls.append("install")
        quit()

    monkeypatch.setattr(main_module, "App", FakeApp)
    monkeypatch.setattr(main_module, "install_quit_signals", fake_install)
    monkeypatch.setattr(main_module.AppHelper, "runEventLoop", lambda **_: calls.append("run"))
    assert main_module.main([]) == 0
    assert calls == ["construct", "install", "quit", "start", "run", "shutdown"]
