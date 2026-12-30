"""Main window (port of ProDAWShell + ContentView + the menu commands in App.swift)."""
from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QProcess, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QKeySequence
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QSizePolicy, QHBoxLayout, QMainWindow, QMessageBox, QPlainTextEdit,
                               QSplitter, QStackedWidget, QVBoxLayout, QWidget)

from .. import PROJECT_EXTENSION
from ..app.base import DetailDeck, Workspace
from ..audio.export import ExportFormat, ExportOptions
from ..core import paths
from ..core.model import InstrumentKind
from . import theme as T
from .browser import BrowserPanel, import_media_dialog
from .detail_deck import DetailDeckView
from .dialogs import ExportDialog, GlassDialog, ProjectSetupDialog, StemSplitDialog
from .plugin_window import PluginWindowManager
from .right_dock import RightDock
from .shell_widgets import (BackgroundWidget, Divider, GlassCard, SegmentedBar, button, extra_stylesheet, hbox,
                            is_text_input, label, lazy_widget, ui_font)
from .statusbar import StatusBar
from .transport import TransportStrip

log = logging.getLogger(__name__)

WORKSPACES = list(Workspace)
WORKSPACE_VIEWS = {
    Workspace.arrangement: ("arrangement", "ArrangementView"),
    Workspace.pianoRoll: ("piano_roll", "PianoRollView"),
    Workspace.step: ("step_sequencer", "StepSequencerView"),
    Workspace.devices: ("device_rack", "DeviceRackView"),
    Workspace.automation: ("automation_editor", "AutomationView"),
    Workspace.mixer: ("mixer", "MixerView"),
}
PROJECT_FILTER = f"LemmingsStudio Project (*{PROJECT_EXTENSION});;All files (*)"

# Keys that must reach a focused text input instead of firing global shortcuts.
_TEXT_GUARDED_PLAIN = {Qt.Key_Space, Qt.Key_Delete, Qt.Key_Backspace}
_TEXT_GUARDED_CTRL = {Qt.Key_C, Qt.Key_V, Qt.Key_X, Qt.Key_Z, Qt.Key_Y, Qt.Key_A}


def app_stylesheet() -> str:
    """theme.stylesheet() + shell QSS. The global `QWidget { font-family/font-size }` rule is
    moved to QApplication.setFont so per-widget setFont() sizes (readouts, captions) still apply."""
    import re
    css = T.stylesheet()
    css = re.sub(r"(QWidget \{[^}]*?)font-family:[^;]*;\s*font-size:[^;]*;", r"\1", css, count=1)
    return css + extra_stylesheet()


def apply_app_theme(name: str | None = None) -> None:
    """Set the active theme and regenerate the application stylesheet."""
    if name:
        T.set_current(name)
    app = QApplication.instance()
    if app is not None:
        f = app.font()
        if f.family() not in ("Segoe UI", "Inter", "Noto Sans", "DejaVu Sans") or abs(f.pointSizeF() - 10) > 0.01:
            app.setFont(ui_font(10))
        app.setStyleSheet(app_stylesheet())
        for w in app.allWidgets():
            w.update()


class ShortcutGuard(QObject):
    """Application-level event filter: text-field focus guard + Tab/Shift+Tab workspace cycling."""

    def __init__(self, window: "MainWindow"):
        super().__init__(window)
        self.window = window

    def _owned(self, obj) -> bool:
        if not isinstance(obj, QWidget):
            return False
        if QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None:
            return False
        return obj.window() is self.window

    def eventFilter(self, obj, ev):  # noqa: N802
        try:
            return self._filter(obj, ev)
        except (RuntimeError, AttributeError):
            return False

    def _filter(self, obj, ev):
        t = ev.type()
        if t == QEvent.ShortcutOverride:
            if is_text_input(obj if isinstance(obj, QWidget) else QApplication.focusWidget()):
                mods = ev.modifiers() & ~(Qt.KeypadModifier)
                key = ev.key()
                plain = mods in (Qt.NoModifier, Qt.ShiftModifier)
                if (plain and (key in _TEXT_GUARDED_PLAIN or (ev.text() and ev.text().isprintable()))) or \
                        (mods & Qt.ControlModifier and key in _TEXT_GUARDED_CTRL):
                    ev.accept()
                    return True
        elif t == QEvent.KeyPress:
            key = ev.key()
            if key in (Qt.Key_Tab, Qt.Key_Backtab) and not (ev.modifiers() & (Qt.ControlModifier | Qt.AltModifier)) \
                    and self._owned(obj):
                reverse = key == Qt.Key_Backtab or bool(ev.modifiers() & Qt.ShiftModifier)
                self.window.state.cycle_workspace(reverse=reverse)
                return True
        return False


class WorkspaceTabBar(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        self.bar = SegmentedBar([w.value for w in WORKSPACES], accent=True, spacing=2, font_pt=9.5, wrap=True)
        for b in self.bar.buttons():
            b.setStyleSheet("padding: 6px 12px;")
        lay.addWidget(self.bar)
        self.bar.currentChanged.connect(lambda i: setattr(self.state, "workspace", WORKSPACES[i]))
        state.workspace_changed.connect(lambda _v: self.sync())
        self.sync()

    def sync(self):
        self.bar.set_current(WORKSPACES.index(self.state.workspace))


class MainWindow(QMainWindow):
    workspaceShown = Signal(str)

    def __init__(self, state, show_splash: bool = True):
        super().__init__()
        self.state = state
        self.show_splash = show_splash
        self.setObjectName("LemmingsMainWindow")
        self.setMinimumSize(1100, 700)
        self.setAcceptDrops(True)
        self.actions: dict[str, QAction] = {}
        self._dialogs: list = []
        apply_app_theme(state.visual_theme)
        self._build()
        self._build_menus()
        self.plugin_windows = PluginWindowManager(state, self)
        self._guard = ShortcutGuard(self)
        app = QApplication.instance()
        app.installEventFilter(self._guard)
        app.aboutToQuit.connect(lambda: app.removeEventFilter(self._guard))
        state.workspace_changed.connect(lambda _v: self.show_workspace(self.state.workspace))
        state.theme_changed.connect(self._theme_changed)
        state.request_project_setup.connect(self.show_project_setup)
        state.export_changed.connect(self._export_changed)
        for sig in (state.project_changed, state.content_changed, state.devices_changed, state.mixer_changed,
                    state.undo_changed, state.status_changed):
            sig.connect(self._schedule_title)
        self._title_timer = QTimer(self)
        self._title_timer.setInterval(700)
        self._title_timer.timeout.connect(self.update_title)
        self._title_timer.start()
        self.show_workspace(state.workspace)
        self.update_title()
        self.resize(1440, 900)

    # ------------------------------------------------------------------ layout

    def _build(self):
        s = self.state
        central = BackgroundWidget()
        central.setFocusPolicy(Qt.ClickFocus)  # clicking empty chrome takes focus out of text fields
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.transport = TransportStrip(s)
        self.transport.exportRequested.connect(lambda f, st: self.export(f, st))
        tw = QWidget()
        tl = QVBoxLayout(tw)
        tl.setContentsMargins(8, 8, 8, 0)
        tl.addWidget(self.transport)
        root.addWidget(tw)

        self.hsplit = QSplitter(Qt.Horizontal)
        self.hsplit.setHandleWidth(8)
        self.hsplit.setChildrenCollapsible(False)
        # Browser
        self.browser_card = GlassCard(radius=18)
        bl = QVBoxLayout(self.browser_card)
        bl.setContentsMargins(1, 1, 1, 1)
        self.browser = BrowserPanel(s)
        self.browser.spliceFullBrowser.connect(lambda: self.right_dock.show_tab("Splice"))
        self.browser.soundAgentRequested.connect(lambda: self.right_dock.show_tab("Sound"))
        bl.addWidget(self.browser)
        self.browser_card.setMinimumWidth(265)
        self.browser_card.setMaximumWidth(390)
        # Centre
        self.centre_card = GlassCard(radius=18)
        cl = QVBoxLayout(self.centre_card)
        cl.setContentsMargins(1, 1, 1, 1)
        cl.setSpacing(0)
        self.tab_bar = WorkspaceTabBar(s)
        cl.addWidget(self.tab_bar)
        cl.addWidget(Divider())
        self.vsplit = QSplitter(Qt.Vertical)
        self.vsplit.setHandleWidth(6)
        self.vsplit.setChildrenCollapsible(False)
        self.workspace_stack = QStackedWidget()
        self.workspace_stack.setMinimumHeight(300)
        self._workspace_pages: dict[Workspace, QWidget] = {}
        self.vsplit.addWidget(self.workspace_stack)
        deck_wrap = QWidget()
        dl = QVBoxLayout(deck_wrap)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(0)
        dl.addWidget(Divider())
        self.detail_deck = DetailDeckView(s)
        dl.addWidget(self.detail_deck)
        deck_wrap.setMinimumHeight(150)
        deck_wrap.setMaximumHeight(330)
        self.deck_wrap = deck_wrap
        self.vsplit.addWidget(deck_wrap)
        self.vsplit.setStretchFactor(0, 1)
        self.vsplit.setStretchFactor(1, 0)
        cl.addWidget(self.vsplit, 1)
        self.centre_card.setMinimumWidth(440)
        # Right dock
        self.right_card = GlassCard(radius=18)
        rl = QVBoxLayout(self.right_card)
        rl.setContentsMargins(1, 1, 1, 1)
        self.right_dock = RightDock(s)
        self.right_dock.exportRequested.connect(self.export_with_options)
        rl.addWidget(self.right_dock)
        self.right_card.setMinimumWidth(350)
        self.right_card.setMaximumWidth(520)
        for w in (self.browser_card, self.centre_card, self.right_card):
            self.hsplit.addWidget(w)
        self.hsplit.setStretchFactor(0, 0)
        self.hsplit.setStretchFactor(1, 1)
        self.hsplit.setStretchFactor(2, 0)
        sw = QWidget()
        sl = QVBoxLayout(sw)
        sl.setContentsMargins(8, 8, 8, 8)
        sl.addWidget(self.hsplit)
        root.addWidget(sw, 1)
        self.status = StatusBar(s)
        root.addWidget(self.status)
        QTimer.singleShot(0, self._initial_sizes)

    def _initial_sizes(self):
        w = max(1100, self.hsplit.width())
        self.hsplit.setSizes([310, max(460, w - 310 - 405 - 16), 405])
        h = max(450, self.vsplit.height())
        self.vsplit.setSizes([max(300, h - 230), 230])

    def showEvent(self, e):
        super().showEvent(e)
        if not getattr(self, "_focused_once", False):
            self._focused_once = True
            QTimer.singleShot(0, self.centralWidget().setFocus)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if not getattr(self, "_sized", False) and self.isVisible():
            self._sized = True
            QTimer.singleShot(0, self._initial_sizes)

    def workspace_page(self, ws: Workspace) -> QWidget:
        if ws not in self._workspace_pages:
            if ws is Workspace.session:
                from .session_view import SessionView
                w = SessionView(self.state)
            else:
                mod, cls = WORKSPACE_VIEWS[ws]
                w = lazy_widget(mod, cls, self.state)
            self._workspace_pages[ws] = w
            self.workspace_stack.addWidget(w)
        return self._workspace_pages[ws]

    def show_workspace(self, ws: Workspace):
        self.workspace_stack.setCurrentWidget(self.workspace_page(ws))
        self.tab_bar.sync()
        a = self.actions.get(f"ws:{ws.name}")
        if a is not None and not a.isChecked():
            a.setChecked(True)
        self.workspaceShown.emit(ws.value)

    # ------------------------------------------------------------------ menus

    def _act(self, menu, key: str, text: str, slot, shortcut=None, checkable: bool = False,
             tip: str = "") -> QAction:
        a = QAction(text, self)
        a.setObjectName(key)
        if shortcut:
            if isinstance(shortcut, (list, tuple)):
                a.setShortcuts([QKeySequence(x) for x in shortcut])
            else:
                a.setShortcut(QKeySequence(shortcut))
            a.setShortcutContext(Qt.WindowShortcut)
        a.setCheckable(checkable)
        if tip:
            a.setStatusTip(tip)
        a.triggered.connect(lambda checked=False: slot())
        menu.addAction(a)
        self.addAction(a)
        self.actions[key] = a
        return a

    def _build_menus(self):
        s = self.state
        mb = self.menuBar()
        # File
        m = mb.addMenu("&File")
        self._act(m, "new", "New", self.new_project, "Ctrl+N")
        self._act(m, "open", "Open…", self.open_project, "Ctrl+O")
        self.recent_menu = m.addMenu("Open Recent")
        self.recent_menu.aboutToShow.connect(self._fill_recent)
        m.addSeparator()
        self._act(m, "save", "Save", self.save, "Ctrl+S")
        self._act(m, "save_as", "Save As…", self.save_as, "Ctrl+Shift+S")
        m.addSeparator()
        self._act(m, "import", "Import Audio/MIDI…", lambda: import_media_dialog(self, s))
        em = m.addMenu("Export")
        for f in ExportFormat:
            self._act(em, f"export:{f.name}", f"{f.value}…", lambda f=f: self.export(f.value, False))
        em.addSeparator()
        self._act(em, "export:stems", "Stems…", lambda: self.export(ExportFormat.wav.value, True))
        self._act(m, "export_wav", "Export WAV…", lambda: self.export(ExportFormat.wav.value, False), "Ctrl+Shift+E")
        m.addSeparator()
        self._act(m, "exit", "Exit", self.close, "Ctrl+Q")
        # Edit
        m = mb.addMenu("&Edit")
        self._act(m, "undo", "Undo", s.undo, "Ctrl+Z")
        self._act(m, "redo", "Redo", s.redo, ["Ctrl+Shift+Z", "Ctrl+Y"])
        m.addSeparator()
        self._act(m, "copy", "Copy Clip", s.copy_selected_clip, "Ctrl+C")
        self._act(m, "paste", "Paste Clip", lambda: s.paste_clip(), "Ctrl+V")
        self._act(m, "split", "Split at Playhead", s.split_selected_clip_at_playhead, "Ctrl+E")
        self._act(m, "duplicate_track", "Duplicate Track", s.duplicate_selected_track, "Ctrl+Shift+D")
        self._act(m, "delete", "Delete", s.delete_selected_item, ["Delete", "Backspace"])
        m.addSeparator()
        self._act(m, "quantize", "Quantize", lambda: s.quantize_clip(None), "Ctrl+U")
        self._act(m, "toggle_clip", "Toggle Clip Active", lambda: s.toggle_clip_active(None), "Ctrl+0")
        m.addSeparator()
        self._act(m, "settings", "Settings…", self.show_settings, "Ctrl+,")
        m.aboutToShow.connect(self._sync_edit_menu)
        # Lemmings
        m = mb.addMenu("&Lemmings")
        self._act(m, "play", "Play/Pause", s.toggle_play, "Space")
        self._act(m, "record", "Record", s.toggle_record, ["R", "F9"])
        self._act(m, "stop", "Stop", s.stop_transport)
        self._act(m, "return", "Return to Start", s.return_to_start, "Home")
        self._act(m, "metronome", "Toggle Metronome", s.toggle_metronome, "Ctrl+M")
        m.addSeparator()
        self._act(m, "new_sequencer", "New Sequencer Track", lambda: s.create_sequencer_track(), "Ctrl+Shift+T")
        self._act(m, "new_bhangra", "New Bhangra Architect", s.create_bhangra_architect_track)
        self._act(m, "new_2c", "New 2C Guaracha Device", s.create_2c_track)
        self._act(m, "new_bailaton", "New Bailaton Device", lambda: s.create_bailaton_track())
        self._act(m, "new_dubstep", "New Dubstep Wrangler", s.create_dubstep_wrangler_track)
        self._act(m, "new_oscillatron", "New Oscillatron Track", s.create_oscillatron_track)
        self._act(m, "new_lemmingbass", "New LemmingBass Track", s.create_lemmingbass_track)
        am = m.addMenu("New Track")
        for k in InstrumentKind:
            self._act(am, f"add_track:{k.name}", k.value, lambda k=k: s.add_track(k))
        m.addSeparator()
        self._act(m, "group", "Group Selected Tracks", s.group_selected_tracks, "Ctrl+G")
        self._act(m, "ungroup", "Ungroup Selected Tracks", s.ungroup_selected_tracks, "Ctrl+Shift+G")
        m.addSeparator()
        self._act(m, "rescan", "Rescan Plug-ins", s.scan_plugins, "Ctrl+Shift+P")
        self._act(m, "restart_audio", "Restart Audio Engine", self.restart_audio, "Ctrl+Shift+R")
        self._act(m, "ollama", "Install/Check Ollama", s.install_ollama)
        # View
        m = mb.addMenu("&View")
        grp = QActionGroup(self)
        grp.setExclusive(True)
        for i, ws in enumerate(WORKSPACES):
            a = self._act(m, f"ws:{ws.name}", ws.value, lambda ws=ws: setattr(s, "workspace", ws), f"Ctrl+{i + 1}",
                          checkable=True)
            grp.addAction(a)
            a.setChecked(ws is s.workspace)
        a = QAction("Cycle View Tab\tTab", self)
        a.setObjectName("cycle")
        a.triggered.connect(lambda: s.cycle_workspace())
        m.addAction(a)
        self.actions["cycle"] = a
        m.addSeparator()
        for key, text, w, sc in (("toggle_browser", "Show Browser", self.browser_card, "Ctrl+Alt+B"),
                                 ("toggle_dock", "Show Right Dock", self.right_card, "Ctrl+Alt+D"),
                                 ("toggle_deck", "Show Detail Deck", self.deck_wrap, "Ctrl+Alt+E")):
            a = self._act(m, key, text, lambda w=w, key=key: self._toggle_panel(w, key), sc, checkable=True)
            a.setChecked(True)
        self._act(m, "fullscreen", "Full Screen", self.toggle_fullscreen, "F11", checkable=True)
        tm = m.addMenu("Theme")
        tg = QActionGroup(self)
        for t in T.THEMES:
            a = self._act(tm, f"theme:{t.name}", f"{t.emoji}  {t.name}", lambda n=t.name: s.set_theme(n),
                          checkable=True)
            a.setChecked(t.name == T.current().name)
            tg.addAction(a)
        dm = m.addMenu("Detail Deck")
        for d in DetailDeck:
            self._act(dm, f"deck:{d.name}", d.value, lambda d=d: setattr(s, "detail_deck", d))
        # Help
        m = mb.addMenu("&Help")
        self._act(m, "selftest", "Run Self-test…", self.run_self_test)
        self._act(m, "logs", "Open Logs Folder", self.open_logs)
        self._act(m, "diagnostics", "Create Diagnostics Bundle", self.create_diagnostics)
        m.addSeparator()
        self._act(m, "about", "About LemmingsStudio", self.about)

    def _sync_edit_menu(self):
        s = self.state
        self.actions["undo"].setEnabled(s.can_undo)
        self.actions["redo"].setEnabled(s.can_redo)
        has_clip = s.selected_clip_id is not None or s.selected_audio_clip_id is not None
        self.actions["copy"].setEnabled(True)
        self.actions["split"].setEnabled(True)
        self.actions["paste"].setEnabled(True)
        self.actions["toggle_clip"].setEnabled(True)
        self.actions["copy"].setText("Copy Clip" + ("" if has_clip else " (no clip selected)"))

    def _fill_recent(self):
        self.recent_menu.clear()
        rec = [p for p in (self.state.settings.get("recentProjects") or []) if p]
        if not rec:
            a = self.recent_menu.addAction("No recent projects")
            a.setEnabled(False)
            return
        for p in rec[:10]:
            a = self.recent_menu.addAction(Path(p).name, lambda p=p: self.open_path(p))
            a.setToolTip(p)
            a.setEnabled(Path(p).exists())
        self.recent_menu.addSeparator()
        self.recent_menu.addAction("Clear Recent", lambda: self.state.settings.set("recentProjects", []))

    def _toggle_panel(self, w: QWidget, key: str):
        w.setVisible(self.actions[key].isChecked())

    # ------------------------------------------------------------------ title / theme

    def _schedule_title(self, *_):
        QTimer.singleShot(0, self.update_title)

    def update_title(self):
        t = self.state.window_title + (" •" if self.state.dirty else "")
        if self.windowTitle() != t:
            self.setWindowTitle(t)

    def _theme_changed(self, name: str):
        from PySide6.QtGui import QGuiApplication
        QGuiApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            apply_app_theme(name)
        finally:
            QGuiApplication.restoreOverrideCursor()
        for key, a in self.actions.items():
            if key.startswith("theme:"):
                a.setChecked(key == f"theme:{name}")
        self.update()

    # ------------------------------------------------------------------ project actions

    def maybe_save_changes(self, question: str | None = None) -> bool:
        """Ask to save a dirty project. Returns False if the user cancelled."""
        if not self.state.dirty:
            return True
        r = QMessageBox.question(self, "LemmingsStudio",
                                 question or f"Save changes to ‘{self.state.project_display_name}’?",
                                 QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Yes)
        if r == QMessageBox.Cancel:
            return False
        if r == QMessageBox.Yes:
            return self.save()
        return True

    def new_project(self):
        if self.maybe_save_changes():
            self.state.new_project()

    def open_project(self):
        if not self.maybe_save_changes():
            return
        start = str(self.state.current_project_path.parent if self.state.current_project_path else paths.PROJECTS)
        path, _ = QFileDialog.getOpenFileName(self, "Open Project", start, PROJECT_FILTER)
        if path:
            self.state.load_project(path)

    def open_path(self, path: str):
        if self.maybe_save_changes():
            self.state.load_project(path)

    def save(self) -> bool:
        if self.state.current_project_path is None:
            return self.save_as()
        return bool(self.state.save_project())

    def save_as(self) -> bool:
        try:
            paths.PROJECTS.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        name = self.state.project_display_name or "Untitled"
        start = self.state.current_project_path or (paths.PROJECTS / f"{name}{PROJECT_EXTENSION}")
        path, _ = QFileDialog.getSaveFileName(self, "Save Project As", str(start), PROJECT_FILTER)
        if not path:
            return False
        return bool(self.state.save_project(path))

    def open_files(self, files: list[str]):
        for f in files:
            p = Path(f)
            if p.suffix.lower() == PROJECT_EXTENSION:
                self.state.load_project(p)
            elif p.exists():
                self.state.import_media_file(str(p))

    # ------------------------------------------------------------------ export / dialogs

    def export(self, fmt_value: str | None = None, stems: bool = False):
        dlg = ExportDialog(self.state, self, fmt_value, stems)
        self._keep(dlg)
        dlg.show()
        return dlg

    def export_with_options(self, opts: ExportOptions, stems: bool = False):
        dlg = ExportDialog(self.state, self, opts.format, stems)
        dlg.bit_depth.setCurrentIndex(max(0, dlg.bit_depth.findData(opts.bit_depth)))
        dlg.kbps.setCurrentIndex(max(0, dlg.kbps.findData(opts.mp3_kbps)))
        dlg.metronome.setChecked(opts.include_metronome)
        dlg.normalize.setChecked(opts.normalize)
        self._keep(dlg)
        dlg.show()
        dlg.export()

    def _export_changed(self):
        pass

    def show_stem_split(self, clip=None):
        dlg = StemSplitDialog(self.state, clip, self)
        self._keep(dlg)
        dlg.show()
        return dlg

    def open_generic_controls(self, track, slot):
        return self.plugin_windows.open_generic(track, slot)

    def show_settings(self, tab: str = "Appearance"):
        from .settings_dialog import SettingsDialog
        dlg = SettingsDialog(self.state, self, tab)
        self._keep(dlg)
        dlg.show()
        return dlg

    def show_project_setup(self):
        dlg = ProjectSetupDialog(self.state, self)
        self._keep(dlg)
        dlg.open()
        return dlg

    def _keep(self, dlg):
        self._dialogs = [d for d in self._dialogs if _alive(d)]
        self._dialogs.append(dlg)
        dlg.setAttribute(Qt.WA_DeleteOnClose)

    def restart_audio(self):
        self.state.restart_audio()

    # ------------------------------------------------------------------ view

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showMaximized()
        else:
            self.showFullScreen()
        self.actions["fullscreen"].setChecked(self.isFullScreen())

    def launch(self, warmup_done: threading.Event | None = None, on_shown=None):
        """Show the window (with the splash sequence when `show_splash`)."""
        def show_main():
            if self.state.launch_fullscreen:
                self.showMaximized()
            else:
                self.resize(1440, 900)
                self.show()
            self.raise_()
            self.activateWindow()

        if not self.show_splash:
            show_main()
            if on_shown:
                QTimer.singleShot(0, on_shown)
            return
        from .splash import LemmingsSplashWindow, PreSplashWindow, play_startup_sound
        pre = PreSplashWindow()
        splash = LemmingsSplashWindow()
        self._splashes = (pre, splash)

        def after_pre():
            splash.start()
            poll = QTimer(self)
            poll.setInterval(50)

            def check():
                if warmup_done is None or warmup_done.is_set():
                    poll.stop()
                    show_main()
                    splash.raise_()
                    splash.ready()
            poll.timeout.connect(check)
            poll.start()

        def done():
            self._splashes = ()
            if on_shown:
                on_shown()

        pre.finished.connect(after_pre)
        splash.finished.connect(done)
        play_startup_sound()
        pre.start()

    # ------------------------------------------------------------------ help

    def run_self_test(self):
        dlg = GlassDialog(self)
        dlg.setWindowTitle("LemmingsStudio Self-test")
        dlg.resize(760, 520)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.addWidget(label("Self-test", pt=14, bold=True))
        out = QPlainTextEdit()
        out.setReadOnly(True)
        out.setFont(ui_font(9, mono=True))
        lay.addWidget(out, 1)
        status = label("Running…", dim=True)
        lay.addLayout(hbox(status, "stretch", button("Close", dlg.accept)))
        proc = QProcess(dlg)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.readyReadStandardOutput.connect(
            lambda: out.appendPlainText(bytes(proc.readAllStandardOutput()).decode("utf-8", "replace").rstrip()))
        proc.finished.connect(lambda code, _st: status.setText(f"Finished with exit code {code}"))
        proc.errorOccurred.connect(lambda err: status.setText(f"⚠ Could not start self-test ({err})"))
        if getattr(sys, "frozen", False):
            prog, args = sys.executable, ["--self-test"]
        else:
            prog, args = sys.executable, ["-m", "lemmingsstudio", "--self-test"]
        out.appendPlainText(f"> {prog} {' '.join(args)}\n")
        proc.start(prog, args)
        self._keep(dlg)
        dlg.show()
        return dlg

    def open_logs(self):
        from ..core.platform import reveal_in_explorer
        paths.LOGS.mkdir(parents=True, exist_ok=True)
        reveal_in_explorer(paths.LOGS)

    def create_diagnostics(self):
        s = self.state
        s.set_status("Creating diagnostics bundle…")

        def work():
            from ..core.diagnostics import create_bundle
            return create_bundle(s.project, str(s.current_project_path) if s.current_project_path else None)

        def done(path):
            from ..core.platform import reveal_in_explorer
            s.set_status(f"Diagnostics bundle → {path}")
            reveal_in_explorer(path)
        s.run_background("Diagnostics bundle", work, done)

    def about(self):
        from .. import __version__
        QMessageBox.about(self, "About LemmingsStudio",
                          f"<h3>LemmingsStudio {__version__}</h3>"
                          "<p>A creative DAW — Windows edition.</p>"
                          "<p>© MagmaVance LLC. All rights reserved.</p>")

    # ------------------------------------------------------------------ drag & drop files on the window

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        files = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        if files:
            e.acceptProposedAction()
            self.open_files(files)

    # ------------------------------------------------------------------ close

    def closeEvent(self, e):
        if self.state.dirty:
            r = QMessageBox.question(self, "LemmingsStudio", "Save before quitting?",
                                     QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel, QMessageBox.Yes)
            if r == QMessageBox.Cancel or (r == QMessageBox.Yes and not self.save()):
                e.ignore()
                return
        self.state.commit_pending_project_metadata_edits() if not self.state.dirty else None
        try:
            QApplication.instance().removeEventFilter(self._guard)
        except Exception:
            pass
        for w in list(self.plugin_windows.windows.values()):
            try:
                w.close()
            except RuntimeError:
                pass
        e.accept()


def _alive(obj) -> bool:
    try:
        obj.objectName()
        return True
    except RuntimeError:
        return False
