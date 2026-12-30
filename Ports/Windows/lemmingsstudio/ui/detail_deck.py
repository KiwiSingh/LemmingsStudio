"""Bottom detail deck (port of DetailDeckView + ClipInspectorDeck in ProDAWShell.swift)."""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (QCheckBox, QComboBox, QHBoxLayout, QLineEdit, QMenu, QScrollArea, QSlider, QSpinBox,
                               QStackedWidget, QVBoxLayout, QWidget)

from ..app.base import DetailDeck, GeneratorLaunchMode
from ..core.devices import categorized_browser_sections
from ..core.model import InstrumentKind, WarpMode
from . import theme as T
from .shell_widgets import (ColorBar, Divider, ElidedLabel, ParameterCard, ScrollPage, SegmentedBar, Tile, button,
                            clear_layout, hbox, label, lazy_widget, menu_button, ui_font)

DECK_TABS = [d.value for d in DetailDeck]

QUICK_GENERATORS = [
    ("Bhangra Architect → MIDI Clip", InstrumentKind.bhangraArchitect, GeneratorLaunchMode.midiClip),
    ("Bhangra Architect → Step Sequence", InstrumentKind.bhangraArchitect, GeneratorLaunchMode.stepSequence),
    ("2C → MIDI Clip", InstrumentKind.guaracha2C, GeneratorLaunchMode.midiClip),
    ("Bailaton → Step Sequence", InstrumentKind.bailaton, GeneratorLaunchMode.stepSequence),
    ("Dubstep Wrangler → Step Sequence", InstrumentKind.dubstepWrangler, GeneratorLaunchMode.stepSequence),
    ("LemmingBass Device", InstrumentKind.lemmingBass, GeneratorLaunchMode.deviceOnly),
    ("Oscillatron Device", InstrumentKind.oscillatron, GeneratorLaunchMode.deviceOnly),
]


def _panel() -> Tile:
    t = Tile(alpha=0.48 / 0.62, radius=12, stroke=True)
    return t


class ClipInspectorDeck(ScrollPage):
    def __init__(self, state, parent=None):
        super().__init__(parent, margins=(12, 10, 12, 12), spacing=9)
        self.state = state
        self._key = None
        self._dragging = False
        state.selection_changed.connect(self.rebuild_if_needed)
        state.project_changed.connect(self.rebuild_if_needed)
        state.content_changed.connect(self.refresh_values)
        state.devices_changed.connect(self._devices_changed)
        state.mixer_changed.connect(self.refresh_values)
        self.rebuild_if_needed(force=True)

    # ------------------------------------------------------------------ structure

    def _current_key(self):
        s = self.state
        clip = s.selected_audio_clip
        if clip is not None:
            return ("audio", clip.id)
        t = s.selected_track
        if t is not None:
            return ("track", t.id, t.name, t.kind, t.color)
        return ("none",)

    def rebuild_if_needed(self, force: bool = False):
        key = self._current_key()
        if not force and key == self._key:
            self.refresh_values()
            return
        self._key = key
        clear_layout(self.body)
        self.w = {}
        if key[0] == "audio":
            self._build_audio(self.state.selected_audio_clip)
        elif key[0] == "track":
            self._build_track(self.state.selected_track)
        else:
            self.body.addWidget(label("Select a track or clip to edit details.", dim=True))
        self.body.addStretch(1)
        self.refresh_values()

    def _devices_changed(self):
        if self._key and self._key[0] == "audio":
            self._rebuild_inserts()
        self.refresh_values()

    # ------------------------------------------------------------------ audio clip

    def _build_audio(self, clip):
        s = self.state
        self.body.addWidget(label("SELECTED AUDIO CLIP", caption=True))
        fx_menu = QMenu(self)
        for title, kinds in categorized_browser_sections():
            kinds = [k for k in kinds if k.role in ("Audio Effect", "Analyzer")]
            if not kinds:
                continue
            sub = fx_menu.addMenu(title)
            for k in kinds:
                sub.addAction(f"{k.value} · {k.role}", lambda k=k: s.add_effect_to_clip(k, s.selected_audio_clip))
        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(label("∿", pt=18))
        col = QVBoxLayout()
        col.setSpacing(0)
        self.w["name"] = label(clip.display_name, headline=True)
        col.addWidget(self.w["name"])
        col.addWidget(label("Drag audio FX directly onto the clip in Arrangement", dim=True, pt=8))
        head.addLayout(col, 1)
        head.addWidget(button("Split to Stems…", lambda: self._stems(), small=True))
        head.addWidget(menu_button("＋ Add Clip FX", fx_menu, small=True))
        self.body.addLayout(head)
        self.body.addWidget(Divider())
        cards = QHBoxLayout()
        cards.setSpacing(10)
        for key in ("Gain", "Pitch", "Fine", "Warp", "Tempo"):
            c = ParameterCard(key)
            self.w["card_" + key] = c
            cards.addWidget(c)
        cards.addStretch(1)
        self.body.addLayout(cards)

        # Gain / pitch
        gp = _panel()
        gl = QVBoxLayout(gp)
        gl.setContentsMargins(10, 8, 10, 10)
        gl.setSpacing(8)
        gl.addLayout(hbox(label("Clip Gain / Pitch", pt=8.5, bold=True), "stretch",
                          button("Reset", lambda: s.reset_clip_gain_pitch(s.selected_audio_clip), mini=True)))
        row = QHBoxLayout()
        row.setSpacing(14)
        gain = QSlider(Qt.Horizontal)
        gain.setRange(-360, 240)
        gain.valueChanged.connect(lambda v: self._set_gain(v / 10.0))
        gain.sliderPressed.connect(lambda: setattr(self, "_dragging", True))
        gain.sliderReleased.connect(self._release)
        self.w["gain"] = gain
        self.w["gain_v"] = label("", pt=8.5, mono=True)
        row.addLayout(self._param_col("Gain", self.w["gain_v"], gain), 2)
        semis = QSpinBox()
        semis.setRange(-48, 48)
        semis.valueChanged.connect(lambda v: self._set_pitch(semis=v))
        semis_sl = QSlider(Qt.Horizontal)
        semis_sl.setRange(-48, 48)
        semis_sl.valueChanged.connect(lambda v: semis.setValue(v))
        self.w["semis"], self.w["semis_sl"] = semis, semis_sl
        self.w["semis_v"] = label("", pt=8.5, mono=True)
        row.addLayout(self._param_col("Semitones", self.w["semis_v"], hbox(semis_sl, semis)), 2)
        cents = QSpinBox()
        cents.setRange(-100, 100)
        cents.valueChanged.connect(lambda v: self._set_pitch(cents=v))
        cents_sl = QSlider(Qt.Horizontal)
        cents_sl.setRange(-100, 100)
        cents_sl.valueChanged.connect(lambda v: cents.setValue(v))
        self.w["cents"], self.w["cents_sl"] = cents, cents_sl
        self.w["cents_v"] = label("", pt=8.5, mono=True)
        row.addLayout(self._param_col("Cents", self.w["cents_v"], hbox(cents_sl, cents)), 2)
        gl.addLayout(row)
        self.body.addWidget(gp)

        # Warp
        wp = _panel()
        wl = QVBoxLayout(wp)
        wl.setContentsMargins(10, 8, 10, 10)
        wl.setSpacing(6)
        warp = QCheckBox("Warp")
        warp.toggled.connect(lambda on: s.set_warp(s.selected_audio_clip, enabled=on,
                                                   original_tempo=self._parsed_bpm()))
        mode = QComboBox()
        for m in WarpMode:
            mode.addItem(m.value, m)
        mode.setFixedWidth(130)
        mode.activated.connect(lambda i: s.set_warp(s.selected_audio_clip, enabled=warp.isChecked(),
                                                    mode=WarpMode(mode.itemData(i)), original_tempo=self._parsed_bpm()))
        bpm = QLineEdit()
        bpm.setFixedWidth(64)
        bpm.returnPressed.connect(self._apply_tempo)
        self.w.update(warp=warp, mode=mode, bpm=bpm)
        detected = button("", lambda: s.reset_clip_tempo_to_detected(s.selected_audio_clip), mini=True)
        self.w["detected"] = detected
        wl.addLayout(hbox(warp, label("Mode", dim=True, pt=8), mode, label("Clip BPM", caption=True), bpm,
                          button("Apply", self._apply_tempo, mini=True),
                          button("½", lambda: self._scale_tempo(0.5), mini=True),
                          button("×2", lambda: self._scale_tempo(2.0), mini=True), detected, "stretch"))
        self.w["warp_status"] = label("", dim=True, pt=8)
        wl.addWidget(self.w["warp_status"])
        self.body.addWidget(wp)

        # Clip inserts
        self.inserts_host = QWidget()
        self.inserts = QHBoxLayout(self.inserts_host)
        self.inserts.setContentsMargins(0, 0, 0, 0)
        self.inserts.setSpacing(8)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QScrollArea.NoFrame)
        sc.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        sc.setWidget(self.inserts_host)
        sc.setFixedHeight(78)
        self.w["inserts_scroll"] = sc
        self.body.addWidget(sc)
        self._rebuild_inserts()

    @staticmethod
    def _param_col(title, value_label, control):
        col = QVBoxLayout()
        col.setSpacing(4)
        col.addLayout(hbox(label(title, dim=True, pt=8), "stretch", value_label))
        if isinstance(control, QHBoxLayout):
            col.addLayout(control)
        else:
            col.addWidget(control)
        return col

    def _rebuild_inserts(self):
        clip = self.state.selected_audio_clip
        if clip is None or "inserts_scroll" not in getattr(self, "w", {}):
            return
        clear_layout(self.inserts)
        for d in clip.devices:
            t = Tile(alpha=0.7, radius=8)
            tl = QVBoxLayout(t)
            tl.setContentsMargins(8, 6, 8, 6)
            tl.setSpacing(2)
            tl.addWidget(label(d.kind.value, pt=8.5, bold=True))
            tl.addWidget(label("clip insert", dim=True, pt=7.5))
            tl.addWidget(button("Remove", lambda d=d: self.state.remove_device(self.state.selected_audio_clip, d),
                                mini=True))
            self.inserts.addWidget(t)
        for slot in clip.external_plugin_slots:
            t = Tile(alpha=0.7, radius=8)
            tl = QVBoxLayout(t)
            tl.setContentsMargins(8, 6, 8, 6)
            tl.setSpacing(2)
            tl.addWidget(label(slot.name, pt=8.5, bold=True))
            tl.addWidget(label("external clip slot", dim=True, pt=7.5))
            self.inserts.addWidget(t)
        self.inserts.addStretch(1)
        self.w["inserts_scroll"].setVisible(bool(clip.devices or clip.external_plugin_slots))

    def _release(self):
        self._dragging = False
        self.refresh_values()

    def _set_gain(self, db):
        clip = self.state.selected_audio_clip
        if clip is not None and abs(clip.gain_db - db) > 1e-6:
            self.state.set_clip_gain(clip, db)
            if not self.state.is_playing:
                self.state.engine.rebuild()

    def _set_pitch(self, semis=None, cents=None):
        clip = self.state.selected_audio_clip
        if clip is None:
            return
        if semis is not None and semis == clip.pitch_semitones:
            semis = None
        if cents is not None and abs(cents - clip.pitch_cents) < 1e-6:
            cents = None
        if semis is None and cents is None:
            return
        self.state.set_clip_pitch(clip, semis, cents)
        if not self.state.is_playing:
            self.state.engine.rebuild()

    def _parsed_bpm(self):
        try:
            return float(self.w["bpm"].text().replace(",", ".").strip())
        except (KeyError, ValueError):
            return None

    def _apply_tempo(self):
        v = self._parsed_bpm()
        clip = self.state.selected_audio_clip
        if v is not None and clip is not None:
            self.state.set_clip_tempo(clip, v, self.w["warp"].isChecked())

    def _scale_tempo(self, f):
        clip = self.state.selected_audio_clip
        if clip is not None:
            self.state.set_clip_tempo(clip, clip.original_tempo * f, self.w["warp"].isChecked())

    def _stems(self):
        win = self.window()
        if hasattr(win, "show_stem_split"):
            win.show_stem_split(self.state.selected_audio_clip)

    # ------------------------------------------------------------------ track

    def _build_track(self, track):
        s = self.state
        self.body.addWidget(label("SELECTED TRACK", caption=True))
        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(ColorBar(track.color, 18, 42, radius=3))
        col = QVBoxLayout()
        col.setSpacing(0)
        col.addWidget(label(track.name, headline=True))
        col.addWidget(label(track.kind.value, dim=True, pt=8.5))
        head.addLayout(col, 1)
        delete = button("Delete Track", lambda: s.delete_track(track), small=True)
        delete.setEnabled(len(s.project.tracks) > 1)
        new_clip = button("New Clip", lambda: s.new_clip_after_last(track), small=True)
        gen = button("Generate", lambda: s.generate_on_track(track), small=True,
                     tip="Step tracks: load the groove and print it; others: a 4-bar generative fill clip")
        for b in (new_clip, gen):
            b.setEnabled(track.kind is not InstrumentKind.audio)
        qm = QMenu(self)
        for text, kind, mode in QUICK_GENERATORS:
            qm.addAction(text, lambda k=kind, m=mode: s.launch_generator_device(k, m))
        for w in (delete, new_clip, gen, menu_button("Quick Generators ▾", qm, small=True)):
            head.addWidget(w)
        self.body.addLayout(head)
        self.body.addWidget(Divider())
        cards = QHBoxLayout()
        cards.setSpacing(10)
        for key in ("MIDI Clips", "Audio Clips", "Devices", "Volume", "Pan"):
            c = ParameterCard(key)
            self.w["card_" + key] = c
            cards.addWidget(c)
        cards.addStretch(1)
        self.body.addLayout(cards)

    # ------------------------------------------------------------------ values

    def refresh_values(self):
        s = self.state
        key = self._current_key()
        if key != self._key:
            QTimer.singleShot(0, lambda: self.rebuild_if_needed())
            return
        w = getattr(self, "w", {})
        if key[0] == "audio" and w:
            clip = s.selected_audio_clip
            w["name"].setText(clip.display_name)
            w["card_Gain"].set_value(f"{clip.gain_db:+.1f} dB")
            w["card_Pitch"].set_value(f"{clip.pitch_semitones:+d} st")
            w["card_Fine"].set_value(f"{clip.pitch_cents:+.0f} ¢")
            w["card_Warp"].set_value("On" if clip.warp_enabled else "Off")
            w["card_Tempo"].set_value(f"{clip.original_tempo:.0f}")
            w["gain_v"].setText(f"{clip.gain_db:+.1f} dB")
            w["semis_v"].setText(f"{clip.pitch_semitones:+d} st")
            w["cents_v"].setText(f"{clip.pitch_cents:+.0f} ¢")
            if not self._dragging:
                for name, val in (("gain", int(round(clip.gain_db * 10))), ("semis", clip.pitch_semitones),
                                  ("semis_sl", clip.pitch_semitones), ("cents", int(round(clip.pitch_cents))),
                                  ("cents_sl", int(round(clip.pitch_cents)))):
                    ctl = w[name]
                    if ctl.value() != val and not ctl.hasFocus():
                        ctl.blockSignals(True)
                        ctl.setValue(val)
                        ctl.blockSignals(False)
            w["warp"].blockSignals(True)
            w["warp"].setChecked(clip.warp_enabled)
            w["warp"].blockSignals(False)
            w["mode"].setCurrentIndex(list(WarpMode).index(clip.warp_mode))
            if not w["bpm"].hasFocus():
                w["bpm"].setText(f"{clip.original_tempo:.0f}")
            det = clip.detected_tempo
            w["detected"].setVisible(bool(det))
            if det:
                w["detected"].setText(f"Detected {int(det)}")
            source = "manual override" if clip.manual_tempo_override else (
                f"detected {int(det)} BPM" if det else "no detected BPM")
            w["warp_status"].setText(f"Warp uses {clip.warp_mode.value} at {int(clip.original_tempo)} BPM · {source}")
            w["warp_status"].setStyleSheet(f"color: {T.current().focus};" if clip.manual_tempo_override else "")
        elif key[0] == "track" and w:
            t = s.selected_track
            w["card_MIDI Clips"].set_value(str(len(t.clips)))
            w["card_Audio Clips"].set_value(str(len(t.audio_clips)))
            w["card_Devices"].set_value(str(len(t.devices) + len(t.external_plugin_slots)))
            w["card_Volume"].set_value(f"{t.volume * 100:.0f}%")
            w["card_Pan"].set_value(f"{t.pan * 100:.0f}")


class DetailDeckView(QWidget):
    """Devices · Clip · Mix · Automation deck bound to state.detail_deck."""

    _FACTORIES = {
        "Devices": ("device_rack", "DeviceRackView"),
        "Mix": ("mixer", "CompactMixerDeck"),
        "Automation": ("automation_editor", "AutomationView"),
    }

    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.tabs = SegmentedBar(DECK_TABS, spacing=4, stretch=False)
        self.track_name = label("", dim=True, pt=8.5)
        head = QHBoxLayout()
        head.setContentsMargins(8, 6, 12, 6)
        head.addWidget(self.tabs)
        head.addStretch(1)
        head.addWidget(self.track_name)
        lay.addLayout(head)
        lay.addWidget(Divider())
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)
        self._pages: dict[str, QWidget] = {}
        self.tabs.currentChanged.connect(lambda i: setattr(self.state, "detail_deck", DetailDeck(DECK_TABS[i])))
        state.deck_changed.connect(lambda _v: self.show_deck(self.state.detail_deck))
        state.selection_changed.connect(self._sync_name)
        state.project_changed.connect(self._sync_name)
        self.show_deck(state.detail_deck)
        self._sync_name()

    def page(self, name: str) -> QWidget:
        if name not in self._pages:
            if name == "Clip":
                w = ClipInspectorDeck(self.state)
            else:
                mod, cls = self._FACTORIES[name]
                w = lazy_widget(mod, cls, self.state)
            self._pages[name] = w
            self.stack.addWidget(w)
        return self._pages[name]

    def show_deck(self, deck: DetailDeck):
        name = deck.value
        self.tabs.set_current(DECK_TABS.index(name))
        self.stack.setCurrentWidget(self.page(name))

    def _sync_name(self):
        t = self.state.selected_track
        self.track_name.setText(t.name if t else "")
