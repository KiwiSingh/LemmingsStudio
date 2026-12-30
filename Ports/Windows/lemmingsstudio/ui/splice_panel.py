"""Full Splice browser for the right dock (port of SpliceBrowserView / SpliceSampleRow in Panels.swift).

Search goes through the official Splice MCP server (AppState.search_splice); results are
draggable ("lemmings-splice-sample:<id>") into Arrangement / Step Sequencer. Preview streams
the sample's preview URL with QtMultimedia when available, otherwise opens the sample page.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLineEdit, QSpinBox, QVBoxLayout, QWidget

from ..app.devices import SPLICE_PREFIX
from . import theme as T
from .shell_widgets import (Divider, DragTile, ElidedLabel, Spinner, button, clear_layout, hbox, label, set_prop,
                            ui_font)

log = logging.getLogger(__name__)

TYPES = [("All", None), ("Loops", "loop"), ("One-shots", "oneshot")]


class _Previewer:
    """Single shared streaming preview (QMediaPlayer); falls back to the browser."""

    def __init__(self):
        self.player = None
        self.output = None
        self.current: str | None = None

    def _ensure(self) -> bool:
        if self.player is not None:
            return True
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
            self.player = QMediaPlayer()
            self.output = QAudioOutput()
            self.output.setVolume(0.8)
            self.player.setAudioOutput(self.output)
            return True
        except Exception as exc:  # noqa: BLE001
            log.info("QtMultimedia preview unavailable: %s", exc)
            return False

    def toggle(self, sample) -> bool:
        """Returns True when now playing `sample`."""
        url = sample.preview_url or sample.local_file_url
        if self.current == sample.id:
            self.stop()
            return False
        if url and self._ensure():
            qurl = QUrl(url) if "://" in url else QUrl.fromLocalFile(url)
            self.player.setSource(qurl)
            self.player.play()
            self.current = sample.id
            return True
        page = sample.page_url or (f"https://splice.com/sounds/search?q={sample.name}")
        QDesktopServices.openUrl(QUrl(page))
        return False

    def stop(self):
        if self.player is not None:
            self.player.stop()
        self.current = None


PREVIEW = _Previewer()


class SpliceSampleRow(DragTile):
    def __init__(self, state, sample, on_change, parent=None):
        super().__init__(SPLICE_PREFIX + str(sample.id), parent=parent, alpha=0.45, radius=8)
        self.state = state
        self.sample = sample
        self._on_change = on_change
        self.setToolTip("Drag into Arrangement or onto a Step Sequencer lane. Downloading may spend one Splice "
                        "credit.")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(9, 7, 9, 7)
        lay.setSpacing(3)
        name = ElidedLabel(sample.name, Qt.ElideRight)
        name.setFont(ui_font(9.5, QFont.DemiBold))
        meta = []
        if sample.bpm:
            meta.append(f"{sample.bpm} BPM")
        if sample.key:
            meta.append(sample.key)
        if sample.duration_text:
            meta.append(sample.duration_text)
        lay.addLayout(hbox(name, label("  ".join(meta), pt=7.5, mono=True, dim=True)))
        sub = ElidedLabel(sample.subtitle or "Splice sample", Qt.ElideRight)
        sub.setFont(ui_font(7.5))
        sub.setProperty("dim", True)
        lay.addWidget(sub)
        if sample.tags:
            tags = ElidedLabel("  ".join(f"#{t}" for t in sample.tags[:6]), Qt.ElideRight)
            tags.setFont(ui_font(7.5))
            tags.setStyleSheet(f"color: {T.current().focus};")
            lay.addWidget(tags)
        playing = PREVIEW.current == sample.id
        self.preview = button("■ Stop" if playing else "▶ Preview", self._preview, mini=True)
        self.set_active(playing)
        imp = button("Import", lambda: state.download_and_import_splice(sample), "Download + add to Arrangement",
                     mini=True)
        layer = button("→ Sequencer", lambda: state.download_splice_as_sequencer_layer(sample),
                       "Download + add as a Step Sequencer layer", mini=True)
        page = button("Open Page", self._open_page, mini=True)
        page.setEnabled(bool(sample.page_url))
        lay.addLayout(hbox(self.preview, imp, layer, "stretch", page))
        self.doubleClicked.connect(lambda: state.download_and_import_splice(sample))

    def _preview(self):
        PREVIEW.toggle(self.sample)
        self._on_change()

    def _open_page(self):
        if self.sample.page_url:
            QDesktopServices.openUrl(QUrl(self.sample.page_url))


class SpliceBrowserView(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 12)
        lay.setSpacing(8)
        lay.addLayout(hbox(label("⊞ Splice MCP", headline=True), "stretch",
                           button("Log in with Splice", state.splice_login, "Browser OAuth login", small=True),
                           button("Connect", state.connect_splice, small=True)))
        self.account = label("", dim=True, pt=8)
        lay.addWidget(self.account)
        self.spinner = Spinner()
        self.status = label("", dim=True, pt=8, wrap=True)
        lay.addLayout(hbox(self.spinner, self.status))
        self.query = QLineEdit("124 bpm tech house loop")
        self.query.setPlaceholderText("Search Splice sounds…")
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.search)
        lay.addLayout(hbox(self.query, button("Search", self.search, small=True, accent=True)))
        self.kind = QComboBox()
        for text, _v in TYPES:
            self.kind.addItem(text)
        self.kind.setCurrentIndex(1)
        self.bpm = QSpinBox()
        self.bpm.setRange(0, 300)
        self.bpm.setSpecialValueText("Any BPM")
        self.bpm.setSuffix(" BPM")
        self.key_filter = QLineEdit()
        self.key_filter.setPlaceholderText("Key (local)")
        self.key_filter.setFixedWidth(84)
        self.key_filter.textChanged.connect(lambda _t: self.refresh())
        lay.addLayout(hbox(label("Type", dim=True, pt=8), self.kind, self.bpm))
        lay.addLayout(hbox(label("Key", dim=True, pt=8), self.key_filter, button("Clear filters", self._clear, mini=True),
                           "stretch"))
        lay.addWidget(label("Loops/one-shots and BPM are sent to Splice; key filters locally. Drag results into "
                            "Arrangement or a Step Sequencer lane — fetching a file may spend one Splice credit.",
                            dim=True, pt=7.5, wrap=True))
        lay.addWidget(Divider())
        self.count = label("", dim=True, pt=8)
        lay.addWidget(self.count)
        self.results = QVBoxLayout()
        self.results.setSpacing(6)
        lay.addLayout(self.results)
        lay.addStretch(1)
        state.splice_changed.connect(self.refresh)
        self.refresh()

    def _clear(self):
        self.kind.setCurrentIndex(0)
        self.bpm.setValue(0)
        self.key_filter.clear()
        self.refresh()

    def search(self):
        q = self.query.text().strip()
        if not q:
            return
        _t, stype = TYPES[self.kind.currentIndex()]
        self.state.search_splice(q, stype, self.bpm.value() or None)

    def filtered(self):
        k = self.key_filter.text().strip().lower()
        res = list(self.state.splice_results)
        if k:
            res = [r for r in res if r.key and k in r.key.lower()]
        return res

    def refresh(self):
        s = self.state
        self.account.setText(s.splice_account_summary)
        st = s.splice_status
        self.status.setText(st)
        set_prop(self.status, "warn", st.startswith("⚠"))
        self.spinner.setVisible(any(st.startswith(p) for p in ("Searching", "Connecting", "Downloading",
                                                               "Logged in", "Opening")))
        clear_layout(self.results)
        res = self.filtered()
        if not s.splice_results:
            self.count.setText("")
            self.results.addWidget(label("Search goes through Splice’s official remote streamable HTTP MCP server. "
                                         "First use may require browser login.", dim=True, pt=8, wrap=True))
            return
        self.count.setText(f"{len(res)} result{'' if len(res) == 1 else 's'}")
        if not res:
            self.results.addWidget(label("No results match the current local key filter. Try clearing a filter or "
                                         "searching broader.", dim=True, pt=8, wrap=True))
        for sample in res:
            self.results.addWidget(SpliceSampleRow(s, sample, self.refresh))
