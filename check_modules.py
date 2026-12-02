"""Guard: every module type must survive every SHARED render path.

Origin (2026-11-13, Cat 938 loader, build 151): adding the CDL module type
exposed implicit assumptions in shared code. CdlModule has no ``.name``
attribute; the fault-code table dereferenced it after setRowCount() and
showed the right number of BLANK rows. The report generator and the
live-data table carried the same trap, and the session's live merge
dropped the CDL bucket entirely. Each was a separate fix; this guard
makes sure the family stays fixed.

It instantiates ONE module of every bus type - J1939, J1708, CDL - each
with a fault code and a live value, plus a fake OBD-II state, and drives
every shared path (the 250 ms _refresh, the codes table, the live table,
the report, the activity line, and reader._sync). Any exception, blank
cell or missing bucket fails the guard.
"""
import hashlib
import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import config

_TMP = tempfile.mkdtemp()
config._path = lambda: os.path.join(_TMP, "config.json")
# The release-notes popup is MODAL: without this, a fresh config hangs the
# guard (learned the hard way).
config.save({"first_run_done": True, "last_version": "0.3.0.152"})

from PySide6.QtWidgets import QApplication          # noqa: E402
from PySide6.QtCore import QFile, QIODevice          # noqa: E402
from PySide6.QtUiTools import QUiLoader              # noqa: E402

# Widget-building guards need a QApplication to exist, whichever subset of
# guards runs (the window guards that used to create it first are private-
# only and absent in the public tree).
_qapp = QApplication.instance() or QApplication([])

import app as appmod                                  # noqa: E402
import reader as readermod                            # noqa: E402
import updater                                        # noqa: E402
from modules.cdl import CdlModule, decode_codes       # noqa: E402
from modules import j1708 as j1708mod                 # noqa: E402
from modules import j1939 as j1939mod                 # noqa: E402

FAILED = []
CHECKS = [0]


def check(name, fn):
    CHECKS[0] += 1
    try:
        fn()
    except Exception as exc:                          # noqa: BLE001
        FAILED.append("%s: %s: %s" % (name, type(exc).__name__, exc))
        print("FAIL  %s -> %s: %s" % (name, type(exc).__name__, exc))
    else:
        print("ok    %s" % name)


def _code(num, fmi, desc):
    # Same shape the J1939/J1708 decoders produce: no "num" key (the table
    # falls back to str(spn)); CDL replies carry "CID n" from decode_codes.
    return {"spn": num, "fmi": fmi, "occ": fmi & 0x1F, "desc": desc}


def build_window():
    qapp = QApplication.instance() or QApplication([])
    ui = QFile(appmod.UI_PATH)
    ui.open(QIODevice.ReadOnly)
    win = QUiLoader().load(ui)
    ui.close()
    w = appmod.MainWindow(win)
    w._source = object()          # the activity line early-returns without it

    # One module per bus type, each with one active code and one live value.
    eng = readermod.Module(0x00)                       # J1939
    eng.make = "Cummins"
    eng.model = "6L u13D0890000000"    # the raw Cummins platform/build-code CI
    eng.active_dtcs = [_code(100, 3, "Engine Oil Pressure Sensor")]
    # The read-only J1939-73 diagnostics the discovery rotation now collects.
    eng.pending_dtcs = [_code(168, 17, "Aftertreatment 1 Diesel Exhaust Fluid")]
    eng.readiness = {"active_dtcs": 1, "previous_dtcs": 0,
                     "obd_compliance": 15,
                     "obd_compliance_name": "Heavy Duty Vehicles (EURO V)",
                     "continuous_monitors": ["Fuel system: not complete"],
                     "non_continuous_supported_bits": [1, 3]}
    eng.supported_tests = [247, 251]
    eng.calibrations = [{"cvn": "424C414B", "cal_id": "DSO-4943021"}]
    eng.freeze_frames = [{"dtc": j1939mod.decode_dtc(b"\x5B\x00\x04\x00"),
                          "engine_speed": 2000.0,
                          "raw": "5B0004000000401FFFFFFFFF"}]
    eng.test_results = [{"tid": 247, "component": 1, "value": 100,
                         "max": None, "min": None, "result": "Test Pass"}]
    j1587 = j1708mod.J1708Module(128)                  # J1708
    j1587.active_dtcs = [_code(105, 4, "Intake Manifold Temp")]
    cdl = CdlModule(36)                                # CDL
    cdl.identity = {"model": "C6.6"}
    cdl.active_dtcs = decode_codes(bytes([3, 0x00, 0x64, 0x03]))

    # Inject through the SUB-sessions and let _sync build the merged view,
    # exactly like a live connect does (assigning session.modules directly is
    # discarded the next time poll()/_sync() runs).
    s = w.session
    s.j1939.modules = {0x00: eng}
    s.j1708.modules = {128: j1587}
    s.cdl.modules = {36: cdl}
    live = {"Engine Speed": ("1200", "rpm")}
    s.j1939.live = {0x00: dict(live)}
    s.j1708.live = {128: dict(live)}
    s.cdl.live = {36: dict(live)}
    s.vin = ""
    s._sync()
    keys = dict(s.modules)
    assert len(keys) == 3, keys
    return w, keys


def main():
    w, keys = build_window()

    check("codes table renders a row per bus with NO blank cells", lambda: _codes(w))
    check("live table refreshes for every bus type", lambda: _live(w, keys))
    check("report lists codes from every bus type", lambda: _report(w))
    check("reader._sync merges the CDL live bucket", lambda: _sync(w))
    check("250 ms _refresh drives list+codes+live+activity", lambda: _refresh(w))
    check("status label composes notice + activity", lambda: _status(w))
    check("OBD-II state survives codes+live render", lambda: _obd(w))
    # A notice must survive the 250 ms tick, not be wiped by it.
    check("notice survives the activity refresh", lambda: _notice_survives(w))
    check("activity label fills the status bar (no stray separator)",
          lambda: _statusbar_fills(w))
    check("update: GitHub sha256 digest parsed and validated",
          _update_digest)
    check("update: file hash matches hashlib", _update_hash)
    check("update: Smart App Control state readable", _sac_state)
    check("update: Authenticode status mapping", _signature_map)
    # The degF(wire) -> degC(canonical) -> degF(display) chain, on real bytes.
    check("units: degF wire -> degC canonical -> display round-trip", _units)
    # A code can arrive BEFORE its module claims its address (the 470P capture
    # sends DM2 from 0x1E ~11k frames early), so the table's render cache must
    # key on the identity the text is resolved FROM, not just the code numbers.
    check("a late NAME re-resolves a code the table already showed",
          lambda: _late_identity(w))
    # The read-only J1939-73 diagnostics render through the shared paths.
    check("codes table renders DM6 pending rows", lambda: _pending_codes(w))
    check("component tooltip carries CI/diagnostics lines",
          lambda: _module_tooltip(w, keys))
    check("J1708/CDL modules render a tooltip without diagnostics",
          lambda: _plain_tooltips(w, keys))
    # UDS read-only helpers against canned responders (both transports).
    check("UDS-on-J1939: 0x78 pending is waited out, not a refusal",
          _uds_j1939_pending_loop)
    check("UDS-on-J1939: read_identification collects answered DIDs",
          _uds_j1939_identification)
    check("UDS-on-J1939: identify/scan builds the Annex C block + 19 02 DTCs",
          _uds_j1939_identify_scan)
    check("UDS-on-J1939: records stay out of the fault table, tooltip keeps identity",
          lambda: _uds_j1939_rows(w, keys))
    check("UDS presence pair: ping answers, mode granted, silence means none",
          _uds_presence_pair)
    check("UDS 11-bit: 0x78 pending is waited out, not a refusal",
          _uds_obd_pending_loop)
    check("UDS: 31 03 routine results only (positive, refusal, cap)",
          _uds_obd_routine_results)

    print("\nchecks run: %d" % CHECKS[0])
    if FAILED:
        print("FAILED: %d" % len(FAILED))
        for f in FAILED:
            print("  " + f)
        return 1
    print("FAILED: none - all pass")
    return 0


def _late_identity(w):
    """A code shown before its module's NAME must re-resolve once it lands.

    Origin: a Deere 470P session - DM2 from 0x1E reaches the bus
    before that module claims its address. The row rendered with the address's
    generic role and no maker, so it read "Refer to OEM" - and the render
    cache, keyed on (module, kind, spn, fmi, occ) alone, then refused to redraw
    when the NAME arrived, hiding a description JD_SPN_FMI resolves.
    """
    addr = 0x1E
    mod = readermod.Module(addr)
    mod.previous_dtcs = [_code(3696, 2, "")]      # no desc: the table decides
    w.session.modules[addr] = mod
    w._last_table_sig = None
    w._refresh_table()
    before = _cell_for(w, 3696, 2)
    assert before == "Refer to OEM", before       # untrusted class, no maker yet

    mod.name = j1939mod.decode_name(
        j1939mod.encode_name(identity=1, manufacturer=33, function=5,
                             industry_group=0))
    w._refresh_table()                             # same codes, only identity moved
    after = _cell_for(w, 3696, 2)
    assert after.startswith("Dash Module"), after
    role = _cell_for(w, 3696, 2, col=0)
    assert role == "Shift Control/Console", role
    del w.session.modules[addr]
    w._last_table_sig = None


def _cell_for(w, spn, fmi, col=4):
    """The fault table's cell for one code (description by default)."""
    t = w.codes_table
    for r in range(t.rowCount()):
        got = (t.item(r, 2).text() if t.item(r, 2) else "",
               t.item(r, 3).text() if t.item(r, 3) else "")
        if got == (str(spn), str(fmi)):
            item = t.item(r, col)
            return item.text() if item else ""
    raise AssertionError("no table row for %s.%s" % (spn, fmi))


def _update_digest():
    good = "a" * 64
    assert updater.asset_sha256({"digest": "sha256:" + good}) == good
    assert updater.asset_sha256({"digest": "sha512:" + good}) is None
    assert updater.asset_sha256({"digest": "sha256:short"}) is None
    assert updater.asset_sha256({}) is None


def _update_hash():
    path = os.path.join(tempfile.mkdtemp(), "blob.bin")
    with open(path, "wb") as fh:
        fh.write(b"opentruck")
    assert updater.sha256_file(path) == hashlib.sha256(b"opentruck").hexdigest()


def _sac_state():
    assert updater.smart_app_control_state() in (
        "off", "evaluation", "enforced", "unknown")


def _signature_map():
    assert updater._signature_status("Valid") == "valid"
    assert updater._signature_status("NotSigned") == "unsigned"
    assert updater._signature_status("HashMismatch") == "invalid"
    assert updater._signature_status("NotTrusted") == "invalid"
    assert updater._signature_status("garbage") == "unknown"
    assert updater._signature_status("") == "unknown"


def _statusbar_fills(w):
    """The activity label must stretch, not size to its text.

    Qt draws a 1-px separator after each status-bar item. With a text-sized
    label that separator sat mid-bar and moved as the text changed (field
    report: "a random | in the bottom middle"). The addWidget stretch is the
    fix; this fails if it is ever dropped.
    """
    w.win.resize(1000, 700)
    w.win.show()
    QApplication.processEvents()
    sb = w.win.statusBar()
    assert w.lbl_activity.width() > sb.width() * 0.8, (
        "activity label is text-sized (%d of %d)" % (
            w.lbl_activity.width(), sb.width()))


def _codes(w):
    w._obd_state = None
    w._last_table_sig = None
    w._refresh_table()
    t = w.codes_table
    # 2 active (J1939, J1708) + 1 CDL + 1 DM6 pending from the J1939 engine.
    assert t.rowCount() == 4, "expected 4 code rows, got %d" % t.rowCount()
    for r in range(t.rowCount()):
        cells = [t.item(r, c).text() if t.item(r, c) else ""
                 for c in range(t.columnCount())]
        assert cells[0], "blank module cell in row %d" % r
        assert cells[1], "blank bus cell in row %d" % r
        assert cells[2], "blank code cell in row %d" % r
        assert cells[4], "blank description cell in row %d: %r" % (r, cells)
    buses = {(t.item(r, 1).text() or "").upper() for r in range(t.rowCount())}
    assert any("CDL" in b for b in buses), buses


def _live(w, keys):
    for a in keys:
        w._current_addr = a
        w._last_live_sig = None
        w._refresh_live_data()
        t = w.live_table
        assert t.rowCount() >= 1, "no live rows for %s" % w._key_text(a)
        assert t.item(0, 1).text(), "blank live value for %s" % w._key_text(a)


def _report(w):
    rows = w._report_dtcs("active_dtcs")
    assert len(rows) == 3, "report rows: %d" % len(rows)
    for entry in rows:
        assert entry.get("module"), entry
        assert entry.get("description") or entry.get("code"), entry


def _sync(w):
    s = w.session
    s.j1939.live = {0: {"Engine Speed": ("800", "rpm")}}
    s.j1708.live = {128: {"Coolant Temp": ("190", "F")}}
    s.cdl.live = {36: {"Hydraulic Pressure": ("2500", "psi")}}
    s._sync()
    got = s.live.get(readermod.CDL_KEY_BASE + 36, {})
    assert got.get("Hydraulic Pressure") == ("2500", "psi"), got


def _units():
    """The degF->degC conversion happens ONCE, in the decoders (canonical
    degC); ``units.convert`` only maps canonical->display.

    Locked after a 2026-11-16 field report: J1587 transmits
    temperatures in degF (SAE J1587 3.4.1) while the app runs on the
    "Canadian" system, so is the degC display a conversion bug? No - proven
    with the real Ford/Cummins wire bytes: PID 175 raw 848 = 212 degF decodes
    to 100 degC, converts back to 212 degF on the US system, and stays
    100 degC on Canadian/metric. A double conversion would show 212 degC;
    a missing one would show 212 "degC"."""
    from units import convert
    _n, val, unit = j1708mod.decode_pid(175, bytes([0x50, 0x03]))
    assert (val, unit) == ("100", "\u00b0C"), (val, unit)
    assert convert(val, unit, "canadian") == ("100", "\u00b0C")
    assert convert(val, unit, "metric") == ("100", "\u00b0C")
    assert convert(val, unit, "standard") == ("212", "\u00b0F")
    _n, val, unit = j1708mod.decode_pid(110, bytes([0x45]))   # 69 degF wire
    assert convert(val, unit, "standard") == ("69", "\u00b0F")
    # Canadian = metric except pressure/torque/power: pressure converts,
    # temperature must NOT be touched on the metric systems.
    assert convert("99.99", "kPa", "canadian") == ("14.5", "psi")
    assert convert("20.56", "\u00b0C", "canadian") == ("20.56", "\u00b0C")


def _refresh(w):
    w._obd_state = None
    w._last_components = None
    w._first_frame_seen = True
    w._refresh()
    assert w.component_list.count() == 3, \
        "component list: %d" % w.component_list.count()
    # 4 = 2 active + 1 CDL + 1 DM6 pending from the J1939 engine.
    assert w.codes_table.rowCount() == 4
    assert w.lbl_activity.text(), "activity line empty"


def _status(w):
    w._activity.clear()
    w._set_activity("modules", "3 modules identified")
    w._notice("0x00: NACK - response pending", 60.0)
    text = w.lbl_activity.text()
    assert "NACK" in text and "3 modules identified" in text, text
    w._status_notice = None


def _notice_survives(w):
    w._notice("test notice", 60.0)
    w._refresh_activity()
    assert "test notice" in w.lbl_activity.text(), \
        "the 250 ms tick wiped the notice: %r" % w.lbl_activity.text()
    w._status_notice = None


def _obd(w):
    w._obd_state = {"live": {"Engine RPM": ("1200", "rpm")},
                    "live_by_ecu": {}, "codes": [], "pending": [],
                    "permanent": [], "ecus": [0x7E8], "ecu_names": {},
                    "uds": []}
    w._obd_selected = None
    w._last_live_sig = None
    w._last_table_sig = None
    w._refresh_table()
    w._refresh_live_data()
    w._obd_state = None


def _pending_codes(w):
    """DM6 pending rows render like any other code row (kind 'Pending')."""
    w._obd_state = None
    w._last_table_sig = None
    w._refresh_table()
    t = w.codes_table
    kinds = [t.item(r, 5).text() for r in range(t.rowCount())]
    assert kinds.count("Pending") == 1, kinds
    assert kinds[0] == "Active", kinds           # active rows stay first
    assert "Pending" in kinds and "Inactive" not in kinds, kinds
    row = kinds.index("Pending")
    assert t.item(row, 2).text() == "168", t.item(row, 2).text()


def _module_tooltip(w, keys):
    """The J1939 engine's tooltip carries its identity + diagnostics lines."""
    eng = next(k for k in keys if k < readermod.J1708_KEY_BASE)
    tip = w._module_tooltip(eng)
    for needle in ("CI model: 6L u13D0890000000",
                   "Calibration ID (DM19): DSO-4943021",
                   "CVN 424C414B",
                   "Heavy Duty Vehicles (EURO V)",
                   "Commanded-test IDs supported (DM10): 247, 251",
                   "Freeze frame (DM4)",
                   "SPN 91 / FMI 4",
                   "Test results (DM8): test 247: Test Pass"):
        assert needle in tip, "tooltip missing %r:\n%s" % (needle, tip)


def _uds_presence_pair():
    """The presence pair the On-board window holds.

    ``probe_presence`` is BOTH the evidence (an engine that answers it
    speaks this transport) and the refresh; ``request_elevated_mode`` is
    the elevated-mode request. Silence on the ping must mean no link at
    all - the caller then never sends the second request.
    """
    from modules import uds_j1939
    src = _UdsJ1939Fake({}, present=True, session=True)
    client = uds_j1939.UdsClient(src, 0x00)
    assert uds_j1939.probe_presence(client, timeout=0.05) is True
    assert uds_j1939.request_elevated_mode(client, timeout=0.05) is True

    quiet = _UdsJ1939Fake({}, present=False)
    c2 = uds_j1939.UdsClient(quiet, 0x00)
    assert uds_j1939.probe_presence(c2, timeout=0.05) is False
    assert [f[1] for f in quiet.sent] == [0x3E], quiet.sent

    refused = _UdsJ1939Fake({}, present=True, session=False)
    c3 = uds_j1939.UdsClient(refused, 0x00)
    assert uds_j1939.probe_presence(c3, timeout=0.05) is True
    assert uds_j1939.request_elevated_mode(c3, timeout=0.05) is False
    return True


def _uds_j1939_rows(w, keys):
    """A 29-bit UDS result feeds the tooltip, NOT the fault table.

    Owner decision 2026-12-01: the 19 02 numbers are manufacturer-assigned,
    so they mostly resolve to nothing and read as random codes. They stay out
    of the codes table; the Annex C identity block still reaches the component
    tooltip through the same renderer the OBD-II scan already uses.
    """
    from modules.uds_obd import ModuleResult
    eng = next(k for k in keys if k < readermod.J1708_KEY_BASE)
    item = ModuleResult(request_id=eng, response_id=eng,
                        tester_present="yes", extended_session="yes")
    item.dids = {0xF190: "1FUJA6BD0LXXXXXXX", 0xF187: "4943021",
                 0xF18C: "SN-0042", 0xF192: "A2C53100000",
                 0xF197: "-"}
    item.dtcs = [(0x012345, 0x08)]          # confirmed
    # The app glue: _apply_uds_scan stores the result AND folds the identity
    # into the module where CI left the field empty (never overwriting CI).
    mod = w.session.j1939.modules.get(eng)
    assert mod is not None
    mod.ecu_serial, mod.ecu_part, mod.software_id = "", "", ""
    w._apply_uds_scan([item])
    assert w._uds_modules.get(eng) is item, w._uds_modules
    assert mod.ecu_serial == "SN-0042", mod.ecu_serial
    assert mod.ecu_part == "4943021", mod.ecu_part
    w._last_table_sig = None
    w._obd_state = None
    w._refresh_table()
    t = w.codes_table
    uds_rows = [(r) for r in range(t.rowCount())
                if (t.item(r, 1).text() or "").upper() == "UDS"]
    assert not uds_rows, "UDS records must not appear in the fault table"

    tip = w._module_tooltip(eng)
    for needle in ("UDS identification (0x",
                   "Elevated mode: yes",
                   "VIN (0xF190): 1FUJA6BD0LXXXXXXX",
                   "ECU serial number (0xF18C): SN-0042",
                   "System supplier ECU hardware number (0xF192): A2C53100000",
                   "012345",
                   "System name or engine type (0xF197): -"):
        assert needle in tip, "tooltip missing %r:\n%s" % (needle, tip)

    # Leave no UDS state behind for whatever renders next.
    w._uds_modules = {}
    mod.ecu_serial = mod.ecu_part = mod.software_id = None
    w._last_table_sig = None
    w._last_components = None


def _plain_tooltips(w, keys):
    """J1708/CDL modules have no J1939-73 fields - tooltip must not raise."""
    for key in keys:
        if key >= readermod.J1708_KEY_BASE:
            tip = w._module_tooltip(key)
            assert tip, "empty tooltip for %r" % key


# --------------------------------------------------------------------------- #
# UDS (no GUI): the 0x78 response-pending loops + the new read-only helpers,
# against canned responders on both transports (11-bit raw OBD and 29-bit
# UDS-on-J1939). All frames are standard ISO 15765-2 / ISO 14229-1 shapes.
# --------------------------------------------------------------------------- #

def _itp_frames(payload):
    """Encode one UDS reply as ISO 15765-2 frames (SF, or FF + CFs)."""
    payload = bytes(payload)
    if len(payload) <= 7:
        return [bytes([len(payload)]) + payload]
    out = [bytes([0x10 | (len(payload) >> 8), len(payload) & 0xFF])
           + payload[:6]]
    seq = 1
    for off in range(6, len(payload), 7):
        out.append(bytes([0x20 | seq]) + payload[off:off + 7])
        seq = (seq + 1) & 0x0F
    return out


class _UdsJ1939Fake:
    """Answers 22 <did> over 29-bit UDS-on-J1939, optionally pending first.

    Also answers the requests ``uds_j1939.identify`` makes around the DID
    block - ``3E 00`` (the tool ping), ``10 03`` (the elevated-mode request) and
    ``19 02`` (stored DTCs) - so the whole Annex C scan can be exercised.
    """

    def __init__(self, answers, pending_first=False, source=0x00,
                 present=True, session=True, dtc_payload=b"\xFF"):
        self._answers = answers            # did -> UDS reply bytes
        self._pending_first = pending_first
        self._present = present            # answer 3E 00 at all
        self._session = session            # answer 10 03 positively
        self._dtc_payload = dtc_payload    # 59 02 payload after the echo
        self._source = source
        self._queue = []
        self.sent = []

    def write_frame(self, frame):
        # Flow-control frames (30 xx xx) are the transport talking to itself:
        # they must not disturb a multi-frame reply mid-assembly.
        data = bytes(frame.data)
        if data[:1] == b"\x30":
            return
        self.sent.append(data)
        uds = data[1:]
        if uds and uds[0] == 0x3E:
            self._queue = ([bytes([2, 0x7E, 0x00])] if self._present else [])
            return
        if uds and uds[0] == 0x10:
            self._queue = ([bytes([6, 0x50, 0x03, 0x00, 0x32, 0x01, 0xF4])]
                           if self._session
                           else [bytes([3, 0x7F, 0x10, 0x12])])
            return
        if uds and uds[0] == 0x19:
            body = bytes([0x59, 0x02]) + bytes(self._dtc_payload)
            self._queue = _itp_frames(body)
            return
        if uds and uds[0] == 0x22 and len(uds) >= 3:
            did = (uds[1] << 8) | uds[2]
            reply = self._answers.get(did)
            if reply is not None:
                self._queue = _itp_frames(bytes([0x62]) + uds[1:3] + reply)
                if self._pending_first:
                    self._queue.insert(0, bytes([3, 0x7F, 0x22, 0x78]))
                return
        self._queue = []

    def read_frame(self):
        if not self._queue:
            return None
        from modules.j1939 import Frame
        return Frame(pgn=0x00DA00, source=self._source, destination=0xF9,
                     priority=6, data=self._queue.pop(0))


def _uds_j1939_pending_loop():
    """7F 22 78 then the answer: the DID read must wait, not report refusal."""
    from modules import uds_j1939
    src = _UdsJ1939Fake({0xF197: b"X15"}, pending_first=True)
    etype = uds_j1939.UdsClient(src, 0x00).read_engine_type(timeout=0.05)
    assert etype == "X15", repr(etype)
    res = uds_j1939.find_engine_type(src, [0x00], timeout=0.05)
    assert res == ("X15", 0x00), res


def _uds_j1939_identification():
    """read_identification collects what answered, skips what did not."""
    from modules import uds_j1939
    answers = {0xF190: b"1FUJA6BD0LXXXXXXX",
               0xF197: b"X15",
               0xF187: b"4943021"}
    src = _UdsJ1939Fake(answers)
    ids = uds_j1939.UdsClient(src, 0x00).read_identification(timeout=0.05)
    assert set(ids) == {0xF190, 0xF197, 0xF187}, sorted("%04X" % k for k in ids)
    assert ids[0xF197] == "X15" and ids[0xF190].startswith("1FUJA6BD0L"), ids


def _uds_j1939_identify_scan():
    """identify()/scan(): Annex C block + 19 02 DTCs into a ModuleResult.

    The 29-bit path must produce the SAME object the 11-bit scan does, so one
    renderer serves both; and a silent address must cost one probe, not the
    whole DID block.
    """
    from modules import uds_j1939
    answers = {0xF190: b"1FUJA6BD0LXXXXXXX",
               0xF187: b"4943021",
               0xF18C: b"SN-0042",
               0xF189: b"v3.1",
               0xF195: b"v3.1.7"}
    # 59 02 <status availability mask> <3-byte DTC + status> * n, padded.
    payload = bytes([0xFF, 0x01, 0x23, 0x45, 0x08, 0x00, 0x00, 0x00, 0x00])
    src = _UdsJ1939Fake(answers, dtc_payload=payload)
    item = uds_j1939.identify(src, 0x00, probe_timeout=0.05,
                             did_timeout=0.05, dtc_timeout=0.2)
    assert item is not None, "identify() gave None for an answering ECU"
    assert item.tester_present == "yes", item.tester_present
    assert item.extended_session == "yes", item.extended_session
    assert item.dids[0xF190].startswith("1FUJA6BD0L"), item.dids
    assert item.dids[0xF18C] == "SN-0042", item.dids
    assert item.dids[0xF195] == "v3.1.7", item.dids
    assert item.dids[0xF197] == "-", item.dids   # unasked answer is not invented
    assert [r.code for r in item.records] == [0x012345], item.dtcs
    assert item.records[0].is_confirmed and not item.dtc_note
    # The wire traffic stayed inside the read set + one session change.
    sids = {f[1] for f in src.sent if len(f) > 1}
    assert sids <= {0x3E, 0x10, 0x22, 0x19}, sids

    # A silent address: one probe, no DID traffic at all.
    quiet = _UdsJ1939Fake({}, present=False)
    assert uds_j1939.identify(quiet, 0x01, probe_timeout=0.02) is None
    assert [f[1] for f in quiet.sent] == [0x3E], quiet.sent

    # scan() keeps only the addresses that answered.
    found = uds_j1939.scan(_UdsJ1939Fake(answers), [0x00], probe_timeout=0.05,
                           did_timeout=0.05, dtc_timeout=0.2)
    assert [m.request_id for m in found] == [0x00], found


class _RawObdFake:
    """Raw-RP1210-style OBD session: _tx + _poll."""

    def __init__(self, replies):
        self._replies = list(replies)      # [(ecu, payload), ...]
        self.sent = []

    def _tx(self, address, payload):
        self.sent.append((address, bytes(payload)))

    def _poll(self, timeout):
        out, self._replies = self._replies, []
        return out


def _uds_obd_pending_loop():
    """The 11-bit ask() waits through 7F 22 78 instead of reporting refusal."""
    from modules import uds_obd
    fake = _RawObdFake([(0x7E8, bytes([0x7F, 0x22, 0x78])),
                        (0x7E8, bytes([0x62, 0xF1, 0x90]) + b"1FUJA6BD0LXXXXXXX")])
    vin, _reply = uds_obd.read_vin(fake, 0x7E0, timeout=0.05)
    assert vin == "1FUJA6BD0LXXXXXXX", vin


def _uds_obd_routine_results():
    """31 03 is the only routine callable: results, refusal, and the cap."""
    from modules import uds_obd
    fake = _RawObdFake([(0x7E8, bytes([0x71, 0x03, 0x03, 0x01, 0x00, 0x00]))])
    reply = uds_obd.routine_results(fake, 0x7E0, 0x0301, timeout=0.05)
    assert reply is not None and reply.positive, reply
    # 71 <sub> echoes the RID before the status record (ISO 14229-1 Table 391).
    assert reply.data == bytes([0x03, 0x01, 0x00, 0x00]), reply.data.hex().upper()
    # The request on the wire is exactly 31 03 <rid>.
    assert fake.sent[0][1] == bytes([0x31, 0x03, 0x03, 0x01]) or \
        fake.sent[0][1][1:] == bytes([0x31, 0x03, 0x03, 0x01]), fake.sent[0][1].hex().upper()
    # A refusal comes back as an NRC, not an exception.
    fake2 = _RawObdFake([(0x7E8, bytes([0x7F, 0x31, 0x31]))])
    reply2 = uds_obd.routine_results(fake2, 0x7E0, 0x0301, timeout=0.05)
    assert reply2 is not None and not reply2.positive \
        and "requestOutOfRange" in reply2.nrc_label, reply2
    # Too much data for one frame raises instead of being truncated.
    try:
        uds_obd.routine_results(_RawObdFake([]), 0x7E0, 0x0301,
                                data=b"\x01\x02\x03\x04")
    except ValueError:
        pass
    else:
        raise AssertionError("oversize 31 03 payload did not raise")



# --- On-board tests window (dry run): DM10 listing ---------------------
# The window lists what each controller reports it supports. Two facts must stay
# distinct - "answered, reports none" and "never answered" - because Module
# initialises supported_tests to [], and conflating them would list every silent
# ECU as a controller with no capabilities.
# The window itself is a PRIVATE-ONLY feature (owner decision 2026-11-30): the
# public tree ships no on-board package and no commanded-test module, so
# the window guards below run only where the feature exists. The reader-side
# DM10 state guards stay unconditional - reader carries those fields either way.
try:
    from modules.onboard_test import describe_supported  # noqa: E402
    _ONBOARD_WINDOW = True
except ImportError:
    describe_supported = None
    _ONBOARD_WINDOW = False


def _obtest_check(name, fn):
    """Run a window guard only in the tree that has the window."""
    if _ONBOARD_WINDOW:
        check(name, fn)


def _dm10_frame(data, source=0x00):
    return j1939mod.Frame(pgn=j1939mod.PGN.DM10, source=source,
                          destination=0xFF, data=data)


def _fresh_module_state():
    m = j1939mod.Module(address=0x00) if hasattr(j1939mod, "Module") else None
    if m is None:                     # Module lives in reader, not j1939
        m = readermod.Module(address=0x00)
    assert m.supported_tests_answered is False, "fresh module claims answered"
    assert m.supported_tests == [], "fresh module has tests"


check("DM10: a fresh module is neither answered nor listed", _fresh_module_state)


def _answered_with_ids():
    s = readermod.Session(None)
    s.handle(_dm10_frame(bytes([0x80, 0x80, 0, 0, 0, 0, 0, 0])))
    m = s._module(0x00)
    assert m.supported_tests_answered is True, "not marked answered"
    assert m.supported_tests == [1, 9], m.supported_tests


check("DM10: an answer is stored and marked answered", _answered_with_ids)


def _answered_empty():
    s = readermod.Session(None)
    s.handle(_dm10_frame(bytes([0xFF] * 8)))
    m = s._module(0x00)
    assert m.supported_tests_answered is True, "all-0xFF not marked answered"
    assert m.supported_tests == [], m.supported_tests


check("DM10: an all-0xFF answer counts as answered-with-none", _answered_empty)


def _other_diagnostics_only():
    s = readermod.Session(None)
    s.handle(j1939mod.Frame(pgn=j1939mod.PGN.DM1, source=0x00,
                            destination=0xFF,
                            data=bytes([0, 0, 0, 0, 0, 0, 0xFF, 0xFF])))
    assert s._module(0x00).supported_tests_answered is False, \
        "a DM1 frame marked DM10 as answered"


check("DM10: other diagnostics do not mark it answered",
      _other_diagnostics_only)


def _naming():
    # Naming is gated on the engine family, and nothing in the shipped tables is
    # identified yet - so the mechanism is exercised with a temporary row.
    import onboard_test as _b
    import onboard_test.tid_international as _intl
    orig = _intl.TESTS
    _intl.TESTS = orig + (_b.Test(key="probe", name="Probe row",
                                  family="international", tid=0x25),)
    try:
        own = describe_supported([0x25, 0x07], "international")
        assert any(r[0] == 0x25 and r[2] for r in own), "known id not named"
        assert any(r[0] == 0x07 and not r[2] for r in own), "unknown id named"
        assert not any(r[2] for r in describe_supported([0x25], "cat")), \
            "named an International id on a CAT family"
        assert not any(r[2] for r in describe_supported([0x25], None)), \
            "named an id with no family"
    finally:
        _intl.TESTS = orig


_obtest_check("DM10: naming is gated on the engine family", _naming)


def _dm10_not_polled_at_connect():
    # Owner decision 2026-11-29: DM10 is asked only when the On-board
    # tests window is opened. It must stay in the STORE list (so a reply is
    # decoded whenever it arrives) but be absent from the ASK list.
    assert j1939mod.PGN.DM10 in readermod.DIAGNOSTIC_PGNS,         "DM10 left the store list - replies would be dropped"
    assert j1939mod.PGN.DM10 not in readermod.REQUESTED_DIAGNOSTICS,         "DM10 is still requested during discovery"
    assert j1939mod.PGN.DM10 not in appmod.DISCOVERY_PGNS,         "DM10 is still in the connect-time rotation"
    for pgn in (j1939mod.PGN.DM5, j1939mod.PGN.DM19, j1939mod.PGN.DM8):
        assert pgn in appmod.DISCOVERY_PGNS, "lost a discovery diagnostic"


check("DM10: stored if it arrives, never asked at connect",
      _dm10_not_polled_at_connect)


class _FakeModule:
    def __init__(self, label, tids, answered=True, **attrs):
        self.label = label
        self.supported_tests = list(tids)
        self.supported_tests_answered = answered
        for key, value in attrs.items():
            setattr(self, key, value)


class _FakeSession:
    def __init__(self, modules):
        self.modules = modules


def _rows_for(modules):
    ctrl = appmod.MainWindow.__new__(appmod.MainWindow)
    ctrl.session = _FakeSession(modules)
    ctrl._key_text = lambda a: "0x%02x" % a
    return appmod.MainWindow._supported_test_rows(ctrl)


def _engine_only_table():
    # The table is ENGINE-ONLY and catalog-based: every named test the
    # engine's family carries, with its bound id (or '-'), and the source
    # telling whether the engine also reported that id. Other controllers'
    # ids never appear, whatever they report (owner decision 2026-11-30).
    rows = _rows_for({
        0x03: _FakeModule("Transmission", [0x25, 0x40],
                          make="International"),
        0x00: _FakeModule("Engine", [0x21, 0x25], make="International"),
        0x0B: _FakeModule("Brakes", [], make="International"),
    })
    assert len(rows) == 3, rows          # the International catalog
    assert {r[2] for r in rows} == {"Parked DPF regeneration",
                                    "Cylinder cut-off test", "KOEO test"}
    by_name = {r[2]: r for r in rows}
    assert by_name["Parked DPF regeneration"][1] == "33 (0x21)"
    assert by_name["Cylinder cut-off test"][1] == "37 (0x25)"
    assert by_name["KOEO test"][1] == "6 (0x06)"
    # Reported ids read "DM10"; the one the ECM did not report reads
    # "our table".
    assert by_name["Parked DPF regeneration"][3].startswith("DM10")
    assert by_name["Cylinder cut-off test"][3].startswith("DM10")
    assert by_name["KOEO test"][3] == "our table"
    # No row comes from a non-engine controller.
    assert all(r[0].startswith("Engine") for r in rows), rows


_obtest_check("on-board list: engine-only catalog rows with their source",
      _engine_only_table)


def _non_engine_ignored():
    # A body or aftertreatment module with a test list produces nothing here.
    assert _rows_for({0x0B: _FakeModule("Brakes", [], make="International")}) == []
    assert _rows_for({0x17: _FakeModule("Cluster", [1, 14, 15],
                                        make="International")}) == []


_obtest_check("on-board list: non-engine controllers are ignored",
      _non_engine_ignored)


def _aft_panel_populated_rows_only():
    # Owner rule: the aftertreatment panel populates only values the ECM
    # actually reports, like the live-data list. Unreported placeholders, the
    # N/A sentinels and the "-0" unfitted-sensor zero-floor all mean "not
    # reported" - no row at all. A real second source is still shown, and a
    # J1708 module's genuinely reported parameter is shown too.
    import app as _appmod
    ctrl = _appmod.MainWindow.__new__(_appmod.MainWindow)

    class _FakeMod:
        label = "Engine"
        make = "CATERPILLAR"
        model = "C13"

    class _Sess:
        modules = {0x00: _FakeMod()}

        def __init__(self, live):
            self.live = live

    ctrl.session = _Sess({
        0x00: {
            # a real reported reading -> shown
            "DPF Outlet Gas Temperature": ("399", "°C"),
            # reported by a second source too -> the (2nd source) row shows
            # a NOT-reported sentinel -> hidden everywhere
            "Engine Coolant Temperature": ("-0", "°C"),
            # an N/A sentinel -> hidden
            "SCR Outlet Gas Temperature": ("n/a", "°C"),
        },
        0x4000 + 0x80: {     # a J1708 module genuinely reporting
            "Particulate Trap Gas Outlet Temperature": ("353", "°C"),
        },
    })
    ctrl._key_text = lambda a: "0x%02X" % a
    ctrl._key_text = (lambda a: "MID %02X" % ((a - 0x4000) & 0xFF)
                      if a >= 0x4000 else "0x%02X" % a)
    rows = _appmod.MainWindow._aftertreatment_rows(ctrl)
    labels = {r[1] for r in rows}
    assert any("DPF Outlet" in l for l in labels), rows
    assert not any("Engine Coolant Temperature" in l for l in labels), rows
    assert not any("SCR" in l for l in labels), rows
    assert any("Particulate Trap Gas Outlet" in l for l in labels), rows
    # a fixed AFT_ROWS row the ECM never broadcasts produces NO row
    assert not any("DOC Intake" in l for l in labels), rows


check("aftertreatment panel: only reported values are populated",
      _aft_panel_populated_rows_only)


def _silent_not_listed():
    rows = _rows_for({0x21: _FakeModule("Silent", [0x25], answered=False)})
    assert not any(r[0].startswith("Silent") for r in rows), rows


_obtest_check("on-board list: a silent ECU is not listed",
      _silent_not_listed)


def _nobody_answered_says_so():
    # DM10 is optional: every controller can stay silent on it while answering
    # everything else. That must read as a stated refusal, not a blank window -
    # and NOT as "still polling", which is also blank.
    ctrl = appmod.MainWindow.__new__(appmod.MainWindow)
    ctrl.session = _FakeSession({0x00: _FakeModule("Engine", [], answered=False),
                                 0x03: _FakeModule("Transmission", [], answered=False)})
    ctrl._key_text = lambda a: "0x%02x" % a
    ctrl._obtest_asked = {0x00, 0x03}
    rows = appmod.MainWindow._supported_test_rows(ctrl)
    # Nobody answered: the table has no tests to list (the strip says so).
    assert rows == [], rows
    # still inside the poll window -> same empty table
    import time as _time
    ctrl._obtest_probe_at = _time.monotonic()
    assert appmod.MainWindow._supported_test_rows(ctrl) == []
    # never asked -> same empty table
    ctrl._obtest_asked = set()
    ctrl._obtest_probe_at = 0.0
    assert appmod.MainWindow._supported_test_rows(ctrl) == []
    # ...and the header says exactly that, instead of a count of nothing.
    ctrl._obtest_asked = {0x00, 0x03}
    ctrl._obtest_probe_at = _time.monotonic() - 10
    head = appmod.MainWindow._obtest_header(ctrl)
    assert head["tests_text"] == "-", head
    assert head["count_text"] == "(0 tests detected)", head


_obtest_check("on-board list: nobody answering DM10 is stated, not blank",
      _nobody_answered_says_so)


def _obtest_header_survives_answers():
    # Field defect 2026-11-30 (International): the first ANSWERED DM10 made
    # the once-per-probe log guard raise TypeError (tuple | set); the window
    # swallowed it, so the header stayed at "-" and the strip said
    # "Polling..." while connection.log grew one identical line per poll.
    # Pin both halves: the header builds over answered controllers, and each
    # answer reaches the log exactly once per probe.
    import time as _time
    import app as _app
    seen = []
    real = _app.connectlog.write
    _app.connectlog.write = lambda line: seen.append(line)
    try:
        ctrl = appmod.MainWindow.__new__(appmod.MainWindow)
        ctrl.session = _FakeSession({
            0x00: _FakeModule("Engine", [0x21, 0x25], make="International",
                              answered=True),
            0x17: _FakeModule("Body", [8, 10], make="International",
                              answered=True),
        })
        ctrl._key_text = lambda a: "0x%02x" % a
        ctrl._obtest_asked = {0x00}
        ctrl._obtest_probe_at = _time.monotonic() - 10
        first = appmod.MainWindow._obtest_header(ctrl)
        second = appmod.MainWindow._obtest_header(ctrl)
        # Engine-only table: the International catalog (3 named tests), 2 of
        # which the engine reported. The body module is not consulted.
        assert first["tests_text"] == "3", first
        assert "3 tests in table, 2 reported" in first["count_text"], first
        assert second == first, (first, second)
        dm10 = [line for line in seen if line.startswith("DM10 ")]
        assert len(dm10) == 1, dm10     # the engine only, once per probe
    finally:
        _app.connectlog.write = real
    return True


_obtest_check("on-board header: answered controllers build the header, log once",
      _obtest_header_survives_answers)


# --- On-board window: header readout + status strip -------------------
# The window states three things at the top (how many tests the ECM reported,
# the engine make, the family) and a bottom-left strip shows whether we are
# still polling plus how many tests came back. Both are built from callbacks so
# they can be exercised without a bus.
def _obtest_window():
    qapp = QApplication.instance() or QApplication([])
    import app as _app

    class _Win:
        pass

    header = {"tests_text": "3", "make_text": "Cummins",
              "family_text": "cummins", "state_text": "Polling...",
              "count_text": "(3 tests detected)"}
    rows = [("Engine (0x00)", "37 (0x25)", "test 0x25", "DM10 (PGN 0xFED2)")]
    probed = []
    dlg = _app.OnboardTestsDialog(
        None, lambda: rows, lambda: "status", lambda: header,
        lambda: probed.append(1))
    try:
        assert probed, "opening the window did not probe"
        # Engine-focused header: the table's named tests for this engine.
        assert dlg.lbl_tests.text() == \
            "Tests for this engine: 3", dlg.lbl_tests.text()
        assert dlg.lbl_make.text() == "Engine make: Cummins", dlg.lbl_make.text()
        assert dlg.lbl_family.text() == "Family: cummins", dlg.lbl_family.text()
        assert dlg.strip.state.text() == "Polling...", dlg.strip.state.text()
        assert dlg.strip.count.text() == "(3 tests detected)", \
            dlg.strip.count.text()
        assert dlg.table.rowCount() == 1, dlg.table.rowCount()
    finally:
        dlg.close()
    return True


_obtest_check("on-board window: header + polling strip render", _obtest_window)


def _obtest_strip_states():
    qapp = QApplication.instance() or QApplication([])
    import app as _app
    strip = _app.OnboardTestStatusStrip()
    strip.show_state("Polling complete", "(0 tests detected)")
    assert strip.state.text() == "Polling complete"
    assert strip.count.text() == "(0 tests detected)"
    # the strip must not offer any action of its own
    assert not strip.findChildren(_app.QPushButton), "status strip has buttons"
    return True


_obtest_check("on-board window: status strip carries state and count only",
      _obtest_strip_states)


def _obtest_listing_only():
    # The build fork, both sides pinned. The WORKING tree must carry the run
    # controls (the experiment lives here; the publish sync flips the switch
    # in the public copy only), and a listing-only window - the callables
    # withheld, exactly what a public build passes - must show no run box and
    # offer no rows of ours.
    import app as _app
    assert _app.PREPARED_RUNS_ENABLED is True, \
        "the working tree lost its run controls - the fork inverted"

    qapp = QApplication.instance() or QApplication([])
    dlg = _app.OnboardTestsDialog(
        None, lambda: [("Engine (0x00)", "37 (0x25)", "test 0x25",
                        "DM10 (PGN 0xFED2)")],
        lambda: "status", lambda: {}, lambda: None)   # no armed callables
    try:
        assert dlg.armed_box.isHidden(), \
            "the run box is visible in the listing-only build"
        assert not dlg.btn_start.isEnabled(), \
            "Start is live in the listing-only build"
        dlg._start_armed()
        assert not dlg.btn_start.isEnabled(), \
            "a listing-only window can still be started somehow"
    finally:
        dlg.close()

    # The table is catalog-based and engine-only, so the switch changes
    # nothing there: both builds list the named engine tests, and only the
    # working tree may run them.
    ctrl = appmod.MainWindow.__new__(appmod.MainWindow)
    ctrl.session = _FakeSession(
        {0x00: _FakeModule("Engine", [37], answered=True, make="Cummins")})
    ctrl._key_text = lambda a: "0x%02x" % a
    saved = appmod.PREPARED_RUNS_ENABLED
    appmod.PREPARED_RUNS_ENABLED = False
    try:
        rows = appmod.MainWindow._supported_test_rows(ctrl)
        assert rows and all(r[2] for r in rows), rows
        assert appmod.MainWindow._armed_tests(ctrl) == []
    finally:
        appmod.PREPARED_RUNS_ENABLED = saved

    ctrl2 = appmod.MainWindow.__new__(appmod.MainWindow)
    ctrl2.session = _FakeSession(
        {0x00: _FakeModule("Engine", [37], answered=True, make="Cummins")})
    ctrl2._key_text = lambda a: "0x%02x" % a
    assert appmod.MainWindow._supported_test_rows(ctrl2) == rows
    return True


def _dm7_experimental_rows():
    # The private build sends a bound DM7 row even before a capture verifies
    # it (owner direction: send and watch the answer); the public build stays
    # listing-only and runs nothing.
    ctrl = appmod.MainWindow.__new__(appmod.MainWindow)
    ctrl.session = _FakeSession(
        {0x00: _FakeModule("Engine", [], answered=True,
                           make="International")})
    ctrl._key_text = lambda a: "0x%02x" % a
    ctrl._live_flat = lambda: {}
    saved = appmod.PREPARED_RUNS_ENABLED
    appmod.PREPARED_RUNS_ENABLED = False
    try:
        assert appmod.MainWindow._armed_tests(ctrl) == []
    finally:
        appmod.PREPARED_RUNS_ENABLED = saved
    appmod.PREPARED_RUNS_ENABLED = True
    try:
        armed = {key: blockers for key, _name, blockers
                 in appmod.MainWindow._armed_tests(ctrl)}
        assert set(armed) == {"international_dpf_regen_start",
                              "international_cylinder_cut_off_test",
                              "international_koeo_test"}, armed
        # The parked-regen pre-flight gates the regen row; the actuator rows
        # must not be blocked by it.
        assert armed["international_dpf_regen_start"], armed
        assert armed["international_cylinder_cut_off_test"] == [], armed
    finally:
        appmod.PREPARED_RUNS_ENABLED = saved
    return True


_obtest_check("experimental run box: bound DM7 rows are sendable in the private build",
      _dm7_experimental_rows)


def _obtest_send_router():
    # A standard-channel run rides the app's OWN tool address - the DM7
    # command steps, the status polls, and the test unlock that goes
    # out first. Only a recorded test sequence's frames go to the
    # test-channel client. (The unlock is NOT a DM7 PGN - routing on the
    # command PGN sent it to the wrong transport.)
    from modules.j1939 import Frame

    class _Router:
        def __init__(self):
            self.main = []          # frames the app's own address sent
            self.client = []        # frames handed to the test-channel client
            self._source = self
        def write_frame(self, frame):
            self.main.append(frame)
        def _service_tool_send(self, frame):
            self.client.append(frame)
        _dm7_send = write_frame

    r = _Router()
    for pgn in (0xFF93, 0xE300):    # the unlock, then a command step
        appmod.MainWindow._obtest_send(
            r, Frame(pgn=pgn, data=b"\xff" * 8, source=0xF9, destination=0x00))
    appmod.MainWindow._obtest_send(
        r, Frame(pgn=0xEF00, data=b"\xff" * 8, source=0xF9, destination=0x00))
    appmod.MainWindow._obtest_send(
        r, Frame(pgn=0xEF00, data=b"\xff" * 8, source=0xFA, destination=0x00))
    # A frame from this app's own tool address rides the live connection (its
    # address is claimed there, and its transmissions are recorded); only a
    # program sent from ANOTHER tool address uses the second client.
    assert [f.pgn for f in r.main] == [0xFF93, 0xE300, 0xEF00], r.main
    assert [(f.pgn, f.source) for f in r.client] == [(0xEF00, 0xFA)], r.client
    return True


_obtest_check("run frames route by channel: unlock and DM7 on the app address",
      _obtest_send_router)


_obtest_check("build fork: listing-only public window, experimental working tree",
      _obtest_listing_only)


def _obtest_presence_wiring():
    # The tool-presence layer. Three things are pinned: the window's
    # status line reads the presence getter it was given, closing the window
    # releases whatever link it holds (teardown-always, same as a run),
    # and a listing-only build holds no link at all.
    import threading
    import app as _app
    qapp = QApplication.instance() or QApplication([])

    dlg = _app.OnboardTestsDialog(
        None, lambda: [], lambda: "status", lambda: {}, lambda: None,
        get_presence=lambda: "Tool presence: active")
    try:
        dlg._populate()
        assert dlg.strip.presence.text() == "Tool presence: active", \
            dlg.strip.presence.text()
        assert dlg.strip.presence.isVisibleTo(dlg), \
            "the presence line is hidden while a link is held"
    finally:
        dlg.close()

    released = []
    dlg2 = _app.OnboardTestsDialog(
        None, lambda: [], lambda: "status", lambda: {}, lambda: None,
        get_presence=lambda: "Tool presence: active",
        close_presence=lambda: released.append(1))
    dlg2.close()
    assert released, "closing the window did not drop the link"

    # Switch off: no presence state anywhere, and no link may open.
    ctrl = appmod.MainWindow.__new__(appmod.MainWindow)
    ctrl._presence_text = "Tool presence: active"
    ctrl._presence_kind = "uds"
    saved = appmod.PREPARED_RUNS_ENABLED
    appmod.PREPARED_RUNS_ENABLED = False
    try:
        assert appmod.MainWindow._presence_state_text(ctrl) == "", \
            "a listing-only build reports a held link"
        assert appmod.MainWindow._presence_open(ctrl) is None, \
            "a listing-only build opened a link"
    finally:
        appmod.PREPARED_RUNS_ENABLED = saved

    # Dropping with nothing held: a no-op, not an error (it runs on every
    # disconnect, whether a link ever opened).
    bare = appmod.MainWindow.__new__(appmod.MainWindow)
    bare._presence_kind = ""
    bare._presence_text = ""
    appmod.MainWindow._presence_release(bare)
    return True


_obtest_check("presence layer: held while the window is open, dropped on close",
      _obtest_presence_wiring)


def _first_run_setup():
    # The first-launch setup is what a fresh install shows: it must build and
    # offer its two choices. It deliberately has no Help-menu re-entry any
    # more - the menu is not a settings page (owner decision 2026-12-01),
    # Preferences owns those two values after first launch.
    from prefdialog import FirstRunDialog
    dlg = FirstRunDialog(None)
    try:
        assert dlg.windowTitle() == "Welcome to OpenTruck", dlg.windowTitle()
        assert hasattr(dlg, "get_adapter_code") and hasattr(dlg, "get_log_dir")
        assert FirstRunDialog.DISCLAIMER.strip(), "no disclaimer in the setup"
    finally:
        dlg.close()
    ui = QFile("MainWindow.ui")
    if ui.open(QIODevice.ReadOnly):
        data = bytes(ui.readAll()).decode("utf-8", "replace")
        ui.close()
        assert "actionRunSetup" not in data, \
            "Help > Run Setup Again came back"
    return True


check("first-launch setup: dialog builds; no Help-menu re-entry",
      _first_run_setup)

if __name__ == "__main__":
    sys.exit(main())
