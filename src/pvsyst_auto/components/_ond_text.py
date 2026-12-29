"""Conservative OND table reader. Never use a model's power code as evidence."""
from __future__ import annotations

import re
from decimal import Decimal

from .source_binding import (DECIMAL_LITERAL, _COUNT_WORD, _contains_model, _unit_matches,
                             _unit_token_follows_number)
from ._ond_ratings import finish_ratings, prose_ratings
from ._ond_topology import MODEL_SECTION, extract_ond_topology, prose_sentences

Hit = tuple[float, str, str, str, str]
_MODEL = re.compile(
    r"(?<![\w.-])(?:PVS-\d+|PVP\d+|SUN\d+|SG\d+|GW\d+|STP[ -]?\d+|Solis[-\d]|S[56]-|"
    r"[A-Z]{2,8}\d+-)[A-Z0-9._-]*[A-Z0-9](?![\w.-])", re.I | re.ASCII)
_MAX = r"max(?:imum)?\.?"
_POWER = r"(?:ac\s+)?(?:output\s+)?(?:active\s+)?power"
_LABELS = {
    "PNomConv": rf"pnom\s+ac|(?:rated|nominal)\s+{_POWER}|(?:额定|标称)(?:交流)?(?:输出)?(?:有功)?功率",
    "PMaxOUT": rf"{_MAX}\s+(?:(?:ac|output)\s+)+(?:active\s+)?power|{_MAX}\s+active\s+power|(?:ac\s+)?(?:{_MAX}\s+continuous|continuous\s+{_MAX})\s+(?:ac\s+)?active(?:\s+output)?(?:\s+power)?\b|最大(?:交流)?(?:输出)?有功功率|最大(?:交流)?输出功率",
    "apparent": rf"{_MAX}\s+(?:ac\s+)?(?:output\s+)?apparent\s+power|最大(?:交流)?(?:输出)?视在功率",
    "VAbsMax": rf"(?:absolute\s+)?{_MAX}\s+(?:(?:\(?dc\)?\s+)?input|dc)\s+voltage|最大(?:直流)?输入电压",
    "nominal_dc_voltage_v": r"(?:rated|nominal)\s+(?:dc\s+input|dc|input)\s+voltage|nominal\s+dc(?=\s*[:=])|(?:额定|标称)(?:直流)?输入电压|(?:额定|标称)直流(?:工作)?电压",
    "start_voltage_v": r"start[- ]?up(?:\s+voltage)?(?=\s*[:=]|\s+\d)",
    "terminal_rating_a": r"terminal\s+rating",
    "Night_Loss": r"night\s+(?:draw|loss|consumption)",
    "VOutConv": r"(?:rated|nominal)\s+(?:ac\s+)?(?:output\s+|grid\s+)?voltage|grid\s+voltage|ac\s+output\s+voltage|(?:transformerless\s+)?(?:single|three)[ -]+phase\s+output(?=\s*[,|:=\d])|(?:额定|标称)(?:交流)?(?:电网|输出|并网)?电压",
    "range": r"(?:mppt?|mpp tracker)\s*(?:operating\s+|working\s+)?voltage\s+(?:range|window)|(?:operating\s+)?voltage range of mppt|mppt?\s*(?:工作|跟踪)?电压范围",
    "EfficMax": rf"(?:{_MAX}|peak)\s+(?:inverter\s+|conversion\s+)?eff(?:iciency|\.)?|(?:最高|最大)(?:转换)?效率",
    "EfficEuro": r"(?:cec\s*/\s*)?euro(?:pean)?\.?\s*(?:/\s*cec\s+)?(?:weighted\s+)?eff(?:iciency|\.)?|weighted efficiency\s*\(euro(?:pean)?\)|欧洲(?:加权)?效率",
    "NbMPPT": r"(?:number|no\.?)\s+of\s+(?:independent\s+)?mpp(?:t)?(?:\s+trackers?|s)?|mppt\s+(?:tracker\s+)?count|mppt\s*(?:数量|路数|个数|数)|独立mppt路数",
    "inputs_per_mppt": (
        rf"(?:{_MAX}\s+)?(?:(?:number|no\.?)\s+of\s+)?(?:dc\s+|pv\s+|input\s+)?(?:inputs?|strings?)\s*(?:per|/)\s*mppt"
        rf"|每路\s*mppt\s*(?:最大)?(?:输入)?(?:组串|输入)(?:数|路数)|(?:最大)?(?:输入)?组串数\s*/\s*mppt"
    ),
    "NbInputs": (
        r"(?:(?:max(?:imum)?\.?\s+)?(?:number|no\.?)\s+of\s+(?:dc\s+)?(?:input\s+strings?|inputs?))"
        r"|(?:total\s+)?dc\s+inputs|(?:dc\s+)?input\s+count|(?:最大)?(?:直流)?输入(?:路数|组串数|总数)|直流组串数"
    ),
    "VMppMin": r"minimum\s+mppt\s+voltage",
    "VMPPMax": r"maximum\s+mppt\s+voltage",
    "max_isc_per_mppt_a": (
        rf"(?:{_MAX}\s+)?(?:dc\s+|pv\s+|input\s+)?(?:short[- ]?circuit\s+current|isc(?:\s+pv)?)\s*(?:\(\s*)?(?:per|/)\s*mppt(?:\s*\))?"
        rf"|每路\s*mppt\s*(?:最大)?短路电流|最大短路电流\s*(?:/|每路)\s*mppt"
    ),
    "max_input_current_per_mppt_a": rf"{_MAX}\s+(?:dc\s+)?(?:operating\s+)?(?:input\s+)?current\s*(?:per|/)\s*mppt|每路\s*mppt\s*最大输入电流",
    "IDCMax": rf"{_MAX}\s+(?:total\s+(?:dc\s+)?input|dc(?:\s+input)?)\s+current|{_MAX}\s+input\s+current(?=\s*\(\s*idcmax\s*\))|最大(?:直流)?总输入电流|最大(?:直流)?输入总电流",
    "phases": r"(?:number|no\.?)\s+of\s+phases|(?:ac\s+|grid\s+|output\s+)?phases?(?=\s*(?:[:=：|;；]|\d))|相数",
}
_ROWS = re.compile("|".join(f"(?P<{k}>{v}|{k})" for k, v in _LABELS.items()), re.I)
_LIMITS = {
    "PNomConv": ("kW", 0.1, 10000), "PMaxOUT": ("kW", 0.1, 12000),
    "apparent": ("kVA", 0.1, 12000), "VAbsMax": ("V", 400, 2000),
    "nominal_dc_voltage_v": ("V", 100, 1800), "start_voltage_v": ("V", 1, 2000),
    "terminal_rating_a": ("A", 0.1, 2000), "Night_Loss": ("W", 0, 10000),
    "VOutConv": ("V", 110, 1200), "VMppMin": ("V", 10, 2000),
    "VMPPMax": ("V", 50, 2000), "EfficMax": ("%", 85, 99.9),
    "EfficEuro": ("%", 85, 99.9), "NbMPPT": ("count", 1, 64),
    "inputs_per_mppt": ("count", 1, 64), "NbInputs": ("count", 1, 2048),
    "IDCMax": ("A", 10, 20000), "max_input_current_per_mppt_a": ("A", 1, 2000),
    "max_isc_per_mppt_a": ("A", 1, 3000), "phases": ("count", 1, 3),
}
_NUM = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[.,]\d+)?)"
# The shared binder is authoritative about dimensional words in count phrases.
_COUNT = rf"(?:[A-Za-z]+(?:-[A-Za-z]+)* ){{0,2}}(?:MPPT trackers?|{_COUNT_WORD.pattern})"
_UNIT = rf"(?:k?VA(?!c)|k?W|V(?:ac|dc)?|%|A|{_COUNT}|路|个|串)(?![a-z])"
_WIRING = (r"(?:(?:[13]|single|three)[ \-\u2010\u2011\u2013]+phase|3\s*[WP]\s*\+\s*N\s*\+\s*PE|"
           r"3\s*/\s*N\s*/\s*PE|L1\s*/\s*L2\s*/\s*L3|50\s*/\s*60\s*Hz)")
_GRID_SUFFIX = re.compile(rf"(\d\s*V(?:ac)?)(?:[\s,，]+(?:\(\s*{_WIRING}\s*\)|{_WIRING}))+(?=\s*(?:[|;]|$))", re.I)
_FREQUENCY = re.compile(r"(?:50(?:\s*/\s*60)?|60)\s*Hz", re.I)
_FREQUENCY_SUFFIX = re.compile(rf"(?<=[^|;:=：\s])(?<!Hz)\s*;\s*{_FREQUENCY.pattern}(?=\s*(?:[|;]|$))", re.I)
_TEMP_RATING_SUFFIX = re.compile(
    r"(\d(?:\s*k?(?:W|VA))?)[\s,，]*(?:"
    r"(?:@|at)\s*[+-]?\d+(?:[.,]\d+)?\s*(?:°\s*C|℃|deg\s*C|C\b|°\s*F|℉)"
    r"|[(\（]\s*(?:(?:@|at)\s*)?[+-]?\d+(?:[.,]\d+)?\s*(?:°\s*C|℃|deg\s*C|°\s*F|℉)\s*[)\）]"
    r")(?=\s*(?:[|;]|$))",
    re.I,
)
_PER_MPPT_PAREN = re.compile(
    r"\s*[(\（]\s*(?:(\d+)\s*(?:(?:dc\s+|pv\s+)?(?:inputs?|strings?|路|串)\s*)?(?:per|/)\s*mppt"
    r"|每路\s*mppt\s*(\d+)\s*(?:路|串)?)\s*[)\）]\s*$",
    re.I,
)
_CURRENT_NOTE = re.compile(
    rf"(?<![\w.,+-])(({_NUM})\s*A)\s*[(（]\s*({_NUM})\s*A\s*"
    r"(?:(?:per\s+|/\s*)(?:mppt(?:\s+tracker)?|input|string|tracker)|每路(?:\s*mppt)?)\s*[)）](?=\s*(?:[|;]|$))",
    re.I,
)
_NON_MODEL_STD = re.compile(r"^(?:IEC|IEEE|ISO|UL|EN|VDE|DIN|ANSI|NEMA|GB|NB)\d*-", re.I)
_PHASE_LITERAL = re.compile(r"(?<![\w.+-])([13])(?:\s*[-\u2010\u2011\u2013]\s*|\s+)(phases?)\b", re.I | re.ASCII)
_PHASE_INFERRED = re.compile(
    r"(?<![\w-])(?:(?P<p3>three[ -]+phase|3\s*[WP]\s*\+\s*N\s*\+\s*PE|"
    r"3\s*/\s*N\s*/\s*PE|L1\s*/\s*L2\s*/\s*L3)|(?P<p1>single[ -]+phase))(?![\w-])",
    re.I | re.ASCII,
)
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
        if key == "phases" and int(value) not in (1, 3):
            return None
    elif canonical == "V":
        if token not in ("v", "vac" if key == "VOutConv" else "vdc"):
            return None
    elif token != canonical.lower():
        return None
    if lo <= value <= hi:
        return float(value), canonical, row, raw, unit
    return None


def _strip_heading(key: str, tail: str) -> tuple[str, str | None]:
    # Strip only a same-field alias (parenthesized or bilingual duplicate) before its delimiter.
    # Numeric cells still have to consume the entire remainder and carry the correct unit.
    alias = re.match(
        r"\s*(?:[(（]\s*([^)）]{1,45})\s*[)）]|[/／]\s*([^|;:=：\n\d]{2,45})"
        r"|[ \t]+([\u4e00-\u9fff][^\d|;:=：\n]{1,30})|[ \t]+([A-Za-z][A-Za-z0-9 ._-]{2,45}))\s*(?=[|;:=：])",
        tail,
    )
    if alias:
        name = (alias[1] or alias[2] or alias[3] or alias[4]).strip()
        same_field = re.fullmatch(rf"(?:{_LABELS[key]}|{key})", name, re.I)
        if same_field or (key == "PNomConv" and name.casefold() == "pnom"):
            tail = tail[alias.end():]
    heading = re.match(rf"[\s:：]*[|;]?\s*(?:\(|\[)\s*({_UNIT})\s*[\])]", tail, re.I)
    return (tail[heading.end():], heading[1]) if heading else (tail, None)


def _cells(key, tail, row, *, column_separator=None, heading=None):
    # Ignore wiring notation, not extra voltage choices.
    if key == "VOutConv":
        tail = _GRID_SUFFIX.sub(r"\1", tail)
        if column_separator is None:
            tail = re.sub(rf"(?<=V)\s+line[- ](?:to[- ])?line(?:,\s*{_FREQUENCY.pattern})?$", "", tail, flags=re.I)
            tail = tail.lstrip(", ")
    elif key in ("PNomConv", "PMaxOUT", "apparent"):
        tail = _TEMP_RATING_SUFFIX.sub(r"\1", tail)
        if column_separator is None:
            tail = re.sub(r"(?<=kW)\s+(?:per inverter|continuous(?: at unity PF)?)$", "", tail, flags=re.I)
    tail = tail.strip(" :=：|\t")
    pattern = _RANGE if key == "range" else _PAIR if key == "VOutConv" and "/" in tail else _VALUE
    matches = list(pattern.finditer(tail))
    if not matches or len(matches) > 64:
        return []
    end = 0
    for match in matches:
        if heading and any(u and u.casefold() != heading.casefold() for u in match.groups()[1::2]):
            return []  # An explicit cell unit contradicts the heading.
        gap = tail[end:match.start()].strip()
        if end and column_separator and gap != column_separator:
            return []  # Alternatives inside one model cell cannot create more columns.
        if gap not in ("", "|", ";") or (end and match.start() == end and not tail[end-1].isspace()):
            return []
        end = match.end()
    if tail[end:].strip():
        return []
    shared = heading or matches[-1].groups()[-1] or ""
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
        names = [m for m in _MODEL.findall(row) if not _NON_MODEL_STD.match(m)]
        if not names and re.match(r"\s*(?:model|(?:产品|逆变器)?型号)", row, re.I):
            names = [m for m in re.findall(r"\b(?=[A-Z0-9.-]*\d)(?=[A-Z0-9.-]*[A-Z])[A-Z0-9._-]{3,}\b", row, re.I)
                     if not _NON_MODEL_STD.match(m)]
        if not names and (section := MODEL_SECTION.fullmatch(row.strip())):
            names = [section[1].strip()]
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


def _scan_phase_cell(cell: str, row: str, *, allow_bare: bool = False) -> tuple[set[int], list[Hit]]:
    """Extract unambiguous phase counts from one cell without fabricating literals."""
    values: set[int] = set()
    hits: list[Hit] = []
    for match in _PHASE_LITERAL.finditer(cell):
        val = int(match[1])
        values.add(val)
        hits.append((float(val), "count", row, match[1], match[2]))
    for match in _PHASE_INFERRED.finditer(cell):
        values.add(3 if match.group("p3") else 1)
    if allow_bare and values:
        # A suffix may apply to only the last option in "1 or 3-phase".
        values.update(int(v) for v in re.findall(r"(?<![\w.+-])[13](?![\w.])", cell))
    if allow_bare and not values:
        stripped = cell.strip(" :=：|\t")
        if re.fullmatch(r"\d+", stripped):
            val = int(stripped)
            values.add(val)
            if val in (1, 3):
                hits.append((float(val), "count", row, stripped, ""))
    return values, hits


def _table_row(line: str, model_count: int) -> str:
    """Remove a Markdown frame, retaining empty cells and the original citation separately."""
    raw = line.strip(" *")
    if "|" in raw:
        framed = raw.startswith("|")
        raw = raw.removeprefix("|")
        if framed or raw.count("|") > model_count:
            raw = raw.removesuffix("|")
    else:
        raw = raw.lstrip("\t").replace("\t", "|")
    return raw.lstrip(" \t*")


def _prose_rows(text: str) -> str:
    rows = []
    for line in text.splitlines():
        if "|" in line or "\t" in line:
            rows.append(line)
            continue
        for sentence in prose_sentences(line):
            clauses = re.sub(r"(?:[;；,:，]\s*(?:and\s+)?|\s+and\s+)(?=" + _ROWS.pattern + r")",
                             "\n", sentence, flags=re.I)
            rows.append(re.sub(r"[;；](?=\s*[A-Za-z])(?!\s*(?:or|alternatively)\b)"
                               r"(?![^\n]*\d\s*k?V(?:ac|dc|olts?)?\b)", "\n", clauses, flags=re.I))
    return "\n".join(rows)


def extract_ond(text: str, model: str | None = None):
    original_text = text
    text = _prose_rows(text)
    headers = _headers(text)
    names = {s.casefold(): s for group in headers.values() for s in group}
    selected = names.get(model.strip().casefold()) if model else (
        next(iter(names.values())) if len(names) == 1 else None)
    if model and not selected:
        selected = literal_model_alias(text, model, names.values())
    meta = {"detected_models": list(names.values()), "selected_model": selected}
    if model and names and not selected:
        return {}, {**meta, "ambiguous_fields": []}
    fields = {}
    ambiguous = set()
    columns = []
    global_phase_vals: set[int] = set()
    global_phase_hits: list[Hit] = []
    col_phase_vals: set[int] = set()
    col_phase_hits: list[Hit] = []

    def merge_cells(keys, cells, indices):
        if len(cells) == len(columns) and len(indices) == 1:
            cells = [cells[indices[0]]]
        elif len(cells) > 1 and len(cells) != len(columns):
            cells = []
        for position, field in enumerate(keys):
            candidates = [cell[position] for cell in cells]
            if field in fields:
                candidates.append(fields[field])
            if not cells or len({hit[0] for hit in candidates}) != 1:
                ambiguous.add(field)
            else:
                fields[field] = (candidates[0] if len(candidates) == 1 else
                                 max(candidates, key=lambda hit: (bindable(hit), len(hit[2]))))

    for n, line in enumerate(text.splitlines()):
        row = line.strip()
        clean = row.strip("| \t*")
        if n in headers:
            columns = headers[n]
            if len(columns) == 1 and selected == columns[0]:
                vals, hits = _scan_phase_cell(clean, row)
                global_phase_vals.update(vals)
                global_phase_hits.extend(hits)
            continue
        label = _ROWS.match(clean)
        indices = [i for i, s in enumerate(columns) if selected and s.casefold() == selected.casefold()]
        if columns and not indices and (selected or len(columns) == 1):
            continue
        if len(columns) <= 1 and (len(names) <= 1 or indices):
            for field, hit in prose_ratings(clean):
                merge_cells((field,), [(hit,)] if hit else [], indices)
        table_row = _table_row(line, len(columns)) if len(columns) > 1 else clean
        table_row = table_row.replace("；", ";")
        if not label:
            table_row = _FREQUENCY_SUFFIX.sub("", table_row)
            if len(columns) > 1 and ("|" in table_row or ";" in table_row):
                parts = table_row.split("|" if "|" in table_row else ";")
                if len(parts) == len(columns) + 1 and len(indices) == 1:
                    vals, hits = _scan_phase_cell(parts[1 + indices[0]], row)
                    col_phase_vals.update(vals)
                    col_phase_hits.extend(hits)
                continue  # Unaligned wiring cells are not shared model evidence.
            vals, hits = _scan_phase_cell(clean, row)
            global_phase_vals.update(vals)
            global_phase_hits.extend(hits)
            continue
        key = label.lastgroup
        keys = ("VMppMin", "VMPPMax") if key == "range" else (key,)
        tail, heading = _strip_heading(key, table_row[label.end():].lstrip("*"))
        if key in ("phases", "VOutConv"):
            # Remove frequency metadata for parsing only. Cite the unmodified row.
            tail = _FREQUENCY_SUFFIX.sub("", tail)
            if len(columns) <= 1:
                tail = tail.strip(" ;")
        column_separator = None
        if len(columns) > 1 and ("|" in tail or ";" in tail):
            column_separator = "|" if "|" in tail else ";"
            tail = tail.lstrip()
            if tail.count(column_separator) >= len(columns):
                tail = tail.lstrip(" :=：\t")
            tail = tail.removeprefix(column_separator).strip(" :=：\t")
            parts = [p.strip() for p in tail.split(column_separator)]
            if key in ("phases", "VOutConv"):
                parts = ["" if _FREQUENCY.fullmatch(part) else part for part in parts]
            if len(parts) not in (1, len(columns)):
                ambiguous.update(keys)
                continue
            # Preserve empty model cells before numeric parsing can turn a lone
            # sibling rating into a shared specification.
            if not all(parts):
                if len(indices) != 1 or len(parts) != len(columns) or not parts[indices[0]]:
                    continue
                tail = parts[indices[0]]
        else:
            parts = [p.strip() for p in tail.strip(" :=：|\t").split("|")]
        if key in ("phases", "VOutConv"):
            allow_bare = key == "phases"
            phase_values, phase_evidence = global_phase_vals, global_phase_hits
            global_phase_vals.update(_scan_phase_cell(label[0], row)[0])
            if len(columns) > 1 and len(parts) == len(columns) and len(indices) == 1:
                parts = [parts[indices[0]]]
                phase_values, phase_evidence = col_phase_vals, col_phase_hits
            # Residual alternatives need consistent literal evidence, even in one model's cell.
            if allow_bare:
                parts = [part for cell in parts for part in cell.split(";")]
            scans = [_scan_phase_cell(part, row, allow_bare=allow_bare) for part in parts]
            for vals, _ in scans:
                phase_values.update(vals)
            if all(hits for _, hits in scans):
                phase_evidence.extend(scans[0][1])
            if key == "phases":
                continue
        if key == "IDCMax":
            # A separately printed branch current can equal the total on a single-MPPT inverter.
            tail = _CURRENT_NOTE.sub(lambda m: m[1] if _decimal(m[2]) >= _decimal(m[3]) else m[0], tail)
            if column_separator and len(indices) == 1 and re.search(r"per|/|每|mppt", tail, re.I):
                parts = tail.split(column_separator)
                if len(parts) == len(columns) and all(re.match(r"\s*\d", p) for p in parts):
                    tail = parts[indices[0]]
        extra_per_mppt: list[tuple[Hit,]] | None = None
        if key == "NbInputs":
            raw_in = tail.strip(" :=：|\t")
            in_parts = [p.strip() for p in raw_in.split(column_separator)] if column_separator else [raw_in]
            cleaned_parts: list[str] = []
            per_raws: list[str | None] = []
            found_paren = False
            for part in in_parts:
                m_per = _PER_MPPT_PAREN.search(part)
                if m_per and part[:m_per.start()].strip():
                    found_paren = True
                    cleaned_parts.append(part[:m_per.start()].strip())
                    per_raws.append(m_per.group(1) or m_per.group(2))
                else:
                    cleaned_parts.append(part)
                    per_raws.append(None)
            if found_paren:
                tail = (column_separator or "|").join(cleaned_parts)
                if all(v is not None for v in per_raws):
                    extra_per_mppt = _cells("inputs_per_mppt", " | ".join(str(v) for v in per_raws), row)
                elif len(in_parts) == len(columns) and len(indices) == 1 and per_raws[indices[0]] is not None:
                    extra_per_mppt = _cells("inputs_per_mppt", str(per_raws[indices[0]]), row)
        if key in ("IDCMax", "NbInputs") and re.search(r"per|/|每|mppt", tail, re.I):
            continue
        cells = _cells(key, tail, row, column_separator=column_separator, heading=heading)
        merge_cells(keys, cells, indices)
        if extra_per_mppt:
            merge_cells(("inputs_per_mppt",), extra_per_mppt, indices)
    phase_vals = col_phase_vals if col_phase_vals else global_phase_vals
    phase_hits = col_phase_hits if col_phase_vals else global_phase_hits
    if len(phase_vals) == 1:
        val = next(iter(phase_vals))
        if val in (1, 3):
            explicit = [h for h in phase_hits if h[4]]
            chosen = explicit[0] if explicit else (phase_hits[0] if phase_hits else None)
            if chosen is not None:
                fields["phases"] = chosen
            else:
                meta["inferred_phases"] = val
    elif len(phase_vals) > 1:
        ambiguous.add("phases")
    for field in ambiguous:
        fields.pop(field, None)
    topology = extract_ond_topology(original_text, selected or model) if selected or len(names) <= 1 else None
    if topology is not None:
        meta["topology"] = {key: value for key, value in topology.items()
                            if key not in ("mppt_hit", "inputs_hit", "terminal_ratings")}
        for rating in topology["terminal_ratings"]:
            merge_cells(("terminal_rating_a",), [(rating,)] if 0.1 <= rating[0] <= 2000 else [], [])
        if topology["status"] != "ok":
            ambiguous.add("NbInputs")
            if not topology["mppt_hit"] or any(issue.startswith("Conflicting MPPT counts") for issue in topology["issues"]):
                ambiguous.add("NbMPPT")
            elif "NbMPPT" not in ambiguous:
                fields["NbMPPT"] = topology["mppt_hit"]
        else:
            derived_input = topology["derived_inputs"] if topology["inputs_hit"] is None else None
            if derived_input is not None and "NbInputs" in fields and fields["NbInputs"][0] != derived_input:
                ambiguous.add("NbInputs")
            for field, hit in (("NbMPPT", topology["mppt_hit"]), ("NbInputs", topology["inputs_hit"])):
                if hit is None or field in ambiguous:
                    continue
                if fields.setdefault(field, hit)[0] != hit[0]:
                    ambiguous.add(field)
            if topology["socket_count"] is not None:
                socket = (topology["socket_count"], "count", topology["socket_excerpt"], topology["socket_value_text"], "")
                if fields.setdefault("inputs_per_mppt", socket)[0] != socket[0]:
                    ambiguous.add("inputs_per_mppt")
            if "NbMPPT" in ambiguous or "inputs_per_mppt" in ambiguous:
                ambiguous.add("NbInputs")
            if derived_input is not None and "NbInputs" not in ambiguous and "NbInputs" not in fields:
                meta["derived_fields"] = {"NbInputs": {
                    "value": derived_input,
                    "unit": "count",
                    "derivation": f"NbMPPT ({int(topology['mppt_hit'][0])}) x sockets per MPPT ({topology['socket_count']})",
                    **{key: topology[key] for key in ("excerpt", "source_position", "socket_excerpt", "socket_position")},
                }}
        for field in ambiguous:
            fields.pop(field, None)
    finish_ratings(fields, meta, ambiguous)
    # Apparent power isn't active power. Keep its own evidence, never relabel VA as W.
    if "apparent" in fields:
        value, unit, row, raw, token = fields.pop("apparent")
        meta["max_apparent_power"] = dict(value=value, unit=unit, excerpt=row,
                                          source_value_text=raw, source_unit_text=token)
    # Extract single-model mechanical dimensions (W x H x D mm/m) and weight (kg) when unambiguous.
    if len(names) <= 1:
        num_p = r"(\d+(?:[.,]\d+)?)"
        len_p = r"[ \t]*(mm|m)?"
        cross_p = r"[ \t]*[×x*][ \t]*"
        dim_re = rf"(?<![\w.,+\-−]){num_p}{len_p}{cross_p}{num_p}{len_p}{cross_p}{num_p}[ \t]*(mm|m)\b"
        for m_dim in re.finditer(dim_re, text, re.I):
            a, ua, b, ub, c, uc = m_dim.groups()
            if bool(ua) != bool(ub):
                continue
            vals_m = []
            for raw_v, u_tok in ((a, ua or uc), (b, ub or uc), (c, uc)):
                val_f = float(raw_v.replace(",", "."))
                metres = val_f * (0.001 if u_tok.lower() == "mm" else 1.0)
                vals_m.append((metres, (val_f, u_tok.lower(), m_dim.group(0), raw_v, u_tok)))
            if not all(0.05 <= m_val <= 6.0 for m_val, _ in vals_m):
                continue
            for k_dim, (_, hit_d) in zip(("Width", "Height", "Depth"), vals_m):
                fields.setdefault(k_dim, hit_d)
            break
        m_wt = re.search(r"(?:weight|重量)[^\d\n]{0,25}(\d+(?:[.,]\d+)?)\s*(kg)\b", text, re.I)
        if m_wt:
            wt_val = float(m_wt.group(1).replace(",", "."))
            if 1.0 <= wt_val <= 20000.0:
                fields.setdefault("Weight", (wt_val, "kg", m_wt.group(0).strip(), m_wt.group(1), m_wt.group(2)))
    meta["ambiguous_fields"] = sorted(ambiguous)
    return fields, meta


def bindable(hit: Hit) -> bool:
    """Only emit literal citations. The binder never rescales or strips grouping."""
    value, unit, row, raw, token = hit
    bare_count = (unit == "count" and token == "" and raw.isascii() and raw.isdigit())
    return bool((token or bare_count) and DECIMAL_LITERAL.fullmatch(raw) and Decimal(raw) == Decimal(str(value))
                and len(row) <= 4000 and _unit_matches(unit, token)
                and _unit_token_follows_number(row, raw, token, strict_lexer=bare_count, expected_unit=unit))
