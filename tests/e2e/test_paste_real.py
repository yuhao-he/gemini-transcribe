"""Insertion, for real: ⌘V is pressed and the result is read back out of a text box.

`test_full_flow.py` checks the same thing at the end of a whole dictation, but
that test also needs Screen Recording. This one needs only Accessibility (to
post the ⌘V), so the question "does the transcript actually land in the input
box?" has an answer of its own.

The text box is an `NSTextView` in a window of the test process, made key and
frontmost, so the keystroke cannot reach whatever else is open.
"""

from __future__ import annotations

from transcribe import paste as paste_module
from transcribe.paste import PasteInserter

from .conftest import pump, wait_for_the_users_clipboard, wait_until


def _png(path, rgb):
    """A small real PNG, so the text view has an image to attach."""
    from AppKit import NSBitmapImageFileTypePNG, NSBitmapImageRep, NSColor, NSDeviceRGBColorSpace

    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, 24, 16, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0
    )
    colour = NSColor.colorWithDeviceRed_green_blue_alpha_(*rgb, 1.0)
    for x in range(24):
        for y in range(16):
            rep.setColor_atX_y_(colour, x, y)
    data = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
    data.writeToFile_atomically_(str(path), True)
    return path


def test_the_transcript_lands_in_the_focused_text_box(target, clipboard):
    text = "Um, so click the blue button, then open the settings page."
    assert PasteInserter().paste(text)
    wait_until(lambda: target.text() == text, 5.0, "the transcript in the text box")

    # ...and the user's clipboard comes back afterwards.
    wait_for_the_users_clipboard(clipboard)
    assert target.text() == text, "restoring the clipboard must not touch the box"


def test_two_transcripts_landing_together_both_arrive_in_order(target, clipboard):
    """Pasted back to back, the second would replace the first before it is read."""
    inserter = PasteInserter()
    assert inserter.paste("The first one. ")
    assert inserter.paste("The second one.")
    wait_until(
        lambda: target.text() == "The first one. The second one.",
        5.0,
        "both transcripts in the text box",
    )
    wait_for_the_users_clipboard(clipboard)


def test_text_then_captures_land_as_attachments(target, clipboard, tmp_path):
    shot = _png(tmp_path / "Screenshot 1.png", (1.0, 0.0, 1.0))
    second = _png(tmp_path / "Screenshot 2.png", (0.0, 0.6, 1.0))
    text = "Here is what I mean."

    assert PasteInserter().paste(text, [shot, second])
    wait_until(lambda: target.text().startswith(text), 5.0, "the transcript in the text box")
    wait_until(
        lambda: target.attachment_count() == 2,
        paste_module.PASTE_GAP + 5.0,
        "both captures attached after the text",
    )
    # Order matters: the words first, the files after them.
    body = target.text()
    assert body.index(text) < body.index("\ufffc"), body
    wait_for_the_users_clipboard(clipboard)
    pump(0.2)
    assert target.attachment_count() == 2
