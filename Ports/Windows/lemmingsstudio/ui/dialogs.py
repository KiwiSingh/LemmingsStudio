"""Modal dialogs: project setup (ProjectSetupSheet), export, stem split, text prompt."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QFont, QPainter
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog,
                               QLineEdit, QProgressBar, QSlider, QSpinBox, QVBoxLayout, QWidget)

from ..audio.export import ExportFormat, ExportOptions
from ..core import paths
from ..core.model import ProjectBitDepth, ProjectChannelFormat
from . import theme as T
from .shell_widgets import Divider, Tile, button, hbox, label, set_prop, ui_font

SAMPLE_RATES = [(44100.0, "44.1 kHz"), (48000.0, "48 kHz"), (88200.0, "88.2 kHz"), (96000.0, "96 kHz")]
BIT_DEPTHS = [("16", "16-bit PCM"), ("24", "24-bit PCM"), ("32f", "32-bit Float")]
MP3_KBPS = [128, 192, 256, 320]


class GlassDialog(QDialog):
    """QDialog with the themed gradient background."""

    def paintEvent(self, _e):
        p = QPainter(self)
        T.paint_background(p, QRectF(self.rect()))


def prompt_text(parent, title: str, prompt: str, text: str = "") -> str | None:
    value, ok = QInputDialog.getText(parent, title, prompt, QLineEdit.Normal, text)
    value = value.strip()
    return value if ok and value else None


# =========================================================================== project setup

class ProjectSetupDialog(GlassDialog):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self.setWindowTitle("New LemmingsStudio Project")
        self.setModal(True)
        self.setFixedWidth(540)
        p = state.project
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 24)
        lay.setSpacing(14)
        lay.addWidget(label("🐾 New LemmingsStudio Project", pt=16, bold=True))
        lay.addWidget(label("Set sample rate, bit depth, channel format, and default swing before you record or "
                            "import media.", dim=True, wrap=True))
        card = Tile(alpha=0.55, radius=12, stroke=True)
        form = QFormLayout(card)
        form.setContentsMargins(16, 14, 16, 14)
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(10)
        self.sample_rate = QComboBox()
        for sr, text in SAMPLE_RATES:
            self.sample_rate.addItem(text, sr)
        self._select_data(self.sample_rate, p.sample_rate, 1)
        form.addRow("Sample Rate", self.sample_rate)
        self.bit_depth = QComboBox()
        for bd in ProjectBitDepth:
            self.bit_depth.addItem(bd.value, bd)
        self.bit_depth.setCurrentIndex(list(ProjectBitDepth).index(p.bit_depth))
        form.addRow("Bit Depth", self.bit_depth)
        self.channels = QComboBox()
        for cf in ProjectChannelFormat:
            self.channels.addItem(cf.value, cf)
        self.channels.setCurrentIndex(list(ProjectChannelFormat).index(p.channel_format))
        form.addRow("Channel Format", self.channels)
        self.custom = QSpinBox()
        self.custom.setRange(1, 32)
        self.custom.setValue(max(1, min(32, int(p.custom_channel_count))))
        self.custom_label = label("Custom channels")
        form.addRow(self.custom_label, self.custom)
        self.swing = QSlider(Qt.Horizontal)
        self.swing.setRange(0, 75)
        self.swing.setValue(int(round(p.swing_amount * 100)))
        form.addRow("Project Swing", self.swing)
        self.swing_label = label("", dim=True, pt=8.5)
        form.addRow("", self.swing_label)
        lay.addWidget(card)
        self.status = label(state.project_setup_status, dim=True, pt=8.5, wrap=True)
        lay.addWidget(self.status)
        self.defaults_btn = button("Use Defaults", self.use_defaults)
        self.create_btn = button("Create Project", self.create, accent=True)
        self.create_btn.setDefault(True)
        lay.addLayout(hbox("stretch", self.defaults_btn, self.create_btn))
        self.channels.currentIndexChanged.connect(self._sync)
        self.swing.valueChanged.connect(self._sync)
        self._sync()

    @staticmethod
    def _select_data(combo: QComboBox, value, default_index: int = 0):
        for i in range(combo.count()):
            if abs(float(combo.itemData(i)) - float(value)) < 1:
                combo.setCurrentIndex(i)
                return
        combo.setCurrentIndex(default_index)

    def _sync(self):
        custom = ProjectChannelFormat(self.channels.currentData()) is ProjectChannelFormat.custom
        self.custom.setVisible(custom)
        self.custom_label.setVisible(custom)
        self.swing_label.setText(f"Project swing: {self.swing.value()}%")

    def values(self):
        return (float(self.sample_rate.currentData()), ProjectBitDepth(self.bit_depth.currentData()),
                ProjectChannelFormat(self.channels.currentData()),
                self.swing.value() / 100.0, self.custom.value())

    def use_defaults(self):
        self._select_data(self.sample_rate, 48000.0)
        self.bit_depth.setCurrentIndex(list(ProjectBitDepth).index(ProjectBitDepth.float32))
        self.channels.setCurrentIndex(list(ProjectChannelFormat).index(ProjectChannelFormat.stereo))
        self.create()

    def create(self):
        sr, bd, cf, swing, custom = self.values()
        self.state.confirm_project_setup(sr, bd, cf, swing, custom)
        self.accept()

    def reject(self):
        # Closing the sheet keeps the current format but marks setup as seen (macOS sheet dismiss).
        self.state.show_project_setup = False
        self.state.settings.set("hasSeenProjectSetup", True)
        super().reject()


# =========================================================================== export

class ExportDialog(GlassDialog):
    def __init__(self, state, parent: QWidget | None = None, fmt: ExportFormat | str | None = None,
                 stems: bool = False):
        super().__init__(parent)
        self.state = state
        self.setWindowTitle("Export Audio")
        self.setMinimumWidth(500)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 20)
        lay.setSpacing(12)
        lay.addWidget(label("⇪ Export", pt=15, bold=True))
        lay.addWidget(label("Offline render of the whole project (same engine as playback, +1 s reverb tail).",
                            dim=True, wrap=True))
        card = Tile(alpha=0.55, radius=12, stroke=True)
        form = QFormLayout(card)
        form.setContentsMargins(16, 14, 16, 14)
        form.setVerticalSpacing(9)
        self.format = QComboBox()
        for f in ExportFormat:
            self.format.addItem(f.value, f)
        if fmt is not None:
            f = fmt if isinstance(fmt, ExportFormat) else ExportFormat(fmt)
            self.format.setCurrentIndex(list(ExportFormat).index(f))
        form.addRow("Format", self.format)
        self.bit_depth = QComboBox()
        for key, text in BIT_DEPTHS:
            self.bit_depth.addItem(text, key)
        self.bit_depth.setCurrentIndex(1)
        self.bit_label = label("Bit depth")
        form.addRow(self.bit_label, self.bit_depth)
        self.kbps = QComboBox()
        for k in MP3_KBPS:
            self.kbps.addItem(f"{k} kbps", k)
        self.kbps.setCurrentIndex(len(MP3_KBPS) - 1)
        self.kbps_label = label("Bitrate")
        form.addRow(self.kbps_label, self.kbps)
        self.metronome = QCheckBox("Include metronome")
        self.metronome.setChecked(state.settings.bool("exportIncludesMetronome"))
        form.addRow("", self.metronome)
        self.normalize = QCheckBox("Normalize to −0.3 dBFS peak")
        form.addRow("", self.normalize)
        self.stems = QCheckBox("Export stems (one file per track, into a folder)")
        self.stems.setChecked(stems)
        form.addRow("", self.stems)
        lay.addWidget(card)
        self.note = label("", dim=True, pt=8, wrap=True)
        lay.addWidget(self.note)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        lay.addWidget(self.progress)
        self.status = label("", dim=True, pt=8.5, wrap=True, selectable=True)
        lay.addWidget(self.status)
        self.cancel_btn = button("Cancel Export", state.cancel_export)
        self.close_btn = button("Close", self.reject)
        self.export_btn = button("Export…", self.export, accent=True)
        self.export_btn.setDefault(True)
        lay.addLayout(hbox(self.cancel_btn, "stretch", self.close_btn, self.export_btn))
        self.format.currentIndexChanged.connect(self._sync)
        state.export_changed.connect(self._refresh_progress)
        self._sync()
        self._refresh_progress()

    def _sync(self):
        f = ExportFormat(self.format.currentData())
        lossy = f in (ExportFormat.mp3, ExportFormat.aac)
        self.bit_depth.setVisible(not lossy)
        self.bit_label.setVisible(not lossy)
        self.kbps.setVisible(lossy)
        self.kbps_label.setVisible(lossy)
        if f is ExportFormat.flac and self.bit_depth.currentData() == "32f":
            self.bit_depth.setCurrentIndex(1)
        self.note.setText("MP3 and AAC need ffmpeg (or lame for MP3) on PATH. WAV/AIFF/FLAC encode natively."
                          if lossy else "WAV / AIFF / FLAC encode natively. FLAC supports 16 or 24-bit.")

    def options(self) -> ExportOptions:
        return ExportOptions(format=ExportFormat(self.format.currentData()), bit_depth=self.bit_depth.currentData(),
                             mp3_kbps=int(self.kbps.currentData()), include_metronome=self.metronome.isChecked(),
                             normalize=self.normalize.isChecked())

    def default_path(self) -> Path:
        f = ExportFormat(self.format.currentData())
        from ..audio.export import safe_name
        folder = Path(self.state.settings.str("lastExportDirectory") or paths.RENDERS)
        return folder / f"{safe_name(self.state.project_display_name) or 'Untitled'}.{f.ext}"

    def export(self):
        opts = self.options()
        stems = self.stems.isChecked()
        default = self.default_path()
        try:
            default.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if stems:
            path = QFileDialog.getExistingDirectory(self, "Export Stems To Folder", str(default.parent))
        else:
            f = opts.format
            path, _ = QFileDialog.getSaveFileName(self, f"Export {f.value}", str(default),
                                                  f"{f.value} (*.{f.ext});;All files (*)")
            if path and not path.lower().endswith("." + f.ext):
                path += "." + f.ext
        if not path:
            return
        self.state.settings.set("lastExportDirectory", str(Path(path).parent if not stems else Path(path)))
        self.state.settings.set("exportIncludesMetronome", opts.include_metronome)
        self.start_export(path, opts, stems)

    def start_export(self, path: str, opts: ExportOptions, stems: bool):
        self.state.export_audio(path, opts, stems)
        self._refresh_progress()

    def _refresh_progress(self):
        s = self.state
        active = bool(s.export_active)
        self.progress.setVisible(active or s.export_progress >= 1.0)
        self.progress.setValue(int(s.export_progress * 1000))
        self.cancel_btn.setVisible(active)
        self.export_btn.setEnabled(not active)
        self.status.setText(s.export_status)
        set_prop(self.status, "warn", s.export_did_clip or s.export_status.startswith("⚠"))


# =========================================================================== stem split

class StemSplitDialog(GlassDialog):
    def __init__(self, state, clip=None, parent: QWidget | None = None):
        super().__init__(parent)
        from ..integrations.stems import StemBackend, StemModel
        self.state = state
        self.clip = clip or state.selected_audio_clip
        self.setWindowTitle("Stem Splitter")
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 20)
        lay.setSpacing(11)
        lay.addWidget(label("Stem Splitter (Demucs)", pt=15, bold=True))
        self.clip_label = label("", dim=True, wrap=True)
        lay.addWidget(self.clip_label)
        card = Tile(alpha=0.55, radius=12, stroke=True)
        form = QFormLayout(card)
        form.setContentsMargins(16, 14, 16, 14)
        form.setVerticalSpacing(9)
        self.backend = QComboBox()
        for b in StemBackend:
            self.backend.addItem(b.short_label, b.value)
            self.backend.setItemData(self.backend.count() - 1, b.label, Qt.ToolTipRole)
        cur = StemBackend.from_raw(state.settings.str("stemBackend"))
        self.backend.setCurrentIndex(list(StemBackend).index(cur))
        form.addRow("Backend", self.backend)
        self.backend_note = label("", dim=True, pt=8, wrap=True)
        form.addRow("", self.backend_note)
        self.model = QComboBox()
        for m in StemModel:
            self.model.addItem(m.label, m.value)
        form.addRow("Model", self.model)
        self.stem_host = QWidget()
        self.stem_row = QHBoxLayout(self.stem_host)
        self.stem_row.setContentsMargins(0, 0, 0, 0)
        self.stem_boxes: dict[str, QCheckBox] = {}
        form.addRow("Stems", self.stem_host)
        form.addRow("", hbox(button("All", lambda: self._set_all(True), mini=True),
                             button("None", lambda: self._set_all(False), mini=True), "stretch"))
        self.merge = QCheckBox("Merge selected stems to one audio track")
        self.merge.setChecked(state.stem_merge_to_single_track)
        self.submix = QCheckBox("Create submix group for stem tracks")
        self.submix.setChecked(state.stem_create_submix_group)
        form.addRow("", self.merge)
        form.addRow("", self.submix)
        lay.addWidget(card)
        lay.addWidget(label("htdemucs_6s adds guitar + piano stems. Official Demucs needs `pip install demucs` in the "
                            "Python selected in Settings › Diagnostics (or bundled runtime).", dim=True, pt=8,
                            wrap=True))
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        lay.addWidget(self.progress)
        self.status = label("", dim=True, pt=8.5, wrap=True, selectable=True)
        lay.addWidget(self.status)
        self.cancel_btn = button("Cancel", state.cancel_stem_split)
        self.start_btn = button("Start", self.start, accent=True)
        self.start_btn.setDefault(True)
        lay.addLayout(hbox(self.cancel_btn, "stretch", button("Close", self.reject), self.start_btn))
        self.model.currentIndexChanged.connect(self._rebuild_stems)
        self.backend.currentIndexChanged.connect(self._sync_backend)
        state.export_changed.connect(self._refresh)
        state.selection_changed.connect(self._refresh)
        self._rebuild_stems()
        self._sync_backend()
        self._refresh()

    def _sync_backend(self):
        from ..integrations.stems import StemBackend
        self.backend_note.setText(StemBackend(self.backend.currentData()).note)

    def _rebuild_stems(self):
        from ..integrations.stems import StemModel
        while self.stem_row.count():
            it = self.stem_row.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self.stem_boxes = {}
        for stem in StemModel(self.model.currentData()).stems:
            cb = QCheckBox(stem.title())
            cb.setChecked(stem in self.state.selected_stem_outputs or stem in ("guitar", "piano"))
            cb.toggled.connect(lambda _on: self._refresh())
            self.stem_row.addWidget(cb)
            self.stem_boxes[stem] = cb
        self.stem_row.addStretch(1)

    def _set_all(self, on: bool):
        for cb in self.stem_boxes.values():
            cb.setChecked(on)

    def selected_stems(self) -> set[str]:
        return {k for k, cb in self.stem_boxes.items() if cb.isChecked()}

    def _refresh(self):
        s = self.state
        clip = self.clip or s.selected_audio_clip
        self.clip_label.setText(f"Source clip: ‘{clip.display_name}’" if clip is not None else
                                "Select an audio clip in Arrangement first.")
        running = bool(s.stem_running)
        self.progress.setVisible(running or s.stem_progress > 0)
        self.progress.setValue(int(s.stem_progress * 1000))
        self.cancel_btn.setVisible(running)
        self.start_btn.setEnabled(not running and clip is not None and bool(self.selected_stems()))
        self.status.setText(s.stem_status)
        set_prop(self.status, "warn", s.stem_status.startswith("⚠"))

    def start(self):
        s = self.state
        clip = self.clip or s.selected_audio_clip
        if clip is None:
            return
        s.selected_stem_outputs = self.selected_stems()
        s.stem_merge_to_single_track = self.merge.isChecked()
        s.stem_create_submix_group = self.submix.isChecked()
        s.settings.set("stemBackend", self.backend.currentData())
        s.run_stem_split(clip, self.model.currentData(), self.backend.currentData())
        self._refresh()
