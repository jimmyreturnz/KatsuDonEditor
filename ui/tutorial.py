"""The first-run tour: a few coach marks over the real window.

Shown once, the first time the app opens (`TUTORIAL_SEEN_KEY`), and again
whenever the "?" button beside Settings is pressed. Each step dims the window
except the control it is about, and a small card says what that control is
for. Nothing underneath can be clicked or typed into while it is up, so a
stray Space cannot start the song or a letter start a search.

It is deliberately a tour of where things *are*, not a lesson in mapping:
someone who maps already knows what SV is, and what they cannot know is which
of five pages the barline tools live on.

Every visible string goes through `tr("MainWindow", ...)`, so
tests/test_i18n.py holds it to the same Japanese coverage as the rest of the
window.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication, QFrame, QGraphicsOpacityEffect, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from app.i18n import tr
from ui import theme
from ui.smooth_scroll import reduced_motion

# The settings key that says the tour has been seen (finished or skipped).
TUTORIAL_SEEN_KEY = "tutorial/seen"

# Room left round a highlighted control, and the card's distance from it.
SPOTLIGHT_MARGIN = 6
CARD_GAP = 14
CARD_WIDTH = 380
# How long the spotlight takes to move between controls, and the fade in/out.
GLIDE_MS = 220
FADE_MS = 160

# The pink theme's colours; `theme` moves them to the active theme's.
_FOCUS = "#ff66aa"
_DIM = "#0b0e13"


@dataclass(frozen=True)
class TutorialStep:
    title: str
    body: str
    # The controls this step is about, looked up when the step is shown: a
    # control that is hidden (or not built) leaves the step centred instead.
    targets: Callable[[], Sequence[QWidget | None]] = lambda: ()


def default_steps(window) -> list[TutorialStep]:
    """The tour of `window` (a MainWindow), in the order a first session goes:
    find a song, open it, where the pages are, playing it, saving, settings."""
    library = getattr(window, "_library", None)

    def header_edit_buttons():
        return (window.undo_button, window.redo_button, window.save_all_button,
                window.export_new_difficulty_button)

    return [
        TutorialStep(
            tr("MainWindow", "Welcome to KatsuDon Editor"),
            tr("MainWindow",
               "A quick look at where everything is. It takes about a minute, and you can "
               "open it again any time from the ? button at the top."),
        ),
        TutorialStep(
            tr("MainWindow", "Find a song"),
            tr("MainWindow",
               "Every map in your osu! Songs folder is listed here. Just start typing on this "
               "page to search by artist, title, difficulty, mapper or tags."),
            lambda: (getattr(library, "library_search", None),),
        ),
        TutorialStep(
            tr("MainWindow", "Open a difficulty"),
            tr("MainWindow",
               "Pick a song, then double-click one of its difficulties (or press Enter) to open "
               "it in the Editor. The cards under Continue reopen the charts you worked on last."),
            lambda: (getattr(library, "song_list", None),),
        ),
        TutorialStep(
            tr("MainWindow", "Or open a file"),
            tr("MainWindow", "Open .osu opens any difficulty file, even one outside your Songs folder."),
            lambda: (getattr(window, "open_map_button", None),),
        ),
        TutorialStep(
            tr("MainWindow", "Five pages"),
            tr("MainWindow",
               "Editor: notes and SV, several difficulties side by side.\n"
               "Gimmick: fake sliders, barlines and each layer's SV.\n"
               "Fancy Arranger: turn notes into text, shapes or an image.\n"
               "Miscellaneous: metadata, offset, Rate Changer and more.\n"
               "Esc brings you back to Songs."),
            lambda: (getattr(window, "page_tabs", None),),
        ),
        TutorialStep(
            tr("MainWindow", "Play and listen"),
            tr("MainWindow",
               "In the Editor, Space plays and pauses, Z jumps to the first note and the mouse "
               "wheel scrolls through the song. The speed buttons play it anywhere from 25% "
               "to 200%."),
        ),
        TutorialStep(
            tr("MainWindow", "Nothing changes until you save"),
            tr("MainWindow",
               "Your edits stay in the app until you press Save (Ctrl+S), and Undo and Redo cover "
               "every one of them. Export writes your changes as a new difficulty instead."),
            header_edit_buttons,
        ),
        TutorialStep(
            tr("MainWindow", "Settings"),
            tr("MainWindow",
               "Hitsound offset, audio, theme, skin, language and every keyboard shortcut are "
               "in here."),
            lambda: (getattr(window, "settings_button", None),),
        ),
        TutorialStep(
            tr("MainWindow", "That's the tour"),
            tr("MainWindow", "Press ? whenever you want to see it again. Have fun mapping!"),
            lambda: (getattr(window, "tutorial_button", None),),
        ),
    ]


def _shown(widget: QWidget | None, host: QWidget) -> bool:
    return (
        widget is not None and widget.isVisibleTo(host) and widget.width() > 0 and widget.height() > 0
    )


class TutorialOverlay(QWidget):
    """Dims `host` except one control at a time, with a card beside it.

    A child of the window rather than a dialog of its own: it moves and
    resizes with the window, and the control it points at is the real one,
    in its real place.
    """

    finished = Signal()

    def __init__(self, host: QWidget, steps: Sequence[TutorialStep]) -> None:
        super().__init__(host)
        self.setObjectName("tutorialOverlay")
        self.host = host
        self.steps = list(steps)
        self.index = 0
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setStyleSheet("QWidget#tutorialOverlay { background: transparent; }")
        self._hole = QRectF()
        self._glide = QVariantAnimation(self)
        self._glide.setDuration(GLIDE_MS)
        self._glide.setEasingCurve(QEasingCurve.OutCubic)
        self._glide.valueChanged.connect(self._set_hole)
        self._build_card()
        host.installEventFilter(self)
        QApplication.instance().installEventFilter(self)
        self._closing = False

    # -- the card --------------------------------------------------------------

    def _build_card(self) -> None:
        card = QFrame(self)
        card.setObjectName("tutorialCard")
        card.setStyleSheet(theme.css(
            "QFrame#tutorialCard { background: #191f29; border: 1px solid #3a4554; border-radius: 12px; }"
            "QFrame#tutorialCard QLabel { background: transparent; border: 0; }"
            "QFrame#tutorialCard QWidget#tutorialButtons { background: transparent; }"
        ))
        card.setFixedWidth(CARD_WIDTH)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 16, 20, 14)
        layout.setSpacing(8)
        self.counter_label = QLabel(card)
        self.counter_label.setStyleSheet(theme.css("color: #ff9dcc; font-size: 11px; font-weight: 700;"))
        self.title_label = QLabel(card)
        self.title_label.setWordWrap(True)
        self.title_label.setStyleSheet(theme.css("color: #e8edf3; font-size: 16px; font-weight: 700;"))
        self.body_label = QLabel(card)
        self.body_label.setWordWrap(True)
        self.body_label.setTextFormat(Qt.PlainText)
        self.body_label.setStyleSheet(theme.css("color: #aeb8c5; font-size: 13px;"))
        layout.addWidget(self.counter_label)
        layout.addWidget(self.title_label)
        layout.addWidget(self.body_label)

        buttons = QWidget(card)
        buttons.setObjectName("tutorialButtons")
        row = QHBoxLayout(buttons)
        row.setContentsMargins(0, 6, 0, 0)
        row.setSpacing(8)
        self.skip_button = QPushButton(tr("MainWindow", "Skip tour"), buttons)
        self.skip_button.setProperty("role", "ghost")
        self.skip_button.clicked.connect(self.close_tour)
        self.back_button = QPushButton(tr("MainWindow", "Back"), buttons)
        self.back_button.setProperty("role", "ghost")
        self.back_button.clicked.connect(self.back)
        self.next_button = QPushButton(tr("MainWindow", "Next"), buttons)
        self.next_button.clicked.connect(self.next)
        for button in (self.skip_button, self.back_button, self.next_button):
            button.setFocusPolicy(Qt.NoFocus)
        row.addWidget(self.skip_button)
        row.addStretch(1)
        row.addWidget(self.back_button)
        row.addWidget(self.next_button)
        layout.addWidget(buttons)
        self.card = card

    # -- showing it ------------------------------------------------------------

    def start(self) -> None:
        self.setGeometry(self.host.rect())
        self.show()
        self.raise_()
        self.setFocus(Qt.OtherFocusReason)
        self._show_step(animate=False)
        if not reduced_motion():
            effect = QGraphicsOpacityEffect(self)
            effect.setOpacity(0.0)
            self.setGraphicsEffect(effect)
            fade = QVariantAnimation(self)
            fade.setDuration(FADE_MS)
            fade.setStartValue(0.0)
            fade.setEndValue(1.0)
            fade.valueChanged.connect(effect.setOpacity)
            # The effect renders the overlay offscreen; gone once it is opaque.
            fade.finished.connect(lambda: self.setGraphicsEffect(None))
            fade.start(QVariantAnimation.DeleteWhenStopped)

    def next(self) -> None:
        if self.index >= len(self.steps) - 1:
            self.close_tour()
            return
        self.index += 1
        self._show_step()

    def back(self) -> None:
        if self.index > 0:
            self.index -= 1
            self._show_step()

    def close_tour(self) -> None:
        if self._closing:
            return
        self._closing = True
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self.host.removeEventFilter(self)
        self._glide.stop()
        self.hide()
        self.finished.emit()
        self.deleteLater()

    def target_rect(self) -> QRect:
        """Where the current step's controls are, in this overlay's
        coordinates; empty when none of them is on screen."""
        rect = QRect()
        for widget in self.steps[self.index].targets():
            if not _shown(widget, self.host):
                continue
            top_left = widget.mapTo(self.host, QPoint(0, 0))
            rect = rect.united(QRect(top_left, widget.size()))
        return rect

    def _show_step(self, animate: bool = True) -> None:
        step = self.steps[self.index]
        last = self.index == len(self.steps) - 1
        self.counter_label.setText(f"{self.index + 1} / {len(self.steps)}")
        self.title_label.setText(step.title)
        self.body_label.setText(step.body)
        self.back_button.setVisible(self.index > 0)
        self.skip_button.setVisible(not last)
        self.next_button.setText(tr("MainWindow", "Done") if last else tr("MainWindow", "Next"))
        target = self.target_rect()
        hole = QRectF(target.adjusted(-SPOTLIGHT_MARGIN, -SPOTLIGHT_MARGIN, SPOTLIGHT_MARGIN, SPOTLIGHT_MARGIN)) \
            if not target.isEmpty() else QRectF()
        if animate and not reduced_motion() and not self._hole.isEmpty() and not hole.isEmpty():
            self._glide.stop()
            self._glide.setStartValue(self._hole)
            self._glide.setEndValue(hole)
            self._glide.start()
        else:
            self._glide.stop()
            self._set_hole(hole)
        self._place_card(hole)

    def _set_hole(self, rect) -> None:
        self._hole = QRectF(rect)
        self.update()

    def _place_card(self, hole: QRectF) -> None:
        card = self.card
        # Height for the fixed width: the body wraps, and a wrapped label's
        # plain sizeHint is for one long line -- Japanese text, which wraps
        # anywhere, came out a line or two short and was clipped.
        layout = card.layout()
        layout.activate()
        height = layout.totalHeightForWidth(CARD_WIDTH)
        size = QSize(CARD_WIDTH, max(height, layout.totalMinimumSize().height()))
        area = self.rect().adjusted(12, 12, -12, -12)
        if hole.isEmpty():
            x = area.center().x() - size.width() // 2
            y = area.center().y() - size.height() // 2
        else:
            x = round(hole.center().x()) - size.width() // 2
            below = round(hole.bottom()) + CARD_GAP
            above = round(hole.top()) - CARD_GAP - size.height()
            if below + size.height() <= area.bottom():
                y = below
            elif above >= area.top():
                y = above
            else:
                # A control as tall as the window (the song list): beside it.
                y = area.center().y() - size.height() // 2
                right = round(hole.right()) + CARD_GAP
                x = right if right + size.width() <= area.right() else round(hole.left()) - CARD_GAP - size.width()
        x = max(area.left(), min(x, area.right() - size.width()))
        y = max(area.top(), min(y, area.bottom() - size.height()))
        card.setGeometry(x, y, size.width(), size.height())
        card.raise_()

    # -- painting --------------------------------------------------------------

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        dim = theme.color(_DIM)
        dim.setAlphaF(0.68)
        path = QPainterPath()
        path.setFillRule(Qt.OddEvenFill)
        path.addRect(QRectF(self.rect()))
        if not self._hole.isEmpty():
            path.addRoundedRect(self._hole, 8, 8)
        painter.fillPath(path, dim)
        if not self._hole.isEmpty():
            ring = theme.color(_FOCUS)
            painter.setPen(QPen(ring, 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(self._hole.adjusted(1, 1, -1, -1), 8, 8)

    # -- input -----------------------------------------------------------------

    def mousePressEvent(self, event) -> None:
        # Swallowed: nothing under the dim is reachable while the tour is up.
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        event.accept()

    def wheelEvent(self, event) -> None:
        event.accept()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()
        if watched is self.host and kind == QEvent.Resize:
            self.setGeometry(self.host.rect())
            self._show_step(animate=False)
            return False
        if kind in (QEvent.ShortcutOverride, QEvent.KeyPress) and self._owns(watched):
            if kind == QEvent.ShortcutOverride:
                # Claim every key, so no window shortcut (Space, Z, F5...)
                # fires underneath; the KeyPress then arrives here.
                event.accept()
                return True
            self._key(event.key())
            return True
        return False

    def _owns(self, watched: QObject) -> bool:
        """A key aimed at this window (not at a dialog of its own)."""
        if not isinstance(watched, QWidget) or not self.isVisible():
            return False
        return watched.window() is self.host.window()

    def _key(self, key: int) -> None:
        if key == Qt.Key_Escape:
            self.close_tour()
        elif key in (Qt.Key_Right, Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.next()
        elif key in (Qt.Key_Left, Qt.Key_Backspace):
            self.back()


def show_tutorial(host: QWidget, steps: Sequence[TutorialStep], on_finished=None) -> TutorialOverlay:
    """Start the tour over `host`. `on_finished` runs once it is closed by
    any route: Done, Skip, Esc."""
    overlay = TutorialOverlay(host, steps)
    if on_finished is not None:
        overlay.finished.connect(on_finished)
    overlay.start()
    return overlay
