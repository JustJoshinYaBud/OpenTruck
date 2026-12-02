"""Startup splash: shown while the application's tables load.

`launcher.py` shows this before the main window exists, so a cold start in the
packaged build has visible progress instead of a silent pause. `app.py` does
not use it when run directly for development.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QLabel,
                               QProgressBar, QVBoxLayout, QWidget)

_SPLASH_STYLE = """
QWidget#splashRoot { background: #0B1220; border: 1px solid #24314A; }
QLabel#splashTitle { color: #F2F4F7; font-size: 24px; font-weight: 700; }
QLabel#splashVersion { color: #5F6C84; font-size: 11px; }
QLabel#splashStatus { color: #A8B4C8; font-size: 12px; }
QProgressBar { background: #131C2E; border: none; border-radius: 3px; }
QProgressBar::chunk { background: #2F80ED; border-radius: 3px; }
"""


class StartupSplash(QWidget):
    """Small frameless panel: name, version, current step, progress bar."""

    def __init__(self, version_text: str = "") -> None:
        super().__init__(None, Qt.SplashScreen | Qt.FramelessWindowHint
                         | Qt.WindowStaysOnTopHint)
        self.setObjectName("splashRoot")
        self.setStyleSheet(_SPLASH_STYLE)
        self.setFixedSize(460, 190)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 22, 26, 22)
        lay.setSpacing(10)

        top = QHBoxLayout()
        title = QLabel("OpenTruck")
        title.setObjectName("splashTitle")
        ver = QLabel(version_text)
        ver.setObjectName("splashVersion")
        top.addWidget(title)
        top.addStretch(1)
        top.addWidget(ver, 0, Qt.AlignBottom)
        lay.addLayout(top)
        lay.addStretch(1)

        self._status = QLabel("Starting up\u2026")
        self._status.setObjectName("splashStatus")
        lay.addWidget(self._status)

        self._bar = QProgressBar()
        self._bar.setRange(0, 100)
        self._bar.setValue(0)
        self._bar.setTextVisible(False)
        self._bar.setFixedHeight(8)
        lay.addWidget(self._bar)

        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.move(geo.center().x() - self.width() // 2,
                      geo.center().y() - self.height() // 2)

    def set_status(self, percent: float, text: str,
                   pump: bool = True) -> None:
        """Update the step line and bar, and let them paint immediately.

        ``pump=False`` repaints only this widget instead of running the event
        loop - used while the main window is being constructed, when queued
        timers must not fire against a half-built controller.
        """
        self._status.setText(text)
        self._bar.setValue(max(0, min(100, int(percent))))
        if not pump:
            self.repaint()
            return
        app = QApplication.instance()
        if app is not None:
            app.processEvents()

    def set_busy(self, busy: bool = True) -> None:
        """Switch the bar between a determinate fill and an activity animation."""
        if busy:
            self._bar.setRange(0, 0)
        else:
            self._bar.setRange(0, 100)

    def finish(self) -> None:
        self.close()
