"""GUI bootstrap: `run_gui(files, reset, no_splash) -> int`.

AppUserModelID → logging → single-instance guard → High-DPI → QApplication (icon, Fusion,
theme stylesheet) → DSP JIT warm-up thread (while the splash shows) → AppState → MainWindow →
open command-line files → recovery offer → project setup → event loop → state.shutdown().
"""
from __future__ import annotations

import logging
import os
import sys
import threading
from pathlib import Path

log = logging.getLogger(__name__)

ASSETS = Path(__file__).resolve().parent.parent / "assets"


def _format_time(ts) -> str:
    import datetime as dt
    try:
        if isinstance(ts, (int, float)):
            d = dt.datetime.fromtimestamp(ts)
        elif isinstance(ts, dt.datetime):
            d = ts.astimezone() if ts.tzinfo else ts
        else:
            return str(ts)
        return d.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(ts)


def offer_recovery(window, state) -> bool:
    """Ask to recover the newest autosave (if any). Returns True when recovered."""
    from PySide6.QtWidgets import QMessageBox
    rec = state.find_recovery()
    if rec is None:
        return False
    name = getattr(rec, "project_name", None) or Path(str(getattr(rec, "recovery_path", "project"))).stem
    when = _format_time(getattr(rec, "saved_utc", None) or getattr(rec, "modified_at", None) or
                        getattr(rec, "timestamp", ""))
    r = QMessageBox.question(window, "Recover Project",
                             f"A recovery autosave was found for '{name}' from {when}. Recover it now?",
                             QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
    if r == QMessageBox.Yes:
        return bool(state.recover_project(rec))
    return False


def _warm_up(done: threading.Event) -> None:
    try:
        from ..dsp.warmup import warm_up
        n = warm_up()
        log.info("DSP warm-up compiled %d kernels", n)
    except Exception as exc:  # noqa: BLE001
        log.warning("DSP warm-up failed: %s", exc)
    finally:
        done.set()


def run_gui(files: list[str], reset: bool = False, no_splash: bool = False) -> int:
    from ..core import paths
    from ..core.platform import SingleInstanceGuard, set_app_user_model_id
    set_app_user_model_id()
    try:
        from ..core.logging_setup import setup_logging
        setup_logging()
    except Exception:
        logging.basicConfig(level=logging.INFO)
    paths.ensure_dirs()

    guard = SingleInstanceGuard()
    first_instance = guard.acquire()

    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QGuiApplication, QIcon
    from PySide6.QtWidgets import QApplication, QMessageBox
    if QApplication.instance() is None:
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("LemmingsStudio")
    app.setOrganizationName("MagmaVance")
    app.setApplicationDisplayName("LemmingsStudio")
    icon_path = ASSETS / ("LemmingsStudio.ico" if sys.platform == "win32" else "AppIcon256.png")
    if not icon_path.exists():
        icon_path = ASSETS / "AppIcon256.png"
    app.setWindowIcon(QIcon(str(icon_path)))
    app.setStyle("Fusion")
    from PySide6.QtGui import QFont
    f = QFont("Segoe UI", 10)
    f.setFamilies(["Segoe UI", "Inter", "Noto Sans", "DejaVu Sans"])
    app.setFont(f)

    if not first_instance:
        log.warning("Another LemmingsStudio instance is already running")
        r = QMessageBox.question(None, "LemmingsStudio",
                                 "LemmingsStudio is already running. Open another window anyway?\n\n"
                                 "(Two instances will compete for the audio device.)",
                                 QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return 0

    warm = threading.Event()
    threading.Thread(target=_warm_up, args=(warm,), name="Lemmings-JITWarmup", daemon=True).start()

    from ..core.settings import Settings
    from . import theme as T
    from .main_window import MainWindow, apply_app_theme
    settings = Settings()
    if reset:
        try:
            settings.path.unlink(missing_ok=True)
        except OSError:
            pass
        settings = Settings()
    T.set_current(settings.str("visualTheme"))
    apply_app_theme(settings.str("visualTheme"))
    holder: dict = {}

    def build():
        from ..app.state import AppState
        state = AppState(settings=settings)
        holder["state"] = state
        holder["window"] = MainWindow(state, show_splash=False)
        return holder["window"]

    def after_shown():
        window, state = holder["window"], holder["state"]
        if files:
            window.open_files(files)
        recovered = False
        if not files:
            try:
                recovered = offer_recovery(window, state)
            except Exception:
                log.exception("recovery offer failed")
        if state.show_project_setup and not recovered and not any(
                str(p).lower().endswith(".lemmingsproject") for p in files):
            window.show_project_setup()

    if no_splash:
        build().launch(None, after_shown)
    else:
        # Pre-splash animates on an idle UI thread; the app is built while the static
        # Lemmings splash is up, and the window appears once the JIT warm-up is done.
        from .splash import LemmingsSplashWindow, PreSplashWindow, play_startup_sound
        pre = PreSplashWindow()
        splash = LemmingsSplashWindow()
        holder["splashes"] = (pre, splash)
        started = [0.0]

        def after_pre():
            import time
            splash.start()
            app.processEvents()
            build()
            started[0] = time.monotonic()
            poll = QTimer(splash)
            poll.setInterval(50)

            def check():
                # Never wait forever on a stuck compiler: show the studio after 25 s regardless.
                if warm.is_set() or time.monotonic() - started[0] > 25.0:
                    poll.stop()
                    holder["window"].launch(None, None)
                    splash.raise_()
                    splash.ready()
            poll.timeout.connect(check)
            poll.start()

        pre.finished.connect(after_pre)
        splash.finished.connect(after_shown)
        play_startup_sound()
        pre.start()

    try:
        code = app.exec()
    finally:
        try:
            if "state" in holder:
                holder["state"].shutdown()
        except Exception:
            log.exception("shutdown failed")
        guard.release()
    return int(code)
