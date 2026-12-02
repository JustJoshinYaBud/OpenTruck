"""OpenTruck - the PIN system: off-highway machine identity, its own resolver.

This is the PIN counterpart of ``lookup/vin.py`` and is deliberately a separate
system, with its own tables in the same *shape* as the VIN ones:

  lookup/pin_wmc.py            world manufacturer code -> maker
                               (the VIN counterpart is vin_wmi.py)
  lookup/pin_engine_models.py  PIN_SCHEMAS + the pattern schemas:
                               descriptor -> model, engine, displacement, cylinders
                               (the VIN counterpart is vin_engine_models.py)
  lookup/pin_engine_codes.py   model name -> engine family, the engine a machine
                               reports about itself
                               (the VIN counterpart is vin_engine_codes.py)

Public API:

  machine_make(pin)        maker from the world manufacturer code
  machine_ident(pin)       make/model/engine/displacement/cylinders
  model_engine(model)      engine for a model the machine reports on the bus
  machine_class(group)     J1939-81 industry group -> equipment class (NAME
                           fallback, used only when nothing better is known)

Nothing here knows about VINs, and ``lookup/vin.py`` knows nothing about
machines; the only shared pieces are the positional matcher
(``lookup/patterns.py``) and the J1939 NAME tables (``lookup/manufacturers.py``).

WHICH SYSTEM ANSWERS IS NOT DECIDED IN THIS FILE (nor in lookup/vin.py) - the
decision sits one layer up, so that neither resolver has to know the other:

  reader.Session.is_machine_bus()  the evidence: 13-character identifier, a WMC
                                   that is not a WMI, >=2 machine-maker NAME
                                   claims, industry group as the last hint
  reader.Session.vehicle_ident()   the label the UI shows: ("PIN", value) or
                                   ("VIN", value)
  manufacturers.ident_make()       the ONLY bridge between the two registries
                                   (machine=True reads the WMC)
  app.py                           the cascade: on a machine bus it asks THIS
                                   module, otherwise lookup/vin.py; the panel
                                   and the PDF report both go through it

So: `machine_ident()` / `model_engine()` answer a machine PIN here,
`vin.wmi_make()` / `vin.engine_model_for_vin()` answer a truck VIN there, and
`ident_make()` is the one function that may look at both namespaces. A caller
never picks a registry by hand - it passes the `machine` flag the session
derived.
"""
from __future__ import annotations

from typing import Optional

from lookup.manufacturers import INDUSTRY_CLASS
from lookup.patterns import keys_match
from lookup.pin_engine_codes import PIN_MODEL_ENGINE_NAMES
from lookup.pin_engine_models import (PIN_CYLINDERS_SCHEMAS,
                                      PIN_DISPLACEMENT_SCHEMAS,
                                      PIN_ENGINE_SCHEMAS, PIN_MODEL_SCHEMAS,
                                      PIN_SCHEMAS)
from lookup.pin_wmc import WMC_NAMES


def machine_make(pin: str) -> Optional[str]:
    """Maker from an off-highway PIN's world manufacturer code, or None."""
    code = (pin or "")[:3].upper()
    if len(code) < 3:
        return None
    return WMC_NAMES.get(code)


def _pin_schema_value(pin: str, table) -> Optional[str]:
    """First value from a PIN schema table that matches (same chain as vPIC).

    The world code selects the schema ids; each schema's pattern rows are keys
    over the identifier's characters 4+ ('*' any char, '[ABC]' a set, anything
    else literal). First match wins, so a row covers every unit of that model.
    """
    pin = (pin or "").strip().upper()
    if len(pin) < 4:
        return None
    tail = pin[3:]
    for schema_id in PIN_SCHEMAS.get(pin[:3], ()):
        for keys, value in table.get(schema_id, ()):
            if keys_match(keys, tail):
                return value
    return None


def machine_ident(pin: str) -> Optional[dict]:
    """Decode what an off-road machine PIN carries, or None.

    Keys present only when known:

        make                     world manufacturer code -> maker (AEM list)
        model                    PIN_MODEL_SCHEMAS (descriptor pattern)
        engine                   PIN_ENGINE_SCHEMAS
        displacement, cylinders  PIN_DISPLACEMENT/CYLINDERS_SCHEMAS

    A code with no schema, or a descriptor that matches no row, yields a partial
    dict (make only) - the caller then falls back to what the machine's own
    controllers report. Nothing is guessed and no descriptor is ever printed as
    a model name.
    """
    pin = (pin or "").strip().upper()
    if len(pin) < 8:
        return None
    make = WMC_NAMES.get(pin[:3])
    if not make:
        return None                      # not a world manufacturer code at all
    out: dict = {"make": make}
    model = _pin_schema_value(pin, PIN_MODEL_SCHEMAS)
    if not model:
        return out
    out["model"] = model
    engine = _pin_schema_value(pin, PIN_ENGINE_SCHEMAS)
    if engine:
        out["engine"] = engine
        disp = _pin_schema_value(pin, PIN_DISPLACEMENT_SCHEMAS)
        cyl = _pin_schema_value(pin, PIN_CYLINDERS_SCHEMAS)
        if disp:
            out["displacement"] = float(disp)
        if cyl:
            out["cylinders"] = int(cyl)
    return out


def model_engine(model: Optional[str]) -> Optional[dict]:
    """Engine for a model the MACHINE reports on the bus, or None.

    ``pin_engine_codes``: a controller that names its own model (CI model, UDS
    0xF197) gives us the machine's model with no identifier knowledge, so the
    engine resolves even when the PIN carries no descriptor we know.
    Case-insensitive; an unknown name is silence.
    """
    engine = PIN_MODEL_ENGINE_NAMES.get((model or "").strip().upper())
    if not engine:
        return None
    return {"engine": engine}


def machine_class(industry_group: Optional[int]) -> Optional[str]:
    """Machine class for a J1939-81 industry group ("construction equipment").

    The NAME fallback, used only when the identifier resolves no product line.
    It is a description of the equipment world, never an identity - OEMs do not
    always claim the group the standard assigns them (Deere claims 8), so an
    unknown group returns None.
    """
    if industry_group is None:
        return None
    return INDUSTRY_CLASS.get(int(industry_group))
