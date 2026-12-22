from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath
from PySide6.QtWidgets import QWidget

from ui import theme

METERS = ("Master", "Effect", "Music")
HEIGHT = 230
BAR, GAP, PAD = 40, 14, 18
WIDTH = 3 * BAR + 2 * GAP + 2 * PAD
MARGIN = 16
HIDE_MS = 1300
TOP, BOTTOM_PAD = 34, 34
WHEEL_STEP = 5


class VolumeOverlay(QWidget):
    """osu!lazer's volume panel: three vertical meters at the bottom right.
    It hides a moment after the last change, but stays while the pointer is on
    it, where a wheel over a meter steps it and a click or drag sets it by 1%."""

    changed = Signal(int, int)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setFixedSize(WIDTH, HEIGHT)
        self.setMouseTracking(True)
        self.levels = [100, 70, 65]
        self.selected = 0
        self._dragging = False
        self._timer = QTimer(self, singleShot=True, interval=HIDE_MS)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def _track(self, i: int) -> QRectF:
        return QRectF(PAD + i * (BAR + GAP), TOP, BAR, HEIGHT - BOTTOM_PAD - TOP)

    def _meter_at(self, x: float) -> int | None:
        for i in range(3):
            track = self._track(i)
            if track.left() - 4 <= x <= track.right() + 4:
                return i
        return None

    def show_levels(self, levels, selected: int) -> None:
        self.levels, self.selected = list(levels), selected
        parent = self.parentWidget()
        self.move(parent.width() - WIDTH - MARGIN, parent.height() - HEIGHT - MARGIN)
        self.raise_()
        self.show()
        self.update()
        if not (self.underMouse() or self._dragging):
            self._timer.start()

    def _set_from_y(self, i: int, y: float) -> None:
        track = self._track(i)
        value = round(100 * (track.bottom() - y) / track.height())
        self.changed.emit(i, max(0, min(100, value)))

    def enterEvent(self, event) -> None:
        self._timer.stop()

    def leaveEvent(self, event) -> None:
        if not self._dragging:
            self._timer.start()

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            self._set_from_y(self.selected, event.position().y())
            return
        i = self._meter_at(event.position().x())
        if i is not None and i != self.selected:
            self.selected = i
            self.update()

    def mousePressEvent(self, event) -> None:
        i = self._meter_at(event.position().x())
        if event.button() == Qt.LeftButton and i is not None:
            self.selected, self._dragging = i, True
            self._set_from_y(i, event.position().y())

    def mouseReleaseEvent(self, event) -> None:
        self._dragging = False

    def wheelEvent(self, event) -> None:
        i = self._meter_at(event.position().x())
        delta = event.angleDelta().y() or event.angleDelta().x()
        if i is not None and delta:
            self.selected = i
            self.changed.emit(i, max(0, min(100, self.levels[i] + (WHEEL_STEP if delta > 0 else -WHEEL_STEP))))
        event.accept()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        panel = QPainterPath()
        panel.addRoundedRect(QRectF(0.5, 0.5, WIDTH - 1, HEIGHT - 1), 12, 12)
        p.fillPath(panel, theme.color("#191f29"))
        p.setPen(theme.color("#3a4554"))
        p.drawPath(panel)
        for i, name in enumerate(METERS):
            lit = i == self.selected
            track = self._track(i)
            p.setPen(Qt.NoPen)
            p.setBrush(theme.color("#2a3341"))
            p.drawRoundedRect(track, 8, 8)
            fill = track.height() * self.levels[i] / 100
            p.save()
            clip = QPainterPath()
            clip.addRoundedRect(track, 8, 8)
            p.setClipPath(clip)
            p.setBrush(theme.color("#ff66aa") if lit else theme.color("#56637a"))
            p.drawRect(QRectF(track.x(), track.bottom() - fill, track.width(), fill))
            p.restore()
            p.setPen(theme.text("#e8edf3") if lit else theme.text("#7d8794"))
            font = QFont(p.font())
            font.setPixelSize(13)
            font.setBold(lit)
            p.setFont(font)
            p.drawText(QRectF(track.x() - 8, 8, BAR + 16, 22), Qt.AlignCenter, f"{self.levels[i]}")
            p.drawText(QRectF(track.x() - 8, track.bottom() + 6, BAR + 16, 22), Qt.AlignCenter, name)
        p.end()
