"""OpenTruck - UDS on the light-duty OBD bus: ISO 14229-1 vocabulary + the
connect-time 11-bit identification scan.

This is the 11-bit ``0x7E0-0x7E7`` scan used after an OBD-II connection.
It is NOT the UDS-on-J1939 VIN reader (``modules/uds_j1939.py``, 29-bit
``0x18DA...``, its own ISO-TP) and NOT the developer discovery sweep
(``uds_sweep.py``, which probes the whole 0x600-0x7FF range and writes a
capture).

Generic OBD (SAE J1979) only ever addresses 0x7DF / 0x7E0-0x7E7 and only
emissions controllers answer, so a light-duty vehicle shows an ECM and maybe a
TCM while the ABS and body modules stay invisible. They are still on the bus and
most of them speak UDS (ISO 14229); this asks each standard physical address who
it is:

  * ``3E 00`` Tester Present      - "are you there" (the standard keep-alive)
  * ``10 03`` Extended session    - the session OEM identification usually needs
  * ``22 F190`` VIN               - standard identification DID
  * ``22 F187`` software/part no
  * ``22 F18C`` serial number
  * ``22 F191`` hardware number
  * ``19 02 FF`` ReadDTCInformation - the module's stored DTC records

DTC records from ``19 02`` are shown as RAW numbers, never as P/C/B/U codes:
the service is standard (ISO 14229) but the numbering inside it belongs to the
manufacturer. A 2013 Ram TCM answers with ~47 records that look nothing like the
OBD codes for the same transmission, and that truck's ECM refuses ``19``
entirely (NRC 0x11) - running either through a generic P-code table would invent
codes that do not exist. Only the status BYTE is decoded, because its bits ARE
standard (ISO 14229-1 Annex D).

The standard's own vocabulary - service/sub-function/NRC tables, the Annex C
identifier block, request building and reply parsing - lives at the top of this
file (sections 1-4) and is used by the scan and the helpers below. It is kept
here on purpose: after the connect-time scan and the per-module helpers in this
file, nothing else in the tree needs it (``uds_j1939.py`` carries the small
subset its VIN request uses), so a third "uds core" module would have been one
caller wearing a library's clothes. If a second consumer ever appears, sections
1-4 lift out unchanged.

The connect-time scan writes nothing, clears nothing and actuates nothing. The
targeted operations are separate functions that a caller has to invoke for ONE
address on purpose - ``clear_dtcs``, ``reset_ecu``, ``write_did``,
``control_dtc_setting``, ``security_seed``/``security_key`` - because "poking
unknown modules" is not acceptable on a customer vehicle and a bus-wide clear
script must not exist.

A negative response is reported as a result, not an error: "NRC 0x12" is how a
module that does not support a sub-function says "I am here", and that is
genuinely useful information.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

# =============================================================================
# 1. Tables - ISO 14229-1:2013 (entries the 2020 edition adds are marked
#    inline; mixed-edition entries are labelled, never guessed)
# =============================================================================

#: Request SID -> service name (ISO 14229-1 Table 2).
SERVICES: Dict[int, str] = {
    0x10: "DiagnosticSessionControl",
    0x11: "ECUReset",
    0x14: "ClearDiagnosticInformation",
    0x19: "ReadDTCInformation",
    0x22: "ReadDataByIdentifier",
    0x23: "ReadMemoryByAddress",
    0x24: "ReadScalingDataByIdentifier",
    0x27: "SecurityAccess",
    0x28: "CommunicationControl",
    0x2A: "ReadDataByPeriodicIdentifier",
    0x2C: "DynamicallyDefineDataIdentifier",
    0x2E: "WriteDataByIdentifier",
    0x2F: "InputOutputControlByIdentifier",
    0x31: "RoutineControl",
    0x34: "RequestDownload",
    0x35: "RequestUpload",
    0x36: "TransferData",
    0x37: "RequestTransferExit",
    0x38: "RequestFileTransfer",      # 2020 edition; not defined in 14229-1:2013
    0x3D: "WriteMemoryByAddress",
    0x3E: "TesterPresent",
    0x83: "AccessTimingParameter",
    0x84: "SecuredDataTransmission",
    0x85: "ControlDTCSetting",
    0x86: "ResponseOnEvent",
    0x87: "LinkControl",
}

#: SIDs whose reply echoes a sub-function byte (so the payload starts at 2).
SUB_FUNCTION_SIDS = frozenset({0x10, 0x11, 0x19, 0x27, 0x28, 0x31, 0x3E, 0x85})

#: SIDs whose reply echoes the 2-byte data identifier (payload starts at 3).
DID_ECHO_SIDS = frozenset({0x22, 0x2E})

#: Sub-function names per service (the ones this tool speaks or reports).
SUB_FUNCTIONS: Dict[int, Dict[int, str]] = {
    0x10: {0x01: "defaultSession", 0x02: "programmingSession",
           0x03: "extendedDiagnosticSession", 0x04: "safetySystemDiagnosticSession"},
    0x11: {0x01: "hardReset", 0x02: "keyOffOnReset", 0x03: "softReset",
           0x04: "enableRapidPowerShutDown", 0x05: "disableRapidPowerShutDown"},
    0x19: {0x01: "reportNumberOfDTCByStatusMask",
           0x02: "reportDTCByStatusMask",
           0x03: "reportDTCSnapshotIdentification",
           0x04: "reportDTCSnapshotRecordByDTCNumber",
           0x06: "reportDTCExtDataRecordByDTCNumber",
           0x0A: "reportSupportedDTC"},
    0x27: {0x01: "requestSeed", 0x02: "sendKey",
           0x03: "requestSeed(level2)", 0x04: "sendKey(level2)"},
    0x28: {0x00: "enableRxAndTx", 0x01: "enableRxAndDisableTx",
           0x02: "disableRxAndEnableTx", 0x03: "disableRxAndTx"},
    0x31: {0x01: "startRoutine", 0x02: "stopRoutine", 0x03: "requestRoutineResults"},
    0x3E: {0x00: "zeroSubFunction"},
    0x85: {0x01: "on", 0x02: "off"},
}

#: NRC -> ISO name (ISO 14229-1 Annex A.1).
NRC: Dict[int, str] = {
    0x10: "generalReject",
    0x11: "serviceNotSupported",
    0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrInvalidFormat",
    0x14: "responseTooLong",
    0x21: "busyRepeatRequest",
    0x22: "conditionsNotCorrect",
    0x24: "requestSequenceError",
    0x25: "noResponseFromSubnetComponent",
    0x26: "failurePreventsExecutionOfRequestedAction",
    0x31: "requestOutOfRange",
    0x33: "securityAccessDenied",
    0x34: "authenticationRequired",   # 2020 edition; 0x34 is ISOSAEReserved in 2013
    0x35: "invalidKey",
    0x36: "exceedNumberOfAttempts",
    0x37: "requiredTimeDelayNotExpired",
    0x70: "uploadDownloadNotAccepted",
    0x71: "transferDataSuspended",
    0x72: "generalProgrammingFailure",
    0x73: "wrongBlockSequenceCounter",
    0x78: "requestCorrectlyReceivedResponsePending",
    0x7E: "subFunctionNotSupportedInActiveSession",
    0x7F: "serviceNotSupportedInActiveSession",
    0x81: "rpmTooHigh",
    0x82: "rpmTooLow",
    0x83: "engineIsRunning",
    0x84: "engineIsNotRunning",
    0x85: "engineRunTimeTooLow",
    0x86: "temperatureTooHigh",
    0x87: "temperatureTooLow",
    0x88: "vehicleSpeedTooHigh",
    0x89: "vehicleSpeedTooLow",
    0x8A: "throttlePedalTooHigh",
    0x8B: "throttlePedalTooLow",
    0x8C: "transmissionRangeNotInNeutral",
    0x8D: "transmissionRangeNotInGear",
    0x8F: "brakeSwitchNotClosed",
    0x90: "shifterLeverNotInPark",
    0x91: "torqueConverterClutchLocked",
    0x92: "voltageTooHigh",
    0x93: "voltageTooLow",
}

#: DTC status byte bits (ISO 14229-1 Annex D.2), bit 0 first.
DTC_STATUS_BITS: Tuple[Tuple[int, str], ...] = (
    (0x01, "testFailed"),
    (0x02, "testFailedThisOperationCycle"),
    (0x04, "pendingDTC"),
    (0x08, "confirmedDTC"),
    (0x10, "testNotCompletedSinceLastClear"),
    (0x20, "testFailedSinceLastClear"),
    (0x40, "testNotCompletedThisOperationCycle"),
    (0x80, "warningIndicatorRequested"),
)


@dataclass(frozen=True)
class DidInfo:
    """One standard Data Identifier (ISO 14229-1 Annex C)."""

    name: str
    length: int = 0          # bytes, 0 = variable


#: Standard DIDs. Only the identification block is claimed: the OEM ranges have
#: no open-standard meaning, so guessing a name for them would invent data.
DID_STANDARD: Dict[int, DidInfo] = {
    0xF186: DidInfo("Active diagnostic session"),
    0xF187: DidInfo("Spare part number"),
    0xF188: DidInfo("ECU software number"),
    0xF189: DidInfo("ECU software version number"),
    0xF18A: DidInfo("System supplier identifier"),
    0xF18B: DidInfo("ECU manufacturing date"),
    0xF18C: DidInfo("ECU serial number"),
    0xF18D: DidInfo("Supported functional units"),
    # 0xF18E is the kit-assembly part number, NOT the VIN: VIN is 0xF190 only.
    0xF18E: DidInfo("Vehicle manufacturer kit assembly part number"),
    0xF190: DidInfo("VIN", 17),
    0xF191: DidInfo("Vehicle manufacturer ECU hardware number"),
    0xF192: DidInfo("System supplier ECU hardware number"),
    0xF193: DidInfo("System supplier ECU hardware version number"),
    0xF194: DidInfo("System supplier ECU software number"),
    0xF195: DidInfo("System supplier ECU software version number"),
    0xF196: DidInfo("Exhaust regulation or type approval number"),
    0xF197: DidInfo("System name or engine type"),
    0xF198: DidInfo("Repair shop code / tester serial number"),
    0xF199: DidInfo("Programming date"),
    0xF19A: DidInfo("Calibration repair shop code / equipment serial number"),
    0xF19B: DidInfo("Calibration date"),
    0xF19C: DidInfo("Calibration equipment software number"),
    0xF19D: DidInfo("ECU installation date"),
    0xF19E: DidInfo("ODX file name"),
    0xF19F: DidInfo("Entity data identifier"),
    0xFF00: DidInfo("UDS version"),
}

#: Standard identification DIDs, in the order the GUI shows them.
IDENT_DIDS: Tuple[Tuple[int, str], ...] = (
    (0xF190, "VIN"),
    (0xF187, "SW / part no"),
    (0xF18C, "Serial no"),
    (0xF191, "HW no"),
)

#: Session sub-functions worth naming in a log line.
SESSION_DEFAULT = 0x01
SESSION_EXTENDED = 0x03


def did_name(did: int) -> str:
    """'VIN (0xF190)' for a known standard DID, else the number + vendor note."""
    info = DID_STANDARD.get(did)
    if info is not None:
        return "%s (0x%04X)" % (info.name, did)
    return "0x%04X (manufacturer-specific)" % did


def nrc_label(code: int) -> str:
    """'NRC 0x31 (requestOutOfRange)' - how a refusal is reported."""
    return "NRC 0x%02X (%s)" % (code, NRC.get(code, "unknown negative response"))


def nrc_name(code: int) -> str:
    """Bare NRC name, for a table cell."""
    return NRC.get(code, "NRC 0x%02X" % code)


def service_name(sid: int) -> str:
    """Service name for a raw SID (both request and positive reply SIDs)."""
    if sid in SERVICES:
        return SERVICES[sid]
    candidate = sid - 0x40
    if 0x40 <= sid <= 0x7E and candidate in SERVICES:
        return SERVICES[candidate] + " (positive reply)"
    return "0x%02X" % sid


def is_reply_sid(sid: int) -> bool:
    """True when ``sid`` is the positive reply form of a known service."""
    return (sid - 0x40) in SERVICES


# =============================================================================
# 2. Request building + reply parsing
# =============================================================================

def build(sid: int, sub_function: Optional[int] = None,
          data: bytes = b"") -> bytes:
    """Assemble one UDS request. No padding, no length byte (ISO-TP's job)."""
    if sid not in SERVICES:
        raise ValueError("unknown UDS service 0x%02X" % sid)
    out = bytes([sid])
    if sub_function is not None:
        if not 0 <= sub_function <= 0xFF:
            raise ValueError("sub-function out of range: %r" % (sub_function,))
        out += bytes([sub_function])
    return out + bytes(data)


@dataclass(frozen=True)
class Reply:
    """One parsed UDS reply: positive payload, or a negative response code."""

    request_sid: int
    raw: bytes
    positive: bool
    sub_function: Optional[int] = None
    data: bytes = b""
    nrc: Optional[int] = None
    did: Optional[int] = None

    @property
    def service(self) -> str:
        return service_name(self.request_sid)

    @property
    def nrc_label(self) -> str:
        return nrc_label(self.nrc) if self.nrc is not None else ""

    @property
    def is_pending(self) -> bool:
        """True for ``7F xx 78``: the module is alive and needs more time."""
        return self.nrc == 0x78

    def __bool__(self) -> bool:
        return self.positive


def parse_reply(payload: bytes, request_sid: int) -> Reply:
    """Parse a reply for ``request_sid`` (negative, positive, or pending).

    Anything that is neither is reported as ``positive=False, nrc=None``: an
    unexpected answer must not be read as if it were data.
    """
    if not payload:
        return Reply(request_sid, payload, False)
    if payload[0] == 0x7F:
        nrc = payload[2] if len(payload) >= 3 else None
        return Reply(request_sid, bytes(payload), False, nrc=nrc)
    if payload[0] != request_sid + 0x40:
        return Reply(request_sid, bytes(payload), False)
    if request_sid in DID_ECHO_SIDS:
        # 62 <did hi> <did lo> <data> - the echo is the identifier we asked for.
        did = (payload[1] << 8) | payload[2] if len(payload) >= 3 else None
        return Reply(request_sid, bytes(payload), True,
                     data=bytes(payload[3:]), did=did)
    has_sf = request_sid in SUB_FUNCTION_SIDS and len(payload) >= 2
    # The reply echoes the sub-function with bit 7 cleared: bit 7 is the
    # "suppress positive response" flag in the REQUEST, never in the reply.
    sf = payload[1] & 0x7F if has_sf else None
    body = bytes(payload[2:]) if has_sf else bytes(payload[1:])
    return Reply(request_sid, bytes(payload), True, sub_function=sf, data=body)


def select_reply(replies: Tuple[Tuple[int, bytes], ...] | List[Tuple[int, bytes]],
                 request_sid: int) -> Optional[Tuple[int, Reply]]:
    """Pick the useful reply out of one exchange batch.

    Preference order: a positive reply, then a real NRC, then ``0x78``
    (response pending). A slow module answers ``7F xx 78`` first and only then
    sends the payload, so the first line is not necessarily the answer.
    """
    parsed: List[Tuple[int, Reply]] = [
        (ecu, parse_reply(p, request_sid)) for ecu, p in replies if p
    ]
    for ecu, reply in parsed:
        if reply.positive:
            return ecu, reply
    for ecu, reply in parsed:
        if reply.nrc is not None and reply.nrc != 0x78:
            return ecu, reply
    for ecu, reply in parsed:
        if reply.nrc == 0x78:
            return ecu, reply
    return parsed[0] if parsed else None


# =============================================================================
# 3. DTC records
# =============================================================================

@dataclass(frozen=True)
class DtcRecord:
    """One stored DTC: 3-byte number + status byte.

    The NUMBER stays raw. ``19 02`` is a standard service, but the numbering
    inside it belongs to the manufacturer: a 2013 Ram TCM answers with ~47
    records that have nothing to do with the OBD P-codes for the same
    transmission. Only the status BITS (which are standard) are decoded.
    """

    code: int
    status: int

    @property
    def hex(self) -> str:
        return "%06X" % self.code

    @property
    def status_names(self) -> Tuple[str, ...]:
        return tuple(name for mask, name in DTC_STATUS_BITS if self.status & mask)

    @property
    def status_text(self) -> str:
        return ", ".join(self.status_names) or "no status bits set"

    @property
    def is_confirmed(self) -> bool:
        return bool(self.status & 0x08)

    @property
    def is_pending(self) -> bool:
        return bool(self.status & 0x04)

    @property
    def test_failed(self) -> bool:
        return bool(self.status & 0x01)


def parse_dtc_records(payload: bytes) -> List[DtcRecord]:
    """Parse a ``59 02`` body: availability mask, then 4-byte records."""
    if not payload:
        return []
    body = payload[1:]                    # drop the availability mask
    out: List[DtcRecord] = []
    for i in range(0, len(body) - 3, 4):
        chunk = body[i:i + 4]
        if chunk == b"\x00\x00\x00\x00":   # padding, not a record
            continue
        out.append(DtcRecord(int.from_bytes(chunk[:3], "big"), chunk[3]))
    return out


# =============================================================================
# 4. Transport: one addressed conversation on a link somebody else owns
# =============================================================================

class UdsChannel:
    """One UDS conversation with a single ECU address.

    ``owner`` is whatever the OBD layer already hands out:

    * an ``ElmObdSession`` (has ``.link``): the ELM frames for us, so we only
      set the header with ``AT SH`` and call ``send_receive``
    * an ``OBD2Session`` (raw RP1210): we build the ISO-TP single frame and
      drain with ``_poll``, which already reassembles multi-frame replies and
      answers flow control

    Requests are capped at 7 bytes (ISO-TP single frame). Every request the
    tool sends fits; anything longer is refused instead of being silently
    truncated by the transport.
    """

    MAX_REQUEST = 7

    def __init__(self, owner, address: int, response: Optional[int] = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self._owner = owner
        self.address = address & 0xFFF
        self.response = None if response is None else (response & 0x1FFF)
        self._log = log

    @property
    def link(self):
        """The ELM327 link when the parent is a serial session, else None."""
        return getattr(self._owner, "link", None)

    def exchange(self, payload: bytes, timeout: float = 1.0
                 ) -> List[Tuple[int, bytes]]:
        """Send one request; return every reply as ``[(ecu, payload), ...]``."""
        payload = bytes(payload)
        if not payload:
            raise ValueError("empty UDS request")
        if len(payload) > self.MAX_REQUEST:
            raise ValueError(
                "request is %d bytes; a single ISO-TP frame carries at most %d"
                % (len(payload), self.MAX_REQUEST))
        link = self.link
        if link is not None:
            link.cmd("AT SH %03X" % self.address, timeout=0.5)
            replies = link.send_receive(payload, timeout=timeout)
        else:
            self._owner._tx(self.address, bytes([len(payload)]) + payload)
            replies = self._owner._poll(timeout)
        replies = list(replies or [])
        if self._log is not None and replies:
            self._log("UDS 0x%03X %s -> %s" % (
                self.address, payload.hex().upper(),
                ", ".join("0x%03X:%s" % (ecu, p.hex().upper())
                          for ecu, p in replies)))
        return replies

    def ask(self, payload: bytes, timeout: float = 1.0,
            pending_max: int = 2) -> Optional[Reply]:
        """Send one request and return the useful reply, or None for silence.

        NRC 0x78 (responsePending) means the module is still computing and
        will send the real answer afterwards - reporting it as a refusal
        lost slow answers. On a raw-CAN session we keep LISTENING for that
        answer, never re-transmitting (a repeated request would re-execute
        a non-idempotent service like a clear or a reset). An ELM session has
        no receive-only primitive, so there the single generous wait stands
        and this loop is a no-op.
        """
        picked = select_reply(self.exchange(payload, timeout), payload[0])
        reply = picked[1] if picked is not None else None
        if reply is None or not reply.is_pending or self.link is not None:
            return reply
        poll = getattr(self._owner, "_poll", None)
        if poll is None:
            return reply
        for _ in range(max(0, pending_max)):
            # Receive-only window: the final answer follows the 0x78.
            picked = select_reply(poll(timeout) or [], payload[0])
            if picked is None:
                break
            reply = picked[1]
            if not reply.is_pending:
                break
        return reply

    def close(self) -> None:
        """Hand the link back in OBD addressing (functional 0x7DF)."""
        link = self.link
        if link is None:
            return
        try:
            link.cmd("AT SH 7DF", timeout=0.5)
        except Exception:                     # noqa: BLE001 - teardown only
            pass

    def __enter__(self) -> "UdsChannel":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def channel(session, address: int, log=None) -> UdsChannel:
    """A UDS conversation with ``address`` over an existing OBD session.

    ``session`` is the object the connect path already built: an
    ``ElmObdSession`` (serial, ``.link`` present) or a raw ``OBD2Session``
    (RP1210, ``_tx``/``_poll``). No port is opened here.
    """
    return UdsChannel(session, address, log=log)


def _ask(session, address: int, payload: bytes,
         timeout: float) -> Optional[Reply]:
    """One request to one address, header restored on the way out."""
    log = getattr(session, "_uds_log", None)
    with channel(session, address, log=log) as ch:
        return ch.ask(payload, timeout)


# =============================================================================
# 5. Presentation (no transport involved)
# =============================================================================

def describe_reply(reply: Optional[Reply]) -> str:
    """One line for a log/notice: what was asked and what came back."""
    if reply is None:
        return "no answer"
    if reply.positive:
        return "%s ok%s" % (reply.service,
                            (" (%d bytes)" % len(reply.data)) if reply.data else "")
    if reply.nrc is not None:
        return "%s refused: %s" % (reply.service, reply.nrc_label)
    return "%s unexpected reply %s" % (reply.service, reply.raw.hex().upper())


def dtc_table(records: List[DtcRecord]) -> List[Tuple[str, str]]:
    """``[(code, status text), ...]`` ready for a table cell."""
    return [(rec.hex, rec.status_text) for rec in records]


# =============================================================================
# 6. Connect-time identification (read-only)
# =============================================================================

@dataclass
class ModuleResult:
    """What one physical address said about itself."""

    request_id: int
    response_id: Optional[int] = None
    tester_present: str = ""
    extended_session: str = ""
    dids: dict = field(default_factory=dict)     # DID -> value text or NRC text
    dtcs: list = field(default_factory=list)     # [(dtc_int, status_byte), ...]
    dtc_note: str = ""                           # NRC / "no records" when empty

    @property
    def label(self) -> str:
        return f"0x{self.request_id:03X}"

    @property
    def reply_label(self) -> str:
        return f"0x{self.response_id:03X}" if self.response_id else "-"

    @property
    def records(self) -> List[DtcRecord]:
        """The stored records again, as status-decoding objects."""
        return [DtcRecord(code, status) for code, status in self.dtcs]


def _text(raw: bytes) -> str:
    """ASCII identifier bytes -> readable text (separators become spaces)."""
    out = "".join(chr(b) if 0x20 <= b < 0x7F else " " for b in raw)
    return " ".join(out.split())


def _verdict(payload: bytes, request_sid: int) -> str:
    """'yes' / NRC text / '?' for a raw reply, used by the identity tooltip."""
    return _verdict_reply(parse_reply(payload, request_sid), request_sid)


def _verdict_reply(reply: Optional[Reply], request_sid: int) -> str:
    if reply is None:
        return "-"
    if reply.positive:
        return "yes"
    if reply.nrc is not None:
        return nrc_label(reply.nrc)
    return "?"


def identify(session, address: int, probe_timeout: float = 0.35,
             did_timeout: float = 0.8) -> Optional["ModuleResult"]:
    """Ask one address to identify itself; None when nothing answers at all.

    Only what a module volunteers is requested: presence, session, the four
    standard identification DIDs and the stored DTC list. Nothing is written.
    """
    ch = channel(session, address)
    try:
        replies = ch.exchange(build(0x3E, 0x00), probe_timeout)
        if not replies:
            return None                        # nothing lives at this address

        ecu, payload = replies[0]
        item = ModuleResult(request_id=address, response_id=ecu)
        item.tester_present = _verdict(payload, 0x3E)
        item.extended_session = _verdict_reply(
            ch.ask(build(0x10, SESSION_EXTENDED), did_timeout), 0x10)

        for did, _name in IDENT_DIDS:
            reply = ch.ask(build(0x22, did >> 8, bytes([did & 0xFF])), did_timeout)
            if reply is None:
                item.dids[did] = "-"
            elif reply.positive:
                item.dids[did] = _text(reply.data) or "(empty)"
            elif reply.nrc is not None:
                item.dids[did] = nrc_label(reply.nrc)
            else:
                item.dids[did] = "(unexpected reply)"

        # Stored DTC records. Generous timeout: a busy module answers with
        # 0x78 (response pending) and then a multi-frame list - the Ram TCM
        # sends 191 bytes, about 33 frames.
        reply = ch.ask(build(0x19, 0x02, b"\xFF"), max(did_timeout, 1.5))
        if reply is None:
            item.dtc_note = "no answer"
        elif reply.positive:
            item.dtcs = [(rec.code, rec.status)
                         for rec in parse_dtc_records(reply.data)]
            item.dtc_note = "" if item.dtcs else "no records"
        elif reply.nrc is not None:
            item.dtc_note = nrc_label(reply.nrc)
        else:
            item.dtc_note = "(unexpected reply)"
        return item
    finally:
        ch.close()


def scan(session, addresses: Optional[range] = None,
         probe_timeout: float = 0.35,
         did_timeout: float = 0.8) -> List[ModuleResult]:
    """Ask each standard diagnostic address to identify itself.

    Returns one entry per address that answered anything at all, in address
    order. Never raises for a silent or refusing module; the transport is reset
    (ELM header back to 0x7DF) before returning.
    """
    if addresses is None:
        addresses = SCAN_ADDRESSES
    results: List[ModuleResult] = []
    try:
        for address in addresses:
            item = identify(session, address, probe_timeout, did_timeout)
            if item is not None:
                results.append(item)
    finally:
        # Never leave the adapter pointed at a physical address: the connect
        # path keeps polling OBD functionals after this returns.
        link = getattr(session, "link", None)
        if link is not None:
            try:
                link.cmd("AT SH 7DF", timeout=0.5)
            except Exception:                  # noqa: BLE001 - teardown only
                pass
    return results


#: The eight standard diagnostic request addresses.
SCAN_ADDRESSES = range(0x7E0, 0x7E8)


# =============================================================================
# 7. Single-module reads (same wire, callable from the panel)
# =============================================================================

def read_did(session, address: int, did: int,
             timeout: float = 0.8) -> Tuple[Optional[bytes], Optional[Reply]]:
    """``22 <did>`` from one address: ``(data, reply)``, data None on refusal."""
    reply = _ask(session, address, build(0x22, did >> 8, bytes([did & 0xFF])),
                 timeout)
    if reply is None or not reply.positive:
        return None, reply
    return reply.data, reply


def read_vin(session, address: int,
             timeout: float = 0.8) -> Tuple[Optional[str], Optional[Reply]]:
    """DID ``F190`` from one address as 17 readable characters."""
    data, reply = read_did(session, address, 0xF190, timeout)
    if not data:
        return None, reply
    text = _text(data)
    return (text[:17] if len(text) >= 17 else None), reply


def read_identification(session, address: int,
                        timeout: float = 0.8
                        ) -> Dict[int, Tuple[Optional[bytes], Optional[Reply]]]:
    """All standard identification DIDs from one address, as did -> (data, reply)."""
    out: Dict[int, Tuple[Optional[bytes], Optional[Reply]]] = {}
    ch = channel(session, address)
    try:
        for did, _name in IDENT_DIDS:
            reply = ch.ask(build(0x22, did >> 8, bytes([did & 0xFF])), timeout)
            out[did] = ((reply.data, reply)
                        if reply is not None and reply.positive else (None, reply))
    finally:
        ch.close()
    return out


def read_dtcs(session, address: int, mask: int = 0xFF,
              timeout: float = 1.5) -> Tuple[List[DtcRecord], Optional[Reply]]:
    """Stored DTCs from one address, with the status bits decoded.

    The numbers stay raw (see the module docstring); ``DtcRecord.status_names``
    is what can be trusted across brands.
    """
    reply = _ask(session, address, build(0x19, 0x02, bytes([mask & 0xFF])),
                 timeout)
    if reply is None or not reply.positive:
        return [], reply
    return parse_dtc_records(reply.data), reply


def tester_present(session, address: int,
                   timeout: float = 0.35) -> Optional[Reply]:
    """``3E 00`` to one address - also how to check a module is still awake."""
    return _ask(session, address, build(0x3E, 0x00), timeout)


def start_session(session, address: int, session_type: int = SESSION_EXTENDED,
                  timeout: float = 0.8) -> Optional[Reply]:
    """``10 <type>`` to one address; ``SESSION_DEFAULT`` (0x01) goes back."""
    return _ask(session, address, build(0x10, session_type), timeout)


# =============================================================================
# 8. Targeted changes - one address, one request, on purpose
# =============================================================================

def clear_dtcs(session, address: int, group: int = 0xFFFFFF,
               timeout: float = 1.5) -> Optional[Reply]:
    """``14 <group>`` for ONE module. Never called by the scan path.

    Almost every module wants security access first; that refusal
    (NRC 0x33 securityAccessDenied) is a normal answer, not a tool failure.
    ``security_seed``/``security_key`` below are the explicit steps in front of
    it, with the OEM key algorithm supplied by the caller because OpenTruck
    does not ship one.
    """
    if not 0 <= group <= 0xFFFFFF:
        raise ValueError("groupOfDTC must fit 3 bytes, got %r" % (group,))
    return _ask(session, address, build(0x14, None, group.to_bytes(3, "big")),
                timeout)


def reset_ecu(session, address: int, mode: int = 0x03,
              timeout: float = 1.5) -> Optional[Reply]:
    """``11 <mode>`` for ONE module - 03 is a soft reset (ISO 14229-1 Table 12)."""
    return _ask(session, address, build(0x11, mode), timeout)


def control_dtc_setting(session, address: int, on: bool = True,
                        timeout: float = 1.5) -> Optional[Reply]:
    """``85 01|02`` for ONE module - resume or suspend DTC recording."""
    return _ask(session, address, build(0x85, 0x01 if on else 0x02), timeout)


def security_seed(session, address: int, level: int = 1,
                  timeout: float = 1.0) -> Tuple[Optional[bytes], Optional[Reply]]:
    """``27 <2n-1>`` - the seed for ``level``; an all-zero seed means unlocked.

    The seed is RETURNED, not solved: no OEM key algorithm ships, and inventing
    one would be guessing at somebody else's security scheme.
    """
    reply = _ask(session, address, build(0x27, 2 * level - 1), timeout)
    if reply is None or not reply.positive:
        return None, reply
    return reply.data, reply


def security_key(session, address: int, level: int, key: bytes,
                 timeout: float = 1.0) -> Optional[Reply]:
    """``27 <2n> <key>`` - send a key the caller computed."""
    return _ask(session, address, build(0x27, 2 * level, bytes(key)), timeout)


def write_did(session, address: int, did: int, data: bytes,
              timeout: float = 1.0) -> Optional[Reply]:
    """``2E <did> <data>`` for ONE module; raises for a payload > 1 frame."""
    body = bytes([did >> 8, did & 0xFF]) + bytes(data)
    if len(body) + 1 > UdsChannel.MAX_REQUEST:
        raise ValueError(
            "2E payload for 0x%04X is %d bytes; a single frame carries %d"
            % (did, len(body), UdsChannel.MAX_REQUEST))
    return _ask(session, address, build(0x2E, None, body), timeout)


def routine_results(session, address: int, rid: int, data: bytes = b"",
                    timeout: float = 1.5) -> Optional[Reply]:
    """``31 03 <rid> [data]`` - ask ONE module for the RESULTS of a routine.

    Deliberately the only RoutineControl callable shipped: sub-function 03
    (requestRoutineResults) REPORTS a result, it does not start or stop
    anything. ``31 01``/``31 02`` (start/stopRoutine) would command the ECU
    to actuate - a DPF burn, an EGR valve cycle, whatever the RID maps to -
    and routine identifiers are manufacturer-specific, so they are not
    exposed at all. The caller supplies the RID because OpenTruck does not
    guess one; an unknown RID comes back as NRC 0x31 (requestOutOfRange),
    which is a normal answer, not a tool failure.
    """
    if not 0 <= rid <= 0xFFFF:
        raise ValueError("routineIdentifier must fit 2 bytes, got %r" % (rid,))
    body = bytes([rid >> 8, rid & 0xFF]) + bytes(data)
    # SID + sub-function + body must fit one ISO-TP single frame.
    if len(body) + 2 > UdsChannel.MAX_REQUEST:
        raise ValueError(
            "31 03 payload for RID 0x%04X is %d bytes; a single frame "
            "carries %d" % (rid, len(body), UdsChannel.MAX_REQUEST - 2))
    return _ask(session, address, build(0x31, 0x03, body), timeout)
