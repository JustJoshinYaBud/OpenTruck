"""OpenTruck - J1939 protocol regression (run: python check_j1939.py).

Re-verifies the J1939 protocol work (arbid/PGN round-trip with EDP,
NAME encode/decode, address claim, ACK decode, BAM reassembly, directed
RTS/CTS/EOMA transfer, abort, DM1 parse) against the current code. The J1939
core has not been edited since that work; this is the guard that proves it.

The harness builds real J1939-21 frames: TP.CM carries size/packets/pgn in
data[1:8], DT frames carry [seq]+payload, and an abort is a full 8-byte frame.
"""


"""J1939 regression: re-verify the protocol work against the
current code (post all OBD/ELM changes)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from modules import j1939 as J
from modules.j1939 import Frame, TransportProtocol, decode_ack

ok = []
def check(name, cond):
    ok.append((name, bool(cond)))

# 1. arbid <-> PGN round-trip
f = Frame.from_arbid(0x18FECA00, b"\x01\x02")
check("PDU2 pgn", f.pgn == 0xFECA and f.source == 0x00)
check("PDU2 roundtrip", f.to_arbid() == 0x18FECA00)
f = Frame.from_arbid(0x18EF0010, b"")          # PDU1: PF=EF, PS=dest 0x00, SA=0x10
check("PDU1 pgn/dest", f.pgn == 0xEF00 and f.destination == 0x00)
f = Frame.from_arbid(0x19FECA01, b"")          # EDP bit set
check("EDP carried", f.pgn == 0x1FECA and f.to_arbid() == 0x19FECA01)

# 2. NAME encode/decode round-trip
n = J.decode_name(bytes([0x01, 0x00, 0x90, 0x0F, 0x00, 0x00, 0x00, 0x00]))
enc = J.encode_name(n.identity, n.manufacturer, n.ecu_instance,
                    n.function_instance, n.function, n.vehicle_system,
                    n.industry_group, n.arbitrary_addr_capable)
check("NAME roundtrip", bytes(enc) == bytes([0x01, 0x00, 0x90, 0x0F, 0, 0, 0, 0]))
check("NAME function label", J.function_name(n.function) is not None)

# 3. Address claim build
claim = J.build_address_claim(0xF9, J.encode_name(0x0F9001), 0xFF)
check("claim is PGN 0xEE00 global", J.pgn_from_id(claim.to_arbid()) == 0xEE00)

# 4. ACK decode
check("ACK positive", decode_ack(b"\x00\x01\xF9\x00\xFF\xD3\xFE\x00")["control"] == 0)
check("ACK pending", decode_ack(b"\x01\x01\xF9\x00\xFF\xD3\xFE\x00")["control"] == 1)
check("ACK denied", decode_ack(b"\x02\x01\xF9\x00\xFF\xD3\xFE\x00")["control"] == 2)

sent = bytes(range(0x11, 0x11 + 12))           # 12-byte payload
PGN_UNDER_TEST = 0xFECA

# 5. BAM reassembly (broadcast): TP.CM BAM + 2 DT frames
bam = Frame.from_arbid(0x1CECFF00,
                       bytes([0x20, 12, 0, 2, 0xFF]) + PGN_UNDER_TEST.to_bytes(3, "little"), 0)
dt1 = Frame.from_arbid(0x1CEBFF00, bytes([1]) + sent[:7], 0)
dt2 = Frame.from_arbid(0x1CEBFF00, bytes([2]) + sent[7:12] + b"\xFF", 0)
tp = TransportProtocol()
r1 = tp.feed(bam)
r2 = tp.feed(dt1)
r3 = tp.feed(dt2)
check("BAM announce -> None", r1 is None and r2 is None)
check("BAM reassembled", r3 == (PGN_UNDER_TEST, sent))

# 6. Directed RTS -> CTS -> DT -> EOMA
tx = []
tp2 = TransportProtocol(source_address=0xF9, send=lambda fr: tx.append(fr))
rts = Frame.from_arbid(0x18ECF910,                       # to us (0xF9) from 0x10
                       bytes([0x10, 12, 0, 2, 0xFF]) + PGN_UNDER_TEST.to_bytes(3, "little"), 0)
r = tp2.feed(rts)
cts = tx[0]
check("RTS -> CTS sent", r is None and len(tx) == 1
      and cts.data[:3] == bytes([0x11, 0x02, 0x01])
      and cts.destination == 0x10 and cts.source == 0xF9)
d1 = Frame.from_arbid(0x18EB0010, bytes([1]) + sent[:7], 0)
d2 = Frame.from_arbid(0x18EB0010, bytes([2]) + sent[7:12] + b"\xFF", 0)
check("DT1 -> None", tp2.feed(d1) is None)
r2 = tp2.feed(d2)
check("RTS/CTS reassembled", r2 == (PGN_UNDER_TEST, sent))
check("EOMA sent to sender", len(tx) == 2 and tx[1].destination == 0x10
      and tx[1].data[0] == 0x13)

# 7. Abort drops the session (abort is a full 8-byte TP.CM frame)
tp2.feed(rts)
tp2.feed(Frame.from_arbid(0x18ECF910,
        bytes([0xFF, 0xFF, 0xFF, 0xFF, 0xFF]) + PGN_UNDER_TEST.to_bytes(3, "little"), 0))
check("abort clears session", tp2.feed(d1) is None)

# 8. DM1 payload parse -> SPN 110 FMI 0
lamps, dtcs = J.parse_dm_payload(b"\x00\x00\x6E\x00\x00\x00")
check("DM1 SPN110/FMI0", any(d.spn == 110 and d.fmi == 0 for d in dtcs))

# 9. VI (PGN 65260) validation: only a real 17-char VIN is accepted.
# Field failure behind this guard: a Kenworth whose VI was never
# programmed answered the VIN request with a 6-digit fleet unit number
# ("265008") and the app displayed it as the VIN. J1939-71 defines the
# VI field as 17 characters; anything else is a unit number/serial, not
# a VIN, and must never overwrite a real VIN either.
import reader as R
sess = R.Session(None)
def _vi(txt):
    sess._store_ident(0x21, 0xFEEC, txt.encode("ascii") + b"*\xff\xff\xff")
_vi("265008")                      # fleet unit number: rejected
check("VI unit number rejected", sess.vin == "")
_vi("0" * 17)                       # "not programmed" dummy: rejected
check("VI all-zeros rejected", sess.vin == "")
_vi("1NK")                          # 3 chars of a VIN: rejected
check("VI fragment rejected", sess.vin == "")
_vi("2NKNH4HX98M123456")            # real-shaped VIN: accepted
check("VI real VIN accepted", sess.vin == "2NKNH4HX98M123456")
_vi("265008")                      # junk must not overwrite the real VIN
check("VI junk cannot overwrite", sess.vin == "2NKNH4HX98M123456")

# 9b. 13-char identifiers are machine PINs (AEM / ISO 10261): stored as the
# PIN, never the VIN, and junk still cannot overwrite either.
def _pin(txt):
    sess._store_ident(0x21, 0xFEEC, txt.encode("ascii") + b"*\xff\xff\xff")
_pin("1DW644XZKLM12")               # 13-char machine PIN
check("13-char stored as PIN", sess.pin == "1DW644XZKLM12")
check("13-char never a VIN", sess.vin == "2NKNH4HX98M123456")
check("ident label is PIN", sess.vehicle_ident() == ("PIN", "1DW644XZKLM12"))
_pin("265008")                      # unit number: rejected from both fields
check("unit number rejected (PIN)", sess.pin == "1DW644XZKLM12")

# 9c. A 17-char identifier is a PIN on an ag/construction bus (NAME industry
# group 2/3) and a VIN everywhere else.
_mach = R.Session(None)
_mach.handle(J.build_address_claim(
    0x00, J.encode_name(1, manufacturer=49, function=0, industry_group=3)))
check("industry-group consensus", _mach.industry_group() == 3)
_mach._store_ident(0x00, 0xFEEC, b"1FF644XZKLM123456*" + bytes([0xFF, 0xFF, 0xFF]))
check("17-char on machine bus = PIN",
      _mach.vehicle_ident() == ("PIN", "1FF644XZKLM123456"))
_truck = R.Session(None)
_truck.handle(J.build_address_claim(
    0x00, J.encode_name(1, manufacturer=49, function=0, industry_group=1)))
_truck._store_ident(0x00, 0xFEEC, b"2NKNH4HX98M123456*" + bytes([0xFF, 0xFF, 0xFF]))
check("17-char on truck bus = VIN",
      _truck.vehicle_ident() == ("VIN", "2NKNH4HX98M123456"))
check("no ident -> None", R.Session(None).vehicle_ident() is None)

# 9c.1 THE PIN TABLES MUST BE ASKED ABOUT THE HELD IDENTIFIER. A 13-character
# machine PIN lives in session.pin and never in the VIN slot (9b), so a decode
# path that only reads session.vin would silently never identify a machine -
# a Deere capture is exactly such a PIN. The identity cascade
# therefore hands the tables "pin or vin", in the panel and in the PDF report.
_held = R.Session(None)
_held._store_ident(0x00, 0xFEEC, b"1DW744KXTED66*" + bytes([0xFF] * 4))
check("13-char capture is the held PIN",
      _held.vehicle_ident() == ("PIN", "1DW744KXTED66"))
from lookup.pin import machine_ident as _machine_ident   # noqa: E402
_held_ident = _machine_ident(_held.pin or _held.vin) or {}
check("held 13-char PIN decodes its model",
      _held_ident.get("model") == "744K")
check("held 13-char PIN decodes its engine",
      _held_ident.get("engine") == "John Deere PowerTech PSX 6090")
check("held 13-char PIN decodes its size",
      (_held_ident.get("displacement"), _held_ident.get("cylinders")) == (9.0, 6))
_app_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "app.py"), encoding="utf-8").read()
check("the identity path decodes session.pin too",
      "ident_value = self.session.pin or vin" in _app_src
      and "machine_ident(ident_value)" in _app_src)
# A machine that names its own model but carries no identifier still gets its
# engine from the name index: that decode is keyed on the machine's own words,
# so it is shown instead of the raw CI string (owner decode-first rule).
check("a self-named model still decodes its engine",
      "bus_model_decoded" in _app_src)

# 9c.2 The identifier's registry is decisive when it is unambiguous. A
# world manufacturer code that is NOT an on-highway WMI cannot begin a VIN, so
# a machine from a maker whose customers rarely claim (a lone controller, or a
# bus whose claims are all engine-domain) is still labelled PIN. Only the
# WMC-only direction decides: machine makers share three-character strings with
# on-highway ones (1DW = Deere Dubuque + Stoughton Trailers), so a WMI hit or a
# collision must fall through to the NAME vote.
_wmc_only = R.Session(None)
_wmc_only._store_ident(0x00, 0xFEEC, b"1FF644XZKLM123456*" + bytes([0xFF, 0xFF, 0xFF]))
check("WMC-only code with no claims -> PIN",
      _wmc_only.vehicle_ident() == ("PIN", "1FF644XZKLM123456"))
_wmi_only = R.Session(None)
_wmi_only._store_ident(0x00, 0xFEEC, b"1NKNH4HX98M123456*" + bytes([0xFF, 0xFF, 0xFF]))
check("WMI-only code with no claims -> VIN",
      _wmi_only.vehicle_ident() == ("VIN", "1NKNH4HX98M123456"))
_collide = R.Session(None)
_collide._store_ident(0x00, 0xFEEC, b"1DW644XZKLM123456*" + bytes([0xFF, 0xFF, 0xFF]))
check("colliding code (1DW) is not decisive -> VIN without votes",
      _collide.vehicle_ident() == ("VIN", "1DW644XZKLM123456"))

# 9d. The manufacturer-code vote decides the 17-char label. Wire-proven
# on a Deere 5055E (TractorHacking corpus): all 5 ECUs claim John Deere 33
# while the industry group is 8, an UNDEFINED value - IG alone can never
# identify that machine. Trucks are a federation of makers, so a lone
# machine-brand engine must not flip a truck bus.
from lookup.oem import machine_mfr_codes
_mcodes = machine_mfr_codes()
check("machine codes include Deere/CAT/CNH/AGCO",
      {33, 8, 94, 102} <= _mcodes)
check("truck makers are not machine codes",
      not ({45, 25, 42, 10, 60, 37} & _mcodes))
check("Volvo split: 60/61 trucks, 1061 CE",
      60 not in _mcodes and 61 not in _mcodes and 1061 in _mcodes)
_deere = R.Session(None)
for _sa, _fn in ((0x00, 0), (0x03, 3), (0x06, 14), (0x17, 19), (0x47, 52)):
    # the 5055E's five ECUs: engine/transmission/cruise/cluster/chassis,
    # all claiming John Deere (33) at the undefined industry group 8
    _deere.handle(J.build_address_claim(
        _sa, J.encode_name(1, manufacturer=33, function=_fn, industry_group=8)))
check("5055E claims consensus is Deere",
      _deere.manufacturer_consensus() == 33)
_deere._store_ident(0x00, 0xFEEC, b"1DW644XZKLM123456*" + bytes([0xFF, 0xFF, 0xFF]))
check("5055E-style: Deere vehicle-systems ECUs + IG 8 -> PIN",
      _deere.vehicle_ident() == ("PIN", "1DW644XZKLM123456"))
_cattruck = R.Session(None)
for _sa, _fn in ((0x00, 0), (0x01, 0), (0x0F, 12)):
    # the CAT C13-powered Oshkosh airport-equipment vehicle (ctrpl
    # captures; a VIN vehicle, identified on the vehicle itself): engine ECMs plus
    # the fn-12 engine retarder, all claiming CAT 8 at IG 4 - engine-domain
    # claims follow the ENGINE maker and must NOT make it a machine
    _cattruck.handle(J.build_address_claim(
        _sa, J.encode_name(1, manufacturer=8, function=_fn, industry_group=4)))
_cattruck._store_ident(0x00, 0xFEEC, b"2NKNH4HX98M123456*" + bytes([0xFF, 0xFF, 0xFF]))
check("CAT C13 Oshkosh airport vehicle stays VIN",
      _cattruck.vehicle_ident() == ("VIN", "2NKNH4HX98M123456"))
_lone = R.Session(None)
_lone.handle(J.build_address_claim(
    0x03, J.encode_name(1, manufacturer=7, function=3)))   # one Case transmission
_lone._store_ident(0x03, 0xFEEC, b"2NKNH4HX98M123456*\xff\xff\xff")
check("a lone vehicle-systems claim cannot decide",
      _lone.vehicle_ident() == ("VIN", "2NKNH4HX98M123456"))
# Fendt + ISOBUS (MF4 corpus): 3 AGCO + 3 Kverneland implement ECUs.
# Kverneland 89 is NOT a machine-maker code; the old majority rule let the
# implements outvote the tractor. Counting machine claims fixes it.
_fendt = R.Session(None)
for _sa, _mfr, _fn in ((0x20, 102, 54), (0x21, 102, 130), (0x22, 102, 29),
                       (0x30, 89, 29), (0x31, 89, 128), (0x32, 89, 134)):
    _fendt.handle(J.build_address_claim(
        _sa, J.encode_name(1, manufacturer=_mfr, function=_fn, industry_group=8)))
check("Fendt + ISOBUS implements -> machine",
      _fendt.is_machine_bus() is True)
# The Oshkosh CAT truck has exactly ONE CAT vehicle-systems controller; one
# machine-maker claim must not flip a vehicle that CARRIES AN IDENTIFIER.
# (1DW is the collision code - known to both registries - so the vote has to
# decide, exactly like the real truck.)
_os = R.Session(None)
for _sa, _fn in ((0x00, 0), (0x01, 0), (0x0F, 12), (0x21, 22)):
    _os.handle(J.build_address_claim(
        _sa, J.encode_name(1, manufacturer=8, function=_fn, industry_group=4)))
_os._store_ident(0x00, 0xFEEC, b"1DW644XZKLM123456*" + bytes([0xFF] * 3))
check("single CAT body controller stays VIN", _os.is_machine_bus() is False)
# With NO identifier at all there is no VIN to mislabel: the placeholder follows
# the bus's own evidence, so a blank-PIN machine (a Deere loader: an
# engine claiming 33 and one body controller claiming an unregistered code)
# reads "PIN: -" and runs the machine cascade instead of showing the engine's
# name as if it were the machine (owner 2026-11-30).
_noident = R.Session(None)
for _sa, _fn, _mfr in ((0x00, 0, 33), (0x2B, 255, 2043)):
    _noident.handle(J.build_address_claim(
        _sa, J.encode_name(1, manufacturer=_mfr, function=_fn,
                           industry_group=20)))
check("blank-PIN machine -> machine (nothing to mislabel)",
      _noident.vehicle_ident() is None and _noident.is_machine_bus() is True)
check("blank-PIN machine names its maker",
      _noident.manufacturer_consensus() == 33)
_mixed = R.Session(None)
_mixed.handle(J.build_address_claim(0x00, J.encode_name(1, manufacturer=10)))            # Cummins
_mixed.handle(J.build_address_claim(0x0B, J.encode_name(1, manufacturer=1, function=11)))    # Bendix ABS
_mixed.handle(J.build_address_claim(0x21, J.encode_name(1, manufacturer=25, function=22)))   # DTNA body
_mixed.handle(J.build_address_claim(0x30, J.encode_name(1, manufacturer=33)))               # lone Deere engine
_mixed._store_ident(0x00, 0xFEEC, b"2NKNH4HX98M123456*" + bytes([0xFF, 0xFF, 0xFF]))
check("lone Deere engine on a truck bus -> VIN",
      _mixed.vehicle_ident() == ("VIN", "2NKNH4HX98M123456"))
check("truck mixed bus is not a machine", _mixed.is_machine_bus() is False)
check("CombinedSession delegates is_machine_bus",
      R.CombinedSession().is_machine_bus() is False)

# 10. Identification PGN constants must point at the right SAE PGNs.
# Regression: ECU_ID was long set to 0xFDED, but 65005/0xFDED is "Utility
# Total AC Energy" - real ECU ID is 64965/0xFDC5 (SPN 2901 part no, 2902
# serial, ...). The tool was requesting the wrong PGN and never saw ECU
# part/serial. Cross-checked against lookup/pgn.py's own names.
from lookup import pgn as _pgn
check("ECU_ID is 64965 (0xFDC5)", J.PGN.ECU_ID == 0xFDC5)
check("ECU_ID name matches table",
      _pgn.PGN_NAMES.get(J.PGN.ECU_ID) == "ECU Identification Information")
check("0xFDED is not ECU ID",
      _pgn.PGN_NAMES.get(0xFDED) == "Utility Total AC Energy")

# 11. Standard NAME-function and preferred-address tables must be COMPLETE
# and CORRECT. Regression 2026-11-17: FUNCTION_NAMES was a 15-entry hand
# subset and several values were actually address-numbered (15 read
# "Retarder" instead of "Fuel System", 19 "Steering" instead of "Instrument
# Cluster", ...). Global functions from SAE J1939-71 Table B11 / J1939DA,
# extended to 0-94 via the Wireshark/ISOBUS tables; addresses from the
# J1939-71 global preferred set (0-89 + 248-253).
check("FUNCTION_NAMES complete (>=95)", len(J.FUNCTION_NAMES) >= 95)
for _v, _nm in {0: "Engine", 3: "Transmission", 9: "Brakes - System Controller",
                15: "Fuel System", 19: "Instrument Cluster", 26: "Body Controller",
                29: "Virtual Terminal (in cab)", 52: "Chassis Controller",
                53: "Alternator/Charging System", 78: "Fire Suppression System",
                94: "Auxiliary Display"}.items():
    check(f"function {_v} == {_nm!r}", J.FUNCTION_NAMES.get(_v) == _nm)
check("PREFERRED_ADDRESS_NAMES complete (>=90)",
      len(J.PREFERRED_ADDRESS_NAMES) >= 90)
for _a, _nm in {0x00: "Engine #1", 0x0B: "Brakes - System Controller",
                0x17: "Instrument Cluster #1",
                0x2F: "Suspension - System Controller #1",
                0x31: "Cab Controller - Primary",
                0x4A: "Communications Unit, Cellular",
                0xF9: "Off Board Diagnostic-Service Tool #1"}.items():
    check(f"address 0x{_a:02X} == {_nm!r}", J.PREFERRED_ADDRESS_NAMES.get(_a) == _nm)
# Arbitrary (128-247) and GLOBAL (255) are NOT claimable source-address labels.
check("no arbitrary address labelled",
      not any(0x80 <= a <= 0xF7 for a in J.PREFERRED_ADDRESS_NAMES))
check("255 GLOBAL not a source label", 0xFF not in J.PREFERRED_ADDRESS_NAMES)
check("function_name never None", all(J.function_name(f) for f in range(0, 256)))

# 12. IG-specific NAME functions (Table B12): the same function number means
# different things per industry group / vehicle system, so resolution is
# EXACT and never falls back across contexts.
check("IG-specific table present", len(J.IG_SPECIFIC_NAME_FUNCTIONS) >= 280)
check("fn129 IG0/VS0 (flat)",
      J.function_name(129, 0, 0) == "Off-board diagnostic-service tool")
check("fn129 IG1/VS0", J.function_name(129, 1, 0) == "Door Controller")
check("fn129 IG1/VS1 differs",
      J.function_name(129, 1, 1) == "Fifth Wheel Smart System")
check("fn135 IG3/VS0", J.function_name(135, 3, 0) == "Loader Control")
check("unassigned stays unknown",
      J.function_name(200, 1, 1) == "Function 200 (unknown)")
check("fn255 Not Available", J.function_name(255) == "Not Available")
_n2 = J.decode_name(bytes([0x01, 0x00, 0x90, 0x0F, 0x00, 0x81, 0x00, 0x00]))
check("label fn129 IG0/VS0",
      J.name_function_label(_n2) == "Off-board diagnostic-service tool")
_n3 = J.decode_name(bytes([0x01, 0x00, 0x90, 0x0F, 0x00, 0x81, 0x02, 0x04]))
check("label fn129 IG1/VS1",
      J.name_function_label(_n3) == "Fifth Wheel Smart System")
_n4 = J.decode_name(bytes([0x01, 0x00, 0x90, 0x0F, 0x00, 0xC8, 0x00, 0x00]))
check("unresolvable -> None (address fallback)",
      J.name_function_label(_n4) is None)

# 13. Manufacturer codes: the standard SAE/ISOBUS registry is complete.
# Cross-checked 2026-11-17 against the ISOBUS public export
# (wireshark data-isobus.c, isobus.net CSV): 22 codes were missing and added;
# no code was mislabelled (the remaining name differences are the curated
# short names this table deliberately carries).
from lookup import manufacturers as M
check("manufacturer registry complete (1694)", len(M.MANUFACTURER_NAMES) == 1694)
check("code 1548 Sailgauge", M.manufacturer_name(1548) == "Sailgauge LLC")
check("code 1664 Nautech", M.manufacturer_name(1664) == "Nautech Ltd.")
check("code 1676 Merlin Solar",
      M.manufacturer_name(1676) == "Merlin Solar Technologies, Inc.")
check("code 1712 Optisens",
      M.manufacturer_name(1712) == "Optisens Intelligent Technology Co., Ltd.")
check("curated short name kept (Cummins)", M.manufacturer_name(10) == "Cummins")

# 14. Software ID: J1939 count-byte format AND the no-count format CAT
# broadcasts (wire-proven in the C13/C6.6 captures). A printable first
# character is text, not a field count.
_sid = R.Session(None)
_sid._store_ident(0x00, J.PGN.SOFTWARE_ID,
                  b"\x03Part Number*Date Code*:3825329-00*\xff")
check("software id count byte",
      _sid.modules[0].software_id == "Part Number | Date Code | :3825329-00")
_sid2 = R.Session(None)
_sid2._store_ident(0x00, J.PGN.SOFTWARE_ID,
                   b"Part Number*Date Code*:3825329-00*JAN12*\xff")
check("software id no-count CAT",
      _sid2.modules[0].software_id
      == "Part Number | Date Code | :3825329-00 | JAN12")
check("CTRPL CI make -> CAT", M.friendly_make("CTRPL") == "CAT")

# 14b. Each brand's code table stays loaded and resolves through the OEM layer.
from lookup.oem import resolve_code_description, resolve_pid_name
from lookup.oem_perkins import PERKINS_SPN_FMI
from lookup.oem_deutz import DEUTZ_SPN_FMI
from lookup.oem_cummins import CUMMINS_SPN_FMI
check("Perkins single table", len(PERKINS_SPN_FMI) >= 380)
check("Deutz single table", len(DEUTZ_SPN_FMI) >= 1500)
check("Cummins single table", len(CUMMINS_SPN_FMI) >= 1200)
# Manufacturer-range SPNs (>= 520192) have NO generic SAE name, so the brand
# table is their only possible source: a merge that drops them silently turns
# every one of those codes into "Refer to OEM".
check("Cummins keeps its manufacturer-range rows",
      sum(1 for s, _f in CUMMINS_SPN_FMI if s >= 520192) >= 40)
# Manufacturer-range SPNs whose only name comes from the brand table: without
# these rows the fault table has to say "Refer to OEM".
check("Cummins proprietary DEF dosing-valve heater resolves by name",
      resolve_code_description(520716, 3, mfr=10)
      == "Aftertreatment 1 Diesel Exhaust Fluid Dosing Valve 1 Heater"
      and resolve_code_description(520716, 4, mfr=10)
      == "Aftertreatment 1 Diesel Exhaust Fluid Dosing Valve 1 Heater")
check("Cummins proprietary air-shutoff maintenance code resolves by name",
      resolve_code_description(520809, 31, mfr=10)
      == "Excessive Time Since Last Engine Air Shutoff Maintenance Test")
check("Cummins proprietary brake/throttle + NH3 loop codes resolve by name",
      resolve_code_description(520325, 31, mfr=10) == "Brake and Throttle Conflict"
      and resolve_code_description(520669, 31, mfr=10)
      == "Aftertreatment 1 Outlet NH3 Sensor Closed Loop Operation")
check("Cummins model never changes resolution",
      resolve_code_description(84, 9, mfr=10, model="ISB")
      == resolve_code_description(84, 9, mfr=10, model="X15")
      == resolve_code_description(84, 9, mfr=10, model="QSG")
      == "Wheel-Based Vehicle Speed")
check("Cummins Tier-4-book row is reachable",
      resolve_code_description(91, 9, mfr=10)
      == "Accelerator Pedal Position 1")
check("Perkins code resolves",
      resolve_code_description(111, 1, mfr=93, model="1204E-E44TA").startswith("Engine Coolant Level"))
check("Perkins unknown model resolves via the brand broad",
      resolve_code_description(111, 1, mfr=93, model="4045")
      == "Engine Coolant Level")
check("Deutz code resolves",
      resolve_code_description(523924, 3, mfr=352, model="EMR4").startswith("Actuator relay 2"))
check("Deutz unknown model resolves via the EMR4+EMRL1 broad union",
      resolve_code_description(523924, 3, mfr=352, model="TCD 6.1")
      .startswith("Actuator relay 2"))
check("Cummins code resolves",
      "Intake Manifold 1 Pressure" in
      resolve_code_description(102, 18, mfr=10, model="QSB6.7"))
check("Cummins aftertreatment row resolves",
      resolve_code_description(520199, 3, mfr=10)
      .startswith("Cruise Control"))

# 14d. FPT, AGCO and Yanmar code tables plus their own code numbering.
from lookup.oem_fpt import FPT_SPN_FMI, spn_fmi_for_hex_dtc
from lookup.oem_agco import AGCO_SPN_FMI, spn_fmi_for_wintest_code
from lookup.oem_yanmar import YANMAR_SPN_FMI, spn_fmi_for_pcode
from lookup.oem_deutz import spn_fmi_for_dtc
check("FPT table", len(FPT_SPN_FMI) >= 1600)
check("FPT hex DTC 4B84-1F", spn_fmi_for_hex_dtc("4B84-1F", "N45") == (19332, 31))
check("FPT hex DTC translates regardless of model",
      spn_fmi_for_hex_dtc("4B84-1F", "CURSOR") == (19332, 31))
check("FPT resolves", resolve_code_description(19332, 31, make="FPT", model="N45").startswith("Air filter"))
check("FPT unknown model resolves via the brand broad",
      resolve_code_description(19332, 31, make="FPT").startswith("Air filter"))
check("AGCO single table size", len(AGCO_SPN_FMI) >= 380)
check("AGCO Wintest 91_3", spn_fmi_for_wintest_code("91_3", "SISU 44") == (91, 3))
check("AGCO Wintest translates regardless of model",
      spn_fmi_for_wintest_code("91_3", "FENDT") == (91, 3))
check("AGCO resolves",
      resolve_code_description(91, 3, mfr=102, model="SISU 44")
      == "Throttle 1 sensor above normal or open circuit (IDLE)")
check("AGCO unknown model resolves via the union broad",
      resolve_code_description(91, 3, mfr=102).startswith("Throttle 1 sensor"))
check("AGCO contested key takes the newer generation's wording",
      resolve_code_description(100, 18, mfr=102) == "Oil pressure LOW")
check("AGCO EEM3-only key survives in the union",
      resolve_code_description(9306, 31, mfr=102) == "PTO input error")
check("AGCO EEM4-only key reaches the broad",
      resolve_code_description(2791, 11, mfr=102).startswith("EGR Valve"))
check("Yanmar single table", len(YANMAR_SPN_FMI) >= 100)
check("Yanmar P0193", spn_fmi_for_pcode("P0193", "4TNV98") == (157, 3))
check("Yanmar P-code translates regardless of model",
      spn_fmi_for_pcode("P0193", "YANMAR OTHER") == (157, 3))
check("Yanmar resolves", resolve_code_description(3242, 4, mfr=172, model="4TNV98").startswith("DPF inlet"))
check("Yanmar third-column row still reads as plain text",
      resolve_code_description(157, 3, mfr=172) == YANMAR_SPN_FMI[(157, 3)][0])
from lookup.oem_eaton import EATON_SPN_FMI
check("Eaton single code table", len(EATON_SPN_FMI) >= 120)
check("Eaton newest wording wins (629 = Endurant, not Gen4)",
      resolve_code_description(629, 2, make="EATON") == "TCM Operation 1")
check("Eaton shared SPN takes Endurant wording on every FMI",
      resolve_code_description(5052, 2, make="EATON") == "Engine (Over) Speed")
check("Eaton Gen4-only SPN keeps its wording",
      resolve_code_description(520271, 3, make="EATON") == "ECA Battery Voltage")
check("Yanmar unknown model resolves via the brand broad",
      resolve_code_description(3242, 4, mfr=172).startswith("DPF inlet"))
check("Deutz DTC P1005-00", spn_fmi_for_dtc("P1005-00", "EMR4") == (107, 11))
check("Deutz maker code rides the single table",
      isinstance(DEUTZ_SPN_FMI[(107, 11)], tuple)
      and DEUTZ_SPN_FMI[(107, 11)][1] == "P1005-00")
check("Deutz DTC translates regardless of model",
      spn_fmi_for_dtc("P1005-00", "TCD 6.1") == (107, 11))

# 14c. Detroit DD platform and Navistar MaxxForce DT/9/10 tables (generated).
from lookup.oem_detroit import DETROIT_SPN_FMI
from lookup.oem_navistar import NAVISTAR_SPN_FMI
check("Detroit DD table size", len(DETROIT_SPN_FMI) >= 1300)
check("Detroit DD08 resolves via the DD list",
      resolve_code_description(100, 1, make="DETROIT", model="DD8")
      .startswith("Low Engine Oil Pressure"))
check("Detroit DD15 resolves",
      resolve_code_description(100, 1, make="DETROIT", model="DD15").startswith("Low Engine Oil Pressure"))
check("Detroit DD13 resolves",
      resolve_code_description(3251, 0, make="DETROIT", model="DD13").startswith("Diesel Particulate Filter"))
check("Navistar single table size", len(NAVISTAR_SPN_FMI) >= 790)
check("Navistar DT resolves",
      resolve_code_description(27, 3, make="INTERNATIONAL",
                               model="MAXXFORCE DT").startswith("EGR"))
# MaxxForce 11/13 ride the MAN D26 family with N13/A26 (SCR-era engines), so
# they get A26 wording instead of the SAE fallback.
check("MaxxForce 13 rides the MAN D26 family",
      resolve_code_description(1322, 31, make="INTERNATIONAL",
                               model="MAXXFORCE 13")
      .startswith("Engine Misfire for Multiple Cylinders"))
check("MaxxForce 11 rides the MAN D26 family",
      resolve_code_description(1322, 31, make="INTERNATIONAL",
                               model="MAXXFORCE 11")
      .startswith("Engine Misfire for Multiple Cylinders"))
check("MaxxForce DT keeps DT wording",
      resolve_code_description(27, 3, make="INTERNATIONAL",
                               model="MAXXFORCE DT").startswith("EGR"))
# 14d-2. N13 / A26 are their own family (MAN D26 lineage, A26 lists).
check("N13 resolves via n13_a26",
      resolve_code_description(1322, 31, make="INTERNATIONAL", model="N13")
      .startswith("Engine Misfire for Multiple Cylinders"))
check("A26 resolves via n13_a26",
      resolve_code_description(1322, 31, make="INTERNATIONAL", model="A26")
      .startswith("Engine Misfire for Multiple Cylinders"))
check("Navistar gives one answer regardless of model",
      resolve_code_description(1322, 31, make="INTERNATIONAL",
                               model="MAXXFORCE DT")
      == resolve_code_description(1322, 31, make="INTERNATIONAL",
                                  model="A26"))

# 14f. CAT / Volvo / Mack brand tables (ONE literal per brand).
from lookup.oem_cat import CAT_SPN_FMI, CAT_SPN
from lookup.oem_volvo import VOLVO_PID_FMI, VOLVO_SPN_FMI
check("CAT single code table size", len(CAT_SPN_FMI) >= 330)
check("CAT keeps its SPN name table",
      len(CAT_SPN) >= 2000)
check("CAT T4F-era C13 gets code text",
      resolve_code_description(486, 3, make="CAT", model="EMY2016 CAT C13")
      == "Engine Fan Reverse Switch")
check("CAT-branded C6.6 resolves via the CAT table",
      resolve_code_description(486, 3, make="CAT", model="C6.6L")
      == "Engine Fan Reverse Switch")

# 14g. One table per brand, the newest source generation winning a contested
# code. The CI model string does not affect which table is read.
from lookup.oem import select_oems
check("CAT 626-5 reads the CAT wording",
      resolve_code_description(626, 5, make="CAT", model="C7")
      == "Engine Start Enable Device 1")
check("CAT EMY2007 C13 reads the T4F-era wording (no gate)",
      resolve_code_description(651, 5, make="CAT", model="EMY2007 CAT C13")
      == "Engine Injector Cylinder #01")
check("CAT EMY2016 C13 reads the same wording (model irrelevant)",
      resolve_code_description(651, 5, make="CAT", model="EMY2016 CAT C13")
      == "Engine Injector Cylinder #01")
check("Perkins-built CAT C6.6 resolves via the brand tables",
      resolve_code_description(111, 1, mfr=93, model="C6.6L")
      .startswith("Engine Coolant Level"))
check("CAT CI make 'CTRPL' is the machine-family mark, not a maker key",
      not select_oems(make="CTRPL"))
check("Allison CI make abbreviation selects Allison",
      any(o.id == "allison" for o in select_oems(make="ALLSN")))

# 14h. Every brand with a table resolves over the generic SAE base; scope
# still decides whether an entry's tables are trusted at all (DTNA/Deere
# stay "unknown").
from lookup.oem import REGISTRY
check("scope vocabulary is the two-value ladder",
      {o.scope for o in REGISTRY.values()}
      <= {"oem_wide", "product_family", "unknown"})
check("Volvo unknown model keeps the broad wording",
      resolve_code_description(100, 1, make="VOLVO")
      .startswith("Engine Oil Pressure"))
check("Navistar resolves via the list",
      resolve_code_description(100, 1, mfr=42)
      == "EWPS Engine Oil System below Critical Pressure")

# 14i. John Deere: one brand table built from a Deere ag listing, merged with
# the Deere table rows. Deere has no trouble-code numbering of its own, so
# the maker code is "<controller> <SPN>.<FMI>" - the code exactly as the
# controller that broadcast it prints it - and it round-trips back through
# spn_fmi_for_deere_code().
from lookup.oem_jd import JD_SPN_FMI, spn_fmi_for_deere_code
check("Deere single table size", len(JD_SPN_FMI) >= 1900)
check("Deere rows carry the controller's own code",
      JD_SPN_FMI[(27, 3)] == ('Engine EGR Valve Position Signal Too High',
                              'ECU 27.03'))
check("Deere code -> SPN/FMI is structural, any padding/case/prefix",
      spn_fmi_for_deere_code("ECU 27.03") == (27, 3)
      and spn_fmi_for_deere_code("  ecu   27.03 ") == (27, 3)
      and spn_fmi_for_deere_code("27.03") == (27, 3)
      and spn_fmi_for_deere_code("000027.03") == (27, 3)
      and spn_fmi_for_deere_code("ECU 000110.00") == (110, 0)
      and spn_fmi_for_deere_code("000110.0") == (110, 0)
      and spn_fmi_for_deere_code("ICC 3696.02") == (3696, 2))
check("Deere code translation never needs the table (unpublished pair ok)",
      spn_fmi_for_deere_code("650.05") == (650, 5)
      and (650, 5) not in JD_SPN_FMI)
check("Deere code translation rejects junk",
      spn_fmi_for_deere_code("110.99") is None
      and spn_fmi_for_deere_code("000000.00") is None
      and spn_fmi_for_deere_code("ECU 27") is None
      and spn_fmi_for_deere_code("") is None)
check("Deere scope now trusts the table",
      REGISTRY["johndeere"].scope in ("oem_wide", "product_family"))
check("Deere engine code reads its Deere wording",
      resolve_code_description(27, 3, mfr=33)
      == "Engine EGR Valve Position Signal Too High")
check("Deere table row survives the merge",
      resolve_code_description(28, 3, mfr=33)
      == "Throttle #3 Voltage Out of Range High")
check("Deere per-controller row names the controller it came from",
      resolve_code_description(84, 14, mfr=33)
      == "Tractor Moving Too Fast For Function To Work, Front Chassis Module"
      and JD_SPN_FMI[(84, 14)][1] == "SCO 84.14")
check("Deere code outside the table still says Refer to OEM",
      resolve_code_description(650, 5, mfr=33) == "Refer to OEM")

from lookup.spn import SPN_NAMES, spn_name

# 14i-2. The standard name table must cover the STANDARD ranges (owner's
# standing rule): the OEM tables sit on top of it for wording, mostly in the
# extended ranges - they are not a substitute for it. Origin: SPN 647 had no
# entry at all, so a fan-clutch code read "Refer to OEM" from every module
# class; the audit that followed found ~1,600 more (2026-11-27 c/d).
check("standard names cover the standard ranges (>= 18000)",
      len(SPN_NAMES) >= 18000)
check("SPN 647 is the engine fan clutch output driver",
      spn_name(647) == "Engine Fan Clutch 1 Output Driver")
check("the intake valve actuator series is complete (1-10, incl. #3)",
      all(spn_name(n) == f"Engine Intake Valve Actuator #{n - 2949}"
          for n in range(2950, 2960)))

# 14i-3. A numbered family must run unbroken, and a slot may not carry another
# parameter's name. SPN 3868 held "Aftertreatment 1 Diesel Exhaust Fluid Tank
# Level" - the name of SPN 1761 - which broke the Auxiliary I/O run between
# #44 (3867) and #46 (3869); it is #45. Two DEF tank "level" slots also
# repeated the base parameter instead of "Level 2" (3517, 4428).
check("the Auxiliary I/O family runs unbroken 3840-3935 (#17 upwards)",
      all(spn_name(3840 + off) == f"Auxiliary I/O #{17 + off}"
          for off in range(96)))
check("SPN 3868 is Auxiliary I/O #45, not a DEF tank name",
      spn_name(3868) == "Auxiliary I/O #45")
check("the second DEF tank level is named apart from the first",
      spn_name(3517) == "Aftertreatment 1 Diesel Exhaust Fluid Tank Level 2"
      and spn_name(4428) == "Aftertreatment 2 Diesel Exhaust Fluid Tank Level 2"
      and spn_name(1761) != spn_name(3517)
      and spn_name(4426) != spn_name(4428))
check("the engine/electrical block is named, not blank",
      spn_name(640) == "Engine External Protection Input"
      and spn_name(677) == "Engine Starter Motor Relay"
      and spn_name(1041) == "Start Signal Indicator")
check("an obsolete code says so instead of looking current",
      spn_name(620) == "5 Volts DC Supply (obsolete)")
check("reserved numbers stay unnamed (no invented name)",
      spn_name(2) is None and spn_name(6) is None)
check("a newly named code falls back on a trusted class",
      resolve_code_description(640, 5, component="Engine", mfr=11)
      == "Engine External Protection Input")

# 14j. One table per brand: the model token never changes the answer, and
# codes outside the table fall through to the generic SAE name.
check("Deutz resolves over the whole table",
      resolve_code_description(29, 2, mfr=352, model="EMR3")
      .startswith("Accelerator Pedal 2 Position"))
check("Deutz EMR5 family resolves",
      resolve_code_description(27, 3, mfr=352, model="EMR5").startswith("Engine"))
check("Deutz 27-3 resolves",
      resolve_code_description(27, 3, mfr=352, model="MD1")
      .startswith("Engine - Position EGR actuator"))
check("Perkins resolves",
      resolve_code_description(100, 1, mfr=93, model="1104E-44TA")
      == "Engine Oil Pressure: Low- most severe (3)")
check("Perkins 404F family resolves",
      resolve_code_description(100, 1, mfr=93, model="404F-22")
      .startswith("Engine Oil Pressure"))
check("Perkins 854F family resolves",
      resolve_code_description(27, 3, mfr=93, model="854F-E34T")
      .startswith("Engine Exhaust Gas Recirculation Valve Position"))
check("Yanmar 4LV family resolves",
      resolve_code_description(157, 10, mfr=172, model="4LV150")
      .startswith("Rail Pressure"))
check("Kubota 03-series family resolves",
      resolve_code_description(29, 3, mfr=416, model="V2403-CR")
      .startswith("Accelerator position sensor"))
check("CAT C9 OCR cross-reference resolves",
      resolve_code_description(100, 3, make="CAT", model="C9 INDUSTRIAL")
      .startswith("Engine Oil Pressure"))
check("CAT C7.1 resolves via the brand table",
      resolve_code_description(100, 3, make="CAT", model="C7.1 T4F")
      == "Engine Oil Pressure")

# 14l. PACCAR MX-11/MX-13 (2026-11-18): the brand finally has a code table.
from lookup.oem_paccar import PACCAR_SPN_FMI as _PM
check("PACCAR MX table size", len(_PM) >= 700)
check("MX-13 family resolves",
      resolve_code_description(723, 8, make="PETERBILT", mfr=45, model="MX-13")
      == "Camshaft Speed Signal - Not Corresponding With Engine Position")
check("MX-11 family resolves",
      resolve_code_description(27, 3, make="KENWORTH", mfr=45, model="MX-11")
      .startswith("EGR Valve"))
check("PACCAR unknown model keeps the broad wording",
      resolve_code_description(100, 1, mfr=45).startswith("Engine Oil Pressure"))
check("PACCAR body module still Refer to OEM",
      resolve_code_description(6977, 19, make="KENWORTH", mfr=45,
                               component="Body Controller") == "Refer to OEM")

# 14k. Volvo/Mack J1587 side (2026-11-18): the official Group 28 lists and
# the 2007 Mack emissions list feed the MID 128 PID/PPID slot, which now
# actually reaches resolve_pid_name (it reads the ENTRY's pid_fmi, not the
# family slot - the old family-only wiring was dead).
from lookup.oem_volvo import (VOLVO_PID_FMI as _VP,
                                VOLVO_J1587_XREF as _VX)
check("Volvo pid_fmi table size", len(_VP) >= 130)
check("Volvo SPN<->MID128 cross-reference size", len(_VX) >= 90)
check("Mack MID 128 PPID resolves",
      resolve_pid_name(442, 3, make="MACK") is not None)
check("Volvo MID 128 PID resolves",
      resolve_pid_name(26, 3, make="VOLVO") is not None)

check("Volvo/Mack SPN/FMI size", len(VOLVO_SPN_FMI) >= 450)
check("Volvo/Mack PID/FMI size", len(VOLVO_PID_FMI) >= 70)
check("Mack and Volvo read the same one table",
      resolve_code_description(100, 1, make="MACK")
      == resolve_code_description(100, 1, make="VOLVO"))
for _model in ("D11", "D13", "D16", "MP7", "MP8", "MP10"):
    check(f"{_model} resolves via d13_mp",
          resolve_code_description(100, 1, make="VOLVO", model=_model)
          .startswith("Engine Oil Pressure"))
check("Volvo D13 unknown code still resolves to something",
      bool(resolve_code_description(999999, 0, make="VOLVO", model="D13")))

# 15. Primary-engine selection: address 0 is only PREFERRED (J1939-81).
# (the CAT/Volvo/Mack family checks sit above, under 14f)
# Fendt sample: EEC1 broadcasts from SA 240 and no ECU claims fn 0 there.
_fendt_bus = R.Session(None)
_fendt_bus.handle(J.build_address_claim(
    0x00, J.encode_name(1, manufacturer=25, function=22)))   # truck body
_fendt_bus.handle(J.build_address_claim(
    0xF0, J.encode_name(1, manufacturer=102, function=134, industry_group=8)))
_fendt_bus.handle(J.Frame.from_arbid(
    0x18F004F0, bytes([0, 0, 0, 0xFA, 0, 0xFF, 0xFF, 0xFF])))   # EEC1 @ 0xF0
check("engine by EEC broadcaster when not fn0",
      _fendt_bus.engine_key() == 0xF0)
# Two engines (Oshkosh C13 @0, C18 @1): the preferred/main engine wins.
_two = R.Session(None)
for _sa in (0x00, 0x01):
    _two.handle(J.build_address_claim(
        _sa, J.encode_name(1, manufacturer=8, function=0, industry_group=4)))
check("two engines -> primary at SA 0", _two.engine_key() == 0)
# J1587 fallback: an engine MID 128 is used when J1939 has no engine.
_cj = R.CombinedSession()
from modules.j1708 import J1708Module   # noqa: E402
_cj.j1708.modules[128] = J1708Module(128)
_cj._sync()
check("J1587 MID 128 engine fallback",
      _cj.engine_key() == R.J1708_KEY_BASE + 128)

# --- live-data sentinel bands (J1939-71 4.3) ----------------------------- #
# A warm idle sent 0xFB00 on BOTH NOx
# sensors for a whole file and the panel rendered "3012.8 ppm" twice. 0xFB00
# is 64256, the first value above the 2-byte valid range: reserved is not a
# measurement. Real bytes from that capture first, then the same field with a
# plausible reading, so the filter can never silently swallow live data.
from modules.livedata import PGN_FIELDS, decode_live   # noqa: E402
from modules.virtual import compute_live as _derive   # noqa: E402

# --- X15 capture 03-12-2026 08.31: three readings that scaled wrong -----------
# Soot/ash load is 0.5 % per bit: raw 0x69 is 52.5 %, raw 0xB6 (182) is 91 % -
# a heavily loaded filter, not an impossible 182 %.
_soot = dict((n, v) for n, v, _u in decode_live(0xFD7B, bytes.fromhex("6900000000004EA0")))
check("DPF soot load: raw 0x69 reads 52.5 % (0.5 %/bit)",
      _soot.get("DPF Soot Load") == "52.5")
check("DPF ash load is scaled the same way",
      dict((n, v) for n, v, _u in decode_live(0xFD7B, bytes.fromhex("0001000000000000")))
      .get("DPF Ash Load") == "0.5")
# While the burn runs the status stays "inhibited" with no standard reason;
# the reason line then says what is actually happening.
_burn = dict((n, v) for n, v, _u in decode_live(0xFD7C, bytes.fromhex("E0A70100C34F23FF")))
check("DPFC1 during a burn: regeneration Active, status still inhibited",
      _burn.get("Active Regeneration") == "Active"
      and _burn.get("Regeneration Inhibited") == "Yes")
check("...and the reason names the burn in progress",
      _burn.get("Regen Inhibit Reason") == "a regeneration is already active")
_brake = dict((n, v) for n, v, _u in decode_live(0xFD7C, bytes.fromhex("E1AB0104C30F03FF")))
check("a standard reason is still named and not replaced",
      _brake.get("Regen Inhibit Reason") == "Service brake active")
# This controller publishes a GAUGE value in the manifold field (20 kPa at
# idle, 58 kPa at a dash reading of 8 psi; barometric 96 kPa): subtracting
# barometric again gave a -38 kPa boost. The kind is decided once, from a
# reading far below barometric on a running engine, and then held - so at
# high boost (reading above barometric) it is still the reading itself.
from modules.virtual import manifold_reads_gauge as _gauge
_live = {"Engine Speed": ("801", "RPM"), "Barometric Pressure": ("96", "kPa")}
_x15 = dict(_live, **{"Intake Manifold Pressure": ("20", "kPa")})
check("a running engine 76 kPa below barometric is a gauge reading",
      _gauge(_x15) is True)
_abs = dict(_live, **{"Intake Manifold Pressure": ("95", "kPa")})
check("a reading that tracks barometric is an absolute pressure",
      _gauge(_abs) is False)
check("an engine at rest decides nothing",
      _gauge(dict(_x15, **{"Engine Speed": ("0", "RPM")})) is None)
check("a reading between the two cases decides nothing yet",
      _gauge(dict(_live, **{"Intake Manifold Pressure": ("70", "kPa")})) is None)
check("gauge-type connection: boost is the reading itself",
      _derive(dict(_live, **{"Intake Manifold Pressure": ("58", "kPa")}),
              map_is_gauge=True).get("Boost (gauge)", ("",))[0] == "58.0")
check("gauge-type connection at high boost: still the reading itself",
      _derive(dict(_live, **{"Intake Manifold Pressure": ("150", "kPa")}),
              map_is_gauge=True).get("Boost (gauge)", ("",))[0] == "150.0")
check("absolute manifold reading (default): boost is manifold minus barometric",
      _derive(dict(_live, **{"Intake Manifold Pressure": ("99", "kPa")}))
      .get("Boost (gauge)", ("",))[0] == "3.0")
# Other makes on file: a Cat/Detroit that publishes an absolute manifold
# pressure keeps the subtraction (default is unchanged for them).
check("an absolute-type engine at idle shows about zero boost",
      _derive(dict(_abs)).get("Boost (gauge)", ("",))[0] == "-1.0")


def _has(rows, label):
    return any(name == label for name, _v, _u in rows)


def _val(rows, label):
    return dict((n, v) for n, v, _u in rows).get(label)


_nox_reserved = decode_live(0xF00E, bytes.fromhex("00FBFFFFFFFFFFFF"))
check("NOx 0xFB00 reserved -> not a reading",
      not _has(_nox_reserved, "Aftertreatment 1 Intake NOx"))
_nox_real = decode_live(0xF00E, bytes.fromhex("C819FFFFFFFFFFFF"))
# 0x19C8 = 6600 counts: 6600*0.05 - 200 = 130.0 ppm
check("NOx real word still decodes (0x19C8 = 130.0 ppm)",
      _val(_nox_real, "Aftertreatment 1 Intake NOx") == "130.0")
check("all-0xFF frame decodes to nothing",
      decode_live(0xF00E, bytes.fromhex("FFFFFFFFFFFFFFFF")) == [])
_cool_reserved = decode_live(0xFEEE, bytes.fromhex("FB005A00FFFFFFFF"))
check("u8 0xFB reserved -> not a reading, neighbours survive",
      not _has(_cool_reserved, "Engine Coolant Temp")
      and _has(_cool_reserved, "Engine Fuel Temp"))
check("u8 250 is still a valid reading (210 degC)",
      _val(decode_live(0xFEEE, bytes.fromhex("FA00F0FFFFFFFF00")),
           "Engine Coolant Temp") == "210")
check("i32 0xFB000000 reserved -> no distance",
      not _has(decode_live(0xFEC1, bytes.fromhex("000000FB000000FB")),
               "Total Vehicle Distance"))
check("i32 distance still decodes",
      _has(decode_live(0xFEC1, bytes.fromhex("D2040000D2040000")),
           "Total Vehicle Distance"))

# --- live-data PGNs for the DEF/rail/aftertreatment groups ---------------- #
# Every layout is checked with bytes a vehicle actually sent.
_rail = decode_live(0xFEDB, bytes.fromhex("FFFF6039FFFFFFFF"))
check("EFL/P2: rail 1 0x3960 = 57375 kPa (1/256 MPa/bit)",
      _val(_rail, "Injector Metering Rail 1 Pressure") == "57375"
      and not _has(_rail, "Injection Control Pressure"))   # 0xFFFF = not fitted

# CAT's own wording for the fuel-system pressures (display-only; the data
# key stays the canonical SAE name so the graph/log/CSV keep working).
from lookup.oem import resolve_live_label   # noqa: E402
check("CAT wording: metering rail 1 reads as 'Fuel Rail Pressure'",
      resolve_live_label("Injector Metering Rail 1 Pressure", "CAT")
      == "Fuel Rail Pressure")
check("CAT wording: injection control pressure is 'Injection Actuation "
      "Pressure'",
      resolve_live_label("Injection Control Pressure", "CAT")
      == "Injection Actuation Pressure")
check("CAT wording never leaks to another maker",
      resolve_live_label("Injector Metering Rail 1 Pressure", "CUMMINS")
      == "Injector Metering Rail 1 Pressure")

# Every OEM live-wording key must name a channel the generic decoder really
# produces. A typo here fails SILENTLY at runtime (the rename just never
# applies), so the guard checks each key against the live decoder source.
import inspect as _inspect          # noqa: E402
import modules.livedata as _LD      # noqa: E402
from lookup.oem import REGISTRY as _OEMS   # noqa: E402
_ldsrc = _inspect.getsource(_LD)
_bad_keys = []
for _oid, _oem in _OEMS.items():
    for _k in (getattr(_oem, "live", {}) or {}):
        if _k not in _ldsrc:
            _bad_keys.append("%s:%r" % (_oid, _k))
check("every OEM live-wording key names a real generic channel"
      + ((": " + ", ".join(_bad_keys)) if _bad_keys else ""),
      not _bad_keys)
_et2 = decode_live(0xFEA4, bytes.fromhex("FFFFE427FFFF6E2B"))
check("ET2: ECU 0x27E4 = 46.1 degC, EGR 0x2B6E = 74.4 degC",
      _val(_et2, "ECU Temperature") == "46.1"
      and _val(_et2, "EGR 1 Temperature") == "74.4"
      and not _has(_et2, "Engine Oil Temperature 2"))
check("TC: turbo 0x189A = 25192 rpm (4 rpm/bit), lube oil 0xFF skipped",
      _val(decode_live(0xFEDD, bytes.fromhex("FF9A18FFFFFFFFFF")),
           "Turbocharger 1 Speed") == "25192"
      and not _has(decode_live(0xFEDD, bytes.fromhex("FF9A18FFFFFFFFFF")),
                   "Turbocharger Lube Oil Pressure"))
_eoi = decode_live(0xFD92, bytes.fromhex("F42A01FFFFFFFFFF"))
check("EOI1: state 4 = Running and a 298 s countdown",
      _val(_eoi, "Engine Operating State") == "Running"
      and _val(_eoi, "Engine Operating State Remaining") == "298")
check("EOI1: state 0 = Stopped, 7 = Post-Run (SPN 3543 names)",
      _val(decode_live(0xFD92, bytes.fromhex("00FFFFFFFFFFFFFF")),
           "Engine Operating State") == "Stopped"
      and _val(decode_live(0xFD92, bytes.fromhex("F7FFFFFFFFFFFFFF")),
               "Engine Operating State") == "Post-Run")

# Engine Information (65170, EI) - bytes from an idling Cummins CM2450.
_ei = decode_live(0xFE92, bytes.fromhex("FF1493FFFFFF1100"))
check("EI: exhaust gas pressure 0x9314 = 44.2 kPa (1/128 kPa/bit, -250)",
      _val(_ei, "Engine Exhaust Gas Pressure") == "44.2")
check("EI: estimated brake power 0x0011 = 8.5 kW (0.5 kW/bit)",
      _val(_ei, "Estimated Brake Power") == "8.5")
check("EI: 0xFF pre-filter pressure / fuel rack stay out",
      not _has(_ei, "Engine Pre-filter Oil Pressure")
      and not _has(_ei, "Engine Fuel Rack Position"))
check("EI: pre-filter oil pressure 0x19 = 100 kPa (4 kPa/bit)",
      _val(decode_live(0xFE92, bytes.fromhex("19FFFFFFFFFFFFFF")),
           "Engine Pre-filter Oil Pressure") == "100")

# Engine Fluid Level/Pressure 3 (64961): valve-actuation oil pressure + EGR.
_efl3 = decode_live(0xFDC1, bytes.fromhex("F701FFFFFFFFFFFF"))
check("EFL/P3: valve-actuation oil pressure 0x01F7 = 1965 kPa (1/256 MPa)",
      _val(_efl3, "Intake Valve Actuation Oil Pressure") == "1965")
check("EFL/P3: EGR 1 intake 0xFF stays out",
      not _has(_efl3, "EGR 1 Intake Pressure"))
check("EFL/P3: EGR 1 intake 0x5A = 180 kPa (2 kPa/bit)",
      _val(decode_live(0xFDC1, bytes.fromhex("00005AFFFFFFFFFF")),
           "EGR 1 Intake Pressure") == "180")

# Turbocharger Information 5 (65175): per-turbo turbine outlet temperature.
_tci5 = decode_live(0xFE97, bytes.fromhex("EE33FFFFFFFFFFFF"))
check("TCI5: turbo 1 turbine outlet 0x33EE = 142 \u00b0C (0.03125, -273)",
      _val(_tci5, "Turbocharger 1 Turbine Outlet Temp") == "142")
check("TCI5: turbos 2-4 not available stay out",
      not _has(_tci5, "Turbocharger 2 Turbine Outlet Temp"))
check("TCI5: a 2-byte frame still decodes turbo 1",
      _val(decode_live(0xFE97, bytes.fromhex("EE33")),
           "Turbocharger 1 Turbine Outlet Temp") == "142")

# EEC3 (65247): friction/parasitic torque share the -125 % offset.
_eec3 = decode_live(0xFEDF, bytes.fromhex("83A0287D7DFFFFF0"))
check("EEC3: nominal friction 0x83 = 6 %, parasitic 0x7D = 0 %",
      _val(_eec3, "Nominal Friction") == "6"
      and _val(_eec3, "Estimated Parasitic Losses") == "0")
check("EEC3: desired operating speed 0x28A0 = 1300 rpm",
      _val(_eec3, "Desired Operating Speed") == "1300")
check("CM1: requested fan 0x0A = 4 %",
      _val(decode_live(0xE000, bytes.fromhex("0AFFFFFFFFFFFFFF")),
           "Requested Fan Speed") == "4")

# EGR1/EGR2 groups, tested with real bytes a vehicle sent.
_egr1 = decode_live(0xFD94, bytes.fromhex("1109FFFFFFFFFFFF"))
check("EGR1: valve 0x0911 = 5.80 % (0.0025 %/bit)",
      _val(_egr1, "EGR 1 Valve Position") == "5.80")
check("EGR1: valve 0x0A95 = 6.77 %",
      _val(decode_live(0xFD94, bytes.fromhex("950AFFFFFFFFFFFF")),
           "EGR 1 Valve Position") == "6.77")
check("EGR2: commanded rail 0x37F6 = 55961 kPa (1/256 MPa/bit)",
      _val(decode_live(0xFCFD, bytes.fromhex("FFFFFFFFF637FFFF")),
           "Commanded Engine Fuel Rail Pressure") == "55961")
check("EGR2: not-available fields stay out",
      not _has(decode_live(0xFCFD, bytes.fromhex("FFFFFFFFF637FFFF")),
               "Commanded Engine Fuel Injection Control Pressure"))
check("EGR2: the NA valve positions stay out too",
      not _has(decode_live(0xFCFD, bytes.fromhex("FFFFFFFFF637FFFF")),
               "EGR 2 Valve Position"))

# VGT / turbo bypass / throttle / intake NOx, real bytes from the same session.
_vgt = decode_live(0xFDA3, bytes.fromhex("FFFF21FFFFFFFFFF"))
check("VGT: actuator 0x21 = 13.2 % (0.4 %/bit)",
      _val(_vgt, "VGT Actuator Position") == "13.2")
check("VGT: the NA bypass fields stay out",
      not _has(_vgt, "Turbocharger Compressor Bypass Actuator 1 Command"))
_dthr = decode_live(0xFCF2, bytes.fromhex("FAFFFFFFFFFFFFFF"))
check("throttle command: desired valve 0xFA = 100.0 %",
      _val(_dthr, "Desired Throttle Valve 1 Position") == "100.0")
check("AT1 intake gas: the not-fitted NOx sensor yields nothing",
      decode_live(0xF00E, bytes.fromhex("00FBFFFFFFFFFFFF")) == [])

# A label defined by two PGNs that one module can broadcast silently flaps
# between two values in the panel (the live bucket is one dict per module, so
# the last writer wins - 10-100 times a second).
import collections   # noqa: E402
_label_count = collections.Counter(f.name for fields in PGN_FIELDS.values()
                                   for f in fields)
_dupes = sorted(n for n, c in _label_count.items() if c > 1)
check("live: no label is defined by two PGNs" + (str(_dupes) if _dupes else ""),
      not _dupes)

# --- DEF: level/temperature byte order + DEF concentration (2026-11-29) --- #
# Real bytes from a road session. AT1T1I is f2 36 ff ff ...:
# byte 1 = 0xF2 tank level (96.8 %), byte 2 = 0x36 tank temperature (14 degC),
# bytes 3-4 = not available. Before the fix the table read level from byte 2
# (printed 21.6 %) and temperature from bytes 3-4 (printed nothing).
_deftank = decode_live(0xFE56, bytes.fromhex("f236ffff1f1ff7ff"))
check("DEF tank: level is byte 1 (0xF2 = 96.8 %), not byte 2 (21.6 %)",
      _val(_deftank, "DEF Tank Level") == "96.8%")
check("DEF tank: temperature is byte 2 at 1 degC/bit -40 (0x36 = 14 degC)",
      _val(_deftank, "DEF Temperature") == "14")
check("DEF tank: 0x37 one frame later reads 15 degC (1 degC/bit, not 0.03125)",
      _val(decode_live(0xFE56, bytes.fromhex("f237ffff1f1f00ff")),
           "DEF Temperature") == "15")
check("DEF tank: all-0xFF decodes to nothing",
      decode_live(0xFE56, b"\xFF" * 8) == [])

# AT1DEFI1 (64923) from the same capture: ff 84 ff ff ff f3 ff ff. Byte 2 is
# the concentration, 0.25 %/bit -> 33.0 %, a textbook DEF mix; everything else
# in the frame is not-available on that ECM, so it must stay hidden.
_def1 = decode_live(0xFD9B, bytes.fromhex("ff84fffffff3ffff"))
check("DEF concentration: byte 2 0x84 = 33.0 %",
      _val(_def1, "DEF Concentration") == "33.00"
      and dict((n, u) for n, _v, u in _def1)["DEF Concentration"] == "%")
check("DEF concentration: not-available temp2/conductivity are not shown",
      not _has(_def1, "DEF Temperature 2")
      and not _has(_def1, "DEF Conductivity"))
check("DEF concentration: 0xFB/0xFF bytes stay raw (no 62.75/63.75 % reading)",
      not _has(decode_live(0xFD9B, bytes.fromhex("ffffffffffffffff")),
               "DEF Concentration")
      and not _has(decode_live(0xFD9B, bytes.fromhex("fffbffffffffffff")),
                   "DEF Concentration"))
check("DEF concentration: a short frame decodes to nothing",
      decode_live(0xFD9B, bytes.fromhex("ff84")) == [])
# J1939-71 MAR2011 Appendix C gives byte 3 as ONE byte for SPN 3518
# conductivity (5 uS/mm/bit) - reading it as 16 bits also swallowed SPN 3519's
# preliminary-FMI byte. 0x32 = 50 -> 250 uS/mm, with the FMI byte 0xFF after it.
check("DEF conductivity: byte 3 alone, 5 uS/mm/bit",
      _val(decode_live(0xFD9B, bytes.fromhex("ff8432fffffff3ff")),
           "DEF Conductivity") == "250")

# --- read-only J1939-73 diagnostics (DM4/5/8/10/19, 2026-11-28) -------- #
# PGN constants first: the DM13 correction is a fact the whole repo depends
# on (the research notes had 0xFED5 = DM13, which is actually Alternator
# Information).
from modules.j1939 import PGN   # noqa: E402  (constants under test)
check("DM4 is 65229", PGN.DM4 == 0xFECD)
check("DM5 is 65230", PGN.DM5 == 0xFECE)
check("DM6 is 65231", PGN.DM6 == 0xFECF)
check("DM8 is 65232", PGN.DM8 == 0xFED0)
check("DM10 is 65234", PGN.DM10 == 0xFED2)
check("DM12 is 65236", PGN.DM12 == 0xFED4)
check("DM13 is 57088 (0xDF00), the broadcast-stop command",
      PGN.DM13 == 0x0DF00)
check("DM19 is 54016 (0xD300)", PGN.DM19 == 0x0D300)
check("0xFED5 is NOT a DM PGN in our table (Alternator Information)",
      PGN.DM13 != 0xFED5 and 0xFED5 not in
      [p.value for p in PGN if str(p.name).startswith("DM")])

# DM5 (J1939-73 5.7.5): counts, OBD compliance, monitor bits.
_dm5 = J.decode_dm5(bytes([2, 1, 15, 0b01100000, 0xFF, 0xFF, 0xFF, 0xFF]))
check("DM5: active 2, previously-active 1",
      _dm5.get("active_dtcs") == 2 and _dm5.get("previous_dtcs") == 1)
check("DM5: OBD compliance 15 = Heavy Duty Vehicles (EURO V)",
      _dm5.get("obd_compliance_name") == "Heavy Duty Vehicles (EURO V)")
# bits 7,6 set = comprehensive component + fuel system not complete;
# bit 5 clear = misfire complete.
check("DM5: monitors not complete = comprehensive + fuel system",
      _dm5.get("continuous_monitors")
      == ["Comprehensive component: not complete", "Fuel system: not complete"])
check("DM5: unknown compliance value stays raw",
      J.decode_dm5(bytes([0, 0, 99, 0xFF])).get("obd_compliance_name") is None
      and J.decode_dm5(bytes([0, 0, 99, 0xFF])).get("obd_compliance") == 99)
check("DM5: all-0xFF payload -> empty dict", J.decode_dm5(b"\xFF" * 8) == {})

# DM10 (5.7.10): test 1 = byte1 bit8 ... test 9 = byte2 bit8.
_tests = J.decode_dm10(bytes([0x80, 0x80, 0, 0, 0, 0, 0, 0]))
check("DM10: byte1 bit8 = test 1, byte2 bit8 = test 9", _tests == [1, 9])
check("DM10: all-0xFF = not available", J.decode_dm10(b"\xFF" * 8) == [])
check("DM10: test 8 = byte1 bit1, test 64 = byte8 bit1",
      J.decode_dm10(bytes([0x01, 0, 0, 0, 0, 0, 0, 0x01])) == [8, 64])

# DM19 (5.7.19): CVN bytes 1-4 little-endian, CAL ID bytes 5-20 ASCII 0x00 pad.
_cal = bytes.fromhex("4B414C42") + b"DSO-4943021" + b"\x00" * 6
_dm19 = J.decode_dm19(_cal)
check("DM19: CVN little-endian + CAL ID text",
      _dm19 == [{"cvn": "424C414B", "cal_id": "DSO-4943021"}])
check("DM19: two calibrations parse as two records",
      len(J.decode_dm19(_cal + _cal)) == 2)
check("DM19: all-0xFF padding is skipped", J.decode_dm19(b"\xFF" * 20) == [])

# DM4 (5.7.4): length byte + DTC + params; only the engine speed is scaled.
# Record: length 12, DTC = SPN 91 / FMI 4 (bytes 5B 00 04 00), torque mode,
# boost, engine speed 0x1F40 LE (= 8000 -> 2000 rpm at 0.25 rpm/bit), 4 more.
_ff = bytes([12, 0x5B, 0x00, 0x04, 0x00, 0x00, 0x00, 0x40, 0x1F,
             0xFF, 0xFF, 0xFF, 0xFF])
_dm4 = J.decode_dm4(_ff)
check("DM4: DTC SPN 91 / FMI 4 in the record",
      _dm4 and _dm4[0]["dtc"].spn == 91 and _dm4[0]["dtc"].fmi == 4)
check("DM4: engine speed 0x1F40 = 2000 rpm",
      _dm4[0].get("engine_speed") == 2000.0)
check("DM4: zero length = no freeze frame", J.decode_dm4(bytes([0])) == [])

# DM8 (5.7.8): 8-byte sets; Table 6 verdicts.
check("DM8: value 0x0064 with all-FF limits = Test Pass",
      J.decode_dm8(bytes.fromhex("F903" + "6400" + "FFFF" + "FFFF"))[0]["result"]
      == "Test Pass")
check("DM8: value 0xFE00 = Test Fail",
      J.decode_dm8(bytes.fromhex("F903" + "00FE" + "FFFF" + "FFFF"))[0]["result"]
      == "Test Fail")
check("DM8: value 0xFB00 = Test Not Complete",
      J.decode_dm8(bytes.fromhex("F903" + "00FB" + "FFFF" + "FFFF"))[0]["result"]
      == "Test Not Complete")
_check8 = J.decode_dm8(bytes.fromhex("F903" + "6400" + "3200" + "0000"))[0]
check("DM8: real limits: 100 <= 50 max -> Test Fail",
      _check8["result"] == "Test Fail" and _check8["max"] == 50)
check("DM8: all-0xFF set is skipped", J.decode_dm8(b"\xFF" * 8) == [])

failed = [n for n, c in ok if not c]
print("checks run:", len(ok))
print("FAILED:", failed if failed else "none - all pass")
sys.exit(1 if failed else 0)
