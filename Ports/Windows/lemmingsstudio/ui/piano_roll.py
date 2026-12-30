"""Piano roll (port of Views/PianoRoll.swift + editing improvements).

Custom-painted QAbstractScrollArea: keyboard column pinned left, beat ruler
pinned on top and a velocity lane pinned at the bottom. Every edit is committed
through ``AppState.edit_piano_roll_notes`` / ``add_piano_roll_note`` /
``delete_selected_piano_roll_notes`` so it lands on the piano-roll undo stack.
"""
from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QAbstractScrollArea, QHBoxLayout, QLabel, QMenu, QSlider, QStackedLayout,
                               QVBoxLayout, QWidget)

from ..core.model import Clip, ClipNote, InstrumentKind
from ..core.theory import midi_name, pitch_class
from . import theme
from .editor_widgets import (EmptyState, col, dim_label, draw_triangle_down, font, playhead_timer, small_button,
                             title_label, tq, vline)

KB_W = 42
ROW = 14
RULER_H = 22
VEL_H = 74
LOW_DEFAULT, HIGH_DEFAULT = 36, 84
GRID = 0.25            # 1/16 note
BLACK = {1, 3, 6, 8, 10}


@dataclass
class _Drag:
    mode: str
    press: QPointF
    note_id: uuid.UUID | None = None
    additive: bool = False
    base_sel: set = field(default_factory=set)
    active: bool = False
    vel_targets: list = field(default_factory=list)
    vel_base: dict = field(default_factory=dict)


class PianoRollCanvas(QAbstractScrollArea):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        self.ppb = 48.0
        self.setFocusPolicy(Qt.StrongFocus)
        self.setFrameShape(QAbstractScrollArea.NoFrame)
        self.viewport().setMouseTracking(True)
        self.horizontalScrollBar().valueChanged.connect(lambda *_: self.viewport().update())
        self.verticalScrollBar().valueChanged.connect(lambda *_: self.viewport().update())
        self._drag: _Drag | None = None
        self._preview: dict[uuid.UUID, tuple[int, float, float, float]] = {}
        self._marquee: QRectF | None = None
        self._clipboard: list[ClipNote] = []
        self._clip_id: uuid.UUID | None = None
        self._last_playhead_x: float | None = None
        self._scrolled_once = False
        self._update_scrollbars()

    # ------------------------------------------------------------------ model access

    @property
    def clip(self) -> Clip | None:
        return self.state.piano_roll_clip()

    def track(self):
        c = self.clip
        return self.state.find_clip(c.id)[0] if c else None

    @property
    def selection(self) -> set:
        return self.state.piano_roll_selected_note_ids

    def note_values(self, n: ClipNote) -> tuple[int, float, float, float]:
        return self._preview.get(n.id, (n.pitch, n.start, n.length, n.velocity))

    # ------------------------------------------------------------------ geometry

    def hx(self) -> int:
        return self.horizontalScrollBar().value()

    def vy(self) -> int:
        return self.verticalScrollBar().value()

    def grid_bottom(self) -> float:
        return self.viewport().height() - VEL_H

    def content_beats(self) -> float:
        c = self.clip
        length = c.length_beats if c else 4.0
        visible = (self.viewport().width() - KB_W) / self.ppb
        return max(math.ceil(length) + 4, visible)

    def _update_scrollbars(self):
        vw, vh = self.viewport().width(), self.viewport().height()
        hs, vs = self.horizontalScrollBar(), self.verticalScrollBar()
        hs.setRange(0, max(0, int(self.content_beats() * self.ppb - (vw - KB_W))))
        hs.setPageStep(max(1, vw - KB_W))
        vs.setRange(0, max(0, int(128 * ROW - (vh - RULER_H - VEL_H))))
        vs.setPageStep(max(1, vh - RULER_H - VEL_H))
        vs.setSingleStep(ROW)

    def scroll_to_default(self):
        c = self.clip
        top_pitch = HIGH_DEFAULT
        if c and c.notes:
            hi = max(n.pitch for n in c.notes)
            lo = min(n.pitch for n in c.notes)
            if hi > HIGH_DEFAULT or lo < LOW_DEFAULT:
                rows_visible = max(1, int((self.grid_bottom() - RULER_H) / ROW))
                top_pitch = min(127, (hi + lo) // 2 + rows_visible // 2)
        self.verticalScrollBar().setValue((127 - top_pitch) * ROW)
        self.horizontalScrollBar().setValue(0)

    def x_for_beat(self, b: float) -> float:
        return KB_W + b * self.ppb - self.hx()

    def beat_for_x(self, x: float) -> float:
        return (x - KB_W + self.hx()) / self.ppb

    def y_for_pitch(self, pitch: int) -> float:
        return RULER_H + (127 - pitch) * ROW - self.vy()

    def pitch_for_y(self, y: float) -> int:
        return max(0, min(127, 127 - int(math.floor((y - RULER_H + self.vy()) / ROW))))

    def note_rect(self, n: ClipNote) -> QRectF:
        pitch, start, length, _ = self.note_values(n)
        return QRectF(self.x_for_beat(start), self.y_for_pitch(pitch), max(4.0, length * self.ppb - 1), ROW - 1)

    def note_at(self, pos: QPointF) -> ClipNote | None:
        c = self.clip
        if c is None:
            return None
        for n in reversed(c.notes):
            if self.note_rect(n).contains(pos):
                return n
        return None

    def set_zoom(self, ppb: float, anchor_x: float | None = None):
        ppb = max(12.0, min(320.0, ppb))
        ax = anchor_x if anchor_x is not None else KB_W
        beat = self.beat_for_x(ax)
        self.ppb = ppb
        self._update_scrollbars()
        self.horizontalScrollBar().setValue(int(beat * ppb - (ax - KB_W)))
        self.viewport().update()
        view = self.parent()
        while view is not None and not isinstance(view, PianoRollView):
            view = view.parent()
        if view is not None:
            view.sync_zoom(ppb)

    def refresh(self):
        c = self.clip
        cid = c.id if c else None
        if cid != self._clip_id:
            self._clip_id = cid
            self._preview.clear()
            self._scrolled_once = False
        self._update_scrollbars()
        if not self._scrolled_once and self.viewport().height() > VEL_H + RULER_H:
            self.scroll_to_default()
            self._scrolled_once = True
        self.viewport().update()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._update_scrollbars()
        if not self._scrolled_once and self.viewport().height() > VEL_H + RULER_H:
            self.scroll_to_default()
            self._scrolled_once = True

    def wheelEvent(self, e):
        dy = e.angleDelta().y() or e.angleDelta().x()
        if e.modifiers() & Qt.ControlModifier:
            self.set_zoom(self.ppb * (1.15 if dy > 0 else 1 / 1.15), e.position().x())
            return
        if e.modifiers() & Qt.ShiftModifier:
            self.horizontalScrollBar().setValue(self.hx() - int(dy))
            return
        super().wheelEvent(e)

    # ------------------------------------------------------------------ painting

    def paintEvent(self, _):
        vp = self.viewport()
        p = QPainter(vp)
        p.setRenderHint(QPainter.Antialiasing)
        t = theme.current()
        W, H = vp.width(), vp.height()
        GB = self.grid_bottom()
        p.fillRect(QRect(0, 0, W, H), col(t.bg_c))
        p.fillRect(QRect(0, 0, W, H), tq("panel", .3))
        clip = self.clip
        project = self.state.project
        key = project.key
        hx, vy = self.hx(), self.vy()
        top_pitch = self.pitch_for_y(RULER_H)
        bottom_pitch = self.pitch_for_y(GB - 1)
        length = clip.length_beats if clip else 4.0
        b0, b1 = max(0.0, hx / self.ppb), (hx + W - KB_W) / self.ppb

        # grid rows
        p.save()
        p.setClipRect(QRectF(KB_W, RULER_H, W - KB_W, GB - RULER_H))
        for pitch in range(bottom_pitch, top_pitch + 1):
            y = self.y_for_pitch(pitch)
            in_key = key.contains(pitch)
            c = tq("focus", .07) if in_key else QColor(255, 255, 255, 8)
            p.fillRect(QRectF(KB_W, y, W - KB_W, ROW), c)
            if pitch_class(pitch) in BLACK:
                p.fillRect(QRectF(KB_W, y, W - KB_W, ROW), QColor(0, 0, 0, 34))
            if pitch_class(pitch) == 0:
                p.setPen(QPen(tq("grid", .9), 1))
                p.drawLine(QPointF(KB_W, y + ROW), QPointF(W, y + ROW))
            else:
                p.setPen(QPen(QColor(255, 255, 255, 10), 1))
                p.drawLine(QPointF(KB_W, y + ROW), QPointF(W, y + ROW))
        # vertical lines
        bpb = max(1, project.beats_per_bar)
        if self.ppb / 4 >= 6:
            p.setPen(QPen(QColor(255, 255, 255, 16), 0.5))
            for k in range(int(b0 * 4), int(b1 * 4) + 2):
                if k % 4:
                    x = self.x_for_beat(k / 4)
                    p.drawLine(QPointF(x, RULER_H), QPointF(x, GB))
        for b in range(int(b0), int(b1) + 2):
            x = self.x_for_beat(b)
            p.setPen(QPen(tq("grid", 1.0) if b % bpb == 0 else QColor(255, 255, 255, 46), 1))
            p.drawLine(QPointF(x, RULER_H), QPointF(x, GB))
        # beyond clip end
        end_x = self.x_for_beat(length)
        if end_x < W:
            p.fillRect(QRectF(end_x, RULER_H, W - end_x, GB - RULER_H), QColor(0, 0, 0, 90))
            p.setPen(QPen(tq("record", .55), 2))
            p.drawLine(QPointF(end_x, RULER_H), QPointF(end_x, GB))
        # notes
        if clip is not None:
            tr = self.track()
            base = col(tr.color if tr else t.focus)
            sel = self.selection
            for n in clip.notes:
                r = self.note_rect(n)
                if r.right() < KB_W or r.left() > W or r.bottom() < RULER_H or r.top() > GB:
                    continue
                vel = self.note_values(n)[3]
                fill = QColor(base)
                fill.setAlphaF(0.45 + 0.55 * max(0.0, min(1.0, vel)))
                if n.id in sel:
                    fill = fill.lighter(135)
                p.setBrush(fill)
                p.setPen(QPen(QColor(255, 255, 255, 230), 1.5) if n.id in sel else QPen(QColor(0, 0, 0, 64), 0.5))
                p.drawRoundedRect(r, 3, 3)
                if r.width() > 30 and n.id in sel:
                    p.setPen(QColor(255, 255, 255, 220))
                    p.setFont(font(6.5, True))
                    p.drawText(r.adjusted(3, 0, -2, 0), Qt.AlignVCenter | Qt.AlignLeft, midi_name(self.note_values(n)[0]))
        if self._marquee is not None:
            r = self._marquee.translated(-hx, -vy)
            p.setBrush(tq("focus", .14))
            p.setPen(QPen(tq("focus", .8), 1))
            p.drawRect(r)
        p.restore()

        self._paint_keyboard(p, bottom_pitch, top_pitch, GB, key)
        self._paint_ruler(p, b0, b1, W, bpb, length)
        self._paint_velocity(p, W, H, GB, clip)
        # corner
        p.fillRect(QRectF(0, 0, KB_W, RULER_H), col(t.bg_b))
        p.fillRect(QRectF(0, GB, KB_W, VEL_H), col(t.bg_b))
        p.setPen(tq("dim"))
        p.setFont(font(6.5, True))
        p.drawText(QRectF(0, GB, KB_W, 16), Qt.AlignCenter, "VEL")
        self._paint_playhead(p, GB, H, W, clip)
        p.end()

    def _paint_keyboard(self, p: QPainter, lo: int, hi: int, GB: float, key):
        t = theme.current()
        p.save()
        p.setClipRect(QRectF(0, RULER_H, KB_W, GB - RULER_H))
        p.fillRect(QRectF(0, RULER_H, KB_W, GB - RULER_H), col(t.bg_b))
        for pitch in range(lo, hi + 1):
            y = self.y_for_pitch(pitch)
            r = QRectF(0, y, KB_W, ROW)
            black = pitch_class(pitch) in BLACK
            p.fillRect(r, QColor(20, 22, 28) if black else QColor(214, 218, 226, 235))
            if key.contains(pitch):
                p.fillRect(r, tq("focus", .18 if not black else .28))
            p.setPen(QPen(QColor(0, 0, 0, 60), 0.5))
            p.drawLine(QPointF(0, y + ROW), QPointF(KB_W, y + ROW))
            if pitch_class(pitch) == 0:
                p.setPen(QColor(30, 30, 36))
                p.setFont(font(6.5, True))
                p.drawText(r.adjusted(0, 0, -4, 0), Qt.AlignRight | Qt.AlignVCenter, midi_name(pitch))
        p.setPen(QPen(tq("grid", 1.0), 1))
        p.drawLine(QPointF(KB_W - 0.5, RULER_H), QPointF(KB_W - 0.5, GB))
        p.restore()

    def _paint_ruler(self, p: QPainter, b0: float, b1: float, W: float, bpb: int, length: float):
        t = theme.current()
        p.fillRect(QRectF(KB_W, 0, W - KB_W, RULER_H), col(t.bg_b))
        p.fillRect(QRectF(KB_W, 0, W - KB_W, RULER_H), tq("panel", .7))
        p.save()
        p.setClipRect(QRectF(KB_W, 0, W - KB_W, RULER_H))
        p.setFont(font(7, True))
        for b in range(int(b0), int(b1) + 2):
            x = self.x_for_beat(b)
            bar, beat = divmod(b, bpb)
            if beat == 0:
                p.setPen(QPen(tq("grid", 1.0), 1))
                p.drawLine(QPointF(x, 3), QPointF(x, RULER_H))
                p.setPen(tq("text") if b < length else tq("dim"))
                p.drawText(QRectF(x + 3, 0, 40, RULER_H), Qt.AlignLeft | Qt.AlignVCenter, f"{bar + 1}")
            elif self.ppb >= 28:
                p.setPen(QPen(tq("grid", .8), 1))
                p.drawLine(QPointF(x, RULER_H - 6), QPointF(x, RULER_H))
                p.setPen(tq("dim"))
                p.drawText(QRectF(x + 3, 0, 40, RULER_H), Qt.AlignLeft | Qt.AlignVCenter, f"{bar + 1}.{beat + 1}")
        p.restore()
        p.setPen(QPen(tq("grid", 1.0), 1))
        p.drawLine(QPointF(0, RULER_H - 0.5), QPointF(W, RULER_H - 0.5))

    def _paint_velocity(self, p: QPainter, W: float, H: float, GB: float, clip):
        t = theme.current()
        p.fillRect(QRectF(0, GB, W, VEL_H), col(t.bg_b))
        p.fillRect(QRectF(KB_W, GB, W - KB_W, VEL_H), tq("panel", .55))
        p.setPen(QPen(tq("grid", 1.0), 1))
        p.drawLine(QPointF(0, GB + 0.5), QPointF(W, GB + 0.5))
        if clip is None:
            return
        p.save()
        p.setClipRect(QRectF(KB_W, GB + 1, W - KB_W, VEL_H - 1))
        top, bot = GB + 8, H - 6
        p.setPen(QPen(QColor(255, 255, 255, 14), 1, Qt.DashLine))
        for frac in (0.5, 1.0):
            y = bot - (bot - top) * frac
            p.drawLine(QPointF(KB_W, y), QPointF(W, y))
        tr = self.track()
        base = col(tr.color if tr else t.focus)
        sel = self.selection
        for n in clip.notes:
            pitch, start, ln, vel = self.note_values(n)
            x = self.x_for_beat(start)
            if x < KB_W - 4 or x > W + 4:
                continue
            y = bot - (bot - top) * max(0.0, min(1.0, vel))
            selected = n.id in sel
            c = QColor(base).lighter(130) if selected else QColor(base)
            c.setAlphaF(1.0 if selected else 0.7)
            p.setPen(QPen(c, 2))
            p.drawLine(QPointF(x + 1, bot), QPointF(x + 1, y))
            p.setBrush(QColor("white") if selected else c)
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(x + 1, y), 3.2, 3.2)
        p.restore()

    def _paint_playhead(self, p: QPainter, GB: float, H: float, W: float, clip):
        self._last_playhead_x = None
        if clip is None:
            return
        beat = self.state.transport_beat - clip.start_beat
        if not (0 <= beat <= clip.length_beats):
            return
        x = self.x_for_beat(beat)
        if x < KB_W or x > W:
            return
        self._last_playhead_x = x
        rec = tq("record")
        p.fillRect(QRectF(x - 1, RULER_H - 4, 2, H - RULER_H + 4), rec)
        draw_triangle_down(p, x, RULER_H - 9, 10, 7, rec)

    def tick_playhead(self):
        vp = self.viewport()
        old = self._last_playhead_x
        c = self.clip
        new = self.x_for_beat(self.state.transport_beat - c.start_beat) if c else None
        for x in {old, new}:
            if x is not None:
                vp.update(QRect(int(x) - 8, 0, 16, vp.height()))

    # ------------------------------------------------------------------ mouse

    def _snap_beat(self, b: float, fine: bool) -> float:
        u = GRID / 4 if fine else GRID
        return round(b / u) * u

    def mousePressEvent(self, e):
        self.setFocus(Qt.MouseFocusReason)
        st = self.state
        st.focus_piano_roll_undo_context()
        clip = self.clip
        if clip is None:
            return
        pos = e.position()
        x, y = pos.x(), pos.y()
        GB = self.grid_bottom()
        mods = e.modifiers()
        additive = bool(mods & (Qt.ShiftModifier | Qt.ControlModifier))
        if y < RULER_H:
            if x >= KB_W and e.button() == Qt.LeftButton:
                self._drag = _Drag("scrub", pos)
                st.scrub(clip.start_beat + max(0.0, self.beat_for_x(x)))
            return
        if x < KB_W and y < GB:
            tr = self.track()
            if tr is not None and e.button() == Qt.LeftButton:
                st.preview_note(tr, self.pitch_for_y(y), 0.3)
            return
        if y >= GB:
            if e.button() == Qt.LeftButton and x >= KB_W:
                self._begin_velocity_drag(pos)
            return
        note = self.note_at(pos)
        if e.button() == Qt.RightButton:
            self._context_menu(note, e.globalPosition().toPoint(), pos)
            return
        if e.button() != Qt.LeftButton:
            return
        if note is not None:
            sel = set(self.selection)
            if additive:
                sel ^= {note.id}
            elif note.id not in sel:
                sel = {note.id}
            st.set_piano_roll_selection(sel)
            r = self.note_rect(note)
            edge = max(5.0, min(9.0, r.width() * 0.3))
            mode = "resize_pending" if r.right() - x <= edge else "move_pending"
            if note.id in sel:
                self._drag = _Drag(mode, pos, note.id)
            tr = self.track()
            if tr is not None and mode == "move_pending" and note.id in sel:
                st.preview_note(tr, note.pitch, 0.2, note.velocity)
            return
        self._drag = _Drag("empty_pending", pos, additive=additive,
                           base_sel=set(self.selection) if additive else set())

    def _begin_velocity_drag(self, pos: QPointF):
        clip = self.clip
        hits = []
        for n in clip.notes:
            x = self.x_for_beat(n.start)
            if abs(x + 1 - pos.x()) <= 4:
                hits.append(n)
        if not hits:
            for n in clip.notes:
                x0 = self.x_for_beat(n.start)
                if x0 <= pos.x() <= x0 + max(4.0, n.length * self.ppb):
                    hits.append(n)
        if not hits:
            return
        sel = self.selection
        if any(n.id in sel for n in hits) and len(sel) > 1:
            targets = [n for n in clip.notes if n.id in sel]
            relative = True
        else:
            targets = hits
            relative = False
        self._drag = _Drag("velocity", pos, vel_targets=targets,
                           vel_base={n.id: n.velocity for n in targets}, additive=relative)
        self._apply_velocity(pos)

    def _vel_from_y(self, y: float) -> float:
        GB = self.grid_bottom()
        top, bot = GB + 8, self.viewport().height() - 6
        return max(0.02, min(1.0, (bot - y) / max(1.0, bot - top)))

    def _apply_velocity(self, pos: QPointF):
        d = self._drag
        v = self._vel_from_y(pos.y())
        if d.additive:
            base_v = self._vel_from_y(d.press.y())
            delta = v - base_v
            for n in d.vel_targets:
                self._preview[n.id] = (n.pitch, n.start, n.length, max(0.02, min(1.0, d.vel_base[n.id] + delta)))
        else:
            for n in d.vel_targets:
                self._preview[n.id] = (n.pitch, n.start, n.length, v)
        self.viewport().update()

    def mouseMoveEvent(self, e):
        d = self._drag
        pos = e.position()
        if d is None:
            self._hover_cursor(pos)
            return
        dist = (pos - d.press).manhattanLength()
        fine = bool(e.modifiers() & Qt.AltModifier)
        clip = self.clip
        if clip is None:
            return
        if d.mode == "scrub":
            self.state.scrub(clip.start_beat + max(0.0, self.beat_for_x(pos.x())))
            return
        if d.mode == "velocity":
            self._apply_velocity(pos)
            return
        if d.mode in ("move_pending", "resize_pending") and dist >= 3:
            d.mode = d.mode.replace("_pending", "")
        if d.mode == "empty_pending" and dist >= 3:
            d.mode = "marquee"
        sel = self.selection
        if d.mode == "move":
            db = self._snap_beat((pos.x() - d.press.x()) / self.ppb, fine)
            dp = -int(round((pos.y() - d.press.y()) / ROW))
            notes = [n for n in clip.notes if n.id in sel]
            if notes:
                min_start = min(n.start for n in notes)
                db = max(db, -min_start)
                lo, hi = min(n.pitch for n in notes), max(n.pitch for n in notes)
                dp = max(-lo, min(127 - hi, dp))
            self._preview = {}
            tr = self.track()
            snap_key = self.state.project.key_snap_enabled and (tr is None or tr.kind.snaps_pitch)
            for n in notes:
                np_ = n.pitch + dp
                if snap_key and dp:
                    np_ = self.state.project.snap(np_)
                self._preview[n.id] = (np_, max(0.0, n.start + db), n.length, n.velocity)
            self.viewport().update()
        elif d.mode == "resize":
            dl = self._snap_beat((pos.x() - d.press.x()) / self.ppb, fine)
            self._preview = {n.id: (n.pitch, n.start, max(GRID / 4 if fine else GRID, n.length + dl), n.velocity)
                             for n in clip.notes if n.id in sel}
            self.viewport().update()
        elif d.mode == "marquee":
            a = QPointF(d.press.x() + self.hx(), d.press.y() + self.vy())
            b = QPointF(pos.x() + self.hx(), pos.y() + self.vy())
            self._marquee = QRectF(a, b).normalized()
            r = self._marquee.translated(-self.hx(), -self.vy())
            ids = {n.id for n in clip.notes if self.note_rect(n).intersects(r)}
            self.state.set_piano_roll_selection(d.base_sel | ids)
            self.viewport().update()

    def _hover_cursor(self, pos: QPointF):
        if pos.y() >= self.grid_bottom() or pos.x() < KB_W or pos.y() < RULER_H:
            self.viewport().setCursor(Qt.PointingHandCursor if pos.x() < KB_W or pos.y() < RULER_H else Qt.SizeVerCursor)
            return
        n = self.note_at(pos)
        if n is None:
            self.viewport().setCursor(Qt.CrossCursor)
            return
        r = self.note_rect(n)
        edge = max(5.0, min(9.0, r.width() * 0.3))
        self.viewport().setCursor(Qt.SizeHorCursor if r.right() - pos.x() <= edge else Qt.OpenHandCursor)

    def mouseReleaseEvent(self, e):
        d = self._drag
        self._drag = None
        clip = self.clip
        if d is None or clip is None:
            self._preview.clear()
            return
        st = self.state
        if d.mode in ("move", "resize", "velocity") and self._preview:
            name = {"move": "Move Notes", "resize": "Resize Notes", "velocity": "Edit Velocity"}[d.mode]
            self._commit_preview(clip, name)
        elif d.mode == "empty_pending":
            beat = self.beat_for_x(d.press.x())
            if 0 <= beat < clip.length_beats:
                start = math.floor(beat / GRID + 1e-9) * GRID
                st.add_piano_roll_note(clip, self.pitch_for_y(d.press.y()), start, GRID, 0.9)
            elif not d.additive:
                st.set_piano_roll_selection(set())
        self._preview.clear()
        self._marquee = None
        self.viewport().update()

    def mouseDoubleClickEvent(self, e):
        note = self.note_at(e.position()) if e.position().y() < self.grid_bottom() else None
        if note is not None and e.button() == Qt.LeftButton:
            # Ableton-style: double-click deletes a note
            self.state.set_piano_roll_selection({note.id})
            self.state.delete_selected_piano_roll_notes()
            return
        self.mousePressEvent(e)

    def _commit_preview(self, clip: Clip, name: str):
        out = []
        for n in clip.notes:
            if n.id in self._preview:
                pitch, start, length, vel = self._preview[n.id]
                c = ClipNote(pitch, start, length, vel)
                c.id = n.id
                out.append(c)
            else:
                out.append(n)
        self._preview = {}
        self.state.edit_piano_roll_notes(clip, out, name)

    # ------------------------------------------------------------------ menus / keys

    def _context_menu(self, note: ClipNote | None, gpos: QPoint, pos: QPointF):
        st = self.state
        clip = self.clip
        m = QMenu(self)
        if note is not None:
            m.addAction("Select Note", lambda: st.set_piano_roll_selection({note.id}))
            m.addAction("Delete Note", lambda: (st.set_piano_roll_selection({note.id}),
                                                st.delete_selected_piano_roll_notes()))
            m.addSeparator()
        m.addAction("Select All", self.select_all)
        a = m.addAction("Copy", self.copy_notes)
        a.setEnabled(bool(self.selection))
        a = m.addAction("Paste", self.paste_notes)
        a.setEnabled(bool(self._clipboard))
        a = m.addAction("Delete Selected", st.delete_selected_piano_roll_notes)
        a.setEnabled(bool(self.selection))
        m.addSeparator()
        m.addAction("Quantize Clip", lambda: st.quantize_clip(clip, GRID))
        m.addAction("Fit Clip to Scale", lambda: st.fit_clip_to_scale(clip))
        m.exec(gpos)

    def select_all(self):
        c = self.clip
        if c is not None:
            self.state.set_piano_roll_selection({n.id for n in c.notes})

    def copy_notes(self):
        c = self.clip
        if c is None:
            return
        self._clipboard = [n.copy() for n in c.notes if n.id in self.selection]
        if self._clipboard:
            self.state.set_status(f"Copied {len(self._clipboard)} note(s)")

    def paste_notes(self):
        c = self.clip
        if c is None or not self._clipboard:
            return
        lo = min(n.start for n in self._clipboard)
        hi = max(n.start + n.length for n in self._clipboard)
        play = self.state.transport_beat - c.start_beat
        if 0 <= play < c.length_beats and not self.state.is_playing and play > 1e-6:
            at = math.floor(play / GRID + 1e-9) * GRID
        else:
            sel = [n for n in c.notes if n.id in self.selection]
            at = max((n.start + n.length for n in sel), default=hi)
            at = math.ceil(at / GRID - 1e-9) * GRID
        new = []
        for n in self._clipboard:
            cn = n.copy()
            cn.start = at + (n.start - lo)
            new.append(cn)
        self.state.edit_piano_roll_notes(c, list(c.notes) + new, "Paste Notes")
        self.state.set_piano_roll_selection({n.id for n in new})

    def nudge(self, db: float = 0.0, dp: int = 0):
        c = self.clip
        sel = self.selection
        if c is None or not sel:
            return
        notes = [n for n in c.notes if n.id in sel]
        if db < 0:
            db = max(db, -min(n.start for n in notes))
        if dp:
            dp = max(-min(n.pitch for n in notes), min(127 - max(n.pitch for n in notes), dp))
        out = []
        for n in c.notes:
            if n.id in sel:
                cn = ClipNote(n.pitch + dp, max(0.0, n.start + db), n.length, n.velocity)
                cn.id = n.id
                out.append(cn)
            else:
                out.append(n)
        self.state.edit_piano_roll_notes(c, out, "Nudge Notes")

    def keyPressEvent(self, e):
        st = self.state
        st.focus_piano_roll_undo_context()
        k = e.key()
        ctrl = bool(e.modifiers() & Qt.ControlModifier)
        shift = bool(e.modifiers() & Qt.ShiftModifier)
        if ctrl and k == Qt.Key_A:
            self.select_all()
        elif k in (Qt.Key_Delete, Qt.Key_Backspace):
            st.delete_selected_piano_roll_notes()
        elif ctrl and k == Qt.Key_C:
            self.copy_notes()
        elif ctrl and k == Qt.Key_V:
            self.paste_notes()
        elif ctrl and k == Qt.Key_D:
            self.copy_notes()
            self.paste_notes()
        elif k == Qt.Key_Left:
            self.nudge(db=-(1.0 if shift else GRID))
        elif k == Qt.Key_Right:
            self.nudge(db=(1.0 if shift else GRID))
        elif k == Qt.Key_Up:
            self.nudge(dp=12 if shift else 1)
        elif k == Qt.Key_Down:
            self.nudge(dp=-12 if shift else -1)
        elif k == Qt.Key_Escape:
            st.set_piano_roll_selection(set())
        else:
            super().keyPressEvent(e)
            return
        e.accept()


class PianoRollView(QWidget):
    def __init__(self, state, parent: QWidget | None = None):
        super().__init__(parent)
        self.state = state
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        header = QWidget()
        hl = QHBoxLayout(header)
        hl.setContentsMargins(12, 6, 12, 6)
        hl.setSpacing(8)
        tc = QVBoxLayout()
        tc.setSpacing(0)
        tc.addWidget(title_label("Piano Roll"))
        self.caption = dim_label("")
        tc.addWidget(self.caption)
        hl.addLayout(tc)
        hl.addSpacing(6)
        hl.addWidget(small_button("Select All", "Ctrl+A", lambda: self.canvas.select_all()))
        hl.addWidget(small_button("Delete Selected", "Delete", lambda: state.delete_selected_piano_roll_notes()))
        hl.addWidget(vline())
        hl.addWidget(small_button("Fit Clip to Scale", None, lambda: state.fit_clip_to_scale(state.piano_roll_clip())))
        hl.addWidget(small_button("Fit Selected to Scale", None,
                                  lambda: state.fit_clip_to_scale(state.piano_roll_clip(), selected_only=True)))
        hl.addWidget(small_button("Generative Disco", None, lambda: state.generative_disco(state.piano_roll_clip())))
        hl.addStretch(1)
        self.snap_label = QLabel()
        self.snap_label.setCursor(Qt.PointingHandCursor)
        self.snap_label.setToolTip("Click to toggle key snap")
        self.snap_label.mousePressEvent = lambda e: state.set_key_snap(not state.project.key_snap_enabled)
        hl.addWidget(self.snap_label)
        hl.addWidget(dim_label("Zoom"))
        self.zoom = QSlider(Qt.Horizontal)
        self.zoom.setRange(12, 240)
        self.zoom.setValue(48)
        self.zoom.setFixedWidth(120)
        hl.addWidget(self.zoom)
        outer.addWidget(header)
        self.stack = QStackedLayout()
        self.empty = EmptyState("No MIDI clip selected.\nCreate one on the selected track or double-click a clip "
                                "in the Arrangement.", "Create MIDI Clip on Selected Track", self._create_clip)
        self.canvas = PianoRollCanvas(state, self)
        self.zoom.valueChanged.connect(lambda v: self.canvas.set_zoom(float(v)))
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.canvas)
        body = QWidget()
        body.setLayout(self.stack)
        outer.addWidget(body, 1)
        self.header = header
        for sig in (state.piano_roll_changed, state.content_changed, state.selection_changed, state.project_changed):
            sig.connect(self.refresh)
        state.transport_changed.connect(self._on_transport)
        state.theme_changed.connect(lambda *_: self.refresh())
        self._timer = playhead_timer(self, state, self.canvas.tick_playhead)
        self.refresh()

    def sync_zoom(self, ppb: float):
        self.zoom.blockSignals(True)
        self.zoom.setValue(int(ppb))
        self.zoom.blockSignals(False)

    def _on_transport(self):
        self._sync_snap()
        self.canvas.viewport().update()

    def _sync_snap(self):
        p = self.state.project
        if p.key_snap_enabled:
            self.snap_label.setText(f"Snap: {p.key.display_name}")
            c = theme.current().play
            self.snap_label.setStyleSheet(f"color: {c}; background: rgba(48,209,88,0.16); border-radius: 6px;"
                                          "padding: 2px 8px; font-weight: 600;")
        else:
            self.snap_label.setText("Snap off")
            self.snap_label.setStyleSheet("color: #9aa0a6; background: rgba(255,255,255,0.06); border-radius: 6px;"
                                          "padding: 2px 8px; font-weight: 600;")

    def refresh(self):
        clip = self.state.piano_roll_clip()
        self._sync_snap()
        if clip is None:
            self.caption.setText("No clip")
            self.stack.setCurrentWidget(self.empty)
            tr = self.state.selected_track
            ok = tr is not None and tr.kind is not InstrumentKind.audio
            self.empty.button.setEnabled(ok)
            return
        tr = self.state.find_clip(clip.id)[0]
        self.caption.setText(f"{clip.name} · {tr.name if tr else ''} · {clip.length_beats:g} beats · "
                             f"{len(clip.notes)} notes")
        self.stack.setCurrentWidget(self.canvas)
        self.canvas.refresh()

    def _create_clip(self):
        st = self.state
        tr = st.selected_track
        if tr is None or tr.kind is InstrumentKind.audio:
            st.set_status("Select an instrument track to create a MIDI clip.")
            return
        st.create_midi_clip(tr, st.snap_arrangement_beat(st.transport_beat, "down"), float(st.project.beats_per_bar),
                            open_piano_roll=True)
