"""Startup splashes (port of MagmaVancePreSplash + LemmingsSplashView in App.swift) and the startup sound.

PreSplashWindow: frameless rounded 360×640 card animating assets/PreSplashFrames/frame_*.jpg
(source = 60 fps set; repaint rate follows the primary display's refresh rate), shown 1.2–3.8 s.
LemmingsSplashWindow: 460×548 card with LemmingsSplash.png, title, "loading the chaos engine…",
spinner and copyright; stays ≥ 1.55 s and until `ready()` is called, then fades out in 0.18 s.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from PySide6.QtCore import QPropertyAnimation, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QWidget

from .shell_widgets import ui_font

log = logging.getLogger(__name__)

ASSETS = Path(__file__).resolve().parent.parent / "assets"
SOURCE_FPS = 60.0
MIN_PRESPLASH = 1.2
MAX_PRESPLASH = 3.8
MIN_SPLASH = 1.55
FADE_SECONDS = 0.18


def play_startup_sound() -> None:
    """Play LemmingsStartup.wav without blocking; never raises."""
    path = ASSETS / "LemmingsStartup.wav"

    def run():
        try:
            import sounddevice as sd
            import soundfile as sf
            data, sr = sf.read(str(path), dtype="float32", always_2d=False)
            sd.play(data * 0.8, sr)
        except Exception as exc:  # noqa: BLE001
            log.info("startup sound skipped: %s", exc)

    if path.exists():
        threading.Thread(target=run, name="Lemmings-StartupSound", daemon=True).start()


def _center_on_screen(w: QWidget, parent: QWidget | None = None):
    if parent is not None and parent.isVisible():
        g = parent.frameGeometry()
    else:
        scr = QGuiApplication.primaryScreen()
        g = scr.availableGeometry() if scr else None
    if g is not None:
        w.move(g.center().x() - w.width() // 2, g.center().y() - w.height() // 2)


class _SplashBase(QWidget):
    finished = Signal()

    def __init__(self, w: int, h: int, parent: QWidget | None = None):
        super().__init__(parent, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFixedSize(w, h)
        self._anim: QPropertyAnimation | None = None

    def present(self, parent: QWidget | None = None):
        _center_on_screen(self, parent)
        self.setWindowOpacity(1.0)
        self.show()
        self.raise_()

    def fade_out(self):
        if self._anim is not None:
            return
        self._anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._anim.setDuration(int(FADE_SECONDS * 1000))
        self._anim.setStartValue(self.windowOpacity())
        self._anim.setEndValue(0.0)
        self._anim.finished.connect(self._done)
        self._anim.start()

    def _done(self):
        self.hide()
        self.finished.emit()
        self.deleteLater()


class PreSplashWindow(_SplashBase):
    """MagmaVance pre-splash: frame animation inside a black rounded 360×640 card."""

    def __init__(self, parent: QWidget | None = None, refresh_rate: int | None = None):
        super().__init__(360, 640, parent)
        self.frames = sorted((ASSETS / "PreSplashFrames").glob("frame_*.jpg"))
        if refresh_rate is None:
            try:
                from ..core.platform import presplash_refresh_rate
                refresh_rate = presplash_refresh_rate()
            except Exception:
                refresh_rate = 60
        self.refresh_rate = max(30, int(refresh_rate or 60))
        natural = len(self.frames) / SOURCE_FPS if self.frames else MAX_PRESPLASH
        self.duration = min(max(natural, MIN_PRESPLASH), MAX_PRESPLASH)
        self._cache: dict[int, QImage] = {}
        self._index = 0
        self._t0 = 0.0
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setInterval(max(4, int(1000 / self.refresh_rate)))
        self._timer.timeout.connect(self._tick)
        # Decode the first frames up-front so the first paint is immediate.
        for i in range(min(6, len(self.frames))):
            self._image(i)

    def _image(self, i: int) -> QImage | None:
        if not self.frames:
            return None
        i = max(0, min(i, len(self.frames) - 1))
        img = self._cache.get(i)
        if img is None:
            img = QImage(str(self.frames[i]))
            if not img.isNull():
                img = img.scaled(340 * 2, 620 * 2, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            self._cache[i] = img
        return img

    def start(self, parent: QWidget | None = None):
        self.present(parent)
        self._t0 = time.monotonic()
        self._timer.start()

    def _tick(self):
        elapsed = time.monotonic() - self._t0
        idx = min(len(self.frames) - 1, int(elapsed * SOURCE_FPS)) if self.frames else 0
        if idx != self._index:
            self._index = idx
            self.update()
        if idx + 1 < len(self.frames):
            self._image(idx + 1)
        if elapsed >= self.duration:
            self._timer.stop()
            self.fade_out()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor(255, 255, 255, 36), 1))
        p.setBrush(QColor(0, 0, 0, 220))
        p.drawRoundedRect(r, 30, 30)
        inner = r.adjusted(10, 10, -10, -10)
        path = QPainterPath()
        path.addRoundedRect(inner, 24, 24)
        p.setClipPath(path)
        img = self._image(self._index)
        if img is not None and not img.isNull():
            src = QRectF(0, 0, img.width(), img.height())
            scale = max(inner.width() / src.width(), inner.height() / src.height())
            w, h = src.width() * scale, src.height() * scale
            p.drawImage(QRectF(inner.center().x() - w / 2, inner.center().y() - h / 2, w, h), img, src)
        else:
            p.fillRect(inner, QColor("black"))


class LemmingsSplashWindow(_SplashBase):
    def __init__(self, parent: QWidget | None = None):
        super().__init__(460, 548, parent)
        self._shown_at = 0.0
        self._ready = False
        self._angle = 0
        pm = QPixmap(str(ASSETS / "LemmingsSplash.png"))
        dpr = 2.0
        self.image = pm.scaled(int(320 * dpr), int(320 * dpr), Qt.KeepAspectRatio, Qt.SmoothTransformation) \
            if not pm.isNull() else None
        if self.image is not None:
            self.image.setDevicePixelRatio(dpr)
        self._spin = QTimer(self)
        self._spin.setInterval(50)
        self._spin.timeout.connect(self._tick)

    def start(self, parent: QWidget | None = None):
        self.present(parent)
        self._shown_at = time.monotonic()
        self._spin.start()

    def ready(self):
        """Signal that loading is done; fades once the minimum display time has passed."""
        self._ready = True
        self._maybe_finish()

    def _maybe_finish(self):
        if self._ready and time.monotonic() - self._shown_at >= MIN_SPLASH:
            self._spin.stop()
            self.fade_out()

    def _tick(self):
        self._angle = (self._angle + 30) % 360
        self.update()
        self._maybe_finish()

    def paintEvent(self, _e):
        import math
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor(255, 255, 255, 41), 1))
        p.setBrush(QColor(8, 9, 12, 225))
        p.drawRoundedRect(r, 28, 28)
        # glass highlight
        from PySide6.QtGui import QLinearGradient
        g = QLinearGradient(r.topLeft(), r.center())
        g.setColorAt(0, QColor(255, 255, 255, 26))
        g.setColorAt(1, QColor(255, 255, 255, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(g)
        p.drawRoundedRect(r, 28, 28)
        y = 28.0
        if self.image is not None:
            # cyan glow under the mascot
            from PySide6.QtGui import QRadialGradient
            rg = QRadialGradient(r.center().x(), y + 180, 190)
            rg.setColorAt(0, QColor(50, 173, 230, 60))
            rg.setColorAt(1, QColor(50, 173, 230, 0))
            p.setBrush(rg)
            p.drawEllipse(QRectF(r.center().x() - 190, y - 10, 380, 380))
            p.drawPixmap(QRectF(r.center().x() - 160, y, 320, 320), self.image, QRectF(self.image.rect()))
        y += 320 + 14
        p.setPen(QColor("white"))
        f = ui_font(22, QFont.Black)
        p.setFont(f)
        p.drawText(QRectF(0, y, self.width(), 40), Qt.AlignHCenter | Qt.AlignVCenter, "LemmingsStudio")
        y += 40 + 8
        p.setPen(QColor(235, 235, 245, 150))
        p.setFont(ui_font(9))
        p.drawText(QRectF(0, y, self.width(), 18), Qt.AlignCenter, "loading the chaos engine…")
        y += 18 + 14
        c = (self.width() / 2, y + 8)
        for i in range(12):
            a = math.radians(self._angle - i * 30)
            col = QColor(255, 255, 255, int(255 * max(0.12, 1 - i / 12)))
            p.setPen(QPen(col, 1.8, Qt.SolidLine, Qt.RoundCap))
            p.drawLine(int(c[0] + math.cos(a) * 3.5), int(c[1] + math.sin(a) * 3.5),
                       int(c[0] + math.cos(a) * 8), int(c[1] + math.sin(a) * 8))
        y += 16 + 20
        p.setPen(QColor(255, 255, 255, 148))
        p.setFont(ui_font(7.5, QFont.Medium))
        p.drawText(QRectF(0, y, self.width(), 16), Qt.AlignCenter, "© MagmaVance LLC. All rights reserved.")
