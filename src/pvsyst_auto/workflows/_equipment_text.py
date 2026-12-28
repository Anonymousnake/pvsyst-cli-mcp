"""Locate bounded catalogue sections in text without treating prose as ratings."""
from __future__ import annotations

import csv
import re

from ._equipment_catalog import Cell, PROPERTY_KEYS, ROW_KEYS, SHARED, horizontal, model_code, transposed


_IDENTITY = {"connected stock", "device as received", "installed model", "installed equipment"}
_ETA = re.compile(r"\beta (?:fields|columns) (?:are|give|show) (?:net )?percent efficiency\b[^.]{0,160}"
                  r"\bpercent of rated (?:active )?ac load\b", re.I)
_ACTIVE = re.compile(
    r"(?:^|[.;:]\s+)(continuous ac (?:is also maximum active power|rating also limits instantaneous active output)"
    r"|active rating is also the maximum continuous and peak active output at PF 1)(?=[.;]|$)", re.I)
_DC_LOAD = re.compile(r"\bload (?:percentages? )?(?:is|refers? to) DC input (?:as (?:a )?percent of|divided by) "
                      r"(?:rated|continuous) AC (?:rating|power)(?=[.;]|$)", re.I)
_OFFER_HEADERS = {"qualified offers", "approved stock codes", "approved models", "applicable models"}
_SHARED_MODULE = re.compile(r"(?P<label>maximum system voltage|maximum series fuse(?: rating)?)\s+"
                            r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>[VA](?: DC)?)\b", re.I)
_STATUS = re.compile(r"(?:(?:document|sheet|catalogue|issue) )?status\s*[:=]\s*([^,;|\t]{1,160})", re.I)
_RETIRED = re.compile(r"(?<!not )\b(?:superseded|obsolete|retracted|revoked|replaced by|cancelled|canceled)\b", re.I)


def superseded(evidence):
    return any(_RETIRED.search(evidence.get(key) or "") for key in (
        "status", "document_status", "table_revision", "revision"))


def retired_sections(text):
    """An explicit status caption applies until another status caption, not just the first row."""
    retired = {}
    marker = None
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        match = _STATUS.fullmatch(stripped)
        if match or _RETIRED.fullmatch(stripped):
            value = match[1] if match else stripped
            marker = None
            if _RETIRED.search(value):
                marker = (("document_status", value), ("document_status_line", number))
        if marker:
            retired[number] = marker
    return retired


def context_rows(lines):
    identity = None
    offer = None
    for number, text in enumerate(lines, 1):
        totals = re.match(r'\s*DC totals per inverter:\s*(\d+(?:\.\d+)? A) operating,\s*'
                          r'(\d+(?:\.\d+)? A) short[- ]circuit(?=[,.;]|$)', text, re.I)
        if totals:
            yield 'inverter.unit_max_operating_current_a', totals[1], number, None, text.strip()
            yield 'inverter.unit_max_short_circuit_current_a', totals[2], number, None, text.strip()
        if re.match(r'\s*Each tracker\b', text, re.I):
            for match in re.finditer(r'[.;]\s+(Maximum (?:operating|short[- ]circuit) current per MPPT|Terminal rating)'
                                     r':\s*(\d+(?:\.\d+)? A)(?=[.;]|$)', text, re.I):
                yield match[1].replace('-', ' '), match[2], number, None, text.strip()
        if re.search(r"\b(?:eta|continuous|active rating|load)\b", text, re.I):
            quote = " ".join(part.strip() for part in lines[number - 1:number + 3])
            if (match := _ETA.search(quote)) and match.start() < len(text.strip()):
                yield "eta_definition", match[0], number, "eta", match[0]
            if (match := _ACTIVE.search(quote)) and match.start(1) < len(text.strip()):
                yield "active_equivalence", match[1], number, None, match[1]
            if (match := _DC_LOAD.search(quote)) and match.start() < len(text.strip()):
                yield "dc_load_basis", match[0], number, None, match[0]
        cells = _split(text, "")
        if len(cells) < 2:
            identity = offer = None
            continue
        offers = [index for index, cell in enumerate(cells) if cell.casefold() in _OFFER_HEADERS]
        if len(offers) == 1:
            index = offers[0]
            offer = index, cells[index], len(cells)
            if index == 0 and len(cells) == 2:
                offer = 1, cells[0], 2
        if offer and len(cells) == offer[2]:
            index, heading, _ = offer
            for token in cells[index].split():
                if model_code(token):
                    yield "offered_model", token, number, heading, text.strip()
        indices = [index for index, cell in enumerate(cells) if cell.casefold() in _IDENTITY]
        if len(indices) == 1:
            identity = indices[0], cells[indices[0]], len(cells)
        elif identity:
            index, column, width = identity
            if len(cells) != width:
                identity = None
                continue
            model = cells[index].split()[-1]
            if model_code(model):
                yield "received_model", model, number, column, text.strip()


def _shared_module_cells(lines, position, models, header_line):
    while position < len(lines) and not lines[position].strip():
        position += 1
    if position >= len(lines):
        return
    scope = re.match(r"(Both(?: grades| models| columns)?|All models|Common to all models):", lines[position], re.I)
    if not scope or scope[1].casefold().startswith("both") and len(models) != 2:
        return
    first = position
    while position < len(lines) and lines[position].strip():
        text = lines[position]
        if _header(text) or re.search(r"\b(?:except|excluding|only|unless|not)\b", text, re.I):
            break
        for match in _SHARED_MODULE.finditer(text):
            field = "module.max_system_voltage_v" if "voltage" in match["label"].casefold() else "module.max_series_fuse_a"
            context = (("header_line", header_line), ("shared_scope_line", first + 1), ("text", text.strip()),
                       ("character", match.start("value") + 1), ("raw_cell", match["value"]))
            for model, identity in models.items():
                yield Cell("module", model, field, match["value"], match["unit"], position + 1,
                           scope[1], match["label"], context + identity)
        position += 1


def _split(text, delimiter):
    if not delimiter:
        return re.split(r" {2,}", text.strip())
    if delimiter == "|":
        text = text.strip().removeprefix("|").removesuffix("|")
    return [cell.strip() for cell in next(csv.reader([text], delimiter=delimiter, strict=True))]


def _header(text):
    for delimiter in ("\t", ";", "|", ",", ""):
        if delimiter and delimiter not in text:
            continue
        if delimiter and text.strip().strip('|').split(delimiter, 1)[0].strip(' "').casefold() not in PROPERTY_KEYS | ROW_KEYS:
            continue
        header = _split(text, delimiter)
        if len(header) < 2:
            continue
        first = header[0].casefold()
        if first in PROPERTY_KEYS and header[1].casefold() in {"unit", "units"}:
            return delimiter, header, 2
        if first == "model" and all(model_code(item) or item.casefold() in SHARED for item in header[1:]):
            return delimiter, header, 1
        if first in ROW_KEYS:
            return delimiter, header, 0
        if first in PROPERTY_KEYS and model_code(header[1]):
            return delimiter, header, 1
        if not delimiter:
            start = len(header)
            while start and model_code(header[start - 1]):
                start -= 1
            if start and len(header) - start >= 2:
                return delimiter, ["  ".join(header[:start]), *header[start:]], 1
    return None


def catalog_cells(lines, declared, consumed, *, csv_file=False):
    position = 0
    while position < len(lines):
        start = position
        position += 1
        header = _header(lines[start])
        if not header:
            continue
        delimiter, labels, offset = header
        body = []
        while position < len(lines):
            text = lines[position]
            if not text.strip():
                if not csv_file:
                    break
                position += 1
                continue
            if _header(text) or _STATUS.fullmatch(text.strip()):
                break
            cells = _split(text, delimiter)
            if not csv_file and len(cells) == 1 and not (offset and "efficiency" in text.casefold()):
                break
            position += 1
            if not all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells):
                body.append((position, cells))
        if not body:
            continue
        number = start + 1
        if offset:
            cells = transposed(number, labels, body, declared, offset)
        else:
            preceding = lines[start - 1].strip() if start else ""
            context = preceding if re.search(r"efficiency|amperes", preceding, re.I) else ""
            cells = horizontal(number, labels, body, declared, context)
        modules = {}
        repeated = False
        for cell in cells:
            if number not in consumed:
                consumed.update(range(number, position + 1))
            if cell.role == "module" and cell.field == "model":
                repeated |= cell.model in modules
                modules[cell.model] = tuple((key, value) for key, value in cell.context
                                            if key not in {"column_index", "header_line"})
            yield cell
        if modules and not repeated and not csv_file:
            yield from _shared_module_cells(lines, position, modules, number)
