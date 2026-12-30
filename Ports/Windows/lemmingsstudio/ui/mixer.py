"""Mixer workspace + compact detail-deck mixer (ports of Views/Mixer.swift and
the CompactMixerDeck part of ProDAWShell.swift).

Strips are light QWidgets (a few dozen at most); meters refresh at 30 Hz from
``engine.meter_peak``. Values are re-synced on ``mixer_changed`` without
rebuilding so drags are never interrupted; structure rebuilds happen only when
the track/bus/group/device signature changes.
"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QMenu, QScrollArea, QVBoxLayout, QWidget)

from ..app.devices import EFFECT_PREFIX, MIXER_DEVICE_PREFIX, PLUGIN_PREFIX
from ..core.devices import categorized_browser_sections
from ..core.model import InstrumentKind, ReturnBus, Track, TrackGroup
from . import theme
from .editor_widgets import (ORANGE, RETURN_PURPLE, YELLOW, FlagButton, LevelMeter, PanelFrame, ValueSlider,
                             VerticalFader, col, dim_label, elide, font, gain_label, menu_button, mime_text, pan_label,
                             start_text_drag, title_label, tq, label)

STRIP_W = 88
MASTER_W = 96
FADER_H = 200


def fx_sections():
    """Audio-effect + analyzer sections for group/bus 'Add FX' menus."""
    out = []
    for title, kinds in categorized_browser_sections():
        ks = [k for k in kinds if k.role in ("Audio Effect", "Analyzer")]
        if ks:
            out.append((title, ks))
    return out


def _audible(state, track: Track) -> bool:
    any_solo = any(t.solo for t in state.project.tracks)
    return not track.mute and (not any_solo or track.solo)


# --------------------------------------------------------------------------- device stack

class DeviceStack(QWidget):
    """Painted vertical FX stack with insert slots between pills.

    Drops (effect / plugin / mixer-device payloads) insert at the slot under the
    cursor via ``state.handle_mixer_device_drop``; pills drag out with the
    mixer-device payload, have Move Earlier/Later menus and (for tracks in the
    compact deck) Shift-click multi-select + "Create FX Chain from Selection".
    """

    PILL_H = 16
    SLOT_H = 5
    EMPTY_SLOT_H = 18

    def __init__(self, state, owner, parent: QWidget | None = None, selectable: bool = False, width: int = STRIP_W - 16):
        super().__init__(parent)
        self.state = state
        self.owner = owner
        self.selectable = selectable and isinstance(owner, Track)
        self.setAcceptDrops(True)
        self.setFixedWidth(width)
        self._hover_slot: int | None = None
        self._press: QPointF | None = None
        self._press_index: int | None = None
        self.sync()

    def signature(self):
        return tuple((d.id, d.bypassed) for d in self.owner.devices)

    def sync(self):
        n = len(self.owner.devices)
        h = (self.EMPTY_SLOT_H if n == 0 else self.SLOT_H) + n * (self.PILL_H + self.SLOT_H)
        self.setFixedHeight(max(h, self.EMPTY_SLOT_H))
        self._sig = self.signature()
        self.update()

    def _layout(self):
        """[(kind, index, rect)] where kind is 'slot' or 'pill'."""
        out = []
        y = 0.0
        devs = self.owner.devices
        first_h = self.EMPTY_SLOT_H if not devs else self.SLOT_H
        out.append(("slot", 0, QRectF(0, y, self.width(), first_h)))
        y += first_h
        for i, _ in enumerate(devs):
            out.append(("pill", i, QRectF(0, y, self.width(), self.PILL_H)))
            y += self.PILL_H
            out.append(("slot", i + 1, QRectF(0, y, self.width(), self.SLOT_H)))
            y += self.SLOT_H
        return out

    def slot_for_y(self, y: float) -> int:
        devs = self.owner.devices
        if not devs:
            return 0
        for kind, i, r in self._layout():
            if kind == "pill" and y < r.center().y():
                return i
        return len(devs)

    def pill_at(self, pos: QPointF) -> int | None:
        for kind, i, r in self._layout():
            if kind == "pill" and r.contains(pos):
                return i
        return None

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        devs = self.owner.devices
        sel_ids = self.state.selected_mixer_device_ids if (
            self.selectable and self.state.selected_mixer_device_track_id == self.owner.id) else set()
        for kind, i, r in self._layout():
            if kind == "slot":
                hot = self._hover_slot == i
                labelled = not devs
                p.setPen(Qt.NoPen)
                p.setBrush(tq("focus", .45 if hot else (.18 if labelled else .10)))
                p.drawRoundedRect(r.adjusted(0, 1 if not labelled else 0, 0, -1 if not labelled else 0), 3, 3)
                if labelled:
                    p.setPen(tq("dim"))
                    p.setFont(font(7, True))
                    p.drawText(r, Qt.AlignCenter, "Drop FX")
            else:
                d = devs[i]
                selected = d.id in sel_ids
                p.setBrush(tq("focus", .35) if selected else QColor(0, 0, 0, 46))
                p.setPen(QPen(QColor(255, 255, 255, 20), 0.5))
                p.drawRoundedRect(r, 4, 4)
                p.setPen(tq("dim"))
                p.setFont(font(6, True))
                p.drawText(QRectF(r.left() + 3, r.top(), 8, r.height()), Qt.AlignCenter, "≡")
                f = font(6.8, weight=500)
                p.setFont(f)
                p.setPen(tq("dim") if d.bypassed else tq("text"))
                p.drawText(r.adjusted(13, 0, -3, 0), Qt.AlignVCenter | Qt.AlignLeft,
                           elide(d.kind.value, f, r.width() - 16))

    # -- mouse
    def mousePressEvent(self, e):
        pos = e.position()
        i = self.pill_at(pos)
        if e.button() == Qt.RightButton and i is not None:
            self._menu(i, e.globalPosition().toPoint())
            return
        if e.button() == Qt.LeftButton and i is not None:
            self._press = pos
            self._press_index = i
            if self.selectable:
                self.state.select_mixer_device(self.owner, self.owner.devices[i],
                                               additive=bool(e.modifiers() & Qt.ShiftModifier))
                self.update()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._press is not None and self._press_index is not None:
            if (e.position() - self._press).manhattanLength() >= 4:
                i = self._press_index
                self._press = None
                self._press_index = None
                if i < len(self.owner.devices):
                    d = self.owner.devices[i]
                    start_text_drag(self, self.state.mixer_device_payload(self.owner, d), d.kind.value)

    def mouseReleaseEvent(self, e):
        self._press = None
        self._press_index = None

    def mouseDoubleClickEvent(self, e):
        if isinstance(self.owner, Track):
            from ..app.base import DetailDeck
            self.state.select_track(self.owner)
            self.state.detail_deck = DetailDeck.devices

    def _menu(self, i: int, gpos):
        st = self.state
        owner = self.owner
        m = QMenu(self)
        if self.selectable:
            a = m.addAction("Create FX Chain from Selection",
                            lambda: st.make_fx_chain(owner, set(st.selected_mixer_device_ids)))
            a.setEnabled(st.selected_mixer_device_track_id == owner.id and len(st.selected_mixer_device_ids) >= 2)
            m.addSeparator()
        if i > 0:
            m.addAction("Move Earlier", lambda: st.move_device(owner, i, i - 1))
        if i < len(owner.devices) - 1:
            m.addAction("Move Later", lambda: st.move_device(owner, i, i + 1))
        m.addSeparator()
        d = owner.devices[i]
        m.addAction("Enable" if d.bypassed else "Bypass", lambda: st.set_device_bypassed(owner, d, not d.bypassed))
        m.addAction("Remove", lambda: st.remove_device(owner, d))
        m.exec(gpos)

    # -- drops
    def _accepts(self, txt: str | None) -> bool:
        if not txt:
            return False
        if txt.startswith((MIXER_DEVICE_PREFIX, EFFECT_PREFIX)):
            return True
        return txt.startswith(PLUGIN_PREFIX) and isinstance(self.owner, Track)

    def dragEnterEvent(self, e):
        if self._accepts(mime_text(e.mimeData())):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        self._hover_slot = self.slot_for_y(e.position().y())
        e.acceptProposedAction()
        self.update()

    def dragLeaveEvent(self, e):
        self._hover_slot = None
        self.update()

    def dropEvent(self, e):
        txt = mime_text(e.mimeData())
        idx = self.slot_for_y(e.position().y())
        self._hover_slot = None
        if self._accepts(txt) and self.state.handle_mixer_device_drop(txt, self.owner, idx):
            e.acceptProposedAction()
        else:
            e.ignore()
        self.update()


# --------------------------------------------------------------------------- full mixer strips

class NameBar(QWidget):
    def __init__(self, text: str, color: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.text = text
        self.color = color
        self.selected = False
        self.setFixedHeight(22)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect())
        p.setPen(Qt.NoPen)
        p.setBrush(col(self.color, .9 if self.selected else .55))
        p.drawRoundedRect(r, 4, 4)
        f = font(8, weight=500)
        p.setFont(f)
        p.setPen(QColor("white"))
        p.drawText(r.adjusted(4, 0, -4, 0), Qt.AlignCenter, elide(self.text, f, r.width() - 8))


class _StripBase(PanelFrame):
    clicked = Signal(bool)

    def __init__(self, state, width: int, parent: QWidget | None = None):
        super().__init__(parent, radius=6)
        self.state = state
        self.setFixedWidth(width)
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(8, 8, 8, 8)
        self.lay.setSpacing(6)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit(bool(e.modifiers() & Qt.ShiftModifier))

    def _fader_row(self, accent: str | None = None):
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addStretch(1)
        self.fader = VerticalFader(accent=accent)
        self.meter = LevelMeter(width=12)
        row.addWidget(self.fader)
        row.addWidget(self.meter)
        row.addStretch(1)
        holder = QWidget()
        holder.setLayout(row)
        holder.setFixedHeight(FADER_H)
        row.setContentsMargins(0, 0, 0, 0)
        self.lay.addWidget(holder)
        self.gain = label("", 7, color=theme.current().dim, mono=True)
        self.gain.setAlignment(Qt.AlignCenter)
        self.lay.addWidget(self.gain)


def _small_center_label(text: str, size: float = 6.5) -> QLabel:
    l = label(text, size, color=theme.current().dim)
    l.setAlignment(Qt.AlignCenter)
    return l


class ChannelStrip(_StripBase):
    def __init__(self, state, track: Track, parent: QWidget | None = None):
        super().__init__(state, STRIP_W, parent)
        self.track = track
        self.name = NameBar(track.name, track.color)
        self.lay.addWidget(self.name)
        self.kind = _small_center_label(elide(track.kind.value, font(6.5), STRIP_W - 16))
        self.lay.addWidget(self.kind)
        self.pan = ValueSlider(-1, 1, track.pan, bipolar=True, formatter=pan_label, default=0.0, height=15)
        self.pan.valueChanged.connect(lambda v: state.set_pan(track, v))
        self.pan.setToolTip("Pan (double-click to center)")
        self.lay.addWidget(self.pan)
        self.sends: list[tuple[ReturnBus, ValueSlider]] = []
        sends_box = QVBoxLayout()
        sends_box.setSpacing(3)
        for bus in state.project.return_buses:
            s = ValueSlider(0, 1, state.send_amount(track, bus), default=0.0, height=13, color=RETURN_PURPLE,
                            formatter=lambda v, b=bus: f"{b.name[:1]} {v * 100:.0f}%")
            s.setToolTip(f"Send → {bus.name}")
            s.valueChanged.connect(lambda v, b=bus: state.set_send(track, b, v))
            sends_box.addWidget(s)
            self.sends.append((bus, s))
        sw = QWidget()
        sw.setLayout(sends_box)
        sends_box.setContentsMargins(0, 0, 0, 0)
        sw.setMinimumHeight(max(22, len(self.sends) * 16))
        self.lay.addWidget(sw)
        self.stack = DeviceStack(state, track)
        self.lay.addWidget(self.stack, 0, Qt.AlignHCenter)
        self.lay.addStretch(1)
        self._fader_row(track.color)
        self.fader.gainChanged.connect(lambda g: state.set_volume(track, g))
        btns = QHBoxLayout()
        btns.setSpacing(4)
        btns.addStretch(1)
        self.m = FlagButton("M", ORANGE)
        self.s = FlagButton("S", YELLOW)
        self.m.clicked.connect(lambda: state.toggle_mute(track))
        self.s.clicked.connect(lambda: state.toggle_solo(track))
        btns.addWidget(self.m)
        btns.addWidget(self.s)
        btns.addStretch(1)
        self.lay.addLayout(btns)
        self.clicked.connect(lambda ext: state.select_track(track, extending=ext))
        self.sync()

    def sync(self):
        t, st = self.track, self.state
        sel = st.selected_track_id == t.id or t.id in st.selected_track_ids
        self.name.selected = sel
        self.name.text = t.name
        self.name.update()
        self.outline = tq("focus") if sel else None
        self.opacity = 1.0 if sel else 0.85
        self.pan.set_value(t.pan)
        for bus, s in self.sends:
            s.set_value(st.send_amount(t, bus))
        self.fader.set_gain(t.volume)
        self.gain.setText(gain_label(t.volume))
        self.m.set_state(t.mute)
        self.s.set_state(t.solo)
        self.update()

    def tick(self):
        st = self.state
        self.meter.set_level(st.engine.meter_peak(self.track) if _audible(st, self.track) else 0.0)


class ReturnStrip(_StripBase):
    def __init__(self, state, bus: ReturnBus, parent: QWidget | None = None):
        super().__init__(state, STRIP_W, parent)
        self.bus = bus
        self.tint = RETURN_PURPLE
        self.tint_alpha = 0.07
        self.name = NameBar(bus.name, RETURN_PURPLE)
        self.name.selected = True
        self.lay.addWidget(self.name)
        self.lay.addWidget(_small_center_label("Return Bus"))
        self.pan = ValueSlider(-1, 1, bus.pan, bipolar=True, formatter=pan_label, default=0.0, height=15)
        self.pan.valueChanged.connect(lambda v: state.set_bus_pan(bus, v))
        self.lay.addWidget(self.pan)
        self.stack = DeviceStack(state, bus)
        self.lay.addWidget(self.stack, 0, Qt.AlignHCenter)
        self.lay.addStretch(1)
        self._fader_row(RETURN_PURPLE)
        self.fader.gainChanged.connect(lambda g: state.set_bus_volume(bus, g))
        row = QHBoxLayout()
        row.addStretch(1)
        self.m = FlagButton("M", ORANGE)
        self.m.clicked.connect(lambda: state.toggle_bus_mute(bus))
        row.addWidget(self.m)
        row.addStretch(1)
        self.lay.addLayout(row)
        self.sync()

    def sync(self):
        b = self.bus
        self.name.text = b.name
        self.pan.set_value(b.pan)
        self.fader.set_gain(b.volume)
        self.gain.setText(gain_label(b.volume))
        self.m.set_state(b.mute)

    def tick(self):
        self.meter.set_level(0.0 if self.bus.mute else self.state.engine.return_meter_peak(self.bus))


class MasterStrip(_StripBase):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(state, MASTER_W, parent)
        self.tint = theme.current().focus
        self.tint_alpha = 0.06
        self.name = NameBar("Master", "#8e8e93")
        self.name.selected = True
        self.lay.addWidget(self.name)
        self.lay.addWidget(_small_center_label("Stereo Out"))
        devs = ", ".join(d.kind.value for d in state.project.master_devices) or "No inserts"
        info = _small_center_label(devs, 6.5)
        info.setWordWrap(True)
        self.info = info
        self.lay.addWidget(info)
        self.lay.addStretch(1)
        self._fader_row("#d1d1d6")
        self.fader.gainChanged.connect(lambda g: state.set_master_volume(g))
        self.meter.setFixedWidth(16)
        spacer = QWidget()
        spacer.setFixedHeight(18)
        self.lay.addWidget(spacer)
        self.sync()

    def sync(self):
        v = self.state.engine.master_volume
        self.fader.set_gain(v)
        self.gain.setText(gain_label(v))
        self.info.setText(", ".join(d.kind.value for d in self.state.project.master_devices) or "No inserts")

    def tick(self):
        self.meter.set_level(self.state.engine.master_peak)


class MixerView(QWidget):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self._sig = object()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        head = QWidget()
        hl = QHBoxLayout(head)
        hl.setContentsMargins(12, 8, 12, 8)
        hl.addWidget(title_label("Mixer"))
        self.count = dim_label("")
        hl.addWidget(self.count)
        hl.addStretch(1)
        hl.addWidget(menu_button("＋ Add Channel ▾", self._add_menu()))
        outer.addWidget(head)
        body = QHBoxLayout()
        body.setContentsMargins(12, 0, 12, 12)
        body.setSpacing(6)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.strip_host = QWidget()
        self.strip_layout = QHBoxLayout(self.strip_host)
        self.strip_layout.setContentsMargins(0, 0, 0, 0)
        self.strip_layout.setSpacing(1)
        self.scroll.setWidget(self.strip_host)
        body.addWidget(self.scroll, 1)
        self.master = MasterStrip(state)
        body.addWidget(self.master)
        outer.addLayout(body, 1)
        self.strips: list = []
        state.project_changed.connect(self.rebuild)
        state.devices_changed.connect(self._devices)
        state.mixer_changed.connect(self.sync)
        state.selection_changed.connect(self.sync)
        state.theme_changed.connect(lambda *_: self.rebuild(force=True))
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self.rebuild()

    def _add_menu(self) -> QMenu:
        st = self.state
        m = QMenu(self)
        for kind in InstrumentKind:
            m.addAction(kind.value, lambda kind=kind: st.add_track(kind))
        m.addSeparator()
        m.addAction("Return Bus", lambda: st.add_return_bus())
        m.addAction("Group Selected", st.group_selected_tracks)
        m.addAction("Ungroup Selected", st.ungroup_selected_tracks)
        m.addAction("Delete Selected Tracks", st.delete_selected_tracks)
        m.addAction("Duplicate Selected", st.duplicate_selected_track)
        return m

    def _signature(self):
        p = self.state.project
        return (tuple((t.id, t.name, t.color, t.kind) for t in p.tracks), tuple((b.id, b.name) for b in p.return_buses))

    def rebuild(self, force: bool = False):
        sig = self._signature()
        n = len(self.state.project.tracks)
        self.count.setText(f"{n} channel" + ("" if n == 1 else "s"))
        if sig == self._sig and not force:
            self._devices()
            self.sync()
            return
        self._sig = sig
        while self.strip_layout.count():
            it = self.strip_layout.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self.strips = []
        for t in self.state.project.tracks:
            s = ChannelStrip(self.state, t)
            self.strip_layout.addWidget(s)
            self.strips.append(s)
        for b in self.state.project.return_buses:
            s = ReturnStrip(self.state, b)
            self.strip_layout.addWidget(s)
            self.strips.append(s)
        self.strip_layout.addStretch(1)
        self.master.sync()

    def _devices(self):
        for s in self.strips:
            if s.stack.signature() != s.stack._sig:
                s.stack.sync()
            else:
                s.stack.update()

    def sync(self):
        for s in self.strips:
            s.sync()
        self.master.sync()

    def _tick(self):
        if not self.isVisible():
            return
        for s in self.strips:
            s.tick()
        self.master.tick()


# --------------------------------------------------------------------------- compact deck

class _CompactBase(PanelFrame):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent, radius=8)
        self.state = state
        self.setFixedWidth(108)
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(8, 8, 8, 8)
        self.lay.setSpacing(5)

    def _title(self, text: str, sub: str | None = None):
        self.title = label("", 8, True)
        self.title.setAlignment(Qt.AlignCenter)
        self.title.setText(elide(text, font(8, True), 92))
        self.lay.addWidget(self.title)
        if sub:
            self.lay.addWidget(_small_center_label(sub))

    def _add_fx_menu(self, owner) -> QMenu:
        m = QMenu(self)
        for title, kinds in fx_sections():
            sm = m.addMenu(title)
            for k in kinds:
                sm.addAction(k.value, lambda k=k: self.state.add_effect(k, owner))
        return m


class CompactChannelStrip(_CompactBase):
    def __init__(self, state, track: Track, parent: QWidget | None = None):
        super().__init__(state, parent)
        self.track = track
        self.setAcceptDrops(True)
        self._title(track.name)
        mrow = QHBoxLayout()
        mrow.addStretch(1)
        self.meter = LevelMeter(width=12, compact=True)
        self.meter.setFixedHeight(72)
        mrow.addWidget(self.meter)
        mrow.addStretch(1)
        self.lay.addLayout(mrow)
        self.vol = ValueSlider(0, 1, min(1.0, track.volume), default=0.8, height=12, color=track.color,
                               formatter=lambda v: f"{v * 100:.0f}%")
        self.vol.valueChanged.connect(lambda v: state.set_volume(track, v))
        self.lay.addWidget(self.vol)
        row = QHBoxLayout()
        row.setSpacing(4)
        row.addStretch(1)
        self.m = FlagButton("M", ORANGE)
        self.s = FlagButton("S", YELLOW)
        self.a = FlagButton("A", "#ff3b30")
        self.m.clicked.connect(lambda: state.toggle_mute(track))
        self.s.clicked.connect(lambda: state.toggle_solo(track))
        self.a.clicked.connect(lambda: state.toggle_track_arm(track))
        for b in (self.m, self.s, self.a):
            row.addWidget(b)
        row.addStretch(1)
        self.lay.addLayout(row)
        self.stack = DeviceStack(state, track, selectable=True, width=92)
        self.lay.addWidget(self.stack, 0, Qt.AlignHCenter)
        self.lay.addStretch(1)
        self.sync()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.state.select_track(self.track, extending=bool(e.modifiers() & Qt.ShiftModifier))

    def dragEnterEvent(self, e):
        txt = mime_text(e.mimeData())
        if txt and txt.startswith((PLUGIN_PREFIX, EFFECT_PREFIX)):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):
        txt = mime_text(e.mimeData())
        if txt and self.state.handle_mixer_device_drop(txt, self.track, len(self.track.devices)):
            e.acceptProposedAction()

    def sync(self):
        t, st = self.track, self.state
        sel = st.selected_track_id == t.id or t.id in st.selected_track_ids
        self.tint = t.color if sel else None
        self.tint_alpha = 0.18
        self.title.setText(elide(t.name, font(8, True), 92))
        self.vol.set_value(min(1.0, t.volume))
        self.m.set_state(t.mute)
        self.s.set_state(t.solo)
        self.a.set_state(t.armed)
        self.update()

    def tick(self):
        st = self.state
        self.meter.set_level(st.engine.meter_peak(self.track) if _audible(st, self.track) else 0.0)


class CompactGroupStrip(_CompactBase):
    def __init__(self, state, group: TrackGroup, parent: QWidget | None = None):
        super().__init__(state, parent)
        self.group = group
        self.setAcceptDrops(True)
        self._title(group.name, "Group / Bus")
        self.vol = ValueSlider(0, 1, min(1.0, group.volume), default=1.0, height=12,
                               formatter=lambda v: f"{v * 100:.0f}%")
        self.vol.valueChanged.connect(lambda v: state.set_group_volume(group, v))
        self.lay.addWidget(self.vol)
        row = QHBoxLayout()
        row.addStretch(1)
        self.m = FlagButton("M", ORANGE)
        self.s = FlagButton("S", YELLOW)
        self.m.clicked.connect(lambda: state.toggle_group_mute(group))
        self.s.clicked.connect(lambda: state.toggle_group_solo(group))
        row.addWidget(self.m)
        row.addWidget(self.s)
        row.addStretch(1)
        self.lay.addLayout(row)
        self.stack = DeviceStack(state, group, width=92)
        self.lay.addWidget(self.stack, 0, Qt.AlignHCenter)
        self.lay.addWidget(menu_button("Add FX ▾", self._add_fx_menu(group)))
        from .editor_widgets import small_button
        self.lay.addWidget(small_button("Ungroup", None, lambda: state.ungroup(group)))
        self.lay.addStretch(1)
        self.sync()

    def dragEnterEvent(self, e):
        txt = mime_text(e.mimeData())
        if txt and txt.startswith(EFFECT_PREFIX):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):
        txt = mime_text(e.mimeData())
        if txt and self.state.handle_mixer_device_drop(txt, self.group, len(self.group.devices)):
            e.acceptProposedAction()

    def sync(self):
        g = self.group
        self.vol.set_value(min(1.0, g.volume))
        self.m.set_state(g.mute)
        self.s.set_state(g.solo)

    def tick(self):
        pass


class CompactBusStrip(_CompactBase):
    def __init__(self, state, bus: ReturnBus, parent: QWidget | None = None):
        super().__init__(state, parent)
        self.bus = bus
        self.tint = RETURN_PURPLE
        self.tint_alpha = 0.08
        self.setAcceptDrops(True)
        self._title(bus.name, "Return Bus")
        mrow = QHBoxLayout()
        mrow.addStretch(1)
        self.meter = LevelMeter(width=12, compact=True)
        self.meter.setFixedHeight(40)
        mrow.addWidget(self.meter)
        mrow.addStretch(1)
        self.lay.addLayout(mrow)
        self.vol = ValueSlider(0, 1, min(1.0, bus.volume), default=0.8, height=12, color=RETURN_PURPLE,
                               formatter=lambda v: f"{v * 100:.0f}%")
        self.vol.valueChanged.connect(lambda v: state.set_bus_volume(bus, v))
        self.lay.addWidget(self.vol)
        row = QHBoxLayout()
        row.addStretch(1)
        self.m = FlagButton("M", ORANGE)
        self.m.clicked.connect(lambda: state.toggle_bus_mute(bus))
        row.addWidget(self.m)
        row.addStretch(1)
        self.lay.addLayout(row)
        self.stack = DeviceStack(state, bus, width=92)
        self.lay.addWidget(self.stack, 0, Qt.AlignHCenter)
        self.lay.addWidget(menu_button("Add FX ▾", self._add_fx_menu(bus)))
        self.lay.addStretch(1)
        self.sync()

    def dragEnterEvent(self, e):
        txt = mime_text(e.mimeData())
        if txt and txt.startswith((EFFECT_PREFIX, MIXER_DEVICE_PREFIX)):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dropEvent(self, e):
        txt = mime_text(e.mimeData())
        if txt and self.state.handle_mixer_device_drop(txt, self.bus, len(self.bus.devices)):
            e.acceptProposedAction()

    def sync(self):
        b = self.bus
        self.vol.set_value(min(1.0, b.volume))
        self.m.set_state(b.mute)

    def tick(self):
        self.meter.set_level(0.0 if self.bus.mute else self.state.engine.return_meter_peak(self.bus))


class CompactMixerDeck(QWidget):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self._sig = object()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.host = QWidget()
        self.row = QHBoxLayout(self.host)
        self.row.setContentsMargins(12, 12, 12, 12)
        self.row.setSpacing(8)
        self.scroll.setWidget(self.host)
        outer.addWidget(self.scroll)
        self.strips: list = []
        state.project_changed.connect(self.rebuild)
        state.devices_changed.connect(self._devices)
        state.mixer_changed.connect(self.sync)
        state.selection_changed.connect(self._selection)
        state.theme_changed.connect(lambda *_: self.rebuild(force=True))
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self.rebuild()

    def _signature(self):
        p = self.state.project
        return (tuple((t.id, t.name, t.color) for t in p.tracks), tuple((g.id, g.name) for g in p.groups),
                tuple((b.id, b.name) for b in p.return_buses))

    def rebuild(self, force: bool = False):
        sig = self._signature()
        if sig == self._sig and not force:
            self._devices()
            self.sync()
            return
        self._sig = sig
        while self.row.count():
            it = self.row.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        self.strips = []
        p = self.state.project
        for t in p.tracks:
            self.strips.append(CompactChannelStrip(self.state, t))
        for g in p.groups:
            self.strips.append(CompactGroupStrip(self.state, g))
        for b in p.return_buses:
            self.strips.append(CompactBusStrip(self.state, b))
        for s in self.strips:
            self.row.addWidget(s, 0, Qt.AlignTop)
        self.row.addStretch(1)

    def _devices(self):
        for s in self.strips:
            if s.stack.signature() != s.stack._sig:
                s.stack.sync()
            else:
                s.stack.update()

    def _selection(self):
        self.sync()
        for s in self.strips:
            s.stack.update()

    def sync(self):
        for s in self.strips:
            s.sync()

    def _tick(self):
        if not self.isVisible():
            return
        for s in self.strips:
            s.tick()
