"""Left browser (port of ProBrowserPanel and its tabs in ProDAWShell.swift / AbletonOverhaul.swift):
Library · Tracks · Splice · Samples · Sounds · Pads · FX/Plugins."""
from __future__ import annotations

import uuid
from pathlib import Path

from PySide6.QtCore import QMimeData, QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QDrag, QFont
from PySide6.QtWidgets import (QApplication, QComboBox, QSizePolicy, QFileDialog, QGridLayout, QHBoxLayout, QInputDialog,
                               QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton, QSpinBox, QStackedWidget,
                               QToolButton, QVBoxLayout, QWidget)

from ..app.base import DetailDeck, InspectorTab, Workspace
from ..app.devices import EFFECT_PREFIX, PLUGIN_PREFIX, SAMPLE_PREFIX, SPLICE_PREFIX
from ..core.devices import DeviceKind, categorized_browser_sections
from ..core.model import DrumGenre, DrumVoiceID, InstrumentKind, PluginRole
from . import theme as T
from .shell_widgets import (ColorBar, Collapsible, Divider, DragTile, ElidedLabel, ScrollPage, SegmentedBar,
                            Spinner, Tile, button, clear_layout, hbox, label, make_mime, menu_button, set_prop,
                            ui_font, vbox, shrink_combos)

TRACK_MIME_PREFIX = "lemmings-track:"

PACKS = ["Drums", "Synths", "Bass", "Guitars", "Indian Percussion", "Latin / Caribbean", "FX", "User Samples"]
PRESETS_BY_PACK = {
    "Drums": ["Tech House Kit", "Percussion Pads", "Kick + Sidechain Kit", "808 Drum Matrix"],
    "Synths": ["Warm Analog Pluck", "Oscillatron Lead", "Motion Pad", "Particle Synth"],
    "Bass": ["Subby Mono Bass", "LemmingBass Round", "Zap Bass", "Sidechain Bass"],
    "Guitars": ["Amped Clean Guitar", "Tube Drive Guitar", "Pedal Board"],
    "Indian Percussion": ["Bhangra Dhol Chaal", "Dhol + Chimta Kit", "Tumbi Pulse", "Bhangra Architect"],
    "Latin / Caribbean": ["Bailaton", "Dembow Kit", "Moombah Kit", "Moombahton Kit", "Reggaeton 3-3-2"],
    "FX": ["Sidechain Pad", "Tape Stop FX", "Vocal Chop Rack", "Hybrid Space Send"],
    "User Samples": ["Choose/Scan User Library…", "Import Audio Clip…"],
}
PACK_ICONS = {"Drums": "◉", "Synths": "∿", "Bass": "♫", "Guitars": "♪", "Indian Percussion": "✺",
              "Latin / Caribbean": "☀", "FX": "✦", "User Samples": "▤"}

BROWSER_TABS = ["Library", "Tracks", "Splice", "Samples", "Sounds", "Pads", "FX/Plugins"]

AUDIO_FILTER = ("Audio / MIDI (*.wav *.aif *.aiff *.flac *.mp3 *.m4a *.aac *.ogg *.caf *.mid *.midi *.mp4 *.mov);;"
                "All files (*)")


def device_glyph(kind: DeviceKind) -> str:
    cat = kind.browser_category
    if "Reverb" in cat:
        return "☁"
    if "Delay" in cat:
        return "↻"
    if "Drive" in cat:
        return "⚡"
    if "Dynamics" in cat:
        return "⇲"
    if "Filter" in cat:
        return "≋"
    if "Modulation" in cat:
        return "∿"
    if "Texture" in cat:
        return "▦"
    if cat == "MIDI Effects":
        return "♩"
    if cat in ("Instruments", "Generators"):
        return "⌨"
    if cat == "Drum Synths":
        return "▩"
    if cat == "Racks":
        return "☰"
    if "Analyzers" in cat:
        return "◔"
    return "⧉"


# =========================================================================== Library

class LibraryPage(ScrollPage):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self.selected_pack: str | None = None
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search library or Splice…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _t: self._rebuild_presets())
        self.body.addWidget(self.search)
        self.body.addLayout(hbox(button("▦ Session", lambda: setattr(state, "workspace", Workspace.session),
                                        small=True),
                                 button("☰ Arrangement",
                                        lambda: setattr(state, "workspace", Workspace.arrangement), small=True),
                                 "stretch"))
        self.all_btn = button("All", self._select_all, mini=True)
        self.body.addLayout(hbox(label("CATEGORIES", caption=True), "stretch", self.all_btn))
        self._pack_tiles: dict[str, Tile] = {}
        for pack in PACKS:
            t = DragTile("", parent=None, alpha=0.55)
            t.payload = ""
            lay = QHBoxLayout(t)
            lay.setContentsMargins(8, 6, 8, 6)
            ic = label(PACK_ICONS.get(pack, "▤"))
            ic.setFixedWidth(18)
            lay.addWidget(ic)
            t._name = label(pack, pt=9.5)
            lay.addWidget(t._name, 1)
            t._chev = label("›", dim=True, pt=9)
            lay.addWidget(t._chev)
            t.setCursor(Qt.PointingHandCursor)
            t.clicked.connect(lambda p=pack: self._select(p))
            self.body.addWidget(t)
            self._pack_tiles[pack] = t
        self.body.addWidget(Divider())
        self.preset_title = label("QUICK PRESETS", caption=True)
        self.body.addWidget(self.preset_title)
        self.preset_host = QWidget()
        self.preset_layout = vbox(spacing=5)
        self.preset_host.setLayout(self.preset_layout)
        self.body.addWidget(self.preset_host)
        self.body.addStretch(1)
        self._rebuild_presets()

    def _select_all(self):
        self.selected_pack = None
        self._rebuild_presets()

    def _select(self, pack):
        self.selected_pack = pack
        self._rebuild_presets()

    def _presets(self) -> list[str]:
        if self.selected_pack:
            presets = PRESETS_BY_PACK.get(self.selected_pack, [])
        else:
            presets = [p for pack in PACKS for p in PRESETS_BY_PACK.get(pack, [])]
        q = self.search.text().strip().lower()
        return [p for p in presets if q in p.lower()] if q else presets

    def _rebuild_presets(self):
        for pack, t in self._pack_tiles.items():
            on = pack == self.selected_pack
            t.set_active(on)
            t._name.setFont(ui_font(9.5, QFont.Bold if on else QFont.Normal))
            t._chev.setText("✓" if on else "›")
        self.all_btn.setVisible(self.selected_pack is not None)
        self.preset_title.setText(f"{self.selected_pack.upper()} PRESETS" if self.selected_pack else "QUICK PRESETS")
        clear_layout(self.preset_layout)
        for preset in self._presets():
            t = DragTile("", alpha=0.38)
            lay = QHBoxLayout(t)
            lay.setContentsMargins(8, 6, 8, 6)
            lay.addWidget(label("≡", dim=True))
            lay.addWidget(label(preset, pt=9.5), 1)
            t.setCursor(Qt.PointingHandCursor)
            t.setToolTip(f"Load ‘{preset}’")
            t.clicked.connect(lambda p=preset: self.apply_preset(p))
            self.preset_layout.addWidget(t)

    # -- preset actions (LibraryBrowserView.applyPreset) --------------------------------

    def apply_preset(self, preset: str):
        s = self.state
        if preset in ("Tech House Kit", "Percussion Pads", "Kick + Sidechain Kit", "808 Drum Matrix"):
            s.quick_drum_kit_in_arrangement(DrumGenre.slapHouse if preset == "808 Drum Matrix" else DrumGenre.techHouse)
            self._rename_selected(preset)
        elif preset in ("Bhangra Dhol Chaal", "Dhol + Chimta Kit", "Tumbi Pulse", "Bhangra Architect"):
            s.create_bhangra_architect_track()
            self._rename_selected(preset)
        elif preset in PRESETS_BY_PACK["Latin / Caribbean"]:
            genre = (DrumGenre.moombahton if "Moombahton" in preset else DrumGenre.moombah if "Moombah" in preset
                     else DrumGenre.reggaeton332 if "3-3-2" in preset else DrumGenre.dembow)
            s.create_bailaton_track(genre)
            self._rename_selected(preset)
            s.workspace = Workspace.step
        elif preset in PRESETS_BY_PACK["Bass"]:
            s.add_track(InstrumentKind.lemmingBass, name=preset)
            s.workspace = Workspace.arrangement
        elif preset in PRESETS_BY_PACK["Synths"]:
            s.add_track(InstrumentKind.oscillatron if preset == "Oscillatron Lead" else InstrumentKind.analog,
                        name=preset)
            s.workspace = Workspace.arrangement
        elif preset in PRESETS_BY_PACK["Guitars"]:
            t = s.add_track(InstrumentKind.guitar, name=preset)
            fx = {"Amped Clean Guitar": DeviceKind.amp, "Tube Drive Guitar": DeviceKind.dynamicTube,
                  "Pedal Board": DeviceKind.pedal}[preset]
            s.add_effect_to_track(fx, t)
        elif preset == "Sidechain Pad":
            t = s.add_track(InstrumentKind.analog, name=preset)
            s.add_effect_to_track(DeviceKind.compressor, t)
        elif preset == "Tape Stop FX":
            s.add_effect_to_selected_or_new(DeviceKind.beatRepeat)
        elif preset == "Vocal Chop Rack":
            s.add_effect_to_selected_or_new(DeviceKind.audioEffectRack)
        elif preset == "Hybrid Space Send":
            s.add_effect_to_selected_or_new(DeviceKind.hybridReverb)
        elif preset == "Choose/Scan User Library…":
            choose_user_library(self, s)
        elif preset == "Import Audio Clip…":
            import_media_dialog(self, s)

    def _rename_selected(self, name):
        t = self.state.selected_track
        if t is not None:
            self.state.rename_track(t, name)


def choose_user_library(parent, state) -> None:
    start = state.settings.str("userLibraryFolder") or ""
    folder = QFileDialog.getExistingDirectory(parent, "Choose User Library Folder", start)
    if folder:
        state.choose_user_library(folder)


def import_media_dialog(parent, state) -> None:
    files, _ = QFileDialog.getOpenFileNames(parent, "Import Audio / MIDI", "", AUDIO_FILTER)
    for f in files:
        state.import_media_file(f)


# =========================================================================== Tracks

class TrackRow(Tile):
    def __init__(self, state, track, parent=None):
        super().__init__(parent, alpha=0.45, radius=7)
        self.state = state
        self.track = track
        self.hover_enabled = True
        self.setAcceptDrops(True)
        self._press: QPoint | None = None
        self._drop_line = False
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 5, 6, 5)
        lay.setSpacing(7)
        lay.addWidget(ColorBar(track.color, 5, 28))
        col = QVBoxLayout()
        col.setSpacing(0)
        self.name = ElidedLabel(track.name, Qt.ElideRight)
        self.name.setFont(ui_font(9.5, QFont.DemiBold))
        col.addWidget(self.name)
        group = state.project.group(track.group_id) if track.group_id else None
        sub = track.kind.value + (f" · {group.name}" if group else "") + (" · ❄ frozen" if track.frozen else "")
        kl = ElidedLabel(sub, Qt.ElideRight)
        kl.setFont(ui_font(7.5))
        kl.setProperty("dim", True)
        col.addWidget(kl)
        lay.addLayout(col, 1)
        self.m = button("M", lambda: state.toggle_mute(track), "Mute", mini=True, checkable=True)
        self.s = button("S", lambda: state.toggle_solo(track), "Solo", mini=True, checkable=True)
        for b, on, col_ in ((self.m, track.mute, "#FF9F0A"), (self.s, track.solo, "#FFD60A")):
            b.setChecked(on)
            b.setFixedWidth(24)
            b.setFocusPolicy(Qt.NoFocus)
            if on:
                b.setStyleSheet(f"background: {col_}; color: black; font-weight: 700;")
            lay.addWidget(b)
        self.set_active(track.id in state.selected_track_ids)
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._press = e.position().toPoint()
            extend = bool(e.modifiers() & Qt.ShiftModifier)
            self.state.select_track(self.track, extending=extend)
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._press is not None and (e.position().toPoint() - self._press).manhattanLength() >= \
                QApplication.startDragDistance():
            self._press = None
            drag = QDrag(self)
            md = QMimeData()
            md.setText(TRACK_MIME_PREFIX + str(self.track.id))
            drag.setMimeData(md)
            drag.setPixmap(self.grab())
            drag.exec(Qt.MoveAction)

    def mouseReleaseEvent(self, e):
        self._press = None
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e):
        rename_track_prompt(self, self.state, self.track)

    def contextMenuEvent(self, e):
        s = self.state
        if self.track.id not in s.selected_track_ids:
            s.select_track(self.track)
        m = QMenu(self)
        m.addAction("Rename…", lambda: rename_track_prompt(self, s, self.track))
        m.addAction("Duplicate", lambda: s.duplicate_track(self.track))
        m.addSeparator()
        m.addAction("Group Selected Tracks", s.group_selected_tracks)
        m.addAction("Ungroup Selected Tracks", s.ungroup_selected_tracks)
        m.addSeparator()
        a = m.addAction("Delete", s.delete_selected_tracks if len(s.selected_track_ids) > 1
                        else (lambda: s.delete_track(self.track)))
        a.setEnabled(len(s.project.tracks) > 1)
        m.exec(e.globalPos())

    def dragEnterEvent(self, e):
        if e.mimeData().hasText() and e.mimeData().text().startswith(TRACK_MIME_PREFIX):
            e.acceptProposedAction()
            self.tint = None
            self.set_active(True)

    def dragLeaveEvent(self, e):
        self.set_active(self.track.id in self.state.selected_track_ids)

    def dropEvent(self, e):
        text = e.mimeData().text()
        try:
            tid = uuid.UUID(text[len(TRACK_MIME_PREFIX):])
        except ValueError:
            return
        e.acceptProposedAction()
        if tid != self.track.id:
            QTimer.singleShot(0, lambda: self.state.move_track(tid, self.track.id))


def rename_track_prompt(parent, state, track) -> None:
    from .dialogs import prompt_text
    name = prompt_text(parent, "Rename Track", "Track name:", track.name)
    if name:
        state.rename_track(track, name)


class TracksPage(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        add_menu = QMenu(self)
        for kind in InstrumentKind:
            add_menu.addAction(kind.value, lambda k=kind: state.add_track(k))
        add_menu.addSeparator()
        add_menu.addAction("Return Bus", state.add_return_bus)
        head = hbox(label("TRACKS", caption=True), "stretch", menu_button("＋ Add", add_menu, small=True),
                    margins=(10, 8, 10, 8))
        lay.addLayout(head)
        lay.addWidget(Divider())
        self.scroll = ScrollPage(self, margins=(8, 8, 8, 8), spacing=6)
        lay.addWidget(self.scroll, 1)
        lay.addWidget(Divider())
        tip = label("Tip: drag track rows to reorder. Shift-click selects a range; right-click to group, "
                    "ungroup or delete.", dim=True, pt=7.5, wrap=True)
        tip.setContentsMargins(10, 8, 10, 8)
        lay.addWidget(tip)
        self._pending = False
        self._rows: list[TrackRow] = []
        for sig in (state.project_changed, state.mixer_changed):
            sig.connect(self.schedule)
        state.selection_changed.connect(self._selection)
        self.rebuild()

    def _selection(self):
        # Restyle in place (a rebuild would delete the row under the mouse and break drag-reorder).
        ids = [t.id for t in self.state.project.tracks]
        if ids != [r.track.id for r in self._rows]:
            self.schedule()
            return
        for r in self._rows:
            r.set_active(r.track.id in self.state.selected_track_ids)

    def schedule(self):
        if not self._pending:
            self._pending = True
            QTimer.singleShot(0, self.rebuild)

    def rebuild(self):
        self._pending = False
        body = self.scroll.body
        clear_layout(body)
        self._rows = []
        for t in self.state.project.tracks:
            row = TrackRow(self.state, t)
            self._rows.append(row)
            body.addWidget(row)
        body.addStretch(1)


# =========================================================================== Splice mini

def splice_row(state, sample, compact: bool = True) -> DragTile:
    t = DragTile(SPLICE_PREFIX + str(sample.id), alpha=0.45)
    t.setToolTip("Drag into Arrangement or a Step Sequencer slot. Double-click to download + import.")
    lay = QVBoxLayout(t)
    lay.setContentsMargins(8, 6, 8, 6)
    lay.setSpacing(1)
    name = ElidedLabel(sample.name, Qt.ElideRight)
    name.setFont(ui_font(9, QFont.DemiBold))
    lay.addWidget(name)
    bits = [b for b in (sample.pack_name, f"{sample.bpm} BPM" if sample.bpm else None, sample.key,
                        sample.sound_type) if b]
    sub = ElidedLabel(" · ".join(bits) or "Splice sample", Qt.ElideRight)
    sub.setFont(ui_font(7.5))
    sub.setProperty("dim", True)
    lay.addWidget(sub)
    t.doubleClicked.connect(lambda: state.download_and_import_splice(sample))
    return t


class SpliceMiniPage(ScrollPage):
    fullBrowserRequested = Signal()

    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self.body.addLayout(hbox(label("⊞ Splice", headline=True), "stretch",
                                 button("Connect", state.connect_splice, small=True)))
        self.query = QLineEdit("124 bpm tech house loop")
        self.query.setPlaceholderText("Search samples…")
        self.query.returnPressed.connect(self._search)
        self.body.addWidget(self.query)
        self.spinner = Spinner()
        self.spinner.hide()
        self.body.addLayout(hbox(button("Search", self._search, small=True), self.spinner,
                                 button("Full Browser", self._full, small=True), "stretch"))
        self.status = label("", dim=True, pt=8, wrap=True)
        self.body.addWidget(self.status)
        self.body.addWidget(Divider())
        self.results = vbox(spacing=5)
        self.body.addLayout(self.results)
        self.body.addStretch(1)
        state.splice_changed.connect(self.refresh)
        self.refresh()

    def _search(self):
        q = self.query.text().strip()
        if q:
            self.state.search_splice(q)

    def _full(self):
        self.state.inspector = InspectorTab.splice
        self.fullBrowserRequested.emit()

    def refresh(self):
        s = self.state
        st = s.splice_status
        self.status.setText(st)
        set_prop(self.status, "warn", st.startswith("⚠"))
        self.spinner.setVisible(st.startswith("Searching") or st.startswith("Connecting") or
                                st.startswith("Downloading"))
        clear_layout(self.results)
        if not s.splice_results:
            self.results.addWidget(label("Results appear here. Drag samples into Arrangement or Step Sequencer "
                                         "slots.", dim=True, pt=8, wrap=True))
        for sample in list(s.splice_results)[:10]:
            self.results.addWidget(splice_row(s, sample))


# =========================================================================== User samples

class SampleRow(DragTile):
    def __init__(self, state, item, root: str | None, parent=None):
        super().__init__(SAMPLE_PREFIX + item.path, urls=[item.path], parent=parent, alpha=0.45)
        self.state = state
        self.item = item
        from ..integrations.library import UserLibraryMediaKind
        self.is_midi = item.kind is UserLibraryMediaKind.midi
        self.setToolTip("Drag into Arrangement or onto a track. Preview auditions without adding a Step "
                        "Sequencer layer.")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(7, 5, 7, 5)
        lay.setSpacing(7)
        icon = {"One-shots": "∿", "Loops": "↻", "MIDI": "♫"}.get(item.kind.value, "∿")
        ic = label(icon)
        ic.setFixedWidth(16)
        lay.addWidget(ic)
        col = QVBoxLayout()
        col.setSpacing(0)
        n = ElidedLabel(item.name, Qt.ElideRight)
        n.setFont(ui_font(9, QFont.Medium))
        col.addWidget(n)
        parts = [item.kind.value] + ([f"{int(item.detected_tempo)} BPM"] if item.detected_tempo else []) + \
            [Path(item.path).parent.name]
        sub = ElidedLabel(" · ".join(parts), Qt.ElideRight)
        sub.setFont(ui_font(7.5))
        sub.setProperty("dim", True)
        col.addWidget(sub)
        lay.addLayout(col, 1)
        self.preview_btn = button("Preview", self._toggle_preview, mini=True)
        self.preview_btn.setFocusPolicy(Qt.NoFocus)
        lay.addWidget(self.preview_btn)
        add = button("Add MIDI" if self.is_midi else "Add Clip", self._add, mini=True)
        add.setFocusPolicy(Qt.NoFocus)
        lay.addWidget(add)
        self.doubleClicked.connect(lambda: self.state.preview_library_item(self.item))
        self.sync()

    def previewing(self) -> bool:
        return getattr(self.state, "user_library_previewing", None) == self.item.id

    def sync(self):
        on = self.previewing()
        self.preview_btn.setText("Stop" if on else "Preview")
        self.set_active(on)

    def _toggle_preview(self):
        if self.previewing():
            self.state.stop_library_preview()
        else:
            self.state.preview_library_item(self.item)
        self.state.library_changed.emit()

    def _add(self):
        if self.is_midi:
            self.state.import_midi_file(self.item.path, self.state.selected_track)
        else:
            self.state.import_audio_file(self.item.path, original_tempo=self.item.detected_tempo)

    def contextMenuEvent(self, e):
        from ..core.platform import reveal_in_explorer
        m = QMenu(self)
        m.addAction("Preview", lambda: self.state.preview_library_item(self.item))
        m.addAction("Add MIDI Clip" if self.is_midi else "Add Audio Clip", self._add)
        if not self.is_midi:
            m.addAction("Add as Sequencer Layer", lambda: self.state.add_sample_layer(self.item.path))
        m.addSeparator()
        m.addAction("Reveal in Explorer", lambda: reveal_in_explorer(self.item.path))
        m.exec(e.globalPos())


class SamplesPage(QWidget):
    ROW_LIMIT = 150

    def __init__(self, state, parent=None):
        super().__init__(parent)
        from ..integrations.library import UserLibraryMediaKind
        from ..integrations.open_samples import OpenSampleSource
        self.state = state
        self.kinds = list(UserLibraryMediaKind)
        self.kind = UserLibraryMediaKind.oneShot
        self.expanded: set[str] = {"__root__"}
        self._rows: list[SampleRow] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(7)
        om = QMenu(self)
        for src in OpenSampleSource:
            a = om.addAction(src.title, lambda s_=src: state.download_open_sample_library(s_))
            a.setToolTip(src.license_note)
        om.setToolTipsVisible(True)
        self.rescan_btn = button("Rescan", state.scan_user_library, small=True)
        lay.addWidget(label("▤ User Samples", headline=True))
        lay.addLayout(hbox(button("Choose…", lambda: choose_user_library(self, state), small=True), self.rescan_btn,
                           "stretch", menu_button("⇣ Open Samples", om, "Download an optional open sample library",
                                                  small=True)))
        self.folder = ElidedLabel("", Qt.ElideMiddle)
        self.folder.setFont(ui_font(7.5))
        self.folder.setProperty("dim", True)
        lay.addWidget(self.folder)
        self.spinner = Spinner()
        self.scan_status = label("", dim=True, pt=7.5, wrap=True)
        lay.addLayout(hbox(self.spinner, self.scan_status))
        self.preview_status = label("", dim=True, pt=7.5, wrap=True)
        lay.addWidget(self.preview_status)
        self.open_status = label("", dim=True, pt=7.5, wrap=True)
        lay.addWidget(self.open_status)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search one-shots, loops, MIDIs, folders…")
        self.search.setClearButtonEnabled(True)
        lay.addWidget(self.search)
        self.kind_bar = SegmentedBar([k.value for k in self.kinds], stretch=False)
        self.kind_bar.set_current(0)
        self.kind_bar.currentChanged.connect(self._kind_changed)
        lay.addWidget(self.kind_bar)
        lay.addLayout(hbox(button("Expand All", self._expand_all, mini=True),
                           button("Collapse", self._collapse_all, mini=True), "stretch",
                           label("Drag into Arrangement", dim=True, pt=7.5)))
        self.scroll = ScrollPage(self, margins=(0, 0, 0, 0), spacing=7)
        lay.addWidget(self.scroll, 1)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(180)
        self._debounce.timeout.connect(self.rebuild)
        self.search.textChanged.connect(lambda _t: self._debounce.start())
        self._items_sig = None
        state.library_changed.connect(self._on_library)
        state.settings_changed.connect(self._on_library)
        self.refresh_status()
        self.rebuild()

    def showEvent(self, e):
        super().showEvent(e)
        if self.state.settings.str("userLibraryFolder") and not self.state.user_library_items and \
                not self.state.user_library_scanning:
            self.state.scan_user_library()

    def _kind_changed(self, i):
        self.kind = self.kinds[i]
        self.rebuild()

    def _on_library(self):
        self.refresh_status()
        sig = (id(self.state.user_library_items), len(self.state.user_library_items),
               self.state.settings.str("userLibraryFolder"))
        if sig != self._items_sig:
            self._debounce.start()
        else:
            for r in self._rows:
                try:
                    r.sync()
                except RuntimeError:
                    pass

    def refresh_status(self):
        s = self.state
        root = s.settings.str("userLibraryFolder")
        self.folder.setText(f"📁 {root}" if root else "")
        self.folder.setVisible(bool(root))
        self.rescan_btn.setEnabled(bool(root))
        self.spinner.setVisible(bool(s.user_library_scanning))
        self.scan_status.setText(s.user_library_status)
        ps = s.user_library_preview_status
        self.preview_status.setText(ps)
        set_prop(self.preview_status, "warn", ps.startswith("⚠"))
        self.open_status.setText(s.open_sample_status)

    def _filtered(self):
        from ..integrations.library import filter_items
        root = self.state.settings.str("userLibraryFolder") or None
        return filter_items(self.state.user_library_items, self.kind, self.search.text().strip(), root)

    def _expand_all(self):
        from ..integrations.library import folder_buckets
        root = self.state.settings.str("userLibraryFolder") or None
        self.expanded = {b.id for b in folder_buckets(self._filtered(), root)}
        self.rebuild()

    def _collapse_all(self):
        self.expanded = set()
        self.rebuild()

    def rebuild(self):
        from ..integrations.library import folder_buckets
        s = self.state
        self._items_sig = (id(s.user_library_items), len(s.user_library_items), s.settings.str("userLibraryFolder"))
        root = s.settings.str("userLibraryFolder") or None
        body = self.scroll.body
        clear_layout(body)
        self._rows = []
        items = self._filtered()
        searching = bool(self.search.text().strip())
        for bucket in folder_buckets(items, root):
            icon = "⛁" if bucket.id == "__root__" else "📁"

            def build(layout, bucket=bucket):
                for item in bucket.items[:self.ROW_LIMIT]:
                    row = SampleRow(s, item, root)
                    row.setContentsMargins(max(0, bucket.depth) * 10, 0, 0, 0)
                    self._rows.append(row)
                    layout.addWidget(row)
                if len(bucket.items) > self.ROW_LIMIT:
                    layout.addWidget(label(f"… {len(bucket.items) - self.ROW_LIMIT} more — refine the search to "
                                           "narrow this folder.", dim=True, pt=7.5))

            c = Collapsible(bucket.title, bucket.subtitle, str(len(bucket.items)), icon, build,
                            expanded=searching or bucket.id in self.expanded)
            c.toggled.connect(lambda on, bid=bucket.id: (self.expanded.add(bid) if on else self.expanded.discard(bid)))
            body.addWidget(c)
        if not items:
            body.addWidget(label(f"No {self.kind.value.lower()} found. Choose your User Library folder, rescan, "
                                 "or switch type.", dim=True, pt=8.5, wrap=True))
        body.addStretch(1)


# =========================================================================== Sounds

class SoundsPage(ScrollPage):
    openSoundAgent = Signal()

    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self.body.addWidget(label("∿ Describe a Sound", headline=True))
        self.body.addWidget(label("Quick access to the sound agent. Select an instrument track first.",
                                  dim=True, pt=8, wrap=True))
        self.prompt = QPlainTextEdit("warm Juno-style pluck with short decay")
        self.prompt.setPlaceholderText("Describe a synth patch…")
        self.prompt.setFixedHeight(84)
        self.body.addWidget(self.prompt)
        self.body.addLayout(hbox(button("✧ Open Sound Agent", self._open, accent=True), "stretch"))
        self.body.addStretch(1)

    def _open(self):
        self.state.sound_prompt_draft = self.prompt.toPlainText().strip()
        self.state.inspector = InspectorTab.describe
        self.openSoundAgent.emit()


# =========================================================================== Drum pads

class PadsPage(ScrollPage):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        from ..integrations.controller_presets import PRESETS
        from ..midi.drumpads import DrumPadPreset
        self.state = state
        self.body.addLayout(hbox(label("▩ Drum Pads", headline=True), "stretch",
                                 button("New Drum Track", lambda: state.add_track(InstrumentKind.drums),
                                        small=True)))
        self.preset = QComboBox()
        for p in DrumPadPreset:
            self.preset.addItem(p.value)
        self.preset.activated.connect(lambda i: state.set_drum_pad_preset(list(DrumPadPreset)[i].value))
        self.controller = QComboBox()
        self.controller.addItem("Controller profile…")
        for cp in PRESETS:
            self.controller.addItem(cp.display_name, cp.id)
        self.controller.activated.connect(self._controller)
        self.body.addLayout(hbox(label("Controller", dim=True, pt=8.5), self.preset, 1))
        self.body.addWidget(self.controller)
        self.transpose = QSpinBox()
        self.transpose.setRange(-48, 48)
        self.transpose.setSuffix(" semitones")
        self.transpose.valueChanged.connect(lambda v: state.set_drum_pad_transpose(v))
        self.body.addLayout(hbox(label("Transpose", dim=True, pt=8.5), self.transpose, "stretch"))
        self.learn_voice = QComboBox()
        for v in DrumVoiceID:
            self.learn_voice.addItem(v.label)
        self.learn_btn = button("Learn Pad", self._learn, small=True, checkable=True)
        self.body.addLayout(hbox(label("Learn", dim=True, pt=8.5), self.learn_voice, self.learn_btn))
        self.last_hit = label("", dim=True, pt=8.5)
        self.body.addWidget(self.last_hit)
        grid = QGridLayout()
        grid.setSpacing(8)
        self.pads: dict[DrumVoiceID, QPushButton] = {}
        for i, v in enumerate(DrumVoiceID):
            b = QPushButton(f"{v.label}\nMIDI {v.midi_note}")
            b.setMinimumHeight(48)
            b.setMinimumWidth(0)
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            b.setStyleSheet("padding: 2px;")
            b.setFont(ui_font(7.5, QFont.Bold))
            b.setToolTip(f"Preview {v.label}; external pads trigger the mapped MIDI note")
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(lambda _=False, v=v: state.trigger_drum_pad(v))
            grid.addWidget(b, i // 4, i % 4)
            self.pads[v] = b
        self.body.addLayout(grid)
        self.body.addWidget(Divider())
        self.body.addWidget(label("CURRENT MAP", caption=True))
        self.map_layout = vbox(spacing=4)
        self.body.addLayout(self.map_layout)
        self.body.addWidget(label("Arm/select a Drum Machine track, then hit MPK Mini / ATOM pads. Drum tracks bypass "
                                  "scale-snap so pads trigger the intended one-shots.", dim=True, pt=7.5, wrap=True))
        self.body.addStretch(1)
        state.midi_changed.connect(self.refresh)
        state.settings_changed.connect(self.refresh)
        self.refresh()

    def _controller(self, i):
        from ..integrations.controller_presets import preset_by_id
        from ..midi.drumpads import DrumPadPreset, generate_custom_map
        pid = self.controller.itemData(i)
        cp = preset_by_id(pid) if pid else None
        if cp is None:
            return
        if cp.id.startswith("akai-mpk"):
            self.state.set_drum_pad_preset(DrumPadPreset.mpkMini.value)
        elif cp.id == "presonus-atom":
            self.state.set_drum_pad_preset(DrumPadPreset.generalMIDI.value)
        else:
            self.state.settings.set("drumPadCustomMapText", generate_custom_map(dict(cp.pad_notes)))
            self.state.set_drum_pad_preset(DrumPadPreset.custom.value)
        self.state.set_status(f"Drum pads → {cp.display_name}: {cp.notes}")

    def _learn(self):
        voice = list(DrumVoiceID)[self.learn_voice.currentIndex()]
        self.state.set_drum_pad_learn(self.learn_btn.isChecked(), voice)

    def refresh(self):
        from ..midi.drumpads import DrumPadPreset, assignments, custom_text_from_settings
        s = self.state
        preset = DrumPadPreset.from_raw(s.settings.str("drumPadPreset"))
        self.preset.setCurrentIndex(list(DrumPadPreset).index(preset))
        self.transpose.blockSignals(True)
        self.transpose.setValue(s.settings.int("drumPadTranspose"))
        self.transpose.blockSignals(False)
        self.learn_btn.blockSignals(True)
        self.learn_btn.setChecked(bool(s.drum_pad_learn_mode))
        self.learn_btn.setText("Hit a pad…" if s.drum_pad_learn_mode else "Learn Pad")
        self.learn_btn.blockSignals(False)
        self.last_hit.setText(s.drum_pad_last_hit)
        acc = T.current().accent
        for v, b in self.pads.items():
            hit = v.label in s.drum_pad_last_hit
            b.setStyleSheet("padding: 2px;" + (f"background: rgba({acc.red()},{acc.green()},{acc.blue()},0.30);"
                                                if hit else ""))
        clear_layout(self.map_layout)
        rows = assignments(preset, custom_text_from_settings(s.settings), s.settings.int("drumPadTranspose"))
        if not rows:
            self.map_layout.addWidget(label("No pad assignments. Use Learn Pad or switch presets.", dim=True, pt=8))
        for a in rows[:32]:
            t = Tile(alpha=0.45, radius=6)
            tl = QHBoxLayout(t)
            tl.setContentsMargins(8, 4, 8, 4)
            tl.addWidget(label(f"Note {a.note}", pt=8.5, mono=True, weight=QFont.DemiBold))
            tl.addStretch(1)
            tl.addWidget(label(a.voice.label, dim=True, pt=8.5))
            self.map_layout.addWidget(t)


# =========================================================================== FX / Plugins

class EffectsPage(QWidget):
    backRequested = Signal()

    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self.expanded_devices: set[str] = {t for t, _ in categorized_browser_sections()}
        self.expanded_plugins: set[str] | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)
        back = button("‹ Library", self.backRequested.emit, "Back to Library categories", small=True, flat=True)
        lay.addLayout(hbox(back, label("⧉ FX / Plugins", headline=True), "stretch",
                           button("Scan", state.scan_plugins, "Scan VST3 / CLAP folders", small=True)))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search VST3, CLAP, built-in FX…")
        self.search.setClearButtonEnabled(True)
        lay.addWidget(self.search)
        lay.addLayout(hbox(button("Expand", self._expand, mini=True), button("Collapse", self._collapse, mini=True),
                           "stretch", label("Drag onto tracks / racks", dim=True, pt=7.5)))
        self.scroll = ScrollPage(self, margins=(0, 0, 0, 0), spacing=8)
        lay.addWidget(self.scroll, 1)
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(180)
        self._debounce.timeout.connect(self.rebuild)
        self.search.textChanged.connect(lambda _t: self._debounce.start())
        state.plugins_changed.connect(self.rebuild)
        self.rebuild()

    # -- data --------------------------------------------------------------------------

    def _device_sections(self):
        q = self.search.text().strip().lower()
        out = []
        for title, kinds in categorized_browser_sections():
            if q:
                kinds = [k for k in kinds if q in k.value.lower() or q in k.role.lower() or
                         q in k.browser_category.lower()]
            if kinds:
                out.append((title, kinds))
        return out

    def _plugin_buckets(self):
        q = self.search.text().strip().lower()
        plugins = list(getattr(self.state, "discovered_plugins", []) or [])
        if q:
            plugins = [p for p in plugins if q in p.name.lower() or q in (p.manufacturer or "").lower() or
                       q in p.format.value.lower() or q in p.role.value.lower() or q in (p.path or "").lower()]
        groups: dict[str, list] = {}
        for p in plugins:
            maker = (p.manufacturer or "").strip() or "Unknown Developer"
            groups.setdefault(f"{p.format.value} · {p.role.value} · {maker}", []).append(p)
        return sorted(((k, sorted(v, key=lambda p: p.name.casefold())) for k, v in groups.items()),
                      key=lambda kv: kv[0].casefold())

    def _expand(self):
        self.expanded_devices = {t for t, _ in self._device_sections()}
        self.expanded_plugins = {k for k, _ in self._plugin_buckets()}
        self.rebuild()

    def _collapse(self):
        self.expanded_devices = set()
        self.expanded_plugins = set()
        self.rebuild()

    # -- ui ----------------------------------------------------------------------------

    def rebuild(self):
        body = self.scroll.body
        clear_layout(body)
        searching = bool(self.search.text().strip())
        body.addWidget(label("BUILT-IN DEVICES", caption=True))
        for title, kinds in self._device_sections():
            c = Collapsible(title, "", str(len(kinds)), "",
                            lambda layout, kinds=kinds: [layout.addWidget(self._device_row(k)) for k in kinds],
                            expanded=searching or title in self.expanded_devices, caption_style=True)
            c.toggled.connect(lambda on, t=title: (self.expanded_devices.add(t) if on
                                                    else self.expanded_devices.discard(t)))
            body.addWidget(c)
        body.addWidget(Divider())
        status = label(self.state.plugin_scan_status, dim=True, pt=7.5)
        body.addLayout(hbox(label("SCANNED PLUGINS", caption=True), "stretch", status))
        buckets = self._plugin_buckets()
        if self.expanded_plugins is None:
            self.expanded_plugins = {k for k, _ in buckets[:4]}
        if not buckets:
            body.addWidget(label("No scanned plugins yet. Scan looks in the VST3 and CLAP folders (plus any folders "
                                 "added in Settings › Plug-ins). VST3 plug-ins are hosted in-process; use the "
                                 "Generic Controls window when a plug-in has no editor.", dim=True, pt=8, wrap=True))
        for key, plugins in buckets:
            c = Collapsible(key, f"{len(plugins)} plug-in{'' if len(plugins) == 1 else 's'}", "", "⚙",
                            lambda layout, plugins=plugins: [layout.addWidget(self._plugin_row(p)) for p in plugins],
                            expanded=searching or key in self.expanded_plugins)
            c.toggled.connect(lambda on, k=key: (self.expanded_plugins.add(k) if on
                                                  else self.expanded_plugins.discard(k)))
            body.addWidget(c)
        body.addStretch(1)

    def _device_row(self, kind: DeviceKind) -> DragTile:
        t = DragTile(EFFECT_PREFIX + kind.value, alpha=0.45)
        t.setObjectName(f"device-row:{kind.name}")
        t.setToolTip("Drag onto an arrangement track, device rack or mixer slot")
        lay = QHBoxLayout(t)
        lay.setContentsMargins(7, 5, 7, 5)
        lay.setSpacing(7)
        ic = label(device_glyph(kind))
        ic.setFixedWidth(16)
        lay.addWidget(ic)
        col = QVBoxLayout()
        col.setSpacing(0)
        col.addWidget(label(kind.value, pt=9, weight=QFont.Medium))
        sub = ElidedLabel(f"{kind.role} · {kind.implementation_status}", Qt.ElideRight)
        sub.setFont(ui_font(7.5))
        sub.setProperty("dim", True)
        col.addWidget(sub)
        lay.addLayout(col, 1)
        drag = label("Drag", dim=True, pt=7, bold=True)
        lay.addWidget(drag)
        add = button("Add", lambda k=kind: self.add_effect(k), mini=True)
        add.setObjectName("add")
        add.setFocusPolicy(Qt.NoFocus)
        lay.addWidget(add)
        t.contextMenuEvent = lambda e, k=kind: self._device_menu(e, k)
        return t

    def _device_menu(self, e, kind):
        m = QMenu(self)
        m.addAction("Add to Selected Track", lambda: self.add_effect(kind))
        if self.state.selected_audio_clip is not None and kind.role in ("Audio Effect", "Analyzer"):
            m.addAction("Add to Selected Clip", lambda: self.state.add_effect_to_clip(kind,
                                                                                     self.state.selected_audio_clip))
        m.addSeparator()
        m.addAction("Reveal Target: Arrangement", lambda: setattr(self.state, "workspace", Workspace.arrangement))
        m.addAction("Reveal Target: Devices", lambda: (setattr(self.state, "detail_deck", DetailDeck.devices),
                                                       setattr(self.state, "workspace", Workspace.arrangement)))
        m.exec(e.globalPos())

    def add_effect(self, kind: DeviceKind):
        self.state.add_effect_to_selected_or_new(kind)
        self.state.detail_deck = DetailDeck.devices

    def _plugin_row(self, plugin) -> DragTile:
        t = DragTile(PLUGIN_PREFIX + plugin.id, alpha=0.38)
        t.setToolTip(plugin.path or plugin.name)
        lay = QHBoxLayout(t)
        lay.setContentsMargins(7, 5, 7, 5)
        lay.setSpacing(7)
        ic = label("≋" if plugin.role is PluginRole.effect else "⌨")
        ic.setFixedWidth(16)
        lay.addWidget(ic)
        col = QVBoxLayout()
        col.setSpacing(1)
        name = ElidedLabel(plugin.name, Qt.ElideRight)
        name.setFont(ui_font(9, QFont.Medium))
        col.addLayout(hbox(name, label(plugin.format.value, pt=7, mono=True, bold=True)))
        sub = ElidedLabel(f"{plugin.manufacturer or 'Unknown Developer'} · {plugin.role.value}", Qt.ElideRight)
        sub.setFont(ui_font(7.5))
        sub.setProperty("dim", True)
        col.addWidget(sub)
        lay.addLayout(col, 1)
        add = button("Add", lambda p=plugin: self.state.drop_plugin(p, self.state.selected_track), mini=True)
        add.setFocusPolicy(Qt.NoFocus)
        lay.addWidget(add)

        def menu(e, p=plugin):
            from ..core.platform import reveal_in_explorer
            m = QMenu(self)
            m.addAction("Add / Assign to Selected Track", lambda: self.state.drop_plugin(p, self.state.selected_track))
            m.addAction("Add to New Track", lambda: self.state.drop_plugin(p, None))
            if p.path:
                m.addAction("Reveal in Explorer", lambda: reveal_in_explorer(p.path))
            m.exec(e.globalPos())
        t.contextMenuEvent = menu
        return t


# =========================================================================== panel

class BrowserPanel(QWidget):
    """Left column content (the card around it is created by MainWindow)."""

    spliceFullBrowser = Signal()
    soundAgentRequested = Signal()

    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.tabs = SegmentedBar(BROWSER_TABS, spacing=2, font_pt=9, wrap=True)
        wrap = QWidget()
        wl = QHBoxLayout(wrap)
        wl.setContentsMargins(8, 8, 8, 8)
        wl.addWidget(self.tabs)
        lay.addWidget(wrap)
        lay.addWidget(Divider())
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)
        self._pages: dict[int, QWidget] = {}
        self.tabs.currentChanged.connect(self.show_tab)
        self.show_tab(0)

    def page(self, name: str) -> QWidget:
        i = BROWSER_TABS.index(name)
        if i not in self._pages:
            self._create(i)
        return self._pages[i]

    def _create(self, i: int):
        name = BROWSER_TABS[i]
        s = self.state
        if name == "Library":
            w = LibraryPage(s)
        elif name == "Tracks":
            w = TracksPage(s)
        elif name == "Splice":
            w = SpliceMiniPage(s)
            w.fullBrowserRequested.connect(self.spliceFullBrowser.emit)
        elif name == "Samples":
            w = SamplesPage(s)
        elif name == "Sounds":
            w = SoundsPage(s)
            w.openSoundAgent.connect(self.soundAgentRequested.emit)
        elif name == "Pads":
            w = PadsPage(s)
        else:
            w = EffectsPage(s)
            w.backRequested.connect(lambda: self.show_tab(0))
        shrink_combos(w)
        self._pages[i] = w
        self.stack.addWidget(w)

    def show_tab(self, i: int | str):
        if isinstance(i, str):
            i = BROWSER_TABS.index(i)
        if i not in self._pages:
            self._create(i)
        self.tabs.set_current(i)
        self.stack.setCurrentWidget(self._pages[i])
