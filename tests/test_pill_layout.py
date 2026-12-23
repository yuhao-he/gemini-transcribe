"""Where the pill and its chips land. Pure arithmetic — no display.

The property that matters most is the last one: wherever the pill is pinned,
nothing it draws may fall off the screen.
"""

from __future__ import annotations

import itertools

import pytest

from transcribe.pill_layout import (
    Metrics,
    dock_outside,
    flow,
    format_clock,
    panel_frame,
    place_following,
    place_pinned,
    union,
    within,
)

SCREEN = (0.0, 63.0, 1470.0, 860.0)          # a MacBook's visibleFrame
SECOND = (1470.0, -200.0, 1920.0, 1080.0)    # a display to the right, offset


# --------------------------------------------------------------------------
# flow
# --------------------------------------------------------------------------


def test_flow_of_nothing_is_empty():
    layout = flow([])
    assert layout.origins == () and layout.width == 0 and layout.height == 0


def test_flow_puts_chips_side_by_side_with_the_gap():
    layout = flow([100, 80], max_width=400)
    assert layout.origins == ((0.0, 0.0), (100 + Metrics.CHIP_GAP, 0.0))
    assert layout.width == 100 + Metrics.CHIP_GAP + 80
    assert layout.height == Metrics.CHIP_HEIGHT


def test_flow_wraps_and_keeps_the_first_row_on_top():
    layout = flow([150, 150, 150], max_width=320)
    (x0, y0), (x1, y1), (x2, y2) = layout.origins
    assert (x0, x1, x2) == (0.0, 150 + Metrics.CHIP_GAP, 0.0)
    assert y0 == y1 > y2 == 0.0
    assert layout.height == 2 * Metrics.CHIP_HEIGHT + Metrics.CHIP_ROW_GAP
    assert layout.width <= 320


def test_flow_never_exceeds_the_max_width_unless_one_chip_does():
    layout = flow([90] * 12, max_width=300)
    assert layout.width <= 300
    assert flow([500], max_width=300).width == 500   # a lone chip is not split


# --------------------------------------------------------------------------
# following
# --------------------------------------------------------------------------


def test_following_sits_below_right_of_the_pointer():
    placement = place_following(400, 500, 80, SCREEN)
    x, y, width, height = placement.capsule
    assert (x, y) == (400 + Metrics.ANCHOR_DX, 500 - Metrics.ANCHOR_DY - Metrics.HEIGHT)
    assert not placement.flipped and placement.tray is None


def test_following_flips_left_at_the_right_edge():
    placement = place_following(1460, 500, 380, SCREEN)
    assert placement.flipped
    assert placement.capsule[0] + placement.capsule[2] == 1460 - Metrics.ANCHOR_DX


@pytest.mark.parametrize("mouse", [(0, 63), (1469, 63), (0, 922), (1469, 922), (735, 64)])
def test_following_is_always_on_screen(mouse):
    for width in (56, 80, 380, Metrics.WIDTH_MAX):
        assert within(place_following(mouse[0], mouse[1], width, SCREEN).capsule, SCREEN)


# --------------------------------------------------------------------------
# pinned
# --------------------------------------------------------------------------


def test_pinned_tray_hangs_below_and_left_aligned():
    placement = place_pinned(400, 500, False, 80, 200, 28, SCREEN)
    assert placement.capsule == (400, 500, 80, Metrics.HEIGHT)
    assert placement.tray == (400, 500 - Metrics.TRAY_GAP - 28, 200, 28)
    assert not placement.tray_above


def test_pinned_tray_goes_above_when_there_is_no_room_below():
    placement = place_pinned(400, 70, False, 80, 200, 28, SCREEN)
    assert placement.tray_above
    assert placement.tray[1] == placement.capsule[1] + Metrics.HEIGHT + Metrics.TRAY_GAP


def test_pinned_tray_right_aligns_at_the_right_edge():
    placement = place_pinned(1380, 500, False, 80, 220, 28, SCREEN)
    tray_right = placement.tray[0] + placement.tray[2]
    assert tray_right == placement.capsule[0] + placement.capsule[2]


def test_pinned_capsule_grows_away_from_the_edge_it_was_pinned_against():
    narrow = place_pinned(1400, 500, True, 80, 0, 0, SCREEN)
    wide = place_pinned(1400, 500, True, 380, 0, 0, SCREEN)
    assert narrow.capsule[0] + 80 == wide.capsule[0] + 380 == 1400


CORNERS = [
    (SCREEN[0], SCREEN[1]),
    (SCREEN[0] + SCREEN[2], SCREEN[1]),
    (SCREEN[0], SCREEN[1] + SCREEN[3]),
    (SCREEN[0] + SCREEN[2], SCREEN[1] + SCREEN[3]),
    (SCREEN[0] - 500, SCREEN[1] - 500),              # pinned off screen entirely
    (SCREEN[0] + SCREEN[2] / 2, SCREEN[1] + 10),
    (SCREEN[0] + SCREEN[2] / 2, SCREEN[1] + SCREEN[3] - 10),
]
WIDTHS = [56, 80, 118, 380, Metrics.WIDTH_MAX]
TRAYS = [(0, 0), (192, 28), (Metrics.TRAY_MAX_WIDTH, 28), (Metrics.TRAY_MAX_WIDTH, 96), (410, 164)]


@pytest.mark.parametrize(
    "anchor, flipped, width, tray",
    list(itertools.product(CORNERS, (False, True), WIDTHS, TRAYS)),
)
def test_nothing_pinned_is_ever_clipped(anchor, flipped, width, tray):
    placement = place_pinned(anchor[0], anchor[1], flipped, width, tray[0], tray[1], SCREEN)
    assert within(placement.capsule, SCREEN)
    if tray[1]:
        assert placement.tray is not None
        assert within(placement.tray, SCREEN)
        # ... and the tray never lies on top of the capsule.
        _, cy, _, ch = placement.capsule
        _, ty, _, th = placement.tray
        assert ty >= cy + ch or ty + th <= cy
    else:
        assert placement.tray is None


def test_pinned_on_a_second_display_stays_on_that_display():
    placement = place_pinned(3380, 870, False, 380, 400, 62, SECOND)
    assert within(placement.capsule, SECOND) and within(placement.tray, SECOND)


# --------------------------------------------------------------------------
# panel frame
# --------------------------------------------------------------------------


@pytest.mark.parametrize("flipped", [False, True])
def test_panel_frame_holds_everything_with_margin_for_shadows(flipped):
    placement = place_pinned(600, 400, flipped, 118, 300, 62, SCREEN)
    frame = panel_frame(placement)
    content = union(placement.capsule, placement.tray)
    assert within(content, frame)
    assert content[0] - frame[0] >= Metrics.PANEL_MARGIN
    assert content[1] - frame[1] >= Metrics.PANEL_MARGIN


def test_panel_frame_does_not_change_while_the_capsule_width_animates():
    frames = {
        panel_frame(place_pinned(600, 400, False, width, 300, 28, SCREEN))
        for width in (80, 140.5, 233.3, 380)
    }
    assert len(frames) == 1


# --------------------------------------------------------------------------
# docking beside a recorded region
# --------------------------------------------------------------------------


def test_dock_prefers_below_the_region():
    x, y = dock_outside((300, 300, 600, 400), 118, SCREEN)
    assert (x, y) == (300, 300 - Metrics.DOCK_GAP - Metrics.HEIGHT)


def test_dock_goes_above_when_the_region_touches_the_bottom():
    x, y = dock_outside((300, 63, 600, 400), 118, SCREEN)
    assert y == 63 + 400 + Metrics.DOCK_GAP


def test_dock_goes_beside_a_full_height_region():
    x, y = dock_outside((0, 63, 800, 860), 118, SCREEN)
    assert x == 800 + Metrics.DOCK_GAP


def test_dock_gives_up_on_a_full_screen_region():
    assert dock_outside(SCREEN, 118, SCREEN) is None


@pytest.mark.parametrize(
    "region",
    [(300, 300, 600, 400), (300, 63, 600, 400), (0, 63, 800, 860), (670, 63, 800, 860), (0, 500, 1470, 423)],
)
def test_a_docked_pill_is_on_screen_and_outside_the_region(region):
    spot = dock_outside(region, 118, SCREEN)
    assert spot is not None
    pill = (spot[0], spot[1], 118, Metrics.HEIGHT)
    assert within(pill, SCREEN)
    rx, ry, rw, rh = region
    overlap_x = pill[0] < rx + rw and pill[0] + pill[2] > rx
    overlap_y = pill[1] < ry + rh and pill[1] + pill[3] > ry
    assert not (overlap_x and overlap_y)


def test_format_clock():
    assert [format_clock(value) for value in (0, 7.9, 60, 125, -3)] == ["0:00", "0:07", "1:00", "2:05", "0:00"]


def test_a_press_that_stays_within_the_threshold_is_a_click():
    from transcribe.pill_layout import is_drag

    assert not is_drag((100, 100), (100, 100))
    assert not is_drag((100, 100), (102, 102))           # 2.8 pt
    assert not is_drag((100, 100), (100 + Metrics.DRAG_THRESHOLD, 100))


def test_a_press_that_travels_is_a_drag():
    from transcribe.pill_layout import is_drag

    assert is_drag((100, 100), (104, 104))               # 5.7 pt
    assert is_drag((100, 100), (60, 100))
