"""Device rack (port of Views/DeviceRack.swift), laid out Ableton-style:
horizontal cards (plug-in slots first, then devices), one param row per
parameter. Used both as the Devices workspace and as the detail-deck tab.
"""
from __future__ import annotations

import math

import numpy as np
from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import (QComboBox, QFrame, QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QMenu,
                               QPushButton, QScrollArea, QVBoxLayout, QWidget)

from ..app.devices import EFFECT_PREFIX, MIXER_DEVICE_PREFIX, PLUGIN_PREFIX, UTILITY_PRESETS
from ..core.devices import DeviceKind, categorized_browser_sections
from ..core.model import DeviceModel, ExternalPluginSlot, Track
from ..core.theory import midi_name
from ..dsp.registry import params_for_device
from . import theme
from .editor_widgets import (EmptyState, FlagButton, PanelFrame, ParamRow, ToggleSwitch, dim_label, elide, font,
                             menu_button, mime_text, small_button, title_label, tq, label, style_label)

CARD_W = 236
ANALYZERS = (DeviceKind.spectrum, DeviceKind.tuner, DeviceKind.envelopeFollower, DeviceKind.lfo)
SIDECHAIN_KINDS = (DeviceKind.compressor, DeviceKind.glueCompressor)

try:
    from ..dsp.effects import FX_ARCHITECT_PRESETS
except Exception:  # pragma: no cover
    FX_ARCHITECT_PRESETS = ["Riser", "Tonal Riser", "Impact", "Downlifter", "Noise Sweep"]


class AnalyzerDisplay(QWidget):
    """Live readout for Spectrum / Tuner / Envelope / LFO devices (polled at 15 Hz)."""

    def __init__(self, state, track: Track, device: DeviceModel, parent: QWidget | None = None):
        super().__init__(parent)
        self.state, self.track, self.device = state, track, device
        self.setFixedHeight(86 if device.kind is DeviceKind.spectrum else 54)
        self._values: dict = {}
        self._spectrum: np.ndarray | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(66)
        self._timer.timeout.connect(self.poll)
        self._timer.start()

    def poll(self):
        if not self.isVisible():
            return
        node = self.state.engine.live_node(self.track, self.device.node_id)
        if node is None:
            self._values = {}
            self._spectrum = None
        else:
            try:
                self._values = dict(node.meter_values())
            except Exception:
                self._values = {}
            spec = getattr(node, "spectrum", None)
            self._spectrum = np.array(spec, dtype=np.float32) if spec is not None else None
            if self._spectrum is not None and not np.any(self._spectrum):
                self._spectrum = None
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(tq("glass_stroke"), 0.8))
        p.setBrush(QColor(0, 0, 0, 110))
        p.drawRoundedRect(r, 6, 6)
        inner = r.adjusted(6, 6, -6, -6)
        kind = self.device.kind
        if kind is DeviceKind.spectrum:
            spec = self._spectrum
            n = 64 if spec is None else len(spec)
            bw = inner.width() / max(1, n)
            g = QLinearGradient(inner.bottomLeft(), inner.topLeft())
            g.setColorAt(0, tq("focus", .9))
            g.setColorAt(1, tq("play", .9))
            p.setPen(Qt.NoPen)
            p.setBrush(g)
            for i in range(n):
                db = float(spec[i]) if spec is not None else -120.0
                f = max(0.0, min(1.0, (db + 60.0) / 80.0))
                h = inner.height() * f
                p.drawRect(QRectF(inner.left() + i * bw + 0.5, inner.bottom() - h, max(1.0, bw - 1), h))
            if spec is None:
                p.setPen(tq("dim"))
                p.setFont(font(7.5))
                p.drawText(inner, Qt.AlignCenter, "No signal (engine idle)")
            return
        peak = float(self._values.get("peak", 0.0))
        rms = float(self._values.get("rms", 0.0))
        p.setFont(font(8, True, mono=True))
        p.setPen(tq("text"))
        if kind is DeviceKind.tuner:
            hz = float(self._values.get("hz", 0.0))
            if hz > 20:
                n = 69 + 12 * math.log2(hz / 440.0)
                near = int(round(n))
                cents = (n - near) * 100
                txt = f"{midi_name(near)}  {cents:+.0f}¢  ·  {hz:.1f} Hz"
            else:
                txt = "— no pitch —"
            p.drawText(inner.adjusted(0, 0, 0, -14), Qt.AlignCenter, txt)
        else:
            p.drawText(inner.adjusted(0, 0, 0, -14), Qt.AlignCenter, f"peak {peak:.2f} · rms {rms:.2f}")
        bar = QRectF(inner.left(), inner.bottom() - 8, inner.width(), 6)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 25))
        p.drawRoundedRect(bar, 3, 3)
        p.setBrush(tq("play", .9))
        p.drawRoundedRect(QRectF(bar.left(), bar.top(), bar.width() * max(0.0, min(1.0, peak)), bar.height()), 3, 3)


class PluginSlotCard(PanelFrame):
    def __init__(self, state, track: Track, slot: ExternalPluginSlot, parent: QWidget | None = None):
        super().__init__(parent, radius=10, tint=theme.current().focus, tint_alpha=0.10)
        self.outline = tq("focus", .25)
        self.setFixedWidth(CARD_W)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(4)
        top = QHBoxLayout()
        icon = QLabel("🔌")
        icon.setFixedWidth(22)
        top.addWidget(icon)
        name = label(elide(slot.name, font(10, True), CARD_W - 60), 9.5, True)
        name.setToolTip(slot.name)
        top.addWidget(name, 1)
        lay.addLayout(top)
        active = track.plugin_target_id in (slot.name, slot.plugin_id)
        sub = f"{slot.format.value} · {slot.role.value} · " + ("hosted" if slot.hosted else "target slot")
        if active:
            sub += " · active"
        lay.addWidget(dim_label(sub, 7.5))
        if slot.path:
            pl = dim_label(elide(slot.path, font(7), CARD_W - 24), 7)
            pl.setToolTip(slot.path)
            lay.addWidget(pl)
        lay.addStretch(1)
        row = QHBoxLayout()
        row.addWidget(small_button("Open", "Open the plug-in editor", lambda: state.open_plugin_editor(track, slot)))
        row.addWidget(small_button("Use", "Route this track through this plug-in", lambda: state.use_plugin_slot(track, slot)))
        row.addStretch(1)
        row.addWidget(small_button("🗑", "Remove plug-in", lambda: state.remove_plugin_slot(track, slot)))
        lay.addLayout(row)


class DeviceCard(PanelFrame):
    def __init__(self, state, track: Track, device: DeviceModel, parent: QWidget | None = None):
        super().__init__(parent, radius=10)
        self.state, self.track, self.device = state, track, device
        self.setFixedWidth(CARD_W)
        self.rows: dict[str, ParamRow] = {}
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 9, 10, 10)
        lay.setSpacing(5)
        head = QHBoxLayout()
        head.setSpacing(5)
        nm = label(elide(device.kind.value, font(9.5, True), CARD_W - (120 if device.kind.is_builtin_track_instrument else 110)), 9.5, True)
        nm.setToolTip(device.kind.value)
        head.addWidget(nm, 1)
        instrument = device.kind.is_builtin_track_instrument
        if instrument:
            badge = style_label(QLabel("Track Instrument"), 6.5, True, theme.current().focus,
                                extra=f"background: {theme.rgba(tq('focus', .16))}; border-radius: 5px; padding: 1px 6px;")
            head.addWidget(badge)
        else:
            self.mono = FlagButton("M", "#64d2ff")
            self.mono.setToolTip("Mono (sum to mono before this device)")
            self.mono.set_state(device.mono)
            self.mono.clicked.connect(lambda: state.set_device_mono(track, device, not device.mono))
            head.addWidget(self.mono)
            self.power = ToggleSwitch("", not device.bypassed)
            self.power.setToolTip("Device on / bypass")
            self.power.toggled.connect(lambda on: state.set_device_bypassed(track, device, not on))
            head.addWidget(self.power)
            trash = QPushButton("🗑")
            trash.setFixedSize(24, 20)
            trash.setToolTip("Remove device")
            trash.setStyleSheet("QPushButton { padding: 0; font-size: 9pt; }")
            trash.clicked.connect(lambda: state.remove_device(track, device))
            head.addWidget(trash)
        lay.addLayout(head)
        lay.addWidget(dim_label(f"{device.kind.role} · {device.kind.implementation_status}", 7.5))
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(5)
        kind = device.kind
        if kind is DeviceKind.utility:
            bl.addWidget(self._utility_strip())
        if kind is DeviceKind.fxArchitect:
            m = QMenu(self)
            for i, name in enumerate(FX_ARCHITECT_PRESETS):
                m.addAction(name, lambda i=i: state.apply_fx_architect_preset(track, device, i))
            row = QHBoxLayout()
            row.addWidget(dim_label("FX Preset", 7.5))
            row.addWidget(menu_button("Presets ▾", m))
            row.addStretch(1)
            row.addWidget(dim_label("self-generating", 7))
            w = QWidget()
            w.setLayout(row)
            row.setContentsMargins(0, 0, 0, 0)
            bl.addWidget(w)
        if kind in SIDECHAIN_KINDS:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(dim_label("Sidechain", 7.5))
            self.sc = QComboBox()
            self.sc.addItem("None", None)
            for t in state.project.tracks:
                if t is not track:
                    self.sc.addItem(t.name, t.id)
            idx = self.sc.findData(device.sidechain_input_track_id) if device.sidechain_input_track_id else 0
            self.sc.setCurrentIndex(max(0, idx))
            self.sc.currentIndexChanged.connect(lambda i: state.assign_sidechain(track, device, self.sc.itemData(i)))
            row.addWidget(self.sc, 1)
            w = QWidget()
            w.setLayout(row)
            bl.addWidget(w)
        if kind in ANALYZERS:
            bl.addWidget(AnalyzerDisplay(state, track, device))
        params = params_for_device(kind)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        ph = QWidget()
        pl = QVBoxLayout(ph)
        pl.setContentsMargins(0, 0, 10, 0)
        pl.setSpacing(4)
        for info in params:
            v = device.params.get(info.id, info.min)
            row = ParamRow(info, v, color=track.color)
            row.valueChanged.connect(lambda pid, val: state.set_device_param(track, device, pid, val))
            row.learnRequested.connect(lambda pid, name: state.begin_midi_learn(track, device.node_id, pid, name))
            row.cancelLearnRequested.connect(state.cancel_midi_learn)
            pl.addWidget(row)
            self.rows[info.id] = row
        if not params:
            pl.addWidget(dim_label("No automatable parameters.", 7.5))
        pl.addStretch(1)
        scroll.setWidget(ph)
        bl.addWidget(scroll, 1)
        lay.addWidget(body, 1)
        if device.bypassed:
            eff = QGraphicsOpacityEffect(body)
            eff.setOpacity(0.5)
            body.setGraphicsEffect(eff)
        self.sync_learn()

    def _utility_strip(self) -> QWidget:
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(0, 0, 0, 0)
        g.setSpacing(4)
        g.addWidget(dim_label("Utility", 7.5), 0, 0, 1, 3)
        for i, name in enumerate(UTILITY_PRESETS):
            b = small_button(name, None, lambda n=name: self.state.apply_utility_preset(self.track, self.device, n))
            g.addWidget(b, 1 + i // 3, i % 3)
        return w

    def sync_values(self):
        for pid, row in self.rows.items():
            row.set_value(self.device.params.get(pid, row.info.min))

    def sync_learn(self):
        pending = getattr(self.state, "pending_midi_learn", None)
        for pid, row in self.rows.items():
            row.set_learning(pending == (self.track.id, self.device.node_id, pid))


class DeviceRackView(QWidget):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self._sig = object()
        self.cards: list = []
        self.setAcceptDrops(True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        head = QWidget()
        hl = QHBoxLayout(head)
        hl.setContentsMargins(12, 8, 12, 8)
        hl.setSpacing(8)
        self.dot = QLabel()
        self.dot.setFixedSize(10, 10)
        hl.addWidget(self.dot)
        self.title = title_label("Devices")
        hl.addWidget(self.title)
        self.caption = dim_label("")
        hl.addWidget(self.caption)
        hl.addStretch(1)
        self.add_btn = menu_button("＋ Add Device ▾", self._add_menu())
        hl.addWidget(self.add_btn)
        outer.addWidget(head)
        self.empty = EmptyState("Select a track to edit its device chain.")
        outer.addWidget(self.empty, 1)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.host = QWidget()
        self.row = QHBoxLayout(self.host)
        self.row.setContentsMargins(12, 4, 12, 12)
        self.row.setSpacing(10)
        self.scroll.setWidget(self.host)
        outer.addWidget(self.scroll, 1)
        state.selection_changed.connect(self.rebuild)
        state.project_changed.connect(self.rebuild)
        state.devices_changed.connect(self.rebuild)
        state.plugins_changed.connect(self.rebuild)
        state.midi_changed.connect(self._sync_learn)
        state.theme_changed.connect(lambda *_: self.rebuild(force=True))
        self.rebuild()

    # ------------------------------------------------------------------ structure

    def _add_menu(self) -> QMenu:
        m = QMenu(self)
        for title, kinds in categorized_browser_sections():
            sm = m.addMenu(title)
            for k in kinds:
                sm.addAction(k.value, lambda k=k: self._add(k))
        return m

    def _add(self, kind: DeviceKind):
        t = self.state.selected_track
        if t is not None:
            self.state.add_effect_to_track(kind, t)
        else:
            self.state.add_effect_to_selected_or_new(kind)

    def _signature(self, t: Track | None):
        if t is None:
            return None
        return (t.id, t.name, t.color, t.plugin_target_id,
                tuple((d.id, d.bypassed, d.mono, d.sidechain_input_track_id) for d in t.devices),
                tuple((s.id, s.hosted) for s in t.external_plugin_slots),
                tuple(x.id for x in self.state.project.tracks))

    def showEvent(self, e):
        super().showEvent(e)
        t = self.state.selected_track
        if t is not None:
            self.state.ensure_visible_instrument_device(t)
            self.rebuild()

    def rebuild(self, force: bool = False):
        t = self.state.selected_track
        sig = self._signature(t)
        if sig == self._sig and not force:
            for c in self.cards:
                if isinstance(c, DeviceCard):
                    c.sync_values()
            return
        self._sig = sig
        while self.row.count():
            it = self.row.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self.cards = []
        if t is None:
            self.empty.show()
            self.scroll.hide()
            self.dot.setStyleSheet("background: transparent;")
            self.title.setText("Devices")
            self.caption.setText("")
            return
        self.empty.hide()
        self.scroll.show()
        self.dot.setStyleSheet(f"background: {t.color}; border-radius: 5px;")
        self.title.setText(t.name)
        n = len(t.devices) + len(t.external_plugin_slots)
        self.caption.setText(f"{t.kind.value} · {n} device" + ("" if n == 1 else "s"))
        for slot in t.external_plugin_slots:
            c = PluginSlotCard(self.state, t, slot)
            self.row.addWidget(c)
            self.cards.append(c)
        for d in t.devices:
            c = DeviceCard(self.state, t, d)
            self.row.addWidget(c)
            self.cards.append(c)
        if not self.cards:
            hint = dim_label("No devices on this track yet. Drag a plugin/effect here or add one above.", 8.5)
            self.row.addWidget(hint)
        self.row.addStretch(1)

    def _sync_learn(self):
        for c in self.cards:
            if isinstance(c, DeviceCard):
                c.sync_learn()

    # ------------------------------------------------------------------ drops

    def _drop_index(self, x_in_view: float) -> int:
        t = self.state.selected_track
        idx = 0
        for c in self.cards:
            if isinstance(c, DeviceCard):
                center = c.mapTo(self, c.rect().center()).x()
                if center < x_in_view:
                    idx = t.devices.index(c.device) + 1 if c.device in t.devices else idx
        return idx

    def dragEnterEvent(self, e):
        txt = mime_text(e.mimeData())
        if self.state.selected_track is not None and txt and txt.startswith((EFFECT_PREFIX, PLUGIN_PREFIX,
                                                                             MIXER_DEVICE_PREFIX)):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        e.acceptProposedAction()

    def dropEvent(self, e):
        t = self.state.selected_track
        txt = mime_text(e.mimeData())
        if t is None or not txt:
            e.ignore()
            return
        idx = self._drop_index(e.position().x())
        if self.state.handle_mixer_device_drop(txt, t, idx):
            e.acceptProposedAction()
        else:
            e.ignore()
