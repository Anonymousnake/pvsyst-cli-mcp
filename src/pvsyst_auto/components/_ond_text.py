"""Conservative OND table reader. Never use a model's power code as evidence."""
from __future__ import annotations

import re
from decimal import Decimal

from .source_binding import (DECIMAL_LITERAL, _COUNT_WORD, _contains_model, _unit_matches,
                             _unit_token_follows_number)

Hit = tuple[float, str, str, str, str]
_MODEL = re.compile(
    r"(?<![\w.-])(?:PVS-\d+|PVP\d+|SUN\d+|SG\d+|GW\d+|STP[ -]?\d+|Solis[-\d]|S[56]-|"
    r"[A-Z]{2,8}\d+-)[A-Z0-9._-]*[A-Z0-9](?![\w.-])", re.I | re.ASCII)
_MAX = r"max(?:imum)?\.?"
_POWER = r"(?:ac\s+)?(?:output\s+)?(?:active\s+)?power"
_LABELS = {
    "PNomConv": rf"pnom\s+ac|(?:rated|nominal)\s+{_POWER}|(?:额定|标称)(?:交流)?(?:输出)?(?:有功)?功率",
    "PMaxOUT": rf"{_MAX}\s+(?:(?:ac|output)\s+)+(?:active\s+)?power|最大(?:交流)?(?:输出)?有功功率|最大(?:交流)?输出功率",
    "apparent": rf"{_MAX}\s+(?:ac\s+)?(?:output\s+)?apparent\s+power|最大(?:交流)?(?:输出)?视在功率",
    "VAbsMax": rf"{_MAX}\s+(?:(?:\(?dc\)?\s+)?input|dc)\s+voltage|最大(?:直流)?输入电压",
    "VOutConv": r"(?:rated|nominal)\s+(?:ac\s+)?(?:output\s+|grid\s+)?voltage|grid\s+voltage|ac\s+output\s+voltage|(?:额定|标称)(?:交流)?(?:电网|输出|并网)?电压",
    "range": r"(?:mppt?|mpp tracker)\s*(?:operating\s+|working\s+)?voltage\s+(?:range|window)|(?:operating\s+)?voltage range of mppt|mppt?\s*(?:工作|跟踪)?电压范围",
    "EfficMax": rf"(?:{_MAX}|peak)\s+(?:inverter\s+|conversion\s+)?eff(?:iciency|\.)?|(?:最高|最大)(?:转换)?效率",
    "EfficEuro": r"(?:cec\s*/\s*)?euro(?:pean)?\.?\s*(?:/\s*cec\s+)?(?:weighted\s+)?eff(?:iciency|\.)?|weighted efficiency\s*\(euro(?:pean)?\)|欧洲(?:加权)?效率",
    "NbMPPT": r"(?:number|no\.?)\s+of\s+(?:independent\s+)?mpp(?:t)?(?:\s+trackers?|s)?|mppt\s+(?:tracker\s+)?count|mppt\s*(?:数量|路数|个数|数)|独立mppt路数",
    "NbInputs": r"(?:number|no\.?)\s+of\s+(?:dc\s+)?inputs|(?:total\s+)?dc\s+inputs|(?:dc\s+)?input\s+count",
    "VMppMin": r"minimum\s+mppt\s+voltage",
    "VMPPMax": r"maximum\s+mppt\s+voltage",
    "IDCMax": rf"{_MAX}\s+(?:total\s+(?:dc\s+)?input|dc\s+input)\s+current|最大(?:直流)?总输入电流|最大(?:直流)?输入总电流",
    "per": rf"{_MAX}\s+(?:dc\s+)?input current\s*(?:per|/)\s*mppt|每路\s*mppt\s*最大输入电流",
}
_ROWS = re.compile("|".join(f"(?P<{k}>{v}|{k})" for k, v in _LABELS.items()), re.I)
_LIMITS = {
    "PNomConv": ("kW", 0.1, 10000), "PMaxOUT": ("kW", 0.1, 12000),
    "apparent": ("kVA", 0.1, 12000), "VAbsMax": ("V", 400, 2000),
    "VOutConv": ("V", 110, 1200), "VMppMin": ("V", 10, 2000),
    "VMPPMax": ("V", 50, 2000), "EfficMax": ("%", 85, 99.9),
    "EfficEuro": ("%", 85, 99.9), "NbMPPT": ("count", 1, 64), "NbInputs": ("count", 1, 2048),
    "IDCMax": ("A", 10, 20000), "per": ("A", 1, 2000),
}
_NUM = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)"
# The shared binder is authoritative about dimensional words in count phrases.
_COUNT = rf"(?:[A-Za-z]+(?:-[A-Za-z]+)* ){{0,2}}(?:MPPT trackers?|{_COUNT_WORD.pattern})"
_UNIT = rf"(?:k?VA(?!c)|k?W|V(?:ac|dc)?|%|A|{_COUNT}|路|个)(?![a-z])"
_WIRING = (r"(?:(?:[13]|single|three)[ -]+phase|3\s*[WP]\s*\+\s*N\s*\+\s*PE|"
           r"3\s*/\s*N\s*/\s*PE|L1\s*/\s*L2\s*/\s*L3|50\s*/\s*60\s*Hz)")
_GRID_SUFFIX = re.compile(rf"(\d\s*V(?:ac)?)(?:[\s,，]+{_WIRING})+(?=\s*(?:[|;]|$))", re.I)
_VALUE = re.compile(rf"({_NUM})\s*({_UNIT})?", re.I)
_RANGE = re.compile(rf"({_NUM})\s*(V(?:dc)?)?\s*(?:[-~–—～至]|to)\s*({_NUM})\s*(V(?:dc)?)?", re.I)
_PAIR = re.compile(rf"({_NUM})\s*(V(?:ac)?)?\s*/\s*({_NUM})\s*(V(?:ac)?)?", re.I)


def _decimal(raw: str) -> Decimal:
    grouped = re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", raw)
    return Decimal(raw.replace(",", "" if grouped else "."))


def _hit(key, row, raw, unit):
    canonical, lo, hi = _LIMITS[key]
    value = _decimal(raw)
    token = unit.lower()
    if canonical in ("kW", "kVA"):
        if token not in (canonical.lower(), canonical[1:].lower()):
            return None
        if not token.startswith("k"):
            value /= 1000
    elif canonical == "count":
        if not _unit_matches("count", unit, strict_lexer=False) or value != int(value):
            return None
    elif canonical == "V":
        if token not in ("v", "vac" if key == "VOutConv" else "vdc"):
            return None
    elif token != canonical.lower():
        return None
    if lo <= value <= hi:
        return float(value), canonical, row, raw, unit
    return None


def _cells(key, tail, row):
    # Ignore wiring notation, not extra voltage choices.
    if key == "VOutConv":
        tail = _GRID_SUFFIX.sub(r"\1", tail)
    # Strip only a parenthesized label alias before its delimiter. Numeric cells
    # still have to consume the entire remainder and carry the correct unit.
    alias = re.match(r"\s*\(([A-Za-z][A-Za-z0-9 _.-]{0,29})\)\s*[:：=]", tail)
    if alias:
        name = alias[1].strip()
        same_field = re.fullmatch(rf"(?:{_LABELS[key]}|{key})", name, re.I)
        if same_field or (key == "PNomConv" and name.casefold() == "pnom"):
            tail = tail[alias.end():]
    heading = re.match(rf"[\s:：|]*(?:\(|\[)\s*({_UNIT})\s*[\])]", tail, re.I)
    if heading:
        tail = tail[heading.end():]
    tail = tail.strip(" :=：|\t")
    pattern = _RANGE if key == "range" else _PAIR if key == "VOutConv" and "/" in tail else _VALUE
    matches = list(pattern.finditer(tail))
    if not matches or len(matches) > 64:
        return []
    end = 0
    for match in matches:
        if heading and any(u and u.casefold() != heading[1].casefold() for u in match.groups()[1::2]):
            return []  # An explicit cell unit contradicts the heading.
        gap = tail[end:match.start()].strip()
        if gap not in ("", "|", ";") or (end and match.start() == end and not tail[end-1].isspace()):
            return []
        end = match.end()
    if tail[end:].strip():
        return []
    shared = heading[1] if heading else matches[-1].groups()[-1] or ""
    cells = []
    for match in matches:
        if pattern is _VALUE:
            raw, unit = match.groups()
            cell = (_hit(key, row, raw, unit or shared),)
        else:
            a, ua, b, ub = match.groups()
            if pattern is _PAIR:
                if (_decimal(a), _decimal(b)) not in ((220, 380), (230, 400), (240, 415), (277, 480)):
                    return []
                cell = (_hit(key, row, b, ub or ua or shared),)
            else:
                cell = (_hit("VMppMin", row, a, ua or ub or shared),
                        _hit("VMPPMax", row, b, ub or ua or shared))
        if None in cell:
            return []
        cells.append(cell)
    return cells


def _headers(text):
    headers = {}
    for n, row in enumerate(text.splitlines()):
        names = _MODEL.findall(row)
        if not names and re.match(r"\s*(?:model|型号)", row, re.I):
            names = re.findall(r"\b(?=[A-Z0-9.-]*\d)[A-Z][A-Z0-9._-]{2,}\b", row, re.I)
        if names:
            headers[n] = names
    return headers


def literal_model_alias(text: str, model: str, names) -> str | None:
    """A longer marketed name must occur verbatim and identify exactly one header token."""
    requested = " ".join(model.split())
    if not _contains_model(" ".join(text.split()), requested):
        return None
    matches = [name for name in names if _contains_model(requested, name)]
    return matches[0] if len(matches) == 1 else None


def extract_ond(text: str, model: str | None = None):
    # Datasheets pasted as paragraphs may separate labeled clauses rather than
    # rows. Split only before a recognized label; preserve numeric table columns.
    text = re.sub(r"[;,:，；][ \t]*(?=" + _ROWS.pattern + r")", "\n", text, flags=re.I)
    headers = _headers(text)
    names = {s.casefold(): s for group in headers.values() for s in group}
    selected = names.get(model.strip().casefold()) if model else (
        next(iter(names.values())) if len(names) == 1 else None)
    if model and not selected:
        selected = literal_model_alias(text, model, names.values())
    meta = {"detected_models": list(names.values()), "selected_model": selected}
    fields = {}
    ambiguous = set()
    columns = []
    for n, line in enumerate(text.splitlines()):
        if n in headers:
            columns = headers[n]
            continue
        row = line.strip()
        clean = row.strip("| \t*")
        label = _ROWS.match(clean)
        if not label:
            continue
        key = label.lastgroup
        tail = clean[label.end():].lstrip("*")
        if key in ("IDCMax", "NbInputs") and re.search(r"per|/|每|mppt", tail, re.I):
            continue
        cells = _cells(key, tail, row)
        keys = ("VMppMin", "VMPPMax") if key == "range" else (key,)
        indices = [i for i, s in enumerate(columns) if selected and s.casefold() == selected.casefold()]
        if columns and selected and not indices:
            continue
        if len(cells) == len(columns) and len(indices) == 1:
            cells = [cells[indices[0]]]
        elif len(cells) > 1 and len(cells) != len(columns):
            cells = []
        for i, field in enumerate(keys):
            candidates = [cell[i] for cell in cells]
            if field in fields:
                candidates.append(fields[field])
            if not cells or len({hit[0] for hit in candidates}) != 1:
                ambiguous.add(field)
            else:
                fields[field] = candidates[0]
    for field in ambiguous:
        fields.pop(field, None)
    if "per" in fields:
        amps = fields.pop("per")[0]
        meta["max_input_current_per_mppt_a"] = amps
        if "NbMPPT" in fields:
            meta["inferred_total_idc_max_a"] = round(amps * fields["NbMPPT"][0], 2)
    # Apparent power isn't active power. Keep its own evidence, never relabel VA as W.
    if "apparent" in fields:
        value, unit, row, raw, token = fields.pop("apparent")
        meta["max_apparent_power"] = dict(value=value, unit=unit, excerpt=row,
                                          source_value_text=raw, source_unit_text=token)
    meta["ambiguous_fields"] = sorted(ambiguous)
    return fields, meta


def bindable(hit: Hit) -> bool:
    """Only emit literal citations. The binder never rescales or strips grouping."""
    value, unit, row, raw, token = hit
    return bool(token and DECIMAL_LITERAL.fullmatch(raw) and Decimal(raw) == Decimal(str(value))
                and len(row) <= 4000 and _unit_matches(unit, token)
                and _unit_token_follows_number(row, raw, token, strict_lexer=False, expected_unit=unit))
