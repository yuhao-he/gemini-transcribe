"""The Settings window — General (hotkey, key status, help) and History.

Loosely ported from reference/jot/App/Sources/Windows/SettingsWindow.swift and
HistoryWindow.swift; Jot's panes are SwiftUI and much larger, so only the
visual language (grouped cards on the window background, GM3 type and spacing)
carries over. Structure and contents are PLAN.md §9.

Everything that touches the engine or the store is injected, so this module
imports nothing from the core.
"""

from __future__ import annotations

from datetime import datetime

import objc
from AppKit import (
    NSBackingStoreBuffered,
    NSBezelStyleRounded,
    NSButton,
    NSColor,
    NSFocusRingTypeNone,
    NSLineBreakByTruncatingTail,
    NSLineBreakByWordWrapping,
    NSMenu,
    NSMenuItem,
    NSPasteboard,
    NSPasteboardTypeString,
    NSScrollView,
    NSSecureTextField,
    NSTabView,
    NSTabViewItem,
    NSTableColumn,
    NSTableView,
    NSTableViewSolidHorizontalGridLineMask,
    NSTextAlignmentCenter,
    NSTextField,
    NSView,
    NSWindow,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskMiniaturizable,
    NSWindowStyleMaskTitled,
    NSWorkspace,
)
from Foundation import NSMakeRect, NSMakeSize, NSObject, NSTimer, NSURL
from PyObjCTools import AppHelper

from .design import Colors, Fonts, Radius, Spacing, cg

__all__ = ["SettingsWindowController"]


class Layout:
    WIDTH = 640.0
    HEIGHT = 560.0
    PAD = Spacing.L               # 20
    CARD_RADIUS = Radius.MEDIUM   # 12
    CARD_PAD = Spacing.M          # 16
    ROW_HEIGHT = 44.0
    BUTTON_HEIGHT = 24.0
    BUTTON_WIDTH = 150.0
    DOT = 8.0
    TIME_COLUMN_WIDTH = 110.0
    FRAME_AUTOSAVE = "TranscribeSettingsWindow"


class Strings:
    WINDOW_TITLE = "Transcribe"
    GENERAL = "General"
    HISTORY = "History"
    HOTKEY_TITLE = "Dictation key"
    RECORD = "Record Shortcut…"
    RECORDING = "Press a key…"
    FN_WARNING = (
        "macOS may also open emoji or Dictation on fn; set "
        "“Press 🌐 key to” → Do Nothing in Keyboard settings."
    )
    API_TITLE = "Gemini API key"
    API_PLACEHOLDER = "Paste a key from Google AI Studio"
    API_FROM_SETTINGS = "Saved — used for every dictation"
    API_FROM_ENV = "Using %s from the environment"
    API_MISSING = "Not set — dictation can't start without a key"
    ACCESS_TITLE = "Accessibility"
    ACCESS_OK = "Granted — the dictation key and paste are live"
    ACCESS_MISSING = (
        "Not granted — macOS needs it for the dictation key and ⌘V paste. "
        "Switch on the app that launched Transcribe, then relaunch."
    )
    ACCESS_BUTTON = "Open System Settings…"
    ACCESS_URL = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
    HELP = (
        "Tap to start. Tap again to stop and paste. Double-tap to recall the "
        "last transcript, then tap to paste it. Esc cancels."
    )
    EMPTY_TITLE = "Nothing here yet"
    EMPTY_BODY = "Tap your key and say hello."
    COPY = "Copy"
    PASTE = "Paste"
    DELETE = "Delete"
    TIME_COLUMN = "When"
    TEXT_COLUMN = "Transcript"


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def _label(text, font, color, alignment=None, wraps=False):
    field = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 0, 0, 0))
    field.setStringValue_(text)
    field.setBezeled_(False)
    field.setDrawsBackground_(False)
    field.setEditable_(False)
    field.setSelectable_(False)
    field.setFont_(font)
    field.setTextColor_(color)
    field.setFocusRingType_(NSFocusRingTypeNone)
    if alignment is not None:
        field.setAlignment_(alignment)
    cell = field.cell()
    if wraps:
        cell.setWraps_(True)
        cell.setLineBreakMode_(NSLineBreakByWordWrapping)
    else:
        cell.setUsesSingleLineMode_(True)
        cell.setLineBreakMode_(NSLineBreakByTruncatingTail)
    return field


def _card(frame):
    view = NSView.alloc().initWithFrame_(frame)
    view.setWantsLayer_(True)
    view.layer().setCornerRadius_(Layout.CARD_RADIUS)
    view.layer().setBackgroundColor_(cg(Colors.surface_container))
    return view


def _relative_time(iso_timestamp):
    """"2 min ago" for an iso8601 string; the raw string if it will not parse."""
    if not iso_timestamp:
        return ""
    try:
        moment = datetime.fromisoformat(str(iso_timestamp))
    except ValueError:
        return str(iso_timestamp)
    now = datetime.now(moment.tzinfo) if moment.tzinfo else datetime.now()
    seconds = (now - moment).total_seconds()
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return "just now"
    minutes = int(seconds // 60)
    if minutes < 60:
        return "%d min ago" % minutes
    hours = int(minutes // 60)
    if hours < 24:
        return "%d hr ago" % hours
    days = int(hours // 24)
    if days < 7:
        return "%d day%s ago" % (days, "" if days == 1 else "s")
    return moment.strftime("%b %-d")


# --------------------------------------------------------------------------
# ObjC glue
# --------------------------------------------------------------------------

class _Actions(NSObject):
    """Single target for every control in the window."""

    def initWithController_(self, controller):
        self = objc.super(_Actions, self).init()
        if self is None:
            return None
        self._controller = controller
        return self

    def recordShortcut_(self, sender):
        self._controller.toggle_capture()

    def controlTextDidChange_(self, notification):
        # NSTextField delegate: the API key field saves as you type.
        self._controller.api_key_edited(notification.object().stringValue())

    def openAccessibility_(self, sender):
        self._controller.open_accessibility_settings()

    def pollAccessibility_(self, timer):
        self._controller.poll_accessibility()

    def copyRow_(self, sender):
        self._controller.copy_selected()

    def pasteRow_(self, sender):
        self._controller.paste_selected()

    def deleteRow_(self, sender):
        self._controller.delete_selected()


class _HistoryTable(NSObject):
    """NSTableView data source + delegate over the injected history store."""

    def initWithController_(self, controller):
        self = objc.super(_HistoryTable, self).init()
        if self is None:
            return None
        self._controller = controller
        return self

    def numberOfRowsInTableView_(self, table_view):
        return len(self._controller.records)

    def tableView_viewForTableColumn_row_(self, table_view, column, row):
        records = self._controller.records
        if row >= len(records):
            return None
        record = records[row]
        if column.identifier() == "time":
            field = _label(
                _relative_time(getattr(record, "ts", "")),
                Fonts.label_small,
                Colors.on_surface_variant,
            )
        else:
            text = (getattr(record, "text", "") or "").replace("\n", " ")
            field = _label(text, Fonts.body_large, Colors.on_surface)
        # The table resizes whatever it gets to the full cell rect, so the
        # label rides inside a container with flexible top/bottom margins —
        # that is what keeps one line of text centred in a 44 pt row.
        width = column.width()
        container = NSView.alloc().initWithFrame_(
            NSMakeRect(0, 0, width, Layout.ROW_HEIGHT)
        )
        container.setAutoresizesSubviews_(True)
        line = field.cell().cellSize().height
        field.setFrame_(
            NSMakeRect(
                Spacing.XXS, (Layout.ROW_HEIGHT - line) / 2.0, width - Spacing.XXS, line
            )
        )
        field.setAutoresizingMask_(2 | 8 | 32)  # width sizable, both Y margins
        container.addSubview_(field)
        return container

    def tableViewSelectionDidChange_(self, notification):
        self._controller.update_buttons()


# --------------------------------------------------------------------------
# Controller
# --------------------------------------------------------------------------

class SettingsWindowController:
    """640×560 window with General and History sections (PLAN.md §9).

    Injected collaborators:
      history           object with all()/delete(id)/add_listener(fn)
      begin_capture(cb) starts hotkey capture; cb(spec) may fire off-main
      end_capture()     cancels/ends capture
      on_hotkey_changed(spec_dict)
      on_paste(text)
      on_api_key_changed(text)   the key field changed (already stripped)
      accessibility_trusted()    -> bool, polled while the window is open
    """

    def __init__(
        self,
        history=None,
        begin_capture=None,
        end_capture=None,
        on_hotkey_changed=None,
        on_paste=None,
        hotkey_display="",
        on_api_key_changed=None,
        api_key_initial="",
        accessibility_trusted=None,
    ):
        self._history = history
        self._begin_capture = begin_capture
        self._end_capture = end_capture
        self._on_hotkey_changed = on_hotkey_changed
        self._on_paste = on_paste
        self._on_api_key_changed = on_api_key_changed
        self._api_key_initial = api_key_initial or ""
        self._accessibility_trusted = accessibility_trusted
        self._access_timer = None
        self._hotkey_display = hotkey_display or ""
        self._capturing = False
        self.records = []

        self._actions = _Actions.alloc().initWithController_(self)
        self._table_source = _HistoryTable.alloc().initWithController_(self)
        self._build_window()
        self._reload_history()
        if history is not None and hasattr(history, "add_listener"):
            history.add_listener(self._history_changed)

    # -- construction ------------------------------------------------------

    def _build_window(self):
        self._window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, Layout.WIDTH, Layout.HEIGHT),
            NSWindowStyleMaskTitled
            | NSWindowStyleMaskClosable
            | NSWindowStyleMaskMiniaturizable,
            NSBackingStoreBuffered,
            False,
        )
        self._window.setTitle_(Strings.WINDOW_TITLE)
        self._window.setReleasedWhenClosed_(False)
        self._window.setBackgroundColor_(Colors.window_background)
        self._window.setMinSize_(NSMakeSize(Layout.WIDTH, Layout.HEIGHT))
        self._window.center()
        # Remember where the user put it (spec §9): name it, then restore.
        self._window.setFrameAutosaveName_(Layout.FRAME_AUTOSAVE)
        self._window.setFrameUsingName_(Layout.FRAME_AUTOSAVE)

        content = self._window.contentView()
        content.setWantsLayer_(True)

        tabs = NSTabView.alloc().initWithFrame_(
            NSMakeRect(
                Spacing.S,
                Spacing.S,
                Layout.WIDTH - 2 * Spacing.S,
                Layout.HEIGHT - 2 * Spacing.S,
            )
        )
        tabs.setAutoresizingMask_(2 | 16)  # width | height sizable
        content.addSubview_(tabs)
        self._tabs = tabs

        size = tabs.contentRect().size

        general = NSTabViewItem.alloc().initWithIdentifier_("general")
        general.setLabel_(Strings.GENERAL)
        general.setView_(self._build_general(size))
        tabs.addTabViewItem_(general)

        history = NSTabViewItem.alloc().initWithIdentifier_("history")
        history.setLabel_(Strings.HISTORY)
        history.setView_(self._build_history(size))
        tabs.addTabViewItem_(history)

    # -- General -----------------------------------------------------------

    def _build_general(self, size):
        width, height = size.width, size.height
        view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, width, height))
        view.setAutoresizingMask_(2 | 16)
        inner_width = width - 2 * Layout.PAD

        # --- Dictation key card
        card_height = 84.0
        top = height - Layout.PAD - card_height
        card = _card(NSMakeRect(Layout.PAD, top, inner_width, card_height))
        card.setAutoresizingMask_(2 | 8)  # width sizable, pinned to top
        view.addSubview_(card)

        title = _label(Strings.HOTKEY_TITLE, Fonts.title, Colors.on_surface)
        title.setFrame_(
            NSMakeRect(
                Layout.CARD_PAD,
                card_height - Layout.CARD_PAD - 20,
                inner_width - 2 * Layout.CARD_PAD,
                20,
            )
        )
        card.addSubview_(title)

        self._hotkey_label = _label(
            self._hotkey_display or "—", Fonts.body_large, Colors.on_surface
        )
        self._hotkey_label.setFrame_(
            NSMakeRect(Layout.CARD_PAD, card_height - Layout.CARD_PAD - 50, 220, 24)
        )
        card.addSubview_(self._hotkey_label)

        self._record_button = NSButton.alloc().initWithFrame_(
            NSMakeRect(
                inner_width - Layout.CARD_PAD - Layout.BUTTON_WIDTH,
                card_height - Layout.CARD_PAD - 50,
                Layout.BUTTON_WIDTH,
                Layout.BUTTON_HEIGHT,
            )
        )
        self._record_button.setTitle_(Strings.RECORD)
        self._record_button.setBezelStyle_(NSBezelStyleRounded)
        self._record_button.setFont_(Fonts.body)
        self._record_button.setTarget_(self._actions)
        self._record_button.setAction_(b"recordShortcut:")
        self._record_button.setAutoresizingMask_(1)  # min-x flexible
        card.addSubview_(self._record_button)

        # The fn caveat sits under the card, so the card does not carry a hole
        # in the (usual) case where there is nothing to warn about.
        warning_height = 30.0
        self._hotkey_warning = _label("", Fonts.label_small, Colors.error, wraps=True)
        self._hotkey_warning.setFrame_(
            NSMakeRect(
                Layout.PAD + Layout.CARD_PAD,
                top - Spacing.XS - warning_height,
                inner_width - 2 * Layout.CARD_PAD,
                warning_height,
            )
        )
        self._hotkey_warning.setAutoresizingMask_(2 | 8)
        self._hotkey_warning.setHidden_(True)
        view.addSubview_(self._hotkey_warning)

        # --- API key card: an editable secure field that saves as you type.
        api_height = 112.0
        top -= Spacing.XS + warning_height + Spacing.S + api_height
        api_card = _card(NSMakeRect(Layout.PAD, top, inner_width, api_height))
        api_card.setAutoresizingMask_(2 | 8)
        view.addSubview_(api_card)

        api_title = _label(Strings.API_TITLE, Fonts.title, Colors.on_surface)
        api_title.setFrame_(
            NSMakeRect(
                Layout.CARD_PAD,
                api_height - Layout.CARD_PAD - 20,
                inner_width - 2 * Layout.CARD_PAD,
                20,
            )
        )
        api_card.addSubview_(api_title)

        self._api_field = NSSecureTextField.alloc().initWithFrame_(
            NSMakeRect(
                Layout.CARD_PAD,
                api_height - Layout.CARD_PAD - 20 - Spacing.XS - 24,
                inner_width - 2 * Layout.CARD_PAD,
                24,
            )
        )
        self._api_field.setFont_(Fonts.code)
        self._api_field.setPlaceholderString_(Strings.API_PLACEHOLDER)
        self._api_field.setStringValue_(self._api_key_initial)
        self._api_field.setDelegate_(self._actions)
        self._api_field.setAutoresizingMask_(2)  # width sizable
        api_card.addSubview_(self._api_field)

        self._api_dot = NSView.alloc().initWithFrame_(
            NSMakeRect(Layout.CARD_PAD, Layout.CARD_PAD + 2, Layout.DOT, Layout.DOT)
        )
        self._api_dot.setWantsLayer_(True)
        self._api_dot.layer().setCornerRadius_(Layout.DOT / 2.0)
        api_card.addSubview_(self._api_dot)

        self._api_label = _label("", Fonts.body, Colors.on_surface_variant)
        self._api_label.setFrame_(
            NSMakeRect(
                Layout.CARD_PAD + Layout.DOT + Spacing.XS,
                Layout.CARD_PAD - 3,
                inner_width - 2 * Layout.CARD_PAD - Layout.DOT - Spacing.XS,
                18,
            )
        )
        api_card.addSubview_(self._api_label)
        self.set_api_key_status(None)

        # --- Accessibility card: status only, never a prompt. The app cannot
        # listen for the hotkey or send ⌘V without it, so it says so here
        # and offers the exact System Settings pane.
        access_height = 96.0
        top -= Spacing.S + access_height
        access_card = _card(NSMakeRect(Layout.PAD, top, inner_width, access_height))
        access_card.setAutoresizingMask_(2 | 8)
        view.addSubview_(access_card)

        access_title = _label(Strings.ACCESS_TITLE, Fonts.title, Colors.on_surface)
        access_title.setFrame_(
            NSMakeRect(
                Layout.CARD_PAD,
                access_height - Layout.CARD_PAD - 20,
                inner_width - 2 * Layout.CARD_PAD,
                20,
            )
        )
        access_card.addSubview_(access_title)

        access_button_width = 190.0
        self._access_button = NSButton.alloc().initWithFrame_(
            NSMakeRect(
                inner_width - Layout.CARD_PAD - access_button_width,
                access_height - Layout.CARD_PAD - 22,
                access_button_width,
                Layout.BUTTON_HEIGHT,
            )
        )
        self._access_button.setTitle_(Strings.ACCESS_BUTTON)
        self._access_button.setBezelStyle_(NSBezelStyleRounded)
        self._access_button.setFont_(Fonts.body)
        self._access_button.setTarget_(self._actions)
        self._access_button.setAction_(b"openAccessibility:")
        self._access_button.setAutoresizingMask_(1)
        access_card.addSubview_(self._access_button)

        self._access_dot = NSView.alloc().initWithFrame_(
            NSMakeRect(Layout.CARD_PAD, Layout.CARD_PAD + 20, Layout.DOT, Layout.DOT)
        )
        self._access_dot.setWantsLayer_(True)
        self._access_dot.layer().setCornerRadius_(Layout.DOT / 2.0)
        access_card.addSubview_(self._access_dot)

        self._access_label = _label("", Fonts.body, Colors.on_surface_variant, wraps=True)
        self._access_label.setFrame_(
            NSMakeRect(
                Layout.CARD_PAD + Layout.DOT + Spacing.XS,
                Layout.CARD_PAD - 3,
                inner_width - 2 * Layout.CARD_PAD - Layout.DOT - Spacing.XS,
                40,
            )
        )
        access_card.addSubview_(self._access_label)
        self.set_accessibility_status(False)

        # --- Help text
        help_text = _label(Strings.HELP, Fonts.body, Colors.on_surface_variant, wraps=True)
        help_text.setFrame_(
            NSMakeRect(
                Layout.PAD + Layout.CARD_PAD,
                top - Spacing.M - 40,
                inner_width - 2 * Layout.CARD_PAD,
                40,
            )
        )
        help_text.setAutoresizingMask_(2 | 8)
        view.addSubview_(help_text)

        return view

    # -- History -----------------------------------------------------------

    def _build_history(self, size):
        width, height = size.width, size.height
        view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, width, height))
        view.setAutoresizingMask_(2 | 16)

        button_row = Layout.PAD + Layout.BUTTON_HEIGHT
        scroll = NSScrollView.alloc().initWithFrame_(
            NSMakeRect(
                Layout.PAD,
                button_row + Spacing.S,
                width - 2 * Layout.PAD,
                height - 2 * Layout.PAD - button_row,
            )
        )
        scroll.setHasVerticalScroller_(True)
        scroll.setBorderType_(1)  # NSLineBorder
        scroll.setAutohidesScrollers_(True)
        scroll.setAutoresizingMask_(2 | 16)
        scroll.setDrawsBackground_(False)
        view.addSubview_(scroll)

        table = NSTableView.alloc().initWithFrame_(scroll.bounds())
        table.setRowHeight_(Layout.ROW_HEIGHT)
        table.setUsesAlternatingRowBackgroundColors_(True)
        table.setGridStyleMask_(NSTableViewSolidHorizontalGridLineMask)
        table.setAllowsMultipleSelection_(False)
        table.setFocusRingType_(NSFocusRingTypeNone)
        table.setBackgroundColor_(NSColor.clearColor())

        time_column = NSTableColumn.alloc().initWithIdentifier_("time")
        time_column.setWidth_(Layout.TIME_COLUMN_WIDTH)
        time_column.headerCell().setStringValue_(Strings.TIME_COLUMN)
        table.addTableColumn_(time_column)

        text_column = NSTableColumn.alloc().initWithIdentifier_("text")
        text_column.setWidth_(width - 2 * Layout.PAD - Layout.TIME_COLUMN_WIDTH - Spacing.L)
        text_column.headerCell().setStringValue_(Strings.TEXT_COLUMN)
        table.addTableColumn_(text_column)

        table.setDataSource_(self._table_source)
        table.setDelegate_(self._table_source)
        table.setMenu_(self._build_context_menu())
        scroll.setDocumentView_(table)
        self._table = table

        self._empty_title = _label(
            Strings.EMPTY_TITLE, Fonts.title, Colors.on_surface, NSTextAlignmentCenter
        )
        self._empty_title.setFrame_(
            NSMakeRect(Layout.PAD, height / 2.0, width - 2 * Layout.PAD, 22)
        )
        self._empty_title.setAutoresizingMask_(2 | 8 | 32)
        view.addSubview_(self._empty_title)

        self._empty_body = _label(
            Strings.EMPTY_BODY, Fonts.body, Colors.on_surface_variant, NSTextAlignmentCenter
        )
        self._empty_body.setFrame_(
            NSMakeRect(Layout.PAD, height / 2.0 - 22, width - 2 * Layout.PAD, 20)
        )
        self._empty_body.setAutoresizingMask_(2 | 8 | 32)
        view.addSubview_(self._empty_body)

        self._buttons = []
        x = Layout.PAD
        for title, selector in (
            (Strings.COPY, b"copyRow:"),
            (Strings.PASTE, b"pasteRow:"),
            (Strings.DELETE, b"deleteRow:"),
        ):
            button = NSButton.alloc().initWithFrame_(
                NSMakeRect(x, Layout.PAD, 90, Layout.BUTTON_HEIGHT)
            )
            button.setTitle_(title)
            button.setBezelStyle_(NSBezelStyleRounded)
            button.setFont_(Fonts.body)
            button.setTarget_(self._actions)
            button.setAction_(selector)
            button.setAutoresizingMask_(8)  # pinned bottom-left
            view.addSubview_(button)
            self._buttons.append(button)
            x += 90 + Spacing.XS

        return view

    def _build_context_menu(self):
        menu = NSMenu.alloc().init()
        for title, selector in (
            (Strings.COPY, b"copyRow:"),
            (Strings.PASTE, b"pasteRow:"),
            (Strings.DELETE, b"deleteRow:"),
        ):
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, selector, "")
            item.setTarget_(self._actions)
            menu.addItem_(item)
        return menu

    # -- public API --------------------------------------------------------

    def show(self, section="general"):
        index = 1 if section == "history" else 0
        self._tabs.selectTabViewItemAtIndex_(index)
        if section == "history":
            self._reload_history()
        self._window.makeKeyAndOrderFront_(None)
        self._start_access_poll()

    def close(self):
        self._stop_access_poll()
        self._window.orderOut_(None)

    def window(self):
        return self._window

    def set_hotkey_display(self, display, spec=None):
        self._hotkey_display = display or ""
        self._hotkey_label.setStringValue_(self._hotkey_display or "—")
        self._update_hotkey_warning(spec)

    def set_api_key_status(self, source):
        """`source` is "settings", an env var name, or None."""
        if source == "settings":
            self._api_label.setStringValue_(Strings.API_FROM_SETTINGS)
            self._api_dot.layer().setBackgroundColor_(cg(Colors.success))
        elif source:
            self._api_label.setStringValue_(Strings.API_FROM_ENV % source)
            self._api_dot.layer().setBackgroundColor_(cg(Colors.success))
        else:
            self._api_label.setStringValue_(Strings.API_MISSING)
            self._api_dot.layer().setBackgroundColor_(cg(Colors.error))

    def api_key_edited(self, text):
        """Field delegate. Main thread."""
        if self._on_api_key_changed is not None:
            self._on_api_key_changed((text or "").strip())

    def set_accessibility_status(self, trusted):
        if trusted:
            self._access_label.setStringValue_(Strings.ACCESS_OK)
            self._access_dot.layer().setBackgroundColor_(cg(Colors.success))
        else:
            self._access_label.setStringValue_(Strings.ACCESS_MISSING)
            self._access_dot.layer().setBackgroundColor_(cg(Colors.error))
        self._access_button.setHidden_(bool(trusted))

    def open_accessibility_settings(self):
        NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(Strings.ACCESS_URL))

    def poll_accessibility(self):
        """Every 2 s while the window is open, so a grant shows up by itself."""
        if not self._window.isVisible():
            self._stop_access_poll()
            return
        if self._accessibility_trusted is not None:
            self.set_accessibility_status(bool(self._accessibility_trusted()))

    def _start_access_poll(self):
        self.poll_accessibility()
        if self._access_timer is None:
            self._access_timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
                2.0, self._actions, b"pollAccessibility:", None, True
            )

    def _stop_access_poll(self):
        if self._access_timer is not None:
            self._access_timer.invalidate()
            self._access_timer = None

    # -- hotkey capture ----------------------------------------------------

    def toggle_capture(self):
        if self._capturing:
            self._cancel_capture()
            return
        if self._begin_capture is None:
            return
        self._capturing = True
        self._record_button.setTitle_(Strings.RECORDING)
        self._tint_record_button(True)
        self._begin_capture(self._capture_callback)

    def _capture_callback(self, spec):
        """Called by the engine, possibly off the main thread."""
        AppHelper.callAfter(self._capture_finished, spec)

    def _capture_finished(self, spec):
        self._capturing = False
        self._record_button.setTitle_(Strings.RECORD)
        self._tint_record_button(False)
        if self._end_capture is not None:
            self._end_capture()
        if spec is None:  # Esc cancelled
            return
        self.set_hotkey_display(getattr(spec, "display", ""), spec)
        if self._on_hotkey_changed is not None:
            to_dict = getattr(spec, "to_dict", None)
            self._on_hotkey_changed(to_dict() if callable(to_dict) else spec)

    def _cancel_capture(self):
        self._capturing = False
        self._record_button.setTitle_(Strings.RECORD)
        self._tint_record_button(False)
        if self._end_capture is not None:
            self._end_capture()

    def _tint_record_button(self, active):
        self._record_button.setContentTintColor_(Colors.primary if active else None)

    def _update_hotkey_warning(self, spec):
        is_fn = (
            spec is not None
            and getattr(spec, "kind", "") == "modifier"
            and getattr(spec, "key_code", -1) == 63
        )
        self._hotkey_warning.setStringValue_(Strings.FN_WARNING if is_fn else "")
        self._hotkey_warning.setHidden_(not is_fn)

    # -- history -----------------------------------------------------------

    def _history_changed(self, *args):
        AppHelper.callAfter(self._reload_history)

    def _reload_history(self):
        if self._history is not None and hasattr(self._history, "all"):
            try:
                self.records = list(self._history.all())
            except Exception:
                self.records = []
        else:
            self.records = []
        empty = not self.records
        self._table.reloadData()
        self._empty_title.setHidden_(not empty)
        self._empty_body.setHidden_(not empty)
        self.update_buttons()

    def _selected_record(self):
        row = self._table.clickedRow() if self._table.clickedRow() >= 0 else self._table.selectedRow()
        if row < 0 or row >= len(self.records):
            return None
        return self.records[row]

    def update_buttons(self):
        enabled = self._table.selectedRow() >= 0
        for button in self._buttons:
            button.setEnabled_(enabled)

    def copy_selected(self):
        record = self._selected_record()
        if record is None:
            return
        pasteboard = NSPasteboard.generalPasteboard()
        pasteboard.clearContents()
        pasteboard.setString_forType_(getattr(record, "text", ""), NSPasteboardTypeString)

    def paste_selected(self):
        record = self._selected_record()
        if record is None or self._on_paste is None:
            return
        self._window.orderOut_(None)
        self._on_paste(getattr(record, "text", ""))

    def delete_selected(self):
        record = self._selected_record()
        if record is None:
            return
        if self._history is not None and hasattr(self._history, "delete"):
            self._history.delete(getattr(record, "id", None))
        self._reload_history()
