"""Circle of fifths + generative chords (port of CircleOfFifthsView / ChordGeneratorView in Panels.swift)."""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QPainter, QPen
from PySide6.QtWidgets import QCheckBox, QComboBox, QHBoxLayout, QVBoxLayout, QWidget

from ..core.theory import SHARP_NAMES, ChordGenerator, CircleOfFifths, ScaleLibrary
from . import theme as T
from .shell_widgets import FlowLayout, button, clear_layout, label, tc, ui_font, with_alpha


class CircleOfFifthsWheel(QWidget):
    """Painted wheel: majors on the outer ring, relative minors inside. Click sets the project key."""

    keyPicked = Signal(int, bool)  # (root pc, is_major)

    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self.setMinimumSize(240, 240)
        self.setMouseTracking(True)
        self._hover: tuple[int, bool] | None = None

    def _geometry(self):
        size = min(self.width(), self.height())
        c = QPointF(self.width() / 2, self.height() / 2)
        return size, c

    def _buttons(self):
        size, c = self._geometry()
        out = []
        for i, pc in enumerate(CircleOfFifths.order):
            a = i / 12 * 2 * math.pi - math.pi / 2
            rmaj, rmin = size * 0.40, size * 0.24
            d_maj = max(28.0, size * 0.105)
            d_min = max(22.0, size * 0.083)
            out.append((pc, True, QPointF(c.x() + rmaj * math.cos(a), c.y() + rmaj * math.sin(a)), d_maj))
            m = CircleOfFifths.relative_minor(pc)
            out.append((m, False, QPointF(c.x() + rmin * math.cos(a), c.y() + rmin * math.sin(a)), d_min))
        return out

    def _hit(self, pos: QPointF):
        for pc, major, pt, d in self._buttons():
            if (pos.x() - pt.x()) ** 2 + (pos.y() - pt.y()) ** 2 <= (d / 2) ** 2:
                return pc, major
        return None

    def mouseMoveEvent(self, e):
        h = self._hit(e.position())
        if h != self._hover:
            self._hover = h
            self.setCursor(Qt.PointingHandCursor if h else Qt.ArrowCursor)
            self.update()

    def leaveEvent(self, e):
        self._hover = None
        self.update()

    def mousePressEvent(self, e):
        h = self._hit(e.position())
        if h is not None and e.button() == Qt.LeftButton:
            pc, major = h
            self.state.apply_project_key(pc, ScaleLibrary.major if major else ScaleLibrary.naturalMinor)
            self.keyPicked.emit(pc, major)
            self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        th = T.current()
        size, c = self._geometry()
        p.setPen(QPen(tc("glass_stroke", 0.9), 1))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(c, size * 0.46, size * 0.46)
        p.setPen(QPen(tc("glass_stroke", 0.45), 1, Qt.DashLine))
        p.drawEllipse(c, size * 0.32, size * 0.32)
        proj = self.state.project
        for pc, major, pt, d in self._buttons():
            current = proj.key_root == pc and (
                proj.scale.name == (ScaleLibrary.major.name if major else ScaleLibrary.naturalMinor.name))
            hover = self._hover == (pc, major)
            if current:
                fill = th.accent
            elif hover:
                fill = with_alpha(th.accent, 0.35)
            else:
                fill = with_alpha(th.text, 0.10 if major else 0.07)
            p.setPen(QPen(with_alpha(th.accent, 0.9), 1.2) if current else Qt.NoPen)
            p.setBrush(fill)
            p.drawEllipse(pt, d / 2, d / 2)
            p.setPen(th.bg_c if current else th.text)
            p.setFont(ui_font(10.5 if major else 8.5, QFont.Bold if current else QFont.Normal))
            p.drawText(QRectF(pt.x() - d / 2, pt.y() - d / 2, d, d), Qt.AlignCenter,
                       SHARP_NAMES[pc] + ("" if major else "m"))


class CircleOfFifthsView(QWidget):
    def __init__(self, state, parent: QWidget | None = None, show_title: bool = True):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 4, 10, 10)
        lay.setSpacing(10)
        if show_title:
            lay.addWidget(label("Circle of Fifths", headline=True))
        self.key_label = label("", dim=True, pt=9)
        lay.addWidget(self.key_label)
        self.wheel = CircleOfFifthsWheel(state, self)
        self.wheel.setMinimumHeight(280)
        lay.addWidget(self.wheel, 1)
        self.sig = label("", dim=True, pt=9)
        self.sig.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.sig)
        pills = QHBoxLayout()
        pills.setSpacing(22)
        pills.addStretch(1)
        self._pills = {}
        for key in ("V", "IV", "rel."):
            col = QVBoxLayout()
            col.setSpacing(1)
            t = label(key, dim=True, pt=8)
            t.setAlignment(Qt.AlignCenter)
            v = label("", pt=11, weight=QFont.DemiBold)
            v.setAlignment(Qt.AlignCenter)
            col.addWidget(t)
            col.addWidget(v)
            pills.addLayout(col)
            self._pills[key] = v
        pills.addStretch(1)
        lay.addLayout(pills)
        state.transport_changed.connect(self.refresh)
        state.project_changed.connect(self.refresh)
        state.theme_changed.connect(lambda _n: self.refresh())
        self.refresh()

    def refresh(self):
        proj = self.state.project
        root = proj.key_root
        self.key_label.setText(f"Project key: {proj.key.display_name}" +
                               ("  ·  ≈12-TET" if proj.scale.approximate else ""))
        s = CircleOfFifths.key_signature(root)
        self.sig.setText("No sharps/flats" if s == 0 else
                         f"{s} sharp{'s' if s > 1 else ''}" if s > 0 else f"{-s} flat{'s' if -s > 1 else ''}")
        self._pills["V"].setText(SHARP_NAMES[CircleOfFifths.dominant(root)])
        self._pills["IV"].setText(SHARP_NAMES[CircleOfFifths.subdominant(root)])
        self._pills["rel."].setText(SHARP_NAMES[CircleOfFifths.relative_minor(root)] + "m")
        self.wheel.update()


class ChordGeneratorView(QWidget):
    """Diatonic chords + progression templates; chips audition on the selected track,
    'Insert as clip' writes the progression into a new MIDI clip."""

    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 4, 10, 12)
        lay.setSpacing(10)
        lay.addWidget(label("Generative Chords", headline=True))
        self.key_label = label("", dim=True, pt=9)
        lay.addWidget(self.key_label)
        self.sevenths = QCheckBox("Use 7th chords")
        self.sevenths.toggled.connect(lambda _on: self.refresh())
        lay.addWidget(self.sevenths)
        lay.addWidget(label("Diatonic chords", caption=True))
        self.diatonic_host = QWidget()
        self.diatonic = FlowLayout(self.diatonic_host)
        lay.addWidget(self.diatonic_host)
        lay.addWidget(label("Progression", caption=True))
        self.template = QComboBox()
        for name, _deg in ChordGenerator.progression_templates:
            self.template.addItem(name)
        self.template.currentIndexChanged.connect(lambda _i: self.refresh())
        lay.addWidget(self.template)
        self.prog_host = QWidget()
        self.prog = FlowLayout(self.prog_host)
        lay.addWidget(self.prog_host)
        self.insert_btn = button("Insert as clip", self._insert,
                                 tip="Write the progression into a new MIDI clip on the selected track")
        lay.addWidget(self.insert_btn)
        self.status = label("", dim=True, pt=8, wrap=True)
        lay.addWidget(self.status)
        lay.addStretch(1)
        state.transport_changed.connect(self.refresh)
        state.project_changed.connect(self.refresh)
        self.refresh()

    def _chords(self):
        key = self.state.project.key
        sev = self.sevenths.isChecked()
        diat = ChordGenerator.diatonic_chords(key, sev)
        tpl = ChordGenerator.progression_templates[max(0, self.template.currentIndex())][1]
        return diat, ChordGenerator.progression(key, tpl, sev)

    def refresh(self):
        self.key_label.setText(self.state.project.key.display_name)
        diat, prog = self._chords()
        for flow, chords in ((self.diatonic, diat), (self.prog, prog)):
            clear_layout(flow)
            for ch in chords:
                b = button(ch.symbol, lambda ch=ch: self._play(ch), small=True)
                b.setMinimumWidth(52)
                flow.addWidget(b)
        self.diatonic_host.updateGeometry()
        self.prog_host.updateGeometry()

    def _play(self, chord):
        track = self.state.selected_track
        if track is None:
            self.status.setText("Select an instrument track to audition chords.")
            return
        for n in chord.midi_notes(4):
            self.state.preview_note(track, self.state.project.snap(n), 0.8, 0.8)

    def _insert(self):
        _diat, prog = self._chords()
        clip = self.state.insert_chord_progression(prog)
        self.status.setText(f"Inserted ‘{clip.name}’ ({len(prog)} chords)" if clip is not None else
                            "Select an instrument track first.")
