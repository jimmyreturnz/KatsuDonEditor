"""The SV editor: green lines as a speed graph, with the bounds and steps its drag and labels use."""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QKeySequence, QPainter, QPen
from PySide6.QtWidgets import QWidget
from ui import theme
from osu_io.timing import TimingPoint, sorted_by_time, uninherited_points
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
        self.select_anchor_time: float | None = None
        self.select_mouse_x = 0.0
        self.auto_scroll_timer = QTimer(self)
        self.auto_scroll_timer.setInterval(16)
        self.auto_scroll_timer.timeout.connect(self._auto_scroll_selection)
        self.selected_uids: set[int] = set()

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
        elif self.autoscale:
            highest = max((sv for _time_ms, sv in self._series), default=1.0)
            self.scale_max = max(SV_VISUAL_MAX, sv_bound_above(highest))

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
        """The current axis. Both bounds are decided per *document*, not per frame.

        * The floor is fixed at SV_VISUAL_MIN. Slow sections are read against
          the same baseline everywhere, and one 0.05x stop no longer squashes a
          whole map's worth of ordinary SV into the top of the graph -- it just
          sits on the ground (_sv_to_y clamps).
        * The ceiling is SV_VISUAL_MAX unless the map exceeds it, in which case
          it rises to the enclosing round value (`sv_bound_above`), set in
          `_rebuild_caches`. Fitting it to the *visible window* instead meant it
          moved every time a fast point crossed the view edge -- the graph
          visibly flickering while scrolling, and the sticky-bound machinery
          that used to damp that was only ever treating the symptom.

        Kept as a method (rather than reading the attribute) because
        `autoscale = False` still has to freeze whatever a caller set by hand.

        In volume_mode the whole SV_BOUND ladder is bypassed: the axis is
        always a fixed 0%-100%, because that is what a volume percentage is.
        """
        if self.volume_mode:
            self.scale_min, self.scale_max = 0.0, 100.0
            return self.scale_min, self.scale_max
        return self.scale_min, self.scale_max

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
        if self._drag_point is not None:
            self.releaseMouse()
            self._drag_point = None


    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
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
