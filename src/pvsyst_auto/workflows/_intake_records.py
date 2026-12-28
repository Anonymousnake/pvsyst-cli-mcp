"""Extract bounded project facts from original-style text and CSV intake documents."""
from __future__ import annotations

import re
from dataclasses import replace
from decimal import Decimal

from ._design_facts_extract import _DASHES, _Field, _NUMBER, _Record, _records
from ._equipment_text import retired_sections, superseded
from ._installation_evidence import installation_records
from ._source_terms import EFFECTIVE, term_records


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
TERM_FIELDS = {"wiring_status", "settlement_boundary"}
INTAKE_FIELDS = frozenset(TERM_FIELDS | {"row_geometry"} | set(INTAKE_NUMERIC_FIELDS))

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
_TRIPLE = re.compile(
    r"\b(?:(?P<first>\d+)\s*(?:vs\.?|versus|or)\s*)?(?P<strings>\d+)\s*(?:strings?|circuits?)?\s*[x×*]\s*"
    rf"(?P<modules>\d+)\s*(?:modules?|panels?|mods?)?\s*[x×*]\s*(?P<watts>{_NUMBER})\s*W(?:p|dc)?\b",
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


def _scope(line: str) -> tuple[tuple[str, str], ...]:
    values = {}
    if match := _CIRCUIT.search(line):
        values["circuit_id"] = match["circuit"].replace("_", "-")
    for key, pattern in (("terminal", _TERMINAL), ("mppt", _MPPT), ("phase", _PHASE)):
        if match := pattern.search(line):
            values[key] = match["value"]
    return tuple(values.items())


def _coordinates(text):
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
        yield field, f"{value.normalize():f}°"
    if match := _ALTITUDE.search(text):
        yield "weather.altitude", f"{Decimal(match['number']).normalize():f} {match['unit']}"


def _quantities(text, line_number):
    normalized = text.translate(_DASHES)
    match = _MODULE_RANGE.search(normalized) or _MODULE_RANGE_SUFFIX.search(normalized)
    if match:
        if int(match["low"]) > int(match["high"]):
            raise ValueError(f"Reversed string-length range at line {line_number}")
        yield "string_length_min", match["low"]
        yield "string_length_max", match["high"]
    triple = _TRIPLE.search(normalized)
    if match := triple or _PAIR.search(normalized):
        if triple and triple["first"]:
            yield "string_count", triple["first"]
        yield "string_count", match["strings"]
        if triple:
            yield "modules_per_string", triple["modules"]
        yield "schedule_module_wp", f"{match['watts']} Wp"
    if triple or re.search(r"\b(?:schedule\s+total|total\s+dc)\b", normalized, re.I):
        if total := _TOTAL.search(normalized):
            yield "schedule_dc_kw", f"{total['value']} {total['unit']}"
    if match := _GEOMETRY.search(normalized):
        yield "row_geometry", f"{match['factor']}s modules across; module width {match['width']} m; gap {match['gap']} m"
        yield "module_across_factor", match["factor"]
        yield "module_width_m", f"{match['width']} m"
        yield "module_gap_m", f"{match['gap']} m"
    if match := _WIDTH.search(normalized):
        yield "row_width_limit_m", f"{match['value']} m"
    if match := _CAPACITY.search(normalized):
        yield "target_dc_kw", f"{match['value']} {match['unit']}"


def collect_records(block, source, effective, report):
    retired = retired_sections(block.text) if source.format in {"txt", "text", "md", "csv"} else {}
    yield from term_records(source, block, retired)
    filtered = block
    document = (not source.entry.get("equipment") and not superseded(source.entry)
                and source.entry.get("kind") in {"design", "schedule", "single_line", "layout", None})
    if document and source.format in {"txt", "text", "md"}:
        filtered = yield from _document_records(block, source, retired)
    registered = False
    for record in _records(filtered, effective, source.format, report, retired):
        if record.label == "feeder_summary" and "register" in record.metadata:
            registered = True
        yield record if filtered is block else replace(record, block=block)
    if document and source.format == "csv" and not registered:
        yield from _document_records(block, source, retired)
    yield from installation_records(source, block, retired)


def _document_records(block, source, retired):
    lines = block.text.splitlines()
    group, equipment = source.entry.get("group"), source.entry.get("equipment")
    dated = source.format != "csv" and EFFECTIVE.search(block.text)
    changed = False
    for number, raw in enumerate(lines, 1):
        text = raw.strip()
        if not text or number in retired:
            continue
        if not dated and (status := _STATUS.search(text)) and _CIRCUIT.search(text) and not re.search(r"\b(?:socket|port|input)\b", text, re.I):
            yield _Record("wiring_status", status[0].casefold(), block, number, group, equipment,
                          original=text, quantity_scope=_scope(text))
        if source.format == "csv" or text.startswith("|"):
            continue
        readings = list(_coordinates(text))
        if len(readings) < 2:
            if "|" in text:
                if number > 3 or not re.search(r"\b(?:weather|climate|meteo)\s+(?:notes?|method|basis)\b", text, re.I):
                    continue
                readings = []
            else:
                readings = list(_quantities(text, number))
                if not readings:
                    continue
        scope = None
        for field, value in readings:
            quantity = field in {"string_count", "modules_per_string", "schedule_module_wp", "target_dc_kw"}
            if quantity and scope is None:
                scope = _scope(text)
            yield _Record(field, value, block, number, group, equipment, original=text,
                          quantity_scope=scope if quantity else (), rating_evidence=(("intake_quantity", "true"),) if quantity else ())
        if len(readings) != 1 or readings[0][0] != "schedule_dc_kw":
            lines[number - 1] = ""
            changed = True
    return replace(block, text="\n".join(lines)) if changed else block
