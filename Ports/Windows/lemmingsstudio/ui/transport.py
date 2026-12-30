"""Transport strip (port of ProTransportStrip / TempoTextField / CompactProjectKeySelector)."""
from __future__ import annotations

import math

from PySide6.QtCore import QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (QComboBox, QFrame, QHBoxLayout, QLineEdit, QMenu, QProgressBar, QToolButton,
                               QVBoxLayout, QWidget)

from ..app.base import GeneratorLaunchMode, InspectorTab
from ..audio.export import ExportFormat
from ..core.model import InstrumentKind
from ..core.theory import SHARP_NAMES, ScaleLibrary
from . import theme as T
from .shell_widgets import (Divider, GlassCard, GlyphButton, StatusPill, button, label, menu_button, tc, ui_font,
                            with_alpha)

GENERATORS = [("Bhangra Architect", InstrumentKind.bhangraArchitect), ("2C", InstrumentKind.guaracha2C),
              ("Bailaton", InstrumentKind.bailaton), ("Dubstep Wrangler", InstrumentKind.dubstepWrangler),
              ("LemmingBass", InstrumentKind.lemmingBass), ("Oscillatron", InstrumentKind.oscillatron),
              ("Drum Machine", InstrumentKind.drums), ("Sequencer", InstrumentKind.sequencer)]


def bar_beat_tick(beat: float, beats_per_bar: int) -> str:
    bpb = max(1, int(beats_per_bar))
    whole = max(0, int(math.floor(beat)))
    bar = whole // bpb + 1
    beat_in_bar = whole % bpb + 1
    tick = int(round((beat - math.floor(beat)) * 96))
    if tick >= 96:
        tick = 95
    return f"{bar:03d}.{beat_in_bar:02d}.{tick:02d}"


def beat_seconds(state, beat: float) -> float:
    proj = state.project
    tm = getattr(state.engine.transport, "tempo_map", None)
    if proj.tempo_automation_enabled and tm is not None:
        try:
            return max(0.0, tm.seconds_at_beat(beat))
        except Exception:
            pass
    return max(0.0, beat * 60.0 / max(1.0, proj.tempo))


def mmss(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60:02d}:{s % 60:02d}"


class TempoField(QLineEdit):
    """Commit-on-Return/focus-out BPM editor (TempoTextField.swift)."""

    def __init__(self, state, parent: QWidget | None = None, compact: bool = True):
        super().__init__(parent)
        self.state = state
        self.setFixedWidth(54 if compact else 68)
        self.setAlignment(Qt.AlignCenter)
        self.setFont(ui_font(10, QFont.DemiBold, mono=True))
        self.textEdited.connect(self.state.note_tempo_editor_draft)
        self.returnPressed.connect(self.commit)
        state.transport_changed.connect(lambda: self.sync(False))
        state.project_changed.connect(lambda: self.sync(False))
        state.content_changed.connect(lambda: self.sync(False))
        self.sync(True)

    def _tooltip(self):
        return ("Showing automated live BPM. Click/type to edit the base project BPM."
                if self.state.project.tempo_automation_enabled else
                "Type BPM and press Enter. Values are clamped from 20 to 300 BPM.")

    def sync(self, force: bool = False):
        if not force and self.hasFocus():
            return
        proj = self.state.project
        src = self.state.audible_tempo if proj.tempo_automation_enabled and not self.hasFocus() else proj.tempo
        txt = str(int(round(src)))
        if self.text() != txt:
            self.setText(txt)
        self.setToolTip(self._tooltip())
        self.update()

    def commit(self):
        cleaned = self.text().replace(",", ".").strip()
        self.state.note_tempo_editor_draft(None)
        try:
            v = float(cleaned)
            if not math.isfinite(v):
                raise ValueError
        except ValueError:
            self.sync(True)
            return
        if abs(max(20.0, min(300.0, v)) - self.state.project.tempo) > 1e-9:
            self.state.set_project_tempo(v)
        self.sync(True)

    def focusInEvent(self, e):
        self.sync(True)
        super().focusInEvent(e)
        QTimer.singleShot(0, self.selectAll)

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        self.commit()

    def paintEvent(self, e):
        super().paintEvent(e)
        if self.state.project.tempo_automation_enabled and not self.hasFocus():
            p = QPainter(self)
            p.setPen(QColor("#FF9F0A"))
            p.setFont(ui_font(5.5, QFont.Bold))
            p.drawText(QRectF(0, self.height() - 11, self.width() - 4, 10), Qt.AlignRight | Qt.AlignVCenter, "AUTO")


class FifthsPopover(QFrame):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        from .theory_panels import CircleOfFifthsView
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        self.card = GlassCard(self, radius=16)
        inner = QVBoxLayout(self.card)
        inner.setContentsMargins(4, 8, 4, 4)
        inner.addWidget(CircleOfFifthsView(state, self.card))
        lay.addWidget(self.card)
        self.resize(406, 471)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(T.current().bg_b))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(8, 8, -8, -8), 16, 16)


class KeySelector(QWidget):
    """Key Snap toggle + root + scale pickers + Fifths popover."""

    def __init__(self, state, parent: QWidget | None = None, root_width: int = 68, scale_width: int = 160):
        super().__init__(parent)
        self.state = state
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(5)
        self.snap = button("Key Snap", None, "Snap generated/edited MIDI notes to the project key", small=True,
                           checkable=True)
        self.snap.setFocusPolicy(Qt.NoFocus)
        self.snap.toggled.connect(lambda on: self.state.set_key_snap(on))
        lay.addWidget(self.snap)
        self.root = QComboBox()
        self.root.addItems(SHARP_NAMES)
        self.root.setFixedWidth(root_width)
        self.root.setToolTip("Project root note")
        self.root.activated.connect(lambda i: self.state.apply_project_key(i, self.state.project.scale))
        lay.addWidget(self.root)
        self.scale = QComboBox()
        for s in ScaleLibrary.all:
            self.scale.addItem(s.name)
        self.scale.setFixedWidth(scale_width)
        self.scale.setToolTip("Project scale")
        self.scale.activated.connect(
            lambda i: self.state.apply_project_key(self.state.project.key_root, ScaleLibrary.all[i]))
        lay.addWidget(self.scale)
        self.fifths = button("◎ Fifths", self._show_fifths, "Pick the project key from the Circle of Fifths",
                             small=True)
        self.fifths.setFocusPolicy(Qt.NoFocus)
        lay.addWidget(self.fifths)
        self._pop: FifthsPopover | None = None
        state.transport_changed.connect(self.refresh)
        state.project_changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        proj = self.state.project
        self.snap.blockSignals(True)
        self.snap.setChecked(proj.key_snap_enabled)
        self.snap.blockSignals(False)
        if self.root.currentIndex() != proj.key_root:
            self.root.setCurrentIndex(proj.key_root)
        names = [s.name for s in ScaleLibrary.all]
        idx = names.index(proj.scale.name) if proj.scale.name in names else 0
        if self.scale.currentIndex() != idx:
            self.scale.setCurrentIndex(idx)

    def _show_fifths(self):
        if self._pop is None:
            self._pop = FifthsPopover(self.state, self.window())
        g = self.fifths.mapToGlobal(QPoint(self.fifths.width() // 2, self.fifths.height() + 2))
        self._pop.move(g.x() - self._pop.width() // 2, g.y())
        self._pop.show()


class Readout(QWidget):
    def __init__(self, title: str, width: int, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedWidth(width)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.value = label("", pt=13.5, mono=True, weight=QFont.DemiBold)
        self.title = label(title, dim=True, pt=6.5, mono=True, weight=QFont.DemiBold)
        lay.addWidget(self.value)
        lay.addWidget(self.title)

    def set(self, v: str):
        if self.value.text() != v:
            self.value.setText(v)


class TransportStrip(GlassCard):
    """Top transport strip. Emits `exportRequested(format_value, stems)`."""

    exportRequested = Signal(str, bool)

    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent, radius=16)
        self.state = state
        self.setFixedHeight(52)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 7, 12, 7)
        lay.setSpacing(8)
        self._lay = lay

        # Logo
        self.logo = QWidget()
        ll = QHBoxLayout(self.logo)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(8)
        self.logo_bar = QFrame()
        self.logo_bar.setFixedSize(7, 18)
        ll.addWidget(self.logo_bar)
        col = QVBoxLayout()
        col.setSpacing(-1)
        col.addWidget(label("LemmingsStudio", pt=10.5, bold=True))
        self.logo_sub = label("", dim=True, pt=7, weight=QFont.Medium)
        col.addWidget(self.logo_sub)
        ll.addLayout(col)
        self.logo.setFixedWidth(158)
        lay.addWidget(self.logo)

        th = T.current()
        self.play_btn = GlyphButton("play", th.play, "Play / Pause (Space)")
        self.play_btn.clicked.connect(self.state.toggle_play)
        self.stop_btn = GlyphButton("stop", None, "Stop")
        self.stop_btn.clicked.connect(self.state.stop_transport)
        self.start_btn = GlyphButton("start", None, "Return to start")
        self.start_btn.clicked.connect(self.state.return_to_start)
        self.rec_btn = GlyphButton("record", th.record, "Record (R / F9)")
        self.rec_btn.clicked.connect(self.state.toggle_record)
        self.metro_btn = GlyphButton("metronome", None, "Metronome on/off (Ctrl+M)")
        self.metro_btn.clicked.connect(self.state.toggle_metronome)
        self.count_btn = GlyphButton("timer", None, "Click-in / count-in before recording")
        self.count_btn.clicked.connect(self._toggle_count_in)
        self.quant_btn = GlyphButton("quant", None, "Record quantization")
        self.quant_btn.clicked.connect(self.state.toggle_record_quantization)
        for b in (self.play_btn, self.stop_btn, self.start_btn, self.rec_btn, self.metro_btn, self.count_btn,
                  self.quant_btn):
            lay.addWidget(b)
        self.div1 = Divider(True, length=28)
        lay.addWidget(self.div1)

        self.position = Readout("POSITION", 102)
        self.time = Readout("TIME", 66)
        lay.addWidget(self.position)
        lay.addWidget(self.time)

        # BPM
        self.bpm_box = QWidget()
        bl = QHBoxLayout(self.bpm_box)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(5)
        bl.addWidget(label("BPM", dim=True, pt=7.5))
        self.tempo = TempoField(state)
        bl.addWidget(self.tempo)
        self.tap = button("Tap", self.state.tap_tempo, self.state.tap_tempo_status, small=True)
        self.tap.setFocusPolicy(Qt.NoFocus)
        bl.addWidget(self.tap)
        lay.addWidget(self.bpm_box)

        self.keys = KeySelector(state)
        lay.addWidget(self.keys)

        # Devices menu
        dm = QMenu(self)
        for title, kind in GENERATORS:
            sub = dm.addMenu(title)
            for text, mode in (("Create Arrangement MIDI Clip", GeneratorLaunchMode.midiClip),
                               ("Open Step Sequencer", GeneratorLaunchMode.stepSequence),
                               ("Load Device Only", GeneratorLaunchMode.deviceOnly)):
                sub.addAction(text, lambda k=kind, m=mode: self.state.launch_generator_device(k, m))
        self.devices_btn = menu_button("✦ Devices", dm, "Launch a generator device")
        lay.addWidget(self.devices_btn)

        em = QMenu(self)
        for fmt in ExportFormat:
            em.addAction(f"{fmt.value}…", lambda f=fmt: self.exportRequested.emit(f.value, False))
        em.addAction("Stems…", lambda: self.exportRequested.emit(ExportFormat.wav.value, True))
        em.addSeparator()
        em.addAction("Show Studio Export Panel", lambda: setattr(self.state, "inspector", InspectorTab.studio))
        self.export_btn = menu_button("⇪ Export", em, "Export WAV, AIFF, FLAC, MP3, AAC or stems")
        lay.addWidget(self.export_btn)

        # Progress area
        self.progress_box = QWidget()
        pl = QVBoxLayout(self.progress_box)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(2)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.progress.setFixedSize(96, 6)
        self.progress_label = label("", dim=True, pt=6.5, weight=QFont.DemiBold)
        pl.addWidget(self.progress)
        pl.addWidget(self.progress_label)
        lay.addWidget(self.progress_box)
        self.clip_warn = label("⚠ Clip", pt=8, bold=True)
        self.clip_warn.setStyleSheet("color: #FF453A;")
        lay.addWidget(self.clip_warn)

        # Theme menu
        tm = QMenu(self)
        for t in T.THEMES:
            tm.addAction(f"{t.emoji}  {t.name}", lambda n=t.name: self.state.set_theme(n))
        self.theme_btn = menu_button("", tm, "Switch Liquid Glass theme")
        lay.addWidget(self.theme_btn)

        lay.addStretch(1)

        self.pills_box = QWidget()
        pb = QHBoxLayout(self.pills_box)
        pb.setContentsMargins(0, 0, 0, 0)
        pb.setSpacing(5)
        self.cpu = StatusPill("CPU")
        self.sr = StatusPill("SR")
        self.midi = StatusPill("MIDI")
        self.mcp = StatusPill("MCP")
        for w in (self.cpu, self.sr, self.midi, self.mcp):
            pb.addWidget(w)
        lay.addWidget(self.pills_box)

        # Optional items hidden (in order) when the window is narrow
        self._collapsible = ["theme-text", self.keys.fifths, self.logo, self.pills_box, self.time, self.tap,
                             self.quant_btn, self.count_btn, self.theme_btn]
        self._theme_compact = False

        state.transport_changed.connect(self.refresh)
        state.recording_changed.connect(self.refresh)
        state.export_changed.connect(self.refresh_progress)
        state.theme_changed.connect(lambda _n: self.refresh_theme())
        state.midi_changed.connect(self.refresh_pills)
        state.splice_changed.connect(self.refresh_pills)
        self._clock = QTimer(self)
        self._clock.setInterval(33)
        self._clock.timeout.connect(self._tick)
        self._clock.start()
        self._slow = QTimer(self)
        self._slow.setInterval(500)
        self._slow.timeout.connect(self.refresh_pills)
        self._slow.start()
        self._phase = 0.0
        self.refresh_theme()
        self.refresh()
        self.refresh_progress()
        self.refresh_pills()

    # ------------------------------------------------------------------ updates

    def _toggle_count_in(self):
        self.state.toggle_count_in()
        self.state.set_status("Record count-in on" if self.state.count_in_enabled else "Record count-in off")

    def refresh_theme(self):
        th = T.current()
        self.logo_sub.setText(f"creative DAW · {th.emoji}")
        self.logo_bar.setStyleSheet(f"background: {th.play}; border-radius: 3px;")
        self.play_btn.tint = QColor(th.play)
        self.rec_btn.tint = QColor(th.record)
        self.theme_btn.setText(th.emoji if getattr(self, "_theme_compact", False) else f"{th.emoji}  {th.name}")
        self.theme_btn.setToolTip(f"Theme: {th.name} — switch Liquid Glass theme")
        self.refresh()

    def refresh(self):
        s = self.state
        th = T.current()
        self.play_btn.glyph = "pause" if s.is_playing else "play"
        self.rec_btn.filled = bool(s.is_recording)
        self.rec_btn.active = bool(s.is_recording or s.count_in_pending)
        self.metro_btn.tint = QColor("#FFD60A") if s.metronome_enabled else QColor(th.dim)
        self.metro_btn.active = s.metronome_enabled
        self.count_btn.tint = QColor("#FF9F0A") if s.count_in_enabled else QColor(th.dim)
        self.count_btn.active = s.count_in_enabled
        self.quant_btn.tint = QColor("#64D2FF") if s.record_quantization_enabled else QColor(th.dim)
        self.quant_btn.active = s.record_quantization_enabled
        self.tap.setToolTip(s.tap_tempo_status)
        for b in (self.play_btn, self.rec_btn, self.metro_btn, self.count_btn, self.quant_btn):
            b.update()

    def refresh_progress(self):
        s = self.state
        if s.export_active:
            self.progress_box.show()
            self.progress.setValue(int(s.export_progress * 1000))
            self.progress_label.setText(f"Export {int(round(s.export_progress * 100))}%")
            self.clip_warn.hide()
        elif 0 < s.stem_progress < 1:
            self.progress_box.show()
            self.progress.setValue(int(s.stem_progress * 1000))
            self.progress_label.setText(f"Stems {int(round(s.stem_progress * 100))}%")
            self.clip_warn.hide()
        else:
            self.progress_box.hide()
            self.clip_warn.setVisible(bool(s.export_did_clip))
            self.clip_warn.setToolTip(s.export_status)

    def refresh_pills(self):
        s = self.state
        load = float(getattr(s.engine, "cpu_load", 0.0) or 0.0)
        pct = load * 100 if load <= 1.5 else load
        self.cpu.set_value(f"{min(99, pct):.0f}%", QColor("#FF9F0A") if pct > 75 else None)
        sr = float(getattr(s.engine, "sample_rate", 48000.0) or 48000.0)
        self.sr.set_value(f"{sr / 1000:g}k")
        enabled = s.settings.bool("midiInputEnabled")
        n = len(getattr(s, "midi_source_names", []) or [])
        self.midi.set_value(("off" if not enabled else str(n)),
                            QColor(T.current().play) if enabled and n else None)
        self.mcp.set_value("on" if getattr(s, "splice_tools", None) else "off",
                           QColor(T.current().play) if getattr(s, "splice_tools", None) else None)
        self.midi.setToolTip("\n".join(getattr(s, "midi_source_names", []) or ["No MIDI inputs"]))

    def _tick(self):
        if not self.isVisible():
            return
        s = self.state
        beat = s.transport_beat
        self.position.set(bar_beat_tick(beat, s.project.beats_per_bar))
        self.time.set(mmss(beat_seconds(s, beat)))
        if s.project.tempo_automation_enabled and s.is_playing and not self.tempo.hasFocus():
            self.tempo.sync(False)
        if s.count_in_pending:
            self._phase += 0.033 * 2 * math.pi * 1.6
            self.rec_btn.pulse = 0.55 + 0.45 * (0.5 + 0.5 * math.sin(self._phase))
            self.rec_btn.update()
        elif self.rec_btn.pulse != 1.0:
            self.rec_btn.pulse = 1.0
            self.refresh()

    # ------------------------------------------------------------------ responsive layout

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fit()

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(0, self._fit)

    def _fit(self):
        self._theme_compact = False
        for w in self._collapsible:
            if w == "theme-text":
                continue
            w.setVisible(True)
        self.refresh_theme()
        self.refresh_progress()
        avail = self.width()
        for w in self._collapsible:
            self._lay.invalidate()
            if self._lay.sizeHint().width() <= avail:
                break
            if w == "theme-text":
                self._theme_compact = True
                self.refresh_theme()
            else:
                w.setVisible(False)
