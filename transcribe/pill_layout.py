"""Where the pill and its chips go. Pure arithmetic, no AppKit.

The pill has two lives. Until it is clicked it *follows* the pointer; a click
*pins* it to the screen so it can be used as a control, and from then on a
tray of chips hangs off it: the two capture options, and one chip per
screenshot or recording already taken.

Everything on screen has to stay on screen. A pill pinned in a corner still
has to show a full tray, so the tray flips above the capsule when there is no
room below, right-aligns when there is no room to the right, and as a last
resort slides along the edge on its own. Those rules live here, away from the
windows, so a test can push the pill into every corner without a display.

Coordinates are Cocoa screen coordinates throughout: origin bottom-left, y up.
Rectangles are ``(x, y, width, height)`` tuples.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

__all__ = [
    "Metrics",
    "Placement",
    "TrayLayout",
    "flow",
    "place_following",
    "place_pinned",
    "dock_outside",
    "panel_frame",
    "contains",
    "inflate",
    "union",
    "within",
    "format_clock",
    "is_drag",
]

Rect = tuple[float, float, float, float]


class Metrics:
    """The compact pill. One place, so the windows and the tests agree."""

    HEIGHT = 28.0
    PADDING_H = 10.0
    CONTENT_SPACING = 6.0

    WIDTH_WITH_TEXT = 300.0
    WIDTH_PROCESSING_BARE = 44.0
    WIDTH_MAX = 440.0
    WIDTH_SUCCESS = HEIGHT

    #: Anchor: below-right of the pointer.
    ANCHOR_DX = 14.0
    ANCHOR_DY = 14.0

    #: Transparent slack around the content so shadows are not clipped.
    PANEL_MARGIN = 14.0

    CHIP_HEIGHT = 22.0
    CHIP_GAP = 5.0
    CHIP_ROW_GAP = 5.0
    CHIP_PADDING_H = 8.0
    CHIP_ICON_GAP = 4.0
    CHIP_CLOSE_SIZE = 14.0
    CHIP_CLOSE_GAP = 4.0
    CHIP_CLOSE_TRAILING = 4.0
    #: Gap between the capsule and the tray of chips.
    TRAY_GAP = 5.0
    TRAY_MAX_WIDTH = 360.0

    #: The pointer may wander this far from a resting pill before the pill
    #: starts following again. It has to exceed the anchor offset, or the pill
    #: could never be reached.
    REST_SLACK = 26.0
    #: Seconds of stillness before the pill rests (and can be walked up to).
    REST_DWELL = 0.18

    #: A press that travels further than this is a drag, not a click.
    DRAG_THRESHOLD = 4.0

    #: Gap between a recorded region and the pill docked beside it.
    DOCK_GAP = 10.0


@dataclass(frozen=True)
class Placement:
    """Screen positions for one frame of the pill."""

    capsule: Rect
    #: None when there are no chips.
    tray: Rect | None
    flipped: bool
    tray_above: bool


@dataclass(frozen=True)
class TrayLayout:
    """Chip origins inside the tray (tray-local, origin bottom-left)."""

    origins: tuple[tuple[float, float], ...]
    width: float
    height: float


# --------------------------------------------------------------------------
# Rect helpers
# --------------------------------------------------------------------------


def inflate(rect: Rect, amount: float) -> Rect:
    x, y, width, height = rect
    return (x - amount, y - amount, width + 2 * amount, height + 2 * amount)


def union(a: Rect, b: Rect | None) -> Rect:
    if b is None:
        return a
    left = min(a[0], b[0])
    bottom = min(a[1], b[1])
    right = max(a[0] + a[2], b[0] + b[2])
    top = max(a[1] + a[3], b[1] + b[3])
    return (left, bottom, right - left, top - bottom)


def contains(rect: Rect, x: float, y: float) -> bool:
    return rect[0] <= x < rect[0] + rect[2] and rect[1] <= y < rect[1] + rect[3]


def within(inner: Rect, outer: Rect, tolerance: float = 0.01) -> bool:
    """Is ``inner`` entirely inside ``outer``?"""
    return (
        inner[0] >= outer[0] - tolerance
        and inner[1] >= outer[1] - tolerance
        and inner[0] + inner[2] <= outer[0] + outer[2] + tolerance
        and inner[1] + inner[3] <= outer[1] + outer[3] + tolerance
    )


def _clamp(value: float, low: float, high: float) -> float:
    """Clamp, preferring ``low`` when the range is inverted (content too big)."""
    return max(low, min(high, value))


# --------------------------------------------------------------------------
# Chips
# --------------------------------------------------------------------------


def flow(
    widths: Sequence[float],
    max_width: float = Metrics.TRAY_MAX_WIDTH,
    gap: float = Metrics.CHIP_GAP,
    row_gap: float = Metrics.CHIP_ROW_GAP,
    height: float = Metrics.CHIP_HEIGHT,
) -> TrayLayout:
    """Lay chips out left to right, wrapping into rows, first row on top."""
    if not widths:
        return TrayLayout((), 0.0, 0.0)
    rows: list[list[int]] = [[]]
    x = 0.0
    xs: list[float] = []
    for index, width in enumerate(widths):
        if rows[-1] and x + width > max_width:
            rows.append([])
            x = 0.0
        rows[-1].append(index)
        xs.append(x)
        x += width + gap
    total_height = len(rows) * height + (len(rows) - 1) * row_gap
    total_width = 0.0
    origins: list[tuple[float, float]] = [(0.0, 0.0)] * len(widths)
    for row_index, row in enumerate(rows):
        y = total_height - (row_index + 1) * height - row_index * row_gap
        for index in row:
            origins[index] = (xs[index], y)
            total_width = max(total_width, xs[index] + widths[index])
    return TrayLayout(tuple(origins), total_width, total_height)


# --------------------------------------------------------------------------
# Placement
# --------------------------------------------------------------------------


def place_following(mouse_x: float, mouse_y: float, width: float, visible: Rect) -> Placement:
    """The capsule below-right of the pointer, flipped and clamped on screen.

    A following pill never has a tray: chips only exist once it is pinned.
    """
    vx, vy, vw, vh = visible
    x = mouse_x + Metrics.ANCHOR_DX
    y = mouse_y - Metrics.ANCHOR_DY - Metrics.HEIGHT
    flipped = x + width > vx + vw
    if flipped:
        x = mouse_x - Metrics.ANCHOR_DX - width
    x = _clamp(x, vx, vx + vw - width)
    y = _clamp(y, vy, vy + vh - Metrics.HEIGHT)
    return Placement((x, y, width, Metrics.HEIGHT), None, flipped, False)


def place_pinned(
    anchor_x: float,
    anchor_y: float,
    flipped: bool,
    width: float,
    tray_width: float,
    tray_height: float,
    visible: Rect,
) -> Placement:
    """A pinned capsule and its tray, with nothing off screen.

    ``anchor_x`` is the capsule's fixed edge — its left edge, or its right
    edge when ``flipped`` — so a width change grows away from the edge the
    pill was pinned against. ``anchor_y`` is the capsule's bottom.

    The capsule is clamped first; then the tray goes below it, or above when
    there is no room below, and is aligned to the capsule's fixed edge unless
    that would push it off screen.
    """
    vx, vy, vw, vh = visible
    height = Metrics.HEIGHT
    x = anchor_x - width if flipped else anchor_x
    x = _clamp(x, vx, vx + vw - width)
    y = _clamp(anchor_y, vy, vy + vh - height)
    if tray_height <= 0 or tray_width <= 0:
        return Placement((x, y, width, height), None, flipped, False)

    reach = Metrics.TRAY_GAP + tray_height
    fits_below = y - reach >= vy
    fits_above = y + height + reach <= vy + vh
    tray_above = not fits_below and fits_above
    if not fits_below and not fits_above:
        # A screen too short for both: keep the tray below and lift the capsule.
        y = _clamp(vy + reach, vy, vy + vh - height)
    tray_y = y + height + Metrics.TRAY_GAP if tray_above else y - reach

    tray_x = x + width - tray_width if flipped else x
    if tray_x + tray_width > vx + vw:
        tray_x = x + width - tray_width  # right-align to the capsule instead
    if tray_x < vx:
        tray_x = x                        # ... or left-align
    tray_x = _clamp(tray_x, vx, vx + vw - tray_width)
    return Placement(
        (x, y, width, height), (tray_x, tray_y, tray_width, tray_height), flipped, tray_above
    )


def dock_outside(region: Rect, width: float, visible: Rect) -> tuple[float, float] | None:
    """A capsule origin just outside ``region``, or None if nothing fits.

    Used when a recording starts: the pill moves out of the picture rather
    than sitting in it. Below the region first (like the system's own
    recording bar), then above, then to either side.
    """
    vx, vy, vw, vh = visible
    rx, ry, rw, rh = region
    height = Metrics.HEIGHT
    gap = Metrics.DOCK_GAP
    x = _clamp(rx, vx, vx + vw - width)
    if ry - gap - height >= vy:
        return (x, ry - gap - height)
    if ry + rh + gap + height <= vy + vh:
        return (x, ry + rh + gap)
    y = _clamp(ry, vy, vy + vh - height)
    if rx + rw + gap + width <= vx + vw:
        return (rx + rw + gap, y)
    if rx - gap - width >= vx:
        return (rx - gap - width, y)
    return None


def panel_frame(placement: Placement) -> Rect:
    """The window frame that holds one placement.

    The capsule is given a slot ``WIDTH_MAX`` wide growing away from its fixed
    edge, so its width can animate without the window resizing every frame.
    """
    x, y, width, height = placement.capsule
    if placement.flipped:
        slot = (x + width - Metrics.WIDTH_MAX, y, Metrics.WIDTH_MAX, height)
    else:
        slot = (x, y, Metrics.WIDTH_MAX, height)
    return inflate(union(slot, placement.tray), Metrics.PANEL_MARGIN)


def format_clock(seconds: float) -> str:
    """``m:ss`` for the dictation timer, the recording timer and video chips."""
    whole = max(0, int(seconds))
    return "%d:%02d" % (whole // 60, whole % 60)


def is_drag(start: tuple[float, float], now: tuple[float, float]) -> bool:
    """Has a press moved far enough to be a drag rather than a click?"""
    return math.hypot(now[0] - start[0], now[1] - start[1]) > Metrics.DRAG_THRESHOLD
