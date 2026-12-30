"""Settings window (port of LemmingsSettingsView in SettingsView.swift).

Sidebar tabs; every control persists through `state.settings` / `state.apply_preferences`
immediately and applies live. `save()` flushes the settings file (Ctrl+S-style explicit save).
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QFormLayout, QGridLayout, QHBoxLayout, QLineEdit,
                               QListWidget, QPlainTextEdit, QSpinBox, QStackedWidget, QVBoxLayout, QWidget)

from ..core import paths
from ..core.model import DrumVoiceID, WarpMode
from . import theme as T
from .dialogs import GlassDialog
from .shell_widgets import (Divider, GlassCard, ScrollPage, Tile, button, clear_layout, hbox, label, set_prop,
                            ui_font, vbox, with_alpha)

TABS = ["Appearance", "DAW", "Audio", "MIDI", "MPE / Bend", "Drum Pads", "Mappings", "Plug-ins", "User Library",
        "Splice", "Voices", "Controllers", "Diagnostics"]
TAB_GLYPHS = {"Appearance": "✦", "DAW": "♩", "Audio": "🔊", "MIDI": "🎹", "MPE / Bend": "〰", "Drum Pads": "▩",
              "Mappings": "⌘", "Plug-ins": "⧉", "User Library": "▤", "Splice": "⊞", "Voices": "🎙",
              "Controllers": "🎛", "Diagnostics": "🩺"}

COUNT_IN = [(1, "1 beat"), (2, "2 beats"), (4, "1 bar / 4 beats"), (8, "2 bars / 8 beats")]
GRIDS = [(4.0, "1 Bar"), (2.0, "1/2"), (1.0, "1/4"), (0.5, "1/8"), (0.25, "1/16"), (0.125, "1/32")]
REC_GRIDS = [(1.0, "1/4"), (0.5, "1/8"), (0.25, "1/16"), (0.125, "1/32")]
SAMPLE_RATES = [(44100.0, "44.1 kHz"), (48000.0, "48 kHz"), (88200.0, "88.2 kHz"), (96000.0, "96 kHz")]
BUFFERS = [64, 128, 256, 512, 1024, 2048]

SHORTCUTS = [
    ("Play / Pause", "Space"), ("Record", "R / F9"), ("Stop", "menu / transport"), ("Undo", "Ctrl+Z"),
    ("Redo", "Ctrl+Shift+Z · Ctrl+Y"), ("Copy / Paste clip", "Ctrl+C / Ctrl+V"), ("Split at playhead", "Ctrl+E"),
    ("Duplicate track", "Ctrl+Shift+D"), ("Delete selection", "Delete / Backspace"), ("Quantize clip", "Ctrl+U"),
    ("Toggle clip active", "Ctrl+0"), ("Metronome", "Ctrl+M"), ("New sequencer track", "Ctrl+Shift+T"),
    ("Group / Ungroup", "Ctrl+G / Ctrl+Shift+G"), ("Rescan plug-ins", "Ctrl+Shift+P"),
    ("Restart audio engine", "Ctrl+Shift+R"), ("Workspaces", "Ctrl+1 … Ctrl+7"), ("Cycle view tab", "Tab / Shift+Tab"),
    ("Full screen", "F11"), ("Settings", "Ctrl+,"), ("New / Open / Save", "Ctrl+N / Ctrl+O / Ctrl+S"),
    ("Save As", "Ctrl+Shift+S"), ("Export WAV", "Ctrl+Shift+E"),
]


def _combo(items, current, cast=float) -> QComboBox:
    c = QComboBox()
    for value, text in items:
        c.addItem(text, value)
    idx = 0
    for i, (value, _t) in enumerate(items):
        try:
            if abs(cast(value) - cast(current)) < 1e-6:
                idx = i
        except (TypeError, ValueError):
            if value == current:
                idx = i
    c.setCurrentIndex(idx)
    return c


def _form() -> tuple[Tile, QFormLayout]:
    card = Tile(alpha=0.5, radius=12, stroke=True)
    f = QFormLayout(card)
    f.setContentsMargins(16, 12, 16, 12)
    f.setHorizontalSpacing(18)
    f.setVerticalSpacing(9)
    f.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
    return card, f


class ThemeCard(Tile):
    picked = Signal(str)

    def __init__(self, theme: T.Theme, parent=None):
        super().__init__(parent, alpha=0.0, radius=12)
        self.theme = theme
        self.selected = False
        self.setFixedSize(176, 118)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(theme.subtitle)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.picked.emit(self.theme.name)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        t = self.theme
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        from PySide6.QtGui import QPainterPath
        path = QPainterPath()
        path.addRoundedRect(r, 12, 12)
        p.save()
        p.setClipPath(path)
        T.paint_background(p, r, t)
        T.paint_glass_card(p, QRectF(r.x() + 10, r.y() + 10, r.width() - 20, 44), t, radius=9)
        p.setPen(QColor(t.text))
        p.setFont(ui_font(14))
        p.drawText(QRectF(r.x() + 18, r.y() + 12, 30, 40), Qt.AlignVCenter, t.emoji)
        p.setFont(ui_font(6.5, QFont.Bold))
        for i, c in enumerate((t.play, t.record, t.focus, t.glow_a, t.glow_b)):
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(c))
            p.drawEllipse(QRectF(r.x() + 52 + i * 16, r.y() + 26, 10, 10))
        p.setPen(QColor(t.text))
        p.setFont(ui_font(9, QFont.Bold))
        p.drawText(QRectF(r.x() + 12, r.y() + 62, r.width() - 20, 20), Qt.AlignLeft | Qt.AlignVCenter, t.name)
        p.setPen(QColor(t.dim))
        p.setFont(ui_font(7.5))
        p.drawText(QRectF(r.x() + 12, r.y() + 82, r.width() - 20, 16), Qt.AlignLeft | Qt.AlignVCenter, t.subtitle)
        p.setFont(ui_font(8))
        p.drawText(QRectF(r.x() + 12, r.y() + 98, r.width() - 20, 14), Qt.AlignLeft | Qt.AlignVCenter,
                   "  ".join(t.motifs))
        p.restore()
        p.setBrush(Qt.NoBrush)
        if self.selected:
            p.setPen(QPen(QColor(t.focus), 2.4))
        else:
            p.setPen(QPen(with_alpha("#FFFFFF", 0.16), 1))
        p.drawRoundedRect(r, 12, 12)


class SettingsDialog(GlassDialog):
    def __init__(self, state, parent=None, initial_tab: str = "Appearance"):
        super().__init__(parent)
        self.state = state
        self.setWindowTitle("LemmingsStudio Settings")
        self.resize(900, 640)
        self.setMinimumSize(780, 520)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(12)
        side = GlassCard(radius=16)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(8, 12, 8, 12)
        sl.addWidget(label("  Settings", pt=12, bold=True))
        self.sidebar = QListWidget()
        self.sidebar.setObjectName("sidebar")
        from PySide6.QtWidgets import QListWidgetItem
        for t in TABS:
            it = QListWidgetItem(f"{TAB_GLYPHS[t]}   {t}")
            it.setSizeHint(QSize(170, 32))
            it.setFont(ui_font(9.5))
            self.sidebar.addItem(it)
        self.sidebar.setFixedWidth(190)
        sl.addWidget(self.sidebar, 1)
        lay.addWidget(side)
        main = GlassCard(radius=16)
        ml = QVBoxLayout(main)
        ml.setContentsMargins(4, 4, 4, 10)
        self.stack = QStackedWidget()
        ml.addWidget(self.stack, 1)
        self.save_status = label("", dim=True, pt=8)
        ml.addLayout(hbox(12, self.save_status, "stretch", button("Save", self.save, accent=True),
                          button("Close", self.accept), 12))
        lay.addWidget(main, 1)
        self._pages: dict[str, QWidget] = {}
        self._builders = {
            "Appearance": self._appearance, "DAW": self._daw, "Audio": self._audio, "MIDI": self._midi,
            "MPE / Bend": self._mpe, "Drum Pads": self._pads, "Mappings": self._mappings, "Plug-ins": self._plugins,
            "User Library": self._library, "Splice": self._splice, "Voices": self._voices,
            "Controllers": self._controllers, "Diagnostics": self._diagnostics,
        }
        self.sidebar.currentRowChanged.connect(lambda i: self.show_tab(TABS[i]))
        self.sidebar.setCurrentRow(TABS.index(initial_tab) if initial_tab in TABS else 0)

    # ------------------------------------------------------------------ infrastructure

    def page(self, name: str) -> QWidget:
        if name not in self._pages:
            sp = ScrollPage(margins=(18, 16, 18, 16), spacing=12)
            sp.body.addWidget(label(name, pt=15, bold=True))
            self._builders[name](sp.body)
            sp.body.addStretch(1)
            self._pages[name] = sp
            self.stack.addWidget(sp)
        return self._pages[name]

    def show_tab(self, name: str):
        self.stack.setCurrentWidget(self.page(name))
        if self.sidebar.currentRow() != TABS.index(name):
            self.sidebar.setCurrentRow(TABS.index(name))

    def build_all(self):
        for t in TABS:
            self.page(t)

    def pref(self, key: str, value):
        self.state.apply_preferences({key: value})

    def save(self):
        self.state.settings.save()
        self.state.settings_changed.emit()
        self.save_status.setText("Saved ✓")
        QTimer.singleShot(1800, lambda: self.save_status.setText(""))

    def _check(self, text: str, key: str, on_change=None) -> QCheckBox:
        cb = QCheckBox(text)
        cb.setChecked(self.state.settings.bool(key))
        cb.toggled.connect(on_change or (lambda on, k=key: self.pref(k, bool(on))))
        return cb

    # ------------------------------------------------------------------ pages

    def _appearance(self, body):
        body.addWidget(label("Pick a Liquid Glass theme. The whole studio re-tints instantly.", dim=True, pt=9))
        grid = QGridLayout()
        grid.setSpacing(12)
        self.theme_cards: list[ThemeCard] = []
        for i, t in enumerate(T.THEMES):
            c = ThemeCard(t)
            c.selected = t.name == T.current().name
            c.picked.connect(self._pick_theme)
            grid.addWidget(c, i // 3, i % 3)
            self.theme_cards.append(c)
        body.addLayout(grid)
        body.addWidget(label("Theme names are vibe labels; glyphs are original symbol sets rather than official "
                             "logos, mascots, album art, or game UI. Each palette keeps the Liquid Glass layout and "
                             "contrast rules.", dim=True, pt=8, wrap=True))

    def _pick_theme(self, name: str):
        self.state.set_theme(name)
        for c in self.theme_cards:
            c.selected = c.theme.name == name
            c.update()
        self.update()

    def _daw(self, body):
        s = self.state
        card, f = _form()
        f.addRow("", self._check("Metronome", "metronomeEnabled"))
        f.addRow("", self._check("Count-in before recording", "countInEnabled"))
        ci = _combo(COUNT_IN, s.count_in_beats, int)
        ci.activated.connect(lambda i: self.pref("countInBeats", int(ci.itemData(i))))
        f.addRow("Count-in Length", ci)
        f.addRow("", self._check("Snap to Grid", "snapToGridEnabled"))
        g = _combo(GRIDS, s.grid_subdivision_beats)
        g.activated.connect(lambda i: self.pref("gridSubdivisionBeats", float(g.itemData(i))))
        f.addRow("Grid", g)
        f.addRow("", self._check("Record Quantization", "recordQuantizationEnabled"))
        rq = _combo(REC_GRIDS, s.record_quantization_beats)
        rq.activated.connect(lambda i: self.pref("recordQuantizationBeats", float(rq.itemData(i))))
        f.addRow("Record Quantize", rq)
        f.addRow("", self._check("Multi-arm tracks", "multiArmEnabled"))
        f.addRow("", self._check("Multi-solo tracks", "multiSoloEnabled"))
        f.addRow("", self._check("Multi-mute tracks", "multiMuteEnabled"))
        f.addRow("", self._check("Launch full screen by default", "launchFullscreenEnabled"))
        f.addRow("", self._check("Auto-warp Imported Audio", "autoWarpImportedAudio"))
        wm = QComboBox()
        for m in WarpMode:
            wm.addItem(m.value)
        wm.setCurrentIndex(list(WarpMode).index(s.default_warp_mode))
        wm.activated.connect(lambda i: self.pref("defaultWarpMode", list(WarpMode)[i].value))
        f.addRow("Default Warp Mode", wm)
        f.addRow("", self._check("Export includes metronome", "exportIncludesMetronome"))
        au = QSpinBox()
        au.setRange(15, 900)
        au.setSuffix(" s")
        au.setValue(max(15, s.settings.int("autosaveIntervalSeconds") or 60))
        au.valueChanged.connect(lambda v: self.pref("autosaveIntervalSeconds", int(v)))
        f.addRow("Autosave interval", au)
        self.daw_controls = {"countIn": ci, "grid": g, "recGrid": rq, "warp": wm, "autosave": au}
        body.addWidget(card)
        body.addLayout(hbox(button("Quantize Selected Clip", lambda: s.quantize_clip(None), small=True),
                            button("Install/Check Ollama", s.install_ollama, small=True), "stretch"))
        body.addWidget(label("Ollama model weights remain external. The app can install/check Ollama, then the AI "
                             "panel can pull models as needed.", dim=True, pt=8, wrap=True))

    def _audio(self, body):
        from ..audio.stream import list_output_devices
        s = self.state
        self._outputs = list_output_devices()
        card, f = _form()
        self.hostapi = QComboBox()
        apis = sorted({d["hostapi"] for d in self._outputs})
        self.hostapi.addItem("All host APIs", "")
        for a in apis:
            self.hostapi.addItem(a, a)
        cur_label = s.settings.str("audioOutputDevice")
        cur_api = next((d["hostapi"] for d in self._outputs if d["label"] == cur_label), "")
        if cur_api:
            self.hostapi.setCurrentIndex(apis.index(cur_api) + 1)
        f.addRow("Host API", self.hostapi)
        self.output = QComboBox()
        f.addRow("Output Device", self.output)
        self.hostapi.currentIndexChanged.connect(lambda _i: self._fill_outputs())
        self.output.activated.connect(lambda i: s.settings.set("audioOutputDevice", self.output.itemData(i)))
        self._fill_outputs()
        self.input = QComboBox()
        try:
            from ..audio.devices import input_devices
            ins = input_devices()
        except Exception:
            ins = []
        cur_in = s.settings.str("audioInputDeviceUID")
        for d in ins:
            self.input.addItem(d.description if d.index >= 0 else d.name, (d.uid, d.name))
        idx = next((i for i, d in enumerate(ins) if d.uid == cur_in), 0)
        self.input.setCurrentIndex(idx)
        self.input.activated.connect(lambda i: s.settings.update({"audioInputDeviceUID": self.input.itemData(i)[0],
                                                                  "audioInputDevice": self.input.itemData(i)[1]}))
        f.addRow("Input Device", self.input)
        sr = _combo(SAMPLE_RATES, s.settings.float("preferredSampleRate"))
        sr.activated.connect(lambda i: s.settings.set("preferredSampleRate", float(sr.itemData(i))))
        f.addRow("Sample Rate", sr)
        buf = _combo([(b, f"{b} samples") for b in BUFFERS], s.settings.int("preferredBufferSize"), int)
        buf.activated.connect(lambda i: s.settings.set("preferredBufferSize", int(buf.itemData(i))))
        f.addRow("Buffer Size", buf)
        self.audio_controls = {"sr": sr, "buffer": buf}
        body.addWidget(card)
        self.audio_status = label(s.output.status, dim=True, pt=8.5, wrap=True, selectable=True)
        body.addLayout(hbox(button("Apply / Restart Audio", self._restart_audio, accent=True, small=True),
                            button("Refresh Audio Devices", self._refresh_audio, small=True), "stretch"))
        body.addWidget(self.audio_status)
        body.addWidget(label("Audio tracks can pick the actual input device (USB interfaces, headsets, ASIO/WASAPI "
                             "endpoints) and then choose the input channel in the MIDI & Recording inspector.",
                             dim=True, pt=8, wrap=True))

    def _fill_outputs(self):
        api = self.hostapi.currentData()
        cur = self.state.settings.str("audioOutputDevice")
        self.output.clear()
        self.output.addItem("System Default", "System Default")
        for d in self._outputs:
            if not api or d["hostapi"] == api:
                self.output.addItem(f"{d['name']}  ·  {d['channels']} ch", d["label"])
        idx = max(0, self.output.findData(cur))
        self.output.setCurrentIndex(idx)

    def _restart_audio(self):
        self.state.restart_audio()
        self.audio_status.setText(self.state.output.status)

    def _refresh_audio(self):
        from ..audio.stream import list_output_devices
        self._outputs = list_output_devices()
        self._fill_outputs()
        try:
            self.state.recorder.refresh_input_devices()
        except Exception:
            pass

    def _midi(self, body):
        s = self.state
        card, f = _form()
        f.addRow("", self._check("Enable MIDI input", "midiInputEnabled", lambda on: s.set_midi_enabled(bool(on))))
        f.addRow("", self._check("MIDI monitor / sanity log", "midiMonitorEnabled"))
        body.addWidget(card)
        self.midi_count = label("", dim=True, pt=8.5)
        body.addLayout(hbox(button("Refresh MIDI Ports", s.setup_midi, small=True), self.midi_count, "stretch"))
        self.midi_ports = vbox(spacing=4)
        body.addLayout(self.midi_ports)
        self.midi_learn = label("", dim=True, pt=8.5, wrap=True)
        self.midi_cancel = button("Cancel Learn", s.cancel_midi_learn, small=True)
        body.addLayout(hbox(self.midi_learn, "stretch", self.midi_cancel))
        body.addLayout(hbox(label("Recent MIDI data", caption=True), "stretch",
                            button("Clear", s.clear_midi_monitor, mini=True)))
        self.midi_monitor = QPlainTextEdit()
        self.midi_monitor.setReadOnly(True)
        self.midi_monitor.setFont(ui_font(8.5, mono=True))
        self.midi_monitor.setMinimumHeight(150)
        body.addWidget(self.midi_monitor)
        body.addWidget(label("Move a knob, press a key, or touch pitch bend on your controller to verify the decoded "
                             "MIDI payload.", dim=True, pt=8, wrap=True))
        s.midi_changed.connect(self._refresh_midi)
        self._refresh_midi()

    def _refresh_midi(self):
        s = self.state
        try:
            names = s.midi_source_names or []
            self.midi_count.setText(f"{len(names)} source(s)")
            clear_layout(self.midi_ports)
            if not names:
                self.midi_ports.addWidget(label("No MIDI input sources detected yet.", dim=True, pt=8.5))
            for n in names:
                row = Tile(alpha=0.45, radius=6)
                rl = QHBoxLayout(row)
                rl.setContentsMargins(8, 4, 8, 4)
                rl.addWidget(label(f"🎹  {n}", pt=9))
                rl.addStretch(1)
                rl.addWidget(label("Input", dim=True, pt=8))
                self.midi_ports.addWidget(row)
            self.midi_learn.setText(s.midi_learn_status)
            self.midi_cancel.setVisible(s.pending_midi_learn is not None)
            self.midi_monitor.setPlainText("\n".join(s.midi_monitor_lines[-200:]))
        except RuntimeError:
            pass

    def _mpe(self, body):
        from ..midi.mpe import MPEMode, MPESettings
        s = self.state
        m = s.mpe
        card, f = _form()
        self.mpe_mode = QComboBox()
        for mode in MPEMode:
            self.mpe_mode.addItem(mode.value, mode)
        self.mpe_mode.setCurrentIndex(list(MPEMode).index(m.mode))
        f.addRow("Expression mode", self.mpe_mode)
        self.mpe_range = QSpinBox()
        self.mpe_range.setRange(1, 96)
        self.mpe_range.setSuffix(" semitone(s)")
        self.mpe_range.setPrefix("±")
        self.mpe_range.setValue(m.bend_range_semitones)
        f.addRow("Pitch bend range", self.mpe_range)
        self.mpe_master = QSpinBox()
        self.mpe_master.setRange(1, 16)
        self.mpe_master.setValue(m.master_channel + 1)
        f.addRow("Master channel", self.mpe_master)
        self.mpe_start = QSpinBox()
        self.mpe_start.setRange(1, 16)
        self.mpe_start.setValue(m.member_channel_start + 1)
        f.addRow("Member channel start", self.mpe_start)
        self.mpe_end = QSpinBox()
        self.mpe_end.setRange(1, 16)
        self.mpe_end.setValue(m.member_channel_end + 1)
        f.addRow("Member channel end", self.mpe_end)
        self.mpe_cc74 = QCheckBox("Map CC74 to Timbre / Slide")
        self.mpe_cc74.setChecked(m.map_cc74_to_timbre)
        f.addRow("", self.mpe_cc74)
        self.mpe_pressure = QCheckBox("Enable channel/poly pressure")
        self.mpe_pressure.setChecked(m.pressure_enabled)
        f.addRow("", self.mpe_pressure)
        body.addWidget(card)

        def apply(*_):
            s.set_mpe_settings(MPESettings(MPEMode(self.mpe_mode.currentData()), self.mpe_range.value(),
                                           self.mpe_master.value() - 1, self.mpe_start.value() - 1,
                                           self.mpe_end.value() - 1, self.mpe_cc74.isChecked(),
                                           self.mpe_pressure.isChecked()))
        for w in (self.mpe_range, self.mpe_master, self.mpe_start, self.mpe_end):
            w.valueChanged.connect(apply)
        self.mpe_mode.currentIndexChanged.connect(apply)
        self.mpe_cc74.toggled.connect(apply)
        self.mpe_pressure.toggled.connect(apply)

        def serum():
            for w, v in ((self.mpe_range, 48), (self.mpe_master, 1), (self.mpe_start, 2), (self.mpe_end, 16)):
                w.blockSignals(True)
                w.setValue(v)
                w.blockSignals(False)
            self.mpe_mode.setCurrentIndex(list(MPEMode).index(MPEMode.lowerZone))
            self.mpe_cc74.setChecked(True)
            self.mpe_pressure.setChecked(True)
            apply()
        body.addLayout(hbox(button("Reset Serum-style MPE", serum, small=True), "stretch"))
        self.mpe_status = label(s.mpe_status, dim=True, pt=8.5)
        body.addWidget(self.mpe_status)
        body.addWidget(label("For hosted VST3 instruments LemmingsStudio forwards channelized note on/off, per-channel "
                             "pitch bend, pressure and CC74. For built-in synths, pitch bend is global.", dim=True,
                             pt=8, wrap=True))

    def _pads(self, body):
        from ..midi.drumpads import DEFAULT_CUSTOM_MAP, DrumPadPreset, custom_text_from_settings
        s = self.state
        card, f = _form()
        self.pad_preset = QComboBox()
        for p in DrumPadPreset:
            self.pad_preset.addItem(p.value)
        self.pad_preset.setCurrentIndex(list(DrumPadPreset).index(DrumPadPreset.from_raw(
            s.settings.str("drumPadPreset"))))
        self.pad_preset.activated.connect(lambda i: s.set_drum_pad_preset(list(DrumPadPreset)[i].value))
        f.addRow("Pad preset", self.pad_preset)
        self.pad_transpose = QSpinBox()
        self.pad_transpose.setRange(-48, 48)
        self.pad_transpose.setSuffix(" semitone(s)")
        self.pad_transpose.setValue(s.settings.int("drumPadTranspose"))
        self.pad_transpose.valueChanged.connect(lambda v: s.set_drum_pad_transpose(v))
        f.addRow("Transpose", self.pad_transpose)
        self.pad_voice = QComboBox()
        for v in DrumVoiceID:
            self.pad_voice.addItem(v.label)
        learn = button("Learn Pad", lambda: s.set_drum_pad_learn(True, list(DrumVoiceID)[self.pad_voice.currentIndex()]),
                       small=True)
        f.addRow("Learn target", hbox(self.pad_voice, learn, "stretch"))
        body.addWidget(card)

        def reset(preset):
            s.set_drum_pad_preset(preset.value)
            s.set_drum_pad_transpose(0)
            self.pad_preset.setCurrentIndex(list(DrumPadPreset).index(preset))
            self.pad_transpose.setValue(0)
        body.addLayout(hbox(button("Reset MPK Mini", lambda: reset(DrumPadPreset.mpkMini), small=True),
                            button("Reset ATOM / GM", lambda: reset(DrumPadPreset.generalMIDI), small=True),
                            "stretch"))
        body.addWidget(label("Custom map", caption=True))
        self.pad_map = QPlainTextEdit(custom_text_from_settings(s.settings) or DEFAULT_CUSTOM_MAP)
        self.pad_map.setFont(ui_font(9, mono=True))
        self.pad_map.setMinimumHeight(160)
        body.addWidget(self.pad_map)
        body.addLayout(hbox(button("Use Custom Map", self._apply_pad_map, small=True), "stretch"))
        body.addWidget(label("Custom map format: `36: kick`, `38: snare`, `42: closedhat`. Select/arm a Drum Machine "
                             "track, then external pad notes are translated to the drum engine's General MIDI notes.",
                             dim=True, pt=8, wrap=True))

    def _apply_pad_map(self):
        from ..midi.drumpads import DrumPadPreset
        self.state.settings.set("drumPadCustomMapText", self.pad_map.toPlainText())
        self.state.set_drum_pad_preset(DrumPadPreset.custom.value)
        self.pad_preset.setCurrentIndex(list(DrumPadPreset).index(DrumPadPreset.custom))

    def _mappings(self, body):
        s = self.state
        body.addWidget(label("KEYBOARD SHORTCUTS", caption=True))
        card = Tile(alpha=0.5, radius=12, stroke=True)
        g = QGridLayout(card)
        g.setContentsMargins(14, 10, 14, 10)
        g.setHorizontalSpacing(20)
        g.setVerticalSpacing(4)
        for i, (action, keys) in enumerate(SHORTCUTS):
            g.addWidget(label(action, pt=9), i, 0)
            g.addWidget(label(keys, pt=9, mono=True, dim=True), i, 1)
        body.addWidget(card)
        body.addWidget(label("Shortcuts are active globally, except Space/Delete/Copy/Paste while a text field has "
                             "focus.", dim=True, pt=8, wrap=True))
        body.addLayout(hbox(label("MIDI MAPPINGS", caption=True), "stretch",
                            button("Import from Ableton", s.import_daw_configs, mini=True)))
        self.map_rows = vbox(spacing=4)
        body.addLayout(self.map_rows)
        s.midi_changed.connect(self._refresh_maps)
        self._refresh_maps()

    def _refresh_maps(self):
        s = self.state
        try:
            clear_layout(self.map_rows)
        except RuntimeError:
            return
        maps = s.midi_map.mappings
        if not maps:
            self.map_rows.addWidget(label("No MIDI mappings yet. Right-click a device parameter › MIDI Learn.",
                                          dim=True, pt=8.5))
        for m in maps:
            row = Tile(alpha=0.45, radius=6)
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 4, 8, 4)
            rl.addWidget(label(f"{m.control_label} · {m.channel_label}", pt=9, mono=True))
            rl.addWidget(label(f"→ {m.track_name or 'selected track'} · {m.node_id[:18]} · {m.param_id}", dim=True,
                               pt=8.5), 1)
            rl.addWidget(button("Remove", lambda m=m: s.remove_midi_mapping(m), mini=True))
            self.map_rows.addWidget(row)

    def _plugins(self, body):
        s = self.state
        body.addWidget(label("Extra scan folders (one per line). The standard VST3 and CLAP folders are always "
                             "scanned.", dim=True, pt=8.5, wrap=True))
        self.scan_folders = QPlainTextEdit(s.settings.str("pluginScanFoldersText"))
        self.scan_folders.setFont(ui_font(9, mono=True))
        self.scan_folders.setMinimumHeight(160)
        self.scan_folders.textChanged.connect(
            lambda: s.settings.set("pluginScanFoldersText", self.scan_folders.toPlainText(), persist=False))
        body.addWidget(self.scan_folders)

        def defaults():
            from ..plugins.scanner import clap_roots, vst3_roots
            self.scan_folders.setPlainText("\n".join(vst3_roots() + clap_roots()))

        def scan():
            s.settings.save()
            s.scan_plugins()
        self.plugin_status = label(s.plugin_scan_status, dim=True, pt=8.5, wrap=True)
        body.addLayout(hbox(button("Reset Defaults", defaults, small=True),
                            button("Scan Now", scan, small=True, accent=True), "stretch"))
        body.addWidget(self.plugin_status)
        s.plugins_changed.connect(lambda: self.plugin_status.setText(s.plugin_scan_status))
        body.addWidget(label("VST3 instruments and effects are hosted in-process with a native editor window (or Generic "
                             "Controls). CLAP plug-ins are indexed as bridge targets.", dim=True, pt=8, wrap=True))

    def _library(self, body):
        s = self.state
        self.lib_folder = label(s.settings.str("userLibraryFolder") or "No folder chosen", pt=9, wrap=True,
                                selectable=True)
        card = Tile(alpha=0.5, radius=12, stroke=True)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(14, 10, 14, 10)
        cl.addWidget(label("USER LIBRARY FOLDER", caption=True))
        cl.addWidget(self.lib_folder)
        body.addWidget(card)

        def choose():
            folder = QFileDialog.getExistingDirectory(self, "Choose User Library Folder",
                                                      s.settings.str("userLibraryFolder"))
            if folder:
                s.choose_user_library(folder)
                self.lib_folder.setText(folder)

        def default():
            d = paths.DEFAULT_USER_LIBRARY
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            s.choose_user_library(str(d))
            self.lib_folder.setText(str(d))
        body.addLayout(hbox(button("Choose Folder…", choose, small=True),
                            button("Scan Library", s.scan_user_library, small=True),
                            button("Use Default", default, small=True), "stretch"))
        self.lib_status = label(s.user_library_status, dim=True, pt=8.5, wrap=True)
        body.addWidget(self.lib_status)
        s.library_changed.connect(lambda: self.lib_status.setText(s.user_library_status))
        body.addWidget(label("This is separate from Splice settings. It only controls the local library folder that "
                             "the Samples browser indexes (one-shots, loops and MIDI files).", dim=True, pt=8,
                             wrap=True))

    def _splice(self, body):
        s = self.state
        card, f = _form()
        url = QLineEdit(s.settings.str("spliceMCPURL"))
        url.editingFinished.connect(lambda: s.settings.set("spliceMCPURL", url.text().strip()))
        f.addRow("MCP URL", url)
        dl = QLineEdit(s.settings.str("spliceDownloadDirectory"))
        dl.editingFinished.connect(lambda: s.settings.set("spliceDownloadDirectory", dl.text().strip()))

        def choose():
            d = QFileDialog.getExistingDirectory(self, "Splice Download Folder", dl.text())
            if d:
                dl.setText(d)
                s.settings.set("spliceDownloadDirectory", d)
        f.addRow("Download folder", hbox(dl, button("Choose…", choose, small=True)))
        scope = QLineEdit(s.settings.str("spliceOAuthScope"))
        scope.editingFinished.connect(lambda: s.settings.set("spliceOAuthScope", scope.text().strip()))
        f.addRow("OAuth scopes", scope)
        self.splice_controls = {"url": url, "dl": dl, "scope": scope}
        body.addWidget(card)
        body.addLayout(hbox(button("Log in with Splice", s.splice_login, small=True, accent=True),
                            button("Connect MCP", s.connect_splice, small=True),
                            button("Use Official Endpoint",
                                   lambda: (url.setText("https://mcp.splice.com/mcp"),
                                            s.settings.set("spliceMCPURL", "https://mcp.splice.com/mcp")),
                                   small=True), "stretch"))
        self.splice_status = label(f"{s.splice_status} · {s.splice_account_summary}", dim=True, pt=8.5, wrap=True)
        body.addWidget(self.splice_status)
        s.splice_changed.connect(lambda: self.splice_status.setText(f"{s.splice_status} · {s.splice_account_summary}"))
        body.addWidget(label("type: streamable-http  •  url: https://mcp.splice.com/mcp\nAuth: authorization_servers → "
                             "https://mcp.splice.com · scopes → openid profile email offline_access", dim=True,
                             pt=8, mono=True, wrap=True))

    def _voices(self, body):
        from ..integrations import voice as V
        s = self.state
        store = s.voice_store()
        consent = QCheckBox("I have rights/consent for cloning datasets")
        consent.setChecked(store.clone_consent_checked)
        consent.toggled.connect(lambda on: setattr(store, "clone_consent_checked", bool(on)))
        guide = QCheckBox("I read dataset guidance")
        guide.setChecked(store.clone_dataset_guidance_accepted)
        guide.toggled.connect(lambda on: setattr(store, "clone_dataset_guidance_accepted", bool(on)))
        body.addWidget(consent)
        body.addWidget(guide)
        body.addWidget(label(V.MINIMUM_GUIDANCE, dim=True, pt=8.5, wrap=True))
        body.addWidget(label(V.REQUIRED_CONSENT, pt=8.5, wrap=True, warn=True))
        out = label(s.settings.str("voiceAIOutputFolder") or str(paths.VOICE_RENDERS), pt=9, selectable=True)

        def choose_out():
            d = QFileDialog.getExistingDirectory(self, "Voice Render Output Folder")
            if d:
                s.set_voice_output_folder(d)
                out.setText(d)

        def import_model():
            p, _ = QFileDialog.getOpenFileName(self, "Import RVC Voice Model", "",
                                               "RVC model (*.pth *.index *.zip);;All files (*)")
            if p:
                s.import_voice_model(p)
        body.addLayout(hbox(label("Output folder:", dim=True, pt=8.5), out, "stretch"))
        body.addLayout(hbox(button("Output Folder…", choose_out, small=True),
                            button("Import Model…", import_model, small=True), "stretch"))
        st = label(s.voice_status, dim=True, pt=8.5, wrap=True)
        body.addWidget(st)
        s.voice_changed.connect(lambda: st.setText(s.voice_status))

    def _controllers(self, body):
        from ..integrations.controller_presets import PRESETS
        s = self.state
        body.addWidget(label("Built-in controller profiles. Connected controllers are matched by port name; pads follow "
                             "the Drum Pads preset.", dim=True, pt=8.5, wrap=True))
        for cp in PRESETS:
            card = Tile(alpha=0.5, radius=10, stroke=True)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(12, 9, 12, 9)
            cl.setSpacing(3)
            cl.addWidget(label(cp.display_name, pt=10, bold=True))
            cl.addWidget(label(cp.notes, dim=True, pt=8.5, wrap=True))
            cl.addWidget(label("CCs: " + ", ".join(f"{k}→{v}" for k, v in sorted(cp.cc_map.items())), pt=8, mono=True,
                               wrap=True))
            cl.addWidget(label("Pads: " + ", ".join(f"{k}→{v.label}" for k, v in sorted(cp.pad_notes.items())),
                               pt=8, mono=True, dim=True, wrap=True))

            def apply(cp=cp):
                from ..midi.drumpads import DrumPadPreset, generate_custom_map
                s.settings.set("drumPadCustomMapText", generate_custom_map(dict(cp.pad_notes)))
                s.set_drum_pad_preset(DrumPadPreset.custom.value)
                s.set_status(f"Applied {cp.display_name} pad map")
            cl.addLayout(hbox(button("Use Pad Map", apply, mini=True), "stretch"))
            body.addWidget(card)
        connected = s.midi_source_names or []
        body.addWidget(label("Connected: " + (", ".join(connected) if connected else "none"), dim=True, pt=8.5))

    def _diagnostics(self, body):
        s = self.state
        self.diag_status = label("", dim=True, pt=8.5, wrap=True, selectable=True)
        body.addLayout(hbox(button("Create Diagnostics Bundle", self._bundle, small=True, accent=True),
                            button("Open Logs Folder", self._logs, small=True),
                            button("Detect Hardware", self._hardware, small=True), "stretch"))
        body.addWidget(self.diag_status)
        card, f = _form()
        py = QLineEdit(s.settings.str("stemPython"))
        py.setPlaceholderText("auto-detect (bundled runtime / py launcher)")
        py.editingFinished.connect(lambda: s.settings.set("stemPython", py.text().strip()))
        f.addRow("Python for Demucs/RVC", py)
        f.addRow("", self._check("Discord Rich Presence", "discordRPCEnabled",
                                 lambda on: s.set_discord_enabled(bool(on))))
        body.addWidget(card)
        body.addWidget(label("STARTUP SANITY REPORT", caption=True))
        self.sanity = QPlainTextEdit("Checking…")
        self.sanity.setReadOnly(True)
        self.sanity.setFont(ui_font(8.5, mono=True))
        self.sanity.setMinimumHeight(200)
        body.addWidget(self.sanity)

        def work():
            from ..core.diagnostics import startup_sanity_report
            return startup_sanity_report()
        s.run_background("Sanity report", work, lambda txt: self._set_text(self.sanity, txt),
                         lambda e: self._set_text(self.sanity, f"⚠ {e}"))

    @staticmethod
    def _set_text(w, text):
        try:
            w.setPlainText(text)
        except RuntimeError:
            pass

    def _bundle(self):
        s = self.state
        self.diag_status.setText("Creating diagnostics bundle…")

        def work():
            from ..core.diagnostics import create_bundle
            return create_bundle(s.project, str(s.current_project_path) if s.current_project_path else None)

        def done(path):
            from ..core.platform import reveal_in_explorer
            try:
                self.diag_status.setText(f"Diagnostics bundle → {path}")
            except RuntimeError:
                pass
            reveal_in_explorer(path)
        s.run_background("Diagnostics bundle", work, done,
                         lambda e: self.diag_status.setText(f"⚠ Diagnostics bundle failed: {e}"))

    def _logs(self):
        from ..core.platform import reveal_in_explorer
        paths.LOGS.mkdir(parents=True, exist_ok=True)
        reveal_in_explorer(paths.LOGS)

    def _hardware(self):
        self.diag_status.setText("Detecting hardware…")

        def work():
            from ..core.diagnostics import detect_hardware
            return detect_hardware().summary

        self.state.run_background("Hardware detection", work, lambda txt: self._set_text_label(txt),
                                  lambda e: self._set_text_label(f"⚠ {e}"))

    def _set_text_label(self, txt):
        try:
            self.diag_status.setText(txt)
        except RuntimeError:
            pass
