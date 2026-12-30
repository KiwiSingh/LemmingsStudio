"""Tests for lemmingsstudio.integrations.discord_rpc (DiscordRichPresence.swift port)."""
from __future__ import annotations

import json
import struct
import threading

import pytest

from lemmingsstudio.integrations import discord_rpc as d


class FakeTransport:
    """In-memory transport that answers every frame with a reply frame."""

    def __init__(self, log: list, fail_writes_after: int | None = None) -> None:
        self.log = log
        self.frames: list[tuple[int, dict]] = []
        self.closed = False
        self._rx = bytearray()
        self._fail_after = fail_writes_after

    def write(self, data: bytes) -> None:
        if self.closed:
            raise ConnectionError("closed")
        if self._fail_after is not None and len(self.frames) >= self._fail_after:
            raise BrokenPipeError("pipe gone")
        op, obj, rest = d.decode_frame(data)
        assert rest == b""
        self.frames.append((op, obj))
        self.log.append((op, obj))
        if op == d.OP_HANDSHAKE:
            self._rx += d.encode_frame(d.OP_FRAME, {"cmd": "DISPATCH", "evt": "READY", "data": {}})
        elif op == d.OP_FRAME:
            self._rx += d.encode_frame(d.OP_FRAME, {"cmd": obj["cmd"], "nonce": obj["nonce"], "data": {}})

    def read(self, n: int) -> bytes:
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def close(self) -> None:
        self.closed = True


class Factory:
    def __init__(self, fail_first: int = 0, fail_writes_after: int | None = None) -> None:
        self.calls = 0
        self.fail_first = fail_first
        self.fail_writes_after = fail_writes_after
        self.log: list = []
        self.transports: list[FakeTransport] = []

    def __call__(self) -> FakeTransport:
        self.calls += 1
        if self.calls <= self.fail_first:
            raise ConnectionError("no discord")
        t = FakeTransport(self.log, self.fail_writes_after if not self.transports else None)
        self.transports.append(t)
        return t


@pytest.fixture
def make_client():
    clients = []

    def _make(factory, **kw):
        c = d.DiscordRichPresenceClient("123", factory, pid=4242, **kw)
        clients.append(c)
        return c

    yield _make
    for c in clients:
        c.shutdown()


def _activities(log):
    return [obj for op, obj in log if op == d.OP_FRAME and obj.get("cmd") == "SET_ACTIVITY"]


def test_frame_roundtrip_and_header_layout():
    frame = d.encode_frame(1, {"a": "é"})
    op, length = struct.unpack("<II", frame[:8])
    assert op == 1
    assert length == len(frame) - 8
    assert frame[8:] == '{"a":"é"}'.encode("utf-8")
    op2, obj, rest = d.decode_frame(frame + b"xyz")
    assert (op2, obj, rest) == (1, {"a": "é"}, b"xyz")
    with pytest.raises(ValueError):
        d.decode_frame(frame[:-1])
    with pytest.raises(ValueError):
        d.decode_frame(b"\x01\x00")


def test_build_payload_matches_swift_strings():
    p = d.build_payload("Song", 128.9, "A minor", "Arrange", playing=True, track_name="Bass",
                        track_kind="Synth", plugin_summary="EQ", now=1000.7)
    assert p.details == "Song · 128 BPM · A minor"
    assert p.state == "Playing · Arrange · Bass · Synth · EQ"
    assert p.small_image_key == "transport_play"
    assert p.large_image_key == "lemmings_large"
    assert p.start_timestamp == 1000
    stopped = d.build_payload("Song", 90, "C", "Step", playing=False)
    assert stopped.start_timestamp is None and stopped.small_image_key == "transport_stop"
    rec = d.build_payload("Song", 90, "C", "Step", playing=False, recording=True, now=5)
    assert rec.transport_status == "Recording" and rec.small_image_key == "transport_record"
    assert d.plugin_summary(False) == "No track"
    assert d.plugin_summary(True) == "No inserts"
    assert d.plugin_summary(True, ["EQ", "Comp", "Reverb"], ["Serum", "X", "Y"]) == "EQ, Comp, Serum, X"
    assert d.status_text(p, True) == f"Discord RPC live: {p.state} · {p.details}"
    assert d.status_text(p, False) == f"Discord RPC waiting for Discord/Vesktop socket — {p.details}"


def test_handshake_and_set_activity_shape(make_client):
    f = Factory()
    c = make_client(f)
    p = d.build_payload("Song", 120, "C", "Arrange", playing=True, now=111)
    c.update_presence(p)
    assert c.flush()
    assert c.is_connected
    assert f.log[0] == (d.OP_HANDSHAKE, {"v": 1, "client_id": "123"})
    op, cmd = f.log[1]
    assert op == d.OP_FRAME
    assert cmd["cmd"] == "SET_ACTIVITY"
    assert cmd["nonce"] == cmd["nonce"].upper() and len(cmd["nonce"]) == 36
    assert cmd["args"] == {
        "pid": 4242,
        "activity": {
            "details": "Song · 120 BPM · C",
            "state": "Playing · Arrange · No track · None · No inserts",
            "assets": {"large_image": "lemmings_large", "large_text": "Lemmings Studio",
                       "small_image": "transport_play", "small_text": "Playing"},
            "instance": False,
            "timestamps": {"start": 111},
        },
    }
    stopped = d.build_payload("Song", 120, "C", "Arrange", playing=False)
    assert "timestamps" not in d.activity_json(stopped)


def test_dedup_and_stable_start_timestamp(make_client):
    f = Factory()
    c = make_client(f)
    c.update_presence(d.build_payload("Song", 120, "C", "Arrange", playing=True, now=100))
    c.update_presence(d.build_payload("Song", 120, "C", "Arrange", playing=True, now=105))  # dup
    c.update_presence(d.build_payload("Song", 121, "C", "Arrange", playing=True, now=110))  # tempo edit
    c.update_presence(d.build_payload("Song", 121, "C", "Arrange", playing=False))  # stop
    c.update_presence(d.build_payload("Song", 121, "C", "Arrange", playing=False))  # dup
    c.update_presence(d.build_payload("Song", 121, "C", "Arrange", playing=True, now=200))  # restart
    c.update_presence(d.build_payload("Other", 121, "C", "Arrange", playing=True, now=210))  # new project
    assert c.flush()
    acts = [a["args"]["activity"] for a in _activities(f.log)]
    assert len(acts) == 5
    starts = [a.get("timestamps", {}).get("start") for a in acts]
    assert starts == [100, 100, None, 200, 210]
    assert c.sent_payloads == 5


def test_reconnect_after_connect_failure(make_client):
    f = Factory(fail_first=1)
    c = make_client(f, reconnect_interval=0.05)
    c.update_presence(d.build_payload("Song", 120, "C", "Arrange", playing=False))
    assert c.flush()
    assert not c.is_connected and c.last_error
    # worker retries the pending payload on its own after reconnect_interval
    for _ in range(100):
        if c.is_connected and _activities(f.log):
            break
        threading.Event().wait(0.02)
    assert c.is_connected
    assert len(_activities(f.log)) == 1
    assert f.calls == 2


def test_reconnect_after_write_failure(make_client):
    # first transport accepts the handshake + one activity, then breaks.
    f = Factory(fail_writes_after=2)
    c = make_client(f)
    c.update_presence(d.build_payload("Song", 120, "C", "Arrange", playing=False))
    c.update_presence(d.build_payload("Song", 120, "C", "Mix", playing=False))
    assert c.flush()
    assert f.calls == 2
    assert f.transports[0].closed
    states = [a["args"]["activity"]["state"] for a in _activities(f.log)]
    assert states == ["Stopped · Arrange · No track · None · No inserts", "Stopped · Mix · No track · None · No inserts"]
    assert c.is_connected


def test_clear_disconnect_shutdown_never_raise(make_client):
    f = Factory()
    c = make_client(f)
    p = d.build_payload("Song", 120, "C", "Arrange", playing=False)
    c.update_presence(p)
    c.clear()
    assert c.flush()
    clear_cmd = _activities(f.log)[-1]
    assert clear_cmd["args"] == {"pid": 4242}
    c.update_presence(p)  # not deduped after clear
    c.disconnect()
    assert c.flush()
    assert len(_activities(f.log)) == 3
    assert not c.is_connected and f.transports[-1].closed
    c.shutdown()
    c.shutdown()
    c.update_presence(p)  # after shutdown: silently ignored


def test_factory_exceptions_are_swallowed(make_client):
    def boom():
        raise RuntimeError("kaboom")

    c = make_client(boom)
    c.update_presence(d.build_payload("Song", 120, "C", "Arrange", playing=False))
    assert c.flush()
    assert "kaboom" in (c.last_error or "")


def test_endpoint_candidates():
    pipes = d.pipe_candidates()
    assert pipes[0] == r"\\.\pipe\discord-ipc-0" and pipes[-1] == r"\\.\pipe\discord-ipc-9" and len(pipes) == 10
    socks = d.socket_candidates(env={"XDG_RUNTIME_DIR": "/run/user/1000"}, home="/home/u")
    assert socks[0] == "/run/user/1000/discord-ipc-0"
    assert "/run/user/1000/app/com.discordapp.Discord/discord-ipc-3" in socks
    assert "/tmp/discord-ipc-9.sock" in socks
    assert "/home/u/Library/Application Support/Vesktop/discord-ipc-0" in socks
    assert len(socks) == len(set(socks))


def test_portal_steps_reference_app_id():
    assert d.APPLICATION_ID == "1518760745016365098"
    assert d.APPLICATION_ID in d.REQUIRED_PORTAL_STEPS[1]
