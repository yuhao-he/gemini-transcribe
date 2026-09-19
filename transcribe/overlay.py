"""The pill overlay — a non-activating panel that follows the mouse.

Ported from the Jot reference app's HUD:
  reference/jot/App/Sources/HUD/PillHUDController.swift
  reference/jot/App/Sources/HUD/PillView.swift
  reference/jot/App/Sources/HUD/WaveformView.swift
  reference/jot/App/Sources/HUD/GeminiSweep.swift

Contract: PLAN.md §7. Jot parks its pill at the bottom of the screen holding
the focused window; this app's pill instead tracks the pointer (spec §7
"Follows the mouse"), so the positioning code is ours and the visuals are Jot's.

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
    cg,
    reduce_motion,
)

__all__ = ["OverlayController"]


# --------------------------------------------------------------------------
# Geometry (PLAN.md §7 "Geometry")
# --------------------------------------------------------------------------

class Pill:
    PANEL_WIDTH = 600.0
    PANEL_HEIGHT = 96.0
    HEIGHT = 48.0
    RADIUS = Radius.full(HEIGHT)
    PADDING_H = Spacing.M          # 16
    CONTENT_SPACING = Spacing.S    # 12
    #: Slack inside the fixed panel so the capsule's shadow is not clipped.
    PANEL_MARGIN = 20.0
    #: Capsule origin.y inside the panel — vertically centred.
    CAPSULE_Y = (PANEL_HEIGHT - HEIGHT) / 2.0

    WIDTH_LISTENING = 200.0
    WIDTH_WITH_TEXT = 520.0
    #: Jot's processing pill with no transcript to keep on screen.
    WIDTH_PROCESSING_BARE = 132.0
    WIDTH_MAX = PANEL_WIDTH - 2 * PANEL_MARGIN   # 560, the spec's hug cap
    WIDTH_SUCCESS = HEIGHT                        # 48×48 circle

    #: Anchor: below-right of the pointer.
    ANCHOR_DX = 18.0
    ANCHOR_DY = 18.0

    FOLLOW_HZ = 60.0
    WAVEFORM_HZ_LISTENING = 24.0
    WAVEFORM_HZ_PROCESSING = 12.0

    TIMER_VISIBLE_AFTER = 10.0     # seconds
    NOTICE_DURATION = 2.5
    ERROR_DURATION = 6.0

    RECALL_HINT = "tap to paste · esc"
    RECALL_SYMBOL = "arrow.uturn.backward"
    RECALL_SYMBOL_SIZE = 11.0
    ERROR_SYMBOL = "exclamationmark.circle.fill"
    ERROR_SYMBOL_SIZE = 13.0

    CHECK_BOX = 20.0
    CHECK_LINE_WIDTH = 2.5


class Waveform:
    BARS = 5
    BAR_WIDTH = 6.0
    GAP = 4.0
    MIN_HEIGHT = 6.0
    MAX_HEIGHT = 38.0
    CORNER = BAR_WIDTH / 2.0                       # 3
    WEIGHTS = (0.6, 0.88, 1.0, 0.8, 0.55)
    PHASES = (0.0, 0.9, 1.7, 2.6, 3.4)
    ATTACK = 0.38
    RELEASE = 0.09
    SHIMMER_BASE_HZ = 2.4
    SHIMMER_STEP_HZ = 0.55
    SHIMMER_DEPTH = 0.35
    IDLE_HZ = 0.8
    IDLE_AMPLITUDE = 2.0
    PROCESSING_PERIOD = 1.4
    PROCESSING_CENTER = 16.0
    PROCESSING_AMPLITUDE = 6.0
    SWEEP_PERIOD = 1.2
    TOTAL_WIDTH = BAR_WIDTH * BARS + GAP * (BARS - 1)   # 46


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
                height = Waveform.MIN_HEIGHT + Waveform.WEIGHTS[index] * 14.0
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


class OverlayController:
    """Owns the pill panel. Public API per PLAN.md §7; main thread only."""

    def __init__(self):
        self._state = HIDDEN
        self._partial = ""
        self._message = ""
        self._elapsed = 0.0
        self._level = 0.0
        self._width = Pill.WIDTH_LISTENING
        self._target_width = Pill.WIDTH_LISTENING
        self._width_velocity = 0.0
        self._flipped = False
        self._generation = 0
        self._follow_timer = None
        self._waveform_timer = None
        self._auto_timer = None
        self._hide_timer = None
        self._visible = False
        self._last_layout = None

        self._build_panel()

    # -- construction ------------------------------------------------------

    def _build_panel(self):
        self._panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, Pill.PANEL_WIDTH, Pill.PANEL_HEIGHT),
            NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel,
            NSBackingStoreBuffered,
            False,
        )
        self._panel.setLevel_(kCGScreenSaverWindowLevel)
        self._panel.setFloatingPanel_(True)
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
        self._panel.setIgnoresMouseEvents_(True)  # never eat a click

        root = NSView.alloc().initWithFrame_(
            NSMakeRect(0, 0, Pill.PANEL_WIDTH, Pill.PANEL_HEIGHT)
        )
        root.setWantsLayer_(True)
        self._panel.setContentView_(root)
        self._root = root

        # The capsule: a layer-backed container carrying the shadow, with the
        # blurred material as its first subview.
        capsule = NSView.alloc().initWithFrame_(
            NSMakeRect(Pill.PANEL_MARGIN, Pill.CAPSULE_Y, self._width, Pill.HEIGHT)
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
        for field in (self._timer_label, self._partial_label, self._text_label, self._hint_label):
            capsule.addSubview_(field)

        self._icon = NSImageView.alloc().initWithFrame_(NSZeroRect)
        self._icon.setImageScaling_(3)  # NSImageScaleNone
        self._icon.setHidden_(True)
        capsule.addSubview_(self._icon)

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

    # -- public API --------------------------------------------------------

    def show_listening(self):
        self._partial = ""
        self._elapsed = 0.0
        self._message = ""
        self._enter(LISTENING, animate_width=(self._state in (LISTENING, PROCESSING)))

    def update_partial(self, text: str):
        if self._state not in (LISTENING, PROCESSING):
            return
        self._partial = text or ""
        self._partial_label.setStringValue_(self._partial)
        self._partial_label.setHidden_(not self._partial)
        self._retarget_width(self._width_for_state(), animate=True)
        self._layout(force=True)

    def update_level(self, level: float):
        self._level = max(0.0, min(1.0, float(level)))
        self._waveform.set_level(self._level)

    def update_elapsed(self, seconds: float):
        self._elapsed = max(0.0, float(seconds))
        if self._state in (LISTENING, PROCESSING):
            self._refresh_timer_label()
            self._layout()

    def show_processing(self):
        self._enter(PROCESSING, animate_width=True)

    def show_final(self, text: str):
        """The finished transcript replaces the running guess (+ Gemini sweep)."""
        if self._state not in (LISTENING, PROCESSING):
            return
        self._partial = text or ""
        self._partial_label.setStringValue_(self._partial)
        self._partial_label.setHidden_(not self._partial)
        self._retarget_width(self._width_for_state(), animate=True)
        self._layout(force=True)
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
            return
        self._state = HIDDEN
        self._generation += 1
        generation = self._generation
        self._hide_timer = _invalidate(self._hide_timer)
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

    # -- state plumbing ----------------------------------------------------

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
        self._layout(force=True)
        self._sync_waveform_timer()
        if not was_visible:
            self._show_panel()
        elif interrupted_dismiss:
            self._appear()  # it had already shrunk away; bring it back in

    def _show_panel(self):
        self._visible = True
        self._capsule.layer().removeAllAnimations()
        self._capsule.layer().setOpacity_(1.0)
        self._follow()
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
        self._partial_label.setTextColor_(Colors.on_surface_variant)
        self._hint_label.setFont_(Fonts.label_small)
        self._hint_label.setTextColor_(Colors.on_surface_variant)
        self._text_label.setFont_(Fonts.label)
        self._text_label.setTextColor_(
            Colors.on_error_container if self._state == ERROR else Colors.on_surface
        )
        self._check.setStrokeColor_(cg(Colors.success))
        self._tint.layer().setBackgroundColor_(
            cg(Colors.error_container.colorWithAlphaComponent_(ERROR_TINT_ALPHA))
        )

    def _configure_content(self):
        state = self._state
        self._tint.setHidden_(state != ERROR)
        self._check_view.setHidden_(state != SUCCESS)
        self._icon.setHidden_(True)
        self._hint_label.setHidden_(True)
        self._text_label.setHidden_(True)
        self._partial_label.setHidden_(True)
        self._timer_label.setHidden_(True)

        if state in (LISTENING, PROCESSING):
            self._partial_label.setStringValue_(self._partial)
            self._partial_label.setHidden_(not self._partial)
            self._refresh_timer_label()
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
            seconds = int(self._elapsed)
            self._timer_label.setStringValue_("%d:%02d" % (seconds // 60, seconds % 60))
        self._timer_label.setHidden_(not show)

    # -- width -------------------------------------------------------------

    def _width_for_state(self):
        state = self._state
        if state == SUCCESS:
            return Pill.WIDTH_SUCCESS
        if state == LISTENING:
            return Pill.WIDTH_WITH_TEXT if self._partial else Pill.WIDTH_LISTENING
        if state == PROCESSING:
            return Pill.WIDTH_WITH_TEXT if self._partial else Pill.WIDTH_PROCESSING_BARE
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
        return Pill.WIDTH_LISTENING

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
        return True

    # -- layout ------------------------------------------------------------

    def _layout(self, force=False):
        width = round(self._width, 1)
        key = (
            self._state,
            width,
            self._flipped,
            self._partial_label.isHidden(),
            self._timer_label.isHidden(),
            self._icon.isHidden(),
        )
        if not force and key == self._last_layout:
            return
        self._last_layout = key

        height = Pill.HEIGHT
        capsule_x = (
            Pill.PANEL_WIDTH - Pill.PANEL_MARGIN - width if self._flipped else Pill.PANEL_MARGIN
        )
        CATransaction.begin()
        CATransaction.setDisableActions_(True)
        self._capsule.setFrame_(NSMakeRect(capsule_x, Pill.CAPSULE_Y, width, height))
        bounds = NSMakeRect(0, 0, width, height)
        self._effect.setFrame_(bounds)
        self._tint.setFrame_(bounds)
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
            available = max(0.0, width - Pill.PADDING_H - x)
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
        CATransaction.commit()

    # -- mouse follow ------------------------------------------------------

    def _tick(self):
        if self._step_width(1.0 / Pill.FOLLOW_HZ):
            self._layout()
        self._follow()

    def _follow(self):
        width = round(self._width, 1)
        point = NSEvent.mouseLocation()
        screen = _screen_for_point(point)
        if screen is None:
            return
        visible = screen.visibleFrame()
        anchor_x, anchor_y, flipped = anchor_for(
            point.x, point.y, width, _rect_tuple(visible)
        )

        if flipped != self._flipped:
            self._flipped = flipped
            self._layout(force=True)
        capsule_x = (
            Pill.PANEL_WIDTH - Pill.PANEL_MARGIN - width if self._flipped else Pill.PANEL_MARGIN
        )
        self._panel.setFrameOrigin_(
            NSMakePoint(anchor_x - capsule_x, anchor_y - Pill.CAPSULE_Y)
        )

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


def anchor_for(mouse_x, mouse_y, width, visible):
    """Where the capsule's bottom-left corner goes, in screen coordinates.

    Pure so it can be reasoned about (and tested) without a mouse: anchor
    below-right of the pointer, flip to the left when the pill would overflow
    the right edge, then clamp the whole capsule into ``visible``
    (x, y, w, h — the containing screen's visibleFrame).

    Returns ``(x, y, flipped)``.
    """
    vx, vy, vw, vh = visible
    x = mouse_x + Pill.ANCHOR_DX
    y = mouse_y - Pill.ANCHOR_DY - Pill.HEIGHT
    flipped = x + width > vx + vw
    if flipped:
        x = mouse_x - Pill.ANCHOR_DX - width
    x = max(vx, min(vx + vw - width, x))
    y = max(vy, min(vy + vh - Pill.HEIGHT, y))
    return x, y, flipped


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
