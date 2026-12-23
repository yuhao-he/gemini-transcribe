"""The pure geometry behind area selection and the pointer's tail."""

from __future__ import annotations

import math

import pytest

pytest.importorskip("AppKit")

from transcribe.screen_ui import MIN_DRAG, drag_rect, tail_outline  # noqa: E402

SCREEN = (0.0, 0.0, 1470.0, 956.0)


def test_a_drag_in_any_direction_gives_the_same_rectangle():
    expected = (100.0, 200.0, 300.0, 150.0)
    assert drag_rect((100, 200), (400, 350), SCREEN) == expected
    assert drag_rect((400, 350), (100, 200), SCREEN) == expected
    assert drag_rect((100, 350), (400, 200), SCREEN) == expected


def test_a_click_selects_the_whole_screen():
    assert drag_rect((500, 500), (500, 500), SCREEN) == SCREEN
    assert drag_rect((500, 500), (500 + MIN_DRAG - 1, 900), SCREEN) == SCREEN


def test_a_drag_past_the_edge_is_clipped_to_the_screen():
    assert drag_rect((1400, 900), (2000, 1200), SCREEN) == (1400.0, 900.0, 70.0, 56.0)


def test_a_drag_on_a_second_display_stays_on_it():
    second = (1470.0, -124.0, 1920.0, 1080.0)
    assert drag_rect((1500, 0), (1800, 300), second) == (1500.0, 0.0, 300.0, 300.0)


def test_a_still_pointer_has_no_tail():
    assert tail_outline([], 7) == []
    assert tail_outline([(10, 10)], 7) == []
    assert tail_outline([(10, 10), (10.2, 10.1), (10.1, 10.3)], 7) == []


def test_the_tail_is_sharp_at_the_old_end_and_fat_at_the_pointer():
    points = [(float(x), 100.0) for x in range(0, 101, 10)]   # moving right
    outline = tail_outline(points, 7)
    assert len(outline) == 2 * len(points)
    # The tip: both sides meet on the path.
    assert outline[0] == outline[-1] == (0.0, 100.0)
    # At the pointer the ribbon is exactly one dot wide.
    newest_left, newest_right = outline[len(points) - 1], outline[len(points)]
    assert math.isclose(math.dist(newest_left, newest_right), 14.0)
    # ... and it widens monotonically in between.
    widths = [math.dist(outline[i], outline[-1 - i]) for i in range(len(points))]
    assert widths == sorted(widths)
