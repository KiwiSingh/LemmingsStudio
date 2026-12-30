"""Discord Rich Presence over the local Discord IPC channel.

Port of ``Sources/LemmingsStudio/Integration/DiscordRichPresence.swift`` plus the
way ``App/App.swift`` drives it (``refreshDiscordPresence`` /
``discordPresencePayload``).

Wire protocol (identical to Swift): every frame is ``opcode`` (u32 LE) +
``length`` (u32 LE) + UTF-8 JSON. Opcode 0 is the handshake
``{"v": 1, "client_id": ...}``; opcode 1 carries ``SET_ACTIVITY`` commands.

Windows specifics / intentional differences from Swift:

* On Windows Discord listens on named pipes ``\\\\.\\pipe\\discord-ipc-0..9``;
  those are opened with a plain ``open(path, "r+b", buffering=0)``. Elsewhere
  the Swift unix-socket candidate list is reproduced verbatim (including the
  flatpak/snap-style ``app/...`` sub-paths and the macOS Application Support
  directories).
* Swift's ``updatePresence`` was synchronous on the main thread. Here every
  bit of I/O runs in one background worker thread fed by a queue; public
  methods never block on I/O and never raise into callers. Connection state is
  exposed via :attr:`DiscordRichPresenceClient.is_connected`.
* FIX: Swift stamped ``startTimestamp = now`` on every refresh while playing,
  so Discord's elapsed timer restarted on every UI refresh (and the dedup hash
  never matched). The client keeps the first start timestamp for as long as
  the transport state (Playing/Recording) and project stay the same.
* The worker reads Discord's reply frames (READY / command responses / PING)
  so the pipe never fills up; Swift only ever wrote.
* After a failed write the client reconnects immediately and retries once, and
  while Discord is unavailable it retries periodically with the latest payload
  (Swift only retried on the next UI-triggered refresh).
"""
from __future__ import annotations

import json
import os
import queue
import socket
import struct
import sys
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, Sequence

__all__ = [
    "APPLICATION_ID",
    "REQUIRED_PORTAL_STEPS",
    "OP_HANDSHAKE",
    "OP_FRAME",
    "OP_CLOSE",
    "OP_PING",
    "OP_PONG",
    "DiscordRichPresencePayload",
    "build_payload",
    "plugin_summary",
    "status_text",
    "encode_frame",
    "decode_frame",
    "read_frame",
    "handshake_object",
    "activity_json",
    "set_activity_object",
    "socket_candidates",
    "pipe_candidates",
    "DiscordTransport",
    "PipeTransport",
    "UnixSocketTransport",
    "default_transport_factory",
    "DiscordRichPresenceClient",
]

# MARK: - Config (DiscordPresenceConfig / DiscordRichPresenceGuide)

APPLICATION_ID = "1518760745016365098"
"""``DiscordPresenceConfig.applicationID`` (also ``settings.DEFAULTS['discordApplicationID']``)."""

REQUIRED_PORTAL_STEPS: list[str] = [
    "Create an application in the Discord Developer Portal",
    f"Application ID is now hardcoded: {APPLICATION_ID}",
    "Rich Presence assets: upload lemmings_large, lemmings_small, bhangra_architect, two_c, bailaton, "
    "oscillatron, lemmingbass, transport_play, transport_stop, transport_record, project, mixer",
    "Keep asset names lowercase; Discord can take a few minutes to propagate uploads",
]
"""``DiscordRichPresenceGuide.requiredPortalSteps``."""

OP_HANDSHAKE = 0
OP_FRAME = 1
OP_CLOSE = 2
OP_PING = 3
OP_PONG = 4

_HEADER = struct.Struct("<II")
_MAX_FRAME = 16 * 1024 * 1024


@dataclass(frozen=True)
class DiscordRichPresencePayload:
    """Mirror of Swift ``DiscordRichPresencePayload``.

    ``project_name`` is a Windows-port addition used only to decide when the
    elapsed-time start timestamp may be reset; it is not sent to Discord.
    """

    details: str
    state: str
    large_image_key: str
    small_image_key: str
    start_timestamp: Optional[int]
    track_name: str
    track_kind: str
    transport_status: str
    plugin_summary: str
    tempo: float
    key: str
    project_name: Optional[str] = None


def build_payload(
    project_name: str,
    tempo: float,
    key: str,
    workspace: str,
    playing: bool,
    recording: bool = False,
    track_name: str = "No track",
    track_kind: str = "None",
    plugin_summary: str = "No inserts",
    now: Optional[float] = None,
) -> DiscordRichPresencePayload:
    """``DiscordRichPresenceGuide.payload(...)``.

    ``now`` (epoch seconds) is injectable for tests. The start timestamp is
    only a *proposal*; the client keeps an earlier one stable while playing.
    """
    transport = "Recording" if recording else ("Playing" if playing else "Stopped")
    details = f"{project_name} \u00b7 {int(tempo)} BPM \u00b7 {key}"
    state = f"{transport} \u00b7 {workspace} \u00b7 {track_name} \u00b7 {track_kind} \u00b7 {plugin_summary}"
    small = "transport_record" if recording else ("transport_play" if playing else "transport_stop")
    start = int(time.time() if now is None else now) if (playing or recording) else None
    return DiscordRichPresencePayload(
        details=details,
        state=state,
        large_image_key="lemmings_large",
        small_image_key=small,
        start_timestamp=start,
        track_name=track_name,
        track_kind=track_kind,
        transport_status=transport,
        plugin_summary=plugin_summary,
        tempo=tempo,
        key=key,
        project_name=project_name,
    )


def plugin_summary(has_track: bool, device_kinds: Sequence[str] = (), plugin_slot_names: Sequence[str] = ()) -> str:
    """Plug-in summary used by ``App.discordPresencePayload()``.

    First two device kinds + first two external plug-in slot names, joined by
    ``", "``; ``"No track"`` without a track, ``"No inserts"`` when empty.
    """
    if not has_track:
        return "No track"
    parts = list(device_kinds)[:2] + list(plugin_slot_names)[:2]
    return ", ".join(parts) if parts else "No inserts"


def status_text(payload: DiscordRichPresencePayload, live: bool) -> str:
    """Status line ``App.refreshDiscordPresence()`` writes to ``betaInstallStatus``."""
    if live:
        return f"Discord RPC live: {payload.state} \u00b7 {payload.details}"
    return f"Discord RPC waiting for Discord/Vesktop socket \u2014 {payload.details}"


# MARK: - Framing


def encode_frame(opcode: int, obj: Any) -> bytes:
    """Encode one IPC frame: u32 LE opcode + u32 LE length + compact JSON."""
    data = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return _HEADER.pack(opcode, len(data)) + data


def decode_frame(data: bytes) -> tuple[int, Any, bytes]:
    """Decode one frame from ``data``; returns ``(opcode, obj, remaining_bytes)``.

    Raises ``ValueError`` if ``data`` is incomplete or malformed.
    """
    if len(data) < _HEADER.size:
        raise ValueError("incomplete frame header")
    opcode, length = _HEADER.unpack_from(data)
    end = _HEADER.size + length
    if length > _MAX_FRAME or len(data) < end:
        raise ValueError("incomplete frame body")
    body = data[_HEADER.size:end]
    obj = json.loads(body.decode("utf-8")) if body else None
    return opcode, obj, data[end:]


def _read_exact(transport: "DiscordTransport", n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = transport.read(n - len(buf))
        if not chunk:
            raise ConnectionError("Discord IPC closed")
        buf += chunk
    return bytes(buf)


def read_frame(transport: "DiscordTransport") -> tuple[int, Any]:
    """Read exactly one frame from a transport."""
    opcode, length = _HEADER.unpack(_read_exact(transport, _HEADER.size))
    if length > _MAX_FRAME:
        raise ConnectionError("Discord IPC frame too large")
    body = _read_exact(transport, length) if length else b""
    return opcode, (json.loads(body.decode("utf-8")) if body else None)


def handshake_object(application_id: str) -> dict[str, Any]:
    """Opcode-0 handshake body (Swift: ``["v": 1, "client_id": applicationID]``)."""
    return {"v": 1, "client_id": application_id}


def activity_json(payload: DiscordRichPresencePayload) -> dict[str, Any]:
    """Swift ``activityJSON(from:)``."""
    activity: dict[str, Any] = {
        "details": payload.details,
        "state": payload.state,
        "assets": {
            "large_image": payload.large_image_key,
            "large_text": "Lemmings Studio",
            "small_image": payload.small_image_key,
            "small_text": payload.transport_status,
        },
        "instance": False,
    }
    if payload.start_timestamp is not None:
        activity["timestamps"] = {"start": payload.start_timestamp}
    return activity


def set_activity_object(payload: Optional[DiscordRichPresencePayload], pid: int, nonce: Optional[str] = None) -> dict[str, Any]:
    """``SET_ACTIVITY`` command body. ``payload=None`` clears the presence."""
    args: dict[str, Any] = {"pid": pid}
    if payload is not None:
        args["activity"] = activity_json(payload)
    return {
        "cmd": "SET_ACTIVITY",
        "args": args,
        # Swift uses UUID().uuidString, which is upper-case.
        "nonce": nonce or str(uuid.uuid4()).upper(),
    }


# MARK: - Endpoint discovery


def _discord_socket_names() -> list[str]:
    names: list[str] = []
    for i in range(10):
        names += [
            f"discord-ipc-{i}",
            f"discord-ipc-{i}.sock",
            f"app/com.discordapp.Discord/discord-ipc-{i}",
            f"app/com.discordapp.DiscordCanary/discord-ipc-{i}",
            f"app/com.discordapp.DiscordPTB/discord-ipc-{i}",
            f"app/dev.vencord.Vesktop/discord-ipc-{i}",
            f"app/Vesktop/discord-ipc-{i}",
        ]
    return names


def pipe_candidates() -> list[str]:
    """Windows named pipes ``\\\\.\\pipe\\discord-ipc-0`` .. ``-9``."""
    return [rf"\\.\pipe\discord-ipc-{i}" for i in range(10)]


def socket_candidates(env: Optional[dict[str, str]] = None, home: Optional[str] = None) -> list[str]:
    """Unix socket candidates, same order as Swift ``socketCandidates()``."""
    env = dict(os.environ) if env is None else env
    home = home if home is not None else str(Path.home())
    dirs: list[str] = [env[k] for k in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP") if env.get(k)]
    dirs += [
        "/tmp",
        "/var/tmp",
        home + "/Library/Application Support/discord",
        home + "/Library/Application Support/Vesktop",
        home + "/Library/Application Support/VencordDesktop",
    ]
    out: list[str] = []
    seen: set[str] = set()
    for raw in dirs:
        d = os.path.expanduser(raw)
        for name in _discord_socket_names():
            path = os.path.join(d, name)
            if path not in seen:
                seen.add(path)
                out.append(path)
    return out


# MARK: - Transports


class DiscordTransport(Protocol):
    """Minimal byte-stream transport used by the client (injectable for tests)."""

    def write(self, data: bytes) -> None: ...

    def read(self, n: int) -> bytes: ...

    def close(self) -> None: ...


class PipeTransport:
    """Windows named pipe opened with ``open(path, 'r+b', buffering=0)``."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._f = open(path, "r+b", buffering=0)  # noqa: SIM115 - long-lived handle

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            n = self._f.write(view)
            if not n:
                raise ConnectionError("Discord pipe write failed")
            view = view[n:]

    def read(self, n: int) -> bytes:
        return self._f.read(n) or b""

    def close(self) -> None:
        try:
            self._f.close()
        except OSError:
            pass


class UnixSocketTransport:
    """AF_UNIX stream socket (Swift ``connect(to:)``)."""

    def __init__(self, path: str, timeout: float = 5.0) -> None:
        self.path = path
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined]
        s.settimeout(timeout)
        try:
            s.connect(path)
        except BaseException:
            s.close()
            raise
        self._s = s

    def write(self, data: bytes) -> None:
        self._s.sendall(data)

    def read(self, n: int) -> bytes:
        return self._s.recv(n)

    def close(self) -> None:
        try:
            self._s.close()
        except OSError:
            pass


def default_transport_factory() -> DiscordTransport:
    """Open the first reachable Discord endpoint; raises ``OSError`` if none."""
    if sys.platform == "win32":
        for path in pipe_candidates():
            try:
                return PipeTransport(path)
            except OSError:
                continue
        raise ConnectionError("No Discord IPC pipe found")
    if not hasattr(socket, "AF_UNIX"):
        raise ConnectionError("AF_UNIX unsupported")
    for path in socket_candidates():
        if not os.path.exists(path):
            continue
        try:
            return UnixSocketTransport(path)
        except OSError:
            continue
    raise ConnectionError("No Discord IPC socket found")


# MARK: - Client

_STOP = object()
_CLEAR = object()
_DISCONNECT = object()


class DiscordRichPresenceClient:
    """Threaded port of Swift ``DiscordRichPresenceClient``.

    Public methods enqueue work and return immediately; nothing raises into
    the caller. Typical app usage (mirrors ``App.refreshDiscordPresence``)::

        if not settings["discordRPCEnabled"]:
            client.disconnect()
        else:
            p = build_payload(...)
            client.update_presence(p)
            status = status_text(p, client.is_connected)
    """

    def __init__(
        self,
        application_id: str = APPLICATION_ID,
        transport_factory: Callable[[], DiscordTransport] = default_transport_factory,
        *,
        reconnect_interval: float = 15.0,
        read_replies: bool = True,
        pid: Optional[int] = None,
    ) -> None:
        self.application_id = application_id or APPLICATION_ID
        self._factory = transport_factory
        self._reconnect_interval = reconnect_interval
        self._read_replies = read_replies
        self._pid = os.getpid() if pid is None else pid
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._transport: Optional[DiscordTransport] = None
        self._connected = False
        self._last_hash = ""
        self._pending: Optional[DiscordRichPresencePayload] = None
        # Stable start timestamp bookkeeping: (transport_status, project) -> start.
        self._session_key: Optional[tuple[str, Optional[str]]] = None
        self._session_start: Optional[int] = None
        self.last_error: Optional[str] = None
        self.sent_payloads: int = 0
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="DiscordRPC", daemon=True)
        self._thread.start()

    # -- public API (thread-safe, non-blocking) --

    @property
    def is_connected(self) -> bool:
        """True once the handshake succeeded and the connection is still alive."""
        return self._connected

    def update_presence(self, payload: DiscordRichPresencePayload) -> None:
        """Queue a presence update (Swift ``updatePresence``); deduped in the worker."""
        if not self._closed:
            self._queue.put(payload)

    def clear(self) -> None:
        """Clear the activity on Discord but keep the connection open."""
        if not self._closed:
            self._queue.put(_CLEAR)

    def disconnect(self) -> None:
        """Close the IPC connection (Swift ``disconnect()``); presence disappears."""
        if not self._closed:
            self._queue.put(_DISCONNECT)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until all queued work has been processed (mainly for tests)."""
        done = threading.Event()
        if self._closed:
            return True
        self._queue.put(done)
        return done.wait(timeout)

    def shutdown(self, timeout: float = 2.0) -> None:
        """Disconnect and stop the worker thread. Idempotent."""
        if self._closed:
            return
        self._closed = True
        self._queue.put(_STOP)
        self._thread.join(timeout)

    # -- worker --

    def _run(self) -> None:
        while True:
            try:
                wait = self._reconnect_interval if (self._pending is not None and not self._connected) else None
                try:
                    item = self._queue.get(timeout=wait)
                except queue.Empty:
                    item = None  # periodic retry tick
                if item is _STOP:
                    self._close_transport()
                    return
                if isinstance(item, threading.Event):
                    item.set()
                elif item is _DISCONNECT:
                    self._pending = None
                    self._close_transport()
                elif item is _CLEAR:
                    self._pending = None
                    self._do_clear()
                elif isinstance(item, DiscordRichPresencePayload):
                    self._do_update(item)
                elif item is None and self._pending is not None:
                    self._do_update(self._pending)
            except Exception as exc:  # never let the worker die
                self.last_error = f"{type(exc).__name__}: {exc}"
                self._close_transport()

    def _stabilize(self, payload: DiscordRichPresencePayload) -> DiscordRichPresencePayload:
        if payload.start_timestamp is None:
            self._session_key = None
            self._session_start = None
            return payload
        key = (payload.transport_status, payload.project_name)
        if key != self._session_key or self._session_start is None:
            self._session_key = key
            self._session_start = payload.start_timestamp
            return payload
        if payload.start_timestamp == self._session_start:
            return payload
        return replace(payload, start_timestamp=self._session_start)

    @staticmethod
    def _hash(payload: DiscordRichPresencePayload) -> str:
        return f"{payload.details}|{payload.state}|{payload.small_image_key}|{payload.start_timestamp or 0}"

    def _do_update(self, payload: DiscordRichPresencePayload) -> None:
        payload = self._stabilize(payload)
        self._pending = payload
        for attempt in range(2):
            if not self._ensure_connected():
                return
            h = self._hash(payload)
            if h == self._last_hash:
                self._pending = None
                return
            if self._send(OP_FRAME, set_activity_object(payload, self._pid)):
                self._last_hash = h
                self._pending = None
                self.sent_payloads += 1
                return
            # write failed: connection dropped -> loop reconnects once.

    def _do_clear(self) -> None:
        if self._transport is None:
            return
        self._last_hash = ""
        self._send(OP_FRAME, set_activity_object(None, self._pid))

    def _ensure_connected(self) -> bool:
        if self._transport is not None:
            return True
        try:
            transport = self._factory()
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return False
        if transport is None:
            return False
        self._transport = transport
        self._last_hash = ""
        if not self._send(OP_HANDSHAKE, handshake_object(self.application_id), expect_reply=True):
            return False
        self._connected = True
        self.last_error = None
        return True

    def _send(self, opcode: int, obj: Any, expect_reply: bool = True) -> bool:
        transport = self._transport
        if transport is None:
            return False
        try:
            transport.write(encode_frame(opcode, obj))
            if self._read_replies and expect_reply:
                self._read_reply(transport)
            return True
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._close_transport()
            return False

    def _read_reply(self, transport: DiscordTransport) -> None:
        while True:
            op, body = read_frame(transport)
            if op == OP_PING:
                transport.write(encode_frame(OP_PONG, body))
                continue
            if op == OP_CLOSE:
                msg = body.get("message") if isinstance(body, dict) else None
                raise ConnectionError(f"Discord closed IPC: {msg or body}")
            if isinstance(body, dict) and body.get("evt") == "ERROR":
                data = body.get("data") or {}
                self.last_error = str(data.get("message") if isinstance(data, dict) else data)
            return

    def _close_transport(self) -> None:
        t, self._transport = self._transport, None
        self._connected = False
        self._last_hash = ""
        if t is not None:
            try:
                t.close()
            except Exception:
                pass
