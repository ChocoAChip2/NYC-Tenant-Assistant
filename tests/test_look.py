"""The "Bolder" look chosen Dec 31 2026: readable sizes, visible outlines, one bar."""

import re
import unittest
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
# Letters inside a logo, an avatar or a mark, not text to read.
MARKS = re.compile(r"brand-mark|user-avatar|warn-icon|chevron|pw-mark|#send-btn")


def _rules(source):
    for css in re.findall(r"<style>(.*?)</style>", source, re.S):
        for selector, body in re.findall(r"([^{};]+)\{([^{}]*)\}", css):
            yield " ".join(selector.split()), body


def _luminance(hex_color):
    parts = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = [p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4 for p in parts]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


class LookTests(unittest.TestCase):
    def test_nothing_to_read_is_smaller_than_13px_and_inputs_are_16px(self):
        for path in TEMPLATES.glob("*.html"):
            for selector, body in _rules(path.read_text()):
                size = re.search(r"font-size: ?([\d.]+)px", body)
                if not size or MARKS.search(selector):
                    continue
                with self.subTest(template=path.name, selector=selector):
                    self.assertGreaterEqual(float(size[1]), 13)
                    if re.search(r"(^|[ ,])(input|select|textarea)(\b|\[)", selector) and "label" not in selector:
                        self.assertGreaterEqual(float(size[1]), 16)

    def test_outlines_and_the_bar_have_enough_contrast(self):
        for path in TEMPLATES.glob("*.html"):
            for selector, body in _rules(path.read_text()):
                if "--field:" not in body:
                    continue
                tokens = dict(re.findall(r"(--[\w-]+): (#[0-9a-f]{6})", body))
                with self.subTest(template=path.name, selector=selector):
                    self.assertIn(tokens["--bg"], ("#ffffff", "#000000"))
                    self.assertGreaterEqual(contrast(tokens["--field"], tokens["--surface"]), 3)
                    self.assertGreaterEqual(contrast(tokens["--muted"], tokens["--soft"]), 4.5)
        self.assertGreaterEqual(contrast("#ffffff", "#12324d"), 7)

    def test_the_bar_is_the_same_colour_on_every_page(self):
        self.assertIn("background: #12324d; color: #ffffff;", (TEMPLATES / "_header.html").read_text())
        header = next(body for selector, body in _rules((TEMPLATES / "chat.html").read_text()) if selector == "header")
        self.assertIn("background: #12324d", header)

    def test_the_send_button_is_44px(self):
        body = next(body for selector, body in _rules((TEMPLATES / "chat.html").read_text())
                    if selector == ":is(#send-btn, #stop-btn, #welcome-send)")
        self.assertIn("width: 44px", body)
        self.assertIn("height: 44px", body)


if __name__ == "__main__":
    unittest.main()
