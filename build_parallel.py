"""OpenTruck - parallel, low-priority build orchestrator.

``build.bat`` produces two independent PyInstaller bundles: the main OpenTruck
application (onedir) and the 32-bit bridge helper (onefile). PyInstaller is
single-threaded per invocation - it has no ``--jobs``/parallel switch - so the
only way to put more than one CPU core to work is to run the independent jobs
at the same time. This helper does exactly that:

  * starts every build job at once so the OS spreads them across all cores,
  * nudges each job to a low (below-normal) CPU priority class so a build
    never makes the desktop unresponsive,
  * waits for all of them and reports one clear pass/fail result.

The two jobs write to separate work/dist directories (``build\\OpenTruck`` vs
``build\\bridge32`` and ``dist\\OpenTruck`` vs ``dist\\bridge32``), so they do
not collide; PyInstaller's ``--clean`` only removes its own spec subfolder, so
it is safe to keep on both.

It is deliberately stdlib-only and Windows-aware: the priority class is applied
through ``subprocess`` creationflags on Windows and silently ignored elsewhere,
so the same file runs from both the private and the public build trees. It is
invoked by ``build.bat`` only and is never shipped inside the application.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time

# Priority-class creation flags (Windows only; ignored by subprocess elsewhere).
_PRIORITY = {
    "idle": getattr(subprocess, "IDLE_PRIORITY_CLASS", 0x40),
    "low": getattr(subprocess, "IDLE_PRIORITY_CLASS", 0x40),
    "belownormal": getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x4000),
    "below_normal": getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x4000),
    "normal": getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0x20),
}


def _creationflags(priority: str) -> int:
    """Windows creation flags for the requested priority (0 elsewhere)."""
    if os.name != "nt":
        return 0
    return _PRIORITY.get(priority.lower(), _PRIORITY["belownormal"])


def _cpu_count() -> int:
    try:
        return max(1, os.cpu_count() or 1)
    except Exception:            # noqa: BLE001 - never fail a build on this
        return 1


class Job:
    """One build job: a command line plus how it maps back to build.bat."""

    def __init__(self, name: str, cmd: list[str], critical: bool,
                 log_path: str, cwd: str, on_success=None, env=None):
        self.name = name
        self.cmd = cmd
        self.critical = critical       # critical failure fails the build
        self.log_path = log_path
        self.cwd = cwd                 # PyInstaller's relative paths need root
        self.on_success = on_success   # callable(returncode) run after success
        self.env = env                 # child environment (None = inherit)


def _abs(root: str, path: str) -> str:
    """Resolve ``path`` against ``root`` when it is not already absolute.

    PyInstaller records ``--version-file`` in the generated .spec and re-opens
    it relative to the *spec* folder, so a relative path silently breaks the
    final EXE step. Always hand it an absolute path.
    """
    if not path:
        return ""
    return path if os.path.isabs(path) else os.path.join(root, path)


def _job_env(interp: str) -> dict:
    """Environment for a build job, repaired for a Microsoft Store Python.

    A Store Python sets ``PYTHONUSERBASE``/``PYTHONPATH`` into its MSIX package
    cache. A different interpreter that inherits those (the normal-install
    32-bit bridge Python, whose PyInstaller lives in the real Roaming user-site)
    then looks for its packages in the wrong place and fails with "No module
    named PyInstaller". Strip that pollution for any job whose own interpreter
    is a normal install; leave a Store interpreter's redirects untouched.
    """
    env = os.environ.copy()
    if os.name != "nt":
        return env
    store_markers = ("\\windowsapps\\", "\\local\\packages\\")
    resolved = (shutil.which(interp) or interp).lower()
    if any(m in resolved for m in store_markers):
        return env                      # this job IS a Store Python
    for var in ("PYTHONUSERBASE", "PYTHONPATH", "PYTHONHOME"):
        val = env.get(var)
        if val and any(m in val.lower() for m in store_markers):
            env.pop(var, None)
    return env


def _tail(path: str, limit: int = 40) -> str:
    """Return the last ``limit`` lines of a log file (best effort)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return ""
    return "".join(lines[-limit:])


def run_jobs(jobs: list[Job], priority: str) -> bool:
    """Run every job concurrently at the given priority; return overall success.

    ``success`` is False when any *critical* job exits non-zero. A non-critical
    job (the optional 32-bit bridge) only produces a warning, matching the
    "degrade with a warning" rule the build has always followed.
    """
    flags = _creationflags(priority)
    started: list[tuple[Job, subprocess.Popen, object, float]] = []
    for job in jobs:
        log_fh = open(job.log_path, "wb")
        print(f"  [build] {job.name} ... (log: {os.path.relpath(job.log_path)})",
              flush=True)
        proc = subprocess.Popen(job.cmd, cwd=job.cwd, env=job.env,
                                stdout=log_fh, stderr=subprocess.STDOUT,
                                creationflags=flags)
        started.append((job, proc, log_fh, time.monotonic()))

    ok = True
    for job, proc, log_fh, t0 in started:
        rc = proc.wait()
        log_fh.close()
        elapsed = time.monotonic() - t0
        if rc == 0:
            print(f"  [PASS] {job.name} ({elapsed:.1f}s)", flush=True)
            if job.on_success is not None:
                try:
                    job.on_success(rc)
                except Exception as exc:  # noqa: BLE001 - post-step must not crash
                    print(f"  [WARN] {job.name}: post-step failed: {exc}",
                          flush=True)
        elif job.critical:
            ok = False
            print(f"  [FAIL] {job.name} exited {rc} after {elapsed:.1f}s",
                  flush=True)
            tail = _tail(job.log_path)
            if tail:
                print("  ---- last lines of the build log ----", flush=True)
                sys.stdout.write(tail if tail.endswith("\n") else tail + "\n")
                print("  -------------------------------------", flush=True)
        else:
            # Optional job (32-bit bridge): warn loudly but keep building.
            print(f"  [WARN] {job.name} exited {rc} after {elapsed:.1f}s "
                  "- this part is optional, continuing", flush=True)
    return ok


def _build_jobs(args: argparse.Namespace) -> list[Job]:
    root = os.path.abspath(args.root)
    specdir = os.path.join(root, "specfiles")
    os.makedirs(specdir, exist_ok=True)

    app_vf = _abs(root, args.app_version_file)
    if app_vf and not os.path.isfile(app_vf):
        app_vf = ""

    app_cmd = [
        args.python, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--specpath", specdir,
        "--name", "OpenTruck",
        "--onedir", "--windowed", "--noupx",
        "--icon", os.path.join(root, "icon.ico"),
    ]
    if app_vf:
        app_cmd += ["--version-file", app_vf]
    app_cmd += [
        "--add-data", os.path.join(root, "MainWindow.ui") + ";.",
        "--add-data", os.path.join(root, "icon.ico") + ";.",
        "--collect-all", "reportlab",
        "launcher.py",
    ]
    jobs = [Job("OpenTruck application bundle (onedir)", app_cmd,
                critical=True, cwd=root, env=_job_env(args.python),
                log_path=os.path.join(root, "build", "app-build.log"))]

    if args.bridge_python:
        bridge_vf = _abs(root, args.bridge_version_file)
        if bridge_vf and not os.path.isfile(bridge_vf):
            bridge_vf = ""
        bridge_cmd = [
            args.bridge_python, "-m", "PyInstaller",
            "--noconfirm", "--clean",
            "--name", "OpenTruckBridge32",
            "--onefile", "--console", "--noupx",
        ]
        if bridge_vf:
            bridge_cmd += ["--version-file", bridge_vf]
        bridge_cmd += [
            "--specpath", specdir,
            "--distpath", os.path.join(root, "dist", "bridge32"),
            "--workpath", os.path.join(root, "build", "bridge32"),
            os.path.join(root, "rp1210_bridge.py"),
        ]

        def _copy_bridge(_rc: int) -> None:
            src = os.path.join(root, "dist", "bridge32",
                               "OpenTruckBridge32.exe")
            dst_dir = os.path.join(root, "dist", "OpenTruck")
            if os.path.isfile(src) and os.path.isdir(dst_dir):
                shutil.copy2(src, os.path.join(dst_dir,
                                               "OpenTruckBridge32.exe"))
                print("  [PASS] 32-bit bridge OpenTruckBridge32.exe bundled "
                      "next to OpenTruck.exe", flush=True)
            else:
                print("  [WARN] 32-bit bridge built but could not be copied "
                      "next to OpenTruck.exe", flush=True)

        jobs.append(Job("32-bit bridge (onefile)", bridge_cmd,
                        critical=False, cwd=root,
                        env=_job_env(args.bridge_python),
                        log_path=os.path.join(root, "build",
                                              "bridge-build.log"),
                        on_success=_copy_bridge))
    else:
        print("  [SKIP] No 32-bit Python found - 32-bit-only adapter drivers "
              "will be unsupported", flush=True)

    # The update-progress helper: shipped beside the app, optional like the
    # bridge (a build without it falls back to the installer's own progress
    # window). onedir, not onefile: a onefile archive is already compressed,
    # so Inno could not shrink it and the installer grew by the whole ~46 MB;
    # the onedir folder compresses normally, and its Qt DLLs are identical to
    # the app's, which solid compression shares.
    updater_cmd = [
        args.python, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--specpath", specdir,
        "--name", "OpenTruckUpdater",
        "--onedir", "--windowed", "--noupx",
        "--icon", os.path.join(root, "icon.ico"),
        "--workpath", os.path.join(root, "build", "updater"),
        os.path.join(root, "updater_ui.py"),
    ]

    # The window imports QtCore/QtGui/QtWidgets only. PyInstaller's PySide6
    # hook still collects the QML/Quick/Pdf stack and the software OpenGL
    # fallback (~40 MB the window never loads), so they are removed from the
    # shipped copy. `updater_ui.py --preview` is the check that pruned bundles
    # still start.
    updater_prune = (
        "_internal/PySide6/opengl32sw.dll",
        "_internal/PySide6/Qt6Qml.dll",
        "_internal/PySide6/Qt6Quick.dll",
        "_internal/PySide6/Qt6Pdf.dll",
        "_internal/PySide6/Qt6Network.dll",
        "_internal/PySide6/QtNetwork.pyd",
        "_internal/libcrypto-3.dll",
        "_internal/libssl-3.dll",
        "_internal/PySide6/qml",
        "_internal/PySide6/plugins/tls",
        "_internal/PySide6/translations",
    )

    def _copy_updater(_rc: int) -> None:
        src = os.path.join(root, "dist", "OpenTruckUpdater")
        dst = os.path.join(root, "dist", "OpenTruck", "OpenTruckUpdater")
        if os.path.isdir(src) and os.path.isdir(os.path.dirname(dst)):
            shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(src, dst)
            shutil.rmtree(src, ignore_errors=True)
            for rel in updater_prune:
                target = os.path.join(dst, *rel.split("/"))
                if os.path.isdir(target):
                    shutil.rmtree(target, ignore_errors=True)
                elif os.path.isfile(target):
                    os.remove(target)
            print("  [PASS] update window OpenTruckUpdater bundled next to "
                  "OpenTruck.exe", flush=True)
        else:
            print("  [WARN] updater built but could not be copied next to "
                  "OpenTruck.exe", flush=True)

    jobs.append(Job("update window (onedir)", updater_cmd,
                    critical=False, cwd=root, env=_job_env(args.python),
                    log_path=os.path.join(root, "build", "updater-build.log"),
                    on_success=_copy_updater))

    return jobs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run OpenTruck's independent PyInstaller builds "
                    "concurrently at low CPU priority.")
    parser.add_argument("--root", default=os.path.dirname(os.path.abspath(__file__)),
                        help="repository root (default: this file's folder)")
    parser.add_argument("--python", required=True,
                        help="64-bit Python interpreter for the app build")
    parser.add_argument("--bridge-python", default="",
                        help="32-bit Python for the bridge build (omit to skip)")
    parser.add_argument("--app-version-file", default="",
                        help="PyInstaller --version-file for OpenTruck.exe")
    parser.add_argument("--bridge-version-file", default="",
                        help="PyInstaller --version-file for the bridge")
    parser.add_argument("--priority", default="belownormal",
                        choices=sorted(_PRIORITY),
                        help="CPU priority class for the build processes "
                             "(default: belownormal)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the commands that would run, then exit")
    args = parser.parse_args(argv)

    jobs = _build_jobs(args)
    cores = _cpu_count()
    print(f"  [INFO] {cores} logical CPU core(s) detected - running "
          f"{len(jobs)} independent build job(s) concurrently "
          f"at {args.priority} priority", flush=True)

    if args.dry_run:
        for job in jobs:
            print(f"  [dry-run] {job.name}:\n    "
                  + subprocess.list2cmdline(job.cmd), flush=True)
        return 0

    ok = run_jobs(jobs, args.priority)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
