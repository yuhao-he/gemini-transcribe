"""The on-screen furniture of a capture: area selection, the recording frame,
and the red pointer.

Three small windows, each owned by one class:

  * `AreaSelector`  — dims a screen and lets the user drag out a rectangle
    (or click once for the whole screen).
  * `RegionFrame`   — a thin red outline just outside the region being
    recorded, so it is obvious what is in the picture.
  * `PointerTrail`  — replaces the mouse cursor with a red dot that drags a
    fading tail, the "laser pointer" people want when they narrate a demo.
    It is an ordinary window, so it shows up in the recording too.

None of them ever becomes key or activates this app: the user is working in
some other application and must keep its focus. That is also why Esc during a
selection is not handled here — a window that cannot be key sees no keys — but
by the event tap, which calls `AreaSelector.cancel()` (see `coordinator.py`).

Main thread only. The geometry that can be pure is, and is unit-tested.
"""

from __future__ import annotations

import ctypes
import logging
import math
from collections import deque

import objc
from AppKit import (
    NSBackingStoreBuffered,
    NSBezierPath,
    NSColor,
    NSCompositingOperationCopy,
    NSEvent,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSPanel,
    NSRectFillUsingOperation,
    NSScreen,
    NSView,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowAnimationBehaviorNone,
    NSWindowCollectionBehaviorStationary,
    NSWindowStyleMaskBorderless,
    NSWindowStyleMaskNonactivatingPanel,
)
from Foundation import NSMakePoint, NSMakeRect, NSPointInRect, NSString
from Quartz import (
    CAShapeLayer,
    CATransaction,
    CFAbsoluteTimeGetCurrent,
    CGPathAddArc,
    CGPathAddEllipseInRect,
    CGPathAddLineToPoint,
    CGPathCloseSubpath,
    CGPathCreateMutable,
    CGPathMoveToPoint,
    kCGScreenSaverWindowLevel,
)

from .design import Colors, Fonts, cg
from .overlay import _invalidate, _schedule

log = logging.getLogger("transcribe.screen_ui")

__all__ = [
    "AreaSelector",
    "RegionFrame",
    "PointerTrail",
    "drag_rect",
    "tail_outline",
    "MIN_DRAG",
]

#: A drag smaller than this (points, either side) is a click: whole screen.
MIN_DRAG = 6.0

SELECTION_HINT = "Drag to select an area  ·  click for the whole screen  ·  esc to cancel"
DIM_ALPHA = 0.28
#: A finished selection is reported this long after the selector leaves the
#: screen. Whoever asked for it captures that area straight away, and must
#: not catch the selector's dimming or outline on its way out.
SETTLE_SECONDS = 0.1

FRAME_LINE_WIDTH = 2.0
FRAME_OUTSET = 3.0

POINTER_RADIUS = 7.0
POINTER_PRESSED_RADIUS = 5.0
POINTER_RING_RADIUS = 13.0
TRAIL_SECONDS = 0.32
TRAIL_MAX_POINTS = 28
POINTER_HZ = 60.0
POINTER_RED = (1.0, 0.23, 0.19)


# --------------------------------------------------------------------------
# Pure geometry
# --------------------------------------------------------------------------


def drag_rect(start, end, bounds, min_drag: float = MIN_DRAG):
    """The rectangle a drag selected, clipped to ``bounds``.

    A drag too small to be deliberate means "the whole screen" — the same
    gesture as a plain click. All in Cocoa screen coordinates.
    """
    bx, by, bw, bh = bounds
    left = max(bx, min(start[0], end[0]))
    right = min(bx + bw, max(start[0], end[0]))
    bottom = max(by, min(start[1], end[1]))
    top = min(by + bh, max(start[1], end[1]))
    if right - left < min_drag or top - bottom < min_drag:
        return (bx, by, bw, bh)
    return (left, bottom, right - left, top - bottom)


def tail_outline(points, radius: float):
    """A tapered ribbon along ``points`` (oldest first, newest last).

    Returns the polygon's vertices: down one side from the fat end at the
    pointer to the sharp tip, and back up the other. Empty when the pointer
    has not moved far enough to have a tail.
    """
    cleaned = []
    for point in points:
        if not cleaned or math.hypot(point[0] - cleaned[-1][0], point[1] - cleaned[-1][1]) >= 1.0:
            cleaned.append((float(point[0]), float(point[1])))
    count = len(cleaned)
    if count < 2:
        return []
    left, right = [], []
    for index, (x, y) in enumerate(cleaned):
        before = cleaned[max(0, index - 1)]
        after = cleaned[min(count - 1, index + 1)]
        dx, dy = after[0] - before[0], after[1] - before[1]
        length = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / length, dx / length
        half = radius * (index / (count - 1.0))     # 0 at the tip, full at the dot
        left.append((x + nx * half, y + ny * half))
        right.append((x - nx * half, y - ny * half))
    return left + right[::-1]


# --------------------------------------------------------------------------
# Window helpers
# --------------------------------------------------------------------------


def _overlay_panel(frame, level, click_through):
    panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        frame,
        NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel,
        NSBackingStoreBuffered,
        False,
    )
    # Level after floating: `setFloatingPanel_` resets it (see overlay.py).
    panel.setFloatingPanel_(True)
    panel.setLevel_(level)
    panel.setCollectionBehavior_(
        NSWindowCollectionBehaviorCanJoinAllSpaces
        | NSWindowCollectionBehaviorFullScreenAuxiliary
        | NSWindowCollectionBehaviorStationary
    )
    panel.setBackgroundColor_(NSColor.clearColor())
    panel.setOpaque_(False)
    panel.setHasShadow_(False)
    panel.setHidesOnDeactivate_(False)
    panel.setBecomesKeyOnlyIfNeeded_(True)
    panel.setIgnoresMouseEvents_(click_through)
    panel.setReleasedWhenClosed_(False)
    # No fade on order-out: these windows sit over what is about to be
    # captured, so "gone" has to mean gone on the next frame, not 0.2 s later.
    panel.setAnimationBehavior_(NSWindowAnimationBehaviorNone)
    return panel


def _screen_at(point):
    for screen in NSScreen.screens():
        if NSPointInRect(point, screen.frame()):
            return screen
    return NSScreen.mainScreen()


def _rect_tuple(rect):
    return (rect.origin.x, rect.origin.y, rect.size.width, rect.size.height)


# --------------------------------------------------------------------------
# AreaSelector
# --------------------------------------------------------------------------


class _SelectionView(NSView):
    """Dims the screen, punches the selection out, and reports the drag."""

    def initWithFrame_(self, frame):
        self = objc.super(_SelectionView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._owner = None
        self._start = None      # view coordinates
        self._current = None
        self._pointer = None
        return self

    def acceptsFirstMouse_(self, event):
        return True

    def isOpaque(self):
        return False

    @objc.python_method
    def selection(self):
        if self._start is None or self._current is None:
            return None
        x = min(self._start.x, self._current.x)
        y = min(self._start.y, self._current.y)
        return NSMakeRect(x, y, abs(self._start.x - self._current.x), abs(self._start.y - self._current.y))

    @objc.python_method
    def set_pointer(self, point):
        self._pointer = point
        if self._start is None:
            self.setNeedsDisplay_(True)

    def mouseDown_(self, event):
        self._start = self.convertPoint_fromView_(event.locationInWindow(), None)
        self._current = self._start
        self.setNeedsDisplay_(True)

    def mouseDragged_(self, event):
        if self._start is None:
            return
        self._current = self.convertPoint_fromView_(event.locationInWindow(), None)
        self.setNeedsDisplay_(True)

    def mouseUp_(self, event):
        if self._start is None:
            return
        self._current = self.convertPoint_fromView_(event.locationInWindow(), None)
        start, end = self._start, self._current
        self._start = self._current = None
        if self._owner is not None:
            self._owner._finished(start, end)

    def drawRect_(self, rect):
        bounds = self.bounds()
        NSColor.blackColor().colorWithAlphaComponent_(DIM_ALPHA).set()
        NSRectFillUsingOperation(bounds, NSCompositingOperationCopy)

        selection = self.selection()
        if selection is not None and selection.size.width > 0 and selection.size.height > 0:
            NSColor.clearColor().set()
            NSRectFillUsingOperation(selection, NSCompositingOperationCopy)
            NSColor.whiteColor().set()
            outline = NSBezierPath.bezierPathWithRect_(selection)
            outline.setLineWidth_(1.0)
            outline.stroke()
            self._draw_label(
                "%d × %d" % (round(selection.size.width), round(selection.size.height)),
                selection.origin.x + selection.size.width / 2.0,
                selection.origin.y - 22.0,
            )
            return

        if self._pointer is not None:
            NSColor.whiteColor().colorWithAlphaComponent_(0.7).set()
            lines = NSBezierPath.bezierPath()
            lines.moveToPoint_(NSMakePoint(bounds.origin.x, self._pointer.y))
            lines.lineToPoint_(NSMakePoint(bounds.origin.x + bounds.size.width, self._pointer.y))
            lines.moveToPoint_(NSMakePoint(self._pointer.x, bounds.origin.y))
            lines.lineToPoint_(NSMakePoint(self._pointer.x, bounds.origin.y + bounds.size.height))
            lines.setLineWidth_(0.5)
            lines.stroke()
        self._draw_label(
            SELECTION_HINT, bounds.size.width / 2.0, bounds.size.height - 64.0
        )

    @objc.python_method
    def _draw_label(self, text, centre_x, y):
        attributes = {
            NSFontAttributeName: Fonts.label,
            NSForegroundColorAttributeName: NSColor.whiteColor(),
        }
        string = NSString.stringWithString_(text)
        size = string.sizeWithAttributes_(attributes)
        bounds = self.bounds()
        pad_x, pad_y = 10.0, 5.0
        width, height = size.width + 2 * pad_x, size.height + 2 * pad_y
        x = max(4.0, min(bounds.size.width - width - 4.0, centre_x - width / 2.0))
        y = max(4.0, min(bounds.size.height - height - 4.0, y))
        plate = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(x, y, width, height), height / 2.0, height / 2.0
        )
        NSColor.blackColor().colorWithAlphaComponent_(0.72).set()
        plate.fill()
        string.drawAtPoint_withAttributes_(NSMakePoint(x + pad_x, y + pad_y), attributes)


class AreaSelector:
    """Asks the user for a rectangle of screen. Main thread only."""

    def __init__(self):
        self._panel = None
        self._view = None
        self._timer = None
        self._callback = None
        self._screen_rect = None
        #: (timer, callback) while a finished selection waits for the screen
        #: to settle before it is reported.
        self._pending = None

    @property
    def active(self) -> bool:
        return self._panel is not None

    @property
    def panel(self):
        return self._panel

    def window_numbers(self):
        return [int(self._panel.windowNumber())] if self._panel is not None else []

    def begin(self, on_done):
        """Show the selection UI. ``on_done(rect)``; rect is None on cancel.

        The rectangle is in Cocoa screen coordinates.
        """
        self.cancel()
        screen = _screen_at(NSEvent.mouseLocation())
        if screen is None:
            on_done(None)
            return
        frame = screen.frame()
        self._screen_rect = _rect_tuple(frame)
        # One below the pill, so the pill stays visible (and out of the way).
        panel = _overlay_panel(frame, kCGScreenSaverWindowLevel - 1, click_through=False)
        view = _SelectionView.alloc().initWithFrame_(
            NSMakeRect(0, 0, frame.size.width, frame.size.height)
        )
        view._owner = self
        panel.setContentView_(view)
        self._panel = panel
        self._view = view
        self._callback = on_done
        panel.orderFrontRegardless()
        self._timer = _schedule(1.0 / 60.0, self._track_pointer, True)
        self._track_pointer()

    def cancel(self):
        """Dismiss without a selection (Esc, or the session ended).

        Also withdraws a selection that is still waiting to be reported: the
        owner gets exactly one answer, and here it is None.
        """
        pending, self._pending = self._pending, None
        if pending is not None:
            timer, callback = pending
            _invalidate(timer)
            callback(None)
            return
        callback = self._close()
        if callback is not None:
            callback(None)

    def select(self, rect):
        """Finish with ``rect`` as if it had been dragged. For tests and the menu.

        The selector leaves the screen at once; the area is reported
        `SETTLE_SECONDS` later, once nothing of the selector can end up in a
        capture of it.
        """
        callback = self._close()
        if callback is None:
            return
        rect = tuple(rect)
        timer = _schedule(SETTLE_SECONDS, lambda: self._report(rect), False)
        self._pending = (timer, callback)

    def _report(self, rect):
        pending, self._pending = self._pending, None
        if pending is not None:
            pending[1](rect)

    # -- internals ----------------------------------------------------------

    def _track_pointer(self):
        if self._panel is None or self._view is None:
            return
        point = NSEvent.mouseLocation()
        origin = self._panel.frame().origin
        self._view.set_pointer(NSMakePoint(point.x - origin.x, point.y - origin.y))

    def _finished(self, start, end):
        """The view saw mouse-up. Points are in the view (= screen-local)."""
        if self._panel is None:
            return
        origin = self._panel.frame().origin
        rect = drag_rect(
            (origin.x + start.x, origin.y + start.y),
            (origin.x + end.x, origin.y + end.y),
            self._screen_rect,
        )
        self.select(rect)

    def _close(self):
        self._timer = _invalidate(self._timer)
        panel, self._panel = self._panel, None
        callback, self._callback = self._callback, None
        if self._view is not None:
            self._view._owner = None
            self._view = None
        if panel is not None:
            panel.orderOut_(None)
        return callback


# --------------------------------------------------------------------------
# RegionFrame
# --------------------------------------------------------------------------


class _FrameView(NSView):
    def isOpaque(self):
        return False

    def drawRect_(self, rect):
        inset = FRAME_LINE_WIDTH / 2.0
        bounds = self.bounds()
        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(
                inset, inset, bounds.size.width - 2 * inset, bounds.size.height - 2 * inset
            ),
            3.0,
            3.0,
        )
        path.setLineWidth_(FRAME_LINE_WIDTH)
        Colors.g_red.set()
        path.stroke()


class RegionFrame:
    """A red outline hugging the outside of the recorded region."""

    def __init__(self):
        self._panel = None

    @property
    def visible(self) -> bool:
        return self._panel is not None

    def window_numbers(self):
        return [int(self._panel.windowNumber())] if self._panel is not None else []

    def show(self, rect):
        self.hide()
        x, y, width, height = rect
        frame = NSMakeRect(
            x - FRAME_OUTSET, y - FRAME_OUTSET, width + 2 * FRAME_OUTSET, height + 2 * FRAME_OUTSET
        )
        panel = _overlay_panel(frame, kCGScreenSaverWindowLevel - 1, click_through=True)
        panel.setContentView_(
            _FrameView.alloc().initWithFrame_(NSMakeRect(0, 0, frame.size.width, frame.size.height))
        )
        panel.orderFrontRegardless()
        self._panel = panel

    def hide(self):
        panel, self._panel = self._panel, None
        if panel is not None:
            panel.orderOut_(None)


# --------------------------------------------------------------------------
# PointerTrail
# --------------------------------------------------------------------------


class PointerTrail:
    """A red dot with a fading tail where the mouse cursor used to be.

    Layers, not `drawRect_`: the window covers a whole Retina screen, and
    repainting that at 60 Hz to move a 14-point dot would be absurd. Two
    shape layers are repositioned instead.
    """

    def __init__(self):
        self._panel = None
        self._timer = None
        self._tail = None
        self._dot = None
        self._ring = None
        self._points = deque(maxlen=TRAIL_MAX_POINTS)
        self._cursor_hidden = False
        self._pressed = False

    @property
    def active(self) -> bool:
        return self._panel is not None

    @property
    def cursor_hidden(self) -> bool:
        return self._cursor_hidden

    def window_numbers(self):
        return [int(self._panel.windowNumber())] if self._panel is not None else []

    def start(self, screen_point=None):
        """Show the pointer on the screen holding ``screen_point`` (or the mouse)."""
        self.stop()
        point = NSEvent.mouseLocation()
        anchor = NSMakePoint(*screen_point) if screen_point is not None else point
        screen = _screen_at(anchor)
        if screen is None:
            return
        frame = screen.frame()
        # Above the pill: with the real cursor hidden this *is* the cursor,
        # and it has to stay visible over our own controls too.
        panel = _overlay_panel(frame, kCGScreenSaverWindowLevel + 1, click_through=True)
        view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, frame.size.width, frame.size.height))
        view.setWantsLayer_(True)
        panel.setContentView_(view)
        root = view.layer()

        red = NSColor.colorWithSRGBRed_green_blue_alpha_(*POINTER_RED, 1.0)
        tail = CAShapeLayer.layer()
        tail.setFillColor_(cg(red.colorWithAlphaComponent_(0.42)))
        tail.setStrokeColor_(None)
        root.addSublayer_(tail)

        ring = CAShapeLayer.layer()
        ring.setFillColor_(cg(red.colorWithAlphaComponent_(0.22)))
        ring.setStrokeColor_(cg(red.colorWithAlphaComponent_(0.7)))
        ring.setLineWidth_(1.5)
        ring.setHidden_(True)
        root.addSublayer_(ring)

        dot = CAShapeLayer.layer()
        dot.setFillColor_(cg(red))
        dot.setStrokeColor_(cg(NSColor.whiteColor().colorWithAlphaComponent_(0.9)))
        dot.setLineWidth_(1.5)
        dot.setShadowColor_(cg(red))
        dot.setShadowOpacity_(0.6)
        dot.setShadowRadius_(5.0)
        dot.setShadowOffset_((0.0, 0.0))
        root.addSublayer_(dot)

        self._panel, self._tail, self._dot, self._ring = panel, tail, dot, ring
        self._points.clear()
        self._pressed = False
        self._set_dot_radius(POINTER_RADIUS)
        panel.orderFrontRegardless()
        self._cursor_hidden = _hide_system_cursor()
        self._timer = _schedule(1.0 / POINTER_HZ, self._tick, True)
        self._tick()

    def stop(self):
        self._timer = _invalidate(self._timer)
        if self._cursor_hidden:
            _show_system_cursor()
            self._cursor_hidden = False
        panel, self._panel = self._panel, None
        self._tail = self._dot = self._ring = None
        self._points.clear()
        if panel is not None:
            panel.orderOut_(None)

    # -- internals ----------------------------------------------------------

    def _set_dot_radius(self, radius):
        path = CGPathCreateMutable()
        CGPathAddEllipseInRect(path, None, NSMakeRect(-radius, -radius, 2 * radius, 2 * radius))
        self._dot.setPath_(path)
        ring = CGPathCreateMutable()
        CGPathAddArc(ring, None, 0.0, 0.0, POINTER_RING_RADIUS, 0.0, 2 * math.pi, False)
        self._ring.setPath_(ring)

    def _tick(self):
        if self._panel is None:
            return
        now = CFAbsoluteTimeGetCurrent()
        mouse = NSEvent.mouseLocation()
        origin = self._panel.frame().origin
        x, y = mouse.x - origin.x, mouse.y - origin.y
        self._points.append((x, y, now))
        while self._points and now - self._points[0][2] > TRAIL_SECONDS:
            self._points.popleft()

        pressed = bool(NSEvent.pressedMouseButtons() & 1)
        CATransaction.begin()
        CATransaction.setDisableActions_(True)
        if pressed != self._pressed:
            self._pressed = pressed
            self._set_dot_radius(POINTER_PRESSED_RADIUS if pressed else POINTER_RADIUS)
            self._ring.setHidden_(not pressed)
        self._dot.setPosition_((x, y))
        self._ring.setPosition_((x, y))

        outline = tail_outline(
            [(px, py) for px, py, _ in self._points],
            POINTER_PRESSED_RADIUS if pressed else POINTER_RADIUS,
        )
        path = CGPathCreateMutable()
        if outline:
            CGPathMoveToPoint(path, None, outline[0][0], outline[0][1])
            for px, py in outline[1:]:
                CGPathAddLineToPoint(path, None, px, py)
            CGPathCloseSubpath(path)
        self._tail.setPath_(path)
        CATransaction.commit()


# --------------------------------------------------------------------------
# The system cursor
# --------------------------------------------------------------------------

_cursor_libraries = None


def _libraries():
    global _cursor_libraries
    if _cursor_libraries is None:
        graphics = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        foundation = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        _cursor_libraries = (graphics, foundation)
    return _cursor_libraries


def _hide_system_cursor() -> bool:
    """Hide the real cursor system-wide. Returns True if it is now hidden.

    `CGDisplayHideCursor` only works for the frontmost application, and this
    app is never frontmost. The window server lifts that rule for a connection
    with the `SetsCursorInBackground` property — the same switch macOS's own
    `screencapture` flips. It is not public API, so every step is guarded: if
    any of it is missing the user simply sees the arrow next to the red dot,
    and the recording (which leaves the system cursor out) is unaffected.
    """
    try:
        import Quartz  # noqa: PLC0415

        graphics, foundation = _libraries()
        graphics.CGSMainConnectionID.restype = ctypes.c_int
        graphics.CGSSetConnectionProperty.restype = ctypes.c_int
        graphics.CGSSetConnectionProperty.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        foundation.CFStringCreateWithCString.restype = ctypes.c_void_p
        foundation.CFStringCreateWithCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        connection = graphics.CGSMainConnectionID()
        name = foundation.CFStringCreateWithCString(None, b"SetsCursorInBackground", 0x08000100)
        true = ctypes.c_void_p.in_dll(foundation, "kCFBooleanTrue")
        graphics.CGSSetConnectionProperty(connection, connection, name, true)
        return Quartz.CGDisplayHideCursor(Quartz.CGMainDisplayID()) == 0
    except Exception as exc:  # pragma: no cover - private API went away
        log.warning("could not hide the system cursor: %s", exc)
        return False


def _show_system_cursor() -> None:
    try:
        import Quartz  # noqa: PLC0415

        Quartz.CGDisplayShowCursor(Quartz.CGMainDisplayID())
    except Exception as exc:  # pragma: no cover
        log.warning("could not show the system cursor: %s", exc)
