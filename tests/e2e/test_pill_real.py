"""The real pill window: stacking, clicking, chips, and never being clipped."""

from __future__ import annotations

import pytest

from transcribe.pill_layout import Metrics, within

from .conftest import pump
from .harness import centre, send_click, send_mouse


@pytest.fixture()
def pill(nsapp, pointer):
    from transcribe.overlay import OverlayController

    controller = OverlayController()
    events: list[tuple] = []
    controller.set_callbacks(
        on_capture_option=lambda kind: events.append(("option", kind)),
        on_stop_recording=lambda: events.append(("stop",)),
        on_remove_attachment=lambda attachment_id: (
            events.append(("remove", attachment_id)),
            controller.remove_attachment(attachment_id),
        ),
    )
    controller.events = events
    yield controller
    controller.hide(animated=False)
    pump(0.05)


def _frame(window):
    frame = window.frame()
    return (frame.origin.x, frame.origin.y, frame.size.width, frame.size.height)


def test_the_pill_is_above_every_app_window(pill):
    from Quartz import kCGScreenSaverWindowLevel

    pill.show_listening()
    pump(0.2)
    # The regression: `setFloatingPanel_` used to drop this to 3.
    assert pill.panel.level() == kCGScreenSaverWindowLevel
    assert pill.panel.isVisible()


@pytest.mark.parametrize("name", ["MSG_EARLIER_FAILED", "MSG_COPIED", "MSG_CAPPED"])
def test_news_about_the_last_dictation_fits_beside_the_waveform(pill, name):
    from transcribe import coordinator, overlay

    pill.show_listening()
    pill.update_partial("already talking again")
    pill.update_elapsed(75.0)                  # the timer needs room as well
    pill.show_hint(getattr(coordinator, name))
    pump(0.6)
    label = pill._partial_label
    assert str(label.stringValue()) == getattr(coordinator, name)
    assert overlay._text_width(label) <= label.frame().size.width, "cut off"


def test_the_pill_is_compact_and_follows_the_pointer(pill, pointer):
    pill.show_listening()
    pump(0.2)
    x, y, width, height = pill.capsule_rect()
    assert height == Metrics.HEIGHT == 28.0
    assert width < 80, "an idle listening pill should be small"
    assert (x, y + height) == (pointer.x + Metrics.ANCHOR_DX, pointer.y - Metrics.ANCHOR_DY)

    pointer.move(pointer.x + 200, pointer.y - 120)
    pump(0.15)
    moved = pill.capsule_rect()
    assert (moved[0], moved[1]) == (x + 200, y - 120)
    assert not pill.is_pinned


def test_once_you_speak_the_pill_holds_still(pill, pointer):
    pill.show_listening()
    pump(0.2)
    pointer.move(pointer.x + 120, pointer.y + 60)
    pump(0.1)
    spot = pill.capsule_rect()[:2]
    assert spot[0] == pointer.x + Metrics.ANCHOR_DX, "it follows until then"

    pill.hold_still()
    for _ in range(10):
        pointer.move(pointer.x - 50, pointer.y + 20)
        pump(0.03)
        assert pill.capsule_rect()[:2] == spot

    # Words make it wider, not wander.
    narrow = pill.capsule_rect()[2]
    pill.update_partial("words make the pill wider and nothing else")
    pump(0.6)
    assert pill.capsule_rect()[:2] == spot and pill.capsule_rect()[2] > narrow

    # Nothing opened by itself, and it is still a button.
    assert not pill.options_open and pill.chip_rects() == []
    send_click(pill.panel, *centre(pill.capsule_rect()))
    pump(0.1)
    assert pill.options_open

    pill.show_processing()
    pill.show_final("words make the pill wider and nothing else")
    pointer.move(pointer.x + 300, pointer.y - 100)
    pump(0.3)
    assert pill.capsule_rect()[:2] == spot

    # The next dictation starts at the pointer again.
    pill.show_listening()
    pump(0.6)
    assert pill.capsule_rect()[0] == pointer.x + Metrics.ANCHOR_DX


@pytest.mark.parametrize("dx, dy", [(1, 1), (90, 1), (1, 0), (90, 0)])
def test_a_held_pill_near_the_edge_still_shows_all_its_words(pill, pointer, visible_frame, dx, dy):
    vx, vy, vw, vh = visible_frame
    pointer.move(vx + vw - dx, vy + dy * (vh - 1))      # the two right-hand corners
    pill.show_listening()
    pump(0.2)
    pill.hold_still()
    pill.update_partial("there is no room to the right of the pointer for these words")
    pump(0.6)
    assert pill.capsule_rect()[2] >= Metrics.WIDTH_WITH_TEXT
    assert within(pill.capsule_rect(), visible_frame)


def test_a_click_only_lands_on_the_pill_never_beside_it(pill, pointer):
    pill.show_listening()
    pump(0.2)
    # Following: the pointer is beside the pill, so the panel is click-through.
    assert pill.panel.ignoresMouseEvents()

    # Let it rest, then walk the pointer onto it — it must not run away.
    pump(Metrics.REST_DWELL + 0.15)
    resting = pill.capsule_rect()
    cx, cy = centre(resting)
    pointer.move(cx, cy)
    pump(0.15)
    assert pill.capsule_rect() == resting, "the pill ran away from the pointer"
    assert not pill.panel.ignoresMouseEvents()

    pointer.move(cx + 400, cy)          # ... and leave again
    pump(0.15)
    assert pill.panel.ignoresMouseEvents()


def test_clicking_pins_the_pill_and_opens_the_two_chips(pill, pointer):
    pill.show_listening()
    pump(Metrics.REST_DWELL + 0.3)
    before = pill.capsule_rect()

    send_click(pill.panel, *centre(before))     # a real NSEvent through the window
    pump(0.2)

    assert pill.is_pinned and pill.options_open
    assert [(role, key) for role, key, _, _ in pill.chip_rects()] == [
        ("option", "screenshot"),
        ("option", "video"),
    ]
    # Locked in screen space: the pointer leaves, the pill stays.
    pointer.move(pointer.x - 500, pointer.y + 200)
    pump(0.3)
    assert pill.capsule_rect()[:2] == before[:2]

    # Clicking it again folds the chips away; once more brings them back.
    send_click(pill.panel, *centre(pill.capsule_rect()))
    pump(0.1)
    assert not pill.options_open and pill.chip_rects() == []
    send_click(pill.panel, *centre(pill.capsule_rect()))
    pump(0.1)
    assert pill.options_open


def _drag(pill, pointer, start, end, steps=8):
    """A real press–drag–release through the window, the pointer moving along."""
    pointer.move(*start)
    send_mouse(pill.panel, "down", *start)
    for i in range(1, steps + 1):
        x = start[0] + (end[0] - start[0]) * i / steps
        y = start[1] + (end[1] - start[1]) * i / steps
        pointer.move(x, y)
        send_mouse(pill.panel, "drag", x, y)
        pump(0.02)
    send_mouse(pill.panel, "up", *end)
    pump(0.1)


def test_dragging_moves_the_pill_with_the_pointer_and_is_not_a_click(pill, pointer):
    pill.show_listening()
    pump(Metrics.REST_DWELL + 0.3)
    before = pill.capsule_rect()
    start = centre(before)
    end = (start[0] - 240, start[1] + 150)

    _drag(pill, pointer, start, end)

    after = pill.capsule_rect()
    assert (after[0], after[1]) == (before[0] - 240, before[1] + 150)
    assert pill.is_pinned and not pill.is_dragging
    assert not pill.options_open, "a drag must not open the chips"
    assert pill.events == []

    # Dropped means dropped: the pointer wanders off, the pill stays.
    pointer.move(end[0] + 400, end[1] - 300)
    pump(0.3)
    assert pill.capsule_rect()[:2] == after[:2]

    # It is still a button afterwards.
    send_click(pill.panel, *centre(pill.capsule_rect()))
    pump(0.1)
    assert pill.options_open


def test_a_wobble_under_the_threshold_is_still_a_click(pill, pointer):
    pill.show_listening()
    pump(Metrics.REST_DWELL + 0.3)
    before = pill.capsule_rect()
    start = centre(before)
    _drag(pill, pointer, start, (start[0] + 2, start[1] - 2), steps=2)
    assert pill.capsule_rect()[:2] == before[:2]
    assert pill.options_open


def test_the_tray_comes_along_and_a_drag_cannot_leave_the_screen(pill, pointer, visible_frame):
    vx, vy, vw, vh = visible_frame
    pill.show_listening()
    pump(Metrics.REST_DWELL + 0.3)
    send_click(pill.panel, *centre(pill.capsule_rect()))
    pump(0.1)
    assert pill.options_open
    start = centre(pill.capsule_rect())
    # Fling it far past the bottom-right corner.
    _drag(pill, pointer, start, (vx + vw + 600, vy - 600))
    assert pill.options_open, "dragging must not fold the tray"
    for rect in pill.content_rects():
        assert within(rect, visible_frame), rect
    # The tray had no room below, so it went above.
    capsule = pill.capsule_rect()
    assert all(rect[1] >= capsule[1] + capsule[3] for _, _, rect, _ in pill.chip_rects())


def test_a_recording_pill_can_be_moved_without_stopping(pill, pointer):
    pill.show_listening()
    pump(Metrics.REST_DWELL + 0.3)
    pill.set_recording(True)
    pump(0.1)
    start = centre(pill.capsule_rect())
    _drag(pill, pointer, start, (start[0] + 120, start[1] + 80))
    assert pill.is_recording and pill.events == []
    send_click(pill.panel, *centre(pill.capsule_rect()))
    pump(0.1)
    assert pill.events == [("stop",)]


@pytest.mark.parametrize("kind", ["screenshot", "video"])
def test_choosing_a_chip_reports_it_and_closes_the_tray(pill, kind):
    pill.show_listening()
    pump(0.2)
    send_click(pill.panel, *centre(pill.capsule_rect()))
    pump(0.1)
    rect = next(rect for role, key, rect, _ in pill.chip_rects() if key == kind)

    send_click(pill.panel, *centre(rect))
    pump(0.1)

    assert pill.events == [("option", kind)]     # one choice, exactly once
    assert not pill.options_open


def test_capture_chips_stack_up_and_each_cross_removes_its_own(pill):
    pill.show_listening()
    pump(0.2)
    pill.add_attachment(1, "screenshot", "Screenshot")
    pill.add_attachment(2, "video", "0:12")
    pill.add_attachment(3, "screenshot", "Screenshot")
    pump(0.1)
    assert [key for _, key, _, _ in pill.chip_rects()] == [1, 2, 3]
    assert all(close is not None for _, _, _, close in pill.chip_rects())

    _, _, _, close = pill.chip_rects()[1]
    send_click(pill.panel, *centre(close))
    pump(0.1)

    assert pill.events == [("remove", 2)]
    assert [key for _, key, _, _ in pill.chip_rects()] == [1, 3]

    # The body of a chip is not a button: clicking it removes nothing.
    _, _, body, close = pill.chip_rects()[0]
    send_click(pill.panel, body[0] + 6, body[1] + body[3] / 2.0)
    pump(0.1)
    assert [key for _, key, _, _ in pill.chip_rects()] == [1, 3]


def test_while_recording_a_click_on_the_pill_stops_it(pill):
    pill.show_listening()
    pump(0.2)
    idle_width = pill.capsule_rect()[2]
    pill.set_recording(True)
    pill.update_recording_elapsed(7)
    pump(0.6)
    assert pill.is_pinned
    assert pill.capsule_rect()[2] > idle_width, "the stop button and timer need room"

    send_click(pill.panel, *centre(pill.capsule_rect()))
    pump(0.1)

    assert pill.events == [("stop",)]
    assert not pill.options_open                 # stop, not "open the chips"


EDGES = {
    "bottom-left": (0.0, 0.0),
    "bottom-right": (1.0, 0.0),
    "top-left": (0.0, 1.0),
    "top-right": (1.0, 1.0),
    "left": (0.0, 0.5),
    "right": (1.0, 0.5),
    "bottom": (0.5, 0.0),
    "top": (0.5, 1.0),
    "centre": (0.5, 0.5),
}


@pytest.mark.parametrize("edge", sorted(EDGES))
def test_nothing_is_clipped_wherever_the_pill_is_spawned(pill, pointer, visible_frame, edge):
    """The pill, both option chips and a crowd of capture chips, at every edge."""
    vx, vy, vw, vh = visible_frame
    fx, fy = EDGES[edge]
    pointer.move(vx + fx * (vw - 1), vy + fy * (vh - 1))

    pill.show_listening()
    pump(0.2)
    assert within(pill.capsule_rect(), visible_frame)

    send_click(pill.panel, *centre(pill.capsule_rect()))
    for index in range(7):
        kind = "video" if index % 2 else "screenshot"
        pill.add_attachment(100 + index, kind, "1:07" if index % 2 else "Screenshot")
    pill.set_options_open(True)
    pill.update_partial("and then the transcript makes the pill as wide as it ever gets")
    pump(0.8)                                   # let the width spring settle

    rects = pill.content_rects()
    assert len(rects) == 1 + 7 + 2
    panel = _frame(pill.panel)
    for rect in rects:
        assert within(rect, visible_frame), f"{rect} is off screen at {edge}"
        assert within(rect, panel, tolerance=0.6), f"{rect} is outside its window at {edge}"

    # The rectangles are not just arithmetic: the views really are there.
    origin = pill.panel.frame().origin
    for chip, (_, _, rect, _) in zip(pill._chips, pill.chip_rects()):
        frame = chip.view.frame()
        assert abs(origin.x + frame.origin.x - rect[0]) < 0.6
        assert abs(origin.y + frame.origin.y - rect[1]) < 0.6
        assert chip.view.superview() is not None and not chip.view.isHidden()

    # Chips never sit on top of each other or the capsule.
    for index, a in enumerate(rects):
        for b in rects[index + 1 :]:
            overlap = a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]
            assert not overlap, f"{a} overlaps {b} at {edge}"


def test_docking_moves_the_pill_out_of_the_recorded_region(pill, visible_frame):
    vx, vy, vw, vh = visible_frame
    region = (vx + 200, vy + 200, 600, 400)
    pill.show_listening()
    pump(0.2)
    assert pill.dock_outside(region)
    pump(0.1)
    x, y, width, height = pill.capsule_rect()
    assert within((x, y, width, height), visible_frame)
    assert y + height <= region[1] or y >= region[1] + region[3]
