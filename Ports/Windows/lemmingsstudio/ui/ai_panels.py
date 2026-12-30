"""AI right-dock panels (port of AIPanels.swift, DescribeASoundView, VoiceAIStudioView):
backend picker, general chat, AI Producer, Sound Agent, instrument targets, MIDI & recording, voices."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFileDialog, QFrame, QGroupBox, QHBoxLayout, QLineEdit,
                               QPlainTextEdit, QProgressBar, QScrollArea, QVBoxLayout, QWidget)

from ..core.model import AudioInputMonitorMode, InstrumentKind, PluginRole
from . import theme as T
from .shell_widgets import (Divider, ElidedLabel, ScrollPage, SegmentedBar, Spinner, Tile, button, clear_layout,
                            hbox, label, set_prop, ui_font, vbox, with_alpha)

BACKENDS = ["Claude API", "Local (Ollama)"]


def backend_offline(state) -> bool:
    return state.ai_backend.startswith("Claude") and not state.claude_api_key.strip()


class PromptEdit(QPlainTextEdit):
    """Multi-line prompt; Ctrl+Enter submits."""

    def __init__(self, text: str = "", placeholder: str = "", lines: int = 3, on_submit=None, parent=None):
        super().__init__(text, parent)
        self.setPlaceholderText(placeholder)
        fm = self.fontMetrics()
        self.setFixedHeight(int(fm.lineSpacing() * lines + 18))
        self._submit = on_submit

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter) and e.modifiers() & Qt.ControlModifier and self._submit:
            self._submit()
            return
        super().keyPressEvent(e)


# =========================================================================== backend / model pickers

class _ModelPicker(QWidget):
    """Ollama model combo with installed markers + download progress."""

    def __init__(self, state, catalog, settings_key: str, title: str, noun: str, parent=None):
        super().__init__(parent)
        self.state = state
        self.catalog = catalog
        self.key = settings_key
        self.noun = noun
        self._pulling: str | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(5)
        self.combo = QComboBox()
        self.combo.activated.connect(self._picked)
        lay.addLayout(hbox(label(title, dim=True, pt=8.5), self.combo, spacing=6))
        self.installed = label("", pt=8.5)
        self.installed.setProperty("ok", True)
        self.download = button(f"⇣ Download {noun} model", self._download, small=True)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        lay.addLayout(hbox(self.installed, self.download, "stretch"))
        lay.addWidget(self.progress)
        state.assistant_changed.connect(self.refresh)
        self.refresh()

    def tag(self) -> str:
        if self.key == "ollamaModelTag":
            return self.state.agent_model_tag()
        return self.state.chat_model_tag()

    def _is_installed(self, tag: str) -> bool:
        inst = self.state.ollama_installed or []
        return tag in inst or any(i.split(":")[0] == tag and tag.count(":") == 0 for i in inst)

    def refresh(self):
        tag = self.tag()
        self.combo.blockSignals(True)
        self.combo.clear()
        for m in self.catalog.all:
            mark = "✓ " if self._is_installed(m.tag) else ""
            self.combo.addItem(f"{mark}{m.label}", m.tag)
        idx = next((i for i, m in enumerate(self.catalog.all) if m.tag == tag), 0)
        self.combo.setCurrentIndex(idx)
        self.combo.blockSignals(False)
        inst = self._is_installed(tag)
        st = self.state.ollama_status
        if self._pulling and (st.startswith("Downloaded") or st.startswith("⚠") or inst):
            self._pulling = None
        self.installed.setText(f"✓ {self.noun.capitalize()} model installed" if inst else "")
        self.installed.setVisible(inst)
        self.download.setVisible(not inst and self._pulling is None)
        self.progress.setVisible(self._pulling is not None)
        self.progress.setValue(int(self.state.ollama_pull_progress * 1000))

    def _picked(self, i):
        self.state.settings.set(self.key, self.combo.itemData(i))
        self.refresh()

    def _download(self):
        self._pulling = self.tag()
        self.state.pull_ollama_model(self._pulling)
        self.refresh()


class AIBackendPicker(QWidget):
    """Segmented "Claude API | Local (Ollama)" + session-only key or Ollama agent model picker."""

    def __init__(self, state, show_model_picker: bool = True, parent=None):
        super().__init__(parent)
        from ..ai.ollama import OllamaCatalog
        self.state = state
        self.show_model_picker = show_model_picker
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.seg = SegmentedBar(BACKENDS, stretch=False)
        self.seg.currentChanged.connect(lambda i: self.state.set_ai_backend(BACKENDS[i]))
        lay.addLayout(hbox(label("AI engine", dim=True, pt=8.5), self.seg, "stretch"))
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.Password)
        self.key.setPlaceholderText("Anthropic API key (this session only)")
        self.key.textChanged.connect(self._key_changed)
        lay.addWidget(self.key)
        self.key_hint = label("", dim=True, pt=8, wrap=True)
        lay.addWidget(self.key_hint)
        self.ollama = QWidget()
        ol = QVBoxLayout(self.ollama)
        ol.setContentsMargins(0, 0, 0, 0)
        ol.setSpacing(5)
        if show_model_picker:
            self.models = _ModelPicker(state, OllamaCatalog, "ollamaModelTag", "Agent model", "agent")
            ol.addWidget(self.models)
            self.models_dir = QLineEdit(state.settings.str("ollamaModelsDir"))
            self.models_dir.setPlaceholderText("Models directory (default)")
            self.models_dir.editingFinished.connect(
                lambda: state.settings.set("ollamaModelsDir", self.models_dir.text().strip()))
            ol.addLayout(hbox(label("⛁", dim=True), self.models_dir))
        else:
            ol.addWidget(label("Chat uses its own chat-tuned Ollama model below. Agentic Sound/Producer models remain "
                               "separate.", dim=True, pt=8, wrap=True))
        self.ollama_status = label("", dim=True, pt=8, wrap=True)
        ol.addWidget(self.ollama_status)
        ol.addLayout(hbox(button("Install/Check Ollama", state.install_ollama, small=True),
                          button("Refresh", state.refresh_ollama_status, small=True), "stretch"))
        lay.addWidget(self.ollama)
        state.assistant_changed.connect(self.refresh)
        self._checked = False
        self.refresh()

    def showEvent(self, e):
        super().showEvent(e)
        if not self._checked and not self.state.ai_backend.startswith("Claude") and \
                self.state.ollama_status == "Ollama not checked":
            self._checked = True
            QTimer.singleShot(200, self.state.refresh_ollama_status)

    def _key_changed(self, text):
        self.state.claude_api_key = text
        self.state.assistant_changed.emit()
        self.state.chat_changed.emit()

    def refresh(self):
        s = self.state
        claude = s.ai_backend.startswith("Claude")
        self.seg.set_current(0 if claude else 1)
        self.key.setVisible(claude)
        self.key_hint.setVisible(claude)
        if self.key.text() != s.claude_api_key:
            self.key.blockSignals(True)
            self.key.setText(s.claude_api_key)
            self.key.blockSignals(False)
        self.key_hint.setText("Paste a Claude API key to enable agentic AI and chat." if not s.claude_api_key
                              else "Claude will drive Sound Agent, AI Producer, and Chat.")
        self.ollama.setVisible(not claude)
        st = s.ollama_status
        self.ollama_status.setText(st)
        set_prop(self.ollama_status, "warn", st.startswith("⚠") or "not running" in st)


# =========================================================================== Chat

class ChatBubble(Tile):
    def __init__(self, role: str, text: str, parent=None):
        super().__init__(parent, alpha=0.08, radius=8)
        acc = T.current().accent
        if role == "You":
            self.tint = with_alpha(T.current().text, 0.07)
        else:
            self.tint = with_alpha(acc, 0.12)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(9, 7, 9, 7)
        lay.setSpacing(3)
        r = label(role, pt=8, bold=True)
        if role != "You":
            r.setStyleSheet(f"color: {T.current().focus};")
        lay.addWidget(r)
        self.text = label(text, pt=9.5, wrap=True, selectable=True)
        lay.addWidget(self.text)


class GeneralChatView(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        from ..ai.ollama import OllamaChatCatalog
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 12)
        lay.setSpacing(9)
        lay.addWidget(label("Chat", headline=True))
        lay.addWidget(label("General production chat. Ask theory, mashup key, arrangement, mixing, workflow, or "
                            "troubleshooting questions without editing the project.", dim=True, pt=8.5, wrap=True))
        lay.addWidget(AIBackendPicker(state, show_model_picker=False))
        self.chat_models = _ModelPicker(state, OllamaChatCatalog, "ollamaChatModelTag", "Chat model", "chat")
        lay.addWidget(self.chat_models)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setMinimumHeight(180)
        inner = QWidget()
        self.log = QVBoxLayout(inner)
        self.log.setContentsMargins(0, 0, 4, 0)
        self.log.setSpacing(8)
        self.scroll.setWidget(inner)
        lay.addWidget(self.scroll, 1)
        self.prompt = PromptEdit("I have tracks in C minor, E-flat major, and G minor. What key should I set the "
                                 "mashup to?", "Ask a general question…", 3, self._ask)
        lay.addWidget(self.prompt)
        self.ask = button("💬 Ask", self._ask, "Ctrl+Enter", accent=True)
        self.spinner = Spinner()
        self.offline = label("Choose Ollama or enter a Claude API key.", pt=8, warn=True)
        lay.addLayout(hbox(self.ask, self.spinner, self.offline, "stretch"))
        self.prompt.textChanged.connect(self._sync)
        state.chat_changed.connect(self.refresh)
        state.assistant_changed.connect(self._sync)
        self._count = -1
        self.refresh()

    def _working(self) -> bool:
        from ..ai.chat import CHAT_THINKING_TEXT
        return bool(self.state.chat_log) and self.state.chat_log[-1].text == CHAT_THINKING_TEXT

    def _sync(self):
        offline = backend_offline(self.state)
        self.chat_models.setVisible(not self.state.ai_backend.startswith("Claude"))
        self.offline.setVisible(offline)
        working = self._working()
        self.spinner.setVisible(working)
        self.ask.setEnabled(not working and not offline and bool(self.prompt.toPlainText().strip()))

    def refresh(self):
        log = self.state.chat_log
        clear_layout(self.log)
        for m in log:
            self.log.addWidget(ChatBubble(m.role, m.text))
        self.log.addStretch(1)
        if len(log) != self._count:
            self._count = len(log)
            QTimer.singleShot(30, lambda: self.scroll.verticalScrollBar().setValue(
                self.scroll.verticalScrollBar().maximum()))
        self._sync()

    def _ask(self):
        text = self.prompt.toPlainText().strip()
        if not text or backend_offline(self.state) or self._working():
            return
        self.prompt.clear()
        self.state.run_general_chat(text)


# =========================================================================== AI Producer

class AIAssistantView(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 12)
        lay.setSpacing(9)
        lay.addWidget(label("AI Producer", headline=True))
        lay.addWidget(label("Edits MIDI, drums, devices, and automation across your project using the selected "
                            "engine.", dim=True, pt=8.5, wrap=True))
        lay.addWidget(AIBackendPicker(state))
        self.prompt = PromptEdit("Add a 4-bar bassline to Sub Bass and automate the lead filter to open up over 8 "
                                 "bars", "Ask for an edit…", 3, self._run)
        lay.addWidget(self.prompt)
        self.run = button("✧ Run", self._run, "Ctrl+Enter", accent=True)
        self.spinner = Spinner()
        lay.addLayout(hbox(self.run, self.spinner, "stretch"))
        self.log_card = Tile(alpha=0.35, radius=8)
        self.log = QVBoxLayout(self.log_card)
        self.log.setContentsMargins(9, 8, 9, 8)
        self.log.setSpacing(3)
        lay.addWidget(self.log_card)
        lay.addStretch(1)
        state.assistant_changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        s = self.state
        busy = bool(s.ai_busy)
        self.spinner.setVisible(busy)
        self.run.setEnabled(not busy and not backend_offline(s))
        clear_layout(self.log)
        lines = s.assistant_log[-40:]
        self.log_card.setVisible(bool(lines))
        for line in lines:
            mono = line.startswith("  •")
            lb = label(line, pt=8.5, wrap=True, selectable=True, mono=mono)
            if line.startswith("⚠"):
                lb.setProperty("warn", True)
            elif not line.startswith("you:"):
                lb.setProperty("dim", True)
            self.log.addWidget(lb)

    def _run(self):
        text = self.prompt.toPlainText().strip()
        if text and not self.state.ai_busy:
            self.state.run_assistant(text)


# =========================================================================== Sound Agent

def sound_target_names(state) -> list[str]:
    from ..plugins.scanner import KNOWN_SYNTHS
    names = ["Built-in Analog", "Vital"]
    for p in getattr(state, "discovered_plugins", []) or []:
        if p.role is not PluginRole.effect and p.name not in names:
            names.append(p.name)
    for n in KNOWN_SYNTHS:
        if n not in names:
            names.append(n)
    return names


class SoundAgentView(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 12)
        lay.setSpacing(9)
        lay.addWidget(label("Sound Agent", headline=True))
        lay.addWidget(label("Describe a sound; the agent designs a patch for the selected track's instrument target "
                            "and applies it.", dim=True, pt=8.5, wrap=True))
        lay.addWidget(AIBackendPicker(state))
        self.target_box = Tile(alpha=0.45, radius=9)
        tl = QVBoxLayout(self.target_box)
        tl.setContentsMargins(9, 8, 9, 8)
        tl.setSpacing(5)
        tl.addLayout(hbox(label("◎ Target instrument / plugin", pt=8.5, bold=True), "stretch",
                          button("Scan", state.scan_plugins, small=True)))
        self.track_label = label("", dim=True, pt=8)
        tl.addWidget(self.track_label)
        self.target = QComboBox()
        self.target.activated.connect(self._target_picked)
        tl.addWidget(self.target)
        self.scan_status = label("", dim=True, pt=7.5, wrap=True)
        tl.addWidget(self.scan_status)
        self.target_note = label("Pick Built-in Analog, Vital, or a scanned VST3/CLAP instrument. Hosted VST3 "
                                 "instruments get live parameter control; others receive a preset handoff note.",
                                 dim=True, pt=7.5, wrap=True)
        tl.addWidget(self.target_note)
        lay.addWidget(self.target_box)
        self.no_track = label("Select an instrument track to design a sound.", dim=True, pt=8.5)
        lay.addWidget(self.no_track)
        self.prompt = PromptEdit(getattr(state, "sound_prompt_draft", "") or "warm detuned analog pad",
                                 "e.g. squelchy acid bass", 3, self._design)
        lay.addWidget(self.prompt)
        self.design = button("🪄 Design patch", self._design, "Ctrl+Enter", accent=True)
        self.spinner = Spinner()
        lay.addLayout(hbox(self.design, self.spinner, "stretch"))
        self.status = label("", pt=8.5, wrap=True, selectable=True)
        lay.addWidget(self.status)
        lay.addWidget(Divider())
        lay.addWidget(label("Replicate Sonic Signature", caption=True))
        self.sig_note = label("", dim=True, pt=8, wrap=True)
        lay.addWidget(self.sig_note)
        self.sig_btn = button("Replicate from selected audio clip", self._replicate, small=True)
        lay.addLayout(hbox(self.sig_btn, "stretch"))
        lay.addStretch(1)
        for sig in (state.selection_changed, state.plugins_changed, state.assistant_changed, state.devices_changed):
            sig.connect(self.refresh)
        state.inspector_changed.connect(self._pull_draft)
        self.refresh()

    def _pull_draft(self, _name=None):
        draft = getattr(self.state, "sound_prompt_draft", None)
        if draft:
            self.prompt.setPlainText(draft)
            self.state.sound_prompt_draft = None

    def refresh(self):
        s = self.state
        t = s.selected_track
        has = t is not None and t.kind is not InstrumentKind.audio
        self.target_box.setVisible(t is not None)
        self.no_track.setVisible(not has)
        if t is not None:
            self.track_label.setText(f"Selected track: {t.name}")
            names = sound_target_names(s)
            cur = t.plugin_target_id or "Built-in Analog"
            if cur not in names:
                names.append(cur)
            self.target.blockSignals(True)
            self.target.clear()
            self.target.addItems(names)
            self.target.setCurrentIndex(names.index(cur))
            self.target.blockSignals(False)
            self.target_note.setVisible(t.kind is not InstrumentKind.analog and t.plugin_target_id is None)
        self.scan_status.setText(s.plugin_scan_status)
        busy = bool(s.ai_busy)
        self.spinner.setVisible(busy)
        self.design.setEnabled(has and not busy)
        st = s.sound_agent_status
        self.status.setText(st)
        self.status.setStyleSheet("color: #FF9F0A;" if st.startswith("⚠") else
                                  f"color: {T.current().play};" if st.startswith("✓") else "")
        clip = s.selected_audio_clip
        self.sig_btn.setEnabled(clip is not None)
        self.sig_note.setText(f"Analyse ‘{clip.display_name}’ and design a matching patch on the selected target."
                              if clip is not None else
                              "Select an audio clip in Arrangement to replicate its sonic signature on a synth.")

    def _target_picked(self, i):
        t = self.state.selected_track
        if t is not None:
            self.state.set_sound_target(t, self.target.itemText(i))

    def _design(self):
        text = self.prompt.toPlainText().strip()
        if text and not self.state.ai_busy:
            self.state.run_sound_agent(text)

    def _replicate(self):
        clip = self.state.selected_audio_clip
        if clip is not None:
            t = self.state.selected_track
            target = t.plugin_target_id if t is not None and t.kind is not InstrumentKind.audio else None
            self.state.replicate_sonic_signature(clip, target)


# =========================================================================== Instruments (plugins)

class InstrumentTargetView(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 12)
        lay.setSpacing(8)
        lay.addWidget(label("Instrument Target", headline=True))
        self.track = label("", dim=True, pt=8.5)
        lay.addWidget(self.track)
        lay.addWidget(label("Built-in & Vital can write presets. Hosted VST3 instruments get live parameter control; "
                            "other targets receive a handoff note.", dim=True, pt=8, wrap=True))
        lay.addWidget(label("Detected instruments", caption=True))
        self.list = vbox(spacing=4)
        lay.addLayout(self.list)
        lay.addLayout(hbox(button("↻ Rescan Plug-ins", state.scan_plugins, small=True), "stretch"))
        self.status = label("", dim=True, pt=8, wrap=True)
        lay.addWidget(self.status)
        lay.addStretch(1)
        state.plugins_changed.connect(self.refresh)
        state.selection_changed.connect(self.refresh)
        state.devices_changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        s = self.state
        t = s.selected_track
        self.track.setText(f"Selected track: {t.name} · target {t.plugin_target_id or 'Built-in Analog'}"
                           if t else "Select a track.")
        clear_layout(self.list)
        insts = [p for p in (s.discovered_plugins or []) if p.role is not PluginRole.effect]
        if not insts:
            self.list.addWidget(label("No instrument plug-ins scanned yet.", dim=True, pt=8))
        for p in insts[:80]:
            row = Tile(alpha=0.45, radius=6)
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 4, 8, 4)
            name = ElidedLabel(f"{p.name}", Qt.ElideRight)
            name.setFont(ui_font(9))
            rl.addWidget(name, 1)
            rl.addWidget(label(p.format.value, dim=True, pt=7, mono=True))
            b = button("Use", lambda p=p: s.drop_plugin(p, s.selected_track), mini=True)
            b.setEnabled(t is not None)
            rl.addWidget(b)
            self.list.addWidget(row)
        self.status.setText(s.plugin_scan_status)


# =========================================================================== MIDI & recording

class MIDIControllersView(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 12)
        lay.setSpacing(8)
        lay.addWidget(label("MIDI & Recording", headline=True))
        lay.addLayout(hbox(label("Controllers", caption=True), "stretch",
                           button("Refresh Ports", state.setup_midi, mini=True)))
        self.ports = vbox(spacing=2)
        lay.addLayout(self.ports)
        lay.addWidget(label("MIDI learn", caption=True))
        self.learn = label("", dim=True, pt=8.5, wrap=True)
        self.cancel = button("Cancel Learn", state.cancel_midi_learn, mini=True)
        lay.addLayout(hbox(self.learn, "stretch", self.cancel))
        lay.addLayout(hbox(label("Mappings", caption=True), "stretch",
                           button("Import from Ableton", state.import_daw_configs, mini=True)))
        self.mappings = vbox(spacing=3)
        lay.addLayout(self.mappings)
        lay.addLayout(hbox(label("Monitor", caption=True), "stretch",
                           button("Clear", state.clear_midi_monitor, mini=True)))
        self.monitor = QPlainTextEdit()
        self.monitor.setReadOnly(True)
        self.monitor.setFont(ui_font(8, mono=True))
        self.monitor.setFixedHeight(110)
        lay.addWidget(self.monitor)
        lay.addWidget(Divider())
        lay.addWidget(label("Recording", caption=True))
        self.arm = QCheckBox()
        self.arm.toggled.connect(self._arm)
        lay.addWidget(self.arm)
        self.monitor_mode = QComboBox()
        for m in AudioInputMonitorMode:
            self.monitor_mode.addItem(m.value, m)
        self.monitor_mode.activated.connect(self._mode)
        self.monitor_row = QWidget()
        mr = QHBoxLayout(self.monitor_row)
        mr.setContentsMargins(0, 0, 0, 0)
        mr.addWidget(label("Monitor", dim=True, pt=8.5))
        mr.addWidget(self.monitor_mode)
        mr.addStretch(1)
        lay.addWidget(self.monitor_row)
        self.input = label("", dim=True, pt=8, wrap=True)
        lay.addWidget(self.input)
        lay.addStretch(1)
        for sig in (state.midi_changed, state.selection_changed, state.mixer_changed, state.recording_changed,
                    state.project_changed):
            sig.connect(self.refresh)
        self.refresh()

    def refresh(self):
        s = self.state
        clear_layout(self.ports)
        names = s.midi_source_names or []
        if not names:
            self.ports.addWidget(label("No MIDI sources detected. Connect a controller and refresh.", dim=True, pt=8))
        for n in names:
            self.ports.addWidget(label(f"🎹 {n}", pt=8.5))
        self.learn.setText(s.midi_learn_status)
        self.cancel.setVisible(s.pending_midi_learn is not None)
        clear_layout(self.mappings)
        maps = s.midi_map.mappings
        if not maps:
            self.mappings.addWidget(label("No mappings yet. Right-click a device parameter › MIDI Learn.",
                                          dim=True, pt=8, wrap=True))
        for m in maps:
            row = Tile(alpha=0.45, radius=6)
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 3, 6, 3)
            rl.addWidget(label(f"{m.control_label} · {m.channel_label}", pt=8, mono=True, weight=QFont.DemiBold))
            rl.addWidget(label(f"→ {m.track_name or 'selected'} · {m.param_id}", dim=True, pt=8), 1)
            rl.addWidget(button("✕", lambda m=m: s.remove_midi_mapping(m), "Remove mapping", mini=True))
            self.mappings.addWidget(row)
        lines = "\n".join(s.midi_monitor_lines[-60:])
        if self.monitor.toPlainText() != lines:
            self.monitor.setPlainText(lines)
            self.monitor.verticalScrollBar().setValue(self.monitor.verticalScrollBar().maximum())
        t = s.selected_track
        self.arm.setVisible(t is not None)
        self.monitor_row.setVisible(t is not None and t.kind is InstrumentKind.audio)
        if t is not None:
            self.arm.blockSignals(True)
            self.arm.setText(f"Arm {t.name} for recording")
            self.arm.setChecked(t.armed)
            self.arm.blockSignals(False)
            self.monitor_mode.setCurrentIndex(list(AudioInputMonitorMode).index(t.audio_input_monitor_mode))
            self.input.setText(f"Input: {t.audio_input_device_name} · channel {t.audio_input_channel_index + 1}"
                               if t.kind is InstrumentKind.audio else
                               "Tip: add an “Audio (Recorded)” track to capture & play back mic input.")

    def _arm(self, _on):
        t = self.state.selected_track
        if t is not None:
            self.state.toggle_track_arm(t)

    def _mode(self, i):
        t = self.state.selected_track
        if t is not None:
            self.state.set_audio_input_monitor_mode(t, AudioInputMonitorMode(self.monitor_mode.itemData(i)))


# =========================================================================== Voices

class VoiceStudioView(QWidget):
    def __init__(self, state, parent=None):
        super().__init__(parent)
        from ..integrations import voice as V
        self.V = V
        self.state = state
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 12)
        lay.setSpacing(11)
        lay.addLayout(hbox(label("🎙 Voice AI", headline=True), "stretch",
                           button("Import Model…", self._import, small=True)))
        lay.addWidget(label("Consent-first voice cloning and voice-to-voice singing. Use your own voice or explicitly "
                            "licensed models only.", dim=True, pt=8.5, wrap=True))
        g1 = QGroupBox("Voice-to-Voice / Singing Conversion")
        gl = QVBoxLayout(g1)
        gl.setSpacing(7)
        self.model = QComboBox()
        self.model.activated.connect(lambda i: state.set_voice_model(self.model.itemData(i)))
        gl.addWidget(self.model)
        self.input_label = ElidedLabel("No input selected", Qt.ElideMiddle)
        self.input_label.setProperty("dim", True)
        gl.addLayout(hbox(button("Choose Input Vocal…", self._choose_input, small=True), self.input_label))
        gl.addWidget(label("Record or pick a clean dry take, convert with a consented model, then the rendered vocal "
                           "is imported back onto the timeline.", dim=True, pt=7.5, wrap=True))
        self.render = button("Render + Import", state.render_voice_to_voice, small=True, accent=True)
        self.out_label = ElidedLabel("", Qt.ElideMiddle)
        self.out_label.setProperty("dim", True)
        gl.addLayout(hbox(button("Output Folder…", self._choose_output, small=True), self.render, self.out_label))
        self.status = label("", dim=True, pt=8, wrap=True, selectable=True)
        gl.addWidget(self.status)
        lay.addWidget(g1)
        g2 = QGroupBox("Voice Cloning Prep")
        g2l = QVBoxLayout(g2)
        g2l.setSpacing(6)
        self.consent = QCheckBox("I have rights/consent for this voice")
        self.guidance = QCheckBox("I read dataset guidance")
        store = state.voice_store()
        self.consent.setChecked(store.clone_consent_checked)
        self.guidance.setChecked(store.clone_dataset_guidance_accepted)
        self.consent.toggled.connect(self._consent)
        self.guidance.toggled.connect(self._consent)
        g2l.addWidget(self.consent)
        g2l.addWidget(self.guidance)
        self.train_btn = button("Choose Training Folder…", self._choose_training, small=True)
        g2l.addLayout(hbox(self.train_btn, "stretch"))
        self.train_label = label(V.MINIMUM_GUIDANCE, dim=True, pt=8, wrap=True)
        g2l.addWidget(self.train_label)
        req = label(V.REQUIRED_CONSENT, pt=7.5, wrap=True, warn=True)
        g2l.addWidget(req)
        lay.addWidget(g2)
        lay.addWidget(label("Installed / available models", caption=True))
        self.models = vbox(spacing=6)
        lay.addLayout(self.models)
        lay.addStretch(1)
        state.voice_changed.connect(self.refresh)
        self.refresh()

    def refresh(self):
        s = self.state
        store = s.voice_store()
        models = store.all_models
        cur = s.selected_voice_model_id or (models[0].id if models else None)
        self.model.clear()
        for m in models:
            self.model.addItem(f"{m.name} · {m.license.value}", m.id)
        idx = next((i for i, m in enumerate(models) if m.id == cur), 0)
        self.model.setCurrentIndex(idx)
        self.input_label.setText(Path(s.voice_input_path).name if s.voice_input_path else "No input selected")
        out = s.settings.str("voiceAIOutputFolder")
        self.out_label.setText(out or "default: Music/Lemmings Studio/Voice Renders")
        self.render.setEnabled(bool(s.voice_input_path) and bool(models))
        self.status.setText(s.voice_status)
        self.train_btn.setEnabled(self.consent.isChecked() and self.guidance.isChecked())
        clear_layout(self.models)
        for m in models:
            card = Tile(alpha=0.55, radius=8)
            cl = QVBoxLayout(card)
            cl.setContentsMargins(8, 7, 8, 7)
            cl.setSpacing(3)
            cl.addLayout(hbox(label(m.name, pt=9.5, bold=True), "stretch", label(m.license.value, dim=True, pt=7.5)))
            cl.addWidget(label(m.style, dim=True, pt=8))
            if m.notes:
                cl.addWidget(label(m.notes, dim=True, pt=7.5, wrap=True))
            self.models.addWidget(card)

    def _consent(self, _on=None):
        store = self.state.voice_store()
        store.clone_consent_checked = self.consent.isChecked()
        store.clone_dataset_guidance_accepted = self.guidance.isChecked()
        self.train_btn.setEnabled(self.consent.isChecked() and self.guidance.isChecked())

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import RVC Voice Model", "",
                                              "RVC model (*.pth *.index *.zip);;All files (*)")
        if path:
            self.state.import_voice_model(path)

    def _choose_input(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose Input Vocal", "",
                                              "Audio (*.wav *.aif *.aiff *.flac *.mp3 *.m4a);;All files (*)")
        if path:
            self.state.set_voice_input(path)

    def _choose_output(self):
        folder = QFileDialog.getExistingDirectory(self, "Voice Render Output Folder",
                                                  self.state.settings.str("voiceAIOutputFolder"))
        if folder:
            self.state.set_voice_output_folder(folder)

    def _choose_training(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose Training Dataset Folder")
        if folder:
            self.train_label.setText(self.V.status_training_folder(Path(folder).name))
