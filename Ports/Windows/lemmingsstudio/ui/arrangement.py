"""Arrangement timeline (port of Views/Arrangement.swift).

`ArrangementView` = toolbar + `ArrangementCanvas`, a custom-painted
QAbstractScrollArea. Track headers are pinned on the left, the ruler is pinned
on top; lanes/clips scroll underneath. Only the visible rect is painted and
audio waveforms are cached per clip/zoom.
"""
from __future__ import annotations

import bisect
import math
import uuid
from dataclasses import dataclass, field

import numpy as np
from PySide6.QtCore import QLineF, QPoint, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QAbstractScrollArea, QComboBox, QFileDialog, QHBoxLayout, QInputDialog, QMenu,
                               QSlider, QVBoxLayout, QWidget)

from ..app.devices import EFFECT_PREFIX, MIXER_DEVICE_PREFIX, PLUGIN_PREFIX, SAMPLE_PREFIX, SPLICE_PREFIX
from ..app.tracks import builtin_instrument_kind
from ..core.devices import DeviceKind
from ..core.model import (AudioClip, AudioInputMonitorMode, Clip, DrumGenre, InstrumentKind, PluginRole, Track,
                          WarpMode)
from . import theme
from .editor_widgets import (metrics, ORANGE, YELLOW, ToggleSwitch, col, dim_label, draw_triangle_down, elide, font,
                             menu_button, mime_files, mime_is_supported, mime_text, playhead_timer, small_button,
                             title_label, tq, vline)

LANE_H = 72
RULER_H = 30
HEADER_W = 260
DROP_H = 42
EDGE = 18
CLIP_PAD = 6
CLIP_H = LANE_H - 2 * CLIP_PAD
MIN_CLIP_W = 28
GRID_CHOICES = [("1 Bar", 4.0), ("1/2", 2.0), ("1/4", 1.0), ("1/8", 0.5), ("1/16", 0.25), ("1/32", 0.125)]
ZOOM_MIN, ZOOM_MAX = 8.0, 220.0


def clip_key(clip) -> str:
    return ("audio:" if isinstance(clip, AudioClip) else "midi:") + str(clip.id)


@dataclass
class _Drag:
    mode: str
    press: QPointF
    track: Track | None = None
    clip: Clip | AudioClip | None = None
    before: dict = field(default_factory=dict)
    orig_start: float = 0.0
    orig_len: float = 0.0
    orig_trim: float = 0.0
    beat: float = 0.0
    additive: bool = False
    content_start: QPointF | None = None
    base_keys: set = field(default_factory=set)
    active: bool = False
    target_index: int | None = None


class ArrangementCanvas(QAbstractScrollArea):
    zoomChanged = Signal(float)

    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.viewport().setMouseTracking(True)
        self.setFrameShape(QAbstractScrollArea.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.horizontalScrollBar().valueChanged.connect(lambda *_: self.viewport().update())
        self.verticalScrollBar().valueChanged.connect(lambda *_: self.viewport().update())
        self.waveform_gain = float(getattr(state, "waveform_gain", 2.0))
        self._drag: _Drag | None = None
        self._drop_index: int | None = None      # track index, -1 = background / new-track strip
        self._create_preview: tuple[int, float, float] | None = None
        self._marquee: QRectF | None = None
        self._wave_cache: dict[uuid.UUID, tuple[tuple, list[QLineF]]] = {}
        self._last_playhead_x: float | None = None
        self._hover_edge = False
        self._update_scrollbars()

    # ------------------------------------------------------------------ geometry

    @property
    def ppb(self) -> float:
        return float(self.state.px_per_beat)

    @property
    def tracks(self) -> list[Track]:
        return self.state.project.tracks

    def hx(self) -> int:
        return self.horizontalScrollBar().value()

    def vy(self) -> int:
        return self.verticalScrollBar().value()

    def timeline_width(self) -> float:
        return self.state.project.length_beats * self.ppb + 80

    def content_height(self) -> float:
        return len(self.tracks) * LANE_H + DROP_H + 24

    def _update_scrollbars(self):
        vw, vh = self.viewport().width(), self.viewport().height()
        hs, vs = self.horizontalScrollBar(), self.verticalScrollBar()
        hs.setRange(0, max(0, int(self.timeline_width() - (vw - HEADER_W))))
        hs.setPageStep(max(1, vw - HEADER_W))
        hs.setSingleStep(24)
        vs.setRange(0, max(0, int(self.content_height() - (vh - RULER_H))))
        vs.setPageStep(max(1, vh - RULER_H))
        vs.setSingleStep(LANE_H // 3)

    def x_for_beat(self, beat: float) -> float:
        return HEADER_W + beat * self.ppb - self.hx()

    def beat_for_x(self, x: float) -> float:
        return max(0.0, (x - HEADER_W + self.hx()) / self.ppb)

    def lane_top(self, index: int) -> float:
        return RULER_H + index * LANE_H - self.vy()

    def track_index_at(self, y: float) -> int | None:
        if y < RULER_H:
            return None
        i = int(math.floor((y - RULER_H + self.vy()) / LANE_H))
        return i if 0 <= i < len(self.tracks) else None

    def clip_length(self, clip) -> float:
        if isinstance(clip, AudioClip):
            return clip.arrangement_length_beats(self.state.project.tempo)
        return clip.length_beats

    def clip_rect(self, index: int, clip) -> QRectF:
        x = self.x_for_beat(clip.start_beat)
        w = max(MIN_CLIP_W, self.clip_length(clip) * self.ppb)
        return QRectF(x, self.lane_top(index) + CLIP_PAD, w, CLIP_H)

    def clip_at(self, pos: QPointF):
        i = self.track_index_at(pos.y())
        if i is None or pos.x() < HEADER_W:
            return None
        t = self.tracks[i]
        for c in reversed(t.audio_clips):
            r = self.clip_rect(i, c)
            if r.contains(pos):
                return t, c, r
        for c in reversed(t.clips):
            r = self.clip_rect(i, c)
            if r.contains(pos):
                return t, c, r
        return None

    @staticmethod
    def edge_zone(r: QRectF) -> float:
        return min(float(EDGE), r.width() * 0.34)

    def ensure_track_visible(self, index: int):
        top = index * LANE_H
        vs = self.verticalScrollBar()
        span = self.viewport().height() - RULER_H
        if top < vs.value():
            vs.setValue(top)
        elif top + LANE_H > vs.value() + span:
            vs.setValue(top + LANE_H - span)

    # ------------------------------------------------------------------ zoom

    def set_zoom(self, ppb: float, anchor_x: float | None = None):
        ppb = max(ZOOM_MIN, min(ZOOM_MAX, float(ppb)))
        if abs(ppb - self.ppb) < 1e-6:
            return
        ax = anchor_x if anchor_x is not None else HEADER_W
        beat = self.beat_for_x(ax)
        self.state.px_per_beat = ppb
        self._update_scrollbars()
        self.horizontalScrollBar().setValue(int(beat * ppb - (ax - HEADER_W)))
        self.viewport().update()
        self.zoomChanged.emit(ppb)

    # ------------------------------------------------------------------ events: resize / wheel

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._update_scrollbars()

    def refresh(self):
        self._update_scrollbars()
        self.viewport().update()

    def wheelEvent(self, e):
        mods = e.modifiers()
        dy = e.angleDelta().y() or e.angleDelta().x()
        if mods & Qt.ControlModifier:
            factor = 1.15 if dy > 0 else 1 / 1.15
            self.set_zoom(self.ppb * factor, e.position().x())
            e.accept()
            return
        if mods & Qt.ShiftModifier:
            self.horizontalScrollBar().setValue(self.hx() - int(dy))
            e.accept()
            return
        super().wheelEvent(e)

    # ------------------------------------------------------------------ painting

    def paintEvent(self, ev):
        vp = self.viewport()
        p = QPainter(vp)
        p.setRenderHint(QPainter.Antialiasing)
        t = theme.current()
        W, H = vp.width(), vp.height()
        er = ev.rect()
        p.fillRect(er, col(t.bg_c))
        p.fillRect(er, tq("panel", .35))
        ppb = self.ppb
        hx, vy = self.hx(), self.vy()
        n = len(self.tracks)
        project = self.state.project
        bpb = max(1, project.beats_per_bar)
        # cull everything to the exposed rect (playhead ticks only repaint thin strips)
        xl, xr = max(HEADER_W, er.left() - 2), min(W, er.right() + 2)
        b0 = max(0.0, (xl - HEADER_W + hx) / ppb)
        b1 = (xr - HEADER_W + hx) / ppb
        first = max(0, int((max(er.top(), RULER_H) - RULER_H + vy) // LANE_H))
        last = min(n - 1, int((min(er.bottom(), H) - RULER_H + vy) // LANE_H))

        # ---- lanes (clipped to the timeline region)
        p.save()
        p.setClipRect(QRectF(HEADER_W, RULER_H, W - HEADER_W, H - RULER_H))
        sel_ids = self.state.selected_track_ids | ({self.state.selected_track_id} if self.state.selected_track_id else set())
        for i in range(first, last + 1):
            y = self.lane_top(i)
            tr = self.tracks[i]
            if tr.id in sel_ids:
                p.fillRect(QRectF(HEADER_W, y, W - HEADER_W, LANE_H), tq("focus", .07))
            elif i % 2:
                p.fillRect(QRectF(HEADER_W, y, W - HEADER_W, LANE_H), QColor(255, 255, 255, 5))
        end_x = self.x_for_beat(project.length_beats)
        if end_x < W:
            p.fillRect(QRectF(end_x, RULER_H, W - end_x, H - RULER_H), QColor(0, 0, 0, 60))
        self._paint_grid(p, b0, b1, H, bpb)
        for i in range(n + 1):
            y = self.lane_top(i)
            if RULER_H - 1 <= y <= H:
                p.setPen(QPen(tq("grid", .65), 1))
                p.drawLine(QPointF(HEADER_W, y), QPointF(W, y))
        if HEADER_W <= end_x <= W:
            p.setPen(QPen(tq("record", .5), 2))
            p.drawLine(QPointF(end_x, RULER_H), QPointF(end_x, H))
        # clips
        for i in range(first, last + 1):
            self._paint_track_clips(p, i, self.tracks[i], xl, xr)
        # drop strip
        self._paint_drop_strip(p, n, W)
        # drop highlight
        if self._drop_index is not None and self._drop_index >= 0 and first <= self._drop_index <= last:
            y = self.lane_top(self._drop_index)
            p.setPen(QPen(tq("focus"), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(HEADER_W + 3, y + 3, W - HEADER_W - 6, LANE_H - 6), 6, 6)
        if self._drag and self._drag.mode == "move" and self._drag.target_index is not None:
            ti = self._drag.target_index
            src = self.tracks.index(self._drag.track) if self._drag.track in self.tracks else ti
            if ti != src:
                y = self.lane_top(ti)
                p.setPen(QPen(tq("focus"), 2))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(QRectF(HEADER_W + 3, y + 3, W - HEADER_W - 6, LANE_H - 6), 6, 6)
        # create preview
        if self._create_preview is not None:
            idx, s, e = self._create_preview
            x0, x1 = self.x_for_beat(s), self.x_for_beat(e)
            r = QRectF(x0, self.lane_top(idx) + CLIP_PAD, max(MIN_CLIP_W, x1 - x0), CLIP_H)
            p.setBrush(tq("focus", .24))
            pen = QPen(tq("focus"), 2, Qt.DashLine)
            pen.setDashPattern([5 / 2, 3 / 2])
            p.setPen(pen)
            p.drawRoundedRect(r, 6, 6)
            p.setPen(tq("text"))
            p.setFont(font(8, True))
            p.drawText(r.adjusted(6, 0, -4, 0), Qt.AlignVCenter | Qt.AlignLeft,
                       elide(f"New MIDI clip · {e - s:g} beats", font(8, True), r.width() - 10))
        # marquee
        if self._marquee is not None:
            r = self._marquee.translated(-hx, -vy)
            p.setBrush(tq("focus", .16))
            pen = QPen(tq("focus", .85), 1, Qt.DashLine)
            pen.setDashPattern([5, 3])
            p.setPen(pen)
            p.drawRoundedRect(r, 4, 4)
        p.restore()

        # ---- pinned headers
        if er.left() < HEADER_W:
            self._paint_headers(p, first, last, H)
        # ---- pinned ruler
        self._paint_ruler(p, b0, b1, W, bpb)
        # ---- corner
        p.fillRect(QRectF(0, 0, HEADER_W, RULER_H), col(t.bg_b))
        p.fillRect(QRectF(0, 0, HEADER_W, RULER_H), tq("panel", .9))
        p.setPen(tq("dim"))
        p.setFont(font(8, True))
        p.drawText(QRectF(12, 0, HEADER_W - 20, RULER_H), Qt.AlignVCenter | Qt.AlignLeft,
                   f"TRACKS · {n}")
        p.setPen(QPen(tq("grid", .9), 1))
        p.drawLine(QPointF(0, RULER_H - 0.5), QPointF(W, RULER_H - 0.5))
        p.drawLine(QPointF(HEADER_W - 0.5, 0), QPointF(HEADER_W - 0.5, H))
        # ---- playhead
        self._paint_playhead(p, H, W)
        p.end()

    def _paint_grid(self, p: QPainter, b0: float, b1: float, H: float, bpb: int):
        ppb = self.ppb
        unit = self.state.grid_subdivision_beats if self.state.snap_to_grid_enabled else 0.0
        if unit and unit < 1 and unit * ppb >= 9:
            p.setPen(QPen(tq("grid", .18), 1))
            k0, k1 = int(b0 / unit), int(b1 / unit) + 1
            for k in range(k0, k1 + 1):
                b = k * unit
                if abs(b - round(b)) < 1e-9:
                    continue
                x = self.x_for_beat(b)
                p.drawLine(QPointF(x, RULER_H), QPointF(x, H))
        beat_step = 1 if ppb >= 10 else bpb
        for b in range(int(b0), int(b1) + 2, 1):
            if b % bpb == 0:
                continue
            if b % beat_step:
                continue
            x = self.x_for_beat(b)
            p.setPen(QPen(tq("grid", .45), 1))
            p.drawLine(QPointF(x, RULER_H), QPointF(x, H))
        bar_every = 1 if bpb * ppb >= 36 else (2 if bpb * ppb >= 18 else 4)
        for bar in range(int(b0 // bpb), int(b1 // bpb) + 2):
            if bar % bar_every:
                continue
            x = self.x_for_beat(bar * bpb)
            p.setPen(QPen(tq("grid", 1.0), 1))
            p.drawLine(QPointF(x, RULER_H), QPointF(x, H))

    def _paint_ruler(self, p: QPainter, b0: float, b1: float, W: float, bpb: int):
        t = theme.current()
        p.fillRect(QRectF(HEADER_W, 0, W - HEADER_W, RULER_H), col(t.bg_b))
        p.fillRect(QRectF(HEADER_W, 0, W - HEADER_W, RULER_H), tq("panel", .72))
        p.save()
        p.setClipRect(QRectF(HEADER_W, 0, W - HEADER_W, RULER_H))
        ppb = self.ppb
        bar_w = bpb * ppb
        label_every = 1 if bar_w >= 30 else (2 if bar_w >= 16 else (4 if bar_w >= 8 else 8))
        p.setFont(font(8, weight=500))
        for bar in range(int(b0 // bpb), int(b1 // bpb) + 2):
            x = self.x_for_beat(bar * bpb)
            if bar % label_every == 0:
                p.setPen(QPen(tq("grid", 1.0), 1))
                p.drawLine(QPointF(x, 4), QPointF(x, RULER_H))
                p.setPen(tq("dim"))
                p.drawText(QRectF(x + 4, 2, 40, 16), Qt.AlignLeft | Qt.AlignVCenter, str(bar + 1))
            if ppb >= 10:
                p.setPen(QPen(tq("grid", .7), 1))
                for b in range(1, bpb):
                    bx = x + b * ppb
                    p.drawLine(QPointF(bx, RULER_H - 7), QPointF(bx, RULER_H))
        end_x = self.x_for_beat(self.state.project.length_beats)
        p.setPen(QPen(tq("record", .5), 2))
        p.drawLine(QPointF(end_x, 0), QPointF(end_x, RULER_H))
        p.restore()

    def _paint_playhead(self, p: QPainter, H: float, W: float):
        beat = self.state.transport_beat
        x = self.x_for_beat(beat)
        self._last_playhead_x = x
        if x < HEADER_W - 1 or x > W + 1:
            return
        rec = tq("record")
        p.save()
        p.setClipRect(QRectF(HEADER_W - 6, 0, W - HEADER_W + 6, H))
        p.fillRect(QRectF(x - 1, RULER_H - 8, 2, H - RULER_H + 8), rec)
        draw_triangle_down(p, x, RULER_H - 10, 12, 8, rec)
        p.setPen(rec)
        p.setFont(font(7, mono=True))
        p.drawText(QRectF(x + 6, 1, 60, 12), Qt.AlignLeft | Qt.AlignVCenter, f"{beat:.1f}")
        p.restore()

    def _paint_drop_strip(self, p: QPainter, n: int, W: float):
        y = self.lane_top(n)
        r = QRectF(HEADER_W, y, W - HEADER_W, DROP_H)
        p.fillRect(r, tq("panel2", .25))
        hot = self._drop_index == -1
        pen = QPen(tq("focus", .55) if hot else tq("grid", .75), 1, Qt.DashLine)
        pen.setDashPattern([5, 4])
        p.setPen(pen)
        p.setBrush(tq("focus", .08) if hot else Qt.NoBrush)
        p.drawRoundedRect(r.adjusted(4, 4, -4, -4), 7, 7)

    # -- clips

    def _paint_track_clips(self, p: QPainter, i: int, track: Track, xl: float, W: float):
        for c in track.clips:
            r = self.clip_rect(i, c)
            if r.right() < xl or r.left() > W:
                continue
            self._paint_clip_shell(p, r, c.name, track.color, self.state.is_arrangement_clip_selected(c), c.is_active,
                                   None, lambda inner, c=c, r=r: self._paint_midi_notes(p, c, r, inner, W))
        for c in track.audio_clips:
            r = self.clip_rect(i, c)
            if r.right() < xl or r.left() > W:
                continue
            n_fx = len(c.devices) + len(c.external_plugin_slots)
            badge = f"FX {n_fx}" if n_fx else None
            if c.warp_enabled:
                badge = (badge + " · " if badge else "") + "W"
            self._paint_clip_shell(p, r, c.display_name, track.color, self.state.is_arrangement_clip_selected(c),
                                   c.is_active, badge, lambda inner, c=c, r=r: self._paint_waveform(p, c, r, inner, W))

    def _paint_clip_shell(self, p: QPainter, r: QRectF, name: str, color: str, selected: bool, active: bool,
                          badge: str | None, content):
        p.save()
        if not active:
            p.setOpacity(0.38)
        if selected:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 64))
            p.drawRoundedRect(r.translated(0, 1.5).adjusted(-1, -1, 1, 1), 7, 7)
        p.setBrush(col(color, .92 if selected else .62))
        p.setPen(QPen(QColor("white"), 2) if selected else QPen(QColor(0, 0, 0, 46), 1))
        p.drawRoundedRect(r.adjusted(1, 1, -1, -1) if selected else r, 6, 6)
        inner = r.adjusted(3, 18, -3, -3)
        p.save()
        p.setClipRect(r.adjusted(2, 2, -2, -2), Qt.IntersectClip)
        content(inner)
        if r.width() < 30:
            p.restore()
            p.restore()
            return
        # header
        f = font(8, True)
        p.setFont(f)
        p.setPen(QColor(255, 255, 255, 240))
        hdr = QRectF(r.left() + 6, r.top() + 2, r.width() - 12, 15)
        bw = 0.0
        if badge:
            bf = font(6.5, True, mono=True)
            bw = metrics(bf).horizontalAdvance(badge) + 8
            if r.width() > bw + 40:
                br = QRectF(r.right() - bw - 5, r.top() + 3.5, bw, 11)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(0, 0, 0, 72))
                p.drawRoundedRect(br, 4, 4)
                p.setPen(QColor("white"))
                p.setFont(bf)
                p.drawText(br, Qt.AlignCenter, badge)
                p.setFont(f)
                p.setPen(QColor(255, 255, 255, 240))
            else:
                bw = 0
        text = elide("≡  " + name, f, hdr.width() - bw - 4)
        p.drawText(hdr, Qt.AlignLeft | Qt.AlignVCenter, text)
        p.restore()
        p.restore()

    def _paint_midi_notes(self, p: QPainter, clip: Clip, r: QRectF, inner: QRectF, W: float):
        notes = clip.notes
        if not notes:
            return
        pitches = [n.pitch for n in notes]
        lo, hi = min(pitches) - 1, max(pitches) + 1
        span = max(1, hi - lo)
        ppb = self.ppb
        x_min, x_max = max(inner.left(), HEADER_W), min(inner.right(), W)
        base_x = r.left() + 3
        length = clip.length_beats
        bottom, h = inner.bottom(), inner.height()
        rects = []
        for n in notes:
            if n.start >= length:
                continue
            nx = base_x + n.start * ppb
            nw = max(2.0, min(n.length, length - n.start) * ppb)
            if nx > x_max or nx + nw < x_min:
                continue
            rects.append(QRectF(nx, bottom - (n.pitch - lo) / span * h - 2, nw, 3))
        if not rects:
            return
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 224))
        if ppb >= 16:
            for rc in rects:
                p.drawRoundedRect(rc, 1.5, 1.5)
        else:
            p.save()
            p.setRenderHint(QPainter.Antialiasing, False)
            p.drawRects(rects)
            p.restore()

    def _waveform_lines(self, clip: AudioClip, w: float, h: float) -> list[QLineF]:
        tempo = self.state.project.tempo
        samples = clip.active_samples
        key = (id(samples), len(samples), round(self.ppb, 3), round(self.waveform_gain, 3), round(w, 1),
               round(h, 1), clip.trim_start_beats, clip.loop_enabled, round(tempo, 4), clip.warp_enabled)
        hit = self._wave_cache.get(clip.id)
        if hit and hit[0] == key:
            return hit[1]
        lines: list[QLineF] = []
        full = len(samples) / max(1.0, clip.sample_rate) * tempo / 60.0
        if len(samples) and full > 0 and w > 0:
            step = max(1, int(math.ceil(w / 12000)))
            cols = np.arange(0, int(w), step, dtype=np.float64)
            b = cols / self.ppb
            trim = clip.trim_start_beats
            loop_len = max(0.25, full - trim)
            if clip.loop_enabled:
                src = trim + np.mod(b, loop_len)
                valid = np.ones_like(src, dtype=bool)
            else:
                src = trim + b
                valid = src < full
            need = int(full * self.ppb / step) + 1
            buckets = 256
            while buckets < need and buckets < 16384:
                buckets *= 2
            pk = clip.peaks(buckets)
            amp = np.maximum(np.abs(pk[:, 0]), np.abs(pk[:, 1]))
            idx = np.clip((src / full * buckets).astype(np.int64), 0, buckets - 1)
            a = np.where(valid, np.minimum(1.0, amp[idx]), 0.0)
            mid = h * 0.55
            hh = np.minimum(a * self.waveform_gain * (h * 0.36), h * 0.55)
            hh = np.maximum(hh, np.where(valid, 0.35, 0.0))
            lines = [QLineF(x, mid - v, x, mid + v) for x, v in zip(cols.tolist(), hh.tolist()) if v > 0]
        self._wave_cache[clip.id] = (key, lines)
        return lines

    def _paint_waveform(self, p: QPainter, clip: AudioClip, r: QRectF, inner: QRectF, W: float):
        lines = self._waveform_lines(clip, inner.width(), inner.height())
        if not lines:
            return
        p.save()
        p.setClipRect(QRectF(max(inner.left(), HEADER_W), inner.top(), min(inner.right(), W) - max(inner.left(), HEADER_W),
                             inner.height()), Qt.IntersectClip)
        p.translate(inner.left(), inner.top())
        p.setRenderHint(QPainter.Antialiasing, False)
        p.setPen(QPen(QColor(255, 255, 255, 209), 1))
        # draw only the visible slice
        x0 = max(0.0, HEADER_W - inner.left())
        x1 = min(inner.width(), W - inner.left())
        if x0 <= 0 and x1 >= inner.width():
            p.drawLines(lines)
        else:
            keys = _XKey(lines)
            lo = bisect.bisect_left(keys, x0 - 1)
            hi = bisect.bisect_right(keys, x1 + 1)
            if hi > lo:
                p.drawLines(lines[lo:hi])
        p.restore()

    # -- headers

    def header_controls(self, track: Track, top: float) -> dict[str, QRectF]:
        y = top + 44
        h = 19.0
        rects = {"mute": QRectF(20, y, 22, h), "solo": QRectF(46, y, 22, h), "arm": QRectF(72, y, 22, h)}
        if track.kind is InstrumentKind.audio:
            rects["monitor"] = QRectF(100, y, 40, h)
            rects["input"] = QRectF(144, y, 68, h)
            rects["channel"] = QRectF(216, y, 36, h)
        else:
            rects["loop"] = QRectF(100, y, 44, h)
        return rects

    def _paint_headers(self, p: QPainter, first: int, last: int, H: float):
        t = theme.current()
        p.save()
        p.setClipRect(QRectF(0, RULER_H, HEADER_W, H - RULER_H))
        p.fillRect(QRectF(0, RULER_H, HEADER_W, H - RULER_H), col(t.bg_b))
        p.fillRect(QRectF(0, RULER_H, HEADER_W, H - RULER_H), tq("panel", .64))
        sel_ids = self.state.selected_track_ids | ({self.state.selected_track_id} if self.state.selected_track_id else set())
        armed_level = None
        rec = getattr(self.state, "recorder", None)
        if rec is not None and getattr(rec, "is_recording", False):
            armed_level = getattr(rec, "level", 0.0)
        for i in range(first, last + 1):
            tr = self.tracks[i]
            top = self.lane_top(i)
            if tr.id in sel_ids:
                p.fillRect(QRectF(0, top, HEADER_W, LANE_H), tq("focus", .18))
            p.setPen(Qt.NoPen)
            p.setBrush(col(tr.color))
            p.drawRoundedRect(QRectF(8, top + 8, 5, LANE_H - 16), 2, 2)
            nf = font(9.5, True)
            p.setFont(nf)
            p.setPen(tq("text"))
            vol_txt = f"{tr.volume * 100:.0f}%"
            vol_col = tq("dim")
            if armed_level is not None and tr.armed and tr.kind is InstrumentKind.audio:
                vol_txt = f"{armed_level * 100:.0f}%"
                vol_col = tq("record")
            vf = font(7.5, True)
            vw = metrics(vf).horizontalAdvance(vol_txt) + 6
            p.drawText(QRectF(20, top + 6, HEADER_W - 30 - vw, 17), Qt.AlignLeft | Qt.AlignVCenter,
                       elide(tr.name, nf, HEADER_W - 30 - vw))
            p.setFont(vf)
            p.setPen(vol_col)
            p.drawText(QRectF(HEADER_W - 8 - vw, top + 6, vw, 17), Qt.AlignRight | Qt.AlignVCenter, vol_txt)
            sub = tr.plugin_target_id or tr.kind.value
            if tr.frozen:
                sub = "❄ Frozen · " + sub
            if tr.group_id:
                g = self.state.project.group(tr.group_id)
                if g:
                    sub += f" · {g.name}"
            sf = font(7.5)
            p.setFont(sf)
            p.setPen(tq("dim"))
            p.drawText(QRectF(20, top + 23, HEADER_W - 30, 13), Qt.AlignLeft | Qt.AlignVCenter,
                       elide(sub, sf, HEADER_W - 30))
            self._paint_header_controls(p, tr, top)
            p.setPen(QPen(tq("grid", .65), 1))
            p.drawLine(QPointF(0, top + LANE_H), QPointF(HEADER_W, top + LANE_H))
        # new-track strip label
        y = self.lane_top(len(self.tracks))
        p.setPen(tq("dim"))
        p.setFont(font(7.5, True))
        p.drawText(QRectF(0, y, HEADER_W, DROP_H), Qt.AlignCenter, "Drop here for new audio/MIDI track")
        p.restore()

    def _chip(self, p: QPainter, r: QRectF, text: str, fg: QColor, on: bool = False, on_bg: QColor | None = None):
        p.setPen(Qt.NoPen if on else QPen(tq("glass_stroke", .8), 0.8))
        p.setBrush(on_bg if (on and on_bg is not None) else QColor(0, 0, 0, 70))
        p.drawRoundedRect(r, 4, 4)
        p.setPen(fg)
        f = font(7.5, True)
        p.setFont(f)
        p.drawText(r.adjusted(2, 0, -2, 0), Qt.AlignCenter, elide(text, f, r.width() - 4))

    def _paint_header_controls(self, p: QPainter, tr: Track, top: float):
        rc = self.header_controls(tr, top)
        dark = QColor("#161616")
        self._chip(p, rc["mute"], "M", dark if tr.mute else tq("dim"), tr.mute, col(ORANGE))
        self._chip(p, rc["solo"], "S", dark if tr.solo else tq("dim"), tr.solo, col(YELLOW))
        self._chip(p, rc["arm"], "●" if tr.armed else "○", QColor("white") if tr.armed else tq("dim"), tr.armed,
                   tq("record"))
        if "monitor" in rc:
            mode = tr.audio_input_monitor_mode
            self._chip(p, rc["monitor"], mode.value + " ▾", tq("dim") if mode is AudioInputMonitorMode.off else tq("focus"))
            name = tr.audio_input_device_name or "System Default"
            self._chip(p, rc["input"], name + " ▾", tq("dim"))
            self._chip(p, rc["channel"], f"Ch {tr.audio_input_channel_index + 1}", tq("dim"))
        else:
            self._chip(p, rc["loop"], "Loop" if tr.loop_drag_enabled else "Trim",
                       tq("focus") if tr.loop_drag_enabled else tq("dim"))

    # ------------------------------------------------------------------ playhead updates

    def tick_playhead(self):
        vp = self.viewport()
        new_x = self.x_for_beat(self.state.transport_beat)
        old_x = self._last_playhead_x
        H = vp.height()
        for x in {old_x, new_x}:
            if x is None:
                continue
            vp.update(QRect(int(x) - 8, 0, 80, RULER_H))
            vp.update(QRect(int(x) - 8, 0, 16, H))

    # ------------------------------------------------------------------ mouse

    def _modifiers_fine(self, mods) -> bool:
        return bool(mods & (Qt.AltModifier | Qt.ShiftModifier))

    def _snap(self, beat: float, fine: bool, rule: str = "nearest") -> float:
        if fine:
            u = 0.03125
            v = {"down": math.floor, "up": math.ceil}.get(rule, round)(beat / u + (1e-9 if rule == "down" else 0))
            return max(0.0, v * u)
        return self.state.snap_arrangement_beat(beat, rule)

    def mousePressEvent(self, e):
        self.setFocus(Qt.MouseFocusReason)
        pos = e.position()
        x, y = pos.x(), pos.y()
        st = self.state
        mods = e.modifiers()
        st.focus_general_undo_context()
        if y < RULER_H:
            if x >= HEADER_W and e.button() == Qt.LeftButton:
                self._drag = _Drag("scrub", pos)
                st.scrub(self.beat_for_x(x))
                self.viewport().update()
            return
        idx = self.track_index_at(y)
        if x < HEADER_W:
            if idx is None:
                if e.button() == Qt.RightButton:
                    self._background_menu(e.globalPosition().toPoint())
                return
            tr = self.tracks[idx]
            if e.button() == Qt.RightButton:
                if tr.id not in st.selected_track_ids:
                    st.select_track(tr)
                self._track_menu(tr, e.globalPosition().toPoint())
                return
            if e.button() == Qt.LeftButton:
                if self._header_click(tr, idx, pos, e.globalPosition().toPoint()):
                    return
                st.select_track(tr, extending=bool(mods & Qt.ShiftModifier))
            return
        hit = self.clip_at(pos)
        if e.button() == Qt.RightButton:
            if hit:
                tr, clip, _ = hit
                if not st.is_arrangement_clip_selected(clip):
                    st.select_arrangement_clip(tr, clip)
                if isinstance(clip, AudioClip):
                    self._audio_clip_menu(tr, clip, e.globalPosition().toPoint())
                else:
                    self._midi_clip_menu(tr, clip, e.globalPosition().toPoint())
            elif idx is not None:
                tr = self.tracks[idx]
                st.select_track(tr)
                self._track_menu(tr, e.globalPosition().toPoint(), beat=self.beat_for_x(x))
            else:
                self._background_menu(e.globalPosition().toPoint())
            return
        if e.button() != Qt.LeftButton:
            return
        ctrl = bool(mods & Qt.ControlModifier)
        shift = bool(mods & Qt.ShiftModifier)
        content = QPointF(x + self.hx(), y + self.vy())
        if hit:
            tr, clip, r = hit
            zone = self.edge_zone(r)
            if not ctrl and not shift:
                edge = "l" if x - r.left() <= zone else ("r" if r.right() - x <= zone else None)
                if edge:
                    d = _Drag("resize_" + edge, pos, tr, clip, st.clip_geometry(clip), clip.start_beat,
                              self.clip_length(clip), getattr(clip, "trim_start_beats", 0.0))
                    if not st.is_arrangement_clip_selected(clip):
                        st.select_arrangement_clip(tr, clip)
                    self._drag = d
                    return
            self._drag = _Drag("pending_clip", pos, tr, clip, orig_start=clip.start_beat, additive=ctrl or shift,
                               content_start=content, base_keys=set(st.selected_arrangement_clip_keys))
            return
        if ctrl or idx is None:
            self._drag = _Drag("marquee", pos, content_start=content, additive=ctrl or shift,
                               base_keys=set(st.selected_arrangement_clip_keys) if (ctrl or shift) else set())
            return
        tr = self.tracks[idx]
        if tr.kind is InstrumentKind.audio:
            self._drag = _Drag("marquee", pos, tr, content_start=content, additive=shift,
                               base_keys=set(st.selected_arrangement_clip_keys) if shift else set())
            return
        self._drag = _Drag("pending_empty", pos, tr, beat=self.beat_for_x(x), content_start=content)

    def mouseMoveEvent(self, e):
        pos = e.position()
        d = self._drag
        st = self.state
        if d is None:
            hit = self.clip_at(pos)
            cursor = Qt.ArrowCursor
            if hit:
                _, _, r = hit
                z = self.edge_zone(r)
                if pos.x() - r.left() <= z or r.right() - pos.x() <= z:
                    cursor = Qt.SizeHorCursor
                else:
                    cursor = Qt.OpenHandCursor
            elif pos.y() < RULER_H and pos.x() >= HEADER_W:
                cursor = Qt.PointingHandCursor
            self.viewport().setCursor(cursor)
            return
        dx = pos.x() - d.press.x()
        dist = (pos - d.press).manhattanLength()
        fine = self._modifiers_fine(e.modifiers())
        if d.mode == "scrub":
            st.scrub(self.beat_for_x(pos.x()))
            self.viewport().update()
            return
        if d.mode == "pending_clip" and dist >= 3:
            if d.additive and (e.modifiers() & Qt.ControlModifier):
                d.mode = "marquee"
            else:
                if not st.is_arrangement_clip_selected(d.clip):
                    st.select_arrangement_clip(d.track, d.clip)
                d.mode = "move"
                d.before = st.clip_geometry(d.clip)
                self.viewport().setCursor(Qt.ClosedHandCursor)
        if d.mode == "pending_empty" and dist >= 3:
            d.mode = "create"
        if d.mode == "move":
            delta = dx / self.ppb * (0.2 if fine else 1.0)
            new_start = self._snap(d.orig_start + delta, fine)
            if abs(new_start - d.clip.start_beat) > 1e-9:
                st.set_clip_start(d.clip, new_start)
            ti = self.track_index_at(pos.y())
            d.target_index = ti
            self.viewport().update()
        elif d.mode.startswith("resize_"):
            self._resize_drag(d, dx, fine)
        elif d.mode == "create":
            b = self.beat_for_x(pos.x())
            s = self._snap(min(d.beat, b), False, "down")
            en = self._snap(max(d.beat, b), False, "up")
            if en - s < self.state.arrangement_snap_unit:
                en = s + self.state.arrangement_snap_unit
            self._create_preview = (self.tracks.index(d.track), s, en)
            self.viewport().update()
        elif d.mode == "marquee":
            if dist >= 10 or d.active:
                d.active = True
                cur = QPointF(pos.x() + self.hx(), pos.y() + self.vy())
                self._marquee = QRectF(d.content_start, cur).normalized()
                st.replace_arrangement_clip_selection(d.base_keys | self._keys_in_marquee(self._marquee))
                self.viewport().update()

    def _resize_drag(self, d: _Drag, dx: float, fine: bool):
        st = self.state
        delta = dx / self.ppb * (0.2 if fine else 1.0)
        clip, tr = d.clip, d.track
        if isinstance(clip, AudioClip):
            if d.mode == "resize_r":
                end = self._snap(d.orig_start + d.orig_len + delta, fine)
                st.resize_audio_clip(clip, max(0.25, end - clip.start_beat), tr, d.orig_len)
            else:
                ns = self._snap(d.orig_start + delta, fine)
                st.trim_audio_clip_left(clip, ns, d.orig_start, d.orig_trim, d.orig_len)
        else:
            if d.mode == "resize_r":
                end = self._snap(d.orig_start + d.orig_len + delta, fine)
                st.resize_midi_clip(clip, max(0.25, end - clip.start_beat), None, tr)
            else:
                st.trim_midi_clip_left(clip, self._snap(d.orig_start + delta, fine))
        self.viewport().update()

    def mouseReleaseEvent(self, e):
        d = self._drag
        self._drag = None
        st = self.state
        if d is None:
            return
        if d.mode == "pending_clip":
            st.select_arrangement_clip(d.track, d.clip, additive=d.additive)
        elif d.mode == "move":
            st.commit_clip_geometry(d.clip, d.before, "Move Clip")
            ti = d.target_index
            if ti is not None and 0 <= ti < len(self.tracks) and self.tracks[ti] is not d.track:
                target = self.tracks[ti]
                if isinstance(d.clip, AudioClip):
                    st.move_audio_clip(d.clip.id, target)
                else:
                    st.move_midi_clip(d.clip.id, target)
            self.viewport().setCursor(Qt.OpenHandCursor)
        elif d.mode.startswith("resize_"):
            clip, tr = d.clip, d.track
            if isinstance(clip, Clip) and d.mode == "resize_r":
                final = clip.length_beats
                if clip.loop_enabled and tr.loop_drag_enabled and final > d.orig_len + 1e-9:
                    st.resize_midi_clip(clip, d.orig_len, None, tr)
                    st.resize_midi_clip(clip, final, d.orig_len, tr)
            st.commit_clip_geometry(clip, d.before, "Resize Clip" if d.mode == "resize_r" else "Trim Clip")
            st.engine.rebuild()
        elif d.mode == "pending_empty":
            bar = float(st.project.beats_per_bar)
            start = st.snap_arrangement_beat(d.beat, "down")
            st.create_midi_clip(d.track, start, bar, open_piano_roll=False)
        elif d.mode == "create":
            if self._create_preview:
                _, s, en = self._create_preview
                st.create_midi_clip(d.track, s, max(st.arrangement_snap_unit, en - s), open_piano_roll=True)
        elif d.mode == "marquee":
            if not d.active:
                if d.track is not None:
                    st.select_track(d.track, extending=bool(e.modifiers() & Qt.ShiftModifier))
                if not d.additive:
                    st.clear_arrangement_clip_selection()
        self._create_preview = None
        self._marquee = None
        self.viewport().update()

    def mouseDoubleClickEvent(self, e):
        hit = self.clip_at(e.position())
        if hit and e.button() == Qt.LeftButton:
            tr, clip, _ = hit
            if isinstance(clip, Clip):
                self.state.open_in_piano_roll(clip)
            else:
                self.state.select_arrangement_clip(tr, clip)
            return
        # double-click on empty space behaves like a click (press already handled)
        self.mousePressEvent(e)

    def _keys_in_marquee(self, rect_content: QRectF) -> set[str]:
        keys = set()
        hx, vy = self.hx(), self.vy()
        r = rect_content.translated(-hx, -vy)
        for i, tr in enumerate(self.tracks):
            top = self.lane_top(i)
            if top + LANE_H < r.top() or top > r.bottom():
                continue
            for c in list(tr.clips) + list(tr.audio_clips):
                if self.clip_rect(i, c).intersects(r):
                    keys.add(clip_key(c))
        return keys

    # -- header clicks

    def _header_click(self, tr: Track, idx: int, pos: QPointF, gpos: QPoint) -> bool:
        st = self.state
        rc = self.header_controls(tr, self.lane_top(idx))
        for name, r in rc.items():
            if not r.contains(pos):
                continue
            if name == "mute":
                st.toggle_mute(tr)
            elif name == "solo":
                st.toggle_solo(tr)
            elif name == "arm":
                st.toggle_track_arm(tr)
            elif name == "loop":
                st.set_track_loop_drag(tr, not tr.loop_drag_enabled)
            elif name == "monitor":
                self._monitor_menu(tr).exec(gpos)
            elif name == "input":
                self._input_menu(tr).exec(gpos)
            elif name == "channel":
                self._channel_menu(tr).exec(gpos)
            self.viewport().update()
            return True
        return False

    # ------------------------------------------------------------------ menus

    def _monitor_menu(self, tr: Track, parent: QMenu | None = None) -> QMenu:
        m = parent.addMenu("Monitor") if parent else QMenu(self)
        for mode in AudioInputMonitorMode:
            a = m.addAction(mode.value, lambda mode=mode: self.state.set_audio_input_monitor_mode(tr, mode))
            a.setCheckable(True)
            a.setChecked(tr.audio_input_monitor_mode is mode)
        return m

    def _input_devices(self):
        rec = getattr(self.state, "recorder", None)
        if rec is not None:
            return list(rec.input_devices)
        try:
            from ..audio.devices import input_devices
            return input_devices()
        except Exception:
            return []

    def _input_menu(self, tr: Track, parent: QMenu | None = None) -> QMenu:
        m = parent.addMenu("Input Device") if parent else QMenu(self)
        m.addAction("Refresh Inputs", self.state.refresh_audio_input_devices)
        m.addSeparator()
        for dev in self._input_devices():
            a = m.addAction(f"{dev.name} · {max(1, dev.input_channels)}ch",
                            lambda uid=dev.uid: self.state.set_audio_input_device(tr, uid))
            a.setCheckable(True)
            a.setChecked((tr.audio_input_device_uid or "") == dev.uid or
                         (tr.audio_input_device_uid is None and dev.index == -1))
        return m

    def _channel_menu(self, tr: Track, parent: QMenu | None = None) -> QMenu:
        m = parent.addMenu("Input Channel") if parent else QMenu(self)
        rec = getattr(self.state, "recorder", None)
        uid = tr.audio_input_device_uid
        count = rec.channel_count(uid) if rec is not None else 2
        for i in range(count):
            label = rec.channel_label(i, uid) if rec is not None else f"Input {i + 1}"
            a = m.addAction(label, lambda i=i: self.state.set_audio_input_channel(tr, i))
            a.setCheckable(True)
            a.setChecked(tr.audio_input_channel_index == i)
        return m

    def _track_menu(self, tr: Track, gpos: QPoint, beat: float | None = None):
        st = self.state
        m = QMenu(self)
        m.addAction("Rename…", lambda: self._rename(tr))
        m.addAction("Duplicate", lambda: st.duplicate_track(tr))
        m.addAction("Unfreeze" if tr.frozen else "Freeze", lambda: st.toggle_freeze(tr))
        m.addAction("Bounce in Place", lambda: st.bounce_track_in_place(tr))
        if st.can_paste_clip:
            m.addAction("Paste Clip Here",
                        lambda: st.paste_clip(st.snap_arrangement_beat(beat) if beat is not None else None, tr))
        if tr.kind is InstrumentKind.audio:
            m.addSeparator()
            m.addAction("Disarm Track" if tr.armed else "Arm Track", lambda: st.toggle_track_arm(tr))
            self._monitor_menu(tr, m)
            self._input_menu(tr, m)
            self._channel_menu(tr, m)
        m.addSeparator()
        cm = m.addMenu("Create Track")
        cm.addAction("Audio Track", lambda: st.add_track(InstrumentKind.audio))
        cm.addAction("MIDI Track (Analog)", lambda: st.add_track(InstrumentKind.analog))
        cm.addAction("Sequencer Track", lambda: st.add_track(InstrumentKind.sequencer))
        m.addSeparator()
        a = m.addAction("Delete Track", lambda: st.delete_track(tr))
        a.setEnabled(len(st.project.tracks) > 1)
        m.exec(gpos)

    def _rename(self, tr: Track):
        name, ok = QInputDialog.getText(self, "Rename Track", "Track name:", text=tr.name)
        if ok and name.strip():
            self.state.rename_track(tr, name)

    def _background_menu(self, gpos: QPoint):
        st = self.state
        m = QMenu(self)
        m.addAction("New Audio Track", lambda: st.add_track(InstrumentKind.audio))
        m.addAction("New MIDI Track", lambda: st.add_track(InstrumentKind.analog))
        m.addAction("New Sequencer Track", lambda: st.create_sequencer_track())
        m.addAction("New Drum Machine Track", lambda: st.add_track(InstrumentKind.drums))
        m.addAction("New Dubstep Wrangler Track", lambda: st.create_dubstep_wrangler_track())
        if st.can_paste_clip:
            m.addSeparator()
            m.addAction("Paste Clip", lambda: st.paste_clip())
        m.exec(gpos)

    def _move_to_menu(self, m: QMenu, tr: Track, clip):
        mm = m.addMenu("Move to Track")
        for target in self.tracks:
            if isinstance(clip, AudioClip):
                fn = lambda target=target: self.state.move_audio_clip(clip.id, target)
            else:
                fn = lambda target=target: self.state.move_midi_clip(clip.id, target)
            a = mm.addAction(target.name, fn)
            a.setEnabled(target is not tr)

    def _midi_clip_menu(self, tr: Track, clip: Clip, gpos: QPoint):
        st = self.state
        m = QMenu(self)
        m.addAction("Split at Playhead", lambda: st.split_midi_clip_at_playhead(clip))
        m.addAction("Duplicate", lambda: st.duplicate_midi_clip(clip))
        m.addSeparator()
        m.addAction("Copy", lambda: (st.select_arrangement_clip(tr, clip), st.copy_selected_clip()))
        a = m.addAction("Paste", lambda: st.paste_clip(None, tr))
        a.setEnabled(st.can_paste_clip)
        self._move_to_menu(m, tr, clip)
        m.addAction("Disable Edge-Loop" if clip.loop_enabled else "Enable Edge-Loop",
                    lambda: st.set_clip_loop_enabled(clip, not clip.loop_enabled))
        m.addAction("Consolidate/Loop", lambda: st.consolidate_loop(clip))
        m.addAction("Deactivate Clip" if clip.is_active else "Activate Clip", lambda: st.toggle_clip_active(clip))
        m.addSeparator()
        m.addAction("Delete Clip", lambda: st.delete_midi_clip(clip))
        m.addSeparator()
        m.addAction("Quantize", lambda: st.quantize_clip(clip))
        m.addAction("Fit to Scale", lambda: st.fit_clip_to_scale(clip))
        m.addAction("Generative Disco", lambda: st.generative_disco(clip))
        m.addAction("Export MIDI…", lambda: self._export_midi(clip))
        m.addAction("Open in Piano Roll", lambda: st.open_in_piano_roll(clip))
        m.exec(gpos)

    def _export_midi(self, clip: Clip):
        path, _ = QFileDialog.getSaveFileName(self, "Export MIDI", f"{clip.name}.mid", "MIDI files (*.mid *.midi)")
        if path:
            self.state.export_clip_midi(clip, path)

    def _audio_clip_menu(self, tr: Track, clip: AudioClip, gpos: QPoint):
        st = self.state
        m = QMenu(self)
        m.addAction("Split at Playhead", lambda: st.split_audio_clip_at_playhead(clip))
        m.addAction("Duplicate", lambda: st.duplicate_audio_clip(clip))
        m.addSeparator()
        m.addAction("Copy", lambda: (st.select_arrangement_clip(tr, clip), st.copy_selected_clip()))
        a = m.addAction("Paste", lambda: st.paste_clip(None, tr))
        a.setEnabled(st.can_paste_clip)
        self._move_to_menu(m, tr, clip)
        m.addAction("Disable Loop" if clip.loop_enabled else "Enable Loop",
                    lambda: st.set_clip_loop_enabled(clip, not clip.loop_enabled))
        m.addAction("Deactivate Clip" if clip.is_active else "Activate Clip", lambda: st.toggle_clip_active(clip))
        m.addAction("Delete Clip", lambda: st.delete_audio_clip(clip))
        m.addSeparator()
        m.addAction("Warp Off" if clip.warp_enabled else "Warp On", lambda: st.set_warp(clip, enabled=not clip.warp_enabled))
        wm = m.addMenu("Warp Mode")
        for mode in WarpMode:
            act = wm.addAction(mode.value, lambda mode=mode: st.set_warp(clip, mode=mode))
            act.setCheckable(True)
            act.setChecked(clip.warp_mode is mode)
        tm = m.addMenu("Clip Tempo")
        tempo = st.project.tempo
        tm.addAction(f"Project Tempo ({tempo:.1f} BPM)", lambda: st.set_clip_tempo(clip, tempo))
        a = tm.addAction(f"Detected ({clip.detected_tempo:.1f} BPM)" if clip.detected_tempo else "Detected (none)",
                         lambda: st.reset_clip_tempo_to_detected(clip))
        a.setEnabled(bool(clip.detected_tempo))
        tm.addAction(f"Half ({clip.original_tempo / 2:.1f} BPM)", lambda: st.set_clip_tempo(clip, clip.original_tempo / 2))
        tm.addAction(f"Double ({clip.original_tempo * 2:.1f} BPM)", lambda: st.set_clip_tempo(clip, clip.original_tempo * 2))
        m.addSeparator()
        m.addAction("Slice to MIDI", lambda: st.slice_audio_clip_to_midi(clip))
        m.addAction("Stem Split Selected Clip…", lambda: self._stem_split(clip))
        rm = m.addMenu("Replicate Sonic Signature")
        rm.addAction("Stock Analog Synth", lambda: st.replicate_sonic_signature(clip, None))
        try:
            from ..ai.sound_agent import KNOWN_SYNTHS
            names = [k.name for k in KNOWN_SYNTHS if k.name != "Built-in Analog"]
        except Exception:
            names = []
        if names:
            rm.addSeparator()
            for nm in names:
                rm.addAction(nm, lambda nm=nm: st.replicate_sonic_signature(clip, nm))
        scanned = [p for p in getattr(st, "discovered_plugins", []) if p.role is PluginRole.instrument]
        if scanned:
            rm.addSeparator()
            for plug in scanned[:40]:
                rm.addAction(plug.name, lambda nm=plug.name: st.replicate_sonic_signature(clip, nm))
        m.exec(gpos)

    def _stem_split(self, clip: AudioClip):
        w = self.window()
        if hasattr(w, "show_stem_split"):
            w.show_stem_split(clip)
        else:
            self.state.run_stem_split(clip)

    # ------------------------------------------------------------------ keyboard

    def keyPressEvent(self, e):
        st = self.state
        k = e.key()
        ctrl = bool(e.modifiers() & Qt.ControlModifier)
        if k in (Qt.Key_Delete, Qt.Key_Backspace):
            st.delete_selected_item()
        elif ctrl and k == Qt.Key_C:
            st.copy_selected_clip()
        elif ctrl and k == Qt.Key_V:
            st.paste_clip()
        elif ctrl and k == Qt.Key_E:
            st.split_selected_clip_at_playhead()
        elif ctrl and k == Qt.Key_D:
            if st.selected_audio_clip:
                st.duplicate_audio_clip(st.selected_audio_clip)
            elif st.selected_clip:
                st.duplicate_midi_clip(st.selected_clip)
        elif k == Qt.Key_Escape:
            st.clear_arrangement_clip_selection()
        else:
            super().keyPressEvent(e)
            return
        e.accept()

    # ------------------------------------------------------------------ drag & drop

    def _drop_target(self, pos: QPointF) -> int:
        idx = self.track_index_at(pos.y())
        return -1 if idx is None else idx

    def dragEnterEvent(self, e):
        if mime_is_supported(e.mimeData()):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e):
        if not mime_is_supported(e.mimeData()):
            e.ignore()
            return
        txt = mime_text(e.mimeData())
        if txt and txt.startswith(MIXER_DEVICE_PREFIX):
            e.ignore()
            return
        self._drop_index = self._drop_target(e.position())
        e.acceptProposedAction()
        self.viewport().update()

    def dragLeaveEvent(self, e):
        self._drop_index = None
        self.viewport().update()

    def dropEvent(self, e):
        pos = e.position()
        self._drop_index = None
        self.viewport().update()
        handled = self.handle_drop(e.mimeData(), pos)
        if handled:
            e.acceptProposedAction()
        else:
            e.ignore()

    def handle_drop(self, mime, pos: QPointF) -> bool:
        st = self.state
        idx = self.track_index_at(pos.y())
        track = self.tracks[idx] if idx is not None else None
        beat = st.snap_arrangement_beat(self.beat_for_x(pos.x())) if pos.x() >= HEADER_W else None
        hit = self.clip_at(pos)
        audio_clip = hit[1] if hit and isinstance(hit[1], AudioClip) else None
        files = mime_files(mime)
        if files:
            for path in files:
                if track is not None:
                    st.import_media_file(path, target=track, at_beat=beat)
                else:
                    st.import_media_file(path, force_new_track=True, at_beat=beat)
            return True
        txt = mime_text(mime)
        if not txt:
            return False
        if txt.startswith(EFFECT_PREFIX):
            try:
                kind = DeviceKind(txt[len(EFFECT_PREFIX):])
            except ValueError:
                return False
            if audio_clip is not None and builtin_instrument_kind(kind) is None:
                st.add_effect_to_clip(kind, audio_clip)
            elif track is not None:
                st.add_effect_to_track(kind, track)
            else:
                ik = builtin_instrument_kind(kind)
                t = st.add_track(ik or InstrumentKind.audio, name=kind.value if ik else "Audio FX")
                st.add_effect_to_track(kind, t)
            return True
        if txt.startswith(PLUGIN_PREFIX):
            plugin = st.plugin_by_id(txt[len(PLUGIN_PREFIX):])
            if plugin is None:
                return False
            if audio_clip is not None and plugin.role in (PluginRole.effect, PluginRole.midiEffect):
                st.drop_plugin_on_clip(plugin, audio_clip)
            else:
                st.drop_plugin(plugin, track)
            return True
        if txt.startswith(SAMPLE_PREFIX):
            path = txt[len(SAMPLE_PREFIX):]
            if track is not None:
                st.import_media_file(path, target=track, at_beat=beat)
            else:
                st.import_media_file(path, force_new_track=True, at_beat=beat)
            return True
        if txt.startswith(SPLICE_PREFIX):
            sample = st.splice_by_id(txt[len(SPLICE_PREFIX):])
            if sample is None:
                st.set_status("Splice sample is no longer in the result list — search again.")
                return False
            st.download_and_import_splice(sample, track)
            return True
        return False


class _XKey:
    """Sequence view over QLineF.x1() so bisect can slice the cached waveform."""

    def __init__(self, lines):
        self.lines = lines

    def __len__(self):
        return len(self.lines)

    def __getitem__(self, i):
        return self.lines[i].x1()


class ArrangementView(QWidget):
    """Toolbar + arrangement canvas (workspace)."""

    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.toolbar = QWidget()
        self.toolbar.setObjectName("arrangementToolbar")
        tb = QHBoxLayout(self.toolbar)
        tb.setContentsMargins(12, 6, 12, 6)
        tb.setSpacing(8)
        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        title_col.addWidget(title_label("Arrangement"))
        self.caption = dim_label("")
        title_col.addWidget(self.caption)
        tb.addLayout(title_col)
        tb.addSpacing(6)
        self.snap = ToggleSwitch("Snap", state.snap_to_grid_enabled)
        self.snap.toggled.connect(lambda on: state.set_snap_enabled(on))
        tb.addWidget(self.snap)
        self.grid = QComboBox()
        for label, beats in GRID_CHOICES:
            self.grid.addItem(label, beats)
        self.grid.setFixedWidth(86)
        self.grid.currentIndexChanged.connect(lambda i: state.set_grid(float(self.grid.itemData(i))))
        tb.addWidget(self.grid)
        tb.addWidget(vline())
        tb.addWidget(menu_button("Generators ▾", self._generators_menu(), "Generate editable groove clips"))
        tb.addWidget(small_button("＋ New MIDI Clip", "Create a 1-bar MIDI clip at the playhead and open the piano roll",
                                  self.new_midi_clip))
        tb.addWidget(small_button("Generative Fill", "Continue the selected MIDI clip in key",
                                  lambda: state.generative_fill()))
        tb.addWidget(small_button("Edit Notes", "Open the selected MIDI clip in the piano roll", self.edit_notes))
        tb.addStretch(1)
        tb.addWidget(dim_label("Zoom"))
        self.zoom = QSlider(Qt.Horizontal)
        self.zoom.setRange(12, 120)
        self.zoom.setFixedWidth(140)
        self.zoom.setValue(int(state.px_per_beat))
        self.zoom.valueChanged.connect(self._zoom_slider)
        tb.addWidget(self.zoom)
        tb.addWidget(dim_label("Wave"))
        self.wave = QSlider(Qt.Horizontal)
        self.wave.setRange(5, 60)
        self.wave.setFixedWidth(110)
        self.wave.setValue(int(round(getattr(state, "waveform_gain", 2.0) * 10)))
        self.wave.valueChanged.connect(self._wave_slider)
        tb.addWidget(self.wave)
        self.wave_label = dim_label(f"{self.wave.value() / 10:.1f}x")
        self.wave_label.setFixedWidth(30)
        tb.addWidget(self.wave_label)
        lay.addWidget(self.toolbar)
        self.canvas = ArrangementCanvas(state, self)
        self.canvas.zoomChanged.connect(self._zoom_from_canvas)
        lay.addWidget(self.canvas, 1)

        state.project_changed.connect(self._on_structure)
        state.content_changed.connect(self._on_content)
        state.selection_changed.connect(self.canvas.viewport().update)
        state.mixer_changed.connect(self.canvas.viewport().update)
        state.recording_changed.connect(self.canvas.viewport().update)
        state.settings_changed.connect(self._sync_toolbar)
        state.theme_changed.connect(lambda *_: self.update_all())
        self._timer = playhead_timer(self, state, self.canvas.tick_playhead)
        state.transport_changed.connect(self.canvas.viewport().update)
        self._sync_toolbar()
        self._on_structure()

    # ------------------------------------------------------------------ sync

    def update_all(self):
        self.canvas.refresh()
        self.update()

    def _on_structure(self):
        p = self.state.project
        self.caption.setText(f"{len(p.tracks)} tracks · {p.length_bars} bars · {p.tempo:.0f} BPM")
        self.canvas.refresh()

    def _on_content(self):
        self._on_structure()

    def _sync_toolbar(self):
        st = self.state
        self.snap.set_checked_silent(st.snap_to_grid_enabled)
        self.grid.blockSignals(True)
        idx = min(range(len(GRID_CHOICES)), key=lambda i: abs(GRID_CHOICES[i][1] - st.grid_subdivision_beats))
        self.grid.setCurrentIndex(idx)
        self.grid.blockSignals(False)
        self.canvas.viewport().update()

    def _zoom_slider(self, v: int):
        self.canvas.set_zoom(float(v))

    def _zoom_from_canvas(self, ppb: float):
        self.zoom.blockSignals(True)
        self.zoom.setValue(int(max(12, min(120, ppb))))
        self.zoom.blockSignals(False)

    def _wave_slider(self, v: int):
        g = v / 10.0
        self.state.waveform_gain = g
        self.canvas.waveform_gain = g
        self.wave_label.setText(f"{g:.1f}x")
        self.canvas.viewport().update()

    # ------------------------------------------------------------------ actions

    def _generators_menu(self) -> QMenu:
        st = self.state
        m = QMenu(self)
        m.addAction("Bhangra Architect → Chaal Clip", st.quick_bhangra_architect_in_arrangement)
        m.addAction("2C → Guaracha Clip", st.quick_2c_in_arrangement)
        bm = m.addMenu("Bailaton")
        for label, g in (("Dembow", DrumGenre.dembow), ("Standard 3-3-2", DrumGenre.reggaeton332),
                         ("Moombah", DrumGenre.moombah), ("Moombahton", DrumGenre.moombahton)):
            bm.addAction(label, lambda g=g: st.quick_bailaton_in_arrangement(g))
        m.addSeparator()
        for label, g in (("Tech House Drum Kit", DrumGenre.techHouse), ("Guaracha Drum Kit", DrumGenre.guaracha),
                         ("EDM Drum Kit", DrumGenre.edm), ("Lo-Fi Drum Kit", DrumGenre.lofi),
                         ("Breakbeat Drum Kit", DrumGenre.breakbeat), ("Dembow Drum Kit", DrumGenre.dembow),
                         ("Moombah Drum Kit", DrumGenre.moombah)):
            m.addAction(label, lambda g=g: st.quick_drum_kit_in_arrangement(g))
        return m

    def new_midi_clip(self):
        st = self.state
        tr = st.selected_track
        if tr is None or tr.kind is InstrumentKind.audio:
            tr = next((t for t in st.project.tracks if t.kind is not InstrumentKind.audio), None)
        if tr is None:
            tr = st.add_track(InstrumentKind.analog)
        start = st.snap_arrangement_beat(st.transport_beat, "down")
        st.create_midi_clip(tr, start, float(st.project.beats_per_bar), open_piano_roll=True)

    def edit_notes(self):
        st = self.state
        clip = st.selected_clip or st.piano_roll_clip()
        if clip is None:
            st.set_status("Select a MIDI clip to edit its notes.")
            return
        st.open_in_piano_roll(clip)
