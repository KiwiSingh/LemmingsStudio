"""Right dock (port of ProRightDock + InspectorPanel): Chat · AI · Sound · Splice · Voices · Fifths · Inspect."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QStackedWidget, QVBoxLayout, QWidget

from ..app.base import InspectorTab
from .shell_widgets import Divider, ScrollPage, SegmentedBar, shrink_combos

DOCK_TABS = ["Chat", "AI", "Sound", "Splice", "Voices", "Fifths", "Inspect"]
DOCK_GLYPHS = {"Chat": "💬", "AI": "✧", "Sound": "∿", "Splice": "⊞", "Voices": "🎙", "Fifths": "◎", "Inspect": "⚙"}

# Which dock tab shows a given inspector selection when it is changed from elsewhere
_INSPECTOR_TO_DOCK = {InspectorTab.splice: "Splice", InspectorTab.describe: "Sound", InspectorTab.ai: "AI"}


def _scroll(widget: QWidget) -> ScrollPage:
    shrink_combos(widget)
    sp = ScrollPage(margins=(0, 0, 0, 0), spacing=0)
    sp.body.addWidget(widget)
    sp.body.addStretch(1)
    return sp


def make_inspector_page(state, tab: InspectorTab, on_export=None) -> QWidget:
    if tab is InspectorTab.circle:
        from .theory_panels import CircleOfFifthsView
        return CircleOfFifthsView(state)
    if tab is InspectorTab.chords:
        from .theory_panels import ChordGeneratorView
        return ChordGeneratorView(state)
    if tab is InspectorTab.describe:
        from .ai_panels import SoundAgentView
        return SoundAgentView(state)
    if tab is InspectorTab.ai:
        from .ai_panels import AIAssistantView
        return AIAssistantView(state)
    if tab is InspectorTab.plugins:
        from .ai_panels import InstrumentTargetView
        return InstrumentTargetView(state)
    if tab is InspectorTab.midi:
        from .ai_panels import MIDIControllersView
        return MIDIControllersView(state)
    if tab is InspectorTab.studio:
        from .studio_panel import StudioPanelView
        w = StudioPanelView(state)
        if on_export is not None:
            w.exportRequested.connect(on_export)
        return w
    from .splice_panel import SpliceBrowserView
    return SpliceBrowserView(state)


class InspectorPanel(QWidget):
    """Menu-picker over the 8 inspector tabs, bound to state.inspector."""

    exportRequested = Signal(object, bool)

    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        self.tabs = list(InspectorTab)
        self.from_picker = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.picker = QComboBox()
        for t in self.tabs:
            self.picker.addItem(t.value)
        self.picker.activated.connect(self._picked)
        row = QHBoxLayout()
        row.setContentsMargins(8, 8, 8, 8)
        row.addWidget(self.picker)
        lay.addLayout(row)
        lay.addWidget(Divider())
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)
        self._pages: dict[InspectorTab, QWidget] = {}
        state.inspector_changed.connect(lambda _v: self.show_tab(self.state.inspector))
        self.show_tab(state.inspector)

    def _picked(self, i):
        self.from_picker = True
        try:
            self.state.inspector = self.tabs[i]
        finally:
            self.from_picker = False
        self.show_tab(self.tabs[i])

    def page(self, tab: InspectorTab) -> QWidget:
        if tab not in self._pages:
            w = _scroll(make_inspector_page(self.state, tab, self.exportRequested.emit))
            self._pages[tab] = w
            self.stack.addWidget(w)
        return self._pages[tab]

    def show_tab(self, tab: InspectorTab):
        self.picker.setCurrentIndex(self.tabs.index(tab))
        self.stack.setCurrentWidget(self.page(tab))


class RightDock(QWidget):
    exportRequested = Signal(object, bool)

    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.tabs = SegmentedBar(DOCK_TABS, spacing=2, font_pt=9, wrap=True)
        for b in self.tabs.buttons():
            b.setText(f"{DOCK_GLYPHS[b.text()]} {b.text()}")
            b.setToolButtonStyle(Qt.ToolButtonTextOnly)
        wrap = QWidget()
        wl = QHBoxLayout(wrap)
        wl.setContentsMargins(8, 8, 8, 8)
        wl.addWidget(self.tabs)
        lay.addWidget(wrap)
        lay.addWidget(Divider())
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)
        self._pages: dict[str, QWidget] = {}
        self.tabs.currentChanged.connect(lambda i: self.show_tab(DOCK_TABS[i]))
        state.inspector_changed.connect(self._inspector_changed)
        self.show_tab("AI")

    def current(self) -> str:
        return DOCK_TABS[self.tabs.current()]

    def page(self, name: str) -> QWidget:
        if name not in self._pages:
            self._pages[name] = w = self._create(name)
            self.stack.addWidget(w)
        return self._pages[name]

    def _create(self, name: str) -> QWidget:
        s = self.state
        if name == "Chat":
            from .ai_panels import GeneralChatView
            w = GeneralChatView(s)
            shrink_combos(w)
            return w
        if name == "AI":
            from .ai_panels import AIAssistantView
            return _scroll(AIAssistantView(s))
        if name == "Sound":
            from .ai_panels import SoundAgentView
            return _scroll(SoundAgentView(s))
        if name == "Splice":
            from .splice_panel import SpliceBrowserView
            return _scroll(SpliceBrowserView(s))
        if name == "Voices":
            from .ai_panels import VoiceStudioView
            return _scroll(VoiceStudioView(s))
        if name == "Fifths":
            from .theory_panels import CircleOfFifthsView
            return _scroll(CircleOfFifthsView(s))
        w = InspectorPanel(s)
        shrink_combos(w)
        w.exportRequested.connect(self.exportRequested.emit)
        self.inspector_panel = w
        return w

    def show_tab(self, name: str):
        self.tabs.set_current(DOCK_TABS.index(name))
        self.stack.setCurrentWidget(self.page(name))

    def _inspector_changed(self, _value):
        insp = self.page("Inspect")
        if getattr(insp, "from_picker", False):
            return
        tab = self.state.inspector
        self.show_tab(_INSPECTOR_TO_DOCK.get(tab, "Inspect"))
