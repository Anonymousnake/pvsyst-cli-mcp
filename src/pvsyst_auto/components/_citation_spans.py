"""Locate component citations in the original, unflattened source text."""
from __future__ import annotations

import re
from bisect import bisect_right

from .source_binding import DECIMAL_LITERAL, _normalize_unit, _number_token_positions, _unit_pairs


_LABELS = {
    "Height": "height|length", "Depth": "depth|thickness", "Width": "width",
    "MuISC": "muIsc|Isc coefficient", "muVocSpec": "muVoc|Voc coefficient",
    "muPmpReq": "muPmp|Pmax coefficient", "BifacialityFactor": "bifaciality",
    "NCelS": "cells in series", "VMaxIEC": "system voltage IEC",
}
_HEADER = re.compile(
    r"^\s*\|?\s*(?P<label>[^|\t:=\[\]()]+?)(?:_(?P<key>[a-zA-Z%°/_]+)\s*[:=]"
    r"|\s*\[\s*(?P<bracket>[^\]]+)\]\s*[:=|\t]?|\s*\(\s*(?P<paren>[^)]+)\)\s*[:=|\t]?"
    r"|[ \t]*[|\t]\s*(?P<table>[^|\t]+?)[ ]*[|\t])\s*(?=[+\-.\d])"
)
_MODEL_ROW = re.compile(r"^[ \t|]*(?:(?:(?:module|inverter) +)?models?|parameter(?= *[|\t] *units?\b))"
                        r" *[:=|\t][ \t]*(.+)$", re.I | re.M)
_RATING = re.compile(r"^\s*([^:=\n]{1,80})\s*[:=]\s*(" + DECIMAL_LITERAL.pattern + r")\s*([^\s,;]+)\s*$")


def _label_matches(field, label):
    from ._ond_text import _LABELS as ond
    from ._pan_text import _LABELS as pan

    aliases = _LABELS.get(field) or ond.get(field) or pan.get(field, (None,))[0]
    return label.casefold() == field.casefold() or bool(aliases and re.fullmatch(aliases, label, re.I))


def _header(row, field):
    match = _HEADER.match(row)
    if not match or not _label_matches(field, match["label"].strip()):
        return None
    group = match.lastgroup
    token = match[group].strip()
    if re.match(r"[+\-.\d]", token) or token.casefold() == "stc" or _label_matches(field, token):
        return None
    start = match.start(group) + len(match[group]) - len(match[group].lstrip())
    return token, start, match.end(), "key" if group == "key" else "header"


def _span(line, start, length):
    return {"line": line, "column": start + 1, "end_column": start + length + 1}


def _column_range(row, count, column, unit_column):
    cells = [match.span() for match in re.finditer(r"[^|\t]+", row) if match[0].strip()]
    if len(cells) != count + 1 + unit_column or re.search(r"[|\t] *[|\t]", row):
        return None
    return cells[-count + column]


def _context_unit(text, start, stop, token, context):
    excerpt = text[start:stop]
    if _MODEL_ROW.search(excerpt):
        return None
    if context == "separate_line":
        pattern = rf"(?im)^[ \t]*(?:units?\s*[:=]\s*)?\[?({re.escape(token)})\]?[ \t\r]*$"
    else:
        legend = re.search(r"(?im)^[ \t]*units?\s*[:=]\s*", excerpt)
        if not legend:
            return None
        start += legend.end()
        excerpt = excerpt[legend.end():]
        pattern = rf"(?:^|[,;|]|\bin)\s*({re.escape(token)})(?=\s*(?:[,;|.]|$))"
    positions = [start + match.start(1) for match in re.finditer(pattern, excerpt) if match[1] == token]
    return positions[0] if len(positions) == 1 else None


def rating_example(source_id, source, fields):
    for row in source["text"].splitlines():
        match = _RATING.fullmatch(row)
        if not match:
            continue
        label, raw, token = match.groups()
        unit = _normalize_unit(token)
        for field, (units, _) in fields.items():
            if unit in units and _label_matches(field, label.strip()):
                return {"field": field, "source_id": source_id, "value": float(raw), "unit": unit,
                        "excerpt": row.strip(), "source_value_text": raw, "source_unit_text": token}
    return None


def pan_header_declarations(draft):
    from ._pan_text import select_pan
    from .datasheet_extract import _split_pages

    source = draft.get("sources", {}).get("datasheet_extract")
    if not source or not source.get("model") or draft.get("ambiguities"):
        return []
    declared = {item["field"] for item in draft["declarations"]}
    missing = draft["extracted_fields"].keys() - declared
    if not missing:
        return []
    text = source["text"]
    selection = select_pan(text, source["model"], manufacturer=draft["manufacturer"])
    counts = draft["source"].get("page_char_counts")
    pages = _split_pages(text, counts) if counts else []
    declarations = []
    for field in sorted(missing):
        hit = selection.fields.get(field)
        if not hit or not (header := _header(hit[2], field)):
            continue
        value, unit, row, raw, _ = hit
        locations = [index for index, page in enumerate(pages, 1) if row in page]
        if pages and len(locations) != 1:
            continue
        declarations.append({"field": field, "source_id": "datasheet_extract", "value": value, "unit": unit,
                             "excerpt": row, "source_value_text": raw, "source_unit_text": header[0],
                             **({"page": locations[0]} if locations else {})})
    return declarations


class CitationText:
    def __init__(self, text, model):
        self.text = text
        self.starts = [0, *(match.end() for match in re.finditer(r"\r\n?|\n", text))]
        self.model = " ".join(model.split()).casefold() if model else None
        self.headings = []
        for match in _MODEL_ROW.finditer(text):
            names = [" ".join(part.split()).casefold() for part in re.split(r"[|\t]", match[1]) if part.strip()]
            unit_column = bool(names and names[0] in ("unit", "units"))
            if unit_column:
                names.pop(0)
            if names:
                self.headings.append((match.start(), names, unit_column))

    def _scope(self, start, row, selection, header):
        heading = next((entry for entry in reversed(self.headings) if entry[0] <= start), None)
        if not heading:
            if not selection and len(re.findall(r"[|\t]\s*[+\-.]?\d", row)) > 1:
                return None
            return (0, len(row), None)
        _, names, unit_column = heading
        if not self.model:
            return (0, len(row), None) if len(names) == 1 else None
        if names.count(self.model) != 1:
            return None
        if len(names) == 1:
            return (0, len(row), None)
        column = names.index(self.model)
        if header:
            count = len(re.split(r"[|\t]", row[header[2]:].strip().rstrip("|")))
            if count != len(names):
                return None
            unit_column = len(re.split(r"[|\t]", row[:header[2]].strip(" |\t"))) == 2
        bounds = _column_range(row, len(names), column, unit_column)
        if bounds:
            return (*bounds, column)
        if len(re.split(r"[|\t]", row.strip(" |\t"))) <= 2:
            return (0, len(row), None)
        if not header and selection and selection.material_text is not None and not unit_column:
            return (0, len(row), column)
        return None

    def locate(self, excerpt, field, raw, token, unit, *, strict, selection, context):
        pattern = r"\s+".join(map(re.escape, excerpt.split()))
        selected_line = selection.metadata.get("field_lines", {}).get(field) if selection else None
        found = None
        for match in re.finditer(pattern, self.text):
            first = bisect_right(self.starts, match.start())
            last = bisect_right(self.starts, match.end() - 1)
            target = selected_line or (first if context else None)
            if target and not first <= target <= last:
                continue
            for line in (target,) if target else range(first, last + 1):
                start = self.starts[line - 1]
                stop = self.starts[line] if line < len(self.starts) else len(self.text)
                row = self.text[start:stop].rstrip("\r\n")
                header = _header(row, field)
                scope = self._scope(start, row, selection, header)
                if not scope:
                    continue
                left, right, column = scope
                lower, upper = match.start() - start, match.end() - start
                for end, unit_line, offset, kind in self._pairs(
                    row, line, field, raw, token, unit, strict, context, match, column, header,
                ):
                    if not (max(left, lower) <= end - len(raw) and end <= min(right, upper)):
                        continue
                    if re.search(r"\d,$", row[:end - len(raw)]):
                        continue
                    if kind in ("header", "key") and lower > len(row) - len(row.lstrip(" \t|")):
                        continue
                    origin = self.starts[unit_line - 1] + offset
                    if token and not (match.start() <= origin and origin + len(token) <= match.end()):
                        continue
                    if kind not in ("key", "header", "legend", "separate_line") and offset + len(token) > right:
                        continue
                    spans = {"value_span": _span(line, end - len(raw), len(raw)),
                             "unit_span": _span(unit_line, offset, len(token)) if token else None,
                             "unit_binding": kind, "model_column": column}
                    if found and found != spans:
                        return None
                    found = spans
        return found

    def _pairs(self, row, line, field, raw, token, unit, strict, context, match, column, header):
        if field == "IDCMax" and re.search(r"\bIMaxDC\b", row, re.I):
            return
        if header:
            printed, offset, begin, kind = header
            if not token or printed != token:
                return
            cells = row[begin:].strip().rstrip("|").strip()
            if not all(DECIMAL_LITERAL.fullmatch(cell.strip()) for cell in re.split(r"[|\t]", cells)):
                return
            if column is None and re.search(r"[|\t]", cells):
                return
            for end in _number_token_positions(row, raw):
                if end - len(raw) >= begin:
                    yield end, line, offset, kind
            return
        if context in ("legend", "separate_line"):
            if line >= len(self.starts):
                return
            origin = _context_unit(self.text, self.starts[line], match.end(), token, context)
            if origin is None:
                return
            unit_line = bisect_right(self.starts, origin)
            for end in _number_token_positions(row, raw):
                yield end, unit_line, origin - self.starts[unit_line - 1], context
            return
        for end, offset, kind in _unit_pairs(row, raw, token, strict_lexer=strict, expected_unit=unit, field=field):
            if token and re.match(r"(?:[/²³°%_]|\s*/\s*[A-Za-z°%])", row[offset + len(token):]):
                continue
            yield end, line, offset, kind
