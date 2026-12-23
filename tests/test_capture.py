"""The pure half of screen capture: geometry, file naming, housekeeping.

Nothing here needs Screen Recording permission. Real captures are exercised
in `tests/e2e/`.
"""

from __future__ import annotations

import os
import struct
from datetime import datetime

from transcribe.capture import (
    SCREENSHOT,
    VIDEO,
    capture_path,
    display_rect,
    mp4_duration,
    pixel_size,
    prune_captures,
)

# --------------------------------------------------------------------------
# Coordinates
# --------------------------------------------------------------------------

PRIMARY = (0.0, 0.0, 1470.0, 956.0)   # CGDisplayBounds: global, origin top-left


def test_display_rect_flips_y_on_the_primary_display():
    # A Cocoa rect whose *bottom* is 100 pt above the bottom of the screen.
    assert display_rect((200, 100, 400, 300), 956.0, PRIMARY) == (200.0, 556.0, 400.0, 300.0)


def test_display_rect_of_the_whole_screen_is_the_whole_display():
    assert display_rect((0, 0, 1470, 956), 956.0, PRIMARY) == (0.0, 0.0, 1470.0, 956.0)


def test_display_rect_on_a_display_to_the_right_and_higher():
    # CG bounds (1470, -124, 1920, 1080): its top is 124 pt above the primary's.
    second = (1470.0, -124.0, 1920.0, 1080.0)
    # Cocoa: that display spans y from 956-(-124)-1080 = 0 ... up to 1080.
    rect = display_rect((1570, 980, 500, 100), 956.0, second)
    assert rect == (100.0, 0.0, 500.0, 100.0)


def test_display_rect_is_clipped_to_the_display():
    left, top, width, height = display_rect((-50, -50, 300, 300), 956.0, PRIMARY)
    assert (left, width) == (0.0, 250.0)
    assert top + height == 956.0 and height == 250.0


def test_pixel_size_scales_and_stays_even():
    assert pixel_size(400, 300, 2.0) == (800, 600)
    assert pixel_size(400.5, 300.5, 1.0) == (400, 300)
    assert pixel_size(333, 111, 1.0) == (332, 110)   # H.264 refuses odd sizes
    assert pixel_size(0.2, 0.2, 2.0) == (2, 2)


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------


def test_capture_paths_are_readable_and_typed(tmp_path):
    when = datetime(2026, 12, 20, 21, 3, 11)
    assert capture_path(SCREENSHOT, when, tmp_path).name == "Screenshot 2026-12-20 at 21.03.11.png"
    assert capture_path(VIDEO, when, tmp_path).name == "Screen Recording 2026-12-20 at 21.03.11.mp4"


def test_capture_path_never_overwrites(tmp_path):
    when = datetime(2026, 12, 20, 21, 3, 11)
    first = capture_path(SCREENSHOT, when, tmp_path)
    first.write_bytes(b"x")
    second = capture_path(SCREENSHOT, when, tmp_path)
    second.write_bytes(b"x")
    third = capture_path(SCREENSHOT, when, tmp_path)
    assert len({first, second, third}) == 3
    assert second.name.endswith("(2).png") and third.name.endswith("(3).png")


def test_prune_removes_only_old_captures(tmp_path):
    old = tmp_path / "Screenshot old.png"
    new = tmp_path / "Screen Recording new.mp4"
    other = tmp_path / "notes.txt"
    for path in (old, new, other):
        path.write_bytes(b"x")
    now = 1_000_000.0
    os.utime(old, (now - 10 * 24 * 3600, now - 10 * 24 * 3600))
    os.utime(new, (now - 3600, now - 3600))
    os.utime(other, (now - 10 * 24 * 3600, now - 10 * 24 * 3600))

    assert prune_captures(tmp_path, now=now) == 1
    assert not old.exists() and new.exists() and other.exists()


def test_prune_of_a_missing_directory_is_a_no_op(tmp_path):
    assert prune_captures(tmp_path / "nope") == 0


# --------------------------------------------------------------------------
# mp4 duration
# --------------------------------------------------------------------------


def _atom(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _movie(timescale: int, duration: int, version: int = 0) -> bytes:
    if version == 1:
        mvhd = bytes([1, 0, 0, 0]) + bytes(16) + struct.pack(">IQ", timescale, duration)
    else:
        mvhd = bytes([0, 0, 0, 0]) + bytes(8) + struct.pack(">II", timescale, duration)
    return (
        _atom(b"ftyp", b"isom\x00\x00\x02\x00")
        + _atom(b"mdat", b"\x00" * 64)
        + _atom(b"moov", _atom(b"mvhd", mvhd + bytes(80)))
    )


def test_mp4_duration_reads_mvhd(tmp_path):
    path = tmp_path / "a.mp4"
    path.write_bytes(_movie(600, 1500))
    assert mp4_duration(path) == 2.5


def test_mp4_duration_reads_a_64_bit_mvhd(tmp_path):
    path = tmp_path / "a.mp4"
    path.write_bytes(_movie(1000, 12_340, version=1))
    assert mp4_duration(path) == 12.34


def test_mp4_duration_of_an_unfinalised_file_is_none(tmp_path):
    path = tmp_path / "a.mp4"
    path.write_bytes(_atom(b"ftyp", b"isom") + _atom(b"mdat", b"\x00" * 32))   # no moov
    assert mp4_duration(path) is None
    assert mp4_duration(tmp_path / "missing.mp4") is None
    garbage = tmp_path / "g.mp4"
    garbage.write_bytes(b"not a movie at all")
    assert mp4_duration(garbage) is None
