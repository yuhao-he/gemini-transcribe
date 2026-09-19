"""Design tokens — colours, type, shape, spacing and motion.

Ported from the Jot reference app:
  reference/jot/App/Sources/DesignSystem/DesignTokens.swift
  reference/jot/App/Sources/DesignSystem/MotionTokens.swift

Contract: PLAN.md §6. Every colour, type style, radius, spacing and motion
value used anywhere in the UI lives here; the views contain no magic numbers.

Colours are (light, dark) hex pairs resolved *at call time* against
``NSApp.effectiveAppearance`` so a mid-session appearance switch is picked up
by the next draw. ``NSApp`` can legitimately be ``None`` (module imported
before ``NSApplication.sharedApplication()`` runs, or from a test); that case
resolves to the light value.
"""

from __future__ import annotations

import math

from AppKit import (
    NSAppearanceNameAqua,
    NSAppearanceNameDarkAqua,
    NSApp,
    NSColor,
    NSFont,
    NSFontFeatureSelectorIdentifierKey,
    NSFontFeatureSettingsAttribute,
    NSFontFeatureTypeIdentifierKey,
    NSFontManager,
    NSFontWeightMedium,
    NSFontWeightRegular,
    NSWorkspace,
)
from Quartz import CABasicAnimation, CAKeyframeAnimation, CAMediaTimingFunction, CASpringAnimation

__all__ = [
    "Colors",
    "Fonts",
    "Radius",
    "Spacing",
    "StateLayer",
    "Motion",
    "reduce_motion",
    "is_dark",
    "cg",
]


# --------------------------------------------------------------------------
# Appearance
# --------------------------------------------------------------------------

def is_dark() -> bool:
    """True when the app is currently drawing in Dark Aqua.

    Falls back to light when there is no NSApp yet (import time, tests).
    """
    try:
        app = NSApp()
    except Exception:  # pragma: no cover - defensive, AppKit not initialised
        return False
    if app is None:
        return False
    appearance = app.effectiveAppearance()
    if appearance is None:
        return False
    best = appearance.bestMatchFromAppearancesWithNames_(
        [NSAppearanceNameAqua, NSAppearanceNameDarkAqua]
    )
    return best == NSAppearanceNameDarkAqua


def _hex(value: int, alpha: float = 1.0) -> NSColor:
    return NSColor.colorWithSRGBRed_green_blue_alpha_(
        ((value >> 16) & 0xFF) / 255.0,
        ((value >> 8) & 0xFF) / 255.0,
        (value & 0xFF) / 255.0,
        alpha,
    )


def _dyn(light: int, dark: int, alpha: float = 1.0) -> NSColor:
    """Jot's ``dyn(light:dark:)`` — resolved now, against the live appearance."""
    return _hex(dark if is_dark() else light, alpha)


def cg(color: NSColor):
    """CGColorRef for a resolved NSColor (for CALayer properties)."""
    return color.CGColor()


# --------------------------------------------------------------------------
# Colour
# --------------------------------------------------------------------------

class _Colors:
    """The GM3 palette. Properties, not constants: each read re-resolves."""

    # Accent
    @property
    def primary(self) -> NSColor:
        return _dyn(0x0B57D0, 0xA8C7FA)

    @property
    def on_primary(self) -> NSColor:
        return _dyn(0xFFFFFF, 0x062E6F)

    @property
    def primary_container(self) -> NSColor:
        return _dyn(0xD3E3FD, 0x0842A0)

    @property
    def on_primary_container(self) -> NSColor:
        return _dyn(0x041E49, 0xD3E3FD)

    # Surfaces (never pure black)
    @property
    def surface(self) -> NSColor:
        return _dyn(0xFFFFFF, 0x1E1F20)

    @property
    def surface_container(self) -> NSColor:
        return _dyn(0xF0F4F9, 0x28292A)

    @property
    def window_background(self) -> NSColor:
        return _dyn(0xF8FAFD, 0x131314)

    @property
    def on_surface(self) -> NSColor:
        return _dyn(0x1F1F1F, 0xE3E3E3)

    @property
    def on_surface_variant(self) -> NSColor:
        return _dyn(0x444746, 0xC4C7C5)

    @property
    def outline(self) -> NSColor:
        return _dyn(0x747775, 0x8E918F)

    @property
    def outline_variant(self) -> NSColor:
        return _dyn(0xC4C7C5, 0x444746)

    # Status
    @property
    def error(self) -> NSColor:
        return _dyn(0xB3261E, 0xF2B8B5)

    @property
    def error_container(self) -> NSColor:
        return _dyn(0xF9DEDC, 0x8C1D18)

    @property
    def on_error_container(self) -> NSColor:
        return _dyn(0x410E0B, 0xF9DEDC)

    @property
    def success(self) -> NSColor:
        return _dyn(0x146C2E, 0x6DD58C)

    # Brand quad — waveform / processing sweep ONLY. Fixed, never appearance
    # dependent (Google Blue is Google Blue in both modes).
    @property
    def g_blue(self) -> NSColor:
        return _hex(0x4285F4)

    @property
    def g_red(self) -> NSColor:
        return _hex(0xEA4335)

    @property
    def g_yellow(self) -> NSColor:
        return _hex(0xFBBC04)

    @property
    def g_green(self) -> NSColor:
        return _hex(0x34A853)

    @property
    def brand_quad(self) -> list:
        return [self.g_blue, self.g_red, self.g_yellow, self.g_green]

    @property
    def sweep_stops(self) -> list:
        """Gemini sweep stops; blue repeated so the loop has no seam."""
        return [_hex(0x4285F4), _hex(0x9B72CB), _hex(0xD96570), _hex(0x4285F4)]

    # Misc
    @property
    def shadow(self) -> NSColor:
        return NSColor.blackColor().colorWithAlphaComponent_(SHADOW_OPACITY)

    def on_surface_alpha(self, alpha: float) -> NSColor:
        return self.on_surface.colorWithAlphaComponent_(alpha)


Colors = _Colors()

#: Pill / badge drop shadow (PLAN.md §7: black 20 %, radius 12, y offset 2).
SHADOW_OPACITY = 0.20
SHADOW_RADIUS = 12.0
SHADOW_OFFSET_Y = -2.0  # CALayer geometry is y-up; negative reads as "below"

#: Error state tints the surface with errorContainer at 85 %.
ERROR_TINT_ALPHA = 0.85


# --------------------------------------------------------------------------
# Type
# --------------------------------------------------------------------------

_FLEX_FAMILY = "Google Sans Flex"
_CODE_FAMILY = "Google Sans Code"
_kNumberSpacingType = 6
_kMonospacedNumbersSelector = 0

_family_cache: dict = {}


def _family_available(family: str) -> bool:
    cached = _family_cache.get(family)
    if cached is None:
        cached = NSFont.fontWithName_size_(family, 12.0) is not None
        _family_cache[family] = cached
    return cached


def _appkit_weight(weight: float) -> int:
    """NSFontManager's 0-15 weight scale for the NSFontWeight we want."""
    return 6 if weight >= NSFontWeightMedium else 5


def _font(size: float, weight: float) -> NSFont:
    """Google Sans Flex when installed, otherwise the system font."""
    if _family_available(_FLEX_FAMILY):
        font = NSFontManager.sharedFontManager().fontWithFamily_traits_weight_size_(
            _FLEX_FAMILY, 0, _appkit_weight(weight), size
        )
        if font is not None:
            return font
    return NSFont.systemFontOfSize_weight_(size, weight)


def _monospaced_digits(font: NSFont) -> NSFont:
    """Tabular figures — timers must not jitter as digits change."""
    descriptor = font.fontDescriptor().fontDescriptorByAddingAttributes_(
        {
            NSFontFeatureSettingsAttribute: [
                {
                    NSFontFeatureTypeIdentifierKey: _kNumberSpacingType,
                    NSFontFeatureSelectorIdentifierKey: _kMonospacedNumbersSelector,
                }
            ]
        }
    )
    return NSFont.fontWithDescriptor_size_(descriptor, font.pointSize()) or font


class _Fonts:
    """The type scale (PLAN.md §6). Sizes/weights match Jot's TypeScale."""

    TITLE_SIZE = 16.0
    BODY_LARGE_SIZE = 16.0
    BODY_SIZE = 14.0
    LABEL_SIZE = 12.0
    LABEL_SMALL_SIZE = 11.0
    CODE_SIZE = 13.0

    @property
    def title(self) -> NSFont:
        return _font(self.TITLE_SIZE, NSFontWeightMedium)

    @property
    def body_large(self) -> NSFont:
        return _font(self.BODY_LARGE_SIZE, NSFontWeightRegular)

    @property
    def body(self) -> NSFont:
        return _font(self.BODY_SIZE, NSFontWeightRegular)

    @property
    def label(self) -> NSFont:
        return _font(self.LABEL_SIZE, NSFontWeightMedium)

    @property
    def label_small(self) -> NSFont:
        return _font(self.LABEL_SMALL_SIZE, NSFontWeightMedium)

    @property
    def numeric(self) -> NSFont:
        """label + tabular figures."""
        return _monospaced_digits(self.label)

    @property
    def code(self) -> NSFont:
        if _family_available(_CODE_FAMILY):
            font = NSFont.fontWithName_size_(_CODE_FAMILY, self.CODE_SIZE)
            if font is not None:
                return font
        return NSFont.monospacedSystemFontOfSize_weight_(self.CODE_SIZE, NSFontWeightRegular)

    def symbol(self, size: float, weight: float = NSFontWeightRegular) -> NSFont:
        """System font at an explicit size — for SF Symbol image configs."""
        return NSFont.systemFontOfSize_weight_(size, weight)


Fonts = _Fonts()


# --------------------------------------------------------------------------
# Shape and spacing
# --------------------------------------------------------------------------

class Radius:
    XS = 4.0
    SMALL = 8.0
    MEDIUM = 12.0
    LARGE = 16.0
    XL = 28.0

    @staticmethod
    def full(height: float) -> float:
        """Stadium/pill radius for a given height."""
        return height / 2.0


class Spacing:
    XXS = 4.0
    XS = 8.0
    S = 12.0
    M = 16.0
    L = 20.0
    XL = 24.0
    XXL = 32.0
    XXXL = 40.0


class StateLayer:
    HOVER = 0.08
    FOCUS = 0.10
    PRESSED = 0.10
    DRAGGED = 0.16


# --------------------------------------------------------------------------
# Motion
# --------------------------------------------------------------------------

def reduce_motion() -> bool:
    """System "Reduce motion" setting."""
    try:
        return bool(NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceMotion())
    except Exception:  # pragma: no cover - defensive
        return False


class Motion:
    """M3 motion tokens as CoreAnimation-ready parameters.

    Hard rules carried over from MotionTokens.swift:
      - SPATIAL springs move/resize/morph things (overshoot allowed).
      - EFFECTS curves fade/recolour things — never bounce opacity or colour.
      - Expressive springs are for hero moments only (pill appear, success).
    """

    # Bezier control points (x1, y1, x2, y2) + their durations.
    EMPHASIZED_DECELERATE = (0.05, 0.7, 0.1, 1.0)
    EMPHASIZED_DECELERATE_DURATION = 0.30
    EMPHASIZED_ACCELERATE = (0.3, 0.0, 0.8, 0.15)
    EMPHASIZED_ACCELERATE_DURATION = 0.15

    # Plain-ease effect durations (opacity / colour).
    FAST_EFFECTS = 0.10
    DEFAULT_EFFECTS = 0.16
    SLOW_EFFECTS = 0.22

    # Spatial springs as (response, damping_fraction).
    FAST_SPATIAL = (0.17, 0.9)
    DEFAULT_SPATIAL = (0.24, 0.9)
    SLOW_SPATIAL = (0.36, 0.9)
    EXPRESSIVE_FAST_SPATIAL = (0.22, 0.6)
    EXPRESSIVE_DEFAULT_SPATIAL = (0.32, 0.8)
    EXPRESSIVE_SLOW_SPATIAL = (0.44, 0.8)

    # Under Reduce Motion everything collapses to this.
    REDUCED_DURATION = 0.15

    # One-off gestures.
    SHAKE_TIMING = (0.36, 0.07, 0.19, 0.97)
    SHAKE_DURATION = 0.25
    SHAKE_TRAVEL = 4.0
    SHAKE_CYCLES = 3
    CHECKMARK_DURATION = 0.25
    CHECKMARK_HOLD = 0.35
    SWEEP_TIMING = (0.3, 0.5, 0.2, 1.0)
    SWEEP_DURATION = 1.5
    SWEEP_WIDTH_FACTOR = 2.6
    SWEEP_FROM = 1.4
    SWEEP_TO = -0.2
    SWEEP_ANGLE_DEGREES = 100.0

    @staticmethod
    def timing(points=EMPHASIZED_DECELERATE) -> CAMediaTimingFunction:
        return CAMediaTimingFunction.functionWithControlPoints____(*points)

    @staticmethod
    def linear() -> CAMediaTimingFunction:
        return CAMediaTimingFunction.functionWithControlPoints____(0.0, 0.0, 1.0, 1.0)

    @staticmethod
    def spring_parameters(spec=DEFAULT_SPATIAL) -> dict:
        """M3 (response, dampingFraction) → CASpringAnimation physics.

        stiffness = (2π / response)², damping = 2 · fraction · √stiffness,
        with unit mass — the inverse of SwiftUI's spring(response:damping:).
        """
        response, damping_fraction = spec
        stiffness = (2.0 * math.pi / response) ** 2
        damping = 2.0 * damping_fraction * math.sqrt(stiffness)
        return {"mass": 1.0, "stiffness": stiffness, "damping": damping}

    @staticmethod
    def spring(key_path: str, spec=DEFAULT_SPATIAL, initial_velocity: float = 0.0) -> CASpringAnimation:
        """A CASpringAnimation pre-loaded with the token's physics."""
        params = Motion.spring_parameters(spec)
        animation = CASpringAnimation.animationWithKeyPath_(key_path)
        animation.setMass_(params["mass"])
        animation.setStiffness_(params["stiffness"])
        animation.setDamping_(params["damping"])
        animation.setInitialVelocity_(initial_velocity)
        if reduce_motion():
            animation.setDuration_(Motion.REDUCED_DURATION)
            animation.setTimingFunction_(Motion.linear())
        else:
            animation.setDuration_(animation.settlingDuration())
        return animation

    @staticmethod
    def basic(key_path: str, duration: float, points=None) -> CABasicAnimation:
        """A CABasicAnimation with an M3 easing curve (or linear when reduced)."""
        animation = CABasicAnimation.animationWithKeyPath_(key_path)
        if reduce_motion():
            animation.setDuration_(Motion.REDUCED_DURATION)
            animation.setTimingFunction_(Motion.linear())
        else:
            animation.setDuration_(duration)
            animation.setTimingFunction_(
                Motion.timing(points) if points else Motion.timing(Motion.EMPHASIZED_DECELERATE)
            )
        return animation

    @staticmethod
    def keyframe(key_path: str, values, duration: float, points=None) -> CAKeyframeAnimation:
        animation = CAKeyframeAnimation.animationWithKeyPath_(key_path)
        animation.setValues_(list(values))
        animation.setDuration_(Motion.REDUCED_DURATION if reduce_motion() else duration)
        animation.setTimingFunction_(
            Motion.linear() if reduce_motion() else Motion.timing(points or Motion.EMPHASIZED_DECELERATE)
        )
        return animation

    @staticmethod
    def step(current: float, target: float, velocity: float, dt: float, spec=DEFAULT_SPATIAL):
        """One semi-implicit Euler step of the same spring, for layout that a
        CAAnimation cannot drive (the pill's width: AppKit subviews have to be
        re-laid-out on every frame, so the spring is integrated here instead).

        Returns ``(value, velocity)``.
        """
        if reduce_motion():
            # Linear approach over REDUCED_DURATION.
            span = target - current
            stepped = current + span * min(1.0, dt / Motion.REDUCED_DURATION)
            return stepped, 0.0
        params = Motion.spring_parameters(spec)
        acceleration = (
            -params["stiffness"] * (current - target) - params["damping"] * velocity
        ) / params["mass"]
        velocity = velocity + acceleration * dt
        current = current + velocity * dt
        if abs(current - target) < 0.1 and abs(velocity) < 0.5:
            return target, 0.0
        return current, velocity
