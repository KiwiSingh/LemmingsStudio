"""Bottom status bar (port of LSStatusBar): Undo/Redo, REC indicator, status message,
audio device status and the recorder input level while recording."""
from __future__ import annotations

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QWidget

from . import theme as T
from .shell_widgets import Divider, LevelMeter, button, label, tc, ui_font

PROBLEM_TOKENS = ("could not", "empty", "failed", "no audio", "no input", "permission", "⚠")


def is_problem(message: str) -> bool:
    m = message.lower()
    return any(tok in m for tok in PROBLEM_TOKENS)


class _RecDot(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(8, 8)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(T.current().record))
        p.drawEllipse(QRectF(self.rect()))


class StatusBar(QWidget):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self.setFixedHeight(30)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 4, 12, 4)
        lay.setSpacing(10)
        self.undo_btn = button("↶ Undo", state.undo, "Undo (Ctrl+Z)", small=True)
        self.redo_btn = button("↷ Redo", state.redo, "Redo (Ctrl+Shift+Z / Ctrl+Y)", small=True)
        for b in (self.undo_btn, self.redo_btn):
            b.setFocusPolicy(Qt.NoFocus)
            lay.addWidget(b)
        lay.addWidget(Divider(True, length=16))
        self.rec_dot = _RecDot()
        self.rec_label = label("REC", pt=7.5, bold=True)
        lay.addWidget(self.rec_dot)
        lay.addWidget(self.rec_label)
        self.message = QLabel()
        self.message.setFont(ui_font(8.5))
        self.message.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.message.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.message.setWordWrap(False)
        lay.addWidget(self.message, 1)
        self.input_label = label("IN", dim=True, pt=7, mono=True)
        self.meter = LevelMeter(90)
        lay.addWidget(self.input_label)
        lay.addWidget(self.meter)
        self.audio = label("", dim=True, pt=8)
        self.audio.setMaximumWidth(420)
        lay.addWidget(self.audio)

        state.status_changed.connect(lambda _t: self.refresh())
        state.undo_changed.connect(self.refresh)
        state.recording_changed.connect(self.refresh)
        state.transport_changed.connect(self.refresh)
        state.theme_changed.connect(lambda _n: self.refresh())
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._poll)
        self._timer.start()
        self._last_audio = None
        self.refresh()

    def refresh(self):
        s = self.state
        self.undo_btn.setEnabled(s.can_undo)
        self.redo_btn.setEnabled(s.can_redo)
        self.undo_btn.setToolTip("Undo (" + ("available" if s.can_undo else "nothing to undo") + ")")
        recording = bool(s.recorder.is_recording)
        for w in (self.rec_dot, self.rec_label, self.input_label, self.meter):
            w.setVisible(recording)
        self.rec_label.setStyleSheet(f"color: {T.current().record};")
        msg = s.status_message
        self.message.setText(msg.replace("\n", "  ·  "))
        self.message.setToolTip(msg)
        self.message.setStyleSheet(f"color: {'#FF9F0A' if is_problem(msg) else T.current().dim};")
        self._refresh_audio()

    def _refresh_audio(self):
        st = getattr(self.state.output, "status", "")
        if st != self._last_audio:
            self._last_audio = st
            fm = self.audio.fontMetrics()
            self.audio.setText(fm.elidedText(st, Qt.ElideMiddle, 400))
            self.audio.setToolTip(st)
            self.audio.setStyleSheet("color: #FF9F0A;" if is_problem(st) else "")

    def _poll(self):
        rec = self.state.recorder
        if rec.is_recording:
            if not self.meter.isVisible():
                self.refresh()
            self.meter.set_level(getattr(rec, "level", 0.0) * 2.0)
        elif self.meter.isVisible():
            self.refresh()
        self._refresh_audio()

    def paintEvent(self, _e):
        p = QPainter(self)
        bg = QColor(T.current().bg_c)
        bg.setAlphaF(0.6)
        p.fillRect(self.rect(), bg)
        p.fillRect(0, 0, self.width(), 1, tc("glass_stroke", 0.5))
