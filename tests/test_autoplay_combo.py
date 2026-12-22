"""The autoplay's combo counter: the skin's combo numbers, found by ComboPrefix, whole or not at all."""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from library import skin


def setUpModule() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    global _APP
    _APP = QApplication.instance() or QApplication([])


def _png(path: Path, w: int = 10, h: int = 20) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    image = QImage(w, h, QImage.Format_ARGB32)
    image.fill(QColor("white"))
    image.save(str(path))


class ComboFontTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = TemporaryDirectory()
        self.folder = Path(self._temp.name)

    def tearDown(self) -> None:
        self._temp.cleanup()

    def _font(self, prefix="combo", sub=""):
        for glyph in "0123456789":
            _png(self.folder / sub / f"{prefix}-{glyph}.png")

    def test_a_count_is_its_digits_at_the_overlap(self):
        self._font()
        (self.folder / "skin.ini").write_text("[Fonts]\nComboOverlap: 2\n")
        count = skin.TaikoSkin(self.folder).combo_count(12, 1.0)
        self.assertEqual((count.width(), count.height()), (2 * 10 - (2 + skin.COMBO_TIGHTEN), 20))

    def test_combo_prefix_may_name_a_subfolder(self):
        self._font("num", "Fonts")
        (self.folder / "skin.ini").write_text("[Fonts]\nComboPrefix: Fonts/num\n")
        self.assertEqual(skin.TaikoSkin(self.folder).combo_count(1, 1.0).width(), 10)

    def test_score_digits_are_preferred_and_the_combo_ones_are_the_fallback(self):
        """Owner, 2026-12-10: the combo is drawn in the skin's score font."""
        self._font("combo")
        self._font("score")
        _png(self.folder / "score-0.png", 7, 20)
        self.assertEqual(skin.TaikoSkin(self.folder).combo_count(0, 1.0).width(), 7)
        for glyph in "0123456789":
            (self.folder / f"score-{glyph}.png").unlink()
        self.assertEqual(skin.TaikoSkin(self.folder).combo_count(0, 1.0).width(), 10)

    def test_the_count_is_cropped_to_its_ink_so_centring_it_centres_it(self):
        for glyph in "0123456789":
            image = QImage(20, 20, QImage.Format_ARGB32)
            image.fill(QColor(0, 0, 0, 0))
            for x in range(6, 12):
                for y in range(4, 16):
                    image.setPixelColor(x, y, QColor("white"))
            image.save(str(self.folder / f"score-{glyph}.png"))
        count = skin.TaikoSkin(self.folder).combo_count(8, 1.0)
        self.assertEqual((count.width(), count.height()), (6, 12))

    def test_a_missing_digit_means_no_counter(self):
        self._font()
        (self.folder / "combo-7.png").unlink()
        self.assertIsNone(skin.TaikoSkin(self.folder).combo_count(1, 1.0))


if __name__ == "__main__":
    unittest.main()
