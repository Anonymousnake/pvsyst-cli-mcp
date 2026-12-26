"""Electrical column vocabulary shared by row- and column-oriented catalogues."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from ._equipment_ratings import rating_field


EXTRA_RATINGS = {
    "module.max_system_voltage_v": ("V", 1, 5000),
    "module.max_series_fuse_a": ("A", 0.01, 10000),
    "inverter.port_fuse_a": ("A", 0.01, 10000),
    "inverter.max_apparent_kva": ("kVA", 0.001, 1e6),
    "inverter.max_line_current_a": ("A", 0.01, 1e6),
    "inverter.max_connected_kwp": ("kWp", 0.001, 1e6),
    "inverter.mppt_max_connected_kwp": ("kWp", 0.001, 1e6),
    "inverter.start_power_w": ("W", 0, 1e8),
    "inverter.ports_per_mppt": ("", 1, 256),
    **{f"inverter.{name}_v": ("V", 1, 5000) for name in (
        "start_voltage", "reference_dc", "min_operating", "full_power_min", "full_power_max")},
    **{f"inverter.{scope}_max_{kind}_current_a": ("A", 0.01, 1e6)
       for scope in ("port", "unit") for kind in ("operating", "short_circuit")},
}
EFFICIENCY_FIELD = re.compile(r"inverter\.efficiency_at_\d+(?:_\d+)?_pct")
_SIMPLE = {
    "module.max_system_voltage_v": ("systemmax", "system max", "maximum system dc", "system ceiling",
                                    "maximum system voltage", "max system voltage", "system voltage max"),
    "module.max_series_fuse_a": ("fusemax", "fuse max", "series fuse maximum", "maximum series fuse",
                                 "maximum series fuse rating", "max series fuse", "series fuse max"),
    "inverter.port_fuse_a": ("port fuse", "socket fuse"),
    "module.pnom_wp": ("nameplate", "stc nameplate", "rated front power", "stc", "pmax", "front peak",
                       "maximum power", "module stc power", "pmax at stc", "stc power", "stc rated dc"),
    "module.vmp_v": ("vmpp", "vmp", "mpp voltage", "voltage at maximum power"),
    "module.imp_a": ("impp", "imp", "mpp current", "current at maximum power"),
    "module.voc_v": ("voc", "open circuit", "open circuit voltage"),
    "module.isc_a": ("isc", "short circuit", "short circuit current"),
    "inverter.nominal_ac_kw": ("continuous ac", "ac cont", "ac continuous", "rated", "rated ac", "rated ac power",
                               "rated ac active power", "nominal ac active power", "continuous ac active power",
                               "nominal ac power", "ac rated", "continuous ac power", "continuous nominal ac",
                               "nominal active"),
    "inverter.max_ac_kw": ("max active", "ac max active", "maximum active", "maximum ac power",
                           "maximum ac active power", "max active power", "maximum active power",
                           "maximum active ac", "continuous active ceiling"),
    "inverter.max_apparent_kva": ("apparent maximum", "maximum apparent", "max apparent", "apparent max",
                                  "maximum apparent power", "maximum ac apparent power"),
    "inverter.max_line_current_a": ("phase maximum", "ac phase max", "maximum line current", "maxline",
                                    "ac current ceiling per phase"),
    "inverter.max_connected_kwp": ("connected per cabinet", "stc max unit", "stccap", "attached max",
                                    "permitted connected stc power max"),
    "inverter.mppt_max_connected_kwp": ("connected per mppt", "stc max mppt"),
    "inverter.max_dc_voltage_v": ("absolute dc maximum", "absolute dc ceiling", "dc absolute", "absdc",
                                  "maximum dc voltage", "maximum input voltage"),
    "inverter.start_voltage_v": ("start", "start voltage", "start voltage open circuit", "wake voc", "startup voltage"),
    "inverter.start_power_w": ("wake dc per cabinet", "wake dc", "wake", "minimum dc wake power per unit",
                                "start power", "wake power", "startup power", "start up power", "start dc"),
    "inverter.mppt_count": ("mppts per cabinet", "mppts", "mppt count", "mpptcount", "independent trackers",
                            "independent mppts", "number of mppts"),
    "inverter.ports_per_mppt": ("ports per mppt", "portspermppt", "separate sockets per tracker"),
    "inverter.mppt_min_v": ("tracking low", "mppt low", "mppt min", "mpptmin", "mppt minimum voltage",
                            "minimum mppt voltage", "min mppt voltage", "mppt voltage min"),
    "inverter.mppt_max_v": ("tracking high", "mppt high", "mppt max", "mpptmax", "mppt maximum voltage",
                            "maximum mppt voltage", "max mppt voltage", "mppt voltage max"),
    "inverter.min_operating_v": ("minimum running", "dc run min"),
    "inverter.full_power_min_v": ("full power low", "full min"),
    "inverter.full_power_max_v": ("full power high", "full max"),
    "inverter.reference_dc_v": ("reference dc", "reference input", "nominal dc", "nominal", "nomdc", "ref"),
}
_NAMES = {alias: field for field, aliases in _SIMPLE.items() for alias in aliases}
_SCOPES = {"socket": "port", "port": "port", "mppt": "mppt", "tracker": "mppt", "unit": "unit",
           "complete unit": "unit", "cabinet": "unit"}
for _label, _scope in _SCOPES.items():
    for _kind, _prefix, _suffix in (("operating", "run", "run"), ("short_circuit", "isc", "sc")):
        for _alias in (f"{_kind.replace('_', ' ')} per {_label}", f"{_prefix} {_label}", _label + _suffix):
            _NAMES[_alias] = f"inverter.{_scope}_max_{_kind}_current_a"

_UNIT = re.compile(r"(?<![a-z0-9])(?:[kM]?W(?:\s?DC|p|ac)?|[kM]?VA|k?V(?:\s?DC)?|m?A(?:\s?DC)?|count|%)(?![a-z0-9])", re.I)
_COMPOUNDS = {
    "rated/max": ("/", "nominal_ac_kw", "max_ac_kw"),
    "continuous / maximum real ac": ("/", "nominal_ac_kw", "max_ac_kw"),
    "ac rated = maximum active": ("=", "nominal_ac_kw", "max_ac_kw"),
    "mppt x ports": ("x", "mppt_count", "ports_per_mppt"),
    "independent mppts / socket pairs per mppt": ("/", "mppt_count", "ports_per_mppt"),
    "maximum connected stc unit / tracker": ("/", "max_connected_kwp", "mppt_max_connected_kwp"),
    "minimum operating / start": ("/", "min_operating_v", "start_voltage_v"),
    "full power range": ("-", "full_power_min_v", "full_power_max_v"),
    "mppt range": ("-", "mppt_min_v", "mppt_max_v"),
    "running mppt": ("-", "mppt_min_v", "mppt_max_v"),
    "tracking range": ("-", "mppt_min_v", "mppt_max_v"),
}


@dataclass(frozen=True)
class Column:
    fields: tuple[str, ...]
    unit: str
    separator: str = ""
    load: str = ""

    def values(self, cell, line):
        if self.separator == "=" or not cell or cell == "-":
            return [cell] * len(self.fields)
        if not self.separator:
            return [cell]
        pattern = {"-": r"[-–—]", "x": "[xX×]", "/": "/"}[self.separator]
        parts = [part.strip() for part in re.split(pattern, cell)]
        if len(parts) != len(self.fields):
            raise ValueError(f"Ambiguous compound equipment value at line {line}")
        return parts


def efficiency(load, unit, line):
    if not re.fullmatch(r"\d{1,3}(?:\.\d{1,4})?", load):
        raise ValueError(f"Expected a load percentage at line {line}")
    key = format(Decimal(load).normalize(), "f").replace(".", "_")
    return Column((f"inverter.efficiency_at_{key}_pct",), unit, load=load)


def _currents(scopes, kinds, unit):
    return Column(tuple(f"inverter.{scope}_max_{kind}_current_a" for scope in scopes for kind in kinds), unit, "/")


def column(label, unit, line, context=""):
    raw = re.sub(r"[_(),\[\]]", " ", label).strip()
    norm = " ".join(raw.casefold().replace("-", " ").split())
    if re.search(r"(?:slope|coefficient|%/|pct\s*k|nmot|noct|rear|bifacial)", norm):
        return None
    annotation = re.search(r"[\[(](?:pmax|voc|vmp|vmpp|isc|imp|impp)(?:\s*/\s*([a-z]+))?[\])]$", label, re.I)
    if annotation:
        unit = unit or annotation[1] or ""
        field = rating_field(label.casefold(), unit.casefold(), line)
        return Column((field,), unit) if field else None
    if match := re.fullmatch(r"(?:net )?efficiency (?:at )?(\d+(?:\.\d+)?)%(?: load)?", norm):
        return efficiency(match[1], unit, line)
    if match := re.fullmatch(r"eta\s?(\d{1,3})", norm):
        return efficiency(match[1], unit, line)
    if "efficiency" in context.casefold() and re.search(r"%|percent", context, re.I):
        if match := re.fullmatch(r"(\d+(?:\.\d+)?)(?:%|% rated ac load)?", norm):
            return efficiency(match[1], "%" if "%" in context else "percent", line)
    if re.search(r"\bamperes\b.*continuous\s*/.*short[ -]circuit", context, re.I) and norm in _SCOPES:
        return _currents([_SCOPES[norm]], ["operating", "short_circuit"], "A")
    if norm == "wp":
        return Column(("module.pnom_wp",), raw)
    embedded = _UNIT.findall(raw)
    if len(embedded) > 1:
        return None
    stem = norm
    if embedded:
        if unit and (unit.casefold() != embedded[0].casefold() or
                     unit[0] != embedded[0][0] and unit[0] in "mM"):
            raise ValueError(f"Conflicting equipment units at line {line}")
        unit = embedded[0]
        stem = " ".join(_UNIT.sub(" ", raw).casefold().replace("-", " ").split())
    if stem in {"start", "nominal", "ref", "rated", "wake"} and not unit:
        return None
    if stem in _COMPOUNDS:
        separator, *fields = _COMPOUNDS[stem]
        return Column(tuple("inverter." + field for field in fields), unit, separator)
    if match := re.fullmatch(r"continuous / short circuit per (\w+)", stem):
        if match[1] in _SCOPES:
            return _currents([_SCOPES[match[1]]], ["operating", "short_circuit"], unit)
    if match := re.fullmatch(r"(operating|short circuit) socket / mppt / unit", stem):
        return _currents(["port", "mppt", "unit"], [match[1].replace(" ", "_")], unit)
    field = _NAMES.get(stem)
    if stem == "max" and unit.casefold() == "kva":
        field = "inverter.max_apparent_kva"
    if stem == "ac max":
        field = {"kva": "inverter.max_apparent_kva", "kw": "inverter.max_ac_kw",
                 "a": "inverter.max_line_current_a"}.get(unit.casefold())
    if stem == "start" and unit.casefold().replace(" ", "") in {"wdc", "w"}:
        field = "inverter.start_power_w"
    return Column((field,), unit) if field else None
