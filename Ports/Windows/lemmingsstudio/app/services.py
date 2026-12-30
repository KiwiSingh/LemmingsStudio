"""AI, Splice, stems, voice, Discord, open samples and export actions (AppState port).

All network/process work runs in background threads via `run_background`;
results are applied on the UI thread.
"""
from __future__ import annotations

import threading
from pathlib import Path

from ..audio import export as X
from ..audio.engine import PlaybackScope
from ..core import paths
from ..core.model import AudioClip, InstrumentKind, TrackGroup
from .base import COLORS, DetailDeck, InspectorTab, Workspace


class ServiceActions:
    def init_services(self):
        from ..ai.chat import initial_chat_log
        self.ai_backend = self.settings.str("aiBackend") or "Local (Ollama)"
        self.claude_api_key = ""  # session only, never persisted (macOS parity)
        self.assistant_log: list[str] = []
        self.chat_log = initial_chat_log()
        self.ai_busy = False
        self.sound_agent_status = ""
        self.ollama_status = "Ollama not checked"
        self.ollama_pull_progress = 0.0
        self.ollama_installed: list[str] = []
        # Splice
        self.splice_status = "Not connected"
        self.splice_results = []
        self.splice_account_summary = "Credits: unknown • Downloads: unknown"
        self.splice_tools = []
        self._splice_client = None
        # Stems
        self.stem_status = ""
        self.stem_progress = 0.0
        self.stem_running = False
        self.selected_stem_outputs = {"drums", "bass", "other", "vocals"}
        self.stem_merge_to_single_track = False
        self.stem_create_submix_group = False
        self._stem_cancel: threading.Event | None = None
        # Voice
        self.voice_status = "Choose a consented voice model and a dry vocal/singing input to render voice-to-voice."
        self.voice_input_path = ""
        self.selected_voice_model_id: str | None = None
        self._voice_store = None
        # Discord
        self.discord_enabled = self.settings.bool("discordRPCEnabled")
        self._discord = None
        self.open_sample_status = ("Open sample libraries are optional downloads. Pick a source and Lemmings will "
                                   "download into your User Library/Open Samples folder.")

    # ------------------------------------------------------------------ AI backends

    def log_assistant(self, line: str):
        self.assistant_log.append(line)
        self.assistant_changed.emit()

    def set_ai_backend(self, name: str):
        self.ai_backend = name
        self.settings.set("aiBackend", name)
        self.assistant_changed.emit()

    def _ollama_client(self):
        from ..ai.ollama import OllamaClient
        d = self.settings.str("ollamaModelsDir") or None
        return OllamaClient(models_directory=d) if d else OllamaClient()

    def agent_model_tag(self) -> str:
        tag = self.settings.str("ollamaModelTag")
        if not tag:
            from ..ai.ollama import OllamaCatalog
            tag = OllamaCatalog.recommended_for_this_machine().tag
            self.settings.set("ollamaModelTag", tag)
        return tag

    def chat_model_tag(self) -> str:
        tag = self.settings.str("ollamaChatModelTag")
        if not tag:
            from ..ai.ollama import OllamaChatCatalog
            tag = OllamaChatCatalog.recommended_for_this_machine().tag
            self.settings.set("ollamaChatModelTag", tag)
        return tag

    def current_backend(self):
        from ..ai.llm import LLMBackend
        if self.ai_backend.startswith("Claude"):
            return LLMBackend.claude(self.claude_api_key) if self.claude_api_key.strip() else LLMBackend.offline()
        return LLMBackend.ollama(self._ollama_client(), self.agent_model_tag())

    def current_chat_backend(self):
        from ..ai.llm import LLMBackend
        if self.ai_backend.startswith("Claude"):
            return LLMBackend.claude(self.claude_api_key) if self.claude_api_key.strip() else LLMBackend.offline()
        return LLMBackend.ollama(self._ollama_client(), self.chat_model_tag())

    def refresh_ollama_status(self):
        def work():
            c = self._ollama_client()
            if not c.is_server_running():
                try:
                    c.ensure_server()
                except Exception as exc:
                    return False, [], str(exc)
            return True, c.installed_models(), ""

        def done(res):
            ok, models, err = res
            self.ollama_installed = models
            self.ollama_status = (f"Ollama running · {len(models)} model(s) installed" if ok
                                  else f"Ollama not running — {err}")
            self.assistant_changed.emit()

        self.run_background("Ollama", work, done)

    def pull_ollama_model(self, tag: str):
        self.ollama_status = f"Downloading {tag}…"
        self.assistant_changed.emit()

        def progress(p):
            frac = getattr(p, "fraction", None) or 0.0
            status = getattr(p, "status", "")
            self.post(lambda: self._pull_progress(tag, frac, status))

        def work():
            self._ollama_client().pull(tag, progress)
            return tag

        def done(_):
            self.ollama_status = f"Downloaded {tag}"
            self.ollama_pull_progress = 1.0
            self.refresh_ollama_status()

        self.run_background("Ollama pull", work, done,
                            lambda e: self._pull_failed(tag, e))

    def _pull_progress(self, tag, frac, status):
        self.ollama_pull_progress = frac
        self.ollama_status = f"{tag}: {status} {frac * 100:.0f}%"
        self.assistant_changed.emit()

    def _pull_failed(self, tag, exc):
        self.ollama_status = f"⚠️ Download of {tag} failed: {exc}"
        self.assistant_changed.emit()

    def install_ollama(self):
        from ..integrations.ollama_bootstrap import OllamaBootstrapper
        self.ollama_status = "Installing Ollama…"
        self.assistant_changed.emit()

        def status(s):
            self.post(lambda: (setattr(self, "ollama_status", s), self.assistant_changed.emit()))

        def work():
            return OllamaBootstrapper().install(status_cb=status)

        self.run_background("Ollama install", work, lambda r: self.refresh_ollama_status())

    # ------------------------------------------------------------------ Sound agent

    def sound_agent_target(self, track=None):
        from ..ai import sound_agent as SA
        track = track or self.selected_track
        if track is None:
            return None
        target = (track.plugin_target_id or "").strip()
        if not target or target == "Built-in Analog":
            return SA.BuiltinAnalogTarget(self.engine.live_stock_analog(track), track)
        if target == "Vital":
            return SA.VitalTarget()
        inst = self.engine.live_instrument(track)
        if inst is not None and hasattr(inst, "parameters") and hasattr(inst, "set_value"):
            return SA.HostedPluginTarget(target, inst)
        return SA.GenericPluginTarget(target, None)

    def run_sound_agent(self, description: str):
        from ..ai.sound_agent import SoundAgent
        track = self.selected_track
        if track is None or not description.strip():
            self.set_status("Select a track and describe a sound.")
            return
        target = self.sound_agent_target(track)
        backend = self.current_backend()
        self.ai_busy = True
        self.sound_agent_status = f"Designing for {target.display_name}…"
        self.assistant_changed.emit()

        def work():
            design = SoundAgent(backend).design(description, target)
            return design, target.apply(design)

        def done(res):
            design, summary = res
            self.ai_busy = False
            self.sound_agent_status = f"✓ {design.preset_name} — {summary}" + (f"\n{design.notes}" if design.notes else "")
            self.log_assistant(f"sound-agent: {design.preset_name} → {summary}")
            self.notify_devices()

        def err(exc):
            self.ai_busy = False
            self.sound_agent_status = f"⚠️ {exc}"
            self.assistant_changed.emit()

        self.run_background("Sound Agent", work, done, err)

    def replicate_sonic_signature(self, clip: AudioClip, target_plugin: str | None = None):
        from ..ai.sound_agent import replicate_sonic_signature
        track = self.selected_track
        if track is None or track.kind is InstrumentKind.audio:
            track = self.add_track(InstrumentKind.analog, name=f"{clip.display_name} Patch")
        if target_plugin:
            track.plugin_target_id = target_plugin
            self.engine.rebuild()
        target = self.sound_agent_target(track)
        backend = self.current_backend()
        self.set_status(f"Replicating sonic signature of ‘{clip.display_name}’ on {target.display_name}…")

        def work():
            return replicate_sonic_signature(clip, target, backend)

        def done(res):
            design, summary = res
            self.log_assistant(f"audio-signature: {design.preset_name} → {summary}")
            self.set_status(f"✓ {design.preset_name} — {summary}")
            self.notify_devices()

        self.run_background("Sonic signature", work, done)

    # ------------------------------------------------------------------ AI producer / chat

    def run_assistant(self, prompt: str):
        from ..ai.producer import AIAssistant, AssistantExecutor, assistant_error_line, assistant_log_lines
        if not prompt.strip():
            return
        backend = self.current_backend()
        self.ai_busy = True
        self.assistant_changed.emit()

        def work():
            return AIAssistant(backend).run(prompt, self.project)

        def done(result):
            self.ai_busy = False
            exec_log = AssistantExecutor.apply(
                self.project, result.ops,
                live_node=lambda t, nid: self.engine.live_node(t, nid),
                on_structure_changed=self.engine.rebuild,
                on_tempo_changed=self.set_project_tempo)
            for line in assistant_log_lines(prompt, result, exec_log):
                self.assistant_log.append(line)
            self.engine.rebuild()
            self.notify_structure()
            self.notify_content()
            self.assistant_changed.emit()

        def err(exc):
            self.ai_busy = False
            self.assistant_log.append(f"you: {prompt}")
            self.assistant_log.append(assistant_error_line(exc))
            self.assistant_changed.emit()

        self.run_background("AI Producer", work, done, err)

    def run_general_chat(self, prompt: str):
        from ..ai.chat import CHAT_EMPTY_REPLY_TEXT, CHAT_OFFLINE_TEXT, CHAT_THINKING_TEXT, ChatMessage, \
            chat_error_text, prepare_chat_request
        from ..ai.llm import LLMClient
        q = prompt.strip()
        if not q:
            return
        backend = self.current_chat_backend()
        self.chat_log.append(ChatMessage("You", q))
        if backend.is_offline:
            self.chat_log.append(ChatMessage("AI", CHAT_OFFLINE_TEXT))
            self.chat_changed.emit()
            return
        system, user = prepare_chat_request(self.chat_log, q, self.project)
        pending = ChatMessage("AI", CHAT_THINKING_TEXT)
        self.chat_log.append(pending)
        self.chat_changed.emit()

        def work():
            text = LLMClient(backend).complete(system, user, False)
            return (text or "").strip() or CHAT_EMPTY_REPLY_TEXT

        def done(reply):
            pending.text = reply
            self.chat_changed.emit()

        def err(exc):
            pending.text = chat_error_text(exc)
            self.chat_changed.emit()

        self.run_background("Chat", work, done, err)

    # ------------------------------------------------------------------ Splice

    def _splice(self):
        from ..integrations.splice_mcp import SpliceClient
        url = self.settings.str("spliceMCPURL")
        token = self.settings.str("spliceBearerToken")
        c = self._splice_client
        if c is None or c.endpoint != url or c.bearer_token != token:
            c = SpliceClient(url, token)
            self._splice_client = c
        return c

    def _splice_set(self, status: str):
        self.splice_status = status
        self.splice_changed.emit()

    def splice_login(self):
        from ..integrations.splice_oauth import SpliceOAuthFlow
        flow = SpliceOAuthFlow(self.settings, on_status=lambda s: self.post(lambda: self._splice_set(s)))

        def work():
            url = flow.begin_login()
            if url is None:
                return None
            return flow.wait_for_callback(300.0)

        def done(token):
            if token:
                self._splice_set("Logged in to Splice — connecting MCP…")
                self.connect_splice()
            else:
                self._splice_set(flow.status or "⚠️ Splice login did not complete.")

        self.run_background("Splice login", work, done)

    def connect_splice(self):
        def work():
            c = self._splice()
            tools = c.connect()
            try:
                acct = c.account_snapshot()
            except Exception:
                acct = None
            return tools, acct

        def done(res):
            tools, acct = res
            self.splice_tools = tools
            if acct is not None:
                self.splice_account_summary = acct.status_text
            self._splice_set(f"Connected — {len(tools)} MCP tools available")

        def err(exc):
            msg = str(exc)
            if "auth" in type(exc).__name__.lower() or "login" in msg.lower():
                self._splice_set("Splice needs login — use ‘Log in with Splice’.")
            else:
                self._splice_set(f"⚠️ {msg}")

        self._splice_set("Connecting…")
        self.run_background("Splice connect", work, done, err)

    def search_splice(self, query: str, sample_type: str | None = None, bpm: int | None = None):
        bmin = bmax = None
        if bpm:
            bmin, bmax = bpm - 3, bpm + 3

        def work():
            return self._splice().search(query, 12, sample_type, bmin, bmax)

        def done(results):
            self.splice_results = results
            fetchable = sum(1 for r in results if r.download_url or r.raw.get("asset_uuid"))
            kind = {"loop": " · loops", "oneshot": " · one-shots"}.get(sample_type or "", "")
            self._splice_set(f"Found {len(results)} results{kind}" +
                             (f" · {fetchable} fetchable" if fetchable else " · Web preview only"))

        self._splice_set(f"Searching “{query}”…")
        self.run_background("Splice search", work, done, lambda e: self._splice_set(f"⚠️ {e}"))

    def splice_download_dir(self) -> Path:
        d = Path(self.settings.str("spliceDownloadDirectory") or paths.DEFAULT_SPLICE_DIR)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def download_splice(self, sample, then=None):
        def work():
            return self._splice().download(sample, self.splice_download_dir())

        def done(path):
            self._splice_set(f"Downloaded {Path(path).name}")
            if then:
                then(Path(path))

        self._splice_set(f"Downloading {sample.name}… (may spend one Splice credit)")
        self.run_background("Splice download", work, done, lambda e: self._splice_set(f"⚠️ {e}"))

    def download_and_import_splice(self, sample, target=None):
        self.download_splice(sample, lambda p: self.import_audio_file(str(p), sample.name, sample.bpm, target))

    def download_splice_as_sequencer_layer(self, sample, track=None, step=None, note=None):
        self.download_splice(sample, lambda p: self.add_sample_layer(str(p), track, step, note))

    def splice_by_id(self, sid: str):
        return next((s for s in self.splice_results if s.id == sid), None)

    # ------------------------------------------------------------------ Stems

    def run_stem_split(self, clip: AudioClip | None = None, model: str = "htdemucs", backend: str = "auto"):
        from ..integrations.stems import StemBackend, StemModel, StemSplitter, render_clip_to_wav
        clip = clip or self.selected_audio_clip
        if clip is None:
            self.set_status("Select an audio clip to split into stems.")
            return
        stems = sorted(self.selected_stem_outputs)
        if not stems:
            return
        src = clip.source_url if clip.source_url and Path(clip.source_url).exists() else None
        self._stem_cancel = threading.Event()
        self.stem_running = True
        self.stem_progress = 0.0
        self.stem_status = f"Separating {', '.join(stems)} from {clip.display_name} with {model} via {backend}…"
        self.export_changed.emit()
        cancel = self._stem_cancel
        samples, sr = clip.active_samples.copy(), clip.sample_rate

        def work():
            path = src
            if path is None:
                import re
                safe = re.sub(r"[^A-Za-z0-9._-]+", "_", clip.display_name)
                tmp = Path(__import__("tempfile").gettempdir()) / "LemmingsSelectedClipStems"
                tmp.mkdir(parents=True, exist_ok=True)
                path = str(render_clip_to_wav(samples, sr, tmp / f"{safe}-{clip.id}.wav"))
            return StemSplitter(self.settings).separate(
                path, StemModel(model), stems, StemBackend.from_raw(backend),
                lambda p: self.post(lambda: self._stem_prog(p)), cancel)

        def done(result):
            self.stem_running = False
            self.import_stem_results(result.files, clip.display_name)
            self.stem_status = (f"Done — imported {len(result.files)} selected stem(s) to new audio track(s). " +
                                " ".join(result.notes))
            self.export_changed.emit()

        def err(exc):
            self.stem_running = False
            self.stem_status = f"⚠️ {exc}"
            self.export_changed.emit()

        self.run_background("Stem split", work, done, err)

    def _stem_prog(self, p):
        self.stem_progress = p
        self.export_changed.emit()

    def cancel_stem_split(self):
        if self._stem_cancel:
            self._stem_cancel.set()

    def import_stem_results(self, files: dict, source_name: str):
        created = []
        if self.stem_merge_to_single_track:
            t = self.make_track(f"Stems · {source_name}", InstrumentKind.audio, COLORS["teal"])
            self.project.tracks.append(t)
            created.append(t)
            for stem in sorted(files):
                self.import_audio_file(str(files[stem]), f"{stem.title()} · {source_name}", target=t)
        else:
            for stem in sorted(files):
                t = self.make_track(f"{stem.title()} · {source_name}", InstrumentKind.audio, COLORS["teal"])
                self.project.tracks.append(t)
                created.append(t)
                self.import_audio_file(str(files[stem]), f"{stem.title()} · {source_name}", target=t)
        if self.stem_create_submix_group and created:
            g = TrackGroup(f"Stem Submix · {source_name}", [t.id for t in created])
            self.project.groups.append(g)
            for t in created:
                t.group_id = g.id
        self.engine.rebuild()
        self.notify_structure()

    # ------------------------------------------------------------------ Voice (RVC)

    def voice_store(self):
        if self._voice_store is None:
            from ..integrations.voice import VoiceModelStore
            self._voice_store = VoiceModelStore()
        return self._voice_store

    def import_voice_model(self, path: str):
        try:
            m = self.voice_store().import_model(path)
            self.selected_voice_model_id = m.id
            self.voice_status = f"Imported voice model {m.name}"
        except Exception as exc:
            self.voice_status = f"⚠️ {exc}"
        self.voice_changed.emit()

    def render_voice_to_voice(self):
        store = self.voice_store()
        out = self.settings.str("voiceAIOutputFolder") or str(paths.VOICE_RENDERS)
        self.voice_status = "Rendering voice-to-voice…"
        self.voice_changed.emit()

        def work():
            return store.render_voice_to_voice(self.voice_input_path, self.selected_voice_model_id, out)

        def done(res):
            path = res[0] if isinstance(res, tuple) else res
            if path and Path(str(path)).exists():
                self.voice_status = f"Rendered {Path(str(path)).name}"
                self.import_media_file(str(path))
            else:
                self.voice_status = str(res[1] if isinstance(res, tuple) and len(res) > 1 else res)
            self.voice_changed.emit()

        self.run_background("Voice", work, done, lambda e: (setattr(self, "voice_status", f"⚠️ {e}"),
                                                             self.voice_changed.emit()))

    # ------------------------------------------------------------------ Discord

    def set_discord_enabled(self, on: bool):
        self.discord_enabled = on
        self.settings.set("discordRPCEnabled", on)
        self.refresh_discord_presence()

    def refresh_discord_presence(self):
        try:
            from ..integrations.discord_rpc import DiscordRichPresenceClient, build_payload, plugin_summary
        except Exception:
            return
        if not self.discord_enabled:
            if self._discord is not None:
                self._discord.clear()
            return
        if self._discord is None:
            self._discord = DiscordRichPresenceClient()
        t = self.selected_track or next((x for x in self.project.tracks if x.armed), None) or (
            self.project.tracks[0] if self.project.tracks else None)
        try:
            summary = plugin_summary(t) if t is not None else "No track"
        except Exception:
            summary = "No inserts"
        payload = build_payload(self.project.name, self.project.tempo, self.project.key.display_name,
                                self.workspace.value, self.is_playing, self._is_recording(),
                                t.name if t else "No track", t.kind.value if t else "None", summary)
        self._discord.update_presence(payload)

    # ------------------------------------------------------------------ Open samples / DAW import

    def download_open_sample_library(self, source):
        from ..integrations.open_samples import download_open_sample_library
        root = Path(self.settings.str("userLibraryFolder") or paths.DEFAULT_USER_LIBRARY)

        def prog(p):
            self.post(lambda: (setattr(self, "open_sample_status", f"Downloading {source.value}… {p * 100:.0f}%"),
                               self.library_changed.emit()))

        def work():
            return download_open_sample_library(source, root, prog)

        def done(path):
            self.open_sample_status = (f"Downloaded {source.value} → {Path(str(path)).name}. Unzip/import from your "
                                       "User Library when ready.") if path else f"{source.value}: metadata only."
            self.library_changed.emit()
            if hasattr(self, "scan_user_library"):
                self.scan_user_library()

        self.run_background("Open samples", work, done)

    def import_daw_configs(self):
        from ..integrations.daw_import import import_all
        res = import_all()
        for m in getattr(res, "mappings", []):
            if hasattr(self, "midi_map"):
                self.midi_map.add_from_dict(m) if hasattr(self.midi_map, "add_from_dict") else None
        self.set_status(getattr(res, "notes", "") or "No Ableton configuration found to import.")
        self.midi_changed.emit()

    # ------------------------------------------------------------------ Export

    def export_audio(self, path: str, opts: X.ExportOptions, stems: bool = False):
        self.commit_pending_project_metadata_edits()
        if self.export_active:
            return
        self._export_cancel = threading.Event()
        self.export_active = True
        self.export_progress = 0.0
        fmt = opts.format.value
        self.export_status = f"Rendering {fmt}… 0%"
        self.export_changed.emit()
        scope = {Workspace.step: PlaybackScope.stepSequencer}.get(self.workspace, PlaybackScope.arrangement)
        cancel = self._export_cancel

        def prog(p):
            self.post(lambda: self._export_prog(fmt, p))

        def work():
            if stems:
                return X.export_stems(self.project, Path(path), opts, self.engine.sample_rate, live=self.engine,
                                      progress=prog, cancel=cancel)
            return X.export_project(self.project, Path(path), opts, self.engine.sample_rate, live=self.engine,
                                    scope=scope, progress=prog, cancel=cancel)

        def done(rep):
            self.export_active = False
            self.export_progress = 1.0
            if isinstance(rep, list):
                clipped = any(r.clipped for r in rep)
                peak = max((r.peak_dbfs for r in rep), default=-120.0)
                self.export_status = (f"Exported {len(rep)} stems → {Path(path).name} · Peak {peak:.1f} dBFS · " +
                                      ("⚠️ Clipping detected" if clipped else "✓ No clipping"))
                self.export_did_clip, self.export_peak_dbfs = clipped, peak
            else:
                self.export_status = rep.status()
                self.export_did_clip, self.export_peak_dbfs = rep.clipped, rep.peak_dbfs
            self.set_status(self.export_status)
            self.export_changed.emit()

        def err(exc):
            self.export_active = False
            self.export_status = f"⚠️ {exc}"
            self.set_status(self.export_status)
            self.export_changed.emit()

        self.run_background("Export", work, done, err)

    def _export_prog(self, fmt, p):
        self.export_progress = p
        self.export_status = f"Rendering {fmt}… {int(p * 100)}%"
        self.export_changed.emit()

    def cancel_export(self):
        if self._export_cancel:
            self._export_cancel.set()

    # ------------------------------------------------------------------ shell helpers (Windows UI)

    def set_voice_input(self, path: str):
        from ..integrations.voice import status_selected_input
        self.voice_input_path = path or ""
        if path:
            self.voice_status = status_selected_input(Path(path).name)
        self.voice_changed.emit()

    def set_voice_model(self, model_id: str | None):
        self.selected_voice_model_id = model_id
        self.voice_changed.emit()

    def set_voice_output_folder(self, folder: str):
        from ..integrations.voice import status_output_folder
        self.settings.set("voiceAIOutputFolder", folder)
        self.voice_status = status_output_folder(Path(folder).name)
        self.voice_changed.emit()

