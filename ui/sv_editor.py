"""The SV editor: green lines as a speed graph, with the bounds and steps its drag and labels use."""
from __future__ import annotations

import math
from dataclasses import replace
from bisect import bisect_left, bisect_right
from time import perf_counter
from PySide6.QtCore import QCoreApplication, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QKeySequence, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget
from ui import theme
from ui.smooth_scroll import reduced_motion
from osu_io.timing import TimingPoint, sorted_by_time, uninherited_points
from chart import sv_curves
from chart.sv_curves import sv_ease
from chart.time_axis import TimeAxisMixin
from ui.common import paint_view_ground
from ui.chart_views import (
    SV_LABEL_MIN_SPACING_PX,
    TimelineGameplay,
    active_timing,
    value_label_font,
)


SV_VISUAL_MIN = 0.1


SV_VISUAL_MAX = 2.5


SV_SCALE_FLOOR = 0.01


SV_SCALE_CEILING = 100.0


SV_BOUND_STEPS = ((0.5, 0.5), (0.1, 0.1), (0.0, 0.01))


SV_DRAG_STEP = 0.01


SV_DOT_HIT_RADIUS_PX = 10.0


SV_BRUSH_MAGNET_PX = 10.0


SV_SCALE_GLIDE_MS = 120


SV_BRUSH_EDGE_PX = 8.0


SV_WINDOW_RATIO = 16.0


SV_CURVE_NAMES = {
    "linear": "Linear", "sin_in": "Sin In", "sin_out": "Sin Out", "sin": "Sin",
    "exp1.3": "Exp 1.3", "exp1.6": "Exp 1.6", "true_exp": "True Exp",
}


def sv_curve_name(function_id: str) -> str:
    """A curve's name as Generate SV's chips spell it; a typed exponent is "Exp x"."""
    name = SV_CURVE_NAMES.get(function_id)
    if name is None:
        return "Exp " + function_id[3:] if function_id.startswith("exp") else function_id
    return QCoreApplication.translate("MainWindow", name)


def _sv_bound_step(value: float) -> float:
    """Ladder spacing at `value`: coarse for normal SV, finer near zero."""
    for threshold, step in SV_BOUND_STEPS:
        if value >= threshold:
            return step
    return SV_BOUND_STEPS[-1][1]


def sv_bound_below(value: float) -> float:
    """Largest ladder value strictly below `value`.

    Strictly below, so the line is never drawn along the very edge of the
    graph. Falls to a finer step when the coarse one would land on (or under)
    zero, which a logarithmic axis cannot represent.
    """
    for _threshold, step in SV_BOUND_STEPS:
        candidate = (math.ceil(value / step - 1e-9) - 1) * step
        if candidate >= SV_SCALE_FLOOR:
            return min(candidate, SV_SCALE_CEILING)
    return SV_SCALE_FLOOR


def sv_bound_above(value: float) -> float:
    """Smallest ladder value strictly above `value`."""
    step = _sv_bound_step(value)
    candidate = (math.floor(value / step + 1e-9) + 1) * step
    return max(SV_SCALE_FLOOR * 2, min(candidate, SV_SCALE_CEILING))


class SVEditorView(TimeAxisMixin, QWidget):
    """M4: view and edit [TimingPoints]' inherited (SV) points on a time axis.

    Vertical-line colour follows the same rule as the timing overview bar,
    resolved per timestamp rather than per point: **red** where only an
    uninherited (BPM) point sits, **green** where only inherited (SV) points
    sit, **yellow** where both share the millisecond. Resolving per point
    instead drew the two lines on top of each other and whichever came last
    in file order won, which is why a BPM point with SV stacked on it used to
    render as a plain green line.

    A line connects the effective SV over time; dragging a point in select
    *or* green-line mode moves it, either vertically (SV) or horizontally
    (retime), decided by how close the click landed to the point's own value
    dot -- see _drag_axis_for_click. Green-line mode also shows a snapped
    ghost line under the cursor before placing, mirroring the chart view's
    placement ghost. Holds no MainWindow reference -- like TimelineGameplay,
    it emits requests and the owner applies them.
    """

    seek_requested = Signal(float)
    snap_changed_by_wheel = Signal(int)
    function_range_requested = Signal(float, float)
    curve_rewrite_requested = Signal(list)
    picked_changed = Signal(str)
    brush_toggle_requested = Signal()
    brush_requested = Signal(float, float, float, float)
    curve_edit_requested = Signal(float, float, str, float, float, float)
    point_add_requested = Signal(float, float)
    point_time_edit_requested = Signal(int, float)
    point_sv_edit_requested = Signal(int, float)
    point_volume_edit_requested = Signal(int, int)
    point_volume_dialog_requested = Signal(int)
    point_delete_requested = Signal(int)
    timing_line_edit_requested = Signal(int)
    points_delete_requested = Signal(object)
    zoom_changed = Signal(float)

    MAX_WINDOW_MS = 120000.0

    DESIGN_HEIGHT = TimelineGameplay.DESIGN_HEIGHT
    MIN_HEIGHT = TimelineGameplay.MIN_HEIGHT

    def __init__(self) -> None:
        super().__init__()

        self.timing_points: list[TimingPoint] = []
        self.current_time = 0.0
        self.window_ms = 4000.0
        self.snap_divisor = 4
        self.tool = "select"
        self.volume_mode = False

        self.drag_start_x: float | None = None
        self.drag_anchor_time: float | None = None
        self.drag_mouse_x = 0.0
        self.wheel_accumulator = 0.0
        self.last_rendered_time = -1.0
        self._drag_point: TimingPoint | None = None
        self._drag_axis: str = "time"
        self._last_drag_value: float | None = None
        self.point_times: set[int] | None = None
        self.point_times_for = None
        self._visible_points: list[TimingPoint] = []
        self.show_bpm_labels = True
        self._series: list[tuple[float, float]] = []
        self._series_times: list[float] = []
        self._volume_series: list[tuple[float, float]] = []
        self._volume_series_times: list[float] = []
        self._line_kinds: dict[float, str] = {}
        self._line_kind_times: list[float] = []
        self._bpm_at: dict[float, float] = {}
        self._beat_points: list[TimingPoint] = []
        self._cache_key = None
        self._cache_len = -1
        self.autoscale = True
        self.scale_min = SV_VISUAL_MIN
        self.scale_max = SV_VISUAL_MAX
        self._cam: float | None = None
        self._cam_goal = 0.0
        self._cam_time = 0.0
        self._pan_timer = QTimer(self)
        self._pan_timer.setInterval(16)
        self._pan_timer.timeout.connect(self._pan_tick)
        self._brush_pointer: tuple[QPointF, bool] | None = None
        self.scale_glide_ms = SV_SCALE_GLIDE_MS
        self._notes: list = []
        self._cache_serial = 0
        self._runs_cache: tuple | None = None
        self._label_rects: list[tuple[QRectF, sv_curves.Run]] = []
        self.select_anchor_time: float | None = None
        self.select_mouse_x = 0.0
        self.auto_scroll_timer = QTimer(self)
        self.auto_scroll_timer.setInterval(16)
        self.auto_scroll_timer.timeout.connect(self._auto_scroll_selection)
        self.selected_uids: set[int] = set()
        self._brush: list[float] | None = None
        self.picked: tuple[float, float] | None = None
        self._pending_pick: tuple[float, float] | None = None
        self._handle: list | None = None
        self._handle_rects: list[tuple[QRectF, bool]] = []
        self._brush_pill = QRectF()
        self.brush_toggle_enabled = False
        self._anchors: list = []
        self.brush_function = lambda: "linear"

        self.setMouseTracking(True)
        self._hover_time: float | None = None
        self._hover_sv: float | None = None

        self.restyle_pens()

        self.setMinimumHeight(self.MIN_HEIGHT)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)


    def restyle_pens(self) -> None:
        """The graph's pens, built once. Through `theme.screen`, so on NSO's
        pink lanes its whites are violet and its pale greens and yellow a
        shade deeper. Rebuilt on a theme switch (retheme)."""
        self.red_pen = QPen(QColor(255, 90, 90, 230), 2)
        self.green_pen = QPen(theme.screen_rgba(90, 225, 130, 230), 2)
        self.yellow_pen = QPen(theme.screen_rgba(255, 212, 0, 235), 2)
        self.selected_pen = QPen(theme.screen_rgba(255, 255, 255, 240), 3)
        self.ghost_pen = QPen(theme.screen_rgba(140, 255, 185, 130), 2, Qt.DashLine)
        self.graph_pen = QPen(theme.screen_rgba(140, 255, 185, 210), 2)
        self.range_brush = QColor(190, 195, 205, 40)
        self.label_pen = QPen(theme.screen_rgba(225, 230, 240, 235), 1)
        self.label_font = value_label_font(self.font())
        self.value_pen = QPen(theme.screen("#ff9dcc"), 1)
        self.cursor_pen = QPen(theme.screen("#ffffff"), 2)

    def load_document(self, document) -> None:
        self.refresh_points(document)
        self.current_time = float(self.timing_points[0].time if self.timing_points else 0)
        self.update()

    def refresh_points(self, document) -> None:
        """Re-read timing points after an edit, without resetting the cursor."""
        if self.point_times_for is not None:
            self.point_times = self.point_times_for(document)
        self._notes = list(getattr(document, "hit_objects", ()))
        self.set_timing_points(document.timing_points)
        live = {point.uid for point in self.timing_points}
        self.selected_uids &= live
        self.update()

    def set_timing_points(self, points) -> None:
        """Adopt a point list (any order) and rebuild the paint caches."""
        self.timing_points = (
            self.sorted_points_for(points) if self.sorted_points_for is not None
            else sorted_by_time(points)
        )
        if len(self.timing_points) != self._cache_len:
            self._cache_len = len(self.timing_points)
            self._cache_key = None
        else:
            key = (
                [
                    (p.uid, p.time, p.beat_length, p.uninherited_flag, p.volume, p.effects, p.meter)
                    for p in self.timing_points
                ],
                None if self.point_times is None else frozenset(self.point_times),
                self.volume_mode, self.show_bpm_labels, self.autoscale,
            )
            if key == self._cache_key:
                return
            self._cache_key = key
        if self.kiai_bands_for is not None:
            self.kiai_bands = self.kiai_bands_for(self.timing_points)
        else:
            self.set_kiai_from(self.timing_points)
        self._rebuild_caches()

    def _rebuild_caches(self) -> None:
        """Per-timestamp series and line colours, computed once per edit.

        These used to be rebuilt from every point on every paint -- three full
        passes per frame, per open view, at the playback frame rate. On an
        ordinary map that is invisible; on a gimmick map carrying tens of
        thousands of timing points it is the difference between scrolling and
        a frozen window.
        """
        self._cache_serial += 1
        self._visible_points = (
            self.timing_points if self.point_times is None
            else [
                point for point in self.timing_points
                if not point.uninherited and round(point.time) in self.point_times
            ]
        )
        kinds: dict[float, set[bool]] = {}
        if self.volume_mode:
            self._series, self._series_times = [], []
            by_time_volume: dict[float, float] = {}
            for point in self._visible_points:
                kinds.setdefault(point.time, set()).add(point.uninherited)
                by_time_volume[point.time] = float(point.volume)
            self._volume_series = sorted(by_time_volume.items())
            self._volume_series_times = [time_ms for time_ms, _volume in self._volume_series]
        else:
            self._volume_series, self._volume_series_times = [], []
            by_time: dict[float, float] = {}
            for point in self._visible_points:
                kinds.setdefault(point.time, set()).add(point.uninherited)
                if point.uninherited and point.time in by_time:
                    continue
                by_time[point.time] = point.sv_multiplier
            self._series = sorted(by_time.items())
            self._series_times = [time_ms for time_ms, _sv in self._series]
        self._line_kinds = {
            time_ms: "yellow" if len(flags) > 1 else "red" if True in flags else "green"
            for time_ms, flags in kinds.items()
        }
        self._line_kind_times = sorted(self._line_kinds)
        self._bpm_at = {}
        if self.show_bpm_labels:
            for point in self.timing_points:
                if not point.uninherited:
                    continue
                bpm = point.bpm
                if bpm:
                    self._bpm_at[point.time] = bpm
        self._beat_points = (
            self.uninherited_points_for(self.timing_points) if self.uninherited_points_for is not None
            else uninherited_points(self.timing_points)
        )
        self._beat_times = [point.time for point in self._beat_points]
        if self.volume_mode:
            self.scale_min, self.scale_max = 0.0, 100.0

    def set_snap_divisor(self, divisor: int) -> None:
        self.snap_divisor = divisor
        self.update()

    def set_tool(self, tool: str) -> None:
        self.tool = tool
        self.update()

    def line_kinds(self) -> dict[float, str]:
        """{millisecond: "red" | "green" | "yellow"} for the vertical lines, cached per edit.

        One entry per *timestamp*, not per point. Painting one line per point
        meant an uninherited and an inherited point sharing a millisecond drew
        over each other and file order picked the winner, so a BPM line with
        SV stacked on it rendered green -- indistinguishable from a plain SV
        point. Same convention as TimingOverviewBar's markers: yellow means
        both kinds are here.
        """
        return self._line_kinds

    def selected_points(self) -> list[TimingPoint]:
        """Selected inherited points in time order, for copy and for Delete."""
        return sorted(
            (point for point in self.timing_points if point.uid in self.selected_uids),
            key=lambda point: (point.time, point.uid),
        )


    def _margin_scale(self) -> float:
        """How much of the designed margins this view's height can afford.

        The margins hold the axis labels and the BPM text, and at DESIGN_HEIGHT
        they cost 56 of 180 pixels. Kept at that on a gimmick band -- a third of
        its height -- they left the curve confined to the middle of the view.
        """
        return min(1.0, self.height() / self.DESIGN_HEIGHT)

    def _graph_top(self) -> float:
        return 20.0 * self._margin_scale()

    def _graph_bottom(self) -> float:
        return self.height() - 36.0 * self._margin_scale()

    def _sv_to_y(self, sv: float, top: float, bottom: float) -> float:
        low, high = self.scale_min, self.scale_max
        clamped = max(low, min(high, sv))
        if self.volume_mode:
            ratio = (clamped - low) / (high - low)
        else:
            ratio = (math.log(clamped) - math.log(low)) / (math.log(high) - math.log(low))
        return bottom - ratio * (bottom - top)

    def _y_to_sv(self, y: float, top: float, bottom: float) -> float:
        """The SV under `y`, which is **not** bounded by the drawn axis.

        SV_VISUAL_MIN/MAX are a *drawing* bound -- the floor is fixed so one
        0.05x stop does not squash a whole map into the top of the graph. The
        values a green line may hold are SV_SCALE_FLOOR..SV_SCALE_CEILING.
        Clamping to the graph made the bottom pixel 0.1x, so everything down
        to 0.01x was unreachable by dragging, and mirrored it at the top: the
        ceiling autoscales to the map's own maximum, so no drag could ever
        make a point faster than the fastest one already there. Drag past
        either edge and the log scale carries on to the real limit.

        Volume is the exception: 0-100% is the whole range, not a window on
        one, so there is nothing outside it to reach.
        """
        low, high = self.scale_min, self.scale_max
        ratio = (bottom - y) / max(1.0, bottom - top)
        if self.volume_mode:
            return low + max(0.0, min(1.0, ratio)) * (high - low)
        return math.exp(min(math.log(SV_SCALE_CEILING), max(
            math.log(SV_SCALE_FLOOR),
            math.log(low) + ratio * (math.log(high) - math.log(low)))))

    def update_scale(self) -> tuple[float, float]:
        """The current axis: a fixed-size window that follows the speed.

        The window is SV_WINDOW_RATIO wide (log space, as drawn). It holds still
        while the speeds on screen are inside it -- the line rises across it --
        and eases (never jumps) by just enough when they would leave
        (`_camera_goal`), instead of a limit that grows and shrinks the line
        back in place (owner, 2026-12-10). This replaced a document-wide axis whose
        ceiling was the map's fastest point, which left ordinary SV a thin
        band under one spike.

        Frozen for the length of a brush stroke except where the stroke pulls
        it (`_pan_for`). `autoscale = False` still freezes whatever a caller
        set by hand. In volume_mode the axis is a fixed 0%-100%, because that
        is what a volume percentage is.
        """
        if self.volume_mode:
            self.scale_min, self.scale_max = 0.0, 100.0
            return self.scale_min, self.scale_max
        if not self.autoscale:
            return self.scale_min, self.scale_max
        if self._brush is None:
            self._cam_goal = self._camera_goal()
        now = perf_counter()
        if self._cam is None or self.scale_glide_ms <= 0 or reduced_motion():
            self._cam = self._cam_goal
        else:
            dt = min(0.1, max(0.0, now - self._cam_time))
            self._cam += (self._cam_goal - self._cam) * (1.0 - math.exp(-dt * 1000.0 / self.scale_glide_ms))
            if abs(self._cam_goal - self._cam) > 1e-3:
                QTimer.singleShot(0, self.update)
            else:
                self._cam = self._cam_goal
        self._cam_time = now
        half = math.log(SV_WINDOW_RATIO) / 2
        self.scale_min = math.exp(self._cam - half)
        self.scale_max = math.exp(self._cam + half)
        return self.scale_min, self.scale_max

    def _camera_limits(self) -> tuple[float, float]:
        half = math.log(SV_WINDOW_RATIO) / 2
        return math.log(SV_SCALE_FLOOR) + half, math.log(SV_SCALE_CEILING) - half

    def _camera_goal(self) -> float:
        """Where the window wants to be, as a log centre.

        It stays *put* while the speeds on screen stay inside it, so a climb is
        the line itself rising across a still frame -- the drama is in the line,
        not in the numbers sliding past it (owner, 2026-12-10). It moves only
        when the line would leave: the least that brings the visible speeds
        back in (just the playhead's when they do not all fit), with a margin so
        the line is not drawn on the very edge. First sight of a document centres
        on what is there."""
        half = self.window_ms / 2
        first = bisect_left(self._series_times, self.current_time - half)
        last = bisect_right(self._series_times, self.current_time + half)
        values = [sv for _time_ms, sv in self._series[max(0, first - 1):last]]
        at = bisect_right(self._series_times, self.current_time) - 1
        playhead = self._series[at][1] if at >= 0 else 1.0
        # Sliders and spinners are given 10x+ speeds to hide or stretch them; the
        # window follows the speeds circles play at, or a brush at the top edge
        # draws a speed nobody maps (owner, 2026-12-10). Never fewer than one value.
        played = [
            self._series[i][1]
            for note in self._notes
            if note.is_circle and self.current_time - half <= note.time <= self.current_time + half
            and (i := bisect_right(self._series_times, note.time) - 1) >= 0
        ]
        if played:
            values = played
            playhead = min(max(playhead, min(played)), max(played))
        values.append(playhead)
        low, high = math.log(min(values)), math.log(max(values))
        reach = math.log(SV_WINDOW_RATIO) / 2
        floor, ceiling = self._camera_limits()
        if self._cam is None:
            centre = (low + high) / 2 if high - low <= 2 * reach else math.log(playhead)
            return min(ceiling, max(floor, centre))
        if high - low > 2 * reach:
            low = high = math.log(playhead)
        inner = reach * 0.85
        centre = self._cam_goal
        if high > centre + inner:
            centre = high - inner
        elif low < centre - inner:
            centre = low + inner
        return min(ceiling, max(floor, centre))

    def _pan_for(self, y: float, seconds: float) -> None:
        """A stroke held at the top or bottom edge slides the window that way,
        so the speed keeps rising under the pointer instead of the line being
        capped at a limit."""
        if not self.autoscale or self.volume_mode:
            return
        top, bottom = self._graph_top(), self._graph_bottom()
        speed = math.log(SV_WINDOW_RATIO) * 0.5 * seconds
        floor, ceiling = self._camera_limits()
        if y <= top + SV_BRUSH_EDGE_PX:
            self._cam_goal = min(ceiling, self._cam_goal + speed)
        elif y >= bottom - SV_BRUSH_EDGE_PX:
            self._cam_goal = max(floor, self._cam_goal - speed)

    def _pan_tick(self) -> None:
        """While a stroke is held at an edge: pan, and let the stroke's own end
        ride along with the pointer as the axis moves under it."""
        if self._brush is None or self._brush_pointer is None:
            self._pan_timer.stop()
            return
        pos, free = self._brush_pointer
        self._pan_for(pos.y(), 0.016)
        self.update_scale()
        self._brush[2:] = self._brush_end(pos, free)
        self.update()

    def _stop_glide(self) -> None:
        """Land the window where it was going: a stroke starts against a fixed one."""
        if self._cam is not None:
            self._cam = self._cam_goal

    def sv_series(self) -> list[tuple[float, float]]:
        """[(time, effective SV)], one entry per timestamp, cached per edit.

        A red (uninherited) line resets SV to 1.0x, but only when nothing else
        sits on that millisecond: mappers routinely stack a green line on a red
        one precisely to set the speed the new BPM section starts at, and osu!
        gives the later line in file order the final say. Emitting one entry
        per *point* meant the red line contributed a 1.0x sample the green line
        immediately overwrote, which showed up as a spike down to 1.0x at every
        BPM change that had SV on it.
        """
        return self._series

    def _nearest_inherited(self, x: float, radius_px: float = 20.0) -> TimingPoint | None:
        best = None
        best_distance = None
        for point in self._visible_points:
            if point.uninherited:
                continue
            distance = abs(self.x_for_time(point.time) - x)
            if distance <= radius_px and (best_distance is None or distance <= best_distance):
                best = point
                best_distance = distance
        return best

    def _nearest_point(self, x: float, radius_px: float = 20.0) -> TimingPoint | None:
        """Nearest point of either kind, for select-mode drag-to-retime.

        `<=` on the tie: see `_nearest_inherited` on why the last of an
        exact-millisecond tie is the point actually in force.
        """
        best = None
        best_distance = None
        for point in self._visible_points:
            distance = abs(self.x_for_time(point.time) - x)
            if distance <= radius_px and (best_distance is None or distance <= best_distance):
                best = point
                best_distance = distance
        return best

    def _placement_time(self, x: float) -> float:
        """Where a green line placed at `x` would go.

        In a layer that owns a fixed set of milliseconds (`point_times`), the
        nearest of those rather than the nearest snap division. A green line
        anywhere else in such a layer is invisible in it -- `_rebuild_caches`
        filters on exactly this set -- and gets reset to 1.0x by the next
        uninherited line anyway, which is why placement used to look like it
        did nothing at all.
        """
        if self.point_times:
            return float(min(self.point_times, key=lambda t: abs(self.x_for_time(t) - x)))
        return self.snap_ms(self.time_for_x(x))

    def _dot_position(self, point: TimingPoint) -> QPointF:
        """Screen position of a green point's value dot, for the click-radius
        test that decides whether a drag adjusts SV or retimes the line."""
        return QPointF(
            self.x_for_time(point.time),
            self._sv_to_y(point.sv_multiplier, self._graph_top(), self._graph_bottom()),
        )

    def _drag_axis_for_click(self, point: TimingPoint, pos: QPointF) -> str:
        """"value" (adjust SV) if the click landed on the point's dot, else
        "time" (retime). An uninherited point has no SV, so it is always
        "time" -- see SV_DOT_HIT_RADIUS_PX for the threshold.

        **Always "value" in volume_mode**, dot or no dot. That layer's vertical
        axis is hitsound volume, and its lines belong to the milliseconds they
        sit on -- a barline, a note, a kiai edge. Retiming one there does not
        move a value, it moves the section boundary out from under whatever put
        it there, so the layer offers no horizontal drag at all.
        """
        if self.volume_mode:
            return "value"
        if point.uninherited:
            return "time"
        dot = self._dot_position(point)
        distance = math.hypot(pos.x() - dot.x(), pos.y() - dot.y())
        return "value" if distance <= SV_DOT_HIT_RADIUS_PX else "time"


    def mouseDoubleClickEvent(self, event) -> None:
        """Double click any line to retype its SV (or BPM) and its time.

        Reaches red lines too: this view draws both kinds, and a BPM line
        double-clicked here is the same edit the chart layers offer.
        """
        if event.button() != Qt.LeftButton:
            super().mouseDoubleClickEvent(event)
            return
        point = self._nearest_point(event.position().x())
        if point is None:
            super().mouseDoubleClickEvent(event)
            return
        if self.volume_mode:
            self.point_volume_dialog_requested.emit(point.uid)
        else:
            self.timing_line_edit_requested.emit(point.uid)
        event.accept()

    def _begin_point_drag(self, point: TimingPoint, axis: str, press_y: float = 0.0) -> None:
        self._drag_point = point
        self._drag_axis = axis
        self._drag_press_y = press_y
        self._drag_start_sv = point.sv_multiplier
        self._last_drag_value = None if self.volume_mode else self._drag_start_sv
        self.selected_uids = {point.uid}
        self.grabMouse()
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.RightButton:
            if (self.drag_anchor_time is not None or self.select_anchor_time is not None) and (
                self._press_is_on_timing_bar(event.globalPosition().toPoint())
            ):
                self._bar_scrubbing = True
                self._scrub_bar_to(event.globalPosition().toPoint())
                event.accept()
                return
            point = self._nearest_inherited(event.position().x())
            if point is not None and point.uid in self.selected_uids:
                self.points_delete_requested.emit([p.uid for p in self.selected_points()])
            elif point is not None:
                self.point_delete_requested.emit(point.uid)
            event.accept()
            return
        if event.button() != Qt.LeftButton:
            return

        if self.tool in ("function", "kiai", "volume"):
            self.drag_start_x = event.position().x()
            self.drag_mouse_x = self.drag_start_x
            self.drag_anchor_time = self.time_for_x(self.drag_start_x)
            self.grabMouse()
            self.update()
            event.accept()
            return

        if self._brush_pill.contains(event.position()):
            self.brush_toggle_requested.emit()
            event.accept()
            return
        for rect, end in self._handle_rects:
            if rect.contains(event.position()):
                run = self.picked_run()
                if run is not None:
                    self._handle = [end, run]
                    self.grabMouse()
                    event.accept()
                    return
        if self.tool != "brush":
            for rect, run in self._label_rects:
                if rect.contains(event.position()):
                    key = (run.start.source_time, run.end.source_time)
                    if self.picked == key:
                        self.curve_edit_requested.emit(
                            run.start.time, run.end.time, run.function, run.start.value, run.end.value,
                            run.start.source_time - run.start.time)
                    else:
                        self.pick_run(run)
                    event.accept()
                    return
        if self.tool == "brush":
            self._stop_glide()
            t, v = self._brush_end(event.position(), event.modifiers() & Qt.AltModifier)
            self._brush = [t, v, t, v]
            self._brush_pointer = (event.position(), bool(event.modifiers() & Qt.AltModifier))
            self._pan_timer.start()
            self.grabMouse()
            self.update()
            event.accept()
            return

        if self.tool == "green_line":
            existing = self._nearest_inherited(event.position().x())
            if existing is not None:
                self._begin_point_drag(existing, self._drag_axis_for_click(existing, event.position()),
                                       event.position().y())
                event.accept()
                return
            time_ms = self._placement_time(event.position().x())
            sv = round(self._y_to_sv(event.position().y(), self._graph_top(), self._graph_bottom())
                       / SV_DRAG_STEP) * SV_DRAG_STEP
            self.point_add_requested.emit(time_ms, sv)
            event.accept()
            return

        point = self._nearest_point(event.position().x()) if self.tool != "scale" else None
        if point is not None:
            self._begin_point_drag(point, self._drag_axis_for_click(point, event.position()),
                                   event.position().y())
            event.accept()
            return
        self.selected_uids.clear()
        self.select_anchor_time = self.time_for_x(event.position().x())
        self.select_mouse_x = event.position().x()
        self.grabMouse()
        self.auto_scroll_timer.start()
        self.update()
        event.accept()

    def curve_runs(self) -> list[sv_curves.Run]:
        """The Generate SV curves the green lines around the playhead follow,
        read back by the same detector the conversions use.

        Only a window's worth either side of the playhead, and cached per edit
        and per window: a gimmick map carries tens of thousands of lines and
        the whole map is not on screen. Not in a gimmick layer or the volume
        graph, whose lines are not SV curves over notes."""
        if self.volume_mode or self.point_times is not None or not self._notes:
            return []
        span = max(1.0, self.window_ms)
        bucket = int(self.current_time // span)
        key = (self._cache_serial, bucket)
        if self._runs_cache is not None and self._runs_cache[0] == key:
            return self._runs_cache[1]
        found = sv_curves.anchors(
            self.timing_points, self._notes, (bucket - 1) * span, (bucket + 2) * span)
        runs = [
            run for run in sv_curves.detect_runs(found)
            if run.function != sv_curves.STEP
            and abs(run.end.value - run.start.value) > sv_curves.tolerance(run.start.value)
        ]
        self._runs_cache = (key, runs)
        self._anchors = found
        return runs

    def picked_run(self) -> sv_curves.Run | None:
        """The picked curve as the chart reads now (None once an edit broke it).
        taiko-rs's `picked_run`: a pick is its two source times, not an object."""
        if self.picked is None:
            return None
        for run in self.curve_runs():
            if (run.start.source_time, run.end.source_time) == self.picked:
                return run
        return None

    def set_picked(self, key: tuple[float, float] | None) -> None:
        self.picked = key
        run = self.picked_run()
        self.picked = key if run is not None else None
        self.selected_uids = set() if run is None else {
            p.uid for p in self.timing_points
            if not p.uninherited and key[0] <= p.time <= key[1]}
        self.picked_changed.emit(run.function if run is not None else "")
        self.update()

    def pick_run(self, run: sv_curves.Run) -> None:
        self.set_picked((run.start.source_time, run.end.source_time))

    def _rewrite(self, run: sv_curves.Run, function: str, v0: float, v1: float) -> None:
        """Values only, along `function` between `v0` and `v1`, on the lines
        the curve already has: their times never move (taiko-rs's
        `rewrite_run`). One undo step per drag, merged by the command."""
        lo, hi = run.start.source_time, run.end.source_time
        by_time = {p.time: p for p in self.timing_points if not p.uninherited}
        moved = replace(run, function=function, start=replace(run.start, value=v0),
                        end=replace(run.end, value=v1))
        changes = []
        for anchor in self._anchors:
            point = by_time.get(anchor.source_time)
            if point is not None and lo <= anchor.source_time <= hi:
                changes.append((point.uid, min(10.0, max(0.01, round(moved.curve_at(anchor.time), 4)))))
        if changes:
            self.curve_rewrite_requested.emit(changes)

    def rewrite_picked(self, function: str) -> None:
        """A new curve type over the picked curve, in place."""
        run = self.picked_run()
        if run is not None and function != run.function:
            self._rewrite(run, function, run.start.value, run.end.value)

    def _drag_handle(self, y: float) -> None:
        end, run = self._handle
        v = round(self._y_to_sv(y, self._graph_top(), self._graph_bottom()) / SV_DRAG_STEP) * SV_DRAG_STEP
        v = min(10.0, max(0.01, v))
        self._rewrite(run, run.function, run.start.value if end else v, v if end else run.end.value)
        self._handle[1] = self.picked_run() or run

    def _consume_pending_pick(self) -> None:
        """After a stroke lands the new lines are the selection and the curve is
        picked, ready to fix with its handles (taiko-rs does the same)."""
        if self._pending_pick is None:
            return
        t0, t1 = self._pending_pick
        runs = [r for r in self.curve_runs() if r.start.time >= t0 - 2 and r.end.time <= t1 + 2]
        if runs:
            self._pending_pick = None
            self.pick_run(max(runs, key=lambda r: r.end.time - r.start.time))

    def _brush_end(self, pos: QPointF, free: bool) -> tuple[float, float]:
        """Where a brush end at `pos` lands: on a green line's dot within
        SV_BRUSH_MAGNET_PX, so strokes join the lines already there (Alt: never),
        else on the snap grid at the pointer's height. Ported from taiko-rs's
        brush."""
        if not free:
            near = min(
                (point for point in self._visible_points if not point.uninherited),
                key=lambda p: math.hypot(
                    self._dot_position(p).x() - pos.x(), self._dot_position(p).y() - pos.y()),
                default=None,
            )
            if near is not None:
                dot = self._dot_position(near)
                if math.hypot(dot.x() - pos.x(), dot.y() - pos.y()) <= SV_BRUSH_MAGNET_PX:
                    return float(near.time), near.sv_multiplier
        sv = round(self._y_to_sv(pos.y(), self._graph_top(), self._graph_bottom()) / SV_DRAG_STEP) * SV_DRAG_STEP
        return self._placement_time(pos.x()), round(sv, 2)

    def _update_range_selection(self) -> None:
        if self.select_anchor_time is None:
            return
        a, b = sorted((self.select_anchor_time, self.time_for_x(self.select_mouse_x)))
        self.selected_uids = {
            point.uid
            for point in self._visible_points
            if not point.uninherited and a <= point.time <= b
        }
        self.update()

    def _scrub_bar_to(self, global_pos) -> None:
        """Move the playhead to the timing bar under `global_pos`, and grow
        whichever range drag is currently live to follow it.

        The anchor stays pinned in time -- only `current_time` changes, and
        the view scrolls under it -- so the far edge (`self.time_for_x` of the
        moving side) always reads as the scrub target once the view re-centres
        on it. Only one of `drag_anchor_time` / `select_anchor_time` is ever
        set at a time (function-range mode vs. select mode), so exactly one
        branch here has anything to update.
        """
        self.current_time = self._time_on_timing_bar(global_pos)
        self.seek_requested.emit(self.current_time)
        if self.drag_anchor_time is not None:
            self.drag_mouse_x = self.x_for_time(self.current_time)
            self.update()
        elif self.select_anchor_time is not None:
            self.select_mouse_x = self.x_for_time(self.current_time)
            self._update_range_selection()

    def _auto_scroll_selection(self) -> None:
        """Scroll the view when a rubber-band drag runs past its edges.

        Same acceleration curve as TimelineGameplay's: without it, a selection
        can never be larger than one screenful, since the view stands still
        however far the cursor goes.
        """
        if self.select_anchor_time is None:
            self.auto_scroll_timer.stop()
            return
        if self.auto_scroll_step(self.select_mouse_x):
            self._update_range_selection()

    def mouseMoveEvent(self, event) -> None:
        if self._bar_scrubbing:
            self._scrub_bar_to(event.globalPosition().toPoint())
            return
        if self.drag_anchor_time is not None:
            self.drag_mouse_x = event.position().x()
            self.update()
            return
        if self.select_anchor_time is not None:
            self.select_mouse_x = event.position().x()
            self._update_range_selection()
            return
        if self._handle is not None:
            self._drag_handle(event.position().y())
            return
        if self._brush is not None:
            self._brush_pointer = (event.position(), bool(event.modifiers() & Qt.AltModifier))
            self._brush[2:] = self._brush_end(*self._brush_pointer)
            self.update()
            return
        if self._drag_point is not None:
            if self._drag_axis == "value":
                if self.volume_mode:
                    value = round(self._y_to_sv(
                        event.position().y(), self._graph_top(), self._graph_bottom()))
                else:
                    moved = round(self._drag_press_y - event.position().y())
                    value = self._drag_start_sv if moved == 0 else round(max(
                        SV_SCALE_FLOOR, min(SV_SCALE_CEILING, (round(
                            self._drag_start_sv / SV_DRAG_STEP) + moved) * SV_DRAG_STEP)), 2)
                if value != self._last_drag_value:
                    self._last_drag_value = value
                    if self.volume_mode:
                        self.point_volume_edit_requested.emit(self._drag_point.uid, int(value))
                    else:
                        self.point_sv_edit_requested.emit(self._drag_point.uid, value)
            else:
                self.point_time_edit_requested.emit(
                    self._drag_point.uid, self._placement_time(event.position().x())
                )
            self.update()
            return
        self._hover_time = self.time_for_x(event.position().x())
        self._hover_sv = round(self._y_to_sv(event.position().y(), self._graph_top(), self._graph_bottom())
                               / SV_DRAG_STEP) * SV_DRAG_STEP
        self.update()

    def leaveEvent(self, event) -> None:
        """See TimelineGameplay.leaveEvent."""
        self._hover_time = None
        self._hover_sv = None
        super().leaveEvent(event)
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.RightButton:
            self._bar_scrubbing = False
            event.accept()
            return
        if self.drag_anchor_time is not None:
            self.releaseMouse()
            a, b = sorted((self.drag_anchor_time, self.time_for_x(self.drag_mouse_x)))
            if self.tool == "kiai":
                a, b = self.snap_ms(a), self.snap_ms(b)
            self.drag_start_x = None
            self.drag_anchor_time = None
            self.update()
            if b - a >= 1.0:
                self.function_range_requested.emit(max(0.0, a), max(0.0, b))
            return
        if self.select_anchor_time is not None:
            self.auto_scroll_timer.stop()
            self.releaseMouse()
            a, b = sorted((self.select_anchor_time, self.time_for_x(self.select_mouse_x)))
            self.select_anchor_time = None
            self.update()
            if self.tool == "scale" and self.selected_uids:
                self.function_range_requested.emit(max(0.0, a), max(0.0, b))
            return
        if self._handle is not None:
            self.releaseMouse()
            self._handle = None
            self.update()
            return
        if self._brush is not None:
            self.releaseMouse()
            t0, v0, t1, v1 = self._brush
            self._pan_timer.stop()
            self._brush = None
            self.update()
            if abs(t1 - t0) >= 2.0:
                if t1 < t0:
                    t0, v0, t1, v1 = t1, v1, t0, v0
                self._pending_pick = (t0, t1)
                self.brush_requested.emit(t0, v0, t1, v1)
            return
        if self._drag_point is not None:
            self.releaseMouse()
            self._drag_point = None


    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            if self.picked is not None and self._brush is None:
                self.set_picked(None)
                event.accept()
                return
            if self._brush is not None:
                self.releaseMouse()
                self._pan_timer.stop()
                self._brush = None
                self.update()
                event.accept()
                return
            if self.selected_uids:
                self.selected_uids.clear()
                self.update()
                event.accept()
                return
            super().keyPressEvent(event)
            return

        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            if self.selected_uids:
                self.points_delete_requested.emit([point.uid for point in self.selected_points()])
            event.accept()
            return

        if event.matches(QKeySequence.StandardKey.SelectAll):
            start_time = self.current_time - self.window_ms / 2
            end_time = self.current_time + self.window_ms / 2
            self.selected_uids = {
                point.uid
                for point in self._visible_points
                if not point.uninherited and start_time <= point.time <= end_time
            }
            self.update()
            event.accept()
            return

        super().keyPressEvent(event)


    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        paint_view_ground(self, painter, "#151b24")
        self.draw_kiai_bands(painter)
        painter.setRenderHint(QPainter.Antialiasing, True)

        top = self._graph_top()
        bottom = self._graph_bottom()
        start_time = self.current_time - self.window_ms / 2
        end_time = self.current_time + self.window_ms / 2
        self.update_scale()

        for anchor, mouse_x in (
            (self.drag_anchor_time, self.drag_mouse_x),
            (self.select_anchor_time, self.select_mouse_x),
        ):
            if anchor is None:
                continue
            anchor_x = self.x_for_time(anchor)
            current_x = max(0.0, min(float(self.width()), mouse_x))
            left, width = min(anchor_x, current_x), abs(current_x - anchor_x)
            painter.fillRect(QRectF(left, 0, width, self.height()), self.range_brush)

        painter.setPen(QPen(theme.screen("#3a4554"), 1))
        painter.drawLine(0, int(bottom), self.width(), int(bottom))
        self._draw_scale_guides(painter, top, bottom)

        pens = {"red": self.red_pen, "green": self.green_pen, "yellow": self.yellow_pen}
        selected_times = (
            {point.time for point in self.timing_points if point.uid in self.selected_uids}
            if self.selected_uids
            else frozenset()
        )

        first = bisect_left(self._line_kind_times, start_time - self.window_ms * 0.1)
        after_last = bisect_right(self._line_kind_times, end_time + self.window_ms * 0.1)
        last_drawn: tuple[int, str] | None = None
        previous_x = -1e9
        row = QImage(self.width(), 1, QImage.Format_ARGB32_Premultiplied)
        row.fill(Qt.transparent)
        lines = QPainter(row)
        lines.setRenderHint(QPainter.Antialiasing, painter.testRenderHint(QPainter.Antialiasing))
        labels: list[tuple[float, float]] = []
        for time_ms in self._line_kind_times[first:after_last]:
            kind = self._line_kinds[time_ms]
            x = self.x_for_time(time_ms)
            if x < -80 or x > self.width() + 80:
                continue
            selected = time_ms in selected_times
            clear_of_previous = x - previous_x >= SV_LABEL_MIN_SPACING_PX
            previous_x = x
            if not selected and last_drawn == (round(x), kind):
                continue
            last_drawn = (round(x), kind)
            if selected:
                lines.setPen(self.selected_pen)
                lines.drawLine(round(x), -4, round(x), 4)
            lines.setPen(pens[kind])
            lines.drawLine(round(x), -4, round(x), 4)
            bpm = self._bpm_at.get(time_ms) if self.show_bpm_labels else None
            if bpm and clear_of_previous:
                labels.append((x, bpm))
        lines.end()
        painter.drawImage(QRect(0, 0, self.width(), self.height()), row)
        if labels:
            painter.save()
            painter.setFont(self.label_font)
            painter.setPen(self.label_pen)
            for x, bpm in labels:
                painter.drawText(QPointF(x + 4, self.height() - 6), f"{bpm:.0f} BPM")
            painter.restore()

        self._draw_sv_curve(painter, top, bottom, start_time, end_time)
        self._draw_placement_ghost(painter, top, bottom)
        self._consume_pending_pick()
        if self.picked is not None and self.picked_run() is None:
            self.set_picked(None)
        self._draw_curve_labels(painter, top, bottom)
        self._draw_picked(painter, top, bottom)
        self._draw_brush_ghost(painter, top, bottom)
        self._draw_brush_pill(painter)
        self.draw_ctrl_precision_line(painter)
        self.draw_cursor_position(painter)

        cursor_x = self.width() // 2
        painter.setPen(self.cursor_pen)
        painter.drawLine(cursor_x, 0, cursor_x, self.height())

    def _draw_scale_guides(self, painter: QPainter, top: float, bottom: float) -> None:
        """Label the autoscaled range, so "high" on the graph means something.

        Without these the curve is unreadable after autoscaling: the same
        shape can be a 0.9x-1.1x wobble or a 1x-8x sweep.
        """
        painter.setPen(QPen(QColor(120, 132, 150, 90), 1, Qt.DotLine))
        painter.drawLine(0, int(top), self.width(), int(top))
        painter.save()
        painter.setFont(self.label_font)
        painter.setPen(self.label_pen)
        if self.volume_mode:
            painter.drawText(QPointF(4, top + 12), f"{self.scale_max:.0f}%")
            painter.drawText(QPointF(4, bottom - 4), f"{self.scale_min:.0f}%")
        else:
            painter.drawText(QPointF(4, top + 12), f"{self.scale_max:.2f}x")
            painter.drawText(QPointF(4, bottom - 4), f"{self.scale_min:.2f}x")
        painter.restore()

    def _draw_sv_curve(
        self, painter: QPainter, top: float, bottom: float, start_time: float, end_time: float,
    ) -> None:
        """The SV line: straight segments from each point to the next.

        SV is physically a step function -- it holds a value until the next
        point -- and drawing that literally, as horizontal runs joined by
        vertical risers, made every generated sweep look like a staircase
        whatever easing produced it. Connecting the points instead lets the
        generating function show in its own output: linear reads straight, sin
        reads as an S, exponential reads as a hockey stick.

        Straight segments, not a smoothed curve. A spline through the points
        invents curvature between them that no stored value justifies, and near
        a sharp SV change it overshoots past values the document does not
        contain. Dots mark the real points, so the line is never mistaken for a
        claim that SV ramps continuously between them.
        """
        series = self._volume_series if self.volume_mode else self._series
        series_times = self._volume_series_times if self.volume_mode else self._series_times
        if not series:
            return

        margin = self.window_ms * 0.1
        first = bisect_left(series_times, start_time - margin)
        after_last = bisect_right(series_times, end_time + margin)
        visible = series[max(0, first - 1):min(len(series), after_last + 1)]
        if not visible:
            return

        points = [QPointF(self.x_for_time(t), self._sv_to_y(sv, top, bottom)) for t, sv in visible]

        painter.setPen(self.graph_pen)
        if len(points) == 1:
            painter.drawLine(QPointF(0.0, points[0].y()), QPointF(float(self.width()), points[0].y()))
        else:
            painter.drawLine(QPointF(0.0, points[0].y()), points[0])
            painter.drawLine(points[-1], QPointF(float(self.width()), points[-1].y()))
            beat_length = 0.0
            section_expires = -math.inf
            for i in range(1, len(points)):
                prev_point, point = points[i - 1], points[i]
                prev_time, time = visible[i - 1][0], visible[i][0]
                if prev_time >= section_expires:
                    beat_length = active_timing(self._beat_points, prev_time).beat_length
                    following = bisect_right(self._beat_times, prev_time)
                    section_expires = (
                        self._beat_times[following]
                        if following < len(self._beat_times)
                        else math.inf
                    )
                if time - prev_time >= 2 * beat_length:
                    painter.drawLine(prev_point, QPointF(point.x(), prev_point.y()))
                    painter.drawLine(QPointF(point.x(), prev_point.y()), point)
                else:
                    painter.drawLine(prev_point, point)

        painter.setBrush(QColor(140, 255, 185, 200))
        painter.setPen(Qt.NoPen)
        for point in points:
            if -20 <= point.x() <= self.width() + 20:
                painter.drawEllipse(point, 2.5, 2.5)

        painter.save()
        painter.setFont(self.label_font)
        painter.setPen(self.value_pen)
        ascent = painter.fontMetrics().ascent()
        for i, (point, (_time_ms, sv)) in enumerate(zip(points, visible)):
            if not 0 <= point.x() <= self.width():
                continue
            if i and point.x() - points[i - 1].x() < SV_LABEL_MIN_SPACING_PX:
                continue
            label = f"{sv:.0f}%" if self.volume_mode else f"{sv:.2f}x"
            painter.drawText(QPointF(point.x() + 3, self._label_baseline(point.y(), ascent)), label)
        painter.restore()

    def _draw_placement_ghost(self, painter: QPainter, top: float, bottom: float) -> None:
        """Dashed preview of the green line a click would place, at the snapped
        time and the SV the cursor's height maps to -- the SV editor's
        equivalent of the chart view's translucent note ghost.
        """
        if self.tool != "green_line" or self._hover_time is None:
            return
        snapped = self._placement_time(self.x_for_time(self._hover_time))
        x = self.x_for_time(snapped)
        if x < -40 or x > self.width() + 40:
            return
        painter.setPen(self.ghost_pen)
        painter.drawLine(round(x), 0, round(x), self.height())
        if self._hover_sv is not None:
            y = self._sv_to_y(self._hover_sv, top, bottom)
            painter.setBrush(QColor(140, 255, 185, 130))
            painter.setPen(Qt.NoPen)
            painter.drawEllipse(QPointF(x, y), 4, 4)
            painter.save()
            painter.setFont(self.label_font)
            painter.setPen(self.value_pen)
            painter.drawText(
                QPointF(x + 6, self._label_baseline(y, painter.fontMetrics().ascent(), 6)),
                f"{self._hover_sv:.2f}x")
            painter.restore()

    def _draw_curve_labels(self, painter: QPainter, top: float, bottom: float) -> None:
        """"Linear (1.10x -> 1.00x)" over each detected curve, as taiko-rs's
        editor tells it; clicking the label edits the curve (`curve_edit_requested`)."""
        self._label_rects = []
        if self._brush is not None:
            return
        painter.save()
        painter.setFont(self.label_font)
        metrics = painter.fontMetrics()
        for run in self.curve_runs():
            x0, x1 = self.x_for_time(run.start.time), self.x_for_time(run.end.time)
            if x1 < 0 or x0 > self.width():
                continue
            text = f"{sv_curve_name(run.function)} ({run.start.value:.2f}x \u2192 {run.end.value:.2f}x)"
            box = QRectF(0, 0, metrics.horizontalAdvance(text) + 10, metrics.height() + 4)
            if x1 - x0 < box.width() * 0.6:
                continue
            middle = (run.start.time + run.end.time) / 2
            y = self._sv_to_y(run.curve_at(middle), top, bottom)
            centre = min(max((x0 + x1) / 2, box.width() / 2), self.width() - box.width() / 2)
            box.moveCenter(QPointF(centre, min(max(y - box.height(), top - 14), bottom - box.height())))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 150))
            painter.drawRoundedRect(box, 5, 5)
            painter.setPen(self.value_pen)
            painter.drawText(box, Qt.AlignCenter, text)
            self._label_rects.append((box, run))
        painter.restore()

    def _draw_brush_ghost(self, painter: QPainter, top: float, bottom: float) -> None:
        """The stroke being dragged, drawn along the curve it will write."""
        if self._brush is None:
            return
        t0, v0, t1, v1 = self._brush
        function = self.brush_function()
        x0, x1 = self.x_for_time(t0), self.x_for_time(t1)
        steps = max(2, min(200, int(abs(x1 - x0) / 3)))
        path = QPainterPath()
        for step in range(steps + 1):
            t = step / steps
            sv = v0 + (v1 - v0) * sv_ease(function, t, v0, v1)
            point = QPointF(x0 + (x1 - x0) * t, self._sv_to_y(sv, top, bottom))
            path.moveTo(point) if step == 0 else path.lineTo(point)
        painter.setPen(self.ghost_pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(path)
        lo, hi = sorted((t0, t1))
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(235, 80, 70, 230), 1.5))
        for point in self._visible_points:
            if not point.uninherited and lo <= point.time <= hi:
                painter.drawEllipse(self._dot_position(point), 6, 6)
        painter.setBrush(QColor(140, 255, 185, 110))
        painter.setPen(Qt.NoPen)
        first = bisect_left(self._notes, lo, key=lambda n: n.time)
        for note in self._notes[first:]:
            if note.time > hi:
                break
            u = (note.time - t0) / (t1 - t0) if t1 != t0 else 0.0
            sv = v0 + (v1 - v0) * sv_ease(function, u, v0, v1)
            painter.drawEllipse(QPointF(self.x_for_time(note.time), self._sv_to_y(sv, top, bottom)), 3, 3)
        painter.setBrush(QColor(140, 255, 185, 160))
        painter.setPen(Qt.NoPen)
        for t, v in ((t0, v0), (t1, v1)):
            painter.drawEllipse(QPointF(self.x_for_time(t), self._sv_to_y(v, top, bottom)), 4, 4)

    def _draw_picked(self, painter: QPainter, top: float, bottom: float) -> None:
        """The picked curve, thicker, with a round handle and value at each end."""
        self._handle_rects = []
        run = self.picked_run()
        if run is None or self._brush is not None:
            return
        x0, x1 = self.x_for_time(run.start.time), self.x_for_time(run.end.time)
        path = QPainterPath()
        steps = max(2, min(200, int(abs(x1 - x0) / 3)))
        for step in range(steps + 1):
            t = run.start.time + (run.end.time - run.start.time) * step / steps
            point = QPointF(self.x_for_time(t), self._sv_to_y(run.curve_at(t), top, bottom))
            path.moveTo(point) if step == 0 else path.lineTo(point)
        accent = QColor(140, 255, 185)
        painter.save()
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(accent, 3))
        painter.drawPath(path)
        painter.setFont(self.label_font)
        for end, anchor in ((False, run.start), (True, run.end)):
            centre = QPointF(self.x_for_time(anchor.time), self._sv_to_y(anchor.value, top, bottom))
            painter.setPen(QPen(accent, 2))
            painter.setBrush(QColor(255, 255, 255))
            painter.drawEllipse(centre, 6, 6)
            painter.setPen(QColor(255, 255, 255))
            text = f"{anchor.value:.2f}x"
            width = painter.fontMetrics().horizontalAdvance(text)
            painter.drawText(QPointF(centre.x() + 9 if end else centre.x() - 9 - width, centre.y() + 4), text)
            self._handle_rects.append((QRectF(centre.x() - 8, centre.y() - 8, 16, 16), end))
        painter.restore()

    def _draw_brush_pill(self, painter: QPainter) -> None:
        """taiko-rs's corner Brush toggle: the other tools stay one click away."""
        self._brush_pill = QRectF()
        if not self.brush_toggle_enabled:
            return
        painter.save()
        painter.setFont(self.label_font)
        text = "Brush"
        box = QRectF(0, 0, painter.fontMetrics().horizontalAdvance(text) + 14, painter.fontMetrics().height() + 4)
        box.moveTopRight(QPointF(self.width() - 6, 4))
        on = self.tool == "brush"
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(140, 255, 185, 200) if on else QColor(0, 0, 0, 150))
        painter.drawRoundedRect(box, 5, 5)
        painter.setPen(QColor(0, 0, 0) if on else self.value_pen.color())
        painter.drawText(box, Qt.AlignCenter, text)
        painter.restore()
        self._brush_pill = box

    @staticmethod
    def _label_baseline(y: float, ascent: int, gap: float = 4) -> float:
        """Above the point, unless that runs off the top of the view.

        The graph's top margin is 20px scaled by the band's height -- about 7px
        on a gimmick band -- so a point at the top of the range (100% volume,
        the highest SV) put its label's ascent above y=0 and cut it off. Below
        the point it reads just as well.
        """
        if y - gap - ascent >= 0:
            return y - gap
        return y + gap + ascent
