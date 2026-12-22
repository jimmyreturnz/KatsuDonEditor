"""The gameplay preview: osu!taiko's playfield, notes and autoplay drawn the way the ruleset draws them."""
from __future__ import annotations
import math
from bisect import bisect_left, bisect_right
from PySide6.QtCore import QVariantAnimation, QPointF, QRect, QRectF, Qt, QEasingCurve, Signal
from PySide6.QtGui import QBrush, QColor, QImage, QPainter, QPainterPath, QPen, QPixmap, QRadialGradient
from PySide6.QtWidgets import QApplication, QWidget
from ui.smooth_scroll import reduced_motion
from library.skin import COMBO_SCALE, TaikoSkin

COMBO_SHRINK = 0.7  # owner, 2026-12-22: the autoplay combo read too big
from ui import theme
from osu_io.timing import (
    TimingPoint,
    active_uninherited_at,
    kiai_spans,
    sorted_by_time,
    sv_at,
    uninherited_points,
)
from chart import autoplay
from chart.stable_window import net_int, unhittable_circles
from chart.time_axis import KIAI_OPEN_END_MS, TimeAxisMixin, wheel_seek_time
from ui.common import (
    is_blank,
    DON_COLOR,
    DRUMROLL_COLOR,
    tick_tint,
    GAMEPLAY_MAX_ASPECT,
    GAMEPLAY_MIN_HEIGHT,
    KAT_COLOR,
    PLAYFIELD_UNIT,
    SCROLL_MODS,
    SLIDER_MULTIPLIER_ASSUMED,
    STABLE_UNIT_PER_PLAYFIELD,
    TAIKO_STRONG_SCALE,
    draw_note_sprite,
    draw_pixmap_subpixel,
    draw_stretched,
    drumroll_tick_times,
    spans_circles,
    duration_for_slider_length,
    most_common_beat_length,
    osu_screen_height_for,
    spinner_pixmap,
    paint_view_ground,
)


KIAI_PULSE_COLOR = DRUMROLL_COLOR


KIAI_PULSE_ALPHA = round(0.3 * 255)
KIAI_LOOKAHEAD_MS = 5.0


PLAYFIELD_PULSE_ALPHA = 8


KIAI_GLOW_STRENGTH = 0.5
FAKE_SLIDER_FREEZE_LENGTH = 200.0


def fake_slider_freeze(time_ms: float, ahead_ms: float, length: float, now_ms: float) -> float:
    """How long a fake slider at `time_ms`, its cap `ahead_ms` ahead of its
    head and `length` long as written (x spans), has stood still at `now_ms`:
    it scrolls on after its cap lands for FAKE_SLIDER_FREEZE_LENGTH more of
    slider length, then stops.

    Never before its own time: until then stable has it on its ordinary
    approach to the drum (its first movement transform runs to its time). The
    owner measured -100 and -200, which stop at or after it; a -800 stopped
    6.7s early and stood off screen, so mekurume [eclosion] 1:55.518 never
    appeared (owner, 2026-10-30)."""
    moving = ahead_ms / max(1e-9, length) * FAKE_SLIDER_FREEZE_LENGTH
    return max(0.0, now_ms - max(time_ms, time_ms - ahead_ms + moving))
SPINNER_PREEMPT_CAP_MS = 5000
POP_UP_PER_LENGTH = 95.0 / 30.0 / 1560.0
POP_UP_FROM_LENGTH = 215.0
POP_UP_FADE_MS = 666.0
POP_UP_LAYER = 128


def stable_preempt(first_velocity: float, cap: float = SPINNER_PREEMPT_CAP_MS) -> int:
    """Stable's taiko PreEmpt, in ms: the time 1000 osu!px takes at the map's
    *first* timing point (`first_velocity`, osu!px per ms), once for the whole
    map, capped at SPINNER_PREEMPT_CAP_MS. An object's own (at its own
    velocity) is the same formula with no cap."""
    if first_velocity <= 0:
        return SPINNER_PREEMPT_CAP_MS
    return int(min(cap, 1000.0 / first_velocity))


def roll_fade(end_ms: float, preempt_ms: int, now_ms: float) -> float:
    """A drumroll's body, cap and ticks, real or fake: linearly out over
    two thirds of the map's PreEmpt from its end, as stable's SliderTaiko
    fades them (osu!.exe, 2026-10-30). A fake slider's end is when its cap
    lands.

    The same code also fades them *in* over the PreEmpt up to their time,
    which would have them half transparent coming on screen; the owner's
    stable checks say they arrive opaque, so that is left out.
    # ponytail: the fade-in is unexplained; settle it in stable if a roll
    # ever looks too solid entering.
    """
    if now_ms <= end_ms:
        return 1.0
    out_ms = int(preempt_ms * 2.0 / 3.0)
    return 0.0 if out_ms <= 0 else max(0.0, 1.0 - (now_ms - end_ms) / out_ms)


def fake_roll_fade(start_ms: float, lands_ms: float, preempt_ms: int, now_ms: float) -> float:
    """A fake slider's track and cap: stable's two fades on them, in over
    [start - PreEmpt, start] and out over [lands, lands + 2/3 PreEmpt],
    evaluated as stable's sprite update does (osu!.exe, 2026-10-30): the
    first active fade in (start, end) order sets the alpha, a finished one
    holds its last value, and the sprite is gone before the first starts and
    after the last ends.

    That is what keeps a long one: a -800 lands seconds before its time, its
    fade-out is long over, and the fade-in then brings the track on as it
    approaches, opaque on arrival (owner: mekurume [eclosion] 1:55.518 went
    missing when this was `roll_fade` from the landing alone). On a short
    one the fade-out is still running past its time and takes it away."""
    fades = sorted([
        (start_ms - preempt_ms, start_ms, 0.0, 1.0),
        (lands_ms, lands_ms + int(preempt_ms * 2.0 / 3.0), 1.0, 0.0),
    ])
    if now_ms < fades[0][0] or now_ms > max(fade[1] for fade in fades):
        return 0.0
    for begin, end, start_alpha, end_alpha in fades:
        if begin <= now_ms <= end:
            progress = (now_ms - begin) / (end - begin) if end > begin else 1.0
            return start_alpha + (end_alpha - start_alpha) * progress
    return max((fade for fade in fades if fade[1] < now_ms), key=lambda fade: fade[1])[3]


def spinner_fade(preempt_ms: int, until_ms: float) -> float:
    """A spinner's opacity `until_ms` before it starts: linear 0 -> 1 from
    PreEmpt before to 0.6 PreEmpt before, as stable's SpinnerTaiko does.

    The PreEmpt is the map's, not the spinner's, so the fade is in the same
    place whatever its own SV: a slow one is on screen early and fades in
    near the drum, a normal one enters after the fade has finished and
    scrolls in whole (ppy/osu#21769).
    """
    end = int(preempt_ms * 0.6)
    if preempt_ms <= end:
        return 1.0
    return min(1.0, max(0.0, (preempt_ms - until_ms) / (preempt_ms - end)))


def fade_from(lead_ms: float, fade_ms: float, until_ms: float) -> float:
    """Hidden until `lead_ms` before, then fading in (easing in) over `fade_ms`."""
    p = min(1.0, max(0.0, (lead_ms - until_ms) / fade_ms))
    return p * p


def mod_rate_percent(mods) -> float:
    """The audio rate stable divides a kiai flash by: 150 under DT/NC, 75
    under HT/DC, else 100."""
    if "DT" in mods or "NC" in mods:
        return 150.0
    if "HT" in mods or "DC" in mods:
        return 75.0
    return 100.0


class KiaiBeats:
    """Stable's beat event, read from osu!.exe (2026-10-30): when each kiai
    flash fires, and for how long.

    The red line in force is the last with time <= now + KIAI_LOOKAHEAD_MS
    (the first one before any). Its beat index is
    `(int)((now - time) / beat) + (now < time ? -1 : 0)`, and a flash fires
    whenever that index changes -- so on every beat, at a new red line's
    lookahead (index -1) and again on the line itself (index 0). Each lasts
    `(int)(beat x 0.75 x 100 / rate)` ms: a 1ms line's is 0 and never shows.

    Frames are not modelled: stable fires on the first frame past a beat,
    this on the beat.
    """

    def __init__(self, beat_points, rate_percent: float = 100.0):
        self.times = [point.time for point in beat_points]
        self.beats = [point.beat_length for point in beat_points]
        self.lengths = [
            int(beat * 0.75 * 100.0 / rate_percent) if beat > 0 else 0 for beat in self.beats]
        self.starts = [-math.inf] * bool(self.times) + [
            time - KIAI_LOOKAHEAD_MS for time in self.times[1:]]
        self.ends = self.starts[1:] + [math.inf]

    def _index(self, line: int, now_ms: float) -> int:
        offset = now_ms - self.times[line]
        return int(offset / self.beats[line]) + (-1 if offset < 0 else 0)

    def latest(self, at_ms: float) -> tuple[float, int] | None:
        """(time, length) of the last fire at or before `at_ms`."""
        line = bisect_right(self.starts, at_ms) - 1
        while line >= 0:
            beat, start, time = self.beats[line], self.starts[line], self.times[line]
            if beat > 0 and start < self.ends[line]:
                fire = time + math.floor((at_ms - time) / beat) * beat
                if fire >= start:
                    return fire, self.lengths[line]
                if line > 0:
                    previous = line - 1
                    while previous > 0 and self.starts[previous] >= start:
                        previous -= 1
                    if self.beats[previous] <= 0 or (
                            self._index(previous, start) != self._index(line, start)):
                        return start, self.lengths[line]
            at_ms = math.nextafter(start, -math.inf)
            line -= 1
        return None


def kiai_flash(beats: KiaiBeats, kiai_bands, now_ms: float, end_ms: float = math.inf,
               since_ms: float = -math.inf, alpha_at=None) -> float:
    """An object's kiai light at `now_ms`, 0..1.

    Stable lays an additive copy of the object down on each fire with kiai
    on (the flag in force KIAI_LOOKAHEAD_MS ahead, green lines too), fading
    from 0.3 x its alpha then (`alpha_at(fire)`) to 0 over the flash's
    length, or to the object's `end_ms` if sooner. **Each new one kills the
    object's last** (`FadeOut(0)` on the previous copies before cloning), so
    an object only ever shows its latest flash -- added up, a lone note
    under a wall of red lines lit as brightly as a shiny (owner,
    2026-10-30). Separate objects each have their own, which is the shiny.

    So it is the last kiai fire at or before `now_ms` and `end_ms` (a fire
    past the object's end skips it), provided that is not before `since_ms`,
    when the object was outside stable's window (`_kiai_since`). A fire with
    kiai off does not reach the Ruleset at all, so it kills nothing.
    """
    at = min(now_ms, end_ms)
    while True:
        found = beats.latest(at)
        if found is None or found[0] < since_ms:
            return 0.0
        fire, length = found
        band = bisect_right(kiai_bands, fire + KIAI_LOOKAHEAD_MS, key=lambda band: band[0]) - 1
        if band < 0:
            return 0.0
        if fire + KIAI_LOOKAHEAD_MS < kiai_bands[band][1]:
            break
        at = math.nextafter(kiai_bands[band][1] - KIAI_LOOKAHEAD_MS, -math.inf)
    span = min(length, end_ms - fire)
    if span <= 0 or now_ms - fire >= span:
        return 0.0
    return (1.0 - (now_ms - fire) / span) * (alpha_at(fire) if alpha_at is not None else 1.0)


def kiai_brighten(colour: tuple[int, int, int]) -> tuple[int, int, int]:
    """A kiai flash's colour: the object's own, each channel up by
    max(25, 300 - R - G - B) (stable)."""
    add = max(25, 300 - sum(colour))
    return tuple(min(255, c + add) for c in colour)


def draw_note_light(
    painter: QPainter, x: float, y: float, radius: float, alpha: int,
    colour: tuple[int, int, int], skin=None, big: bool = False,
    element: str | None = None, top_left: bool = False, width: float | None = None,
) -> None:
    """Add `alpha` of `colour` to the note at `x, y`, clipped to its own shape.

    `width` stretches the artwork from `x` across that many pixels, for
    `taiko-roll-middle`, the 1px track a roll stretches over its body.

    **Additive**, like `CirclePiece`'s flash box: it adds light to whatever the
    note already is, so a don stays red and a kat stays blue while both
    brighten. Plain alpha blending replaced the colour instead, which is what
    made every note in a kiai section drift toward the same pale orange.

    And **clipped to the artwork**, not a disc laid over it. osu!'s flashBox is
    a child of the circle piece and inherits its masking, so the light stops
    exactly where the note does. Drawn as a plain ellipse it lit the whole
    bounding circle including the transparent rim, which reads as a glow
    radiating from behind the note rather than the note pulsing -- and it
    ignored the shape of every skin that does not draw a full disc.

    `element` names the artwork to take the shape from, defaulting to the note
    circle `big` selects; `top_left` anchors it the way the wiki anchors that
    element rather than centring it. Both exist for `taiko-roll-end`, which is
    a cap butted onto the end of a roll -- lighting a centred circle there
    would put the glow somewhere nothing is drawn.

    Shared by the kiai pulse and the shiny stack, which are the same operation
    with a different colour and a different reason.
    """
    if alpha <= 0:
        return
    previous = painter.compositionMode()
    painter.setCompositionMode(QPainter.CompositionMode_Plus)
    stamp = None
    if skin is not None:
        if element is None:
            element = "taikobigcircle" if big else "taikohitcircle"
        stamp = skin.flash(element, round(radius * 2), QColor(*colour))
    if stamp is not None:
        opacity = painter.opacity()
        painter.setOpacity(opacity * min(255, alpha) / 255.0)
        if width is not None:
            draw_stretched(
                painter, QRectF(x, y - stamp.height() / 2.0, width, stamp.height()), stamp)
        else:
            left = x if top_left else x - stamp.width() / 2.0
            painter.drawPixmap(QPointF(left, y - stamp.height() / 2.0), stamp)
        painter.setOpacity(opacity)
    elif width is not None:
        painter.fillRect(QRectF(x, y - radius, width, radius * 2), QColor(*colour, min(255, alpha)))
    else:
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(*colour, min(255, alpha)))
        painter.drawEllipse(QPointF(x, y), radius, radius)
    painter.setCompositionMode(previous)


def draw_kiai_flash(
    painter: QPainter, x: float, y: float, radius: float, pulse: float,
    strength: float = 1.0, skin=None, big: bool = False,
    element: str | None = None, top_left: bool = False,
    colour: tuple[int, int, int] = KIAI_PULSE_COLOR, width: float | None = None,
) -> None:
    """The kiai beat pulse. See `draw_note_light` and `KIAI_PULSE_COLOR`."""
    draw_note_light(
        painter, x, y, radius, round(KIAI_PULSE_ALPHA * pulse * strength),
        colour, skin, big, element, top_left, width,
    )


TAIKO_NOTE_SIZE = 0.475


PLAYFIELD_BARLINE_WIDTH = 4.0 / PLAYFIELD_UNIT


PLAYFIELD_BARLINE_HEIGHT = 175.0 / PLAYFIELD_UNIT


GAMEPLAY_HIT_X_UNITS = 180.0 - 24.0 + 200.0 / 2.0


INPUT_DRUM_WIDTH = 180.0


_RIGHT_HALF_X = INPUT_DRUM_WIDTH - (INPUT_DRUM_WIDTH / 1.6 - 56) * 1.6


DRUM_LAYOUT = (
    (2, "taiko-drum-inner", 0.0, 0.0, False),
    (1, "taiko-drum-outer", 0.0, 0.0, True),
    (3, "taiko-drum-inner", _RIGHT_HALF_X, 0.0, True),
    (4, "taiko-drum-outer", _RIGHT_HALF_X, 0.0, False),
)


DRUM_LAYOUT_PRE_2_1 = (
    (2, "taiko-drum-inner", 18 * 1.6, 31 * 1.6, False),
    (1, "taiko-drum-outer", 8 * 1.6, 23 * 1.6, True),
    (3, "taiko-drum-inner", INPUT_DRUM_WIDTH - (INPUT_DRUM_WIDTH / 1.6 - 54) * 1.6, 31 * 1.6, True),
    (4, "taiko-drum-outer", INPUT_DRUM_WIDTH - (INPUT_DRUM_WIDTH / 1.6 - 53) * 1.6, 23 * 1.6, False),
)


DRUM_HIT_DOWN_MS = 80.0


DRUM_HIT_OUT_AT_MS = 100.0


DRUM_HIT_UP_MS = 50.0


DRUM_HIT_LIT_MS = DRUM_HIT_OUT_AT_MS + DRUM_HIT_UP_MS


def _drum_hit_alpha(since: float, start: float) -> float:
    """A drum half `since` ms after a hit that found it at alpha `start`."""
    if since < 0.0 or since >= DRUM_HIT_LIT_MS:
        return 0.0
    if since >= DRUM_HIT_OUT_AT_MS:
        return 1.0 - (since - DRUM_HIT_OUT_AT_MS) / DRUM_HIT_UP_MS
    fade_in = DRUM_HIT_DOWN_MS * (1.0 - start)
    if since >= fade_in:
        return 1.0
    t = since / fade_in
    return start + (1.0 - start) * (1.0 - (1.0 - t) ** 2)


KIAI_GLOW_IN_MS = 100.0


KIAI_GLOW_OUT_MS = 600.0


KIAI_GLOW_SCALE = 0.8


HIT_TARGET_NOTE_ALPHA = 0.22


HIT_TARGET_RING_SCALE = KIAI_GLOW_SCALE + 0.03


KIAI_GLOW_KICK = 0.15


KIAI_GLOW_KICK_MS = 80.0


KIAI_GLOW_COLOR = QColor(255, 228, 0)


GAMEPLAY_STABLE_UNITS_PER_BEAT = 100.0 * 1.4 * SLIDER_MULTIPLIER_ASSUMED


GAMEPLAY_LOCK_ASPECT = True


MOD_SLIDER_MULTIPLIER = {"EZ": 0.8, "HR": 1.4 * 4.0 / 3.0}


HD_FADE_START = 1.0


HD_FADE_DURATION = 0.375


FL_RADIUS_UNITS = 200.0


FL_SMOOTHNESS = 1.4


FL_CENTRE_STABLE = 208.0


FL_PLAYFIELD_TOP_STABLE = 135.0


def flashlight_combo_scale(combo: int) -> float:
    """`ModFlashlight`'s combo scale: smaller from 100 combo and from 200."""
    if combo >= 200:
        return 0.625
    if combo >= 100:
        return 0.8125
    return 1.0



SECTION_BLOCK = 64
NOTE_BLOCK = 128

class GameplayViewerView(QWidget):
    """M6: read-only preview that scrolls the way osu!taiko does.

    Chart and SV views plot on a *time* axis, where an SV change is invisible
    by construction -- spacing there only ever reflects the clock. Here x is a
    distance integrated from the scroll velocity (`px_per_beat * SV /
    beat_length`), so a 2.0x section really is twice as spread out and a
    generated sweep can be judged without exporting and opening osu!.

    Read-only: no tools, no selection, no editing signals. The wheel seeks the
    shared playhead like every other view, and Ctrl+wheel changes the base
    scroll speed -- a property of this preview alone, never of the map.
    """

    seek_requested = Signal(int)
    note_clicked = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.click_selects = False
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.notes = []
        self.note_times: list[int] = []
        self.object_filter = None
        self.timing_points: list[TimingPoint] = []
        self.beat_points: list[TimingPoint] = []
        self._beat_times: list[float] = []
        self.kiai_bands: list[tuple[int, int]] = []
        self.kiai_bands_for = None
        self.slider_multiplier = SLIDER_MULTIPLIER_ASSUMED
        self._velocity_times: list[float] = []
        self._velocities: list[float] = []
        self._slowest_velocity = 1.0 / 500.0
        self._main_beat = 500.0
        self._section_slowest: list[float] = []
        self._section_blocks: list[tuple[int, int, float, float, float]] = []
        self._max_extend_ms = 0.0
        self._end_times: dict[int, float] = {}
        self._phantom_ends: dict[int, float] = {}

        self.current_time = 0.0
        self.snap_divisor = 4
        self.wheel_accumulator = 0.0
        self.last_rendered_time = -1.0
        self.mods: frozenset[str] = frozenset()
        self.custom_rate: float | None = None
        self._document = None

        self.don_brush = QColor(*DON_COLOR)
        self.kat_brush = QColor(*KAT_COLOR)
        self.slider_brush = QColor(*DRUMROLL_COLOR)
        self.spinner_band_brush = QColor(190, 195, 205, 90)
        self.note_pen = QPen(QColor(15, 18, 24, 220), 2)
        self.skin = TaikoSkin()

        self.restyle_pens()

        self.setMinimumHeight(GAMEPLAY_MIN_HEIGHT)
        self.setFocusPolicy(Qt.StrongFocus)
        self.height_share: float | None = None
        self.height_changed = None
        self.follows_view_opacity = True
        self.plain_stage = False
        self.chart_opacity = 1.0
        self._chart_fade: QVariantAnimation | None = None
        self._chart_fade_then = None
        self.hit_x_units = GAMEPLAY_HIT_X_UNITS
        self.autoplay: tuple[str, str, bool] | None = None
        self._half_hits: dict[int, list[float]] = {}
        self._all_hits: list[float] = []

    def restyle_pens(self) -> None:
        """The built-in lane's pens and fill, for when no skin draws its own:
        the lane through `theme.screen`, so NSO's is the pastel pink. The
        barline and hit ring stay osu!'s white in every theme: a skin's dark
        lane art is drawn over the lane, and NSO's violet on it vanished
        (owner, 2026-10-12). Rebuilt on retheme."""
        self.barline_pen = QPen(QColor(225, 230, 240, 90), 1)
        self.hit_pen = QPen(QColor(255, 255, 255, 120), 2)
        self.lane_brush = theme.screen_rgba(28, 33, 43)

    def resizeEvent(self, event) -> None:
        """Take the height that makes this view exactly an osu! screen.

        The playfield's width on a 16:9 screen is 6.83x its height (see
        `osu_screen_height_for`), and a dock is usually much wider than that
        against its height -- 1882x170 is 11:1 -- so the preview showed osu!'s
        screen and then a dark band where osu! shows nothing. Owner's call,
        2026-09-26, against an osu!stable screenshot of the same frame: fit the
        view instead. Height follows width only, so setting it here settles in
        one pass. The floor stays: a panel too narrow for it reads as a
        narrower screen rather than shrinking to nothing.
        """
        super().resizeEvent(event)
        height = osu_screen_height_for(self.width())
        if self.height_share is not None:
            height = round(height * self.height_share)
        if height != self.height():
            self.setFixedHeight(height)
            if self.height_changed is not None:
                self.height_changed(height)

    def fade_chart(self, to: float, duration_ms: int, then=None) -> None:
        """Take `chart_opacity` to `to` over `duration_ms`, eased out, and
        call `then` once it is there. At once under reduced motion."""
        if self._chart_fade is None:
            self._chart_fade = QVariantAnimation(self)
            self._chart_fade.setEasingCurve(QEasingCurve.OutCubic)
            self._chart_fade.valueChanged.connect(self._set_chart_opacity)
            self._chart_fade.finished.connect(lambda: self._chart_fade_then and self._chart_fade_then())
        fade = self._chart_fade
        fade.stop()
        self._chart_fade_then = then
        if reduced_motion() or duration_ms <= 0 or not self.isVisible():
            self._set_chart_opacity(to)
            if then is not None:
                then()
            return
        fade.setStartValue(self.chart_opacity)
        fade.setEndValue(float(to))
        fade.setDuration(duration_ms)
        fade.start()

    def _set_chart_opacity(self, value) -> None:
        self.chart_opacity = float(value)
        self.update()


    def load_document(self, document) -> None:
        self.refresh_notes(document)
        self.current_time = float(self.notes[0].time if self.notes else 0)
        self.update()

    def refresh_notes(self, document) -> None:
        if self.object_filter is None:
            self.notes = document.hit_objects
        else:
            self.notes = [note for note in document.hit_objects if self.object_filter(note)]
        self.note_times = [note.time for note in self.notes]
        self.timing_points = sorted_by_time(document.timing_points)
        if self.kiai_bands_for is not None:
            self.kiai_bands = self.kiai_bands_for(document)
        else:
            self.kiai_bands = kiai_spans(self.timing_points, KIAI_OPEN_END_MS)
        self._document = document
        self.slider_multiplier = document.slider_multiplier * self._mod_slider_factor()
        self.beat_points = uninherited_points(self.timing_points)
        self._beat_times = [point.time for point in self.beat_points]
        self._rebuild_velocities()
        self._max_extend_ms = 0.0
        self._end_times = {}
        self._phantom_ends = {}
        for note in self.notes:
            end = self._compute_end_time(note)
            if end is not None:
                self._end_times[note.uid] = end
                self._max_extend_ms = max(self._max_extend_ms, end - note.time)
                continue
            phantom = self._compute_phantom_end(note)
            if phantom is not None:
                self._phantom_ends[note.uid] = phantom
                self._max_extend_ms = max(
                    self._max_extend_ms, abs(phantom - note.time))
        self._rebuild_hits()
        self.update()

    def set_autoplay(self, setting: tuple[str, str, bool] | None) -> None:
        if setting == self.autoplay:
            return
        self.autoplay = setting
        self._rebuild_hits()
        self.update()

    def _rebuild_hits(self) -> None:
        """Every drum half the autoplay hits and when, once per edit -- a frame
        only bisects these. Rest and break lengths are judged against the
        map's main tempo: a gimmick's 60000 BPM line would make every gap in
        the chart a rest."""
        self._half_hits = {half: [] for half in (1, 2, 3, 4)}
        self._all_hits = []
        if self.autoplay is None or not self.notes:
            return
        style, binding, left = self.autoplay
        unhittable = unhittable_circles(
            [(int(note.time), self._stable_end_time(note), note.is_circle) for note in self.notes],
            self._preempt_ms())
        circles = [note for k, note in enumerate(self.notes)
                   if note.is_circle and k not in unhittable]
        beat = most_common_beat_length(self.timing_points, self.notes[-1].time) or 500.0
        hits = list(zip(
            (float(note.time) for note in circles),
            autoplay.note_halves(
                [(note.time, note.is_kat, note.is_finisher) for note in circles],
                beat, style, binding, left)))
        circle_times = [float(note.time) for note in circles]
        ticked = set()
        for note in self.notes:
            if note.is_slider and note.uid in self._end_times:
                if spans_circles(note.time, self._end_times[note.uid], circle_times):
                    continue
                for hit in autoplay.roll_halves(drumroll_tick_times(
                        note, self.beat_points, self.timing_points, self.slider_multiplier), left):
                    if round(hit[0]) not in ticked:
                        ticked.add(round(hit[0]))
                        hits.append(hit)
        hits.sort(key=lambda hit: hit[0])
        for time_ms, halves in hits:
            self._all_hits.append(time_ms)
            for half in halves:
                self._half_hits[half].append(time_ms)

    refresh_points = refresh_notes

    def set_skin(self, skin: TaikoSkin) -> None:
        self.skin = skin
        self.update()

    def set_snap_divisor(self, divisor: int) -> None:
        self.snap_divisor = divisor

    def set_time(self, time_ms: int, force: bool = False) -> None:
        self.current_time = max(0.0, float(time_ms))
        if force or abs(self.current_time - self.last_rendered_time) >= 16.0:
            self.last_rendered_time = self.current_time
            self.update()

    def _last_barline_ms(self) -> float:
        """Stable lays barlines only up to the last object's end + 1ms (the
        taiko HitObjectManager, read from osu!.exe 2026-10-30), and none on a
        map with no objects. Past it there is nothing: a 0.01x slider at the
        end of a song that creeps in from the start has no barlines behind
        it (owner, 2026-10-30). The last object is the last to *start*, and a
        fake slider's end is before its start, whole ms as stable keeps it."""
        if not self.notes:
            return -math.inf
        last = self.notes[-1]
        end = self._note_end_time(last)
        if end is None:
            end = self._phantom_end_time(last)
        return last.time + (int(end - last.time) if end is not None else 0) + 1

    def _note_end_time(self, note) -> float | None:
        """End time of a slider or spinner; None for a circle."""
        return self._end_times.get(note.uid)

    def _phantom_end_time(self, note) -> float | None:
        """Where a negative-length slider's body would reach, behind its head.

        Only fake sliders have one. See `_compute_phantom_end`.
        """
        return self._phantom_ends.get(note.uid)

    def _compute_phantom_end(self, note) -> float | None:
        """The end time of a fake slider, which is *before* its start.

        A fake slider is a drumroll whose `length` is at most
        `FAKE_SLIDER_MAX_LENGTH` -- the canonical one is
        `256,192,54692,2,12,L|624:192,643,-0.0001`, but `0.001` is the same
        trick and what most maps write. Either way the duration is too short
        (or negative) for a tick, so nothing is hittable while osu! still draws
        the head.

        Only a **negative** duration comes back here and is drawn by
        `_draw_fake_slider`. A positive one, however small, is a real end time
        from `_compute_end_time` and goes down the real-roll path, head and
        cap included.

        The negative extent is real geometry, not an error to swallow, so it is
        computed and handed to the painter rather than discarded. Drawn, it
        shows how far behind the head the body reaches -- which is what decides
        whether two stacked fake sliders overlap.
        """
        if not note.is_slider or note.length is None or note.slides is None:
            return None
        timing = active_uninherited_at(self.beat_points, note.time)
        duration = duration_for_slider_length(
            note.length * note.slides, timing.beat_length,
            sv_at(self.timing_points, note.time), self.slider_multiplier,
        )
        return note.time + duration if duration < 0 else None

    def _stable_end_time(self, note) -> int:
        """The EndTime stable's object window searches on (`stable_window`):
        a roll's duration cast as C# casts it, so a NaN length or a fake
        slider's negative one ends before it starts."""
        if note.is_spinner:
            return int(note.end_time) if note.end_time is not None else int(note.time)
        if note.is_slider and note.length is not None and note.slides is not None:
            timing = active_uninherited_at(self.beat_points, note.time)
            return int(note.time) + net_int(duration_for_slider_length(
                note.length * note.slides, timing.beat_length,
                sv_at(self.timing_points, note.time), self.slider_multiplier))
        return int(note.time)

    def _compute_end_time(self, note) -> float | None:
        if note.is_spinner:
            return float(note.end_time) if note.end_time is not None else None
        if note.is_slider and note.length is not None and note.slides is not None:
            timing = active_uninherited_at(self.beat_points, note.time)
            duration = duration_for_slider_length(
                note.length * note.slides, timing.beat_length,
                sv_at(self.timing_points, note.time), self.slider_multiplier,
            )
            return note.time + duration if duration > 0 else None
        return None


    def _rebuild_velocities(self) -> None:
        """Scroll velocity in beats per millisecond, per timing-point timestamp.

        Velocities, not an integrated distance: in osu!taiko each object
        approaches the hit position at the speed in force **at its own time**,
        so a green line moves everything after it (including a note sitting on
        it) and objects can pass each other. Integrating one shared scroll
        position across the whole chart is osu!mania's model, not this one.

        Stored in beats rather than pixels so the base scroll speed stays a
        pure render-time scale: Ctrl+wheel costs a repaint, not a rebuild.
        """
        scroll_scale = self._scroll_scale
        points = self.timing_points
        beat_length = active_uninherited_at(points, points[0].time if points else 0.0).beat_length
        sv = 1.0
        times: list[float] = []
        velocities: list[float] = []
        index = 0
        while index < len(points):
            time_ms = points[index].time
            group_end = index
            while group_end < len(points) and points[group_end].time == time_ms:
                group_end += 1
            group = points[index:group_end]
            index = group_end
            for point in group:
                if point.uninherited and point.beat_length > 0:
                    beat_length = point.beat_length
            inherited = [point for point in group if point.inherited]
            if inherited:
                sv = inherited[-1].sv_multiplier
            else:
                sv = 1.0
            times.append(time_ms)
            velocities.append(self._beats_per_ms(beat_length, sv) * scroll_scale)
        if not times:
            times, velocities = [0.0], [self._beats_per_ms(beat_length, 1.0) * scroll_scale]
        self._velocity_times = times
        self._velocities = velocities
        self._slowest_velocity = min(velocities)
        self._section_slowest = [
            self.slowest_velocity_in(
                point.time,
                self.beat_points[i + 1].time if i + 1 < len(self.beat_points) else float("inf"))
            for i, point in enumerate(self.beat_points)
        ]
        self._section_blocks = []
        for first in range(0, len(self.beat_points), SECTION_BLOCK):
            after = min(first + SECTION_BLOCK, len(self.beat_points))
            self._section_blocks.append((
                first, after, self.beat_points[first].time,
                self.beat_points[after].time if after < len(self.beat_points) else float("inf"),
                min(self._section_slowest[first:after])))
        last = self.notes[-1].time if self.notes else (points[-1].time if points else 0.0)
        self._main_beat = most_common_beat_length(points, last) or 500.0

    @property
    def _scroll_scale(self) -> float:
        """The map's own SliderMultiplier, as a factor on scroll speed.

        osu!taiko's scroll distance is
        `base_distance(100) * SliderMultiplier * VELOCITY_MULTIPLIER(1.4) *
        ScrollSpeed / beatLength` (`DrumRoll.cs`, `TaikoBeatmapConverter.cs`),
        so SliderMultiplier moves every object on screen. This view used to
        leave it out entirely, which meant two maps whose SliderMultiplier
        differed -- 0.6 against 2.0 is an ordinary spread -- were previewed at
        identical spacing while scrolling more than three times apart in game.
        The map's own value only reached the drumroll *durations*, so the
        bodies were right and the space between notes was not.

        Normalised against the value assumed before the parser read the real
        one, so a typical map previews at the scale it always has and only maps
        that actually differ move. The absolute speed is the Ctrl+wheel zoom's
        business; this is about the ratios between maps.
        """
        return max(0.01, self.slider_multiplier) / SLIDER_MULTIPLIER_ASSUMED

    @staticmethod
    def _beats_per_ms(beat_length: float, sv: float) -> float:
        return max(0.01, sv) / max(1e-4, beat_length)

    def velocity_at(self, time_ms: float) -> float:
        """Scroll velocity in force at `time_ms`, in scroll units per ms.

        Beats per millisecond scaled by `_scroll_scale`, so the map's
        SliderMultiplier is already in it -- see that property.
        """
        index = max(0, bisect_right(self._velocity_times, time_ms) - 1)
        return self._velocities[index]

    def _kiai_beats(self) -> KiaiBeats:
        """`KiaiBeats` for these red lines at this rate, built once per edit."""
        key = (id(self.beat_points), len(self.beat_points), self._rate_percent())
        if getattr(self, "_kiai_beats_key", None) != key:
            self._kiai_beats_key = key
            self._kiai_beats_cache = KiaiBeats(self.beat_points, key[2])
        return self._kiai_beats_cache

    def _x_at(self, time_ms: float, now_ms: float) -> float:
        """`x_for_time` with the playhead at `now_ms`."""
        return self._hit_x() + (time_ms - now_ms) * self.velocity_at(time_ms) * self.px_per_beat

    def _kiai_since(self, index: int, note) -> float:
        """The earliest flash that reaches the note at `index`.

        Stable flashes its manager's object window: every object from
        PreEmpt before to PreEmpt after, plus one more -- the loop filling it
        stops on the first object past the end and keeps it. So a flash at
        `f` reaches a note once the note *before* it is within `f + PreEmpt`.
        A time window, so the preview's size changes nothing. A circle must
        also be visible then: 1000 osu!px out at its *own* speed, uncapped.
        Read from osu!.exe (2026-10-30); at 30 BPM it is the 2.625 beats the
        owner measured. The window's far side, PreEmpt *after* the note, is
        past its end and so never matters.
        """
        since = self.note_times[index - 1] - self._preempt_ms() if index > 0 else -math.inf
        if note.is_circle:
            since = max(since, note.time - stable_preempt(self.osu_velocity_at(note.time), math.inf))
        return since

    def _preempt_ms(self) -> int:
        """`stable_preempt` for this map: its first timing point's speed."""
        if not self._velocity_times:
            return SPINNER_PREEMPT_CAP_MS
        return stable_preempt(self.osu_velocity_at(self._velocity_times[0]))

    def osu_velocity_at(self, time_ms: float) -> float:
        """`velocity_at` in osu!px per ms: 100 x SliderMultiplier x 1.4 x SV /
        beat length, as osu! scrolls."""
        return self.velocity_at(time_ms) * 140.0 * SLIDER_MULTIPLIER_ASSUMED

    def slowest_velocity_in(self, start_ms: float, end_ms: float) -> float:
        """Slowest velocity in force anywhere in `[start_ms, end_ms)`.

        Barline spacing has to be judged over a whole timing section, and the
        velocity at its red line does not describe it: a green line partway
        through moves every measure line after it, `x_for_time` resolves each
        one at its *own* time, and taking the red line's speed for the whole
        section made the two disagree. Slowest is the safe direction for both
        things this feeds -- the widest on-screen window and the largest line
        count -- so an SV change inside a section can never drop a line.
        """
        if not self._velocities:
            return self._slowest_velocity
        first = max(0, bisect_right(self._velocity_times, start_ms) - 1)
        last = bisect_left(self._velocity_times, end_ms)
        return min(self._velocities[first:max(last, first + 1)])

    def x_for_time(self, time_ms: float) -> float:
        """Where an object at `time_ms` currently sits.

        Its own velocity, not the playhead's: that is what makes a green line
        move every object after it while leaving the ones before it alone.
        """
        return self._hit_x() + (time_ms - self.current_time) * self.velocity_at(time_ms) * self.px_per_beat

    @property
    def px_per_beat(self) -> float:
        """Pixels one beat of scroll covers at 1.0x SV -- osu!'s distance,
        measured in the view's own height.

        This was a flat 200 screen pixels whatever the view's size, while every
        other size in it scaled with the height, so a wide, short dock (1882x170
        in the profiling runs) put a whole in-game screen of notes into a
        corner and filled the rest with chart osu! would not show yet.
        """
        return self.height() * STABLE_UNIT_PER_PLAYFIELD * GAMEPLAY_STABLE_UNITS_PER_BEAT

    def _hit_x(self) -> float:
        return self.height() * self.hit_x_units / PLAYFIELD_UNIT

    def osu_edge_x(self) -> float:
        """Where osu!'s screen ends: 16:9 of a screen whose playfield is this
        tall (see GAMEPLAY_LOCK_ASPECT). Beyond the view's width, the view."""
        if not GAMEPLAY_LOCK_ASPECT or self.plain_stage:
            return float(self.width())
        edge = self.height() * STABLE_UNIT_PER_PLAYFIELD * 480.0 * GAMEPLAY_MAX_ASPECT
        return min(float(self.width()), edge)

    def _mod_slider_factor(self) -> float:
        factor = 1.0
        for mod in SCROLL_MODS:
            if mod in self.mods:
                factor *= MOD_SLIDER_MULTIPLIER[mod]
        return factor

    def set_mods(self, mods) -> None:
        """Apply the mods the preview can show: HR/EZ, HD, FL. Rate mods move
        the song, and the preview follows song time on its own."""
        mods = frozenset(mods)
        if mods == self.mods:
            return
        scroll_changed = (
            {m for m in SCROLL_MODS if m in mods} != {m for m in SCROLL_MODS if m in self.mods}
        )
        self.mods = mods
        if scroll_changed and self._document is not None:
            self.refresh_notes(self._document)
        self.update()

    def set_custom_rate(self, rate: float | None) -> None:
        """A Custom rate is a rate mod the pills have no name for: the kiai
        flash and the hit animations follow it as they follow DT/HT."""
        if rate != self.custom_rate:
            self.custom_rate = rate
            self.update()

    def _rate_percent(self) -> float:
        return self.custom_rate * 100.0 if self.custom_rate else mod_rate_percent(self.mods)

    def _animation_ms(self, song_ms: float) -> float:
        """`song_ms` of song time as the wall-clock ms an animation has run.

        Under DT/NC the song runs 1.5x, so a 150ms drum flash timed on song
        time was over in 100ms. The hit animations keep nomod's length (owner,
        2026-10-19); the kiai pulse is per beat and stays on song time."""
        rate = self._rate_percent() / 100.0
        return song_ms / rate if rate > 1.0 else song_ms

    def _scroll_length_px(self) -> float:
        """osu!'s scroll length on this view, hit target to screen edge --
        what TaikoModHidden's preempt is a fraction of."""
        if GAMEPLAY_LOCK_ASPECT:
            edge = self.height() * STABLE_UNIT_PER_PLAYFIELD * 480.0 * GAMEPLAY_MAX_ASPECT
        else:
            edge = float(self.width())
        return max(1.0, edge - self._hit_x())

    def hidden_alpha(self, x: float) -> float:
        """How visible a hit at `x` is under HD: 1 as it enters, 0 once it has
        covered HD_FADE_DURATION of the scroll length. Linear, as the FadeOut
        it copies is."""
        if "HD" not in self.mods:
            return 1.0
        travelled = (x - self._hit_x()) / self._scroll_length_px()
        gone_at = HD_FADE_START - HD_FADE_DURATION
        return max(0.0, min(1.0, (travelled - gone_at) / HD_FADE_DURATION))

    def flashlight_combo(self) -> int:
        """The combo FL sizes itself by. Nobody is playing a preview, so this
        is the full-combo count: every hit before the playhead."""
        return sum(
            1 for note in self.notes[:bisect_left(self.note_times, self.current_time)]
            if note.is_circle
        )

    def _draw_flashlight(self, painter: QPainter) -> None:
        if "FL" not in self.mods:
            return
        unit = self.height() * STABLE_UNIT_PER_PLAYFIELD
        centre = QPointF(FL_CENTRE_STABLE * unit, (FL_CENTRE_STABLE - FL_PLAYFIELD_TOP_STABLE) * unit)
        radius = (self.height() * FL_RADIUS_UNITS / PLAYFIELD_UNIT
                  * flashlight_combo_scale(self.flashlight_combo()))
        outer = radius * FL_SMOOTHNESS
        inner = radius / outer
        gradient = QRadialGradient(centre, outer)
        gradient.setColorAt(0.0, QColor(0, 0, 0, 0))
        gradient.setColorAt(inner, QColor(0, 0, 0, 0))
        for step in range(1, 8):
            t = step / 8.0
            eased = t * t * (3.0 - 2.0 * t)
            gradient.setColorAt(inner + (1.0 - inner) * t, QColor(0, 0, 0, round(255 * eased)))
        gradient.setColorAt(1.0, QColor(0, 0, 0, 255))
        painter.fillRect(self.rect(), QBrush(gradient))

    def _draw_past_osu_edge(self, painter: QPainter) -> None:
        """Cover what osu! would not show. Opaque: a faint note behind a tint
        still reads as "coming up", and osu! shows nothing there at all. A thin
        line marks the edge itself."""
        edge = self.osu_edge_x()
        if edge >= self.width():
            return
        painter.fillRect(QRectF(edge, 0.0, self.width() - edge, self.height()), QColor(12, 15, 20))
        painter.setPen(QPen(QColor(255, 255, 255, 40), 1))
        painter.drawLine(QPointF(edge, 0.0), QPointF(edge, float(self.height())))

    def visible_time_range(self) -> tuple[float, float]:
        """Time bounds wide enough to contain everything on screen.

        Bounded by the *slowest* velocity in the map, so it never misses an
        object -- and not capped: extremely slow notes are common, so the
        whole map can be on screen at once, its last object included (owner,
        2026-10-28). taiko-rs's lookahead is the same.
        """
        reach = self.osu_edge_x() / max(1e-6, self._slowest_velocity * self.px_per_beat)
        return self.current_time - reach, self.current_time + reach

    def barline_times(self, start_ms: float, end_ms: float) -> list[float]:
        """The times of `_barlines`."""
        return [time_ms for time_ms, _x in self._barlines(start_ms, end_ms)]

    def _barline_pixel(self) -> bytes:
        """`barline_pen`'s colour as one premultiplied ARGB32 pixel, as the
        pen would have blended it."""
        rgba = self.barline_pen.color().rgba()
        if getattr(self, "_barline_pixel_key", None) != rgba:
            image = QImage(1, 1, QImage.Format_ARGB32_Premultiplied)
            image.fill(self.barline_pen.color())
            self._barline_pixel_key, self._barline_pixel_bytes = rgba, bytes(image.constBits())[:4]
        return self._barline_pixel_bytes

    def _barlines(self, start_ms: float, end_ms: float) -> list[tuple[float, float]]:
        """(time, x) of the barlines on screen for the frame at `current_time`, within the range:
        one at every uninherited point, plus one each `meter` beats (4 by
        default) after it until the next one.

        A point with omit-first-barline set contributes its later measure lines
        but not the one on the point itself -- that is the flag's whole purpose,
        and barline gimmicks set it in bulk.

        Each section is walked only across the slice of time it is actually on
        screen for, at the slowest speed in force anywhere in it. The passed
        range is sized for the map's slowest section, and a section past 60000
        BPM crosses the whole of it in a fraction of a millisecond: walking that
        one from `start_ms` spent the entire per-frame line budget far off the
        left edge and drew nothing, which is what made those barlines -- the
        only thing still visible in a gimmick section, since its notes travel
        too fast to see -- go missing.

        There is deliberately no cap on how many lines come back. A dense
        section can legitimately want a great many, and the count that used to
        be capped was spent in time order, so slow sections ahead of the
        playhead exhausted it before the walk reached the section the playhead
        was actually in. The only real ceiling is the screen: two barlines that
        round to the same pixel column are one line, so a column already claimed
        this frame is skipped. That bounds what comes back by the width of the
        widget without a number to pick, and it cannot starve a later section --
        every line that survives is one the user can see.
        """
        lines: list[tuple[float, float]] = []
        claimed_columns: set[int] = set()
        velocity_times, velocities = self._velocity_times, self._velocities
        last_velocity = len(velocity_times) - 1
        width = self.width()
        hit_x = self._hit_x()
        px_per_beat = self.px_per_beat
        cached = self._section_slowest if len(self._section_slowest) == len(self.beat_points) else None
        now = self.current_time
        first_point = max(0, bisect_left(self._beat_times, start_ms) - 1)
        if cached is not None and len(self._section_blocks) * SECTION_BLOCK >= len(cached):
            candidates = self._reachable_sections(first_point, end_ms, now, width, px_per_beat)
        else:
            candidates = range(first_point, len(self.beat_points))
        for index in candidates:
            point = self.beat_points[index]
            if point.time > end_ms:
                break
            section_end = (
                self.beat_points[index + 1].time
                if index + 1 < len(self.beat_points)
                else float("inf")
            )
            if section_end < start_ms:
                continue
            if point.beat_length <= 0:
                continue
            measure = max(1e-4, point.beat_length) * max(1, point.meter)
            velocity = (
                cached[index] if cached is not None
                else self.slowest_velocity_in(point.time, min(section_end, end_ms)))
            reach = width / max(1e-9, velocity * px_per_beat)
            window_start = max(start_ms, now - reach)
            window_end = min(end_ms, now + reach)
            if window_end < point.time or window_end < window_start or section_end <= window_start:
                continue
            remaining = int((window_end - window_start) / measure) + 2
            step = 0 if point.time >= window_start else int((window_start - point.time) // measure)
            vi = max(0, bisect_right(velocity_times, point.time + step * measure) - 1)
            while remaining > 0:
                remaining -= 1
                time_ms = point.time + step * measure
                if time_ms > window_end or time_ms >= section_end:
                    break
                if time_ms >= window_start and not (step == 0 and point.omit_first_barline):
                    while vi < last_velocity and velocity_times[vi + 1] <= time_ms:
                        vi += 1
                    x = hit_x + (time_ms - now) * velocities[vi] * px_per_beat
                    column = round(x)
                    if column not in claimed_columns:
                        claimed_columns.add(column)
                        lines.append((time_ms, x))
                step += 1
        return lines

    def _reachable_sections(self, first_point, end_ms, now, width, px_per_beat):
        """Section indexes from `first_point` on, less the blocks `_barlines`
        would skip section by section: with every section's slowest at least
        the block's, its reach is at most the block's, so a block out of
        reach holds no section in reach."""
        for first, after, start, end, slowest in self._section_blocks[first_point // SECTION_BLOCK:]:
            if start > end_ms:
                return
            reach = width / max(1e-9, slowest * px_per_beat)
            if now + reach < start or now - reach > end:
                continue
            yield from range(max(first, first_point), after)


    def note_at(self, x: float, y: float):
        """The drawn note under (x, y), the nearest if circles overlap; None
        off every one. A note already taken away at the target is not drawn,
        so it is not there to click."""
        center_y = self.height() / 2
        normal_radius = self.height() * TAIKO_NOTE_SIZE / 2.0
        best, best_distance = None, None
        for note in self.notes:
            radius = normal_radius * (TAIKO_STRONG_SCALE if note.is_finisher else 1.0)
            if abs(y - center_y) > radius:
                continue
            distance = abs(self.x_for_time(note.time) - x)
            if distance <= radius and (best_distance is None or distance < best_distance)                     and not self._has_been_hit(note):
                best, best_distance = note, distance
        return best

    def mousePressEvent(self, event) -> None:
        if self.click_selects and not self.plain_stage and event.button() == Qt.LeftButton:
            note = self.note_at(event.position().x(), event.position().y())
            if note is not None:
                self.note_clicked.emit(note.original_index)
                event.accept()
                return
        super().mousePressEvent(event)

    def wheelEvent(self, event) -> None:
        angle = event.angleDelta()
        pixel = event.pixelDelta()
        delta = angle.y() or angle.x() or pixel.y() or pixel.x()
        if delta == 0:
            event.accept()
            return

        modifiers = event.modifiers() | QApplication.keyboardModifiers()
        if modifiers & Qt.ControlModifier:
            event.accept()
            return

        threshold = 40.0 if angle.isNull() == 0 else 120.0
        self.wheel_accumulator += delta
        steps = int(self.wheel_accumulator / threshold)
        if steps:
            self.wheel_accumulator -= steps * threshold
            divisor = 1 if modifiers & Qt.ShiftModifier else self.snap_divisor
            self.current_time = wheel_seek_time(
                self.beat_points, self.current_time, -1 if steps > 0 else 1, divisor
            )
            TimeAxisMixin.wheel_seek_in_progress = True
            try:
                self.seek_requested.emit(round(self.current_time))
            finally:
                TimeAxisMixin.wheel_seek_in_progress = False
            self.update()
        event.accept()


    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        if self.plain_stage:
            painter.fillRect(self.rect(), QColor(0, 0, 0))
        elif self.follows_view_opacity:
            paint_view_ground(self, painter, "#12161d")
        else:
            painter.fillRect(self.rect(), theme.screen("#12161d"))

        center_y = self.height() / 2
        normal_radius = self.height() * TAIKO_NOTE_SIZE / 2.0
        big_radius = normal_radius * TAIKO_STRONG_SCALE

        band_index = bisect_right(self.kiai_bands, self.current_time, key=lambda band: band[0]) - 1
        beats = self._kiai_beats()
        pulse = kiai_flash(beats, self.kiai_bands, self.current_time)

        painter.setRenderHint(QPainter.SmoothPixmapTransform, False)
        self._draw_playfield(painter, center_y, normal_radius, big_radius, pulse)

        start_time, end_time = self.visible_time_range()
        hit_x = self._hit_x()
        if self._autoplay_shown():
            self._draw_kiai_glow(painter, hit_x, center_y, band_index)

        reach = self._max_extend_ms + (
            int(self._preempt_ms() * 2.0 / 3.0) if self._phantom_ends else 0.0)
        first = bisect_left(self.note_times, start_time - reach)
        after_last = bisect_right(self.note_times, end_time)

        painter.setRenderHint(QPainter.Antialiasing, False)
        painter.setOpacity(self.chart_opacity)
        marker = self.skin.stretched(
            "taiko-barline",
            max(1, round(self.height() * PLAYFIELD_BARLINE_WIDTH)),
            round(self.height() * PLAYFIELD_BARLINE_HEIGHT),
        )
        painter.setPen(self.barline_pen)
        top, bottom = round(center_y - big_radius * 1.2), round(center_y + big_radius * 1.2)
        last_bar = self._last_barline_ms()
        width = self.width()
        row = None if marker is not None else bytearray(width * 4)
        for time_ms, x in self._barlines(start_time, min(end_time, last_bar)):
            if time_ms > last_bar:
                break
            if not -1.0 <= x <= width + 1.0:
                continue
            if row is None:
                draw_pixmap_subpixel(
                    painter, marker, x - marker.width() / 2.0, center_y - marker.height() / 2.0)
            elif 0 <= (column := round(x)) < width:
                row[column * 4:column * 4 + 4] = self._barline_pixel()
        if row is not None and bottom >= top:
            painter.drawImage(QRect(0, top, width, bottom - top + 1),
                              QImage(bytes(row), width, 1, QImage.Format_ARGB32_Premultiplied))

        painter.setOpacity(1.0)
        painter.setRenderHint(QPainter.Antialiasing, True)
        if not self.plain_stage:
            self._draw_hit_target_note(painter, hit_x, center_y, big_radius)
        ring = self._hit_ring()
        if ring is not None:
            painter.drawPixmap(QPointF(hit_x - ring.width() / 2.0, center_y - ring.height() / 2.0), ring)
        else:
            painter.setPen(self.hit_pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(hit_x, center_y), normal_radius, normal_radius)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setOpacity(self.chart_opacity)
        gimmick_spinner = self.skin.from_beatmap("spinner-warning")
        rank_key = (id(self.notes), len(self.notes), gimmick_spinner)
        if getattr(self, "_draw_rank_key", None) != rank_key:
            order = sorted(range(len(self.notes)), key=lambda i: (
                -self.notes[i].time,
                self.notes[i].is_slider or (gimmick_spinner and self.notes[i].is_spinner), -i))
            self._draw_rank = [0] * len(order)
            for position, i in enumerate(order):
                self._draw_rank[i] = position
            self._draw_rank_key = rank_key
        shown = self._on_screen(first, after_last, big_radius)
        shown.sort(key=self._draw_rank.__getitem__)
        visible = [(i, self.notes[i]) for i in shown]
        self._draw_notes(painter, visible, center_y, normal_radius, big_radius)

        if pulse > 0.0:
            if self.plain_stage or not self.skin.has("taiko-bar-right-glow"):
                playfield_alpha = round(PLAYFIELD_PULSE_ALPHA * pulse)
                if playfield_alpha > 0:
                    painter.setOpacity(1.0)
                    painter.fillRect(self.rect(), QColor(255, 255, 255, playfield_alpha))
                    painter.setOpacity(self.chart_opacity)
            for _index, note in visible:
                if note.is_nan_slider:
                    continue
                end_time = self._note_end_time(note)
                hit = self._has_been_hit(note)
                if hit and (not note.is_slider or end_time is not None):
                    continue
                if note.is_spinner:
                    continue
                x = self.x_for_time(note.time)
                radius = big_radius if (note.is_finisher or note.is_spinner) else normal_radius
                if not -radius <= x <= self.width() + radius:
                    continue
                phantom = self._phantom_end_time(note)
                end = end_time if end_time is not None else phantom
                end = note.time + (int(end - note.time) if end is not None else 0)
                note_pulse = kiai_flash(
                    beats, self.kiai_bands, self.current_time, end,
                    self._kiai_since(_index, note),
                    (lambda fire, n=note: self.hidden_alpha(self._x_at(n.time, fire)))
                    if note.is_circle and "HD" in self.mods else None)
                if note_pulse <= 0.0:
                    continue
                colour = kiai_brighten(
                    (KAT_COLOR if note.is_kat else DON_COLOR) if note.is_circle else DRUMROLL_COLOR)
                big = note.is_finisher or note.is_spinner
                if not hit and (phantom is None or self.current_time < phantom):
                    draw_kiai_flash(
                        painter, x, center_y, radius, note_pulse, 1.0, self.skin, big,
                        colour=colour)
                if note.is_slider:
                    if end_time is not None:
                        span = end_time - note.time
                    else:
                        span = 0.0 if phantom is None else abs(phantom - note.time)
                    if phantom is not None:
                        preempt = self._preempt_ms()
                        note_pulse = kiai_flash(
                            beats, self.kiai_bands, self.current_time, end,
                            self._kiai_since(_index, note),
                            lambda fire, n=note, p=phantom: fake_roll_fade(n.time, p, preempt, fire))
                    width = span * self.velocity_at(note.time) * self.px_per_beat
                    cap_x = x + width if end_time is not None else x - width
                    if width >= 0.5:
                        track = self._roll_height("taiko-roll-middle", round(radius * 2), big)
                        draw_kiai_flash(
                            painter, x, center_y, track / 2.0, note_pulse, 1.0, self.skin,
                            big, "taiko-roll-middle", False, colour, width)
                    if hit or width > 0.0:
                        draw_kiai_flash(
                            painter, cap_x, center_y, radius, note_pulse,
                            1.0, self.skin, big, "taiko-roll-end", True, colour,
                        )
        painter.setOpacity(1.0)
        if self._autoplay_shown():
            self._draw_input_drum(painter, center_y)
            self._draw_combo(painter)
        self._draw_flashlight(painter)
        self._draw_past_osu_edge(painter)

    def _draw_hit_target_note(self, painter, hit_x, center_y, big_radius) -> None:
        """The grey note sitting in the hit target (owner, 2026-10-10):
        ppy/osu `TaikoLegacyHitTarget`'s `taikobigcircle`, untinted, at alpha
        0.22 and SCALE (0.8) of its own size. Drawn under the ring rather than
        over it as lazer does -- at 0.22 the order barely shows, and under is
        what was asked for. Without the art, a white disc the size of a
        finisher at the same alpha."""
        previous = painter.opacity()
        painter.setOpacity(previous * HIT_TARGET_NOTE_ALPHA)
        circle = self.skin.natural(
            "taikobigcircle", self.height() / PLAYFIELD_UNIT * KIAI_GLOW_SCALE)
        if circle is not None:
            painter.drawPixmap(
                QPointF(hit_x - circle.width() / 2.0, center_y - circle.height() / 2.0), circle)
        else:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 255, 255))
            painter.drawEllipse(QPointF(hit_x, center_y), big_radius, big_radius)
        painter.setOpacity(previous)


    def _autoplay_shown(self) -> bool:
        return self.autoplay is not None and not self.plain_stage

    def _half_alpha(self, half: int) -> float:
        """How lit drum half `half` is now: ppy/osu `LegacyHalfDrum`, see
        DRUM_HIT_OUT_AT_MS. A hit landing while the half is still lit fades
        in from where it is, over the part of 80ms that is left -- osu!'s
        `80 * (1 - Alpha)` -- so a stream on one half does not blink."""
        times = self._half_hits.get(half)
        if not times:
            return 0.0
        index = bisect_right(times, self.current_time) - 1
        if index < 0:
            return 0.0
        start = 0.0
        if index > 0:
            start = _drum_hit_alpha(self._animation_ms(times[index] - times[index - 1]), 0.0)
        return _drum_hit_alpha(self._animation_ms(self.current_time - times[index]), start)

    def _draw_input_drum(self, painter, center_y) -> None:
        """`taiko-bar-left` and the four drum halves, lit by the autoplay.

        Laid out as ppy/osu's `LegacyInputDrum` does, in its own units: the
        drum is INPUT_DRUM_WIDTH (180) of the playfield's 200, and each half
        is the same art, the right one mirrored. The rim art is drawn
        mirrored on the *left* -- skinners draw it for the right -- which is
        why `taiko-drum-outer` is flipped where `-inner` is not. Skins before
        2.1 place the pieces at stable's offsets instead.
        """
        unit = self.height() / PLAYFIELD_UNIT
        skin = self.skin
        painter.save()
        painter.setClipRect(QRectF(0.0, 0.0, INPUT_DRUM_WIDTH * unit, float(self.height())))
        bar = skin.natural("taiko-bar-left", unit)
        if bar is not None:
            painter.drawPixmap(QPointF(0.0, 0.0), bar)
        else:
            painter.fillRect(QRectF(0.0, 0.0, INPUT_DRUM_WIDTH * unit, float(self.height())),
                             QColor(18, 21, 28))
        layout = DRUM_LAYOUT if skin.version >= 2.1 else DRUM_LAYOUT_PRE_2_1
        for half, element, x, y, mirrored in layout:
            alpha = self._half_alpha(half)
            if not skin.has(element):
                self._draw_builtin_half(painter, half, center_y, alpha)
                continue
            if alpha <= 0.0:
                continue
            pixmap = skin.natural(element, unit, mirrored)
            if pixmap is not None:
                painter.setOpacity(alpha)
                painter.drawPixmap(QPointF(x * unit, y * unit), pixmap)
        painter.restore()

    def _draw_combo(self, painter) -> None:
        """The autoplay's combo: the skin's `combo-N` numbers, centred on the
        input drum (owner, 2026-12-09: taiko keeps it in the middle of the left
        keys, not at the screen corner lazer's osu! HUD uses), at 1.28x
        (`TaikoLegacySkinTransformer`). A perfect run, so it is every circle
        the playhead has passed -- what `flashlight_combo` counts. Nothing is
        shown at 0, as in game."""
        count = self.flashlight_combo()
        if count <= 0:
            return
        unit = self.height() / PLAYFIELD_UNIT
        pixmap = self.skin.combo_count(count, unit * COMBO_SCALE * COMBO_SHRINK)
        if pixmap is not None:
            painter.drawPixmap(QPointF(INPUT_DRUM_WIDTH / 2.0 * unit - pixmap.width() / 2.0,
                                       self.height() / 2.0 - pixmap.height() / 2.0), pixmap)

    def _draw_builtin_half(self, painter, half, center_y, alpha) -> None:
        """A drum half for a skin with no art for it: a half disc (don) or
        half ring (kat), outlined always, filled while lit."""
        height = self.height()
        centre = QPointF(INPUT_DRUM_WIDTH / 2.0 * height / PLAYFIELD_UNIT, center_y)
        outer, inner = height * 0.34, height * 0.24
        path = QPainterPath()
        path.setFillRule(Qt.OddEvenFill)
        if half in (1, 4):
            path.addEllipse(centre, outer, outer)
        path.addEllipse(centre, inner, inner)
        left = half in (1, 2)
        side = QPainterPath()
        side.addRect(QRectF(centre.x() - outer if left else centre.x(), 0.0, outer, float(height)))
        path = path.intersected(side)
        painter.save()
        painter.setOpacity(1.0)
        painter.setPen(QPen(QColor(255, 255, 255, 60), 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(path)
        if alpha > 0.0:
            painter.setOpacity(alpha)
            painter.setPen(Qt.NoPen)
            painter.setBrush(self.kat_brush if half in (1, 4) else self.don_brush)
            painter.drawPath(path)
        painter.restore()

    def _draw_kiai_glow(self, painter, hit_x, center_y, band_index) -> None:
        """`taiko-glow` behind the hit target, ppy/osu `LegacyKiaiGlow`: in over
        100ms when a kiai starts, out over 600ms after it ends, tinted
        (255, 228, 0), at TaikoLegacyHitTarget.SCALE -- and kicked 0.15 larger
        by each hit, easing back over 80ms."""
        if not 0 <= band_index < len(self.kiai_bands):
            return
        band_start, band_end = self.kiai_bands[band_index]
        now = self.current_time
        if now < band_end:
            alpha = min(1.0, self._animation_ms(now - band_start) / KIAI_GLOW_IN_MS)
        else:
            alpha = 1.0 - self._animation_ms(now - band_end) / KIAI_GLOW_OUT_MS
        if alpha <= 0.0:
            return
        unit = self.height() / PLAYFIELD_UNIT
        glow = self.skin.natural("taiko-glow", unit, colour=KIAI_GLOW_COLOR)
        if glow is None:
            return
        scale = KIAI_GLOW_SCALE
        index = bisect_right(self._all_hits, now) - 1
        if index >= 0 and now < band_end:
            since = self._animation_ms(now - self._all_hits[index])
            if since < KIAI_GLOW_KICK_MS:
                t = since / KIAI_GLOW_KICK_MS
                scale += KIAI_GLOW_KICK * (1.0 - t) ** 2
        width, height = glow.width() * scale, glow.height() * scale
        previous = painter.opacity()
        painter.setOpacity(previous * alpha)
        draw_stretched(
            painter, QRectF(hit_x - width / 2.0, center_y - height / 2.0, width, height), glow)
        painter.setOpacity(previous)

    def _has_been_hit(self, note) -> bool:
        """Whether `note`'s circle head is played, and so off the screen.

        osu!taiko takes a circle away the instant it reaches the hit position:
        that *is* what being hit looks like. Letting it carry on past the
        target is a thing the game never shows.

        A **fake slider** counts too, but only its head: what is left behind is
        the region it draws and never lets anybody hit, which is the whole
        point of the object and the thing worth still seeing.

        A real drumroll is still being hit while its body crosses the target,
        so it travels through and out the far side; a spinner occupies its
        whole span in place. Neither is ever "hit" in this sense.
        """
        if note.is_slider and abs(note.length or 0.0) <= 0.1 and self._note_end_time(note) is not None:
            return self.current_time >= note.time
        if note.is_spinner or (note.is_slider and self._note_end_time(note) is not None):
            return False
        phantom = self._phantom_end_time(note)
        return self.current_time >= (note.time if phantom is None else phantom)

    def _draw_notes(self, painter, visible, center_y, normal_radius, big_radius) -> None:
        """`visible`, in draw order, with every run of *standing* pop-ups --
        fully faded in, not yet at their time, so not changing at all -- blitted
        from a layer composed once by `_draw_note` itself.

        Kikuo - Gakkou o Yasunda Hi no Koto stands 1400-5200 of them in the
        lane for most of the map, against 1-2 fading at a time: 4173 head
        blits a frame were 14ms of raster alone and 280ms with the Python
        around them. A run stops at a block of POP_UP_LAYER notes, so the one
        losing a member as the playhead passes recomposes only that much. Over
        is associative, so a layer composed at the painter's opacity and laid
        down at 1 is the same picture."""
        statics = self._pop_up_statics()
        if not self._pop_ups_any:
            for _index, note in visible:
                self._draw_note(painter, note, center_y, normal_radius, big_radius)
            return
        now = self.current_time
        generation = (id(self.skin), self.width(), self.height(), painter.opacity(),
                      QColor(self.slider_brush).rgba(), self.note_pen.color().rgba(), self._pop_up_key)
        if getattr(self, "_pop_up_layer_generation", None) != generation:
            self._pop_up_layer_generation, self._pop_up_layers = generation, {}
        layers, kept = self._pop_up_layers, {}
        run: list = []
        inert = {big: self._fake_slider_body_blank(big_radius if big else normal_radius, big)
                 for big in (False, True)}

        def flush() -> None:
            if not run:
                return
            key = tuple(note.uid for note in run)
            layer = layers.get(key)
            if layer is None:
                spans = [statics[note.uid] for note in run]
                pad = 3.0 * big_radius
                body = 0.0 if inert[False] and inert[True] else 1.0
                left = max(0, math.floor(min(x - width * body for x, width, _lead in spans) - pad))
                right = min(self.width(), math.ceil(max(x + width * body for x, width, _lead in spans) + pad))
                top = max(0, math.floor(center_y - big_radius - 2)) if not body else 0
                bottom = min(self.height(), math.ceil(center_y + big_radius + 2)) if not body else self.height()
                pixmap = QPixmap(max(1, right - left), max(1, bottom - top))
                pixmap.fill(Qt.transparent)
                layer_painter = QPainter(pixmap)
                layer_painter.setRenderHint(QPainter.Antialiasing, True)
                layer_painter.setRenderHint(QPainter.SmoothPixmapTransform, False)
                layer_painter.setOpacity(painter.opacity())
                layer_painter.translate(-left, -top)
                for note in run:
                    self._draw_note(layer_painter, note, center_y, normal_radius, big_radius)
                layer_painter.end()
                layer = (left, top, pixmap)
            kept[key] = layer
            opacity = painter.opacity()
            painter.setOpacity(1.0)
            painter.drawPixmap(layer[0], layer[1], layer[2])
            painter.setOpacity(opacity)
            run.clear()

        block = None
        for index, note in visible:
            static = statics.get(note.uid)
            until = note.time - now
            if static is not None and 0 < until <= static[2] - POP_UP_FADE_MS:
                if run and index // POP_UP_LAYER != block:
                    flush()
                block = index // POP_UP_LAYER
                run.append(note)
                continue
            if (until <= 0 and note.is_slider and inert[note.is_finisher]
                    and self._note_end_time(note) is None):
                continue
            flush()
            self._draw_note(painter, note, center_y, normal_radius, big_radius)
        flush()
        self._pop_up_layers = kept

    def _draw_note(self, painter, note, center_y, normal_radius, big_radius) -> None:
        if note.is_nan_slider:
            return
        x = self.x_for_time(note.time)
        radius = big_radius if (note.is_finisher or note.is_spinner) else normal_radius
        end_time = self._note_end_time(note)
        end_x = (
            x + (end_time - note.time) * self.velocity_at(note.time) * self.px_per_beat
            if end_time is not None and end_time > note.time
            else x
        )
        if note.is_slider and end_time is None:
            self._draw_fake_slider(painter, note, x, center_y, radius)
            return
        if end_x + radius < 0 or x - radius > self.width():
            return

        if note.is_spinner:
            fade = spinner_fade(self._preempt_ms(), note.time - self.current_time)
            if fade <= 0.0:
                return
            painter.save()
            painter.setOpacity(painter.opacity() * fade)
            warning = (
                self.skin.scaled("spinner-warning", round(normal_radius * 2))
                if self.skin.from_beatmap("spinner-warning") else None)
            if warning is not None:
                if self.current_time < note.time:
                    draw_pixmap_subpixel(
                        painter, warning, x - warning.width() / 2.0,
                        center_y - warning.height() / 2.0)
                painter.restore()
                return
            painter.setPen(Qt.NoPen)
            painter.setBrush(self.spinner_band_brush)
            painter.drawRoundedRect(
                QRectF(x, center_y - radius, max(1.0, end_x - x), radius * 2), radius, radius
            )
            pixmap = spinner_pixmap()
            if not pixmap.isNull():
                size = radius * 2
                draw_stretched(painter, QRectF(x - radius, center_y - radius, size, size), pixmap)
            painter.restore()
            return

        if note.is_slider:
            if self._has_been_hit(note):
                return
            red = active_uninherited_at(self.beat_points, note.time)
            ticks = [
                (x + (time_ms - note.time) * self.velocity_at(note.time) * self.px_per_beat,
                 tick_tint(time_ms, red.time, red.beat_length))
                for time_ms in drumroll_tick_times(
                    note, self.beat_points, self.timing_points, self.slider_multiplier)
                if time_ms > self.current_time
            ]
            body = roll_fade(end_time, self._preempt_ms(), self.current_time)
            head = self.current_time < end_time
            if body <= 0.0 and not head:
                return
            if self._draw_skinned_roll(
                painter, x, end_x, center_y, radius, note.is_finisher, ticks, body, head):
                return
            painter.save()
            painter.setOpacity(painter.opacity() * body)
            painter.setPen(self.note_pen)
            painter.setBrush(self.slider_brush)
            painter.drawRoundedRect(
                QRectF(x - radius, center_y - radius, max(2 * radius, end_x - x + 2 * radius), radius * 2),
                radius,
                radius,
            )
            self._draw_roll_ticks(painter, ticks, center_y, radius)
            painter.restore()
            return

        if self._has_been_hit(note):
            return
        alpha = self.hidden_alpha(x)
        if alpha <= 0.0:
            return
        if alpha < 1.0:
            painter.save()
            painter.setOpacity(painter.opacity() * alpha)
        draw_note_sprite(
            painter, self.kat_brush if note.is_kat else self.don_brush, self.note_pen,
            x, center_y, radius, self.skin,
            big=note.is_finisher or note.is_spinner,
        )
        if alpha < 1.0:
            painter.restore()

    def _draw_playfield(self, painter, center_y, normal_radius, big_radius, pulse) -> None:
        """The skin's playfield, back to front, under everything else.

        The bar, then the bar's kiai overlay, which pulses with the notes. A
        skin without a bar gets the built-in lane, the same per-element
        fallback the notes use.

        No `taiko-glow` or `lighting`: those are a bloom around the hit target,
        and nothing is being judged there. Kiai shows as the notes pulsing and
        the lane taking its kiai state, both of which say something.
        """
        if self.plain_stage:
            return
        width, height = self.width(), self.height()
        skin = self.skin
        bar = skin.stretched("taiko-bar-right", width, height)
        if bar is None:
            painter.fillRect(
                QRectF(0, center_y - big_radius * 1.2, width, big_radius * 2.4),
                self.lane_brush,
            )
            return

        painter.drawPixmap(QPointF(0.0, 0.0), bar)
        if pulse > 0.0:
            glow = skin.stretched("taiko-bar-right-glow", width, height)
            if glow is not None:
                opacity = painter.opacity()
                painter.setOpacity(opacity * pulse * KIAI_GLOW_STRENGTH)
                painter.drawPixmap(QPointF(0.0, 0.0), glow)
                painter.setOpacity(opacity)


    def _hit_ring(self) -> QPixmap | None:
        """The skin's `approachcircle` as ppy/osu `TaikoLegacyHitTarget` draws
        it: its own size, @2x counted as half, at HIT_TARGET_RING_SCALE of the
        200-unit playfield -- the same rule as the grey note under it."""
        return self.skin.natural("approachcircle", self.height() / PLAYFIELD_UNIT * HIT_TARGET_RING_SCALE)

    def _roll_height(self, element: str, diameter: int, big: bool = False) -> int:
        """A roll piece's drawn height, so its *ink* matches the head's.

        Skins pad the elements differently -- one real skin fills 0.83 of
        `taikohitcircle`'s box and 1.00 of `taiko-roll-end`'s -- so scaling both
        to the note diameter drew a cap visibly larger than the note it caps,
        with its yellow showing past the note's edge. Dividing by each one's own
        ink ratio makes them agree however a skin padded them.

        The track and the cap both, against the head they belong to. Only the
        cap used to be, so in a skin whose track and cap are padded alike
        (0.93 each, head 0.99) the cap stood 3px proud of the body above and
        below, 4-5px on a big roll (owner, 2026-10-24).
        """
        head_ink = self.skin.ink_height("taikobigcircle" if big else "taikohitcircle")
        ink = self.skin.ink_height(element)
        if ink <= 0.0:
            return diameter
        return max(1, round(diameter * head_ink / ink))

    def _draw_roll_ticks(self, painter, ticks, center_y, radius) -> None:
        """`sliderscorepoint` on each drumroll tick at `ticks` ((x, tint)),
        at the note art's scale -- a 128px source to the note's diameter --
        tinted as `tick_tint` says (None: the image's own colour). Without
        one, a small dot in that colour, or white."""
        if not ticks:
            return
        scale = radius * 2 / 128
        dots = {}
        painter.setPen(Qt.NoPen)
        for tick_x, tint in ticks:
            if tint not in dots:
                dots[tint] = self.skin.natural(
                    "sliderscorepoint", scale, colour=QColor(*tint) if tint else None)
            dot = dots[tint]
            if dot is not None:
                painter.drawPixmap(
                    QPointF(tick_x - dot.width() / 2.0, center_y - dot.height() / 2.0), dot)
            else:
                painter.setBrush(QColor(*tint) if tint else QColor(255, 255, 255))
                painter.drawEllipse(QPointF(tick_x, center_y), radius * 0.12, radius * 0.12)

    def _draw_skinned_roll(
        self, painter, x, end_x, center_y, radius, big: bool = False, ticks=(),
        body: float = 1.0, head: bool = True,
    ) -> bool:
        """A drumroll as its three skin pieces: head, stretched body, tail cap.

        `taikohitcircle` + `taiko-roll-middle` + `taiko-roll-end`, laid out the
        way the skinning wiki specifies them:

        * the head is the ordinary note circle in the drumroll's colour, which
          is what osu! does (`DrumRollCirclePiece` is a circle piece with the
          drumroll accent);
        * `taiko-roll-middle` is **1px wide, origin TopLeft** -- it is the
          track, meant to be stretched the length of the body rather than
          tiled, so it is drawn from the head's own x across the span;
        * `taiko-roll-end` is **64x128, origin TopLeft** -- "the end part of a
          roll". TopLeft, so it butts onto the far end of the track and reaches
          *past* it by its own width, exactly as the head reaches back past the
          start by its radius. Centred on the end (which is what this did) the
          roll came up half a radius short.

        A positive duration reaches here, however small -- a `+0.001` fake
        slider included. A negative one is drawn by `_draw_fake_slider`, with
        the same three pieces and a head that goes at the target.

        All three tint from the drumroll colour, multiplicatively, which is the
        blend mode the wiki gives for both roll pieces.

        Track, cap and ticks are drawn at `body` opacity, and the head only
        while `head` (see `roll_fade`).
        """
        diameter = round(radius * 2)
        cap = self._roll_height("taiko-roll-end", diameter, big)
        track = self._roll_height("taiko-roll-middle", diameter, big)
        middle = self.skin.scaled("taiko-roll-middle", track, self.slider_brush)
        if middle is None:
            return False
        painter.save()
        painter.setOpacity(painter.opacity() * body)
        body_end = max(end_x, x)
        if body_end > x:
            draw_stretched(
                painter, QRectF(x, round(center_y - track / 2.0), body_end - x, track), middle)
        tail = self.skin.scaled("taiko-roll-end", cap, self.slider_brush)
        if tail is not None:
            draw_pixmap_subpixel(painter, tail, body_end, center_y - tail.height() / 2.0)
        self._draw_roll_ticks(painter, ticks, center_y, radius)
        painter.restore()
        if not head:
            return True
        draw_note_sprite(
            painter, self.slider_brush, self.note_pen, x, center_y, radius,
            self.skin, big=big)
        return True

    def _draw_fake_slider(self, painter, note, x, center_y, radius) -> None:
        """A negative-duration fake slider, as osu! stable draws one (owner's
        reading of it, 2026-10-26):

        * `taiko-roll-end` sits at the head **minus** the length -- to its
          *left*, ahead of it -- and `taiko-roll-middle` reaches to its
          **right** by the same amount. At `-0.001` both collapse onto the head
          and it looks like an ordinary roll; at `-100` the cap is plainly in
          front of the head.
        * When the cap reaches the hit position the head is gone, and track
          and cap scroll on, fading as `roll_fade` says, until
          they have gone `FAKE_SLIDER_FREEZE_LENGTH` of slider length further;
          there they stop (`fake_slider_freeze`). Owner's stable test map,
          2026-10-28: a -200 at 3x stops with its track just right of the
          hit position, a -100 just left of it. A `-0.0001` one's cap lands
          with its head.
        * Nothing is drawn before the head comes on screen, so a long one
          (`-800`) has already lost its head by then.
        * **Pop-up** (`_pop_up`): one too fast to ever be on screen
          stands still by its length and fades in instead.

        All of it **to scale**: padding a short track to visibility would
        invent geometry the map does not have.
        """
        end_time = self._phantom_end_time(note)
        pop = self._pop_up(note)
        if pop is not None:
            x, pop_width, pop_alpha = pop
            if pop_alpha <= 0.0:
                return
        if end_time is None:
            return
        ahead = abs(end_time - note.time)
        speed = self.velocity_at(note.time) * self.px_per_beat
        opacity, landed = 1.0, False
        if pop is None:
            lands = note.time - ahead
            landed = self.current_time >= lands
            opacity = fake_roll_fade(note.time, lands, self._preempt_ms(), self.current_time)
            if landed and opacity <= 0.0 and self.current_time > note.time:
                return
            if (landed or self.current_time >= note.time) and self._fake_slider_body_blank(radius, note.is_finisher):
                return
            x += fake_slider_freeze(
                note.time, ahead, abs(note.length or 0.0) * (note.slides or 1), self.current_time) * speed
        if x - radius > self.width():
            return
        width = pop_width if pop is not None else ahead * speed
        if x + width < 0:
            return
        if pop is not None:
            painter.save()
            painter.setOpacity(painter.opacity() * pop_alpha)
            self._draw_fake_slider_parts(painter, note, x, center_y, radius, width, opacity, False)
            painter.restore()
            return
        self._draw_fake_slider_parts(painter, note, x, center_y, radius, width, opacity, landed)

    def _screen_spans(self) -> list[tuple[float, float, float, float, float]]:
        """Per note: (time, time its far end trails to, ms per scroll unit,
        how long before its time it shows if it is a pop-up, else -inf, when
        it is gone for good) -- what `_on_screen` needs, built once per edit.
        Keyed on the lists it reads, since tests and edits replace them."""
        key = (id(self.notes), len(self.notes), id(self._end_times),
               id(self._phantom_ends), id(self._velocities))
        if getattr(self, "_screen_spans_key", None) != key:
            spans = []
            fade_out = int(self._preempt_ms() * 2.0 / 3.0)
            for note in self.notes:
                inverse = 1.0 / max(1e-12, self.velocity_at(note.time))
                end = self._end_times.get(note.uid)
                phantom = self._phantom_ends.get(note.uid)
                trail = (end if end is not None and end > note.time
                         else note.time + abs(phantom - note.time) if phantom is not None
                         else note.time)
                lead = float("-inf")
                gone = float("inf")
                if phantom is not None:
                    gone = max(note.time, phantom + fade_out)
                elif end is None and not note.is_spinner and not note.is_slider:
                    gone = float(note.time)
                if phantom is not None and note.length is not None:
                    lead = self._pop_up_lead(note)
                spans.append((float(note.time), trail, inverse, lead, gone))
            self._screen_spans_key, self._screen_spans_cache = key, spans
            self._screen_blocks = [
                self._screen_block(spans[first:first + NOTE_BLOCK])
                for first in range(0, len(spans), NOTE_BLOCK)]
        return self._screen_spans_cache

    @staticmethod
    def _screen_block(spans) -> tuple[float, float, float, float, float, bool]:
        """The loosest of `_on_screen`'s bounds over a block of notes, taiko-rs's
        NoteBlock: (earliest a scrolling note can show before `ahead`, slowest
        inverse velocity, earliest a pop-up shows, latest trail, latest gone,
        whether any note has no upper bound but `gone`)."""
        return (
            min(2.0 * time - trail for time, trail, _inv, _lead, _gone in spans),
            max(inverse for _time, _trail, inverse, _lead, _gone in spans),
            min(time - lead for time, _trail, _inv, lead, _gone in spans),
            max(trail for _time, trail, _inv, _lead, _gone in spans),
            max(gone for _time, _trail, _inv, _lead, gone in spans),
            any(lead > float("-inf") or (gone < float("inf") and trail > time)
                for time, trail, _inv, lead, gone in spans),
        )

    def _on_screen(self, first: int, after_last: int, radius: float) -> list[int]:
        """Indexes in [first, after_last) `_draw_note` won't cull, a little
        generously. The time range is sized for the map's slowest note, so
        with a crawling one anywhere it holds the whole map, and drawing each
        just to cull it cost a frame."""
        if first >= after_last:
            return []
        ppb = self.px_per_beat
        hit = self._hit_x()
        ahead = (self.width() - hit + radius) / ppb
        behind = (hit + radius) / ppb
        now = self.current_time
        spans = self._screen_spans()
        reach_ahead, reach_behind = max(0.0, ahead), max(0.0, behind)
        shown: list[int] = []
        for block in range(first // NOTE_BLOCK, (after_last - 1) // NOTE_BLOCK + 1):
            lo_scroll, slowest, lo_pop, hi_trail, hi_gone, open_ended = self._screen_blocks[block]
            if (now > hi_gone
                    or (now < lo_scroll - reach_ahead * slowest and now < lo_pop)
                    or (not open_ended and now > hi_trail + reach_behind * slowest)):
                continue
            shown.extend(
                i for i in range(max(first, block * NOTE_BLOCK), min(after_last, (block + 1) * NOTE_BLOCK))
                for time, trail, inverse, lead, gone in (spans[i],)
                if now <= gone and (
                    time - (trail - time) - ahead * inverse <= now <= trail + behind * inverse
                    or time <= now + lead
                    or (gone < float("inf") and trail > time and now >= time - (trail - time))))
        return shown

    def _fake_slider_body_blank(self, radius: float, big: bool) -> bool:
        """Whether the skin's track and cap are both see-through (or absent
        with no stand-in -- there always is one, so absent is not blank)."""
        for element in ("taiko-roll-middle", "taiko-roll-end"):
            art = self.skin.scaled(element, self._roll_height(element, round(radius * 2), big), self.slider_brush)
            if art is None or not is_blank(art):
                return False
        return True

    def _pop_up_lead(self, note) -> float:
        """How long before its time a pop-up shows: |length| / (100 x
        SliderMultiplier x SV) beats of the music (see `_pop_up`).

        The music's beat is the red line the map goes back to after the
        pop-up's own 1ms one, not the map's most common: Kikuo - Gakkou o
        Yasunda Hi no Koto's 0.8 BPM gimmick lines outweigh its 80 BPM, and a
        75000ms "main beat" stood every pop-up in the lane 100x too long --
        hundreds of seconds, its fade long over before anyone saw it (owner,
        2026-11-05). On senpai, notice me! [w] it is the main beat for all
        1038 of them."""
        length = abs(note.length) * (note.slides or 1)
        sv = sv_at(self.timing_points, note.time)
        after = bisect_right(self._beat_times, note.time)
        beat = self.beat_points[after].beat_length if after < len(self.beat_points) else self._main_beat
        return length / (100.0 * max(0.01, self.slider_multiplier) * sv) * beat

    def _pop_up(self, note) -> tuple[float, float, float] | None:
        """A pop-up fake slider's (head x, body width, opacity), or None.

        The Pop-up gimmick (senpai, notice me! [w] 189511-191449, owner
        2026-10-28): stacks of long fake sliders, each on a 1ms red line, so
        its head is far too fast to ever be on screen. osu! stable shows the
        head standing still, farther out the longer it is (POP_UP_PER_LENGTH)
        -- lengths vary within a stack to spread them across the lane -- for
        |length| / (100 x SliderMultiplier x SV) of the map's main beats before
        its time (the mapping doc: "-100 at x1.00 disappears in exactly 1
        beat"), fading in from then over POP_UP_FADE_MS, and gone at its time
        with no fade out (owner, checked in stable). taiko-rs's `popup` is the
        same rule.
        """
        until = note.time - self.current_time
        if until <= 0:
            return None
        statics = self._pop_up_statics()
        static = statics[note.uid] if note.uid in statics else (
            self._pop_up_static(note) if note.is_slider and note.length is not None and note.length < 0
            else None)
        if static is None:
            return None
        x, width, lead = static
        return x, width, fade_from(lead, POP_UP_FADE_MS, until)

    def _pop_up_statics(self) -> dict[int, tuple[float, float, float] | None]:
        """uid -> (head x, body width, lead) of every pop-up, None for any
        other negative fake slider: all of
        `_pop_up` but the clock, built once per edit or resize. Read per object
        per frame, it was a third of a paint on Kikuo - Gakkou o Yasunda Hi no
        Koto's 4000 standing pop-ups."""
        key = (id(self.notes), len(self.notes), id(self._velocities), id(self.timing_points),
               self.width(), self._hit_x(), self.px_per_beat, self.slider_multiplier, self._main_beat)
        if getattr(self, "_pop_up_key", None) != key:
            self._pop_up_key = key
            self._pop_up_cache = {
                note.uid: self._pop_up_static(note) for note in self.notes
                if note.is_slider and note.length is not None and note.length < 0}
            self._pop_ups_any = any(self._pop_up_cache.values())
        return self._pop_up_cache

    def _pop_up_static(self, note) -> tuple[float, float, float] | None:
        speed = self.velocity_at(note.time) * self.px_per_beat
        if self.width() >= 16.0 * speed:
            return None
        beat = min(60000.0, max(6.0, active_uninherited_at(self.beat_points, note.time).beat_length))
        sv = min(10.0, max(0.1, sv_at(self.timing_points, note.time)))
        if duration_for_slider_length(abs(note.length) * (note.slides or 1), beat, sv, self.slider_multiplier) < 1.0:
            return None
        per = POP_UP_PER_LENGTH * (self.width() - self._hit_x())
        length = abs(note.length) * (note.slides or 1)
        x = self._hit_x() + max(0.0, length - POP_UP_FROM_LENGTH) * per
        return x, length * per, self._pop_up_lead(note)

    def _draw_fake_slider_parts(self, painter, note, x, center_y, radius, width, opacity, landed) -> None:
        """Track, cap and head of `_draw_fake_slider`, the head at `x`; no
        head once the cap has `landed`."""
        if opacity < 1.0:
            painter.save()
            painter.setOpacity(painter.opacity() * opacity)
        if width >= 0.5:
            height = self._roll_height("taiko-roll-middle", round(radius * 2), note.is_finisher)
            track = self.skin.scaled("taiko-roll-middle", height, self.slider_brush)
            if track is not None:
                draw_stretched(
                    painter, QRectF(x, round(center_y - height / 2.0), width, height), track)
            else:
                painter.setPen(Qt.NoPen)
                painter.setBrush(self.slider_brush)
                painter.drawRect(QRectF(x, center_y - radius, width, radius * 2))
        cap = self._roll_height("taiko-roll-end", round(radius * 2), note.is_finisher)
        tail = self.skin.scaled("taiko-roll-end", cap, self.slider_brush)
        if tail is not None:
            draw_pixmap_subpixel(painter, tail, x - width, center_y - tail.height() / 2.0)
        else:
            painter.setPen(self.note_pen)
            painter.setBrush(self.slider_brush)
            painter.drawEllipse(
                QPointF(x - width + radius / 2.0, center_y), radius, radius)
        if opacity < 1.0:
            painter.restore()
        if landed or self.current_time >= note.time:
            return
        draw_note_sprite(
            painter, self.slider_brush, self.note_pen, x, center_y, radius,
            self.skin, big=note.is_finisher,
        )
