"""Bookmarks from the timing bar's bookmark toolbar and Ctrl+B / Ctrl+Shift+B (owner, 2026-11-04)."""
from __future__ import annotations

import unittest

from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from ui.chart_views import editor_timeline_metadata
from tests.test_editing_ux_round3 import WindowTestCase


def setUpModule() -> None:
    QApplication.instance() or QApplication([])


class BookmarkTests(WindowTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.bar = self.window.timing_bar
        self.bar.set_duration(100000)
        QApplication.processEvents()

    def _bookmarks(self):
        return editor_timeline_metadata(self.state.document)[0]

    def _x(self, ms: float) -> int:
        return round(ms / self.bar.duration_ms * self.bar.width())

    def _click(self, x: int, y: int) -> None:
        QTest.mouseMove(self.bar, QPoint(x, y))
        QTest.mouseClick(self.bar, Qt.LeftButton, Qt.NoModifier, QPoint(x, y))

    def _button(self, index: int):
        """The strip's own buttons beside the bar, not a floating row."""
        from PySide6.QtWidgets import QPushButton
        group = self.window._bookmark_group(self.bar)
        self._groups = getattr(self, "_groups", []) + [group]
        return group.findChildren(QPushButton)[index]

    def test_the_buttons_sit_in_the_strip_beside_the_bar_with_the_mods_below_by_the_speeds(self):
        """Owner, 2026-12-10: the floating row was never right. Bookmarks sit
        where the mods were, and the mods moved down by the playback speeds."""
        from PySide6.QtWidgets import QPushButton
        self.window.resize(1600, 900); self.window.show(); QApplication.processEvents()
        strip_row = self.bar.parentWidget()
        self.assertTrue(any(b.text() == "+" for b in strip_row.findChildren(QPushButton)),
                        "bookmark buttons are in the bar's own row")
        mods = self.window._mod_buttons[0]["HD"]
        self.assertFalse(strip_row.isAncestorOf(mods), "mods are not in the strip")
        self.assertTrue(self.window.editor_status_box.isAncestorOf(mods), "they are with the speeds")

    def test_plus_adds_at_the_playhead_snapped_and_undo_takes_it_away(self):
        before = self._bookmarks()
        self.window.timeline.current_time = 37700.0
        self._button(0).click()
        expected = self.window._snap_bookmark_ms(37700.0)
        self.assertEqual(self._bookmarks(), sorted({*before, expected}))
        self.assertIn(expected, self.bar.bookmarks, "the bar shows it at once")
        self.window.undo()
        self.assertEqual(self._bookmarks(), before)

    def test_reset_removes_every_bookmark(self):
        self.window._set_bookmarks(self.state, [1000, 50000])
        self._button(4).click()
        self.assertEqual(self._bookmarks(), [])
        self.assertFalse(any(line.startswith("Bookmarks:") for line in self.state.document.lines),
                         "no empty Bookmarks: line, as osu! writes none")

    def test_previous_and_next_seek_to_the_neighbouring_bookmarks(self):
        self.window._set_bookmarks(self.state, [1000, 5000, 9000])
        seeks = []
        self.bar.seek_requested.connect(seeks.append)
        self.bar.set_time(5000)
        self._button(2).click()
        self.bar.set_time(5000)
        self._button(3).click()
        self.assertEqual(seeks, [1000, 9000])

    def test_a_click_on_the_bar_still_seeks(self):
        before = self._bookmarks()
        seeks = []
        self.bar.seek_requested.connect(seeks.append)
        self._click(self._x(30000), 14)
        self.assertEqual(self._bookmarks(), before)
        self.assertTrue(seeks)

    def test_ctrl_shift_b_removes_the_nearest_on_either_side(self):
        self.window._set_bookmarks(self.state, [1000, 5000, 9000])
        self.window.timeline.current_time = 6000.0
        self.window._bookmark_at_playhead(False)
        self.assertEqual(self._bookmarks(), [1000, 9000])
        self.window.timeline.current_time = 8000.0
        self.window._bookmark_at_playhead(False)
        self.assertEqual(self._bookmarks(), [1000])

    def test_ctrl_b_adds_at_the_playhead_snapped(self):
        self.window._set_bookmarks(self.state, [])
        self.window.timeline.current_time = 1234.5
        self.window._bookmark_at_playhead(True)
        self.assertEqual(self._bookmarks(), [self.window._snap_bookmark_ms(1234.5)])


if __name__ == "__main__":
    unittest.main()
