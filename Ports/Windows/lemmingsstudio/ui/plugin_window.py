"""Plug-in editor windows.

`PluginWindowManager` listens to `state.request_open_plugin_editor(track, slot)` and asks the
backend to open the native editor (child process). When there is no live node or no
editor could be opened, a "Generic Controls" window (760×620, "<name> · Generic Controls")
shows one slider per automatable parameter of the live node (LemmingsGenericAUEditorView port).
"""
from __future__ import annotations

import logging

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QFont, QPainter
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QSlider, QVBoxLayout, QWidget

from ..plugins.editor import generic_editor_description
from . import theme as T
from .shell_widgets import ScrollPage, Tile, button, clear_layout, hbox, label, ui_font

log = logging.getLogger(__name__)

STEPS = 1000


class _ParamRow(Tile):
    def __init__(self, node, row: dict, parent=None):
        super().__init__(parent, alpha=0.35 / 0.62, radius=8)
        self.node = node
        self.row = row
        lo, hi = float(row["min"]), float(row["max"])
        self.lo, self.hi = lo, max(hi, lo + 1e-4)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(9, 6, 9, 7)
        lay.setSpacing(4)
        self.value = label(str(row.get("display", "")), dim=True, pt=8, mono=True)
        lay.addLayout(hbox(label(row["name"] or row["id"], pt=8.5, bold=True), "stretch", self.value))
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, STEPS)
        self.slider.setValue(self._to_pos(float(row["value"])))
        self.slider.valueChanged.connect(self._changed)
        lay.addWidget(self.slider)

    def _to_pos(self, v: float) -> int:
        return int(round((min(max(v, self.lo), self.hi) - self.lo) / (self.hi - self.lo) * STEPS))

    def _changed(self, pos: int):
        v = self.lo + (self.hi - self.lo) * pos / STEPS
        try:
            self.node.set_param(self.row["id"], v)
        except Exception as exc:  # noqa: BLE001
            log.warning("set_param failed: %s", exc)
        disp = ""
        if hasattr(self.node, "display_value"):
            try:
                disp = self.node.display_value(self.row["id"])
            except Exception:
                disp = ""
        self.value.setText(disp or f"{v:.3f}")

    def sync(self):
        try:
            v = float(self.node.get_param(self.row["id"]))
        except Exception:
            return
        if not self.slider.isSliderDown():
            self.slider.blockSignals(True)
            self.slider.setValue(self._to_pos(v))
            self.slider.blockSignals(False)


class GenericControlsWindow(QWidget):
    def __init__(self, state, track, slot, node, parent=None):
        super().__init__(parent, Qt.Window)
        self.state = state
        self.track = track
        self.slot = slot
        self.node = node
        name = getattr(slot, "name", None) or getattr(node, "display_name", "Plug-in")
        self.setWindowTitle(f"{name} · Generic Controls")
        self.resize(760, 620)
        self.setAttribute(Qt.WA_DeleteOnClose)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 18, 18, 18)
        lay.setSpacing(12)
        title = QVBoxLayout()
        title.setSpacing(2)
        title.addWidget(label(name, pt=14, bold=True))
        title.addWidget(label(f"Generic parameter control surface · track ‘{track.name}’", dim=True, pt=8.5))
        native = button("Open Native Editor", self._native, small=True)
        lay.addLayout(hbox(label("⚙", pt=22), title, "stretch", native))
        lay.addWidget(label("The plug-in did not provide an editor window to the host (or hosting is unavailable), so "
                            "LemmingsStudio is showing a safe generic parameter panel instead. Changes apply live and "
                            "are saved with the project.", dim=True, pt=8.5, wrap=True))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter parameters…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _t: self._build())
        lay.addWidget(self.search)
        self.scroll = ScrollPage(self, margins=(0, 0, 8, 0), spacing=8)
        lay.addWidget(self.scroll, 1)
        self._rows: list[_ParamRow] = []
        self._build()
        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._sync)
        self._timer.start()

    def _build(self):
        clear_layout(self.scroll.body)
        self._rows = []
        rows = generic_editor_description(self.node) if self.node is not None else []
        q = self.search.text().strip().lower()
        if q:
            rows = [r for r in rows if q in (r["name"] or r["id"]).lower()]
        if not rows:
            self.scroll.body.addWidget(label("No parameters\n\nThis plug-in did not expose automatable parameters to "
                                             "the host. It may still run internally or need its own standalone UI.",
                                             dim=True, wrap=True))
        for r in rows[:600]:
            w = _ParamRow(self.node, r)
            self._rows.append(w)
            self.scroll.body.addWidget(w)
        self.scroll.body.addStretch(1)

    def _sync(self):
        if self.isVisible():
            for r in self._rows:
                r.sync()

    def _native(self):
        self.state.open_plugin_editor(self.track, self.slot)

    def paintEvent(self, _e):
        p = QPainter(self)
        T.paint_background(p, QRectF(self.rect()))


class PluginWindowManager:
    def __init__(self, state, parent: QWidget):
        self.state = state
        self.parent = parent
        self.windows: dict = {}
        state.request_open_plugin_editor.connect(self.open_editor)

    def open_editor(self, track, slot):
        session = None
        try:
            session = self.state.open_plugin_editor(track, slot)
        except Exception as exc:  # noqa: BLE001
            log.warning("native editor failed: %s", exc)
        if session is None:
            node = self.state.live_plugin_for_slot(track, slot)
            if node is not None:
                self.open_generic(track, slot, node)

    def open_generic(self, track, slot, node=None):
        node = node if node is not None else self.state.live_plugin_for_slot(track, slot)
        key = getattr(slot, "id", id(slot))
        w = self.windows.get(key)
        try:
            if w is not None and w.isVisible():
                w.raise_()
                w.activateWindow()
                return w
        except RuntimeError:
            pass
        w = GenericControlsWindow(self.state, track, slot, node)
        w.destroyed.connect(lambda *_: self.windows.pop(key, None))
        self.windows[key] = w
        w.show()
        return w

    def is_plugin_window(self, widget) -> bool:
        win = widget.window() if widget is not None else None
        return any(win is w for w in list(self.windows.values()))
