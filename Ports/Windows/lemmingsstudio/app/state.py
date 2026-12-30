"""AppState: the single controller the UI binds to (port of AppState in App/App.swift)."""
from __future__ import annotations

from .base import AppStateBase
from .clips import ClipActions
from .devices import DeviceActions
from .io import IOActions
from .services import ServiceActions
from .tracks import TrackActions


class AppState(IOActions, ServiceActions, DeviceActions, ClipActions, TrackActions, AppStateBase):
    """Composes the action mixins. MRO: IOActions overrides transport hooks
    (stop_transport, on_tick, _is_recording) of AppStateBase."""

    def __init__(self, settings=None, engine=None, start_audio: bool = True, start_io: bool = True):
        super().__init__(settings=settings, engine=engine, start_audio=start_audio)
        self.init_services()
        self.init_io()
        if start_io:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, self.start_io)

    def shutdown(self):
        try:
            if self._midi is not None:
                self._midi.stop()
        except Exception:
            pass
        try:
            self.stop_library_preview()
        except Exception:
            pass
        if self.recorder.is_recording:
            self.recorder.cancel()
        try:
            if self._discord is not None:
                self._discord.shutdown()
        except Exception:
            pass
        super().shutdown()
