"""Exact electrical labels and rating bases for structured equipment tables."""
from __future__ import annotations

import re


_FRONT_STC = {"stc", "stc front", "front stc", "stc front side", "front side stc"}
_MODULE_FIELDS = {
    "module.pnom_wp": {"pmax", "front peak", "front peak power", "maximum power", "maximum power at stc",
                       "nominal maximum power", "module stc power"},
    "module.voc_v": {"voc", "open circuit", "open circuit voltage"},
    "module.vmp_v": {"vmp", "vmpp", "voltage at maximum power", "maximum power voltage", "voltage at mpp",
                     "mpp voltage", "voltage at pmax", "maximum power point voltage"},
    "module.isc_a": {"isc", "short circuit", "short circuit current"},
    "module.imp_a": {"imp", "impp", "current at maximum power", "maximum power current", "current at mpp",
                     "mpp current", "current at pmax", "maximum power point current"},
}
_INVERTER_FIELDS = {
    "inverter.nominal_ac_kw": {"nominal ac active power", "rated ac active power", "nominal ac power",
                               "rated ac power", "nominal active ac power"},
    "inverter.max_ac_kw": {"maximum ac active power", "maximum ac power", "maximum active ac power"},
    "inverter.max_dc_voltage_v": {"maximum dc voltage", "maximum input voltage", "maximum dc input voltage"},
    "inverter.mppt_max_operating_current_a": {"maximum operating current per mppt", "max operating current per mppt"},
    "inverter.mppt_max_short_circuit_current_a": {"maximum short circuit current per mppt",
                                                 "max short circuit current per mppt"},
}
_FIELDS = {label: field for fields in (_MODULE_FIELDS, _INVERTER_FIELDS)
           for field, labels in fields.items() for label in labels | {field}}
_INPUT_DUTIES = {
    "absolute ceiling": ("inverter.max_dc_voltage_v", {"all ports", "absolute", "all inputs"}),
    "operating ceiling": ("inverter.mppt_max_operating_current_a", {"per mppt"}),
    "short circuit ceiling": ("inverter.mppt_max_short_circuit_current_a", {"per mppt"}),
}
_OUTPUT_DUTIES = {
    "nominal active": ("inverter.nominal_ac_kw", {"rated nameplate", "rated", "nameplate", "nominal"}),
    "maximum active": ("inverter.max_ac_kw", {"unity pf", "at unity pf", "maximum", "maximum active"}),
}
_INVERTER_BASES = {field: bases for field, bases in (*_INPUT_DUTIES.values(), *_OUTPUT_DUTIES.values())}
_MODULE_QUALIFIER = re.compile(r"\b(?:stc|nmot|noct|ptc|rear|back(?:side)?|bifacial|gain)\b")
_ANNOTATED = re.compile(r"(.+?)\s*(?:\(([^()]+)\)|\[([^\[\]]+)\])")
_SYMBOLS = {"pmax", "voc", "vmp", "vmpp", "isc", "imp", "impp"}


def front_stc(condition: str) -> bool:
    return condition.replace("-", " ") in _FRONT_STC


def duty_field(section: str, duty: str, basis: str) -> str | None:
    duties = {"input": _INPUT_DUTIES, "output": _OUTPUT_DUTIES}.get(section, {})
    rating = duties.get(duty.replace("-", " "))
    return rating[0] if rating and basis in rating[1] else None


def compatible_basis(field: str, data: dict[str, str]) -> bool:
    """A note cannot fill or override an explicit condition or basis column."""
    notes = data.get("notes", "")
    if field.startswith("module."):
        if any(not front_stc(data[key]) for key in ("condition", "basis") if key in data):
            return False
        return not _MODULE_QUALIFIER.search(notes) or front_stc(notes)
    bases = _INVERTER_BASES[field]
    side = "ac" if field.endswith("_ac_kw") else "dc"
    if "condition" in data and data["condition"] not in bases | {side}:
        return False
    allowed_bases = bases if "per mppt" in bases else bases | {side}
    if "basis" in data and data["basis"] not in allowed_bases:
        return False
    if "per mppt" in bases and notes in {"per input", "per connector", "per port"}:
        return False
    return notes not in {"ac", "dc"} or notes == side


def rating_field(label: str, unit: str, line: int) -> str | None:
    """Resolve a normalized label, checking any symbol and unit against the other cells."""
    symbol = embedded = ""
    incomplete = False
    if match := _ANNOTATED.fullmatch(label):
        label = match[1].strip()
        annotation = (match[2] or match[3]).strip()
        if "/" in annotation:
            symbol, embedded = (part.strip() for part in annotation.split("/", 1))
            incomplete = not symbol or not embedded
        elif annotation in _SYMBOLS:
            symbol = annotation
        else:
            embedded = annotation
    elif "/" in label:
        label, embedded = (part.strip() for part in label.split("/", 1))
        incomplete = not embedded
    field = _FIELDS.get(label.replace("-", " "))
    if not field:
        return None
    if incomplete:
        raise ValueError(f"Incomplete equipment rating annotation at line {line}")
    if symbol and (symbol not in _SYMBOLS or _FIELDS[symbol] != field):
        raise ValueError(f"Conflicting equipment rating symbol at line {line}")
    if embedded and embedded != unit:
        raise ValueError(f"Conflicting equipment rating units at line {line}")
    return field
