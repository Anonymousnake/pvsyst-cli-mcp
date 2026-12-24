"""Select one PV module column before binding literal STC citations."""
from __future__ import annotations

import math
import re
from typing import Any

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
)

def _details(text: str) -> tuple[dict[str, _FieldHit], dict[str, Any]]:
    fields: dict[str, _FieldHit] = {}
    meta: dict[str, Any] = {}

    specs: tuple[tuple[str, str, str, float, float, tuple[str, ...]], ...] = (
        ("VMaxIEC", "V", "V", 600.0, 2000.0, (
            r"(?:max(?:imum)?\.?\s+system\s+voltage|最大系统电压|vmaxiec)[^\d\n]{0,35}(1000|1500|600|2000)\s*(v)\b",
        )),
        ("BifacialityFactor", "%", "%", 40.0, 98.0, (
            r"(?:bifaciality(?:\s+factor)?|双面率)[^\d\n]{0,30}(\d{2}(?:[.,]\d+)?)\s*(%)",
        )),
        ("muPmpReq", "pct_per_degC", "%/C", -0.65, -0.15, (
            r"(?:temp(?:erature)?\.?\s+coeff(?:icient)?\.?(?:\s+of)?\s+p(?:max|mp)(?:\s*\([^)\n]{1,20}\))?|功率温度系数|mupmpreq)[^\d\-−\n]{0,35}([-−]?\d(?:[.,]\d+)?)\s*(%/°?C|%)",
        )),
        ("muVocSpec", "pct_per_degC", "%/C", -0.55, -0.15, (
            r"(?:temp(?:erature)?\.?\s+coeff(?:icient)?\.?(?:\s+of)?\s+voc(?:\s*\([^)\n]{1,20}\))?|开路电压温度系数|muvocspec)[^\d\-−\n]{0,35}([-−]?\d(?:[.,]\d+)?)\s*(%/°?C|%)",
        )),
        ("MuISC", "pct_per_degC", "%/C", 0.01, 0.15, (
            r"(?:temp(?:erature)?\.?\s+coeff(?:icient)?\.?(?:\s+of)?\s+isc(?:\s*\([^)\n]{1,20}\))?|短路电流温度系数|muisc)[^\d+\n]{0,35}(\+?\d(?:[.,]\d+)?)\s*(%/°?C|%)",
        )),
        ("Weight", "kg", "kg", 5.0, 80.0, (
            r"(?:weight|重量)[^\d\n]{0,25}(\d{1,2}(?:[.,]\d+)?)\s*(kg)\b",
        )),
    )
    for key, unit, def_u, lo, hi, pats in specs:
        hit = _search_field(text, pats, unit=unit, default_unit_txt=def_u, min_v=lo, max_v=hi)
        if hit is not None:
            fields[key] = hit
    if "BifacialityFactor" not in fields:
        hit_ratio = _search_field(
            text,
            (r"(?:bifaciality(?:\s+factor)?|双面率)[^\d\n]{0,30}(0[.,]\d{2,4})(?!\s*%)\b",),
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
        if hits and len({m[1] for m in hits}) == 1:
            hit = hits[0]
            if key == "NCelP" or 18 <= int(hit[1]) <= 300:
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
            meta["cell_technology"] = tech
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
_CELL = re.compile(r"(\d+(?:[.,]\d+)?)(?:\s*(Wp?|V|A)\b)?", re.I)
_MODEL = re.compile(r"(?<![\w.-])(?=[A-Z0-9./_-]*\d)[A-Z][A-Z0-9./_-]{2,}", re.I | re.ASCII)
_NON_MODEL_TOKEN = re.compile(
    r"^(?:IEC|IEEE|ISO|UL|EN|VDE|DIN|ANSI|NEMA|TUV|IP|MC|AM|CLASS|TYPE)[- ]?\d",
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
        if stride < 2:
            return None
        groups = [norm[i * stride : (i + 1) * stride] for i in range(n_cols)]
    else:
        # Without a model row, a single group spans the entire condition header.
        stride = next(s for s in range(2, len(norm) + 1)
                      if len(norm) % s == 0 and norm == norm[:s] * (len(norm) // s))
        groups = [norm[i * stride : (i + 1) * stride] for i in range(len(norm) // stride)]
    offsets = {tuple(i for i, tok in enumerate(g) if tok == "STC") for g in groups}
    if len(offsets) != 1:
        return None
    stc_positions = next(iter(offsets))
    if len(stc_positions) != 1:
        return None
    return stride, stc_positions[0]


def _rows(text):
    enabled = True
    columns: list[str] = []
    sub_layout: tuple[int, int] = (1, 0)
    for line in text.splitlines():
        row = line.strip(" \t|*#")
        interleaved = _parse_interleaved_header(row, len(columns))
        if interleaved is not None:
            enabled = True
            sub_layout = interleaved
            continue
        has_stc = bool(_STC.search(row)) and not bool(_NON_STC.search(row))
        has_other = bool(_OTHER.search(row))
        if has_other and not has_stc:
            enabled = False
            sub_layout = (1, 0)
            continue
        if has_stc:
            enabled = True
            if not has_other:
                sub_layout = (1, 0)
            row = re.sub(r"^STC[\s:|]+", "", row, flags=re.I)
        if not enabled:
            continue
        # A model heading may itself consist solely of printed power bins.
        numeric = re.match(r"^(?:module\s+)?(?:models?|type|(?:组件|产品)?型号)[\s:|：]*(?=\d{3}\b)", row, re.I)
        if numeric:
            row = row[numeric.end():]
        label = _ROW.match(row)
        if not label:
            model_row = bool(re.match(r"(?:module\s+)?(?:models?|type|(?:组件|产品)?型号)", row, re.I))
            raw_names = _MODEL.findall(row)
            names = raw_names if model_row else [n for n in raw_names if not _NON_MODEL_TOKEN.match(n)]
            labeled_attr = (
                (bool(re.match(r"^[A-Za-z][A-Za-z0-9 /-]*\s*[:：]", row)) or bool(_NON_MODEL_ROW.match(row)))
                and not model_row
            )
            if (len(names) > 1 and not labeled_attr) or (names and model_row):
                columns = names
                sub_layout = (1, 0)
                continue
            if not numeric and not (re.match(r"^\d{3}(?:\b|W)", row, re.I) and re.search(r"Wp?\b", row, re.I)):
                continue
        key = label.lastgroup if label else "PNom"
        tail = row[label.end():] if label else row
        cells = list(_CELL.finditer(tail))
        if not cells or len(cells) > 64:
            continue
        prefix = tail[:cells[0].start()]
        if _PREFIX_REJECT.search(prefix):
            continue
        if any(tail[a.end():b.start()].strip() not in ("", "|", ";") for a, b in zip(cells, cells[1:])):
            continue
        if tail[cells[-1].end():].strip(" |;*"):
            continue
        hits = []
        _, unit, lo, hi = _LABELS[key]
        valid_units = ("W", "WP") if unit == "W" else (unit,)
        heading = re.search(r"\b(W[pP]?|[VA])\b", prefix)
        if heading and heading[1].upper() not in valid_units:
            continue
        for cell in cells:
            raw, token = cell.groups()
            value = float(raw.replace(",", "."))
            if not lo <= value <= hi or (token and token.upper() not in valid_units):
                hits.append(None)
            else:
                # Preserve units printed only in headings as context, never as inline evidence.
                hits.append((value, unit, line.strip(), raw, token or ""))
        yield columns, key, hits, sub_layout, bool(heading)


def extract_pan(text: str, model: str | None = None) -> tuple[dict[str, _FieldHit], dict[str, Any]]:
    fields, meta = _details(text)
    rows = list(_rows(text))
    names = {n.casefold(): n for group, _, _, _, _ in rows for n in group}
    selected = names.get(model.strip().casefold()) if model else None
    multi = len(names) > 1 or any(
        len(group) > 1 or (len(cells) > stride if stride > 1 else len(cells) > 1)
        for group, _, cells, (stride, _), _ in rows
    )
    if not selected and len(names) == 1 and not multi:
        selected = next(iter(names.values()))
    errors = []
    meta.update(detected_models=list(names.values()), selected_model=selected,
                selected_model_column=None, ambiguities=errors)
    if multi and names and not selected:
        errors.append("Select an exact model: " + ", ".join(names.values()))
        return fields, meta

    # Numeric-only power-bin headings: never infer a rating from a model code.
    # Match its digit group against an actual STC row instead.
    index = 0
    bins = []
    if multi and not names:
        for _, key, cells, (stride, stc_offset), _ in rows:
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
            return fields, meta
        index = matches[0]

    electrical: dict[str, _FieldHit] = {}
    heading_unit_keys: dict[str, bool] = {}
    for group, key, cells, (stride, stc_offset), has_heading_unit in rows:
        if group:
            indices = [i for i, n in enumerate(group) if selected and n.casefold() == selected.casefold()]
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
            heading_unit_keys[key] = has_heading_unit and not bool(hit[4])
    if multi and meta["selected_model_column"] is not None:
        meta["table_column_preview"] = {
            "selected_model": selected,
            "column_index": meta["selected_model_column"],
            "heading_unit_fields": sorted(k for k, is_h in heading_unit_keys.items() if is_h),
        }
    if not errors:
        fields.update(electrical)
    return fields, meta
