"""Session clip-launcher matrix (port of SessionMatrixView / SessionTrackHeader / SessionSlotView).

Custom-painted for speed: SCENES column 86 px, track columns 138 px, headers 36 px, slots 58 px.
Audio files (or `lemmings-sample:` payloads) can be dropped on a slot to import at that scene's beat.
"""
from __future__ import annotations

import math
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QScrollArea, QSpinBox, QVBoxLayout, QWidget

from ..app.devices import SAMPLE_PREFIX
from ..audio import fileio
from ..core.model import InstrumentKind
from . import theme as T
from .shell_widgets import Divider, label, tc, ui_font, with_alpha

PAD = 12
SCENE_W = 86
TRACK_W = 138
HEADER_H = 36
SLOT_H = 58


def scene_beats(project) -> float:
    return float(max(1, project.beats_per_bar) * 4)


def slot_clip(track, scene: int, project):
    """First MIDI clip, then first audio clip, whose start falls in `scene`."""
    span = scene_beats(project)
    for c in track.clips:
        if int(math.floor(c.start_beat / span)) == scene:
            return c
    for c in track.audio_clips:
        if int(math.floor(c.start_beat / span)) == scene:
            return c
    return None


def _drop_paths(md) -> list[str]:
    paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile()] if md.hasUrls() else []
    if not paths and md.hasText() and md.text().startswith(SAMPLE_PREFIX):
        paths = [md.text()[len(SAMPLE_PREFIX):]]
    ok = fileio.AUDIO_EXTENSIONS | fileio.VIDEO_EXTENSIONS | fileio.MIDI_EXTENSIONS \
        if isinstance(fileio.AUDIO_EXTENSIONS, (set, frozenset)) else \
        set(fileio.AUDIO_EXTENSIONS) | set(fileio.VIDEO_EXTENSIONS) | set(fileio.MIDI_EXTENSIONS)
    return [p for p in paths if Path(p).suffix.lower().lstrip(".") in ok]


class SessionGrid(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self.scenes = int(getattr(state, "session_scene_count", 8) or 8)
        self.setMouseTracking(True)
        self.setAcceptDrops(True)
        self._hover = None
        self._drop = None
        self._update_size()

    # ------------------------------------------------------------------ geometry

    def _update_size(self):
        n = len(self.state.project.tracks)
        self.setFixedSize(PAD * 2 + SCENE_W + TRACK_W * max(1, n), PAD * 2 + HEADER_H + SLOT_H * self.scenes)
        self.update()

    def set_scenes(self, n: int):
        self.scenes = n
        self.state.session_scene_count = n
        self._update_size()

    def cell_at(self, pos: QPointF):
        """→ ("header", ti) | ("scene", si) | ("slot", ti, si) | None"""
        x, y = pos.x() - PAD, pos.y() - PAD
        tracks = self.state.project.tracks
        if x < 0 or y < 0:
            return None
        if y < HEADER_H:
            if x >= SCENE_W:
                ti = int((x - SCENE_W) // TRACK_W)
                if 0 <= ti < len(tracks):
                    return ("header", ti)
            return None
        si = int((y - HEADER_H) // SLOT_H)
        if si >= self.scenes:
            return None
        if x < SCENE_W:
            return ("scene", si)
        ti = int((x - SCENE_W) // TRACK_W)
        if 0 <= ti < len(tracks):
            return ("slot", ti, si)
        return None

    @staticmethod
    def slot_rect(ti: int, si: int) -> QRectF:
        return QRectF(PAD + SCENE_W + ti * TRACK_W, PAD + HEADER_H + si * SLOT_H, TRACK_W, SLOT_H)

    # ------------------------------------------------------------------ painting

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        th = T.current()
        proj = self.state.project
        grid_pen = QPen(tc("grid"), 0.5)
        # header
        r = QRectF(PAD, PAD, SCENE_W, HEADER_H)
        p.fillRect(r, tc("panel", 0.6))
        p.setPen(th.dim)
        p.setFont(ui_font(7.5, QFont.Bold))
        p.drawText(r, Qt.AlignCenter, "SCENES")
        p.setPen(grid_pen)
        p.drawRect(r)
        for ti, t in enumerate(proj.tracks):
            r = QRectF(PAD + SCENE_W + ti * TRACK_W, PAD, TRACK_W, HEADER_H)
            sel = t.id in self.state.selected_track_ids
            p.fillRect(r, with_alpha(t.color, 0.22) if sel else tc("panel", 0.9))
            if self._hover == ("header", ti):
                p.fillRect(r, with_alpha(th.text, 0.05))
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(t.color))
            p.drawRoundedRect(QRectF(r.x() + 7, r.center().y() - 11, 5, 22), 2, 2)
            p.setPen(QColor(th.text))
            p.setFont(ui_font(8.5, QFont.DemiBold))
            fm = p.fontMetrics()
            p.drawText(QRectF(r.x() + 18, r.y() + 4, r.width() - 24, 16), Qt.AlignLeft | Qt.AlignVCenter,
                       fm.elidedText(t.name, Qt.ElideRight, int(r.width() - 24)))
            p.setPen(QColor(th.dim))
            p.setFont(ui_font(6.5))
            fm = p.fontMetrics()
            p.drawText(QRectF(r.x() + 18, r.y() + 19, r.width() - 24, 13), Qt.AlignLeft | Qt.AlignVCenter,
                       fm.elidedText(t.kind.value, Qt.ElideRight, int(r.width() - 24)))
            p.setPen(grid_pen)
            p.setBrush(Qt.NoBrush)
            p.drawRect(r)
        # rows
        playing_scene = int(self.state.transport_beat // scene_beats(proj)) if self.state.is_playing else -1
        for si in range(self.scenes):
            r = QRectF(PAD, PAD + HEADER_H + si * SLOT_H, SCENE_W, SLOT_H)
            p.fillRect(r, tc("panel2", 0.5))
            if self._hover == ("scene", si):
                p.fillRect(r, with_alpha(th.play, 0.12))
            if si == playing_scene:
                p.fillRect(r, with_alpha(th.play, 0.18))
            p.setPen(QColor(th.play))
            p.setBrush(QColor(th.play))
            c = QPointF(r.x() + 16, r.center().y())
            tri = QPainterPath()
            tri.moveTo(c.x() - 3.5, c.y() - 5)
            tri.lineTo(c.x() + 5, c.y())
            tri.lineTo(c.x() - 3.5, c.y() + 5)
            tri.closeSubpath()
            p.setPen(Qt.NoPen)
            p.drawPath(tri)
            p.setPen(QColor(th.play))
            p.setFont(ui_font(8.5, QFont.DemiBold))
            p.drawText(r.adjusted(26, 0, 0, 0), Qt.AlignLeft | Qt.AlignVCenter, f"Scene {si + 1}")
            p.setPen(grid_pen)
            p.setBrush(Qt.NoBrush)
            p.drawRect(r)
            for ti, t in enumerate(proj.tracks):
                self._paint_slot(p, ti, si, t, proj, th, grid_pen)

    def _paint_slot(self, p, ti, si, t, proj, th, grid_pen):
        r = self.slot_rect(ti, si)
        clip = slot_clip(t, si, proj)
        hover = self._hover == ("slot", ti, si)
        if clip is not None:
            inner = r.adjusted(2, 2, -2, -2)
            col = with_alpha(t.color, 0.72 if clip.is_active else 0.32)
            if hover:
                col = with_alpha(t.color, 0.86)
            p.setPen(Qt.NoPen)
            p.setBrush(col)
            p.drawRoundedRect(inner, 5, 5)
            is_midi = hasattr(clip, "notes")
            title = clip.name if is_midi else (getattr(clip, "display_name", None) or t.name)
            sub = f"MIDI · {int(clip.length_beats)} beats" if is_midi else "Audio"
            p.setPen(QColor("white"))
            tri = QPainterPath()
            x0, y0 = inner.x() + 8, inner.y() + 13
            tri.moveTo(x0, y0 - 4)
            tri.lineTo(x0 + 7, y0)
            tri.lineTo(x0, y0 + 4)
            tri.closeSubpath()
            p.fillPath(tri, QColor("white"))
            p.setFont(ui_font(8.5, QFont.DemiBold))
            fm = p.fontMetrics()
            p.drawText(QRectF(inner.x() + 19, inner.y() + 4, inner.width() - 24, 18), Qt.AlignLeft | Qt.AlignVCenter,
                       fm.elidedText(title, Qt.ElideRight, int(inner.width() - 24)))
            p.setPen(QColor(255, 255, 255, 200))
            p.setFont(ui_font(7))
            p.drawText(QRectF(inner.x() + 8, inner.y() + 24, inner.width() - 12, 16), Qt.AlignLeft | Qt.AlignVCenter,
                       sub)
            if self._is_playing_clip(clip, proj):
                p.setPen(QPen(QColor("white"), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(inner, 5, 5)
        else:
            drop = self._drop == (ti, si)
            p.fillRect(r, with_alpha(th.accent, 0.25) if drop else tc("panel2", 0.22 if not hover else 0.5))
            audio = t.kind is InstrumentKind.audio
            p.setPen(QColor(th.dim))
            p.setFont(ui_font(11, QFont.Bold))
            p.drawText(QRectF(r.x(), r.y() + 8, r.width(), 20), Qt.AlignCenter, "∿" if audio else "+")
            p.setFont(ui_font(7))
            p.drawText(QRectF(r.x(), r.y() + 28, r.width(), 16), Qt.AlignCenter,
                       "drop audio" if audio else "new clip")
        p.setPen(grid_pen)
        p.setBrush(Qt.NoBrush)
        p.drawRect(r)

    def _is_playing_clip(self, clip, proj) -> bool:
        if not self.state.is_playing:
            return False
        b = self.state.transport_beat
        end = clip.end_beat if hasattr(clip, "end_beat") else clip.start_beat + clip.arrangement_length_beats(
            proj.tempo)
        return clip.start_beat <= b < end

    # ------------------------------------------------------------------ interaction

    def mouseMoveEvent(self, e):
        h = self.cell_at(e.position())
        if h != self._hover:
            self._hover = h
            self.setCursor(Qt.PointingHandCursor if h else Qt.ArrowCursor)
            self.update()

    def leaveEvent(self, e):
        self._hover = None
        self.update()

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        cell = self.cell_at(e.position())
        if cell is None:
            return
        s = self.state
        tracks = s.project.tracks
        if cell[0] == "header":
            s.select_track(tracks[cell[1]], extending=bool(e.modifiers() & Qt.ShiftModifier))
        elif cell[0] == "scene":
            s.launch_scene(cell[1])
        else:
            _k, ti, si = cell
            t = tracks[ti]
            clip = slot_clip(t, si, s.project)
            if clip is not None:
                s.select_arrangement_clip(t, clip)
                s.launch_clip(clip)
            elif t.kind is not InstrumentKind.audio:
                s.create_scene_clip(t, si)
        self.update()

    def dragEnterEvent(self, e):
        if _drop_paths(e.mimeData()):
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        cell = self.cell_at(e.position())
        if cell and cell[0] == "slot" and _drop_paths(e.mimeData()):
            self._drop = (cell[1], cell[2])
            e.acceptProposedAction()
        else:
            self._drop = None
            e.ignore()
        self.update()

    def dragLeaveEvent(self, e):
        self._drop = None
        self.update()

    def dropEvent(self, e):
        cell = self.cell_at(e.position())
        self._drop = None
        paths = _drop_paths(e.mimeData())
        if not (cell and cell[0] == "slot" and paths):
            return
        e.acceptProposedAction()
        track = self.state.project.tracks[cell[1]]
        for i, path in enumerate(paths):
            self.state.import_audio_to_scene(path, track, cell[2] + i)
        self.update()


class SessionView(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(12, 8, 12, 8)
        head.setSpacing(10)
        head.addWidget(label("▦ Session", headline=True))
        head.addWidget(label("Launch clips/scenes · click empty slots to create MIDI clips · drop audio on audio "
                             "slots", dim=True, pt=8))
        head.addStretch(1)
        head.addWidget(label("Scenes:", pt=8.5))
        self.scenes = QSpinBox()
        self.scenes.setRange(4, 16)
        self.scenes.setValue(int(getattr(state, "session_scene_count", 8) or 8))
        self.scenes.setFixedWidth(60)
        head.addWidget(self.scenes)
        lay.addLayout(head)
        lay.addWidget(Divider())
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidgetResizable(False)
        self.grid = SessionGrid(state)
        self.scroll.setWidget(self.grid)
        self.scroll.viewport().setAutoFillBackground(False)
        lay.addWidget(self.scroll, 1)
        self.scenes.valueChanged.connect(self.grid.set_scenes)
        for sig in (state.project_changed, state.content_changed, state.selection_changed):
            sig.connect(self.grid._update_size)
        state.theme_changed.connect(lambda _n: self.grid.update())
        state.transport_changed.connect(self.grid.update)
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(lambda: self.grid.update() if self.state.is_playing and self.isVisible() else None)
        self._timer.start()

    def paintEvent(self, _e):
        p = QPainter(self)
        bg = QColor(T.current().bg_c)
        bg.setAlphaF(0.35)
        p.fillRect(self.rect().adjusted(0, 40, 0, 0), bg)
