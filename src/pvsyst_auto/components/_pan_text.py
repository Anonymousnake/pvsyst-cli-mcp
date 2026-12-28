"""Select one PV module column before binding literal STC citations."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from ._pan_columns import heading_candidate, heading_matches, heading_model, resolve_pan_heading

_FieldHit = tuple[float, str, str, str, str]


def _search_field(
    text: str,
    patterns: tuple[str, ...],
    *,
    unit: str,
    default_unit_txt: str,
    min_v: float = -1e9,
    max_v: float = 1e9,
) -> _FieldHit | None:
    """Match pattern returning (float_val, canonical_unit, verbatim_excerpt, source_val_text, source_unit_text)."""
    for pat in patterns:
        m = re.search(pat, text, re.I | re.M)
        if not m:
            continue
        raw_val_txt = m.group(1).strip()
        raw_num = raw_val_txt.replace(",", ".").replace("−", "-")
        try:
            val = float(raw_num)
        except ValueError:
            continue
        if not (math.isfinite(val) and min_v <= val <= max_v):
            continue
        excerpt = m.group(0).strip()
        unit_txt = (m.group(2).strip() if m.lastindex and m.lastindex >= 2 and m.group(2) else default_unit_txt)
        return (val, unit, excerpt, raw_val_txt, unit_txt)
    return None


_TECH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("topcon", re.compile(r"\b(?:topcon|n-?type\s+topcon|tunnel\s+oxide)\b", re.I)),
    ("hjt", re.compile(r"\b(?:hjt|heterojunction|shj)\b", re.I)),
    ("ibc", re.compile(r"\b(?:ibc|abc|hpbc|back\s*contact)\b", re.I)),
    ("cdte", re.compile(r"\b(?:cdte|cadmium\s+telluride)\b", re.I)),
    ("perc", re.compile(r"\b(?:perc|p-?type\s+mono)\b", re.I)),
    ("poly", re.compile(r"\b(?:mtSiPoly|poly(?:crystalline)?|multicrystalline)\b", re.I)),
    ("mono", re.compile(r"\b(?:mtSiMono|mono(?:crystalline)?)\b", re.I)),
)


_SYSTEM_VOLTAGE = r"(?:max(?:imum)?\.?\s+system\s+voltage|最大系统电压)"
_VOLTAGE_VALUE = r"[^\d\n]{0,20}(1000|1500|600|2000)\s*(v)\b"


def _details(text: str) -> tuple[dict[str, _FieldHit], dict[str, Any]]:
    fields: dict[str, _FieldHit] = {}
    meta: dict[str, Any] = {}

    specs: tuple[tuple[str, str, str, float, float, tuple[str, ...]], ...] = (
        ("VMaxIEC", "V", "V", 600.0, 2000.0, (
            rf"(?:vmaxiec|IEC\s+{_SYSTEM_VOLTAGE}|{_SYSTEM_VOLTAGE}[^\d\n]{{0,15}}\bIEC\b){_VOLTAGE_VALUE}",
            rf"(?<!UL ){_SYSTEM_VOLTAGE}(?![^\d\n]{{0,20}}\bUL\b){_VOLTAGE_VALUE}(?!\s*\(?UL\b)",
        )),
        ("VMaxUL", "V", "V", 600.0, 2000.0, (
            rf"(?:vmaxul|UL\s+{_SYSTEM_VOLTAGE}|{_SYSTEM_VOLTAGE}[^\d\n]{{0,15}}\bUL\b){_VOLTAGE_VALUE}",
            rf"{_VOLTAGE_VALUE}\s*\(?UL\b",
        )),
        ("BifacialityFactor", "%", "%", 40.0, 98.0, (
            r"(?:bifaciality(?:\s*factor)?|双面率)[^\d\n]{0,30}(\d{2}(?:[.,]\d+)?)\s*(%)",
        )),
        ("muPmpReq", "pct_per_degC", "%/C", -0.65, -0.15, (
            r"(?:temp(?:erature)?\.?\s+coeff(?:icient)?\.?(?:\s+of)?\s+p(?:max|mp)(?:\s*\([^)\n]{1,20}\))?|功率温度系数|mupmpreq)[^\d\-−\n]{0,35}([-−]?\d(?:[.,]\d+)?)\s*(%/(?:°?C|degC|K)|%)",
        )),
        ("muVocSpec", "pct_per_degC", "%/C", -0.55, -0.15, (
            r"(?:temp(?:erature)?\.?\s+coeff(?:icient)?\.?(?:\s+of)?\s+voc(?:\s*\([^)\n]{1,20}\))?|开路电压温度系数|muvocspec)[^\d\-−\n]{0,35}([-−]?\d(?:[.,]\d+)?)\s*(%/(?:°?C|degC|K)|%)",
        )),
        ("MuISC", "pct_per_degC", "%/C", 0.01, 0.15, (
            r"(?:temp(?:erature)?\.?\s+coeff(?:icient)?\.?(?:\s+of)?\s+isc(?:\s*\([^)\n]{1,20}\))?|短路电流温度系数|muisc)[^\d+\n]{0,35}(\+?\d(?:[.,]\d+)?)\s*(%/(?:°?C|degC|K)|%)",
        )),
        ("Weight", "kg", "kg", 5.0, 80.0, (
            r"(?:weight|重量)[^\d\n]{0,25}(\d{1,2}(?:[.,]\d+)?)\s*(kg)\b",
        )),
    )
    for key, unit, def_u, lo, hi, pats in specs:
        hit = _search_field(text, pats, unit=unit, default_unit_txt=def_u, min_v=lo, max_v=hi)
        if hit is not None:
            if hit[4].casefold() == "%/k":
                hit = (hit[0], "%/K", *hit[2:])
            fields[key] = hit
    if "BifacialityFactor" not in fields:
        hit_ratio = _search_field(
            text,
            (r"(?:bifaciality(?:\s*factor)?|双面率)[^\d\n]{0,30}(0[.,]\d{2,4})(?!\s*%)\b",),
            unit="ratio", default_unit_txt="", min_v=0.40, max_v=0.98,
        )
        if hit_ratio is not None:
            fields["BifacialityFactor"] = hit_ratio

    for key, label in (("Height", "height|length"), ("Width", "width"), ("Depth", "depth|thickness")):
        dim = re.search(rf"\b(?:{label})\b[\s:|=]*(\d+(?:[.,]\d+)?)\s*(mm|m)\b", text, re.I)
        if dim:
            fields[key] = (float(dim[1].replace(",", ".")), dim[2].lower(), dim[0], dim[1], dim[2])

    # Only a complete, dimensioned triple is evidence. Compare in metres but
    # keep the original numbers and units for literal source binding.
    number = r"(\d+(?:[.,]\d+)?)"
    length = r"[ \t]*(mm|m)?"
    cross = r"[ \t]*[×x*][ \t]*"
    triple = rf"(?<![\w.,+\-−]){number}{length}{cross}{number}{length}{cross}{number}[ \t]*(mm|m)\b"
    for dim in re.finditer(triple, text, re.I):
        a, ua, b, ub, c, uc = dim.groups()
        if bool(ua) != bool(ub):
            continue  # partial unit annotation has no clear shared-unit scope
        parts = []
        for raw, token in ((a, ua or uc), (b, ub or uc), (c, uc)):
            value = float(raw.replace(",", "."))
            metres = value * (0.001 if token.lower() == "mm" else 1.0)
            parts.append((metres, (value, token.lower(), dim[0], raw, token)))
        parts.sort(reverse=True)
        h, w, d = (p[0] for p in parts)
        if not (0.1 <= w <= h <= 5.0 and h <= 5 * w and 0.001 <= d <= 0.2 and 5 * d <= w):
            continue
        for key, (_, hit) in zip(("Height", "Width", "Depth"), parts):
            fields.setdefault(key, hit)
        break

    # String sizing uses the same wording. Require an unambiguous cell description.
    cell_rows = [
        row for row in re.split(r"[\r\n;；]+", text)
        if re.search(r"\b(?:cells?|NCel[SP])\b", row, re.I)
        and not re.search(r"\b(?:modules?|strings?|system\s+voltage)\b", row, re.I)
        and row.strip(" \t|").count("|") <= 1
    ]
    for key, pattern in (("NCelS", r"\b(\d{2,3})\s+in\s+series\b"),
                         ("NCelP", r"\b([1-6])\s+in\s+parallel\b")):
        hits = [m for row in cell_rows for m in re.finditer(pattern, row, re.I)]
        hits.extend(match for row in cell_rows if (match := re.fullmatch(rf"{key}\s*[:=]\s*(\d+)", row.strip(), re.I)))
        if hits and len({m[1] for m in hits}) == 1:
            hit = hits[0]
            low, high = (1, 6) if key == "NCelP" else (18, 300)
            if low <= int(hit[1]) <= high:
                fields[key] = (float(hit[1]), "count", hit[0], hit[1], "")
    m_diode = re.search(r"\b([1-9])\s+(bypass\s+diodes?)\b", text, re.I)
    if m_diode:
        fields.setdefault("NDiode", (float(int(m_diode.group(1))), "count", m_diode.group(0), m_diode.group(1), m_diode.group(2)))

    # Half-cut cell count e.g. 144 half-cut cells -> record metadata (not derived verbatim declaration that fails strict citation)
    m_cell = re.search(r"\b(144|132|120|108|156)\s*(?:half[- ]?cut|cells|\(\s*2\s*[×x]\s*\d+\s*\))", text, re.I)
    m_cell = m_cell or re.search(r"(?:number of cells|cell count|no\.? of cells|cell arrangement|电池片(?:数量|排列)?)\D{0,10}(144|132|120|108|156)\b", text, re.I)
    if m_cell:
        tot_c = int(m_cell.group(1))
        meta["cell_count"] = tot_c
        meta["inferred_half_cut_cells"] = {"NCelS": tot_c // 2, "NCelP": 2, "excerpt": m_cell.group(0)}
    else:
        m_full = re.search(r"\b(72|66|60|54)[ -]*(cells?)\b", text, re.I)
        if m_full:
            meta["cell_count"] = int(m_full[1])
            fields.setdefault("NCelS", (float(int(m_full.group(1))), "count", m_full.group(0), m_full.group(1), m_full.group(2)))

    for tech, pat in _TECH_PATTERNS:
        if pat.search(text):
            meta["cell_material" if tech in ("mono", "poly") else "cell_technology"] = tech
            break
    return fields, meta


_LABELS = {
    "Vmp": (r"vmpp?|voltage at (?:maximum|max\.?) power|(?:maximum|max\.?) power voltage|最大功率点?电压|最佳工作电压|工作电压", "V", 10, 120),
    "Imp": (r"impp?|current at (?:maximum|max\.?) power|(?:maximum|max\.?) power current|最大功率点?电流|最佳工作电流|工作电流", "A", 1, 35),
    "Voc": (r"voc|open[- ]?circuit voltage|开路电压", "V", 12, 150),
    "ISC": (r"isc|short[- ]?circuit current|短路电流", "A", 1, 40),
    "PNom": (r"p(?:max|nom|mpp?)|(?:maximum|max\.?|rated|nominal|peak) power|power (?:bin|class|output)|最大功率|峰值功率|标称功率", "W", 50, 1200),
}
_ROW = re.compile("|".join(f"(?P<{k}>{v[0]})" for k, v in _LABELS.items()), re.I)
_MM_ROW = re.compile(
    r"(?:(?P<Height>height|length)|(?P<Width>width)|(?P<Depth>depth|thickness))"
    r"(?=_mm\s*[:=]|\s*(?:\[mm\]|[|\t]\s*mm)\s*[|\t])", re.I,
)
_CELL = re.compile(r"(\d+(?:[.,]\d+)?)(?:\s*(Wp?|V|A)\b)?", re.I)
_MODEL = re.compile(r"(?<![\w.-])(?=[A-Z0-9./_-]*\d)[A-Z][A-Z0-9./_-]{2,}", re.I | re.ASCII)
_NON_MODEL_TOKEN = re.compile(
    r"^(?:W/m2$|(?:IEC|IEEE|ISO|UL|EN|VDE|DIN|ANSI|NEMA|TUV|IP|MC|AM|CLASS|TYPE)[- ]?\d)",
    re.I,
)
_NON_MODEL_ROW = re.compile(
    r"^(?:certif|standard|junction|connector|cable|glass|frame|warranty|pack|loading|"
    r"operating|mechanical|safety|fire|protection|bifacial|cell|dimension|weight|temp|"
    r"认证|标准|接线盒|连接器|质保|尺寸|重量|机械)",
    re.I,
)
_OTHER = re.compile(
    r"\b(?:nmot|noct|bnpi|bstc|rear[- ]?(?:side|gain|power)|bifacial\s+(?:gain|power|output|characteristics|electrical))\b|背面|双面增益",
    re.I,
)
_STC = re.compile(r"\bstc\b|standard test conditions|标准测试条件", re.I)
_NON_STC = re.compile(r"\bnon[- ]?stc\b", re.I)
_COND_TOKEN = re.compile(r"^(?:STC|NOCT|NMOT|BNPI|BSTC)$", re.I)
_INTERLEAVED_LABEL = re.compile(
    r"^(?:(?:testing|test|operating)?\s*conditions?|item|parameter|unit|测试条件|项目|单位)[\s:：]*",
    re.I,
)
_PREFIX_REJECT = re.compile(
    r"coeff(?:icient)?|temp(?:erature)?|tolerance|公差|温度系数|[%+±~]|[-−]$",
    re.I,
)


_TABLE_DETAILS = {
    'length': ('Height', 'mm', 1, 5000), 'height': ('Height', 'mm', 1, 5000),
    'width': ('Width', 'mm', 1, 5000), 'thickness': ('Depth', 'mm', 1, 5000), 'depth': ('Depth', 'mm', 1, 5000),
    'isc coefficient': ('MuISC', 'pct_per_degC', 0.01, 0.15),
    'voc coefficient': ('muVocSpec', 'pct_per_degC', -0.55, -0.15),
    'pmax coefficient': ('muPmpReq', 'pct_per_degC', -0.65, -0.15),
    'system voltage iec': ('VMaxIEC', 'V', 600, 2000),
    'cells in series': ('NCelS', 'count', 18, 300),
}
_UNIT_GROUPS = {
    'dimensions': ('height', 'length', 'width', 'depth', 'thickness'),
    'temperature coefficients': ('isc coefficient', 'voc coefficient', 'pmax coefficient'),
    'system voltage': ('system voltage iec',),
}
_PRINTED_UNITS = {'W': ('W', 'Wp'), 'pct_per_degC': ('%/C', '%/\u00b0C', '%/degC')}
_DECIMAL_CELL = re.compile(r'[+-]?\d+(?:\.\d+)?')


def named_pan_units(numbered):
    """Map explicitly named quantities to printed units and original line numbers."""
    units = {}
    legend = None
    for number, text in numbered:
        if match := re.match(r'\s*Units\s*[:=]\s*(.+)', text, re.I):
            if not re.search(r'\s+in\s+', match[1], re.I):
                continue
            if legend is not None:
                raise ValueError(f'Multiple unit legends at lines {legend} and {number}')
            legend = number
            clauses = match[1].strip().rstrip('.').split(';')
        elif legend and re.match(r'\s*(?:All )?temperature coefficients in ', text, re.I):
            clauses = [text.strip().partition('.')[0]]
        else:
            continue
        for clause in clauses:
            match = re.fullmatch(r'(.+?)\s+in\s+(\S+)', clause.strip(), re.I)
            if not match:
                continue
            for name in re.split(r',\s*|\s+and\s+', match[1], flags=re.I):
                key = ' '.join(name.casefold().split()).removeprefix('all ')
                for label in _UNIT_GROUPS.get(key, (key,)):
                    if label in units and units[label][0] != match[2]:
                        raise ValueError(f'Conflicting units for {label} at line {number}')
                    units[label] = match[2], number
    return units


def _table_detail(parts, line, unit_column):
    key, unit, low, high = _TABLE_DETAILS[parts[0].casefold()]
    token = parts[1] if unit_column else ''
    if unit_column and token not in _PRINTED_UNITS.get(unit, (unit,)):
        return None
    hits = []
    for raw in parts[1 + int(unit_column):]:
        numeric = raw.isascii() and raw.isdigit() if unit == 'count' else _DECIMAL_CELL.fullmatch(raw)
        value = float(raw) if numeric else None
        hits.append((value, unit, line.strip(), raw, '') if value is not None and low <= value <= high else None)
    return key, hits, (unit_column, token)


def _parse_interleaved_header(row: str, n_cols: int) -> tuple[int, int] | None:
    """Detect interleaved sub-header like 'Testing Condition | STC | NOCT | STC | NOCT' -> (stride, stc_offset)."""
    if "|" in row:
        parts = [p.strip() for p in row.split("|") if p.strip()]
        idx = 0
        while idx < len(parts) and idx < 2 and not _COND_TOKEN.match(parts[idx]):
            if re.search(r"[\d.,;]", parts[idx]) or len(parts[idx]) > 35:
                return None
            idx += 1
        tokens = parts[idx:]
    else:
        rest = _INTERLEAVED_LABEL.sub("", row).strip()
        tokens = rest.split()
    if len(tokens) < 2 or not all(_COND_TOKEN.match(tok) for tok in tokens):
        return None
    norm = [tok.upper() for tok in tokens]
    if "STC" not in norm or all(tok == "STC" for tok in norm):
        return None
    if n_cols >= 1:
        if len(norm) % n_cols != 0:
            return None
        stride = len(norm) // n_cols
    else:
        # Without a model row, a single group spans the entire condition header.
        stride = next((size for size in range(2, len(norm) + 1)
                       if len(norm) % size == 0 and norm == norm[:size] * (len(norm) // size)), 0)
    if stride < 2:
        return None
    groups = [norm[start : start + stride] for start in range(0, len(norm), stride)]
    offsets = {tuple(i for i, tok in enumerate(g) if tok == "STC") for g in groups}
    if len(offsets) != 1:
        return None
    stc_positions = next(iter(offsets))
    if len(stc_positions) != 1:
        return None
    return stride, stc_positions[0]


_HEADER = re.compile(r"^(?:module\s+)?(?:models?\b(?:\s+(?:name|no\.?|number|type)\b)?|type\b|(?:组件|产品)?型号)[\s:|：=]*", re.I)
_UNIT_HEADER = re.compile(r"^(?:parameter|model)\s*[|\t]\s*units?\s*[|\t]\s*", re.I)
_COMMON = re.compile(r"\b(?:all models|all variants|common (?:specifications|parameters|data)|shared (?:specifications|parameters|data))\b|全部型号|所有型号|通用参数", re.I)
_BARE_MODEL = re.compile(r"[A-Z][A-Z0-9./_-]{2,}", re.I | re.ASCII)


def supplier_pan_text(raw: bytes) -> str:
    """Accept a labelled supplier sheet, never a native object or an arbitrary renamed file."""
    text = raw.decode("utf-8-sig")
    if len(text) > 300_000 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]", text):
        raise ValueError("Expected bounded supplier PAN text without binary or replacement characters")
    if re.search(r"(?im)^\s*(?:end\s+of\s+)?pvobject|^\s*(?:pvmodule|pvversion|versionpvsyst)\s*[=;]", text):
        raise ValueError("Native PAN objects belong in the workspace component library")
    lines = [line.strip(" \t|*#") for line in text.splitlines()]
    if not any(_HEADER.match(line) and _model_heading(line) for line in lines) or not any(
            _ROW.match(line) and _CELL.search(line) for line in lines):
        raise ValueError("Supply a labelled module model and electrical ratings in supplier PAN text")
    return text


@dataclass
class _Section:
    names: list[str]
    lines: list[tuple[str, tuple[int, int]]] = field(default_factory=list)
    common: bool = False
    unit_column: bool = False


def _model_heading(row: str) -> list[str]:
    if header := _UNIT_HEADER.match(row):
        headings = [part.strip() for part in re.split(r"[|\t]", row[header.end():])]
        return headings if all(heading_candidate(part) for part in headings) else []
    header = _HEADER.match(row)
    if header:
        tail = row[header.end():].strip()
        tokens = [token.strip() for token in re.split(r"[|\t]", tail)]
        if len(tokens) > 1 and all(heading_candidate(token) for token in tokens):
            return tokens
        names = [name for name in _MODEL.findall(tail) if heading_model(name)]
        if not names and heading_candidate(tail) and re.fullmatch(r"[A-Z][\w./-]*", tail, re.I):
            return [tail]
        return names
    if _NON_MODEL_ROW.match(row) or re.match(r"^[A-Za-z][A-Za-z0-9 /-]*\s*[:：]", row):
        return []
    names = [name for name in _MODEL.findall(row) if not _NON_MODEL_TOKEN.match(name) and heading_model(name)]
    if len(names) > 1 or (names and _BARE_MODEL.fullmatch(row)):
        return names
    return []


def _rows(text, sections):
    enabled = True
    columns: list[str] = []
    sections.append(_Section(columns))
    sub_layout: tuple[int, int] = (1, 0)
    for number, line in enumerate(text.splitlines(), 1):
        row = line.strip(" \t|*#")
        if not row:
            continue
        interleaved = _parse_interleaved_header(row, len(columns))
        if interleaved is not None:
            enabled = True
            sub_layout = interleaved
            continue
        has_stc = bool(_STC.search(row))
        has_other = bool(_OTHER.search(row))
        if _NON_STC.search(row) or (has_other and not has_stc):
            enabled = False
            sub_layout = (1, 0)
            continue
        if has_stc:
            enabled = True
            if not has_other:
                sub_layout = (1, 0)
            row = re.sub(r"^STC[\s:|]+", "", row, flags=re.I)
        if enabled and len(columns) == 1 and (coefficient := re.fullmatch(
                r'(MuIsc|MuVoc|MuPmp)_(pct_C)\s*[:=]\s*([+-]?\d+(?:\.\d+)?)', row, re.I)):
            label = {'muisc': 'isc', 'muvoc': 'voc', 'mupmp': 'pmax'}[coefficient[1].casefold()]
            key, unit, low, high = _TABLE_DETAILS[label + ' coefficient']
            value = float(coefficient[3])
            hit = (value, unit, row, coefficient[3], '') if low <= value <= high else None
            yield columns, key, [hit], (1, 0), (True, coefficient[2]), number
            continue
        if enabled and len(columns) > 1 and sub_layout == (1, 0):
            parts = [part.strip() for part in re.split(r'[|\t]', row)]
            if (parts[0].casefold() in _TABLE_DETAILS and len(parts) > 1 and
                    (sections[-1].unit_column or all(_DECIMAL_CELL.fullmatch(part) for part in parts[1:]))):
                if detail := _table_detail(parts, line, sections[-1].unit_column):
                    key, hits, units = detail
                    yield columns, key, hits, sub_layout, units, number
                continue
        # A model heading may itself consist solely of printed power bins.
        numeric = re.match(r"^(?:module\s+)?(?:models?|type|(?:组件|产品)?型号)[\s:|：]*(?=\d{3}\b)", row, re.I)
        if numeric:
            row = row[numeric.end():]
        label = _ROW.match(row) or _MM_ROW.match(row)
        if not label:
            names = _model_heading(row) if not numeric else []
            if names:
                if not enabled and not columns and len(names) > 1:
                    continue
                columns = names
                sub_layout = (1, 0)
                sections.append(_Section(columns, unit_column=bool(_UNIT_HEADER.match(row))))
                if len(names) == 1:
                    sections[-1].lines.append((line.strip(), sub_layout))
                continue
            if not numeric and not (re.match(r"^\d{3}(?:\b|W)", row, re.I) and re.search(r"Wp?\b", row, re.I)):
                if _COMMON.search(row) and not re.search(r"\d", row):
                    columns = []
                    sections.append(_Section(columns, common=True))
                sections[-1].lines.append((line.strip(), sub_layout))
                continue
        if not enabled:
            continue
        key = label.lastgroup if label else "PNom"
        tail = row[label.end():] if label else row
        cells = list(_CELL.finditer(tail))
        if not cells or len(cells) > 64:
            continue
        prefix = tail[:cells[0].start()]
        if _PREFIX_REJECT.search(prefix) or re.search(r'\bsystem\b', prefix, re.I):
            continue
        if any(tail[a.end():b.start()].strip() not in ("", "|", ";") for a, b in zip(cells, cells[1:])):
            continue
        if tail[cells[-1].end():].strip(" |;*"):
            continue
        hits = []
        _, unit, lo, hi = _LABELS.get(key, (None, "mm", 1, 5000))
        valid_units = ("W", "WP") if unit == "W" else (unit.upper(),)
        heading = re.search(r"\b(W[pP]?|[VA]|mm)\b", prefix)
        if heading and heading[1].upper() not in valid_units:
            continue
        shared = None
        if columns and sub_layout == (1, 0) and len(cells) == len(columns):
            unit_column = sections[-1].unit_column
            parts = [part.strip() for part in re.split(r"[|\t]", row)]
            if unit_column:
                if len(parts) != len(columns) + 2 or parts[1].upper() not in valid_units:
                    continue
                shared = parts[1]
            elif len(parts) == len(columns) + 1 and (bracket := re.fullmatch(r"\s*\[(Wp?|V|A|mm)\]\s*[|\t]\s*", prefix)):
                shared = bracket[1]
            if shared and not all(_CELL.fullmatch(part) for part in parts[-len(columns):]):
                continue
        for cell in cells:
            raw, token = cell.groups()
            value = float(raw.replace(",", "."))
            if not lo <= value <= hi or (token and token.upper() not in valid_units):
                hits.append(None)
            else:
                hits.append((value, unit, line.strip(), raw, token or ""))
        yield columns, key, hits, sub_layout, (bool(heading), shared), number


_AUX_VALUE = re.compile(
    r"(?:\d+(?:[.,]\d+)?\s*(?:mm|m)?\s*[×x*]\s*){2}\d+(?:[.,]\d+)?\s*(?:mm|m)\b"
    r"|[+\-−]?\d+(?:[.,]\d+)?\s*(?:%/(?:°?C|degC|K)|%|kg\b|mm\b|m\b|V\b|cells?\b|bypass diodes?\b)"
    r"|\b0[.,]\d+\b", re.I,
)


def _project_column(line, count, index, sub_layout):
    row = line.strip(" \t|*#")
    if "|" in row:
        parts = [part.strip() for part in row.split("|")]
    elif "\t" in row:
        parts = [part.strip() for part in row.split("\t")]
    else:
        values = list(_AUX_VALUE.finditer(row))
        if values and not row[values[-1].end():].strip() and all(
                not row[left.end():right.start()].strip() for left, right in zip(values, values[1:])):
            parts = [row[:values[0].start()].strip(), *(match[0] for match in values)]
        else:
            parts = re.split(r" {2,}", row)
    stride, offset = sub_layout
    if len(parts) == count + 1:
        cell = parts[index + 1]
    elif len(parts) == count * stride + 1:
        cell = parts[index * stride + offset + 1]
    else:
        return None
    if not cell or not parts[0]:
        return None
    return f"{parts[0]} | {cell}"


def _family_detail(line):
    parts = line.strip(" |\t").split("|")
    if len(parts) <= 2:
        return True
    labels = [part.partition(":")[0].strip().casefold() for part in parts]
    return len(set(labels)) == len(parts) and all(
        ":" in part and label and not _MODEL.search(label) for part, label in zip(parts, labels)
    )


def _matching_columns(headings, selected, manufacturer):
    if not selected:
        return []
    exact = selected.casefold()
    return [index for index, heading in enumerate(headings)
            if heading.casefold() == exact or heading_matches(heading, selected, manufacturer)]


def _scoped_details(sections, selected, bins, index, manufacturer=None, selected_column=None):
    fields, meta = {}, {}
    materials = []
    conflicts = set()
    family = all(len(section.names) != 1 for section in sections)
    for section in sections:
        positions = _matching_columns(section.names, selected, manufacturer)
        if len(positions) > 1 and selected_column in positions:
            positions = [selected_column]
        for line, sub_layout in section.lines:
            shared = section.common or bool(_COMMON.search(line))
            if shared:
                projected = line
            elif section.names:
                if len(positions) != 1:
                    continue
                projected = (line if len(section.names) == 1 else
                             _project_column(line, len(section.names), positions[0], sub_layout))
            elif bins:
                projected = _project_column(line, len(bins), index, sub_layout)
                if not projected and "|" not in line and len(_AUX_VALUE.findall(line)) <= 1:
                    projected = line
            elif family and _family_detail(line):
                projected = line
            else:
                continue
            if not projected:
                continue
            materials.append(projected)
            values, metadata = _details(projected)
            for key, hit in values.items():
                if key in fields and fields[key][:2] != hit[:2]:
                    conflicts.add(key)
                fields[key] = (hit[0], hit[1], line, hit[3], hit[4])
            for key, value in metadata.items():
                if key in meta and meta[key] != value:
                    conflicts.add(key)
                if key == "inferred_half_cut_cells":
                    value["excerpt"] = line
                meta[key] = value
    for key in conflicts:
        fields.pop(key, None)
        meta.pop(key, None)
    return fields, meta, "\n".join(materials)


@dataclass
class PanSelection:
    fields: dict[str, _FieldHit]
    metadata: dict[str, Any]
    material_text: str | None


def _associate_separate_units(text, fields, meta):
    """Cite a single model's explicit legend or a unit on the following line verbatim."""
    lines = text.splitlines(keepends=True)
    legends = [index for index, line in enumerate(lines) if re.match(r"\s*units\s*[:=]", line, re.I)]
    legend_units = {}
    if len(legends) == 1:
        legend_end = legends[0]
        legend = re.split(r"[:=]", lines[legend_end], maxsplit=1)[1].strip()
        if not legend and legend_end + 1 < len(lines):
            legend_end += 1
            legend = lines[legend_end].strip()
        tokens = re.split(r"\s*[,;|]\s*", legend.partition(".")[0].strip())
        if all(token in ("W", "Wp", "V", "A", "mm", "kg") for token in tokens):
            legend_units = {token.removesuffix("p"): token for token in tokens}
            if len(legend_units) != len(tokens):
                legend_units.clear()
    for key, number in meta.get("field_lines", {}).items():
        value, unit, row, raw, token = fields[key]
        label = _ROW.match(row) or _MM_ROW.match(row)
        delimiter = r"_mm\s*[:=]\s*" if unit == "mm" else r"\s*[:=|]\s*"
        if token or not label or not re.fullmatch(delimiter + re.escape(raw), row[label.end():]):
            continue
        following = lines[number].strip() if number < len(lines) else ""
        separate = re.fullmatch(r"(?:[Uu]nits?\s*[:=]\s*)?([A-Za-z]{1,4}|\[[A-Za-z]{1,4}\])", following)
        if separate:
            token, end = separate[1].strip("[]"), number
        elif unit in legend_units and legends[0] >= number:
            token, end = legend_units[unit], legend_end
        else:
            continue
        excerpt = "".join(lines[number - 1:end + 1]).strip()
        if token in (("W", "Wp") if unit == "W" else (unit,)) and len(excerpt) <= 4000:
            fields[key] = (value, unit, excerpt, raw, token)
            meta.setdefault("context_unit_fields", {})[key] = "separate_line" if separate else "legend"


def _associate_named_units(text, fields, meta, group, model, sections):
    lines = text.splitlines(keepends=True)
    units = named_pan_units(enumerate(lines, 1))
    if not units:
        return
    if (sum(bool(section.names) for section in sections) != 1 or
            sum(name.casefold() == model.strip().casefold() for name in group) != 1):
        raise ValueError('Named unit legends require one exact printed model column')
    for key, number in meta.get('field_lines', {}).items():
        value, unit, row, raw, token = fields[key]
        parts = [part.strip() for part in re.split(r'[|\t]', row.strip(' |\t'))]
        label = parts[0].casefold()
        if label in units and units[label][0] not in _PRINTED_UNITS.get(unit, (unit,)):
            raise ValueError(f'Conflicting units for {label} at line {units[label][1]}')
        if token or unit == 'count':
            continue
        if label not in units or len(parts) != len(group) + 1:
            fields.pop(key)
            continue
        printed, end = units[label]
        if end <= number or not all(_DECIMAL_CELL.fullmatch(part) for part in parts[1:]):
            continue
        excerpt = ''.join(lines[number - 1:end]).strip()
        if len(excerpt) <= 4000:
            fields[key] = value, unit, excerpt, raw, printed
            meta.setdefault('context_unit_fields', {})[key] = 'legend'


def select_pan(
    text: str,
    model: str | None = None,
    *,
    manufacturer: str | None = None,
    nominal_power_w: float | None = None,
) -> PanSelection:
    sections: list[_Section] = []
    rows = list(_rows(text, sections))
    names = {name.casefold(): name for section in sections for name in section.names}
    selected = names.get(model.strip().casefold()) if model else None
    multi = len(names) > 1 or any(len(section.names) > 1 for section in sections) or any(
        len(cells) > stride for _, _, cells, (stride, _), _, _ in rows
    )
    selection_resolution = None
    selected_column = None
    first_group = next((group for group, *_ in rows if len(group) > 1), None)
    unit_table = any(section.names is first_group and section.unit_column for section in sections)
    if model and first_group and not unit_table:
        powers: list[float | None] = [None] * len(first_group)
        for group, key, cells, (stride, stc_offset), _, _ in rows:
            if group != first_group or key != "PNom":
                continue
            if stride > 1 and len(cells) == len(group) * stride:
                powers = [cells[index * stride + stc_offset][0] if cells[index * stride + stc_offset] else None
                          for index in range(len(group))]
            elif len(cells) == len(group):
                powers = [cell[0] if cell else None for cell in cells]
            break
        selection_resolution = resolve_pan_heading(
            first_group, model, maker=manufacturer, nominal_power_w=nominal_power_w,
            nominal_powers=powers, context_text=text,
        )
        selected_column = selection_resolution.index
        if not selected and selected_column is not None:
            selected = first_group[selected_column]
    if not selected and len(names) == 1 and not multi:
        selected = next(iter(names.values()))
    errors = list(selection_resolution.issues) if selection_resolution else []
    selected_display = model.strip() if selection_resolution and selected else selected
    meta = dict(detected_models=list(names.values()), selected_model=selected_display,
                selected_model_column=None, ambiguities=errors)
    if selection_resolution is not None:
        meta["column_selection"] = {
            "requested_model": model,
            "maker": manufacturer,
            "target_nominal_power_w": selection_resolution.target_power_w,
            "candidate_columns": list(selection_resolution.candidates),
            "issues": list(selection_resolution.issues),
        }
    if multi and names and (not selected or errors):
        if not errors:
            errors.append("Select an exact model: " + ", ".join(names.values()))
        return PanSelection({}, meta, "")

    # Numeric-only power-bin headings: never infer a rating from a model code.
    # Match its digit group against an actual STC row instead.
    index = 0
    bins = []
    if multi and not names:
        for _, key, cells, (stride, stc_offset), _, _ in rows:
            if key == "PNom" and len(cells) > stride:
                bins = (
                    [cells[i * stride + stc_offset] for i in range(len(cells) // stride)]
                    if stride > 1 and len(cells) % stride == 0
                    else cells
                )
                break
        codes = set(re.findall(r"(?<!\d)\d{2,4}(?!\d)", model or ""))
        matches = [i for i, hit in enumerate(bins) if hit and f"{hit[0]:g}" in codes]
        if len(matches) != 1:
            errors.append("Select one unique STC power bin")
            return PanSelection({}, meta, "")
        index = matches[0]

    if multi:
        fields, details, material_text = _scoped_details(
            sections, selected, bins, index, manufacturer, selected_column,
        )
    else:
        fields, details = _details(text)
        material_text = None
    meta.update(details)
    electrical: dict[str, _FieldHit] = {}
    heading_unit_keys: dict[str, bool] = {}
    for group, key, cells, (stride, stc_offset), (has_heading_unit, shared), number in rows:
        if multi and names and not group:
            continue
        if group:
            indices = ([index for index, name in enumerate(group) if name.casefold() == selected.casefold()]
                       if unit_table else _matching_columns(group, selected, manufacturer))
            if len(indices) != 1 and selected_column is not None and group == first_group:
                indices = [selected_column]
            if not indices:
                continue
            if len(indices) != 1:
                errors.append("Duplicate model column")
                break
            index = indices[0]
        expected_base = len(group) or len(bins) or 1
        if stride > 1 and len(cells) == expected_base * stride:
            cell_idx = index * stride + stc_offset
        elif len(cells) == expected_base:
            cell_idx = index
        else:
            errors.append(f"{key}: column count does not match header")
            continue
        if meta["selected_model_column"] is None:
            meta["selected_model_column"] = index
        hit = cells[cell_idx]
        if not hit or (key in electrical and hit[0] != electrical[key][0]):
            errors.append(f"{key}: invalid or conflicting STC values")
        elif key not in electrical or hit[4]:
            electrical[key] = hit
            meta.setdefault("field_lines", {})[key] = number
            heading_unit_keys[key] = has_heading_unit and not bool(hit[4])
            if shared and not hit[4] and selected and selected in group:
                electrical[key] = (*hit[:4], shared)
                meta.setdefault("context_unit_fields", {})[key] = "table"
            elif "context_unit_fields" in meta:
                meta["context_unit_fields"].pop(key, None)
    if multi and meta["selected_model_column"] is not None:
        meta["table_column_preview"] = {
            "selected_model": selected,
            "column_index": meta["selected_model_column"],
            "heading_unit_fields": sorted(k for k, is_h in heading_unit_keys.items() if is_h),
        }
    if not errors and model and first_group:
        try:
            _associate_named_units(text, electrical, meta, first_group, model, sections)
        except ValueError as exc:
            errors.append(str(exc))
    if not errors:
        if not multi and selected and len(names) == 1:
            _associate_separate_units(text, electrical, meta)
        fields.update({key: hit for key, hit in electrical.items() if key in _LABELS or hit[4] or hit[1] == 'count' or not multi})
    else:
        meta.pop("context_unit_fields", None)
    return PanSelection(fields, meta, material_text)


def extract_pan(
    text: str,
    model: str | None = None,
    *,
    manufacturer: str | None = None,
    nominal_power_w: float | None = None,
) -> tuple[dict[str, _FieldHit], dict[str, Any]]:
    selection = select_pan(text, model, manufacturer=manufacturer, nominal_power_w=nominal_power_w)
    return selection.fields, selection.metadata
