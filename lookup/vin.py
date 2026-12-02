"""OpenTruck - the VIN system: on-highway vehicle identity, its own resolver.

Decodes the standardised, public parts of an on-highway 17-character VIN:

  * World Manufacturer Identifier (positions 1-3) -> vehicle make.
  * Model year (position 10), using the "7th-position rule" to pick the
    1980-2009 vs 2010-2039 cycle.
  * Engine model, from the NHTSA vPIC VIN-descriptor patterns (the engine a
    VIN was built with, e.g. "DT466/Maxxforce DT").

This is the VIN counterpart of ``lookup/pin.py`` (off-highway machines) and,
like it, decodes ONE identifier system and never the other. On-highway
vehicles carry a VIN (ISO 3779 / NHTSA 49 CFR 565) whose first three
characters are a WMI; off-highway machines (construction, mining, agriculture)
carry a PIN (ISO 10261) whose first three characters are a World Manufacturer
Code (WMC) issued by AEM (SAE issues the ORV sister list). A PIN is also 17
characters and structurally parallel to a VIN, which is why the shared
positional rules here (`model_year()`) apply to both - but every MACHINE byte
lives in the PIN system, never in this file.

The two registries are NOT interchangeable and can collide (e.g. "1XP" is
Peterbilt on-highway but also a Deere WMC), so they live in separate generated
tables - the on-highway `vin_wmi.py` here and the off-highway
`lookup/pin_wmc.py` in the PIN system - and are chosen by context:
`ident_make(machine=True)` prefers the WMC (a machine bus - see
reader.Session.is_machine_bus), otherwise the WMI. The J1939 NAME
manufacturer code (see `manufacturers.py`) stays the authoritative identifier
when an ECU claims it; these tables are the frame-stamped fallback.

WHICH SYSTEM ANSWERS IS NOT DECIDED IN THIS FILE (nor in lookup/pin.py) - the
decision sits one layer up, so that neither resolver has to know the other:

  reader.Session.is_machine_bus()  the evidence: 13-character identifier,
                                   a WMC that is not a WMI, >=2 machine-maker
                                   NAME claims, industry group as the last hint
  reader.Session.vehicle_ident()   the label the UI shows: ("PIN", value) or
                                   ("VIN", value)
  manufacturers.ident_make()       the ONLY bridge between the two registries:
                                   positions 1-3 -> maker, machine=True reads
                                   the WMC, otherwise the WMI
  app.py                           the cascade: on a machine bus it asks
                                   lookup/pin.py, otherwise THIS module; the
                                   panel and the PDF report both go through it

Read that way: a truck VIN is answered by `wmi_make()` / `engine_model_for_vin()`
here, a machine PIN by `pin.machine_ident()` / `pin.model_engine()` there, and
`ident_make()` is the one function that may look at both.

Everything is OFFLINE: no network requests (owner decision 2026-11-15). The
tables are generated from public sources by the project's table generator:

  vin_wmi.py            NHTSA vPIC standalone database (public domain)
  vin_engine_models.py  NHTSA vPIC element-18 "Engine Model" patterns

The off-highway world-code registry is NOT here: it is the PIN system's own
table (`lookup/pin_wmc.py`), used through `lookup/pin.py`.
"""
import re
from datetime import date
from typing import Optional

from lookup.vin_wmi import WMI_NAMES      # generated: WMI -> make
from lookup.patterns import class_chars, keys_match
# Curated (not generated): machine world codes, the PIN model-block rule and
# the model -> engine map. Small on purpose - see the module docstring there.
from lookup.vin_engine_models import (ENGINE_SCHEMAS, MODEL_SCHEMAS,
                                      SERIES_SCHEMAS, CYLINDERS_SCHEMAS,
                                      DISPLACEMENT_SCHEMAS, FUEL_SCHEMAS,
                                      WMI_SCHEMAS, MIN_MODEL_YEAR)

# Model-year code (position 10) -> offset from the cycle start. The code
# sequence skips I, O, Q, U and Z (30 codes = 21 letters + digits 1..9).
_YEAR_OFFSET = {
    "A": 0, "B": 1, "C": 2, "D": 3, "E": 4, "F": 5, "G": 6, "H": 7,
    "J": 8, "K": 9, "L": 10, "M": 11, "N": 12, "P": 13, "R": 14, "S": 15,
    "T": 16, "V": 17, "W": 18, "X": 19, "Y": 20,
    "1": 21, "2": 22, "3": 23, "4": 24, "5": 25, "6": 26, "7": 27,
    "8": 28, "9": 29,
}


def wmi_make(vin: str) -> Optional[str]:
    """Make from a VIN's first three characters (WMI only).

    On-highway only by design: the off-highway world manufacturer registry lives
    in the PIN system (lookup/pin_wmc.py) and is reached through lookup/pin.py.
    """
    if len(vin) >= 3:
        return WMI_NAMES.get(vin[:3].upper())
    return None


def model_year(vin: str) -> Optional[int]:
    """Model year from VIN position 10, or None if it can't be determined.

    Uses the 7th-position rule first: numeric position 7 -> 1980-2009 cycle,
    else 2010-2039 cycle. The rule is a passenger-car convention and fails on
    heavy trucks (a 2007 Sterling 2FZACGCT37AY10461 has a letter at position 7
    and would land in 2037). When the WMI has vPIC schema year ranges (the
    offline engine/model tables) and the heuristic year falls outside every
    range while the other 30-year-cycle year does not, use the covered year.
    That keeps the documented rule for cars and corrects pre-2010 trucks.

    The generated tables cover model years >= MIN_MODEL_YEAR (2001), so a
    pre-2001 VIN must never be shifted forward into that window: the cycle
    swap only applies when the heuristic year itself is >= MIN_MODEL_YEAR.
    For an out-of-scope VIN whose heuristic year is in the future (a letter
    at position 7 on an old truck), the plausible past year is returned.
    """
    if len(vin) < 10:
        return None
    code = vin[9].upper()
    if code not in _YEAR_OFFSET:
        return None
    base = 1980 if (len(vin) >= 7 and vin[6].isdigit()) else 2010
    year = base + _YEAR_OFFSET[code]
    ranges = WMI_SCHEMAS.get(vin[:3].upper())
    if ranges:
        if any(a <= year <= b for _vs, a, b in ranges):
            return year
        alt = year + 30 if year < 2010 else year - 30
        if (year >= MIN_MODEL_YEAR
                and any(a <= alt <= b for _vs, a, b in ranges)):
            return alt
        # Out of scope (pre-2001 or beyond the table): never show a year
        # past the next model year when the other cycle is plausible.
        latest = date.today().year + 1
        if year > latest >= alt:
            return alt
    return year


def _schema_value(vin: str, year: Optional[int], table) -> Optional[str]:
    """First value from a vPIC schema table that matches ``vin`` (exact chain)."""
    vin = (vin or "").strip().upper()
    if len(vin) < 8:
        return None
    yr = year if year is not None else model_year(vin)
    if yr is None:
        return None
    for schema_id, year_from, year_to in WMI_SCHEMAS.get(vin[:3], ()):
        if not (year_from <= yr <= year_to):
            continue
        for keys, value in table.get(schema_id, ()):
            if keys_match(keys, vin[3:]):
                return value
    return None


def engine_model_for_vin(vin: str, year: Optional[int] = None) -> Optional[str]:
    """Engine model the VIN was built with (vPIC pattern chain), or None.

    WMI + model year select candidate vPIC VIN schemas; each schema's
    pattern rows are a key over VIN positions 4+ ('*' = any) whose value is
    the engine model name (e.g. "DT466/Maxxforce DT"). Exact-match chain,
    first match wins; a VIN whose pattern has no engine declared (common for
    heavy chassis) yields None and the caller keeps the ECM's own CI string.
    """
    return _schema_value(vin, year, ENGINE_SCHEMAS)


def engine_spec_for_vin(vin: str,
                        year: Optional[int] = None) -> Optional[str]:
    """Engine description from vPIC's displacement/cylinders/fuel patterns.

    Works whenever the VIN schema carries the data, whether or not it also
    declares an engine MODEL (heavy chassis often declare no model at all -
    the 2008 F-750 has zero Engine-Model rows in vPIC). Turns "6.7 L,
    6 cylinders, Diesel" into "6.7 L 6-cyl diesel"; the panel shows it as
    context beside the engine name and never as a guess.
    """
    disp = _schema_value(vin, year, DISPLACEMENT_SCHEMAS)
    cyl = _schema_value(vin, year, CYLINDERS_SCHEMAS)
    fuel = _schema_value(vin, year, FUEL_SCHEMAS) or ""
    if not (disp or cyl):
        return None          # fuel alone ("diesel") says nothing - keep CI
    parts = []
    if disp:
        try:                 # vPIC stores '6.40' and '15' as strings
            disp = f"{float(disp):g}"
        except (TypeError, ValueError):
            pass
        parts.append(f"{disp} L")
    if cyl:
        parts.append(f"{cyl}-cyl")
    if fuel:
        # "Flexible Fuel Vehicle (FFV)" -> "ffv"; "Diesel" -> "diesel".
        m = re.search(r"\((.*?)\)", fuel)
        parts.append((m.group(1) if m else fuel).lower())
    return " ".join(parts) or None


def vehicle_model_for_vin(vin: str,
                          year: Optional[int] = None) -> Optional[tuple[str, Optional[str]]]:
    """(model, series) the VIN was built as (vPIC pattern chain), or None.

    Same exact chain as the engine model: vPIC element 28 "Model" and
    element 34 "Series" (e.g. ("F-750", "F-Series Super Duty")). Either may
    be missing; returns None when no model is declared for the VIN.
    """
    model = _schema_value(vin, year, MODEL_SCHEMAS)
    if not model:
        return None
    return model, _schema_value(vin, year, SERIES_SCHEMAS)
