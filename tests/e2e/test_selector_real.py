"""The real area selector. Needs a display; no permissions.

What matters most is the hand-off: whoever asked for an area captures it the
moment it is reported, so by then the selector — its dimming, its outline —
must already be off the screen. (`test_capture_real.py` checks the pixels of
that hand-off; this checks the window server's own list, without needing
Screen Recording.)
"""

from __future__ import annotations

import time

import pytest

from transcribe.screen_ui import SETTLE_SECONDS

from .conftest import pump, wait_until
from .harness import centre, on_screen, open_selector, select_by_hand


@pytest.fixture()
def region(visible_frame):
    vx, vy, vw, vh = visible_frame
    return (vx + 240.0, vy + 200.0, 400.0, 260.0)


@pytest.fixture()
def selector(nsapp, region, monkeypatch):
    selector = open_selector(monkeypatch, centre(region))
    yield selector
    selector.cancel()
    pump(0.1)


def test_the_area_is_reported_only_once_the_selector_has_left_the_screen(selector, region):
    calls = []

    def on_area(rect):
        calls.append((rect, on_screen(number), time.monotonic()))

    selector.begin(on_area)
    pump(0.3)
    (number,) = selector.window_numbers()
    assert on_screen(number), "the selector should be up"

    select_by_hand(selector, region)
    released = time.monotonic()
    assert calls == [], "reported on mouse-up, before the selector could leave the screen"
    assert not selector.active
    wait_until(lambda: calls, 2.0, "the selection")
    pump(0.3)

    (rect, still_on_screen, reported_at) = calls[0]
    assert len(calls) == 1
    assert rect == region
    assert not still_on_screen, "the selector was still on screen when the area was reported"
    assert reported_at - released >= SETTLE_SECONDS * 0.8
    assert not on_screen(number)


def test_cancelling_while_it_settles_answers_none_exactly_once(selector, region):
    calls = []
    selector.begin(calls.append)
    pump(0.3)
    select_by_hand(selector, region)
    selector.cancel()                       # e.g. the dictation ended just then
    pump(SETTLE_SECONDS + 0.3)
    assert calls == [None]


def test_esc_style_cancel_answers_none_at_once(selector):
    calls = []
    selector.begin(calls.append)
    pump(0.2)
    selector.cancel()
    assert calls == [None] and not selector.active
