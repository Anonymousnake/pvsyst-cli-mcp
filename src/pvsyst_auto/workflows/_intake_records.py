"""Extract bounded project facts from original-style text and CSV intake documents."""
from __future__ import annotations

import re
from dataclasses import replace
from decimal import Decimal

from ._design_facts_extract import (
    _DASHES, _Field, _Record, _records,
)
from ._equipment_text import retired_sections, superseded


INTAKE_NUMERIC_FIELDS = {
    "schedule_module_wp": _Field("Wp", 1, 5000, ()),
    "schedule_dc_kw": _Field("kWp", 0.001, 1e9, ()),
    "string_length_min": _Field("", 1, 10000, (), integer=True),
    "string_length_max": _Field("", 1, 10000, (), integer=True),
    "row_width_limit_m": _Field("m", 0.5, 2000.0, ()),
    "module_across_factor": _Field("", 1, 16, (), integer=True),
    "module_width_m": _Field("m", 0.001, 100, ()),
    "module_gap_m": _Field("m", 0, 10, ()),
}
INTAKE_FIELDS = frozenset({"wiring_status", "row_geometry"} | set(INTAKE_NUMERIC_FIELDS))

_NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_COORDINATES = (
    ("weather.latitude", re.compile(rf"\b(?:latitude|lat)\b\s*[:=]?\s*(?P<number>{_NUMBER})\s*°?\s*(?P<direction>[NS])?", re.I)),
    ("weather.longitude", re.compile(rf"\b(?:longitude|lon)\b\s*[:=]?\s*(?P<number>{_NUMBER})\s*°?\s*(?P<direction>[EW])?", re.I)),
)
_ALTITUDE = re.compile(
    rf"\b(?:elevation|altitude)\b\s*[:=]?\s*(?P<number>{_NUMBER})\s*(?P<unit>m|km|ft)\b",
    re.I,
)
_MODULE_RANGE = re.compile(
    rf"\b(?:modules?\s*(?:per|/)\s*string|modules?\s+in\s+series|series\s+modules?)\b\s*[:=]?\s*"
    rf"(?P<low>\d+)\s*(?:-|to|through)\s*(?P<high>\d+)\b",
    re.I,
)
_MODULE_RANGE_SUFFIX = re.compile(
    rf"(?P<low>\d+)\s*(?:-|to|through)\s*(?P<high>\d+)\s*modules?\s*/\s*string\b",
    re.I,
)
_ALTERNATIVE_TRIPLE = re.compile(
    rf"(?P<first>\d+)\s*(?:vs\.?|versus|or)\s*(?P<second>\d+)\s*[x×*]\s*(?P<modules>\d+)"
    rf"\s*(?:modules?|panels?|mods?)?\s*[x×*]\s*(?P<watts>{_NUMBER})\s*(?P<unit>W(?:p|dc)?)\b",
    re.I,
)
_TRIPLE = re.compile(
    rf"(?P<strings>\d+)\s*(?:strings?|circuits?)?\s*[x×*]\s*(?P<modules>\d+)"
    rf"\s*(?:modules?|panels?|mods?)?\s*[x×*]\s*(?P<watts>{_NUMBER})\s*(?P<unit>W(?:p|dc)?)\b",
    re.I,
)
_PAIR = re.compile(
    rf"(?P<strings>\d+)\s*(?:strings?|circuits?)\s*[x×*]\s*(?P<watts>{_NUMBER})\s*(?P<unit>W(?:p|dc)?)\b",
    re.I,
)
_CAPACITY = re.compile(
    rf"\b(?:minimum|required|target)\s+(?:dc\s+)?(?:capacity|power)\s*[:=]?\s*"
    rf"(?P<value>{_NUMBER})\s*(?P<unit>kWp|MWp)\b",
    re.I,
)
_TOTAL = re.compile(rf"(?:\b(?:schedule\s+total|total\s+dc(?:\s+capacity)?)\s*[:=]?|=)\s*"
                    rf"(?P<value>{_NUMBER})\s*(?P<unit>kWp|MWp)\b", re.I)
_WIDTH = re.compile(
    rf"\b(?:maximum|max|available|limit)\s+(?:row\s+)?(?:width|length)\b\s*[:=]?\s*(?P<value>{_NUMBER})\s*m\b",
    re.I,
)
_GEOMETRY = re.compile(
    rf"\b(?P<factor>\d+)\s*s\s+modules?\s+across\b.*?(?P<width>{_NUMBER})\s*m\b.*?"
    rf"(?P<gap>{_NUMBER})\s*m\s*gaps?\b",
    re.I,
)
_CIRCUIT = re.compile(r"\b(?P<circuit>[A-Za-z]{1,8}[-_][0-9]{1,8})\b")
_STATUS = re.compile(r"\b(?P<status>connected|capped|disconnected|isolated|spare|unused|terminated)\b", re.I)
_TERMINAL = re.compile(r"\b(?:terminal|term|point)\s*[:=#-]?\s*(?P<value>[A-Za-z0-9_.-]+)", re.I)
_MPPT = re.compile(r"\bMPPT\s*[:=#-]?\s*(?P<value>[A-Za-z0-9_.-]+)", re.I)
_PHASE = re.compile(r"\b(?:phase|leg)\s*[:=#-]?\s*(?P<value>[A-Za-z])\b", re.I)


def _decimal_text(value: str) -> str:
    return format(Decimal(value).normalize(), "f")


def _record(source, block, line: int, field: str, value: str, *, scope=(), original=None, quantity=False):
    evidence = (("intake_quantity", "true"),) if quantity else ()
    return _Record(field, value, block, line, source.entry.get("group"), source.entry.get("equipment"),
                   original=original or block.text.splitlines()[line - 1].strip(), quantity_scope=tuple(scope),
                   rating_evidence=evidence)


def _scope(line: str) -> tuple[tuple[str, str], ...]:
    values = {}
    if match := _CIRCUIT.search(line):
        values["circuit_id"] = match["circuit"].replace("_", "-")
    for key, pattern in (("terminal", _TERMINAL), ("mppt", _MPPT), ("phase", _PHASE)):
        if match := pattern.search(line):
            values[key] = match["value"]
    return tuple(values.items())


def _coordinate_records(source, block, line_number, text):
    records = []
    for field, pattern in _COORDINATES:
        match = pattern.search(text)
        if not match:
            continue
        value = Decimal(match["number"])
        direction = (match["direction"] or "").upper()
        if direction in {"S", "W"}:
            value = -abs(value)
        elif direction in {"N", "E"}:
            value = abs(value)
        records.append(_record(source, block, line_number, field, f"{_decimal_text(str(value))}°", original=text))
    if match := _ALTITUDE.search(text):
        records.append(_record(source, block, line_number, "weather.altitude",
                               f"{_decimal_text(match['number'])} {match['unit']}", original=text))
    return records


def _quantity_records(source, block, line_number, text):
    normalized = text.translate(_DASHES)
    records = []
    scope = _scope(text)
    replaced = False

    match = _MODULE_RANGE.search(normalized) or _MODULE_RANGE_SUFFIX.search(normalized)
    if match:
        replaced = True
        if int(match["low"]) > int(match["high"]):
            raise ValueError(f"Reversed string-length range at line {line_number}")
        for field, bound in (("string_length_min", "low"), ("string_length_max", "high")):
            records.append(_record(source, block, line_number, field, match[bound], original=text))

    alternatives = _ALTERNATIVE_TRIPLE.search(normalized)
    triples = []
    if alternatives:
        triples = [(alternatives["first"], alternatives["modules"], alternatives["watts"]),
                   (alternatives["second"], alternatives["modules"], alternatives["watts"])]
    elif match := _TRIPLE.search(normalized):
        triples = [(match["strings"], match["modules"], match["watts"])]
    if triples:
        replaced = True
        for strings, modules, watts in triples:
            records.extend((
                _record(source, block, line_number, "string_count", strings, scope=scope, original=text, quantity=True),
                _record(source, block, line_number, "modules_per_string", modules, scope=scope, original=text, quantity=True),
                _record(source, block, line_number, "schedule_module_wp", f"{watts} Wp", scope=scope,
                        original=text, quantity=True),
            ))
    elif match := _PAIR.search(normalized):
        replaced = True
        records.extend((
            _record(source, block, line_number, "string_count", match["strings"], scope=scope,
                    original=text, quantity=True),
            _record(source, block, line_number, "schedule_module_wp", f"{match['watts']} Wp", scope=scope,
                    original=text, quantity=True),
        ))

    if triples or re.search(r"\b(?:schedule\s+total|total\s+dc)\b", normalized, re.I):
        if total := _TOTAL.search(normalized):
            records.append(_record(source, block, line_number, "schedule_dc_kw",
                                   f"{total['value']} {total['unit']}", original=text))
    if match := _GEOMETRY.search(normalized):
        replaced = True
        records.extend((
            _record(source, block, line_number, "row_geometry",
                    f"{match['factor']}s modules across; module width {match['width']} m; gap {match['gap']} m",
                    original=text),
            _record(source, block, line_number, "module_across_factor", match["factor"], original=text),
            _record(source, block, line_number, "module_width_m", f"{match['width']} m", original=text),
            _record(source, block, line_number, "module_gap_m", f"{match['gap']} m", original=text),
        ))
    if match := _WIDTH.search(normalized):
        replaced = True
        records.append(_record(source, block, line_number, "row_width_limit_m",
                               f"{match['value']} m", original=text))
    if match := _CAPACITY.search(normalized):
        replaced = True
        records.append(_record(source, block, line_number, "target_dc_kw",
                               f"{match['value']} {match['unit']}", scope=scope,
                               original=text, quantity=True))
    return records, replaced


def _wiring_records(source, block, line_number, text):
    if not _STATUS.search(text) or not _CIRCUIT.search(text):
        return []
    scope = _scope(text)
    status = _STATUS.search(text)["status"].casefold()
    return [_record(source, block, line_number, "wiring_status", status, scope=scope, original=text)]


def collect_records(block, source, effective, report):
    if (source.format not in {"txt", "text", "md", "csv"} or source.entry.get("equipment")
            or source.entry.get("kind") not in {"design", "schedule", "single_line", "layout", None}
            or superseded(source.entry)):
        yield from _records(block, effective, source.format, report)
        return
    lines = block.text.splitlines()
    retired = retired_sections(block.text)
    changed = False
    for number, raw in enumerate(lines, 1):
        text = raw.strip()
        if not text or number in retired:
            continue
        yield from _wiring_records(source, block, number, text)
        if source.format == "csv" or text.startswith("|"):
            continue
        coordinates = _coordinate_records(source, block, number, text)
        if len(coordinates) >= 2:
            yield from coordinates
            lines[number - 1] = ""
            changed = True
        elif number <= 3 and "|" in text and re.search(r"\b(?:weather|climate|meteo)\s+(?:notes?|method|basis)\b", text, re.I):
            lines[number - 1] = ""
            changed = True
        elif "|" not in text:
            records, replaced = _quantity_records(source, block, number, text)
            yield from records
            if replaced:
                lines[number - 1] = ""
                changed = True
    filtered = replace(block, text="\n".join(lines)) if changed else block
    for record in _records(filtered, effective, source.format, report):
        yield replace(record, block=block) if changed else record
