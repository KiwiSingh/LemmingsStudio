"""Studio inspector panel (port of StudioPanels.swift): export, stem splitter, freeze/bounce,
warp and tempo automation."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QHBoxLayout, QLineEdit, QProgressBar,
                               QVBoxLayout, QWidget)

from ..audio.export import ExportFormat, ExportOptions
from ..core.model import InstrumentKind, WarpMode
from . import theme as T
from .dialogs import BIT_DEPTHS, MP3_KBPS
from .shell_widgets import Divider, ElidedLabel, Tile, button, clear_layout, hbox, label, set_prop, ui_font, vbox


def _section(title: str, glyph: str) -> QWidget:
    return label(f"{glyph}  {title}", headline=True)


class ExportSection(QWidget):
    exportRequested = Signal(object, bool)  # (ExportOptions, stems)

    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(7)
        lay.addWidget(_section("Export", "⇪"))
        lay.addWidget(label("Offline render of the whole project (same engine as playback, +1s reverb tail).",
                            dim=True, pt=8, wrap=True))
        self.format = QComboBox()
        for f in ExportFormat:
            self.format.addItem(f.value, f)
        self.bits = QComboBox()
        for k, text in BIT_DEPTHS:
            self.bits.addItem(text, k)
        self.bits.setCurrentIndex(1)
        self.kbps = QComboBox()
        for k in MP3_KBPS:
            self.kbps.addItem(f"{k} kbps", k)
        self.kbps.setCurrentIndex(len(MP3_KBPS) - 1)
        lay.addLayout(hbox(self.format, self.bits, self.kbps, "stretch"))
        self.metronome = QCheckBox("Include metronome")
        self.metronome.setChecked(state.settings.bool("exportIncludesMetronome"))
        self.metronome.toggled.connect(lambda on: state.settings.set("exportIncludesMetronome", on))
        self.normalize = QCheckBox("Normalize")
        lay.addLayout(hbox(self.metronome, self.normalize, "stretch"))
        self.export_btn = button("Export…", lambda: self.exportRequested.emit(self.options(), False), accent=True,
                                 small=True)
        self.stems_btn = button("Export Stems…", lambda: self.exportRequested.emit(self.options(), True), small=True)
        self.cancel_btn = button("Cancel", state.cancel_export, small=True)
        lay.addLayout(hbox(self.export_btn, self.stems_btn, self.cancel_btn, "stretch"))
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        self.pct = label("", dim=True, pt=8)
        self.progress_row = QWidget()
        self.progress_row.setLayout(hbox(label("Export progress", dim=True, pt=8), self.progress, self.pct))
        lay.addWidget(self.progress_row)
        self.status = label("", dim=True, pt=8, wrap=True, selectable=True)
        lay.addWidget(self.status)
        self.clip_warn = label("⚠ Last export clipped. Lower the master/track faders or add limiting headroom before "
                               "sharing.", pt=8, wrap=True)
        self.clip_warn.setStyleSheet("color: #FF453A;")
        lay.addWidget(self.clip_warn)
        lay.addWidget(label("WAV/AIFF/FLAC encode natively. MP3/AAC need ffmpeg (or lame) on PATH.", dim=True,
                            pt=7.5, wrap=True))
        self.format.currentIndexChanged.connect(self._sync)
        state.export_changed.connect(self.refresh)
        self._sync()
        self.refresh()

    def _sync(self):
        lossy = ExportFormat(self.format.currentData()) in (ExportFormat.mp3, ExportFormat.aac)
        self.bits.setVisible(not lossy)
        self.kbps.setVisible(lossy)

    def options(self) -> ExportOptions:
        return ExportOptions(format=ExportFormat(self.format.currentData()), bit_depth=self.bits.currentData(),
                             mp3_kbps=int(self.kbps.currentData()), include_metronome=self.metronome.isChecked(),
                             normalize=self.normalize.isChecked())

    def refresh(self):
        s = self.state
        active = bool(s.export_active)
        self.export_btn.setEnabled(not active)
        self.stems_btn.setEnabled(not active)
        self.cancel_btn.setVisible(active)
        self.progress_row.setVisible(active or s.export_progress > 0)
        self.progress.setValue(int(s.export_progress * 1000))
        self.pct.setText(f"{int(round(s.export_progress * 100))}%")
        self.status.setText(s.export_status)
        self.clip_warn.setVisible(bool(s.export_did_clip))


class StemSection(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        from ..integrations.stems import StemBackend, StemModel
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(7)
        lay.addWidget(_section("Stem Splitter (Demucs)", "≋"))
        self.backend = QComboBox()
        for b in StemBackend:
            self.backend.addItem(b.short_label, b.value)
        cur = StemBackend.from_raw(state.settings.str("stemBackend"))
        self.backend.setCurrentIndex(list(StemBackend).index(cur))
        self.backend.activated.connect(lambda i: state.settings.set("stemBackend", self.backend.itemData(i)))
        self.model = QComboBox()
        for m in StemModel:
            self.model.addItem(m.label, m.value)
        lay.addLayout(hbox(label("Backend", dim=True, pt=8), self.backend, "stretch"))
        lay.addWidget(self.model)
        self.stem_host = QWidget()
        self.stem_row = QHBoxLayout(self.stem_host)
        self.stem_row.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.stem_host)
        self.merge = QCheckBox("Merge selected stems to one audio track")
        self.merge.setChecked(state.stem_merge_to_single_track)
        self.merge.toggled.connect(lambda on: setattr(state, "stem_merge_to_single_track", on))
        self.submix = QCheckBox("Create submix group for stem tracks")
        self.submix.setChecked(state.stem_create_submix_group)
        self.submix.toggled.connect(lambda on: setattr(state, "stem_create_submix_group", on))
        lay.addWidget(self.merge)
        lay.addWidget(self.submix)
        self.run_btn = button("Separate selected audio clip to new tracks…", self._run, small=True, accent=True)
        self.cancel_btn = button("Cancel", state.cancel_stem_split, small=True)
        lay.addLayout(hbox(self.run_btn, self.cancel_btn, "stretch"))
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        lay.addWidget(self.progress)
        self.status = label("", dim=True, pt=8, wrap=True, selectable=True)
        lay.addWidget(self.status)
        lay.addWidget(label("htdemucs_6s adds guitar + piano stems. Saxophone has no open-source SOTA model — closest "
                            "is the ‘other’ stem. Select an audio clip in Arrangement first; official Demucs needs "
                            "`pip install demucs`.", dim=True, pt=7.5, wrap=True))
        self.model.currentIndexChanged.connect(self._rebuild_stems)
        state.export_changed.connect(self.refresh)
        state.selection_changed.connect(self.refresh)
        self._rebuild_stems()
        self.refresh()

    def _rebuild_stems(self):
        from ..integrations.stems import StemModel
        clear_layout(self.stem_row)
        for stem in StemModel(self.model.currentData()).stems:
            cb = QCheckBox(stem.title())
            cb.setChecked(stem in self.state.selected_stem_outputs)
            cb.toggled.connect(lambda on, st=stem: self._toggle(st, on))
            self.stem_row.addWidget(cb)
        self.stem_row.addStretch(1)

    def _toggle(self, stem, on):
        outs = set(self.state.selected_stem_outputs)
        (outs.add if on else outs.discard)(stem)
        self.state.selected_stem_outputs = outs
        self.refresh()

    def _run(self):
        from ..integrations.stems import StemModel
        valid = set(StemModel(self.model.currentData()).stems)
        self.state.selected_stem_outputs = {s for s in self.state.selected_stem_outputs if s in valid}
        self.state.run_stem_split(None, self.model.currentData(), self.backend.currentData())

    def refresh(self):
        s = self.state
        running = bool(s.stem_running)
        self.run_btn.setEnabled(not running and s.selected_audio_clip is not None and bool(s.selected_stem_outputs))
        self.cancel_btn.setVisible(running)
        self.progress.setVisible(running or 0 < s.stem_progress < 1)
        self.progress.setValue(int(s.stem_progress * 1000))
        self.status.setText(s.stem_status or ("Selected clip: " + s.selected_audio_clip.display_name
                                              if s.selected_audio_clip is not None else
                                              "Select an audio clip in Arrangement first."))
        set_prop(self.status, "warn", s.stem_status.startswith("⚠"))


class FreezeSection(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(_section("Freeze / Bounce", "❄"))
        lay.addWidget(label("Render a track to audio to free CPU. Unfreeze to edit again. Bounce in place prints the "
                            "track to a new audio track.", dim=True, pt=8, wrap=True))
        self.rows = vbox(spacing=4)
        lay.addLayout(self.rows)
        state.project_changed.connect(self.refresh)
        state.export_changed.connect(self.refresh)
        state.selection_changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        s = self.state
        clear_layout(self.rows)
        for t in s.project.tracks:
            row = Tile(alpha=0.45 if t.id != s.selected_track_id else 0.9, radius=6)
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 3, 6, 3)
            ic = label("❄" if t.frozen else "○", pt=9)
            ic.setStyleSheet("color: #64D2FF;" if t.frozen else f"color: {T.current().dim};")
            rl.addWidget(ic)
            name = ElidedLabel(t.name, Qt.ElideRight)
            name.setFont(ui_font(8.5))
            rl.addWidget(name, 1)
            fb = button("Unfreeze" if t.frozen else "Freeze", lambda t=t: s.toggle_freeze(t), mini=True)
            fb.setEnabled(t.kind is not InstrumentKind.audio)
            bb = button("Bounce", lambda t=t: s.bounce_track_in_place(t), "Bounce in place", mini=True)
            bb.setEnabled(t.kind is not InstrumentKind.audio)
            rl.addWidget(fb)
            rl.addWidget(bb)
            self.rows.addWidget(row)


class WarpRow(Tile):
    def __init__(self, state, track, clip, parent=None):
        super().__init__(parent, alpha=0.45, radius=7)
        self.state = state
        self.clip = clip
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(4)
        name = ElidedLabel(f"{clip.display_name} · {track.name}", Qt.ElideRight)
        name.setFont(ui_font(8.5, QFont.DemiBold))
        lay.addWidget(name)
        self.enabled = QCheckBox("Warp")
        self.enabled.setChecked(clip.warp_enabled)
        self.enabled.toggled.connect(lambda on: state.set_warp(clip, enabled=on))
        self.mode = QComboBox()
        for m in WarpMode:
            self.mode.addItem(m.value, m)
        self.mode.setCurrentIndex(list(WarpMode).index(clip.warp_mode))
        self.mode.activated.connect(lambda i: state.set_warp(clip, mode=WarpMode(self.mode.itemData(i))))
        self.bpm = QLineEdit(f"{clip.original_tempo:.0f}")
        self.bpm.setFixedWidth(56)
        self.bpm.returnPressed.connect(self._apply)
        lay.addLayout(hbox(self.enabled, self.mode, "stretch"))
        row = hbox(label("Clip BPM", dim=True, pt=7.5), self.bpm, button("Apply", self._apply, mini=True))
        if clip.detected_tempo:
            row.addWidget(button(f"Detected {int(clip.detected_tempo)}",
                                 lambda: state.reset_clip_tempo_to_detected(clip), mini=True))
        row.addStretch(1)
        lay.addLayout(row)

    def _apply(self):
        try:
            v = float(self.bpm.text().replace(",", "."))
        except ValueError:
            return
        self.state.set_clip_tempo(self.clip, v, self.enabled.isChecked())


class WarpSection(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(_section("Warp (audio clips)", "⏱"))
        self.rows = vbox(spacing=5)
        lay.addLayout(self.rows)
        self._pending = False
        state.content_changed.connect(self.schedule)
        state.project_changed.connect(self.schedule)
        self.refresh()

    def schedule(self):
        if not self._pending:
            self._pending = True
            QTimer.singleShot(60, self.refresh)

    def refresh(self):
        self._pending = False
        if any(isinstance(w, QLineEdit) and w.hasFocus() for w in self.findChildren(QLineEdit)):
            return
        clear_layout(self.rows)
        clips = [(t, c) for t in self.state.project.tracks for c in t.audio_clips]
        if not clips:
            self.rows.addWidget(label("Record or import audio to warp it to the project tempo.", dim=True, pt=8))
        for t, c in clips[:40]:
            self.rows.addWidget(WarpRow(self.state, t, c))


class TempoSection(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(_section("Tempo Automation", "⌁"))
        self.enable = QCheckBox("Enable tempo curve")
        self.enable.toggled.connect(self._toggle)
        lay.addWidget(self.enable)
        self.beat = QDoubleSpinBox()
        self.beat.setRange(0, 100000)
        self.beat.setDecimals(2)
        self.beat.setPrefix("beat ")
        self.bpm = QDoubleSpinBox()
        self.bpm.setRange(20, 300)
        self.bpm.setDecimals(1)
        self.bpm.setSuffix(" BPM")
        self.bpm.setValue(state.project.tempo)
        lay.addLayout(hbox(self.beat, self.bpm, "stretch"))
        lay.addLayout(hbox(button("Add point", self._add, small=True),
                           button("Clear", state.clear_tempo_points, small=True), "stretch"))
        self.rows = vbox(spacing=3)
        lay.addLayout(self.rows)
        lay.addWidget(label("Add points to ramp/step the tempo across the song. Audio clips re-warp automatically.",
                            dim=True, pt=7.5, wrap=True))
        state.content_changed.connect(self.refresh)
        state.transport_changed.connect(self.refresh)
        self.refresh()

    def _toggle(self, on):
        if on and not self.state.project.tempo_points:
            self.state.seed_tempo_points()
        self.state.set_tempo_automation(on)

    def _add(self):
        self.state.add_tempo_point(self.beat.value(), self.bpm.value())

    def refresh(self):
        p = self.state.project
        self.enable.blockSignals(True)
        self.enable.setChecked(p.tempo_automation_enabled)
        self.enable.blockSignals(False)
        clear_layout(self.rows)
        for tp in p.tempo_points:
            row = Tile(alpha=0.45, radius=6)
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 2, 6, 2)
            rl.addWidget(label(f"beat {tp.beat:.2f} → {tp.bpm:.1f} BPM", pt=8.5, mono=True), 1)
            rl.addWidget(button("✕", lambda tp=tp: self.state.delete_tempo_point(tp), "Delete point", mini=True))
            self.rows.addWidget(row)


class StudioPanelView(QWidget):
    exportRequested = Signal(object, bool)

    def __init__(self, state, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 12)
        lay.setSpacing(14)
        self.export = ExportSection(state)
        self.export.exportRequested.connect(self.exportRequested.emit)
        for i, w in enumerate((self.export, StemSection(state), FreezeSection(state), WarpSection(state),
                               TempoSection(state))):
            if i:
                lay.addWidget(Divider())
            lay.addWidget(w)
        lay.addStretch(1)
