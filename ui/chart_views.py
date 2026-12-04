"""The editor's time-axis views: the chart lane, the timing and density overview bars, and the frame each view sits in."""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from functools import lru_cache
from PySide6.QtCore import QEvent, QLine, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCursor,
    QRegion,
    QLinearGradient,
    QColor,
    QFont,
    QFontMetrics,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget
from ui.motion import paint_living_rim, tick_while_shown
from app.i18n import tr
from app.settings import NOTE_OPACITY_DEFAULT_PERCENT, NOTE_OPACITY_MIN_PERCENT
from ui import theme
from osu_io.timing import (
    TimingPoint,
    active_uninherited_at,
    kiai_spans,
    sorted_by_time,
    sv_at,
    uninherited_points,
)
from chart.time_axis import TimeAxisMixin, osu_snap_ms
from chart.gimmick_session import FAKE_SLIDER_MAX_LENGTH
from ui.common import (
    break_periods,
    combo_numbers,
    draw_vertical_lines,
    ACCENT_PINK,
    DON_COLOR,
    DRUMROLL_COLOR,
    KAT_COLOR,
    SLIDER_MULTIPLIER_ASSUMED,
    TAIKO_STRONG_SCALE,
    draw_note_sprite,
    duration_for_slider_length,
    equalize_button_widths,
    most_common_beat_length,
    spinner_pixmap,
    paint_view_ground,
    view_ground,
)


@lru_cache(maxsize=None)
def value_label_font(base: QFont) -> QFont:
    """The numbers drawn on a layer -- SV, volume, BPM -- in the approved
    mockup's 11px bold app font, rather than the painter's default."""
    font = QFont(base)
    font.setPixelSize(11)
    font.setBold(True)
    return font


def tick_kind(position_in_beat: int, divisor: int) -> str:
    """Which tick style a grid line at `position_in_beat` of `divisor` gets."""
    if position_in_beat == 0:
        return "beat"
    if divisor % 2 == 0 and position_in_beat == divisor // 2:
        return "half"
    if divisor % 4 == 0 and position_in_beat % (divisor // 4) == 0:
        return "quarter"
    if divisor % 8 == 0 and position_in_beat % (divisor // 8) == 0:
        return "eighth"
    for prime, kind in ((3, "third"), (5, "fifth"), (7, "seventh"), (11, "eleventh"), (13, "thirteenth")):
        if divisor % prime == 0:
            return kind
    return "other"


def divisors_descending(divisor: int) -> tuple[int, ...]:
    """`divisor`'s own divisors, coarsest last -- the grids that are subsets of it.

    `_draw_snap_grid` walks this to find the finest division that is still
    wide enough to see. Halving instead would take 1/12 to 1/6 to 1/3 and then
    to 1.5, which is not a division of the beat at all.
    """
    return tuple(d for d in range(divisor, 0, -1) if divisor % d == 0)


def shift_is_held() -> bool:
    """Is Shift physically down **now**, outside of an event?

    `QApplication.keyboardModifiers()` is not that: it is the modifier state as
    of the last event Qt processed, and it goes stale. A Shift release that
    lands while this window is not focused, or that a shortcut consumes, leaves
    it reporting Shift held until some later key event happens to correct it --
    so one tap of Shift turned every note placed afterwards into a finisher,
    which is what "it should be hold" was. `queryKeyboardModifiers` asks the
    platform for the real state instead.

    **Inside a mouse handler, use the event's own modifiers.** Those are the
    truth at the instant of the click and cannot go stale; OR-ing the cached
    global into them is what let the stale bit through in the first place.
    """
    return bool(QApplication.queryKeyboardModifiers() & Qt.ShiftModifier)


def extract_timing_points(document) -> list[TimingPoint]:
    """Uninherited (BPM) points only, sorted by time.

    The snap grid and every beat calculation work in whole beats, so inherited
    SV points are deliberately excluded here. Use document.timing_points when
    SV matters.
    """
    return uninherited_points(sorted_by_time(document.timing_points))


def active_timing(
    timing_points: list[TimingPoint],
    time_ms: float,
) -> TimingPoint:
    return active_uninherited_at(timing_points, time_ms)


def editor_timeline_metadata(document) -> tuple[list[int], int | None]:
    """Bookmarks and PreviewTime for the timing overview bar.

    Bookmarks live in [Editor], but PreviewTime lives in [General]. Reading both
    from [Editor] meant preview_time was always None, so the yellow PreviewTime
    marker never appeared for any real beatmap. [Editor] is still accepted for
    PreviewTime in case some editor writes it there.
    """
    section=""; bookmarks=[]; preview_time=None
    for line in document.lines:
        raw=line.rstrip("\r\n"); stripped=raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section=stripped[1:-1]; continue
        if section=="Editor" and raw.startswith("Bookmarks:"):
            for value in raw.split(":",1)[1].split(","):
                try: bookmarks.append(max(0,round(float(value.strip()))))
                except ValueError: pass
        elif section in ("General","Editor") and raw.startswith("PreviewTime:"):
            try:
                value=round(float(raw.split(":",1)[1].strip()))
                preview_time=value if value>=0 else None
            except ValueError: pass
    return sorted(set(bookmarks)),preview_time


def kiai_ranges(document, duration_ms: int) -> list[tuple[int, int]]:
    return kiai_spans(document.timing_points, duration_ms)


def is_fake_slider(note) -> bool:
    """A drumroll with no playable duration: drawn, never hittable.

    The threshold is `gimmick_session.FAKE_SLIDER_MAX_LENGTH`, shared with the
    config that writes them, so what the toolbox can produce is exactly what
    the layer will admit. Exposed as `MainWindow.is_fake_slider` too, which is
    the name it has been reached by; the definition lives here because the
    editor timeline needs it and is built long before that class.
    """
    return (
        note.is_slider and note.length is not None
        and note.length <= FAKE_SLIDER_MAX_LENGTH
    )


_show_combo = True


def set_show_combo(on: bool) -> None:
    """Settings' "Show combo numbers". Here, with a setter, because a
    `global` in gui.py would rebind only gui's copy of the name."""
    global _show_combo
    _show_combo = bool(on)


COMBO_STEPS = (1, 2, 5, 10, 25, 50, 100)


def combo_step(pixels_per_object: float, label_px: float) -> int:
    """The smallest step whose labels do not touch. Numbering 1 and every
    `step`th, rather than whichever notes happen to have room, keeps the same
    notes labelled while the view scrolls."""
    for step in COMBO_STEPS:
        if pixels_per_object * step >= label_px:
            return step
    return COMBO_STEPS[-1]


class TimelineGameplay(TimeAxisMixin, QWidget):
    RANGE_TOOLS = ("function", "convert", "kiai")

    selection_changed = Signal(object)
    selection_finalized = Signal(object)
    seek_requested = Signal(float)
    snap_changed_by_wheel = Signal(int)
    note_place_requested = Signal(str, float, bool, bool)
    note_place_with_duration_requested = Signal(str, float, float, bool, bool)
    note_duration_edit_requested = Signal(int, float)
    note_length_edit_requested = Signal(int)
    note_delete_requested = Signal(int)
    notes_delete_requested = Signal(object)
    zoom_changed = Signal(float)
    timing_line_edit_requested = Signal(int)
    timing_lines_delete_requested = Signal(object)
    timing_function_range_requested = Signal(float, float)
    objects_move_requested = Signal(object, object, float)

    DESIGN_HEIGHT = 180
    MIN_HEIGHT = 80
    DEFAULT_VIEW_HEIGHT = 120

    NOTE_HEIGHT_FRACTIONS = (0.204, 0.141)
    NOTE_RADIUS_MAX = 25.0
    GIMMICK_NOTE_HEIGHT_FRACTIONS = (0.22, 0.15)
    GIMMICK_NOTE_RADIUS_MAX = 31.0
    FINISHER_ENLARGE = 1.33

    def __init__(self) -> None:
        super().__init__()

        self.notes = []
        self.note_times: list[int] = []
        self.note_combo: list[int] = []
        self._max_extend_ms = 0.0
        self.timing_points: list[TimingPoint] = []
        self._timing_times: list[float] = []
        self._sv_points: list[TimingPoint] = []
        self.slider_multiplier = SLIDER_MULTIPLIER_ASSUMED
        self.selected: set[int] = set()
        self.selected_timing_uids: set[int] = set()
        self.object_filter = None
        self.show_timing_lines = False
        self.timing_edit_enabled = False
        self.timing_dialog_enabled = False
        self.timing_delete_enabled = False
        self.timing_line_times: set[int] | None = None
        self.timing_line_times_for = None
        self.ghost_style = "note"
        self.multi_run: tuple[int, int, int, int] | None = None
        self.show_bpm_labels = False
        self.foreign_times: set[int] = set()
        self.foreign_times_for = None
        self.gimmick_times: set[int] = set()
        self.gimmick_times_for = None
        self.shiny_times: set[int] = set()
        self.shiny_times_for = None
        self.split_rows = False

        self.current_time = 0.0
        self.window_ms = 2000.0
        self.snap_divisor = 4
        self.symmetric = False
        self.editor_view = False
        self.tool = "select"
        self.new_combo = False
        self.finisher = False

        self.drag_start_x: float | None = None
        self.drag_anchor_time: float | None = None
        self.drag_mouse_x = 0.0
        self.wheel_accumulator = 0.0
        self.alt_wheel_accumulator = 0.0
        self.last_rendered_time = -1.0
        self.auto_scroll_timer = QTimer(self)
        self.auto_scroll_timer.setInterval(16)
        self.auto_scroll_timer.timeout.connect(self._auto_scroll_selection)
        self.is_playing = False

        self.setMouseTracking(True)
        self._hover_time: float | None = None
        self._hover_y: float | None = None
        self._drag_y: float | None = None
        self._band_base: tuple[set, set] | None = None
        self._move_clicked: tuple = (None, None)

        self._placing_tool: str | None = None
        self._placing_start_time: float | None = None
        self._placing_end_time: float | None = None
        self._resizing_note = None
        self._resize_new_end_time: float | None = None
        self.move_enabled = False
        self.note_length_dialog_enabled = False
        self.move_requires_selection = False
        self._move_note_uids: list[int] = []
        self._move_point_uids: list[int] = []
        self._move_origin: float | None = None
        self._move_anchor_time = 0.0
        self._move_delta = 0.0
        self._move_snaps = True
        self._move_fallback: tuple | None = None

        self.don_brush = QColor(*DON_COLOR, 180)
        self.kat_brush = QColor(*KAT_COLOR, 180)
        self.slider_brush = QColor(*DRUMROLL_COLOR, 180)
        self.skin = None
        self.ghost_don_brush = QColor(*DON_COLOR, 90)
        self.ghost_kat_brush = QColor(*KAT_COLOR, 90)
        self.ghost_slider_brush = QColor(*DRUMROLL_COLOR, 90)
        self.shiny_brush = QColor(255, 254, 245, 235)
        self.ghost_shiny_brush = QColor(255, 254, 245, 120)
        self.spinner_band_brush = QColor(190, 195, 205, 70)
        self.spinner_edge_pen = QPen(QColor(220, 226, 236, 170), 2)
        self._base_note_alphas = {
            name: getattr(self, name).alpha() for name in (
                "don_brush", "kat_brush", "slider_brush",
                "ghost_don_brush", "ghost_kat_brush", "ghost_slider_brush",
                "shiny_brush", "ghost_shiny_brush", "spinner_band_brush",
            )
        }
        self.restyle_pens()

        self.setMinimumHeight(self.MIN_HEIGHT)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)

    def restyle_pens(self) -> None:
        """The view's pens, built once rather than per tick per frame. The
        chart's whites go through `theme.screen`: on NSO's pink lanes a white
        barline or outline is violet. Rebuilt on a theme switch (retheme).
        """
        self.ghost_pen = QPen(theme.screen_rgba(255, 255, 255, 110), 2)
        self.normal_note_pen = QPen(theme.screen_rgba(255, 255, 255, 220), 2)
        self.selected_note_pen = QPen(theme.screen_rgba(255, 220, 110, 235), 3)
        self.baseline_pen = QPen(theme.screen("#7a8492"), 2)
        self.bpm_label_pen = QPen(theme.screen_rgba(225, 230, 240, 200), 1)
        self.label_font = value_label_font(self.font())
        self.cursor_pen = QPen(theme.screen("#ffffff"), 3)
        self.timing_line_pen = QPen(QColor(255, 90, 90, 235), 2)
        self.timing_line_ref_pen = QPen(QColor(255, 90, 90, 90), 1)
        self.timing_line_ghost_pen = QPen(QColor(255, 90, 90, 110), 2, Qt.DashLine)
        self._tick_styles = {
            "beat": (QPen(theme.screen("#f2f2f2"), 2), 32),
            "half": (QPen(QColor("#ff5151"), 2), 24),
            "quarter": (QPen(QColor("#4b9cff"), 1), 18),
            "eighth": (QPen(theme.screen("#f2d34f"), 1), 12),
            "third": (QPen(QColor("#b578ff"), 1), 16),
            "fifth": (QPen(theme.screen("#f2d34f"), 1), 14),
            "seventh": (QPen(theme.screen("#55d6be"), 1), 12),
            "eleventh": (QPen(QColor("#ff9f40"), 1), 12),
            "thirteenth": (QPen(theme.screen("#8bd1ff"), 1), 12),
            "other": (QPen(QColor("#738098"), 1), 10),
        }
        self.beat_line_pen = QPen(theme.screen_rgba(255, 255, 255, 70), 1)
        self._min_tick_spacing_px = max(
            pen.width() for pen, _height in self._tick_styles.values()
        ) + 1

    def _draw_skinned_roll_body(self, painter, x, end_x, center_y, radius) -> bool:
        """A drumroll's stretched body and its tail cap, from the skin.

        The head is not drawn here: every note in this view goes through one
        `draw_note_sprite` call below, and a drumroll's head is that call with
        the drumroll colour. Returns whether the skin supplied the art, so the
        caller can fall back to its own bar.

        The alpha the view draws notes at is carried as painter opacity, the
        same way `draw_note_sprite` carries it -- these layers are deliberately
        translucent so the snap grid reads through them, and skin art is opaque.
        """
        skin = self.skin
        if skin is None:
            return False
        diameter = round(radius * 2)
        fill = self.slider_brush
        middle = skin.scaled("taiko-roll-middle", diameter,
                             QColor(fill.red(), fill.green(), fill.blue()))
        if middle is None:
            return False
        previous = painter.opacity()
        painter.setOpacity(previous * fill.alphaF())
        body_end = max(end_x, x)
        if body_end > x:
            painter.drawPixmap(
                QRectF(x, center_y - radius, body_end - x, radius * 2),
                middle, QRectF(middle.rect()),
            )
        tail = skin.scaled("taiko-roll-end", diameter,
                           QColor(fill.red(), fill.green(), fill.blue()))
        if tail is not None:
            painter.drawPixmap(
                QPointF(body_end, center_y - tail.height() / 2.0), tail)
        painter.setOpacity(previous)
        return True

    def set_note_opacity(self, percent: float) -> None:
        """Scale every note fill's alpha; NOTE_OPACITY_DEFAULT_PERCENT is the
        built-in look, and 100 draws them solid.

        The ghosts and the spinner band scale with the notes rather than being
        pinned, because what they are is "fainter than a note" -- holding them
        still while the notes went solid would have inverted that.
        """
        scale = max(NOTE_OPACITY_MIN_PERCENT, float(percent)) / NOTE_OPACITY_DEFAULT_PERCENT
        for name, alpha in self._base_note_alphas.items():
            getattr(self, name).setAlpha(max(1, min(255, round(alpha * scale))))
        self.update()

    def load_document(self, document) -> None:
        self.refresh_notes(document)
        self.current_time = float(
            self.notes[0].time if self.notes else 0
        )
        self.selected.clear()
        self.update()

    def refresh_notes(self, document) -> None:
        """Re-read notes/timing after an edit, without resetting cursor or selection.

        Placing or deleting a note must not jump the view back to the first
        note or clear the current selection the way a fresh load_document
        would.
        """
        if self.object_filter is None:
            self.notes = document.hit_objects
        else:
            self.notes = [note for note in document.hit_objects if self.object_filter(note)]
        if self.timing_line_times_for is not None:
            self.timing_line_times = self.timing_line_times_for(document)
        self.note_times = [note.time for note in self.notes]
        breaks = break_periods(getattr(document, "lines", ())) if self.object_filter is None else ()
        self.note_combo = ([number for number, _note in combo_numbers(self.notes, breaks)]
                           if self.object_filter is None else [])
        if self.foreign_times_for is not None:
            self.foreign_times = self.foreign_times_for(document)
        if self.gimmick_times_for is not None:
            self.gimmick_times = self.gimmick_times_for(document)
        if self.shiny_times_for is not None:
            self.shiny_times = self.shiny_times_for(document)
        if self.kiai_bands_for is not None:
            self.kiai_bands = self.kiai_bands_for(document)
        else:
            self.set_kiai_from(document.timing_points)
        self.timing_points = extract_timing_points(document)
        self._timing_times = [point.time for point in self.timing_points]
        self._sv_points = sorted_by_time(document.timing_points)
        self.slider_multiplier = document.slider_multiplier
        self.selected_timing_uids &= {point.uid for point in self.timing_points}
        self._max_extend_ms = 0.0
        for note in self.notes:
            if note.is_slider or note.is_spinner:
                end = self._note_end_time(note)
                if end is not None:
                    self._max_extend_ms = max(self._max_extend_ms, end - note.time)
        self.update()

    def set_tool(self, tool: str) -> None:
        self.tool = tool
        self.update()

    def set_new_combo(self, value: bool) -> None:
        self.new_combo = bool(value)
        self.update()

    def set_finisher(self, value: bool) -> None:
        self.finisher = bool(value)
        self.update()

    def set_snap_divisor(self, divisor: int) -> None:
        """Change the grid, not the playhead.

        Alt+wheel routes here through `snap_changed_by_wheel` on every open
        view, and this used to re-snap `current_time` onto the new grid and
        broadcast a seek -- so switching 1/4 to 1/3 physically moved every
        view's playhead. Looking at a different grid is not a request to
        move: the playhead self-corrects on the very next wheel notch anyway,
        since `wheel_seek_time` snaps from wherever `current_time` currently
        is before stepping, so sitting off-grid between notches costs
        nothing. Matches `SVEditorView.set_snap_divisor` and
        `GameplayViewerView.set_snap_divisor`, which never snapped here either.
        """
        self.snap_divisor = divisor
        self.update()

    def set_symmetric(self, symmetric: bool, editor_view: bool | None = None) -> None:
        self.symmetric = symmetric
        self.editor_view = symmetric if editor_view is None else editor_view
        self.update()

    def note_radii(self) -> tuple[float, float]:
        """(normal, finisher) drawn note radius, derived from the view height.

        One place, because the painter and the hit test both need it and a
        note you can see but not grab is the bug that comes of them drifting.

        Sized from the view, not typed: the gimmick page shows six layers as
        short bands, and a fixed 42px finisher there is taller than the band it
        sits in -- it spills past the edges and stops reading as centred on the
        baseline. Full-height views are unchanged, since they clamp at the
        sizes these used to be fixed at. A split layer halves it again: it
        draws two rows of objects instead of one, and at the full radius the
        two overlap and the pair reads as a single smear.

        The finisher ratio here is **not** the ruleset's. `TAIKO_STRONG_SCALE`
        (1.538x) is what a player sees and is what `GameplayViewerView` draws;
        on a timestamp row that far apart reads as two different kinds of
        object rather than one note and its louder twin, and the normal note
        has to shrink to absurdity for the big one to fit. `EDITOR_STRONG_SCALE`
        puts the normal note at 75% of the big one, which is the proportion the
        editor is read at. The gimmick page's bands keep
        the ruleset ratio along with their own sizes. No second cap on the
        finisher: `normal` is already capped.
        """
        fractions, ceiling = (
            (self.GIMMICK_NOTE_HEIGHT_FRACTIONS, self.GIMMICK_NOTE_RADIUS_MAX)
            if getattr(self, "gimmick_layer", None) is not None
            else (self.NOTE_HEIGHT_FRACTIONS, self.NOTE_RADIUS_MAX)
        )
        normal = min(ceiling, self.height() * fractions[bool(self.split_rows)])
        strong = (
            TAIKO_STRONG_SCALE
            if getattr(self, "gimmick_layer", None) is not None
            else EDITOR_STRONG_SCALE
        )
        return normal, normal * strong * self.FINISHER_ENLARGE

    def _note_near_x(self, x: float, radius_px: float | None = None, y: float | None = None):
        """Nearest note whose drawn circle covers `x`, for grabbing and deleting.

        The reach is the note's **own body**, not a fixed number: a normal note
        is drawn at up to 31px and a finisher at up to 42, so a flat 20 meant
        the outer two thirds of every circle looked grabbable and was not --
        which is what "you have to click exactly on the millisecond" was. A
        finisher is bigger on screen and is now bigger to grab, which is the
        point of drawing it bigger.

        `radius_px` overrides that for a caller that wants a fixed reach.

        `y` matters on a split layer and nowhere else. There the two rows hold
        two different structures a millisecond apart -- the same pixel column
        at any zoom the layer is readable at -- so the row the click landed in
        is the only thing that says which of them was meant. Without it the
        scan returned whichever came first in the document, and grabbing the
        fake slider drawn on the upper row dragged the shiny note under it
        (and the other way round).
        """
        wants_lower = None if y is None or not self.split_rows else y > self._baseline_y()
        normal_radius, finisher_radius = self.note_radii()
        best = None; best_distance = None
        for note in self.notes:
            if wants_lower is not None and (round(note.time) in self.shiny_times) != wants_lower:
                continue
            reach = radius_px if radius_px is not None else (
                finisher_radius if (note.is_finisher or note.is_spinner) else normal_radius
            )
            distance = abs(self.x_for_time(note.time) - x)
            if note.is_spinner and self._on_spinner_band(note, x):
                distance = 0.0
            if distance <= reach and (best_distance is None or distance < best_distance):
                best = note; best_distance = distance
        return best

    def _on_spinner_band(self, note, x: float) -> bool:
        """Whether x falls between a spinner's start and end, where its band is drawn."""
        end = self._note_end_time(note)
        return end is not None and self.x_for_time(note.time) <= x <= self.x_for_time(end)

    def _note_end_time(self, note) -> float | None:
        """End time of a slider or spinner, for edge hit-testing and resize."""
        if note.is_spinner:
            return float(note.end_time) if note.end_time is not None else None
        if note.is_slider and note.length is not None and note.slides is not None:
            timing = active_timing(self.timing_points, note.time)
            sv = sv_at(self._sv_points, note.time)
            duration = duration_for_slider_length(
                note.length * note.slides, timing.beat_length, sv, self.slider_multiplier,
            )
            return note.time + duration if duration > 0 else None
        return None

    def _extendable_note_near_edge(self, x: float, radius_px: float = 16.0):
        """A slider/spinner whose right (end-time) edge is near x, for resize-by-drag."""
        best = None; best_distance = None
        for note in self.notes:
            if not (note.is_slider or note.is_spinner):
                continue
            end = self._note_end_time(note)
            if end is None:
                continue
            distance = abs(self.x_for_time(end) - x)
            if distance <= radius_px and (best_distance is None or distance < best_distance):
                best = note; best_distance = distance
        return best

    def mousePressEvent(self, event) -> None:
        if event.button()==Qt.RightButton:
            if self.drag_anchor_time is not None and self._press_is_on_timing_bar(
                event.globalPosition().toPoint()
            ):
                self._bar_scrubbing = True
                self.current_time = self._time_on_timing_bar(event.globalPosition().toPoint())
                self.seek_requested.emit(self.current_time)
                self.drag_mouse_x = self.x_for_time(self.current_time)
                self._update_drag_selection()
                event.accept()
                return
            note = self._note_near_x(event.position().x(), y=event.position().y())
            if note is not None and note.original_index in self.selected and self._delete_selection():
                event.accept()
                return
            if note is not None:
                self.note_delete_requested.emit(note.uid)
                event.accept()
                return
            if self.timing_edit_enabled:
                point = (
                    self._gimmick_centre_near_x(event.position().x())
                    or self._timing_point_near_x(event.position().x())
                )
                if point is not None and not (
                    point.uid in self.selected_timing_uids and self._delete_selection()
                ):
                    self.timing_lines_delete_requested.emit([point.uid])
            elif self.timing_delete_enabled:
                point = self._timing_point_near_x(event.position().x())
                if point is not None:
                    self.timing_lines_delete_requested.emit([point.uid])
            event.accept()
            return
        if event.button()!=Qt.LeftButton:
            return

        if self.tool in self.RANGE_TOOLS:
            self.drag_start_x = event.position().x()
            self.drag_mouse_x = self.drag_start_x
            self.drag_anchor_time = self.time_for_x(self.drag_start_x)
            self._drag_y = None
            self.grabMouse()
            self.update()
            event.accept()
            return

        if self.tool in ("slider", "spinner"):
            existing = self._extendable_note_near_edge(event.position().x())
            if existing is not None:
                self._resizing_note = existing
                self._resize_new_end_time = self._note_end_time(existing)
                self.grabMouse()
                event.accept()
                return
            snapped = self.snap_ms(self.time_for_x(event.position().x()))
            self._placing_tool = self.tool
            self._placing_start_time = snapped
            self._placing_end_time = snapped
            self.grabMouse()
            event.accept()
            return

        if self.tool != "select":
            time_ms = self.snap_ms(self.time_for_x(event.position().x()))
            big = bool(event.modifiers() & Qt.ShiftModifier) or self.finisher
            grabbed = (
                self._note_near_x(event.position().x(), y=event.position().y())
                if self.move_enabled else None
            )
            if grabbed is not None:
                self._begin_move(grabbed, None, event.position().x())
                self._move_fallback = (self.tool, time_ms, self.new_combo, big)
                event.accept()
                return
            self.note_place_requested.emit(self.tool, time_ms, self.new_combo, big)
            event.accept()
            return

        existing = self._extendable_note_near_edge(event.position().x())
        if existing is not None:
            self._resizing_note = existing
            self._resize_new_end_time = self._note_end_time(existing)
            self.grabMouse()
            event.accept()
            return

        if self.move_enabled:
            grabbed_note = self._note_near_x(event.position().x(), y=event.position().y())
            grabbed_point = (
                self._timing_point_near_x(event.position().x())
                if grabbed_note is None and self.timing_edit_enabled else None
            )
            on_body = grabbed_note is not None and self._press_is_on_note_body(
                grabbed_note, event.position().x(), event.position().y())
            if self.move_requires_selection and not on_body and not (
                (grabbed_note is not None and grabbed_note.original_index in self.selected)
                or (grabbed_point is not None and grabbed_point.uid in self.selected_timing_uids)
            ):
                grabbed_note = grabbed_point = None
            if grabbed_note is not None or grabbed_point is not None:
                self._begin_move(grabbed_note, grabbed_point, event.position().x())
                event.accept()
                return

        if event.modifiers() & Qt.ControlModifier:
            self._band_base = (set(self.selected), set(self.selected_timing_uids))
        else:
            self._band_base = None
            if self.selected:
                self.selected.clear()
                self.selection_changed.emit(set())
        self.drag_start_x=event.position().x(); self.drag_mouse_x=self.drag_start_x
        self._drag_y = event.position().y()
        self.drag_anchor_time=self.time_for_x(self.drag_start_x); self.grabMouse(); self.auto_scroll_timer.start(); self.update()
    def _begin_move(self, note, point, x: float) -> None:
        """Start a select-tool drag of whatever the click landed on.

        Grabbing something that is part of the current selection moves the whole
        selection; grabbing something outside it moves that alone and leaves the
        selection untouched -- the same rule every editor uses, and the one that
        makes "select a run of barlines, then shift all of them" possible.
        """
        if point is not None:
            point = self._gimmick_centre_near_x(x) or point
        in_selection = (
            note is not None and note.original_index in self.selected
            or point is not None and point.uid in self.selected_timing_uids
        )
        self._move_clicked = (note, point)
        if in_selection:
            self._move_note_uids = [n.uid for n in self.selected_notes()]
            self._move_point_uids = sorted(self.selected_timing_uids)
        else:
            self._move_note_uids = [note.uid] if note is not None else []
            self._move_point_uids = [point.uid] if point is not None else []
        self._move_origin = float(note.time if note is not None else point.time)
        self._move_snaps = note is not None or (
            point is not None and round(point.time) in self.gimmick_times
        )
        self._move_anchor_time = self.time_for_x(x)
        self._move_delta = 0.0
        self.grabMouse()
        self.update()

    def _update_move(self, x: float) -> None:
        """Land the *grabbed* object on a position and shift everything by that.

        Positioning the grabbed object rather than the cursor: otherwise the
        offset would depend on where inside the object the drag started, and a
        structure could never be landed exactly on a division.

        The grid for a note, whole milliseconds for a red line -- see
        `_begin_move`.
        """
        if self._move_origin is None:
            return
        wanted = self._move_origin + (self.time_for_x(x) - self._move_anchor_time)
        target = self.snap_ms(wanted) if self._move_snaps else round(wanted)
        self._move_delta = max(-self._move_origin, target - self._move_origin)
        self.update()

    def _finish_move(self, toggle: bool = False) -> None:
        self.releaseMouse()
        delta = self._move_delta
        note_uids, point_uids = self._move_note_uids, self._move_point_uids
        fallback = self._move_fallback
        self._move_note_uids = []
        self._move_point_uids = []
        self._move_origin = None
        self._move_delta = 0.0
        self._move_fallback = None
        if delta and (note_uids or point_uids):
            self.objects_move_requested.emit(note_uids, point_uids, delta)
        elif fallback is not None:
            self.note_place_requested.emit(*fallback)
        elif note_uids or point_uids:
            grabbed = set(note_uids)
            indexes = {
                note.original_index for note in self.notes if note.uid in grabbed
            }
            if toggle:
                note, point = self._move_clicked
                self.selected ^= {note.original_index} if note is not None else set()
                self.selected_timing_uids ^= {point.uid} if point is not None else set()
            else:
                self.selected = indexes
                self.selected_timing_uids = set(point_uids)
            self.selection_changed.emit(set(self.selected))
        self.update()

    def _update_drag_selection(self) -> None:
        if self.drag_anchor_time is None: return
        a,b=sorted((self.drag_anchor_time,self.time_for_x(self.drag_mouse_x)))
        first,last=bisect_left(self.note_times,a),bisect_right(self.note_times,b)
        lower = self._selection_row()
        self.selected={
            n.original_index for n in self.notes[first:last]
            if lower is None or (round(n.time) in self.shiny_times) == lower
        }
        if self.timing_edit_enabled:
            self.selected_timing_uids = {
                point.uid
                for point in self.timing_points
                if a <= point.time <= b and self._owns_timing_point(point)
            }
        if self._band_base is not None:
            self.selected |= self._band_base[0]
            self.selected_timing_uids |= self._band_base[1]
        self.selection_changed.emit(set(self.selected)); self.update()
    def mouseMoveEvent(self,event) -> None:
        if self._bar_scrubbing:
            self.current_time = self._time_on_timing_bar(event.globalPosition().toPoint())
            self.seek_requested.emit(self.current_time)
            self.drag_mouse_x = self.x_for_time(self.current_time)
            self._update_drag_selection()
            return
        if self._move_origin is not None:
            self._update_move(event.position().x())
            return
        if self._placing_tool is not None:
            snapped = max(
                self._placing_start_time,
                self.snap_ms(self.time_for_x(event.position().x())),
            )
            self._placing_end_time = snapped
            self.update()
            return
        if self._resizing_note is not None:
            minimum = self._resizing_note.time + 20.0
            snapped = max(minimum, self.snap_ms(self.time_for_x(event.position().x())))
            self._resize_new_end_time = snapped
            self.update()
            return
        if self.drag_anchor_time is not None:
            self.drag_mouse_x=event.position().x(); self._update_drag_selection()
            return
        self._hover_time = self.time_for_x(event.position().x())
        self._hover_y = event.position().y()
        self.update()

    def _selection_row(self, y: float | None = None) -> bool | None:
        """The row `y` (default: the band's start) is in on a split layer --
        True for the lower one -- or None where selection spans the whole view:
        off a split layer, with Shift held, or with no y to go by."""
        y = self._drag_y if y is None else y
        if not self.split_rows or y is None or shift_is_held():
            return None
        return y > self._baseline_y()

    def _row_span(self, y: float | None) -> tuple[float, float]:
        """(top, bottom) of what `_selection_row(y)` covers."""
        lower = self._selection_row(y)
        if lower is None:
            return 0.0, float(self.height())
        middle = float(self._baseline_y())
        return (middle, float(self.height())) if lower else (0.0, middle)

    def cursor_line_span(self) -> tuple[float, float]:
        return self._row_span(self._drag_y if self.drag_anchor_time is not None else self._hover_y)

    def leaveEvent(self, event) -> None:
        """Hand the readout back to the playhead when the cursor leaves."""
        self._hover_time = None
        super().leaveEvent(event)
        self.update()

    def _auto_scroll_selection(self) -> None:
        if self.drag_anchor_time is None: self.auto_scroll_timer.stop(); return
        if self.auto_scroll_step(self.drag_mouse_x): self._update_drag_selection()
    def _delete_selection(self) -> bool:
        """Delete and right click on a selected object. Editor-page views
        only: the shared Fancy Arranger timeline (symmetric=False) is a
        transform-selection surface, where this would destroy notes someone
        was only trying to arrange. False when nothing was deleted."""
        if not self.editor_view or not (self.selected or self.selected_timing_uids):
            return False
        if self.selected:
            self.notes_delete_requested.emit([note.uid for note in self.selected_notes()])
        if self.selected_timing_uids:
            self.timing_lines_delete_requested.emit(sorted(self.selected_timing_uids))
        return True

    def mouseReleaseEvent(self,event) -> None:
        if event.button() == Qt.RightButton:
            self._bar_scrubbing = False
            event.accept()
            return
        if self._move_origin is not None:
            self._finish_move(toggle=bool(event.modifiers() & Qt.ControlModifier))
            return
        if self._placing_tool is not None:
            self.releaseMouse()
            tool = self._placing_tool
            start = self._placing_start_time
            end = max(start, self._placing_end_time if self._placing_end_time is not None else start)
            big = bool(event.modifiers() & Qt.ShiftModifier) or self.finisher
            self._placing_tool = None
            self._placing_start_time = None
            self._placing_end_time = None
            self.note_place_with_duration_requested.emit(tool, start, end, self.new_combo, big)
            self.update()
            return
        if self._resizing_note is not None:
            self.releaseMouse()
            note = self._resizing_note
            new_end = self._resize_new_end_time
            self._resizing_note = None
            self._resize_new_end_time = None
            if new_end is not None:
                self.note_duration_edit_requested.emit(note.uid, new_end)
            self.update()
            return
        if self.drag_anchor_time is None: return
        if self.tool in self.RANGE_TOOLS:
            self.releaseMouse()
            start, end = sorted((self.drag_anchor_time, self.time_for_x(event.position().x())))
            if self.tool == "kiai":
                start, end = self.snap_ms(start), self.snap_ms(end)
            self.drag_start_x = None
            self.drag_anchor_time = None
            self.update()
            self.timing_function_range_requested.emit(start, end)
            return
        self.auto_scroll_timer.stop(); self.releaseMouse()
        if not self.editor_view and abs(event.position().x()-(self.drag_start_x or 0.0))<5:
            self.current_time=self.snap_ms(self.time_for_x(event.position().x())); self.seek_requested.emit(self.current_time)
        self.drag_start_x=None; self.drag_anchor_time=None; self._band_base=None; self.update()
        self.selection_finalized.emit(set(self.selected))

    def selected_notes(self) -> list:
        """Selected notes in time order, for copy and for Delete."""
        return sorted(
            (note for note in self.notes if note.original_index in self.selected),
            key=lambda note: (note.time, note.uid),
        )

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            if self.selected or self.selected_timing_uids:
                self.selected.clear()
                self.selected_timing_uids.clear()
                self.selection_changed.emit(set())
                self.update()
                event.accept()
                return
            super().keyPressEvent(event)
            return

        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self._delete_selection()
            event.accept()
            return

        if event.matches(QKeySequence.StandardKey.SelectAll):
            self.selected = {
                note.original_index
                for note in self.notes
            }
            self.selection_changed.emit(set(self.selected))
            self.update()
            return

        super().keyPressEvent(event)

    def _next_timing_time_after(self, time_ms: float) -> float | None:
        """Start of the next timing section strictly after `time_ms`."""
        times = self._snap_times or self._timing_times
        index = bisect_right(times, time_ms)
        return times[index] if index < len(times) else None

    def _draw_snap_grid(
        self,
        painter: QPainter,
        baseline_y: int,
    ) -> None:
        start_time = self.current_time - self.window_ms / 2
        end_time = self.current_time + self.window_ms / 2

        if end_time <= start_time:
            return

        tick_scale = min(1.0, self.height() / self.DESIGN_HEIGHT)
        divisor = self.snap_divisor
        snap_points = self.snap_beat_points
        timing = active_timing(
            snap_points,
            start_time,
        )
        section_expires = -math.inf

        min_snap_length = (
            self.window_ms / max(1.0, float(self.width())) * self._min_tick_spacing_px
        )

        batches: dict[str, list[QLine]] = {}
        tick_heights = {
            name: round(height * tick_scale)
            for name, (_pen, height) in self._tick_styles.items()
        }

        snap_length = max(timing.beat_length / divisor, min_snap_length)
        grid_divisor = divisor

        tick_time = (
            timing.time
            + int(
                (start_time - timing.time)
                // snap_length
            )
            * snap_length
        )

        x_for_time = self.x_for_time
        right_edge = float(self.width() + 1)
        height = self.height()
        split_rows, symmetric = self.split_rows, self.symmetric
        kinds: list[tuple[list[QLine], int]] = []
        beat_lines = batches.setdefault("beat", [])
        full_beats: list[QLine] = []

        while tick_time <= end_time + snap_length:
            at = tick_time + 0.001
            if at >= section_expires:
                crossed = section_expires != -math.inf
                timing = active_timing(snap_points, at)
                following = self._next_timing_time_after(tick_time)
                section_expires = math.inf if following is None else following
                grid_divisor = divisor
                for candidate in divisors_descending(divisor):
                    if timing.beat_length / candidate >= min_snap_length:
                        grid_divisor = candidate
                        break
                kinds = []
                for position in range(grid_divisor):
                    kind = tick_kind(position, grid_divisor)
                    lines = batches.get(kind)
                    if lines is None:
                        lines = batches[kind] = []
                    kinds.append((lines, tick_heights[kind]))
                section_snap = timing.beat_length / grid_divisor
                if crossed and section_snap >= min_snap_length:
                    drawn = tick_time - snap_length
                    tick_time = timing.time + max(0, math.floor(
                        (drawn - timing.time) / section_snap + 1e-6
                    ) + 1) * section_snap

            snap_length = timing.beat_length / grid_divisor
            if snap_length < min_snap_length:
                next_section = self._next_timing_time_after(tick_time)
                if next_section is None or next_section > end_time:
                    break
                tick_time = next_section
                continue

            lines, tick_height = kinds[round((tick_time - timing.time) / snap_length) % grid_divisor]
            x = round(max(-1.0, min(right_edge, x_for_time(osu_snap_ms(tick_time)))))
            if lines is beat_lines:
                full_beats.append(QLine(x, 0, x, height))

            if split_rows:
                lines.append(QLine(x, baseline_y - tick_height // 2, x, baseline_y + tick_height // 2))
            elif symmetric:
                lines.append(QLine(x, 0, x, tick_height))
                lines.append(QLine(x, height, x, height - tick_height))
            else:
                lines.append(QLine(x, baseline_y, x, baseline_y - tick_height))

            tick_time += snap_length

        for pen, lines in ((self.beat_line_pen, full_beats),
                           *((self._tick_styles[kind][0], lines) for kind, lines in batches.items())):
            spans: dict[tuple[int, int], list[int]] = {}
            for line in lines:
                spans.setdefault((line.y1(), line.y2()), []).append(line.x1())
            for (y0, y1), xs in spans.items():
                draw_vertical_lines(painter, pen, xs, y0, y1)

    def _owns_timing_point(self, point: TimingPoint) -> bool:
        """Whether this view's tools act on `point`, or merely show it.

        Ownership is decided by which *structure* a line belongs to, not by
        whether some hit object shares its millisecond. It used to be the
        latter, which was true only while a barline note wrote no note of its
        own: once it did, its middle line -- the 60000 BPM line that is the
        whole gimmick -- landed on that note and became untouchable in the one
        layer that exists to touch it.
        """
        return round(point.time) not in self.foreign_times

    def _visible_timing_points(self):
        """The document's red lines inside the window, at most one per pixel.

        A barline gimmick puts thousands of uninherited points in one screen,
        most of them on the same pixel column. Drawing every one is a line per
        point per frame for a result indistinguishable from drawing one.
        """
        if not self.show_timing_lines or not self.timing_points:
            return
        start_time = self.current_time - self.window_ms / 2
        end_time = self.current_time + self.window_ms / 2
        first = bisect_left(self._timing_times, start_time)
        after_last = bisect_right(self._timing_times, end_time)
        previous: tuple[int, bool] | None = None
        for point in self.timing_points[first:after_last]:
            if self.timing_line_times is not None and round(point.time) not in self.timing_line_times:
                continue
            owned = self._owns_timing_point(point)
            x = round(self.x_for_time(point.time))
            if previous == (x, owned):
                continue
            previous = (x, owned)
            yield point, x, owned

    def _draw_timing_lines(self, painter: QPainter) -> None:
        moving = set(self._move_point_uids) if self._move_origin is not None else frozenset()
        last_label_x = -1e9
        for point, x, owned in self._visible_timing_points():
            if point.uid in moving:
                painter.setPen(self.timing_line_ghost_pen)
                painter.drawLine(x, 0, x, self.height())
                x = round(self.x_for_time(point.time + self._move_delta))
            if point.uid in self.selected_timing_uids:
                painter.setPen(self.selected_note_pen)
            else:
                painter.setPen(self.timing_line_pen if owned else self.timing_line_ref_pen)
            painter.drawLine(x, 0, x, self.height())
            if (
                self.show_bpm_labels and owned and point.bpm
                and x - last_label_x >= SV_LABEL_MIN_SPACING_PX
            ):
                last_label_x = x
                painter.save()
                painter.setFont(self.label_font)
                painter.setPen(self.bpm_label_pen)
                painter.drawText(QPointF(x + 4, self.height() - 4), f"{point.bpm:.0f} BPM")
                painter.restore()

    def _gimmick_centre_near_x(self, x: float, radius_px: float = 12.0):
        """The owned gimmick line in the same pixel neighbourhood as `x`, if any.

        A barline note is up to seven red lines inside twelve milliseconds. At
        any zoom you can read a chart at they are the same pixel column, so
        "the nearest line" picks between its centre and its restores by
        rounding error -- and only the centre is the object. Right click and
        drag both ask for it here, so grabbing a barline note means the same
        thing wherever inside it the cursor was.

        `<=`, not `<`, on the tie itself: two points can legitimately share one
        exact millisecond (a converter's green line stacked on the chart's own,
        deliberately never deduped -- see `_convert_to_anti_barline`), and
        `self.timing_points` is stable-sorted from insertion order, so the last
        of an exact tie is the one osu! actually honours. `<` kept whichever
        was inserted first -- the superseded one -- so a click there grabbed
        and showed a dead point while the effective one sat untouched under it.
        """
        best = None
        best_distance = None
        for point in self.timing_points:
            if round(point.time) not in self.gimmick_times or not self._owns_timing_point(point):
                continue
            distance = abs(self.x_for_time(point.time) - x)
            if distance <= radius_px and (best_distance is None or distance <= best_distance):
                best = point
                best_distance = distance
        return best

    def _timing_point_near_x(self, x: float, radius_px: float = 12.0):
        """The owned red line nearest `x`, for the double-click BPM edit.

        Restricted to the lines this view actually draws. A layer that filters
        them (`timing_line_times`, the fake slider layer) would otherwise hand
        back a line that is not on screen at all -- the chart's own timing, or
        a barline gimmick's -- and open a dialog for something invisible.

        `<=` on the tie: see `_gimmick_centre_near_x` on why the last of an
        exact-millisecond tie, not the first, is the point actually in force.
        """
        best = None
        best_distance = None
        for point in self.timing_points:
            if self.timing_line_times is not None and round(point.time) not in self.timing_line_times:
                continue
            if not self._owns_timing_point(point):
                continue
            distance = abs(self.x_for_time(point.time) - x)
            if distance <= radius_px and (best_distance is None or distance <= best_distance):
                best = point
                best_distance = distance
        return best

    def mouseDoubleClickEvent(self, event) -> None:
        """Double click a red line to retype its BPM, where that is allowed.

        Reached before mousePressEvent's tool handling gets a second click, so a
        placement tool being active does not swallow it.
        """
        if event.button() != Qt.LeftButton:
            super().mouseDoubleClickEvent(event)
            return
        if self.note_length_dialog_enabled:
            note = self._note_near_x(event.position().x(), y=event.position().y())
            if note is not None and note.length is not None:
                self.note_length_edit_requested.emit(note.uid)
                event.accept()
                return
        if not self.timing_dialog_enabled:
            super().mouseDoubleClickEvent(event)
            return
        point = self._timing_point_near_x(event.position().x())
        if point is None or point.bpm is None:
            super().mouseDoubleClickEvent(event)
            return
        self.timing_line_edit_requested.emit(point.uid)
        event.accept()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        paint_view_ground(self, painter, "#151b24")
        self.draw_kiai_bands(painter)

        baseline_y = self._baseline_y()
        normal_note_radius, finisher_note_radius = self.note_radii()

        self._draw_snap_grid(painter, baseline_y)
        self._draw_timing_lines(painter)

        painter.setPen(self.baseline_pen)
        painter.drawLine(0, baseline_y, self.width(), baseline_y)

        start_time = self.current_time - self.window_ms / 2
        end_time = self.current_time + self.window_ms / 2

        first_visible = bisect_left(self.note_times, start_time - self._max_extend_ms)
        after_last_visible = bisect_right(self.note_times, end_time)

        if self.drag_anchor_time is not None:
            anchor_x=self.x_for_time(self.drag_anchor_time); current_x=max(0.0,min(float(self.width()),self.drag_mouse_x))
            left,width=min(anchor_x,current_x),abs(current_x-anchor_x)
            top, bottom = self._row_span(self._drag_y)
            painter.fillRect(QRectF(left,top,width,bottom-top),QColor(190,195,205,28))
            painter.setPen(QPen(QColor(220,225,235,70),1)); painter.drawRect(QRectF(left,top,width,bottom-top-1))
        painter.setRenderHint(QPainter.Antialiasing, True)

        moving_notes = set(self._move_note_uids) if self._move_origin is not None else frozenset()

        for note in self.notes[first_visible:after_last_visible]:
            x = self.x_for_time(note.time)
            shift = 0.0
            if note.uid in moving_notes:
                self._draw_move_ghost(painter, note, x, baseline_y, normal_note_radius, finisher_note_radius)
                shift = self._move_delta
                x = self.x_for_time(note.time + shift)
            radius = (
                finisher_note_radius
                if (note.is_finisher or note.is_spinner)
                else normal_note_radius
            )
            shiny = self.split_rows and round(note.time) in self.shiny_times
            note_center_y = self.note_center_y(note, baseline_y, radius)
            note_pen = self.selected_note_pen if note.original_index in self.selected else self.normal_note_pen

            if note.is_spinner:
                spinner_end = self._note_end_time(note)
                if spinner_end is not None and spinner_end > note.time:
                    end_x = self.x_for_time(spinner_end + shift)
                    band = QRectF(x, note_center_y - radius * 0.5, end_x - x, radius)
                    painter.setBrush(self.spinner_band_brush)
                    painter.setPen(note_pen if note.original_index in self.selected else Qt.NoPen)
                    painter.drawRoundedRect(band, radius * 0.25, radius * 0.25)
                    painter.setPen(self.spinner_edge_pen)
                    for edge_x in (x, end_x):
                        painter.drawLine(
                            QPointF(edge_x, note_center_y - radius * 0.7),
                            QPointF(edge_x, note_center_y + radius * 0.7),
                        )
                pixmap = spinner_pixmap()
                if not pixmap.isNull():
                    size = radius * 2
                    target = QRectF(x - radius, note_center_y - radius, size, size)
                    painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))
                    if note.original_index in self.selected:
                        painter.setBrush(Qt.NoBrush)
                        painter.setPen(note_pen)
                        painter.drawEllipse(QPointF(x, note_center_y), radius, radius)
                    continue

            if note.is_slider and not is_fake_slider(note):
                end_time = self._note_end_time(note)
                end_x = x
                if end_time is not None and end_time > note.time:
                    end_x = self.x_for_time(end_time + shift)
                if not self._draw_skinned_roll_body(
                    painter, x, end_x, note_center_y, radius
                ) and end_x > x:
                    bar = QRectF(x, note_center_y - radius * 0.4, end_x - x, radius * 0.8)
                    painter.setBrush(self.slider_brush)
                    painter.setPen(Qt.NoPen)
                    painter.drawRoundedRect(bar, radius * 0.4, radius * 0.4)

            draw_note_sprite(
                painter,
                self.shiny_brush if shiny
                else self.slider_brush if note.is_slider
                else (self.kat_brush if note.is_kat else self.don_brush),
                note_pen,
                x,
                note_center_y,
                radius,
                self.skin,
                big=note.is_finisher,
                selected=note.original_index in self.selected,
            )
            if note.is_nan_slider:
                painter.save()
                font = QFont(painter.font())
                font.setPixelSize(max(6, round(radius * 0.6)))
                font.setBold(True)
                painter.setFont(font)
                painter.setPen(QColor(255, 255, 255))
                painter.drawText(
                    QRectF(x - radius, note_center_y - radius, radius * 2, radius * 2),
                    Qt.AlignCenter, "NaN")
                painter.restore()

        self._draw_combo_numbers(painter, start_time, end_time, baseline_y, normal_note_radius,
                                 finisher_note_radius, moving_notes)
        self._draw_placement_ghost(painter, baseline_y, normal_note_radius, finisher_note_radius)
        self.draw_ctrl_precision_line(painter)
        self.draw_cursor_position(painter)

        cursor_x = self.width() // 2
        painter.setPen(self.cursor_pen)
        if self.symmetric:
            painter.drawLine(cursor_x, 0, cursor_x, self.height())
        else:
            painter.drawLine(
                cursor_x,
                baseline_y - 92,
                cursor_x,
                baseline_y + 7,
            )

    def _draw_combo_numbers(self, painter, start_time, end_time, baseline_y, normal_radius,
                            finisher_radius, moving_notes) -> None:
        """osu!'s editor combo numbers -- the ones a timestamp quotes, from 1
        at every new combo -- under 1 and every `step`th, `step` sized so the
        labels have room at this zoom (owner, 2026-11-24). Under the note, not
        inside it as osu! draws them: a chart-lane circle is too small."""
        if not _show_combo or not self.note_combo:
            return
        first = bisect_left(self.note_times, start_time)
        last = bisect_right(self.note_times, end_time)
        if last <= first:
            return
        font = QFont(painter.font())
        font.setPixelSize(max(8, round(normal_radius * 0.55)))
        metrics = QFontMetrics(font)
        gap = 6
        widest = metrics.horizontalAdvance(str(max(self.note_combo[first:last])))
        step = combo_step(self.width() / (last - first), widest + gap)
        painter.save()
        painter.setFont(font)
        painter.setPen(QColor(220, 225, 235, 160))
        right = -math.inf
        for index in range(first, last):
            note = self.notes[index]
            combo = self.note_combo[index]
            if combo != 1 and combo % step:
                continue
            time = note.time + (self._move_delta if note.uid in moving_notes else 0.0)
            x = self.x_for_time(time)
            text = str(combo)
            width = metrics.horizontalAdvance(text)
            if x - width / 2 < right:
                continue
            right = x + width / 2 + gap
            radius = finisher_radius if note.is_finisher else normal_radius
            top = self.note_center_y(note, baseline_y, radius) + radius + 1
            painter.drawText(QRectF(x - width / 2 - 1, top, width + 2, metrics.height()),
                             Qt.AlignCenter, text)
        painter.restore()

    def _baseline_y(self) -> float:
        """The y objects are centred on. Bottom-anchored views draw lower."""
        return self.height() // 2 if self.symmetric else self.height() // 2 + 34

    def note_center_y(self, note, baseline_y: float, radius: float) -> float:
        """The y `note` is drawn centred on. Shared with the painter, so what
        the cursor can land on is what the eye can see."""
        if self.split_rows:
            return self._row_y(baseline_y, round(note.time) in self.shiny_times)
        return baseline_y if self.symmetric else baseline_y - radius

    def _press_is_on_note_body(self, note, x: float, y: float) -> bool:
        """Whether (x, y) is inside the circle drawn for `note`.

        `_note_near_x` deliberately ignores y off a split layer -- a right
        click anywhere in the band should still delete what is in that column.
        Starting a *move* is the one thing that has to be stricter: on a normal
        chart every column has a note in it, so a press that begins a
        rubber-band selection would grab one instead. Requiring the press to be
        on the object itself leaves the whole height above and below the row
        for selecting.
        """
        normal_radius, finisher_radius = self.note_radii()
        radius = finisher_radius if (note.is_finisher or note.is_spinner) else normal_radius
        centre_y = self.note_center_y(note, self._baseline_y(), radius)
        dx = self.x_for_time(note.time) - x
        dy = centre_y - y
        if note.is_spinner and self._on_spinner_band(note, x) and abs(dy) <= radius * 0.5:
            return True
        return dx * dx + dy * dy <= radius * radius

    def _row_y(self, baseline_y: float, lower: bool) -> float:
        """Centre of the upper or lower object row on a split layer.

        A quarter of the band either side of the middle: the snap ticks are
        drawn across the middle, so the rows sit clear of them rather than
        being cut in half by the grid.
        """
        offset = self.height() * 0.24
        return baseline_y + offset if lower else baseline_y - offset

    def _draw_move_ghost(
        self, painter: QPainter, note, x: float, baseline_y: int,
        normal_radius: float, finisher_radius: float,
    ) -> None:
        """Translucent copy of a dragged note, where it started.

        The drag is only committed on release, so during it the object needs to
        say two things at once: where it is going (the solid sprite, drawn at
        the destination) and where it would go back to if the drag were
        abandoned. The same ghost brushes the placement preview uses, so a
        faded object means the same thing throughout the view.
        """
        radius = finisher_radius if (note.is_finisher or note.is_spinner) else normal_radius
        shiny = self.split_rows and round(note.time) in self.shiny_times
        if note.is_spinner:
            pixmap = spinner_pixmap()
            if not pixmap.isNull():
                centre_y = self.note_center_y(note, baseline_y, radius)
                painter.setOpacity(0.45)
                painter.drawPixmap(
                    QRectF(x - radius, centre_y - radius, radius * 2, radius * 2), pixmap, QRectF(pixmap.rect()))
                painter.setOpacity(1.0)
                return
        brush = (
            self.ghost_shiny_brush if shiny
            else self.ghost_slider_brush if (note.is_slider or note.is_spinner)
            else self.ghost_kat_brush if note.is_kat
            else self.ghost_don_brush
        )
        draw_note_sprite(
            painter, brush, self.ghost_pen, x,
            self._row_y(baseline_y, shiny) if self.split_rows
            else baseline_y if self.symmetric
            else baseline_y - radius,
            radius, self.skin, big=note.is_finisher,
        )

    def _draw_extend_ghost(
        self, painter: QPainter, baseline_y: int, normal_radius: float, finisher_radius: float,
        tool: str, start_time: float, end_time: float, big: bool,
    ) -> None:
        """Translucent preview of a slider/spinner being placed or resized."""
        radius = finisher_radius if (big or tool == "spinner") else normal_radius
        note_center_y = baseline_y if self.symmetric else baseline_y - radius
        x1 = self.x_for_time(start_time)
        x2 = self.x_for_time(max(start_time, end_time))

        if tool == "spinner":
            pixmap = spinner_pixmap()
            if not pixmap.isNull():
                painter.setOpacity(0.45)
                size = radius * 2
                painter.drawPixmap(QRectF(x1 - radius, note_center_y - radius, size, size), pixmap, QRectF(pixmap.rect()))
                painter.setOpacity(1.0)
            if x2 > x1:
                painter.setPen(QPen(theme.screen_rgba(255, 255, 255, 110), 3))
                painter.drawLine(QPointF(x1, note_center_y), QPointF(x2, note_center_y))
            return

        if x2 > x1:
            bar = QRectF(x1, note_center_y - radius * 0.4, x2 - x1, radius * 0.8)
            painter.setBrush(self.ghost_slider_brush)
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(bar, radius * 0.4, radius * 0.4)
        painter.setBrush(self.ghost_slider_brush)
        painter.setPen(self.ghost_pen)
        painter.drawEllipse(QPointF(x1, note_center_y), radius, radius)

    def _draw_placement_ghost(self, painter: QPainter, baseline_y: int, normal_radius: float, finisher_radius: float) -> None:
        shift_held = shift_is_held() or self.finisher

        if self._placing_tool in ("slider", "spinner") and self._placing_start_time is not None:
            self._draw_extend_ghost(
                painter, baseline_y, normal_radius, finisher_radius, self._placing_tool,
                self._placing_start_time, self._placing_end_time or self._placing_start_time, shift_held,
            )
            return
        if self._resizing_note is not None and self._resize_new_end_time is not None:
            note = self._resizing_note
            tool = "spinner" if note.is_spinner else "slider"
            self._draw_extend_ghost(
                painter, baseline_y, normal_radius, finisher_radius, tool,
                note.time, self._resize_new_end_time, note.is_finisher,
            )
            return
        if self.tool not in ("don", "kat", "regular", "shiny", "multi", "slider", "spinner") or self._hover_time is None:
            return

        snapped = self.snap_ms(self._hover_time)
        x = self.x_for_time(snapped)
        if self.tool != "multi" and (x < -60 or x > self.width() + 60):
            return

        if self.tool == "multi":
            self._draw_multi_run_ghost(painter, baseline_y, normal_radius, finisher_radius, snapped, shift_held)
            return

        if self.tool == "slider":
            self._draw_extend_ghost(painter, baseline_y, normal_radius, finisher_radius, "slider", snapped, snapped, shift_held)
            return

        radius = finisher_radius if (self.tool == "spinner" or shift_held) else normal_radius
        note_center_y = baseline_y if self.symmetric else baseline_y - radius

        if self.ghost_style != "note" and self.tool in ("don", "kat", "regular", "shiny"):
            shift_sizes = shift_held and self.tool in ("regular", "shiny")
            self._draw_layer_ghost(
                painter, x, baseline_y,
                finisher_radius if (self.tool == "kat" or shift_sizes) else normal_radius,
            )
            return
        if self.tool == "spinner":
            pixmap = spinner_pixmap()
            if not pixmap.isNull():
                painter.setOpacity(0.45)
                size = radius * 2
                painter.drawPixmap(QRectF(x - radius, note_center_y - radius, size, size), pixmap, QRectF(pixmap.rect()))
                painter.setOpacity(1.0)
                return
            brush = theme.screen_rgba(255, 255, 255, 70)
        else:
            brush = self.ghost_kat_brush if self.tool == "kat" else self.ghost_don_brush
        painter.setBrush(brush)
        painter.setPen(self.ghost_pen)
        painter.drawEllipse(QPointF(x, note_center_y), radius, radius)

    def _draw_multi_run_ghost(
        self, painter: QPainter, baseline_y: int, normal_radius: float,
        finisher_radius: float, snapped: float, shift_held: bool,
    ) -> None:
        """The Multiple Fake Slider tool's preview: the whole run, not one dot.

        The tool writes N structures at `click+start .. click+end` stepped by
        `distance`, so a single ghost under the cursor said nothing about what
        a click was about to place -- and Shift, which sizes every one of them,
        showed nothing at all because "multi" was missing from the tool list in
        `_draw_placement_ghost`.

        Positions are the tool's own (`_multi_fake_slider_commands`), plus the
        `fake_slider_offset_ms` that puts each drawn object one offset after
        its structure -- the ghost stands where the slider lands, not where the
        structure is anchored. Shift sizes them the same way it sizes a
        Don or Kat in a normal chart; see `gimmick_session.fake_slider`, which
        honours `big` for `kind="regular"`.
        """
        if not self.multi_run:
            return
        start, end, distance, offset = self.multi_run
        if distance <= 0:
            return
        radius = finisher_radius if shift_held else normal_radius
        position = start
        while position <= end:
            x = self.x_for_time(snapped + position + offset)
            if -60 <= x <= self.width() + 60:
                if self.ghost_style != "note":
                    self._draw_layer_ghost(painter, x, baseline_y, radius)
                else:
                    painter.setBrush(self.ghost_don_brush)
                    painter.setPen(self.ghost_pen)
                    y = baseline_y if self.symmetric else baseline_y - radius
                    painter.drawEllipse(QPointF(x, y), radius, radius)
            position += distance

    def _draw_layer_ghost(self, painter: QPainter, x: float, baseline_y: float, radius: float) -> None:
        """Don/Kat previewed as what *this layer* writes, not as a note.

        Same translucency as the normal chart's ghost -- what changes is the
        shape, because the structure does:

        * **fake_slider** -- the yellow drumroll body a fake slider is drawn as.
        * **barline** -- a bar, since a run of red lines is what that layer
          writes and a circle would promise a note that is not there. Kat's
          three mirrored pairs make it the wider bar to Don's one.
        """
        shiny = self.tool == "shiny"
        painter.setBrush(self.ghost_shiny_brush if shiny else self.ghost_slider_brush)
        painter.setPen(self.ghost_pen)
        if self.ghost_style == "fake_slider":
            y = self._row_y(baseline_y, shiny) if self.split_rows else baseline_y
            painter.drawEllipse(QPointF(x, y), radius, radius)
            return
        half_width = max(2.0, radius * 0.22)
        painter.drawRect(QRectF(x - half_width, baseline_y - radius, half_width * 2, radius * 2))


SV_LABEL_MIN_SPACING_PX = 46.0


EDITOR_STRONG_SCALE = 1.0 / 0.75


def timeline_bar_data(document, duration_ms: int):
    """Everything a TimingOverviewBar draws, derived once.

    Three bars exist -- one per page -- and they all show the same document, so
    this is computed once per edit and applied to each of them rather than each
    walking the whole map for itself. Returned as a plain tuple so a bar can
    adopt it without knowing where it came from.
    """
    duration = max(duration_ms, document.hit_objects[-1].time if document.hit_objects else 1, 1)
    kiai = kiai_ranges(document, duration)
    bookmarks, preview_time = editor_timeline_metadata(document)
    markers = [(round(point.time), point.uninherited) for point in document.timing_points]
    groups: dict[int, set] = {}
    for time_ms, uninherited in markers:
        groups.setdefault(time_ms, set()).add(uninherited)
    kinds = sorted(
        (time_ms, "yellow" if len(flags) > 1 else "red" if True in flags else "green")
        for time_ms, flags in groups.items()
    )
    return duration, kiai, markers, bookmarks, preview_time, kinds


class TimingOverviewBar(QWidget):
    seek_requested = Signal(int)
    bookmark_requested = Signal(str)
    def __init__(self) -> None:
        super().__init__()
        self._toolbar = None
        self.duration_ms=1; self.current_time=0; self.viewport_start=0; self.viewport_end=0
        self.kiai=[]; self.timing_markers=[]; self._marker_kinds=[]; self.bookmarks=[]; self.preview_time=None; self.dragging=False
        self._marker_cache_key=None; self._marker_lines=[]; self._last_seek_ms=None
        self.static_layer=QPixmap(); self.static_layer_dirty=True
        self._document_ms=1; self._media_ms=0
        self.setFixedHeight(28); self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
    def load_document(self,document,duration_ms:int)->None:
        self.apply_document_data(timeline_bar_data(document,duration_ms))

    def apply_document_data(self,data)->None:
        """Adopt data already derived by `timeline_bar_data`.

        Split out because three of these bars exist -- one per page -- all
        showing the same document. Each one deriving it for itself walked every
        timing point in the map three times over on every edit.
        """
        self._document_ms,self.kiai,self.timing_markers,self.bookmarks,self.preview_time,self._marker_kinds=data
        self.duration_ms=max(self._document_ms,self._media_ms)
        self._marker_cache_key=None
        self.static_layer_dirty=True
        self.update()

    def set_duration(self,value:int)->None:
        if value<=0:return
        self._media_ms=value
        duration=max(self._document_ms,value)
        if duration!=self.duration_ms:
            self.duration_ms=duration;self.static_layer_dirty=True;self.update()
    def set_time(self,value:int)->None:self.current_time=max(0,min(value,self.duration_ms));self.update()
    def set_viewport(self,center:int,window_ms:float)->None:
        self.viewport_start=max(0,center-window_ms/2);self.viewport_end=min(self.duration_ms,center+window_ms/2);self.update()
    def _seek(self,x:float)->None:
        """Emit a seek, but only for a millisecond that is not already in force.

        One plain click is a press *and* a release at the same pixel, and both
        used to emit. The audio engine coalesces a burst (`SEEK_COALESCE_MS`),
        so the duplicate was not dropped but *parked*: it landed 50ms later as
        a second full sink teardown and rebuild, which is the one hiccup heard
        just after every click on the bar. A slow drag that stays inside one
        millisecond was paying the same way.
        """
        value=round(max(0,min(1,x/max(1,self.width())))*self.duration_ms)
        if value==self._last_seek_ms:return
        self._last_seek_ms=value;self.seek_requested.emit(value)
    def _marker_line_positions(self):
        """(x, kind) per pixel column, cached until the bar or the map changes.

        The bar is a few hundred pixels wide, so a gimmick map's thousands of
        markers collapse onto the same handful of columns -- recomputing that
        every clock tick was the widget's whole paint cost.

        A column holding both kinds is yellow, the same rule `timeline_bar_data`
        applies to two points at the same millisecond. Kept per-column and not
        per-kind because the paint loop draws green last, so a red point sharing
        a pixel with an inherited one was overpainted and read as green.
        """
        key=(self.width(),self.duration_ms,len(self._marker_kinds))
        if key!=self._marker_cache_key:
            columns={}
            for time_ms,kind in self._marker_kinds:
                x=round(time_ms/self.duration_ms*self.width())
                prior=columns.get(x)
                columns[x]=kind if prior is None or prior==kind else "yellow"
            self._marker_cache_key=key;self._marker_lines=sorted(columns.items())
        return self._marker_lines
    def mousePressEvent(self,event)->None:
        if event.button()==Qt.LeftButton:self.dragging=True;self._last_seek_ms=None;self._seek(event.position().x())
    def mouseMoveEvent(self,event)->None:
        if self.dragging:self._seek(event.position().x())
    def mouseReleaseEvent(self,event)->None:
        if self.dragging:self._seek(event.position().x())
        self.dragging=False
    def seek_bookmark(self,forward:bool)->None:
        if forward:target=min((b for b in self.bookmarks if b>self.current_time+1),default=None)
        else:target=max((b for b in self.bookmarks if b<self.current_time-1),default=None)
        if target is not None:self._last_seek_ms=None;self.seek_requested.emit(target)
    def bookmark_toolbar(self)->QWidget:
        """The floating + - |< >| Reset row, built on first use.

        A child of the window, not of the bar's layout, so showing it moves
        nothing: it sits just above the bar's left end, over whatever is
        there, like osu!'s."""
        if self._toolbar is None:
            bar=QWidget(self.window());bar.setObjectName("bookmarkToolbar")
            bar.setStyleSheet("#bookmarkToolbar QPushButton{background:rgba(0,0,0,150);color:white;border:0;"
                              "border-radius:6px;padding:4px 10px;font-size:15px;font-weight:700;}"
                              "#bookmarkToolbar QPushButton:hover{background:rgba(255,255,255,60);}"
                              "#bookmarkToolbar QPushButton[glyph=\"true\"]{font-size:20px;padding:0px 8px;}")
            row=QHBoxLayout(bar);row.setContentsMargins(0,0,0,0);row.setSpacing(4)
            for text,tip,act in (
                ("+",tr("MainWindow","Add a bookmark at the playhead"),lambda:self.bookmark_requested.emit("add")),
                ("−",tr("MainWindow","Remove the nearest bookmark"),lambda:self.bookmark_requested.emit("remove")),
                ("|◀",tr("MainWindow","Previous bookmark"),lambda:self.seek_bookmark(False)),
                ("▶|",tr("MainWindow","Next bookmark"),lambda:self.seek_bookmark(True)),
                ("✕ "+tr("MainWindow","Reset"),tr("MainWindow","Remove every bookmark"),lambda:self.bookmark_requested.emit("reset"))):
                button=QPushButton(text,bar);button.setToolTip(tip);button.setCursor(Qt.PointingHandCursor)
                button.setFocusPolicy(Qt.NoFocus);button.clicked.connect(act);row.addWidget(button)
                button.setProperty("glyph",len(text)==1)
            bar.installEventFilter(self);bar.adjustSize();bar.hide()
            self._toolbar=bar
        return self._toolbar
    def _show_toolbar(self)->None:
        toolbar=self.bookmark_toolbar()
        if toolbar.parentWidget() is not self.window():toolbar.setParent(self.window())
        toolbar.move(self.mapTo(self.window(),QPoint(0,-toolbar.height())));toolbar.show();toolbar.raise_()
    def _hide_toolbar_unless_hovered(self)->None:
        if self._toolbar is None:return
        pos=QCursor.pos()
        if not any(QRect(w.mapToGlobal(QPoint(0,0)),w.size()).contains(pos) for w in (self,self._toolbar)):self._toolbar.hide()
    def eventFilter(self,watched,event)->bool:
        if watched is self._toolbar:
            if event.type()==QEvent.Leave:self._hide_toolbar_unless_hovered()
        return False
    def enterEvent(self,event)->None:
        self._show_toolbar();super().enterEvent(event)
    def leaveEvent(self,event)->None:
        self._hide_toolbar_unless_hovered();super().leaveEvent(event)
    def hideEvent(self,event)->None:
        if self._toolbar is not None:self._toolbar.hide()
        super().hideEvent(event)
    def resizeEvent(self,event)->None:
        self.static_layer_dirty=True
        super().resizeEvent(event)
    def _rebuild_static_layer(self)->None:
        """The bar minus the three things that move.

        A gimmick map puts a marker on most of the bar's ~1000 pixel columns,
        and each one is a setPen and a drawLine -- measured at 1150 of each per
        frame, 1.29ms, on a 28-pixel-tall widget that cost more than the full
        timeline above it. None of it changes while the song plays.
        """
        if self.width()<=0 or self.height()<=0:return
        layer=QPixmap(self.size());layer.fill(theme.screen("#0d1219"))
        painter=QPainter(layer);painter.setRenderHint(QPainter.Antialiasing,False)
        center=self.height()//2
        kiai_height=max(3,self.height()//3);kiai_top=center-kiai_height//2
        painter.setPen(Qt.NoPen)
        for start,end in self.kiai:
            x=start/self.duration_ms*self.width();w=max(1,(end-start)/self.duration_ms*self.width())
            painter.fillRect(QRectF(x,kiai_top,w,kiai_height),QColor(255,170,0,82))
        painter.setPen(QPen(theme.screen_rgba(255,255,255,190),1));painter.drawLine(0,center,self.width(),center)
        colors={"yellow":QColor("#ffd400"),"red":QColor("#ff4545"),"green":QColor("#45d65a")}
        for kind,color in colors.items():
            painter.setPen(QPen(color,1))
            for x,marker_kind in self._marker_line_positions():
                if marker_kind==kind:painter.drawLine(x,1,x,center-1)
        painter.setPen(QPen(QColor("#3e9bff"),1))
        for bookmark in self.bookmarks:
            x=round(bookmark/self.duration_ms*self.width());painter.drawLine(x,center+1,x,self.height()-2)
        painter.end();self.static_layer=layer;self.static_layer_dirty=False
    def paintEvent(self,event)->None:
        if not self.testAttribute(Qt.WA_OpaquePaintEvent):self.setAttribute(Qt.WA_OpaquePaintEvent,True)
        if self.static_layer_dirty or self.static_layer.size()!=self.size():self._rebuild_static_layer()
        painter=QPainter(self);painter.drawPixmap(0,0,self.static_layer)
        painter.setRenderHint(QPainter.Antialiasing,False)
        center=self.height()//2
        if self.preview_time is not None:
            x=round(self.preview_time/self.duration_ms*self.width());painter.setPen(QPen(QColor("#ffd400"),1));painter.drawLine(x,center+1,x,self.height()-2)
        if self.viewport_end>self.viewport_start:
            x=self.viewport_start/self.duration_ms*self.width();w=(self.viewport_end-self.viewport_start)/self.duration_ms*self.width()
            painter.setPen(QPen(theme.screen_rgba(255,255,255,65),1));painter.setBrush(Qt.NoBrush);painter.drawRect(QRectF(x,1,w,self.height()-2))
        x=round(self.current_time/self.duration_ms*self.width());painter.setPen(QPen(theme.screen("#ffffff"),1));painter.drawLine(x,0,x,self.height())


DENSITY_BARS = 100


DENSITY_FULL_NOTES = 16


DENSITY_FULL_BEATS = 4


def density_bars(times, duration_ms: float, beat_length: float | None) -> list[tuple[float, float, float]]:
    """[(start, end, level 0..1)], one bar per DENSITY_BARS-th of the song.
    `times` sorted. Level 1 is DENSITY_FULL_NOTES notes per DENSITY_FULL_BEATS
    beats of `beat_length` or more; without a tempo, against the busiest bar."""
    duration_ms = max(1.0, float(duration_ms))
    step = duration_ms / DENSITY_BARS
    counts = []
    for index in range(DENSITY_BARS):
        start, end = index * step, (index + 1) * step
        counts.append((start, end, bisect_left(times, end) - bisect_left(times, start)))
    if beat_length:
        full = DENSITY_FULL_NOTES * step / (DENSITY_FULL_BEATS * beat_length)
    else:
        full = max((count for _start, _end, count in counts), default=1)
    full = max(full, 1e-9)
    return [(start, end, min(1.0, count / full)) for start, end, count in counts]


class DensityOverview(QWidget):
    seek_requested = Signal(int)
    def __init__(self) -> None:
        super().__init__(); self.duration_ms=1; self.current_time=0; self.viewport_start=0; self.viewport_end=0; self.windows=[]; self.dragging=False
        self._last_seek_ms=None
        self.static_layer = QPixmap()
        self.static_layer_dirty = True
        self.setFixedHeight(58); self.setCursor(Qt.PointingHandCursor)
    def load_document(self,document,duration_ms:int)->None:
        self.duration_ms=max(duration_ms,document.hit_objects[-1].time if document.hit_objects else 1,1)
        times=[n.time for n in document.hit_objects]
        beat=most_common_beat_length(extract_timing_points(document), times[-1] if times else 0)
        self.windows=density_bars(times, self.duration_ms, beat)
        self.static_layer_dirty=True; self.update()
    def set_duration(self,value:int)->None:
        if value>0 and value!=self.duration_ms:
            self.duration_ms=value; self.static_layer_dirty=True; self.update()
    def set_time(self,value:int)->None:self.current_time=max(0,min(value,self.duration_ms));self.update()
    def set_viewport(self,center:int,window_ms:float)->None:
        self.viewport_start=max(0,center-window_ms/2); self.viewport_end=min(self.duration_ms,center+window_ms/2); self.update()
    def _seek(self,x:float)->None:
        """See `TimingOverviewBar._seek`: a press and a release at the same
        pixel are one click, and the duplicate became a delayed sink rebuild."""
        value=round(max(0,min(1,x/max(1,self.width())))*self.duration_ms)
        if value==self._last_seek_ms:return
        self._last_seek_ms=value;self.seek_requested.emit(value)
    def mousePressEvent(self,event)->None:
        if event.button()==Qt.LeftButton:self.dragging=True;self._last_seek_ms=None;self._seek(event.position().x())
    def mouseMoveEvent(self,event)->None:
        if self.dragging:self._seek(event.position().x())
    def mouseReleaseEvent(self,event)->None:
        if self.dragging:self._seek(event.position().x())
        self.dragging=False
    def resizeEvent(self,event)->None:
        self.static_layer_dirty=True
        super().resizeEvent(event)
    def _rebuild_static_layer(self)->None:
        if self.width()<=0 or self.height()<=0:return
        layer=QPixmap(self.size()); layer.fill(theme.screen("#000000")); painter=QPainter(layer); painter.setPen(Qt.NoPen)
        fill=QLinearGradient(0,self.height(),0,0)
        top=theme.color("#ff66aa"); foot=QColor(top); foot.setAlpha(60)
        fill.setColorAt(0.0,foot); fill.setColorAt(1.0,top if theme.has_screens() else top.lighter(118))
        for start,end,level in self.windows:
            if not level:continue
            x=start/self.duration_ms*self.width();w=max(1.0,(end-start)/self.duration_ms*self.width());h=max(1.0,level*(self.height()-8))
            painter.fillRect(QRectF(x,self.height()-h,w,h),fill)
        painter.end(); self.static_layer=layer; self.static_layer_dirty=False
    def paintEvent(self,event)->None:
        if self.static_layer_dirty or self.static_layer.size()!=self.size(): self._rebuild_static_layer()
        painter=QPainter(self); painter.drawPixmap(0,0,self.static_layer)
        if self.viewport_end>self.viewport_start:
            vx=self.viewport_start/self.duration_ms*self.width(); vw=(self.viewport_end-self.viewport_start)/self.duration_ms*self.width()
            painter.setPen(QPen(theme.screen_rgba(255,255,255,85),1)); painter.setBrush(Qt.NoBrush); painter.drawRect(QRectF(vx,1,vw,self.height()-2))
        x=self.current_time/self.duration_ms*self.width();painter.setPen(QPen(theme.screen("#ffffff"),2));painter.drawLine(round(x),0,round(x),self.height())


def view_type_caption(view_type: str) -> str:
    """The name AddViewDialog gives `view_type`, for a view's header.

    Literal tr() calls, one per type, for the same reason AddViewDialog uses
    them: the i18n gate scans for tr("context", "constant") pairs.
    """
    return {
        "chart": tr("MainWindow", "Chart"),
        "chart_regular": tr("MainWindow", "Regular Chart Only"),
        "chart_fake_slider": tr("MainWindow", "Fake Sliders Only"),
        "chart_barline": tr("MainWindow", "Barlines Only"),
        "sv": tr("MainWindow", "SV Editor"),
        "kiai_sound": tr("MainWindow", "Kiai and Sound Volume"),
        "gameplay": tr("MainWindow", "Gameplay Viewer"),
        "gameplay_regular": tr("MainWindow", "Gameplay: Regular Chart Only"),
        "gameplay_fake_slider": tr("MainWindow", "Gameplay: Fake Sliders Only"),
        "gameplay_barline": tr("MainWindow", "Gameplay: Barlines Only"),
        "density": tr("MainWindow", "Density"),
    }.get(view_type, "")


class EditorViewFrame(QWidget):
    """One view with a header on its left: what it is, and close/move/lock.

    The header used to be a row of four pink buttons above every view, with
    the difficulty at the far right of it. Stacked seven deep on the gimmick
    page that was ~180px of chrome and 28 pink buttons, all equally loud. It
    is now a strip beside the view (HEADER_WIDTH): the kind of view, then the
    name -- the difficulty in pink on the Editor page, the layer's own name on
    the gimmick page -- and the four buttons, quiet, shown while the pointer
    is over the view or the view is locked. Every view loses the same width,
    so the hit positions, each centred in its own view, still line up.

    The difficulty is still shown once per view and nowhere else; the group
    header above a difficulty's views carries no label.

    Holds no MainWindow reference; the owner wires content in via set_content
    and listens for `closed`.
    """

    closed = Signal(object)
    move_requested = Signal(object, int)
    drag_started = Signal(object, object)

    HEADER_WIDTH = 148
    FRAME_STYLE = "background: {ground}; border: 0; border-bottom: 1px solid #303947; border-radius: 0;"
    UNFOCUSED_WASH = 0.45
    HEADER_STYLE = "QWidget#viewHeader { border: 0; border-right: 1px solid #303947; border-radius: 0; }"
    FOCUSED_HEADER_STYLE = (
        "QWidget#viewHeader { border: 0; border-left: 3px solid #ff66aa;"
        " border-right: 1px solid #303947; border-radius: 0;"
        " background: qlineargradient(x1:0, y1:0, x2:1, y2:0,"
        " stop:0 rgba(255,102,170,46), stop:0.7 rgba(255,102,170,10)); }"
    )
    SCREEN_HEADER_STYLE = (
        "QWidget#viewHeader { border: 0; border-right: 1px solid #303947; border-radius: 0;"
        " background: #1b212b; }"
    )
    SCREEN_FOCUSED_HEADER_STYLE = (
        "QWidget#viewHeader { border: 0; border-left: 3px solid #ff66aa;"
        " border-right: 1px solid #303947; border-radius: 0;"
        " background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #2a2230, stop:0.7 #1b212b); }"
    )

    def __init__(self, view_type: str, difficulty_label: str, compact: bool = False) -> None:
        super().__init__()
        self.view_type = view_type
        self.locked = False
        self.compact = compact
        self.focused = False
        self.content: QWidget | None = None

        self.setStyleSheet(self._frame_style())
        self.setAttribute(Qt.WA_StyledBackground, True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 1)
        layout.setSpacing(0)

        self.header = QWidget()
        self.header.setObjectName("viewHeader")
        self.header.setAttribute(Qt.WA_StyledBackground, True)
        self.header.setFixedWidth(self.HEADER_WIDTH)
        self.header.setStyleSheet(self._header_style())
        header = QVBoxLayout(self.header)
        header.setContentsMargins(10, 5 if compact else 7, 6, 4 if compact else 6)
        header.setSpacing(1)

        self.kind_label = QLabel("" if compact else view_type_caption(view_type).upper())
        self.kind_label.setStyleSheet(self._caption_style(False))
        header.addWidget(self.kind_label)
        self.kind_label.setHidden(not self.kind_label.text())

        self.difficulty_name_label = QLabel()
        self.difficulty_name_label.setTextFormat(Qt.PlainText)
        self.difficulty_name_label.setWordWrap(True)
        self.difficulty_name_label.setStyleSheet(self._name_style(False))
        bold = QFont(self.difficulty_name_label.font())
        bold.setBold(True)
        room = self.HEADER_WIDTH - header.contentsMargins().left() - header.contentsMargins().right()
        self.difficulty_name_label.setText(breakable_words(difficulty_label, QFontMetrics(bold), room))
        self.difficulty_name_label.setToolTip(difficulty_label)
        header.addWidget(self.difficulty_name_label)
        header.addStretch(1)

        self.controls = QWidget()
        self.controls.setStyleSheet("border: 0; background: transparent;")
        controls = QHBoxLayout(self.controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(1)
        chrome_button_style = (
            "QPushButton { background: transparent; color: #7d8794; border: 0;"
            " border-radius: 4px; font-weight: 600; padding: 1px 5px; }"
            "QPushButton:hover { background: #2a3341; color: #e8edf3; }"
            "QPushButton:checked { color: #ffb347; }"
        )

        self.close_button = QPushButton("\u2715")
        self.close_button.setToolTip(tr("MainWindow", "Close view"))
        self.close_button.clicked.connect(lambda: self.closed.emit(self))
        self.move_up_button = QPushButton("\u25b2")
        self.move_up_button.setToolTip(tr("MainWindow", "Move view up"))
        self.move_up_button.clicked.connect(lambda: self.move_requested.emit(self, -1))
        self.move_down_button = QPushButton("\u25bc")
        self.move_down_button.setToolTip(tr("MainWindow", "Move view down"))
        self.move_down_button.clicked.connect(lambda: self.move_requested.emit(self, 1))
        self.lock_button = QPushButton("\U0001f512")
        self.lock_button.setCheckable(True)
        self.lock_button.setToolTip(tr("MainWindow", "Lock view (read-only)"))
        self.lock_button.toggled.connect(self._set_locked)
        for button in (self.move_up_button, self.move_down_button, self.lock_button, self.close_button):
            button.setFocusPolicy(Qt.NoFocus)
            button.setStyleSheet(chrome_button_style)
            controls.addWidget(button)
        controls.addStretch(1)
        header.addWidget(self.controls)
        policy = self.controls.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.controls.setSizePolicy(policy)
        self.controls.setVisible(False)

        layout.addWidget(self.header)
        self._content_layout = QVBoxLayout()
        self._content_layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(self._content_layout, 1)
        tick_while_shown(self, self._repaint_rim)
        self.header.setCursor(Qt.OpenHandCursor)
        for button in self.controls.findChildren(QPushButton):
            button.setCursor(Qt.ArrowCursor)
        self._drag_from: QPoint | None = None
        self.header.installEventFilter(self)
        self.dimmed = False
        self._overlay = _FrameOverlay(self)

    def eventFilter(self, watched, event) -> bool:
        if watched is not self.header:
            return False
        kind = event.type()
        if kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            self._drag_from = event.globalPosition().toPoint()
            if self.content is not None:
                self.content.setFocus(Qt.MouseFocusReason)
                return True
        elif kind == QEvent.MouseMove and self._drag_from is not None:
            here = event.globalPosition().toPoint()
            if (here - self._drag_from).manhattanLength() >= QApplication.startDragDistance():
                self._drag_from = None
                self.drag_started.emit(self, here)
                return True
        elif kind == QEvent.MouseButtonRelease:
            self._drag_from = None
        return False

    def _rim_region(self) -> QRegion:
        outer = self.rect()
        return QRegion(outer).subtracted(QRegion(outer.adjusted(2, 2, -2, -2)))

    def _repaint_rim(self) -> None:
        if self.focused:
            self._overlay.update(self._rim_region())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._overlay.setGeometry(self.rect())

    def _show_overlay(self) -> None:
        self._overlay.setVisible(self.focused or self.dimmed)
        self._overlay.raise_()
        self._overlay.update()

    def set_dimmed(self, dimmed: bool) -> None:
        """Fade this view while another one on its page is focused.

        Never the gameplay preview (owner, 2026-10-09): it is watched, not
        edited, and the point of it is seeing the result of an edit made in
        another view -- the moment that faded it."""
        dimmed = dimmed and self.view_type != "gameplay"
        if dimmed != self.dimmed:
            self.dimmed = dimmed
            self._show_overlay()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        equalize_button_widths((
            self.close_button, self.move_up_button, self.move_down_button,
            self.lock_button,
        ))

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.controls.setVisible(True)

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.controls.setVisible(self.locked)

    def set_focused(self, focused: bool) -> None:
        """Mark this as the view the tool row acts on. Nothing on screen said
        which one that was; the row follows whichever view last had focus."""
        if focused == self.focused:
            return
        self.focused = focused
        self.header.setStyleSheet(self._header_style())
        self._show_overlay()
        self.kind_label.setStyleSheet(self._caption_style(focused))
        self.difficulty_name_label.setStyleSheet(self._name_style(focused))

    def view_frame_ground(self) -> QColor:
        """The ground its sheet paints, for a lane drawing what shows
        through it (`common.view_underlay`)."""
        return view_ground("#1b212b")

    def _frame_style(self) -> str:
        ground = self.view_frame_ground()
        rgba = f"rgba({ground.red()}, {ground.green()}, {ground.blue()}, {ground.alpha()})"
        return self.FRAME_STYLE.format(ground=rgba)

    def refresh_ground(self) -> None:
        """Re-read View opacity (`set_view_opacity`), and the theme."""
        self.setStyleSheet(self._frame_style())
        self.header.setStyleSheet(self._header_style())

    def _header_style(self) -> str:
        if theme.has_screens():
            return self.SCREEN_FOCUSED_HEADER_STYLE if self.focused else self.SCREEN_HEADER_STYLE
        return self.FOCUSED_HEADER_STYLE if self.focused else self.HEADER_STYLE

    def _caption_style(self, focused: bool) -> str:
        colour = "#ff9dcc" if focused else "#7d8794"
        return f"color: {colour}; font-size: 10px; font-weight: 700; border: 0; background: transparent;"

    def _name_style(self, focused: bool) -> str:
        colour = "#ff9dcc" if focused and self.compact else ("#e8edf3" if self.compact else ACCENT_PINK)
        return f"color: {colour}; font-weight: 700; border: 0; background: transparent;"

    def set_content(self, widget: QWidget) -> None:
        self.content = widget
        self._content_layout.addWidget(widget)
        self._overlay.raise_()

    def _set_locked(self, locked: bool) -> None:
        self.locked = locked
        if self.content is not None:
            self.content.setEnabled(not locked)
        self.controls.setVisible(locked or self.underMouse())


class _FrameOverlay(QWidget):
    """What lies over a view without being part of it: the focused view's
    living rim, or the wash that fades the others. Takes no input and has no
    layout space, so neither changes where anything in the view is."""

    def __init__(self, frame: EditorViewFrame) -> None:
        super().__init__(frame)
        self.frame = frame
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.hide()

    def paintEvent(self, event) -> None:
        frame = self.frame
        painter = QPainter(self)
        if frame.focused:
            paint_living_rim(painter, QRectF(self.rect()), 0, 2, True)
        elif frame.dimmed:
            wash = theme.screen("#11151c")
            wash.setAlphaF(EditorViewFrame.UNFOCUSED_WASH)
            painter.fillRect(event.rect(), wash)


def breakable_words(text: str, metrics: QFontMetrics, width: int) -> str:
    """`text` with a zero-width break point between the letters of any word
    wider than `width`, so word wrap can split it. Words that fit are left
    whole: breaking every word would split ordinary names mid-word too."""
    def split(word: str) -> str:
        return ZERO_WIDTH_SPACE.join(word) if metrics.horizontalAdvance(word) > width else word
    return " ".join(split(word) for word in text.split(" "))


ZERO_WIDTH_SPACE = "\u200b"
