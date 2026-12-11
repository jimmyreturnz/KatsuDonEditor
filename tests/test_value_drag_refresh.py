"""What a green line's SV drag and a volume drag refresh, and what they skip.

These drags run `_edit_sv_point` / `_edit_volume_point` / `_rewrite_curve`
(a picked curve's handle) once per mouse-move pixel. They change SV multipliers
or a volume and nothing else, so two pieces of the general timing-edit refresh are skipped for them:

* the timing overview bars, which draw kiai, bookmarks and where each line
  sits -- never its SV or its volume (on a 10,000-line map this was the
  largest share of every drag step);
* while paused, the hitsound schedule, which is sent once the drag settles
  rather than on every pixel. Pressing Play sends it first.

Everything else still has to happen: the SV view shows the new value, an edit
that *does* move a line still rebuilds the bars, and the samples play the
edited volume.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from ui import gui
from tests.osu_fixtures import write_fixture
from tests.test_gimmick_editor import _delete_window

_APP: QApplication | None = None


def setUpModule() -> None:
    global _APP
    _APP = QApplication.instance() or QApplication([])


class ValueDragRefreshTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        directory = Path(self._temp.name)
        (directory / "audio.mp3").write_bytes(b"\x00")
        self.path = write_fixture(directory, "full_v14")
        self.window = gui.MainWindow()
        self.addCleanup(_delete_window, self.window)
        self.addCleanup(self.window.close)
        self.window.show()
        self.window._load_map_path(self.path, refresh_difficulties=True)
        self.state = self.window.state
        self.sent: list = []
        engine = self.window.hitsounds._player
        original = engine.set_hitsound_schedule

        def record(times, keys, volumes):
            self.sent.append((list(times), list(keys), list(volumes)))
            return original(times, keys, volumes)

        patcher = patch.object(engine, "set_hitsound_schedule", side_effect=record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _green(self):
        return next(p for p in self.state.document.timing_points if not p.uninherited)

    def _red(self):
        return next(p for p in self.state.document.timing_points if p.uninherited)

    def _bar_reloads(self):
        calls = []
        original = self.window._reload_timing_bars

        def counted(state, force=False):
            calls.append(state)
            return original(state, force)

        patcher = patch.object(self.window, "_reload_timing_bars", side_effect=counted)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def _wait(self, ms: int) -> None:
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def test_an_sv_drag_does_not_rebuild_the_timing_bars(self):
        calls = self._bar_reloads()
        point = self._green()
        before = point.sv_multiplier
        self.window._edit_sv_point(self.path, point.uid, before * 2)
        self.assertAlmostEqual(point.sv_multiplier, before * 2, places=6)
        self.assertEqual(calls, [])

    def test_a_volume_drag_does_not_rebuild_the_timing_bars(self):
        calls = self._bar_reloads()
        point = self._red()
        self.window._edit_volume_point(self.path, point.uid, 35)
        self.assertEqual(point.volume, 35)
        self.assertEqual(calls, [])

    def test_a_curve_drag_does_not_rebuild_the_timing_bars(self):
        calls = self._bar_reloads()
        point = self._green()
        before = point.sv_multiplier
        self.sent.clear()
        for factor in (1.5, 1.75, 2.0):
            self.window._rewrite_curve(self.path, [(point.uid, round(before * factor, 4))])
        self.assertAlmostEqual(point.sv_multiplier, round(before * 2.0, 4), places=6)
        self.assertEqual(calls, [])
        self.assertEqual(self.sent, [], "sent on every pixel of a paused curve drag")
        self._wait(gui.MainWindow.HITSOUND_RESCHEDULE_DELAY_MS + 150)
        self.assertEqual(len(self.sent), 1)

    def test_an_edit_that_moves_a_line_still_rebuilds_them(self):
        calls = self._bar_reloads()
        self.window._refresh_difficulty_sv_views(self.path)
        self.assertEqual(calls, [self.state])

    def test_the_sv_view_shows_the_dragged_value_at_once(self):
        point = self._green()
        before = point.sv_multiplier
        self.window._edit_sv_point(self.path, point.uid, before * 2)
        views = [
            frame.sv_view for frame in self.window._editor_views
            if getattr(frame, "sv_view", None) is not None
            and getattr(frame, "difficulty_path", None) == self.path
        ]
        checked = 0
        for view in views:
            series = dict(view.sv_series()) if not view.volume_mode else {}
            if point.time in series:
                self.assertAlmostEqual(series[point.time], before * 2, places=6)
                checked += 1
        self.assertGreater(checked, 0, "no SV view showed the dragged line")

    def test_a_paused_drag_sends_the_schedule_once_after_it_settles(self):
        point = self._red()
        self.sent.clear()
        for volume in (40, 45, 50, 55, 60):
            self.window._edit_volume_point(self.path, point.uid, volume)
        self.assertEqual(self.sent, [], "sent on every pixel of a paused drag")
        self._wait(gui.MainWindow.HITSOUND_RESCHEDULE_DELAY_MS + 150)
        self.assertEqual(len(self.sent), 1)
        self.assertIn(0.6, self.sent[0][2])
        self.assertNotIn(0.4, self.sent[0][2])

    def test_play_sends_a_pending_schedule_before_the_first_sample(self):
        point = self._red()
        self.sent.clear()
        self.window._edit_volume_point(self.path, point.uid, 25)
        self.assertEqual(self.sent, [])
        order = []
        with patch.object(self.window.player, "play", side_effect=lambda: order.append(("play", len(self.sent)))):
            self.window.toggle_playback()
        self.assertEqual(order, [("play", 1)], "the schedule has to reach the engine before play()")
        self.assertIn(0.25, self.sent[0][2])
        # Nothing left for the timer to send twice.
        self._wait(gui.MainWindow.HITSOUND_RESCHEDULE_DELAY_MS + 150)
        self.assertEqual(len(self.sent), 1)

    def test_while_playing_every_edit_is_heard_at_once(self):
        point = self._red()
        self.sent.clear()
        with patch.object(self.window, "_is_playing", return_value=True):
            self.window._edit_volume_point(self.path, point.uid, 70)
        self.assertEqual(len(self.sent), 1)
        self.assertIn(0.7, self.sent[0][2])


if __name__ == "__main__":
    unittest.main()


class RimRidesThePlaybackFramesTests(unittest.TestCase):
    """The focused view's rim ticks inside the render loop while playing."""

    def test_playing_hands_the_rim_to_the_render_loop(self):
        from ui.motion import RimClock
        window = gui.MainWindow()
        self.addCleanup(_delete_window, window)
        self.addCleanup(window.close)
        clock = RimClock.shared()
        window._set_views_playing(True)
        self.assertTrue(clock._driven)
        window._set_views_playing(False)
        self.assertFalse(clock._driven)

    def test_closing_mid_song_gives_the_rim_its_timer_back(self):
        from ui.motion import RimClock
        window = gui.MainWindow()
        self.addCleanup(_delete_window, window)
        window._set_views_playing(True)
        window.close()
        self.assertFalse(RimClock.shared()._driven)
