"""OpenTruck - PySide6 GUI.

The window layout lives in `MainWindow.ui` (load it and edit visually with Qt
Designer / `designer.exe`). This file only wires widgets (looked up by
objectName) to the J1939 session — so you can restyle/relayout in Designer
without touching Python.

Layout:
    top toolbar  (Connect / Clear faults)
    left         Vehicle panel + component list (Engine, Transmission, Brakes…)
    centre       Fault-codes table, with a live-data list below

Run:
    python app.py                    # simulator (no hardware)
    python app.py --rp1210           # live via an RP1210 adapter
    python app.py --replay FILE      # replay a log
"""
from __future__ import annotations

import bisect
import connectlog
import ctypes
import json
import os
import sys
import threading
import time
from datetime import datetime
from typing import Callable, Optional

from version import __version__, release_version, full_version

from PySide6.QtCore import (Qt, QFile, QIODevice, QObject, QThread, Signal,
                            QTimer, QRect, QRectF, QPointF)
from PySide6.QtGui import (QAction, QColor, QIcon, QPen, QPainter, QPainterPath,
                           QFont, QFontMetrics, QLinearGradient)
from PySide6.QtNetwork import (
    QNetworkAccessManager, QNetworkRequest, QNetworkReply,
)
from PySide6.QtCore import QUrl as _QUrl
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import (
    QApplication, QWidget, QLabel, QListWidget, QListWidgetItem,
    QTableWidget, QTableWidgetItem, QAbstractItemView, QAbstractButton,
    QFileDialog, QMessageBox, QDialog, QComboBox, QLineEdit, QPushButton,
    QSplitter, QSizePolicy, QProgressDialog, QProgressBar, QPlainTextEdit,
    QGroupBox, QVBoxLayout, QHBoxLayout, QFormLayout, QDialogButtonBox,
    QTextBrowser, QFrame, QToolButton, QGridLayout, QRadioButton,
    QButtonGroup,
)

from modules.j1939 import (Frame, PGN, FUNCTION_NAMES, function_name,
                            preferred_address_name)
from lookup.spn import fmi_name
from lookup.pgn import pgn_name
from lookup.oem import resolve_code_description, resolve_live_label
from framesource import (CombinedSource, FrameSource, LoggingSource,
                         PlaybackClock, ReplayLogSource)
from modules.cdl import cdl_fmi_name

# Optional on-board test support. The standard build ships neither the test
# tables nor their protocol module, so the app starts without them; when
# they are absent there is no window and no menu item.
try:
    from modules.onboard_test import (describe_supported, dm10_request,
                                 parked_regen_blockers, recorded_armed,
                                 run_cdl_cutout, run_recorded, run_test,
                                 run_uds_routine, Result)
    from onboard_test import family_evidence as obtest_family_evidence
    from onboard_test import family_from_name as obtest_family_from_name
    from onboard_test.identity import extract_model as obtest_extract_model
    from onboard_test import family_for as obtest_family_for
    ONBOARD_TEST_WINDOW_ENABLED = False
except ImportError:
    describe_supported = dm10_request = None
    parked_regen_blockers = recorded_armed = None
    run_recorded = run_test = run_uds_routine = run_cdl_cutout = Result = None
    obtest_family_evidence = obtest_family_from_name = None
    obtest_extract_model = obtest_family_for = None
    ONBOARD_TEST_WINDOW_ENABLED = False

from simsource import SimulatorSource
from reader import (TOOL_ADDRESS, CombinedSession, J1708_KEY_BASE,
                     CDL_KEY_BASE)
from modules.j1708 import (
    J1587_TOOL_MID, build_clear_request,
    PID_VIN, PID_COMPONENT_ID, PID_SOFTWARE_ID,
    J1587_REQUESTER_MID, build_request, build_broadcast_request,
)
# Page-2 J1587 live parameters we actively request (extension PID 255). These
# are the page-2 PIDs with Appendix-A scaling; broadcast-only keeps the extra
# traffic to a handful of frames per ident cadence.
J1587_PAGE2_REQUEST_PIDS = (362, 372, 374, 418, 424, 425)

# ABS wheel-speed PIDs are "on request" only (J1587 A.134 status, A.214 speeds),
# so the ABS never broadcasts them - we must ask the brake modules for them.
J1587_LIVE_REQUEST_PIDS = (134, 214)
_ABS_MIDS = frozenset({136, 137, 138, 139, 246, 247})

from prefdialog import PreferencesDialog, FirstRunDialog
from reportgen import generate_report
from lookup.manufacturers import manufacturer_name, friendly_make
from modules.uds_j1939 import find_vin as uds_find_vin
from modules.uds_j1939 import find_engine_type as uds_find_engine_type
from modules.uds_j1939 import scan as uds_j1939_scan
from modules.obd2 import open_session
from modules.serialport import SerialPortError
from modules.elm_adapter import list_candidates
from modules.elm327 import open_elm_session
from lookup.obd_dtcs import obd_dtc_description
from lookup.obd_dtcs_mfg import mfg_dtc_description
from lookup.vin import (wmi_make, model_year, engine_model_for_vin,
                       engine_spec_for_vin, vehicle_model_for_vin)
from lookup.pin import machine_ident, machine_class, model_engine
from lookup.manufacturers import ident_make
from lookup.vin_engine_codes import engine_for_vin
from lookup.aft_positions import (
    egt_positions, label_overrides, neutral_egt_label,
)
from units import convert
from config import (
    last_source, set_last_source,
    units, set_units, log_dir, set_log_dir,
    ui_layout, set_ui_layout,
    first_run_done, set_first_run_done,
    single_client_forced, set_single_client_forced,
    update_check_enabled, set_update_check_enabled,
    last_version_seen, set_last_version_seen,
)
from updater import (RELEASES_URL, asset_sha256, authenticode_status,
                     current_version, find_setup_asset, pick_latest_release,
                     # Alias: this parses a GitHub release dict. The 0-arg
                     # version.release_version (the CHANGELOG/notes key) must
                     # keep its name - importing this one unaliased shadowed it
                     # and broke the release-notes popup (TypeError at startup).
                     release_version as release_tag_version, sha256_file,
                     smart_app_control_state)

# Gap (ms) between the DM11 (clear-active) and DM3 (clear-stored) clear
# requests. ECUs need a moment to finish processing DM11 — including any ABS
# self-test / re-init it triggers — before the stored-code clear lands. 700 ms
# gives them that time without stalling the GUI thread.
CLEAR_DM11_DM3_GAP_MS = 700


# Global dark theme. Applied in main() so the whole
# UI (tables, menus, dialogs and the live-data graph) shares one dark palette.
DARK_STYLESHEET = """
QMainWindow, QDialog { background-color: #2b2b2b; color: #e0e0e0; }
QWidget { background-color: #2b2b2b; color: #e0e0e0; }

QRadioButton, QCheckBox { color: #e0e0e0; background: transparent; }
QRadioButton::indicator {
    width: 15px; height: 15px; border-radius: 8px;
    border: 1px solid #999999; background-color: #1e1e1e;
}
QRadioButton::indicator:checked {
    background-color: #2ecc71; border: 1px solid #2ecc71;
}
QCheckBox::indicator {
    width: 15px; height: 15px; border-radius: 3px;
    border: 1px solid #999999; background-color: #1e1e1e;
}
QCheckBox::indicator:checked {
    background-color: #2ecc71; border: 1px solid #2ecc71;
}
QFrame { border: none; }

/* Log Playback box: a group-box look without a title on the border, so the
   close X can sit in its top-right corner. */
QFrame#playbackBox {
    background-color: #262626;
    border: 1px solid #3a3a3a;
    border-radius: 4px;
}

QGroupBox {
    background-color: #262626;
    border: 1px solid #3a3a3a;
    border-radius: 4px;
    margin-top: 10px;
    padding: 8px 4px 4px 4px;
    color: #e0e0e0;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 8px;
    padding: 0 3px;
    color: #9ecbff;
}

QLabel { color: #e0e0e0; background: transparent; }

QTableWidget, QListWidget {
    background-color: #1e1e1e;
    alternate-background-color: #242424;
    color: #e0e0e0;
    gridline-color: #333333;
    border: 1px solid #3a3a3a;
}
QTableWidget::item, QListWidget::item { padding: 2px; }
QTableWidget::item:selected, QListWidget::item:selected {
    background-color: #2d5a8a;
    color: #ffffff;
}
QHeaderView::section {
    background-color: #333333;
    color: #e0e0e0;
    border: 1px solid #3a3a3a;
    padding: 4px;
}

QPushButton {
    background-color: #3a3a3a;
    color: #e0e0e0;
    border: 1px solid #555555;
    border-radius: 3px;
    padding: 4px 12px;
}
QPushButton:hover { background-color: #464646; }
QPushButton:pressed { background-color: #2b2b2b; }
QPushButton:checked { background-color: #2d5a8a; border-color: #3a6ea5; }
QPushButton:disabled { color: #777777; }

QMenuBar { background-color: #2b2b2b; color: #e0e0e0; }
QMenuBar::item:selected { background-color: #3a3a3a; }
QMenu { background-color: #2b2b2b; color: #e0e0e0; border: 1px solid #3a3a3a; }
QMenu::item:selected { background-color: #3a3a3a; }

QStatusBar { background-color: #2b2b2b; color: #9a9a9a; }
/* No item separators: the single activity label is the whole status bar,
   and Qt's 1-px separator looked like a stray "|" that moved with the text. */
QStatusBar::item { border: none; }

QComboBox {
    background-color: #1e1e1e;
    color: #e0e0e0;
    border: 1px solid #555555;
    padding: 2px 6px;
}
QComboBox QAbstractItemView {
    background-color: #1e1e1e;
    color: #e0e0e0;
    selection-background-color: #2d5a8a;
}

QLineEdit {
    background-color: #1e1e1e;
    color: #e0e0e0;
    border: 1px solid #555555;
    padding: 2px 6px;
}

QProgressBar {
    background-color: #1e1e1e;
    border: 1px solid #3a3a3a;
    border-radius: 3px;
}
QProgressBar::chunk {
    background-color: #2d5a8a;
    border-radius: 2px;
}
"""


def _log_root() -> str:
    """Base folder for saved captures/logs.

    Installed / frozen builds write to a per-user writable location
    (``%LOCALAPPDATA%\\OpenTruck``) so logging works even when the app is
    installed under a read-only Program Files directory. Source checkouts write
    alongside the project files. The callers' ``os.makedirs(..., exist_ok=True)``
    creates the subfolders on demand.

    Frozen build:  ``%LOCALAPPDATA%\\OpenTruck\\captures``, ``...\\logs``
    Source check:  ``<project>/captures``, ``<project>/logs``

    A user-chosen folder (set in Preferences) takes precedence over both.

    Delegates to ``config.log_root`` so the offline tools (adapter_check.py)
    and the GUI can never disagree about where captures are written.
    """
    from config import log_root
    return log_root()


def _slug(text: str) -> str:
    """Lowercase a name into a filename-safe token, '_'-separated."""
    out: list[str] = []
    prev_sep = False
    for ch in text.lower():
        if ch.isalnum():
            out.append(ch)
            prev_sep = False
        elif not prev_sep:
            out.append("_")
            prev_sep = True
    return "".join(out).strip("_") or "vehicle"


def _timestamp() -> str:
    """'DD-MM-YYYY_HH.MM.SS' — the time part of capture/log filenames."""
    return datetime.now().strftime("%d-%m-%Y_%H.%M.%S")


def _fmt_clock_ms(ms: float) -> str:
    """'MM:SS' (or 'H:MM:SS' past an hour) for the playback timer."""
    total = int(max(0.0, ms) / 1000.0)
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours:
        return "%d:%02d:%02d" % (hours, minutes, seconds)
    return "%02d:%02d" % (minutes, seconds)


def _as_float(text) -> Optional[float]:
    """The numeric part of a live value ("1234.5 rpm" -> 1234.5), or None.

    Non-numeric parameters ("On", "n/a", a gear name) are listed in the
    graphing window but are not plotted.
    """
    try:
        return float(str(text).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _elm_port_label(cand) -> str:
    """'COM4 (USB Serial Port)' for the Connect dropdown.

    Windows friendly names usually end in '(COM4)', which the dialog would
    otherwise print twice. Unverified entries are marked: an unknown bridge or
    a legacy port is offered so any adapter can be tried, but the user should
    know it has not been identified.
    """
    name = (cand.label or "").strip()
    suffix = f"({cand.port})"
    if name.endswith(suffix):
        name = name[: -len(suffix)].strip()
    inner = name or "Serial port"
    if not cand.likely:
        inner += " \u2014 unverified"
    return f"{cand.port} ({inner})"


def _scan_modules(session) -> list:
    """UDS identification sweep, never raising.

    Runs once per OBD connection on the worker thread (which owns the
    transport). A scan that fails or times out must never cost the user the
    connection, so every failure comes back as an empty list.
    """
    from modules.uds_obd import scan
    try:
        return scan(session)
    except Exception:                  # noqa: BLE001 - identification is optional
        return []


def _num_text(value, decimals: int = 3) -> str:
    """Compact text for a numeric live value ('591', '15.686', '0.175').

    OBD-II decoders return raw floats, and showing them verbatim put values
    like '15.686274509803921' in the Live Data table (trimmed mid-number by the
    column width). J1939 values are already strings, so those pass through.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, int):
        return str(value)
    text = f"{value:.{decimals}f}".rstrip("0").rstrip(".")
    return text or "0"


def _join_make_model(make, model):
    """'make model', but do not repeat a maker already inside the model
    string (CAT's CI model carries 'CAT' itself)."""
    if make and model and make.lower() in model.lower():
        return model
    return " ".join(x for x in (make, model) if x) or None


def _compose_engine_desc(eng_make, eng_model, vpic_engine, spec, has_ident):
    """Engine identification line.

    Owner rule (2026-12-02): the engine MODEL comes from the identifier tables
    when they decode one, otherwise from the ECM's own CI broadcast (the raw
    value). The VIN's displacement/cylinders/fuel spec is CONTEXT in
    parentheses - it never replaces the model - and the power/torque/speed
    ratings are appended by the caller from the engine's own broadcast. A
    decoded spec with no decoded model therefore keeps the raw CI model
    instead of showing the spec alone.
    """
    base = _join_make_model(eng_make, vpic_engine or eng_model)
    if has_ident and spec:
        return f"{base} ({spec})" if base else spec
    return base


def _resource_path(name: str) -> str:
    """Locate a bundled data file, whether running from source or frozen by
    PyInstaller (which extracts bundled data into `sys._MEIPASS`)."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


UI_PATH = _resource_path("MainWindow.ui")
ICON_PATH = _resource_path("icon.ico")

# Read-only J1939-73 diagnostics requested per module and shown in the
# component tooltip + fault table (imported from reader.py, one definition).
from reader import DIAGNOSTIC_PGNS, REQUESTED_DIAGNOSTICS

# PGNs we poll (one per discovery tick) once connected. Address claims + DM
# make the modules/faults appear; CI/VI fill in make/model/serial and the VIN.
# How long the on-board test window says "polling" after asking:
# answers land within a DM10 round trip, and a silent ECM must not
# leave the strip spinning forever.
ONBOARD_TEST_POLL_WINDOW_S = 6.0

# Optional on-board test support: this gate enables the test run controls.
PREPARED_RUNS_ENABLED = False

DISCOVERY_PGNS = (PGN.ADDRESS_CLAIMED, PGN.DM1, PGN.DM2, PGN.CI, PGN.VI,
                  PGN.SOFTWARE_ID, PGN.ECU_ID,
                  # Engine rating/config: many ECMs only answer these ON
                  # REQUEST (the International truck broadcasts neither), so
                  # they ride the discovery rotation (global + directed).
                  PGN.EEC4, PGN.EC1,
                  # SCR gas sensors (pre/post-SCR NOx + O2). Broadcast PGNs in
                  # principle, but no chassis captured so far emits them, so
                  # ask - an SCR-equipped truck either answers here or nowhere.
                  PGN.AT1IG1, PGN.AT1OG1,
                  # Read-only J1939-73 diagnostics (all on-request messages):
                  # DM5 readiness, DM6 pending, DM12 emissions MIL-on, DM19
                  # calibration (CAL ID + CVN), DM4 freeze frame, DM8 test
                  # results. DM7 is NOT here - asking an ECU to *run* a test is
                  # on-board control, and the test ids are manufacturer-
                  # assigned (out of scope). DM10 is not here either: the
                  # supported-test-id list is asked only when Tools >
                  # On-board tests is opened (see REQUESTED_DIAGNOSTICS).
                  *REQUESTED_DIAGNOSTICS)

# Identification PGNs swept by source-address to catch "silent" ECUs — ones
# that never broadcast an address-claim but may still hold the VIN (VI) or
# component identification (CI) and only answer a request addressed to them
# directly (the same directed-only behaviour Caterpillar ECMs show).
IDENTIFICATION_PGNS = (PGN.VI, PGN.CI, PGN.SOFTWARE_ID, PGN.ECU_ID)

# Source-address sweep range. J1939 ECUs may claim 0x00-0xFD (0-253); our own
# tool address (0xF9) is skipped, and 0xFE/0xFF are null/global, not real ECUs.
SWEEP_START, SWEEP_END = 0x00, 0xFD

# Pacing for the one-shot address sweep: send one address's worth of requests
# every SWEEP_TICK_MS, so the ~250 directed requests trickle out over ~5 s
# instead of flooding the bus (burst requests can overflow the adapter's
# receive queue, which silently drops frames).
SWEEP_TICK_MS = 20

# How often (in 1 s discovery ticks) to re-request the J1708 identification PIDs
# (VIN / component-id / software-id) from every module while still missing.
J1708_IDENT_EVERY = 3

# Tier 3 of the identification sequence (after J1939 VI and the J1587
# identification requests): fire the one-shot
# UDS VIN probe (DID 0xF190) after this many 1 s discovery ticks, and only while
# the VIN is still missing. It exists for J1939-only trucks (no J1708 bus at all)
# whose ECUs decline the J1939 VI PGN - on those, UDS is the only path left.
UDS_VIN_AFTER_TICKS = 10

# The UDS engine-type read (DID 0xF197, "system name or engine type") runs
# this many ticks AFTER the VIN probe, so the engine module has normally
# claimed an address by then (the probe only asks the engine ECU).
UDS_ENGINE_TYPE_AFTER_TICKS = 5

# The 29-bit UDS identification + DTC sweep (Annex C identity block and the
# 19 02 UDS DTC store, for EVERY claimed address) runs this many ticks after
# the engine-type read: by then late-claiming modules are on the list, and the
# two narrower probes above have already told us whether anything here speaks
# UDS at all. See _maybe_uds_scan.
UDS_IDENT_AFTER_TICKS = 5

# How long (ms) the adapter may sit open with no frame at all before we call
# the bus silent and start the baud ladder / OBD probe. See
# _on_connect_timeout - and note that a single frame cancels it, so a log that
# shows no ladder ran is PROOF that data arrived.
CONNECT_TIMEOUT_MS = 4000

# How long (ms) the vehicle may stay silent while connected before we declare
# the link lost. Normal J1939 broadcasts arrive every 10-100 ms (plus our own
# 1 s discovery poll), so 5 s of total silence means the bus/adapter has gone.
WATCHDOG_MS = 5000

# How long an on-demand capture channel (raw CAN / CDL) may deliver nothing,
# while J1939 is demonstrably still delivering, before the capture audit says
# so in the support log. See _audit_capture_channels.
CAPTURE_SILENCE_S = 30.0

# After a DTC clear, some ECUs (notably ABS) re-run their self-test and briefly
# stop broadcasting. Suppress the lost-link watchdog for this long after the
# last clear request so that self-test silence isn't mistaken for a disconnect.
CLEAR_WATCHDOG_GRACE_MS = 8000

# When a clear is refused because the engine is running, hold the link alive for
# this long so the key-off / key-on cycle needed to shut the engine down is not
# reported as a dropped connection. If the key comes back on within this window
# the link resumes silently; leave it silent longer and we report a lost link.
ENGINE_OFF_GRACE_MS = 10000


class FrameReader(QObject):
    """Runs on a background QThread, emitting each received frame."""
    frame = Signal(object)      # a j1939.Frame
    error = Signal(str)

    def __init__(self, source: FrameSource) -> None:
        super().__init__()
        self._source = source
        self._stop = False

    def request_stop(self) -> None:
        self._stop = True

    def run(self) -> None:
        # NOTE: source.connect() is done synchronously in MainWindow._connect()
        # so a connect failure can be surfaced in the connection dialog; the
        # worker thread only reads frames.
        try:
            while not self._stop:
                f = self._source.read_frame()
                if f is None:
                    time.sleep(0.002)
                    continue
                self.frame.emit(f)
        except Exception as e:                # noqa: BLE001
            self.error.emit(str(e))
        finally:
            try:
                self._source.close()
            except Exception:                 # noqa: BLE001
                pass


class AdapterCheckWorker(QThread):
    """Runs adapter_check.sweep() off the GUI thread.

    The sweep deliberately opens one client at a time with a dwell per
    protocol, so it takes tens of seconds; doing that on the GUI thread would
    freeze the window and look like a crash. It never raises - a partial sweep
    is still evidence - but the failure text is carried back either way.
    """
    done = Signal(object)        # the report dict, or {"error": str}

    def __init__(self, adapter, seconds: float, parent=None) -> None:
        super().__init__(parent)
        self._adapter = adapter
        self._seconds = seconds

    def run(self) -> None:
        try:
            from adapter_check import sweep
            report = sweep(self._adapter, seconds=self._seconds,
                           out_dir=os.path.join(_log_root(), "captures"))
        except Exception as exc:              # noqa: BLE001
            report = {"error": str(exc)}
        self.done.emit(report)


class PlayerSymbolButton(QAbstractButton):
    """A transport button drawn from vectors, not font glyphs.

    The player used the Unicode media code points, but their appearance
    depends entirely on which fonts a machine has: U+23F8/U+23F9 rendered
    tiny in a fallback face and U+1F501 was promoted to a colour emoji. This
    widget paints the Fluent-style icon instead - a rounded-square outline
    with the symbol inside - at the same size on every machine, and its
    stroke/fill colour is set by the player state (grey, green, yellow, red).

    The whole icon is vector-drawn, so it stays crisp at any DPI and needs no
    image files.
    """

    IDLE = "#e0e0e0"

    def __init__(self, kind: str, parent=None) -> None:
        super().__init__(parent)
        self._kind = kind
        self._color = QColor(self.IDLE)
        self.setCheckable(kind == "loop")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedSize(38, 34)
        self.setToolTip({
            "play": "Play",
            "pause": "Pause",
            "stop": "Stop and rewind to the start",
            "loop": "Loop",
            "record": "Recording",
        }.get(kind, kind))

    def set_icon_color(self, color: str) -> None:
        c = QColor(color)
        if c != self._color:
            self._color = c
            self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        if self.isDown() or self.underMouse():
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#3a3a3a"))
            painter.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 4, 4)

        color = self._color
        pen = QPen(color, 1.8)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        frame = QRectF(self.rect()).adjusted(2.0, 2.0, -2.0, -2.0)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(frame, 5.0, 5.0)

        inner = frame.adjusted(4.0, 4.0, -4.0, -4.0)
        cx = inner.center().x()
        cy = inner.center().y()
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)

        if self._kind == "play":
            path = QPainterPath()
            path.moveTo(inner.left() + inner.width() * 0.22,
                        inner.top() + inner.height() * 0.10)
            path.lineTo(inner.right() - inner.width() * 0.06, cy)
            path.lineTo(inner.left() + inner.width() * 0.22,
                        inner.bottom() - inner.height() * 0.10)
            path.closeSubpath()
            # A hairline round-joined stroke softens the triangle's corners
            # the way the Fluent icon rounds them.
            corner_pen = QPen(color, 1.2)
            corner_pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(corner_pen)
            painter.drawPath(path)
            painter.setPen(Qt.NoPen)
        elif self._kind == "pause":
            bar_w = inner.width() * 0.20
            bar_h = inner.height() * 0.74
            gap = inner.width() * 0.16
            for dx in (-(gap + bar_w) / 2, (gap + bar_w) / 2):
                rect = QRectF(cx + dx - bar_w / 2, cy - bar_h / 2,
                              bar_w, bar_h)
                painter.drawRoundedRect(rect, bar_w * 0.35, bar_w * 0.35)
        elif self._kind == "stop":
            side = min(inner.width(), inner.height()) * 0.76
            rect = QRectF(cx - side / 2, cy - side / 2, side, side)
            painter.drawRoundedRect(rect, side * 0.18, side * 0.18)
        elif self._kind == "record":
            radius = min(inner.width(), inner.height()) * 0.36
            painter.drawEllipse(QPointF(cx, cy), radius, radius)
        else:
            self._paint_loop(painter, inner, color)
        painter.end()

    @staticmethod
    def _paint_loop(painter: QPainter, inner: QRectF,
                    color: QColor) -> None:
        """Repeat symbol: a rounded ring with arrowheads top-right and
        bottom-left, matching the Fluent high-contrast icon."""
        ring = inner.adjusted(1.0, 2.0, -1.0, -2.0)
        pen = QPen(color, 1.8)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        radius = min(ring.width(), ring.height()) * 0.30
        painter.drawRoundedRect(ring, radius, radius)

        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        arrow = min(ring.width(), ring.height()) * 0.34
        half = arrow * 0.42
        top = QPainterPath()                    # points right, top edge
        top.moveTo(ring.right(), ring.top())
        top.lineTo(ring.right() - arrow, ring.top() - half)
        top.lineTo(ring.right() - arrow, ring.top() + half)
        top.closeSubpath()
        painter.drawPath(top)
        bottom = QPainterPath()                 # points left, bottom edge
        bottom.moveTo(ring.left(), ring.bottom())
        bottom.lineTo(ring.left() + arrow, ring.bottom() - half)
        bottom.lineTo(ring.left() + arrow, ring.bottom() + half)
        bottom.closeSubpath()
        painter.drawPath(bottom)


class SeekProgressBar(QProgressBar):
    """A progress bar that seeks: click (or drag) anywhere to jump there."""

    seekRequested = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def _emit_at(self, x: float) -> None:
        if self.maximum() <= self.minimum():
            return
        frac = min(max(x / max(1, self.width()), 0.0), 1.0)
        value = int(round(self.minimum()
                          + frac * (self.maximum() - self.minimum())))
        self.setValue(value)
        self.seekRequested.emit(value)

    def mousePressEvent(self, event) -> None:              # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._emit_at(event.position().x())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:               # noqa: N802
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._emit_at(event.position().x())
            event.accept()
            return
        super().mouseMoveEvent(event)


class ConnectionDialog(QDialog):
    """Modal chooser for the J1939 source.

    On a failed connect it stays open and shows the error, so the user can fall
    back to the simulator or a different interface without reopening anything.
    """

    def __init__(self, parent, adapters,
                 last_source: Optional[str] = None,
                 on_connect: Optional[Callable[[str, Optional[str]], None]] = None,
                 elm_ports: Optional[list] = None,
                 cdl_codes: Optional[list] = None,
                 refresh: Optional[Callable[[], tuple]] = None) -> None:
        super().__init__(parent)
        self._on_connect = on_connect
        # `refresh` re-enumerates (adapters, serial ports, CDL-capable codes)
        # on demand - wired to the dialog's Refresh button and its 3 s timer
        # so hardware plugged in while the dialog is open shows up without a
        # program restart.
        self._refresh_choices = refresh
        self.setWindowTitle("Connect to Vehicle")
        self.setMinimumWidth(440)

        self.combo = QComboBox()

        # Explains an empty adapter list: RP1210 adapters come from installed
        # drivers, not from USB enumeration, so a plugged-in adapter with no
        # (or an incomplete) driver simply does not exist as far as the list
        # is concerned. Created before _fill(), which updates it.
        self.hint_label = QLabel()
        self.hint_label.setWordWrap(True)
        self.hint_label.setStyleSheet("color: #7a6a00;")
        self.hint_label.hide()

        # Fill the interface list (adapters, serial ports, sim/replay) and
        # preselect the last-used source when it is still present.
        self._fill(adapters, elm_ports, cdl_codes)
        if last_source is not None:
            for i in range(self.combo.count()):
                kind, arg = self.combo.itemData(i)
                if (kind == "rp1210" and arg == last_source) or \
                        (kind == "rp1210_cdl" and last_source == f"cdl:{arg}") or \
                        (kind == "elm" and last_source == f"elm:{arg}") or \
                        (kind == "sim" and last_source == "sim"):
                    self.combo.setCurrentIndex(i)
                    break

        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color: #c0392b;")
        self.error_label.hide()

        form = QFormLayout()
        form.addRow("Interface:", self.combo)
        form.addRow("", self.hint_label)
        form.addRow("", self.error_label)

        # Refresh button + slow auto-refresh: the lists were built at dialog
        # open, so an adapter plugged in afterwards (USB enumerate, driver
        # finishing install) never appeared until a full program restart.
        self.refresh_btn = QPushButton("Refresh list")
        self.refresh_btn.clicked.connect(self._refresh_lists)
        self._rtimer = QTimer(self)
        self._rtimer.timeout.connect(self._refresh_lists)
        self._rtimer.start(3000)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Connect")
        buttons.accepted.connect(self._connect_clicked)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        refresh_row = QHBoxLayout()
        refresh_row.addWidget(self.refresh_btn)
        refresh_row.addStretch(1)
        layout.addLayout(refresh_row)
        layout.addWidget(buttons)

    def _fill(self, adapters, elm_ports, cdl_codes,
              keep: Optional[tuple] = None) -> None:
        """(Re)build the interface list. `keep` preserves the user's current
        selection across a refresh when that choice still exists."""
        if keep is None:
            keep = self.combo.currentData()
        self.combo.blockSignals(True)
        self.combo.clear()
        # Installed RP1210 adapters first, then simulator / replay fallbacks.
        # Adapters whose driver only ships a 32-bit DLL are still listed and
        # selectable - they are driven via the out-of-process 32-bit bridge.
        for a in adapters:
            label = a.name + ("  (32-bit driver)" if a.bridge_dll and not a.dll_path else "")
            self.combo.addItem(label, ("rp1210", a.code))
            # CAT-family adapters also offer the Cat Data Link: the machine
            # controllers (implement/hydraulics/payload - and the engine on
            # CDL-only machines) never appear on J1939. On a one-client-at-a-
            # time adapter (the CA3) this is an either/or with J1939, which
            # is exactly how a single-data-link service tool presents it.
            if a.code in (cdl_codes or []):
                self.combo.addItem(
                    f"{a.name} \u2014 Cat Data Link (machine controllers)",
                    ("rp1210_cdl", a.code))
        # Serial OBD adapters (ELM327 family): listed from the ports Windows
        # reports, so a plugged-in vLinker/OBDLink/clone appears here without
        # any driver setup. Choosing one switches the app to OBD-II mode.
        for port, label in (elm_ports or []):
            self.combo.addItem(f"ELM327 \u2014 {label}", ("elm", port))
        self.combo.addItem("Simulator (Demo, no hardware)", ("sim", None))
        if keep is not None:
            for i in range(self.combo.count()):
                if self.combo.itemData(i) == keep:
                    self.combo.setCurrentIndex(i)
                    break
        self.combo.blockSignals(False)
        self._update_adapter_hint(adapters)

    def _update_adapter_hint(self, adapters) -> None:
        """Say WHY the RP1210 list is empty (installed-driver registry)."""
        if adapters:
            self.hint_label.hide()
            return
        try:
            from rp1210 import adapter_registry_report
            regs = adapter_registry_report()
        except Exception:                      # noqa: BLE001 - hint only
            regs = []
        if not regs:
            self.hint_label.setText(
                "No RP1210 adapter is registered on this PC. Adapters are "
                "found from installed drivers, not by plugging them in - "
                "install the adapter vendor's RP1210 driver (for a John "
                "Deere USB-Link 3, install the Nexiq USB-Link 3 driver).")
        else:
            names = ", ".join(
                "%s (%s)" % (r["code"], r["name"])
                for r in regs if not r["usable"])
            if names:
                self.hint_label.setText(
                    "RP1210 registration found but the driver DLL is "
                    "missing: %s. Reinstall that adapter driver." % names)
            else:
                self.hint_label.setText(
                    "RP1210 driver(s) registered, but no usable adapter was "
                    "reported. Open Help > Error logs for details.")
        self.hint_label.show()

    def _refresh_lists(self) -> None:
        """Re-enumerate adapters and serial ports; keep the selection."""
        if self._refresh_choices is None:
            return
        try:
            adapters, elm_ports, cdl_codes = self._refresh_choices()
        except Exception:                  # noqa: BLE001 - keep what we have
            return
        self._fill(adapters, elm_ports, cdl_codes)

    def _selected(self):
        return self.combo.currentData()

    def _connect_clicked(self) -> None:
        kind, arg = self._selected()
        ok = False
        try:
            if self._on_connect is not None:
                ok = bool(self._on_connect(kind, arg))
        except Exception as e:                # noqa: BLE001
            self._show_error(f"No connection: {e}")
        if ok:
            self.accept()

    def _show_error(self, text: str) -> None:
        self.error_label.setText(text)
        self.error_label.show()


class _LogOptionCard(QFrame):
    """One half of the Logging chooser; clicking anywhere picks the option."""

    def __init__(self, radio, parent=None) -> None:
        super().__init__(parent)
        self._radio = radio
        self.setObjectName("logOption")
        self.setFrameShape(QFrame.NoFrame)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event) -> None:              # noqa: N802
        self._radio.setChecked(True)
        super().mousePressEvent(event)


class LoggingDialog(QDialog):
    """Tools > Logging: choose a user-parameter CSV log or a full bus log."""

    def __init__(self, parent, folder: str, obd_mode: bool = False) -> None:
        super().__init__(parent)
        self.setWindowTitle("Logging")
        self.setMinimumSize(820, 360)
        self.resize(820, 380)

        intro = QLabel("Choose what this logging session records.")
        intro.setStyleSheet("color: #9a9a9a;")

        self.radio_csv = QRadioButton("User selectable log")
        self.radio_raw = QRadioButton("Full spectrum log")
        group = QButtonGroup(self)
        group.setExclusive(True)
        group.addButton(self.radio_csv)
        group.addButton(self.radio_raw)
        self.radio_raw.setChecked(True)          # full spectrum is the default
        for radio in (self.radio_csv, self.radio_raw):
            font = radio.font()
            font.setBold(True)
            font.setPointSizeF(font.pointSizeF() + 1 if font.pointSizeF() > 0
                               else font.pointSizeF())
            radio.setFont(font)

        csv_desc = QLabel(
            "Records user-selected parameters that are available, exports the "
            "log into a CSV table that is human readable.")
        for desc in (csv_desc,):
            desc.setWordWrap(True)
            desc.setStyleSheet("color: #9a9a9a;")

        self.card_csv = _LogOptionCard(self.radio_csv)
        lay_csv = QVBoxLayout(self.card_csv)
        lay_csv.setContentsMargins(12, 12, 12, 12)
        lay_csv.setSpacing(8)
        lay_csv.addWidget(self.radio_csv)
        lay_csv.addWidget(csv_desc)
        lay_csv.addStretch(1)

        raw_text = (
            "Full spectrum log that will save the raw bus data. This allows "
            "you to play back the log in real time as if you're connected to "
            "the truck live, allowing you to view live data, interact with "
            "graphs, etc.")
        if obd_mode:
            raw_text += ("  In OBD-II mode the file is raw CAN for analysis "
                         "and cannot be replayed in the app.")
        raw_desc = QLabel(raw_text)
        raw_desc.setWordWrap(True)
        raw_desc.setStyleSheet("color: #9a9a9a;")

        self.folder_edit = QLineEdit(folder)
        self.folder_edit.setPlaceholderText("Default log folder")
        browse_btn = QPushButton("Browse\u2026")
        browse_btn.clicked.connect(self._browse)
        folder_label = QLabel("Log folder:")
        folder_hint = QLabel(
            "Also becomes the default log folder; logs are written to its "
            "'captures' / 'logs' subfolders.")
        folder_hint.setWordWrap(True)
        folder_hint.setStyleSheet("color: #777f8c;")
        folder_row = QHBoxLayout()
        folder_row.setSpacing(6)
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(browse_btn)

        self.card_raw = _LogOptionCard(self.radio_raw)
        lay_raw = QVBoxLayout(self.card_raw)
        lay_raw.setContentsMargins(12, 12, 12, 12)
        lay_raw.setSpacing(8)
        lay_raw.addWidget(self.radio_raw)
        lay_raw.addWidget(raw_desc)
        lay_raw.addStretch(1)

        halves = QHBoxLayout()
        halves.setSpacing(10)
        halves.addWidget(self.card_raw, 1)       # full spectrum on the left
        halves.addWidget(self.card_csv, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Start logging")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)
        lay.addWidget(intro)
        lay.addLayout(halves, 1)
        lay.addWidget(folder_label)
        lay.addLayout(folder_row)
        lay.addWidget(folder_hint)
        lay.addWidget(buttons)

        self.radio_csv.toggled.connect(self._paint_cards)
        self.radio_raw.toggled.connect(self._paint_cards)
        self._paint_cards()

    def _paint_cards(self) -> None:
        for card, radio in ((self.card_csv, self.radio_csv),
                            (self.card_raw, self.radio_raw)):
            colour = "#2d5a8a" if radio.isChecked() else "#3a3a3a"
            card.setStyleSheet(
                "QFrame#logOption { background-color: #262626;"
                " border: 1px solid %s; border-radius: 6px; }" % colour)

    def _browse(self) -> None:
        start = self.folder_edit.text().strip() or _log_root()
        path = QFileDialog.getExistingDirectory(self, "Choose log folder",
                                                start)
        if path:
            self.folder_edit.setText(path)
            set_log_dir(path)      # whatever they select becomes the default

    def selected_kind(self) -> str:
        return "raw" if self.radio_raw.isChecked() else "csv"

    def folder(self) -> str:
        return self.folder_edit.text().strip()


class ParameterSelectDialog(QDialog):
    """Pick the live-data parameters to record to a CSV log.

    Same shape as the Graphing window's parameter picker: only the rows the
    truck is actually broadcasting, one checkable row per (module, parameter),
    with its CURRENT value and unit beside it so it is obvious the row is
    live and recordable. The value column keeps updating while the dialog is
    open (the session timer keeps running behind the modal dialog), and a
    ticked parameter that briefly stops broadcasting stays in the table as
    "(no data)" rather than silently dropping out of the selection.

    ``rows_provider`` returns ``[(source_addr, parameter_name, module_label,
    value, unit), ...]``; it is polled every 250 ms.
    """

    def __init__(self, parent, rows_provider) -> None:
        super().__init__(parent)
        self.setWindowTitle("Select Parameters to Log")
        self.resize(700, 520)
        self._rows_provider = rows_provider
        self._checked: set[tuple[int, str]] = set()
        self._labels: dict[tuple[int, str], str] = {}
        self._table_keys: Optional[list[tuple[int, str]]] = None

        hint = QLabel("Readings update live. Tick the parameters to record.")
        hint.setStyleSheet("color: #9a9a9a;")

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Parameter", "Value", "Unit"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 480)
        self.table.setColumnWidth(1, 90)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setAlternatingRowColors(True)
        self.table.itemChanged.connect(self._on_item_changed)

        all_btn = QPushButton("Select All")
        none_btn = QPushButton("Select None")
        all_btn.clicked.connect(lambda: self._set_all(Qt.CheckState.Checked))
        none_btn.clicked.connect(lambda: self._set_all(Qt.CheckState.Unchecked))
        row = QHBoxLayout()
        row.addWidget(all_btn)
        row.addWidget(none_btn)
        row.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Start Logging")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.addWidget(hint)
        lay.addWidget(self.table, 1)
        lay.addLayout(row)
        lay.addWidget(buttons)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(250)
        self._refresh()

    def _refresh(self) -> None:
        try:
            rows = list(self._rows_provider() or [])
        except Exception:                      # noqa: BLE001 - picker must open
            rows = []
        display = rows
        present = {(row[0], row[1]) for row in display}
        for addr, name in self._checked:
            if (addr, name) not in present:
                display.append((addr, name,
                                self._labels.get((addr, name), name),
                                "\u2014", ""))
        for addr, name, label, _value, _unit in display:
            self._labels[(addr, name)] = label
        keys = [(row[0], row[1]) for row in display]

        if keys == self._table_keys and self.table.rowCount() == len(display):
            self.table.blockSignals(True)
            for r, (addr, name, label, value, unit) in enumerate(display):
                self._set_cell(r, 0, "%s  \u2014  %s" % (label, name))
                self._set_cell(r, 1, str(value))
                self._set_cell(r, 2, str(unit))
            self.table.blockSignals(False)
            return

        bar = self.table.verticalScrollBar()
        scroll = bar.value()
        self.table.blockSignals(True)
        self.table.setRowCount(len(display))
        for r, (addr, name, label, value, unit) in enumerate(display):
            key = (addr, name)
            item = QTableWidgetItem("%s  \u2014  %s" % (label, name))
            item.setData(Qt.UserRole, key)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if key in self._checked
                               else Qt.CheckState.Unchecked)
            self.table.setItem(r, 0, item)
            self.table.setItem(r, 1, QTableWidgetItem(str(value)))
            self.table.setItem(r, 2, QTableWidgetItem(str(unit)))
        self.table.blockSignals(False)
        self._table_keys = keys
        bar.setValue(min(scroll, bar.maximum()))

    def _set_cell(self, r: int, c: int, text: str) -> None:
        item = self.table.item(r, c)
        if item is None:
            self.table.setItem(r, c, QTableWidgetItem(text))
        elif item.text() != text:
            item.setText(text)

    def _on_item_changed(self, item) -> None:
        if item is None or item.column() != 0:
            return
        key = item.data(Qt.UserRole)
        if key is None:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._checked.add(key)
        else:
            self._checked.discard(key)

    def _set_all(self, state) -> None:
        for r in range(self.table.rowCount()):
            item = self.table.item(r, 0)
            if item is not None:
                item.setCheckState(state)

    def selected(self) -> list[tuple[int, str]]:
        out = []
        for r in range(self.table.rowCount()):
            item = self.table.item(r, 0)
            if (item is not None
                    and item.checkState() == Qt.CheckState.Checked):
                key = item.data(Qt.UserRole)
                if key is not None:
                    out.append(key)
        return out

    def closeEvent(self, event) -> None:                    # noqa: N802
        self._timer.stop()
        super().closeEvent(event)


# "Totals & Counters" panel: (display label, candidate live-data names). The
# first matching parameter found on either bus is shown; missing ones render as
# an em-dash. Names come from livedata.py (J1939) and pid1587.py (J1587), so a
# counter resolves whether the truck reports it on CAN or J1708.
TOTALS_ROWS = [
    ("Total Engine Hours",        ("Total Engine Hours",)),
    ("Engine Idle Hours",         ("Total Idle Hours", "Engine Idle Hours")),
    ("PTO Hours",                 ("Total PTO Hours", "PTO Hours")),
    ("Total Vehicle Hours",       ("Total Vehicle Hours",)),
    ("Total Engine Revolutions",  ("Total Engine Revolutions",)),
    ("Odometer (Distance)",       ("Total Vehicle Distance", "Total Distance")),
    ("Trip Distance",             ("Trip Distance",)),
    ("Lifetime Fuel Used",        ("Total Fuel Used",)),
    ("Trip Fuel",                 ("Trip Fuel",)),
    ("DPF Trip Fuel Used",        ("DPF Trip Fuel Used",)),
    ("Active Regen Time",         ("Active Regen Time",)),
    ("Active Regens (trip)",      ("Active Regens (trip)",)),
    ("Passive Regens (trip)",     ("Passive Regens (trip)",)),
    ("Vehicle Weight",            ("Vehicle Weight",)),
]


class TotalsCountersDialog(QDialog):
    """Modeless panel of accumulated/lifetime counters (Tools menu).

    Rows come from ``get_rows()`` as ``[(counter, value, unit, source), ...]``
    already unit-converted. It refreshes once a second so it tracks the live
    link without blocking the GUI.
    """

    def __init__(self, parent, get_rows) -> None:
        super().__init__(parent)
        self.setWindowTitle("Totals & Counters")
        self.setMinimumSize(560, 460)
        self._get_rows = get_rows

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Counter", "Value", "Unit", "Source"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 210)
        self.table.setColumnWidth(1, 110)
        self.table.setColumnWidth(2, 60)

        note = QLabel("Values update live.  \u2014  = the vehicle is not currently "
                      "broadcasting that counter.")
        note.setWordWrap(True)

        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self._populate)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        btns = QHBoxLayout()
        btns.addStretch(1)
        btns.addWidget(refresh)
        btns.addWidget(close)

        lay = QVBoxLayout(self)
        lay.addWidget(self.table)
        lay.addWidget(note)
        lay.addLayout(btns)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._populate)
        self._timer.start(1000)
        self._populate()

    def _populate(self) -> None:
        rows = self._get_rows()
        t = self.table
        t.setRowCount(len(rows))
        for r, (counter, value, unit, source) in enumerate(rows):
            for c, text in enumerate((counter, value, unit, source)):
                t.setItem(r, c, QTableWidgetItem(str(text)))


# Aftertreatment panel: (category, label, candidate live-data names, SAE id).
# The label is the SAE J1939-71 parameter name verbatim, and the SAE id names the
# SPN and the PGN that parameter is defined in, so every row can be checked
# against the standard (or the OEM's own documentation) instead of being taken
# on faith - a technician reading "DPF Outlet Temperature" needs to know it is
# SPN 3246 in PGN 64947 and not something a tool invented.
#
# The first matching candidate name on either bus is shown; missing rows show an
# em-dash. Any other aftertreatment-named parameter is appended under "Other" so
# nothing is hidden. Candidate names come from livedata.py (J1939) and
# pid1587.py (J1587), so they track the decoders; a row whose candidate never
# appears reads em-dash rather than a guessed value.
AFT_ROWS = [
    # --- regeneration state (DPFC1, PGN 64892) ----------------------------- #
    ("Regen", "DPF Active Regeneration Status", ("Active Regeneration",),
     "SPN 3700 / PGN 64892"),
    ("Regen", "DPF Active Regeneration Inhibited Status",
     ("Regeneration Inhibited",), "SPN 3702 / PGN 64892"),
    ("Regen", "DPF Active Regeneration Inhibited Reason",
     ("Regen Inhibit Reason",), "SPN 3703-3717 / PGN 64892"),
    ("Regen", "DPF Status", ("DPF Status",), "SPN 3701 / PGN 64892"),
    ("Regen", "DPF Lamp Command", ("DPF Regen Lamp Command",),
     "SPN 3697 / PGN 64892"),
    # --- aftertreatment gas temperatures ----------------------------------- #
    ("Temperatures", "Aftertreatment 1 DOC Intake Temperature",
     ("DOC Inlet Temp",), "SPN 4765 / PGN 64800"),
    ("Temperatures", "Aftertreatment 1 DOC Outlet Temperature",
     ("DOC Outlet Temp",), "SPN 4766 / PGN 64800"),
    ("Temperatures", "Aftertreatment 1 DPF Intake Temperature",
     ("DPF Intake Gas Temperature",), "SPN 3242 / PGN 64948"),
    ("Temperatures", "Aftertreatment 1 DPF Outlet Temperature",
     ("DPF Outlet Gas Temperature",), "SPN 3246 / PGN 64947"),
    ("Temperatures", "Aftertreatment 1 SCR Catalyst Intake Temperature",
     ("SCR Intake Gas Temperature",), "SPN 4360 / PGN 64830"),
    ("Temperatures", "Aftertreatment 1 SCR Catalyst Outlet Temperature",
     ("SCR Outlet Gas Temperature",), "SPN 4363 / PGN 64830"),
    ("Temperatures", "Engine Coolant Temperature",
     ("Engine Coolant Temperature", "Engine Coolant Temp"),
     "SPN 110 / PGN 65262"),
    ("Temperatures", "Aftertreatment 1 HC Doser Intake Fuel Temperature",
     ("HC Doser Intake Temp",), "SPN 5456 / PGN 64869"),
    # --- aftertreatment pressures ------------------------------------------ #
    ("Pressures", "Aftertreatment 1 DPF Differential Pressure",
     ("DPF Differential Pressure",), "SPN 3251 / PGN 64946"),
    ("Pressures", "Aftertreatment 1 DPF Intake Pressure",
     ("DPF Intake Pressure", "DPF Inlet Pressure",
      "Particulate Trap Inlet Pressure"), "SPN 3609 / PGN 64908"),
    ("Pressures", "Aftertreatment 1 DPF Outlet Pressure",
     ("DPF Outlet Pressure",), "SPN 3610 / PGN 64908"),
    ("Pressures", "Aftertreatment 1 Fuel Pressure 1",
     ("DPF Dosing Fuel Pressure",), "SPN 3480 / PGN 64929"),
    ("Pressures", "Aftertreatment 1 Fuel Pressure 2",
     ("AFT Fuel Pressure 2",), "SPN 4077 / PGN 64869"),
    ("EGR", "EGR #1 Valve Position",
     ("Percent Exhaust Gas Recirculation Valve #1 Position",
      "Percent Exhaust Gas Recirculation Valve Position"), "SPN 27"),
    # --- SCR gas sensors: pre-SCR (AT1IG1) and post-SCR (AT1OG1) ---------- #
    ("NOx", "Aftertreatment 1 Intake NOx", ("Aftertreatment 1 Intake NOx",),
     "SPN 3216 / PGN 61454"),
    ("NOx", "Aftertreatment 1 Intake O2", ("Aftertreatment 1 Intake O2",),
     "SPN 3217 / PGN 61454"),
    ("NOx", "Aftertreatment 1 Outlet NOx", ("Aftertreatment 1 Outlet NOx",),
     "SPN 3226 / PGN 61455"),
    ("NOx", "Aftertreatment 1 Outlet O2", ("Aftertreatment 1 Outlet O2",),
     "SPN 3227 / PGN 61455"),
    # --- DEF --------------------------------------------------------------- #
    ("DEF", "Aftertreatment 1 DEF Tank 1 Level", ("DEF Tank Level",),
     "SPN 1761 / PGN 65110"),
    ("DEF", "Aftertreatment 1 DEF Tank 1 Temperature", ("DEF Temperature",),
     "SPN 3031 / PGN 65110"),
    ("DEF", "Aftertreatment 1 DEF Concentration", ("DEF Concentration",),
     "SPN 3516 / PGN 64923"),
    ("DEF", "Aftertreatment 1 DEF Conductivity", ("DEF Conductivity",),
     "SPN 3518 / PGN 64923"),
    ("DEF", "Aftertreatment 1 DEF Doser Absolute Pressure",
     ("DEF Injector Pressure",), "SPN 4334"),
    # --- load / counters --------------------------------------------------- #
    ("Load / Counts", "DPF Soot Load Percent", ("DPF Soot Load",),
     "SPN 3719 / PGN 64891"),
    ("Load / Counts", "DPF Ash Load Percent", ("DPF Ash Load",),
     "SPN 3720 / PGN 64891"),
    ("Load / Counts", "Aftertreatment 1 Trip Active Regeneration Time",
     ("Active Regen Time",), "PGN 64889"),
]

# Row label used for the SPN 3251 differential pressure (the derived
# intake-minus-outlet fallback below shares it).
AFT_DPF_DP_LABEL = "Aftertreatment 1 DPF Differential Pressure"

_AFT_KEYWORDS = ("dpf", "doc", "scr", "regen", "aftertreatment", "exhaust gas",
                 "particulate", "urea", "dosing", "soot", "ash", "nox",
                 "ammonia", "doser", "trap", "def ")


def _is_aftertreatment_name(name: str) -> bool:
    n = name.strip().lower()
    return any(k in n for k in _AFT_KEYWORDS)


class AftertreatmentDialog(QDialog):
    """Modeless aftertreatment panel (Tools menu).

    Rows come from ``get_rows()`` as
    ``[(category, label, value, unit, source, sae_id)]`` already unit-converted;
    refreshes once a second. ``sae_id`` names the SAE SPN/PGN the parameter is
    defined in (blank for rows with no standard parameter behind them), so a
    short row is padded rather than breaking the table.
    """

    def __init__(self, parent, get_rows, title="Aftertreatment") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(900, 560)
        self._get_rows = get_rows

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Category", "Parameter (SAE J1939 name)", "Value", "Unit",
             "Source", "SAE SPN / PGN"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 110)
        self.table.setColumnWidth(1, 300)
        self.table.setColumnWidth(2, 100)
        self.table.setColumnWidth(3, 60)
        self.table.setColumnWidth(4, 200)

        note = QLabel("Aftertreatment parameters from both J1939 and J1708, "
                      "named as SAE J1939-71 defines them; the last column "
                      "gives the SPN and PGN each row comes from. Values "
                      "update live.  \u2014  = not currently broadcast.")
        note.setWordWrap(True)

        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self._populate)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        btns = QHBoxLayout()
        btns.addStretch(1)
        btns.addWidget(refresh)
        btns.addWidget(close)

        lay = QVBoxLayout(self)
        lay.addWidget(self.table)
        lay.addWidget(note)
        lay.addLayout(btns)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._populate)
        self._timer.start(1000)
        self._populate()

    NCOLS = 6

    def _populate(self) -> None:
        rows = self._get_rows()
        t = self.table
        t.setRowCount(len(rows))
        for r, row in enumerate(rows):
            # ABS rows (and "Other" aftertreatment rows) carry no SAE id.
            cells = list(row) + [""] * (self.NCOLS - len(row))
            for c, text in enumerate(cells[:self.NCOLS]):
                t.setItem(r, c, QTableWidgetItem(str(text)))



class OnboardStatusStrip(QFrame):
    """Small status strip for the On-board window.

    Same look as the main window's activity line: the status bar's own colours
    (#2b2b2b on #9a9a9a), no border, one line of state over a count. Two lines
    rather than one because "what is happening" and "what do we have" are
    different facts and a technician reads them differently.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.NoFrame)
        self.setStyleSheet(
            "QFrame { background-color: #2b2b2b; }"
            "QLabel { color: #9a9a9a; background: transparent; }")
        self.state = QLabel("Polling...")
        self.count = QLabel("(0 tests detected)")
        self.presence = QLabel("")
        bold = self.state.font()
        bold.setBold(True)
        self.state.setFont(bold)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 2, 8, 2)
        lay.setSpacing(0)
        lay.addWidget(self.state)
        lay.addWidget(self.count)
        lay.addWidget(self.presence)
        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Fixed)

    def show_state(self, state: str, count_text: str,
                   presence_text: str = "") -> None:
        self.state.setText(state)
        self.count.setText(count_text)
        # The presence line stays empty when the build withholds it, so the
        # strip reads the same there as before the layer existed.
        self.presence.setText(presence_text or "")
        self.presence.setVisible(bool(presence_text))


class PropRunWorker(QThread):
    """Replays a recorded test sequence off the GUI thread."""

    event = Signal(str)          # one run event, already formatted
    finished_run = Signal(object)   # the begun GuardedRun, or the Exception

    def __init__(self, key: str, send, collect, live: dict, fmt=None,
                 parent=None) -> None:
        super().__init__(parent)
        self._key = key
        self._send = send
        self._collect = collect
        self._live = live
        self._fmt = fmt or (lambda kind, detail: "%s - %s" % (kind, detail))

    def run(self) -> None:       # noqa: D401 - QThread entry point
        try:
            run = run_recorded(
                self._key, self._send, self._collect, live=self._live,
                on_event=lambda kind, detail: self.event.emit(
                    self._fmt(kind, detail)))
            self.finished_run.emit(run)
        except Exception as exc:                       # noqa: BLE001
            self.finished_run.emit(exc)


class Dm7RunWorker(QThread):
    """Sends one DM7 commanded test and reports what the engine answered.

    The private experimental build sends the row's exact template (its own
    reserved bytes, nothing re-derived) even when the row has no capture yet
    and the engine's DM10 list does not mention it - so the private build can
    send it and watch the answer. The public build never constructs this
    worker (the run layer is withheld).
    """

    finished_run = Signal(object)   # a matched Result, or the Exception

    def __init__(self, key: str, send, collect, live: dict, supported=None,
                 parent=None) -> None:
        super().__init__(parent)
        self._key = key
        self._send = send
        self._collect = collect
        self._live = live
        self._supported = supported

    def run(self) -> None:       # noqa: D401 - QThread entry point
        try:
            self.finished_run.emit(run_test(
                self._key, self._send, self._collect, live=self._live,
                supported=self._supported, allow_unverified=True,
                allow_unlisted=True))
        except Exception as exc:                       # noqa: BLE001
            self.finished_run.emit(exc)


class UdsRunWorker(QThread):
    """Runs one UDS routine test (Detroit, etc.) off the GUI thread."""

    finished_run = Signal(object)   # a Result, or the Exception

    def __init__(self, key: str, send, collect, live: dict, parent=None) -> None:
        super().__init__(parent)
        self._key = key
        self._send = send
        self._collect = collect
        self._live = live

    def run(self) -> None:       # noqa: D401 - QThread entry point
        try:
            self.finished_run.emit(run_uds_routine(
                self._key, self._send, self._collect))
        except Exception as exc:                       # noqa: BLE001
            self.finished_run.emit(exc)


class CdlCutoutWorker(QThread):
    """Runs Cat's cylinder cut-out on the Cat Data Link, off the GUI thread.

    Private experimental build: the exchange is the family's own program
    (parameter 0xF416 auto sequence). Read framing is wire-proven; the
    start-command framing is experimental, so the worst case is the
    controller ignoring the command - reported as "no answer". The CDL poll
    is paused while this runs so the worker owns the bus conversation.
    """

    finished_run = Signal(object)   # a Result, or the Exception

    def __init__(self, key: str, cdl, parent=None) -> None:
        super().__init__(parent)
        self._key = key
        self._cdl = cdl
        self._mid = None
        self._replies: list = []       # watcher-fed queue (GIL-safe appends)

    def _watch(self, msg) -> None:
        self._replies.append(msg)

    def _engine_mid(self):
        """The engine's MID on the Cat Data Link (the same module test the
        CDL poll uses), or None when no engine is talking."""
        from modules.cdl import TOOL_MID
        from lookup.oem_cat_cdl import CAT_CDL_MID, ENGINE_MID_NAMES
        for mid in self._cdl.modules:
            if mid != TOOL_MID and CAT_CDL_MID.get(mid) in ENGINE_MID_NAMES:
                return mid
        return None

    def _read_pid(self, pid: int, timeout_s: float):
        """Send one parameter read and return the reply's VALUE bytes."""
        from modules.cdl import TOOL_MID, build_pid_request
        self._replies.clear()
        if not self._cdl.transmit(build_pid_request(self._mid, pid)):
            return None
        hi = (pid >> 8) & 0xFF
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            for msg in list(self._replies):
                if msg.mid != self._mid or msg.dest != TOOL_MID:
                    continue
                if pid <= 0xFF:
                    if msg.iid == pid:
                        return bytes(msg.data)
                elif msg.iid == hi and msg.data and msg.data[0] == (pid & 0xFF):
                    return bytes(msg.data[1:])
            time.sleep(0.05)
        return None

    def _write_pid(self, pid: int, payload: bytes, timeout_s: float):
        """Send one parameter write and return the first reply's data bytes."""
        from modules.cdl import TOOL_MID
        from modules.onboard_test import cat_cdl_write_frame
        self._replies.clear()
        if not self._cdl.transmit(cat_cdl_write_frame(self._mid, pid, payload)):
            return None
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            for msg in list(self._replies):
                if (msg.mid == self._mid and msg.dest == TOOL_MID):
                    return bytes(msg.data)
            time.sleep(0.05)
        return None

    def run(self) -> None:       # noqa: D401 - QThread entry point
        try:
            self._mid = self._engine_mid()
            if self._mid is None:
                raise ValueError("no Cat engine is talking on the Cat Data "
                                 "Link")
            self._cdl.add_watcher(self._watch)
            try:
                self.finished_run.emit(run_cdl_cutout(
                    self._key, self._read_pid, self._write_pid))
            finally:
                self._cdl.remove_watcher(self._watch)
        except Exception as exc:                       # noqa: BLE001
            self.finished_run.emit(exc)


class OnboardTestsDialog(QDialog):
    """What the controllers report they support, and what this app can run.

    Opening it asks each controller which commanded tests it supports (DM10,
    PGN 0xFED2) and the table fills in as the answers arrive; tests this app
    can actually run appear at the top, marked as ours, with the run box
    underneath. The controller always has the final say on whether a test
    runs, and the run log says what the engine actually answered.
    """

    def __init__(self, parent, get_rows, get_status, get_header, on_probe,
                 get_armed=None, get_live=None, send=None, collect=None,
                 prepare=None, release=None, get_presence=None,
                 close_presence=None, start_capture=None,
                 get_supported=None, get_tests=None,
                 get_readings=None, get_cdl=None,
                 pause_cdl=None, resume_cdl=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("On-board tests")
        self.setMinimumSize(900, 640)
        self._get_rows = get_rows
        self._get_status = get_status
        self._get_header = get_header
        self._on_probe = on_probe
        self._get_armed = get_armed
        self._get_live = get_live
        self._send = send
        self._collect = collect
        self._prepare = prepare
        self._release = release
        self._start_capture = start_capture
        self._get_supported = get_supported
        self._get_tests = get_tests
        self._get_readings = get_readings
        # Cat Data Link hooks (wire == "cat-cdl"): the live CdlSession to run
        # the exchange on, and the poll pause/resume around a run so the
        # test owns the bus conversation.
        self._get_cdl = get_cdl
        self._pause_cdl = pause_cdl
        self._resume_cdl = resume_cdl
        self._selected_name = ""    # the test picked in the table
        self._get_presence = get_presence
        self._close_presence = close_presence
        self._run = None            # the begun GuardedRun while a test runs
        self._worker = None         # PropRunWorker during the exchange
        self._armed_key = None
        self._armed_ready = False
        self._saw_active = False
        self._ev_lines = 0

        # Header: what the controller says it supports, and which engine we
        # think it is. The count is what the controller REPORTED (its DM10
        # list), never our catalogue - the two are different facts and the
        # note below keeps them apart. "Reported" is the hedge: it is the
        # controller's claim, not a verified capability.
        self.lbl_tests = QLabel("Tests for this engine: -")
        self.lbl_make = QLabel("Engine make: -")
        self.lbl_model = QLabel("Engine model: -")
        self.lbl_family = QLabel("Family: -")
        for lbl in (self.lbl_tests, self.lbl_make, self.lbl_model,
                    self.lbl_family):
            f = lbl.font()
            f.setBold(True)
            lbl.setFont(f)
        header = QHBoxLayout()
        header.addWidget(self.lbl_tests)
        header.addSpacing(18)
        header.addWidget(self.lbl_make)
        header.addSpacing(18)
        header.addWidget(self.lbl_model)
        header.addSpacing(18)
        header.addWidget(self.lbl_family)
        header.addStretch(1)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            ["Module / component", "Test id", "Test the controller reports",
             "From"])
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 250)
        self.table.setColumnWidth(1, 70)
        self.table.setColumnWidth(2, 380)

        _note_text = (
            "The engine's standard test list is asked for where its family "
            "uses one. The table lists every named test this app's engine "
            "table carries; 'our table' means the engine did not report that "
            "id, 'DM10' means it did.")
        if get_armed is not None:
            _note_text += (" Tests this app itself can run appear in the box "
                           "below, which starts them.")
        note = QLabel(_note_text)
        note.setWordWrap(True)

        self.strip = OnboardStatusStrip()

        # --- prepared tests: replay of a recorded sequence -------------------
        # Appears only when a test is prepared for THIS engine (a recorded sequence
        # on file, or a verified row on the standard channel). The pre-flight
        # must pass before Start enables, and the run is monitored until the
        # controller finishes or the time cap expires. No cancel bytes exist on
        # this channel: to stop a test, use the vehicle's own conditions - the
        # controller aborts on them, exactly as the field captures show.
        self.armed_box = QGroupBox("Tests this app can run")
        self.lbl_armed = QLabel("No test can run on this engine yet.")
        self.lbl_armed.setWordWrap(True)
        self.btn_start = QPushButton("Start")
        self.btn_stop = QPushButton("Stop")
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(False)
        self.btn_start.clicked.connect(self._start_armed)
        self.btn_stop.clicked.connect(lambda: self._stop_run("aborted"))
        self.events = QPlainTextEdit()
        self.events.setReadOnly(True)
        self.events.setMaximumHeight(120)
        self.events.setPlaceholderText("What happens during a run appears here.")
        armed_row = QHBoxLayout()
        armed_row.addWidget(self.lbl_armed, 1)
        armed_row.addWidget(self.btn_start)
        armed_row.addWidget(self.btn_stop)
        inside = QVBoxLayout(self.armed_box)
        inside.addLayout(armed_row)
        inside.addWidget(self.events)
        if get_armed is None:
            # Listing-only build: the run controls are withheld, so the box
            # is not part of the window at all.
            self.armed_box.hide()

        # The SELECTED test, live: picking a row in the table shows that test
        # here - its name and identifier up top, its measured readings below,
        # refreshing while it runs (a regen shows the full aftertreatment set,
        # exactly what the Aftertreatment window carries).
        self.readings_box = QGroupBox("Test readings")
        self.lbl_selected = QLabel("Select a test in the table to watch it.")
        self.lbl_selected.setWordWrap(True)
        self.readings = QTableWidget(0, 2)
        self.readings.setHorizontalHeaderLabels(["Reading", "Value"])
        self.readings.verticalHeader().setVisible(False)
        self.readings.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.readings.setSelectionMode(QAbstractItemView.NoSelection)
        self.readings.horizontalHeader().setStretchLastSection(True)
        self.readings.setMaximumHeight(150)
        _rb = QVBoxLayout(self.readings_box)
        _rb.addWidget(self.lbl_selected)
        _rb.addWidget(self.readings, 1)
        self.table.itemSelectionChanged.connect(self._test_selected)

        ask = QPushButton("Ask again")
        ask.clicked.connect(self._probe)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        bottom = QHBoxLayout()
        bottom.addWidget(self.strip, 1)      # bottom LEFT, like the main window
        bottom.addWidget(ask)
        bottom.addWidget(close)

        lay = QVBoxLayout(self)
        lay.addLayout(header)
        lay.addWidget(self.table, 1)
        lay.addWidget(self.readings_box)
        lay.addWidget(self.armed_box)
        lay.addWidget(note)
        lay.addLayout(bottom)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._populate)
        self._timer.start(500)
        self._probe()          # probe on OPEN - never in the background

    # --- armed-test run flow -----------------------------------------------
    @staticmethod
    def _plain_event(kind: str, detail: str) -> str:
        """One run event in workshop wording, not protocol wording."""
        if kind == "begin":
            return "Started - the engine has the final say."
        if kind == "link open":
            return "The engine acknowledged the service request."
        if kind == "commanded":
            return ("The engine accepted the command. Watching the measured "
                    "values...")
        if kind == "no reply":
            # The runner's detail is already a workshop sentence.
            return ((detail + ".").capitalize() if detail
                    else "The engine did not answer.")
        if kind == "feedback lost":
            return "A measured value this run watches stopped reporting."
        if kind == "stop":
            plain = {"aborted": "stopped", "finished": "finished",
                     "expired": "reached its time cap",
                     "window closed": "the window was closed"}
            return "Stopped - %s." % plain.get(detail, detail)
        if detail:
            return "%s - %s" % (kind, detail)
        return kind

    def _armed_event(self, text: str) -> None:
        """Append one line to the run log (bounded)."""
        self.events.appendPlainText(text)
        self._ev_lines += 1
        if self._ev_lines > 400:
            self.events.setPlainText("\n".join(
                self.events.toPlainText().splitlines()[-300:]))
            self._ev_lines = 300

    def _start_armed(self) -> None:
        """Confirm, then send the prepared test (DM7 command or recorded sequence)."""
        if self._get_armed is None:
            return                  # listing-only build: nothing can start
        key = self._armed_key
        if not key or self._send is None or self._collect is None:
            return
        name = next((a[1] for a in (self._get_armed() or []) if a[0] == key),
                    key)
        answer = QMessageBox.question(
            self,
            "Start the test",
            "Start '%s' now?\n\n"
            "The engine has the final say - if its conditions are not met, "
            "nothing runs. To end a running test, use the vehicle's own "
            "controls (brake, clutch, PTO): there is no stop command on this "
            "channel." % name,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        import onboard_test as _b
        row = next((r for r in _b.all_tests() if r.key == key), None)
        wire = getattr(row, "wire", "") if row is not None else ""
        dm7 = bool(row is not None and wire == "dm7" and row.tid is not None)
        uds = bool(row is not None and wire == "uds"
                   and getattr(row, "rid", None) is not None)
        cdl = bool(row is not None and wire == "cat-cdl"
                   and self._get_cdl is not None
                   and self._get_cdl().can_transmit)
        if dm7 or uds or cdl:
            # A DM7/UDS command goes out from this app's own tool address; there is
            # no second client to claim. Still leave a raw capture behind so
            # the attempt is evidence whether it works or not.
            if self._start_capture is not None:
                try:
                    self._start_capture()
                except Exception:                          # noqa: BLE001
                    pass
        elif self._prepare is not None:
            try:
                ok, why = self._prepare(key)
            except Exception as exc:                       # noqa: BLE001
                ok, why = False, str(exc)
            if not ok:
                self._armed_event("Not started: %s." % why)
                return
        self._run = None
        self._saw_active = False
        self._armed_event("Starting '%s'..." % name)
        try:
            live = self._get_live() if self._get_live else {}
        except Exception:                                  # noqa: BLE001
            live = {}
        if dm7:
            supported = None
            if self._get_supported is not None:
                try:
                    supported = self._get_supported()
                except Exception:                          # noqa: BLE001
                    supported = None
            self._worker = Dm7RunWorker(key, self._send, self._collect, live,
                                        supported, self)
            self._worker.finished_run.connect(self._run_finished)
        elif uds:
            self._worker = UdsRunWorker(key, self._send, self._collect, live,
                                        self)
            self._worker.finished_run.connect(self._run_finished)
        elif cdl:
            # The Cat cut-out owns the Cat Data Link for the run: pause the
            # active poll so its read requests cannot interleave with the
            # test's own exchange (resumed when the run finishes).
            if self._pause_cdl is not None:
                self._pause_cdl()
            self._worker = CdlCutoutWorker(key, self._get_cdl(), self)
            self._worker.finished_run.connect(self._run_finished)
        else:
            self._worker = PropRunWorker(key, self._send, self._collect, live,
                                         self._plain_event, self)
            self._worker.event.connect(self._armed_event)
            self._worker.finished_run.connect(self._run_finished)
        self.btn_start.setEnabled(False)
        self._worker.start()

    def _run_finished(self, result) -> None:
        """The exchange ended: running, refused, or failed."""
        self._worker = None
        # A Cat cut-out run paused the CDL poll; resume it (harmless when
        # no run ever paused it).
        if self._resume_cdl is not None:
            self._resume_cdl()
        if self._release is not None:
            try:
                self._release()
            except Exception:                              # noqa: BLE001
                pass
        if isinstance(result, Exception):
            self._armed_event(str(result))
            self._run = None
            return
        if isinstance(result, Result):
            self._dm7_result(result)
            return
        self._run = result        # a begun GuardedRun: monitor until it ends
        self.btn_stop.setEnabled(True)
        self._armed_event("Command sent - watching the measured values.")

    def _dm7_result(self, result) -> None:
        """One DM7 exchange finished: say what the engine answered."""
        for line in result.log:
            try:
                connectlog.write("dm7: " + line)
            except Exception:                              # noqa: BLE001
                pass
        say = {
            "pass": "The engine reports the test passed",
            "fail": "The engine reports the test FAILED",
            "incomplete": "The engine has not finished the test",
            "refused": "The engine refused the test",
            "no answer": "The engine did not answer the test",
        }.get(result.state, "The engine answered")
        if result.detail:
            say += " - " + result.detail
        self._armed_event(say + ".")
        self._run = None
        self.btn_stop.setEnabled(False)
        if self._armed_ready:
            self.btn_start.setEnabled(True)

    def _stop_run(self, reason: str) -> None:
        """Rule 4 from the UI: stop monitoring. Sends nothing."""
        if self._run is not None:
            self._run.stop(reason)
            self._armed_event("Stopped (%s). The engine ends the test on its "
                              "own when the vehicle's conditions change."
                              % reason)
            self._run = None
        self.btn_stop.setEnabled(False)

    def _poll_run(self) -> None:
        """One monitoring tick: rule-3 feedback, completion, expiry."""
        run = self._run
        if run is None:
            return
        try:
            live = self._get_live() if self._get_live else {}
        except Exception:                                  # noqa: BLE001
            live = {}
        before = len(run.events)
        run.monitor(live)
        for kind, detail in run.events[before:]:
            self._armed_event(self._plain_event(kind, detail))
        state = str((live.get("Active Regeneration") or ("", ""))[0])
        if state == "Active":
            self._saw_active = True
        if self._saw_active and state == "Not active":
            self._armed_event("The engine reports the test finished.")
            self._run = run
            self._stop_run("finished")
            return
        if run.expired():
            self._armed_event("The run reached its time cap.")
            self._stop_run("expired")

    def _test_selected(self) -> None:
        """The picked row becomes the test the bottom half shows."""
        r = self.table.currentRow()
        name = ""
        ident = ""
        if r >= 0:
            item = self.table.item(r, 2)
            name = item.text() if item else ""
            item = self.table.item(r, 1)
            ident = item.text() if item else ""
        self._selected_name = name
        if not name:
            self.lbl_selected.setText("Select a test in the table to watch it.")
        else:
            running = " - running" if (self._run is not None or
                                       self._worker is not None) else ""
            self.lbl_selected.setText("Test: %s (id %s)%s"
                                      % (name, ident, running))
        self._refresh_readings()

    def _refresh_readings(self) -> None:
        """Live readings for the picked test, on every poll tick.

        A regen shows the full aftertreatment set (what the Aftertreatment
        window carries); any other test shows the measured channels its row
        names. A test with no provable channel says so instead of guessing.
        """
        t = self.readings
        t.blockSignals(True)
        if not self._selected_name:
            t.setRowCount(0)
            t.blockSignals(False)
            return
        test = None
        if self._get_tests is not None:
            try:
                test = next((x for x in (self._get_tests() or [])
                             if x.name == self._selected_name), None)
            except Exception:                              # noqa: BLE001
                test = None
        out: list = []
        if test is not None and test.kind == "regen" \
                and self._get_readings is not None:
            try:
                out = [(label, ("%s %s" % (value, unit)).strip())
                       for row in (self._get_readings() or [])
                       for _cat, label, value, unit in (tuple(row)[:4],)]
            except Exception:                              # noqa: BLE001
                out = []
        if not out and self._get_live is not None and test is not None:
            try:
                live = self._get_live() or {}
            except Exception:                              # noqa: BLE001
                live = {}
            for channel in test.feedback:
                got = live.get(channel)
                out.append((channel,
                            ("%s %s" % got[:2]).strip() if got else "-"))
        if not out:
            out = [("Reported readings",
                    "none reported for this test")]
        t.setRowCount(len(out))
        for r, (k, v) in enumerate(out):
            t.setItem(r, 0, QTableWidgetItem(str(k)))
            t.setItem(r, 1, QTableWidgetItem(str(v)))
        t.blockSignals(False)

    def _probe(self) -> None:
        """Ask once, right now. The only transmission this window performs."""
        try:
            self._on_probe()
        except Exception:                   # noqa: BLE001 - a failed probe must
            pass                            # not take the window down with it
        self._populate()

    def _report_update_error(self, what: str, exc: Exception) -> None:
        """Say ONCE, in the support log, that a window update raised.

        The timer slot must never take the window down, but swallowing the
        error silently is worse: a TypeError here once froze the whole header
        and flooded the log with one line per poll while the screen looked
        dead. One line per window, with the exception, ends that.
        """
        if getattr(self, "_update_error_logged", False):
            return
        self._update_error_logged = True
        try:
            connectlog.write("on-board window: %s update failed (%s: %s)"
                             % (what, type(exc).__name__, exc))
        except Exception:                   # noqa: BLE001
            pass

    def _populate(self) -> None:
        try:
            rows = self._get_rows()
        except Exception as exc:            # noqa: BLE001
            self._report_update_error("table", exc)
            rows = []
        t = self.table
        t.setRowCount(len(rows))
        t.blockSignals(True)          # rebuild without firing selection changes
        for r, row in enumerate(rows):
            for c, text in enumerate(list(row)[:4]):
                t.setItem(r, c, QTableWidgetItem(str(text)))
        # Keep the selected test selected across the rebuild.
        if self._selected_name:
            for r, row in enumerate(rows):
                if row[2] == self._selected_name:
                    t.selectRow(r)
                    break
        t.blockSignals(False)

        head = {}
        try:
            head = self._get_header() or {}
        except Exception as exc:            # noqa: BLE001
            self._report_update_error("header", exc)
            head = {}
        self.lbl_tests.setText("Tests for this engine: %s"
                               % head.get("tests_text", "-"))
        self.lbl_make.setText("Engine make: %s" % head.get("make_text", "-"))
        self.lbl_model.setText("Engine model: %s"
                               % head.get("model_text", "-"))
        self.lbl_family.setText("Family: %s" % head.get("family_text", "-"))
        presence_text = ""
        try:
            if self._get_presence is not None:
                presence_text = self._get_presence() or ""
        except Exception:                   # noqa: BLE001
            presence_text = ""
        self.strip.show_state(head.get("state_text", "Polling..."),
                              head.get("count_text", "(0 tests detected)"),
                              presence_text)

        # Armed section: what can run for this engine, and how the run is doing.
        try:
            armed = (self._get_armed() or []) if self._get_armed else []
        except Exception:                                  # noqa: BLE001
            armed = []
        if not armed:
            self.lbl_armed.setText("No test can run on this engine yet.")
            self._armed_key, self._armed_ready = None, False
        else:
            # The test picked in the table is the one the run box offers.
            entry = next((a for a in armed
                          if a[1] == self._selected_name), armed[0])
            key, name, blockers = entry
            self._armed_key = key
            self._armed_ready = not blockers
            if blockers:
                self.lbl_armed.setText(
                    "%s - waiting for: %s." % (name, "; ".join(blockers)))
            else:
                self.lbl_armed.setText("%s - ready to run." % name)
        if self._run is None and self._worker is None:
            self.btn_start.setEnabled(bool(self._armed_ready))
        self._refresh_readings()
        self._poll_run()

        try:
            self.setToolTip(self._get_status())
        except Exception:                   # noqa: BLE001
            self.setToolTip("")

    def closeEvent(self, event) -> None:
        """Stop watching and drop everything this window held."""
        self._stop_run("window closed")
        if self._worker is not None:
            self._worker.wait(3000)
            self._worker = None
        if self._release is not None:
            try:
                self._release()
            except Exception:                              # noqa: BLE001
                pass
        if self._close_presence is not None:
            try:
                self._close_presence()
            except Exception:                              # noqa: BLE001
                pass
        super().closeEvent(event)


class LiveGraph(QWidget):
    """Realtime line graph for a single live-data parameter.

    Keeps a rolling buffer of (seconds, value) samples and paints them with a Y
    axis that auto-scales to the buffer's current min/max (plus a small
    margin), so the trace always fits whatever range the parameter reports.

    The X axis is a ROLLING 20-SECOND WINDOW: samples older than 20 seconds
    are discarded and the trace scrolls left, instead of keeping every sample
    since the parameter was selected and squeezing the whole history into the
    pane (which made the trace flatter and flatter as a session ran).
    """

    WINDOW_SECONDS = 20.0
    MAX_SAMPLES = 600           # safety cap for unusually dense sampling
    MARGIN_FRAC = 0.05          # headroom above/below the reported min/max

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._samples: list[tuple[float, float]] = []   # (seconds, value)
        self._param: str = ""
        self._unit: str = ""
        self.setMinimumSize(280, 160)

    def set_parameter(self, name: str, unit: str) -> None:
        """Start graphing `name` from scratch."""
        self._param = name
        self._unit = unit
        self._samples = []
        self.update()

    def set_unit(self, unit: str) -> None:
        """Update just the Y-axis unit label (keeps the buffered samples)."""
        if unit != self._unit:
            self._unit = unit
            self.update()

    def reset(self) -> None:
        self._param = ""
        self._unit = ""
        self._samples = []
        self.update()

    def add_sample(self, t: float, value: float) -> None:
        self._samples.append((t, value))
        # Drop everything older than the rolling window so the trace keeps
        # scrolling at a constant 20-second span.
        cutoff = t - self.WINDOW_SECONDS
        if self._samples and self._samples[0][0] < cutoff:
            self._samples = [s for s in self._samples if s[0] >= cutoff]
        if len(self._samples) > self.MAX_SAMPLES:
            self._samples = self._samples[-self.MAX_SAMPLES:]
        self.update()

    def paintEvent(self, _event) -> None:                # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), QColor("#1e1e1e"))

        if not self._samples:
            p.setPen(QColor("#9a9a9a"))
            p.drawText(self.rect(), Qt.AlignCenter,
                       "Select a value in the Live Data list to graph it")
            return

        left, top, right, bottom = 58, 22, 16, 30
        pw = self.width() - left - right
        ph = self.height() - top - bottom
        if pw <= 0 or ph <= 0:
            return

        vals = [v for _, v in self._samples]
        lo, hi = min(vals), max(vals)
        if hi == lo:
            hi += 1.0
            lo -= 1.0
        else:
            pad = (hi - lo) * self.MARGIN_FRAC
            hi += pad
            lo -= pad

        t1 = self._samples[-1][0]
        # Until 20 s of history exists the pane scales to what it has; after
        # that the left edge follows the playhead (rolling window).
        t0 = max(self._samples[0][0], t1 - self.WINDOW_SECONDS)
        if t1 == t0:
            t1 = t0 + 1.0

        def px(t: float) -> float:
            return left + (t - t0) / (t1 - t0) * pw

        def py(v: float) -> float:
            return top + (1.0 - (v - lo) / (hi - lo)) * ph

        # frame + centre line
        p.setPen(QColor("#444444"))
        p.drawRect(left, top, pw, ph)
        p.setPen(QColor("#2e2e2e"))
        mid = py((lo + hi) / 2.0)
        p.drawLine(int(left), int(mid), int(left + pw), int(mid))

        # trace
        p.setPen(QPen(QColor("#2ecc71"), 2.0))
        path = QPainterPath()
        path.moveTo(px(self._samples[0][0]), py(self._samples[0][1]))
        for t, v in self._samples[1:]:
            path.lineTo(px(t), py(v))
        p.drawPath(path)

        # y-axis min/max labels
        p.setPen(QColor("#9a9a9a"))
        p.drawText(QRect(0, top - 9, left - 6, 16),
                   Qt.AlignRight | Qt.AlignVCenter, f"{hi:.4g}")
        p.drawText(QRect(0, top + ph - 7, left - 6, 16),
                   Qt.AlignRight | Qt.AlignVCenter, f"{lo:.4g}")

        # title: parameter + latest value + unit
        cur = self._samples[-1][1]
        title = f"{self._param}  =  {cur:.4g} {self._unit}".strip()
        p.setPen(QColor("#e8e8e8"))
        p.drawText(QRect(left, 2, pw, 16), Qt.AlignHCenter | Qt.AlignTop, title)


class GraphCard(QWidget):
    """One live chart in the Graphing window.

    Styled after GPU-Observe's charts: a rounded dark card, the parameter's
    name top-left, its live value top-right in the series colour, and an
    auto-scaled Y axis with a gradient-filled trace over a rolling 20-second
    window. Each card keeps its own samples, so every parameter scales
    independently.
    """

    WINDOW_SECONDS = 20.0
    MAX_SAMPLES = 600
    MARGIN_FRAC = 0.06

    BG = QColor("#16171b")
    BORDER = QColor("#2b2e37")
    GRID = QColor("#24262d")
    TITLE = QColor("#c3cad6")
    LABEL = QColor("#6f7783")

    def __init__(self, label: str, color: str, parent=None) -> None:
        super().__init__(parent)
        self._label = label
        self._unit = ""
        self._color = QColor(color)
        self._samples: list[tuple[float, float]] = []
        self._text = ""               # live value as shown in the table
        self._numeric = False
        # Small enough that ten cards (2 x 5) still fit a 560 px-high window.
        self.setMinimumSize(240, 96)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Expanding)

    def set_label(self, label: str, unit: str = "") -> None:
        if label != self._label or unit != self._unit:
            self._label = label
            self._unit = unit
            self.update()

    def set_text(self, text: str) -> None:
        """Show a live value that is not numeric (nothing is plotted)."""
        self._text = text
        self._numeric = False
        self.update()

    def add_sample(self, t: float, value: float, text: str) -> None:
        self._text = text
        self._numeric = True
        self._samples.append((t, value))
        cutoff = t - self.WINDOW_SECONDS
        if self._samples and self._samples[0][0] < cutoff:
            self._samples = [s for s in self._samples if s[0] >= cutoff]
        if len(self._samples) > self.MAX_SAMPLES:
            self._samples = self._samples[-self.MAX_SAMPLES:]
        self.update()

    def paintEvent(self, _event) -> None:                # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(self.BORDER, 1.0))
        p.setBrush(self.BG)
        p.drawRoundedRect(rect, 8, 8)

        base = QFont(self.font())
        if base.pointSizeF() > 0:
            base.setPointSizeF(max(7.5, base.pointSizeF() - 0.5))
        p.setFont(base)

        left, top, right, bottom = 46.0, 36.0, 12.0, 12.0
        pw = self.width() - left - right
        ph = self.height() - top - bottom

        p.setPen(self.TITLE)
        title_width = int(max(40.0, pw - 130.0))
        title = QFontMetrics(base).elidedText(self._label, Qt.ElideRight,
                                              title_width)
        p.drawText(QRectF(left, 9, title_width, 18),
                   Qt.AlignLeft | Qt.AlignVCenter, title)
        bold = QFont(base)
        bold.setBold(True)
        p.setFont(bold)
        p.setPen(self._color)
        p.drawText(QRectF(left, 9, pw, 18),
                   Qt.AlignRight | Qt.AlignVCenter, self._text)
        p.setFont(base)

        if pw <= 30 or ph <= 20:
            return
        if not self._samples:
            p.setPen(self.LABEL)
            hint = "waiting for data" if (self._numeric or not self._text) \
                else "not numeric"
            p.drawText(QRectF(left, top, pw, ph), Qt.AlignCenter, hint)
            return

        vals = [v for _, v in self._samples]
        lo, hi = min(vals), max(vals)
        if hi == lo:
            pad = abs(hi) * 0.05 or 0.5
            lo -= pad
            hi += pad
        else:
            pad = (hi - lo) * self.MARGIN_FRAC
            hi += pad
            lo -= pad
        t1 = self._samples[-1][0]
        t0 = max(self._samples[0][0], t1 - self.WINDOW_SECONDS)
        if t1 == t0:
            t1 = t0 + 1.0

        def px(t: float) -> float:
            return left + (t - t0) / (t1 - t0) * pw

        def py(v: float) -> float:
            return top + (1.0 - (v - lo) / (hi - lo)) * ph

        # three horizontal grid lines + Y labels (min / mid / max)
        p.setPen(QPen(self.GRID, 1.0))
        for frac in (0.0, 0.5, 1.0):
            y = top + ph * (1.0 - frac)
            p.drawLine(QPointF(left, y), QPointF(left + pw, y))
        p.setPen(self.LABEL)
        for frac, value in ((0.0, lo), (0.5, (lo + hi) / 2.0), (1.0, hi)):
            y = top + ph * (1.0 - frac)
            p.drawText(QRectF(4, y - 7, left - 10, 14),
                       Qt.AlignRight | Qt.AlignVCenter,
                       "%.3g" % value)

        # gradient-filled area under the trace
        trace = QPainterPath()
        trace.moveTo(px(self._samples[0][0]), py(self._samples[0][1]))
        for t, v in self._samples[1:]:
            trace.lineTo(px(t), py(v))
        area = QPainterPath(trace)
        area.lineTo(px(self._samples[-1][0]), top + ph)
        area.lineTo(px(self._samples[0][0]), top + ph)
        area.closeSubpath()
        grad = QLinearGradient(0, top, 0, top + ph)
        top_color = QColor(self._color)
        top_color.setAlpha(72)
        bottom_color = QColor(self._color)
        bottom_color.setAlpha(6)
        grad.setColorAt(0.0, top_color)
        grad.setColorAt(1.0, bottom_color)
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        p.drawPath(area)

        pen = QPen(self._color, 1.8)
        pen.setJoinStyle(Qt.RoundJoin)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawPath(trace)
        p.setPen(Qt.NoPen)
        p.setBrush(self._color)
        p.drawEllipse(QPointF(px(self._samples[-1][0]),
                              py(self._samples[-1][1])), 2.4, 2.4)


class GraphWindow(QDialog):
    """Tools > Graphing: pick live parameters, watch up to 10 live charts.

    Left: the Live Data rows of the module currently shown in the main window
    (the same parameters the Live Data box displays), each with a checkbox.
    Right: a grid of GPU-Observe-style charts - 2 columns x 5 rows at most,
    one column for a single chart - that auto-scale and scroll a rolling
    20-second window.

    A ``snapshot`` callable supplied by the main window returns
    ``(scope_text, rows)`` with rows as ``(key, label, value, unit)``; polling
    it keeps the window independent of the main refresh timer and lets it
    follow the selected module.
    """

    MAX_GRAPHS = 10
    COLORS = ("#55a5fa", "#2cc7c7", "#4bd17f", "#f2a33c", "#a98bff",
              "#ff6fae", "#e6d24a", "#ff6b6b", "#63d2ff", "#a8e05f")

    def __init__(self, parent, snapshot) -> None:
        super().__init__(parent)
        self.setWindowTitle("Graphing - live data")
        self.resize(1180, 720)
        self.setMinimumSize(900, 560)
        self.setStyleSheet(
            "QDialog { background-color: #1b212b; }"
            "QLabel { color: #c3cad6; background: transparent; }"
            "QTableWidget { background-color: #16171b;"
            " alternate-background-color: #1a1c21; color: #c3cad6;"
            " gridline-color: #2a2d35; border: 1px solid #2a2d35; }"
            "QHeaderView::section { background-color: #23262e;"
            " color: #9aa3b2; border: 1px solid #2a2d35; padding: 4px; }"
            "QTableWidget::item:selected { background-color: #27364a; }"
            "QPushButton { background-color: #23262e; color: #c3cad6;"
            " border: 1px solid #343844; border-radius: 3px; padding: 4px 10px; }"
            "QPushButton:hover { background-color: #2d3140; }")
        self._snapshot = snapshot
        self._keys: list[str] = []
        self._cards: dict[str, GraphCard] = {}
        self._colors: dict[str, str] = {}
        self._checked: set[str] = set()
        self._table_keys: Optional[list[str]] = None
        self._scope_text = ""

        body = QHBoxLayout(self)
        body.setContentsMargins(10, 10, 10, 10)
        body.setSpacing(10)

        left = QWidget()
        left.setFixedWidth(320)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(6)
        self.lbl_scope = QLabel("No live data")
        scope_font = self.lbl_scope.font()
        scope_font.setBold(True)
        self.lbl_scope.setFont(scope_font)
        self.lbl_scope.setWordWrap(True)
        self.lbl_hint = QLabel("Tick up to 10 parameters to graph them")
        self.lbl_hint.setWordWrap(True)
        self.lbl_hint.setStyleSheet("color: #8a92a0;")
        left_lay.addWidget(self.lbl_scope)
        left_lay.addWidget(self.lbl_hint)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Parameter", "Value", "Unit"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 188)
        self.table.setColumnWidth(1, 64)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.itemChanged.connect(self._on_item_changed)
        left_lay.addWidget(self.table, 1)

        clear_btn = QPushButton("Clear graphs")
        clear_btn.clicked.connect(self._clear_graphs)
        left_lay.addWidget(clear_btn)
        body.addWidget(left)

        self._chart_host = QWidget()
        self._grid = QGridLayout(self._chart_host)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(10)
        self._empty = QLabel(
            "Tick live parameters on the left to graph them\n"
            "(up to 10, two columns)")
        self._empty.setAlignment(Qt.AlignCenter)
        self._empty.setStyleSheet("color: #6f7783;")
        body.addWidget(self._chart_host, 1)
        self._relayout()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        # Started only while the window is visible: closing it keeps the
        # graphs and selections so reopening it continues where they left
        # off. `reset()` (on disconnect) is what clears them.
        self._tick()

    def reset(self) -> None:
        """Clear every graph and tick (called when the session ends)."""
        for key in list(self._keys):
            self._remove_card(key)
        self._checked.clear()
        self._table_keys = None
        self.table.setRowCount(0)
        self._scope_text = ""
        self.lbl_scope.setText("No live data")

    def showEvent(self, event) -> None:                    # noqa: N802
        super().showEvent(event)
        self._tick()
        self._timer.start(250)

    def closeEvent(self, event) -> None:                    # noqa: N802
        self._timer.stop()
        super().closeEvent(event)

    # ------------------------------------------------------- data pump --- #
    def _tick(self) -> None:
        try:
            scope, rows = self._snapshot()
        except Exception:                      # noqa: BLE001 - UI must survive
            scope, rows = "No live data", []
        if scope != self._scope_text:
            self._scope_text = scope
            self.lbl_scope.setText(scope or "No live data")
        self._sync_table(rows)

        by_key = {row[0]: row for row in rows}
        now = time.monotonic()
        for key in self._keys:
            card = self._cards.get(key)
            if card is None:
                continue
            row = by_key.get(key)
            if row is None:
                continue
            _key, label, value, unit = row
            card.set_label(label, unit)
            text = ("%s %s" % (value, unit)).strip()
            number = _as_float(value)
            if number is None:
                card.set_text(text)
            else:
                card.add_sample(now, number, text)

    def _sync_table(self, rows) -> None:
        """Update the checkbox table without disturbing ticks or scroll."""
        display = list(rows)
        present = {row[0] for row in display}
        for key in self._keys:
            if key not in present:
                display.append((key, key + "  (no data)", "\u2014", ""))
        keys = [row[0] for row in display]

        if keys == self._table_keys and self.table.rowCount() == len(display):
            self.table.blockSignals(True)
            for r, (key, label, value, unit) in enumerate(display):
                self._set_cell(r, 0, label)
                self._set_cell(r, 1, value)
                self._set_cell(r, 2, unit)
            self.table.blockSignals(False)
            return

        bar = self.table.verticalScrollBar()
        scroll = bar.value()
        self.table.blockSignals(True)
        self.table.setRowCount(len(display))
        for r, (key, label, value, unit) in enumerate(display):
            item = QTableWidgetItem(label)
            item.setData(Qt.UserRole, key)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if key in self._checked
                               else Qt.CheckState.Unchecked)
            self.table.setItem(r, 0, item)
            self.table.setItem(r, 1, QTableWidgetItem(value))
            self.table.setItem(r, 2, QTableWidgetItem(unit))
        self.table.blockSignals(False)
        self._table_keys = keys
        bar.setValue(min(scroll, bar.maximum()))

    def _set_cell(self, r: int, c: int, text: str) -> None:
        item = self.table.item(r, c)
        if item is None:
            self.table.setItem(r, c, QTableWidgetItem(text))
        elif item.text() != text:
            item.setText(text)

    # -------------------------------------------------------- selection --- #
    def _on_item_changed(self, item) -> None:
        if item is None or item.column() != 0:
            return
        key = item.data(Qt.UserRole)
        if key is None:
            return
        checked = item.checkState() == Qt.CheckState.Checked
        if checked == (key in self._checked):
            return                              # text refresh, not a real toggle
        if checked:
            if len(self._checked) >= self.MAX_GRAPHS:
                self.table.blockSignals(True)
                item.setCheckState(Qt.CheckState.Unchecked)
                self.table.blockSignals(False)
                self.lbl_hint.setText(
                    "Maximum 10 graphs - untick one first")
                self.lbl_hint.setStyleSheet("color: #f1c40f;")
                QTimer.singleShot(2600, self._reset_hint)
                return
            self._checked.add(key)
            self._add_card(key, item.text())
        else:
            self._checked.discard(key)
            self._remove_card(key)

    def _reset_hint(self) -> None:
        self.lbl_hint.setText("Tick up to 10 parameters to graph them")
        self.lbl_hint.setStyleSheet("color: #8a92a0;")

    def _next_color(self) -> str:
        used = set(self._colors.values())
        for color in self.COLORS:
            if color not in used:
                return color
        return self.COLORS[len(self._colors) % len(self.COLORS)]

    def _add_card(self, key: str, label: str) -> None:
        if key in self._cards:
            return
        color = self._next_color()
        card = GraphCard(label, color, self._chart_host)
        self._cards[key] = card
        self._colors[key] = color
        self._keys.append(key)
        self._relayout()

    def _remove_card(self, key: str) -> None:
        card = self._cards.pop(key, None)
        self._colors.pop(key, None)
        if key in self._keys:
            self._keys.remove(key)
        if card is not None:
            card.setParent(None)
            card.deleteLater()
        self._relayout()

    def _clear_graphs(self) -> None:
        for key in list(self._keys):
            self._remove_card(key)
        self._checked.clear()
        self._table_keys = None
        self._sync_table([])

    def _relayout(self) -> None:
        """Place the cards in up to 2 columns x 5 rows and let them fill."""
        while self._grid.count():
            self._grid.takeAt(0)
        self._empty.hide()
        for row in range(5):
            self._grid.setRowStretch(row, 0)
        count = len(self._keys)
        if count == 0:
            self._empty.show()
            self._grid.addWidget(self._empty, 0, 0, 1, 2)
            self._grid.setRowStretch(0, 1)
            self._grid.setColumnStretch(0, 1)
            self._grid.setColumnStretch(1, 1)
            return
        if count == 1:
            self._grid.addWidget(self._cards[self._keys[0]], 0, 0, 1, 2)
            rows = 1
        else:
            for i, key in enumerate(self._keys):
                self._grid.addWidget(self._cards[key], i // 2, i % 2)
            rows = (count + 1) // 2
        for row in range(rows):
            self._grid.setRowStretch(row, 1)
        self._grid.setColumnStretch(0, 1)
        self._grid.setColumnStretch(1, 1)

class ObdWorker(QObject):
    """Runs on a background QThread: one OBD-II (J1979) session, polled.

    Emits a state dict {live, mil, dtc_count, stored, pending, vin, ecus} about
    five times a second. The sweep runs flat out: over a serial ELM327 an OBD
    request costs ~50 ms (chip turnaround + ECU reply), so polling all 34
    supported PIDs is a ~1.8 s cycle. ``focus_pid`` is therefore polled every
    fourth slot, which keeps the row the user is watching at ~250 ms - the same
    cadence the J1939 bus gives for free.

    A `command` attribute set from the GUI thread is honoured between polls
    ("clear" = Mode 04).
    """
    state = Signal(dict)
    progress = Signal(str)   # one step of what the connect is doing right now
    failed = Signal(str)

    def __init__(self, adapter_code: Optional[str], kind: str = "rp1210",
                 port: Optional[str] = None) -> None:
        super().__init__()
        self._adapter = adapter_code
        self._kind = kind                 # "rp1210" (Raw CAN) or "elm"
        self._port = port
        self._stop = False
        self.command: Optional[str] = None
        self.focus_pid: Optional[int] = None   # watched PID, polled every 4th
        self.uds: list = []                  # UDS identities, one per module
        self.session = None                 # OBD2Session, once connected
        self._capture_fh = None             # raw-frame capture sink
        self._capture_lock = threading.Lock()

    def request_stop(self) -> None:
        self._stop = True

    # --------------------------------------------------- raw capture --- #
    def start_capture(self, path: str) -> None:
        """Begin writing every CAN frame on the DLC to `path`."""
        with self._capture_lock:
            self.stop_capture()
            self._capture_fh = open(path, "w", encoding="utf-8")
            self._capture_fh.write(
                "# OpenTruck OBD-II raw capture (RX/TX = direction)\n"
                "# obd frame: <direction> obd <can id hex>:<data hex>\n")
            self._capture_fh.flush()
        if self.session is not None:
            self.session.frame_logger = self._write_capture_line

    def stop_capture(self) -> None:
        """Stop and close the capture, if one is running."""
        with self._capture_lock:
            fh, self._capture_fh = self._capture_fh, None
        if fh is not None:
            try:
                fh.flush()
                fh.close()
            except Exception:                # noqa: BLE001
                pass
        if self.session is not None:
            self.session.frame_logger = None

    def _write_capture_line(self, line: str) -> None:
        with self._capture_lock:
            fh = self._capture_fh
            if fh is None:
                return
            try:
                fh.write(line + "\n")
            except Exception:                # noqa: BLE001
                pass

    def run(self) -> None:
        from lookup import obd_pids
        try:
            self.progress.emit("opening the adapter")
            if self._kind == "elm":
                sess = open_elm_session(self._port,
                                        progress=self.progress.emit)
            else:
                sess = open_session(self._adapter)
            self.progress.emit("probing Mode 01 - waiting for the vehicle's "
                               "first answer")
        except Exception as exc:              # noqa: BLE001 - reported to the UI
            self.failed.emit(f"obd-connect: {exc}")
            return
        self.session = sess
        if self._capture_fh is not None:
            sess.frame_logger = self._write_capture_line
        try:
            # Generous first probe: the opening request also pays for the
            # adapter's protocol search, which on an ELM327 can take seconds.
            # The old 0.6 s budget made a healthy vehicle report "no vehicle".
            if not sess.probe(timeout=3.0):
                sess.close()
                self.failed.emit("no-vehicle")
                return
            sess.read_vin()
            sess.read_ecu_names()
            sess.read_cal_ids()
            sess.read_dtcs(0x03, sess.dtcs_stored)
            sess.read_dtcs(0x07, sess.dtcs_pending)
            sess.read_permanent_dtcs()
            base = sess.request(0x01, 0x00, timeout=0.6)
            pids = []
            if base:
                for ecu, resp in base:
                    sup = sess.supported_pids_for(ecu, resp)
                    sess.supported_by_ecu[ecu] = sup
                    if not sess.ecu_names.get(ecu):
                        sess.ecu_class[ecu] = sess.classify_ecu(ecu, sup)
                allp = sorted({p for sup in sess.supported_by_ecu.values()
                               for p in sup})
                pids = [p for p in allp if p in obd_pids.PIDS]
                # Full sweep once so the table is populated immediately
                # (supported PIDs answer in milliseconds, unlike the timeout
                # spent on unsupported ones).
                for pid in pids:
                    sess.poll_pid(pid)
            self._emit(sess)
            # Identify the modules on the bus (read-only, ~2 s), then re-emit so
            # the component list can show what each one is. Done once per
            # connection: the OBD side only names emissions controllers, and
            # the rest answer UDS instead.
            self.uds = _scan_modules(sess)
            self._emit(sess)
            # The connect is complete: stop surfacing the adapter's probe
            # status lines - steady-poll "NO DATA" replies (unsupported
            # PIDs) must not overwrite the activity line's live-data story.
            if self._kind == "elm" and sess.link is not None:
                sess.link.progress = None
            idx = 0
            last_emit = 0.0
            last_status = time.monotonic()
            last_rx = None       # last time any live PID actually answered
            while not self._stop:
                if self.command == "clear":
                    self.command = None
                    sess.clear_dtcs()
                    sess.read_dtcs(0x03, sess.dtcs_stored)
                    sess.read_dtcs(0x07, sess.dtcs_pending)
                # One PID per iteration, no artificial delay: the link is the
                # bottleneck (~50 ms per request over a serial ELM327), so any
                # sleep here is time the table stops updating. poll_pid decodes
                # and merges into the live store (a bare request() does NOT
                # decode; that was the empty-table bug).
                if pids:
                    if sess.poll_pid(pids[idx % len(pids)]):
                        last_rx = time.monotonic()
                    elif last_rx is not None and time.monotonic() - last_rx > 6.0:
                        # We WERE getting data and now nothing answers for six
                        # seconds: the adapter was pulled or the key went off.
                        # Without this the panel would sit there showing stale
                        # values forever (seen live on the 2013 Ram).
                        self.failed.emit(
                            "obd-lost: the vehicle stopped responding "
                            "(adapter unplugged, or the key went off?)")
                        return
                    idx += 1
                    # Keep the parameter the user is watching at J1939 cadence:
                    # re-poll it every fourth slot, so it refreshes roughly
                    # every 250 ms instead of once per full sweep.
                    focus = self.focus_pid
                    if focus is not None and idx % 4 == 0:
                        sess.poll_pid(focus)
                else:
                    time.sleep(0.05)
                now = time.monotonic()
                if now - last_status >= 5.0:     # MIL + DTC status every 5 s
                    last_status = now
                    r = sess.request(0x01, 0x01, timeout=0.4)
                    if r:
                        b0 = r[0][1][2] if len(r[0][1]) > 2 else 0
                        sess.mil_on = bool(b0 & 0x80)
                    sess.read_dtcs(0x03, sess.dtcs_stored)
                    sess.read_dtcs(0x07, sess.dtcs_pending)
                    sess.read_permanent_dtcs()
                    continue                     # emit below, on the next tick
                if now - last_emit >= 0.2:
                    last_emit = now
                    self._emit(sess)
        except SerialPortError as exc:
            # The port itself died mid-session (device removed): report it as a
            # lost connection, not as a runtime error.
            self.failed.emit(f"obd-lost: {exc}")
        except Exception as exc:
            self.failed.emit(f"obd-runtime: {exc}")
        finally:
            self.stop_capture()
            try:
                sess.close()
            except Exception:
                pass

    def _emit(self, sess) -> None:
        names = {}
        for ecu in sess.ecus:
            name = sess.ecu_names.get(ecu) or sess.ecu_class.get(ecu) or "ECU"
            names[ecu] = name
        self.state.emit({
            "live": dict(sess.live),
            "live_by_ecu": {e: dict(v) for e, v in sess.live_by_ecu.items()},
            "mil": sess.mil_on,
            "vin": sess.vin,
            "brand": sess.brand,
            "ecu_names": names,
            "cal_ids": dict(sess.cal_ids),
            "uds": list(self.uds),
            "stored": list(sess.dtcs_stored),
            "pending": list(sess.dtcs_pending),
            "permanent": list(sess.dtcs_permanent),
            "ecus": sorted(sess.ecus),
        })


class MainWindow(QObject):
    """Controller around the Qt Designer .ui file.

    Subclasses QObject (rather than a plain class) so that slots connected to
    the reader thread's signals (`frame` / `error`) are delivered back to the
    GUI thread via a queued connection. Without this, `_on_frame` runs on the
    worker thread, which makes any QTimer it starts (the connection watchdog)
    inert, and races `Session` state against the GUI's `_refresh` timer.
    """

    COLUMNS = ["Module", "Protocol", "SPN / PID", "FMI", "Description",
               "Status", "Troubleshooting Type"]

    # Transport icon colours by player state (playing / paused / stopped).
    _COLOR_IDLE = "#e0e0e0"
    _COLOR_PLAYING = "#2ecc71"
    _COLOR_PAUSED = "#f1c40f"
    _COLOR_STOPPED = "#e74c3c"
    _COLOR_RECORDING = "#e74c3c"

    def __init__(self, win, initial_kind: str = "sim",
                 replay_path: Optional[str] = None,
                 progress: Optional[Callable[[str, float], None]] = None) -> None:
        super().__init__(win)
        # Startup progress hook (the launcher's splash): called with a status
        # line and a 0..1 fraction while the controller is being built.
        self._progress = progress or (lambda text, fraction: None)
        self.win = win
        self._source_kind = initial_kind
        self._replay_path = replay_path
        # Log player state: the shared real-time clock of a replayed capture,
        # and the parsed timeline of a Start Logging CSV. Both None while a
        # live vehicle (or nothing) is on screen.
        self._play_clock = None
        self._csv_play = None
        # "playing" / "paused" / "stopped" / "finished": drives the
        # coloured state of the transport buttons (green / yellow / red / none).
        self._play_state = "stopped"
        # "csv" / "raw" while a log is being written (the player box then
        # shows the red record indicator and Stop instead of transport).
        self._recording_kind: Optional[str] = None
        self._record_started = 0.0
        self._rp1210_code: Optional[str] = None   # selected RP1210 vendor code
        # True when the user picked the Cat Data Link (CAT-family adapters only;
        # see _rp1210_source - the CDL client replaces the J1939 client on a
        # single-session adapter, because machine controllers live on CDL).
        self._rp1210_cdl: bool = False
        self._elm_port: Optional[str] = None      # selected ELM327 serial port
        self.session = CombinedSession()          # merged J1939 + J1708 view
        self._seen_j1939 = False                  # data flowed on this protocol?
        self._seen_j1708 = False
        self._seen_cdl = False
        self._j1939_error = ""        # reason J1939 didn't open (J1708-only link)
        self._uds_tried = False          # one-shot UDS VIN fallback, per connect
        self._uds_vin_from: Optional[int] = None
        self._uds_engine_tried = False   # one-shot UDS engine-type read, per connect
        self._uds_engine_type: Optional[str] = None   # DID 0xF197 answer
        self._uds_engine_from: Optional[int] = None
        # One-shot 29-bit UDS identification + DTC sweep (uds_j1939.scan):
        # {j1939 source address: uds_obd.ModuleResult}, per connect.
        self._uds_scan_tried = False
        self._uds_modules: dict = {}
        self._source: Optional[FrameSource] = None
        self._logger: Optional[LoggingSource] = None
        self._thread: Optional[QThread] = None
        self._worker: Optional[FrameReader] = None
        self._current_addr: Optional[int] = None
        # Replies on the test command channel (PGN 0xEF00), drained by
        # a running test exchange. Appended from _on_frame.
        self._ef00_replies: list = []
        self._ef00_lock = threading.Lock()
        # DM8 test results and ACK/NACK frames, for a running DM7 command.
        # The main reader thread appends; the run worker drains.
        self._diag_replies: list = []
        self._diag_lock = threading.Lock()
        # The tool-presence link the On-board window holds while it is
        # open (see on-board/presence.py for what the link is and how
        # the kind is chosen). "" kind = nothing held.
        self._presence_kind = ""
        self._presence_text = ""            # what the status line shows
        self._presence_client = None        # passive client, UDS link only
        self._presence_uds = None           # the UDS client bound to it
        self._presence_stop = threading.Event()
        self._presence_thread = None
        self._armed_run = None            # the begun GuardedRun, while running
        self._service_client = None       # extra adapter client (test channel)
        self._service_addr = None          # the address it claimed, if any
        self._last_components = None
        self._last_table_sig = None
        self._live_rows_keys = None      # parameter order currently rendered
        self._totals_dialog = None
        self._aft_dialog = None
        self._abs_dialog = None
        self._obd_worker = None          # OBD-II (light-duty) mode state
        self._obd_thread = None
        self._obd_state = None
        self._obd_command = None
        self._obd_selected = None        # OBD ECU selected in the module list
        self._obd_tried = False          # one OBD fallback per connect attempt
        self._obd_probing = False        # mid fallback: J1939 silent, OBD probing
        # Silent-bus baud retry: when the adapter ACCEPTS the protocol but no
        # frame ever arrives, auto-baud failed to sync (a quiet 250 k bus at
        # key-on is the classic case) - there is no error to react to, so the
        # no-data watchdog reconnects pinned to each explicit rate in turn.
        self._protocol_override: Optional[str] = None
        self._baud_retries: list[str] = []
        self._log_started = False        # one startup line per run in the log
        self._check_worker = None        # Developer > Check Adapter (QThread)
        self._supported_dialog = None     # Tools > On-board tests
        self._graph_window = None         # Tools > Graphing (modeless)
        self._obtest_asked: set = set()    # addresses asked for DM10
        self._obtest_not_dm7 = ""          # family whose tests are not DM7
        self._obtest_probe_at = 0.0        # when the last probe went out
        self._rp1210_adapter = None     # the AdapterInfo of the live connect
        # Single-client mode opens ONE channel, so WHICH one matters: "J1939
        # first" is wrong on a J1587-only vehicle (a pre-J1939 truck), and the
        # J1939 client still OPENS on an adapter with no CAN bus - so the
        # "J1708 fallback" never triggered. This flag flips the order after a
        # silent-bus connect (see _on_connect_timeout); reset per user connect.
        self._j1708_first = False
        self._exclusive_connect = False
        self._combined = None            # the CombinedSource behind _logger
        self._sniff_timer = None         # Developer > Sniff Bus (raw)
        self._sniff_src = None

        self._grab_widgets()
        self._setup_table()
        self._setup_live_table()
        self._restore_columns()
        self._wire()
        self._progress("Wiring the interface", 0.45)
        self.live_splitter = self.splitters.get("liveDataSplitter")
        self._set_connected(False)

        self._timer = QTimer(win)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(250)

        self._discovery_idx = 0
        self._j1708_ident_tries = 0
        self._discovery_timer = QTimer(win)
        self._discovery_timer.timeout.connect(self._discovery_tick)

        # One-shot address sweep for silent ECUs (see IDENTIFICATION_PGNS).
        self._sweep_queue: list[int] = []
        self._sweep_timer = QTimer(win)
        self._sweep_timer.setInterval(SWEEP_TICK_MS)
        self._sweep_timer.timeout.connect(self._sweep_tick)

        # Connection watchdog: after source.connect() succeeds at the RP1210
        # layer we still wait for real frames before going green. If none
        # arrive within this window (adapter present but no live bus), we error
        # out and return to the connection dialog.
        self._connect_timeout = QTimer(win)
        self._connect_timeout.setSingleShot(True)
        self._connect_timeout.timeout.connect(self._on_connect_timeout)
        self._first_frame_seen = False
        # Received-frame totals per bus for this connect, and the buses whose
        # first frame is already in the support log (see _on_frame). Without
        # them a field log cannot tell "never heard anything" from "heard one
        # frame and then the bus died" - both used to end at "channel open".
        self._frames_seen: dict[str, int] = {}
        self._first_logged: set[str] = set()
        self._last_ack_serial = 0
        self._ack_notice: Optional[tuple[str, float]] = None
        # (address, control, pgn) -> when it was last reported, so a controller
        # that repeats the same refusal every poll does not monopolise the
        # status bar.
        self._ack_seen: dict[tuple[int, int, int], float] = {}

        # Continuous connection watchdog ("deadman"): once frames are flowing
        # this single-shot timer is restarted on every incoming frame. If it
        # ever fires, the vehicle went silent and we treat the link as lost.
        self._watchdog = QTimer(win)
        self._watchdog.setSingleShot(True)
        self._watchdog.timeout.connect(self._on_watchdog_timeout)
        # Monotonic deadline until which a clear suppresses the lost-link check.
        self._clear_grace_until = 0.0

        # Human-readable CSV logging (selected live-data parameters).
        self._csv_fh = None
        self._csv_path: Optional[str] = None
        self._csv_params: list[tuple[int, str]] = []
        self._csv_timer = QTimer(win)
        self._csv_timer.timeout.connect(self._csv_tick)

        # Developer > Raw capture (toggleable).
        self._capture_active = False
        self._obd_capture_path: Optional[str] = None
        self._capture_quiet: set[str] = set()   # channels already warned about
        self._capture_timer = QTimer(win)
        self._capture_timer.timeout.connect(self._capture_tick)

        # Cat Data Link active poll (wire-proven 2026-11-13): identity +
        # fault codes by
        # REQUEST. Created per connect below when the CDL channel is open;
        # one transmit per tick, read requests only.
        self._cdl_poll: Optional[QTimer] = None

        # Live activity line (status bar, permanent widget): what the program
        # is doing RIGHT NOW - connect phases, which buses answered, how
        # many modules are identified, the CDL poll, the OBD-II probe -
        # composed pipe-separated and kept current on every 250 ms refresh.
        # There is ONE status module, on the LEFT: this label lives in the
        # status bar's message area, expanded to fill it, and EVERYTHING
        # renders into it - activity parts AND transient notices (which
        # _render_status shows ahead of the activity and expires). The old
        # design had the activity line as a right-side permanent widget
        # plus showMessage notices on the left: two bars telling two
        # stories (field report, build 151). No showMessage call remains.
        self.lbl_activity = QLabel("")
        self.lbl_activity.setSizePolicy(QSizePolicy.Policy.Expanding,
                                        QSizePolicy.Policy.Preferred)
        # stretch=1: the label must fill the bar. Without it Qt sized the
        # label to its text, leaving the status bar's item separator dangling
        # mid-bar (reads as a stray "|" that moved as the text changed).
        self.win.statusBar().addWidget(self.lbl_activity, 1)
        self._status_notice: Optional[tuple[str, float]] = None
        self._activity: dict[str, str] = {}
        self._waiting_buses: set[str] = set()
        self._connect_started = 0.0
        self._j1939_rate: Optional[str] = None   # "250k" once a retry pinned it
        self._obd_kind: Optional[str] = None     # "elm" or "rp1210" while probing
        self._obd_failed_note: Optional[str] = None  # shown on the activity line
        self._obd_progress: Optional[str] = None     # live probe step, if any

        # Update check (Help > Check for Updates / silent on-launch check).
        # Non-blocking: a missing/offline connection just never fires `finished`.
        self._nam = QNetworkAccessManager(win)
        self._nam.finished.connect(self._on_update_reply)
        self._update_interactive = False
        self._update_release: Optional[dict] = None   # last release JSON seen
        self._update_reply: Optional[object] = None   # active download reply

    # ---------------------------------------------------------------- UI --- #
    def _grab_widgets(self) -> None:
        w = self.win
        self.component_list = w.findChild(QListWidget, "componentList")
        self.codes_table = w.findChild(QTableWidget, "codesTable")
        self.live_table = w.findChild(QTableWidget, "liveDataTable")
        self.lbl_conn = w.findChild(QLabel, "lblConnStatus")
        self.lbl_vin = w.findChild(QLabel, "lblVin")
        self.lbl_model = w.findChild(QLabel, "lblModel")
        self.lbl_engine = w.findChild(QLabel, "lblEngine")
        self.lbl_serial = w.findChild(QLabel, "lblEngSerial")
        self.lbl_software_id = w.findChild(QLabel, "lblSoftwareId")
        self.lbl_ecu_id = w.findChild(QLabel, "lblEcuId")
        # The identity lines carry ECU broadcast strings (the engine model can
        # be a 17-character code, the software ID is a list of several) that
        # do not fit the side panel. Wrap them and let the Vehicle box grow to
        # the wrapped height (_fit_identity_labels) instead of clipping the
        # overflow off the right edge or cutting a second line in half.
        for lbl in (self.lbl_vin, self.lbl_model, self.lbl_engine,
                    self.lbl_serial, self.lbl_software_id, self.lbl_ecu_id):
            if lbl is not None:
                lbl.setWordWrap(True)
        self.led_j1708 = w.findChild(QLabel, "ledJ1708")
        self.led_j1939 = w.findChild(QLabel, "ledJ1939")
        self.led_cdl = w.findChild(QLabel, "ledCdl")
        self.led_obd = w.findChild(QLabel, "obdLed")
        self.fault_label = w.findChild(QLabel, "faultCodesLabel")
        self.live_label = w.findChild(QLabel, "liveDataLabel")
        self.lamp_amber = w.findChild(QLabel, "lampAmber")
        self.lamp_red = w.findChild(QLabel, "lampRed")
        self.lamp_abs = w.findChild(QLabel, "lampAbs")
        self.lamp_trailer_abs = w.findChild(QLabel, "lampTrailerAbs")
        self.btn_connect = w.findChild(QPushButton, "btnConnect")
        self.btn_clear_fault = w.findChild(QPushButton, "btnClearFault")
        self.btn_clear_all = w.findChild(QPushButton, "btnClearAllFaults")
        self.act_connect_menu = w.findChild(QAction, "actionConnect")
        self.act_logging = w.findChild(QAction, "actionLogging")
        self.act_load_log = w.findChild(QAction, "actionLoadLog")
        self.act_graphing = w.findChild(QAction, "actionGraphing")
        self.act_exit = w.findChild(QAction, "actionExit")
        self.act_check_adapter = w.findChild(QAction, "actionCheckAdapter")
        self.act_sniff = w.findChild(QAction, "actionSniffBus")
        self.act_preferences = w.findChild(QAction, "actionPreferences")
        self.act_generate_report = w.findChild(QAction, "actionGenerateReport")
        self.act_totals = w.findChild(QAction, "actionTotalsCounters")
        self.act_aftertreatment = w.findChild(QAction, "actionAftertreatment")
        self.act_abs = w.findChild(QAction, "actionAbs")
        self.act_check_updates = w.findChild(QAction, "actionCheckForUpdates")
        self.act_about = w.findChild(QAction, "actionAbout")
        # Support affordance: the connection log is what gets mailed in when an
        # adapter won't talk to a particular truck, so it must be one click
        # away - not a path in a wiki. Added to whichever menu holds About.
        # Labelled "Error logs", not "diagnostics"/"log": Tools > Start Logging
        # writes DATA logs (CSV of live readings), and two things called "log"
        # in one menu bar is a support call waiting to happen. This one holds
        # connection and adapter errors.
        # The On-board window is PRIVATE-ONLY until it is armed
        # for the public repo/build: when the feature is absent there is no
        # menu item, no action object, and no way to open the window.
        self.act_supported_tests = None
        if ONBOARD_TEST_WINDOW_ENABLED:
            self.act_supported_tests = QAction("On-board tests",
                                               self.win)
            self.act_supported_tests.setObjectName(
                "actionOnboardTestTests")
            self.act_supported_tests.setToolTip(
                "List the on-board tests this engine supports")
            self.act_supported_tests.triggered.connect(
                self._show_onboard_tests)

        self.act_open_log = QAction("Error logs", self.win)
        self.act_open_log.setObjectName("actionErrorLogs")
        self.act_open_log.triggered.connect(self._open_connect_log)
        # Find the menu that already holds About and put the item above it.
        # Do NOT trust self.act_about.parent(): Qt Designer parents actions to
        # the main window, and QWidget has addAction() too, so that check
        # passed and dropped the action on the window where nobody could see
        # it (the reported "no way to view logs under Help" bug).
        menu = None
        for menu_action in w.menuBar().actions():
            candidate = menu_action.menu()
            if candidate is not None and self.act_about in candidate.actions():
                menu = candidate
                break
        if menu is None:                      # fall back to the menu titled Help
            for menu_action in w.menuBar().actions():
                candidate = menu_action.menu()
                if candidate is not None and menu_action.text().replace(
                        "&", "").strip().lower() in ("help", "?"):
                    menu = candidate
                    break
        if menu is not None:
            if self.act_about in menu.actions():
                menu.insertAction(self.act_about, self.act_open_log)
            else:
                menu.addAction(self.act_open_log)
        # Same menu as Aftertreatment: it is an aftertreatment/procedure tool.
        # The item is only added when the window exists (private build).
        if ONBOARD_TEST_WINDOW_ENABLED:
            tools_menu = None
            for menu_action in w.menuBar().actions():
                candidate = menu_action.menu()
                if candidate is not None and self.act_aftertreatment in                         candidate.actions():
                    tools_menu = candidate
                    break
            if tools_menu is not None:
                tools_menu.insertAction(self.act_aftertreatment,
                                        self.act_supported_tests)
            tools_menu.insertSeparator(self.act_aftertreatment)

        for lbl in (self.fault_label, self.live_label):
            if lbl is not None:
                f = lbl.font()
                f.setBold(True)
                f.setPointSize(13)
                lbl.setFont(f)

        # Live-data graph (custom widget hosted in the .ui placeholder).
        host = w.findChild(QWidget, "liveGraphHost")
        self.live_graph = LiveGraph()
        if host is not None:
            lay = QVBoxLayout(host)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.addWidget(self.live_graph)
        self._graph_param: Optional[str] = None

        # Splitter layout: restore each splitter's last-used position, or fall
        # back to a sensible default. Saved sizes are applied after the window
        # is shown (setSizes() on a hidden widget gets clamped to its tiny
        # pre-layout size).
        # Defaults match the intended proportions of the maximized window:
        # side panel ~22 % of the width, fault-codes section ~46 % of the
        # centre height, live-data graph ~26 % of the live-data width.
        defaults = {
            "mainSplitter":      (420, 1500),   # side panel | centre
            "faultLiveSplitter": (460, 540),    # faults | live data
            "liveDataSplitter":  (740, 260),    # table | graph
        }
        self.splitters: dict[str, QSplitter] = {}
        self._saved_split_sizes: dict[str, list[int]] = {}
        saved_layout = ui_layout()
        for name, default_sizes in defaults.items():
            sp = w.findChild(QSplitter, name)
            if sp is None:
                continue
            self.splitters[name] = sp
            # QUiLoader loads splitters with a Preferred size policy, which
            # stops them absorbing extra space when a neighbouring splitter
            # pane grows. Force Expanding so everything rescales properly.
            sp.setSizePolicy(QSizePolicy.Policy.Expanding,
                             QSizePolicy.Policy.Expanding)
            saved = saved_layout.get(name)
            if self._valid_split_sizes(saved, len(default_sizes)):
                self._saved_split_sizes[name] = saved
            else:
                self._apply_split(sp, list(default_sizes))
        if self._saved_split_sizes:
            QTimer.singleShot(0, self._apply_saved_split)
        self._progress("Restoring the layout", 0.8)

        # Log Playback box (above the Vehicle panel; hidden until a log loads).
        self._build_player()
        self._progress("Ready", 1.0)

    @staticmethod
    def _valid_split_sizes(saved, count: int) -> bool:
        """A saved splitter layout is only trusted if it is plausible.

        Guards against layouts saved while the window was hidden/tiny (e.g.
        by an offscreen test run): every pane must be a positive integer of
        usable width and the total must be big enough to be a real layout.
        """
        return (isinstance(saved, list) and len(saved) == count
                and all(isinstance(x, int) and x >= 40 for x in saved)
                and sum(saved) >= 400)

    @staticmethod
    def _apply_split(sp: QSplitter, sizes: list[int]) -> None:
        """Apply sizes and derive the stretch factors from them, so the same
        proportions are kept when the window is later resized (hardcoded
        stretch factors would drag the layout back toward a fixed ratio)."""
        sp.setSizes(sizes)
        for i, size in enumerate(sizes):
            sp.setStretchFactor(i, size)

    def _apply_saved_split(self) -> None:
        for name, sizes in self._saved_split_sizes.items():
            sp = self.splitters.get(name)
            if sp is not None:
                self._apply_split(sp, sizes)
        self._saved_split_sizes = {}

    def _setup_table(self) -> None:
        t = self.codes_table
        t.setColumnCount(len(self.COLUMNS))
        t.setHorizontalHeaderLabels(self.COLUMNS)
        t.horizontalHeader().setStretchLastSection(True)
        t.setColumnWidth(0, 200)   # Module
        t.setColumnWidth(1, 70)    # Protocol (J1939 / J1708)
        t.setColumnWidth(2, 90)    # SPN / PID
        t.setColumnWidth(3, 50)    # FMI
        t.setColumnWidth(4, 300)   # Description
        t.setColumnWidth(5, 70)    # Status
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)

    def _restore_columns(self) -> None:
        """Re-apply saved column widths (falls back to the set defaults)."""
        saved = ui_layout()
        for name, t in (("codesTable", self.codes_table),
                        ("liveDataTable", self.live_table)):
            widths = saved.get(name)
            if not (isinstance(widths, list) and len(widths) == t.columnCount()
                    and all(isinstance(x, int) and x >= 0 for x in widths)):
                continue
            for i, wd in enumerate(widths[:-1]):
                t.setColumnWidth(i, wd)   # last column stretches to fill

    def _save_ui_layout(self) -> None:
        """Persist splitter positions and table column widths for next launch.

        Skipped entirely when the window is not visible (e.g. a headless test
        session) — sizes measured on a hidden window are garbage and would
        corrupt the restored layout.
        """
        if not self.win.isVisible():
            return
        for name, sp in self.splitters.items():
            sizes = sp.sizes()
            if not self._valid_split_sizes(sizes, len(sizes)):
                return   # refuse to persist a degenerate layout
            set_ui_layout(name, sizes)
        for name, t in (("codesTable", self.codes_table),
                        ("liveDataTable", self.live_table)):
            set_ui_layout(name, [t.columnWidth(i) for i in range(t.columnCount())])

    def _setup_live_table(self) -> None:
        t = self.live_table
        t.setColumnCount(3)
        t.setHorizontalHeaderLabels(["Parameter", "Value", "Unit"])
        t.horizontalHeader().setStretchLastSection(True)
        t.setColumnWidth(0, 320)
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)

    def _wire(self) -> None:
        # Log player (hidden until File > Load Log File starts a playback).
        self.btn_play.clicked.connect(self._play_log)
        self.btn_pause.clicked.connect(self._pause_log)
        self.btn_stop.clicked.connect(self._stop_log)
        self.btn_record.clicked.connect(self._on_record_clicked)
        self.btn_loop.toggled.connect(self._on_loop_toggled)
        self.btn_close_play.clicked.connect(self._close_log_playback)
        self.play_progress.seekRequested.connect(self._seek_playback)
        if self.act_load_log is not None:
            self.act_load_log.triggered.connect(self._choose_log_file)
        if self.act_graphing is not None:
            self.act_graphing.triggered.connect(self._show_graphing)
        self.btn_connect.clicked.connect(self._toggle_connect)
        self.btn_clear_all.clicked.connect(self._clear_all_faults)
        self.btn_clear_fault.clicked.connect(self._clear_selected_fault)
        self.act_connect_menu.triggered.connect(self._toggle_connect)
        if self.act_logging is not None:
            self.act_logging.triggered.connect(self._show_logging_dialog)
        if self.act_preferences is not None:
            self.act_preferences.triggered.connect(self._show_preferences)
        if self.act_generate_report is not None:
            self.act_generate_report.triggered.connect(self._generate_report)
        if self.act_totals is not None:
            self.act_totals.triggered.connect(self._show_totals_counters)
        if self.act_aftertreatment is not None:
            self.act_aftertreatment.triggered.connect(self._show_aftertreatment)
        if self.act_abs is not None:
            self.act_abs.triggered.connect(self._show_abs)
        self.act_exit.triggered.connect(self.win.close)
        if self.act_sniff is not None:
            self.act_sniff.triggered.connect(self._sniff_bus)
        if self.act_check_adapter is not None:
            self.act_check_adapter.triggered.connect(self._check_adapter)
        if self.act_check_updates is not None:
            self.act_check_updates.triggered.connect(self._check_for_updates)
        if self.act_about is not None:
            self.act_about.triggered.connect(self._show_about)
        self.component_list.currentItemChanged.connect(self._on_module_changed)
        self.live_table.cellClicked.connect(self._on_live_click)

    def _set_connected(self, connected: bool) -> None:
        # During the J1939 -> OBD-II fallback probe we are neither connected
        # nor disconnected: keep the Disconnect button active (the attempt is
        # still in progress) and show what is happening instead of the
        # misleading "Not connected".
        if getattr(self, "_obd_probing", False):
            self.btn_connect.setText("Disconnect")
            self.act_connect_menu.setText("Disconnect")
            self._label(self.lbl_conn, "Probing OBD-II (16-pin DLC)...")
            self._notice(
                "No J1939/J1708 data - probing OBD-II (16-pin DLC)...")
            # No session to clear anything on while probing.
            self.btn_clear_fault.setEnabled(False)
            self.btn_clear_all.setEnabled(False)
            return
        # Clear buttons require a live link (heavy-duty, OBD-II, sim or
        # replay); disabled whenever there is no connection.
        self.btn_clear_fault.setEnabled(connected)
        self.btn_clear_all.setEnabled(connected)
        label = "Disconnect" if connected else "Connect"
        self.btn_connect.setText(label)
        self.act_connect_menu.setText(label)
        self._label(self.lbl_conn, "Connected" if connected else "Not connected")
        if connected:
            # Both buses are monitored simultaneously; a bus shows green only
            # once it has actually produced data, grey while the live link is
            # otherwise up but that particular bus is silent (normal for J1708
            # on a modern truck). The OBD dot goes green in light-duty
            # (J1979) mode, and stays grey while a heavy-duty link is up.
            j1939 = "#2e7d32" if self._seen_j1939 else "#888888"
            j1708 = "#2e7d32" if self._seen_j1708 else "#888888"
            cdl = "#2e7d32" if self._seen_cdl else "#888888"
            obd = "#2e7d32" if self._obd_state is not None else "#888888"
        else:
            j1939 = "#c0392b"
            j1708 = "#c0392b"
            cdl = "#c0392b"
            obd = "#c0392b"
        self._led(self.led_j1939, "J1939", j1939)
        self._led(self.led_j1708, "J1708", j1708)
        self._led(self.led_cdl, "CDL", cdl)
        self._led(self.led_obd, "OBD", obd)
        if connected and self._source_kind in ("replay", "csvlog"):
            # Playing a recording is not a vehicle connection: the button
            # stops it, and nothing on the screen can be cleared or written.
            path = (self._replay_path
                    or (self._csv_play or {}).get("path") or "log")
            self.btn_connect.setText("Stop playback")
            self.act_connect_menu.setText("Stop playback")
            self._label(self.lbl_conn,
                        "Log playback: " + os.path.basename(path))
            self.btn_clear_fault.setEnabled(False)
            self.btn_clear_all.setEnabled(False)

    @staticmethod
    def _label(w: Optional[QLabel], text: str) -> None:
        if w is not None:
            w.setText(text)

    @staticmethod
    def _led(w: Optional[QLabel], name: str, color: str) -> None:
        if w is not None:
            w.setText(f"\u25cf {name}")
            w.setStyleSheet(f"color: {color};")

    @staticmethod
    def _bus_tag(key: int) -> str:
        """Bus name for a merged module key."""
        if key >= CDL_KEY_BASE:
            return "CDL"
        return "J1708" if key >= J1708_KEY_BASE else "J1939"

    @staticmethod
    def _key_text(key: int) -> str:
        """Render a merged module key for display, tagged with its bus: a J1939
        source address, a J1708 MID (shifted keys >= J1708_KEY_BASE) or a Cat
        Data Link MID (>= CDL_KEY_BASE). The bus tag makes it obvious when the
        same ECU appears on both wires (e.g. the engine at 0x00 on J1939 and
        MID 128 on J1708)."""
        if key >= CDL_KEY_BASE:
            return f"MID {key - CDL_KEY_BASE:03d} (CDL)"   # CAT MIDs are decimal
        if key >= J1708_KEY_BASE:
            return f"MID {key - J1708_KEY_BASE:02X} (J1708)"
        return f"0x{key:02X} (J1939)"

    def _module_tooltip(self, key: int) -> str:
        """Identity + read-only diagnostics for one module (component tooltip).

        Everything here is what the ECU answered to a READ request - CI/VI,
        software/ECU id, and the J1939-73 read-only diagnostics (DM5/DM10/
        DM19/DM4/DM8). Nothing commands the module, and nothing is decoded
        beyond what the standard defines; a J1708/CDL module simply shows its
        identity lines. This is also where the CI model's RAW string lives -
        including the Cummins platform+build-code form (e.g.
        "6L u13D0890000000") that the identity panel may replace with the
        UDS engine type.
        """
        lines = [self._key_text(key)]
        m = self.session.modules.get(key)
        if m is None:
            return "\n".join(lines)
        for label, attr in (("CI make", "make"), ("CI model", "model"),
                            ("CI serial", "serial"),
                            ("Software ID", "software_id"),
                            ("ECU part no", "ecu_part"),
                            ("ECU serial", "ecu_serial")):
            value = getattr(m, attr, None)
            if value:
                lines.append(f"{label}: {value}")
        for cal in getattr(m, "calibrations", None) or ():
            lines.append("Calibration ID (DM19): %s   (CVN %s)"
                         % (cal.get("cal_id"), cal.get("cvn")))
        r = getattr(m, "readiness", None) or {}
        if r:
            head = "Readiness (DM5):"
            if "active_dtcs" in r:
                head += " active %d," % r["active_dtcs"]
            if "previous_dtcs" in r:
                head += " previously-active %d," % r["previous_dtcs"]
            name = r.get("obd_compliance_name")
            if name:
                head += " %s" % name
            elif "obd_compliance" in r:
                head += " OBD compliance %d" % r["obd_compliance"]
            lines.append(head.rstrip(","))
            if r.get("continuous_monitors"):
                lines.append("Monitors not complete: "
                             + ", ".join(r["continuous_monitors"]))
            for label in ("non_continuous_supported_bits",
                          "non_continuous_not_complete_bits"):
                bits = r.get(label)
                if bits:
                    lines.append("%s: %s"
                                 % (label.replace("_", " ").capitalize(),
                                    ", ".join(str(b) for b in bits)))
        tests = getattr(m, "supported_tests", None)
        if tests:
            lines.append("Commanded-test IDs supported (DM10): "
                         + ", ".join(str(t) for t in tests)
                         + "  (IDs are manufacturer-assigned; OpenTruck "
                           "does not run them)")
        frames = getattr(m, "freeze_frames", None)
        if frames:
            first = frames[0]
            dtc = first.get("dtc")
            head = ("Freeze frame (DM4): %d record(s)" % len(frames)
                    if len(frames) > 1 else "Freeze frame (DM4)")
            if dtc is not None and dtc.spn:
                head += " - SPN %d / FMI %d" % (dtc.spn, dtc.fmi)
            if first.get("engine_speed"):
                head += ", engine %s rpm" % first["engine_speed"]
            lines.append(head)
        results = getattr(m, "test_results", None)
        if results:
            shown = ", ".join("test %d: %s" % (t["tid"], t["result"])
                               for t in results[:3])
            extra = " (+%d more)" % (len(results) - 3) if len(results) > 3 else ""
            lines.append("Test results (DM8): " + shown + extra)
        # UDS on the same 29-bit bus: the Annex C identification block and the
        # ECU's 19 02 DTC store, when the one-shot sweep got an answer from
        # this address. Same renderer the light-duty OBD scan uses.
        info = self._uds_modules.get(key) if key < J1708_KEY_BASE else None
        if info is not None:
            lines.append("")
            lines.append(self._uds_tooltip(info))
        return "\n".join(lines)

    # ----------------------------------------------------- log playback --- #
    def _build_player(self) -> None:
        """Player box at the BOTTOM of the left panel: play / pause / stop,
        a Loop checkbox, timer and progress bar, with an X to close it.

        Built in code and appended to the left panel's layout so the .ui file
        stays exactly as designed. It takes only the height it
        needs (Maximum vertical policy), so showing it shortens the component
        list above rather than squeezing the Vehicle panel or stretching when
        the window grows.

        Hidden until a log is loaded; there is no player for a live vehicle.
        """
        box = QFrame(self.win)
        box.setObjectName("playbackBox")
        box.setSizePolicy(QSizePolicy.Policy.Preferred,
                          QSizePolicy.Policy.Maximum)
        lay = QVBoxLayout(box)
        lay.setContentsMargins(6, 4, 6, 6)
        lay.setSpacing(3)

        # Header: title left, close button (X) in the top-right corner.
        header = QHBoxLayout()
        header.setSpacing(4)
        self.lbl_play_title = QLabel("Log Playback")
        font = self.lbl_play_title.font()
        font.setBold(True)
        self.lbl_play_title.setFont(font)
        title = self.lbl_play_title
        self.btn_close_play = QToolButton()
        self.btn_close_play.setText("\u00d7")          # multiplication sign = X
        self.btn_close_play.setAutoRaise(True)
        self.btn_close_play.setFixedSize(18, 18)
        self.btn_close_play.setToolTip("Close and stop the playback")
        self.btn_close_play.setStyleSheet(
            "QToolButton { color: #e0e0e0; border: none; }"
            "QToolButton:hover { color: #ffffff; background-color: #3a3a3a;"
            " border-radius: 2px; }")
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(self.btn_close_play)
        lay.addLayout(header)

        # Transport icons are VECTOR-drawn (PlayerSymbolButton): the media
        # Unicode code points depend on the installed fonts and rendered
        # tiny/emoji, while these look the same everywhere and recolour with
        # the player state.
        controls = QHBoxLayout()
        controls.setSpacing(4)
        # Record button: white while idle (click = Tools > Logging) and red
        # while a log is being written, when it replaces play/pause/loop.
        self.btn_record = PlayerSymbolButton("record")
        self.btn_record.setToolTip("Start a log (opens Logging...)")
        self.btn_play = PlayerSymbolButton("play")
        self.btn_pause = PlayerSymbolButton("pause")
        self.btn_stop = PlayerSymbolButton("stop")
        self.btn_loop = PlayerSymbolButton("loop")
        self.btn_loop.setChecked(True)          # loop by default
        for btn in (self.btn_record, self.btn_play, self.btn_pause,
                    self.btn_stop, self.btn_loop):
            controls.addWidget(btn)
        self.btn_pause.setEnabled(False)
        controls.addStretch(1)
        lay.addLayout(controls)

        # Progress bar + elapsed/total timer.
        progress_row = QHBoxLayout()
        progress_row.setSpacing(6)
        self.play_progress = SeekProgressBar()
        self.play_progress.setRange(0, 1000)
        self.play_progress.setTextVisible(False)
        self.play_progress.setFixedHeight(12)
        self.play_progress.setToolTip("Click or drag to skip through the log")
        self.lbl_play_time = QLabel("00:00 / 00:00")
        self.lbl_play_time.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        progress_row.addWidget(self.play_progress, 1)
        progress_row.addWidget(self.lbl_play_time)
        lay.addLayout(progress_row)

        box.setVisible(False)
        self.play_box = box
        self._paint_player_state()
        self._sync_loop_style()

        vehicle_box = self.win.findChild(QGroupBox, "vehicleGroupBox")
        if vehicle_box is not None:
            # Keep the identity panel at its natural height: showing the
            # player must take room from the component list above it, not
            # squeeze the vehicle labels or leave a stretched empty box.
            vehicle_box.setSizePolicy(QSizePolicy.Policy.Preferred,
                                      QSizePolicy.Policy.Maximum)
        parent_layout = (vehicle_box.parentWidget().layout()
                         if vehicle_box is not None else None)
        if parent_layout is not None:
            parent_layout.addWidget(box)   # bottom of the left panel

    def _choose_log_file(self) -> None:
        """File > Load Log File: pick a raw capture or a Start Logging CSV."""
        start = _log_root()
        path, _ = QFileDialog.getOpenFileName(
            self.win, "Load log file", start,
            "Log files (*.log *.txt *.csv);;"
            "Raw captures (*.log *.txt);;"
            "Live-data logs (*.csv);;All files (*)")
        if path:
            self._load_log_file(path)

    def _load_log_file(self, path: str) -> None:
        """Open a saved log in the player (raw capture or CSV).

        Both formats Tools produces are accepted:

        * a raw capture (Developer > Start Capture / Start Logging's raw
          side, ``.log``) is replayed frame by frame through the normal
          session, so modules, identification, fault codes and live data all
          come back to life in file order at the recorded speed;
        * a Tools > Start Logging ``.csv`` is replayed as a timeline of live
          readings (the rows it contains), with the progress bar and timer
          following its recorded timestamps.
        """
        if not os.path.isfile(path):
            QMessageBox.warning(self.win, "Load Log File",
                                "That file could not be found.")
            return
        # A live vehicle (or an OBD session) owns the screen: do not replace
        # it without asking. An earlier playback is simply replaced.
        live = (self._source_kind not in ("replay", "csvlog")
                and (self._thread is not None
                     or self._obd_thread is not None))
        if live:
            answer = QMessageBox.question(
                self.win, "Load Log File",
                "Loading a log file will disconnect the vehicle.\n\n"
                "Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
        if (self._thread is not None or self._obd_thread is not None
                or self._csv_play is not None):
            self._disconnect()
        self._clear_screen()
        # Large captures/CSVs are scanned on the GUI thread; show that the app
        # is working rather than looking frozen.
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            if path.lower().endswith(".csv"):
                self._start_csv_playback(path)
            else:
                self._start_capture_playback(path)
        finally:
            QApplication.restoreOverrideCursor()

    def _start_capture_playback(self, path: str) -> None:
        self._source_kind = "replay"
        self._replay_path = path
        self._set_activity("connect", "loading the log file...")
        self.lbl_activity.repaint()
        try:
            ok = self._connect()
        except Exception as exc:              # noqa: BLE001 - report in the UI
            self._stop_playback()
            self._set_activity("connect", "")
            QMessageBox.warning(
                self.win, "Load Log File",
                "Could not play that log file.\n\n"
                "It is not a raw capture OpenTruck can replay, or it is "
                "empty.\n\n(%s)" % exc)
            return
        if not ok:
            self._stop_playback()
            self._set_activity("connect", "")

    def _start_csv_playback(self, path: str) -> None:
        try:
            events, modules, duration_ms = self._read_live_log_csv(path)
        except Exception as exc:              # noqa: BLE001 - report in the UI
            QMessageBox.warning(self.win, "Load Log File",
                                "Could not read the log file:\n\n%s" % exc)
            return
        if not events:
            QMessageBox.warning(
                self.win, "Load Log File",
                "The log file has no live-data rows to play.\n\n"
                "Choose a .csv written by Tools > Start Logging, or a raw "
                "capture .log.")
            return
        self._source_kind = "csvlog"
        self._replay_path = None
        self._csv_play = {
            "path": path,
            "clock": PlaybackClock(duration_ms=max(duration_ms, 1.0)),
            "events": events,
            "offsets": [event[0] for event in events],
            "i": 0,
            "values": {},
            "modules": modules,
            "selected": next(iter(modules), None),
        }
        self._play_clock = self._csv_play["clock"]
        self._play_clock.loop = self.btn_loop.isChecked()
        self._play_state = "playing"
        self.play_box.setVisible(True)
        self._rebuild_csv_components()
        self._set_connected(True)
        self._refresh_live_data()
        self._refresh_player()
        self._sync_loop_style()
        self._notice("Playing " + os.path.basename(path))

    @staticmethod
    def _read_live_log_csv(path: str):
        """Parse a Tools > Start Logging CSV into a replayable timeline.

        Returns ``(events, modules, duration_ms)``: events are
        ``(offset_ms, module, parameter, value, unit)`` in file order, modules
        maps every module label to its parameters in first-seen order. The
        timestamps are wall clock as logged; playback uses offsets from the
        first row and the recorded values (already in the user's units).
        """
        import csv as _csv

        events: list = []
        modules: dict[str, list[str]] = {}
        # Module/parameter/unit repeat on every row; share one string object
        # for each so a multi-hour log stays compact.
        shared: dict[str, str] = {}

        def _s(text: str) -> str:
            return shared.setdefault(text, text)

        first = None
        last = None
        with open(path, "r", encoding="utf-8", errors="replace",
                  newline="") as fh:
            for row in _csv.reader(fh):
                if len(row) < 5 or row[0].strip().lower() == "timestamp":
                    continue
                stamp, module, param, value, unit = row[:5]
                when = None
                for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                    try:
                        when = datetime.strptime(stamp.strip(), fmt)
                        break
                    except ValueError:
                        continue
                if when is None:
                    continue
                if first is None:
                    first = when
                last = when
                offset = (when - first).total_seconds() * 1000.0
                module, param, unit = _s(module), _s(param), _s(unit)
                events.append((offset, module, param, value, unit))
                if param not in modules.setdefault(module, []):
                    modules[module].append(param)
        if not events or first is None or last is None:
            return [], {}, 0.0
        return events, modules, (last - first).total_seconds() * 1000.0

    def _rebuild_csv_components(self) -> None:
        play = self._csv_play
        self.component_list.blockSignals(True)
        self.component_list.clear()
        for label in (play["modules"] if play else {}):
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, ("csv", label))
            item.setToolTip("Recorded live data (Start Logging CSV)")
            self.component_list.addItem(item)
        self.component_list.blockSignals(False)
        if self.component_list.count():
            self.component_list.setCurrentRow(0)

    def _active_clock(self):
        if self._csv_play is not None:
            return self._csv_play["clock"]
        return self._play_clock

    def _paint_player_state(self) -> None:
        """Colour the transport buttons for the current player state: the
        active control is green (playing), yellow (paused) or red (stopped);
        the others return to the plain theme style."""
        state = getattr(self, "_play_state", "stopped")
        if getattr(self, "_painted_state", None) == state:
            return                 # styled already - no re-polish every tick
        self._painted_state = state
        self.btn_play.set_icon_color(
            self._COLOR_PLAYING if state == "playing" else self._COLOR_IDLE)
        self.btn_pause.set_icon_color(
            self._COLOR_PAUSED if state == "paused" else self._COLOR_IDLE)
        self.btn_stop.set_icon_color(
            self._COLOR_STOPPED if state == "stopped" else self._COLOR_IDLE)

    def _sync_loop_style(self) -> None:
        """The loop icon is green while looping is on, idle grey off."""
        self.btn_loop.set_icon_color(
            self._COLOR_PLAYING if self.btn_loop.isChecked()
            else self._COLOR_IDLE)

    def _play_log(self) -> None:
        if self._recording_kind is not None:
            return                     # play/pause do nothing while recording
        clock = self._active_clock()
        if clock is None:
            return
        if clock.finished:
            self._restart_playback()
        clock.resume()
        self._play_state = "playing"
        self._paint_player_state()
        self._refresh_player()

    def _pause_log(self) -> None:
        if self._recording_kind is not None:
            return
        clock = self._active_clock()
        if clock is not None:
            clock.pause()
            self._play_state = "paused"
        self._paint_player_state()
        self._refresh_player()

    def _on_record_clicked(self) -> None:
        """Record button: open Tools > Logging when a vehicle is connected."""
        if self._recording_kind is not None:
            return
        if self._source is None and self._obd_state is None:
            QMessageBox.information(self.win, "Logging",
                                    "Connect to a vehicle first.")
            return
        self._show_logging_dialog()

    def _seek_playback(self, value: int) -> None:
        """Progress-bar click: jump the playhead to that point in the log."""
        if self._recording_kind is not None:
            return
        clock = self._active_clock()
        if clock is None:
            return
        duration = float(clock.duration_ms or 0.0)
        if duration <= 0:
            return
        span = max(1, self.play_progress.maximum())
        target = duration * min(max(value, 0), span) / span
        if self._csv_play is not None:
            self._seek_csv_playback(target)
        else:
            seek = getattr(self._combined, "seek_ms", None)
            if seek is not None:
                seek(target)
            clock.seek_ms(target)
        self._play_state = "paused" if clock.paused else "playing"
        self._paint_player_state()
        self._refresh_player()

    def _seek_csv_playback(self, target_ms: float) -> None:
        """Rebuild the CSV values at `target_ms` and move its playhead."""
        play = self._csv_play
        if play is None:
            return
        offsets = play.get("offsets") or []
        index = bisect.bisect_right(offsets, target_ms)
        values: dict = {}
        for _off, label, param, value, unit in play["events"][:index]:
            values.setdefault(label, {})[param] = (value, unit)
        play["i"] = index
        play["values"] = values
        play["clock"].seek_ms(target_ms)
        self._last_live_sig = None
        self._refresh_live_data()
        self._graph_tick()

    def _stop_log(self) -> None:
        """Stop the playback and rewind to the first frame (box stays open);
        while a log is being written, Stop ends the recording instead."""
        if self._recording_kind is not None:
            self._stop_recording()
            return
        if self._csv_play is not None:
            self._csv_play["i"] = 0
            self._csv_play["values"] = {}
            clock = self._csv_play["clock"]
            clock.restart()
            clock.pause()
            self._refresh_live_data()
            self._graph_tick()
        else:
            restart = getattr(self._combined, "restart", None)
            if restart is not None:
                restart()             # rewinds the file and restarts the clock
            if self._play_clock is not None:
                self._play_clock.pause()
        self._play_state = "stopped"
        self._paint_player_state()
        self._refresh_player()

    def _close_log_playback(self) -> None:
        """The X on the player: close it and stop playback OR recording."""
        if self._recording_kind is not None:
            self._stop_recording()
            return
        if (self._thread is not None or self._obd_thread is not None
                or self._csv_play is not None):
            self._disconnect()
        else:
            self._stop_playback()

    def _on_loop_toggled(self, on: bool) -> None:
        self._sync_loop_style()
        if self._recording_kind is not None:
            return
        clock = self._active_clock()
        if clock is None:
            return
        clock.loop = bool(on)
        # Turning Loop on after the end starts the file over immediately.
        if on and clock.finished:
            self._restart_playback()
            self._refresh_player()

    def _restart_playback(self) -> None:
        """Play after the end (or loop toggled on): back to the first frame."""
        self._play_state = "playing"
        if self._csv_play is not None:
            self._csv_play["i"] = 0
            self._csv_play["values"] = {}
            self._csv_play["clock"].restart()
            self._refresh_live_data()
            self._graph_tick()
            return
        restart = getattr(self._combined, "restart", None)
        if restart is not None:
            restart()
        elif self._play_clock is not None:
            self._play_clock.restart()

    def _refresh_player(self) -> None:
        if not hasattr(self, "play_progress"):
            return
        if self._recording_kind is not None:
            elapsed = (time.monotonic() - self._record_started) * 1000.0
            self.lbl_play_time.setText("REC %s" % _fmt_clock_ms(elapsed))
            self.btn_record.set_icon_color(self._COLOR_RECORDING)
            self.btn_stop.setEnabled(True)
            self.btn_play.setEnabled(False)
            self.btn_pause.setEnabled(False)
            self.btn_loop.setEnabled(False)
            self.play_progress.setValue(0)     # stationary while recording
            return
        clock = self._active_clock()
        if clock is None:
            return
        self.play_progress.setEnabled(True)
        duration = float(clock.duration_ms or 0.0)
        elapsed = clock.elapsed_ms()
        if clock.finished:
            elapsed = duration
        elapsed = min(max(elapsed, 0.0), duration)
        self.play_progress.setValue(
            int(1000.0 * elapsed / duration) if duration > 0 else 0)
        self.lbl_play_time.setText("%s / %s" % (
            _fmt_clock_ms(elapsed), _fmt_clock_ms(duration)))
        if clock.finished and self._play_state == "playing":
            self._play_state = "finished"
        self._paint_player_state()
        self.btn_record.set_icon_color(self._COLOR_IDLE)
        playing = (not clock.paused) and (not clock.finished)
        self.btn_play.setEnabled(not playing)
        self.btn_play.setToolTip(
            "Replay from the start" if clock.finished else "Play")
        self.btn_pause.setEnabled(playing)
        self.btn_stop.setEnabled(True)
        self.btn_loop.setEnabled(True)

    # ------------------------------------------------------ recording --- #
    def _begin_recording_ui(self, kind: str, path: str = "") -> None:
        """Turn the player box into the recording indicator.

        The record icon replaces Play/Pause/Loop and stays red until Stop is
        pressed; the timer counts recording time and the progress bar runs as
        a busy indicator (a recording has no known duration).
        """
        self._recording_kind = kind
        self._record_started = time.monotonic()
        self._play_clock = None
        self._csv_play = None
        self._play_state = "stopped"
        self.lbl_play_title.setText("Logging")
        self.play_box.setVisible(True)
        self.btn_record.setVisible(True)
        self.btn_record.set_icon_color(self._COLOR_RECORDING)
        self.btn_play.setVisible(False)
        self.btn_pause.setVisible(False)
        self.btn_loop.setVisible(False)
        self.btn_stop.setVisible(True)
        self.btn_stop.set_icon_color(self._COLOR_IDLE)
        # A recording has no known duration: keep the bar stationary at zero
        # (no busy animation) while the REC timer counts up.
        self.play_progress.setRange(0, 1000)
        self.play_progress.setValue(0)
        self.play_progress.setEnabled(False)  # not seekable while recording
        self.lbl_play_time.setText("REC 00:00")
        self._painted_state = None
        self._refresh_player()
        self._notice(("Logging to " + path) if path else "Logging started")
        # A log started mid-session would otherwise miss the identification
        # exchange: re-run it now that the recorder is open.
        self._rerun_identity_scan()

    def _stop_recording(self) -> None:
        """Stop whatever log is being written (CSV or full-spectrum raw)."""
        kind = self._recording_kind
        if kind is None:
            return
        self._recording_kind = None
        if kind == "csv":
            self._stop_csv_logging()
        else:
            self._stop_raw_capture()
        self._reset_player_widget()
        self._notice("Logging stopped")

    def _reset_player_widget(self) -> None:
        """Return the box to its idle playback shape (hidden)."""
        self._recording_kind = None
        self._play_state = "stopped"
        if not hasattr(self, "play_box"):
            return
        self.lbl_play_title.setText("Log Playback")
        self.play_box.setVisible(False)
        self.play_progress.setRange(0, 1000)
        self.play_progress.setValue(0)
        self.play_progress.setEnabled(True)
        self.lbl_play_time.setText("00:00 / 00:00")
        self.btn_record.setVisible(True)
        for btn in (self.btn_play, self.btn_pause, self.btn_stop,
                    self.btn_loop):
            btn.setVisible(True)
        self.btn_play.setEnabled(True)
        self.btn_pause.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.btn_loop.setEnabled(True)
        self.btn_loop.setChecked(True)         # loop on by default
        self._sync_loop_style()
        self.btn_play.set_icon_color(self._COLOR_IDLE)
        self.btn_pause.set_icon_color(self._COLOR_IDLE)
        self.btn_stop.set_icon_color(self._COLOR_IDLE)
        self.btn_record.set_icon_color(self._COLOR_IDLE)
        self._painted_state = None

    def _stop_playback(self) -> None:
        """Hide the player and drop its timeline (disconnect / new log)."""
        self._csv_play = None
        self._play_clock = None
        self._activity.pop("playback", None)
        self._reset_player_widget()

    def _refresh_csv_playback(self) -> None:
        """Advance a Start Logging CSV timeline to the playhead."""
        play = self._csv_play
        if play is None or play["clock"].finished:
            return
        clock = play["clock"]
        events = play["events"]
        i = play["i"]
        elapsed = clock.elapsed_ms()
        changed = False
        while i < len(events) and events[i][0] <= elapsed:
            _off, label, param, value, unit = events[i]
            play["values"].setdefault(label, {})[param] = (value, unit)
            i += 1
            changed = True
        play["i"] = i
        if i >= len(events):
            if clock.loop:
                play["i"] = 0
                play["values"] = {}
                clock.restart()
                changed = True
            else:
                clock.finished = True
                self._play_state = "finished"
                self._paint_player_state()
        if changed:
            self._refresh_live_data()
            self._graph_tick()

    # ---------------------------------------------------------- connect --- #
    def _toggle_connect(self) -> None:
        if (self._thread is not None or self._obd_thread is not None
                or self._csv_play is not None):
            self._disconnect()
        else:
            self._show_connection_dialog()

    def _show_connection_dialog(self) -> None:
        from rp1210 import list_adapters, protocol_options

        def enumerate_choices() -> tuple[list, list, list]:
            """Fresh enumeration for the dialog: called at open, by the
            dialog's Refresh button and by its 3 s timer. Returns
            (adapters, elm_ports, cdl_codes)."""
            adapters = list_adapters(log=False)
            # Which adapters can speak the Cat Data Link (only CAT-family
            # vendor INIs declare a 'CAT' protocol for their devices). A
            # CAT-family adapter's NORMAL connect already opens the CDL
            # channel along with J1939/J1708 (all buses at once), so a
            # separate CDL-only entry is shown ONLY when the user forces
            # "one connection at a time" in Preferences - in that mode J1939
            # keeps the single client, and the CDL-only entry is the one way
            # to reach the machine controllers.
            cdl_codes: list[str] = []
            if single_client_forced():
                for a in adapters:
                    try:
                        if any(p.split(":", 1)[0].strip().upper() == "CAT"
                               for p in protocol_options(a.ini_path, a.device_id)):
                            cdl_codes.append(a.code)
                    except Exception:      # noqa: BLE001 - dialog must open
                        pass
            # Serial OBD adapters (ELM327 family) are listed from the ports
            # Windows reports. Enumeration is registry-only (no probing
            # here), so opening the dialog stays instant; the adapter is
            # identified during connect.
            #
            # EVERY present serial port is offered, not just the ones whose
            # USB bridge chip we recognise: a clone on an unknown
            # CH34x/CP210x/FTDI variant, or one whose driver names it
            # something private, must still be selectable on a machine we
            # have never seen. Known bridges are listed first; the connect
            # attempt is what actually identifies the adapter (ATZ/ATI), so
            # a wrong guess costs one failed connect.
            elm_ports: list = []
            try:
                # Only ports Windows has registered *now*: an unplugged
                # adapter leaves its registry entry behind, and offering
                # phantom ports is worse than offering none.
                cands = [c for c in list_candidates(likely_only=False)
                         if c.present]
                cands.sort(key=lambda c: not c.likely)  # stable: COM order
                elm_ports = [(c.port, _elm_port_label(c)) for c in cands]
                return adapters, elm_ports, cdl_codes
            except Exception:  # noqa: BLE001 - serial detection must not block
                return adapters, [], cdl_codes

        adapters, elm_ports, cdl_codes = enumerate_choices()
        dlg = ConnectionDialog(
            self.win, adapters,
            last_source=last_source(),
            on_connect=self._connect_from_selection,
            elm_ports=elm_ports,
            cdl_codes=cdl_codes,
            refresh=enumerate_choices,
        )
        dlg.exec()

    def _make_source(self):
        if self._source_kind == "rp1210":
            from rp1210 import get_adapter, list_adapters
            if self._rp1210_code:
                a = get_adapter(self._rp1210_code)
                if a is not None:
                    return self._rp1210_source(a)
            adapters = list_adapters()
            if adapters:
                return self._rp1210_source(adapters[0])
            raise RuntimeError("No compatible RP1210 adapter found.")
        if self._source_kind == "replay":
            # File > Load Log File: one source replays every bus the capture
            # carries (J1939 + J1708 + CDL) in real time through the shared
            # playback clock, instead of handing J1939 lines over as fast as
            # the disk delivers them.
            if not self._replay_path:
                raise RuntimeError("No log file was selected.")
            source = ReplayLogSource(self._replay_path)
            self._play_clock = source.clock
            return source
        return CombinedSource([("j1939", SimulatorSource())])

    def _rp1210_source(self, a) -> CombinedSource:
        """Build the multi-protocol source for adapter `a`: J1939 (the write /
        request target) plus J1708 (listen-only, so we surface J1587 modules too).
        J1708 is optional — if the adapter can't open it, the J1939 link still
        works.

        A 32-bit-only driver (`a.dll_path` empty, `a.bridge_dll` set) is driven
        through the out-of-process `BridgedRP1210Source`."""
        # Remember the adapter so the capture-time raw-CAN channel can build
        # a client for it later (see _open_capture_channel).
        self._rp1210_adapter = a

        # A pinned rate from the silent-bus retry path wins over the INI's
        # automatic form; everything else (J1708) is untouched.
        j1939_protocol = self._protocol_override or a.protocol
        # Tie the chosen adapter to its inventory entry in the support log: the
        # inventory lists everything installed, this says which one the user
        # picked, which DLL drives it (64-bit in-process or 32-bit bridge) and
        # which protocol string is being attempted.
        connectlog.write(
            "selected adapter: %s [%s] driver=%s protocol=%s device=%s"
            % (a.name, a.code,
               a.dll_path or ("32-bit bridge: " + (a.bridge_dll or "missing")),
               j1939_protocol, a.device_id))

        def build(protocol, passive=False):
            return self._rp1210_client(protocol, passive)

        # The Cat Data Link protocol string, when this adapter declares one
        # for the device (CAT-family adapters only).
        cat = self._cat_protocol(a)

        if self._rp1210_cdl:
            # Cat Data Link mode: the CDL client IS the connection (the
            # machine controllers never appear on J1939). The active poll
            # (identity + fault codes) runs on this client - read requests
            # only, wire-verified framing (modules/cdl.py).
            if cat is not None:
                connectlog.write(
                    "adapter %s: Cat Data Link mode (protocol %r) - one "
                    "client, listen-only; J1939 is NOT opened" % (a.code, cat))
                return CombinedSource([("cdl", build(cat))], exclusive=True)
            # Not declared (the dialog only offers CDL when it is): fall
            # through to the normal J1939 connect rather than failing hard.
            connectlog.write(
                "adapter %s: Cat Data Link requested but the INI declares "
                "no CAT protocol - falling back to J1939" % a.code)

        # One connection at a time when the user forces it in Preferences, or
        # for a driver that declares no multi-client RP1210 revision AND is
        # not one we have live-verified. The CA3 was the reason for the
        # conservative guess - but it is DISPROVEN: live
        # 2026-11-13, a CA3 served THREE simultaneous clients (J1939 + J1708 +
        # CAT), all delivering data. So a CAT-family adapter now connects on
        # EVERY bus it declares - a CAT machine broadcasts its engine on
        # J1939, its machine controllers on the Cat Data Link, and (older
        # machines) ATA J1587 on J1708 - and hearing all three at once is the
        # whole point of the tool. Non-CAT drivers with no declared revision
        # keep the one-at-a-time behaviour (no evidence about them yet).
        forced = single_client_forced()
        single = forced or (bool(getattr(a, "single_client", False))
                           and cat is None)
        self._exclusive_connect = single    # always reset, never inherited
        if single:
            connectlog.write(
                "adapter %s: ONE connection at a time (%s) - J1939 first, "
                "J1708%s as the fallback. The raw-CAN wire view is not "
                "available on a single-session adapter; a capture contains "
                "the J1939/J1708 views."
                % (a.code, "forced in Preferences" if forced
                   else "driver declares no multi-client RP1210 revision",
                   " + Cat Data Link" if cat is not None else ""))
            channels = [("j1939", build(j1939_protocol)),
                        ("j1708", build(a.j1708_protocol))]
            if self._j1708_first:
                # A J1587-only vehicle (a pre-J1939 truck on a 6-pin plug)
                # never answers on J1939, and the adapter cannot tell us the
                # CAN bus is dead - it accepts the client and reports rc 0.
                channels = [channels[1], channels[0]]
                connectlog.write(
                    "adapter %s: single-client mode - opening the J1708 client "
                    "FIRST (the J1939 client opened but heard nothing on the "
                    "last attempt)" % a.code)
            if cat is not None:
                channels.append(("cdl", build(cat)))
            return CombinedSource(channels, exclusive=True)

        # Multi-client connect. J1939 is the write/request target (every
        # identification request goes there); J1708 hears ATA J1587 modules;
        # on a CAT-family adapter the Cat Data Link channel hears the machine
        # controllers. The raw-CAN wire-view client is deliberately NOT opened
        # here - it exists solely so Developer > Start Capture can record the
        # undecoded wire, so it is opened on demand when a capture starts and
        # closed when it stops (see _open_capture_channel).
        channels = [("j1939", build(j1939_protocol)),
                    ("j1708", build(a.j1708_protocol))]
        if cat is not None:
            channels.append(("cdl", build(cat)))
            connectlog.write(
                "adapter %s: CAT-family adapter - listening on ALL buses it "
                "declares: J1939 + J1708 + Cat Data Link (CA3 multi-client "
                "wire-proven 2026-11-13)" % a.code)
        else:
            connectlog.write(
                "adapter %s: two clients at connect (J1939 + J1708); the "
                "raw-CAN wire-view client opens only while a capture runs"
                % a.code)
        return CombinedSource(channels)

    @staticmethod
    def _cat_protocol(a):
        """The adapter's Cat Data Link ('CAT') protocol string, None if absent.

        Only CAT-family adapters declare it (their vendor INIs list 'CAT' for
        the devices that speak it), so this doubles as the CAT-family test.
        """
        try:
            from rp1210 import protocol_options
            return next((p for p in protocol_options(a.ini_path, a.device_id)
                         if p.split(":", 1)[0].strip().upper() == "CAT"), None)
        except Exception:              # noqa: BLE001 - never block a connect
            return None

    def _attach_connect_progress(self, source) -> None:
        """Route the connect's step-by-step progress to the activity line.

        The RP1210 sources invoke progress(text) at every real step (client
        open, filters, address claim) and CombinedSource narrates each
        channel. connect() runs synchronously on the GUI thread, so the
        callback paints directly - no signal hop, no thread risk. The texts
        land in the 'connect' activity part; once connect() returns, the
        waiting-for-data logic takes that part over.
        """
        def step(text: str) -> None:
            self._set_activity("connect", text)
            self.lbl_activity.repaint()

        def walk(src) -> None:
            if hasattr(src, "progress"):
                src.progress = step
            for sub in getattr(src, "_sources", []):
                # CombinedSource holds (name, source) pairs - walk the sources.
                walk(sub[1] if isinstance(sub, tuple) else sub)

        walk(source)

    def _warn_blocked_usb_driver(self, code: str) -> None:
        """Pre-connect warning when Windows refuses a CAT adapter's USB driver.

        The CAT Comm Adapter 3's USB driver is a 2016-era FTDI binary that
        Windows 11 Memory Integrity (HVCI, auto-ON on clean 24H2+ installs)
        refuses to load - the connect then fails with rc 142 "hardware not
        responding" no matter how the cable is seated. Saying it BEFORE the
        attempt saves the user the failed round trip; the connect error and
        Check Adapter carry the same text if it is missed. Live case:
        2026-11-13.
        """
        if getattr(self, "_usb_warned_code", None) == code:
            return   # one warning per adapter per session; retries aren't nagged
        try:
            from rp1210 import get_adapter, usb_driver_problems
            a = get_adapter(code)
            if a is None or "caterpillar" not in a.name.lower():
                return
            findings = usb_driver_problems()
            if not findings:
                return
            self._usb_warned_code = code
            QMessageBox.warning(
                self.win, "Windows is blocking the adapter",
                "Windows has refused to load this adapter's driver:\n\n"
                + "\n\n".join(findings)
                + "\n\nOpenTruck will still try to connect.")
        except Exception:      # noqa: BLE001 - a warning must never break a connect
            pass

    def _connect_from_selection(self, kind: str, arg: Optional[str]) -> bool:
        """Receive the dialog's choice (kind in {'rp1210','sim','replay'}).
        Returns True when the connection opened (so the dialog closes)."""
        # A user-chosen connect always starts from the adapter's own protocol
        # form, never with a rate left pinned by a previous silent-bus retry.
        self._protocol_override = None
        self._baud_retries = []
        self._j1708_first = False
        if kind == "rp1210":
            self._source_kind = "rp1210"
            self._rp1210_code = arg
            self._rp1210_cdl = False
            self._replay_path = None
            set_last_source(arg)
            self._warn_blocked_usb_driver(arg)
        elif kind == "rp1210_cdl":
            # Same adapter, Cat Data Link client (machine controllers). The
            # adapter's own connect path builds the CDL-only source.
            self._source_kind = "rp1210"
            self._rp1210_code = arg
            self._rp1210_cdl = True
            self._replay_path = None
            set_last_source(f"cdl:{arg}")
            self._warn_blocked_usb_driver(arg)
        elif kind == "elm":
            self._source_kind = "elm"
            self._replay_path = None
            self._elm_port = arg
            set_last_source(f"elm:{arg}")
        else:
            self._source_kind = "sim"
            self._replay_path = None
            set_last_source("sim")
        return self._connect()

    def _connect(self) -> bool:
        self._set_connected(False)               # stay red until fully connected
        # A serial ELM327 adapter has no J1939/J1708 side at all: there is no
        # FrameSource to open, so go straight into OBD-II mode. That is the same
        # destination the RP1210 path reaches when the heavy-duty bus turns out
        # to be silent and an OBD-II vehicle answers instead.
        if self._source_kind == "elm":
            self.session = CombinedSession()
            self._source = None
            self._logger = None
            self._first_frame_seen = False
            self._obd_tried = True       # no RP1210 fallback on this path
            self._obd_probing = True
            self.btn_connect.setText("Disconnect")
            self.act_connect_menu.setText("Disconnect")
            self._label(self.lbl_conn, "Connecting...")
            self._led(self.led_j1939, "J1939", "#c0392b")
            self._led(self.led_j1708, "J1708", "#c0392b")
            self._led(self.led_cdl, "CDL", "#c0392b")
            self._led(self.led_obd, "OBD", "#c0392b")
            self._notice(
                f"Connecting to ELM327 on {self._elm_port}...")
            # The probing status lives in the 'obd' activity part (kept
            # current by _refresh_activity); seed it here so the line shows
            # something from the very first click, not 250 ms later.
            self._set_activity("obd",
                               "OBD-II (ELM327): probing for the vehicle "
                               "- no answer yet")
            self.lbl_activity.repaint()   # paint before the blocking connect
            self._start_obd(None, kind="elm", port=self._elm_port)
            return True
        source = None
        self._connect_started = time.time()
        self._j1939_rate = None
        if self._source_kind == "replay":
            self._set_activity("connect", "loading the log file...")
        else:
            self._set_activity("connect",
                               "connecting: opening adapter clients")
        self.lbl_activity.repaint()   # paint before the blocking adapter-connect
        if not self._log_started:
            # Once per run: which build produced this file. A log arriving from
            # a customer is worthless if we cannot tell whether it came from the
            # build that contains the fix we are asking them to test.
            self._log_started = True
            connectlog.write("=== OpenTruck %s starting (log: %s) ==="
                             % (full_version(), connectlog.path()))
            # Windows security state belongs in a support log: on a Smart App
            # Control machine an unsigned installer/app is blocked with no
            # prompt, and the log should say so before anyone blames the app.
            try:
                from updater import smart_app_control_state
                connectlog.write("security: Smart App Control=%s"
                                 % smart_app_control_state())
            except Exception:              # noqa: BLE001 - logging is best effort
                pass
        connectlog.write("=== connect: kind=%s arg=%s override=%s ==="
                         % (self._source_kind, self._rp1210_code or self._elm_port,
                            self._protocol_override or "-"))
        try:
            source = self._make_source()
            self._attach_connect_progress(source)
            source.connect()                     # synchronous: raise on failure
        except Exception as e:                   # noqa: BLE001
            connectlog.write("CONNECT FAILED: %s: %s"
                             % (type(e).__name__, e))
            if source is not None:
                try:
                    source.close()
                except Exception:                # noqa: BLE001
                    pass
            if self._source_kind != "rp1210":
                raise                            # replay/sim: keep the inline dialog error
            # The PC can't talk to the adapter at all (not enumerated, or the
            # driver rejected ClientConnect / the filter / the address claim).
            # Surface it as a clear popup and keep the connection dialog open.
            QMessageBox.warning(
                self.win, "No Adapter",
                "No adapter is connected.\n\n"
                "OpenTruck couldn't talk to the diagnostic adapter.\n\n"
                f"({e})\n\n"
                "Check the adapter is plugged in, its driver is installed, "
                "and retry.\n\n"
                f"Details were written to:\n{connectlog.path()}")
            return False
        # J1708-only link: J1939 could not be opened (no HS-CAN on the
        # vehicle). Recorded here so the status reads "J1708 only" rather
        # than a bare "Connected" that implies a J1939 bus is being heard.
        self._j1939_error = getattr(source, "j1939_error", "") or ""
        # Which opened buses are still silent? The activity line tracks each
        # until it delivers its first frame ("answer received" below).
        if isinstance(source, CombinedSource):
            self._waiting_buses = {n for n in ("j1939", "j1708", "cdl")
                                   if source.channel_connected(n)}
        else:
            self._waiting_buses = ({"j1939"}
                                   if self._source_kind in ("replay", "sim")
                                   else set())
        self._logger = LoggingSource(source)
        self._source = self._logger
        self._combined = source
        self.session = CombinedSession()
        # The J1939 session needs the live source to answer transport-protocol
        # handshakes (CTS / End-Of-Message-ACK) and to claim its address.
        self.session.j1939.source = self._logger
        self._last_ack_serial = 0
        self._seen_j1939 = False
        self._seen_j1708 = False
        self._seen_cdl = False
        self._uds_tried = False          # one-shot UDS VIN fallback, per connect
        self._uds_engine_tried = False   # one-shot UDS engine-type read, per connect
        self._uds_engine_type = None     # DID 0xF197 answer, per connect
        self._uds_engine_from = None
        self._uds_scan_tried = False     # one-shot UDS ident+DTC sweep, per connect
        self._uds_modules = {}           # j1939 address -> ModuleResult
        self._current_addr = None
        self._last_components = None
        self._last_table_sig = None
        self._live_rows_keys = None
        self.component_list.clear()
        self.codes_table.setRowCount(0)
        self.live_table.setRowCount(0)

        self._thread = QThread(self.win)
        self._worker = FrameReader(self._logger)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.frame.connect(self._on_frame)
        self._worker.error.connect(self._on_error)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.start()

        # CDL active poll: on a CAT adapter with the Cat Data Link open, ask
        # each discovered module for its identity (once) and its fault log
        # (every 10 s). The session paces one transmit per tick; read
        # requests only - clears/writes are NOT wired on this link (the
        # clear command was tested live and did not take).
        self._cdl_poll = None
        if (isinstance(source, CombinedSource)
                and source.channel_connected("cdl")):
            # Through the LOGGER, not the raw combined source: the capture is
            # a tee on all three buses, so the CDL request side has to pass
            # through it or a capture holds the replies with no requests.
            self.session.cdl.set_sender(self._logger.send_cdl)
            self._cdl_poll = QTimer(self.win)
            self._cdl_poll.setInterval(400)
            self._cdl_poll.timeout.connect(self.session.cdl.poll_tick)
            self._cdl_poll.start()
            connectlog.write("CDL active poll: started (identity on demand "
                             "+ fault codes, read requests only)")

        # Do NOT turn the J1939 dot green yet: we only declare the link live
        # once real frames arrive. A dead bus (adapter present but no vehicle)
        # therefore stays red and times out with an error instead of showing a
        # false "Connected".
        self.btn_connect.setText("Disconnect")
        self.act_connect_menu.setText("Disconnect")
        self._label(self.lbl_conn, "Connecting...")
        self._led(self.led_j1939, "J1939", "#c0392b")
        self._led(self.led_j1708, "J1708", "#c0392b")
        self._led(self.led_cdl, "CDL", "#c0392b")
        self._led(self.led_obd, "OBD", "#c0392b")
        self._first_frame_seen = False
        self._frames_seen = {}
        self._first_logged = set()
        self._notice("Connecting... waiting for vehicle data")

        # J1587 modules announce themselves passively, so only J1939 needs the
        # explicit address-claim / DM discovery polling. Requests always go out
        # on the J1939 source; the J1708 listener is receive-only.
        # Claim our own source address on the wire (J1939-81) before any
        # request goes out: RP1210's address-protect command is invisible to
        # the ECUs, and a controller that filters on observed claims will not
        # answer an address it has never seen.
        if self._source_kind == "rp1210":
            self.session.claim_address()
        self._discovery_idx = 0
        self._j1708_ident_tries = 0
        for pgn in (PGN.ADDRESS_CLAIMED, PGN.DM1, PGN.DM2):
            self._request_pgn(pgn)
        self._discovery_timer.start(1000)

        # Arm the connect watchdog only for live RP1210 links: if the adapter
        # connects but no real vehicle is on the bus, we time out and return to
        # the connection dialog. Replay/simulator feed data immediately (or
        # loop) and have no 'dead bus' notion, so they must not time out here.
        if self._source_kind == "rp1210":
            self._obd_tried = False          # each connect gets its own probe
            self._arm_baud_retries()         # silent-bus rates, if any
            self._connect_timeout.start(CONNECT_TIMEOUT_MS)

        # A loaded capture starts playing immediately, with the player box
        # above the vehicle panel driving it (the clock restarts at zero).
        if self._source_kind == "replay":
            self.play_box.setVisible(True)
            if self._play_clock is not None:
                self._play_clock.restart()
                # Loop is on by default; apply it to this new timeline.
                self._play_clock.loop = self.btn_loop.isChecked()
            self._play_state = "playing"
            self._paint_player_state()
            self._sync_loop_style()
            name = os.path.basename(self._replay_path or "log")
            self._label(self.lbl_conn, f"Log playback: {name}")
            self.btn_connect.setText("Stop playback")
            self.act_connect_menu.setText("Stop playback")
            self._refresh_player()
            self._notice(f"Playing {name}")

        return True

    def _show_preferences(self) -> None:
        """Show the preferences dialog and apply settings.
        
        Saves unit preferences to config.json. No vehicle connection required.
        Preferences will be used when live data is displayed.
        """
        # Create the dialog - parent must be a QWidget (not QObject)
        self._pref_dialog = PreferencesDialog(self.win)
        
        # Load saved settings if any
        current = units()
        self._pref_dialog.set_units(current)
        saved_log_dir = log_dir()
        self._pref_dialog.set_log_dir(saved_log_dir)
        self._pref_dialog.set_single_client(single_client_forced())
        self._pref_dialog.set_update_check(update_check_enabled())

        result = self._pref_dialog.exec()
        if result == QDialog.Accepted:
            new_val = self._pref_dialog.get_units()
            set_units(new_val)
            new_log_dir = self._pref_dialog.get_log_dir()
            set_log_dir(new_log_dir or "")
            set_single_client_forced(self._pref_dialog.get_single_client())
            set_update_check_enabled(self._pref_dialog.get_update_check())
            # Re-render live data immediately so a unit change shows on-screen
            # (the 250 ms refresh timer would catch it too, but don't wait).
            self._refresh_live_data()
            self._graph_tick()
            self._notice(f"Preferences saved: {new_val} units")

    # ---------------------------------------------------------- updates --- #
    def _check_for_updates(self, interactive: bool = True) -> None:
        """Ask GitHub's Releases API whether a newer release exists.

        Interactive (Help > Check for Updates) ALWAYS reports a result - up to
        date, update available, or failed - because a manual check that looks
        like it did nothing is indistinguishable from a broken menu item. The
        silent on-launch check only surfaces a dialog when a newer release is
        found.
        """
        self._update_interactive = interactive
        if interactive:
            self._notice("Checking for updates...")
        request = QNetworkRequest(RELEASES_URL)
        # A manual check must never hang silently: give up after 15 s and let
        # the reply's error path report it.
        request.setTransferTimeout(15000)
        self._nam.get(request)

    def _on_update_reply(self, reply) -> None:
        """Handle the GitHub API response for the update check."""
        interactive = self._update_interactive
        try:
            status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
            body = bytes(reply.readAll()).decode("utf-8", errors="replace")
            if status == 404:
                # The releases endpoint 404s while the repo has no published
                # release yet - that is "nothing newer exists", NOT an error.
                if interactive:
                    self._announce_up_to_date(
                        "No release has been published yet, so this is the "
                        "newest version available.")
                return
            if status != 200:
                raise RuntimeError(f"HTTP {status}")
            data = json.loads(body)
            # The list endpoint returns an array; accept a single object too so
            # a cached/older response shape still works.
            releases = data if isinstance(data, list) else [data]
            release = pick_latest_release(releases)
            if release is None:
                if interactive:
                    self._announce_up_to_date(
                        "No release has been published yet, so this is the "
                        "newest version available.")
                return
            tag = release.get("tag_name", "")
            name = release.get("name") or tag
            url = release.get("html_url", "")
            latest = release_tag_version(release)
            self._update_release = release
            if latest is not None and latest > current_version():
                self._announce_update(name, tag, url, latest)
            elif interactive:
                shown = ".".join(str(x) for x in latest) if latest else (tag or name)
                self._announce_up_to_date(
                    f"The latest release is {shown}." if shown else "")
        except Exception as exc:  # noqa: BLE001 - report any failure gracefully
            if interactive:
                self._notice(
                    "Update check failed (offline?)"
                )
                QMessageBox.warning(
                    self.win, "Check for Updates",
                    "Could not check for updates. You may be offline, or the "
                    "GitHub repository is not reachable.\n\n"
                    f"({exc})"
                )
        finally:
            reply.deleteLater()

    def _announce_up_to_date(self, note: str = "") -> None:
        """Tell the user a MANUAL update check found nothing newer."""
        self._notice(
            f"OpenTruck is up to date ({full_version()})")
        box = QMessageBox(self.win)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("Check for Updates")
        box.setText("OpenTruck is up to date.")
        text = f"You are running version {full_version()}"
        if note:
            text += f"\n\n{note}"
        box.setInformativeText(text)
        box.setStandardButtons(QMessageBox.Ok)
        box.exec()

    def _announce_update(self, name: str, tag: str, url: str,
                         latest=None) -> None:
        """Prompt the user about an available update (also used non-interactively)."""
        box = QMessageBox(self.win)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("Update Available")
        label = name if name != tag else f"Version {tag}"
        box.setText(f"An update to OpenTruck is available: {label}")
        new_ver = ".".join(str(x) for x in latest) if latest else label
        box.setInformativeText(
            f"You are running {full_version()}; the new version is {new_ver}. "
            "It can be downloaded and installed automatically — OpenTruck "
            "will close, update, and start again.")
        if url:
            box.setDetailedText(f"Download page: {url}")
        install = box.addButton("Download && Install", QMessageBox.AcceptRole)
        download = box.addButton("Open Download Page", QMessageBox.ActionRole)
        box.addButton("Later", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is install:
            self._download_update()
        elif box.clickedButton() is download and url:
            from PySide6.QtGui import QDesktopServices
            from PySide6.QtCore import QUrl
            QDesktopServices.openUrl(QUrl(url))

    # ------------------------------------------------ self-update (Windows) -
    #
    # Flow: download the new OpenTruckSetup-<version>.exe from the GitHub
    # release into a temp folder (progress bar), verify its size against the
    # release metadata, quit this app, then launch the installer elevated
    # (UAC) in silent mode. The installer's [Run] section relaunches OpenTruck
    # automatically after a silent install, so the app comes back on its own.
    def _download_update(self) -> None:
        """Download the installer asset from the latest release, with progress."""
        asset = find_setup_asset(self._update_release or {})
        if asset is None:
            QMessageBox.warning(
                self.win, "Update",
                "The new release does not include a downloadable installer. "
                "Please update from the GitHub releases page.")
            return
        url = asset.get("browser_download_url")
        if not url:
            QMessageBox.warning(self.win, "Update", "Installer download link not found.")
            return
        self._update_expected_size = int(asset.get("size") or 0)
        self._update_expected_sha = asset_sha256(asset)
        self._update_asset_name = asset.get("name") or "OpenTruckSetup.exe"

        import os
        import tempfile
        dest_dir = os.path.join(tempfile.gettempdir(), "OpenTruckUpdate")
        try:
            os.makedirs(dest_dir, exist_ok=True)
            self._update_dest = os.path.join(dest_dir, self._update_asset_name)
            self._update_file = open(self._update_dest, "wb")
        except OSError as exc:
            QMessageBox.warning(self.win, "Update",
                                f"Could not create the download folder:\n{exc}")
            return

        self._update_progress = QProgressDialog(
            f"Downloading {self._update_asset_name}...", "Cancel",
            0, max(self._update_expected_size, 1), self.win)
        self._update_progress.setWindowTitle("Downloading Update")
        self._update_progress.setWindowModality(Qt.WindowModal)
        self._update_progress.setMinimumDuration(0)
        self._update_progress.canceled.connect(self._cancel_update_download)

        reply = self._nam.get(QNetworkRequest(_QUrl(url)))
        self._update_reply = reply
        reply.downloadProgress.connect(self._on_download_progress)
        reply.readyRead.connect(self._on_download_chunk)
        reply.finished.connect(self._on_download_finished)

    def _on_download_progress(self, received: int, total: int) -> None:
        if total > 0:
            self._update_progress.setMaximum(total)
        self._update_progress.setValue(received)

    def _on_download_chunk(self) -> None:
        reply = self._update_reply
        if reply is None:
            return
        self._update_file.write(bytes(reply.readAll()))

    def _cancel_update_download(self) -> None:
        if self._update_reply is not None:
            self._update_reply.abort()

    def _on_download_finished(self) -> None:
        reply, self._update_reply = self._update_reply, None
        self._update_progress.reset()
        self._update_progress.deleteLater()
        try:
            self._update_file.close()
        except OSError:
            pass
        # NOTE: PySide6's QNetworkReply.NetworkError is a plain Python enum,
        # so bool(NoError) is True — never use it in a truthiness check.
        failed = (reply is None
                  or reply.error() != QNetworkReply.NetworkError.NoError)
        if failed:
            # Aborted by the user (dialog Cancel) or a network error.
            try:
                os.remove(self._update_dest)
            except OSError:
                pass
            if (reply is not None
                    and reply.error() != QNetworkReply.NetworkError.OperationCanceledError):
                QMessageBox.warning(
                    self.win, "Update",
                    "The download failed. You can retry from Help > Check for "
                    "Updates, or download the installer manually from the "
                    "releases page.")
            return
        size = os.path.getsize(self._update_dest)
        if self._update_expected_size and size != self._update_expected_size:
            QMessageBox.warning(
                self.win, "Update",
                f"The downloaded installer looks incomplete "
                f"({size:,} of {self._update_expected_size:,} bytes). "
                "Please download it manually from the releases page.")
            return
        # GitHub publishes a sha256 digest for each asset. Verify it before
        # running anything downloaded over the network. Releases uploaded
        # before GitHub added digests simply fall back to the size check.
        if self._update_expected_sha:
            try:
                actual = sha256_file(self._update_dest)
            except OSError as exc:
                QMessageBox.warning(self.win, "Update",
                                    f"Could not verify the download:\n{exc}")
                return
            if actual != self._update_expected_sha:
                try:
                    os.remove(self._update_dest)
                except OSError:
                    pass
                QMessageBox.warning(
                    self.win, "Update",
                    "The downloaded installer failed its SHA-256 check and "
                    "was deleted. Please download it manually from the "
                    "releases page.")
                return
        self._install_update(self._update_dest)

    def _install_update(self, setup_exe: str) -> None:
        """Quit this app and run the downloaded installer (silent, elevated)."""
        # Smart App Control is NOT SmartScreen: in enforcement mode it
        # silently blocks an UNSIGNED installer, with no "Run anyway" button.
        # A validly signed installer from a Trusted Root CA is allowed even
        # with no reputation, so check the signature first: signed releases
        # must NOT get this warning. Detect SAC BEFORE closing the app - the
        # old flow quit first, leaving a closed program with no explanation
        # (field report: background update "just failed").
        signature = authenticode_status(setup_exe)
        if signature == "invalid":
            QMessageBox.warning(
                self.win, "Update",
                "The downloaded installer's digital signature is invalid or "
                "distrusted. It was not run. Please download it manually "
                "from the releases page.")
            return
        sac = smart_app_control_state()
        if sac in ("enforced", "evaluation") and signature != "valid":
            box = QMessageBox(self.win)
            box.setIcon(QMessageBox.Warning)
            box.setWindowTitle("Update may be blocked")
            box.setText(
                "Windows Smart App Control is "
                + ("enforced" if sac == "enforced" else "in evaluation mode")
                + " on this PC.")
            box.setInformativeText(
                "Smart App Control can block an unsigned or unrecognized "
                "installer without showing SmartScreen's \"Run anyway\" "
                "option, so the automatic update may fail silently. "
                "OpenTruck will stay open. Download the installer manually "
                "from the release page; if Windows blocks that too, the "
                "release is not signed yet.")
            open_btn = box.addButton("Open Download Page",
                                     QMessageBox.ActionRole)
            install_btn = box.addButton("Try Anyway", QMessageBox.AcceptRole)
            box.addButton("Cancel", QMessageBox.RejectRole)
            box.exec()
            if box.clickedButton() is open_btn:
                url = (self._update_release or {}).get("html_url")
                if url:
                    from PySide6.QtGui import QDesktopServices
                    from PySide6.QtCore import QUrl
                    QDesktopServices.openUrl(QUrl(url))
                return
            if box.clickedButton() is not install_btn:
                return
        answer = QMessageBox.question(
            self.win, "Install Update",
            "Download complete. Install now?\n\nOpenTruck will close and a "
            "Setup window will show the installation progress (Windows may "
            "ask for permission first). OpenTruck starts again automatically "
            "when the update is finished.")
        if answer != QMessageBox.Yes:
            return
        # Preferred path: hand over to OpenTruckUpdater.exe, which outlives
        # this process and shows the dark splash-style window through the UAC
        # prompt and the install. This app cannot stay open while its files
        # are replaced. The helper is built by build_parallel.py and shipped
        # beside OpenTruck.exe.
        helper = None
        if getattr(sys, "frozen", False):
            base = os.path.dirname(sys.executable)
            for candidate in (
                    os.path.join(base, "OpenTruckUpdater",
                                 "OpenTruckUpdater.exe"),
                    os.path.join(base, "OpenTruckUpdater.exe")):
                if os.path.isfile(candidate):
                    helper = candidate
                    break
        if helper is not None:
            import subprocess
            latest = release_tag_version(self._update_release or {})
            new_version = ".".join(str(x) for x in latest) if latest else ""
            try:
                subprocess.Popen(
                    [helper, "--setup", setup_exe, "--app", sys.executable,
                     "--version", new_version,
                     "--parent-pid", str(os.getpid())],
                    close_fds=True,
                    creationflags=getattr(
                        subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            except OSError as exc:
                QMessageBox.warning(
                    self.win, "Update",
                    f"Could not start the updater window:\n{exc}")
                return
            self._notice("Updating OpenTruck...")
            QTimer.singleShot(400, self.win.close)
            return
        # Fallback (no updater helper beside the exe): run Setup directly.
        # ShellExecuteW with the "runas" verb triggers the UAC elevation
        # prompt. /SILENT (NOT /VERYSILENT): silent still shows Inno's
        # installation-progress window, so the app does not simply vanish
        # while its files are replaced. /NOCANCEL keeps the self-updating
        # window from being cancelled halfway through.
        params = ("/SILENT /NOCANCEL /SUPPRESSMSGBOXES /NORESTART "
                  "/CLOSEAPPLICATIONS")
        rc = ctypes.windll.shell32.ShellExecuteW(
            0, "runas", setup_exe, params, None, 1)   # SW_SHOWNORMAL
        if rc > 32:
            # The installer is launching; exit so it can replace the files.
            self._notice("Installing update...")
            QTimer.singleShot(500, self.win.close)
        else:
            # UAC declined (or blocked) — leave everything as it was.
            QMessageBox.information(
                self.win, "Update",
                "The update was not installed (permission was declined or "
                "blocked). OpenTruck is still running the current version.")

    def _totals_rows(self) -> list:
        """Flatten live data into the Totals & Counters rows (unit-converted)."""
        index: dict[str, tuple] = {}
        for addr, bucket in self.session.live.items():
            mod = self.session.modules.get(addr)
            src = self._key_text(addr)
            if mod is not None:
                src = f"{src}  {mod.label}"
            for name, (value, unit) in bucket.items():
                index.setdefault(name, (value, unit, src))
        system = units()
        rows = []
        for label, candidates in TOTALS_ROWS:
            found = next((index[c] for c in candidates if c in index), None)
            if found is None:
                rows.append((label, "\u2014", "", ""))
            else:
                value, unit, src = found
                cv, cu = convert(value, unit, system)
                rows.append((label, cv, cu, src))

        # Utilization - computed from the counters gathered above.
        def _n(name):
            if name in index:
                try:
                    return float(str(index[name][0]).replace(",", ""))
                except (TypeError, ValueError):
                    return None
            return None

        idle_h, eng_h = _n("Total Idle Hours"), _n("Total Engine Hours")
        if idle_h is not None and eng_h:
            rows.append(("Idle %", f"{idle_h / eng_h * 100:.0f}", "%", ""))
        else:
            rows.append(("Idle %", "\u2014", "", ""))

        dist = _n("Total Vehicle Distance")
        denom = _n("Total Vehicle Hours") or eng_h
        if dist is not None and denom:
            cv, cu = convert(f"{dist / denom:.1f}", "km/h", system)
            rows.append(("Average Road Speed", cv, cu, ""))
        else:
            rows.append(("Average Road Speed", "\u2014", "", ""))
        return rows

    def _show_totals_counters(self) -> None:
        """Open (or re-raise) the Totals & Counters panel."""
        dlg = getattr(self, "_totals_dialog", None)
        if dlg is None:
            dlg = TotalsCountersDialog(self.win, self._totals_rows)
            self._totals_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _show_graphing(self) -> None:
        """Open (or re-raise) the Graphing window for the live data rows."""
        dlg = self._graph_window
        if dlg is None:
            dlg = GraphWindow(self.win, self._graph_snapshot)
            self._graph_window = dlg
            dlg.destroyed.connect(self._on_graph_window_closed)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_graph_window_closed(self, *_args) -> None:
        self._graph_window = None

    def _graph_snapshot(self):
        """(scope label, Live Data rows) for the Graphing window's timer."""
        return self._live_scope_text(), self._live_rows()

    def _show_onboard_tests(self) -> None:
        """Tools > On-board tests (dry run).

        Opening the window is what triggers the probe: the controllers are asked
        which on-board tests they support only while somebody is looking, never
        in the background. Nothing in this build can run a test.
        """
        if not ONBOARD_TEST_WINDOW_ENABLED:
            return                  # private-only window: nothing to open
        if self._source is None:
            QMessageBox.information(
                self.win, "On-board tests",
                "Connect to a vehicle first - this asks each controller which "
                "on-board tests it supports.")
            return
        runs = PREPARED_RUNS_ENABLED
        dlg = OnboardTestsDialog(
            self.win, self._supported_test_rows, self._supported_test_status,
            self._obtest_header, self._ask_supported_tests,
            self._armed_tests if runs else None,
            self._live_flat if runs else None,
            self._obtest_send if runs else None,
            self._obtest_collect if runs else None,
            self._service_tool_prepare if runs else None,
            self._service_tool_release if runs else None,
            self._presence_state_text if runs else None,
            self._presence_release if runs else None,
            self._toggle_capture_if_available if runs else None,
            self._dm10_supported if runs else None,
            self._engine_family_tests, self._aftertreatment_rows,
            self._cdl_session if runs else None,
            self._cdl_pause if runs else None,
            self._cdl_resume if runs else None)
        dlg.show()
        self._supported_dialog = dlg        # keep a reference (modeless)
        # The window's own probe (_ask_supported_tests, fired by the dialog's
        # constructor) opens the presence link with the DM10 asks: the engine
        # learns a tool is present while the window is open, in whatever way
        # this engine expects. Nothing is held in a listing-only build.

    def _engine_family_tests(self):
        """The engine family's test rows (the picked test's details)."""
        eng = self.session.modules.get(0x00)
        family = obtest_family_for(eng) if eng is not None else ""
        if not family:
            return []
        import onboard_test as _b
        return _b.tests_for(family)

    def _dm10_supported(self):
        """The engine's own DM10 test list, or None when it never answered.

        The experimental send CONSULTS this: an engine that reports tests and
        leaves ours out has answered the question and the send is refused;
        an engine that reports nothing (the list is optional and often
        unimplemented) still gets the program's own command, with that fact
        logged in the run result.
        """
        ids = None
        for address in self._engine_addresses():
            module = self.session.modules.get(address)
            if module is None:
                continue
            if not getattr(module, "supported_tests_answered", False):
                continue
            ids = (ids if ids is not None else set()) | \
                set(getattr(module, "supported_tests", None) or ())
        return ids

    # --- Cat Data Link hooks for the on-board window ----------------
    def _cdl_session(self):
        """The live Cat Data Link session, or None when the channel is off."""
        return self.session.cdl if self.session is not None else None

    def _cdl_pause(self) -> None:
        """Pause the CDL active poll while a Cat cut-out run owns the bus."""
        if self._cdl_poll is not None:
            self._cdl_poll.stop()

    def _cdl_resume(self) -> None:
        """Resume the CDL active poll after a run (no-op when it never ran)."""
        if self._cdl_poll is not None:
            self._cdl_poll.start()

    # --- prepared tests: recorded-sequence replay --------------------------
    def _live_flat(self) -> dict:
        """Live values as a flat {name: (value, unit)}, engine first.

        The pre-flight and the rule-3 feedback monitor read this shape. The
        J1939 engine module wins; the other buses (J1708 engine, CDL) fill the
        gaps - that is where a pre-2010 truck publishes road speed, parking
        brake state and PTO status (the J1939 CCVS1 parking-brake field reads
        "not available" on the field C13).
        """
        merged = dict(self.session.live.get(0x00, {}))
        for addr, bucket in self.session.live.items():
            if addr == 0x00:
                continue
            for name, value in bucket.items():
                merged.setdefault(name, value)
        return merged

    def _armed_tests(self) -> list:
        """[(key, name, blockers)] for tests this engine can be asked to run.

        Two kinds, family-matched: a DM7 row with its identifier bound (the
        private experimental build sends it even before a capture verifies it
        - so it can be sent and the answer watched), and a recorded-test row
        whose sequence is on file. A test only shows for the family
        the engine actually is - an International row must not be offered on
        a Cummins.
        """
        if not PREPARED_RUNS_ENABLED:
            return []            # listing-only build: no run rows anywhere
        import onboard_test as _b
        eng = self.session.modules.get(0x00)
        family = obtest_family_for(eng) if eng is not None else ""
        if not family:
            return []
        live = self._live_flat()
        out = []
        for row in _b.all_tests():
            if row.family != family:
                continue
            dm7 = (row.wire == "dm7" and row.tid is not None)
            uds = (row.wire == "uds" and getattr(row, "rid", None) is not None)
            cdl = (row.wire == "cat-cdl" and self.session.cdl.can_transmit)
            if not (row.sendable or dm7 or uds or cdl
                    or recorded_armed(row)):
                continue
            blockers = (parked_regen_blockers(live) if row.kind == "regen"
                        else [])
            out.append((row.key, row.name, blockers))
        return out

    # --- the test-channel source address (test runs) ------------------------
    def _service_tool_prepare(self, key=None):
        """Take the test-channel source address for a test run.

        The captured frames carry their own source address, and a
        controller answers a source it can see a claim for. This opens one
        more passive client on the adapter and protects that address there.
        The NAME is the capture's own tool NAME when the capture enumerated
        the claim (a controller can key on the NAME it saw, not just the
        address); otherwise it is this app's own NAME. The claim is released
        as soon as the exchange ends. Returns (ok, why).
        """
        if self._source_kind != "rp1210" or self._rp1210_adapter is None:
            return False, "this needs the adapter connection"
        if self._service_client is not None:
            return True, "the test-channel address is already claimed"
        from rp1210 import CMD_PROTECT_J1939_ADDR, TOOL_SOURCE_ADDR, _tool_name
        from modules.onboard_test import recorded_tool_name, recorded_tool_sa
        # The address is the captured program's own when it has one; a row
        # without a stored program keeps the captured Cat address 0xFA.
        captured_sa = recorded_tool_sa(key) if key else None
        address = 0xFA if captured_sa is None else captured_sa
        captured = recorded_tool_name(key) if key else None
        if address == TOOL_SOURCE_ADDR:
            # The program goes out from this app's own tool address. Those
            # frames ride the LIVE connection, which claimed that address
            # and whose transmissions the capture records; a second client
            # would have to claim the address for itself or the adapter
            # drops its writes while still reporting success. Nothing to
            # open here.
            connectlog.write("test run goes out from the live tool address "
                              "0x%02X on the main connection" % address)
            if not self._capture_active and self._obd_state is None:
                try:
                    self._toggle_raw_capture()
                except Exception:                          # noqa: BLE001
                    pass
            return True, "the test goes out from the live tool address"
        a = self._rp1210_adapter
        proto = self._protocol_override or a.protocol
        try:
            src = self._rp1210_client(proto, passive=True)
        except Exception:                                  # noqa: BLE001
            return False, "could not open a client on the adapter"
        claim = (bytes([address]) + (captured or _tool_name())) + bytes([0x00])
        rc = src.send_command(CMD_PROTECT_J1939_ADDR, claim)
        connectlog.write(
            "ProtectJ1939Address 0x%02X (test run, %s NAME) -> rc %s"
            % (address, "captured" if captured else "OpenTruck", int(rc)))
        if rc < 0:
            try:
                src.close()
            except Exception:                          # noqa: BLE001
                pass
            return False, ("the adapter refused the test-channel address "
                           "(another tool may hold it)")
        self._service_addr = address
        self._service_client = src
        # Evidence by construction: with the wire view recording, the next
        # run leaves the full exchange on disk whether it works or not.
        if not self._capture_active and self._obd_state is None:
            try:
                self._toggle_raw_capture()
            except Exception:                              # noqa: BLE001
                pass
        return True, "the test-channel address is claimed"

    def _service_tool_send(self, frame) -> None:
        """Transmit one service-channel frame from the claimed address."""
        src = self._service_client
        if src is None:
            raise RuntimeError("the test-channel address is not claimed")
        src.write_frame(frame)
        connectlog.write("test run TX " + frame.to_log_line())
        try:                       # this client is not in the read loop; its
            while src.read_frame() is not None:   # RX buffer must not fill
                pass
        except Exception:                                  # noqa: BLE001
            pass

    def _service_tool_release(self) -> None:
        """Give the test-channel address back and close the extra client."""
        src = self._service_client
        self._service_client = None
        if src is None:
            return
        from rp1210 import CMD_RELEASE_J1939_ADDR, TOOL_SOURCE_ADDR
        if self._service_addr not in (None, TOOL_SOURCE_ADDR):
            try:
                src.send_command(CMD_RELEASE_J1939_ADDR,
                                 bytes([self._service_addr]))
            except Exception:                          # noqa: BLE001
                pass
        self._service_addr = None
        try:
            src.close()
        except Exception:                                  # noqa: BLE001
            pass

    # --- tool presence (the On-board window) -----------------------
    # "Tool presence" is our name for the whole idea: telling the engine a
    # tool is connected, in whatever way THIS engine expects, and stopping
    # when the window closes. The naming is ours on purpose - only the
    # packets are copied. Which kind of link this engine gets: see
    # on-board/presence.py. Every frame is logged, and the link is
    # dropped on every exit path - the same teardown-always rule a test
    # run follows.
    def _presence_state_text(self) -> str:
        """The status line for the held link ("" when nothing is held)."""
        if not PREPARED_RUNS_ENABLED:
            return ""        # listing-only build: no presence layer at all
        return self._presence_text or ""

    def _presence_open(self) -> None:
        """Let the engine know a tool is present, while the window is open.

        Evidence decides the link, in this order: an engine that answers
        the standard tool ping gets the standard link (that answer is the
        engine's own word, and the two packets are the same on every engine
        that answers them); the family with a captured service poll gets
        that; anything else gets nothing. Opening happens here, when the
        user opens the window - never in the background - and a link
        already held is left alone (the window can be opened more than
        once).
        """
        if not PREPARED_RUNS_ENABLED or self._presence_kind:
            return
        if self._source_kind != "rp1210":
            self._presence_text = ""
            return
        import onboard_test.presence as _bs
        eng = self.session.modules.get(0x00)
        family = obtest_family_for(eng) if eng is not None else ""
        # The tool ping is the evidence: controllers that answer it take the
        # standard link, whatever badge is on the valve cover.
        speaks, held = self._probe_uds_modules()
        spec = _bs.presence_for(family, speaks)
        if not spec:
            if held is not None:
                self._close_probed_client(held)
            self._presence_text = ""
            connectlog.write("presence: no controller answered the tool ping "
                             "- no link held")
            return
        if spec.key == "uds":
            self._hold_uds_presence(held)
        elif spec.key == "cat-ef00":
            if held is not None:
                self._close_probed_client(held)
            self._open_cat_presence()

    def _probe_uds_modules(self):
        """(answered, (client, {target: uds}) or None): the tool ping.

        ENGINE-ONLY: the engine ECM is the one candidate, and its answer is
        the evidence that it speaks the standard link. Answering opens the
        held link on it; silence closes the shared client again. No body or
        aftertreatment controller is ever pinged (owner decision 2026-11-30).
        """
        info = self._rp1210_adapter
        if info is None or not info.dll_path:
            return False, None   # bridged adapter: no second client to talk on
        # Engine-only, like everything in this window: the engine's own
        # answer is the evidence, and no other controller is pinged.
        targets = self._engine_addresses() or [0x00]
        try:
            from rp1210 import PROTOCOL as _J1939_PROTO, RP1210Source
            src = RP1210Source(dll_path=info.dll_path, protocol=_J1939_PROTO,
                               device_id=info.device_id, passive=True,
                               ladder=False)
            src.connect()
        except Exception:                                  # noqa: BLE001
            return False, None
        from modules.uds_j1939 import DEFAULT_TOOL_SA, UdsClient, probe_presence
        clients = {}
        for target in targets:
            client = UdsClient(src, target, DEFAULT_TOOL_SA)
            try:
                if probe_presence(client):
                    clients[target] = client
            except Exception:                              # noqa: BLE001
                continue
        if not clients:
            self._close_probed_client((src, None))
            return False, None
        return True, (src, clients)

    @staticmethod
    def _close_probed_client(held) -> None:
        src = held[0]
        if src is None:
            return
        try:
            src.close()
        except Exception:                                  # noqa: BLE001
            pass

    def _hold_uds_presence(self, held) -> None:
        """Ask each answering controller for elevated mode and hold the link."""
        from modules.uds_j1939 import request_elevated_mode
        src, clients = held
        granted = []
        for target, client in sorted(clients.items()):
            try:
                if request_elevated_mode(client):
                    granted.append(target)
            except Exception:                              # noqa: BLE001
                continue
        self._presence_kind = "uds"
        self._presence_client = src
        self._presence_uds = clients
        count = len(clients)
        self._presence_text = ("Tool presence: active on %d module%s"
                               % (count, "" if count == 1 else "s"))
        connectlog.write(
            "presence: standard link on %s (%d granted elevated mode)"
            % (", ".join("0x%02X" % t for t in sorted(clients)), len(granted)))
        import onboard_test.presence as _bs
        self._start_presence_loop("uds", _bs.UDS_REFRESH_S)

    def _open_cat_presence(self) -> None:
        """The captured service link: poll answered, then kept refreshed."""
        import onboard_test.presence as _bs
        from modules.onboard_test import _await_reply, recorded_opener
        opener = recorded_opener(_bs.CAT_PRESENCE_ROW)
        if opener is None:
            self._presence_text = ""
            return               # no capture on file: no link, honestly
        ok, _why = self._service_tool_prepare(_bs.CAT_PRESENCE_ROW)
        if not ok:
            self._presence_text = ""
            return
        frame, prefix = opener
        self._service_tool_send(frame)
        self._service_tool_send(frame)     # the poll is sent twice, as captured
        reply, heard = _await_reply(self._ef00_collect, frame, prefix, 2000)
        if reply is None:
            self._presence_text = ("Tool presence: the engine did not "
                                  "answer its service poll")
            connectlog.write("presence: no answer to the service poll"
                            + (" (%d other messages on the channel)" % heard
                               if heard else ""))
            self._service_tool_release()
            return
        self._presence_kind = "cat-ef00"
        self._presence_text = "Tool presence: active"
        connectlog.write("presence: service link established (the engine "
                         "answered its poll)")
        self._start_presence_loop("cat-ef00", _bs.CAT_REFRESH_S)

    def _cat_refresh(self) -> bool:
        """Re-send the captured service poll; True when the engine answers."""
        import onboard_test.presence as _bs
        from modules.onboard_test import _await_reply, recorded_opener
        opener = recorded_opener(_bs.CAT_PRESENCE_ROW)
        if opener is None or self._service_client is None:
            return False
        frame, prefix = opener
        self._service_tool_send(frame)
        self._service_tool_send(frame)
        reply, _heard = _await_reply(self._ef00_collect, frame, prefix, 2000)
        return reply is not None

    def _start_presence_loop(self, kind: str, period: float) -> None:
        """Refresh the link on its own thread until it is dropped.

        A thread, not a timer: one refresh can wait out a slow answer, and
        that wait must never stall the window's own paint.
        """
        self._presence_stop.clear()
        self._presence_thread = threading.Thread(
            target=self._presence_loop, args=(kind, period), daemon=True)
        self._presence_thread.start()

    def _presence_loop(self, kind: str, period: float) -> None:
        """The refresh loop: refresh, report, stop when dropped."""
        import onboard_test.presence as _bs
        missed = 0
        while not self._presence_stop.wait(period):
            ok = False
            count = 0
            try:
                if kind == "uds":
                    from modules.uds_j1939 import probe_presence
                    for client in list((self._presence_uds or {}).values()):
                        try:
                            if probe_presence(client):
                                count += 1
                        except Exception:                  # noqa: BLE001
                            pass
                    ok = count > 0
                elif kind == "cat-ef00":
                    # A finished run gives the service address back; the
                    # link takes it again rather than go silent.
                    if self._service_client is None:
                        took = self._service_tool_prepare(_bs.CAT_PRESENCE_ROW)
                        ok = bool(took[0]) and self._cat_refresh()
                    else:
                        ok = self._cat_refresh()
            except Exception as exc:                       # noqa: BLE001
                connectlog.write("presence: refresh failed (%s)" % exc)
                ok = False
            if ok:
                if kind == "uds":
                    self._presence_text = (
                        "Tool presence: active on %d module%s"
                        % (count, "" if count == 1 else "s"))
                elif missed:
                    self._presence_text = "Tool presence: active"
                missed = 0
                continue
            missed += 1
            if missed == 1:
                connectlog.write("presence: no answer to the refresh")
            self._presence_text = ("Tool presence: the controller stopped "
                                  "answering" if missed >= 2 else
                                  "Tool presence: checking again...")

    def _presence_release(self) -> None:
        """Drop the link. Runs on every exit path; idempotent."""
        kind, self._presence_kind = self._presence_kind, ""
        self._presence_text = ""
        if not kind:
            return
        self._presence_stop.set()
        thread, self._presence_thread = self._presence_thread, None
        if thread is not None:
            thread.join(timeout=3.0)
        if kind == "uds":
            src, self._presence_client = self._presence_client, None
            self._presence_uds = None
            if src is not None:
                try:
                    src.close()
                except Exception:                          # noqa: BLE001
                    pass
        else:
            try:
                self._service_tool_release()
            except Exception:                              # noqa: BLE001
                pass
        connectlog.write("presence: link dropped")

    def _ef00_collect(self, timeout_ms: int) -> list:
        """Drain test-channel replies for up to timeout_ms."""
        deadline = time.monotonic() + max(timeout_ms, 1) / 1000.0
        out: list = []
        while True:
            with self._ef00_lock:
                if self._ef00_replies:
                    out.extend(self._ef00_replies)
                    self._ef00_replies.clear()
                    return out
            if time.monotonic() >= deadline:
                return out
            time.sleep(0.02)

    def _dm7_send(self, frame) -> None:
        """Transmit one DM7 command from the app's own tool address."""
        src = self._source
        if src is None:
            raise RuntimeError("not connected")
        src.write_frame(frame)
        connectlog.write("dm7 TX " + frame.to_log_line())

    def _obtest_send(self, frame) -> None:
        """Send a run frame on the channel its PGN belongs to.

        Everything in a standard-channel run - the DM7 command steps, the
        status polls and the test unlock that goes out first - rides
        the live bus from this app's own tool address. Only a captured
        recorded sequence's frames ride the test-channel client: its
        0xEF00 frames, and anything sent from an address other than this
        app's own.
        """
        from rp1210 import TOOL_SOURCE_ADDR as _OWN_SA
        if frame.pgn == 0xEF00 and frame.source != _OWN_SA:
            self._service_tool_send(frame)
        else:
            # The test channel when the program comes from another tool
            # address; the live connection when it comes from this app's
            # own (claimed there, and recorded in the capture).
            self._dm7_send(frame)

    def _obtest_collect(self, timeout_ms: int) -> list:
        """One drain window covering BOTH reply queues (DM8/ACK + test channel)."""
        deadline = time.monotonic() + max(timeout_ms, 1) / 1000.0
        out: list = []
        while True:
            with self._diag_lock:
                if self._diag_replies:
                    out.extend(self._diag_replies)
                    self._diag_replies.clear()
            with self._ef00_lock:
                if self._ef00_replies:
                    out.extend(self._ef00_replies)
                    self._ef00_replies.clear()
            if out:
                return out
            if time.monotonic() >= deadline:
                return out
            time.sleep(0.02)

    def _named_reported_tests(self) -> list:
        """[(address, module, tid, name)]: ENGINE-reported ids we can NAME.

        Engine-only (owner decision 2026-11-30). An id reaches this list only
        when the engine reported it AND this app can put a name to it; an id
        we cannot name is written to the connection log and the tooltip, not
        the table.
        """
        out: list = []
        for address in self._engine_addresses():
            m = self.session.modules.get(address)
            if m is None or not getattr(m, "supported_tests_answered", False):
                continue
            tids = getattr(m, "supported_tests", None) or []
            if not tids:
                continue
            family = obtest_family_for(m)
            for tid, name, known in describe_supported(tids, family):
                if known:
                    out.append((address, m, tid, name))
        return out

    def _supported_test_rows(self) -> list:
        """The engine-only table: every named test this engine's family has.

        Two sources in the same shape: the tests our family table carries
        (show with the identifier bound, or '-' when unbound) and the engine's
        own DM10 answer. A catalog row the engine also reported reads "DM10";
        one it did not reads "our table" - so the driver can see, per test,
        whether the ECM claims it. No other controller is considered.
        """
        engines = self._engine_addresses()
        if not engines:
            return []
        engine = self.session.modules.get(engines[0])
        family = obtest_family_for(engine) if engine is not None else ""
        if not family:
            return []
        label = getattr(engine, "label", None) or self._key_text(engines[0])
        module = "%s  (%#04x)" % (label, engines[0])
        reported: set = set()
        for address in engines:
            m = self.session.modules.get(address)
            if getattr(m, "supported_tests_answered", False):
                reported.update(getattr(m, "supported_tests", None) or [])
        import onboard_test as _b
        rows = []
        for row in _b.tests_for(family):
            tid = row.tid
            num = ("%d (0x%02X)" % (tid, tid)) if tid is not None else "-"
            source = ("DM10 (PGN 0xFED2)" if tid is not None and tid in reported
                      else "our table")
            rows.append((module, num, row.name, source))
        return rows

    def _obtest_header(self) -> dict:
        """The three header facts plus the status strip's two lines.

        Counting and polling are separate: the test count is what the controller
        LISTED in DM10, the strip says whether we are still waiting for answers
        and how many tests came back in total. The count is the controller's
        claim about itself - it is not a count of what OpenTruck offers.
        """
        asked = getattr(self, "_obtest_asked", set())
        # Engine-only: the window speaks about the engine ECM, never a body
        # or aftertreatment controller (owner decision 2026-11-30).
        j1939 = [(a, self.session.modules[a]) for a in self._engine_addresses()]
        answered = [(a, m) for a, m in j1939
                    if getattr(m, "supported_tests_answered", False)]
        reported = sum(len(getattr(m, "supported_tests", None) or [])
                       for _a, m in answered)
        rows = self._supported_test_rows()

        # Every DM10 answer goes to the connection log, ONCE per probe, ids
        # we cannot name included: it lets a capture session say which ids a
        # controller reported and under which family we read it, without
        # anybody reading numbers off the screen.
        for _a, m in answered:
            if id(m) in (getattr(self, "_obtest_logged", None) or set()):
                continue            # once per probe, never once per poll
            tids = getattr(m, "supported_tests", None) or []
            fam = obtest_family_for(m)
            # The model rides along because it is the GENERATION signal: a
            # test identifier is manufacturer-assigned and generation-
            # sensitive, so "which ids did this ECM list" is only useful
            # field data when it can be grouped by model/generation later.
            model = str(getattr(m, "model", "") or "").strip()
            connectlog.write("DM10 %s (%#04x)%s%s: tids=%s"
                             % (getattr(m, "label", None) or "module", _a,
                                " family=%s" % fam if fam else "",
                                " model=%s" % model if model else "",
                                ",".join(str(t) for t in tids) or "none"))
            logged = getattr(self, "_obtest_logged", None) or set()
            self._obtest_logged = logged | {id(m)}

        # A whole-bus refusal is field evidence too: log it ONCE, so a capture
        # file reads "asked 6, none answered" instead of looking like a window
        # that was never opened.
        if (asked and not answered
                and not getattr(self, "_obtest_noanswer_logged", False)
                and time.monotonic() - getattr(self, "_obtest_probe_at", 0.0)
                >= ONBOARD_TEST_POLL_WINDOW_S):
            connectlog.write("DM10: asked %d controller(s), none answered "
                             "(optional PGN - this controller set does not "
                             "implement the test-support query)" % len(asked))
            self._obtest_noanswer_logged = True

        # Engine identity: the engine module if present, else any module with a
        # make - the make is what the family detection keys on.
        engine = self.session.modules.get(0x00)
        make = (getattr(engine, "make", "") or "") if engine is not None else ""
        if not make:
            for _a, m in j1939:
                make = getattr(m, "make", "") or ""
                if make:
                    break
        # Family: ranked evidence, ECU first. CI/F197 are the controller telling
        # us what it is; a VIN engine decode is a good offline fallback; a VIN
        # chassis maker is only a guess (a Kenworth very often runs a Cummins).
        sources: list = []
        # 1) The controller's own NAME manufacturer code - standard registry
        # data, present on every ECU that claims an address. The engine module
        # first, then anything else that claims.
        for _a, m in sorted(j1939, key=lambda p: 0 if p[0] == 0x00 else 1):
            fam, lbl, conf = obtest_family_from_name(m)
            if fam:
                sources.append((lbl, fam, conf))
                break
        for _a, m in j1939:
            ci = " ".join(str(getattr(m, f, "") or "")
                          for f in ("make", "model", "manufacturer", "label",
                                    "ecu_part", "ecu_serial"))
            if ci.strip():
                sources.append(("CI identity", ci, "strong"))
        if getattr(self, "_uds_engine_type", None):
            sources.append(("0xF197 engine type", self._uds_engine_type,
                            "strong"))
        vin = getattr(self.session, "vin", "") or ""
        if vin:
            try:
                from lookup.vin import engine_model_for_vin, wmi_make
                eng = engine_model_for_vin(vin)
                if eng:
                    sources.append(("VIN engine", eng, "medium"))
                chassis = wmi_make(vin)
                if chassis:
                    sources.append(("VIN chassis", chassis, "guess"))
            except Exception:              # noqa: BLE001 - identity must never
                pass                       # take the window down
        family, family_from, confidence = obtest_family_evidence(sources)

        # Engine model, pulled out of whatever text the ECM sent. Position in the
        # string does not matter ("EMY2007 CAT C13" and "C13 ENGINE" both give
        # "C13"); a longer number is not a model ("C1300" gives nothing).
        model = ""
        for _label, text, _strength in sources:
            model, model_family = obtest_extract_model(text)
            if model and (not family or model_family == family):
                break
            model = ""

        # Polling until every asked controller has answered, with a bounded
        # window so a silent ECM does not say "polling" forever.
        started = getattr(self, "_obtest_probe_at", 0.0)
        waiting = len(asked) - len(answered)
        polling = bool(asked) and waiting > 0 and \
            (time.monotonic() - started) < ONBOARD_TEST_POLL_WINDOW_S
        if getattr(self, "_obtest_not_dm7", ""):
            state = "Standard test list not used by this engine family"
        elif not asked:
            state = "Not asked yet"
        elif polling:
            state = "Polling..."
        elif waiting:
            state = "Polling complete (%d silent)" % waiting
        else:
            state = "Polling complete"

        # Header = the table itself (every named test for this engine's
        # family). The strip says how many of those the ECM actually
        # reported, so a silent ECM is visible without fake rows.
        tests_text = str(len(rows)) if rows else "-"
        if rows:
            count_text = "(%d test%s in table, %d reported)" % (
                len(rows), "" if len(rows) == 1 else "s", reported)
        else:
            count_text = "(0 tests detected)"

        return {
            "tests_text": tests_text,
            "make_text": make or "not identified",
            "model_text": model or "not identified",
            "family_text": (
                "%s (from %s)" % (family, family_from) if family and
                confidence != "guess" else
                "%s (from %s - verify)" % (family, family_from) if family else
                "not identified"),
            "state_text": state,
            "count_text": count_text,
        }

    def _supported_test_status(self) -> str:
        """The window's tooltip: what was asked, what came back, and WHERE
        the ids we cannot name came from.

        Unnamed ids are not table rows (owner rule), but they are not lost:
        this line names each reporting module and its unknown ids, which is
        exactly what a capture session needs to book them against the right
        controller later.
        """
        if getattr(self, "_obtest_not_dm7", ""):
            import onboard_test as _b
            return ("No standard test list: this engine family's tests use "
                    "their own channel (%s)."
                    % _b.transport_for(self._obtest_not_dm7))
        asked = getattr(self, "_obtest_asked", set())
        j1939 = [(a, self.session.modules[a]) for a in self._engine_addresses()]
        answered = [a for a, m in j1939
                    if getattr(m, "supported_tests_answered", False)]
        ids = sum(len(getattr(m, "supported_tests", None) or [])
                  for _a, m in j1939)
        if not asked:
            return "No controller asked yet."
        unnamed = []
        for address, m in j1939:
            tids = getattr(m, "supported_tests", None) or []
            if not tids or not getattr(m, "supported_tests_answered", False):
                continue
            family = obtest_family_for(m)
            unknown = [tid for tid, _name, known
                       in describe_supported(tids, family) if not known]
            if unknown:
                label = getattr(m, "label", None) or self._key_text(address)
                unnamed.append("%s (%#04x): %s" % (
                    label, address, ",".join(str(t) for t in unknown)))
        text = ("Asked %d controller%s - %d answered, %d test id%s listed."
                % (len(asked), "" if len(asked) == 1 else "s",
                   len(answered), ids, "" if ids == 1 else "s"))
        if unnamed:
            text += " No name yet for - " + "; ".join(unnamed) + "."
        return text

    def _engine_addresses(self) -> list:
        """The engine ECM address(es) present on this vehicle.

        Engine-only by owner decision (2026-11-30): the On-board window
        asks the ENGINE and nothing else - no global request, no body or
        aftertreatment controllers. Their test lists are a different domain
        and only made the table noisy.
        """
        return [a for a in (0x00, 0x01) if a in self.session.modules]

    def _ask_supported_tests(self) -> None:
        """Ask the ENGINE ECM(s) for their DM10 test-support list.

        Engine-only: request #1 and #2 only, directed - no global request and
        no other controllers (owner decision 2026-11-30). A controller that
        only answers the global form is out of scope here; the engine is
        asked directly, which is what a diagnostic tool does. Every TX and RX
        goes to the connection log.
        """
        src = self._source
        if src is None:
            return
        # The family table says whether its tests are standard-DM7 tests at
        # all. A family that rides its own channel has no standard test list
        # to ask for - asking there would be the wrong question, so we log
        # why it is skipped and leave the table as the engine's catalog.
        import onboard_test as _b
        engine = self.session.modules.get(0x00)
        family = obtest_family_for(engine) if engine is not None else ""
        if family and not _b.uses_dm7(family):
            self._obtest_not_dm7 = family
            self._obtest_asked = set()
            self._obtest_probe_at = time.monotonic()
            connectlog.write(
                "DM10 not asked: this family's tests use its own channel "
                "(%s), not the standard test ids" % _b.transport_for(family))
            return
        self._obtest_not_dm7 = ""
        asked = set()
        for address in self._engine_addresses():
            try:
                frame = dm10_request(address)
                src.write_frame(frame)
                connectlog.write("DM10 ask TX " + frame.to_log_line())
                asked.add(address)
            except Exception as exc:   # noqa: BLE001 - a failed ask must not
                connectlog.write("DM10 ask to %#04x failed (%s)"
                                 % (address, exc))
        # A new probe may bring NEW answers (an ECU that was silent before),
        # so the "already logged" set starts fresh and every answer from this
        # probe reaches the connection log exactly once.
        self._obtest_asked = asked
        self._obtest_logged = set()
        self._obtest_probe_at = time.monotonic()
        # "Ask again" retries the presence link too when none is held (the
        # identification sweep may have completed since the window opened).
        # When a link is held this is a no-op.
        if not self._presence_kind:
            try:
                self._presence_open()
            except Exception:   # noqa: BLE001 - a link failure must not stop
                pass             # the test list from updating

    def _aftertreatment_rows(self) -> list:
        """Assemble the Aftertreatment panel rows from both buses.

        Several modules may publish the SAME parameter (a J1939 group is often
        populated field-by-field by whoever owns each sensor - e.g. PGN 64929
        AT1FC1, where the engine ECM sends the regeneration status and the
        doser controller sends the fuel pressure). Picking one silently would
        make this panel disagree with the Live Data list, which shows the
        selected module; so the first module's value is the row and any other
        module reporting a DIFFERENT value gets its own row right below it.
        """
        index: dict[str, tuple] = {}
        dupes: dict[str, list[tuple]] = {}
        for addr, bucket in self.session.live.items():
            mod = self.session.modules.get(addr)
            src = self._key_text(addr)
            if mod is not None:
                src = f"{src}  {mod.label}"
            for name, (value, unit) in bucket.items():
                if name not in index:
                    index[name] = (value, unit, src)
                elif (value, unit) != index[name][:2]:
                    dupes.setdefault(name, []).append((value, unit, src))
        system = units()

        # A row is populated only when the ECM actually reported a value, the
        # way the live-data list only lists what is broadcast. The placeholder
        # dash, the N/A sentinels and the "-0" readings (an unfitted sensor's
        # zero-floor raw - e.g. a bank-2 PGN a single-bank engine still
        # broadcasts) all mean "not reported", so the row is hidden instead of
        # populating a nonsense number. Tested on the RAW value, before unit
        # conversion, so it survives a degC/degF switch.
        _NOT_REPORTED = ("\u2014", "-0", "n/a", "Not available")

        def populated(v) -> bool:
            s = str(v).strip()
            return not (s in _NOT_REPORTED or s.startswith("n/a"))

        # EGT sensors are OEM-application-specific: neutral SPN-identified
        # labels unless a curated per-OEM position entry matches this engine.
        eng = self.session.modules.get(0x00)
        eng_make = (eng.make if eng is not None else None) or ""
        eng_model = (eng.model if eng is not None else None) or ""
        positions, _egt_confirmed = egt_positions(eng_make, eng_model)
        wording = label_overrides(eng_make, eng_model)

        def apply_wording(label: str) -> str:
            for old, new in wording.items():
                label = label.replace(old, new)
            return label

        EGT_SPN = {"Exhaust Gas Temperature": 1737,
                   "Exhaust Gas Temperature 1": 3241,
                   "Exhaust Gas Temperature 2": 3249,
                   "Exhaust Gas Temperature 3": 3245}
        # PGN each of those SPNs is carried in (IC1 / AT1IG2 / AT1IMG / AT1OG2).
        EGT_PGN = {"Exhaust Gas Temperature": 65270,
                   "Exhaust Gas Temperature 1": 64948,
                   "Exhaust Gas Temperature 2": 64946,
                   "Exhaust Gas Temperature 3": 64947}

        def egt_label(name: str) -> str:
            """Curated position name, else a neutral SPN-identified label."""
            spn = EGT_SPN.get(name)
            if spn in positions:
                return positions[spn]
            return neutral_egt_label(spn) if spn else name

        # Rows that carry no diagnostic value on this panel (redundant with
        # the positioned EGT sensors, or not wanted): never shown here.
        AFT_EXCLUDED = {
            "DPF Intermediate Gas Temperature", "DOC Differential Temperature",
            "Passive Regeneration",
        }

        def conv(v, u):
            return convert(v, u, system)

        def add_other_sources(category, label, name, sae_id):
            """Rows for any other module reporting this name differently."""
            for value, unit, src in dupes.get(name, []):
                if not populated(value):
                    continue
                cv, cu = conv(value, unit)
                rows.append((category, label + " (2nd source)", cv, cu, src,
                             sae_id))

        def num(s):
            try:
                return float(str(s).replace(",", ""))
            except (TypeError, ValueError):
                return None

        # Differential pressure computed as inlet - outlet when both are present.
        delta = None
        if "DPF Intake Pressure" in index and "DPF Outlet Pressure" in index:
            pi = num(index["DPF Intake Pressure"][0])
            po = num(index["DPF Outlet Pressure"][0])
            if pi is not None and po is not None:
                delta = (f"{pi - po:.1f}", "kPa", index["DPF Intake Pressure"][2])

        rows = []
        shown = set()
        for category, label, candidates, sae_id in AFT_ROWS:
            if label == AFT_DPF_DP_LABEL and delta is not None:
                # SPN 3251 is not on the bus; show the derived delta, named as
                # derived, rather than passing it off as the standard parameter.
                cv, cu = conv(delta[0], delta[1])
                rows.append((category, label + " (derived)", cv, cu, delta[2],
                             "derived: SPN 3609 - 3610"))
                shown.add("DPF Differential Pressure")
                continue
            found = next(((c, index[c]) for c in candidates if c in index
                          and populated(index[c][0])), None)
            if found is None:
                continue        # not reported: no row at all, like the live list
            name, (value, unit, src) = found
            shown.update(candidates)   # consume every alias of this row
            cv, cu = conv(value, unit)
            rows.append((category, apply_wording(label), cv, cu, src, sae_id))
            add_other_sources(category, apply_wording(label), name, sae_id)

        # The EGT sensors: curated position names where confirmed (e.g. the
        # CAT C13 flame temperature), neutral SPN labels elsewhere
        # (shown after the fixed rows so the Other pass cannot duplicate them).
        for egt in ("Exhaust Gas Temperature", "Exhaust Gas Temperature 1",
                    "Exhaust Gas Temperature 2", "Exhaust Gas Temperature 3"):
            if egt not in index:
                continue
            value, unit, src = index[egt]
            if not populated(value):
                continue        # the N/A / -0 sentinel: not a reported sensor
            cv, cu = conv(value, unit)
            sae_id = f"SPN {EGT_SPN[egt]} / PGN {EGT_PGN[egt]}"
            rows.append(("Temperatures", egt_label(egt), cv, cu, src, sae_id))
            add_other_sources("Temperatures", egt_label(egt), egt, sae_id)
            shown.add(egt)

        # Any aftertreatment-named parameter not already shown, so nothing
        # hides - minus the excluded placeholders.
        for name, (value, unit, src) in index.items():
            if name in shown or name in AFT_EXCLUDED:
                continue
            if _is_aftertreatment_name(name):
                if not populated(value):
                    continue    # N/A / -0: not reported, no row
                cv, cu = conv(value, unit)
                # No table entry -> no verified SAE identity to quote.
                rows.append(("Other", name, cv, cu, src, ""))
                add_other_sources("Other", name, name, "")
        return rows

    def _show_aftertreatment(self) -> None:
        """Open (or re-raise) the Aftertreatment panel."""
        dlg = getattr(self, "_aft_dialog", None)
        if dlg is None:
            dlg = AftertreatmentDialog(self.win, self._aftertreatment_rows)
            self._aft_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _abs_rows(self) -> list:
        """Assemble the ABS panel from the brake controller's messages."""
        import re
        addr = None
        for a, b in self.session.live.items():
            if ("EBS Amber Warning" in b or "Front Axle Speed" in b
                    or "ABS Active" in b):
                addr = a
                break
        bucket = self.session.live.get(addr, {}) if addr is not None else {}
        mod = self.session.modules.get(addr) if addr is not None else None
        src = ""
        if addr is not None:
            src = self._key_text(addr)
            if mod is not None:
                src = f"{src}  {mod.label}"
        system = units()

        def conv(v, u):
            return convert(v, u, system)

        rows: list = []

        def add(cat, label, name):
            if name in bucket:
                v, u = bucket[name]
                cv, cu = conv(v, u)
                rows.append((cat, label, cv, cu, src))
            else:
                rows.append((cat, label, "\u2014", "", ""))

        # Sensor / modulator detection. Prefer the ABS CI model string (e.g.
        # "HABS 4S/4M"); the sensor count is cross-checked against how many
        # wheel-speed positions actually report.
        sensors_ci = modulators_ci = None
        model = getattr(mod, "model", None) if mod is not None else None
        if model:
            mm = re.search(r"(\d)\s*[Ss]\s*[/\-\s]?\s*(\d)\s*[Mm]", model)
            if mm:
                sensors_ci, modulators_ci = mm.group(1), mm.group(2)
        wheels = [n for n in ("Wheel Speed FL", "Wheel Speed FR",
                              "Wheel Speed R1L", "Wheel Speed R1R",
                              "Wheel Speed R2L", "Wheel Speed R2R") if n in bucket]
        sensors_detected = len(wheels) if wheels else None
        cfg = (f"{sensors_ci}S/{modulators_ci}M"
               if sensors_ci and modulators_ci else "\u2014")
        rows.append(("Configuration", "Config (from CI)", cfg, "", src))
        rows.append(("Configuration", "Sensors detected (wheel speeds)",
                     str(sensors_detected) if sensors_detected is not None else "\u2014",
                     "", src))
        rows.append(("Configuration", "Modulators (from CI)",
                     modulators_ci or "\u2014", "", src))

        add("Wheel Speeds", "Front Axle (average)", "Front Axle Speed")
        add("Wheel Speeds", "Front Left", "Wheel Speed FL")
        add("Wheel Speeds", "Front Right", "Wheel Speed FR")
        add("Wheel Speeds", "Rear Axle 1 Left", "Wheel Speed R1L")
        add("Wheel Speeds", "Rear Axle 1 Right", "Wheel Speed R1R")
        add("Wheel Speeds", "Rear Axle 2 Left", "Wheel Speed R2L")
        add("Wheel Speeds", "Rear Axle 2 Right", "Wheel Speed R2R")

        add("Status", "ABS Active", "ABS Active")
        add("Status", "ABS Fully Operational", "ABS Fully Operational")
        add("Status", "EBS Amber Warning", "EBS Amber Warning")
        add("Status", "EBS Red Warning", "EBS Red Warning")
        add("Status", "Trailer ABS Status", "Trailer ABS Status")
        add("Status", "Trailer ABS Warning", "Trailer ABS Warning")

        rows.append(("Faults", "Active codes",
                     str(len(mod.active_dtcs)) if mod is not None else "\u2014", "", src))
        rows.append(("Faults", "Stored codes",
                     str(len(mod.previous_dtcs)) if mod is not None else "\u2014", "", src))
        return rows

    def _show_abs(self) -> None:
        """Open (or re-raise) the ABS panel."""
        dlg = getattr(self, "_abs_dialog", None)
        if dlg is None:
            dlg = AftertreatmentDialog(self.win, self._abs_rows, title="ABS")
            self._abs_dialog = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _open_connect_log(self) -> None:
        """Show the connection log inside the app - readable and copyable.

        The log is what support runs on, so it must be viewable without
        hunting through the filesystem, and it must go into an email in one
        click. Rotated generations are shown too (newest first): the failure
        that mattered may already have been pushed out of the current file.
        Nothing here writes to the log - opening it must not add noise to the
        evidence.
        """
        dlg = getattr(self, "_log_dialog", None)
        if dlg is None:
            dlg = QDialog(self.win)
            dlg.setWindowTitle("Error logs - connection and adapter problems")
            dlg.resize(900, 620)
            layout = QVBoxLayout(dlg)

            where = QLabel(connectlog.path())
            hint = QLabel("Connection and adapter errors only. "
                          "Live-data logging is under Tools > Start Logging.")
            hint.setWordWrap(True)
            where.setWordWrap(True)
            where.setTextInteractionFlags(Qt.TextSelectableByMouse)
            layout.addWidget(where)
            layout.addWidget(hint)

            view = QPlainTextEdit()
            view.setReadOnly(True)
            view.setLineWrapMode(QPlainTextEdit.NoWrap)
            mono = QFont("Consolas")
            mono.setStyleHint(QFont.Monospace)
            view.setFont(mono)
            layout.addWidget(view, 1)

            row = QHBoxLayout()
            btn_copy = QPushButton("Copy all to clipboard")
            btn_folder = QPushButton("Open folder")
            btn_refresh = QPushButton("Refresh")
            btn_close = QPushButton("Close")
            for button in (btn_copy, btn_folder, btn_refresh):
                row.addWidget(button)
            row.addStretch(1)
            row.addWidget(btn_close)
            layout.addLayout(row)

            btn_copy.clicked.connect(lambda: self._copy_log_to_clipboard(view))
            btn_folder.clicked.connect(self._reveal_log_file)
            btn_refresh.clicked.connect(lambda: self._fill_log_view(view))
            btn_close.clicked.connect(dlg.accept)

            self._log_dialog = dlg
            self._log_view = view

        self._fill_log_view(self._log_view)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _fill_log_view(self, view) -> None:
        """Load the log (and its rotated files) into the read-only pane."""
        text = connectlog.read_all()
        view.setPlainText(text or "No connection events recorded yet.\n\n"
                                 "Connect to an adapter and the events will "
                                 "appear here.")
        # Newest lines matter most: scroll to the bottom.
        bar = view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _copy_log_to_clipboard(self, view) -> None:
        """Put the whole log on the clipboard, ready to paste into an email."""
        text = view.toPlainText()
        QApplication.clipboard().setText(text)
        self._notice(
            f"Connection log copied ({len(text.splitlines())} lines) - paste it "
            f"into an email or message", 6000)

    def _reveal_log_file(self) -> None:
        """Open the log's folder in Explorer (the file itself may be rotated)."""
        import subprocess
        target = connectlog.path()
        folder = os.path.dirname(target) or "."
        try:
            if os.path.exists(target):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(target)])
            else:
                subprocess.Popen(["explorer", os.path.normpath(folder)])
        except OSError:
            QMessageBox.information(self.win, "Diagnostics log", folder)

    def _show_about(self) -> None:
        """Show an About box with the running version and license note."""
        QMessageBox.about(
            self.win, "About OpenTruck",
            f"<b>OpenTruck {full_version()}</b><br><br>"
            "A J1939 / J1708 diagnostics reader for heavy-duty vehicles "
            "and off-highway machines, plus OBD-II for 2008+ cars and light "
            "pickups, driven through any RP1210 adapter.<br><br>"
            "OpenTruck is free software, released under the GNU General "
            "Public License, version 3 or (at your option) any later version "
            "(GPL-3.0-or-later). See the LICENSE file for details.<br><br>"
            f"Error log:<br><small>{connectlog.path()}</small>"
        )

    def _generate_report(self) -> None:
        """Generate a PDF diagnostic report from the connected vehicle data."""
        if self._obd_state is not None:
            QMessageBox.information(
                self.win, "Report Generation",
                "PDF reports are not supported in OBD-II mode yet.")
            return
        if not self._first_frame_seen:
            QMessageBox.warning(
                self.win, "Report Generation",
                "No vehicle data available. Connect to a vehicle or replay a "
                "log file first, then generate the report."
            )
            return

        # Vehicle identity (mirrors _refresh_vehicle_info's cascade). Prefer the
        # VIN's WMI as the vehicle OEM "Make"; fall back to the engine CI make
        # only when there is no VIN (or its WMI is unknown). The VIN carries no
        # model name, so the engine's model is only used in that fallback.
        vin = self.session.vin or None
        # The identifier the offline tables decode: a 13-character machine PIN
        # is stored in session.pin and never in the VIN slot, so equipment has
        # to decode THAT or its model/engine would never resolve.
        ident_value = self.session.pin or vin
        _ident = self.session.vehicle_ident()
        ident_label = _ident[0] if _ident else "VIN"
        _machine = self.session.is_machine_bus()
        eng = self.session.modules.get(0x00)
        eng_make = model = None
        if eng is not None:
            eng_make = friendly_make(eng.make) if eng.make else None
            if not eng_make and eng.name is not None:
                eng_make = manufacturer_name(eng.name.manufacturer)
            model = eng.model
        _bus_mfr = (self.session.j1939.manufacturer_consensus()
                    if _machine else None)
        _bus_make = manufacturer_name(_bus_mfr) if _bus_mfr is not None else None
        vin_make = (ident_make(ident_value, machine=_machine)
                    if ident_value else None)
        if not vin_make and _machine:
            # NAME fallback (same cascade as the panel): the maker the claiming
            # ECUs report when the identifier's world code is unknown.
            vin_make = _bus_make
        if vin_make:
            make, model = vin_make, None
            _vv = vehicle_model_for_vin(vin) if vin else None
            if _vv:
                model = f"{_vv[0]} ({_vv[1]})" if _vv[1] else _vv[0]
            else:
                # Off-road machine: the model comes from the PIN's own model
                # block (no vPIC data exists for equipment); failing that, from
                # what the controllers say about themselves.
                _mi = machine_ident(ident_value) if ident_value else None
                if _mi and _mi.get("model"):
                    model = _mi["model"]
                elif _machine:
                    model = self._machine_ci_model()
        else:
            make = eng_make
        year = model_year(vin) if vin else None

        # Components (engine first), using each module's friendly label.
        # Unidentified modules with nothing to report are omitted, matching
        # the on-screen module list.
        report_modules = self.session.visible_modules()
        components = []
        for addr in sorted(report_modules, key=lambda a: (a != 0x00, a)):
            m = report_modules[addr]
            name, _, desc = m.label.partition("\u2014")
            serial = m.serial or ""
            if m.ecu_part:
                serial = f"{serial} / {m.ecu_part}" if serial else m.ecu_part
            # Software ID column also carries the DM19 calibration identity
            # (CAL ID + CVN) when the ECU answered - the closest thing in the
            # report to "which software is in this ECU".
            software = getattr(m, "software_id", None) or ""
            cals = getattr(m, "calibrations", None) or ()
            if cals:
                cal_txt = "; ".join("%s (CVN %s)" % (c.get("cal_id"),
                                                    c.get("cvn"))
                                    for c in cals)
                software = f"{software} / {cal_txt}" if software else cal_txt
            components.append({
                "name": f"{name.strip()} ({self._bus_tag(addr)})",
                "description": desc.strip(),
                "serial": serial,
                "software": software,
            })

        active_dtcs = self._report_dtcs("active_dtcs")
        pending_dtcs = self._report_dtcs("pending_dtcs")
        inactive_dtcs = self._report_dtcs("previous_dtcs")
        totals = self._report_totals()
        lamps = self._report_lamps()

        ident = (eng.serial if (eng is not None and eng.serial) else
                 make or model or vin or "OpenTruck")
        default_name = f"{_slug(str(ident))}_{_timestamp()}.pdf"

        filename, _ = QFileDialog.getSaveFileName(
            self.win, "Generate Diagnostic Report", default_name,
            "PDF Files (*.pdf);;All Files (*)",
        )
        if not filename:
            return

        if generate_report(
            filename,
            vin=vin,
            ident_label=ident_label,
            make=make,
            model=model,
            year=year,
            components=components,
            totals=totals,
            lamps=lamps,
            active_dtcs=active_dtcs,
            pending_dtcs=pending_dtcs,
            inactive_dtcs=inactive_dtcs,
        ):
            self._notice(f"Report generated: {filename}")
            QMessageBox.information(
                self.win, "Report Generated",
                f"Diagnostic report saved to:\n{filename}"
            )
        else:
            QMessageBox.warning(self.win, "Report Generation Failed",
                                "Failed to generate PDF report.")

    def _report_dtcs(self, which: str = "active_dtcs") -> list:
        """Build DTC rows for the report from one module attribute
        (active_dtcs / pending_dtcs / previous_dtcs)."""
        out = []
        for addr in sorted(self.session.modules):
            m = self.session.modules[addr]
            # Role for code resolution: the NAME's function when there is one,
            # otherwise the address-derived role (so a module that never claims
            # an address still gets the right generic/Refer-to-OEM decision).
            # CDL controllers carry no J1939 NAME object - getattr keeps the
            # render alive (a direct m.name here threw after setRowCount and
            # left every fault-code row blank on a Cat loader).
            # The loop variable here is `addr` - this previously referenced an
            # undefined `a` and raised NameError on the first coded module,
            # so a report with any fault code failed to generate.
            mname = getattr(m, "name", None)
            component = (function_name(mname.function)
                         if mname is not None and mname.function in FUNCTION_NAMES
                         else preferred_address_name(addr))
            # Module identity for code resolution: its own CI make, else the
            # chassis make (a body module reports the chassis maker's codes).
            make = (friendly_make(m.make) if getattr(m, "make", None)
                    else getattr(m, "vehicle_make", None))
            mfr = mname.manufacturer if mname is not None else None
            for d in getattr(m, which, ()):
                out.append({
                    "module": m.role,
                    "address": self._key_text(addr),
                    "description": d.get("desc") or resolve_code_description(
                        d["spn"], d["fmi"], component=component, make=make,
                        mfr=mfr, cm=d.get("cm", 0),
                        model=getattr(m, "model", None)),
                    "spn": d.get("spn"),
                    "fmi": d.get("fmi"),
                    "count": d.get("occ", 0),
                })
        out.sort(key=lambda d: (d["module"], d["spn"]))
        return out

    def _report_totals(self) -> list:
        """Collect totals/counters for the report: engine hours, idle hours,
        mileage and the emissions-system totals. Every row is always shown,
        using an em-dash when the vehicle doesn't report that value."""
        wanted = (
            ("Total Engine Hours", ("Total Engine Hours",)),
            ("Idle Hours", ("Total Idle Hours", "Engine Idle Hours")),
            ("Odometer (Distance)", ("Total Vehicle Distance", "Total Distance")),
            ("DPF Soot Load", ("DPF Soot Load",)),
            ("DPF Ash Load", ("DPF Ash Load",)),
            ("DEF Tank Level", ("DEF Tank Level",)),
            ("Active Regen Time", ("Active Regen Time",)),
            ("Active Regens (trip)", ("Active Regens (trip)",)),
            ("Passive Regens (trip)", ("Passive Regens (trip)",)),
            ("DPF Trip Fuel Used", ("DPF Trip Fuel Used",)),
        )
        index: dict[str, tuple] = {}
        for addr in sorted(self.session.live, key=lambda a: (a != 0x00, a)):
            for name, (value, unit) in self.session.live[addr].items():
                index.setdefault(name, (value, unit))
        system = units()
        totals = []
        for label, candidates in wanted:
            found = next((index[c] for c in candidates if c in index), None)
            if found is None:
                totals.append((label, "\u2014"))
            else:
                cv, cu = convert(found[0], found[1], system)
                totals.append((label, f"{cv} {cu}".strip()))
        return totals

    def _report_lamps(self) -> list:
        """Collect lamp states as (label, state) pairs."""
        names = (
            ("mil", "Malfunction Indicator Lamp"),
            ("red", "Red Stop Lamp"),
            ("amber", "Amber Warning Lamp"),
            ("protect", "Protect Lamp"),
        )
        m = self.session.modules.get(0x00)
        if m is None or not m.lamps:
            for x in self.session.modules.values():
                if x.lamps:
                    m = x
                    break
        if m is None or not m.lamps:
            return []
        return [(label, "On" if m.lamps.get(key) else "Off") for key, label in names]

    # -------------------------------------------------------- OBD-II mode --- #
    def _start_obd(self, adapter_code: Optional[str], kind: str = "rp1210",
                   port: Optional[str] = None) -> None:
        """Switch to light-duty OBD-II (J1979) mode.

        ``kind="rp1210"`` talks to the vehicle through raw CAN on an RP1210
        adapter (the fallback when the heavy-duty bus is silent);
        ``kind="elm"`` uses a serial ELM327, which does the framing itself.
        """
        self._obd_kind = kind              # the activity line's OBD wording
        self._obd_failed_note = None       # a fresh probe clears the last failure
        self._obd_progress: Optional[str] = None
        self._obd_worker = ObdWorker(adapter_code, kind=kind, port=port)
        self._obd_thread = QThread(self.win)
        self._obd_worker.moveToThread(self._obd_thread)
        self._obd_worker.state.connect(self._on_obd_state)
        self._obd_worker.progress.connect(self._on_obd_progress)
        self._obd_worker.failed.connect(self._on_obd_failed)
        self._obd_thread.started.connect(self._obd_worker.run)
        self._obd_thread.start()

    def _on_obd_progress(self, text: str) -> None:
        """One live step of what the OBD connect is doing right now
        (baud attempts, adapter identification, SEARCHING / BUS INIT...).
        Shown on the activity line until the probe ends either way."""
        self._obd_progress = text

    def _on_obd_state(self, state: dict) -> None:
        first = self._obd_state is None
        self._obd_state = state
        if first:
            self._obd_probing = False
            self._connect_timeout.stop()
            self._first_frame_seen = True     # suppress the no-data watchdog
            self._set_connected(True)
            self._notice(
                f"Connected (OBD-II) - {len(state.get('ecus', []))} ECU(s)")
        self._refresh()

    def _on_obd_failed(self, reason: str) -> None:
        w, th = self._obd_worker, self._obd_thread
        self._obd_worker = None
        self._obd_thread = None
        self._obd_state = None
        self._obd_probing = False
        if w is not None:
            w.stop_capture()
            w.request_stop()
        if self._obd_capture_path:
            self._obd_capture_path = None
            self._capture_active = False
        # A recording that died with the OBD link must not leave a red REC
        # panel behind.
        self._recording_kind = None
        self._reset_player_widget()
        # Logging must stop with the connection on EVERY failure path, not just
        # a deliberate disconnect - otherwise the CSV keeps ticking against an
        # empty session.
        self._stop_csv_logging()
        if th is not None:
            th.quit()
            th.wait()
        self._set_connected(False)
        # Keep the failure visible on the activity line (the modal explains
        # the details; the line records the outcome while the Connect dialog
        # sits open). Cleared by the next _start_obd.
        if reason.startswith("no-vehicle"):
            self._obd_failed_note = "OBD-II: no vehicle answered"
        elif reason.startswith("obd-connect"):
            self._obd_failed_note = "OBD-II: the adapter could not be opened"
        elif reason.startswith("obd-lost"):
            self._obd_failed_note = "OBD-II: the vehicle stopped responding"
        if reason.startswith("obd-lost"):
            # The link died mid-session (adapter pulled, key off): say so and
            # leave the panels cleared, but do NOT reopen the connect dialog or
            # claim "no data received" - the connection worked and then went
            # away, which is a different situation.
            detail = reason.split(": ", 1)[-1]
            self._notice(
                f"Connection lost - {detail}", 10.0)
            return
        if reason.startswith("obd-connect"):
            QMessageBox.warning(
                self.win, "Connection Failed",
                "Could not connect to the adapter for OBD-II.\n\n" + reason)
        else:
            QMessageBox.warning(
                self.win, "No Data Received",
                "No data received from vehicle.\n\n"
                "Nothing answered on either the heavy-duty (J1939/J1708) or "
                "the light-duty OBD-II bus.\n\n"
                "  \u2022  Check the key is ON.\n"
                "  \u2022  Check the adapter is seated in the connector.\n"
                "  \u2022  Heavy-duty: 9-pin / 6-pin diagnostic connector.\n"
                "  \u2022  Cars & light pickups: 16-pin OBD-II port under the dash.")
        self._show_connection_dialog()

    def _refresh_obd(self) -> None:
        """Render the GUI from OBD-II state (replaces the J1939 rendering).

        The component list is the one place the user sees *which* modules are
        on the bus, so it carries the UDS identities collected at connect time:
        an ECU that OBD named gets its serial/part number as a tooltip, and a
        module that answers only UDS still gets a row of its own.
        """
        st = self._obd_state or {}
        ecus = st.get("ecus", [])
        names = st.get("ecu_names", {})
        uds = [m for m in (st.get("uds") or []) if m.response_id is not None]
        by_reply = {m.response_id: m for m in uds}
        sig = ("obd", tuple(sorted((e, names.get(e, "")) for e in ecus)),
               tuple(sorted((m.response_id, str(m.dids.get(0xF18C, "")),
                              str(m.dids.get(0xF187, "")), len(m.dtcs),
                              m.dtc_note) for m in uds)))
        if sig != self._last_components:
            self._last_components = sig
            previous = self.component_list.currentItem()
            previous_key = previous.data(Qt.UserRole) if previous else None
            self.component_list.blockSignals(True)
            self.component_list.clear()
            self.component_list.addItem(QListWidgetItem("OBD-II (SAE J1979)"))
            for e in sorted(ecus):
                name = names.get(e) or "ECU"
                it = QListWidgetItem(f"{name}  (OBD-II 0x{e:X})")
                it.setData(Qt.UserRole, f"obd:{e:X}")
                info = by_reply.get(e)
                if info is not None:
                    it.setToolTip(self._uds_tooltip(info))
                self.component_list.addItem(it)
            # Modules that never answer OBD (ABS, body controllers, ...) but do
            # speak UDS: identified at connect time, listed so the user can see
            # them even though generic OBD has no data for them.
            for m in sorted(uds, key=lambda m: m.request_id):
                if m.response_id in ecus:
                    continue
                it = QListWidgetItem(f"Module 0x{m.request_id:03X}  (UDS)")
                it.setData(Qt.UserRole, f"obd:{m.response_id:X}")
                it.setToolTip(self._uds_tooltip(m))
                self.component_list.addItem(it)
            self.component_list.blockSignals(False)
            # Keep the user's selection if that module is still listed, else
            # select the first ECU so the live table shows a module's data.
            restored = False
            if previous_key is not None:
                for i in range(self.component_list.count()):
                    if self.component_list.item(i).data(Qt.UserRole) == previous_key:
                        self.component_list.setCurrentRow(i)
                        restored = True
                        break
            if not restored and self.component_list.count() > 1:
                self.component_list.setCurrentRow(1)
        self._refresh_table()
        self._refresh_live_data()
        self._refresh_vehicle_info()
        self._refresh_lamps()

    @staticmethod
    def _uds_tooltip(info) -> str:
        """Identity lines for a module, for the component-list tooltip.

        One renderer for BOTH UDS scans: whatever DID keys the result carries
        are printed in Annex C order with uds_obd's name table, so the 11-bit
        scan (4 standard DIDs) and the 29-bit Annex C block (13) read the same
        way and neither needs its own list here.
        """
        from modules.uds_obd import DID_STANDARD, did_name
        where = (info.label if info.reply_label in ("-", info.label)
                 else f"{info.label} -> {info.reply_label}")
        lines = [f"UDS identification ({where})",
                 f"Answers a tool ping: {info.tester_present or '-'}",
                 f"Elevated mode: {info.extended_session or '-'}"]
        for did in sorted(info.dids):
            known = DID_STANDARD.get(did)
            name = (f"{known.name} (0x{did:04X})" if known is not None
                    else did_name(did))
            lines.append(f"{name}: {info.dids[did]}")
        # Stored DTCs as raw records. Deliberately NOT rendered as P/C/B/U
        # codes: 19 02 is a standard service but the numbering inside it is the
        # manufacturer's, so a generic P-code table would invent codes. The
        # STATUS byte is decoded, because its bits ARE standard.
        if info.dtcs:
            lines.append("")
            lines.append(f"UDS DTCs: {len(info.dtcs)} record(s) - raw, "
                         "manufacturer-specific numbering")
            for rec in info.records[:10]:
                lines.append(f"  {rec.hex}   status 0x{rec.status:02X} "
                             f"({rec.status_text})")
            if len(info.dtcs) > 10:
                lines.append(f"  ... +{len(info.dtcs) - 10} more")
        elif info.dtc_note:
            lines.append("")
            lines.append(f"UDS DTCs: {info.dtc_note}")
        return "\n".join(lines)

    def _refresh_obd_table(self) -> None:
        """Fault-code table in OBD-II mode: stored + pending P-codes."""
        t = self.codes_table
        st = self._obd_state or {}
        # OBD-II terminology (there is no J1939-style "active" here):
        # Mode 03 confirmed codes are the ones that turn the MIL on,
        # Mode 07 pending = seen once, Mode 0A permanent = sticks until the
        # repair is verified in use (Mode 04 cannot clear them).
        rows = [("Confirmed (MIL)", c) for c in st.get("stored", [])]
        rows += [("Pending", c) for c in st.get("pending", [])]
        rows += [("Permanent", c) for c in st.get("permanent", [])]
        sig = tuple(rows)
        if sig == getattr(self, "_last_obd_codes_sig", None):
            return
        self._last_obd_codes_sig = sig
        t.setRowCount(len(rows))
        brand = st.get("brand")
        for r, (kind, code) in enumerate(rows):
            desc = mfg_dtc_description(code, brand) or obd_dtc_description(code)
            cells = ("OBD-II", "ISO 15765", code, "", desc, kind,
                     "Emissions (OBD-II)")
            for c, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if c == 0:
                    item.setData(Qt.UserRole, ("obd", kind, code))
                t.setItem(r, c, item)

    def _disconnect(self) -> None:
        was_playing = self._source_kind in ("replay", "csvlog")
        if self._obd_worker is not None:
            self._obd_worker.stop_capture()
            self._obd_worker.request_stop()
        if self._obd_capture_path:
            self._obd_capture_path = None
            self._capture_active = False
        if self._obd_thread is not None:
            self._obd_thread.quit()
            self._obd_thread.wait()
        self._obd_worker = None
        self._obd_thread = None
        self._obd_state = None
        self._obd_command = None
        self._obd_probing = False
        if self._worker is not None:
            self._worker.request_stop()
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait()
        self._worker = None
        self._thread = None
        try:
            self._presence_release()
        except Exception:                                  # noqa: BLE001
            pass
        try:
            self._service_tool_release()
        except Exception:                                  # noqa: BLE001
            pass
        self._source = None
        self._logger = None
        self._combined = None
        # Playing a log stops with the session it was driving: hide the
        # player and drop its timeline. The Graphing window keeps its cards
        # while merely hidden, but a disconnect is a different truck - clear
        # them so the next session starts blank.
        self._stop_playback()
        if self._graph_window is not None:
            try:
                self._graph_window.reset()
            except Exception:                  # noqa: BLE001 - teardown
                pass
        if self._cdl_poll is not None:
            self._cdl_poll.stop()
            self._cdl_poll = None
            connectlog.write("CDL active poll: stopped")
        self._activity.clear()
        self._waiting_buses.clear()
        self.lbl_activity.setText("")
        self._ack_notice = None
        self._last_ack_serial = 0
        self._stop_csv_logging()
        if self._capture_active:
            self._capture_tick()
            self._capture_active = False
        self._capture_timer.stop()
        # Clean up preferences dialog if open
        if hasattr(self, '_pref_dialog') and self._pref_dialog:
            del self._pref_dialog
        self._discovery_timer.stop()
        self._cancel_sweep()
        self._connect_timeout.stop()
        self._watchdog.stop()
        self._first_frame_seen = False
        self._j1939_error = ""
        self._clear_grace_until = 0.0
        self._set_connected(False)
        self._notice("Playback stopped" if was_playing else "Disconnected")

    def _engine_name(self) -> str:
        """A filename-safe engine/machine name (CI make -> NAME mfr -> VIN WMI).

        Falls back to a generic "engine" when the vendor can't be resolved, and
        (worst case) to the first module's hex source address.
        """
        eng = self.session.modules.get(0x00)
        name = None
        if eng is not None:
            if eng.make:
                name = friendly_make(eng.make)
            if not name and eng.name is not None:
                name = manufacturer_name(eng.name.manufacturer)
        if not name and self.session.vin:
            name = wmi_make(self.session.vin)
        if name:
            return _slug(name)
        if eng is not None:
            return "engine"
        if self.session.modules:
            return "0x%02x" % sorted(self.session.modules)[0]
        return "vehicle"

    def _show_logging_dialog(self) -> None:
        """Tools > Logging: choose a user-parameter CSV log or a full bus log."""
        if (self._recording_kind is not None or self._csv_fh is not None
                or self._capture_active or self._obd_capture_path):
            QMessageBox.information(
                self.win, "Logging",
                "A log is already running.\n\n"
                "Stop it with the Stop button in the Log Playback box.")
            return
        if self._csv_play is not None or self._source_kind in ("replay",
                                                              "csvlog"):
            QMessageBox.information(
                self.win, "Logging",
                "A log playback is running.\n\n"
                "Stop it before starting a new log.")
            return
        # No connection check here: the dialog can be opened to set the log
        # folder; the chosen start option checks for a live link itself.
        dlg = LoggingDialog(self.win, log_dir() or _log_root(),
                            obd_mode=self._obd_state is not None)
        if dlg.exec() != QDialog.Accepted:
            return
        chosen = dlg.folder()
        if chosen != (log_dir() or ""):
            set_log_dir(chosen)          # "" resets to the default root
        if dlg.selected_kind() == "raw":
            self._start_raw_capture(chosen or None, show_ui=True)
        else:
            self._start_user_log()

    def _start_user_log(self) -> bool:
        """Pick live parameters and start the human-readable CSV log."""
        if self._obd_state is None and self._source is None:
            QMessageBox.information(self.win, "Logging",
                                    "Connect to a vehicle first.")
            return False
        if not self._log_candidates():
            QMessageBox.information(
                self.win, "Logging",
                "No live-data parameters are available yet.\n\n"
                "Connect to a vehicle and wait for the Live Data list to "
                "populate, then try again.")
            return False
        dlg = ParameterSelectDialog(self.win, self._log_candidates)
        if dlg.exec() != QDialog.Accepted:
            return False
        selected = dlg.selected()
        if not selected:
            return False
        self._start_csv_logging(selected)
        return True

    def _log_candidates(self):
        """Live rows for the Start Logging picker: (addr, name, label, value,
        unit) for every parameter the vehicle is broadcasting right now.

        Values are converted to the user's display units - the same ones the
        logger writes - so the picker's Value column shows exactly what will
        be recorded. Covers OBD-II ECUs and every J1939/J1708/CDL module.
        """
        sys = units()
        rows = []
        if self._obd_state is not None:
            live_by = (self._obd_state or {}).get("live_by_ecu") or {}
            names = (self._obd_state or {}).get("ecu_names") or {}
            for ecu in sorted(live_by):
                label = names.get(ecu) or ("ECU 0x%03X" % ecu)
                for name in sorted(live_by[ecu]):
                    entry = live_by[ecu][name]
                    value, unit = entry if isinstance(entry, tuple) \
                        and len(entry) == 2 else (entry, "")
                    try:
                        vtxt, utxt = convert(_num_text(value), unit, sys)
                    except Exception:         # noqa: BLE001 - display only
                        vtxt, utxt = _num_text(value), unit
                    rows.append((ecu, name, label, vtxt, utxt))
            return rows
        for addr in sorted(self.session.modules):
            mod = self.session.modules[addr]
            label = getattr(mod, "label", "0x%02X" % addr)
            for name, (value, unit) in sorted(
                    self.session.live.get(addr, {}).items()):
                value, unit = convert(value, unit, sys)
                rows.append((addr, name, label, value, unit))
        return rows

    def _start_csv_logging(self, params: list[tuple[int, str]]) -> None:
        d = os.path.join(_log_root(), "logs")
        try:
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, f"{self._engine_name()}_{_timestamp()}.csv")
            self._csv_fh = open(path, "w", encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self.win, "Logging",
                                "Could not start the log:\n\n%s" % exc)
            return
        self._csv_fh.write("timestamp,module,parameter,value,unit\n")
        self._csv_fh.flush()
        self._csv_path = path
        self._csv_params = params
        self._csv_timer.start(250)
        self._begin_recording_ui("csv", path)

    @staticmethod
    def _csv_field(value) -> str:
        """One CSV cell. Values arrive as numbers (OBD live data) as well as
        text, so stringify first - `in` on a float raised TypeError inside the
        250 ms timer and was swallowed, giving an empty log file."""
        text = "" if value is None else str(value)
        if any(c in text for c in ',"\n'):
            return '"' + text.replace('"', '""') + '"'
        return text

    def _csv_tick(self) -> None:
        if self._csv_fh is None:
            return
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        for addr, name in self._csv_params:
            label, entry = self._csv_entry(addr, name)
            if entry is None:
                continue
            value, unit = entry
            value, unit = convert(value, unit, units())
            row = [ts, label, name, value, unit]
            self._csv_fh.write(
                ",".join(self._csv_field(x) for x in row) + "\n")
        try:
            self._csv_fh.flush()
        except Exception:                 # noqa: BLE001
            pass

    def _csv_entry(self, addr: int, name: str):
        """(label, (value, unit)) for a CSV sample, on either bus or OBD-II."""
        if self._obd_state is not None:
            live_by = self._obd_state.get("live_by_ecu") or {}
            names = self._obd_state.get("ecu_names") or {}
            label = names.get(addr) or f"ECU 0x{addr:03X}"
            return label, (live_by.get(addr) or {}).get(name)
        mod = self.session.modules.get(addr)
        label = mod.label if mod is not None else f"0x{addr:02X}"
        return label, self.session.live.get(addr, {}).get(name)

    def _stop_csv_logging(self) -> None:
        self._csv_timer.stop()
        self._csv_params = []
        if self._csv_fh is not None:
            try:
                self._csv_fh.flush()
                self._csv_fh.close()
            except Exception:             # noqa: BLE001
                pass
            self._csv_fh = None
        self._csv_path = None

    def _open_capture_channel(self) -> None:
        """Open the wire-view clients for a running capture (on demand).

        These channels are deliberately NOT opened at connect time: they
        exist only so a capture can record the undecoded wire - raw CAN
        (TP.CM/TP.DT handshakes, proprietary PGNs, other tools'
        transmissions) and, when the vendor INI declares it, the Cat Data
        Link (the 'CAT' protocol - the CDL wire format is CAT-proprietary
        and unverified, so the bytes are captured verbatim for offline
        analysis). Identification never reads them, so they open when a
        capture starts and close when it stops. Multi-client drivers only;
        a single-session adapter keeps exactly its one client
        (CombinedSource.add_source refuses, and logs why).
        """
        if self._combined is None or self._source_kind != "rp1210":
            return
        connected = getattr(self._combined, "_connected", set())
        if "can2" not in connected:
            try:
                from framesource import RawCanSource
                self._combined.add_source(
                    "can2", RawCanSource(
                        self._rp1210_client("CAN:Baud=Auto", passive=True)))
            except Exception as exc:               # noqa: BLE001 - capture is
                connectlog.write(                 # optional, never fatal
                    "raw-CAN capture channel: not available (%s)" % exc)
        if "cdl" not in connected:
            # Cat Data Link: only CAT-family adapters declare the 'CAT'
            # protocol, and only on a device that speaks it (INI Devices=).
            try:
                from rp1210 import protocol_options
                from framesource import RawCdlSource
                a = self._rp1210_adapter
                cat = next((p for p in protocol_options(a.ini_path, a.device_id)
                            if p.split(":", 1)[0].strip().upper() == "CAT"), None)
                if cat:
                    self._combined.add_source(
                        "cdl", RawCdlSource(
                            self._rp1210_client(cat, passive=True)))
            except Exception as exc:               # noqa: BLE001
                connectlog.write(
                    "Cat Data Link capture channel: not available (%s)" % exc)

    def _close_capture_channel(self) -> None:
        """Close the on-demand wire-view clients (capture stopped/lost link)."""
        if self._combined is not None:
            for name in ("cdl", "can2"):
                try:
                    self._combined.remove_source(name)
                except Exception:                   # noqa: BLE001
                    pass

    def _capture_scope(self) -> str:
        """The capture status-bar text naming the channels actually open."""
        scope = "J1939 + J1708"
        connected = getattr(self._combined, "_connected", set())
        if "can2" in connected:
            scope += " + raw CAN"
        if "cdl" in connected:
            scope += " + Cat Data Link"
        return scope

    def _rp1210_client(self, protocol: str, passive: bool = False):
        """One RP1210 client for the connected adapter (in-process or bridge)."""
        from rp1210 import RP1210Source, BridgedRP1210Source
        a = self._rp1210_adapter
        if a is None:
            raise RuntimeError("no adapter is connected")
        if a.dll_path:
            return RP1210Source(a.dll_path, protocol, a.device_id,
                                passive=passive)
        return BridgedRP1210Source(a.bridge_dll, protocol, a.device_id,
                                   passive=passive)

    def _toggle_capture_if_available(self) -> None:
        """Start a raw capture if one is not already running (evidence).

        Best effort: a DM7 send records its own TX/RX trail in the connection
        log, and a raw capture on top of that makes the exchange replayable -
        but a capture that cannot start (no logger, dialog already up) must
        never block the test itself.
        """
        if (self._capture_active or self._obd_state is not None
                or self._logger is None):
            return
        try:
            self._toggle_raw_capture()
        except Exception:                              # noqa: BLE001
            pass

    def _toggle_raw_capture(self) -> None:
        """Internal start/stop of the full-spectrum log (no player UI).

        Kept for evidence paths (a commanded test starts a capture by itself);
        the user-facing entry is Tools > Logging, which calls
        ``_start_raw_capture(show_ui=True)``.
        """
        if self._capture_active or self._obd_capture_path:
            self._stop_raw_capture()
        else:
            self._start_raw_capture(show_ui=False)

    def _start_raw_capture(self, folder: Optional[str] = None,
                           show_ui: bool = True) -> bool:
        """Start the full-spectrum (raw bus) log.

        `folder` is the base log folder chosen in Tools > Logging (None = the
        configured default); the .log lands in its ``captures`` subfolder,
        the same layout Preferences uses. With `show_ui` the Log Playback box
        turns into the red recording indicator.
        """
        base = folder or _log_root()
        d = os.path.join(base, "captures")
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as exc:
            if show_ui:
                QMessageBox.warning(self.win, "Logging",
                                    "Could not create the log folder:\n\n%s" % exc)
            return False

        if self._obd_state is not None:
            return self._start_obd_capture(d, show_ui)

        logger = self._logger
        if logger is None:
            if show_ui:
                QMessageBox.information(self.win, "Logging",
                                        "Connect to a vehicle first.")
            return False
        path = os.path.join(d, f"{self._engine_name()}_{_timestamp()}.log")
        self._open_capture_channel()   # on-demand wire views
        try:
            logger.start(path)
        except OSError as exc:
            if show_ui:
                QMessageBox.warning(self.win, "Logging",
                                    "Could not start the log:\n\n%s" % exc)
            return False
        self._capture_quiet = set()
        self._capture_active = True
        self._capture_timer.start(1000)   # capture audit (and a flush tick)
        if show_ui:
            self._begin_recording_ui("raw", path)
        return True

    def _start_obd_capture(self, folder: str, show_ui: bool) -> bool:
        """Full-spectrum log while in OBD-II mode (raw CAN from the worker)."""
        worker = self._obd_worker
        if worker is None:
            if show_ui:
                QMessageBox.information(self.win, "Logging",
                                        "Connect to a vehicle first.")
            return False
        path = os.path.join(folder, f"obd_{_timestamp()}.log")
        try:
            worker.start_capture(path)
        except OSError as exc:
            if show_ui:
                QMessageBox.warning(self.win, "Logging",
                                    "Could not start the log:\n\n%s" % exc)
            return False
        self._obd_capture_path = path
        self._capture_active = True
        if show_ui:
            self._begin_recording_ui("raw", path)
        return True

    def _stop_raw_capture(self) -> str:
        """Stop the full-spectrum log; returns the path it was writing."""
        if self._obd_capture_path:
            path = self._obd_capture_path
            self._obd_capture_path = None
            if self._obd_worker is not None:
                self._obd_worker.stop_capture()
            self._capture_active = False
            return path
        if not self._capture_active:
            return ""
        self._capture_timer.stop()
        self._capture_tick()
        self._log_capture_summary()
        path = self._logger.path if self._logger is not None else ""
        if self._logger is not None:
            self._logger.stop()            # close the capture file itself
        self._capture_active = False
        self._close_capture_channel()      # the wire view was capture-only
        return path or ""

    def _capture_tick(self) -> None:
        """Keep the capture readable while running, and audit its channels."""
        if self._logger is not None and hasattr(self._logger, '_fh'):
            with self._logger._lock:
                if self._logger._fh is not None:
                    try:
                        self._logger._fh.flush()
                    except Exception:               # noqa: BLE001
                        pass
        self._audit_capture_channels()

    def _audit_capture_channels(self) -> None:
        """Warn ONCE per channel when a wire-view client goes quiet mid-capture.

        `RawCanSource`/`RawCdlSource` swallow every read error on purpose (a
        capture channel must never kill the session), which also means such a
        channel can stop for good without a trace. Found in a 4.2 MB field
        capture: the `can2` lines stop at 73% of the session and
        20,352 J1939 frames are recorded after them - no error, no log line,
        nothing to notice.
        This says it out loud, but only while the session is obviously alive
        (J1939 delivered a frame in the last few seconds), so an idle bus or a
        non-CAT adapter never produces noise.
        """
        combined = self._combined
        stats = getattr(combined, "channel_stats", None)
        if stats is None:
            return
        try:
            table = stats()
            j1939_since = table.get("j1939", (0, None))[1]
            if j1939_since is None or j1939_since > 5.0:
                return      # the session itself is quiet - no verdict today
            for name in ("can2", "cdl"):
                if name in self._capture_quiet \
                        or not combined.channel_connected(name):
                    continue
                frames, since = table.get(name, (0, None))
                if since is not None and since < CAPTURE_SILENCE_S:
                    continue
                self._capture_quiet.add(name)
                connectlog.write(
                    "capture channel %s: no frames for %d s (%d so far) while "
                    "J1939 is still delivering - this wire view stopped; the "
                    "J1939/J1708 views keep recording"
                    % (name, int(CAPTURE_SILENCE_S if since is None else since),
                       frames))
        except Exception:                      # noqa: BLE001 - audit only
            pass

    def _log_capture_summary(self) -> None:
        """One log line: what each channel contributed to the capture."""
        stats = getattr(self._combined, "channel_stats", None)
        if stats is None:
            return
        try:
            parts = ["%s=%d%s" % (name, frames,
                                   "" if since is None
                                   else " (last %ds before the end)" % int(since))
                     for name, (frames, since) in sorted(stats().items())]
        except Exception:                      # noqa: BLE001
            return
        connectlog.write("capture stopped: " + (", ".join(parts) or "nothing"))

    def _check_adapter(self) -> None:
        """Developer > Check Adapter: try every protocol, one client at a time.

        This is the "it connects but I see nothing" instrument. The support
        log records what the app's own connect attempt did; this records what
        the adapter can do AT ALL on this vehicle - every protocol the vendor
        INI declares, each opened separately, with a message count per
        protocol. It answers the questions a single failed connect cannot:
        wrong baud? dead J1939 client? CAT Data Link only? adapter unwilling to
        serve more than one session?
        """
        if getattr(self, '_check_worker', None) is not None:
            QMessageBox.information(self.win, "Check Adapter",
                                    "An adapter check is already running.")
            return
        if self._source is not None:
            QMessageBox.information(
                self.win, "Check Adapter",
                "Disconnect first, then run the check.\n\n"
                "The check opens its own connections to the adapter, so the "
                "live link has to be closed.")
            return
        from rp1210 import get_adapter, list_adapters
        a = get_adapter(self._rp1210_code) if self._rp1210_code else None
        if a is None:
            adapters = list_adapters()
            if not adapters:
                QMessageBox.warning(self.win, "Check Adapter",
                                    "No RP1210 adapter found on this machine.")
                return
            a = adapters[0]
        self._notice(
            f"Checking {a.name} - trying each protocol, this takes a moment...")
        self._check_worker = AdapterCheckWorker(a, 2.5, self.win)
        self._check_worker.done.connect(self._on_adapter_check_done)
        self._check_worker.finished.connect(self._check_worker.deleteLater)
        self._check_worker.start()

    def _on_adapter_check_done(self, report: dict) -> None:
        """Show the sweep result and forget the worker."""
        self._check_worker = None
        self._notice("Adapter check finished")
        if not report or report.get("error"):
            QMessageBox.warning(
                self.win, "Check Adapter",
                "The adapter check could not run:\n\n%s\n\nDetails: %s"
                % (report.get("error") if report else "no result",
                   connectlog.path()))
            return
        from adapter_check import summary
        QMessageBox.information(self.win, "Check Adapter", summary(report))

    def _sniff_bus(self) -> None:
        """Developer > Sniff Bus (raw): dump the adapter's raw receive bytes.

        Opens a separate connection (so it also works when the main link is
        dead) and reads raw buffers with no J1939/J1708 decoding for ~4 s. This
        distinguishes a dead bus from a wrong-protocol/baud one, and writes a
        hex dump to ``<log root>/captures/``.
        """
        if getattr(self, '_sniff_timer', None) is not None:
            return                          # a sniff is already in progress
        from rp1210 import (get_adapter, list_adapters,
                            RP1210Source, BridgedRP1210Source)

        a = None
        if self._rp1210_code:
            a = get_adapter(self._rp1210_code)
        if a is None:
            adapters = list_adapters()
            if not adapters:
                QMessageBox.warning(self.win, "Sniff Bus",
                                    "No RP1210 adapter found on this machine.")
                return
            a = adapters[0]

        # Sniff J1939:Baud=Auto explicitly (ignores the selected protocol) so a
        # 500k/1M vehicle is seen as well as 250k.
        j1939 = a.protocol
        if a.dll_path:
            src = RP1210Source(a.dll_path, j1939, a.device_id)
        else:
            src = BridgedRP1210Source(a.bridge_dll, j1939, a.device_id)
        try:
            src.connect()
        except Exception as exc:                       # noqa: BLE001
            try:
                src.close()
            except Exception:                          # noqa: BLE001
                pass
            QMessageBox.warning(self.win, "Sniff Bus",
                                f"Could not open a raw link:\n{exc}")
            return

        self._sniff_src = src
        self._sniff_lines: list[str] = []
        self._sniff_deadline = time.time() + 4.0
        self._sniff_timer = QTimer(self.win)
        self._sniff_timer.timeout.connect(self._sniff_tick)
        self._sniff_timer.start(20)
        self._notice("Sniffing raw bus traffic...")

    def _sniff_tick(self) -> None:
        """Poll the sniff source for raw buffers until the deadline."""
        h = self._sniff_src.read_raw_hex()
        if h:
            self._sniff_lines.append(h)
        if time.time() >= self._sniff_deadline:
            self._finish_sniff()

    def _finish_sniff(self) -> None:
        timer = self._sniff_timer
        self._sniff_timer = None
        if timer is not None:
            timer.stop()
        src = self._sniff_src
        self._sniff_src = None
        if src is not None:
            try:
                src.close()
            except Exception:                          # noqa: BLE001
                pass
        lines = self._sniff_lines
        self._sniff_lines = []

        path = "(could not write dump file)"
        try:
            d = os.path.join(_log_root(), "captures")
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, f"sniff_{_timestamp()}.hex")
            with open(path, "w", encoding="ascii") as f:
                f.write("\n".join(lines) + ("\n" if lines else ""))
        except OSError:
            pass

        self._notice("Raw sniff finished")
        if lines:
            QMessageBox.information(
                self.win, "Sniff Bus",
                f"Captured {len(lines)} raw buffers — the bus IS carrying traffic.\n\n"
                f"Hex dump saved to:\n{path}")
        else:
            QMessageBox.warning(
                self.win, "Sniff Bus",
                "No raw bytes captured in 4 seconds — the bus looks silent.\n\n"
                "Check the vehicle key is ON, the adapter is seated in the "
                "diagnostic connector, and try the J1708 protocol (this truck "
                "may be a J1708-only vehicle).\n\n"
                f"Hex dump saved to:\n{path}")

    def shutdown(self) -> None:
        """Stop the reader thread cleanly (idempotent). Called on app quit so
        the background QThread does not outlive the window and crash on exit."""
        if self._graph_window is not None:
            try:
                self._graph_window.close()
            except Exception:                 # noqa: BLE001 - shutdown best effort
                pass
            self._graph_window = None
        worker = self._check_worker
        if worker is not None:
            # A sweep in flight keeps the process alive after the window
            # closes: wait for the current protocol step to finish (bounded -s
            # by the dwell), then let it go.
            self._check_worker = None
            try:
                worker.wait(4000)
            except Exception:                 # noqa: BLE001
                pass
        if self._thread is not None:
            self._disconnect()
        # Remember the GUI layout (splitter + column widths) for next launch.
        try:
            self._save_ui_layout()
        except Exception:
            pass   # layout must never block shutdown

    # -------------------------------------------------------- processing --- #
    def _on_frame(self, tagged) -> None:
        # A frame already queued on the GUI thread when the session stopped
        # must not be decoded into the next one (e.g. a log playback that
        # started right after a capture finished) - there is no source now.
        if self._source is None:
            return
        if tagged.protocol == "can2":
            return      # wire-view channel: capture-only (logged at the
                        # source; raw CAN is analysed offline from the
                        # capture, never decoded live)
        # Count first, log the first frame per bus, THEN decode. The support
        # log has to record what the adapter delivered even if a decoder
        # throws: an exception in a Qt slot goes to stderr and nowhere else,
        # so "heard nothing" and "heard one frame then lost the bus" used to
        # look identical in connection.log (field case 2026-11-25, USB-Link 2,
        # where all eight attempts ended at "channel j1708: open").
        self._frames_seen[tagged.protocol] = \
            self._frames_seen.get(tagged.protocol, 0) + 1
        if tagged.protocol not in self._first_logged:
            self._first_logged.add(tagged.protocol)
            connectlog.write("first frame %s: %s"
                             % (tagged.protocol, self._frame_sample(tagged)))
        self.session.handle(tagged)
        # Keep the test command channel's answers for a running
        # test exchange (the reply echo is the only "consent" this
        # channel gives - there is no DM10 on it).
        if tagged.protocol == "j1939":
            fr = tagged.frame
            if fr.pgn == PGN.DM10:
                # The test-support answer, logged with the same TX/RX trail
                # as the request: a controller that answers a global request
                # is otherwise invisible in the log.
                connectlog.write("DM10 answer RX " + fr.to_log_line())
            if fr.pgn in (PGN.DM8, 0x00E800, 0xDA00, 0xDB00):
                # Test results / acknowledgement for a DM7 command we sent,
                # or a UDS reply (0x18DA.. / 0x18DB..) for a routine run.
                with self._diag_lock:
                    self._diag_replies.append(fr)
                    del self._diag_replies[:-64]
            # The whole proprietary-B block (PF 0xEF): a command goes out
            # on one group and the engine's answer can come back addressed
            # to the tool in the low byte, which reads as another PGN.
            if 0xEF00 <= fr.pgn <= 0xEFFF:
                with self._ef00_lock:
                    self._ef00_replies.append(fr)
                    del self._ef00_replies[:-64]
                # Keep the answers a test exchange waits for in
                # the connection log, so a silent run is diagnosable from the
                # file alone (the channel also carries unrelated traffic, so
                # only the two answer families are written).
                if (fr.destination == 0xFA
                        and bytes(fr.data[:1]) in (b"\x97", b"\xF0")):
                    connectlog.write("test run RX " + fr.to_log_line())
        # Track which protocol produced data (for the per-bus LEDs) and, if this
        # is the first frame on any protocol, declare the link live.
        if tagged.protocol == "j1708":
            if not self._seen_j1708:
                self._seen_j1708 = True
                self._waiting_buses.discard("j1708")
                self._notice("J1708: answer received", 3.0)
                if self._first_frame_seen:
                    self._set_connected(True)   # J1708 bus just came alive
        elif tagged.protocol == "cdl":
            # A CDLMessage from the decoded CDL client, or a raw CdlFrame
            # from the capture channel - the session's CDL handler decodes
            # both, so a capture lights up the module list the same way.
            if not self._seen_cdl:
                self._seen_cdl = True
                self._waiting_buses.discard("cdl")
                self._notice("CDL: answer received", 3.0)
                if self._first_frame_seen:
                    self._set_connected(True)   # CDL bus just came alive
        elif not self._seen_j1939:
            self._seen_j1939 = True
            self._waiting_buses.discard("j1939")
            self._notice("J1939: answer received", 3.0)

        # First real frame proves the link is actually carrying vehicle data;
        # only now is it safe to go green and cancel the no-data watchdog.
        if not self._first_frame_seen:
            self._first_frame_seen = True
            self._connect_timeout.stop()
            # The rate that worked is now the live link: stop retrying.
            self._baud_retries = []
            if self._protocol_override:
                self._j1939_rate = (self._protocol_override
                                    .split("Baud=")[-1] + "k")
            self._protocol_override = None
            self._set_activity("retry", None)
            self._set_connected(True)
            if self._j1939_error and not self._seen_j1939:
                self._notice(
                    "Connected (J1708 only) - J1939 unavailable: "
                    + self._j1939_error)
            elif self._source_kind == "replay":
                self._notice("Playing " + os.path.basename(
                    self._replay_path or "log"))
            else:
                self._notice("Connected")
            # Once the link is live, sweep every source address for silent
            # ECUs that might hold the VIN / component ID (live J1939 only;
            # in CDL mode there is no J1939 client to sweep with).
            if self._source_kind == "rp1210" and not self._rp1210_cdl:
                self._start_sweep()
        # Feed the deadman watchdog once the link is live. Live RP1210 links
        # only: a replay/simulator source has no 'vehicle went silent' notion
        # (a replay simply ends), so it must not trip the lost-link error.
        if self._source_kind == "rp1210":
            self._watchdog.start(WATCHDOG_MS)

    @staticmethod
    def _frame_sample(tagged) -> str:
        """One-line shape of a received frame, for the support log.

        Deliberately small and defensive: it runs on each bus's first frame of
        a session and must never be the reason a connect fails.
        """
        try:
            frame = tagged.frame
            if tagged.protocol == "j1939":
                return ("PGN 0x%04X src 0x%02X dst 0x%02X %dB %s"
                        % (frame.pgn, frame.source, frame.destination,
                           len(frame.data),
                           bytes(frame.data[:8]).hex().upper()))
            raw = bytes(getattr(frame, "raw", b"") or b"")
            if tagged.protocol == "j1708":
                return ("MID %s %dB %s" % (getattr(frame, "mid", "?"),
                                            len(raw), raw[:8].hex().upper()))
            return "%dB %s" % (len(raw), raw[:8].hex().upper())
        except Exception:                 # noqa: BLE001 - diagnostics only
            return "(unreadable frame)"

    def _frames_text(self) -> str:
        """Per-bus received-frame totals for the support log."""
        try:
            if not self._frames_seen:
                return "nothing received"
            return ", ".join("%s=%d" % (bus, n)
                             for bus, n in sorted(self._frames_seen.items()))
        except Exception:                 # noqa: BLE001
            return "(counts unavailable)"

    def _on_error(self, msg: str) -> None:
        """The reader thread surfaced a fatal error (adapter unplugged, bus
        lost, or an RP1210 read error)."""
        self._connection_lost(f"The connection to the vehicle was lost.\n\n{msg}")

    def _on_watchdog_timeout(self) -> None:
        """Fired when frames stop arriving mid-session (a silent bus loss the
        adapter reports as 'no message' rather than a hard error)."""
        # A DTC clear makes some ECUs re-run their self-test and go quiet for a
        # few seconds; don't treat that as a lost link. Re-arm and keep waiting.
        if time.monotonic() < self._clear_grace_until:
            self._watchdog.start(WATCHDOG_MS)
            return
        self._connection_lost(
            f"The vehicle stopped sending data.\n\n"
            f"No messages were received for {WATCHDOG_MS // 1000} seconds. "
            "Check that the adapter is still connected and the vehicle bus "
            "is powered.")

    def _connection_lost(self, detail: str) -> None:
        """Common teardown for a lost link: stop the reader, blank every value,
        and put up a single 'Connection Lost' dialog."""
        connectlog.write("connection lost: "
                         + detail.replace("\n\n", " - ").replace("\n", " ")
                         + " (since connect: " + self._frames_text() + ")")
        self._disconnect()
        self._clear_screen()
        self._notice("Connection lost")
        QMessageBox.critical(
            self.win, "Connection Lost",
            f"{detail}\n\nReconnect from the Connection menu when you're ready.")

    def _clear_screen(self) -> None:
        """Blank every vehicle value (module list, fault codes, live data,
        identification, lamps, graph) so a lost connection leaves no stale
        data on screen."""
        self.session = CombinedSession()
        self._seen_j1939 = False
        self._seen_j1708 = False
        self._seen_cdl = False
        self._j1939_error = ""
        self._current_addr = None
        self._graph_param = None
        # The UDS sweep results belong to the connection that produced them.
        self._uds_modules = {}
        self._last_components = None
        self._last_table_sig = None
        self._live_rows_keys = None
        self.component_list.clear()
        self.codes_table.setRowCount(0)
        self.live_table.setRowCount(0)
        self.live_graph.reset()
        self._refresh_vehicle_info()
        self._refresh_lamps()

    def _arm_baud_retries(self) -> None:
        """Queue the explicit J1939 rates to try if the bus stays silent.

        ``Baud=Auto`` lets the adapter detect the rate, but auto-baud needs
        traffic to sync on: a quiet 250 k engine bus at key-on can leave the
        adapter accepting the protocol and never delivering a frame. That has
        no error to react to - the no-data watchdog fires instead - so the
        timeout path reconnects pinned to 250 k and then 500 k.

        1 Mbit/s is deliberately NOT queued here: each retry costs the user 4 s
        before the OBD-II fallback, 250/500 k cover the machines this app
        targets, and the adapters that matter auto-detect 1 M anyway. (The
        refusal ladder does try ':Baud=1000', which costs nothing but a log
        line when an adapter rejects it.)

        Armed only for a fresh J1939 connection: a retry that is already
        pinned must keep the remaining queue rather than re-arm it.
        """
        if self._protocol_override is not None or self._source_kind != "rp1210":
            return
        self._baud_retries = []
        try:
            from rp1210 import get_adapter
            a = get_adapter(self._rp1210_code) if self._rp1210_code else None
        except Exception:                    # noqa: BLE001 - never block a connect
            a = None
        if a is not None and a.protocol.upper().startswith("J1939"):
            self._baud_retries = ["J1939:Baud=250", "J1939:Baud=500"]

    def _on_connect_timeout(self) -> None:
        """Fired when source.connect() succeeded but no frames arrived, i.e.
        there is no real vehicle on the (J1939/J1708) bus.

        A silent bus is retried first at each explicit J1939 rate, because the
        most common cause is auto-baud never syncing - with no error to tell
        us. Only then probe the light-duty OBD-II (J1979) bus on the same
        adapter: many vehicles - and every 2008+ car/light pickup - speak
        OBD-II instead. If that also finds nothing, revert to red, tell the
        user, and hand them back to the connection dialog."""
        if self._first_frame_seen:
            return
        j1939_dead = bool(self._j1939_error)   # cleared by _disconnect()
        silent = ("no vehicle data in %d s - "
                  % (CONNECT_TIMEOUT_MS // 1000))
        self._disconnect()
        # Single-client adapters: swap the channel before spending the four
        # seconds-per-rate. On a J1587-only vehicle the J1939 client opens
        # happily (nothing checks the CAN bus), so "J1939 first" is one wasted
        # connect - and the old "J1708 fallback" never fired, because it only
        # reacted to a REFUSED protocol. Live case: a 2004 Peterbilt 379 on a
        # 6-pin (J1708-only) plug with the USB-Link 2, 2026-11-25.
        if (self._source_kind == "rp1210" and self._exclusive_connect
                and not self._j1708_first):
            self._j1708_first = True
            connectlog.write(silent + "re-opening the single client as J1708 "
                             "(J1587-only vehicles cannot answer on J1939)")
            self._notice("No data on the J1939 client - retrying as J1708...")
            self._connect()
            return
        if self._source_kind == "rp1210" and self._baud_retries \
                and not j1939_dead:
            self._protocol_override = self._baud_retries.pop(0)
            rate = self._protocol_override.split("Baud=")[-1]
            connectlog.write(silent + "retrying J1939 at %s kbaud" % rate)
            self._set_activity("retry",
                               f"no data at the automatic rate - retrying "
                               f"J1939 at {rate} kbaud")
            self._notice(
                f"No data at the automatic rate - retrying J1939 at {rate} "
                f"kbaud")
            self._connect()
            return
        if self._source_kind == "rp1210" and not self._obd_tried \
                and self._rp1210_code:
            self._obd_tried = True
            self._obd_probing = True
            connectlog.write(silent + "probing OBD-II (ISO15765) as a fallback")
            self._set_connected(False)   # renders the probing state
            self._start_obd(self._rp1210_code)
            return
        connectlog.write(silent + "every bus stayed silent - gave up and "
                         "returned to the Connect dialog")
        # Say what each bus actually delivered, and the one thing a pre-J1939
        # truck needs to hear: a 6-pin plug carries no CAN at all, and a 9->6
        # adapter that routes the CAN pins, passes no battery, or swaps the
        # J1708 pair looks exactly like a dead vehicle. (Two old trucks failed
        # this way - 2007 Freightliner, 2004 Peterbilt 379.)
        message = ("No data received from vehicle.\n\n"
                   "The adapter connected, but no vehicle data was received "
                   "(%s).\n\n" % self._frames_text())
        if not self._frames_seen.get("j1939"):
            message += (
                "No J1939 traffic was heard at all. A truck with only a 6-pin "
                "diagnostic plug (pre-~2007) carries J1587/J1708 on pins A/B "
                "and 12 V on C/D - a 9-pin-to-6-pin adapter that routes the "
                "CAN pins, passes no battery, or swaps A/B looks exactly like "
                "this: the adapter is fine, the vehicle is not reaching it.\n\n")
        message += (
            "Common causes:\n"
            "  \u2022  Vehicle key is OFF \u2014 most controllers only broadcast "
            "with the key ON.\n"
            "  \u2022  The diagnostic connector's CAN/J1708 pins aren't wired "
            "through the adapter.\n"
            "  \u2022  The adapter is not seated firmly in the connector.\n\n"
            "Check the key is ON and the adapter is seated, then try again. "
            "You can also choose the Simulator, or play a saved log with "
            "File > Load Log File.")
        QMessageBox.warning(self.win, "No Data Received", message)
        self._show_connection_dialog()

    def _show_release_notes_once(self) -> None:
        """Show the release notes ONCE, right after an update.

        Fires when the user updates to a NEW minor/patch release (a section
        is written only on a minor/patch bump, so the popup is once-per-
        release, not once-per-build):

        * the config records the last version seen every run; the popup gates
          on the MAJOR.MINOR.PATCH release portion differing from what the
          user last ran, so intra-minor build updates do NOT re-show it;
        * a config that proves prior use (first_run_done) but has NO
          recorded version is an upgrader from a PRE-popup build - exactly
          the case that missed the first popup (2026-11-13: a friend
          updated from 0.2.0.145, which never wrote the key, and saw
          nothing); the popup fires for them too;
        * a config with neither (genuinely fresh install, or first run)
          records silently - the first-launch setup dialog is greeting
          enough; every normal start afterwards sees the same version and
          shows nothing. The notes are the current release's CHANGELOG.md
          section (titled MAJOR.MINOR.PATCH), shipped inside the app
          (releasenotes.py, generated by make_release_notes.py at build
          time); running from source before a build has no generated file
          and shows nothing.
        """
        try:
            import releasenotes
        except ImportError:
            return                      # source checkout: nothing shipped
        current = full_version()
        release = release_version()     # MAJOR.MINOR.PATCH, the changelog key
        if releasenotes.NOTES_VERSION != release:
            return                      # notes don't match this release: skip
        last = last_version_seen()
        # Compare only the release portion so an intra-minor build update does
        # not re-show notes the user already saw for this release.
        last_release = None if last is None else ".".join(last.split(".")[:3])
        updated = (last_release is not None and last_release != release) or \
                  (last is None and first_run_done())
        if updated:
            dlg = QDialog(self.win)
            dlg.setWindowTitle(f"What's new in OpenTruck {release}")
            dlg.resize(600, 520)
            lay = QVBoxLayout(dlg)
            view = QTextBrowser(dlg)
            view.setMarkdown(releasenotes.NOTES)
            lay.addWidget(view)
            btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok,
                                    parent=dlg)
            btns.accepted.connect(dlg.accept)
            lay.addWidget(btns)
            dlg.exec()
        # Record this version even when nothing was shown (first run), so
        # the popup is genuinely once-per-update and never once-per-start.
        set_last_version_seen(current)

    # ---------------------------------------------------------- activity --- #
    _ACTIVITY_ORDER = ("playback", "connect", "retry", "obd",
                       "modules", "bus", "cdl", "sweep")

    def _set_activity(self, key: str, text: Optional[str]) -> None:
        """Set (or clear with None) one part of the bottom activity line."""
        if text is None:
            self._activity.pop(key, None)
        else:
            self._activity[key] = text
        self._render_status()

    def _render_status(self) -> None:
        """Compose the ONE status label: notices first, then activity parts.

        There is exactly one status module in the window - this label, on
        the LEFT of the status bar. Transient notices (ECU acknowledgements,
        clear results, disconnects, ...) render inside it ahead of the
        activity parts and expire; nothing else writes to the status bar,
        so the user never sees two bars telling two stories.
        """
        parts: list[str] = []
        now = time.monotonic()
        for field in ("_status_notice", "_ack_notice"):
            notice = getattr(self, field, None)
            if notice is None:
                continue
            if now < notice[1]:
                parts.append(notice[0])
            else:
                setattr(self, field, None)
        parts.append(
            " | ".join(self._activity[k] for k in self._ACTIVITY_ORDER
                       if k in self._activity))
        self.lbl_activity.setText("  |  ".join(p for p in parts if p))

    def _notice(self, text: str, secs: float = 6.0) -> None:
        """Show a transient notice inside the single status label (seconds)."""
        self._status_notice = (text, time.monotonic() + secs)
        self._render_status()

    def _refresh_activity(self) -> None:
        """Recompose the live activity-line parts from the current state.

        Runs on every 250 ms refresh so the user always sees what the
        program is doing: which buses answered, how many modules are
        identified, what is still being probed or swept.
        """
        if self._source is None and self._obd_worker is None:
            # A Start Logging CSV has no frame source behind it, but its timer
            # and notices still need the 250 ms re-render (otherwise the
            # "Playing ..." notice never expires).
            if self._csv_play is not None:
                self._activity["playback"] = (
                    "log playback: "
                    + os.path.basename(self._csv_play.get("path") or "log"))
                self._render_status()
            return
        if self._source_kind == "replay" and self._replay_path:
            self._activity["playback"] = (
                "log playback: " + os.path.basename(self._replay_path))
        else:
            self._activity.pop("playback", None)
        # Connect phase: opened buses that have not produced data yet.
        if self._waiting_buses:
            waited = ", ".join(sorted(self._waiting_buses))
            head = ("no answer from: "
                    if time.time() - self._connect_started > 10.0
                    else "waiting for data on: ")
            self._activity["connect"] = head + waited
        else:
            self._activity.pop("connect", None)
        # Module identification progress. The criterion must MATCH what the
        # component list shows, or the count reads wrong (field report: the
        # line said "2 modules identified" while the list named six):
        #   J1939 - a claimed NAME, a CI make string, or a standard
        #           preferred-address role (the list names it "Engine #1"
        #           from the address map even when the ECU never claims);
        #   J1708 - the MID table names every module;
        #   CDL   - a wire-read identity string.
        mods = self.session.modules if self.session is not None else {}
        if self._first_frame_seen and mods:
            def _identified(a: int, m) -> bool:
                if a >= CDL_KEY_BASE:
                    return bool(getattr(m, "identity", None))
                if a >= J1708_KEY_BASE:
                    return True       # the MID table names every J1708 module
                return (getattr(m, "name", None) is not None
                        or bool(getattr(m, "make", None))
                        or preferred_address_name(a) is not None)
            pending = sum(0 if _identified(a, m) else 1
                          for a, m in mods.items())
            if pending:
                self._activity["modules"] = (
                    "%d of %d modules identified"
                    % (len(mods) - pending, len(mods)))
            else:
                self._activity["modules"] = "%d modules identified" % len(mods)
        else:
            self._activity.pop("modules", None)
        # Which buses are carrying data (and the J1939 rate when a silent-bus
        # retry pinned it - the driver does not report what Auto synced).
        buses = []
        if self._seen_j1939:
            buses.append("j1939 " + self._j1939_rate if self._j1939_rate
                         else "j1939")
        if self._seen_j1708:
            buses.append("j1708")
        if self._seen_cdl:
            buses.append("cdl")
        if buses:
            self._activity["bus"] = ", ".join(buses) + " live"
        else:
            self._activity.pop("bus", None)
        # CDL poll: how many controllers, how many codes read back.
        if self._cdl_poll is not None and self._cdl_poll.isActive():
            cdl = self.session.cdl
            codes = sum(len(m.active_dtcs) for m in cdl.modules.values())
            text = "cdl poll: %d controller(s)" % len(cdl.modules)
            if codes:
                text += ", %d fault code(s)" % codes
            self._activity["cdl"] = text
        else:
            self._activity.pop("cdl", None)
        # One-shot J1939 address sweep in progress.
        if self._sweep_timer.isActive() and self._sweep_queue:
            self._activity["sweep"] = ("sweeping for silent ECUs (0x%02X)"
                                       % self._sweep_queue[0])
        else:
            self._activity.pop("sweep", None)
        # OBD-II mode: probing (show the LIVE step - baud attempts, adapter
        # identification, the adapter's own SEARCHING / BUS INIT lines) or
        # connected.
        if self._obd_probing:
            step = self._obd_progress or "probing for the vehicle - no " \
                                         "answer yet"
            if self._obd_kind == "elm":
                self._activity["obd"] = f"OBD-II (ELM327): {step}"
            else:
                # The RP1210 kind is the FALLBACK when the heavy-duty buses
                # were silent - keep that reason visible alongside the step.
                self._activity["obd"] = f"heavy-duty bus silent - OBD-II: {step}"
        elif self._obd_state is not None:
            self._activity["obd"] = ("OBD-II: %d ECU(s)"
                                     % len(self._obd_state.get("ecus", [])))
        elif self._obd_failed_note:
            self._activity["obd"] = self._obd_failed_note
        else:
            self._activity.pop("obd", None)
        # Render through _render_status, NOT a direct setText: the 250 ms
        # tick must re-compose notices + activity together, or a notice
        # shown by _notice() gets wiped a quarter-second later.
        self._render_status()

    # ---------------------------------------------------------- refresh --- #
    def _refresh(self) -> None:
        self._refresh_activity()
        if self._csv_play is not None:
            # Start Logging CSV playback: its own timeline, no session behind
            # it, so it must not fall through to the vehicle rendering.
            self._refresh_csv_playback()
            self._refresh_player()
            return
        self._refresh_player()
        if self._obd_state is not None:
            self._graph_tick()   # the graph feeds off this tick - do not skip
            self._refresh_obd()
            return
        # Time-based protocol work: re-ask PGNs whose ECU said "response
        # pending", and report any refusal in the status bar.
        self.session.poll()
        self._show_ack_feedback()
        # Only modules with something to show: identified, live data, or
        # fault codes. Unknown addresses that report nothing are ignored.
        modules = self.session.visible_modules()
        addrs = sorted(modules)
        sig = [(a, modules[a].label) for a in addrs]
        if sig != self._last_components:
            self._last_components = sig
            self.component_list.blockSignals(True)
            self.component_list.clear()
            for a, _label in sig:
                # Bus first (J1939 / J1708) - the numeric address is clutter in
                # the normal view, so it moves to the tooltip.
                it = QListWidgetItem(f"{self._bus_tag(a)}  {modules[a].label}")
                it.setData(Qt.UserRole, a)
                it.setToolTip(self._module_tooltip(a))
                self.component_list.addItem(it)
            if self._current_addr in addrs:
                self.component_list.setCurrentRow(addrs.index(self._current_addr))
            elif addrs:
                self.component_list.setCurrentRow(0)
            self.component_list.blockSignals(False)
            cur = self.component_list.currentItem()
            self._current_addr = cur.data(Qt.UserRole) if cur else None
        self._refresh_table()
        self._refresh_live_data()
        self._refresh_vehicle_info()
        self._refresh_lamps()
        self._graph_tick()
        # Ack-notice expiry and rendering are handled in _render_status -
        # the notice shows inside the single status label and expires
        # there; no separate message channel exists any more.

    def _show_ack_feedback(self) -> None:
        """Report the latest ECU acknowledgement in the status bar.

        An empty result because the ECU *refused* a request is a different
        story from one it cannot answer, or is still working on - the J1939
        acknowledgement says which. Only a change is reported, and a plain
        positive ACK stays silent (it needs no explanation).
        """
        j = self.session.j1939
        if j.ack_serial == self._last_ack_serial:
            return
        self._last_ack_serial = j.ack_serial
        ack = j.last_ack
        if not ack or ack["control"] == 0:
            return
        address = j.last_ack_address or 0
        key = (address, ack["control"], ack["pgn"])
        now = time.monotonic()
        last = self._ack_seen.get(key)
        self._ack_seen[key] = now
        if last is not None and now - last < 30.0:
            return          # same story, recently told
        if len(self._ack_seen) > 200:
            self._ack_seen.clear()
            self._ack_seen[key] = now
        what = pgn_name(ack["pgn"]) or f"PGN 0x{ack['pgn']:05X}"
        text = f"0x{address:02X}: {ack['name']} for {what}"
        self._ack_notice = (text, now + 6.0)
        self._render_status()   # show it immediately, not on the next tick

    def _on_module_changed(self, current, _previous) -> None:
        data = current.data(Qt.UserRole) if current else None
        if isinstance(data, tuple) and data and data[0] == "csv":
            # A module in a replayed Start Logging CSV: its parameters come
            # from the recorded timeline, not from a live session.
            if self._csv_play is not None:
                self._csv_play["selected"] = data[1]
            self._current_addr = None
            self._graph_param = None
            self.live_graph.reset()
            self._refresh_live_data()
            return
        if isinstance(data, str) and data.startswith("obd:"):
            try:
                self._obd_selected = int(data.split(":")[1], 16)
            except (ValueError, TypeError):
                self._obd_selected = None
            self._current_addr = None
            self._graph_param = None
            self._set_obd_focus(None)
            self.live_graph.reset()
            self._refresh_live_data()
            return
        self._obd_selected = None
        self._current_addr = data
        self._graph_param = None
        self._set_obd_focus(None)
        self.live_graph.reset()
        self._refresh_table()
        self._refresh_live_data()

    def _refresh_table(self) -> None:
        if self._obd_state is not None:
            self._refresh_obd_table()
            return
        t = self.codes_table
        # Show ALL codes from ALL modules (not just the selected one). Every row
        # carries the full identity: the reporting module + its source address
        # (SA, or MID on J1708), the SPN (or J1708 PID/SID), and the FMI — so
        # identical SPN/FMI codes from different modules never collapse. All
        # ACTIVE codes are listed first, then PENDING (DM6: seen once, not yet
        # confirmed - never in DM1, so no duplicate rows), then all INACTIVE.
        rows = []
        for kind, attr in (("Active", "active_dtcs"),
                           ("Pending", "pending_dtcs"),
                           ("Inactive", "previous_dtcs")):
            for a in sorted(self.session.modules):
                m = self.session.modules[a]
                for d in getattr(m, attr, ()):
                    rows.append((a, kind, d))
        # UDS-on-J1939 stored records (19 02) are deliberately NOT shown here.
        # Their numbers are manufacturer-assigned, so most of them resolve to
        # nothing and read as random unsupported codes; the panel stays with
        # the J1939-73 codes. The UDS identification block still rides the
        # module list and its tooltip, where it belongs.
        # The cache key must carry everything the CELLS depend on, not just the
        # code numbers: the description and the module class are resolved from
        # the module's identity (NAME function/manufacturer, CI make, model). A
        # module can broadcast a code BEFORE it claims its address - the Deere
        # 470P capture sends DM2 from 0x1E about 11k frames before that
        # module's NAME arrives - and a signature built from the codes alone
        # then caches "Refer to OEM" + the address-derived role for the rest of
        # the session, hiding text the brand table resolves perfectly well.
        sig_rows = []
        for a, kind, d in rows:
            m = self.session.modules[a]
            mname = getattr(m, "name", None)
            sig_rows.append((a, kind, d["spn"], d["fmi"], d["occ"],
                             m.role,
                             getattr(m, "make", None),
                             getattr(m, "vehicle_make", None),
                             getattr(mname, "manufacturer", None),
                             getattr(m, "model", None)))
        sig = tuple(sig_rows)
        if sig == self._last_table_sig:
            return
        self._last_table_sig = sig
        t.setRowCount(len(rows))
        for r, (a, kind, d) in enumerate(rows):
            m = self.session.modules[a]
            # Role for code resolution: the NAME's function when there is one,
            # otherwise the address-derived role (so a module that never claims
            # an address still gets the right generic/Refer-to-OEM decision).
            # Same getattr discipline as _report_dtcs: CDL controllers have
            # no NAME object, and a direct m.name threw mid-render here and
            # blanked the whole fault-code table (field report, build 151).
            mname = getattr(m, "name", None)
            component = (function_name(mname.function)
                         if mname is not None and mname.function in FUNCTION_NAMES
                         else preferred_address_name(a))
            # Module identity for code resolution: its own CI make, else the
            # chassis make (a body module reports the chassis maker's codes).
            make = (friendly_make(m.make) if getattr(m, "make", None)
                    else getattr(m, "vehicle_make", None))
            mfr = mname.manufacturer if mname is not None else None
            desc = d.get("desc") or resolve_code_description(
                d["spn"], d["fmi"], component=component, make=make,
                mfr=mfr, cm=d.get("cm", 0),
                model=getattr(m, "model", None))
            num = d.get("num", str(d["spn"]))
            # CDL FMI is a DIFFERENT vocabulary from J1939/J1708 FMI (CDL
            # FMI 0 is "High", not "data valid but above normal") - the
            # J1939 table would mislabel every Cat Data Link code.
            fmi_text = (cdl_fmi_name(d["fmi"]) if a >= CDL_KEY_BASE
                        else fmi_name(d["fmi"]))
            cells = (m.role, self._bus_tag(a), num, str(d["fmi"]), desc,
                     kind, fmi_text)
            for c, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if c == 0:
                    item.setData(Qt.UserRole, (a, kind, d))
                    # The class is what the column is for; the full identity
                    # (engine model, ECU serial...) stays one hover away.
                    item.setToolTip(m.label)
                if c == 1:
                    # The address stays available as a tooltip: useful when
                    # debugging, clutter in the normal view.
                    item.setToolTip(self._key_text(a))
                t.setItem(r, c, item)

    def _render_live_rows(self, rows: list[tuple[str, str, str, str]]) -> None:
        """Render the Live Data table without losing the user's place.

        ``rows`` is ``[(canonical_key, label, value, unit), ...]``. A live bus
        changes a value on almost every 250 ms tick, and the old code rebuilt
        every cell each time; that reset the vertical scrollbar to the top, so
        scrolling down to a parameter and clicking it (to graph it) bounced
        the list back to the top. While the same parameters are listed only
        the cell text is updated; when the row set genuinely changes, the
        scroll position and the selected parameter are restored afterwards.
        """
        t = self.live_table
        keys = [row[0] for row in rows]
        if keys == self._live_rows_keys and t.rowCount() == len(rows):
            for r, (_k, label, value, unit) in enumerate(rows):
                self._set_live_cell(r, 0, label)
                self._set_live_cell(r, 1, value)
                self._set_live_cell(r, 2, unit)
            return

        bar = t.verticalScrollBar()
        scroll = bar.value()
        selected = None
        cur = t.currentRow()
        if 0 <= cur < t.rowCount():
            item = t.item(cur, 0)
            if item is not None:
                selected = item.data(Qt.UserRole) or item.text()

        t.blockSignals(True)
        t.setRowCount(len(rows))
        for r, (key, label, value, unit) in enumerate(rows):
            item = QTableWidgetItem(label)
            item.setData(Qt.UserRole, key)       # canonical key
            t.setItem(r, 0, item)
            t.setItem(r, 1, QTableWidgetItem(value))
            t.setItem(r, 2, QTableWidgetItem(unit))
        t.blockSignals(False)
        self._live_rows_keys = keys

        # Keep the graphed/selected parameter selected across the rebuild,
        # then put the scrollbar back where the user left it.
        target = self._graph_param if self._graph_param is not None else selected
        if target is not None:
            for r, (key, _label, _value, _unit) in enumerate(rows):
                if key == target:
                    t.selectRow(r)
                    break
        bar.setValue(min(scroll, bar.maximum()))

    def _set_live_cell(self, r: int, c: int, text: str) -> None:
        """Update one cell in place (never replaces the item, so a live
        refresh cannot disturb the selection or the scrollbar)."""
        t = self.live_table
        item = t.item(r, c)
        if item is None:
            t.setItem(r, c, QTableWidgetItem(text))
        elif item.text() != text:
            item.setText(text)

    def _live_scope_text(self) -> str:
        """What module the Live Data rows belong to (for the Graphing window)."""
        if self._csv_play is not None:
            return self._csv_play.get("selected") or "Log playback"
        if self._obd_state is not None:
            names = (self._obd_state or {}).get("ecu_names") or {}
            sel = self._obd_selected
            if sel is not None:
                return names.get(sel) or ("ECU 0x%X" % sel)
            return "OBD-II (all ECUs)"
        a = self._current_addr
        mod = self.session.modules.get(a) if a is not None else None
        return mod.label if mod is not None else "No module selected"

    def _live_rows(self):
        """The Live Data rows currently on screen (the one data source).

        Returns ``[(canonical_key, label, value, unit), ...]`` exactly as the
        Live Data table shows it - unit conversion and maker wording
        included - for whichever mode is active (J1939/J1708, OBD-II or log
        playback). The Graphing window polls this, so its parameter list is
        always the same set the Live Data box is able to display.
        """
        if self._csv_play is not None:
            label = self._csv_play.get("selected")
            values = (self._csv_play["values"].get(label, {}) if label else {})
            return [(name, name, str(value), str(unit))
                    for name, (value, unit) in sorted(values.items())]
        sys = units()
        if self._obd_state is not None:
            live_by = (self._obd_state or {}).get("live_by_ecu", {})
            sel = self._obd_selected
            live = live_by.get(sel) if (sel is not None and sel in live_by) \
                else (self._obd_state or {}).get("live", {})
            rows = []
            for label, entry in sorted(live.items()):
                value, unit = entry if isinstance(entry, tuple) \
                    and len(entry) == 2 else (entry, "")
                try:
                    vtxt, utxt = convert(_num_text(value), unit, sys)
                except Exception:             # noqa: BLE001 - display only
                    vtxt, utxt = _num_text(value), unit
                rows.append((label, label, vtxt, utxt))
            return rows
        a = self._current_addr
        values = self.session.live.get(a, {}) \
            if (a is not None and a in self.session.modules) else {}
        # Maker wording for live parameters (display only - the stored key stays
        # canonical so the graph, CSV params and report lookups keep working).
        mod = self.session.modules.get(a) if a is not None else None
        # getattr: a CDL controller has make but NO name attribute - a direct
        # mod.name crashed the live table when a CDL module was selected.
        make = friendly_make(mod.make) if (mod is not None and getattr(mod, "make", None)) else None
        _mname = getattr(mod, "name", None) if mod is not None else None
        mfr = _mname.manufacturer if _mname is not None else None
        rows = []
        for name, (value, unit) in sorted(values.items()):
            value, unit = convert(value, unit, sys)
            rows.append((name, resolve_live_label(name, make, mfr),
                         value, unit))
        return rows

    def _refresh_live_data(self) -> None:
        self._render_live_rows(self._live_rows())

    def _on_live_click(self, row: int, _col: int) -> None:
        """Graph the live-data row the user clicked."""
        name_item = self.live_table.item(row, 0)
        if name_item is None:
            return
        name = name_item.data(Qt.UserRole) or name_item.text()
        unit_item = self.live_table.item(row, 2)
        unit = unit_item.text() if unit_item is not None else ""
        if name != self._graph_param:
            self._graph_param = name
            self.live_graph.set_parameter(name, unit)
        self._set_obd_focus(name)

    def _set_obd_focus(self, name: Optional[str]) -> None:
        """Tell the OBD worker which PID the user is watching.

        OBD-II cannot sweep every PID at bus speed (one request is ~50 ms), so
        the worker re-polls this one between sweep slots; everything else keeps
        its slower cycle. No-op on the J1939 path, which needs no help.
        """
        worker = self._obd_worker
        if worker is None:
            return
        if not name:
            worker.focus_pid = None
            return
        from lookup import obd_pids
        for pid, entry in obd_pids.PIDS.items():
            if entry[0] == name:
                worker.focus_pid = pid
                return
        worker.focus_pid = None

    def _graph_tick(self) -> None:
        """Feed the latest value of the selected parameter into the graph."""
        if self._graph_param is None:
            return
        if self._csv_play is not None:
            label = self._csv_play["selected"]
            entry = (self._csv_play["values"].get(label) or {}).get(
                self._graph_param)
            if entry is None:
                return
            try:
                val = float(str(entry[0]))
            except ValueError:
                return              # non-numeric recorded value
            self.live_graph.set_unit(entry[1])
            self.live_graph.add_sample(time.monotonic(), val)
            return
        if self._obd_state is not None:
            values = (self._obd_state or {}).get("live", {})
        else:
            a = self._current_addr
            values = self.session.live.get(a, {}) if (a is not None and a in self.session.modules) else {}
        entry = values.get(self._graph_param)
        if entry is None:
            return
        value_str, unit = entry
        try:
            value_str, unit = convert(str(value_str), unit, units())
        except Exception:
            value_str, unit = str(value_str), unit
        try:
            val = float(value_str)
        except ValueError:
            return                      # non-numeric (e.g. gear name)
        # Keep the graph's Y-axis label in sync with the active unit system.
        self.live_graph.set_unit(unit)
        self.live_graph.add_sample(time.monotonic(), val)

    def _request_pgn(self, pgn: int) -> None:
        """Ask every ECU to send one specific PGN.

        Sent both globally (0xFF) and directed to each known ECU address,
        because some ECUs (notably Caterpillar) answer only a request addressed
        to their own source address and ignore the global request."""
        src = self._source
        if src is None:
            return
        try:
            src.write_frame(Frame(
                pgn=PGN.REQUEST, source=TOOL_ADDRESS, destination=0xFF,
                priority=6, data=pgn.to_bytes(3, "little"),
            ))
            for address in list(self.session.modules):
                if address >= J1708_KEY_BASE:
                    continue  # J1708 MID, not a J1939 source address
                src.write_frame(Frame(
                    pgn=PGN.REQUEST, source=TOOL_ADDRESS, destination=address,
                    priority=6, data=pgn.to_bytes(3, "little"),
                ))
        except Exception:                     # noqa: BLE001
            pass

    def _rerun_identity_scan(self) -> None:
        """Re-read truck and module identity as a fresh connect would.

        Re-sends the address claim, the address-claim/DM1/DM2 requests, the
        one-shot silent-ECU sweep and re-arms the once-per-connect UDS
        identification triggers, so a log started in the middle of a session
        still records the identity exchange (VI/CI/software/ECU id, UDS VIN,
        engine type and identification block).
        """
        if self._source is None:
            return
        if self._source_kind == "rp1210":
            try:
                self.session.claim_address()
            except Exception:                  # noqa: BLE001 - best effort
                pass
        self._discovery_idx = 0
        self._j1708_ident_tries = 0
        for pgn in (PGN.ADDRESS_CLAIMED, PGN.DM1, PGN.DM2):
            self._request_pgn(pgn)
        self._discovery_timer.start(1000)
        # The UDS paths are one-shot per connect; arm them again for this log.
        self._uds_tried = False
        self._uds_engine_tried = False
        self._uds_scan_tried = False
        if self._source_kind == "rp1210":
            self._start_sweep()
        connectlog.write("logging started: re-reading vehicle identity")

    def _start_sweep(self) -> None:
        """Begin the one-shot silent-ECU identification sweep.

        Queues a directed VI/CI/Software-ID/ECU-ID request to every source
        address, then dribbles them out via ``_sweep_tick``. Only runs on live
        J1939 links (a replay/simulator has a fixed ECU set and no 'hidden'
        module to find). Idempotent: safe to call again after a reconnect.
        """
        if self._sweep_timer.isActive():
            return
        self._sweep_queue = [a for a in range(SWEEP_START, SWEEP_END + 1)
                             if a != TOOL_ADDRESS]
        self._sweep_timer.start()

    def _sweep_tick(self) -> None:
        """Send the next address's identification requests, then stop when done."""
        if not self._sweep_queue:
            self._sweep_timer.stop()
            return
        src = self._source
        if src is None:
            self._sweep_queue.clear()
            self._sweep_timer.stop()
            return
        address = self._sweep_queue.pop(0)
        for pgn in IDENTIFICATION_PGNS:
            try:
                src.write_frame(Frame(
                    pgn=PGN.REQUEST, source=TOOL_ADDRESS, destination=address,
                    priority=6, data=pgn.to_bytes(3, "little"),
                ))
            except Exception:                 # noqa: BLE001 - stop on write error
                break

    def _cancel_sweep(self) -> None:
        """Stop the sweep and drop any queued addresses (e.g. on disconnect)."""
        self._sweep_queue.clear()
        self._sweep_timer.stop()

    def _request_j1708_idents(self) -> None:
        """Ask every J1708/J1587 module for its identification PIDs (VIN,
        component id, software id). Unlike J1939 these are on-request only, so
        simply listening never surfaces them; we issue the standard SAE J1587
        request. We send as the standard off-board tool MID 0xAC: one broadcast
        request plus a component-specific request to each known J1708 module.
        Stops after a bounded number of attempts."""
        src = self._source
        send = getattr(src, "send_j1708", None)
        if send is None:
            return
        # Page-2 live parameters: requested on the same cadence but NOT bounded
        # by the ident retry cap (they are live data, not one-shot identity).
        # build_broadcast_request emits "[255][0x00][low]" for pid > 255.
        try:
            for pid in J1587_PAGE2_REQUEST_PIDS:
                send(J1587_REQUESTER_MID, build_broadcast_request(pid))
        except Exception:                      # noqa: BLE001 - retried next tick
            pass
        # ABS wheel speeds (134 status / 214 speeds) are on-request only: poll
        # them on every cadence, broadcast + directed to the brake modules.
        try:
            j = self.session.j1708
            for pid in J1587_LIVE_REQUEST_PIDS:
                send(J1587_REQUESTER_MID, build_broadcast_request(pid))
            for mid in list(j.modules):
                if mid in _ABS_MIDS:
                    for pid in J1587_LIVE_REQUEST_PIDS:
                        send(J1587_REQUESTER_MID, build_request(mid, pid))
        except Exception:                      # noqa: BLE001 - retried next tick
            pass
        if self._j1708_ident_tries >= 15:          # bounded: ~45 s of retries
            return
        self._j1708_ident_tries += 1
        j = self.session.j1708
        pids = (PID_VIN, PID_COMPONENT_ID, PID_SOFTWARE_ID)
        try:
            for pid in pids:
                send(J1587_REQUESTER_MID, build_broadcast_request(pid))
            for mid in list(j.modules):
                for pid in pids:
                    send(J1587_REQUESTER_MID, build_request(mid, pid))
        except Exception:                      # noqa: BLE001 - retried next tick
            pass

    def _discovery_tick(self) -> None:
        """Periodic poll: rotate through address-claim / DM / CI / VI so state
        stays current and modules appearing late still get discovered."""
        if self._source is None:
            return
        pgn = DISCOVERY_PGNS[self._discovery_idx % len(DISCOVERY_PGNS)]
        self._discovery_idx += 1
        self._request_pgn(pgn)
        # Also keep asking J1708 modules for their (on-request) identification
        # PIDs until we have the VIN and every module's component id.
        if self._source_kind == "rp1210" and self._discovery_idx % J1708_IDENT_EVERY == 0:
            self._request_j1708_idents()
        # After the normal identification paths have had a fair chance (~10 s),
        # try UDS ONCE: plenty of ECUs NACK the J1939 VI PGN but still answer UDS
        # DID 0xF190.
        if (self._source_kind == "rp1210" and not self._uds_tried
                and self._discovery_idx >= UDS_VIN_AFTER_TICKS):
            self._maybe_uds_vin()
        # Engine type (UDS DID 0xF197) gets one shot a few ticks later, so
        # the engine module is already discovered when it runs.
        if (self._source_kind == "rp1210" and not self._uds_engine_tried
                and self._discovery_idx >= UDS_VIN_AFTER_TICKS
                    + UDS_ENGINE_TYPE_AFTER_TICKS):
            self._maybe_uds_engine_type()
        # Then the WIDE UDS read: every claimed address, Annex C identity block
        # plus its 19 02 DTC store - the same detail OBD vehicles get.
        if (self._source_kind == "rp1210" and not self._uds_scan_tried
                and self._discovery_idx >= UDS_VIN_AFTER_TICKS
                    + UDS_ENGINE_TYPE_AFTER_TICKS + UDS_IDENT_AFTER_TICKS):
            self._maybe_uds_scan()

    def _maybe_uds_vin(self) -> None:
        """One-shot UDS VIN fallback (DID 0xF190).

        Runs on its OWN passive RP1210 client so it never competes with the live
        reader thread for the main client's receive queue, and stores the result
        on the J1939 session so every existing VIN consumer (vehicle panel,
        report, logs) picks it up unchanged."""
        self._uds_tried = True
        if self.session.vin or self._source is None:
            # Logged, not silent: "did OpenTruck even try UDS?" was
            # unanswerable from a customer capture, because this
            # exit, the no-targets exit and both outcomes below all returned
            # without a word. The fallback runs on its own client that is NOT
            # teed into Developer > Capture, so the log line is the only trace
            # it can leave behind.
            connectlog.write(
                "UDS VIN fallback: not needed (%s)"
                % ("VIN already known from J1939" if self.session.vin
                   else "no live source"))
            return
        targets = [a for a in self.session.j1939.modules if a != TOOL_ADDRESS]
        if not targets:
            connectlog.write("UDS VIN fallback: not attempted (no J1939 "
                             "module has claimed an address)")
            return

        def work() -> None:
            src = None
            try:
                from rp1210 import (PROTOCOL as _J1939_PROTO, RP1210Source)
                info = self._rp1210_adapter
                if info is None or not info.dll_path:
                    # A 32-bit-only driver (e.g. CA3) would need a SECOND bridge
                    # process/DLL, which can disturb the live session; and CAT
                    # machines get their VIN from J1939 VI/CI anyway. Skip.
                    connectlog.write(
                        "UDS VIN fallback skipped: selected adapter is "
                        "32-bit bridged (no second client opened)")
                    return
                src = RP1210Source(dll_path=info.dll_path,
                                   protocol=_J1939_PROTO,
                                   device_id=info.device_id,
                                   passive=True, ladder=False)
                src.connect()
                connectlog.write(
                    "UDS VIN fallback: asking %s for DID F190 on a second "
                    "client" % ", ".join("0x%02X" % t for t in targets))
                res = uds_find_vin(src, targets, timeout=0.8)
            except Exception as exc:               # noqa: BLE001 - best effort
                connectlog.write("UDS VIN fallback: failed (%s)" % exc)
                res = None
            finally:
                if src is not None:
                    try:
                        src.close()
                    except Exception:              # noqa: BLE001
                        pass
            if res:
                vin, target = res
                self.session.j1939.vin = vin
                self._uds_vin_from = target
                connectlog.write("UDS VIN fallback: VIN came from 0x%02X"
                                 % target)
            else:
                connectlog.write(
                    "UDS VIN fallback: no answer to DID F190 from %s "
                    "(the VIN must come from J1939 VI/CI or the VIN WMI)"
                    % ", ".join("0x%02X" % t for t in targets))

        threading.Thread(target=work, daemon=True).start()

    def _maybe_uds_engine_type(self) -> None:
        """One-shot UDS engine-type read (DID 0xF197 "System name or engine
        type"), on the same passive second client as the VIN probe.

        Why: the CI model field is what an ECM broadcasts as its "model", and
        on some engines that is a raw platform+build-code string rather than
        a name (the field example is Cummins, which reports strings like
        "6L u13D0890000000"). DID 0xF197 is the standard identifier for the
        engine's own type: where the ECM answers it, that answer is shown in
        the identity panel whenever the offline VIN tables could not decode an
        engine (the decode-first rule keeps the VIN result ahead of it; the
        raw CI string always stays in the module tooltip). Where the
        ECM stays silent, nothing changes.

        Only the session's engine module is asked, so a transmission or
        aftertreatment controller's "system name" can never masquerade as
        the engine type.
        """
        self._uds_engine_tried = True
        if self._uds_engine_type or self._source is None:
            return
        eng_key = self.session.engine_key()
        if eng_key is None or eng_key >= J1708_KEY_BASE:
            connectlog.write(
                "UDS engine type: not attempted (no J1939 engine module "
                "identified yet)")
            return

        def work() -> None:
            src = None
            try:
                from rp1210 import (PROTOCOL as _J1939_PROTO, RP1210Source)
                info = self._rp1210_adapter
                if info is None or not info.dll_path:
                    connectlog.write(
                        "UDS engine type skipped: selected adapter is "
                        "32-bit bridged (no second client opened)")
                    return
                src = RP1210Source(dll_path=info.dll_path,
                                   protocol=_J1939_PROTO,
                                   device_id=info.device_id,
                                   passive=True, ladder=False)
                src.connect()
                res = uds_find_engine_type(src, [eng_key], timeout=0.5)
            except Exception as exc:               # noqa: BLE001 - best effort
                connectlog.write("UDS engine type: failed (%s)" % exc)
                res = None
            finally:
                if src is not None:
                    try:
                        src.close()
                    except Exception:              # noqa: BLE001
                        pass
            if res:
                text, target = res
                self._uds_engine_type = text
                self._uds_engine_from = target
                connectlog.write(
                    "UDS engine type: %r from DID 0xF197 at 0x%02X"
                    % (text, target))
            else:
                connectlog.write(
                    "UDS engine type: no answer to DID 0xF197 from 0x%02X "
                    "(the CI model string stays what the panel shows)"
                    % eng_key)

        threading.Thread(target=work, daemon=True).start()

    def _maybe_uds_scan(self) -> None:
        """One-shot 29-bit UDS identification + stored-DTC sweep.

        The VIN and engine-type probes above ask ONE DID each. This asks every
        claimed address for the ISO 14229-1 Annex C identification block
        (part number, serial, supplier, hardware/software numbers and
        versions, type approval) and its ``19 02`` stored DTC records - the
        detail a light-duty OBD connection already gets (see uds_obd.scan).
        On a 2013+ truck that UDS store is frequently a SECOND code list next
        to the J1939 DM messages, and on an ECU that keeps only the UDS one it
        is the only list there is.

        Runs on its own passive RP1210 client (never in front of the live
        reader's receive queue, same rule as the two probes above) and stores
        ``uds_obd.ModuleResult`` objects, so the component-list tooltip and the
        fault-code table render them through the paths they already use.

        Nothing is cleared, written or actuated: ``3E 00``, ``10 03``, ``22``
        and ``19 02`` only. An address that stays silent gets one short probe
        timeout and is dropped.
        """
        self._uds_scan_tried = True
        if self._source is None:
            return
        targets = sorted(a for a in self.session.j1939.modules
                         if a != TOOL_ADDRESS)
        if not targets:
            connectlog.write("UDS identification: not attempted (no J1939 "
                             "module has claimed an address)")
            return

        def work() -> None:
            src = None
            found = []
            try:
                from rp1210 import (PROTOCOL as _J1939_PROTO, RP1210Source)
                info = self._rp1210_adapter
                if info is None or not info.dll_path:
                    connectlog.write(
                        "UDS identification skipped: selected adapter is "
                        "32-bit bridged (no second client opened)")
                    return
                src = RP1210Source(dll_path=info.dll_path,
                                   protocol=_J1939_PROTO,
                                   device_id=info.device_id,
                                   passive=True, ladder=False)
                src.connect()
                connectlog.write(
                    "UDS identification: asking %s for the Annex C block"
                    % ", ".join("0x%02X" % t for t in targets))
                # Identification only: the 19 02 code numbers are
                # manufacturer-assigned, so they are not part of the fault
                # table, and every unanswered DTC request costs a timeout.
                found = uds_j1939_scan(src, targets, read_dtcs=False,
                                       log=connectlog.write)
            except Exception as exc:               # noqa: BLE001 - best effort
                connectlog.write("UDS identification: failed (%s)" % exc)
                found = []
            finally:
                if src is not None:
                    try:
                        src.close()
                    except Exception:              # noqa: BLE001
                        pass
            self._apply_uds_scan(found)

        threading.Thread(target=work, daemon=True).start()

    def _apply_uds_scan(self, found: list) -> None:
        """Store a finished 29-bit UDS sweep and fold it into the J1939 modules.

        The identity fields are filled ONLY where J1939 CI left them empty: CI
        is what the ECU broadcasts, the Annex C block is what it answers when
        asked, and neither is allowed to overwrite the other. Without this an
        ECU that never broadcasts CI has a nameless tooltip even though it just
        told us its serial number.
        """
        self._uds_modules = {item.request_id: item for item in found}
        for addr, item in self._uds_modules.items():
            # j1939.modules first: it is the live dict, and the merged
            # session.modules copy can be one _sync() behind it.
            mod = (self.session.j1939.modules.get(addr)
                   or self.session.modules.get(addr))
            if mod is None:
                continue
            for did, attr in ((0xF187, "ecu_part"), (0xF18C, "ecu_serial"),
                              (0xF188, "software_id")):
                value = item.dids.get(did) or ""
                # Skip "-" (silent), NRC text and the synthetic markers: only a
                # real identifier string is an identity.
                if value and value[0] not in "-(?" \
                        and not value.startswith("NRC"):
                    if not getattr(mod, attr, None):
                        setattr(mod, attr, value)
        dtcs = sum(len(item.dtcs) for item in found)
        connectlog.write(
            "UDS identification: %d module(s) answered UDS, %d stored UDS "
            "DTC record(s)" % (len(found), dtcs))
        # Write the VALUES into the connection log, not just a count: the sweep
        # runs on a second client that Developer > Capture does not tee, so
        # without this line the answers exist only in a tooltip. (An audit of
        # every capture in this tree found no Annex C answers at all, so
        # evidence has to be produced, not assumed.)
        from modules.uds_obd import did_name
        for item in found:
            for did, value in sorted(item.dids.items()):
                if not value or value[0] in "-(?" or value.startswith("NRC"):
                    continue
                connectlog.write("  UDS 0x%02X %s = %r"
                                 % (item.request_id, did_name(did), value))
            for rec in item.records[:8]:
                connectlog.write("  UDS 0x%02X 19 02 %s status 0x%02X (%s)"
                                 % (item.request_id, rec.hex, rec.status,
                                    rec.status_text))
        if found:
            connectlog.write("UDS modules: " + ", ".join(
                "0x%02X (%d DIDs, %d DTCs)"
                % (item.request_id,
                   sum(1 for v in item.dids.values() if v != "-"),
                   len(item.dtcs))
                for item in found))
        self._last_components = None      # tooltips/rows changed: redraw
        self._last_table_sig = None

    # -------------------------------------------------------- clear DTCs --- #
    def _begin_clear_grace(self) -> None:
        """Suspend the lost-link watchdog briefly around a DTC clear.

        Some ECUs (notably ABS) re-run their self-test and stop broadcasting for
        a few seconds after DM11/DM3 clears their DTCs; without this, that
        silence is mistaken for a dropped link and shows 'Connection Lost'.
        """
        self._clear_grace_until = time.monotonic() + CLEAR_WATCHDOG_GRACE_MS / 1000.0

    def _send_clear(self, address: Optional[int], pgn: int) -> None:
        """Trigger a DTC clear by REQUESTING DM11 (active) or DM3 (stored).

        J1939-73: DM3/DM11 are "on-request" services — the tool sends a
        Request (PGN 0xEA00 / 59904) whose 3-byte little-endian data is the
        target PGN, NOT a direct DM message (most ECUs silently ignore a raw
        DM message with 0xFF data). `address` None -> global (0xFF), otherwise
        directed to that ECU. Clearing needs key-ON / engine-OFF.
        """
        src = self._source
        if src is None:
            return
        dest = 0xFF if address is None else address
        src.write_frame(Frame(
            pgn=PGN.REQUEST, source=TOOL_ADDRESS, destination=dest,
            priority=6, data=pgn.to_bytes(3, "little")))

    def _clear_scope(self, address: Optional[int]) -> None:
        """Clear DTCs with DM11 (active) then DM3 (previously-active), then
        re-poll DM1/DM2. The clear is sent as a SINGLE GLOBAL request (dest
        0xFF) — see the inline notes below for why directed clears are wrong.

        Per SAE J1939-73 this is DM11 (clear active) followed by DM3 (clear
        previously-active); DM55 (clear service-only DTCs) is NOT sent — it is
        not part of the standard clear and sending it after DM11/DM3 can
        prevent the clear from taking effect on some ECMs. Do not re-add it.

        DM3 is deferred by CLEAR_DM11_DM3_GAP_MS so the ECU can finish
        processing DM11 (and any re-init / ABS self-test it triggers) before the
        stored-code clear lands. Deferred via QTimer (non-blocking) rather than
        time.sleep() so the GUI thread never freezes."""
        # Phase 1 - clear active DTCs (DM11) with a SINGLE GLOBAL request.
        # DM11/DM3 are global services (J1939-73). Clear with a global
        # (destination 0xFF) request, not a per-ECU directed one; a directed
        # DM11/DM3 request is ignored by several ECUs — this Mercedes engine ECM
        # included — so the codes never disappear.
        self._begin_clear_grace()
        self._send_clear(None, PGN.DM11)
        # Blank the in-memory DTC store synchronously so the code box visibly
        # empties BEFORE the re-poll repopulates it. An active fault may come
        # straight back (the ECU re-raises it), but now the user *sees* the
        # clear-and-return instead of the code never disappearing.
        addrs = [address] if address is not None else list(self.session.modules)
        for a in addrs:
            m = self.session.modules.get(a)
            if m is not None:
                m.active_dtcs.clear()
                m.previous_dtcs.clear()
        self._last_table_sig = None      # defeat the render cache
        self._refresh_table()             # empty the box now
        for pgn in (PGN.DM1, PGN.DM2):
            self._request_pgn(pgn)
        # Phase 2 - clear stored DTCs (DM3) after the processing gap. Also a
        # single global request (see Phase 1).
        QTimer.singleShot(CLEAR_DM11_DM3_GAP_MS,
                          lambda: self._clear_dm3_phase())

    def _clear_dm3_phase(self) -> None:
        """Second half of the clear: send a single GLOBAL DM3 after the gap,
        then re-poll so the stored-code list refreshes."""
        if self._source is None:
            return
        self._begin_clear_grace()
        self._send_clear(None, PGN.DM3)
        for pgn in (PGN.DM1, PGN.DM2):
            self._request_pgn(pgn)

    def _confirm_clear(self, scope: str) -> bool:
        r = QMessageBox.warning(
            self.win, "Clear Fault Codes",
            f"Clear fault codes on {scope}?\n\n"
            "This clears both stored (inactive) and active codes. Active codes "
            "may come straight back if the fault is still present - the ECU "
            "will re-raise them until it judges the condition resolved "
            "(often after a drive cycle).",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        return r == QMessageBox.StandardButton.Yes

    def _clear_j1708(self, mids) -> None:
        """Request each listed J1708 MID clear its diagnostic counts (PID 195).

        Unlike J1939 (DM11/DM3), J1587 has no active-vs-inactive split for
        clearing — mode ``10`` clears all clearable counts on the device. Blanks
        the in-memory list too so the box empties immediately, then re-syncs on
        the next J1708 broadcast.
        """
        if not mids:
            return
        src = self._source
        if src is None:
            return
        self._begin_clear_grace()
        for mid in mids:
            m = self.session.j1708.modules.get(mid)
            if m is not None:
                m.active_dtcs = []
                m.previous_dtcs = []
            try:
                src.send_j1708(J1587_TOOL_MID, build_clear_request(mid))
            except Exception:                     # noqa: BLE001
                pass
        self._last_table_sig = None
        self._refresh_table()

    def _engine_rpm(self) -> Optional[float]:
        """Highest Engine Speed currently seen on either bus, or None.

        J1939 EEC1 and J1587 PID 190 both surface as "Engine Speed", so this
        works whether the truck reports RPM over CAN, J1708, or both.
        """
        best: Optional[float] = None
        for bucket in self.session.live.values():
            for name, (value, _unit) in bucket.items():
                if name.strip().lower() != "engine speed":
                    continue
                try:
                    rpm = float(str(value).replace(",", ""))
                except (TypeError, ValueError):
                    continue
                if best is None or rpm > best:
                    best = rpm
        return best

    def _require_engine_off(self) -> bool:
        """Refuse a DTC clear while the engine is running (returns False).

        Clearing DM11/DM3 (or J1587 PID 195) with the engine running makes it
        stumble and immediately re-set fault codes, so the user is told to shut
        the engine off first. The lost-link watchdog is held for
        ENGINE_OFF_GRACE_MS so the key-off / key-on cycle needed to stop the
        engine is not reported as a dropped connection.
        """
        if self._obd_state is not None:
            raw = (self._obd_state.get("live") or {}).get("Engine speed", (0, ""))[0]
            try:
                rpm = float(raw)
            except (TypeError, ValueError):
                rpm = 0.0
            if rpm <= 0:
                return True
            self._clear_grace_until = time.monotonic() + ENGINE_OFF_GRACE_MS / 1000.0
            QMessageBox.warning(
                self.win, "Engine Running",
                f"The engine is running (~{rpm:.0f} RPM).\n\n"
                "Shut the engine OFF before clearing emission-related DTCs "
                "(OBD-II Mode 04). Then click Clear again.")
            return False
        rpm = self._engine_rpm()
        if rpm is None or rpm <= 0:
            return True
        self._clear_grace_until = time.monotonic() + ENGINE_OFF_GRACE_MS / 1000.0
        QMessageBox.warning(
            self.win, "Engine Running",
            f"The engine is running (~{rpm:.0f} RPM).\n\n"
            "Shut the engine OFF before clearing fault codes. Clearing while "
            "the engine is running can make it stumble and immediately set new "
            "fault codes.\n\n"
            f"The connection is held for {ENGINE_OFF_GRACE_MS // 1000} seconds "
            "so you can switch the engine off (key off and back on if needed); "
            "then click Clear again.")
        return False

    def _clear_all_faults(self) -> None:
        if self._obd_state is not None:
            # OBD-II Mode 04 clears emission-related DTCs on ALL ECUs at once;
            # there is no per-module clear in the generic OBD service set.
            if not self._require_engine_off():
                return
            if not self._confirm_clear(
                    "all OBD-II ECUs (Mode 04 - confirmed and pending codes; "
                    "permanent codes only clear after the repair is verified)"):
                return
            if self._obd_worker is not None:
                self._obd_worker.command = "clear"
            self._notice("Clear sent (OBD-II Mode 04)")
            return
        if not self._require_engine_off():
            return
        if not self._confirm_clear("all modules (J1939 + J1708)"):
            return
        self._clear_scope(None)                             # J1939 DM11 + DM3
        self._clear_j1708(list(self.session.j1708.modules))  # J1587 PID 195
        self._notice("Clear-all sent (J1939 + J1708)")

    def _clear_selected_fault(self) -> None:
        if self._obd_state is not None:
            # Generic OBD-II has no per-module clear - Mode 04 is global.
            self._clear_all_faults()
            return
        if not self._require_engine_off():
            return
        a = self._current_addr
        if a is None:
            QMessageBox.information(self.win, "Clear Fault Codes",
                                    "Select a module in the component list first.")
            return
        if a >= CDL_KEY_BASE:
            # A Cat Data Link module: codes are READ on demand (live-verified
            # PID 0x0082), but CDL CLEARS are not wired: the clear
            # (IID 34 -> PID 0x000D) was tested live on a C6.6 and did not
            # take - and this machine's J1939 side supports
            # the standard DM11/DM3 clear instead. Refuse clearly rather than
            # transmitting an unverified command onto a manufacturer-specific link.
            QMessageBox.information(
                self.win, "Clear Fault Codes",
                "Clearing fault codes on the Cat Data Link is not supported "
                "yet.\n\nCDL modules are read on demand (identity + fault "
                "codes), but CAT's CDL clear command did not take "
                "in live testing, so no clear is transmitted.\n\nOn a machine "
                "with a J1939 bus, clearing through its J1939 modules "
                "(the standard DM11/DM3 clear) is the supported path.")
            return
        if a >= J1708_KEY_BASE:
            # A J1708 module: clear just this MID over J1587 (PID 195).
            mid = a - J1708_KEY_BASE
            mod = self.session.modules.get(a)
            label = f"{self._key_text(a)}  {mod.label}" if mod is not None else f"MID {mid:02X}"
            if not self._confirm_clear(label):
                return
            self._clear_j1708([mid])
            self._notice(f"J1708 clear sent to {label}")
            return
        # J1939: DM11/DM3 clears are global — there is no standard per-module
        # J1939 clear (that would be DM22, per individual DTC). So this button
        # clears the connected J1939 modules globally.
        if not self._confirm_clear("the connected modules (J1939 clears are global)"):
            return
        self._clear_scope(a)
        self._notice("Clear fault request sent (global)")

    def _session_get(self, key: str, default='—') -> str:
        """Helper to get session data by key."""
        # This is called from report generation - simplified for now
        # The actual values come from various sources
        if key in ('vin', 'esn', 'model', 'make', 'software_id', 'ecu_id'):
            return default
        return str(default)

    def _dtcs_from_live(self, live: dict) -> list:
        """Extract active DTCs from live data dictionary.
        
        This is a placeholder - actual DTC extraction happens via DM1/DM2 parsing.
        For now, return empty since we're checking for live connection elsewhere.
        """
        return []

    def _machine_ci_model(self) -> Optional[str]:
        """The model a CONTROLLER reports for the machine itself, or None.

        Non-engine modules win (owner 2026-11-30): on equipment the machine's
        own description arrives from a display, body or cab controller, while
        the ENGINE's CI model is the engine's name ("6068HF285", "C7.1") and
        belongs on the Engine line, not here. The engine is the last resort,
        for the machines whose engine really does describe the vehicle (the
        470P case).

        Components do NOT get a vote: a truck's transmission reports
        "4000RDS" and a drive-axle brake ECU reports its own model, so a
        model is only trusted from a module that CLAIMED a NAME and whose
        function is not a drivetrain/brake/aftertreatment component.
        """
        eng_key = self.session.engine_key()
        # J1939-81 function codes that name a COMPONENT, never the machine.
        component_functions = frozenset({1, 3, 5, 6, 7, 11, 12, 13, 49, 70})

        def usable(addr: int) -> bool:
            m = self.session.modules.get(addr)
            name = getattr(m, "name", None)
            if name is None or not getattr(m, "model", None):
                return False
            return name.function not in component_functions

        order = [a for a in sorted(self.session.modules)
                 if a != eng_key and usable(a)]
        if eng_key is not None:
            order.append(eng_key)          # last resort, as documented above
        for addr in order:
            m = self.session.modules.get(addr)
            model = getattr(m, "model", None) if m is not None else None
            if model:
                return model
        return None

    def _identity_labels(self) -> tuple:
        """The word-wrapped identification labels in the Vehicle box."""
        return tuple(lbl for lbl in (self.lbl_vin, self.lbl_model,
                                     self.lbl_engine, self.lbl_serial,
                                     self.lbl_software_id, self.lbl_ecu_id)
                     if lbl is not None)

    def _fit_identity_labels(self) -> None:
        """Give each wrapped identity label the height its text needs.

        A word-wrapped QLabel reports its real height only through
        heightForWidth(), and a QGroupBox capped at its natural height never
        asks for it - so a second (or third) line was drawn but clipped. The
        measurement is done with the font metrics rather than heightForWidth()
        because that call feeds back off the label's own minimum height (a
        label fitted while the panel was narrow kept reporting the narrow
        height after the window grew). The minimum height makes the Vehicle
        box grow to fit the text while keeping it at its natural size when
        everything fits on one line; the 250 ms refresh re-fits after a
        window/splitter resize.
        """
        for lbl in self._identity_labels():
            width = lbl.width()
            if width <= 0:
                continue
            fm = lbl.fontMetrics()
            rect = fm.boundingRect(0, 0, max(width - 2, 1), 10000,
                                   Qt.TextWordWrap, lbl.text())
            lines = max(1, int(round(rect.height() / max(fm.lineSpacing(), 1))))
            need = lines * fm.lineSpacing()
            if lbl.minimumHeight() != need:
                lbl.setMinimumHeight(need)

    def _refresh_vehicle_info(self) -> None:
        self._refresh_vehicle_info_text()
        self._fit_identity_labels()

    def _refresh_vehicle_info_text(self) -> None:
        if self._obd_state is not None:
            st = self._obd_state
            vin = st.get("vin")
            self.lbl_vin.setText(f"VIN: {vin}" if vin else "VIN: \u2014")
            # Fully offline: make and model year decode from the built-in WMI
            # table, the same way the heavy-truck path works. The engine line
            # is offline too: VIN position 8 is the maker's engine code, and
            # the compiled per-WMI engine-code table (lookup/vin_engine_codes,
            # built from the public NHTSA vPIC dataset) translates it. An
            # ambiguous or unknown code shows the raw code, never a guess.
            make = wmi_make(vin[:3]) if vin else None
            yr = model_year(vin) if vin else None
            label = " ".join(
                p for p in (make, f"({yr})" if yr else None) if p)
            self.lbl_model.setText(
                f"Make / Model: {label}" if label else "Make / Model: \u2014")
            eng = engine_for_vin(vin) if vin else None
            self.lbl_engine.setText(
                f"Engine: {eng}" if eng else "Engine: \u2014")
            # Generic OBD-II has no engine serial (that is a J1939 concept);
            # the DLC equivalents are calibration IDs (Mode 09 04) and the
            # ECU names (Mode 09 0A). The UDS identification scan does have
            # one - DID F18C - so use it when the engine controller answered.
            names_by_ecu = st.get("ecu_names", {})
            uds_by_reply = {m.response_id: m for m in (st.get("uds") or [])}

            def _uds_serial(ecu_id: int) -> str:
                info = uds_by_reply.get(ecu_id)
                if info is None:
                    return ""
                value = str(info.dids.get(0xF18C, ""))
                if not value or value.startswith("NRC") or value == "(empty)":
                    return ""
                return value

            # Only the engine controller's serial belongs in this field. A
            # transmission that answers F18C must not be shown as the engine's
            # (a 2013 Ram ECM refuses F18C while the TCM returns one - labelling
            # that "Engine Serial No" would simply be wrong). With a single
            # responding ECU there is no ambiguity, so use it.
            ecus_list = list(st.get("ecus", []))
            engine_named = [e for e in ecus_list
                            if (names_by_ecu.get(e) or "").upper().startswith("ECM")
                            or "engine" in (names_by_ecu.get(e) or "").lower()]
            candidates = engine_named or (ecus_list if len(ecus_list) == 1 else [])
            serial = next((_uds_serial(e) for e in candidates if _uds_serial(e)), "")
            cal = ", ".join(st.get("cal_ids", {}).values()) or None
            ecus = ", ".join(st.get("ecu_names", {}).values()) or None
            self.lbl_serial.setText(
                f"Engine Serial No: {serial}" if serial else "Engine Serial No: \u2014")
            self.lbl_software_id.setText(
                f"Software ID (Cal ID): {cal}" if cal else "Software ID: \u2014")
            self.lbl_ecu_id.setText(
                f"ECU ID: {ecus}" if ecus else "ECU ID: \u2014")
            return
        vin = self.session.vin
        # Machine vs truck, and - on a machine - the maker the claiming ECUs
        # report. Both are needed BEFORE the PIN lookup: a legacy machine
        # identifier (Cat's 8-character SNP + sequence) does not name its maker,
        # so the database can only be keyed once the NAME supplies it.
        vehicle_machine = self.session.is_machine_bus()
        bus_make = None
        if vehicle_machine:
            _mfr = self.session.j1939.manufacturer_consensus()
            if _mfr is not None:
                bus_make = manufacturer_name(_mfr)
        # Off-road machine PIN decode (model block -> model + engine) against the
        # generated PIN database. None for a truck VIN or an unknown machine
        # code, so everything below keeps its truck behaviour untouched. A
        # 13-character machine PIN lives in session.pin (never the VIN slot), so
        # the decode takes whichever identifier we actually hold.
        ident_value = self.session.pin or vin
        mident = machine_ident(ident_value) if ident_value else None
        # The controllers' own model name answers to the database's name index
        # (model -> engine) even when the PIN names no model at all - the plain
        # "fall back to what the machine reports" path.
        bus_model = self._machine_ci_model() if vehicle_machine else None
        bus_model_decoded = False
        if vehicle_machine and bus_model and (not mident or not mident.get("engine")):
            _eng = model_engine(bus_model)
            bus_model_decoded = bool(_eng)
            if _eng:
                mident = dict(mident or {})
                mident.setdefault("make", bus_make)
                mident.update(_eng)
                mident.setdefault("model", bus_model)
                # The machine named its own model and the name index resolved
                # an engine from that name: this IS a table decode, keyed on
                # what the machine said about itself, so it outranks the raw
                # CI string even when there is no identifier to decode from
                # (equipment often ships with its PIN unprogrammed).
        # VIN or PIN, whichever the wire says we have: 13 chars is always a
        # machine PIN; a 17-char identifier is a PIN when the bus is a machine
        # (Session.is_machine_bus - manufacturer-code majority of the non-
        # engine ECUs). With no identifier yet the placeholder follows the SAME
        # classification, so an off-highway machine reads "PIN: -" from the
        # first refresh rather than a misleading "VIN: -".
        ident = self.session.vehicle_ident()
        if ident:
            self.lbl_vin.setText(f"{ident[0]}: {ident[1]}")
        else:
            self.lbl_vin.setText("PIN: \u2014" if self.session.is_machine_bus()
                                 else "VIN: \u2014")

        # Engine address is not fixed: 0 is only the PREFERRED address for
        # Engine #1. Select by NAME function 0 / EEC broadcaster, then the
        # J1587 / CDL engine fallbacks (see reader.engine_key).
        eng_key = self.session.engine_key()
        eng = self.session.modules.get(eng_key) if eng_key is not None else None

        # Engine identity, from the engine ECU's CI make/model or NAME.
        eng_make = eng_model = None
        if eng is not None:
            eng_make = friendly_make(eng.make) if eng.make else None
            if not eng_make and eng.name is not None:
                eng_make = manufacturer_name(eng.name.manufacturer)
            # Show the engine model string exactly as the ECM broadcasts it,
            # including any Cummins platform+build-code suffix (e.g.
            # "6L u13D0890000000"). A friendlier Cummins rendering is a TODO,
            # not a silent trim.
            eng_model = eng.model
        # Decode-first (owner rule): with a VIN/PIN present, show what the
        # offline tables resolve; the raw ECU broadcast is the fallback only
        # when there is nothing to decode from.
        has_ident = bool(self.session.vin or self.session.pin) or bus_model_decoded
        vpic_engine = engine_model_for_vin(vin) if vin else None
        # Displacement/cylinders/fuel from the same VIN schema: shown as
        # context even when an engine model exists (the model name alone
        # does not tell the driver the size), never instead of the CI.
        spec = engine_spec_for_vin(vin) if vin else None
        # UDS engine type (DID 0xF197): the engine ECU's own name for its
        # engine. Used ONLY when the offline VIN tables decoded neither a
        # model nor a spec (the decode-first rule), which is exactly the
        # case where the panel would otherwise show the CI model's raw
        # platform+build-code string ("6L u13D0890000000" on a Cummins).
        # The raw CI string always stays in the module tooltip.
        # The machine PIN resolves the engine for models with a table row (the
        # Deere 470P is a PSS 6135, 13.5 L). It sits exactly where a truck's
        # vPIC engine sits: decoded identity first, the ECU's own string as the
        # fallback, and nothing when neither is known.
        if mident and mident.get("engine"):
            if not vpic_engine:
                vpic_engine = mident["engine"]
            if not spec and mident.get("displacement"):
                spec = "%g L %d-cyl" % (mident["displacement"],
                                        mident.get("cylinders", 0))
            # The engine family from the database often names its own maker
            # ("John Deere PowerTech PSS 6135", "Komatsu SAA6D107E-3"), so the
            # brand is prefixed only when the engine name does not already
            # carry it - otherwise the line reads "Deere & Company John Deere
            # PowerTech ..." or, on a machine whose CI make arrived first,
            # "Komatsu Ltd Komatsu SAA6D107E-3".
            _words = [x for x in (mident["make"] or "").lower().split()
                      if len(x) > 3]
            _names_maker = any(x in (vpic_engine or "").lower() for x in _words)
            # Only drop the CI make when another source still names the vehicle
            # (the identifier or the NAME consensus) - it must never be the
            # only thing that was naming the machine.
            if _names_maker and (ident_value or bus_make):
                eng_make = None
            elif not eng_make:
                eng_make = friendly_make(mident["make"])
        if self._uds_engine_type and not vpic_engine and not spec:
            eng_model = self._uds_engine_type
        engine_desc = _compose_engine_desc(eng_make, eng_model, vpic_engine,
                                           spec, has_ident)

        # Rated power/speed come from the engine's own EEC4 broadcast
        # (SPN 166 rated power, SPN 189 rated speed), so even a terse CI
        # model string (Cummins reports platform+build-code strings like
        # "6L u13D0890000000") still identifies the RATING the way a
        # marketing name would: "Cummins 6L u13D0890000000, 485 hp @
        # 1900 rpm". Displayed in the session's units, exactly like the
        # live-data panel.
        rated_txt = None
        eng_live = (self.session.live.get(eng_key, {})
                    if (self.session and eng_key is not None) else {})
        pw = eng_live.get("Rated Engine Power")
        # Rated speed normally comes from EEC4 (SPN 189). When the ECM does not
        # broadcast EEC4 - common on off-highway machines, where the answer is
        # even NACKed - fall back to the engine's OWN configuration map (EC1
        # "Engine Speed At Point 2", SPN 528, which IS rated speed unless the
        # engine is derated). That keeps the rating line complete from the
        # machine's own data instead of from a table.
        rs = (eng_live.get("Rated Engine Speed")
              or eng_live.get("Engine Speed At Point 2"))
        try:
            pw_kw = float(pw[0]) if pw else 0.0
        except (TypeError, ValueError):
            pw_kw = 0.0
        try:
            rpm = float(rs[0]) if rs else 0.0
        except (TypeError, ValueError):
            rpm = 0.0
        # Power follows the session units: hp in standard/Canadian, kW in
        # metric (convert() handles it from the canonical kW broadcast). The
        # rated speed is shown with the power, or alone when only it is sent.
        if pw_kw > 0:
            cv, cu = convert(pw[0], pw[1], units())
            rated_txt = f"{cv} {cu}"
            if rpm > 0:
                rated_txt += f" @ {rs[0]} {rs[1]}"
        elif rpm > 0:
            rated_txt = f"{rs[0]} {rs[1]}"
        if rated_txt:
            engine_desc = f"{engine_desc}, {rated_txt}" if engine_desc else rated_txt

        # Engine Reference Torque (SPN 544, EC1) is the engine's torque
        # reference - normally its rated torque. Shown with the power/rating
        # block and labelled "ref. torque" so it is never mistaken for a live
        # reading; same units conversion as the live-data panel.
        torque_txt = None
        rt = eng_live.get("Engine Reference Torque")
        if rt:
            try:
                tv, tu = convert(rt[0], rt[1], units())
                torque_txt = f"{tv} {tu}"
            except (TypeError, ValueError):
                torque_txt = None
        if torque_txt:
            # Labelled: SPN 544 is the 100 % reference used by the torque
            # parameters, not a live torque reading.
            torque_txt = f"ref. torque {torque_txt}"
            engine_desc = (f"{engine_desc}, {torque_txt}" if engine_desc
                           else torque_txt)

        # The VIN's WMI names the *vehicle* OEM (Sterling, Kenworth, ...), which
        # is the right "Make" for the truck; the engine CI make (Mercedes-Benz,
        # Cummins, ...) names the *engine*, often a different company. Prefer the
        # VIN WMI and fall back to the engine CI only when there is no VIN (or
        # its WMI is unknown), so this reads correctly for every vehicle.
        vin_make = (ident_make(ident_value, machine=vehicle_machine)
                    if ident_value else None)
        if not vin_make:
            # NAME fallback, the machine half of the same cascade a truck VIN
            # gets from its WMI table: the identifier's world code is unknown
            # (or there is no identifier), so take the maker the claiming ECUs
            # actually report - the J1939-81 manufacturer code they were built
            # with - rather than falling straight through to the engine's CI.
            vin_make = bus_make
        year = model_year(vin) if vin else None

        # The VIN's own vPIC model pattern adds the model/series the chassis
        # was built as ("F-750 (F-Series Super Duty)"). Curated to the main
        # NA heavy/truck/ag makers; absent -> make only, as before.
        vpic_vehicle = vehicle_model_for_vin(vin) if vin else None
        # Off-road machines have no vPIC data, so their model (and, for models
        # we have a row for, the engine) comes from the PIN's own model block
        # via the curated machine tables. Same precedence as the truck path:
        # a decoded identifier beats a raw ECU string, and an unknown machine
        # code yields nothing at all.
        # The machine-side fallbacks are only computed on a machine bus, so the
        # truck cascade below is byte-for-byte what it always was.
        ci_model = self._machine_ci_model() if vehicle_machine else None
        # The NAME's industry group only describes an EQUIPMENT world this app
        # targets (agricultural / construction). IG 1 (on-highway) is
        # contradictory on a machine-labelled bus, and IG 4/5 (marine /
        # industrial) are too vague to be useful - a CAT-powered airport TRUCK
        # claims IG 4 and read "(marine equipment)".
        _ig = self.session.j1939.industry_group() if vehicle_machine else None
        cls = machine_class(_ig) if _ig in (2, 3) else None
        if vin_make:
            if vpic_vehicle:
                vmodel, vseries = vpic_vehicle
                mm = f"{vin_make} {vmodel}".strip()
                if vseries and vseries.lower() not in (vmodel or "").lower():
                    mm = f"{mm} ({vseries})"
            elif mident and mident.get("model"):
                mm = f"{vin_make} {mident['model']}".strip()
            else:
                # Machine with no model in the PIN: what the controllers say
                # about themselves (CI model from the machine's own modules,
                # engine last), then the NAME's industry group as a
                # description of the equipment world. A model that is just the
                # ENGINE's own name is NOT repeated here - the Engine line
                # already carries it.
                mm = vin_make
                if ci_model and ((ci_model or "").strip().upper()
                                 != (eng_model or "").strip().upper()):
                    mm = f"{mm} {ci_model}"
                elif cls:
                    mm = f"{mm} ({cls})"
        else:
            mm = _join_make_model(eng_make, eng_model)
            if not mm and vehicle_machine:
                # No maker from the identifier or the NAME: a CI model alone or
                # the equipment class still beats a blank line. Deliberately no
                # year here - a year read out of an identifier whose maker we
                # cannot even name is a fabricated detail.
                mm = ci_model or (f"({cls})" if cls else None)
            elif mm and year and not eng_model:
                mm = f"{mm} ({year})"
        self.lbl_model.setText(f"Make / Model: {mm}" if mm else "Make / Model: \u2014")

        # Engine identity has its own line now that Make/Model carries the
        # vehicle OEM; the serial line stays for the serial alone.
        self.lbl_engine.setText(
            f"Engine: {engine_desc}" if engine_desc else "Engine: \u2014")
        serial = eng.serial if (eng is not None and eng.serial) else None
        self.lbl_serial.setText(
            f"Engine Serial No: {serial}" if serial else "Engine Serial No: \u2014")

        sw = eng.software_id if eng is not None else None
        self._label(self.lbl_software_id,
                    f"Software ID: {sw}" if sw else "Software ID: \u2014")

        ecu_parts = []
        if eng is not None:
            if eng.ecu_part:
                ecu_parts.append(f"Part {eng.ecu_part}")
            if eng.ecu_serial:
                ecu_parts.append(f"S/N {eng.ecu_serial}")
        ecu_txt = ", ".join(ecu_parts) if ecu_parts else None
        self._label(self.lbl_ecu_id,
                    f"ECU ID: {ecu_txt}" if ecu_txt else "ECU ID: \u2014")

    def _refresh_lamps(self) -> None:
        if self._obd_state is not None:
            mil = bool((self._obd_state or {}).get("mil"))
            self._led(self.lamp_amber, "MIL", "#f39c12" if mil else "#777777")
            self._led(self.lamp_red, "STOP", "#777777")
            self._led(self.lamp_abs, "ABS", "#777777")
            self._led(self.lamp_trailer_abs, "TRL ABS", "#777777")
            return
        a = self._current_addr
        m = self.session.modules.get(a) if a is not None else None
        # getattr: CDL controllers carry no lamp state (no J1939 DM1), and
        # selecting one threw here and stalled the 250 ms refresh.
        lamps = getattr(m, "lamps", None) or {}
        # Amber indicator = any amber warning lamp (MIL, amber, protect);
        # red indicator = the red stop lamp. Coloured when lit, grey when off.
        amber_on = bool(lamps.get("mil") or lamps.get("amber") or lamps.get("protect"))
        red_on = bool(lamps.get("red"))

        # ABS and trailer-ABS come from the brake controller's EBC1, on whatever
        # module broadcasts it, so scan every live bucket (not just the selected
        # one). The trailer's ABS status is relayed to the tractor over PLC.
        def _on(name):
            return any(b.get(name, ("",))[0] == "On"
                       for b in self.session.live.values())
        abs_on = _on("EBS Amber Warning") or _on("EBS Red Warning")
        trailer_on = _on("Trailer ABS Warning")

        self._led(self.lamp_amber, "MIL", "#f39c12" if amber_on else "#777777")
        self._led(self.lamp_red, "STOP", "#e74c3c" if red_on else "#777777")
        self._led(self.lamp_abs, "ABS", "#f1c40f" if abs_on else "#777777")
        self._led(self.lamp_trailer_abs, "TRL ABS",
                  "#f1c40f" if trailer_on else "#777777")

def main(argv: list[str], qapp: Optional[QApplication] = None,
         splash=None) -> int:
    app = qapp if qapp is not None else QApplication(argv)
    app.setStyleSheet(DARK_STYLESHEET)
    # Taskbar / window icon (also the title-bar icon of every dialog).
    app.setWindowIcon(QIcon(ICON_PATH))

    mode, arg = "sim", None
    if "--rp1210" in argv:
        mode = "rp1210"
    elif "--replay" in argv:
        i = argv.index("--replay")
        mode, arg = "replay", argv[i + 1]

    ui_file = QFile(UI_PATH)
    ui_file.open(QIODevice.ReadOnly)
    if splash is not None:
        splash.set_status(88, "Building the window\u2026")
    win = QUiLoader().load(ui_file)
    ui_file.close()

    if win is None:
        print(f"Failed to load {UI_PATH}", file=sys.stderr)
        return 1

    win.setWindowTitle(f"OpenTruck {full_version()}")
    progress = None
    if splash is not None:
        def progress(text: str, fraction: float) -> None:
            # Repaint only: the controller is half built here, so running
            # the event loop could fire its timers against missing widgets.
            splash.set_status(88 + 10 * fraction, text, pump=False)
    ctrl = MainWindow(win, initial_kind=mode, replay_path=arg,
                      progress=progress)
    app._opentruck_controller = ctrl   # keep a reference so it isn't GC'd
    app.aboutToQuit.connect(ctrl.shutdown)   # stop the reader thread on exit
    win.showMaximized()
    ctrl._apply_saved_split()   # restore saved splitter positions at full size
    if splash is not None:
        splash.set_status(100, "Ready")
        app.processEvents()
        splash.finish()
    if mode == "replay" and arg:
        # The command line uses the same player as File > Load Log File:
        # real-time pacing, play/pause/loop and the progress bar.
        QTimer.singleShot(0, lambda: ctrl._load_log_file(arg))
    # Release-notes popup (once per UPDATE, after the window is up so the
    # user sees the app first). QTimer, not a direct call, so first paint
    # isn't blocked by a modal dialog.
    QTimer.singleShot(600, ctrl._show_release_notes_once)
    # One-time first-launch setup: preferred adapter + log folder. Shows on
    # the very first launch only (never after an update). Choosing an adapter
    # here only records it as the preselected Connect option - no connection
    # is attempted. Skipping is fine: everything stays at its defaults.
    if not first_run_done():
        dlg = FirstRunDialog(win)
        if dlg.exec():   # Skip (reject) saves nothing
            if dlg.get_adapter_code():
                set_last_source(dlg.get_adapter_code())
            if dlg.get_log_dir():
                set_log_dir(dlg.get_log_dir())   # same key Preferences > Log edits
        set_first_run_done()
    # Silent, non-blocking update check on launch: only surfaces a dialog if a
    # newer release than __version__ is found (never prompts otherwise, and
    # never blocks when offline). Skipped when the user turned the startup
    # check off in Preferences > Updates (the manual Help > Check for Updates
    # menu always works regardless).
    if update_check_enabled():
        ctrl._check_for_updates(interactive=False)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
