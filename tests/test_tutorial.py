"""The first-run tour (`ui/tutorial.py`).

What it promises: it opens by itself once and never again once closed, by
any route; it can be reopened from the header; while it is up nothing under
it reacts to a key or a click; every step points at a control that really
exists; and its card is never cut off, in English or Japanese.
"""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QEventLoop, QPoint, Qt, QTimer
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from ui import gui
from ui.tutorial import TUTORIAL_SEEN_KEY, TutorialOverlay, default_steps
from tests.test_gimmick_editor import _delete_window

_APP: QApplication | None = None


def setUpModule() -> None:
    global _APP
    _APP = QApplication.instance() or QApplication([])


def _wait(ms: int = 0) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class TutorialTests(unittest.TestCase):
    def setUp(self) -> None:
        self.window = gui.MainWindow()
        self.addCleanup(_delete_window, self.window)
        self.addCleanup(self.window.close)
        self.window.settings.set_value(TUTORIAL_SEEN_KEY, False)
        self.window.resize(1400, 860)
        self.window.show()
        _wait(50)

    def _tour(self) -> TutorialOverlay:
        tour = self.window._tutorial
        self.assertIsNotNone(tour, "the tour is not up")
        return tour

    def _key(self, key: int) -> None:
        target = QApplication.focusWidget() or self.window
        for kind in (QEvent.ShortcutOverride, QEvent.KeyPress):
            QApplication.sendEvent(target, QKeyEvent(kind, key, Qt.NoModifier))

    # -- once, and only once ---------------------------------------------------

    def test_building_the_window_does_not_start_it(self):
        """main() starts it after the first-run prompts; a window made by a
        test or a tool must not come up covered."""
        self.assertIsNone(self.window._tutorial)

    def test_it_opens_by_itself_the_first_time(self):
        self.window.maybe_show_tutorial()
        self.assertTrue(self._tour().isVisible())

    def test_skipping_it_means_it_never_opens_by_itself_again(self):
        self.window.maybe_show_tutorial()
        self._tour().skip_button.click()
        self.assertIsNone(self.window._tutorial)
        self.assertTrue(self.window.settings.bool_value(TUTORIAL_SEEN_KEY, False))
        self.window.maybe_show_tutorial()
        self.assertIsNone(self.window._tutorial)

    def test_escape_and_done_count_as_seen_too(self):
        self.window.maybe_show_tutorial()
        self._key(Qt.Key_Escape)
        self.assertIsNone(self.window._tutorial)
        self.assertTrue(self.window.settings.bool_value(TUTORIAL_SEEN_KEY, False))

        self.window.settings.set_value(TUTORIAL_SEEN_KEY, False)
        self.window.show_tutorial()
        tour = self._tour()
        for _ in range(len(tour.steps)):
            tour.next_button.click()
        self.assertIsNone(self.window._tutorial)
        self.assertTrue(self.window.settings.bool_value(TUTORIAL_SEEN_KEY, False))

    def test_the_header_button_reopens_it_and_never_twice(self):
        self.window.settings.set_value(TUTORIAL_SEEN_KEY, True)
        self.window.tutorial_button.click()
        first = self._tour()
        self.window.tutorial_button.click()
        self.assertIs(self.window._tutorial, first)
        self.assertEqual(
            [child for child in self.window.findChildren(TutorialOverlay) if child.isVisible()],
            [first],
        )

    def test_it_never_leaves_the_page_it_was_opened_on(self):
        """Leaving the Editor for Songs closes the open chart."""
        with patch.object(self.window, "_switch_page") as switch:
            self.window.show_tutorial()
        switch.assert_not_called()

    # -- nothing underneath reacts -----------------------------------------------

    def test_keys_drive_the_tour_and_reach_nothing_else(self):
        self.window.show_tutorial()
        tour = self._tour()
        with patch.object(self.window, "toggle_playback") as toggle:
            self._key(Qt.Key_Space)   # Next, not Play
            self._key(Qt.Key_Z)       # swallowed, not "seek to the first note"
        toggle.assert_not_called()
        self.assertEqual(tour.index, 1)
        self._key(Qt.Key_Right)
        self.assertEqual(tour.index, 2)
        self._key(Qt.Key_Left)
        self.assertEqual(tour.index, 1)
        self.assertEqual(self.window._library.library_search.text(), "")

    def test_it_covers_the_whole_window(self):
        self.window.show_tutorial()
        tour = self._tour()
        self.assertEqual(tour.geometry(), self.window.rect())
        self.window.resize(1100, 700)
        _wait(20)
        self.assertEqual(tour.geometry(), self.window.rect())
        # Whatever is under the pointer anywhere is the tour, never the window.
        for point in (QPoint(5, 5), self.window.rect().center(), QPoint(self.window.width() - 5, 5)):
            hit = self.window.childAt(point)
            self.assertTrue(hit is tour or tour.isAncestorOf(hit), f"{point} reaches {hit}")

    # -- every step makes sense ------------------------------------------------

    def test_every_step_points_at_a_control_that_exists(self):
        steps = default_steps(self.window)
        self.assertGreaterEqual(len(steps), 5)
        for step in steps:
            self.assertTrue(step.title.strip())
            self.assertTrue(step.body.strip())
            for widget in step.targets():
                self.assertIsNotNone(widget, step.title)

    def test_on_songs_each_step_with_a_target_highlights_it_and_the_card_fits(self):
        self.window.show_tutorial()
        tour = self._tour()
        window_rect = self.window.rect()
        for index, step in enumerate(tour.steps):
            with self.subTest(step=step.title):
                self.assertEqual(tour.index, index)
                target = tour.target_rect()
                if any(widget is not None for widget in step.targets()):
                    self.assertFalse(target.isEmpty(), "a Songs-page control should be on screen")
                card = tour.card.geometry()
                self.assertTrue(window_rect.contains(card), f"{card} outside {window_rect}")
                # Not cut off: as tall as its own wrapped text needs.
                needed = tour.card.layout().totalHeightForWidth(card.width())
                self.assertGreaterEqual(card.height(), needed)
                if not target.isEmpty():
                    self.assertFalse(card.intersects(target), "the card covers what it explains")
                tour.next()

    def test_a_target_on_another_page_centres_the_step_instead(self):
        self.window._show_page(gui.PAGE_MISC)
        _wait(20)
        self.window.show_tutorial()
        tour = self._tour()
        tour.next()  # "Find a song": the search box is on the Songs page
        self.assertTrue(tour.target_rect().isEmpty())
        card = tour.card.geometry()
        self.assertLess(abs(card.center().x() - self.window.rect().center().x()), 3)


if __name__ == "__main__":
    unittest.main()
