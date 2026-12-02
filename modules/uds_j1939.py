"""OpenTruck - UDS over 29-bit CAN: ISO 14229-1 services on ISO 15765-2 (DoCAN).

NOT the light-duty OBD scan (``modules/uds_obd.py``, 11-bit 0x7E0-0x7E7)
and not the developer discovery sweep (``uds_sweep.py``, raw 11-bit CAN).
This file speaks UDS on the 29-bit J1939 bus.

No ISO part defines "UDS on J1939"; what this implements is the ISO 15765-2
(DoCAN) 29-bit "normal fixed addressing" scheme - request CAN ID
``0x18DA<DA><SA>`` (PGN 0x00DA00), functional ``0x18DB...`` - carrying plain
ISO 14229-1 application services. That addressing coexists on a J1939 bus
because J1939 PGNs only occupy the ranges 29-bit CAN leaves free.

Many modern engines and controllers answer a UDS "Read Data By Identifier"
request for the VIN (DID 0xF190) even when they NACK the J1939 Vehicle
Identification PGN (65260). Multi-byte replies are carried by ISO-TP
(ISO 15765-2), which we reassemble here (the RP1210 adapter only reassembles
J1939 TP, not ISO-TP).

The caller supplies any frame source that implements
``write_frame(Frame)`` and ``read_frame() -> Frame | None`` (e.g. an
``RP1210Source`` configured for J1939).

Beyond the VIN the same transport answers everything the light-duty scan in
``uds_obd`` already collects, so heavy trucks get the same identity detail:
``identify``/``scan`` ask each claimed address for the Annex C identification
block (VIN, part number, serial, supplier, hardware/software numbers and
versions, type approval) and for its stored ``19 02`` UDS DTC records - which
on a 2013+ truck can be a SECOND store next to the J1939 DM messages, and is
the only code list an ECU offers when it keeps just the UDS one. The results
are ``uds_obd.ModuleResult`` objects, i.e. the exact shape the 11-bit scan
returns, so one renderer shows both.

Note: support is vehicle-specific. On some trucks the engine answers neither
J1939 VI nor UDS at all, and only another module (e.g. the transmission)
speaks UDS - possibly without the VIN DID. This module simply reports
"no VIN" in that case; it cannot invent data the bus does not carry.
"""
from __future__ import annotations

import time
from typing import Optional

from modules.j1939 import Frame

# UDS-on-J1939 addressing (ISO 14229-5): 0x18DA<DA><SA> / 0x18DB<DA><SA>.
UDS_PHYSICAL_PGN = 0x00DA00
UDS_FUNCTIONAL_PGN = 0x00DB00
DEFAULT_TOOL_SA = 0xF9          # "off-board diagnostics tool #1"

# Standard identification DIDs (ISO 14229-1 Annex C / common OEM use).
DID_VIN = 0xF190                # Vehicle Identification Number
DID_VIN_ALT = 0xF194            # OBSERVED OEM practice, not the standard:
                                # 0xF194 is officially systemSupplierECUSoftwareNumber,
                                # but some suppliers store the VIN there, so it is
                                # probed as a fallback after 0xF190 fails.
DID_SPARE_PART = 0xF187
DID_SUPPLIER = 0xF18A           # "System Supplier Identifier" (e.g. WABCO)
DID_SERIAL = 0xF18C
DID_HW_VM = 0xF191
DID_HW_SUPPLIER = 0xF192
DID_SYSTEM_NAME = 0xF197        # "System name or engine type" - the standard
                                # DID for exactly what CI's model field often
                                # carries as a raw build code instead.
DID_EXHAUST_REG = 0xF196        # exhaust regulation / type approval number

# Remaining Annex C identifiers of the same block (part number, serial and
# the hardware/software versions an OEM keeps per ECU).
DID_SW_NUMBER = 0xF188          # manufacturer ECU software number
DID_SW_VERSION = 0xF189         # manufacturer ECU software version
DID_HW_VERSION = 0xF193         # system supplier ECU hardware version
DID_SW_SUPPLIER_NUMBER = 0xF194
DID_SW_SUPPLIER_VERSION = 0xF195

#: The identification DIDs a heavy-duty read asks for, in display order: the
#: ISO 14229-1 Annex C identification block as a whole, not just the VIN.
#: Names come from uds_obd's Annex C table (one source of truth), not from
#: a second copy of it here.
IDENT_DIDS = (DID_VIN, DID_SYSTEM_NAME,
               # part numbers / serial / supplier
               DID_SPARE_PART, DID_SERIAL, DID_SUPPLIER,
               # software: number + version, manufacturer and supplier side
               DID_SW_NUMBER, DID_SW_VERSION,
               DID_SW_SUPPLIER_NUMBER, DID_SW_SUPPLIER_VERSION,
               # hardware: number + version, manufacturer and supplier side
               DID_HW_VM, DID_HW_SUPPLIER, DID_HW_VERSION,
               # type approval / exhaust regulation
               DID_EXHAUST_REG)

# Positive service id is request + 0x40; negative is 0x7F.
_SID_READ_DID = 0x22
_SID_READ_DTC = 0x19
_SID_SESSION = 0x10
_SID_TESTER_PRESENT = 0x3E
_DTC_REPORT_BY_STATUS_MASK = 0x02

# The negative-response vocabulary AND the Annex C identification block live
# in uds_obd (the one table of each in the tree - kept there on purpose);
# use them, don't fork them.
from modules.uds_obd import (                  # noqa: E402  (path already set)
    ModuleResult,
    Reply,
    nrc_label,
    parse_dtc_records,
    parse_reply,
)


class IsoTp:
    """Minimal ISO-TP (ISO 15765-2) client side: send a request, reassemble the
    reply. Only what a short diagnostic read needs (single-frame requests,
    first/consecutive-frame replies, one flow-control frame)."""

    def __init__(self, source, target: int, source_addr: int = DEFAULT_TOOL_SA,
                 pgn: int = UDS_PHYSICAL_PGN) -> None:
        self._src = source
        self._target = target & 0xFF
        self._sa = source_addr & 0xFF
        self._pgn = pgn

    def _send(self, payload: bytes) -> None:
        self._src.write_frame(Frame(
            pgn=self._pgn, source=self._sa, destination=self._target,
            priority=6, data=bytes(payload),
        ))

    def _recv(self, timeout: float) -> Optional[bytes]:
        """Return the next ISO-TP frame payload addressed back to us, or None."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            f = self._src.read_frame()
            if f is None:
                time.sleep(0.002)
                continue
            if f.pgn == self._pgn and f.destination == self._sa:
                return bytes(f.data)
        return None

    def request(self, uds: bytes, timeout: float = 0.8,
                pending_max: int = 3) -> Optional[bytes]:
        """Transmit a UDS request (<=7 bytes, sent as one ISO-TP single frame)
        and return the reassembled UDS reply, or None on no response.

        NRC 0x78 (``7F <sid> 78``, responsePending) means the module is
        still computing and will send the real answer afterwards - waiting
        again is the ISO 14229-1 behaviour, and without it a slow module
        read as a refusal. Bounded by ``pending_max`` so a module stuck in
        pending cannot hang a connect.
        """
        if not 0 < len(uds) <= 7:
            raise ValueError("request must be 1..7 bytes for single-frame ISO-TP")
        self._send(bytes([len(uds)]) + bytes(uds))
        reply = self._await_reply(timeout)
        waits = max(0, pending_max)
        while (reply is not None and waits > 0 and len(reply) >= 3
               and reply[0] == 0x7F and reply[2] == 0x78):
            waits -= 1
            nxt = self._await_reply(timeout)
            if nxt is None:
                break
            reply = nxt
        return reply

    def _await_reply(self, timeout: float) -> Optional[bytes]:
        """One receive window: single frame, or first-frame + reassembly."""
        first = self._recv(timeout)
        if first is None:
            return None
        pci = first[0]
        kind = pci >> 4
        if kind == 0:                                   # single frame
            return first[1:1 + (pci & 0x0F)]
        if kind == 1:                                   # first frame -> reassemble
            length = ((pci & 0x0F) << 8) | first[1]
            self._send(bytes([0x30, 0x00, 0x00]))       # flow control: continue
            buf = bytearray(first[2:8])
            sn = 0                                      # sequence number of the last accepted CF
            while len(buf) < length:
                cf = self._recv(timeout)
                if cf is None:
                    break
                if (cf[0] >> 4) == 2:                   # consecutive frame
                    # ISO 15765-2: CF sequence numbers start at 1 and roll
                    # over modulo 16. A wrong SN means a frame was lost or
                    # duplicated - discard it rather than reassemble garbage.
                    next_sn = (sn + 1) & 0x0F
                    if (cf[0] & 0x0F) != next_sn:
                        break
                    sn = next_sn
                    buf += cf[1:8]
            return bytes(buf[:length])
        return bytes(first)


def _text(data: bytes) -> str:
    """Trim trailing 0x00/0xFF padding and decode as ASCII."""
    return data.decode("ascii", "replace").replace("\x00", "").strip()


class UdsClient:
    """Reads identification DIDs from one ECU over UDS-on-J1939."""

    def __init__(self, source, target: int,
                 source_addr: int = DEFAULT_TOOL_SA) -> None:
        self.tp = IsoTp(source, target, source_addr)
        self.target = target

    def read_did(self, did: int, timeout: float = 0.8) -> Optional[bytes]:
        """Read one DID; returns its data bytes, or None (no/negative reply)."""
        resp = self.tp.request(
            bytes([_SID_READ_DID, (did >> 8) & 0xFF, did & 0xFF]), timeout)
        if not resp or len(resp) < 3:
            return None
        if resp[0] == _SID_READ_DID + 0x40 and resp[1] == (did >> 8) & 0xFF \
                and resp[2] == did & 0xFF:
            return resp[3:]
        return None

    def negative_response(self, did: int, timeout: float = 0.8) -> Optional[str]:
        """If the DID read is refused, return the NRC label (diagnostic aid)."""
        resp = self.tp.request(
            bytes([_SID_READ_DID, (did >> 8) & 0xFF, did & 0xFF]), timeout)
        if resp and resp[0] == 0x7F and len(resp) >= 3:
            return nrc_label(resp[2])
        return None

    def read_vin(self, timeout: float = 0.8) -> Optional[str]:
        """Try DID 0xF190 then 0xF194; return a 17-char VIN or None."""
        for did in (DID_VIN, DID_VIN_ALT):
            data = self.read_did(did, timeout)
            if data:
                vin = _text(data)
                if len(vin) >= 17:
                    return vin[:17]
        return None

    def read_supplier(self, timeout: float = 0.8) -> Optional[str]:
        """DID 0xF18A = System Supplier Identifier (the real vendor name)."""
        data = self.read_did(DID_SUPPLIER, timeout)
        return _text(data) if data else None

    def read_identification(self, timeout: float = 0.8) -> dict:
        """Read the standard identification DIDs (see IDENT_DIDS).

        Returns ``{did: text}`` for every DID this ECU answered positively;
        refusals and silences are simply absent, so a partial answer is a
        partial dict, never an error. All of it is read-only ``22`` traffic.
        """
        out: dict = {}
        for did in IDENT_DIDS:
            data = self.read_did(did, timeout)
            if data:
                text = _text(data)
                if text:
                    out[did] = text
        return out

    def read_dtcs(self, mask: int = 0xFF, timeout: float = 1.5
                  ) -> "tuple[list, Optional[Reply]]":
        """``19 02 FF`` - the module's stored DTC records.

        Returns ``(records, reply)`` where ``records`` is a list of
        ``uds_obd.DtcRecord`` (raw 3-byte number + standard status byte) and
        ``reply`` is the parsed ``Reply`` (None when nothing came back). An
        empty list with a refusal reply is a result: the ECU keeps its DTCs in
        the J1939 DM store only, or wants a session/security level first.

        The record NUMBER stays raw on purpose - the numbering inside ``19 02``
        belongs to the manufacturer (see uds_obd's module docstring).
        """
        resp = self.tp.request(
            bytes([_SID_READ_DTC, _DTC_REPORT_BY_STATUS_MASK, mask & 0xFF]),
            timeout)
        if not resp:
            return [], None
        reply = parse_reply(resp, _SID_READ_DTC)
        if not reply.positive:
            return [], reply
        return parse_dtc_records(reply.data), reply

    def read_engine_type(self, timeout: float = 0.8) -> Optional[str]:
        """DID 0xF197 = "System name or engine type".

        This is the standard DID for the engine's own name of itself - the
        clean answer where CI's model field carries a raw platform/build
        code (e.g. Cummins reports strings like ``6L u13D0890000000``).
        None means the ECU does not answer it; that is a result, not a
        failure, and the CI string stays what the user sees.
        """
        data = self.read_did(DID_SYSTEM_NAME, timeout)
        if not data:
            return None
        return _text(data) or None


def request_elevated_mode(client: UdsClient, timeout: float = 0.6) -> bool:
    """The elevated-mode request (``10 03``); True on a positive reply.

    "Elevated mode" is this app's own name for what the packet asks for:
    the controller's read/diagnose mode above its default one. The packet
    itself is the standard's, byte for byte; only the name is ours.
    """
    resp = client.tp.request(bytes([_SID_SESSION, 0x03]), timeout)
    return bool(resp) and resp[0] == _SID_SESSION + 0x40


def probe_presence(client: UdsClient, timeout: float = 0.4) -> bool:
    """The tool ping (``3E 00``); True on a positive reply.

    This is BOTH halves of the presence decision: an engine that answers it
    speaks this transport (so a link may be held on it), and once the link
    is held, sending it often enough is what keeps it alive. No reply means
    no link and no further traffic on it - the caller must not keep asking
    an engine that never answered.
    """
    resp = client.tp.request(bytes([_SID_TESTER_PRESENT, 0x00]), timeout)
    return bool(resp) and resp[0] == _SID_TESTER_PRESENT + 0x40


def find_vin(source, targets, source_addr: int = DEFAULT_TOOL_SA,
             timeout: float = 0.8, log=None) -> Optional[tuple[str, int]]:
    """Scan ``targets`` for a UDS VIN. Returns (vin, target) or None."""
    for target in targets:
        client = UdsClient(source, target, source_addr)
        if log:
            log(f"  UDS: probing 0x{target:02X} for VIN...")
        vin = client.read_vin(timeout)
        if vin:
            return vin, target
    return None


def find_engine_type(source, targets, source_addr: int = DEFAULT_TOOL_SA,
                     timeout: float = 0.5, log=None) -> Optional[tuple[str, int]]:
    """Scan ``targets`` for a UDS engine type (DID 0xF197).

    Returns ``(engine type, target)`` or None. Read-only ``22`` traffic with
    no session change, so a module that refuses it is simply skipped.
    """
    for target in targets:
        client = UdsClient(source, target, source_addr)
        etype = client.read_engine_type(timeout)
        if etype:
            if log:
                log(f"  UDS: engine type from 0x{target:02X}: {etype}")
            return etype, target
    return None


# ---------------------------------------------------------------------------
# Per-module identification block + stored DTCs (the 29-bit counterpart of
# uds_obd.identify/scan, answered as the SAME ModuleResult so one renderer
# draws both).
# ---------------------------------------------------------------------------

def _verdict(reply) -> str:
    """'yes' / NRC text / '?' / '-' for one exchange, as the tooltip shows it."""
    if reply is None:
        return "-"
    if reply.positive:
        return "yes"
    if reply.nrc is not None:
        return nrc_label(reply.nrc)
    return "?"


def identify(source, target: int, source_addr: int = DEFAULT_TOOL_SA,
             probe_timeout: float = 0.35, did_timeout: float = 0.4,
             dtc_timeout: float = 1.5, extended_session: bool = True,
             read_dtcs: bool = True, log=None) -> Optional[ModuleResult]:
    """Ask one 29-bit address to identify itself; None when nothing answers.

    Sequence, exactly what a light-duty UDS scan asks (``uds_obd.identify``):

      * ``3E 00``  the tool ping - nothing below runs when this is silent,
        so a dead address costs one short timeout, not thirteen
      * ``10 03``  the elevated-mode request - what identification usually
        needs (the only state CHANGING request here;
        ``extended_session=False`` keeps the traffic strictly read-only)
      * ``22 <DID>`` for the ISO 14229-1 Annex C identification block
      * ``19 02 FF`` stored DTC records (``read_dtcs=False`` skips this:
        the numbers are manufacturer-assigned, so they are not shown in the
        fault table and asking for them only costs a timeout per module)

    Returns a ``uds_obd.ModuleResult`` - the same object the 11-bit scan
    produces - so the component tooltip and fault table render it through the
    one existing path instead of a second presentation layer.
    """
    client = UdsClient(source, target, source_addr)
    tp = client.tp
    if not tp.request(bytes([_SID_TESTER_PRESENT, 0x00]), probe_timeout):
        return None                              # nothing lives at this address

    item = ModuleResult(request_id=target, response_id=target)
    item.tester_present = "yes"
    item.extended_session = "-"
    if extended_session:
        resp = tp.request(bytes([_SID_SESSION, 0x03]), did_timeout)
        item.extended_session = _verdict(
            parse_reply(resp, _SID_SESSION) if resp else None)

    for did in IDENT_DIDS:
        resp = tp.request(bytes([_SID_READ_DID, (did >> 8) & 0xFF, did & 0xFF]),
                          did_timeout)
        if not resp:
            item.dids[did] = "-"
            continue
        reply = parse_reply(resp, _SID_READ_DID)
        if reply.positive and reply.did == did:
            text = _text(reply.data)
            item.dids[did] = text or "(empty)"
        elif reply.nrc is not None:
            item.dids[did] = nrc_label(reply.nrc)
        elif reply.positive:
            item.dids[did] = "(wrong DID echoed)"
        else:
            item.dids[did] = "(unexpected reply)"

    if read_dtcs:
        records, reply = client.read_dtcs(timeout=dtc_timeout)
        if reply is None:
            item.dtc_note = "no answer"
        elif reply.positive:
            item.dtcs = [(rec.code, rec.status) for rec in records]
            item.dtc_note = "" if records else "no records"
        elif reply.nrc is not None:
            item.dtc_note = nrc_label(reply.nrc)
        else:
            item.dtc_note = "(unexpected reply)"

    if log:
        log("  UDS: 0x%02X answered %d DID(s), %d DTC record(s)"
            % (target, sum(1 for v in item.dids.values() if v != "-"),
               len(item.dtcs)))
    return item


def scan(source, targets, source_addr: int = DEFAULT_TOOL_SA,
         probe_timeout: float = 0.35, did_timeout: float = 0.4,
         dtc_timeout: float = 1.5, extended_session: bool = True,
         read_dtcs: bool = True, log=None) -> list:
    """Identify every address in ``targets`` that answers UDS.

    Returns ``[ModuleResult, ...]`` in address order, one per address that
    answered. Silent and refusing modules are simply absent - a scan never
    raises for a quiet bus, because "no UDS here" is the normal answer on a
    truck whose ECUs only speak J1939.

    Only READ services plus one ``10 03`` session request go out; nothing is
    cleared, written or actuated.
    """
    results = []
    for target in targets:
        item = identify(source, target, source_addr, probe_timeout,
                        did_timeout, dtc_timeout, extended_session,
                        read_dtcs, log)
        if item is not None:
            results.append(item)
    return results
