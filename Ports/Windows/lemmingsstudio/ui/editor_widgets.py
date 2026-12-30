"""Small custom-painted widgets shared by the editor views.

Everything here is theme-aware (reads ``theme.current()`` at paint time) and
free of model logic: widgets emit plain Qt signals and the editors route them
to AppState methods.
"""
from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QMimeData, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QDrag, QFont, QFontMetrics, QLinearGradient, QMouseEvent, QPainter,
                           QPainterPath, QPen)
from PySide6.QtWidgets import (QAbstractButton, QFrame, QHBoxLayout, QLabel, QMenu, QPushButton, QSizePolicy,
                               QToolButton, QVBoxLayout, QWidget)

from ..app.devices import EFFECT_PREFIX, MIXER_DEVICE_PREFIX, PLUGIN_PREFIX, SAMPLE_PREFIX, SPLICE_PREFIX
from ..core.automation import ParamInfo
from . import theme

ORANGE = "#ff9f0a"
YELLOW = "#ffd60a"
RETURN_PURPLE = "#8e5cf7"
KNOWN_PREFIXES = (PLUGIN_PREFIX, EFFECT_PREFIX, SAMPLE_PREFIX, SPLICE_PREFIX, MIXER_DEVICE_PREFIX)


# --------------------------------------------------------------------------- colour / font helpers

def T() -> theme.Theme:
    return theme.current()


def col(c: str | QColor, alpha: float = 1.0) -> QColor:
    q = QColor(c)
    q.setAlphaF(max(0.0, min(1.0, q.alphaF() * alpha)))
    return q


def tq(attr: str, alpha: float = 1.0) -> QColor:
    """Theme colour by attribute name (focus/text/dim/play/record/panel/panel2/grid…) with extra alpha."""
    t = T()
    c = t.q(attr)
    c.setAlphaF(max(0.0, min(1.0, c.alphaF() * alpha)))
    return c


@lru_cache(maxsize=256)
def font(size: float = 9.0, bold: bool = False, mono: bool = False, weight: int | None = None) -> QFont:
    """Cached QFont (treat as immutable)."""
    f = QFont("Consolas" if mono else "Segoe UI")
    if mono:
        f.setStyleHint(QFont.Monospace)
    f.setPointSizeF(size)
    if weight is not None:
        f.setWeight(QFont.Weight(weight))
    elif bold:
        f.setWeight(QFont.DemiBold)
    return f


_METRICS: dict[str, QFontMetrics] = {}


def metrics(f: QFont) -> QFontMetrics:
    key = f.key()
    m = _METRICS.get(key)
    if m is None:
        m = _METRICS[key] = QFontMetrics(f)
    return m


def elide(text: str, f: QFont, width: float) -> str:
    return metrics(f).elidedText(text, Qt.ElideRight, max(0, int(width)))


def gain_to_fader(gain: float) -> float:
    """Fader taper: p∈0…1 ↔ dB = 60p − 60 (p=0 → −∞, p=1 → 0 dB = gain 1.0)."""
    if gain <= 1e-6:
        return 0.0
    db = 20.0 * math.log10(gain)
    return max(0.0, min(1.0, (db + 60.0) / 60.0))


def fader_to_gain(p: float) -> float:
    p = max(0.0, min(1.0, p))
    if p <= 0.0005:
        return 0.0
    return 10.0 ** ((60.0 * p - 60.0) / 20.0)


def gain_label(gain: float) -> str:
    if gain <= 1e-6:
        return "−∞ dB"
    db = 20.0 * math.log10(gain)
    return f"{db:+.1f} dB"


def pan_label(pan: float) -> str:
    v = int(round(pan * 50))
    if v == 0:
        return "C"
    return f"L{-v}" if v < 0 else f"R{v}"


def meter_fraction(peak: float) -> float:
    """Meter fill: (dB + 54) / 54."""
    if peak <= 1e-6:
        return 0.0
    db = 20.0 * math.log10(peak)
    return max(0.0, min(1.0, (db + 54.0) / 54.0))


# --------------------------------------------------------------------------- drag & drop helpers

def mime_text(mime: QMimeData) -> str | None:
    if mime is not None and mime.hasText():
        txt = mime.text().strip()
        return txt or None
    return None


def mime_files(mime: QMimeData) -> list[str]:
    if mime is None or not mime.hasUrls():
        return []
    return [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and u.toLocalFile()]


def mime_is_supported(mime: QMimeData, prefixes: tuple[str, ...] = KNOWN_PREFIXES, files: bool = True) -> bool:
    if files and mime_files(mime):
        return True
    txt = mime_text(mime)
    return bool(txt and txt.startswith(prefixes))


def start_text_drag(source: QWidget, text: str, label: str | None = None) -> None:
    drag = QDrag(source)
    md = QMimeData()
    md.setText(text)
    drag.setMimeData(md)
    if label:
        f = font(8.5, True)
        w = QFontMetrics(f).horizontalAdvance(label) + 16
        from PySide6.QtGui import QPixmap
        pm = QPixmap(w, 20)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(tq("focus", .85))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(QRectF(0, 0, w, 20), 6, 6)
        p.setPen(QColor("#0b0d12"))
        p.setFont(f)
        p.drawText(QRectF(0, 0, w, 20), Qt.AlignCenter, label)
        p.end()
        drag.setPixmap(pm)
    drag.exec(Qt.CopyAction | Qt.MoveAction)


def is_audio_path(path: str) -> bool:
    from ..audio import fileio
    ext = Path(path).suffix.lower().lstrip(".")
    return ext in fileio.AUDIO_EXTENSIONS or ext in fileio.VIDEO_EXTENSIONS


# --------------------------------------------------------------------------- painting helpers

def draw_pill(p: QPainter, r: QRectF, text: str, fg: QColor, bg: QColor | None = None, f: QFont | None = None,
              radius: float = 5.0, border: QColor | None = None) -> None:
    if bg is not None or border is not None:
        p.setPen(QPen(border, 1) if border is not None else Qt.NoPen)
        p.setBrush(bg if bg is not None else Qt.NoBrush)
        p.drawRoundedRect(r, radius, radius)
    p.setPen(fg)
    p.setFont(f or font(8.5, True))
    p.drawText(r, Qt.AlignCenter, text)


def draw_triangle_down(p: QPainter, cx: float, top: float, w: float, h: float, c: QColor) -> None:
    path = QPainterPath()
    path.moveTo(cx - w / 2, top)
    path.lineTo(cx + w / 2, top)
    path.lineTo(cx, top + h)
    path.closeSubpath()
    p.fillPath(path, c)


# --------------------------------------------------------------------------- widgets

class ToggleSwitch(QAbstractButton):
    """iOS/macOS-style switch with an optional text label on the left."""

    def __init__(self, text: str = "", checked: bool = False, parent: QWidget | None = None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setText(text)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def sizeHint(self) -> QSize:
        tw = QFontMetrics(font(9)).horizontalAdvance(self.text()) + 8 if self.text() else 0
        return QSize(tw + 34, 22)

    def set_checked_silent(self, on: bool):
        self.blockSignals(True)
        self.setChecked(on)
        self.blockSignals(False)
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        h = self.height()
        x = 0
        if self.text():
            p.setFont(font(9))
            p.setPen(tq("text") if self.isEnabled() else tq("dim"))
            tw = QFontMetrics(font(9)).horizontalAdvance(self.text())
            p.drawText(QRectF(0, 0, tw + 4, h), Qt.AlignVCenter | Qt.AlignLeft, self.text())
            x = tw + 8
        track = QRectF(x, (h - 16) / 2, 30, 16)
        on = self.isChecked()
        p.setPen(Qt.NoPen)
        p.setBrush(tq("play", .85) if on else QColor(255, 255, 255, 40))
        p.drawRoundedRect(track, 8, 8)
        knob = QRectF(track.right() - 14 if on else track.left() + 2, track.top() + 2, 12, 12)
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(knob)


class FlagButton(QAbstractButton):
    """Tiny M / S / A / ● toggle: dim text when off, coloured chip when on."""

    def __init__(self, text: str, on_color: str, parent: QWidget | None = None, size: QSize = QSize(22, 18)):
        super().__init__(parent)
        self.setText(text)
        self._on_color = on_color
        self._size = size
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(size)

    def set_state(self, on: bool):
        self.blockSignals(True)
        self.setChecked(on)
        self.blockSignals(False)
        self.update()

    def sizeHint(self):
        return self._size

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        on = self.isChecked()
        if on:
            p.setBrush(col(self._on_color, .9))
            p.setPen(Qt.NoPen)
        else:
            p.setBrush(QColor(0, 0, 0, 70))
            p.setPen(QPen(tq("glass_stroke"), 0.8))
        p.drawRoundedRect(r, 4, 4)
        p.setPen(QColor("#111111") if on else tq("dim"))
        p.setFont(font(8, True))
        p.drawText(r, Qt.AlignCenter, self.text())


class LevelMeter(QWidget):
    """Vertical peak meter with green→yellow→red gradient and a CLIP badge (≥0.985)."""

    def __init__(self, parent: QWidget | None = None, width: int = 10, compact: bool = False):
        super().__init__(parent)
        self._peak = 0.0
        self._hold = 0.0
        self._clip = False
        self._compact = compact
        self.setFixedWidth(width)
        self.setMinimumHeight(40)

    def set_level(self, peak: float):
        peak = max(0.0, float(peak))
        clip = peak >= 0.985
        frac = meter_fraction(peak)
        self._hold = max(frac, self._hold - 0.02)
        if abs(frac - self._peak) > 1e-3 or clip != self._clip or self._hold > 0:
            self._peak = frac
            self._clip = clip
            self.update()

    @property
    def fraction(self) -> float:
        return self._peak

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 110))
        p.drawRoundedRect(r, 3, 3)
        inner = r.adjusted(1.5, 1.5, -1.5, -1.5)
        if self._peak > 0:
            g = QLinearGradient(inner.bottomLeft(), inner.topLeft())
            g.setColorAt(0.0, QColor("#30d158"))
            g.setColorAt(0.68, QColor("#30d158"))
            g.setColorAt(0.84, QColor("#ffd60a"))
            g.setColorAt(1.0, QColor("#ff453a"))
            h = inner.height() * self._peak
            p.setBrush(g)
            p.drawRoundedRect(QRectF(inner.left(), inner.bottom() - h, inner.width(), h), 2, 2)
        if self._hold > 0.01:
            y = inner.bottom() - inner.height() * self._hold
            p.fillRect(QRectF(inner.left(), y, inner.width(), 1.5), QColor(255, 255, 255, 160))
        if self._clip:
            p.setBrush(QColor("#ff3b30"))
            badge = QRectF(r.left(), r.top(), r.width(), 10 if not self._compact else 6)
            p.drawRoundedRect(badge, 2, 2)
            if not self._compact and r.width() >= 14:
                p.setPen(QColor("white"))
                p.setFont(font(5.5, True))
                p.drawText(badge, Qt.AlignCenter, "CLIP")


class VerticalFader(QWidget):
    """Tall fader using the dB taper. Emits gain (0…1.0) while dragging; double-click → 0 dB."""

    gainChanged = Signal(float)
    released = Signal()

    def __init__(self, parent: QWidget | None = None, accent: str | None = None):
        super().__init__(parent)
        self._p = gain_to_fader(0.8)
        self._drag = False
        self._accent = accent
        self.setFixedWidth(26)
        self.setMinimumHeight(80)
        self.setCursor(Qt.SizeVerCursor)

    def set_gain(self, gain: float):
        if self._drag:
            return
        p = gain_to_fader(gain)
        if abs(p - self._p) > 1e-4:
            self._p = p
            self.update()

    @property
    def position(self) -> float:
        return self._p

    def _rail(self) -> QRectF:
        return QRectF(self.width() / 2 - 2, 8, 4, self.height() - 16)

    def _p_from_y(self, y: float) -> float:
        r = self._rail()
        return max(0.0, min(1.0, (r.bottom() - y) / max(1.0, r.height())))

    def mousePressEvent(self, e: QMouseEvent):
        if e.button() == Qt.LeftButton:
            self._drag = True
            self._p = self._p_from_y(e.position().y())
            self.update()
            self.gainChanged.emit(fader_to_gain(self._p))

    def mouseMoveEvent(self, e: QMouseEvent):
        if self._drag:
            fine = e.modifiers() & (Qt.ShiftModifier | Qt.AltModifier)
            target = self._p_from_y(e.position().y())
            self._p = self._p + (target - self._p) * (0.25 if fine else 1.0)
            self.update()
            self.gainChanged.emit(fader_to_gain(self._p))

    def mouseReleaseEvent(self, e: QMouseEvent):
        if self._drag:
            self._drag = False
            self.released.emit()

    def mouseDoubleClickEvent(self, e):
        self._p = 1.0
        self.update()
        self.gainChanged.emit(1.0)
        self.released.emit()

    def wheelEvent(self, e):
        self._p = max(0.0, min(1.0, self._p + (0.02 if e.angleDelta().y() > 0 else -0.02)))
        self.update()
        self.gainChanged.emit(fader_to_gain(self._p))

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = self._rail()
        # dB ticks
        p.setPen(QPen(tq("dim", .35), 1))
        for db in (0, -6, -12, -24, -36, -48):
            y = r.bottom() - r.height() * ((db + 60) / 60)
            p.drawLine(QPointF(2, y), QPointF(6, y))
            p.drawLine(QPointF(self.width() - 6, y), QPointF(self.width() - 2, y))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 140))
        p.drawRoundedRect(r, 2, 2)
        fill_h = r.height() * self._p
        p.setBrush(col(self._accent, .85) if self._accent else tq("focus", .8))
        p.drawRoundedRect(QRectF(r.left(), r.bottom() - fill_h, r.width(), fill_h), 2, 2)
        cy = r.bottom() - fill_h
        cap = QRectF(self.width() / 2 - 11, cy - 6, 22, 12)
        g = QLinearGradient(cap.topLeft(), cap.bottomLeft())
        g.setColorAt(0, QColor("#f4f6fa"))
        g.setColorAt(1, QColor("#a9b0bd"))
        p.setBrush(g)
        p.setPen(QPen(QColor(0, 0, 0, 120), 0.8))
        p.drawRoundedRect(cap, 3, 3)
        p.setPen(QPen(QColor(0, 0, 0, 150), 1))
        p.drawLine(QPointF(cap.left() + 4, cy), QPointF(cap.right() - 4, cy))


class ValueSlider(QWidget):
    """Compact horizontal painted slider over [lo, hi].

    * ``bipolar`` fills from the centre (pan).
    * ``formatter`` renders the value text drawn inside the slider (optional).
    * Right-click emits ``contextRequested(globalPos)``; double-click resets to ``default``.
    """

    valueChanged = Signal(float)
    released = Signal()
    contextRequested = Signal(object)

    def __init__(self, lo: float = 0.0, hi: float = 1.0, value: float = 0.0, parent: QWidget | None = None,
                 bipolar: bool = False, formatter: Callable[[float], str] | None = None,
                 default: float | None = None, color: str | None = None, height: int = 14):
        super().__init__(parent)
        self.lo, self.hi = float(lo), float(hi)
        self._v = float(value)
        self.bipolar = bipolar
        self.formatter = formatter
        self.default = default
        self.color = color
        self._drag = False
        self._press_x = 0.0
        self._press_v = 0.0
        self.setFixedHeight(height)
        self.setMinimumWidth(24)
        self.setCursor(Qt.PointingHandCursor)

    def value(self) -> float:
        return self._v

    def set_value(self, v: float):
        if self._drag:
            return
        v = max(self.lo, min(self.hi, float(v)))
        if abs(v - self._v) > 1e-9:
            self._v = v
            self.update()

    def _frac(self, v: float | None = None) -> float:
        v = self._v if v is None else v
        span = self.hi - self.lo
        return (v - self.lo) / span if span else 0.0

    def _v_from_x(self, x: float) -> float:
        w = max(1.0, self.width() - 2)
        f = max(0.0, min(1.0, (x - 1) / w))
        return self.lo + f * (self.hi - self.lo)

    def mousePressEvent(self, e: QMouseEvent):
        if e.button() == Qt.RightButton:
            self.contextRequested.emit(e.globalPosition().toPoint())
            return
        if e.button() == Qt.LeftButton:
            self._drag = True
            self._press_x = e.position().x()
            self._press_v = self._v
            self._v = self._v_from_x(e.position().x())
            self.update()
            self.valueChanged.emit(self._v)

    def mouseMoveEvent(self, e: QMouseEvent):
        if self._drag:
            if e.modifiers() & (Qt.ShiftModifier | Qt.AltModifier):
                dx = (e.position().x() - self._press_x) * 0.2
                self._v = max(self.lo, min(self.hi, self._press_v + dx / max(1, self.width()) * (self.hi - self.lo)))
            else:
                self._v = self._v_from_x(e.position().x())
            self.update()
            self.valueChanged.emit(self._v)

    def mouseReleaseEvent(self, e):
        if self._drag:
            self._drag = False
            self.released.emit()

    def mouseDoubleClickEvent(self, e):
        if self.default is not None and e.button() == Qt.LeftButton:
            self._v = self.default
            self.update()
            self.valueChanged.emit(self._v)
            self.released.emit()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        rad = min(4.0, r.height() / 2)
        p.setPen(QPen(tq("glass_stroke", .8), 0.8))
        p.setBrush(QColor(255, 255, 255, 16))
        p.drawRoundedRect(r, rad, rad)
        f = self._frac()
        fillc = col(self.color, .8) if self.color else tq("focus", .75)
        p.setPen(Qt.NoPen)
        p.setBrush(fillc)
        if self.bipolar:
            c = self._frac(0.0 if self.lo < 0 < self.hi else (self.lo + self.hi) / 2)
            a, b = sorted((c, f))
            if b - a > 0.004:
                p.drawRoundedRect(QRectF(r.left() + r.width() * a, r.top() + 1, max(2.0, r.width() * (b - a)),
                                         r.height() - 2), rad - 1, rad - 1)
            if not self.formatter:
                cx = r.left() + r.width() * c - 0.5
                p.fillRect(QRectF(cx, r.top(), 1, r.height()), tq("dim", .8))
        elif f > 0:
            p.drawRoundedRect(QRectF(r.left() + 1, r.top() + 1, max(2.0, (r.width() - 2) * f), r.height() - 2),
                              rad - 1, rad - 1)
        if self.formatter and r.height() >= 10:
            p.setPen(tq("text"))
            p.setFont(font(7.5, True))
            p.drawText(r.adjusted(4, 0, -4, 0), Qt.AlignCenter, self.formatter(self._v))


class ParamRow(QWidget):
    """name · value readout · normalized (log-aware) slider, with MIDI-learn context menu."""

    valueChanged = Signal(str, float)   # (param id, denormalized value)
    learnRequested = Signal(str, str)   # (param id, name)
    cancelLearnRequested = Signal()

    def __init__(self, info: ParamInfo, value: float, parent: QWidget | None = None, color: str | None = None):
        super().__init__(parent)
        self.info = info
        self._learn = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 1, 0, 1)
        lay.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(4)
        self.name = label(info.name, 8)
        self.badge = style_label(QLabel("LEARN"), 6.5, True, T().focus,
                                 extra=f"background: {theme.rgba(tq('focus', .25))}; border-radius: 4px; padding: 0 4px;")
        self.badge.hide()
        self.readout = label("", 7.5, color=T().dim, mono=True)
        top.addWidget(self.name)
        top.addWidget(self.badge)
        top.addStretch(1)
        top.addWidget(self.readout)
        lay.addLayout(top)
        self.slider = ValueSlider(0.0, 1.0, 0.0, self, color=color, height=12,
                                  default=None)
        self.slider.valueChanged.connect(self._on_slider)
        self.slider.contextRequested.connect(self._menu)
        lay.addWidget(self.slider)
        self.set_value(value)

    def set_value(self, v: float):
        self.slider.set_value(max(0.0, min(1.0, self.info.normalize(v))))
        self.readout.setText(self.info.format(v))

    def set_learning(self, on: bool):
        if on != self._learn:
            self._learn = on
            self.badge.setVisible(on)

    def _on_slider(self, t: float):
        v = self.info.denormalize(t)
        self.readout.setText(self.info.format(v))
        self.valueChanged.emit(self.info.id, v)

    def _menu(self, gpos):
        m = QMenu(self)
        m.addAction("MIDI Learn…", lambda: self.learnRequested.emit(self.info.id, self.info.name))
        a = m.addAction("Cancel MIDI Learn", self.cancelLearnRequested.emit)
        a.setEnabled(self._learn)
        m.exec(gpos)


class EmptyState(QWidget):
    """Centered hint text with an optional action button."""

    def __init__(self, text: str, button: str | None = None, on_click: Callable[[], None] | None = None,
                 parent: QWidget | None = None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.addStretch(1)
        self.label = QLabel(text)
        self.label.setAlignment(Qt.AlignCenter)
        self.label.setWordWrap(True)
        style_label(self.label, 11, color=T().dim)
        lay.addWidget(self.label)
        self.button = None
        if button:
            self.button = QPushButton(button)
            self.button.setProperty("accent", True)
            self.button.setCursor(Qt.PointingHandCursor)
            if on_click:
                self.button.clicked.connect(on_click)
            row = QHBoxLayout()
            row.addStretch(1)
            row.addWidget(self.button)
            row.addStretch(1)
            lay.addLayout(row)
        lay.addStretch(1)


def small_button(text: str, tip: str | None = None, on_click: Callable[[], None] | None = None,
                 checkable: bool = False) -> QPushButton:
    b = QPushButton(text)
    b.setCursor(Qt.PointingHandCursor)
    b.setCheckable(checkable)
    b.setStyleSheet("QPushButton { padding: 3px 9px; font-size: 9pt; }")
    if tip:
        b.setToolTip(tip)
    if on_click:
        b.clicked.connect(lambda *_: on_click())
    return b


def menu_button(text: str, menu: QMenu, tip: str | None = None) -> QToolButton:
    b = QToolButton()
    b.setText(text)
    b.setMenu(menu)
    b.setPopupMode(QToolButton.InstantPopup)
    b.setCursor(Qt.PointingHandCursor)
    b.setStyleSheet("QToolButton { padding: 3px 9px; font-size: 9pt; } QToolButton::menu-indicator { width: 0; }")
    if tip:
        b.setToolTip(tip)
    return b


def style_label(l: QLabel, size: float = 9.0, bold: bool = False, color: str | None = None,
                mono: bool = False, extra: str = "") -> QLabel:
    """Size/weight/colour via stylesheet (the app stylesheet's font-size would override setFont)."""
    fam = 'font-family: "Consolas", "Cascadia Mono", monospace;' if mono else ""
    css = f"font-size: {size}pt; font-weight: {600 if bold else 400}; {fam}"
    if color:
        css += f" color: {color};"
    l.setStyleSheet(css + extra)
    return l


def label(text: str, size: float = 9.0, bold: bool = False, color: str | None = None, mono: bool = False) -> QLabel:
    return style_label(QLabel(text), size, bold, color, mono)


def title_label(text: str, size: float = 11.5) -> QLabel:
    return label(text, size, True)


def dim_label(text: str, size: float = 8.5) -> QLabel:
    return label(text, size, False, T().dim)


def vline() -> QFrame:
    f = QFrame()
    f.setFrameShape(QFrame.VLine)
    f.setFixedWidth(1)
    f.setStyleSheet(f"background: {theme.rgba(tq('glass_stroke'))}; border: none;")
    f.setFixedHeight(18)
    return f


class PanelFrame(QFrame):
    """Rounded translucent card painted with theme panel colours."""

    def __init__(self, parent: QWidget | None = None, radius: float = 10.0, tint: str | None = None,
                 tint_alpha: float = 0.10):
        super().__init__(parent)
        self.radius = radius
        self.tint = tint
        self.tint_alpha = tint_alpha
        self.outline: QColor | None = None
        self.opacity = 1.0

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setOpacity(self.opacity)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(self.outline or tq("glass_stroke"), 1.2 if self.outline else 0.8))
        p.setBrush(tq("panel2", .55))
        p.drawRoundedRect(r, self.radius, self.radius)
        if self.tint:
            p.setPen(Qt.NoPen)
            p.setBrush(col(self.tint, self.tint_alpha))
            p.drawRoundedRect(r, self.radius, self.radius)


def playhead_timer(parent: QWidget, state, callback: Callable[[], None], fps: int = 40) -> QTimer:
    """A QTimer that runs only while the transport is playing (connects to transport_changed)."""
    timer = QTimer(parent)
    timer.setInterval(int(1000 / fps))
    timer.timeout.connect(callback)

    def sync():
        if state.is_playing:
            if not timer.isActive():
                timer.start()
        else:
            if timer.isActive():
                timer.stop()
            callback()

    state.transport_changed.connect(sync)
    sync()
    return timer
