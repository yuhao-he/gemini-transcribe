"""The pill overlay — a non-activating panel that follows the mouse until the
user starts to speak (or clicks or drags it), and then stays put.

Ported from the Jot reference app's HUD:
  reference/jot/App/Sources/HUD/PillHUDController.swift
  reference/jot/App/Sources/HUD/PillView.swift
  reference/jot/App/Sources/HUD/WaveformView.swift
  reference/jot/App/Sources/HUD/GeminiSweep.swift

Contract: PLAN.md §7. Jot parks its pill at the bottom of the screen holding
the focused window; this app's pill instead tracks the pointer (spec §7
"Follows the mouse"), so the positioning code is ours and the visuals are Jot's.

While it is listening the pill is also a control. Clicking it *pins* it to
the screen and opens a tray of chips below it: the two capture options
(Screenshot, Record), and one removable chip per capture already taken. The
arithmetic that keeps all of that on screen is in `pill_layout.py`.

The capsule can also be dragged: a press that moves more than a few points
pins the pill and carries it with the pointer, and its release is not a click.

The pill appears at the pointer and follows it only while nothing has been said
yet; `hold_still()` then fixes it for the rest of that dictation. Until then, a
pill that tracks the pointer 1:1 can never be clicked, so it *rests* once
the pointer has been still for a moment and only follows again when the
pointer leaves its neighbourhood. And because it sits beside the pointer, the
panel ignores mouse events except while the pointer is actually over
something clickable — a click anywhere else always reaches the app beneath.

Everything here is main-thread only.
"""

from __future__ import annotations

import math

import objc
from AppKit import (
    NSBezierPath,
    NSColor,
    NSEdgeInsetsMake,
    NSEvent,
    NSImage,
    NSImageResizingModeStretch,
    NSImageView,
    NSLineBreakByTruncatingHead,
    NSLineBreakByTruncatingTail,
    NSPanel,
    NSScreen,
    NSTextField,
    NSTextAlignmentLeft,
    NSTextAlignmentRight,
    NSView,
    NSVisualEffectBlendingModeBehindWindow,
    NSVisualEffectMaterialHUDWindow,
    NSVisualEffectStateActive,
    NSVisualEffectView,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowCollectionBehaviorStationary,
    NSWindowStyleMaskBorderless,
    NSWindowStyleMaskNonactivatingPanel,
    NSBackingStoreBuffered,
)
from Foundation import (
    NSMakePoint,
    NSMakeRect,
    NSMakeSize,
    NSObject,
    NSPointInRect,
    NSTimer,
    NSZeroRect,
)
from Quartz import (
    CAGradientLayer,
    CALayer,
    CAShapeLayer,
    kCALineCapRound,
    kCALineJoinRound,
    CATransaction,
    CFAbsoluteTimeGetCurrent,
    CGPathAddLineToPoint,
    CGPathCreateMutable,
    CGPathMoveToPoint,
    kCGScreenSaverWindowLevel,
)

from . import pill_layout
from .pill_layout import Metrics, contains, inflate
from .design import (
    ERROR_TINT_ALPHA,
    SHADOW_OFFSET_Y,
    SHADOW_OPACITY,
    SHADOW_RADIUS,
    Colors,
    Fonts,
    Motion,
    Radius,
    Spacing,
    StateLayer,
    cg,
    reduce_motion,
)

__all__ = ["OverlayController"]


# --------------------------------------------------------------------------
# Geometry (PLAN.md §7 "Geometry")
# --------------------------------------------------------------------------

class Pill:
    HEIGHT = Metrics.HEIGHT
    RADIUS = Radius.full(HEIGHT)
    PADDING_H = Metrics.PADDING_H
    CONTENT_SPACING = Metrics.CONTENT_SPACING

    WIDTH_WITH_TEXT = Metrics.WIDTH_WITH_TEXT
    WIDTH_PROCESSING_BARE = Metrics.WIDTH_PROCESSING_BARE
    WIDTH_MAX = Metrics.WIDTH_MAX
    WIDTH_SUCCESS = Metrics.WIDTH_SUCCESS

    FOLLOW_HZ = 60.0
    WAVEFORM_HZ_LISTENING = 24.0
    WAVEFORM_HZ_PROCESSING = 12.0

    TIMER_VISIBLE_AFTER = 10.0     # seconds
    NOTICE_DURATION = 2.5
    ERROR_DURATION = 6.0

    RECALL_HINT = "tap to paste · esc"
    RECALL_SYMBOL = "arrow.uturn.backward"
    RECALL_SYMBOL_SIZE = 10.0
    ERROR_SYMBOL = "exclamationmark.circle.fill"
    ERROR_SYMBOL_SIZE = 11.0

    #: The trailing glyph that says "this pill can be clicked".
    ATTACH_SYMBOL = "plus.viewfinder"
    ATTACH_SYMBOL_SIZE = 11.0
    STOP_SYMBOL = "stop.circle.fill"
    STOP_SYMBOL_SIZE = 13.0
    ACCESSORY_LABEL_GAP = 3.0

    CHECK_BOX = 13.0
    CHECK_LINE_WIDTH = 2.0


class Waveform:
    BARS = 5
    BAR_WIDTH = 3.0
    GAP = 2.5
    MIN_HEIGHT = 3.0
    MAX_HEIGHT = 18.0
    STILL_RANGE = 7.0                              # Reduce Motion bar spread
    CORNER = BAR_WIDTH / 2.0
    WEIGHTS = (0.6, 0.88, 1.0, 0.8, 0.55)
    PHASES = (0.0, 0.9, 1.7, 2.6, 3.4)
    ATTACK = 0.38
    RELEASE = 0.09
    SHIMMER_BASE_HZ = 2.4
    SHIMMER_STEP_HZ = 0.55
    SHIMMER_DEPTH = 0.35
    IDLE_HZ = 0.8
    IDLE_AMPLITUDE = 1.0
    PROCESSING_PERIOD = 1.4
    PROCESSING_CENTER = 8.0
    PROCESSING_AMPLITUDE = 3.0
    SWEEP_PERIOD = 1.2
    TOTAL_WIDTH = BAR_WIDTH * BARS + GAP * (BARS - 1)   # 25


class Chips:
    """The tray under a pinned pill."""

    HEIGHT = Metrics.CHIP_HEIGHT
    RADIUS = HEIGHT / 2.0
    SYMBOL_SIZE = 10.0
    CLOSE_SYMBOL = "xmark.circle.fill"
    CLOSE_SYMBOL_SIZE = 11.0
    SHADOW_OPACITY = 0.16
    SHADOW_RADIUS = 6.0

    #: (kind, SF Symbol, title) — the two things a click can start.
    OPTIONS = (
        ("screenshot", "camera.viewfinder", "Screenshot"),
        ("video", "record.circle", "Record"),
    )
    ATTACHMENT_SYMBOL = {"screenshot": "photo", "video": "video.fill"}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

class _TimerTarget(NSObject):
    """NSTimer target wrapping a Python callable (PyObjC needs a real object)."""

    def initWithCallback_(self, callback):
        self = objc.super(_TimerTarget, self).init()
        if self is None:
            return None
        self._callback = callback
        return self

    def fire_(self, timer):
        self._callback()


def _schedule(interval, callback, repeats):
    target = _TimerTarget.alloc().initWithCallback_(callback)
    return NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        interval, target, b"fire:", None, repeats
    )


def _invalidate(timer):
    if timer is not None:
        timer.invalidate()
    return None


def _label(font, color, alignment, line_break):
    field = NSTextField.alloc().initWithFrame_(NSZeroRect)
    field.setBezeled_(False)
    field.setDrawsBackground_(False)
    field.setEditable_(False)
    field.setSelectable_(False)
    field.setFont_(font)
    field.setTextColor_(color)
    field.setAlignment_(alignment)
    field.setStringValue_("")
    cell = field.cell()
    cell.setUsesSingleLineMode_(True)
    cell.setLineBreakMode_(line_break)
    cell.setTruncatesLastVisibleLine_(True)
    field.setHidden_(True)
    return field


def _text_width(field):
    """Width the cell actually needs — cellSize, not the glyph run, or the
    cell's own insets truncate a string that was measured as fitting."""
    if not field.stringValue():
        return 0.0
    return math.ceil(field.cell().cellSize().width)


def _symbol_image(name, point_size, color):
    """SF Symbol as a tinted template image; None when the symbol is missing."""
    try:
        image = NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)
    except Exception:  # pragma: no cover - older macOS
        image = None
    if image is None:
        return None
    image.setTemplate_(True)
    try:
        from AppKit import NSImageSymbolConfiguration
        from AppKit import NSFontWeightRegular

        config = NSImageSymbolConfiguration.configurationWithPointSize_weight_(
            point_size, NSFontWeightRegular
        )
        configured = image.imageWithSymbolConfiguration_(config)
        if configured is not None:
            image = configured
    except Exception:  # pragma: no cover - configuration API unavailable
        image.setSize_(NSMakeSize(point_size + 2, point_size + 2))
    return image


def _capsule_mask_image(radius):
    """A stretchable capsule for NSVisualEffectView.maskImage.

    Cap insets make one small image valid at every pill width, which is what
    keeps the mask correct while the pill's width animates.
    """
    side = radius * 2 + 1
    image = NSImage.alloc().initWithSize_(NSMakeSize(side, side))
    image.lockFocus()
    NSColor.blackColor().set()
    NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(0, 0, side, side), radius, radius
    ).fill()
    image.unlockFocus()
    image.setCapInsets_(NSEdgeInsetsMake(radius, radius, radius, radius))
    image.setResizingMode_(NSImageResizingModeStretch)
    return image


# --------------------------------------------------------------------------
# Waveform
# --------------------------------------------------------------------------

class _WaveformView(NSView):
    """The 5-bar amplitude-reactive waveform (WaveformView.swift).

    Redrawn from an NSTimer — 24 Hz listening, 12 Hz processing — because the
    fastest visual term is the 2.4–4.6 Hz per-bar shimmer; full display rate
    buys nothing.
    """

    def initWithFrame_(self, frame):
        self = objc.super(_WaveformView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._level = 0.0
        self._processing = False
        self._smoothed = [0.0] * Waveform.BARS
        return self

    @objc.python_method
    def set_level(self, level):
        self._level = max(0.0, min(1.0, float(level)))

    @objc.python_method
    def set_processing(self, processing):
        if bool(processing) != self._processing:
            self._processing = bool(processing)
            self.setNeedsDisplay_(True)

    @objc.python_method
    def is_processing(self):
        return self._processing

    @objc.python_method
    def _bar_height(self, index, now):
        if self._processing:
            phase = math.sin(now * 2 * math.pi / Waveform.PROCESSING_PERIOD + Waveform.PHASES[index])
            return Waveform.PROCESSING_CENTER + phase * Waveform.PROCESSING_AMPLITUDE
        shimmer = math.sin(
            now * 2 * math.pi * (Waveform.SHIMMER_BASE_HZ + index * Waveform.SHIMMER_STEP_HZ)
            + Waveform.PHASES[index] * 2
        )
        target = self._level * Waveform.WEIGHTS[index] * (1 + shimmer * Waveform.SHIMMER_DEPTH)
        target = max(0.0, min(1.0, target))
        current = self._smoothed[index]
        coefficient = Waveform.ATTACK if target > current else Waveform.RELEASE
        current = current + (target - current) * coefficient
        self._smoothed[index] = current
        idle = math.sin(now * 2 * math.pi * Waveform.IDLE_HZ + Waveform.PHASES[index]) * Waveform.IDLE_AMPLITUDE
        height = Waveform.MIN_HEIGHT + idle + current * (Waveform.MAX_HEIGHT - Waveform.MIN_HEIGHT)
        return max(Waveform.MIN_HEIGHT, min(Waveform.MAX_HEIGHT, height))

    @objc.python_method
    def _quad_color(self, position):
        quad = Colors.brand_quad
        return quad[int(position * len(quad)) % len(quad)]

    def drawRect_(self, rect):
        now = CFAbsoluteTimeGetCurrent()
        bounds = self.bounds()
        still = reduce_motion()
        sweep = (now % Waveform.SWEEP_PERIOD) / Waveform.SWEEP_PERIOD
        for index in range(Waveform.BARS):
            if still:
                height = Waveform.MIN_HEIGHT + Waveform.WEIGHTS[index] * Waveform.STILL_RANGE
            else:
                height = self._bar_height(index, now)
            x = index * (Waveform.BAR_WIDTH + Waveform.GAP)
            bar = NSMakeRect(
                x,
                (bounds.size.height - height) / 2.0,
                Waveform.BAR_WIDTH,
                height,
            )
            path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                bar, Waveform.CORNER, Waveform.CORNER
            )
            if self._processing:
                if still:
                    color = Colors.brand_quad[index % 4]
                else:
                    hue = (index / float(Waveform.BARS) + sweep) % 1.0
                    color = self._quad_color(hue)
            else:
                color = Colors.g_blue
                if still:
                    color = color.colorWithAlphaComponent_(0.4 + self._level * 0.6)
            color.set()
            path.fill()


# --------------------------------------------------------------------------
# Controller
# --------------------------------------------------------------------------

HIDDEN = "hidden"
LISTENING = "listening"
PROCESSING = "processing"
RECALL = "recall"
SUCCESS = "success"
NOTICE = "notice"
ERROR = "error"

#: Hit-test targets (`OverlayController.target_at`).
TARGET_CAPSULE = "capsule"
TARGET_OPTION = "option"
TARGET_CLOSE = "close"
TARGET_CHIP = "chip"


class _PillRootView(NSView):
    """The panel's content view: forwards a click to the controller.

    Hit-testing is the controller's (it already knows every rect in screen
    coordinates), so this view only has to accept the click — including the
    very first one, since this app is never the active application.
    """

    def acceptsFirstMouse_(self, event):
        return True

    @objc.python_method
    def _forward(self, event, method):
        controller = getattr(self, "_controller", None)
        window = self.window()
        if controller is None or window is None:
            return
        # Read the origin per event: a drag moves the window under the pointer.
        origin = window.frame().origin
        point = event.locationInWindow()
        getattr(controller, method)(origin.x + point.x, origin.y + point.y)

    def mouseDown_(self, event):
        self._forward(event, "press")

    def mouseDragged_(self, event):
        self._forward(event, "drag_to")

    def mouseUp_(self, event):
        self._forward(event, "release")


class _Chip:
    """One chip in the tray: a capture option, or a capture already taken."""

    def __init__(self, role, key, symbol, text, closable, tint=None):
        self.role = role            # TARGET_OPTION or TARGET_CHIP
        self.key = key              # the option kind, or the attachment id
        self.closable = closable
        self.screen_rect = None     # set by the controller on every reflow
        self.close_rect = None

        height = Chips.HEIGHT
        tint = tint or Colors.on_surface_variant
        image = _symbol_image(symbol, Chips.SYMBOL_SIZE, tint)
        icon_width = image.size().width if image is not None else 0.0

        label = _label(Fonts.label_small, Colors.on_surface, NSTextAlignmentLeft, NSLineBreakByTruncatingTail)
        label.setStringValue_(text)
        label.setHidden_(False)
        text_width = _text_width(label)

        x = Metrics.CHIP_PADDING_H
        icon_x = x
        if icon_width:
            x += icon_width + Metrics.CHIP_ICON_GAP
        label_x = x
        x += text_width
        close_x = None
        if closable:
            x += Metrics.CHIP_CLOSE_GAP
            close_x = x
            x += Metrics.CHIP_CLOSE_SIZE + Metrics.CHIP_CLOSE_TRAILING
        else:
            x += Metrics.CHIP_PADDING_H
        self.width = math.ceil(x)
        self._close_x = close_x

        view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, self.width, height))
        view.setWantsLayer_(True)
        layer = view.layer()
        layer.setMasksToBounds_(False)
        layer.setShadowColor_(cg(NSColor.blackColor()))
        layer.setShadowOpacity_(Chips.SHADOW_OPACITY)
        layer.setShadowRadius_(Chips.SHADOW_RADIUS)
        layer.setShadowOffset_(NSMakeSize(0, SHADOW_OFFSET_Y))
        layer.setShadowPath_(_capsule_path(self.width, height, Chips.RADIUS))
        self.view = view

        effect = NSVisualEffectView.alloc().initWithFrame_(view.bounds())
        effect.setMaterial_(NSVisualEffectMaterialHUDWindow)
        effect.setBlendingMode_(NSVisualEffectBlendingModeBehindWindow)
        effect.setState_(NSVisualEffectStateActive)
        effect.setMaskImage_(_capsule_mask_image(Chips.RADIUS))
        view.addSubview_(effect)

        self.hover = _state_layer(view.bounds(), Chips.RADIUS)
        view.addSubview_(self.hover)

        if image is not None:
            icon = NSImageView.alloc().initWithFrame_(
                NSMakeRect(icon_x, (height - image.size().height) / 2.0, icon_width, image.size().height)
            )
            icon.setImageScaling_(3)  # NSImageScaleNone
            icon.setImage_(image)
            icon.setContentTintColor_(tint)
            view.addSubview_(icon)

        label.setFrame_(_centered(label_x, text_width, label, height))
        view.addSubview_(label)

        if closable:
            close_image = _symbol_image(Chips.CLOSE_SYMBOL, Chips.CLOSE_SYMBOL_SIZE, Colors.on_surface_variant)
            size = Metrics.CHIP_CLOSE_SIZE
            close = NSImageView.alloc().initWithFrame_(
                NSMakeRect(close_x, (height - size) / 2.0, size, size)
            )
            close.setImageScaling_(3)
            if close_image is not None:
                close.setImage_(close_image)
                close.setContentTintColor_(Colors.on_surface_variant)
            view.addSubview_(close)
            self.close = close
        else:
            self.close = None

    def place(self, screen_x, screen_y, panel_x, panel_y):
        """Move to a screen position (the panel origin converts to local)."""
        self.view.setFrameOrigin_(NSMakePoint(screen_x - panel_x, screen_y - panel_y))
        self.screen_rect = (screen_x, screen_y, self.width, Chips.HEIGHT)
        if self.closable:
            size = Metrics.CHIP_CLOSE_SIZE
            # A slightly generous target: the glyph is 12 pt, the button 16.
            self.close_rect = inflate(
                (screen_x + self._close_x, screen_y + (Chips.HEIGHT - size) / 2.0, size, size), 2.0
            )

    def set_hover(self, target):
        """``target`` is None, TARGET_CLOSE, or the chip's own role."""
        self.hover.setHidden_(target is None or target == TARGET_CLOSE or self.role == TARGET_CHIP)
        if self.close is not None:
            self.close.setContentTintColor_(
                Colors.on_surface if target == TARGET_CLOSE else Colors.on_surface_variant
            )


class OverlayController:
    """Owns the pill panel. Public API per PLAN.md §7; main thread only."""

    def __init__(self):
        self._state = HIDDEN
        self._partial = ""
        self._message = ""
        self._elapsed = 0.0
        self._level = 0.0
        self._width = 0.0
        self._target_width = 0.0
        self._width_velocity = 0.0
        self._flipped = False
        self._generation = 0
        self._follow_timer = None
        self._waveform_timer = None
        self._auto_timer = None
        self._hide_timer = None
        self._visible = False
        self._last_layout = None

        # Interaction (see the module docstring).
        self._callbacks = {
            "on_capture_option": None,
            "on_stop_recording": None,
            "on_remove_attachment": None,
        }
        self._pinned = False
        self._pin_x = 0.0
        self._pin_y = 0.0
        self._options_open = False
        self._capturing = False
        self._recording = False
        self._recording_elapsed = 0.0
        self._attachments = []      # [(id, kind, label)]
        self._chips = []
        self._tray = pill_layout.flow([])
        self._hover = None
        self._hint = ""
        self._hint_timer = None
        self._resting = False
        self._last_mouse = (0.0, 0.0)
        self._last_move = 0.0
        self._follow_point = (0.0, 0.0)
        self._placement = None
        self._frame = None
        self._ignoring_mouse = True
        self._press = None
        self._dragging = False

        self._build_panel()
        self._width = self._target_width = self._width_for_state()

    # -- construction ------------------------------------------------------

    def _build_panel(self):
        self._panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, Pill.WIDTH_MAX + 2 * Metrics.PANEL_MARGIN, Pill.HEIGHT + 2 * Metrics.PANEL_MARGIN),
            NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel,
            NSBackingStoreBuffered,
            False,
        )
        # Order matters: `setFloatingPanel_(True)` resets the level to
        # NSFloatingWindowLevel (3), so the real level has to be set after it.
        self._panel.setFloatingPanel_(True)
        self._panel.setLevel_(kCGScreenSaverWindowLevel)
        self._panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorFullScreenAuxiliary
            | NSWindowCollectionBehaviorStationary
        )
        self._panel.setBackgroundColor_(NSColor.clearColor())
        self._panel.setOpaque_(False)
        self._panel.setHasShadow_(False)          # the capsule draws its own
        self._panel.setHidesOnDeactivate_(False)
        self._panel.setBecomesKeyOnlyIfNeeded_(True)
        # Click-through by default; `_update_hover` lifts this only while the
        # pointer is over something clickable.
        self._panel.setIgnoresMouseEvents_(True)

        root = _PillRootView.alloc().initWithFrame_(self._panel.contentView().bounds())
        root._controller = self
        root.setWantsLayer_(True)
        self._panel.setContentView_(root)
        self._root = root

        # The capsule: a layer-backed container carrying the shadow, with the
        # blurred material as its first subview.
        capsule = NSView.alloc().initWithFrame_(
            NSMakeRect(Metrics.PANEL_MARGIN, Metrics.PANEL_MARGIN, Pill.WIDTH_PROCESSING_BARE, Pill.HEIGHT)
        )
        capsule.setWantsLayer_(True)
        layer = capsule.layer()
        layer.setMasksToBounds_(False)
        layer.setShadowColor_(cg(NSColor.blackColor()))
        layer.setShadowOpacity_(SHADOW_OPACITY)
        layer.setShadowRadius_(SHADOW_RADIUS)
        layer.setShadowOffset_(NSMakeSize(0, SHADOW_OFFSET_Y))
        root.addSubview_(capsule)
        self._capsule = capsule

        effect = NSVisualEffectView.alloc().initWithFrame_(capsule.bounds())
        effect.setMaterial_(NSVisualEffectMaterialHUDWindow)
        effect.setBlendingMode_(NSVisualEffectBlendingModeBehindWindow)
        effect.setState_(NSVisualEffectStateActive)
        effect.setMaskImage_(_capsule_mask_image(Pill.RADIUS))
        capsule.addSubview_(effect)
        self._effect = effect

        # Error tint sits above the material, below the content.
        tint = NSView.alloc().initWithFrame_(capsule.bounds())
        tint.setWantsLayer_(True)
        tint.layer().setCornerRadius_(Pill.RADIUS)
        tint.setHidden_(True)
        capsule.addSubview_(tint)
        self._tint = tint

        # Hover state layer: the only sign, besides the glyph, that the pill
        # is a button.
        self._hover_view = _state_layer(capsule.bounds(), Pill.RADIUS)
        capsule.addSubview_(self._hover_view)

        self._waveform = _WaveformView.alloc().initWithFrame_(
            NSMakeRect(0, 0, Waveform.TOTAL_WIDTH, Waveform.MAX_HEIGHT)
        )
        capsule.addSubview_(self._waveform)

        self._timer_label = _label(
            Fonts.numeric, Colors.on_surface_variant, NSTextAlignmentLeft, NSLineBreakByTruncatingTail
        )
        self._partial_label = _label(
            Fonts.label_small,
            Colors.on_surface_variant,
            NSTextAlignmentRight,
            NSLineBreakByTruncatingHead,  # the newest words matter most
        )
        self._text_label = _label(
            Fonts.label, Colors.on_surface, NSTextAlignmentLeft, NSLineBreakByTruncatingHead
        )
        self._hint_label = _label(
            Fonts.label_small, Colors.on_surface_variant, NSTextAlignmentRight, NSLineBreakByTruncatingTail
        )
        self._recording_label = _label(
            Fonts.numeric, Colors.g_red, NSTextAlignmentLeft, NSLineBreakByTruncatingTail
        )
        for field in (
            self._timer_label,
            self._partial_label,
            self._text_label,
            self._hint_label,
            self._recording_label,
        ):
            capsule.addSubview_(field)

        self._icon = NSImageView.alloc().initWithFrame_(NSZeroRect)
        self._icon.setImageScaling_(3)  # NSImageScaleNone
        self._icon.setHidden_(True)
        capsule.addSubview_(self._icon)

        # Trailing accessory while listening: "attach", or "stop" + a timer
        # while a recording is rolling.
        self._accessory = NSImageView.alloc().initWithFrame_(NSZeroRect)
        self._accessory.setImageScaling_(3)
        self._accessory.setHidden_(True)
        capsule.addSubview_(self._accessory)

        # The checkmark is a CAShapeLayer (strokeEnd is only animatable there)
        # hosted *as* a view's layer, so it lives in the view tree like every
        # other piece of content.
        self._check = CAShapeLayer.layer()
        self._check.setFillColor_(None)
        self._check.setLineWidth_(Pill.CHECK_LINE_WIDTH)
        self._check.setLineCap_(kCALineCapRound)
        self._check.setLineJoin_(kCALineJoinRound)
        self._check.setStrokeColor_(cg(Colors.success))
        self._check_view = NSView.alloc().initWithFrame_(
            NSMakeRect(0, 0, Pill.CHECK_BOX, Pill.CHECK_BOX)
        )
        self._check_view.setLayer_(self._check)
        self._check_view.setWantsLayer_(True)
        self._check_view.setHidden_(True)
        capsule.addSubview_(self._check_view)

        self._sweep_layer = None

    # -- public API: states ------------------------------------------------

    def show_listening(self):
        self._partial = ""
        self._elapsed = 0.0
        self._message = ""
        self._reset_interaction()
        self._enter(LISTENING, animate_width=(self._state in (LISTENING, PROCESSING)))

    def update_partial(self, text: str):
        if self._state not in (LISTENING, PROCESSING):
            return
        self._partial = text or ""
        self._sync_partial_label()
        self._retarget_width(self._width_for_state(), animate=True)
        self._reflow(force=True)

    def update_level(self, level: float):
        self._level = max(0.0, min(1.0, float(level)))
        self._waveform.set_level(self._level)

    def update_elapsed(self, seconds: float):
        self._elapsed = max(0.0, float(seconds))
        if self._state in (LISTENING, PROCESSING):
            was_hidden = self._timer_label.isHidden()
            self._refresh_timer_label()
            if was_hidden != self._timer_label.isHidden():
                self._retarget_width(self._width_for_state(), animate=True)
            self._reflow(force=True)

    def show_hint(self, text: str, seconds: float = 4.0):
        """Say something in the transcript's place without leaving `listening`.

        For capture problems: the dictation is still running, so the message
        must not replace the pill's state the way `show_notice` would.
        """
        if self._state != LISTENING:
            return
        self._hint_timer = _invalidate(self._hint_timer)
        self._hint = text or ""
        self._hint_timer = _schedule(max(0.1, seconds), self._clear_hint, False)
        self._sync_partial_label()
        self._retarget_width(self._width_for_state(), animate=True)
        self._reflow(force=True)

    def _clear_hint(self):
        self._hint_timer = _invalidate(self._hint_timer)
        if not self._hint:
            return
        self._hint = ""
        if self._state in (LISTENING, PROCESSING):
            self._sync_partial_label()
            self._retarget_width(self._width_for_state(), animate=True)
            self._reflow(force=True)

    def _sync_partial_label(self):
        text = self._hint or self._partial
        self._partial_label.setStringValue_(text)
        self._partial_label.setHidden_(not text)
        self._partial_label.setTextColor_(
            Colors.on_surface if self._hint else Colors.on_surface_variant
        )

    def show_processing(self):
        self._hint = ""
        self._options_open = False
        self._recording = False
        self._capturing = False
        self._enter(PROCESSING, animate_width=True)

    def show_final(self, text: str):
        """The finished transcript replaces the running guess (+ Gemini sweep)."""
        if self._state not in (LISTENING, PROCESSING):
            return
        self._partial = text or ""
        self._hint = ""
        self._sync_partial_label()
        self._retarget_width(self._width_for_state(), animate=True)
        self._reflow(force=True)
        self._run_sweep(self._partial_label)

    def show_recall(self, text: str):
        self._message = text or ""
        self._enter(RECALL, animate_width=False)

    def show_success(self):
        self._enter(SUCCESS, animate_width=False)
        self._animate_checkmark()
        self._arm_auto_hide(Motion.CHECKMARK_DURATION + Motion.CHECKMARK_HOLD)

    def show_notice(self, msg: str):
        self._message = msg or ""
        self._enter(NOTICE, animate_width=False)
        self._arm_auto_hide(Pill.NOTICE_DURATION)

    def show_error(self, msg: str):
        self._message = msg or ""
        self._enter(ERROR, animate_width=False)
        self._shake()
        self._arm_auto_hide(Pill.ERROR_DURATION)

    def hide(self, animated: bool = True):
        self._auto_timer = _invalidate(self._auto_timer)
        if not self._visible:
            self._state = HIDDEN
            self._reset_interaction()
            return
        self._state = HIDDEN
        self._generation += 1
        generation = self._generation
        self._hide_timer = _invalidate(self._hide_timer)
        # The tray goes at once; only the capsule gets the exit animation.
        self._rebuild_tray()
        self._update_hover(None)
        if not animated:
            self._finish_hide(generation)
            return
        layer = self._capsule.layer()
        duration = (
            Motion.REDUCED_DURATION if reduce_motion() else Motion.EMPHASIZED_ACCELERATE_DURATION
        )
        scale = Motion.basic("transform.scale", duration, Motion.EMPHASIZED_ACCELERATE)
        scale.setFromValue_(1.0)
        scale.setToValue_(0.9)
        scale.setFillMode_("forwards")
        scale.setRemovedOnCompletion_(False)
        fade = Motion.basic("opacity", duration, Motion.EMPHASIZED_ACCELERATE)
        fade.setFromValue_(1.0)
        fade.setToValue_(0.0)
        fade.setFillMode_("forwards")
        fade.setRemovedOnCompletion_(False)
        layer.addAnimation_forKey_(scale, "dismiss-scale")
        layer.addAnimation_forKey_(fade, "dismiss-fade")
        self._hide_timer = _schedule(duration, lambda: self._finish_hide(generation), False)

    # -- public API: interaction -------------------------------------------

    def set_callbacks(self, **callbacks):
        """`on_capture_option(kind)`, `on_stop_recording()`, `on_remove_attachment(id)`."""
        for name, callback in callbacks.items():
            if name in self._callbacks:
                self._callbacks[name] = callback

    def hold_still(self):
        """Stop following the pointer until the next dictation.

        The user has started to speak. Nothing opens, and the pill can still
        be clicked and dragged.
        """
        if self._visible and self._state in (LISTENING, PROCESSING):
            self._pin()

    def add_attachment(self, attachment_id, kind: str, label: str):
        """Show a chip for a finished capture."""
        self._attachments.append((attachment_id, kind, label))
        self._pin()
        self._rebuild_tray()

    def remove_attachment(self, attachment_id):
        self._attachments = [entry for entry in self._attachments if entry[0] != attachment_id]
        self._rebuild_tray()

    def set_options_open(self, is_open: bool):
        """Show or hide the Screenshot / Record chips."""
        is_open = bool(is_open) and self._state == LISTENING and not self._recording
        if is_open:
            self._pin()
        if is_open == self._options_open:
            return
        self._options_open = is_open
        self._rebuild_tray()

    def set_capturing(self, capturing: bool):
        """An area is being selected: the pill stands back until it is done."""
        self._capturing = bool(capturing)
        if self._capturing:
            self._options_open = False
        self._rebuild_tray()
        self._update_hover(NSEvent.mouseLocation() if self._visible else None)

    def set_recording(self, recording: bool):
        """Swap the trailing glyph for a stop button and a red timer."""
        recording = bool(recording)
        if recording == self._recording:
            return
        self._recording = recording
        self._recording_elapsed = 0.0
        if recording:
            self._options_open = False
            self._pin()
        if self._state == LISTENING:
            self._configure_content()
            self._retarget_width(self._width_for_state(), animate=True)
            self._rebuild_tray()

    def update_recording_elapsed(self, seconds: float):
        self._recording_elapsed = max(0.0, float(seconds))
        if self._state == LISTENING and self._recording:
            self._recording_label.setStringValue_(pill_layout.format_clock(self._recording_elapsed))
            self._retarget_width(self._width_for_state(), animate=True)
            self._reflow(force=True)

    def dock_outside(self, region):
        """Move the pinned pill beside ``region`` so it is not in the picture.

        Returns True when a spot outside the region was found.
        """
        if not self._visible:
            return False
        self._pin()
        centre = NSMakePoint(region[0] + region[2] / 2.0, region[1] + region[3] / 2.0)
        screen = _screen_for_point(centre)
        if screen is None:
            return False
        spot = pill_layout.dock_outside(
            tuple(region), max(self._target_width, self._width), _rect_tuple(screen.visibleFrame())
        )
        if spot is None:
            return False
        self._pin_x, self._pin_y = spot
        self._flipped = False
        self._reflow(force=True)
        return True

    # A press only becomes a click on release, and only if it stayed put:
    # pressing on the capsule and moving the pointer drags the pill instead.

    def press(self, x: float, y: float):
        """Mouse-down at a screen point. Nothing happens until release."""
        self._press = None
        if not self._interactive():
            return None
        target = self.target_at(x, y)
        if target is None:
            return None
        anchor = None
        if target[0] == TARGET_CAPSULE:
            self._pin()
            anchor = (self._pin_x, self._pin_y)
        self._press = {"start": (x, y), "target": target, "anchor": anchor, "dragging": False}
        self._set_ignoring_mouse(False)
        return target

    def drag_to(self, x: float, y: float):
        """Mouse-dragged. Moves the pill once the press has travelled far enough."""
        press = self._press
        if press is None or press["anchor"] is None or not self._visible:
            return False
        start = press["start"]
        if not press["dragging"]:
            if not pill_layout.is_drag(start, (x, y)):
                return False
            press["dragging"] = True
            self._dragging = True
        ax, ay = press["anchor"]
        self._pin_x = ax + (x - start[0])
        self._pin_y = ay + (y - start[1])
        self._reflow(force=True)
        return True

    def release(self, x: float, y: float):
        """Mouse-up. A press that never became a drag is a click."""
        press, self._press = self._press, None
        if press is None:
            return None
        if press["dragging"]:
            self._dragging = False
            # Land wherever the clamped layout actually put it, so the next
            # drag starts from what the user sees.
            self._pin_from_placement()
            self._update_hover(NSEvent.mouseLocation())
            return None
        return self.click(*press["start"])

    @property
    def is_dragging(self):
        return self._dragging

    def click(self, x: float, y: float):
        """A click (press and release without moving) at a screen point."""
        if not self._interactive():
            return None
        target = self.target_at(x, y)
        if target is None:
            return None
        kind, key = target
        if kind == TARGET_CAPSULE:
            self._pin()
            if self._recording:
                self._invoke("on_stop_recording")
            else:
                self.set_options_open(not self._options_open)
        elif kind == TARGET_OPTION:
            self.set_options_open(False)
            self._invoke("on_capture_option", key)
        elif kind == TARGET_CLOSE:
            self._invoke("on_remove_attachment", key)
        return target

    # -- introspection (the coordinator, the capture filter, the tests) -----

    @property
    def state(self):
        return self._state

    @property
    def is_visible(self):
        return self._visible

    @property
    def is_pinned(self):
        return self._pinned

    @property
    def options_open(self):
        return self._options_open

    @property
    def is_recording(self):
        return self._recording

    @property
    def panel(self):
        return self._panel

    def window_numbers(self):
        """Windows a capture should leave out of the picture."""
        return [int(self._panel.windowNumber())]

    def capsule_rect(self):
        """The capsule in screen coordinates (as last laid out)."""
        return self._placement.capsule if self._placement is not None else None

    def chip_rects(self):
        """``[(role, key, rect, close_rect)]`` in screen coordinates."""
        return [(chip.role, chip.key, chip.screen_rect, chip.close_rect) for chip in self._chips]

    def content_rects(self):
        """Every rectangle that draws something: the capsule, then the chips."""
        rects = []
        if self._placement is not None:
            rects.append(self._placement.capsule)
        rects.extend(chip.screen_rect for chip in self._chips if chip.screen_rect is not None)
        return rects

    def target_at(self, x: float, y: float):
        """What a click at this screen point would hit: ``(kind, key)`` or None."""
        for chip in self._chips:
            if chip.screen_rect is None:
                continue
            if chip.close_rect is not None and contains(chip.close_rect, x, y):
                return (TARGET_CLOSE, chip.key)
            if contains(chip.screen_rect, x, y):
                return (chip.role, chip.key)
        if self._placement is not None and contains(self._placement.capsule, x, y):
            return (TARGET_CAPSULE, None)
        return None

    # -- state plumbing ----------------------------------------------------

    def _invoke(self, name, *args):
        callback = self._callbacks.get(name)
        if callback is not None:
            callback(*args)

    def _interactive(self):
        return self._visible and self._state == LISTENING and not self._capturing

    def _reset_interaction(self):
        """A new dictation, or the pill has gone: forget the last one's chrome."""
        self._pinned = False
        self._options_open = False
        self._capturing = False
        self._recording = False
        self._recording_elapsed = 0.0
        self._attachments = []
        self._resting = False
        self._hover = None
        self._press = None
        self._dragging = False
        self._hint = ""
        self._hint_timer = _invalidate(self._hint_timer)
        point = NSEvent.mouseLocation()
        self._follow_point = (point.x, point.y)
        self._last_mouse = (point.x, point.y)
        self._last_move = CFAbsoluteTimeGetCurrent()

    def _pin(self):
        """Stop following: fix the capsule where it is now."""
        if self._pinned:
            return
        if self._placement is None:
            self._reflow(force=True)
        self._pinned = True
        self._pin_from_placement()

    def _pin_from_placement(self):
        if self._placement is None:
            return
        x, y, width, _ = self._placement.capsule
        self._pin_x = x + width if self._flipped else x
        self._pin_y = y

    def _finish_hide(self, generation):
        self._hide_timer = _invalidate(self._hide_timer)
        if generation != self._generation:
            return  # something showed again while we were fading out
        self._visible = False
        self._panel.orderOut_(None)
        self._follow_timer = _invalidate(self._follow_timer)
        self._waveform_timer = _invalidate(self._waveform_timer)
        self._capsule.layer().removeAllAnimations()
        self._capsule.layer().setOpacity_(1.0)
        self._clear_sweep()
        self._reset_interaction()
        self._rebuild_tray()
        self._set_ignoring_mouse(True)

    def _enter(self, state, animate_width):
        self._auto_timer = _invalidate(self._auto_timer)
        # A dismissal may be mid-flight; its animations are fillMode=forwards,
        # so they have to be torn off or the pill comes back invisible.
        interrupted_dismiss = self._hide_timer is not None
        self._hide_timer = _invalidate(self._hide_timer)
        if interrupted_dismiss:
            self._capsule.layer().removeAllAnimations()
            self._capsule.layer().setOpacity_(1.0)
        was_visible = self._visible
        self._state = state
        self._generation += 1
        self._clear_sweep()
        self._apply_theme()
        self._configure_content()
        target = self._width_for_state()
        self._retarget_width(target, animate=animate_width and was_visible)
        self._build_chips()
        self._reflow(force=True)
        self._sync_waveform_timer()
        if not was_visible:
            self._show_panel()
        elif interrupted_dismiss:
            self._appear()  # it had already shrunk away; bring it back in
        self._update_hover(NSEvent.mouseLocation())

    def _show_panel(self):
        self._visible = True
        if not self._pinned:
            point = NSEvent.mouseLocation()
            self._follow_point = (point.x, point.y)
        self._capsule.layer().removeAllAnimations()
        self._capsule.layer().setOpacity_(1.0)
        self._reflow(force=True)
        self._panel.orderFrontRegardless()
        self._start_follow_timer()
        self._appear()

    def _start_follow_timer(self):
        if self._follow_timer is None:
            self._follow_timer = _schedule(1.0 / Pill.FOLLOW_HZ, self._tick, True)

    def _sync_waveform_timer(self):
        wants = self._state in (LISTENING, PROCESSING)
        self._waveform.setHidden_(not wants)
        self._waveform_timer = _invalidate(self._waveform_timer)
        if not wants:
            return
        self._waveform.set_processing(self._state == PROCESSING)
        hz = Pill.WAVEFORM_HZ_PROCESSING if self._state == PROCESSING else Pill.WAVEFORM_HZ_LISTENING
        self._waveform_timer = _schedule(1.0 / hz, self._waveform_tick, True)

    def _waveform_tick(self):
        self._waveform.setNeedsDisplay_(True)

    def _arm_auto_hide(self, delay):
        self._auto_timer = _invalidate(self._auto_timer)
        self._auto_timer = _schedule(delay, lambda: self.hide(True), False)

    # -- content -----------------------------------------------------------

    def _apply_theme(self):
        """Re-resolve tokens; the appearance may have flipped since last time."""
        self._timer_label.setFont_(Fonts.numeric)
        self._timer_label.setTextColor_(Colors.on_surface_variant)
        self._partial_label.setFont_(Fonts.label_small)
        self._partial_label.setTextColor_(
            Colors.on_surface if self._hint else Colors.on_surface_variant
        )
        self._hint_label.setFont_(Fonts.label_small)
        self._hint_label.setTextColor_(Colors.on_surface_variant)
        self._recording_label.setFont_(Fonts.numeric)
        self._recording_label.setTextColor_(Colors.g_red)
        self._text_label.setFont_(Fonts.label)
        self._text_label.setTextColor_(
            Colors.on_error_container if self._state == ERROR else Colors.on_surface
        )
        self._check.setStrokeColor_(cg(Colors.success))
        self._tint.layer().setBackgroundColor_(
            cg(Colors.error_container.colorWithAlphaComponent_(ERROR_TINT_ALPHA))
        )
        self._hover_view.layer().setBackgroundColor_(cg(Colors.on_surface_alpha(StateLayer.HOVER)))

    def _configure_content(self):
        state = self._state
        self._tint.setHidden_(state != ERROR)
        self._check_view.setHidden_(state != SUCCESS)
        self._icon.setHidden_(True)
        self._accessory.setHidden_(True)
        self._hint_label.setHidden_(True)
        self._text_label.setHidden_(True)
        self._partial_label.setHidden_(True)
        self._timer_label.setHidden_(True)
        self._recording_label.setHidden_(True)

        if state in (LISTENING, PROCESSING):
            self._sync_partial_label()
            self._refresh_timer_label()
            if state == LISTENING:
                self._configure_accessory()
        elif state == RECALL:
            self._text_label.setStringValue_(self._message)
            self._text_label.setHidden_(False)
            self._hint_label.setStringValue_(Pill.RECALL_HINT)
            self._hint_label.setHidden_(False)
            self._set_icon(Pill.RECALL_SYMBOL, Pill.RECALL_SYMBOL_SIZE, Colors.on_surface_variant)
        elif state == NOTICE:
            self._text_label.setStringValue_(self._message)
            self._text_label.setHidden_(False)
        elif state == ERROR:
            self._text_label.setStringValue_(self._message)
            self._text_label.setHidden_(False)
            self._set_icon(Pill.ERROR_SYMBOL, Pill.ERROR_SYMBOL_SIZE, Colors.on_error_container)

    def _configure_accessory(self):
        if self._recording:
            name, size, color = Pill.STOP_SYMBOL, Pill.STOP_SYMBOL_SIZE, Colors.g_red
            self._recording_label.setStringValue_(pill_layout.format_clock(self._recording_elapsed))
            self._recording_label.setHidden_(False)
        else:
            name, size, color = Pill.ATTACH_SYMBOL, Pill.ATTACH_SYMBOL_SIZE, Colors.on_surface_variant
        image = _symbol_image(name, size, color)
        if image is None:
            return
        self._accessory.setImage_(image)
        self._accessory.setContentTintColor_(color)
        self._accessory.setFrameSize_(image.size())
        self._accessory.setHidden_(False)

    def _set_icon(self, name, size, color):
        image = _symbol_image(name, size, color)
        if image is None:
            self._icon.setHidden_(True)
            return
        self._icon.setImage_(image)
        self._icon.setContentTintColor_(color)
        self._icon.setFrameSize_(image.size())
        self._icon.setHidden_(False)

    def _refresh_timer_label(self):
        show = self._elapsed >= Pill.TIMER_VISIBLE_AFTER and self._state in (LISTENING, PROCESSING)
        if show:
            self._timer_label.setStringValue_(pill_layout.format_clock(self._elapsed))
        self._timer_label.setHidden_(not show)

    # -- chips -------------------------------------------------------------

    def _build_chips(self):
        """Recreate the tray's chips for the current state. No layout."""
        for chip in self._chips:
            chip.view.removeFromSuperview()
        chips = []
        if self._state in (LISTENING, PROCESSING):
            removable = self._state == LISTENING
            for attachment_id, kind, label in self._attachments:
                symbol = Chips.ATTACHMENT_SYMBOL.get(kind, "paperclip")
                chips.append(_Chip(TARGET_CHIP, attachment_id, symbol, label, removable))
        if self._state == LISTENING and self._options_open and not self._recording and not self._capturing:
            for kind, symbol, title in Chips.OPTIONS:
                tint = Colors.g_red if kind == "video" else None
                chips.append(_Chip(TARGET_OPTION, kind, symbol, title, False, tint))
        for chip in chips:
            self._root.addSubview_(chip.view)
        self._chips = chips
        self._tray = pill_layout.flow([chip.width for chip in chips])
        self._hover = None

    def _rebuild_tray(self):
        self._build_chips()
        if self._visible:
            self._reflow(force=True)
            self._update_hover(NSEvent.mouseLocation())

    # -- width -------------------------------------------------------------

    def _accessory_width(self):
        if self._accessory.isHidden():
            return 0.0
        width = self._accessory.frame().size.width
        if not self._recording_label.isHidden():
            width += Pill.ACCESSORY_LABEL_GAP + _text_width(self._recording_label)
        return width

    def _width_for_state(self):
        state = self._state
        if state == SUCCESS:
            return Pill.WIDTH_SUCCESS
        if state in (LISTENING, PROCESSING, HIDDEN):
            bare = 2 * Pill.PADDING_H + Waveform.TOTAL_WIDTH
            if not self._timer_label.isHidden():
                bare += _text_width(self._timer_label) + Pill.CONTENT_SPACING
            accessory = self._accessory_width() if state == LISTENING else 0.0
            if accessory:
                bare += Pill.CONTENT_SPACING + accessory
            if self._partial or self._hint:
                return max(Pill.WIDTH_WITH_TEXT, bare)
            return max(Pill.WIDTH_PROCESSING_BARE, bare)
        if state == RECALL:
            icon = self._icon.frame().size.width if not self._icon.isHidden() else 0.0
            content = (
                icon
                + (Pill.CONTENT_SPACING if icon else 0.0)
                + _text_width(self._text_label)
                + Pill.CONTENT_SPACING
                + _text_width(self._hint_label)
            )
            return min(Pill.WIDTH_MAX, 2 * Pill.PADDING_H + content)
        if state == NOTICE:
            return min(Pill.WIDTH_MAX, 2 * Pill.PADDING_H + _text_width(self._text_label))
        if state == ERROR:
            icon = self._icon.frame().size.width if not self._icon.isHidden() else 0.0
            content = icon + (Spacing.XS if icon else 0.0) + _text_width(self._text_label)
            return min(Pill.WIDTH_MAX, 2 * Pill.PADDING_H + content)
        return Pill.WIDTH_PROCESSING_BARE

    def _retarget_width(self, width, animate):
        self._target_width = width
        if not animate:
            self._width = width
            self._width_velocity = 0.0

    def _step_width(self, dt):
        if abs(self._width - self._target_width) < 0.05 and self._width_velocity == 0.0:
            return False
        self._width, self._width_velocity = Motion.step(
            self._width, self._target_width, self._width_velocity, dt, Motion.DEFAULT_SPATIAL
        )
        if abs(self._width - self._target_width) < 0.05 and abs(self._width_velocity) < 0.5:
            self._width, self._width_velocity = self._target_width, 0.0
        return True

    # -- placement ---------------------------------------------------------

    def _tick(self):
        self._step_width(1.0 / Pill.FOLLOW_HZ)
        point = NSEvent.mouseLocation()
        if not self._pinned:
            self._update_rest(point.x, point.y)
        self._reflow()
        self._update_hover(point)

    def _update_rest(self, x, y):
        """Follow the pointer, but let it walk up to a pill that has stopped."""
        now = CFAbsoluteTimeGetCurrent()
        moved = abs(x - self._last_mouse[0]) > 0.5 or abs(y - self._last_mouse[1]) > 0.5
        self._last_mouse = (x, y)
        if moved:
            self._last_move = now
        if self._resting:
            capsule = self._placement.capsule if self._placement is not None else None
            if (
                self._interactive()
                and capsule is not None
                and contains(inflate(capsule, Metrics.REST_SLACK), x, y)
            ):
                return
            self._resting = False
        self._follow_point = (x, y)
        if self._interactive() and not moved and now - self._last_move >= Metrics.REST_DWELL:
            self._resting = True

    def _compute_placement(self):
        width = round(self._width, 1)
        if self._pinned:
            screen = _screen_for_point(NSMakePoint(self._pin_x, self._pin_y + Pill.HEIGHT / 2.0))
            if screen is None:
                return None
            return pill_layout.place_pinned(
                self._pin_x,
                self._pin_y,
                self._flipped,
                width,
                self._tray.width,
                self._tray.height,
                _rect_tuple(screen.visibleFrame()),
            )
        x, y = self._follow_point
        screen = _screen_for_point(NSMakePoint(x, y))
        if screen is None:
            return None
        return pill_layout.place_following(x, y, width, _rect_tuple(screen.visibleFrame()))

    def _reflow(self, force=False):
        """Place the panel, the capsule and the chips for this frame."""
        placement = self._compute_placement()
        if placement is None:
            return
        if not force and placement == self._placement:
            return
        self._placement = placement
        if not self._pinned:
            self._flipped = placement.flipped

        frame = pill_layout.panel_frame(placement)
        CATransaction.begin()
        CATransaction.setDisableActions_(True)
        if frame != self._frame:
            previous, self._frame = self._frame, frame
            if previous is not None and previous[2:] == frame[2:]:
                self._panel.setFrameOrigin_(NSMakePoint(frame[0], frame[1]))
            else:
                self._panel.setFrame_display_(NSMakeRect(*frame), True)
        # AppKit pixel-aligns window frames; measure from where the panel
        # really is, or the drawing drifts off the hit rectangles.
        origin = self._panel.frame().origin
        self._layout(placement, (origin.x, origin.y))
        if placement.tray is not None:
            tray_x, tray_y = placement.tray[0], placement.tray[1]
            for chip, (dx, dy) in zip(self._chips, self._tray.origins):
                chip.place(tray_x + dx, tray_y + dy, origin.x, origin.y)
        CATransaction.commit()

    def _layout(self, placement, frame):
        """Lay the capsule's content out. Caller holds the CATransaction."""
        cx, cy, width, height = placement.capsule
        self._capsule.setFrame_(NSMakeRect(cx - frame[0], cy - frame[1], width, height))
        bounds = NSMakeRect(0, 0, width, height)
        self._effect.setFrame_(bounds)
        self._tint.setFrame_(bounds)
        self._hover_view.setFrame_(bounds)
        self._capsule.layer().setShadowPath_(
            _capsule_path(width, height, Pill.RADIUS if self._state != SUCCESS else height / 2.0)
        )

        state = self._state
        if state in (LISTENING, PROCESSING):
            x = Pill.PADDING_H
            if not self._timer_label.isHidden():
                timer_width = _text_width(self._timer_label)
                self._timer_label.setFrame_(
                    _centered(x, timer_width, self._timer_label, height)
                )
                x += timer_width + Pill.CONTENT_SPACING
            self._waveform.setFrame_(
                NSMakeRect(
                    x,
                    (height - Waveform.MAX_HEIGHT) / 2.0,
                    Waveform.TOTAL_WIDTH,
                    Waveform.MAX_HEIGHT,
                )
            )
            x += Waveform.TOTAL_WIDTH + Pill.CONTENT_SPACING
            right = width - Pill.PADDING_H
            accessory = self._accessory_width() if state == LISTENING else 0.0
            if accessory:
                right -= accessory
                icon_size = self._accessory.frame().size
                self._accessory.setFrameOrigin_(
                    NSMakePoint(right, (height - icon_size.height) / 2.0)
                )
                if not self._recording_label.isHidden():
                    label_width = _text_width(self._recording_label)
                    self._recording_label.setFrame_(
                        _centered(
                            right + icon_size.width + Pill.ACCESSORY_LABEL_GAP,
                            label_width,
                            self._recording_label,
                            height,
                        )
                    )
                right -= Pill.CONTENT_SPACING
            available = max(0.0, right - x)
            self._partial_label.setFrame_(_centered(x, available, self._partial_label, height))
        elif state == RECALL:
            x = Pill.PADDING_H
            if not self._icon.isHidden():
                icon_size = self._icon.frame().size
                self._icon.setFrameOrigin_(
                    NSMakePoint(x, (height - icon_size.height) / 2.0)
                )
                x += icon_size.width + Pill.CONTENT_SPACING
            hint_width = _text_width(self._hint_label)
            text_available = max(0.0, width - Pill.PADDING_H - hint_width - Pill.CONTENT_SPACING - x)
            self._text_label.setFrame_(_centered(x, text_available, self._text_label, height))
            self._hint_label.setFrame_(
                _centered(width - Pill.PADDING_H - hint_width, hint_width, self._hint_label, height)
            )
        elif state == NOTICE:
            available = max(0.0, width - 2 * Pill.PADDING_H)
            self._text_label.setFrame_(_centered(Pill.PADDING_H, available, self._text_label, height))
        elif state == ERROR:
            x = Pill.PADDING_H
            if not self._icon.isHidden():
                icon_size = self._icon.frame().size
                self._icon.setFrameOrigin_(NSMakePoint(x, (height - icon_size.height) / 2.0))
                x += icon_size.width + Spacing.XS
            available = max(0.0, width - Pill.PADDING_H - x)
            self._text_label.setFrame_(_centered(x, available, self._text_label, height))
        elif state == SUCCESS:
            box = Pill.CHECK_BOX
            self._check_view.setFrame_(
                NSMakeRect((width - box) / 2.0, (height - box) / 2.0, box, box)
            )
            self._check.setPath_(_checkmark_path(box))

    # -- hover -------------------------------------------------------------

    def _update_hover(self, point):
        """Highlight what is under the pointer, and take clicks only there."""
        target = None
        if point is not None and self._interactive():
            target = self.target_at(point.x, point.y)
        # Mid-press the window must keep its mouse events even if the pointer
        # slips off the capsule (a drag clamped at a screen edge), or the
        # mouse-up would go to the app beneath.
        self._set_ignoring_mouse(target is None and self._press is None)
        if target == self._hover:
            return
        self._hover = target
        self._hover_view.setHidden_(target is None or target[0] != TARGET_CAPSULE)
        for chip in self._chips:
            mine = target is not None and target[1] == chip.key and target[0] != TARGET_CAPSULE
            chip.set_hover(target[0] if mine else None)

    def _set_ignoring_mouse(self, ignoring):
        if ignoring != self._ignoring_mouse:
            self._ignoring_mouse = ignoring
            self._panel.setIgnoresMouseEvents_(ignoring)

    # -- animations --------------------------------------------------------

    def _appear(self):
        layer = self._capsule.layer()
        scale = Motion.spring("transform.scale", Motion.EXPRESSIVE_DEFAULT_SPATIAL)
        scale.setFromValue_(0.6)
        scale.setToValue_(1.0)
        layer.addAnimation_forKey_(scale, "appear-scale")
        fade = Motion.basic("opacity", Motion.DEFAULT_EFFECTS, Motion.EMPHASIZED_DECELERATE)
        fade.setFromValue_(0.0)
        fade.setToValue_(1.0)
        layer.addAnimation_forKey_(fade, "appear-fade")

    def _animate_checkmark(self):
        self._check_view.setHidden_(False)
        self._check.setStrokeEnd_(1.0)
        stroke = Motion.basic(
            "strokeEnd", Motion.CHECKMARK_DURATION, Motion.EMPHASIZED_DECELERATE
        )
        stroke.setFromValue_(0.0)
        stroke.setToValue_(1.0)
        self._check.addAnimation_forKey_(stroke, "draw-check")

    def _shake(self):
        """±4 pt horizontal shake, 3 cycles — the one deliberately non-M3 beat."""
        if reduce_motion():
            return
        samples = 24
        values = [
            Motion.SHAKE_TRAVEL * math.sin(i / float(samples) * math.pi * Motion.SHAKE_CYCLES * 2)
            for i in range(samples + 1)
        ]
        shake = Motion.keyframe(
            "transform.translation.x", values, Motion.SHAKE_DURATION, Motion.SHAKE_TIMING
        )
        # Additive, so the offsets compose with the appear animation's scale
        # instead of one transform animation clobbering the other.
        shake.setAdditive_(True)
        self._capsule.layer().addAnimation_forKey_(shake, "error-shake")

    # -- Gemini sweep (stretch goal) ---------------------------------------

    def _clear_sweep(self):
        if self._sweep_layer is not None:
            self._sweep_layer.removeFromSuperlayer()
            self._sweep_layer = None

    def _run_sweep(self, field):
        """The Gemini gradient sweeping once across the finished text.

        GeminiSweep.swift, to the same numbers: a four-stop gradient at 260 %
        width swept from 140 % to −20 % over 1.5 s, then cleared. Best-effort:
        any failure here must not cost the user their transcript.
        """
        self._clear_sweep()
        if reduce_motion() or field.isHidden() or not field.stringValue():
            return
        try:
            frame = field.frame()
            width = frame.size.width
            height = frame.size.height
            if width <= 0 or height <= 0:
                return
            rep = field.bitmapImageRepForCachingDisplayInRect_(field.bounds())
            if rep is None:
                return
            field.cacheDisplayInRect_toBitmapImageRep_(field.bounds(), rep)
            mask = CALayer.layer()
            mask.setFrame_(NSMakeRect(0, 0, width, height))
            mask.setContents_(rep.CGImage())
            mask.setContentsScale_(self._panel.backingScaleFactor())

            container = CALayer.layer()
            container.setFrame_(frame)
            container.setMask_(mask)
            container.setMasksToBounds_(False)

            gradient = CAGradientLayer.layer()
            gradient.setColors_([cg(color) for color in Colors.sweep_stops])
            angle = math.radians(Motion.SWEEP_ANGLE_DEGREES)
            dx, dy = math.cos(angle), math.sin(angle)
            gradient.setStartPoint_(NSMakePoint(0.5 - dx / 2.0, 0.5 - dy / 2.0))
            gradient.setEndPoint_(NSMakePoint(0.5 + dx / 2.0, 0.5 + dy / 2.0))
            sweep_width = width * Motion.SWEEP_WIDTH_FACTOR
            gradient.setBounds_(NSMakeRect(0, 0, sweep_width, height))
            start_x = Motion.SWEEP_FROM * width + sweep_width / 2.0
            end_x = Motion.SWEEP_TO * width + sweep_width / 2.0
            gradient.setPosition_(NSMakePoint(end_x, height / 2.0))
            container.addSublayer_(gradient)
            self._capsule.layer().addSublayer_(container)
            self._sweep_layer = container

            slide = Motion.basic("position.x", Motion.SWEEP_DURATION, Motion.SWEEP_TIMING)
            slide.setFromValue_(start_x)
            slide.setToValue_(end_x)
            gradient.addAnimation_forKey_(slide, "gemini-sweep")
            generation = self._generation
            _schedule(
                Motion.SWEEP_DURATION,
                lambda: self._clear_sweep() if generation == self._generation else None,
                False,
            )
        except Exception:
            self._clear_sweep()


# --------------------------------------------------------------------------
# Geometry helpers
# --------------------------------------------------------------------------

def _rect_tuple(rect):
    return (rect.origin.x, rect.origin.y, rect.size.width, rect.size.height)


def _state_layer(bounds, radius):
    """A hidden hover overlay: on-surface at the M3 hover opacity."""
    view = NSView.alloc().initWithFrame_(bounds)
    view.setWantsLayer_(True)
    view.layer().setCornerRadius_(radius)
    view.layer().setBackgroundColor_(cg(Colors.on_surface_alpha(StateLayer.HOVER)))
    view.setAutoresizingMask_(18)  # width | height sizable
    view.setHidden_(True)
    return view


def _centered(x, width, field, height):
    """Frame a single-line label vertically centred in the capsule."""
    line = math.ceil(field.cell().cellSize().height)
    return NSMakeRect(x, round((height - line) / 2.0), max(0.0, width), line)


def _capsule_path(width, height, radius):
    path = CGPathCreateMutable()
    radius = min(radius, height / 2.0, width / 2.0)
    # Four arcs would be exact; a rounded rect built from line segments plus
    # CGPath's arc helpers keeps this readable and is only ever a shadow path.
    from Quartz import CGPathAddRoundedRect

    CGPathAddRoundedRect(path, None, NSMakeRect(0, 0, width, height), radius, radius)
    return path


def _checkmark_path(box):
    """CheckmarkShape from PillView.swift, flipped into CALayer's y-up space."""
    path = CGPathCreateMutable()
    CGPathMoveToPoint(path, None, box * 0.05, box * 0.40)
    CGPathAddLineToPoint(path, None, box * 0.38, box * 0.12)
    CGPathAddLineToPoint(path, None, box * 0.98, box * 0.85)
    return path


def _screen_for_point(point):
    for screen in NSScreen.screens():
        if NSPointInRect(point, screen.frame()):
            return screen
    return NSScreen.mainScreen()
