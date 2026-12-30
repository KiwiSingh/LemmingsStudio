"""Visual themes (port of Views/LemmingsTheme.swift) + Qt stylesheet generation.

`current()` returns the active Theme; widgets paint with its colors and the
application stylesheet is regenerated whenever AppState.theme_changed fires.
"""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtGui import QColor, QLinearGradient, QPainter, QRadialGradient
from PySide6.QtCore import QPointF, QRectF, Qt


def _c(hexstr: str, a: float = 1.0) -> QColor:
    c = QColor(hexstr)
    c.setAlphaF(a)
    return c


@dataclass(frozen=True)
class Theme:
    name: str
    emoji: str
    subtitle: str
    motifs: tuple[str, str, str]
    bg_a: str
    bg_b: str
    bg_c: str
    glow_a: str
    glow_b: str
    panel: tuple[str, float]
    panel2: tuple[str, float]
    grid: tuple[str, float]
    text: str
    dim: str
    play: str
    record: str
    focus: str
    glass_stroke: tuple[str, float]
    glass_highlight: tuple[str, float]

    # Convenience QColors
    def q(self, attr: str) -> QColor:
        v = getattr(self, attr)
        return _c(v[0], v[1]) if isinstance(v, tuple) else _c(v)

    @property
    def accent(self) -> QColor:
        return _c(self.focus)

    @property
    def window(self) -> QColor:
        return _c(self.bg_c)


CYAN = "#32ADE6"
PURPLE = "#AF52DE"
W = "#FFFFFF"

THEMES: list[Theme] = [
    Theme("Liquid Glass", "🐾", "Translucent glass studio", ("✦", "◌", "≋"), "#0B0D12", "#141821", "#090A0D", CYAN,
          PURPLE, ("#22252B", .72), ("#3C404A", .62), (W, .13), "#F0F5FC", "#ABB2C7", "#57F59E", "#FF3847",
          "#B8E0FF", (W, .20), (W, .12)),
    Theme("World Cup 2026", "⚽️", "Stadium lights & pitch green", ("⚽", "★", "⚑"), "#06170F", "#032B1A", "#050908",
          "#33F273", "#FFC233", ("#0F3826", .74), ("#24543B", .64), (W, .16), "#F2FFEB", "#B2DBBA", "#73FF6E",
          "#FF523D", "#FFD142", ("#F2FFCC", .24), (W, .15)),
    Theme("Cyberpunk 2077-ish", "⚡️", "Neon yellow & cyan chrome", ("⚡", "▣", "⌁"), "#0E0814", "#1F1704", "#04050B",
          "#00F2FF", "#FFE60D", ("#1C1421", .76), ("#382433", .66), ("#FFFF00", .16), "#FFFAB8", "#C7E0EB", "#00FFEB",
          "#FF146B", "#FFEB0F", ("#FFFF00", .28), ("#00FFFF", .18)),
    Theme("Hot Pink", "💗", "Bubblegum club glow", ("♥", "✿", "✧"), "#1F0413", "#42062B", "#0D030A", "#FF33B8",
          "#FFADEB", ("#3D0D2E", .76), ("#6B1A52", .66), (W, .13), "#FFEBFA", "#F2A8DB", "#FF94DB", "#FF1A7A",
          "#FF5CD1", ("#FF94F0", .30), (W, .16)),
    Theme("Anime Racing", "🏁", "Sunset drift & checkered flags", ("🏁", "➤", "✶"), "#140B1A", "#291C2E", "#08070B",
          "#FFA352", "#B273FF", ("#2E1F38", .75), ("#523357", .65), (W, .13), "#FFF2E6", "#E0B8EB", "#FF9E3D",
          "#FF335C", "#DB8CFF", ("#FFD194", .25), (W, .15)),
    Theme("Elemental Fantasy", "✨", "Crystal mana & ember", ("✨", "❖", "☽"), "#08111A", "#141F30", "#06080F",
          "#59F2F2", "#DB9EFF", ("#0F1F33", .75), ("#263B54", .64), (W, .14), "#E8FAFF", "#ADD1EB", "#80FFDB",
          "#FF6B57", "#F2C766", ("#B2F5FF", .26), (W, .14)),
    Theme("Alien Club", "👽", "Acid green abduction rave", ("👽", "◉", "⌬"), "#06050F", "#0D1C0E", "#030306",
          "#8CFF29", "#9E4CFF", ("#0D1C14", .77), ("#1C3821", .64), ("#8CFF3D", .14), "#E0FFD1", "#9ED69E",
          "#8CFF29", "#DB29FF", "#B2FF38", ("#9EFF3D", .30), ("#D6FF99", .16)),
    Theme("Spatial Future", "◌", "Soft spatial glass", ("◌", "◍", "◎"), "#13171C", "#202630", "#07090C", "#B8E6FF",
          "#D6D1FF", ("#333D4C", .58), ("#6B7A8F", .36), (W, .12), "#F5FAFF", "#BAC7DB", "#9EE0FF", "#FF546B",
          "#D1EBFF", (W, .26), (W, .20)),
    Theme("Lemmings", "🐭", "Moss, mud & tiny paws", ("🐾", "❀", "☘"), "#09160B", "#1B2A14", "#0D0906", "#85FF75",
          "#D18C47", ("#14291A", .74), ("#382E1A", .60), ("#C2FFB2", .13), "#F0FFE0", "#B2D4A3", "#8CFF59",
          "#FF6B42", "#DBFF8C", ("#CCFF94", .27), ("#F2FFC7", .16)),
    Theme("Hamster After Dark", "🐹", "Warm amber night shift", ("🐹", "✺", "◐"), "#060505", "#381804", "#030303",
          "#FF7A0F", "#FFBD47", ("#17120E", .78), ("#471F09", .62), ("#FF8F1F", .14), "#FFF0D6", "#EBA861",
          "#FF991F", "#FF331A", "#FF7A0F", ("#FF8A1F", .30), ("#FFD16B", .15)),
    Theme("Kitty and Buds", "🐱", "Pastel kitty garden", ("🐱", "✿", "♡"), "#251621", "#3D2A38", "#0F0E14", "#FF9ED1",
          "#94F5C7", ("#382133", .70), ("#613D57", .55), (W, .14), "#FFF2FC", "#EBBDDB", "#99FFC7", "#FF4C7A",
          "#FFA8DB", ("#FFBDE6", .28), (W, .18)),
]

_BY_NAME = {t.name: t for t in THEMES}
_current: Theme = THEMES[0]


def by_name(name: str) -> Theme:
    return _BY_NAME.get(name, THEMES[0])


def current() -> Theme:
    return _current


def set_current(name: str) -> Theme:
    global _current
    _current = by_name(name)
    return _current


def rgba(color: QColor) -> str:
    return f"rgba({color.red()},{color.green()},{color.blue()},{color.alphaF():.3f})"


def paint_background(p: QPainter, rect: QRectF, t: Theme | None = None) -> None:
    """Window background: A→B→C gradient + two radial glows + central highlight."""
    t = t or _current
    g = QLinearGradient(rect.topLeft(), rect.bottomRight())
    g.setColorAt(0.0, _c(t.bg_a))
    g.setColorAt(0.5, _c(t.bg_b))
    g.setColorAt(1.0, _c(t.bg_c))
    p.fillRect(rect, g)
    r1 = QRadialGradient(QPointF(rect.right(), rect.top()), 620)
    r1.setColorAt(0, _c(t.glow_a, .25))
    r1.setColorAt(1, _c(t.glow_a, 0))
    p.fillRect(rect, r1)
    r2 = QRadialGradient(QPointF(rect.left(), rect.bottom()), 720)
    r2.setColorAt(0, _c(t.glow_b, .20))
    r2.setColorAt(1, _c(t.glow_b, 0))
    p.fillRect(rect, r2)


def paint_glass_card(p: QPainter, rect: QRectF, t: Theme | None = None, radius: float = 18.0) -> None:
    t = t or _current
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(t.q("panel"))
    p.drawRoundedRect(rect, radius, radius)
    hl = QLinearGradient(rect.topLeft(), rect.center())
    hl.setColorAt(0, t.q("glass_highlight"))
    hl.setColorAt(1, _c(W, 0))
    p.setBrush(hl)
    p.drawRoundedRect(rect, radius, radius)
    pen = p.pen()
    pen.setColor(t.q("glass_stroke"))
    pen.setWidthF(0.8)
    pen.setStyle(Qt.SolidLine)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(rect.adjusted(0.4, 0.4, -0.4, -0.4), radius, radius)
    p.restore()


def stylesheet(t: Theme | None = None) -> str:
    t = t or _current
    panel, panel2, stroke = rgba(t.q("panel")), rgba(t.q("panel2")), rgba(t.q("glass_stroke"))
    acc = t.accent
    acc25 = QColor(acc)
    acc25.setAlphaF(0.25)
    acc45 = QColor(acc)
    acc45.setAlphaF(0.45)
    return f"""
    QWidget {{ color: {t.text}; font-family: "Segoe UI", "Inter", sans-serif; font-size: 10pt; }}
    QMainWindow, QDialog {{ background: {t.bg_c}; }}
    QToolTip {{ background: {t.bg_b}; color: {t.text}; border: 1px solid {stroke}; padding: 4px; }}
    QLabel[dim="true"] {{ color: {t.dim}; }}
    QLabel[title="true"] {{ font-size: 12pt; font-weight: 600; }}
    QPushButton, QToolButton {{
        background: {panel2}; border: 1px solid {stroke}; border-radius: 7px; padding: 4px 10px; color: {t.text};
    }}
    QPushButton:hover, QToolButton:hover {{ background: {rgba(acc25)}; }}
    QPushButton:checked, QToolButton:checked {{ background: {rgba(acc45)}; border-color: {t.focus}; }}
    QPushButton:disabled, QToolButton:disabled {{ color: {t.dim}; }}
    QPushButton[accent="true"] {{ background: {t.focus}; color: {t.bg_c}; font-weight: 600; }}
    QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
        background: rgba(0,0,0,0.28); border: 1px solid {stroke}; border-radius: 6px; padding: 3px 6px;
        selection-background-color: {t.focus}; selection-color: {t.bg_c};
    }}
    QComboBox QAbstractItemView {{ background: {t.bg_b}; border: 1px solid {stroke}; selection-background-color: {rgba(acc45)}; }}
    QMenu {{ background: {t.bg_b}; border: 1px solid {stroke}; padding: 4px; }}
    QMenu::item {{ padding: 5px 18px; border-radius: 5px; }}
    QMenu::item:selected {{ background: {rgba(acc45)}; }}
    QMenu::separator {{ height: 1px; background: {stroke}; margin: 4px 8px; }}
    QMenuBar {{ background: transparent; }}
    QMenuBar::item:selected {{ background: {rgba(acc25)}; border-radius: 4px; }}
    QTabWidget::pane {{ border: none; }}
    QTabBar::tab {{ background: transparent; padding: 6px 12px; border-radius: 7px; color: {t.dim}; }}
    QTabBar::tab:selected {{ background: {rgba(acc25)}; color: {t.text}; }}
    QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}
    QScrollBar:vertical, QScrollBar:horizontal {{ background: transparent; width: 10px; height: 10px; }}
    QScrollBar::handle {{ background: {panel2}; border-radius: 5px; min-height: 24px; min-width: 24px; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
    QSlider::groove:horizontal {{ height: 4px; background: rgba(255,255,255,0.12); border-radius: 2px; }}
    QSlider::sub-page:horizontal {{ background: {t.focus}; border-radius: 2px; }}
    QSlider::handle:horizontal {{ background: {t.text}; width: 12px; margin: -5px 0; border-radius: 6px; }}
    QSlider::groove:vertical {{ width: 4px; background: rgba(255,255,255,0.12); border-radius: 2px; }}
    QSlider::add-page:vertical {{ background: {t.focus}; border-radius: 2px; }}
    QSlider::handle:vertical {{ background: {t.text}; height: 12px; margin: 0 -5px; border-radius: 6px; }}
    QListWidget, QTreeWidget, QTableWidget {{ background: rgba(0,0,0,0.18); border: 1px solid {stroke}; border-radius: 8px; }}
    QListWidget::item:selected, QTreeWidget::item:selected {{ background: {rgba(acc45)}; }}
    QHeaderView::section {{ background: {panel2}; border: none; padding: 4px; }}
    QCheckBox::indicator, QRadioButton::indicator {{ width: 14px; height: 14px; }}
    QProgressBar {{ background: rgba(0,0,0,0.3); border: 1px solid {stroke}; border-radius: 5px; text-align: center; height: 12px; }}
    QProgressBar::chunk {{ background: {t.focus}; border-radius: 4px; }}
    QSplitter::handle {{ background: transparent; }}
    QGroupBox {{ border: 1px solid {stroke}; border-radius: 10px; margin-top: 14px; padding-top: 6px; }}
    QGroupBox::title {{ subcontrol-origin: margin; left: 10px; color: {t.dim}; }}
    QStatusBar {{ background: transparent; }}
    """
