"""Application logging: rotating file in ``paths.LOGS``, excepthooks, tail helper.

Replaces the C# port's ad-hoc ``Log`` events + ``recentLogLines`` list used by
``DiagnosticsBundleService``. Call :func:`setup_logging` once at startup.
"""
from __future__ import annotations

import collections
import logging
import logging.handlers
import sys
import threading
from pathlib import Path
from typing import Callable

from . import paths

LOG_FILE_NAME = "LemmingsStudio.log"
FORMAT = "%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"

_memory: "collections.deque[str]" = collections.deque(maxlen=4000)
_installed = False


class _MemoryHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            _memory.append(self.format(record))
        except Exception:  # pragma: no cover
            pass


def log_file_path(log_dir: Path | None = None) -> Path:
    return (log_dir or paths.LOGS) / LOG_FILE_NAME


def setup_logging(level: int = logging.INFO, log_dir: Path | None = None, max_bytes: int = 2_000_000,
                  backups: int = 5, console: bool = True,
                  on_unhandled: Callable[[str], None] | None = None) -> Path | None:
    """Install rotating file + in-memory ring + optional console handlers and excepthooks.

    ``on_unhandled(text)`` is invoked (from whatever thread crashed) so the UI can
    show a non-fatal error banner. Returns the log file path (None if not writable).
    """
    global _installed
    root = logging.getLogger()
    root.setLevel(level)
    fmt = logging.Formatter(FORMAT)
    path: Path | None = log_file_path(log_dir)
    if not _installed:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backups,
                                                      encoding="utf-8", delay=True)
            fh.setFormatter(fmt)
            root.addHandler(fh)
        except OSError:
            path = None
        mh = _MemoryHandler()
        mh.setFormatter(fmt)
        root.addHandler(mh)
        if console and sys.stderr is not None:  # frozen windowed apps have no stderr
            ch = logging.StreamHandler()
            ch.setFormatter(fmt)
            root.addHandler(ch)
        install_excepthooks(on_unhandled)
        _installed = True
    return path


def install_excepthooks(on_unhandled: Callable[[str], None] | None = None) -> None:
    log = logging.getLogger("lemmingsstudio.unhandled")

    def _hook(exc_type, exc, tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        log.critical("Unhandled exception", exc_info=(exc_type, exc, tb))
        if on_unhandled:
            try:
                on_unhandled(f"{exc_type.__name__}: {exc}")
            except Exception:
                pass

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        log.critical("Unhandled exception in thread %s", getattr(args.thread, "name", "?"),
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        if on_unhandled:
            try:
                on_unhandled(f"{args.exc_type.__name__}: {args.exc_value}")
            except Exception:
                pass

    sys.excepthook = _hook
    threading.excepthook = _thread_hook


def recent_lines(n: int = 2000) -> list[str]:
    """Last ``n`` formatted records from this session (in memory)."""
    return list(_memory)[-n:] if n > 0 else []


def tail(n: int = 2000, path: Path | None = None) -> list[str]:
    """Last ``n`` lines of the log file (falls back to the in-memory ring)."""
    p = path or log_file_path()
    try:
        with open(p, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            block = 64 * 1024
            data = b""
            pos = size
            while pos > 0 and data.count(b"\n") <= n:
                step = min(block, pos)
                pos -= step
                fh.seek(pos)
                data = fh.read(step) + data
        lines = data.decode("utf-8", "replace").splitlines()
        return lines[-n:] if n > 0 else []
    except OSError:
        return recent_lines(n)
