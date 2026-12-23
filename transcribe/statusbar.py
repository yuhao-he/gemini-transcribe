"""The menu-bar item — animated glyph + menu.

Ported from reference/jot/App/Sources/StatusItem/StatusItemController.swift
(the original mark: an 18×18 pill outline containing 3 waveform bars, drawn in
code as a template image so the menu bar can tint it).

Contract: PLAN.md §8. The menu here is this app's, not Jot's; the glyph and its
animation frames are Jot's.

While the screen is being recorded a second, red item sits next to the glyph —
a stop button with the elapsed time, like the system's own recording
indicator. Clicking it stops the recording; so does "Stop Screen Recording" in
the menu, and so does the pill.
"""

from __future__ import annotations

import objc
from AppKit import (
    NSBezierPath,
    NSColor,
    NSImage,
    NSMenu,
    NSMenuItem,
    NSSquareStatusItemLength,
    NSStatusBar,
    NSVariableStatusItemLength,
)
from Foundation import NSMakeRect, NSMakeSize, NSObject, NSTimer

__all__ = ["StatusItemController", "IDLE", "LISTENING", "PROCESSING", "ATTENTION"]

IDLE = "idle"
LISTENING = "listening"
PROCESSING = "processing"
ATTENTION = "attention"


class Glyph:
    """Geometry of the 18×18 template mark (StatusItemController.swift)."""

    SIZE = 18.0
    PILL_RECT = (1.0, 3.5, 16.0, 11.0)
    PILL_RADIUS = 5.5
    PILL_LINE_WIDTH = 1.5
    BAR_WIDTH = 1.8
    BAR_XS = (5.1, 8.1, 11.1)
    BAR_CENTER_Y = 9.0
    DIMMED_ALPHA = 0.4
    BADGE_CENTER = (15.0, 14.5)
    BADGE_RADIUS = 2.5

    IDLE_BARS = (3.5, 6.0, 3.5)
    LISTENING_FRAMES = (
        (3.0, 6.5, 4.0),
        (5.0, 4.0, 6.0),
        (6.5, 5.5, 3.5),
        (4.0, 7.0, 5.0),
        (3.5, 5.0, 6.5),
    )
    #: Processing is a sequential opacity pulse over the static bars (PLAN §8).
    PROCESSING_ALPHAS = (
        (1.0, 0.35, 0.35),
        (0.35, 1.0, 0.35),
        (0.35, 0.35, 1.0),
        (0.35, 1.0, 0.35),
    )
    LISTENING_INTERVAL = 1.0 / 8.0
    PROCESSING_INTERVAL = 1.0 / 4.0


class Titles:
    START = "Start Dictation"
    STOP = "Stop Dictation"
    STOP_RECORDING = "Stop Screen Recording"
    RECORDING_TOOLTIP = "Stop screen recording"
    PASTE_LAST = "Paste Last Transcript"
    HISTORY = "History…"
    SETTINGS = "Settings…"
    QUIT = "Quit Transcribe"
    STARTING = "Starting up…"
    TOOLTIP = "Transcribe"


def _glyph(bar_heights, dimmed=False, alphas=(1.0, 1.0, 1.0), badge=False):
    size = NSMakeSize(Glyph.SIZE, Glyph.SIZE)
    image = NSImage.alloc().initWithSize_(size)
    image.lockFocus()
    base = Glyph.DIMMED_ALPHA if dimmed else 1.0

    pill = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(*Glyph.PILL_RECT), Glyph.PILL_RADIUS, Glyph.PILL_RADIUS
    )
    pill.setLineWidth_(Glyph.PILL_LINE_WIDTH)
    NSColor.blackColor().colorWithAlphaComponent_(base).setStroke()
    pill.stroke()

    for index, (x, height) in enumerate(zip(Glyph.BAR_XS, bar_heights)):
        bar = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(x, Glyph.BAR_CENTER_Y - height / 2.0, Glyph.BAR_WIDTH, height),
            Glyph.BAR_WIDTH / 2.0,
            Glyph.BAR_WIDTH / 2.0,
        )
        NSColor.blackColor().colorWithAlphaComponent_(base * alphas[index]).setFill()
        bar.fill()

    if badge:
        cx, cy = Glyph.BADGE_CENTER
        dot = NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(
                cx - Glyph.BADGE_RADIUS,
                cy - Glyph.BADGE_RADIUS,
                Glyph.BADGE_RADIUS * 2,
                Glyph.BADGE_RADIUS * 2,
            )
        )
        NSColor.blackColor().setFill()
        dot.fill()

    image.unlockFocus()
    image.setTemplate_(True)
    return image


def _stop_glyph():
    """The red "stop recording" mark: a ring around a rounded square.

    Not a template image — it is meant to stay red in both menu-bar tints.
    """
    size = NSMakeSize(Glyph.SIZE, Glyph.SIZE)
    image = NSImage.alloc().initWithSize_(size)
    image.lockFocus()
    red = NSColor.colorWithSRGBRed_green_blue_alpha_(1.0, 0.23, 0.19, 1.0)
    ring = NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(1.5, 1.5, 15.0, 15.0))
    ring.setLineWidth_(1.5)
    red.setStroke()
    ring.stroke()
    square = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(5.75, 5.75, 6.5, 6.5), 1.5, 1.5
    )
    red.setFill()
    square.fill()
    image.unlockFocus()
    image.setTemplate_(False)
    return image


class _MenuTarget(NSObject):
    """Menu action target; every action is an injected Python callable."""

    def initWithController_(self, controller):
        self = objc.super(_MenuTarget, self).init()
        if self is None:
            return None
        self._controller = controller
        return self

    def toggleDictation_(self, sender):
        self._controller.invoke("on_toggle_dictation")

    def stopRecording_(self, sender):
        self._controller.invoke("on_stop_recording")

    def pasteLast_(self, sender):
        self._controller.invoke("on_paste_last")

    def openHistory_(self, sender):
        self._controller.invoke("on_open_history")

    def openSettings_(self, sender):
        self._controller.invoke("on_open_settings")

    def quit_(self, sender):
        self._controller.invoke("on_quit")

    def animationTick_(self, timer):
        self._controller.tick()


class StatusItemController:
    """Owns the NSStatusItem. Main thread only."""

    def __init__(
        self,
        on_toggle_dictation=None,
        on_paste_last=None,
        on_open_history=None,
        on_open_settings=None,
        on_quit=None,
        on_stop_recording=None,
    ):
        self._recording_item = None
        self._callbacks = {
            "on_stop_recording": on_stop_recording,
            "on_toggle_dictation": on_toggle_dictation,
            "on_paste_last": on_paste_last,
            "on_open_history": on_open_history,
            "on_open_settings": on_open_settings,
            "on_quit": on_quit,
        }
        self._state = IDLE
        self._frame_index = 0
        self._timer = None
        self._target = _MenuTarget.alloc().initWithController_(self)

        self._item = NSStatusBar.systemStatusBar().statusItemWithLength_(
            NSSquareStatusItemLength
        )
        button = self._item.button()
        if button is not None:
            button.setImage_(_glyph(Glyph.IDLE_BARS))
            button.setToolTip_(Titles.TOOLTIP)
        self._item.setMenu_(self._build_menu())

    # -- menu --------------------------------------------------------------

    def _build_menu(self):
        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)

        self._status_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            Titles.STARTING, None, ""
        )
        self._status_item.setEnabled_(False)
        menu.addItem_(self._status_item)

        self._toggle_item = self._add(menu, Titles.START, b"toggleDictation:", "")
        self._stop_recording_item = self._add(menu, Titles.STOP_RECORDING, b"stopRecording:", "")
        self._stop_recording_item.setHidden_(True)
        self._add(menu, Titles.PASTE_LAST, b"pasteLast:", "")
        menu.addItem_(NSMenuItem.separatorItem())
        self._add(menu, Titles.HISTORY, b"openHistory:", "")
        self._add(menu, Titles.SETTINGS, b"openSettings:", ",")
        menu.addItem_(NSMenuItem.separatorItem())
        self._add(menu, Titles.QUIT, b"quit:", "q")
        return menu

    def _add(self, menu, title, selector, key):
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            title, selector, key
        )
        item.setTarget_(self._target)
        item.setEnabled_(True)
        menu.addItem_(item)
        return item

    def invoke(self, name):
        callback = self._callbacks.get(name)
        if callback is not None:
            callback()

    # -- public API --------------------------------------------------------

    def set_state(self, state):
        if state == self._state:
            return
        self._state = state
        self._frame_index = 0
        self._stop_timer()
        if state == IDLE:
            self._set_image(_glyph(Glyph.IDLE_BARS))
        elif state == ATTENTION:
            self._set_image(_glyph(Glyph.IDLE_BARS, dimmed=True, badge=True))
        elif state in (LISTENING, PROCESSING):
            interval = (
                Glyph.LISTENING_INTERVAL if state == LISTENING else Glyph.PROCESSING_INTERVAL
            )
            self._timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                interval, self._target, b"animationTick:", None, True
            )
            self.tick()

    def set_status_text(self, text):
        self._status_item.setTitle_(text)

    def set_dictating(self, dictating):
        self._toggle_item.setTitle_(Titles.STOP if dictating else Titles.START)

    @property
    def recording(self) -> bool:
        return self._recording_item is not None

    def set_recording(self, recording):
        """Show or remove the red stop button next to the glyph."""
        recording = bool(recording)
        self._stop_recording_item.setHidden_(not recording)
        if recording == (self._recording_item is not None):
            return
        if not recording:
            NSStatusBar.systemStatusBar().removeStatusItem_(self._recording_item)
            self._recording_item = None
            return
        item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        button = item.button()
        if button is not None:
            button.setImage_(_stop_glyph())
            button.setToolTip_(Titles.RECORDING_TOOLTIP)
            # No menu on this one: a plain click is the whole interaction.
            button.setTarget_(self._target)
            button.setAction_(b"stopRecording:")
        self._recording_item = item

    def set_callbacks(self, **callbacks):
        for name, callback in callbacks.items():
            if name in self._callbacks:
                self._callbacks[name] = callback

    def teardown(self):
        self._stop_timer()
        self.set_recording(False)
        NSStatusBar.systemStatusBar().removeStatusItem_(self._item)

    # -- animation ---------------------------------------------------------

    def tick(self):
        self._frame_index += 1
        if self._state == LISTENING:
            frames = Glyph.LISTENING_FRAMES
            self._set_image(_glyph(frames[self._frame_index % len(frames)]))
        elif self._state == PROCESSING:
            alphas = Glyph.PROCESSING_ALPHAS
            self._set_image(
                _glyph(Glyph.IDLE_BARS, alphas=alphas[self._frame_index % len(alphas)])
            )
        else:
            self._set_image(_glyph(Glyph.IDLE_BARS))

    def _set_image(self, image):
        button = self._item.button()
        if button is not None:
            button.setImage_(image)

    def _stop_timer(self):
        if self._timer is not None:
            self._timer.invalidate()
            self._timer = None
