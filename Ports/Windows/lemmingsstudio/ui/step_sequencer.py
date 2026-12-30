"""Step sequencer (port of Views/StepSequencer.swift).

The grid (lane labels, per-lane octave/pan/volume controls, step header and
cells) is one custom-painted widget inside a QScrollArea.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QFileDialog, QHBoxLayout, QMenu, QScrollArea, QStackedLayout,
                               QVBoxLayout, QWidget)

from ..app.devices import PLUGIN_PREFIX, SAMPLE_PREFIX, SPLICE_PREFIX
from ..core.model import DrumGenre, DrumVoiceID, InstrumentKind, PluginRole, SequencerLayer, SequencerLayerSource, Track
from ..core.theory import midi_name
from ..dsp.instruments import BHANGRA_GROOVES
from .editor_widgets import (EmptyState, ToggleSwitch, col, dim_label, elide, font, menu_button, mime_files,
                             mime_is_supported, mime_text, playhead_timer, small_button, title_label, tq, vline)

PAD = 12
LABEL_W = 100
CTRL_W = 108          # octave 40 + 4 + pan 30 + 4 + vol 30
LEFT_W = LABEL_W + 6 + CTRL_W
CELL_W, CELL_H, GAP = 26, 22, 3
HEAD_H = 14
BHANGRA_KINDS = (InstrumentKind.indianPercussion, InstrumentKind.bhangraDhol, InstrumentKind.bhangraArchitect)
DRUM_KINDS = (InstrumentKind.drums, InstrumentKind.sequencer, InstrumentKind.guaracha2C, InstrumentKind.bailaton,
              InstrumentKind.dubstepWrangler)
KITS = [("Tech House Kit", DrumGenre.techHouse), ("Guaracha Kit", DrumGenre.guaracha),
        ("Bailaton / Dembow Kit", DrumGenre.dembow), ("EDM Kit", DrumGenre.edm), ("Lo-Fi Kit", DrumGenre.lofi),
        ("Breakbeat Kit", DrumGenre.breakbeat), ("Dubstep Wrangler Kit", DrumGenre.dubstep),
        ("Rock Kit", DrumGenre.rock), ("Orchestral Kit", DrumGenre.orchestral)]


@dataclass
class Row:
    label: str
    note: int
    layer: SequencerLayer | None


def rows_for(track: Track, project) -> list[Row]:
    """Mirror of StepSequencerView.rows(for:) in Swift."""
    def layer_rows(layers, suffixes: bool):
        out = []
        for l in layers:
            suffix = ""
            if suffixes:
                suffix = " · sample" if l.source is SequencerLayerSource.splice else (
                    " · plugin" if l.source is SequencerLayerSource.plugin else "")
            out.append(Row(l.display_name(project) + suffix, l.note, l if l in track.sequencer_layers else None))
        return out

    if track.kind in BHANGRA_KINDS:
        from ..dsp.instruments import bhangra_layers
        return layer_rows(track.sequencer_layers or bhangra_layers(), False)
    if track.use_step_sequencer:
        return layer_rows(track.sequencer_layers or SequencerLayer.empty_kit(), True)
    if track.kind in DRUM_KINDS:
        return [Row(v.label, v.midi_note, track.sequencer_layer_for(v.midi_note)) for v in DrumVoiceID]
    key = project.key
    notes = key.scale.notes(key.root, 60, 72)
    return [Row(midi_name(n), n, track.sequencer_layer_for(n)) for n in reversed(notes)]


class StepGrid(QWidget):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self._rows: list[Row] = []
        self._paint_mode: bool | None = None
        self._painted: set[tuple[int, int]] = set()
        self._slider: tuple[Row, str, float, float] | None = None
        self._drop_row: int | None = None
        self._live_step = -1
        self.rebuild()

    @property
    def track(self) -> Track | None:
        return self.state.selected_track

    # ------------------------------------------------------------------ geometry

    def rebuild(self):
        t = self.track
        self._rows = rows_for(t, self.state.project) if t else []
        steps = t.step_pattern.step_count if t else 16
        w = PAD * 2 + LEFT_W + GAP + steps * (CELL_W + GAP)
        h = PAD * 2 + HEAD_H + GAP + len(self._rows) * (CELL_H + GAP)
        self.setFixedSize(QSize(w, h))
        self.update()

    def row_top(self, i: int) -> float:
        return PAD + HEAD_H + GAP + i * (CELL_H + GAP)

    def cell_rect(self, i: int, step: int) -> QRectF:
        return QRectF(PAD + LEFT_W + GAP + step * (CELL_W + GAP), self.row_top(i), CELL_W, CELL_H)

    def row_at(self, y: float) -> int | None:
        if y < PAD + HEAD_H + GAP:
            return None
        i = int((y - PAD - HEAD_H - GAP) // (CELL_H + GAP))
        return i if 0 <= i < len(self._rows) else None

    def step_at(self, x: float) -> int | None:
        t = self.track
        x0 = PAD + LEFT_W + GAP
        if t is None or x < x0:
            return None
        s = int((x - x0) // (CELL_W + GAP))
        return s if 0 <= s < t.step_pattern.step_count else None

    def control_rects(self, i: int) -> dict[str, QRectF]:
        y = self.row_top(i) + 2
        x = PAD + LABEL_W + 6
        return {"oct": QRectF(x, y, 40, CELL_H - 4), "pan": QRectF(x + 44, y + 3, 30, CELL_H - 10),
                "vol": QRectF(x + 78, y + 3, 30, CELL_H - 10)}

    def live_step(self) -> int:
        t = self.track
        if t is None or not self.state.is_playing:
            return -1
        pat = t.step_pattern
        return int(math.floor(self.state.transport_beat * pat.steps_per_beat)) % max(1, pat.step_count)

    def tick(self):
        s = self.live_step()
        if s != self._live_step:
            self._live_step = s
            self.update()

    # ------------------------------------------------------------------ painting

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        t = self.track
        if t is None:
            return
        pat = t.step_pattern
        live = self.live_step()
        self._live_step = live
        playing = self.state.is_playing
        clip = QRectF(ev.rect())
        # header dots
        for s in range(pat.step_count):
            r = self.cell_rect(0, s)
            cx = r.center().x()
            on = playing and s == live
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#ff3b30") if on else QColor(255, 255, 255, 64))
            p.drawEllipse(QPointF(cx, PAD + HEAD_H / 2), 3, 3)
            if s % pat.steps_per_beat == 0:
                p.setPen(tq("dim"))
                p.setFont(font(6.5, True))
                p.drawText(QRectF(r.left(), PAD - 4, 16, 10), Qt.AlignLeft | Qt.AlignVCenter,
                           str(s // pat.steps_per_beat + 1))
        tcol = col(t.color)
        for i, row in enumerate(self._rows):
            y = self.row_top(i)
            if y > clip.bottom() or y + CELL_H < clip.top():
                continue
            # lane background / drop highlight
            lane = QRectF(PAD - 4, y - 1, self.width() - 2 * PAD + 8, CELL_H + 2)
            if self._drop_row == i:
                p.setPen(QPen(tq("focus"), 1.5))
                p.setBrush(tq("focus", .12))
                p.drawRoundedRect(lane, 5, 5)
            # label
            p.setPen(tq("text"))
            lf = font(8)
            p.setFont(lf)
            p.drawText(QRectF(PAD, y, LABEL_W, CELL_H), Qt.AlignRight | Qt.AlignVCenter,
                       elide(row.label, lf, LABEL_W))
            if row.layer is not None:
                self._paint_controls(p, i, row.layer)
            for s in range(pat.step_count):
                r = self.cell_rect(i, s)
                active = pat.is_on(s, row.note)
                group = (s // max(1, pat.steps_per_beat)) % 2 == 0
                p.setPen(Qt.NoPen)
                if active:
                    p.setBrush(tcol)
                    p.drawRoundedRect(r, 4, 4)
                    p.setBrush(QColor(255, 255, 255, 180))
                    p.drawEllipse(QPointF(r.right() - 5, r.bottom() - 5), 2, 2)
                else:
                    p.setBrush(QColor(255, 255, 255, 31 if group else 15))
                    p.drawRoundedRect(r, 4, 4)
                if playing and s == live:
                    p.setBrush(QColor(255, 255, 255, 40))
                    p.drawRoundedRect(r, 4, 4)

    def _paint_controls(self, p: QPainter, i: int, layer: SequencerLayer):
        rc = self.control_rects(i)
        # octave stepper
        r = rc["oct"]
        p.setPen(QPen(tq("glass_stroke"), 0.8))
        p.setBrush(QColor(255, 255, 255, 18))
        p.drawRoundedRect(r, 4, 4)
        p.setFont(font(7, True))
        p.setPen(tq("dim"))
        p.drawText(QRectF(r.left(), r.top(), 11, r.height()), Qt.AlignCenter, "−")
        p.drawText(QRectF(r.right() - 11, r.top(), 11, r.height()), Qt.AlignCenter, "+")
        p.setPen(tq("text") if layer.octave_offset else tq("dim"))
        p.drawText(r, Qt.AlignCenter, f"{layer.octave_offset:+d}" if layer.octave_offset else "0")
        # pan (bipolar) + volume
        for key, frac, bip in (("pan", (layer.pan + 1) / 2, True), ("vol", layer.volume / 1.5, False)):
            r = rc[key]
            p.setPen(QPen(tq("glass_stroke"), 0.6))
            p.setBrush(QColor(255, 255, 255, 22))
            p.drawRoundedRect(r, 3, 3)
            p.setPen(Qt.NoPen)
            p.setBrush(tq("focus", .8))
            if bip:
                a, b = sorted((0.5, frac))
                p.drawRoundedRect(QRectF(r.left() + r.width() * a, r.top(), max(2.0, r.width() * (b - a)), r.height()), 2, 2)
                p.fillRect(QRectF(r.center().x() - 0.5, r.top() - 2, 1, r.height() + 4), tq("text", .7))
            else:
                p.drawRoundedRect(QRectF(r.left(), r.top(), max(2.0, r.width() * max(0.0, min(1.0, frac))), r.height()), 2, 2)

    # ------------------------------------------------------------------ mouse

    def mousePressEvent(self, e):
        t = self.track
        if t is None:
            return
        pos = e.position()
        i = self.row_at(pos.y())
        if i is None:
            return
        row = self._rows[i]
        step = self.step_at(pos.x())
        if e.button() == Qt.RightButton:
            self._menu(t, row, step, e.globalPosition().toPoint())
            return
        if e.button() != Qt.LeftButton:
            return
        if step is None:
            if row.layer is not None:
                rc = self.control_rects(i)
                if rc["oct"].contains(pos):
                    r = rc["oct"]
                    delta = -1 if pos.x() < r.center().x() else 1
                    v = max(-3, min(3, row.layer.octave_offset + delta))
                    self.state.set_layer_property(t, row.layer, octave_offset=v)
                    self.state.engine.reset_step_sequencer_state(t)
                elif rc["pan"].adjusted(-2, -4, 2, 4).contains(pos):
                    self._slider = (row, "pan", -1.0, 1.0)
                    self._apply_slider(pos.x())
                elif rc["vol"].adjusted(-2, -4, 2, 4).contains(pos):
                    self._slider = (row, "volume", 0.0, 1.5)
                    self._apply_slider(pos.x())
            return
        on = self.state.toggle_step_hit(t, step, row.note)
        if on:
            self.audition(t, row.note)
        self._paint_mode = on
        self._painted = {(i, step)}

    def mouseDoubleClickEvent(self, e):
        pos = e.position()
        i = self.row_at(pos.y())
        if i is not None and self.step_at(pos.x()) is None and self._rows[i].layer is not None:
            rc = self.control_rects(i)
            t = self.track
            if rc["pan"].adjusted(-2, -4, 2, 4).contains(pos):
                self.state.set_layer_property(t, self._rows[i].layer, pan=0.0)
                return
            if rc["vol"].adjusted(-2, -4, 2, 4).contains(pos):
                self.state.set_layer_property(t, self._rows[i].layer, volume=1.0)
                return
        self.mousePressEvent(e)

    def _apply_slider(self, x: float):
        row, attr, lo, hi = self._slider
        i = self._rows.index(row) if row in self._rows else None
        if i is None or row.layer is None:
            return
        r = self.control_rects(i)["pan" if attr == "pan" else "vol"]
        f = max(0.0, min(1.0, (x - r.left()) / r.width()))
        v = lo + f * (hi - lo)
        if attr == "pan" and abs(v) < 0.04:
            v = 0.0
        self.state.set_layer_property(self.track, row.layer, **{attr: v})

    def mouseMoveEvent(self, e):
        pos = e.position()
        if self._slider is not None:
            self._apply_slider(pos.x())
            return
        if self._paint_mode is None:
            return
        t = self.track
        i, s = self.row_at(pos.y()), self.step_at(pos.x())
        if t is None or i is None or s is None or (i, s) in self._painted:
            return
        self._painted.add((i, s))
        note = self._rows[i].note
        if t.step_pattern.is_on(s, note) != self._paint_mode:
            self.state.set_step_hit(t, s, note, self._paint_mode)

    def mouseReleaseEvent(self, e):
        self._paint_mode = None
        self._painted = set()
        self._slider = None

    def audition(self, t: Track, note: int):
        eng = self.state.engine
        eng.audition(t, note, True)
        QTimer.singleShot(150, lambda: eng.audition(t, note, False))

    def _menu(self, t: Track, row: Row, step: int | None, gpos):
        st = self.state
        m = QMenu(self)
        if step is not None:
            m.addAction("Add this step", lambda: st.set_step_hit(t, step, row.note, True))
            m.addAction("Clear this step", lambda: st.set_step_hit(t, step, row.note, False))
            m.addSeparator()
        m.addAction("Clear whole lane", lambda: st.clear_step_lane(t, row.note))
        if row.layer is not None:
            m.addAction("Reset lane octave / pan / volume",
                        lambda: st.set_layer_property(t, row.layer, octave_offset=0, pan=0.0, volume=1.0))
        m.exec(gpos)

    # ------------------------------------------------------------------ drops

    def dragEnterEvent(self, e):
        if mime_is_supported(e.mimeData(), (PLUGIN_PREFIX, SAMPLE_PREFIX, SPLICE_PREFIX)):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        self._drop_row = self.row_at(e.position().y())
        e.acceptProposedAction()
        self.update()

    def dragLeaveEvent(self, e):
        self._drop_row = None
        self.update()

    def dropEvent(self, e):
        pos = e.position()
        self._drop_row = None
        ok = self.handle_drop(e.mimeData(), self.row_at(pos.y()), self.step_at(pos.x()))
        e.acceptProposedAction() if ok else e.ignore()
        self.update()

    def handle_drop(self, mime, row_index: int | None, step: int | None) -> bool:
        st = self.state
        t = self.track
        if t is None:
            return False
        note = self._rows[row_index].note if row_index is not None else None
        files = mime_files(mime)
        if files:
            for path in files:
                st.add_sample_layer(path, t, step, note)
            return True
        txt = mime_text(mime)
        if not txt:
            return False
        if txt.startswith(SAMPLE_PREFIX):
            st.add_sample_layer(txt[len(SAMPLE_PREFIX):], t, step, note)
            return True
        if txt.startswith(SPLICE_PREFIX):
            sample = st.splice_by_id(txt[len(SPLICE_PREFIX):])
            if sample is None:
                return False
            st.download_splice_as_sequencer_layer(sample, t, step, note)
            return True
        if txt.startswith(PLUGIN_PREFIX):
            plugin = st.plugin_by_id(txt[len(PLUGIN_PREFIX):])
            if plugin is None:
                return False
            if plugin.role in (PluginRole.instrument, PluginRole.unknown):
                st.set_plugin_layer(t, plugin.name, note)
            else:
                st.set_status(f"{plugin.name} is an effect — drop it on the device rack instead.")
                return False
            return True
        return False


class StepSequencerView(QWidget):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self._track_id = None
        self._kind = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        head = QWidget()
        hl = QHBoxLayout(head)
        hl.setContentsMargins(12, 8, 12, 4)
        tc = QVBoxLayout()
        tc.setSpacing(0)
        tc.addWidget(title_label("Step Sequencer"))
        self.caption = dim_label("")
        tc.addWidget(self.caption)
        hl.addLayout(tc)
        hl.addStretch(1)
        self.drive = ToggleSwitch("Drive track from sequencer")
        self.drive.toggled.connect(self._drive_toggled)
        hl.addWidget(self.drive)
        outer.addWidget(head)

        self.stack = QStackedLayout()
        self.empty = EmptyState("Select a track.")
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(0)
        # toolbar
        tb = QWidget()
        tl = QHBoxLayout(tb)
        tl.setContentsMargins(12, 4, 12, 4)
        tl.setSpacing(8)
        self.arm = small_button("Arm", "Arm track for step recording", lambda: self._with_track(state.toggle_track_arm),
                                checkable=True)
        tl.addWidget(self.arm)
        tl.addWidget(small_button("New Sequencer", None, lambda: state.create_sequencer_track()))
        kits = QMenu(self)
        for label, g in KITS:
            kits.addAction(label, lambda g=g: self._with_track(lambda t: state.apply_drum_kit(g, t, load_groove=True)))
        tl.addWidget(menu_button("Kits ▾", kits))
        tl.addWidget(small_button("Drum Machine", "Tech House kit without groove",
                                  lambda: self._with_track(lambda t: state.apply_drum_kit(DrumGenre.techHouse, t,
                                                                                          load_groove=False))))
        tl.addWidget(small_button("Import Sample Layer…", None, self._import_sample))
        tl.addWidget(vline())
        tl.addWidget(small_button("Print to Arrangement", "Create editable MIDI in the Arrangement from this pattern",
                                  lambda: self._with_track(state.print_step_pattern_to_arrangement)))
        tl.addStretch(1)
        tl.addWidget(dim_label("Drop any one-shot onto a row/slot to replace it; Print makes editable MIDI in "
                               "Arrangement.", 7.5))
        bl.addWidget(tb)
        # groove bar
        self.groove_bar = QWidget()
        self.groove_layout = QHBoxLayout(self.groove_bar)
        self.groove_layout.setContentsMargins(12, 2, 12, 6)
        self.groove_layout.setSpacing(6)
        bl.addWidget(self.groove_bar)
        self.grid = StepGrid(state)
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.grid)
        self.scroll.setWidgetResizable(False)
        self.scroll.setFrameShape(QScrollArea.NoFrame)
        bl.addWidget(self.scroll, 1)
        self.stack.addWidget(self.empty)
        self.stack.addWidget(body)
        holder = QWidget()
        holder.setLayout(self.stack)
        outer.addWidget(holder, 1)

        state.selection_changed.connect(self.refresh)
        state.project_changed.connect(self.refresh)
        state.content_changed.connect(self._content)
        state.mixer_changed.connect(self._sync_flags)
        state.theme_changed.connect(lambda *_: self.grid.update())
        self._timer = playhead_timer(self, state, self.grid.tick, fps=30)
        self.refresh()

    def _with_track(self, fn):
        t = self.state.selected_track
        if t is not None:
            fn(t)

    def _drive_toggled(self, on: bool):
        t = self.state.selected_track
        if t is not None:
            self.state.set_use_step_sequencer(t, on)

    def _import_sample(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import Sample Layer", "",
                                              "Audio files (*.wav *.aif *.aiff *.flac *.mp3 *.ogg *.m4a);;All files (*)")
        if path:
            self.state.add_sample_layer(path, self.state.selected_track)

    def _sync_flags(self):
        t = self.state.selected_track
        if t is None:
            return
        self.arm.blockSignals(True)
        self.arm.setChecked(t.armed)
        self.arm.blockSignals(False)
        self.drive.set_checked_silent(t.use_step_sequencer)

    def _rebuild_grooves(self, t: Track):
        while self.groove_layout.count():
            it = self.groove_layout.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        st = self.state
        if t.kind in BHANGRA_KINDS:
            self.groove_layout.addWidget(dim_label("Bhangra grooves:"))
            for gr in BHANGRA_GROOVES:
                self.groove_layout.addWidget(small_button(gr.name.split(" (")[0], f"{gr.name} · {gr.bpm} BPM",
                                                          lambda gr=gr: st.apply_bhangra_groove(gr, t)))
        elif t.kind in DRUM_KINDS:
            self.groove_layout.addWidget(dim_label("Drum grooves:"))
            for g in DrumGenre:
                self.groove_layout.addWidget(small_button(g.value, None, lambda g=g: st.apply_drum_groove(g, t)))
        else:
            self.groove_bar.hide()
            return
        self.groove_layout.addStretch(1)
        self.groove_layout.addWidget(small_button("Clear", "Clear all step hits", lambda: st.clear_step_pattern(t)))
        self.groove_bar.show()

    def refresh(self):
        t = self.state.selected_track
        self.drive.setVisible(t is not None)
        if t is None:
            self.caption.setText("")
            self.stack.setCurrentWidget(self.empty)
            return
        self.stack.setCurrentIndex(1)
        if (t.id, t.kind) != (self._track_id, self._kind):
            self._track_id, self._kind = t.id, t.kind
            self._rebuild_grooves(t)
        self._sync_flags()
        self._content()

    def _content(self):
        t = self.state.selected_track
        if t is None:
            return
        pat = t.step_pattern
        self.caption.setText(f"{t.name} · {t.kind.value} · {pat.step_count} steps · "
                             f"{len(t.sequencer_layers)} layers")
        self.drive.set_checked_silent(t.use_step_sequencer)
        self.grid.rebuild()
