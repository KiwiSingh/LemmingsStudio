"""Opening VST3 plug-in editors without blocking Qt or the audio render thread.

Constraint (pedalboard 0.9.x): ``VST3Plugin.show_editor(close_event)`` runs a JUCE
modal dispatch loop and BLOCKS its caller until the window closes; it also refuses
to run unless the caller is JUCE's *message thread* — the thread that first
initialised JUCE, which is normally whoever loaded the first plug-in. Calling it on
the Qt UI thread would freeze the app; calling it from a random worker raises.

Chosen approach — ``mode="subprocess"`` (default):
    A child process (``python -m lemmingsstudio.plugins.editor --edit ...`` or
    ``LemmingsStudio.exe --lemmings-plugin-editor ...`` when frozen) loads a second
    instance of the plug-in on ITS main thread, applies the host instance's current
    ``raw_state``, and shows the editor — exactly pedalboard's documented usage. A
    watcher thread in the child polls ``raw_state`` every 0.4 s and streams changes
    back as ``STATE <base64>`` lines; the parent's reader thread hands them to
    ``on_state(bytes)``, which the app forwards to ``node.set_state(data)`` (queued
    and applied on the render thread). Result: near-live sound-design, zero risk
    of a plug-in GUI crash/deadlock killing the DAW, no JUCE thread-affinity issues.
    Cost: a second plug-in instance (RAM, licence dialogs shown twice for some
    vendors) and ~0.4 s latency for edits to reach the audio instance. Parameter
    changes made by the host while the editor is open are not pushed into the child.

Alternative — ``mode="thread"`` (opt-in, env ``LEMMINGS_VST3_EDITOR_MODE=thread``):
    The live instance's editor is shown on a single dedicated daemon thread. This
    is only valid if that same thread also LOADED the plug-in (use
    :func:`load_on_editor_thread`) so it is JUCE's message thread; otherwise
    pedalboard raises and we fall back to the subprocess mode. Only one editor can
    be open at a time in this mode (the thread is blocked while it is open).

Fallbacks:
    * :func:`find_external_host` / :func:`launch_external_host` — env
      ``LEMMINGS_VST3_HOST`` or Carla/Element in Program Files (C# behaviour).
    * :func:`generic_editor_description` — data for the UI's generic slider editor
      built from ``automatable_params``.

All callbacks (``on_state``, ``on_closed``) fire on background threads, never the
Qt thread; marshal them in the UI layer.
"""
from __future__ import annotations

import base64
import logging
import os
import queue
import subprocess
import sys
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

EDITOR_FLAG = "--lemmings-plugin-editor"
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


# -- external host fallback ------------------------------------------------------------

@dataclass(frozen=True)
class ExternalHost:
    name: str
    path: str

    def args(self, plugin_path: str) -> list[str]:
        return [self.path, plugin_path]


def find_external_host() -> ExternalHost | None:
    """``LEMMINGS_VST3_HOST`` or Carla/Element under Program Files (Vst3PluginService.cs)."""
    env = os.environ.get("LEMMINGS_VST3_HOST")
    if env and os.path.isfile(env):
        return ExternalHost("Custom host", env)
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    for c in (os.path.join(pf, "Carla", "Carla.exe"), os.path.join(pf, "Carla", "carla.exe"),
              os.path.join(pf, "Element", "Element.exe"), os.path.join(pf86, "Carla", "Carla.exe"),
              os.path.join(pf86, "Element", "Element.exe")):
        if os.path.isfile(c):
            return ExternalHost(Path(c).stem, c)
    return None


def launch_external_host(plugin_path: str) -> tuple[bool, str]:
    """Start the external host with the plug-in path. Returns (ok, status message)."""
    host = find_external_host()
    if host is None:
        return False, ("No external VST3 host found. Install Carla or Element, or set LEMMINGS_VST3_HOST "
                       "to a host executable.")
    try:
        subprocess.Popen(host.args(plugin_path), cwd=os.path.dirname(host.path) or None, close_fds=True)
        return True, f"Opened VST3 editor bridge via {host.name}: {Path(plugin_path).stem}"
    except OSError as exc:
        return False, f"VST3 editor bridge failed: {exc}"


def generic_editor_description(node: Any) -> list[dict[str, Any]]:
    """Rows for the generic-controls editor: id, name, min, max, value, display text."""
    rows = []
    for p in getattr(node, "automatable_params", []) or []:
        try:
            value = float(node.get_param(p.id))
        except Exception:
            value = p.min
        display = ""
        if hasattr(node, "display_value"):
            try:
                display = node.display_value(p.id)
            except Exception:
                display = ""
        rows.append({"id": p.id, "name": p.name, "min": p.min, "max": p.max, "value": value,
                     "display": display or p.format(value)})
    return rows


# -- subprocess editor --------------------------------------------------------------------

def editor_command(path: str, plugin_name: str | None, state_file: str | None) -> list[str]:
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, EDITOR_FLAG, path]
    else:
        cmd = [sys.executable, "-m", "lemmingsstudio.plugins.editor", "--edit", path]
    if plugin_name:
        cmd += ["--plugin-name", plugin_name]
    if state_file:
        cmd += ["--state-file", state_file]
    return cmd


class EditorSession:
    """Handle for an open editor (any mode). ``close()`` is safe from any thread."""

    def __init__(self, title: str, on_state: Callable[[bytes], None] | None,
                 on_closed: Callable[[str], None] | None):
        self.title = title
        self.on_state = on_state
        self.on_closed = on_closed
        self.mode = ""
        self._proc: subprocess.Popen | None = None
        self._close_event = threading.Event()
        self._done = threading.Event()
        self.error = ""

    @property
    def is_open(self) -> bool:
        return not self._done.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._done.wait(timeout)

    def close(self) -> None:
        self._close_event.set()
        p = self._proc
        if p and p.poll() is None:
            try:
                p.stdin.write("CLOSE\n")  # type: ignore[union-attr]
                p.stdin.flush()  # type: ignore[union-attr]
            except (OSError, ValueError, AttributeError):
                pass
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()

    def _finish(self, message: str) -> None:
        if self._done.is_set():
            return
        self._done.set()
        if self.on_closed:
            try:
                self.on_closed(message)
            except Exception:
                log.exception("editor on_closed callback failed")

    # subprocess reader
    def _read_loop(self) -> None:
        p = self._proc
        assert p is not None and p.stdout is not None
        last = "Editor closed"
        for line in p.stdout:
            line = line.strip()
            if line.startswith("STATE "):
                try:
                    data = base64.b64decode(line[6:])
                except ValueError:
                    continue
                if self.on_state:
                    try:
                        self.on_state(data)
                    except Exception:
                        log.exception("editor on_state callback failed")
            elif line.startswith("ERROR "):
                self.error = line[6:]
                last = f"Editor failed: {self.error}"
        p.wait()
        self._finish(last if p.returncode == 0 or self.error else f"Editor process exited ({p.returncode})")


def open_editor_subprocess(path: str, plugin_name: str | None = None, state: bytes | None = None,
                           title: str = "", on_state: Callable[[bytes], None] | None = None,
                           on_closed: Callable[[str], None] | None = None) -> EditorSession:
    import tempfile

    session = EditorSession(title or Path(path).stem, on_state, on_closed)
    session.mode = "subprocess"
    state_file = None
    if state:
        fd, state_file = tempfile.mkstemp(prefix="lemmings-vst3-state-", suffix=".bin")
        with os.fdopen(fd, "wb") as fh:
            fh.write(state)
    env = dict(os.environ)
    if not getattr(sys, "frozen", False):
        root = str(Path(__file__).resolve().parents[2])
        env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    session._proc = subprocess.Popen(editor_command(path, plugin_name, state_file), stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
                                     env=env, creationflags=_NO_WINDOW)
    threading.Thread(target=session._read_loop, name="LemmingsVST3EditorReader", daemon=True).start()
    return session


def _editor_child_main(argv: list[str]) -> int:  # pragma: no cover - runs in the child process
    """Child side: load plug-in, apply state, show editor on the MAIN thread, stream state."""
    def arg(flag: str) -> str | None:
        return argv[argv.index(flag) + 1] if flag in argv and argv.index(flag) + 1 < len(argv) else None

    path = arg("--edit") or arg(EDITOR_FLAG) or ""
    name = arg("--plugin-name")
    state_file = arg("--state-file")
    out_lock = threading.Lock()

    def emit(line: str) -> None:
        with out_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    try:
        import pedalboard  # type: ignore
        plug = pedalboard.VST3Plugin(path, plugin_name=name) if name else pedalboard.VST3Plugin(path)
        if state_file:
            try:
                plug.raw_state = Path(state_file).read_bytes()
            finally:
                try:
                    os.remove(state_file)
                except OSError:
                    pass
    except Exception as exc:
        emit(f"ERROR {exc}")
        return 1
    close_event = threading.Event()
    last = [b""]

    def poll_state() -> None:
        while not close_event.wait(0.4):
            try:
                st = bytes(plug.raw_state)
            except Exception:
                continue
            if st != last[0]:
                last[0] = st
                emit("STATE " + base64.b64encode(st).decode("ascii"))

    def watch_stdin() -> None:
        for line in sys.stdin:
            if line.strip() == "CLOSE":
                break
        close_event.set()  # parent closed the pipe or asked us to close

    try:
        last[0] = bytes(plug.raw_state)
    except Exception:
        pass
    threading.Thread(target=poll_state, daemon=True).start()
    threading.Thread(target=watch_stdin, daemon=True).start()
    try:
        plug.show_editor(close_event)
    except Exception as exc:
        emit(f"ERROR {exc}")
        close_event.set()
        return 1
    close_event.set()
    try:
        st = bytes(plug.raw_state)
        if st != last[0]:
            emit("STATE " + base64.b64encode(st).decode("ascii"))
    except Exception:
        pass
    emit("CLOSED")
    return 0


def maybe_run_editor_from_argv(argv: list[str] | None = None) -> None:
    """Frozen-app hook: call at the top of ``main`` (next to the scanner probe hook)."""
    argv = sys.argv if argv is None else argv
    if EDITOR_FLAG in argv:
        code = _editor_child_main(argv)
        sys.stdout.flush()
        os._exit(code)


# -- in-process dedicated editor thread (opt-in) -----------------------------------------

class _EditorThread:
    """Single daemon thread that owns JUCE's message loop for in-process editors."""

    def __init__(self) -> None:
        self._q: "queue.SimpleQueue[tuple[Callable[[], Any], Future]]" = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._run, name="LemmingsVST3EditorThread", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            fn, fut = self._q.get()
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                fut.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - forwarded to caller
                fut.set_exception(exc)

    def submit(self, fn: Callable[[], Any]) -> Future:
        fut: Future = Future()
        self._q.put((fn, fut))
        return fut


_editor_thread: _EditorThread | None = None
_editor_thread_lock = threading.Lock()


def editor_thread() -> _EditorThread:
    global _editor_thread
    with _editor_thread_lock:
        if _editor_thread is None:
            _editor_thread = _EditorThread()
        return _editor_thread


def load_on_editor_thread(node: Any, timeout: float = 60.0) -> bool:
    """Run ``node.ensure_loaded()`` on the editor thread so it becomes JUCE's message thread."""
    return bool(editor_thread().submit(node.ensure_loaded).result(timeout=timeout))


def open_editor_thread(node: Any, title: str = "", on_closed: Callable[[str], None] | None = None) -> EditorSession:
    session = EditorSession(title or getattr(node, "display_name", "VST3"), None, on_closed)
    session.mode = "thread"

    def show() -> None:
        try:
            node.plugin.show_editor(session._close_event)
            session._finish("Editor closed")
        except Exception as exc:
            session.error = str(exc)
            session._finish(f"Editor failed: {exc}")

    editor_thread().submit(show)
    return session


# -- entry point -------------------------------------------------------------------------

def default_mode() -> str:
    return (os.environ.get("LEMMINGS_VST3_EDITOR_MODE") or "subprocess").lower()


def open_editor(node: Any = None, *, slot: Any = None, mode: str | None = None,
                on_state: Callable[[bytes], None] | None = None,
                on_closed: Callable[[str], None] | None = None) -> tuple[EditorSession | None, str]:
    """Open a native editor for a hosted node (``Vst3Effect``/``Vst3Instrument``) or a slot.

    Returns ``(session, status)``. In subprocess mode, when ``on_state`` is None and a
    live node is given, streamed state is applied with ``node.set_state`` (render
    thread applies it). Falls back to the external host, then to ``(None, msg)`` —
    the UI should then show the generic editor.
    """
    mode = (mode or default_mode()).lower()
    path = getattr(node, "path", None) or getattr(slot, "path", None)
    name = getattr(node, "display_name", None) or getattr(slot, "name", None) or "VST3"
    if not path or not os.path.exists(path):
        return None, f"The VST3 path no longer exists:\n\n{path}"
    try:
        import pedalboard  # noqa: F401
        have_pb = True
    except Exception:
        have_pb = False
    if have_pb:
        if mode == "thread" and node is not None and getattr(node, "plugin", None) is not None:
            return open_editor_thread(node, name, on_closed), f"Opened native VST3 editor: {name}"
        state = node.get_state() if node is not None and hasattr(node, "get_state") else getattr(slot, "state", None)
        if on_state is None and node is not None and hasattr(node, "set_state"):
            on_state = node.set_state
        try:
            s = open_editor_subprocess(path, getattr(node, "plugin_name", None), state, name, on_state, on_closed)
            return s, f"Opened native VST3 editor: {name}"
        except OSError as exc:
            log.warning("editor subprocess failed: %s", exc)
    ok, msg = launch_external_host(path)
    if ok:
        return None, msg
    return None, ("LemmingsStudio found the VST3, but could not open its editor in-process and no external "
                  "VST3 editor host was found. " + msg + " Showing generic controls instead.")


if __name__ == "__main__":  # pragma: no cover
    _code = _editor_child_main(sys.argv)
    sys.stdout.flush()
    os._exit(_code)
