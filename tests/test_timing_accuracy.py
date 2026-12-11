"""How far the drawn playhead sits from the music, in milliseconds, at every
playback speed.

A deterministic simulation of the whole path from the audio engine to the
screen, with the wall clock under the test's control:

* the engine reads the song position every PUMP_INTERVAL_MS, exactly (this
  is the part a real device can blur, and nothing here can measure that);
* each report reaches the GUI thread after a delivery delay -- usually a
  fraction of a millisecond, sometimes several while a paint or a layout pass
  holds the thread, as `tools/` measured on a real run;
* the window renders at 144Hz and draws `_predicted_audio_position()`.

The error is the drawn position minus where the music truly is at that
instant, in song milliseconds. Before reports carried the time they were read
the delivery delay went straight into the playhead, multiplied by the rate.
"""
from __future__ import annotations

import os
import random
import tempfile
import unittest
from pathlib import Path
from statistics import mean

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from audio.audio_engine import PUMP_INTERVAL_MS
from ui import gui
from tests.osu_fixtures import write_fixture
from tests.test_gimmick_editor import _delete_window

_APP: QApplication | None = None

RATES = (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0)
FRAME_MS = 1000.0 / 144.0
SIMULATED_MS = 4000.0
WARMUP_MS = 500.0


def setUpModule() -> None:
    global _APP
    _APP = QApplication.instance() or QApplication([])


class _Wall:
    def __init__(self) -> None:
        self.now_ns = 0


class _Clock:
    """QElapsedTimer on the simulated wall clock."""

    def __init__(self, wall: _Wall) -> None:
        self.wall = wall
        self.started_ns = wall.now_ns

    def start(self) -> None:
        self.started_ns = self.wall.now_ns

    restart = start

    def nsecsElapsed(self) -> int:
        return self.wall.now_ns - self.started_ns

    def elapsed(self) -> int:
        return self.nsecsElapsed() // 1_000_000


def delivery_delays(seed: int):
    """Mostly sub-millisecond, now and then a few ms, rarely a long paint:
    roughly the shape measured from engine read to GUI receipt."""
    rng = random.Random(seed)
    while True:
        roll = rng.random()
        if roll < 0.80:
            yield rng.uniform(0.05, 0.4)
        elif roll < 0.97:
            yield rng.uniform(1.0, 5.0)
        else:
            yield rng.uniform(6.0, 12.0)


class TimingAccuracyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        directory = Path(self._temp.name)
        (directory / "audio.mp3").write_bytes(b"\x00")
        path = write_fixture(directory, "full_v14")
        self.window = gui.MainWindow()
        self.addCleanup(_delete_window, self.window)
        self.addCleanup(self.window.close)
        self.window.show()
        self.window._load_map_path(path, refresh_difficulties=True)

    def _simulate(self, rate: float, use_report_age: bool, seed: int = 7) -> list[float]:
        window = self.window
        wall = _Wall()
        window.audio_anchor_clock = _Clock(wall)
        window._source_report_clock = _Clock(wall)
        window.gameplay_frame_clock = _Clock(wall)
        window._seek_hold_until_ns = 0
        window._awaiting_rate_report = False
        player = window.player
        player.playbackState = lambda: gui.QMediaPlayer.PlayingState
        player.playbackRate = lambda: rate
        player.is_starved = lambda: False

        start = 10_000.0
        delivering = {}

        def report_age_ms(position):
            return delivering.get("age", 0.0) if use_report_age and position == delivering.get("position") else 0.0

        player.report_age_ms = report_age_ms
        window.latest_audio_position = start
        window.audio_anchor_position = start
        window._last_predicted_position = start
        window._restart_source_clock()

        def true_position(at_ms: float) -> float:
            return start + at_ms * rate

        # (deliver_at_ms, read_at_ms, position), in the order they land.
        reports = []
        delays = delivery_delays(seed)
        read_at = 0.0
        last_delivery = 0.0
        while read_at < SIMULATED_MS:
            read_at += PUMP_INTERVAL_MS
            # A queue delivers in order: a report cannot overtake the one
            # held up in front of it.
            deliver_at = max(read_at + next(delays), last_delivery)
            last_delivery = deliver_at
            reports.append((deliver_at, read_at, true_position(read_at)))

        errors = []
        frame_at = 0.0
        next_report = 0
        while frame_at < SIMULATED_MS:
            frame_at += FRAME_MS
            while next_report < len(reports) and reports[next_report][0] <= frame_at:
                deliver_at, read_at_ms, position = reports[next_report]
                wall.now_ns = int(deliver_at * 1_000_000)
                delivering.update(position=position, age=deliver_at - read_at_ms)
                window._player_position_changed(position)
                next_report += 1
            wall.now_ns = int(frame_at * 1_000_000)
            window._advance_interpolated_clock(FRAME_MS)
            drawn = window._predicted_audio_position()
            if frame_at >= WARMUP_MS:
                errors.append(drawn - true_position(frame_at))
        return errors

    def test_the_playhead_tracks_the_music_at_every_speed(self):
        for rate in RATES:
            with self.subTest(rate=rate):
                errors = [abs(e) for e in self._simulate(rate, use_report_age=True)]
                # Reads are exact here, so anything left is the clock's own:
                # under a hundredth of a millisecond on every frame.
                self.assertLess(mean(errors), 0.01, f"mean error at {rate}x")
                self.assertLess(max(errors), 0.01, f"worst frame at {rate}x")

    def test_report_age_is_what_closes_the_gap(self):
        """Without the read time the same delays leave the playhead behind,
        more the faster the song runs."""
        for rate in (1.0, 2.0):
            with self.subTest(rate=rate):
                aged = mean(abs(e) for e in self._simulate(rate, use_report_age=True))
                unaged = mean(abs(e) for e in self._simulate(rate, use_report_age=False))
                # Measured: 0.63ms behind on average at 1x, 1.26ms at 2x
                # (worst frame 1.5ms and 3.1ms), against ~0 with the age.
                self.assertGreater(unaged, 0.5 * rate)
                self.assertLess(aged, 0.01)

    def test_a_position_that_is_not_the_report_being_delivered_is_not_aged(self):
        player = self.window.player
        player._on_position(1234.0, 0.0)  # read "long ago"
        self.assertEqual(player.report_age_ms(999.0), 0.0)
        self.assertEqual(player.report_age_ms(1234.0), 0.0, "older than any delivery delay")


if __name__ == "__main__":
    unittest.main()
