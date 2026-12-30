"""Automation editor (port of Views/AutomationEditor.swift).

Global tempo automation on top, then the selected track's parameter lanes.
Each envelope is an `EnvelopeCanvas` (custom painted) with breakpoint editing:
press within 10 px targets a point, drag ≥4 px moves it (sorted on release),
click selects, click on empty space adds, right-click deletes.
"""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QDoubleValidator, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu, QScrollArea, QVBoxLayout,
                               QWidget)

from ..core.automation import DEVICE_ON_PARAM, AutomationLane, ParamInfo
from ..core.model import Track
from . import theme
from .editor_widgets import (PanelFrame, ToggleSwitch, col, dim_label, font, menu_button, playhead_timer,
                             small_button, title_label, tq, label)

INSET = 8.0
TEMPO_LO, TEMPO_HI = 40.0, 220.0


class EnvelopeCanvas(QWidget):
    """Generic breakpoint editor over the whole project length.

    `frac_of(pt)` maps a point to 0…1 (bottom…top); `make(beat, frac)` adds;
    `move(pt, beat, frac, sort)` edits; `delete(pt)` removes.
    """

    def __init__(self, state, height: int, points: Callable[[], list], frac_of: Callable, make: Callable,
                 move: Callable, delete: Callable, flat_frac: Callable[[], float] | None = None,
                 context: Callable | None = None, binary: bool = False, legend: tuple[str, str] | None = None,
                 color: str | None = None, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self.setFixedHeight(height)
        self.setMinimumWidth(300)
        self.points, self.frac_of, self.make, self.move, self.delete = points, frac_of, make, move, delete
        self.flat_frac = flat_frac
        self.context = context
        self.binary = binary
        self.legend = legend
        self.color = color
        self.enabled_look = True
        self.selected = None
        self._target = None
        self._press: QPointF | None = None
        self._dragging = False
        self.setCursor(Qt.CrossCursor)

    # geometry
    def length(self) -> float:
        return max(1.0, self.state.project.length_beats)

    def inner(self) -> QRectF:
        return QRectF(self.rect()).adjusted(INSET, 6, -INSET, -6)

    def x_for(self, beat: float) -> float:
        r = self.inner()
        return r.left() + beat / self.length() * r.width()

    def y_for(self, frac: float) -> float:
        r = self.inner()
        return r.bottom() - max(0.0, min(1.0, frac)) * r.height()

    def beat_frac_at(self, pos: QPointF) -> tuple[float, float]:
        r = self.inner()
        beat = (pos.x() - r.left()) / max(1.0, r.width()) * self.length()
        frac = (r.bottom() - pos.y()) / max(1.0, r.height())
        beat = max(0.0, min(self.length(), beat))
        frac = max(0.0, min(1.0, frac))
        if self.binary:
            frac = 1.0 if frac >= 0.5 else 0.0
        return beat, frac

    def point_near(self, pos: QPointF):
        best, bd = None, 10.0
        for pt in self.points():
            d = ((self.x_for(pt.beat) - pos.x()) ** 2 + (self.y_for(self.frac_of(pt)) - pos.y()) ** 2) ** 0.5
            if d <= bd:
                best, bd = pt, d
        return best

    # painting
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.enabled_look:
            p.setOpacity(0.55)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor(255, 255, 255, 26), 1))
        p.setBrush(QColor(0, 0, 0, 40))
        p.drawRoundedRect(r, 6, 6)
        inner = self.inner()
        proj = self.state.project
        bpb = max(1, proj.beats_per_bar)
        bars = int(self.length() // bpb)
        every = max(1, int(bars / max(1, inner.width() / 28)))
        p.setPen(QPen(QColor(255, 255, 255, 26), 1))
        for b in range(0, bars + 1, every):
            x = self.x_for(b * bpb)
            p.drawLine(QPointF(x, inner.top()), QPointF(x, inner.bottom()))
        for f in (0.25, 0.5, 0.75):
            y = self.y_for(f)
            p.setPen(QPen(QColor(255, 255, 255, 14), 1, Qt.DashLine))
            p.drawLine(QPointF(inner.left(), y), QPointF(inner.right(), y))
        if self.context:
            p.save()
            p.setClipRect(inner)
            self.context(p, self)
            p.restore()
        accent = col(self.color) if self.color else tq("focus")
        pts = sorted(self.points(), key=lambda q: q.beat)
        path = QPainterPath()
        if pts:
            y0 = self.y_for(self.frac_of(pts[0]))
            path.moveTo(inner.left(), y0)
            prev_y = y0
            for pt in pts:
                x, y = self.x_for(pt.beat), self.y_for(self.frac_of(pt))
                if self.binary:
                    path.lineTo(x, prev_y)
                path.lineTo(x, y)
                prev_y = y
            path.lineTo(inner.right(), prev_y)
        elif self.flat_frac is not None:
            y = self.y_for(self.flat_frac())
            path.moveTo(inner.left(), y)
            path.lineTo(inner.right(), y)
        if not path.isEmpty():
            fill = QPainterPath(path)
            fill.lineTo(inner.right(), inner.bottom())
            fill.lineTo(inner.left(), inner.bottom())
            fill.closeSubpath()
            fc = QColor(accent)
            fc.setAlphaF(0.12)
            p.fillPath(fill, fc)
            pen = QPen(accent, 2)
            if not pts:
                pen.setStyle(Qt.DashLine)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
        for pt in pts:
            c = QPointF(self.x_for(pt.beat), self.y_for(self.frac_of(pt)))
            if pt is self.selected:
                p.setPen(QPen(accent, 2))
                p.setBrush(QColor("white"))
                p.drawEllipse(c, 5.5, 5.5)
            else:
                p.setPen(QPen(QColor(0, 0, 0, 120), 1))
                p.setBrush(accent)
                p.drawEllipse(c, 4, 4)
        if self.legend:
            p.setPen(tq("dim"))
            p.setFont(font(6.5, True))
            p.drawText(QRectF(inner.left() + 3, inner.top(), 40, 12), Qt.AlignLeft | Qt.AlignTop, self.legend[0])
            p.drawText(QRectF(inner.left() + 3, inner.bottom() - 12, 40, 12), Qt.AlignLeft | Qt.AlignBottom,
                       self.legend[1])
        beat = self.state.transport_beat
        if 0 <= beat <= self.length():
            x = self.x_for(beat)
            p.setPen(QPen(tq("record", .9), 1.5))
            p.drawLine(QPointF(x, inner.top() - 4), QPointF(x, inner.bottom() + 4))

    # mouse
    def mousePressEvent(self, e):
        pos = e.position()
        target = self.point_near(pos)
        if e.button() == Qt.RightButton:
            if target is not None:
                m = QMenu(self)
                m.addAction("Delete Point", lambda: self._delete(target))
                m.exec(e.globalPosition().toPoint())
            return
        if e.button() != Qt.LeftButton:
            return
        self._target = target
        self._press = pos
        self._dragging = False

    def _delete(self, pt):
        if self.selected is pt:
            self.selected = None
        self.delete(pt)
        self.update()

    def mouseMoveEvent(self, e):
        if self._press is None or self._target is None:
            return
        if not self._dragging and (e.position() - self._press).manhattanLength() < 4:
            return
        self._dragging = True
        self.selected = self._target
        beat, frac = self.beat_frac_at(e.position())
        self.move(self._target, beat, frac, False)
        self.update()

    def mouseReleaseEvent(self, e):
        if self._press is None:
            return
        if self._dragging and self._target is not None:
            beat, frac = self.beat_frac_at(e.position())
            self.move(self._target, beat, frac, True)
        elif self._target is not None:
            self.selected = self._target
        else:
            beat, frac = self.beat_frac_at(self._press)
            self.selected = self.make(beat, frac)
        self._press = None
        self._target = None
        self._dragging = False
        self.update()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Delete, Qt.Key_Backspace) and self.selected is not None:
            self._delete(self.selected)
            return
        super().keyPressEvent(e)


def _lane_context(track: Track):
    """Faint arrangement context (clip rects / note bars) behind a lane."""
    def paint(p: QPainter, canvas: EnvelopeCanvas):
        inner = canvas.inner()
        h = inner.height()
        tempo = canvas.state.project.tempo
        p.setOpacity(p.opacity() * 0.48)
        for c in track.clips:
            x0, x1 = canvas.x_for(c.start_beat), canvas.x_for(c.end_beat)
            r = QRectF(x0, inner.top() + h * 0.07, max(2.0, x1 - x0), h * 0.86)
            p.setPen(QPen(QColor(255, 255, 255, 60), 1))
            p.setBrush(col(track.color, .20))
            p.drawRoundedRect(r, 4, 4)
            if c.notes and r.width() > 6:
                lo = min(n.pitch for n in c.notes) - 1
                hi = max(n.pitch for n in c.notes) + 1
                span = max(1, hi - lo)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 97))
                scale = (x1 - x0) / max(1e-6, c.length_beats)
                for n in c.notes[:400]:
                    if n.start >= c.length_beats:
                        continue
                    nx = x0 + n.start * scale
                    ny = r.bottom() - (n.pitch - lo) / span * r.height()
                    p.drawRect(QRectF(nx, ny - 1.5, max(1.0, n.length * scale), 3))
        for c in track.audio_clips:
            ln = c.arrangement_length_beats(tempo)
            x0, x1 = canvas.x_for(c.start_beat), canvas.x_for(c.start_beat + ln)
            r = QRectF(x0, inner.top() + h * 0.07, max(2.0, x1 - x0), h * 0.86)
            p.setPen(QPen(QColor(255, 255, 255, 60), 1))
            p.setBrush(QColor(255, 255, 255, 26))
            p.drawRoundedRect(r, 4, 4)
            buckets = max(8, min(512, int(r.width() / 2)))
            pk = c.peaks(buckets)
            p.setPen(QPen(QColor(255, 255, 255, 90), 1))
            mid = r.center().y()
            for i in range(buckets):
                a = max(abs(float(pk[i, 0])), abs(float(pk[i, 1])))
                x = r.left() + (i + 0.5) * r.width() / buckets
                p.drawLine(QPointF(x, mid - a * r.height() * 0.45), QPointF(x, mid + a * r.height() * 0.45))
    return paint


class TempoCard(PanelFrame):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent, radius=10)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)
        top = QHBoxLayout()
        top.addWidget(title_label("Global Automation", 10.5))
        top.addStretch(1)
        self.toggle = ToggleSwitch("Tempo", state.project.tempo_automation_enabled)
        self.toggle.toggled.connect(state.set_tempo_automation)
        top.addWidget(self.toggle)
        top.addWidget(small_button("⌫", "Clear tempo points", state.clear_tempo_points))
        top.addWidget(small_button("＋", "Seed start/end tempo points", state.seed_tempo_points))
        lay.addLayout(top)
        lay.addWidget(dim_label("Automates whole-project values. Tempo changes affect the transport globally and "
                                "re-warp audio clips when edited.", 7.5))
        self.label = label("Project Tempo", 8.5, True)
        lay.addWidget(self.label)
        span = TEMPO_HI - TEMPO_LO
        self.canvas = EnvelopeCanvas(
            state, 96,
            points=lambda: state.project.tempo_points,
            frac_of=lambda tp: (tp.bpm - TEMPO_LO) / span,
            make=lambda beat, f: state.add_tempo_point(beat, TEMPO_LO + f * span),
            move=lambda tp, beat, f, sort: state.move_tempo_point(tp, beat, TEMPO_LO + f * span, sort),
            delete=state.delete_tempo_point,
            flat_frac=lambda: (state.project.tempo - TEMPO_LO) / span,
            legend=("220", "40"), color=theme.current().play)
        lay.addWidget(self.canvas)
        row = QHBoxLayout()
        self.beat = QLineEdit()
        self.beat.setPlaceholderText("Beat")
        self.beat.setFixedWidth(62)
        self.beat.setValidator(QDoubleValidator(0, 100000, 3))
        self.bpm = QLineEdit()
        self.bpm.setPlaceholderText("BPM")
        self.bpm.setFixedWidth(62)
        self.bpm.setValidator(QDoubleValidator(20, 300, 2))
        row.addWidget(self.beat)
        row.addWidget(self.bpm)
        row.addWidget(small_button("Add point", None, self._add_point))
        row.addStretch(1)
        row.addWidget(dim_label("Tap the lane to add points; vertical position maps 40–220 BPM.", 7.5))
        lay.addLayout(row)
        self.sync()

    def _add_point(self):
        try:
            beat = float(self.beat.text().replace(",", "."))
            bpm = float(self.bpm.text().replace(",", "."))
        except ValueError:
            self.state.set_status("Enter a beat and a BPM value.")
            return
        self.state.add_tempo_point(beat, bpm)
        self.beat.clear()
        self.bpm.clear()

    def sync(self):
        on = self.state.project.tempo_automation_enabled
        self.toggle.set_checked_silent(on)
        self.opacity = 1.0 if on else 0.72
        self.canvas.enabled_look = on
        n = len(self.state.project.tempo_points)
        self.label.setText(f"Project Tempo · {self.state.project.tempo:.1f} BPM base · {n} point" + ("" if n == 1 else "s"))
        self.update()
        self.canvas.update()


class LaneCard(PanelFrame):
    def __init__(self, state, track: Track, lane: AutomationLane, parent: QWidget | None = None):
        super().__init__(parent, radius=10)
        self.state, self.track, self.lane = state, track, lane
        title, info = state.lane_title(track, lane)
        self.info: ParamInfo | None = info
        binary = lane.param_id == DEVICE_ON_PARAM
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 10)
        lay.setSpacing(6)
        top = QHBoxLayout()
        self.switch = ToggleSwitch("", lane.enabled)
        self.switch.setToolTip("Lane enabled")
        self.switch.toggled.connect(lambda on: state.set_lane_enabled(lane, on))
        top.addWidget(self.switch)
        t = label(title, 8.5, True)
        top.addWidget(t)
        if binary:
            top.addWidget(dim_label("0 = Off, 1 = On", 7.5))
        self.readout = dim_label("", 7.5)
        top.addWidget(self.readout)
        top.addStretch(1)
        top.addWidget(small_button("⌫", "Clear lane points", lambda: state.clear_lane(lane)))
        top.addWidget(small_button("🗑", "Remove lane", lambda: state.remove_automation_lane(track, lane)))
        lay.addLayout(top)

        def frac_of(pt):
            return pt.value if info is None else info.normalize(pt.value)

        def value_of(f):
            if binary:
                return 1.0 if f >= 0.5 else 0.0
            return f if info is None else info.denormalize(f)

        self.canvas = EnvelopeCanvas(
            state, 104, points=lambda: lane.points, frac_of=frac_of,
            make=lambda beat, f: state.add_automation_point(lane, beat, value_of(f)),
            move=lambda pt, beat, f, sort: state.move_automation_point(lane, pt, beat, value_of(f), sort),
            delete=lambda pt: state.delete_automation_point(lane, pt),
            context=_lane_context(track), binary=binary, color=track.color)
        lay.addWidget(self.canvas)
        self.sync()

    def sync(self):
        on = self.lane.enabled
        self.switch.set_checked_silent(on)
        self.opacity = 1.0 if on else 0.55
        self.canvas.enabled_look = on
        sel = self.canvas.selected
        if sel is not None and sel in self.lane.points:
            v = sel.value
            txt = self.info.format(v) if self.info else f"{v:.2f}"
            self.readout.setText(f"beat {sel.beat:.2f} · {txt}")
        else:
            self.readout.setText(f"{len(self.lane.points)} point" + ("" if len(self.lane.points) == 1 else "s"))
        self.update()
        self.canvas.update()


class AutomationView(QWidget):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self._sig = object()
        self.lane_cards: list[LaneCard] = []
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.host = QWidget()
        self.col = QVBoxLayout(self.host)
        self.col.setContentsMargins(12, 10, 12, 12)
        self.col.setSpacing(10)
        self.tempo = TempoCard(state)
        self.col.addWidget(self.tempo)
        head = QHBoxLayout()
        self.dot = QLabel()
        self.dot.setFixedSize(10, 10)
        head.addWidget(self.dot)
        self.track_title = title_label("Track Automation", 10.5)
        head.addWidget(self.track_title)
        head.addStretch(1)
        self.add_menu = QMenu(self)
        self.add_menu.aboutToShow.connect(self._fill_add_menu)
        self.add_btn = menu_button("＋ Add Lane ▾", self.add_menu)
        head.addWidget(self.add_btn)
        self.col.addLayout(head)
        self.hint = dim_label("", 7.5)
        self.hint.setWordWrap(True)
        self.col.addWidget(self.hint)
        self.lanes_box = QVBoxLayout()
        self.lanes_box.setSpacing(8)
        self.col.addLayout(self.lanes_box)
        self.col.addStretch(1)
        self.scroll.setWidget(self.host)
        outer.addWidget(self.scroll)
        for sig in (state.selection_changed, state.project_changed, state.content_changed, state.devices_changed):
            sig.connect(self.refresh)
        state.transport_changed.connect(self._transport)
        state.theme_changed.connect(lambda *_: self.refresh(force=True))
        self._timer = playhead_timer(self, state, self._repaint_canvases, fps=30)
        self.refresh()

    def _fill_add_menu(self):
        m = self.add_menu
        m.clear()
        t = self.state.selected_track
        if t is None:
            m.addAction("Select a track first").setEnabled(False)
            return
        nodes = self.state.automatable_nodes(t)
        if not nodes:
            m.addAction("No automatable parameters on this track").setEnabled(False)
            from ..app.base import Workspace
            m.addAction("Add a device first…", lambda: setattr(self.state, "workspace", Workspace.devices))
            return
        for node_id, title, params in nodes:
            sm = m.addMenu(title)
            for info in params:
                a = sm.addAction(info.name, lambda node_id=node_id, info=info: self.state.add_automation_lane(
                    t, node_id, info))
                a.setEnabled(t.find_lane(node_id, info.id) is None)

    def _signature(self):
        t = self.state.selected_track
        if t is None:
            return None
        return (t.id, t.name, t.color, tuple((l.id, l.node_id, l.param_id) for l in t.automation_lanes),
                tuple(d.id for d in t.devices))

    def refresh(self, force: bool = False):
        self.tempo.sync()
        sig = self._signature()
        if sig == self._sig and not force:
            for c in self.lane_cards:
                c.sync()
            return
        self._sig = sig
        while self.lanes_box.count():
            it = self.lanes_box.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self.lane_cards = []
        t = self.state.selected_track
        if t is None:
            self.dot.setStyleSheet("background: transparent;")
            self.track_title.setText("Track Automation")
            self.hint.setText("Select a track to edit clip/device automation. Global automation stays available above.")
            self.add_btn.setEnabled(False)
            return
        self.add_btn.setEnabled(True)
        self.dot.setStyleSheet(f"background: {t.color}; border-radius: 5px;")
        self.track_title.setText(f"{t.name} — Clip / Track Automation")
        if t.automation_lanes:
            self.hint.setText("Automation is drawn over the selected track’s Arrangement context, so breakpoints line "
                              "up with clips, waveform peaks, and MIDI notes instead of floating blind.")
        else:
            self.hint.setText("No automation yet. Add a lane, automate Device On/Off, or ask the AI Producer for "
                              "“brilliant automation”.")
        for lane in t.automation_lanes:
            c = LaneCard(self.state, t, lane)
            self.lanes_box.addWidget(c)
            self.lane_cards.append(c)

    def _transport(self):
        self.tempo.sync()
        self._repaint_canvases()

    def _repaint_canvases(self):
        self.tempo.canvas.update()
        for c in self.lane_cards:
            c.canvas.update()
