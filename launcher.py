"""Packaged entry point: splash first, then the application.

A cold start of the packaged build spends most of its time importing the table
modules, before any window can paint. This launcher shows the splash, then
imports those modules in named stages so the splash reports progress.

`app.py` still runs directly for development (no splash).
"""
from __future__ import annotations

import sys
import traceback

import version


def _protocols() -> None:
    import framesource      # noqa: F401
    import modules.cdl      # noqa: F401
    import modules.j1939    # noqa: F401


def _fault_tables() -> None:
    import lookup.pgn       # noqa: F401
    import lookup.spn       # noqa: F401


def _vehicle_tables() -> None:
    import lookup.manufacturers  # noqa: F401
    import lookup.oem            # noqa: F401
    import lookup.pin            # noqa: F401
    import lookup.vin            # noqa: F401


def _reports() -> None:
    import reportgen        # noqa: F401


def _application():
    import app
    return app


# (percent, status line, stage). The imports are sequential on purpose: the
# splash repaints between them, so each line names what is loading right now.
STAGES = (
    (12, "Loading the bus decoder\u2026", _protocols),
    (30, "Loading fault-code tables\u2026", _fault_tables),
    (52, "Loading vehicle tables\u2026", _vehicle_tables),
    (70, "Loading the report engine\u2026", _reports),
    (84, "Loading the application\u2026", _application),
)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)

    from PySide6.QtWidgets import QApplication
    from splashscreen import StartupSplash

    app = QApplication(argv)
    splash = StartupSplash("v" + version.full_version())
    splash.show()
    QApplication.processEvents()

    application = None
    try:
        for percent, text, stage in STAGES:
            splash.set_status(percent, text)
            loaded = stage()
            if loaded is not None:
                application = loaded
    except Exception:                       # noqa: BLE001 - report, then exit
        traceback.print_exc()
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.critical(
            None, "OpenTruck",
            "OpenTruck could not start:\n\n" + traceback.format_exc())
        splash.close()
        return 1

    return application.main(argv, qapp=app, splash=splash)


if __name__ == "__main__":
    raise SystemExit(main())
