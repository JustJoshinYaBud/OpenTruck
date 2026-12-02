"""'Updating OpenTruck' window: a standalone helper shown during a self-update.

The main app cannot stay open while the installer replaces its files, so it
launches this helper and exits. The helper shows the same dark splash-style
window through the UAC prompt and the install, then closes; the installer
starts the new version when it finishes.

Built by `build_parallel.py` and shipped next to OpenTruck.exe. A build
without it falls back to the installer's own progress window.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
from ctypes import wintypes

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from splashscreen import StartupSplash

# ShellExecuteEx flags / results (see the Windows API documentation).
SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NOASYNC = 0x00000100
SEE_MASK_FLAG_NO_UI = 0x00000400
SW_SHOWNORMAL = 1
ERROR_CANCELLED = 1223
WAIT_TIMEOUT = 0x00000102
PROCESS_SYNCHRONIZE = 0x00100000

# Inno Setup switches: very silent (this window is the only one shown),
# no message boxes, no reboot, and close a still-running OpenTruck.
INSTALL_ARGS = "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CLOSEAPPLICATIONS"


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", ctypes.c_ulong),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIcon", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def _pid_alive(pid: int) -> bool:
    """True while the process with `pid` is still running."""
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_SYNCHRONIZE, False, int(pid))
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def _launch_app(path: str) -> None:
    """Start OpenTruck again (used when the update does not go ahead)."""
    if path and os.path.isfile(path):
        ctypes.windll.shell32.ShellExecuteW(
            None, "open", path, None, os.path.dirname(path), SW_SHOWNORMAL)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="OpenTruck update progress window")
    ap.add_argument("--setup", required=True, help="downloaded installer")
    ap.add_argument("--version", default="", help="version being installed")
    ap.add_argument("--app", default="", help="OpenTruck.exe to restart")
    ap.add_argument("--parent-pid", type=int, default=0,
                    help="wait for this process to exit before installing")
    ap.add_argument("--no-elevate", action="store_true",
                    help="testing: run Setup without the UAC prompt")
    ap.add_argument("--preview", action="store_true",
                    help="testing: show the window briefly, then exit")
    args = ap.parse_args(argv)

    app = QApplication(list(sys.argv[:1]))
    win = StartupSplash(("v" + args.version) if args.version else "")
    win.show()

    if args.preview:
        win.set_status(45, f"Installing OpenTruck {args.version}\u2026")
        win.set_busy(True)
        QTimer.singleShot(3000, app.quit)
        return app.exec()

    state = {"handle": None, "waits": 0}

    def finish(delay_ms: int = 0) -> None:
        def _close() -> None:
            win.finish()
            app.quit()
        QTimer.singleShot(delay_ms, _close)

    def poll_installer() -> None:
        """Close the window once Setup has exited."""
        if ctypes.windll.kernel32.WaitForSingleObject(state["handle"], 0) != 0:
            QTimer.singleShot(250, poll_installer)
            return
        ctypes.windll.kernel32.CloseHandle(state["handle"])
        state["handle"] = None
        win.set_busy(False)
        win.set_status(100, "Starting OpenTruck\u2026")
        finish(1500)

    def start_install() -> None:
        win.set_status(30, "Waiting for Windows permission\u2026")
        info = _ShellExecuteInfo()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = (SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
                      | SEE_MASK_FLAG_NO_UI)
        info.lpVerb = None if args.no_elevate else "runas"
        info.lpFile = args.setup
        info.lpParameters = INSTALL_ARGS
        info.nShow = SW_SHOWNORMAL
        ok = ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info))
        if not ok:
            err = ctypes.windll.kernel32.GetLastError()
            if err == ERROR_CANCELLED:
                win.set_status(100, "Update cancelled - restarting "
                                    "OpenTruck\u2026")
            else:
                win.set_status(100, "Setup could not start (error %d) - "
                                    "restarting OpenTruck\u2026" % err)
            _launch_app(args.app)
            finish(1500)
            return
        state["handle"] = info.hProcess
        win.set_status(45, f"Installing OpenTruck {args.version}\u2026")
        win.set_busy(True)
        QTimer.singleShot(250, poll_installer)

    def wait_for_parent() -> None:
        """The app must be gone before Setup replaces its files."""
        if (args.parent_pid and _pid_alive(args.parent_pid)
                and state["waits"] < 100):
            state["waits"] += 1
            QTimer.singleShot(100, wait_for_parent)
            return
        start_install()

    win.set_status(4, "Preparing update\u2026")
    QTimer.singleShot(0, wait_for_parent)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
