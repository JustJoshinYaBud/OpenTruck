"""OpenTruck - live J1939 parameter decoding (SAE J1939-71).

Turns live broadcast PGNs into human-readable ``(name, value, unit)`` triples.
Byte offsets, scaling factors and offsets below follow the published SAE
J1939-71 standard and public vendor documentation.

LAYOUT IS DATA-DRIVEN: the simple scalar fields live in ``PGN_FIELDS`` (one
table row per parameter - add a PGN by adding a few rows; no glue code).
PGNs that need bit/status/conditional logic (gears, status lamps, wheel-speed
math, DPF regen states, length checks) have a dedicated handler in ``_SPECIAL``
and are kept there because a fixed field list cannot express them. ``decode_live``
returns ``[]`` for anything it doesn't understand.

J1939 encodes "error" as 0xFE and "not available" as 0xFF (all-ones for the
field width); ``_u8``/``_i16`` return ``None`` for those so we skip them rather
than printing nonsense like 32739 kPa.
"""
from __future__ import annotations

from typing import Callable, Optional


# J1939-71 section 4.3 parameter-value ranges. Only the RESERVED/ERROR/
# NOT-AVAILABLE bands are filtered here, and the whole band, not just 0xFE/0xFF:
#
#   1 byte : 0..250 valid, 251..253 reserved, 254 error, 255 not available
#   2 bytes: 0..64255 valid, 64256..65279 reserved/error, 65535 not available
#   4 bytes: 0..0xFAFFFFFF valid, 0xFB000000.. reserved/error, 0xFFFFFFFF n/a
#
# Filtering only the top two values let a reserved word through as a reading: a
# warm idle sent 0xFB00 (= 64256, the
# first invalid 2-byte value) on BOTH NOx sensors for the entire file, and the
# panel showed "Aftertreatment 1 Intake/Outlet NOx 3012.8 ppm" - two physically
# impossible numbers that also happened to be identical. Reserved is not a
# measurement.
_SENTINEL = {"u8": 0xFB, "i16": 0xFB00, "i32": 0xFB000000}


def _u8(d: bytes, i: int) -> Optional[int]:
    """One-byte field, or None when it lands in a reserved/error/NA band."""
    v = d[i]
    return None if v >= _SENTINEL["u8"] else v


def _i16(d: bytes, i: int) -> Optional[int]:
    """Two-byte little-endian field, or None for a reserved/error/NA value."""
    v = int.from_bytes(d[i:i + 2], "little")
    return None if v >= _SENTINEL["i16"] else v


def _i32(d: bytes, i: int) -> Optional[int]:
    """Four-byte little-endian field, or None for a reserved/error/NA value."""
    v = int.from_bytes(d[i:i + 4], "little")
    return None if v >= _SENTINEL["i32"] else v


def _add(out: list, name: str, raw: Optional[int], scale: Optional[float] = 1.0,
         offset: float = 0.0, fmt: str = "{:.0f}", unit: str = "") -> None:
    """Append ``(name, value, unit)`` if the raw value is present.

    ``scale`` is optional: a ``None`` scale means "show the raw value" (a
    defensive fallback so a mis-scaled call site can never crash the live
    decoder - it would take down the whole GUI refresh loop).
    """
    if raw is not None:
        out.append((name, fmt.format(raw * (scale if scale is not None else 1.0) + offset), unit))


def _gear_name(v: int) -> str:
    """Name a gear byte (J1939 SPN 523/524 encoding)."""
    v &= 0xFF
    if v >= 0xFE:
        return "N/A"
    if v == 0xFB:
        return "Park"
    if v == 0x7C:
        return "Reverse"
    if v == 0x7D:
        return "Neutral"
    if 0x7E <= v <= 0x83:
        return f"Gear {v - 0x7D}"
    return f"({v})"


def _add_status(out: list, name: str, raw2: int, off: str = "Off",
                on: str = "On") -> None:
    """Append a 2-bit J1939 status field as a human word.

    J1939-71 encodes 2-bit status/lamp fields as 00=off, 01=on, 10=reserved,
    11=not-available. `off`/`on` let the caller use clearer labels for the
    signal (e.g. "Passive"/"Active" for ABS).
    """
    txt = {0: off, 1: on, 2: "Reserved", 3: "Not available"}.get(raw2 & 0x3, "?")
    out.append((name, txt, ""))


# =============================================================================
# Data-driven scalar field table
# =============================================================================
class _F:
    """One scalar live-data field: how to pull ``name = raw*scale+offset`` from
    a PGN payload. ``acc`` is "u8"/"i16"/"i32". Returns ``(name, value, unit)``
    or ``None`` when the field is absent/error. Adding a PGN is just adding rows."""
    __slots__ = ("name", "acc", "off", "scale", "offset", "fmt", "unit")

    def __init__(self, name: str, acc: str, off: int, scale: float = 1.0,
                 offset: float = 0.0, fmt: str = "{:.0f}", unit: str = ""):
        self.name = name
        self.acc = acc
        self.off = off
        self.scale = scale
        self.offset = offset
        self.fmt = fmt
        self.unit = unit

    def raw(self, data: bytes) -> Optional[int]:
        # Bounds-checked like the old per-PGN ``len(data) >= N`` guards: a short
        # CAN frame (DLC < 8) or a short transport-protocol payload must decode
        # to "nothing", never raise IndexError into the GUI refresh loop.
        width = {"u8": 1, "i16": 2, "i32": 4}.get(self.acc)
        if width is None or self.off + width > len(data):
            return None
        if self.acc == "u8":
            return _u8(data, self.off)
        if self.acc == "i16":
            return _i16(data, self.off)
        return _i32(data, self.off)

    def __call__(self, data: bytes) -> Optional[tuple[str, str, str]]:
        r = self.raw(data)
        if r is None:
            return None
        return (self.name, self.fmt.format(r * self.scale + self.offset), self.unit)


# PGN -> list of scalar fields. Extend this table to add standard live data
# without touching any glue code. Keep bit/status/conditional PGNs in _SPECIAL.
PGN_FIELDS: dict[int, list[_F]] = {
    # EEC1 (61444) engine
    0xF004: [
        _F("Engine Speed", "i16", 3, 0.125, 0, "{:.0f}", "RPM"),
        _F("Driver Demand Torque", "u8", 1, 1.0, -125, "{:.0f}", "%"),
        _F("Actual Engine Torque", "u8", 2, 1.0, -125, "{:.0f}", "%"),
    ],
    # EEC2 (61443) engine
    0xF003: [
        _F("Accelerator Pedal Position", "u8", 1, 0.4, 0, "{:.1f}", "%"),
        _F("Percent Load At Current Speed", "u8", 2, 1.0, 0, "{:.0f}", "%"),
    ],
    # ETC1 (61442) transmission
    0xF002: [
        _F("Transmission Output Shaft Speed", "i16", 1, 0.125, 0, "{:.0f}", "RPM"),
        _F("Transmission Input Shaft Speed", "i16", 5, 0.125, 0, "{:.0f}", "RPM"),
        _F("Percent Clutch Slip", "u8", 3, 0.4, 0, "{:.1f}", "%"),
    ],
    # ET1 (65262) temperatures
    0xFEEE: [
        _F("Engine Coolant Temp", "u8", 0, 1.0, -40, "{:.0f}", "\u00b0C"),
        _F("Engine Fuel Temp", "u8", 1, 1.0, -40, "{:.0f}", "\u00b0C"),
        _F("Engine Oil Temp", "i16", 2, 0.03125, -273, "{:.1f}", "\u00b0C"),
    ],
    # EFL/P1 (65263) fluids
    0xFEEF: [
        _F("Engine Oil Pressure", "u8", 3, 4.0, 0, "{:.0f}", "kPa"),
        _F("Fuel Delivery Pressure", "u8", 0, 4.0, 0, "{:.0f}", "kPa"),
    ],
    # LFE (65266) fuel economy
    0xFEF2: [
        _F("Engine Fuel Rate", "i16", 0, 0.05, 0, "{:.2f}", "L/h"),
        _F("Throttle Position", "u8", 5, 0.4, 0, "{:.1f}", "%"),
    ],
    # TF (65272) transmission fluids
    0xFEF8: [
        _F("Transmission Oil Temperature", "i16", 4, 0.03125, -273, "{:.1f}", "\u00b0C"),
    ],
    # AMB (65269) ambient
    0xFEF5: [
        _F("Barometric Pressure", "u8", 0, 0.5, 0, "{:.0f}", "kPa"),
        _F("Ambient Air Temperature", "i16", 3, 0.03125, -273, "{:.1f}", "\u00b0C"),
    ],
    # TCI (65178) turbocharger 1 compressor inlet temp
    0xFE9A: [
        _F("Turbocharger 1 Compressor Inlet Temp", "i16", 0, 0.03125, -273,
           "{:.1f}", "\u00b0C"),
    ],
    # LFC (65257) fuel consumption
    0xFEE9: [
        _F("Trip Fuel", "i32", 0, 0.5, 0, "{:.0f}", "L"),
        _F("Total Fuel Used", "i32", 4, 0.5, 0, "{:.0f}", "L"),
    ],
    # VEP1 (65271) electrical
    0xFEF7: [
        _F("Battery Voltage", "i16", 4, 0.05, 0, "{:.2f}", "V"),
        _F("Charging System Voltage", "i16", 6, 0.05, 0, "{:.2f}", "V"),
    ],
    # DD (65276) dash display / fuel level
    0xFEFC: [_F("Fuel Level", "u8", 1, 0.4, 0, "{:.0f}", "%")],
    # EEC3 (65247) engine control 3: SPN 514 nominal friction and SPN 2978
    # estimated parasitic losses are both 1 %/bit with a -125 % offset (the
    # offset is what makes a 0x7D byte read as 0 %). Wire-checked at idle:
    # friction 0x83 = 6 %, parasitic 0x7D = 0 %, desired speed 0x28A0 = 1300 rpm.
    0xFEDF: [
        _F("Nominal Friction", "u8", 0, 1.0, -125, "{:.0f}", "%"),
        _F("Desired Operating Speed", "i16", 1, 0.125, 0, "{:.0f}", "RPM"),
        _F("Estimated Parasitic Losses", "u8", 4, 1.0, -125, "{:.0f}", "%"),
        _F("Exhaust Gas Mass Flow", "i16", 5, 0.2, 0, "{:.1f}", "kg/h"),
    ],
    # Engine Information (65170, EI) - 100 ms, engine-only measurements that no
    # other group carries: SPN 1208 pre-filter oil pressure (4 kPa/bit),
    # SPN 1209 exhaust gas (turbine inlet back) pressure (1/128 kPa/bit,
    # -250 kPa offset), SPN 1210 fuel rack position, SPN 1241 gas mass flow and
    # SPN 1242 instantaneous estimated brake power (0.5 kW/bit). Wire-checked
    # at a warm idle: back pressure 0x9314 = 44.2 kPa, brake power 0x0011 =
    # 8.5 kW; the pre-filter pressure and fuel rack bytes were 0xFF.
    0xFE92: [
        _F("Engine Pre-filter Oil Pressure", "u8", 0, 4.0, 0, "{:.0f}", "kPa"),
        _F("Engine Exhaust Gas Pressure", "i16", 1, 1 / 128.0, -250,
           "{:.1f}", "kPa"),
        _F("Engine Fuel Rack Position", "u8", 3, 0.4, 0, "{:.1f}", "%"),
        _F("Engine Gas Mass Flow Rate 1", "i16", 4, 0.05, 0, "{:.1f}", "kg/h"),
        _F("Estimated Brake Power", "i16", 6, 0.5, 0, "{:.1f}", "kW"),
    ],
    # ERC1 (61440) retarder / engine brake
    0xF000: [
        _F("Actual Retarder Torque", "u8", 1, 1.0, -125, "{:.0f}", "%"),
        _F("Intended Retarder Torque", "u8", 2, 1.0, -125, "{:.0f}", "%"),
        _F("Retarder Driver Demand", "u8", 5, 1.0, -125, "{:.0f}", "%"),
    ],
    # EGF1 (61450) gas flow
    0xF00A: [
        _F("EGR 1 Mass Flow", "i16", 0, 0.05, 0, "{:.1f}", "kg/h"),
        _F("Intake Air Mass Flow", "i16", 2, 0.05, 0, "{:.1f}", "kg/h"),
        _F("EGR 2 Mass Flow", "i16", 4, 0.05, 0, "{:.1f}", "kg/h"),
    ],
    # PTO (65264) power takeoff
    0xFEF0: [
        _F("PTO Oil Temp", "u8", 0, 1.0, -40, "{:.0f}", "\u00b0C"),
        _F("PTO Speed", "i16", 1, 0.125, 0, "{:.0f}", "RPM"),
        _F("PTO Set Speed", "i16", 3, 0.125, 0, "{:.0f}", "RPM"),
    ],
    # Air Supply (65198) air pressures
    0xFEAE: [
        _F("Pneumatic Supply Pressure", "u8", 0, 8.0, 0, "{:.0f}", "kPa"),
        _F("Parking/Trailer Air Pressure", "u8", 1, 8.0, 0, "{:.0f}", "kPa"),
        _F("Service Brake 1 Air Pressure", "u8", 2, 8.0, 0, "{:.0f}", "kPa"),
        _F("Service Brake 2 Air Pressure", "u8", 3, 8.0, 0, "{:.0f}", "kPa"),
        _F("Air Suspension Pressure", "u8", 5, 8.0, 0, "{:.0f}", "kPa"),
    ],
    # Vehicle Hours (65255)
    0xFEE7: [
        _F("Total Vehicle Hours", "i32", 0, 0.05, 0, "{:.1f}", "h"),
        _F("Total PTO Hours", "i32", 4, 0.05, 0, "{:.1f}", "h"),
    ],
    # Turbocharger Information 5 (65175, TCI5): the turbine-OUTLET gas
    # temperature of each turbocharger (SPN 1184-1187), 0.03125 degC/bit with
    # a -273 offset. A single-turbo engine sends turbo 1 and leaves 2-4 not
    # available. Wire-checked on the CAT captures: 0x33EE = 142.4 degC.
    0xFE97: [
        _F("Turbocharger 1 Turbine Outlet Temp", "i16", 0, 0.03125, -273,
           "{:.0f}", "\u00b0C"),
        _F("Turbocharger 2 Turbine Outlet Temp", "i16", 2, 0.03125, -273,
           "{:.0f}", "\u00b0C"),
        _F("Turbocharger 3 Turbine Outlet Temp", "i16", 4, 0.03125, -273,
           "{:.0f}", "\u00b0C"),
        _F("Turbocharger 4 Turbine Outlet Temp", "i16", 6, 0.03125, -273,
           "{:.0f}", "\u00b0C"),
    ],
    # Engine Hours (65253)
    0xFEE5: [
        _F("Total Engine Hours", "i32", 0, 0.05, 0, "{:.1f}", "h"),
        _F("Total Engine Revolutions", "i32", 4, 1000.0, 0, "{:.0f}", "rev"),
    ],
    # High-Resolution Vehicle Distance (65217)
    0xFEC1: [
        _F("Total Vehicle Distance", "i32", 0, 0.005, 0, "{:.1f}", "km"),
        _F("Trip Distance", "i32", 4, 0.005, 0, "{:.1f}", "km"),
    ],
    # Idle Operation (65244)
    0xFEDC: [
        _F("Total Idle Fuel Used", "i32", 0, 0.5, 0, "{:.1f}", "L"),
        _F("Total Idle Hours", "i32", 4, 0.05, 0, "{:.1f}", "h"),
    ],
    # Retarder Configuration (65249)
    0xFEE1: [
        _F("Reference Retarder Torque", "i16", 16, 1.0, 0, "{:.0f}", "Nm"),
    ],
    # Engine Configuration 1 (65251). Byte offsets are J1939-71's own field
    # positions: 1-2 idle speed (SPN 188), 4-5 speed at point 2 - the RATED
    # speed on an engine without a derate (SPN 528), 16-17 high idle (SPN 532),
    # 20-21 reference torque (SPN 544). Wire-checked on a 2024 John Deere 470P:
    # 900 rpm idle, 2000 rpm point 2, 2100 rpm high idle - which is exactly the
    # machine's published rating, i.e. the ENGINE identifies its own rating even
    # when EEC4 (SPN 166/189) is not on the bus at all.
    0xFEE3: [
        _F("Engine Idle Speed", "i16", 0, 0.125, 0, "{:.0f}", "RPM"),
        _F("Engine Speed At Point 2", "i16", 3, 0.125, 0, "{:.0f}", "RPM"),
        _F("Engine Speed At High Idle", "i16", 15, 0.125, 0, "{:.0f}", "RPM"),
        _F("Engine Reference Torque", "i16", 19, 1.0, 0, "{:.0f}", "Nm"),
    ],
    # Engine Fluid Level/Pressure 3 (64961, EFL/P3) - the valve-actuation and
    # EGR pressures. Byte map from the SPN references plus the engine maker's
    # own tables: bytes 1-2 = SPN 2948 intake valve actuation system oil
    # pressure (1/256 MPa/bit = 3.90625 kPa), byte 3 = SPN 3358 EGR 1 intake
    # pressure (2 kPa/bit). Wire-checked on the CAT captures: 0x01F7 = 1965 kPa
    # at a running idle and 0x000C = 47 kPa with the engine stopped; the EGR
    # bytes were 0xFF on that engine.
    0xFDC1: [
        _F("Intake Valve Actuation Oil Pressure", "i16", 0, 3.90625, 0,
           "{:.0f}", "kPa"),
        _F("EGR 1 Intake Pressure", "u8", 2, 2.0, 0, "{:.0f}", "kPa"),
    ],
    # Engine Fluid Level/Pressure 2 (65243, EFL/P2) - the common-rail fuel
    # pressures: injection control pressure and the metering/timing rail
    # pressures, four 2-byte fields at 1/256 MPa (= 3.90625 kPa) per bit
    # (J1939-71 5.2.5.030/.031/.032 and SPN 1349). Wire-checked: rail 1
    # read 0x36ED = 54.9 MPa at a warm idle, and the
    # other three rails were 0xFFFF (not fitted).
    0xFEDB: [
        _F("Injection Control Pressure", "i16", 0, 3.90625, 0, "{:.0f}", "kPa"),
        _F("Injector Metering Rail 1 Pressure", "i16", 2, 3.90625, 0, "{:.0f}",
           "kPa"),
        _F("Injector Timing Rail 1 Pressure", "i16", 4, 3.90625, 0, "{:.0f}",
           "kPa"),
        _F("Injector Metering Rail 2 Pressure", "i16", 6, 3.90625, 0, "{:.0f}",
           "kPa"),
    ],
    # Engine Temperature 2 (65188, ET2): oil temp at a second location, the ECU
    # board temperature, the EGR cooler differential pressure (1/128 kPa with a
    # -250 kPa offset) and the EGR gas temperature. Wire-checked on the 2022
    # Kenworth: ECU 0x27E4 = 46 degC, EGR 0x2B6E = 74 degC, oil temp 0xFFFF.
    0xFEA4: [
        _F("Engine Oil Temperature 2", "i16", 0, 0.03125, -273, "{:.1f}",
           "\u00b0C"),
        _F("ECU Temperature", "i16", 2, 0.03125, -273, "{:.1f}", "\u00b0C"),
        _F("EGR 1 Differential Pressure", "i16", 4, 0.0078125, -250, "{:.1f}",
           "kPa"),
        _F("EGR 1 Temperature", "i16", 6, 0.03125, -273, "{:.1f}", "\u00b0C"),
    ],
    # Turbocharger (65245, TC): lube oil pressure (1 byte, 4 kPa/bit) and rotor
    # speed (2 bytes at offset 1, 4 rpm/bit). Wire-checked: 0x189A = 25,192 rpm
    # on the Kenworth, lube oil pressure 0xFF (not supported by that ECM).
    0xFEDD: [
        _F("Turbocharger Lube Oil Pressure", "u8", 0, 4.0, 0, "{:.0f}", "kPa"),
        _F("Turbocharger 1 Speed", "i16", 1, 4.0, 0, "{:.0f}", "rpm"),
    ],
    # Cab Message 1 (57344, CM1): the only scalar field is the requested fan
    # speed (SPN 986, 0.4 %/bit). The rest of the PGN is 2-bit cab switch
    # requests, which read "not available" on every engine seen so far.
    0xE000: [
        _F("Requested Fan Speed", "u8", 0, 0.4, 0, "{:.0f}", "%"),
    ],
    # Aftertreatment 1 Trip Information (64889, AT1TI)
    0xFD79: [
        _F("DPF Trip Fuel Used", "i32", 0, 0.5, 0, "{:.1f}", "L"),
        _F("Active Regen Time", "i32", 4, 1 / 3600.0, 0, "{:.1f}", "h"),
        _F("Active Regens (trip)", "i32", 12, 1.0, 0, "{:.0f}", ""),
        _F("Passive Regens (trip)", "i32", 20, 1.0, 0, "{:.0f}", ""),
    ],
    # Aftertreatment 1 DEF Tank Info (65110, AT1T1I): byte 1 = SPN 1761 tank
    # level (0.4 %/bit), byte 2 = SPN 3031 tank temperature (1 degC/bit, -40
    # offset), bytes 3-4 = SPN 3517 level in mm. SPN 3517 is not decoded.
    0xFE56: [
        _F("DEF Tank Level", "u8", 0, 0.4, 0, "{:.1f}%", ""),
        _F("DEF Temperature", "u8", 1, 1.0, -40, "{:.0f}", "\u00b0C"),
    ],
    # Aftertreatment 1 DEF Information 1 (64923, AT1DEFI1): the DEF quality
    # group. Byte 1 = SPN 3515 DEF temperature 2 (1 degC/bit, -40 offset),
    # byte 2 = SPN 3516 DEF concentration (0.25 %/bit), byte 3 = SPN 3518 DEF
    # conductivity (one byte, 5 uS/mm per bit).
    0xFD9B: [
        _F("DEF Temperature 2", "u8", 0, 1.0, -40, "{:.0f}", "\u00b0C"),
        _F("DEF Concentration", "u8", 1, 0.25, 0, "{:.2f}", "%"),
        _F("DEF Conductivity", "u8", 2, 5.0, 0, "{:.0f}", "\u00b5S/mm"),
    ],
    # Aftertreatment 1 DOC (64800, A1DOC)
    0xFD20: [
        _F("DOC Inlet Temp", "i16", 0, 0.03125, -273, "{:.0f}", "\u00b0C"),
        _F("DOC Outlet Temp", "i16", 2, 0.03125, -273, "{:.0f}", "\u00b0C"),
        _F("DOC Diff Pressure", "i16", 4, 0.1, 0, "{:.1f}", "kPa"),
    ],
    # Aftertreatment 1 Fuel Control 2 (64869, AT1FC2): SPN 4077 Aftertreatment 1
    # Fuel Pressure 2 at bytes 1-2 (0.1 kPa/bit) and SPN 5456 Aftertreatment 1
    # Hydrocarbon Doser Intake Fuel Temperature at byte 6 (1 degC/bit, -40).
    # Typically sent by the doser controller (SA 0x3D), not the engine.
    0xFD65: [
        _F("AFT Fuel Pressure 2", "i16", 0, 0.1, 0, "{:.1f}", "kPa"),
        _F("HC Doser Intake Temp", "u8", 5, 1.0, -40, "{:.0f}", "\u00b0C"),
    ],
    # Aftertreatment 1 Intake Gas 1 (61454, AT1IG1): the pre-SCR NOx sensor.
    # SPN 3216 Intake NOx, 2 bytes, 0.05 ppm/bit with a -200 ppm offset;
    # SPN 3217 Intake %O2 at bytes 3-4 (0.000514 %/bit, -12 %).
    0xF00E: [
        _F("Aftertreatment 1 Intake NOx", "i16", 0, 0.05, -200, "{:.1f}", "ppm"),
        _F("Aftertreatment 1 Intake O2", "i16", 2, 0.000514, -12, "{:.3f}", "%"),
    ],
    # Aftertreatment 1 Outlet Gas 1 (61455, AT1OG1): the post-SCR NOx sensor.
    # SPN 3226 Outlet NOx (same scaling as 3216), SPN 3227 Outlet %O2.
    0xF00F: [
        _F("Aftertreatment 1 Outlet NOx", "i16", 0, 0.05, -200, "{:.1f}", "ppm"),
        _F("Aftertreatment 1 Outlet O2", "i16", 2, 0.000514, -12, "{:.3f}", "%"),
    ],
    # Aftertreatment 1 SCR temperatures (64830, AT1SC): SPN 4360 SCR catalyst
    # intake gas temperature at bytes 1-2 and SPN 4363 SCR catalyst outlet gas
    # temperature at bytes 4-5 (note the gap at byte 3), 0.03125 degC/bit,
    # -273. Only SCR-equipped engines send this group.
    0xFD3E: [
        _F("SCR Intake Gas Temperature", "i16", 0, 0.03125, -273, "{:.0f}", "\u00b0C"),
        _F("SCR Outlet Gas Temperature", "i16", 3, 0.03125, -273, "{:.0f}", "\u00b0C"),
    ],
    # Aftertreatment 1 Service (64891, AT1S) - SPN 3719/3720 soot/ash load
    0xFD7B: [
        # 0.5 % per bit for both loads (a full byte is 127.5 %). A raw 182
        # on a heavily loaded filter is 91 %, not 182 %.
        _F("DPF Soot Load", "u8", 0, 0.5, 0, "{:.1f}", "%"),
        _F("DPF Ash Load", "u8", 1, 0.5, 0, "{:.1f}", "%"),
    ],
    # Aftertreatment 1 Intake Gas (64948)
    0xFDB4: [
        _F("Exhaust Gas Temperature 1", "i16", 0, 0.03125, -273, "{:.0f}", "\u00b0C"),
        _F("DPF Intake Gas Temperature", "i16", 2, 0.03125, -273, "{:.0f}", "\u00b0C"),
    ],
    # Aftertreatment 1 Outlet Gas (64947)
    0xFDB3: [
        _F("Exhaust Gas Temperature 3", "i16", 0, 0.03125, -273, "{:.0f}", "\u00b0C"),
        _F("DPF Outlet Gas Temperature", "i16", 2, 0.03125, -273, "{:.0f}", "\u00b0C"),
    ],
    # Aftertreatment 1 DPF Pressure (64908)
    0xFD8C: [
        _F("DPF Intake Pressure", "i16", 0, 0.1, 0, "{:.1f}", "kPa"),
        _F("DPF Outlet Pressure", "i16", 2, 0.1, 0, "{:.1f}", "kPa"),
    ],
    # EGR1 (64916): EGR 1 valve position (SPN 27, 0.0025 %/bit). Other fields
    # in the group stay undecoded until their layouts are known.
    0xFD94: [
        _F("EGR 1 Valve Position", "i16", 0, 0.0025, 0, "{:.2f}", "%"),
    ],
    # EGR2 (64765): EGR 2 valve positions and the commanded fuel rail
    # pressure (SPN 5313, 1/256 MPa/bit).
    0xFCFD: [
        _F("EGR 2 Valve Position", "i16", 0, 0.0025, 0, "{:.2f}", "%"),
        _F("EGR 2 Valve 2 Position", "i16", 2, 0.0025, 0, "{:.2f}", "%"),
        _F("Commanded Engine Fuel Rail Pressure", "i16", 4, 3.90625, 0,
           "{:.0f}", "kPa"),
    ],
    # Turbocharger compressor bypass / VGT (64931): VGT actuator position
    # (SPN 641, 0.4 %/bit) plus the bypass commands and positions.
    0xFDA3: [
        _F("Turbocharger Compressor Bypass Actuator 1 Command", "i16", 0,
           0.0025, 0, "{:.2f}", "%"),
        _F("VGT Actuator Position", "u8", 2, 0.4, 0, "{:.1f}", "%"),
        _F("Turbocharger Compressor Bypass Actuator 1 Position", "u8", 3,
           0.4, 0, "{:.1f}", "%"),
        _F("Turbocharger Compressor Bypass Actuator 2 Command", "i16", 4,
           0.0025, 0, "{:.2f}", "%"),
        _F("Desired Turbocharger Compressor Bypass Actuator 1 Position",
           "u8", 6, 0.4, 0, "{:.1f}", "%"),
    ],
    # Throttle valve command (64754): the desired throttle valve position
    # (SPN 5374, 0.4 %/bit). A fuel-cut sample sends 0xFA = 100 %; the other valve/FMI fields stay out (NA or status bits).
    0xFCF2: [
        _F("Desired Throttle Valve 1 Position", "u8", 0, 0.4, 0,
           "{:.1f}", "%"),
    ],
    # Tachograph (TCO1) - wheel/engine speed.
    0xFE6C: [
        _F("Vehicle Speed (Tachograph)", "i16", 0, 1 / 256.0, 0, "{:.1f}", "km/h"),
        _F("Engine Speed (Tachograph)", "i16", 2, 0.125, 0, "{:.0f}", "RPM"),
    ],
    # ETC8 (61452) transmission: torque-converter ratio + clutch/converter
    # input speed (J1939-71: bytes 1-2 SPN 3030, bytes 3-4 SPN 5052).
    0xF00C: [
        _F("Torque Converter Ratio", "i16", 0, 0.001, 0, "{:.3f}", ""),
        _F("Clutch/Converter Input Speed", "i16", 2, 0.125, 0, "{:.0f}", "RPM"),
    ],
    # AT1AC1 (64927) aftertreatment 1 air control (J1939-71: 16-bit air
    # pressures, 0.1 kPa/bit).
    0xFD9F: [
        _F("AFT Supply Air Pressure", "i16", 0, 0.1, 0, "{:.1f}", "kPa"),
        _F("AFT Purge Air Pressure", "i16", 2, 0.1, 0, "{:.1f}", "kPa"),
        _F("AFT Air Pressure Control", "i16", 4, 0.1, 0, "{:.1f}", "kPa"),
    ],
    # AT2IMG (64943) aftertreatment 2 intermediate gas (bank 2).
    0xFDAF: [
        _F("Exhaust Gas Temperature 2 (bank 2)", "i16", 0, 0.03125, -273,
           "{:.0f}", "\u00b0C"),
        _F("DPF Intermediate Gas Temperature (bank 2)", "i16", 2, 0.03125,
           -273, "{:.0f}", "\u00b0C"),
        _F("DPF Differential Pressure (bank 2)", "i16", 4, 0.1, 0,
           "{:.1f}", "kPa"),
    ],
    # AT2OG2 (64944) aftertreatment 2 outlet gas (bank 2).
    0xFDB0: [
        _F("Exhaust Gas Temperature 3 (bank 2)", "i16", 0, 0.03125, -273,
           "{:.0f}", "\u00b0C"),
        _F("DPF Outlet Gas Temperature (bank 2)", "i16", 2, 0.03125, -273,
           "{:.0f}", "\u00b0C"),
    ],
    # ACC1 (65135) adaptive cruise: forward-vehicle and set speeds (1 km/h/bit).
    # The SPN 1587 distance scale is unknown, so that field is not decoded.
    0xFE6F: [
        _F("Speed of Forward Vehicle", "u8", 0, 1.0, 0, "{:.0f}", "km/h"),
        _F("Adaptive Cruise Set Speed", "u8", 2, 1.0, 0, "{:.0f}", "km/h"),
    ],
    # FD (65213) fan drive.
    0xFEBD: [
        _F("Estimated Fan Speed", "u8", 0, 0.4, 0, "{:.0f}", "%"),
        _F("Fan Speed", "i16", 2, 0.125, 0, "{:.0f}", "RPM"),
    ],
    # TFAC (61466) engine throttle / fuel actuator control command
    # (J1939-71: bytes 1-2 SPN 3464, 3-4 SPN 3465, 5-6 SPN 633, 7-8 SPN 1244;
    # actuator command SLOT 0.0025 %/bit).
    0xF01A: [
        _F("Throttle Actuator 1 Command", "i16", 0, 0.0025, 0, "{:.1f}", "%"),
        _F("Throttle Actuator 2 Command", "i16", 2, 0.0025, 0, "{:.1f}", "%"),
        _F("Fuel Actuator 1 Command", "i16", 4, 0.0025, 0, "{:.1f}", "%"),
        _F("Fuel Actuator 2 Command", "i16", 6, 0.0025, 0, "{:.1f}", "%"),
    ],
    # IC2 (64976) inlet/exhaust conditions 2: air filter 2/3/4 differential
    # pressures (J1939-71: SPN 2809/2810/2811, same 0.05 kPa/bit SLOT as IC1).
    0xFDD0: [
        _F("Air Filter 2 Differential Pressure", "u8", 0, 0.05, 0, "{:.1f}", "kPa"),
        _F("Air Filter 3 Differential Pressure", "u8", 1, 0.05, 0, "{:.1f}", "kPa"),
        _F("Air Filter 4 Differential Pressure", "u8", 2, 0.05, 0, "{:.1f}", "kPa"),
    ],
    # ET3 (65129) engine temperature 3 - high-resolution temps, all 2-byte
    # 0.03125 C/bit, -273 C offset (J1939-71: SPN 1636/1637/2986/2630).
    0xFE69: [
        _F("Intake Manifold Air Temperature (high-res)", "i16", 0, 0.03125,
           -273, "{:.1f}", "\u00b0C"),
        _F("Engine Coolant Temperature (high-res)", "i16", 2, 0.03125,
           -273, "{:.1f}", "\u00b0C"),
        _F("Intake Valve Actuation Oil Temperature", "i16", 4, 0.03125,
           -273, "{:.1f}", "\u00b0C"),
        _F("Charge Air Cooler Outlet Temperature", "i16", 6, 0.03125,
           -273, "{:.1f}", "\u00b0C"),
    ],
    # TCW (65174) turbocharger wastegate: wastegate drives 1-4 (SPN 1188-1191,
    # one byte, 0.4 %/bit). The SPN 1192 actuator air-pressure scale is
    # unknown, so that field is not decoded.
    0xFE96: [
        _F("Turbocharger 1 Wastegate Drive", "u8", 0, 0.4, 0, "{:.1f}", "%"),
        _F("Turbocharger 2 Wastegate Drive", "u8", 1, 0.4, 0, "{:.1f}", "%"),
        _F("Turbocharger 3 Wastegate Drive", "u8", 2, 0.4, 0, "{:.1f}", "%"),
        _F("Turbocharger 4 Wastegate Drive", "u8", 3, 0.4, 0, "{:.1f}", "%"),
    ],
    # EEC4 (65214) rated engine power/speed. J1939-71: SPN 166 is
    # 0.5 kW/bit (0-32,127.5 kW), SPN 189 the standard 0.125 rpm/bit speed SLOT.
    0xFEBE: [
        _F("Rated Engine Power", "i16", 0, 0.5, 0, "{:.1f}", "kW"),
        _F("Rated Engine Speed", "i16", 2, 0.125, 0, "{:.0f}", "RPM"),
    ],
}


# DPF regen inhibit reasons (SPN 3703-3711) in PGN 64892 (DPFC1). Each is a
# packed 2-bit field: 00 = not inhibiting, 01 = inhibiting, 1x = not available.
# (spn, byte_index, bit_shift, label); byte 3 (index 2) holds 3702 at bits 1-2
# then 3703 at bits 3-4; bytes 4-5 (indices 3-4) hold 3704-3711 two per byte.
_DPF_INHIBIT_REASONS = (
    (3703, 2, 2, "Inhibit switch"),
    (3704, 3, 0, "Clutch disengaged"),
    (3705, 3, 2, "Service brake active"),
    (3706, 3, 4, "PTO active"),
    (3707, 3, 6, "Accelerator pedal"),
    (3708, 4, 0, "System fault"),
    (3709, 4, 2, "Engine speed"),
    (3710, 4, 4, "Parking brake not set"),
    (3711, 4, 6, "Low exhaust temperature"),
)


def _dpf_inhibit_reasons(data: bytes) -> list:
    """Labels of the DPF regen inhibit reasons whose 2-bit field is 01 (active),
    from PGN 64892 DPFC1 bytes 3-5."""
    return [label for _spn, byte, shift, label in _DPF_INHIBIT_REASONS
            if byte < len(data) and ((data[byte] >> shift) & 0x3) == 1]


# =============================================================================
# Custom / bit / status / conditional handlers
# =============================================================================

def _h_etc2(data: bytes) -> list:
    # ETC2 (61445) gear
    out = []
    if len(data) >= 4:
        out.append(("Selected Gear", _gear_name(data[0]), ""))
        out.append(("Current Gear", _gear_name(data[3]), ""))
        _add(out, "Actual Gear Ratio", _i16(data, 1), 0.001, 0, "{:.3f}", "")
    return out


def _h_ccvs1(data: bytes) -> list:
    # CCVS1 (65265) road speed / cruise
    out = []
    if len(data) >= 8:
        _add(out, "Wheel-Based Vehicle Speed", _i16(data, 1), 1 / 256.0, 0,
             "{:.1f}", "km/h")
        _add(out, "Cruise Control Set Speed", _u8(data, 6), 1.0, 0, "{:.0f}", "km/h")
        _add_status(out, "Cruise Brake Switch", (data[7] >> 0) & 0x3, "Off", "On")
        # Byte 1 bits 3-4 (SPN 70) per J1939-71. Plenty of engines leave this
        # field "not available" and enforce the condition themselves; a clean
        # On/Off reading is what a pre-flight may act on.
        _add_status(out, "Parking Brake Switch", (data[0] >> 2) & 0x3,
                    "Off", "On")
    return out


def _h_ic1(data: bytes) -> list:
    # IC1 (65270) inlet/exhaust. An ABSOLUTE manifold pressure of 0 kPa is not a
    # physical reading: the ECM leaves the field unpopulated; drop it.
    # (Old gate: 7 bytes.)
    out = []
    if len(data) >= 7:
        _add(out, "Particulate Trap Inlet Pressure", _u8(data, 0), 0.5, 0, "{:.1f}", "kPa")
        map_raw = _u8(data, 1)
        if map_raw:
            _add(out, "Intake Manifold Pressure", map_raw, 2.0, 0, "{:.0f}", "kPa")
        _add(out, "Intake Manifold Temperature", _u8(data, 2), 1.0, -40, "{:.0f}", "\u00b0C")
        _add(out, "Air Inlet Pressure", _u8(data, 3), 2.0, 0, "{:.0f}", "kPa")
        _add(out, "Air Filter Differential Pressure", _u8(data, 4), 0.05, 0, "{:.1f}", "kPa")
        _add(out, "Exhaust Gas Temperature", _i16(data, 5), 0.03125, -273, "{:.0f}", "\u00b0C")
    return out


def _h_ebc1(data: bytes) -> list:
    # EBC1 (61441) brakes/ABS
    out = []
    if len(data) >= 6:
        b0, b5, b3 = data[0], data[5], data[3]
        _add_status(out, "ASR Engine Control", (b0 >> 0) & 0x3)
        _add_status(out, "ASR Brake Control", (b0 >> 2) & 0x3)
        _add_status(out, "ABS Active", (b0 >> 4) & 0x3, "Passive", "Active")
        _add_status(out, "Brake Pedal Switch", (b0 >> 6) & 0x3, "Released", "Applied")
        _add(out, "Brake Pedal Position", _u8(data, 1), 0.4, 0, "{:.1f}", "%")
        _add_status(out, "ABS Fully Operational", (b5 >> 0) & 0x3, "No", "Yes")
        _add_status(out, "EBS Red Warning", (b5 >> 2) & 0x3)
        _add_status(out, "EBS Amber Warning", (b5 >> 4) & 0x3)
        out.append(("Trailer ABS Status",
                    {0: "Not active", 1: "Active", 2: "Reserved",
                     3: "Not available"}.get(b3 & 0x3, "?"), ""))
        _add_status(out, "Trailer ABS Warning", (b3 >> 2) & 0x3)
    return out


def _h_wheel(data: bytes) -> list:
    # Wheel Speed Info (65215). Front-axle speed base + relative per-wheel terms.
    out = []
    if len(data) >= 2:
        front_raw = _i16(data, 0)
        if front_raw is not None:
            base = front_raw / 256.0
            out.append(("Front Axle Speed", f"{base:.1f}", "km/h"))
            if len(data) >= 8:
                for name, i in (("Wheel Speed FL", 2), ("Wheel Speed FR", 3),
                                ("Wheel Speed R1L", 4), ("Wheel Speed R1R", 5),
                                ("Wheel Speed R2L", 6), ("Wheel Speed R2R", 7)):
                    b = data[i]
                    if b >= 0xFE:
                        continue
                    out.append((name, f"{base + b / 16.0 - 7.8125:.1f}", "km/h"))
    return out


def _h_tc1(data: bytes) -> list:
    # TC1 (256) transmission control / request
    out = []
    if len(data) >= 2:
        b0 = data[0]
        _add_status(out, "Gear Shift Inhibit", (b0 >> 0) & 0x3, "No", "Yes")
        _add_status(out, "Torque Conv. Lockup Disable", (b0 >> 2) & 0x3, "No", "Yes")
        _add_status(out, "Driveline Disengage", (b0 >> 4) & 0x3, "No", "Yes")
        _add(out, "Requested Clutch Slip", _u8(data, 1), 0.4, 0, "{:.1f}", "%")
    return out


def _h_at1fc1(data: bytes) -> list:
    # AT1FC1 - Aftertreatment 1 Fuel Control 1 (64929), 8 bytes. Fields decoded
    # here, per J1939-71:
    #   bytes 1-2  SPN 3480 Aftertreatment 1 Fuel Pressure 1, 0.1 kPa/bit
    #   bytes 3-4  SPN 3481 Aftertreatment 1 Fuel Rate, 0.05 L/h/bit
    #   byte  7    SPN 3483 Aftertreatment 1 Regeneration Status, bits 5-6
    # (The earlier "64785" in this comment was a 0xFD11/0xFDA1 transposition -
    # 64785 is a NOx-sensor correction-data PGN, not this one.)
    #
    # MORE THAN ONE MODULE publishes this group, each populating the fields it
    # owns: on a Navistar/International truck the engine ECM (SA 0x00) leaves
    # bytes 1-2 unavailable and reports only the regeneration status, while the
    # urea/fuel doser controller (SA 0x3D) carries the pressure. Decode per
    # frame and per module; never assume one source fills every field.
    out = []
    if len(data) >= 8:
        _add_status(out, "DPF Regeneration", (data[6] >> 4) & 0x3, "Inactive", "Active")
        _add(out, "DPF Dosing Fuel Rate", _i16(data, 2), 0.05, 0, "{:.2f}", "L/h")
        _add(out, "DPF Dosing Fuel Pressure", _i16(data, 0), 0.1, 0, "{:.1f}", "kPa")
    return out


def _h_dpfc1(data: bytes) -> list:
    # DPFC1 (64892) DPF regen status/inhibit
    out = []
    if len(data) >= 3:
        b0, b1, b2 = data[0], data[1], data[2]
        out.append(("DPF Regen Lamp Command",
                    {0: "Off", 1: "On (solid)", 4: "Fast blink",
                     7: "Not available"}.get(b0 & 0x7, "Reserved"), ""))
        _add_status(out, "Passive Regeneration", b1 & 0x3, "Inactive", "Active")
        out.append(("Active Regeneration",
                    {0: "Not active", 1: "Active", 2: "Regeneration needed",
                     3: "Not available"}.get((b1 >> 2) & 0x3, "?"), ""))
        dpf = (b1 >> 4) & 0x7
        if dpf != 0x7:
            out.append(("DPF Status", {0: "Level 0 (clean)", 1: "Level 1",
                                       2: "Level 2", 3: "Level 3", 4: "Level 4",
                                       5: "Level 5"}.get(dpf, f"Level {dpf}"), ""))
        _add_status(out, "Regeneration Inhibited", b2 & 0x3, "No", "Yes")
        active = {0: "Not active", 1: "Active", 2: "Regeneration needed",
                  3: "Not available"}.get((b1 >> 2) & 0x3, "")
        if (b2 & 0x3) == 1:
            reasons = _dpf_inhibit_reasons(data)
            if not reasons and active == "Active":
                # The status stays "inhibited" while the burn runs: no
                # further request is being taken, one is already in progress.
                reasons = ["a regeneration is already active"]
            out.append(("Regen Inhibit Reason",
                        "; ".join(reasons) if reasons
                        else "Inhibited (reason not reported)", ""))
    return out


def _h_fdb2(data: bytes) -> list:
    # AT1 Intermediate Gas (64946): EGT2, DPF intermediate gas temp, diff pressure
    out = []
    if len(data) >= 4:
        _add(out, "Exhaust Gas Temperature 2", _i16(data, 0), 0.03125, -273,
             "{:.0f}", "\u00b0C")
        _add(out, "DPF Intermediate Gas Temperature", _i16(data, 2), 0.03125,
             -273, "{:.0f}", "\u00b0C")
        if len(data) >= 6:
            _add(out, "DPF Differential Pressure", _i16(data, 4), 0.1, 0,
                 "{:.1f}", "kPa")
    return out


def _h_etc7(data: bytes) -> list:
    # ETC7 (65226) transmission indicator/status
    out = []
    if len(data) >= 6:
        _add_status(out, "Trans Service Indicator", (data[0] >> 2) & 0x3)
        _add_status(out, "Trans Warning Indicator", (data[5] >> 2) & 0x3)
        _add_status(out, "Shift Inhibit", (data[1] >> 6) & 0x3, "No", "Yes")
    return out


def _h_brakes1(data: bytes) -> list:
    # Brakes 1 (65266? 0xFEFA) air pressures + parking brake
    out = []
    if len(data) >= 4:
        _add(out, "Brake Application Pressure", _u8(data, 0), 4.0, 0, "{:.0f}", "kPa")
        _add(out, "Brake Primary Pressure", _u8(data, 1), 4.0, 0, "{:.0f}", "kPa")
        _add(out, "Brake Secondary Pressure", _u8(data, 2), 4.0, 0, "{:.0f}", "kPa")
        _add_status(out, "Parking Brake", (data[3] >> 0) & 0x3, "Released", "Applied")
    return out


def _h_shutdown(data: bytes) -> list:
    # Shutdown (65252). (Old gate: 8 bytes.)
    out = []
    if len(data) >= 8:
        _add_status(out, "Engine Protection Shutdown", (_u8(data, 1) or 0) >> 1,
                    "Has not shutdown", "Has shutdown engine")
    return out


# SPN 3543 Engine Operating State (J1939-71): the named bit patterns.
_EOI_STATES = {
    0: "Stopped", 1: "Pre-Start", 2: "Starting", 3: "Warm-Up",
    4: "Running", 5: "Cool-Down", 6: "Stopping", 7: "Post-Run",
}


def _h_eoi(data: bytes) -> list:
    # Engine Operating Information (64914, EOI1). The useful part is a state
    # machine, not measurements: byte 1 low nibble = operating state (0-13),
    # bytes 2-3 = seconds remaining in that state (1 s/bit), byte 8 = derate
    # request (0.4 %/bit). The other 14 fields are 2-bit on/off control
    # requests (fuel primer, block preheater, ...) and read "not available".
    # The state is a named bit pattern (SPN 3543), not a number to show raw.
    # Wire-checked: the Kenworth counted down 0x012A = 298 s, then 297 s; an
    # idling Cummins sent 0xF4 = state 4 (Running).
    out = []
    if not data:
        return out
    state = data[0] & 0x0F
    if state <= 13:
        out.append(("Engine Operating State", _EOI_STATES.get(
            state, "Assigned #%d" % state), ""))
    if len(data) >= 3:
        secs = _i16(data, 1)
        if secs is not None:
            out.append(("Engine Operating State Remaining", "%d" % secs, "s"))
    if len(data) >= 8:
        derate = _u8(data, 7)
        if derate is not None:
            out.append(("Engine Derate Request", "%.0f" % (derate * 0.4), "%"))
    return out


def _h_weight(data: bytes) -> list:
    # Vehicle Weight / Carrying (65258)
    out = []
    if len(data) >= 8:
        axle = data[0] & 0xF
        if axle != 0xF:
            out.append(("Axle Location", f"{axle}", ""))
        _add(out, "Vehicle Weight", _i32(data, 1), 1000.0, 0, "{:.0f}", "kg")
    return out


# PGN -> custom handler (for bit/status/conditional logic).
_SPECIAL: dict[int, Callable[[bytes], list]] = {
    0xF005: _h_etc2,      # ETC2 gear
    0xFEF1: _h_ccvs1,     # CCVS1 cruise/road speed
    0xFEF6: _h_ic1,       # IC1 inlet/exhaust (drop 0-kPa MAP)
    0xF001: _h_ebc1,      # EBC1 brakes/ABS
    0xFEBF: _h_wheel,     # wheel speeds
    0x00100: _h_tc1,      # TC1 transmission control
    0xFDA1: _h_at1fc1,    # AT1FC1 DPF dosing
    0xFD7C: _h_dpfc1,     # DPFC1 DPF regen status
    0xFDB2: _h_fdb2,      # AT1 intermediate gas
    0xFE4A: _h_etc7,      # ETC7 indicators
    0xFEFA: _h_brakes1,   # Brakes 1
    0xFEE4: _h_shutdown,  # Shutdown
    0xFEEA: _h_weight,    # Vehicle weight
    0xFD92: _h_eoi,       # EOI1 engine operating state / countdown / derate
}


# Minimum payload length per PGN before ANY of its fields decode - the
# exact gates the pre-refactor per-PGN handlers used (restored verbatim from
# the old code so short/truncated frames behave identically), with 8 for the
# PGNs added since (all standard 8-byte broadcast groups). Multipacket groups
# (AT1TI 0xFD79: 24, EC1 0xFEE3: 21, RC 0xFEE1: 18) only decode once the
# transport protocol delivers their full payload.
PGN_MIN_LEN: dict[int, int] = {
    0x00100: 2, 0xF000: 6, 0xF001: 6, 0xF002: 7, 0xF003: 3, 0xF004: 6,
    0xF005: 4, 0xF00A: 6, 0xF00C: 8, 0xF00E: 4, 0xF00F: 4, 0xF01A: 8,
    0xFDA3: 8, 0xFCF2: 8,
    0xFD20: 6, 0xFD3E: 5, 0xFD65: 6,
    0xFD79: 24, 0xFD7B: 2, 0xFD7C: 3, 0xFD8C: 4, 0xFD94: 8, 0xFD95: 8,
    0xFCFD: 8,
    0xFD9F: 8, 0xFDA1: 8, 0xFDAF: 8, 0xFDB0: 8, 0xFDB2: 4, 0xFDB3: 4,
    0xFDB4: 4, 0xFDC1: 3, 0xFDD0: 8, 0xFE4A: 6, 0xFE56: 8, 0xFE69: 8,
    0xFE92: 8, 0xFE96: 8, 0xFE97: 2, 0xFE9A: 2, 0xFEAE: 6, 0xFEBD: 8,
    0xFEBE: 8,
    0xFEBF: 2, 0xFEC1: 8, 0xFEDC: 8, 0xFEDF: 6, 0xFEE1: 18, 0xFEE3: 21,
    0xFEE4: 8, 0xFEE5: 8, 0xFEE7: 8, 0xFEE9: 8, 0xFEEA: 8, 0xFEEE: 5,
    0xFEEF: 4, 0xFEF0: 4, 0xFEF1: 8, 0xFEF2: 7, 0xFEF5: 5, 0xFEF6: 7,
    0xFEF7: 8, 0xFEF8: 6, 0xFEFA: 4, 0xFEFC: 2, 0xFE6C: 8, 0xFE6F: 8,
}


def decode_live(pgn: int, data: bytes) -> list[tuple[str, str, str]]:
    """Return ``[(name, value, unit), ...]`` for a known live-data PGN."""
    if data and all(b == 0xFF for b in data):
        return []

    handler = _SPECIAL.get(pgn)
    if handler is not None:
        return handler(data)

    if len(data) < PGN_MIN_LEN.get(pgn, 8):
        return []

    out: list[tuple[str, str, str]] = []
    for field in PGN_FIELDS.get(pgn, ()):
        r = field(data)
        if r:
            out.append(r)
    return out


# Common live-data PGN -> human name. Used for labelling raw/source traffic.
PGN_NAMES = {
    0xF000: "Electronic Retarder Controller 1 (ERC1)",
    0xF001: "Electronic Brake Controller 1 (EBC1)",
    0xF002: "Electronic Transmission Controller 1 (ETC1)",
    0xF003: "Electronic Engine Controller 2 (EEC2)",
    0xF004: "Electronic Engine Controller 1 (EEC1)",
    0xF005: "Electronic Transmission Controller 2 (ETC2)",
    0xF00C: "Electronic Transmission Controller 8 (ETC8)",
    0xFD94: "Engine Gas Recirculation 1 (EGR1)",
    0xFCFD: "Engine Gas Recirculation 2 (EGR2)",
    0xF00E: "Aftertreatment 1 Intake Gas",
    0xFDA3: "Turbocharger Compressor Bypass / VGT Command",
    0xFCF2: "Throttle Valve Command",
    0xFD9F: "Aftertreatment 1 Air Control 1 (AT1AC1)",
    0xFDAF: "Aftertreatment 2 Intermediate Gas (AT2IMG)",
    0xFDB0: "Aftertreatment 2 Outlet Gas 2 (AT2OG2)",
    0xFE6C: "Tachograph (TCO1)",
    0xFE6F: "Adaptive Cruise Control 1 (ACC1)",
    0xFEBD: "Fan Drive (FD)",
    0xFEBE: "Electronic Engine Controller 4 (EEC4)",
    0xF01A: "Engine Throttle / Fuel Actuator Control (TFAC)",
    0xFDD0: "Inlet/Exhaust Conditions 2 (IC2)",
    0xFE69: "Engine Temperature 3 (ET3)",
    0xFE96: "Turbocharger Wastegate (TCW)",
    0xFEEE: "Engine Temperature 1 (ET1)",
    0xFEEF: "Engine Fluid Level / Pressure 1 (EFL/P1)",
    0xFEF0: "Power Takeoff Information (PTO)",
    0xFEF1: "Cruise Control / Vehicle Speed 1 (CCVS1)",
    0xFEF2: "Fuel Economy (LFE)",
    0xFEF5: "Ambient Conditions (AMB)",
    0xFEE9: "Fuel Consumption (LFC/total fuel used)",
    0xFEF6: "Inlet/Exhaust Conditions 1 (IC1)",
    0xFEF7: "Vehicle Electrical Power 1 (VEP1)",
    0xFEF8: "Transmission Fluids 1 (TF)",
    0xFE4A: "Electronic Transmission Controller 7 (ETC7)",
    0xFE9A: "Turbocharger Information (TCI)",
    0x00100: "Transmission Control 1 (TC1)",
    0xFE56: "Aftertreatment 1 DEF Tank Info",
    0xFD9B: "Aftertreatment 1 DEF Info 1",
    0xF00A: "Engine Gas Flow Rate (EGF1)",
    0xFEBF: "Wheel Speed Information",
    0xFD20: "Aftertreatment 1 DOC (Diesel Oxidation Catalyst)",
    0xFD65: "Aftertreatment 1 Fuel Control 2",
    0xFD79: "Aftertreatment 1 Trip Information (AT1TI)",
    0xFD7B: "Aftertreatment 1 Service / DPF load",
    0xFD7C: "Aftertreatment 1 DPF Control (DPFC1)",
    0xFDB2: "Aftertreatment 1 Intermediate Gas",
    0xFD8C: "Aftertreatment 1 Diesel Particulate Filter Pressure",
    0xFDB3: "Aftertreatment 1 Outlet Gas",
    0xFDB4: "Aftertreatment 1 Intake Gas",
    0xFDA1: "Aftertreatment 1 Fuel Control 1 (DPF dosing)",
    0xFEE1: "Retarder Configuration (RC)",
    0xFEE3: "Engine Configuration 1 (EC1)",
    0xFEE4: "Shutdown",
    0xFEE5: "Engine Hours, Revolutions",
    0xFEE7: "Vehicle Hours",
    0xFEC1: "High Resolution Vehicle Distance (VDHR)",
    0xFEDC: "Idle Operation (total idle hours/fuel)",
    0xFEEA: "Vehicle Weight",
    0xFEAE: "Air Supply Pressure",
    0xFEFA: "Brakes 1",
}


def pgn_name(pgn: int) -> str:
    return PGN_NAMES.get(pgn, f"PGN 0x{pgn:05X}")
