"""Shared shell widgets: glass cards, tiles, segmented tab bars, collapsible
sections, drag sources, spinners, flow layout and small factory helpers.

Everything paints with the active theme (ui.theme.current()) so a theme switch
only needs a repaint + stylesheet refresh.
"""
from __future__ import annotations

import importlib
import logging
import math
from typing import Callable, Iterable

from PySide6.QtCore import (QByteArray, QMimeData, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QUrl,
                            Signal)
from PySide6.QtGui import (QColor, QDrag, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import (QAbstractButton, QAbstractSpinBox, QApplication, QComboBox, QFrame, QHBoxLayout,
                               QLabel, QLayout, QLineEdit, QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy,
                               QTextEdit, QToolButton, QVBoxLayout, QWidget, QWidgetItem, QStyle)

from . import theme as T

log = logging.getLogger(__name__)

UI_FONT = "Segoe UI"
MONO_FONT = "Cascadia Mono"


# --------------------------------------------------------------------------- colours / fonts

def tc(attr: str, alpha: float = 1.0) -> QColor:
    """Theme colour by attribute name, with an extra alpha multiplier."""
    c = QColor(T.current().q(attr))
    c.setAlphaF(max(0.0, min(1.0, c.alphaF() * alpha)))
    return c


def with_alpha(c: QColor | str, a: float) -> QColor:
    q = QColor(c)
    q.setAlphaF(max(0.0, min(1.0, a)))
    return q


def ui_font(pt: float = 10.0, weight: QFont.Weight = QFont.Normal, mono: bool = False) -> QFont:
    f = QFont(MONO_FONT if mono else UI_FONT)
    if mono:
        f.setStyleHint(QFont.Monospace)
        f.setFamilies([MONO_FONT, "Consolas", "DejaVu Sans Mono", "Courier New"])
    else:
        f.setFamilies([UI_FONT, "Inter", "Noto Sans", "DejaVu Sans"])
    f.setPointSizeF(pt)
    f.setWeight(weight)
    return f


def extra_stylesheet(t: T.Theme | None = None) -> str:
    """Shell-specific QSS appended to theme.stylesheet()."""
    t = t or T.current()
    acc = t.accent
    acc25, acc18, acc45 = (T.rgba(with_alpha(acc, a)) for a in (0.25, 0.18, 0.45))
    panel2 = T.rgba(t.q("panel2"))
    stroke = T.rgba(t.q("glass_stroke"))
    return f"""
    QToolButton[seg="true"] {{ background: transparent; border: none; border-radius: 7px; padding: 5px 10px;
        color: {t.dim}; font-weight: 600; }}
    QToolButton[seg="true"]:hover {{ background: {acc18}; color: {t.text}; }}
    QToolButton[seg="true"]:checked {{ background: {panel2}; color: {t.text}; }}
    QToolButton[seg="accent"] {{ background: transparent; border: none; border-radius: 7px; padding: 6px 12px;
        color: {t.dim}; font-weight: 500; }}
    QToolButton[seg="accent"]:hover {{ background: {acc18}; color: {t.text}; }}
    QToolButton[seg="accent"]:checked {{ background: {acc25}; color: {t.text}; }}
    QPushButton[small="true"], QToolButton[small="true"] {{ padding: 2px 8px; border-radius: 6px; font-size: 9pt; }}
    QPushButton[mini="true"], QToolButton[mini="true"] {{ padding: 1px 6px; border-radius: 5px; font-size: 8pt; }}
    QPushButton[flat="true"], QToolButton[flat="true"] {{ background: transparent; border: none; }}
    QPushButton[flat="true"]:hover, QToolButton[flat="true"]:hover {{ background: {acc18}; }}
    QToolButton::menu-indicator {{ image: none; width: 0; }}
    QToolButton[menuButton="true"] {{ padding-right: 10px; }}
    QLabel[caption="true"] {{ color: {t.dim}; font-size: 8pt; font-weight: 700; letter-spacing: 0.5px; }}
    QLabel[dim="true"] {{ color: {t.dim}; }}
    QLabel[warn="true"] {{ color: #FF9F0A; }}
    QLabel[ok="true"] {{ color: #32D74B; }}
    QLabel[headline="true"] {{ font-size: 11.5pt; font-weight: 700; }}
    QPlainTextEdit, QTextEdit {{ border-radius: 8px; }}
    QCheckBox {{ spacing: 6px; }}
    QCheckBox::indicator {{ width: 15px; height: 15px; border-radius: 4px; border: 1px solid {stroke};
        background: rgba(0,0,0,0.25); }}
    QCheckBox::indicator:checked {{ background: {t.focus}; border-color: {t.focus}; }}
    QRadioButton::indicator {{ border-radius: 7px; border: 1px solid {stroke}; background: rgba(0,0,0,0.25); }}
    QRadioButton::indicator:checked {{ background: {t.focus}; }}
    QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
        width: 14px; border: none; background: transparent; }}
    QComboBox::drop-down {{ border: none; width: 16px; }}
    QListWidget#sidebar {{ background: transparent; border: none; }}
    QListWidget#sidebar::item {{ padding: 7px 10px; border-radius: 7px; }}
    QListWidget#sidebar::item:selected {{ background: {acc25}; color: {t.text}; }}
    QMenu::item:disabled {{ color: {t.dim}; }}
    QProgressBar {{ max-height: 10px; font-size: 7pt; }}
    """


# --------------------------------------------------------------------------- painting primitives

class GlassCard(QWidget):
    """Translucent liquid-glass card (radius 18 by default)."""

    def __init__(self, parent: QWidget | None = None, radius: float = 18.0):
        super().__init__(parent)
        self.radius = radius
        self.setAttribute(Qt.WA_StyledBackground, False)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        # soft drop shadow hint inside the rect bottom
        T.paint_glass_card(p, r, radius=self.radius)


class BackgroundWidget(QWidget):
    """Window background: themed gradient + glows."""

    def paintEvent(self, _e):
        p = QPainter(self)
        T.paint_background(p, QRectF(self.rect()))


class Tile(QFrame):
    """Rounded translucent tile (LSTheme.panel2.opacity(x)); `active` tints with the accent."""

    def __init__(self, parent: QWidget | None = None, alpha: float = 0.45, radius: float = 7.0,
                 color_attr: str = "panel2", stroke: bool = False):
        super().__init__(parent)
        self.alpha = alpha
        self.radius = radius
        self.color_attr = color_attr
        self.stroke = stroke
        self.active = False
        self.hover_enabled = False
        self._hover = False
        self.tint: QColor | None = None

    def set_active(self, on: bool):
        if on != self.active:
            self.active = on
            self.update()

    def enterEvent(self, e):
        if self.hover_enabled:
            self._hover = True
            self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        if self.hover_enabled:
            self._hover = False
            self.update()
        super().leaveEvent(e)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if self.tint is not None:
            fill = QColor(self.tint)
        elif self.active:
            fill = with_alpha(T.current().accent, 0.20)
        else:
            fill = tc(self.color_attr, self.alpha * (1.35 if self._hover else 1.0))
        p.setPen(Qt.NoPen)
        p.setBrush(fill)
        p.drawRoundedRect(r, self.radius, self.radius)
        if self.stroke or self.active:
            pen = QPen(with_alpha(T.current().accent, 0.55) if self.active else tc("glass_stroke", 0.8), 0.8)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r, self.radius, self.radius)


class Divider(QFrame):
    def __init__(self, vertical: bool = False, parent: QWidget | None = None, length: int | None = None):
        super().__init__(parent)
        self.vertical = vertical
        if vertical:
            self.setFixedWidth(1)
            if length:
                self.setFixedHeight(length)
        else:
            self.setFixedHeight(1)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), tc("glass_stroke", 0.7))


class Spinner(QWidget):
    """Small indeterminate activity indicator."""

    def __init__(self, size: int = 14, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._angle = 0
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._step)

    def _step(self):
        self._angle = (self._angle + 30) % 360
        self.update()

    def showEvent(self, e):
        self._timer.start()
        super().showEvent(e)

    def hideEvent(self, e):
        self._timer.stop()
        super().hideEvent(e)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        c = QPointF(self.width() / 2, self.height() / 2)
        r = min(self.width(), self.height()) / 2 - 1.5
        for i in range(12):
            a = math.radians(self._angle - i * 30)
            col = with_alpha(T.current().text, max(0.12, 1.0 - i / 12))
            p.setPen(QPen(col, 1.6, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(QPointF(c.x() + math.cos(a) * r * 0.45, c.y() + math.sin(a) * r * 0.45),
                       QPointF(c.x() + math.cos(a) * r, c.y() + math.sin(a) * r))


class LevelMeter(QWidget):
    """Thin horizontal level bar (0…1), green→yellow→red."""

    def __init__(self, width: int = 80, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(width, 6)
        self.level = 0.0

    def set_level(self, v: float):
        v = max(0.0, min(1.0, float(v)))
        if abs(v - self.level) > 0.005:
            self.level = v
            self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 90))
        p.drawRoundedRect(r, 3, 3)
        w = r.width() * self.level
        col = QColor("#32D74B") if self.level < 0.7 else QColor("#FFD60A") if self.level < 0.92 else QColor("#FF453A")
        p.setBrush(col)
        p.drawRoundedRect(QRectF(r.x(), r.y(), w, r.height()), 3, 3)


# --------------------------------------------------------------------------- transport glyph button

class GlyphButton(QAbstractButton):
    """Custom-painted transport button (SF-symbol-like glyphs)."""

    def __init__(self, glyph: str, tint: QColor | str | None = None, tooltip: str = "",
                 parent: QWidget | None = None, size: QSize = QSize(32, 28)):
        super().__init__(parent)
        self.glyph = glyph
        self.tint = QColor(tint) if tint is not None else None
        self.active = False
        self.filled = False
        self.pulse = 1.0
        self._hover = False
        self.setFixedSize(size)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        if tooltip:
            self.setToolTip(tooltip)

    def sizeHint(self):
        return self.size()

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        th = T.current()
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        tint = QColor(self.tint) if self.tint is not None else QColor(th.text)
        base = tc("panel2", 1.25 if self._hover else 1.0)
        if self.isDown():
            base = with_alpha(tint, 0.25)
        p.setPen(Qt.NoPen)
        p.setBrush(base)
        p.drawRoundedRect(r, 6, 6)
        if self.active:
            p.setPen(QPen(with_alpha(tint, 0.75), 1.0))
            p.setBrush(with_alpha(tint, 0.12))
            p.drawRoundedRect(r.adjusted(0.5, 0.5, -0.5, -0.5), 6, 6)
        tint.setAlphaF(tint.alphaF() * self.pulse * (1.0 if self.isEnabled() else 0.4))
        c = r.center()
        p.setPen(Qt.NoPen)
        p.setBrush(tint)
        g = self.glyph
        s = 6.5
        if g == "play":
            path = QPainterPath()
            path.moveTo(c.x() - s * 0.7, c.y() - s)
            path.lineTo(c.x() + s * 0.95, c.y())
            path.lineTo(c.x() - s * 0.7, c.y() + s)
            path.closeSubpath()
            p.drawPath(path)
        elif g == "pause":
            p.drawRoundedRect(QRectF(c.x() - 5, c.y() - 6, 3.6, 12), 1, 1)
            p.drawRoundedRect(QRectF(c.x() + 1.4, c.y() - 6, 3.6, 12), 1, 1)
        elif g == "stop":
            p.drawRoundedRect(QRectF(c.x() - 5.5, c.y() - 5.5, 11, 11), 2, 2)
        elif g == "start":
            p.drawRoundedRect(QRectF(c.x() - 6.5, c.y() - 6, 2.4, 12), 1, 1)
            path = QPainterPath()
            path.moveTo(c.x() + 6, c.y() - 6)
            path.lineTo(c.x() - 3, c.y())
            path.lineTo(c.x() + 6, c.y() + 6)
            path.closeSubpath()
            p.drawPath(path)
        elif g == "record":
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(tint, 1.6))
            p.drawEllipse(c, 7, 7)
            p.setPen(Qt.NoPen)
            p.setBrush(tint)
            p.drawEllipse(c, 4.2 if not self.filled else 7, 4.2 if not self.filled else 7)
        elif g == "metronome":
            path = QPainterPath()
            path.moveTo(c.x() - 3, c.y() - 7)
            path.lineTo(c.x() + 3, c.y() - 7)
            path.lineTo(c.x() + 6.5, c.y() + 7)
            path.lineTo(c.x() - 6.5, c.y() + 7)
            path.closeSubpath()
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(tint, 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.drawPath(path)
            p.drawLine(QPointF(c.x(), c.y() + 4), QPointF(c.x() + 5.5, c.y() - 6))
            p.drawLine(QPointF(c.x() - 4.8, c.y() + 3.5), QPointF(c.x() + 4.8, c.y() + 3.5))
        elif g == "timer":
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(tint, 1.5, Qt.SolidLine, Qt.RoundCap))
            p.drawEllipse(QPointF(c.x(), c.y() + 1), 6.5, 6.5)
            p.drawLine(QPointF(c.x(), c.y() + 1), QPointF(c.x() + 3, c.y() - 2))
            p.drawLine(QPointF(c.x() - 2, c.y() - 7.5), QPointF(c.x() + 2, c.y() - 7.5))
        elif g == "quant":
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(tint, 1.5))
            p.drawEllipse(c, 7, 7)
            f = ui_font(8, QFont.Bold)
            p.setFont(f)
            p.setPen(tint)
            p.drawText(r, Qt.AlignCenter, "Q")
        else:
            p.setPen(tint)
            p.setFont(ui_font(11, QFont.Bold))
            p.drawText(r, Qt.AlignCenter, g)


# --------------------------------------------------------------------------- segmented tab bar

class SegmentedBar(QWidget):
    """Row of checkable flat tab buttons. `accent=True` uses the accent-25% active style
    (workspace tab bar); otherwise the panel2 active style (browser / dock / deck)."""

    currentChanged = Signal(int)

    def __init__(self, items: Iterable[str], accent: bool = False, parent: QWidget | None = None,
                 spacing: int = 4, stretch: bool = True, font_pt: float = 9.0, wrap: bool = False):
        super().__init__(parent)
        self._buttons: list[QToolButton] = []
        self._current = -1
        if wrap:
            lay = FlowLayout(self, spacing=spacing)
            stretch = False
            self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        else:
            lay = QHBoxLayout(self)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(spacing)
        for i, text in enumerate(items):
            b = QToolButton(self)
            b.setText(text)
            b.setCheckable(True)
            b.setProperty("seg", "accent" if accent else "true")
            b.setCursor(Qt.PointingHandCursor)
            b.setFocusPolicy(Qt.NoFocus)
            b.setFont(ui_font(font_pt, QFont.DemiBold if not accent else QFont.Medium))
            if wrap:
                b.setStyleSheet("padding: 4px 7px;")
            b.clicked.connect(lambda _=False, i=i: self._on_click(i))
            lay.addWidget(b)
            self._buttons.append(b)
        if stretch:
            lay.addStretch(1)
        self.trailing = lay

    def buttons(self) -> list[QToolButton]:
        return self._buttons

    def _on_click(self, i: int):
        self.set_current(i, emit=True)

    def current(self) -> int:
        return self._current

    def set_current(self, i: int, emit: bool = False):
        for j, b in enumerate(self._buttons):
            b.setChecked(j == i)
        changed = i != self._current
        self._current = i
        if emit and changed:
            self.currentChanged.emit(i)
        elif emit:
            self.currentChanged.emit(i)

    def text(self, i: int) -> str:
        return self._buttons[i].text()

    def index_of(self, text: str) -> int:
        for i, b in enumerate(self._buttons):
            if b.text() == text:
                return i
        return -1


# --------------------------------------------------------------------------- collapsible section

class _DisclosureHeader(Tile):
    clicked = Signal()

    def __init__(self, title: str, subtitle: str = "", trailing: str = "", icon: str = "",
                 parent: QWidget | None = None, caption_style: bool = False):
        super().__init__(parent, alpha=0.55, radius=7)
        self.hover_enabled = True
        self.expanded = False
        self.setCursor(Qt.PointingHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(8)
        self.arrow = QLabel("›")
        self.arrow.setFixedWidth(10)
        self.arrow.setProperty("dim", True)
        self.arrow.setFont(ui_font(11, QFont.Bold))
        lay.addWidget(self.arrow)
        if icon:
            ic = QLabel(icon)
            ic.setFixedWidth(18)
            lay.addWidget(ic)
        col = QVBoxLayout()
        col.setSpacing(0)
        self.title = QLabel(title.upper() if caption_style else title)
        if caption_style:
            self.title.setProperty("caption", True)
        else:
            self.title.setFont(ui_font(9.5, QFont.DemiBold))
        col.addWidget(self.title)
        self.subtitle = QLabel(subtitle)
        self.subtitle.setProperty("dim", True)
        self.subtitle.setFont(ui_font(8))
        self.subtitle.setVisible(bool(subtitle))
        col.addWidget(self.subtitle)
        lay.addLayout(col, 1)
        self.trailing = QLabel(trailing)
        self.trailing.setProperty("dim", True)
        self.trailing.setFont(ui_font(8))
        lay.addWidget(self.trailing)

    def set_expanded(self, on: bool):
        self.expanded = on
        self.arrow.setText("⌄" if on else "›")

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(e)


class Collapsible(QWidget):
    """DisclosureGroup equivalent. Content is built lazily through `builder(layout)` the
    first time the section is expanded (keeps big libraries fast)."""

    toggled = Signal(bool)

    def __init__(self, title: str, subtitle: str = "", trailing: str = "", icon: str = "",
                 builder: Callable[[QVBoxLayout], None] | None = None, expanded: bool = False,
                 parent: QWidget | None = None, indent: int = 0, caption_style: bool = False):
        super().__init__(parent)
        self._builder = builder
        self._built = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(5)
        self.header = _DisclosureHeader(title, subtitle, trailing, icon, self, caption_style)
        self.header.clicked.connect(self.toggle)
        lay.addWidget(self.header)
        self.body = QWidget(self)
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(indent, 0, 0, 0)
        self.body_layout.setSpacing(5)
        lay.addWidget(self.body)
        self.body.setVisible(False)
        if expanded:
            self.set_expanded(True)

    @property
    def expanded(self) -> bool:
        return self.header.expanded

    def toggle(self):
        self.set_expanded(not self.expanded)
        self.toggled.emit(self.expanded)

    def set_expanded(self, on: bool):
        if on and not self._built and self._builder is not None:
            self._built = True
            self._builder(self.body_layout)
        self.header.set_expanded(on)
        self.body.setVisible(on)


# --------------------------------------------------------------------------- drag sources

def make_mime(text: str, urls: Iterable[str] = ()) -> QMimeData:
    md = QMimeData()
    md.setText(text)
    us = [QUrl.fromLocalFile(u) for u in urls if u]
    if us:
        md.setUrls(us)
    return md


class DragTile(Tile):
    """A tile that starts a QDrag carrying `payload` text (+ optional file URLs)."""

    clicked = Signal()
    doubleClicked = Signal()

    def __init__(self, payload: str | Callable[[], str], urls: Iterable[str] = (), parent: QWidget | None = None,
                 alpha: float = 0.45, radius: float = 6.0):
        super().__init__(parent, alpha=alpha, radius=radius)
        self.payload = payload
        self.urls = list(urls)
        self.hover_enabled = True
        self._press: QPoint | None = None

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._press = e.position().toPoint()
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._press is not None and (e.buttons() & Qt.LeftButton) and self.payload and \
                (e.position().toPoint() - self._press).manhattanLength() >= QApplication.startDragDistance():
            self._press = None
            text = self.payload() if callable(self.payload) else self.payload
            drag = QDrag(self)
            drag.setMimeData(make_mime(text, self.urls))
            pm = self.grab()
            if not pm.isNull():
                small = pm.scaledToWidth(min(pm.width(), 260), Qt.SmoothTransformation)
                drag.setPixmap(small)
                drag.setHotSpot(QPoint(12, small.height() // 2))
            drag.exec(Qt.CopyAction)
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self._press is not None and e.button() == Qt.LeftButton:
            self._press = None
            self.clicked.emit()
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e):
        self.doubleClicked.emit()
        super().mouseDoubleClickEvent(e)


# --------------------------------------------------------------------------- flow layout

class FlowLayout(QLayout):
    def __init__(self, parent: QWidget | None = None, spacing: int = 6):
        super().__init__(parent)
        self._items: list = []
        self._spacing = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientations(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, w):
        return self._do(QRect(0, 0, w, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        s = QSize()
        for it in self._items:
            s = s.expandedTo(it.minimumSize())
        return s

    def _do(self, rect: QRect, test: bool) -> int:
        x, y, line = rect.x(), rect.y(), 0
        for it in self._items:
            hint = it.sizeHint()
            nx = x + hint.width() + self._spacing
            if nx - self._spacing > rect.right() and line > 0:
                x = rect.x()
                y += line + self._spacing
                nx = x + hint.width() + self._spacing
                line = 0
            if not test:
                it.setGeometry(QRect(QPoint(x, y), hint))
            x = nx
            line = max(line, hint.height())
        return y + line - rect.y()


# --------------------------------------------------------------------------- scroll page

class ScrollPage(QScrollArea):
    """Transparent vertical scroll area with a padded VBox `body`."""

    def __init__(self, parent: QWidget | None = None, margins: tuple[int, int, int, int] = (10, 10, 10, 10),
                 spacing: int = 9):
        super().__init__(parent)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.inner = QWidget()
        self.inner.setAttribute(Qt.WA_TranslucentBackground)
        # Never grow wider than the viewport: rows that cannot fit clip instead of pushing the page.
        self.inner.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.body = QVBoxLayout(self.inner)
        self.body.setContentsMargins(*margins)
        self.body.setSpacing(spacing)
        self.setWidget(self.inner)
        self.viewport().setAutoFillBackground(False)
        self.inner.setAutoFillBackground(False)


# --------------------------------------------------------------------------- small factories

def label(text: str = "", *, dim: bool = False, pt: float | None = None, bold: bool = False, mono: bool = False,
          wrap: bool = False, selectable: bool = False, caption: bool = False, headline: bool = False,
          warn: bool = False, parent: QWidget | None = None, weight: QFont.Weight | None = None) -> QLabel:
    lb = QLabel(text, parent)
    if caption:
        lb.setProperty("caption", True)
    if headline:
        lb.setProperty("headline", True)
    if dim:
        lb.setProperty("dim", True)
    if warn:
        lb.setProperty("warn", True)
    if pt is not None or bold or mono or weight is not None:
        lb.setFont(ui_font(pt or 10, weight if weight is not None else (QFont.Bold if bold else QFont.Normal), mono))
    if wrap:
        lb.setWordWrap(True)
    if selectable:
        lb.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return lb


def set_prop(w: QWidget, name: str, value) -> None:
    """Set a dynamic property and re-polish so QSS selectors update."""
    w.setProperty(name, value)
    st = w.style()
    st.unpolish(w)
    st.polish(w)
    w.update()


def button(text: str, slot: Callable | None = None, tip: str = "", small: bool = False, mini: bool = False,
           checkable: bool = False, accent: bool = False, flat: bool = False,
           parent: QWidget | None = None) -> QPushButton:
    b = QPushButton(text, parent)
    if small:
        b.setProperty("small", True)
    if mini:
        b.setProperty("mini", True)
    if accent:
        b.setProperty("accent", True)
    if flat:
        b.setProperty("flat", True)
    b.setCheckable(checkable)
    b.setCursor(Qt.PointingHandCursor)
    b.setFocusPolicy(Qt.TabFocus)
    if tip:
        b.setToolTip(tip)
    if slot is not None:
        b.clicked.connect(lambda _=False: slot())
    return b


def menu_button(text: str, menu, tip: str = "", small: bool = False, parent: QWidget | None = None) -> QToolButton:
    b = QToolButton(parent)
    b.setText(text)
    b.setMenu(menu)
    b.setPopupMode(QToolButton.InstantPopup)
    b.setProperty("menuButton", True)
    if small:
        b.setProperty("small", True)
    b.setCursor(Qt.PointingHandCursor)
    b.setFocusPolicy(Qt.NoFocus)
    if tip:
        b.setToolTip(tip)
    return b


def hbox(*items, spacing: int = 6, margins: tuple[int, int, int, int] = (0, 0, 0, 0)) -> QHBoxLayout:
    lay = QHBoxLayout()
    lay.setSpacing(spacing)
    lay.setContentsMargins(*margins)
    for it in items:
        _add(lay, it)
    return lay


def vbox(*items, spacing: int = 6, margins: tuple[int, int, int, int] = (0, 0, 0, 0)) -> QVBoxLayout:
    lay = QVBoxLayout()
    lay.setSpacing(spacing)
    lay.setContentsMargins(*margins)
    for it in items:
        _add(lay, it)
    return lay


def _add(lay, it):
    if it is None:
        return
    if it == "stretch":
        lay.addStretch(1)
    elif isinstance(it, int):
        lay.addSpacing(it)
    elif isinstance(it, QLayout):
        lay.addLayout(it)
    else:
        lay.addWidget(it)


def clear_layout(layout: QLayout) -> None:
    while layout.count():
        it = layout.takeAt(0)
        w = it.widget()
        if w is not None:
            w.hide()
            w.setParent(None)
            w.deleteLater()
        elif it.layout() is not None:
            clear_layout(it.layout())


def is_text_input(w: QWidget | None) -> bool:
    """True when `w` is a widget where typing must not trigger global shortcuts."""
    if w is None:
        return False
    if isinstance(w, QLineEdit):
        p = w.parentWidget()
        if isinstance(p, QComboBox):
            return p.isEditable()
        return not w.isReadOnly()
    if isinstance(w, (QPlainTextEdit, QTextEdit)):
        return not w.isReadOnly()
    if isinstance(w, QAbstractSpinBox):
        return True
    if isinstance(w, QComboBox):
        return w.isEditable()
    return False


def shrink_combos(root: QWidget, min_chars: int = 6) -> None:
    """Let combos inside narrow docks shrink below their longest item text."""
    for c in root.findChildren(QComboBox):
        c.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        c.setMinimumContentsLength(min_chars)
        if c.sizePolicy().horizontalPolicy() != QSizePolicy.Fixed and c.maximumWidth() > 10000:
            c.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)


class Placeholder(QLabel):
    def __init__(self, text: str, parent: QWidget | None = None):
        super().__init__(text, parent)
        self.setAlignment(Qt.AlignCenter)
        self.setProperty("dim", True)
        self.setWordWrap(True)


def lazy_widget(module: str, cls: str, state, parent: QWidget | None = None) -> QWidget:
    """Instantiate `lemmingsstudio.ui.<module>.<cls>(state, parent)`; placeholder on failure."""
    try:
        mod = importlib.import_module(f"lemmingsstudio.ui.{module}")
        klass = getattr(mod, cls)
        return klass(state, parent)
    except Exception as exc:  # noqa: BLE001 - the editor may not exist yet / may fail
        log.warning("Could not create %s.%s: %s", module, cls, exc)
        ph = Placeholder(f"{cls} is not available yet.\n{type(exc).__name__}: {exc}", parent)
        return ph


class ParameterCard(Tile):
    def __init__(self, title: str, value: str = "", parent: QWidget | None = None):
        super().__init__(parent, alpha=0.65, radius=8)
        self.setMinimumWidth(96)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(9, 7, 9, 7)
        lay.setSpacing(2)
        self.title = label(title, dim=True, pt=8)
        self.value = label(value, pt=13, mono=True, weight=QFont.DemiBold)
        lay.addWidget(self.title)
        lay.addWidget(self.value)

    def set_value(self, v: str):
        self.value.setText(v)


class StatusPill(Tile):
    def __init__(self, name: str, value: str = "", parent: QWidget | None = None):
        super().__init__(parent, alpha=1.0, radius=6)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(7, 4, 7, 4)
        lay.setSpacing(4)
        self.name = label(name, dim=True, pt=8, mono=True, weight=QFont.DemiBold)
        self.value = label(value, pt=8, mono=True, weight=QFont.DemiBold)
        lay.addWidget(self.name)
        lay.addWidget(self.value)

    def set_value(self, v: str, color: QColor | None = None):
        self.value.setText(v)
        if color is not None:
            self.value.setStyleSheet(f"color: {color.name()};")
        else:
            self.value.setStyleSheet("")


class ColorBar(QWidget):
    def __init__(self, color: str, w: int = 5, h: int = 22, parent: QWidget | None = None, radius: float = 2.0):
        super().__init__(parent)
        self.color = QColor(color)
        self.radius = radius
        self.setFixedSize(w, h)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(self.color)
        p.drawRoundedRect(QRectF(self.rect()), self.radius, self.radius)


def elide(text: str, font: QFont, width: int, mode=Qt.ElideRight) -> str:
    return QFontMetrics(font).elidedText(text, mode, max(10, width))


class ElidedLabel(QLabel):
    def __init__(self, text: str = "", mode=Qt.ElideMiddle, parent: QWidget | None = None):
        super().__init__(parent)
        self._full = text
        self._mode = mode
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setText(text)

    def setText(self, text: str):  # noqa: N802
        self._full = text
        self.setToolTip(text)
        super().setText(elide(text, self.font(), self.width(), self._mode))

    def full_text(self) -> str:
        return self._full

    def resizeEvent(self, e):
        super().setText(elide(self._full, self.font(), self.width(), self._mode))
        super().resizeEvent(e)
