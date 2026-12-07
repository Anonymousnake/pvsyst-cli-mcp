"""Hybrid zero-mandatory-dependency PDF / text datasheet extractor for PAN, OND, and BTR components.

- Zero mandatory dependencies: pure-Python deterministic extraction for pasted text / Markdown / tables.
- Optional ``[pdf]`` extra (``pypdf>=5.0``) extracts text from digital manufacturer PDF datasheets.
- Automatically detects scanned/image-only PDFs and emits a structured ``needs_ocr_or_vision`` gap handoff
  for multimodal LLM inspection instead of guessing missing physics parameters.
- Emits strict ``SourceTextRequest`` / ``SourceDeclarationRequest`` provenance ready for
  ``pvsyst_build_sourced_component`` with zero schema friction.
"""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
import re
from typing import Any

_MAX_DATASHEET_BYTES = 32 * 1024 * 1024  # 32 MiB hard cap
_MAX_PDF_PAGES = 20

_TECH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("topcon", re.compile(r"\b(?:topcon|n-?type\s+topcon|tunnel\s+oxide)\b", re.I)),
    ("hjt", re.compile(r"\b(?:hjt|heterojunction|shj)\b", re.I)),
    ("ibc", re.compile(r"\b(?:ibc|abc|hpbc|back\s*contact)\b", re.I)),
    ("cdte", re.compile(r"\b(?:cdte|cadmium\s+telluride)\b", re.I)),
    ("perc", re.compile(r"\b(?:perc|p-?type\s+mono)\b", re.I)),
)

_MFG_HINTS: dict[str, tuple[str, ...]] = {
    "PAN": ("LONGi", "JinkoSolar", "Jinko", "JA Solar", "Trina Solar", "Trina", "Canadian Solar", "Risen", "Astronergy", "First Solar", "Maxeon", "REC", "Qcells"),
    "OND": ("Huawei", "Sungrow", "SMA", "Fronius", "GoodWe", "Growatt", "Solis", "Ginlong", "SolarEdge", "FIMER", "Sineng", "TBEA"),
    "BTR": ("CATL", "EVE", "BYD", "Samsung SDI", "LG Energy Solution", "REPT", "Hithium", "Gotion", "CALB", "Pylontech", "Tesla"),
}

_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "PAN": ("PNom", "Vmp", "Imp", "Voc", "ISC"),
    "OND": ("PNomConv", "VMppMin", "VMPPMax", "VAbsMax", "VOutConv", "EfficMax"),
    "BTR": ("CapNomC10", "VNom", "EnergyKWh"),
}

# Tuple stored per extracted field: (value, canonical_unit, verbatim_excerpt, source_value_text, source_unit_text)
_FieldHit = tuple[float, str, str, str, str]


def read_datasheet_source(
    *,
    datasheet_text: str | None = None,
    datasheet_path: Path | None = None,
) -> tuple[str, dict[str, Any]]:
    """Load text from raw string, plain text/markdown file, or digital PDF (via optional pypdf)."""
    if datasheet_text is not None and datasheet_path is not None:
        raise ValueError("Specify either datasheet_text or datasheet_path, not both")
    if datasheet_text is not None:
        if not isinstance(datasheet_text, str) or not datasheet_text.strip():
            raise ValueError("datasheet_text must be a non-empty string")
        raw_bytes = datasheet_text.encode("utf-8")
        return datasheet_text, {
            "source_kind": "inline_text",
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "bytes": len(raw_bytes),
            "pages": 1,
        }
    if datasheet_path is None:
        raise ValueError("Provide either datasheet_text or datasheet_path")
    path = Path(datasheet_path)
    if not path.is_file():
        raise FileNotFoundError(f"Datasheet file not found: {path}")
    size = path.stat().st_size
    if size > _MAX_DATASHEET_BYTES:
        raise ValueError(f"Datasheet file exceeds {_MAX_DATASHEET_BYTES // (1024 * 1024)} MiB limit")
    raw_bytes = path.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    ext = path.suffix.lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "PDF datasheet extraction requires the optional 'pdf' extra: "
                "pip install \"pvsyst-cli-mcp[pdf]\" (or pass extracted text via datasheet_text)"
            ) from exc
        reader = PdfReader(str(path))
        n_pages = len(reader.pages)
        page_texts = [(reader.pages[i].extract_text() or "") for i in range(min(n_pages, _MAX_PDF_PAGES))]
        text = "\n".join(page_texts)
        return text, {
            "source_kind": "pdf",
            "filename": path.name,
            "sha256": sha,
            "bytes": size,
            "pages": n_pages,
            "pages_parsed": min(n_pages, _MAX_PDF_PAGES),
        }
    if ext in (".txt", ".md", ".csv", ".json"):
        text = raw_bytes.decode("utf-8-sig", errors="replace")
        return text, {"source_kind": ext.lstrip("."), "filename": path.name, "sha256": sha, "bytes": size, "pages": 1}
    raise ValueError(f"Unsupported datasheet extension {ext!r}; use .pdf, .txt, or .md")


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


def _detect_manufacturer(text: str, comp_type: str) -> str | None:
    for mfg in _MFG_HINTS.get(comp_type, ()):
        if re.search(rf"\b{re.escape(mfg)}\b", text, re.I):
            return mfg
    m = re.search(r"(?:manufacturer|brand|厂家|制造商)\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9 ._-]{1,40})", text, re.I)
    return m.group(1).strip() if m else None


def _detect_model(text: str) -> str | None:
    m = re.search(r"(?:model(?:\s+name|\s+no\.?)?|型号)\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9/._-]{2,48})", text, re.I)
    if m:
        return m.group(1).strip()
    m2 = re.search(r"\b([A-Z]{2,6}\d*[A-Z0-9]*-[A-Z0-9]{2,}(?:-[A-Z0-9]+)?)\b", text)
    return m2.group(1) if m2 else None


def _extract_pan(text: str) -> tuple[dict[str, _FieldHit], dict[str, Any]]:
    fields: dict[str, _FieldHit] = {}
    meta: dict[str, Any] = {}

    specs: tuple[tuple[str, str, str, float, float, tuple[str, ...]], ...] = (
        ("PNom", "W", "W", 50.0, 1200.0, (
            r"(?:maximum\s+power|nominal\s+power|rated\s+power|pmax|pnom|峰值功率|标称功率)[^\d\n]{0,35}(\d{3,4}(?:[.,]\d+)?)\s*(wp|w)\b",
            r"\bP(?:max|nom|mpp)\s*[:=]\s*(\d{3,4}(?:[.,]\d+)?)\s*(wp|w)?\b",
        )),
        ("Vmp", "V", "V", 10.0, 120.0, (
            r"(?:voltage\s+at\s+(?:maximum|max)\s+power|maximum\s+power\s+voltage|工作电压|vmpp?)[^\d\n]{0,35}(\d{2,3}(?:[.,]\d+)?)\s*(v)\b",
        )),
        ("Imp", "A", "A", 1.0, 35.0, (
            r"(?:current\s+at\s+(?:maximum|max)\s+power|maximum\s+power\s+current|工作电流|impp?)[^\d\n]{0,35}(\d{1,2}(?:[.,]\d+)?)\s*(a)\b",
        )),
        ("Voc", "V", "V", 12.0, 150.0, (
            r"(?:open\s*[- ]?circuit\s+voltage|开路电压|\bvoc\b)[^\d\n]{0,35}(\d{2,3}(?:[.,]\d+)?)\s*(v)\b",
        )),
        ("ISC", "A", "A", 1.0, 40.0, (
            r"(?:short\s*[- ]?circuit\s+current|短路电流|\bisc\b)[^\d\n]{0,35}(\d{1,2}(?:[.,]\d+)?)\s*(a)\b",
        )),
        ("VMaxIEC", "V", "V", 600.0, 2000.0, (
            r"(?:max(?:imum)?\.?\s+system\s+voltage|最大系统电压|vmaxiec)[^\d\n]{0,35}(1000|1500|600|2000)\s*(v)\b",
        )),
        ("BifacialityFactor", "%", "%", 40.0, 98.0, (
            r"(?:bifaciality(?:\s+factor)?|双面率)[^\d\n]{0,30}(\d{2}(?:[.,]\d+)?)\s*(%)",
        )),
        ("muPmpReq", "pct_per_degC", "%/C", -0.65, -0.15, (
            r"(?:temperature\s+coefficient\s+of\s+p(?:max|mp)|功率温度系数|mupmpreq)[^\d\-−\n]{0,35}([-−]?\d(?:[.,]\d+)?)\s*(%/°?C|%)",
        )),
        ("muVocSpec", "pct_per_degC", "%/C", -0.55, -0.15, (
            r"(?:temperature\s+coefficient\s+of\s+voc|开路电压温度系数|muvocspec)[^\d\-−\n]{0,35}([-−]?\d(?:[.,]\d+)?)\s*(%/°?C|%)",
        )),
        ("MuISC", "pct_per_degC", "%/C", 0.01, 0.15, (
            r"(?:temperature\s+coefficient\s+of\s+isc|短路电流温度系数|muisc)[^\d+\n]{0,35}(\+?\d(?:[.,]\d+)?)\s*(%/°?C|%)",
        )),
        ("Weight", "kg", "kg", 5.0, 80.0, (
            r"(?:weight|重量)[^\d\n]{0,25}(\d{1,2}(?:[.,]\d+)?)\s*(kg)\b",
        )),
    )
    for key, unit, def_u, lo, hi, pats in specs:
        hit = _search_field(text, pats, unit=unit, default_unit_txt=def_u, min_v=lo, max_v=hi)
        if hit is not None:
            fields[key] = hit

    # Dimensions e.g. 2278 x 1134 x 30 mm
    m_dim = re.search(r"(\d{4})\s*[×xX*]\s*(\d{3,4})\s*[×xX*]\s*(\d{2})\s*(mm)", text)
    if m_dim:
        ex = m_dim.group(0)
        u_txt = m_dim.group(4)
        fields["Height"] = (float(m_dim.group(1)), "mm", ex, m_dim.group(1), u_txt)
        fields["Width"] = (float(m_dim.group(2)), "mm", ex, m_dim.group(2), u_txt)
        fields["Depth"] = (float(m_dim.group(3)), "mm", ex, m_dim.group(3), u_txt)

    # Half-cut cell count e.g. 144 half-cut cells -> record metadata (not derived verbatim declaration that fails strict citation)
    m_cell = re.search(r"\b(144|132|120|108|156)\s*(?:half[- ]?cut|cells|\(\s*2\s*[×x]\s*\d+\s*\))", text, re.I)
    if m_cell:
        tot_c = int(m_cell.group(1))
        meta["inferred_half_cut_cells"] = {"NCelS": tot_c // 2, "NCelP": 2, "excerpt": m_cell.group(0)}
    else:
        m_full = re.search(r"\b(72|66|60|54)\s*(cells)\b", text, re.I)
        if m_full:
            fields["NCelS"] = (float(int(m_full.group(1))), "count", m_full.group(0), m_full.group(1), m_full.group(2))

    for tech, pat in _TECH_PATTERNS:
        if pat.search(text):
            meta["cell_technology"] = tech
            break
    return fields, meta


def _extract_ond(text: str) -> tuple[dict[str, _FieldHit], dict[str, Any]]:
    fields: dict[str, _FieldHit] = {}
    meta: dict[str, Any] = {}
    specs: tuple[tuple[str, str, str, float, float, tuple[str, ...]], ...] = (
        ("PNomConv", "kW", "kW", 1.0, 10000.0, (
            r"(?:rated\s+(?:ac\s+)?output\s+power|nominal\s+ac\s+power|额定(?:交流)?输出功率|pnomconv)[^\d\n]{0,35}(\d+(?:[.,]\d+)?)\s*(kw)\b",
        )),
        ("PMaxOUT", "kW", "kW", 1.0, 12000.0, (
            r"(?:max(?:imum)?\.?\s+ac\s+(?:output|apparent)\s+power|最大交流输出功率|pmaxout)[^\d\n]{0,35}(\d+(?:[.,]\d+)?)\s*(kw|kva)\b",
        )),
        ("VAbsMax", "V", "V", 400.0, 2000.0, (
            r"(?:max(?:imum)?\.?\s+(?:dc\s+)?input\s+voltage|最大直流输入电压|vabsmax)[^\d\n]{0,35}(\d{3,4}(?:[.,]\d+)?)\s*(v)\b",
        )),
        ("VOutConv", "V", "V", 110.0, 1200.0, (
            r"(?:rated\s+(?:ac\s+)?grid\s+voltage|nominal\s+ac\s+voltage|额定电网电压|voutconv)[^\d\n]{0,35}(\d{3,4})\s*(v)\b",
        )),
        ("EfficMax", "%", "%", 85.0, 99.9, (
            r"(?:max(?:imum)?\.?\s+efficiency|最大效率|efficmax)[^\d\n]{0,30}(\d{2}(?:[.,]\d+)?)\s*(%)",
        )),
        ("EfficEuro", "%", "%", 85.0, 99.8, (
            r"(?:euro(?:pean)?\.?\s+efficiency|欧洲效率|efficeuro)[^\d\n]{0,30}(\d{2}(?:[.,]\d+)?)\s*(%)",
        )),
        ("NbMPPT", "count", "MPPTs", 1.0, 32.0, (
            r"(?:number\s+of\s+mppt(?:s|\s+trackers)?|mppt\s+数量|nbmppt)[^\d\n]{0,25}(\d{1,2})\b",
        )),
    )
    for key, unit, def_u, lo, hi, pats in specs:
        hit = _search_field(text, pats, unit=unit, default_unit_txt=def_u, min_v=lo, max_v=hi)
        if hit is not None:
            fields[key] = hit

    # Distinguish total inverter IDCMax vs per-MPPT max input current (do NOT conflate 30 A/MPPT with 30 A inverter-wide!)
    tot_idc = _search_field(
        text,
        (r"(?:max(?:imum)?\.?\s+total\s+(?:dc\s+)?input\s+current|最大总直流输入电流|idcmax)[^\d\n]{0,30}(\d+(?:[.,]\d+)?)\s*(a)\b",),
        unit="A", default_unit_txt="A", min_v=10.0, max_v=20000.0,
    )
    if tot_idc is not None:
        fields["IDCMax"] = tot_idc
    else:
        mppt_i = _search_field(
            text,
            (r"(?:max(?:imum)?\.?\s+input\s+current\s+per\s+mppt|每路\s*mppt\s*最大输入电流)[^\d\n]{0,30}(\d+(?:[.,]\d+)?)\s*(a)\b",),
            unit="A", default_unit_txt="A", min_v=5.0, max_v=2000.0,
        )
        if mppt_i is not None:
            meta["max_input_current_per_mppt_a"] = mppt_i[0]
            if "NbMPPT" in fields:
                meta["inferred_total_idc_max_a"] = round(mppt_i[0] * fields["NbMPPT"][0], 2)

    m_mppt = re.search(r"(?:mppt\s+voltage\s+range|mppt\s*电压范围)[^\d\n]{0,25}(\d{2,4})\s*(?:[-~–]|to)\s*(\d{3,4})\s*(v)", text, re.I)
    if m_mppt:
        ex = m_mppt.group(0)
        u_txt = m_mppt.group(3)
        fields["VMppMin"] = (float(m_mppt.group(1)), "V", ex, m_mppt.group(1), u_txt)
        fields["VMPPMax"] = (float(m_mppt.group(2)), "V", ex, m_mppt.group(2), u_txt)
    return fields, meta


def _extract_btr(text: str) -> tuple[dict[str, _FieldHit], dict[str, Any]]:
    fields: dict[str, _FieldHit] = {}
    meta: dict[str, Any] = {
        "chemistry": "LFP" if re.search(r"\b(?:lfp|lifepo4|磷酸铁锂)\b", text, re.I) else ("NMC" if re.search(r"\b(?:nmc|ncm|三元)\b", text, re.I) else "LFP"),
    }
    specs: tuple[tuple[str, str, str, float, float, tuple[str, ...]], ...] = (
        ("CapNomC10", "Ah", "Ah", 5.0, 50000.0, (
            r"(?:nominal\s+capacity|rated\s+capacity|标称容量|capnomc10)[^\d\n]{0,30}(\d+(?:[.,]\d+)?)\s*(ah)\b",
        )),
        ("EnergyKWh", "kWh", "kWh", 0.5, 20000.0, (
            r"(?:nominal\s+energy|rated\s+energy|标称能量|energykwh)[^\d\n]{0,30}(\d+(?:[.,]\d+)?)\s*(kwh)\b",
        )),
        ("VNom", "V", "V", 2.0, 1800.0, (
            r"(?:nominal\s+voltage|标称电压|vnom)[^\d\n]{0,30}(\d+(?:[.,]\d+)?)\s*(v)\b",
        )),
        ("ResInterne", "mOhm", "mOhm", 0.05, 5000.0, (
            r"(?:internal\s+resistance|ac\s+impedance|内阻|resinterne)[^\d\n]{0,30}(\d+(?:[.,]\d+)?)\s*(mΩ|mohm|mω)\b",
        )),
        # Only certify CycleLife80DOD when 80% DoD is explicitly stated; store other DoD cycle ratings in metadata!
        ("CycleLife80DOD", "cycles", "cycles", 500.0, 25000.0, (
            r"(?:cycle\s+life(?:\s*(?:@|at)?\s*80\s*%\s*dod)|80\s*%\s*dod\s+cycle\s+life|80\s*%\s*放电深度循环寿命|cyclelife80dod)[^\d\n]{0,25}(\d{3,5})\s*(cycles|次)\b",
            r"(?:cycle\s+life|循环寿命)[^\d\n]{0,20}(\d{3,5})\s*(cycles|次)(?=[^\n]{0,20}80\s*%\s*(?:dod|放电深度))",
        )),
        # Strictly coulombic / faradic efficiency ONLY for EfficI (do NOT conflate with system round-trip energy efficiency!)
        ("EfficI", "%", "%", 85.0, 99.95, (
            r"(?:coulombic\s+efficiency|faradic\s+efficiency|库仑效率|\beffici\b)[^\d\n]{0,30}(\d{2}(?:[.,]\d+)?)\s*(%)",
        )),
    )
    for key, unit, def_u, lo, hi, pats in specs:
        hit = _search_field(text, pats, unit=unit, default_unit_txt=def_u, min_v=lo, max_v=hi)
        if hit is not None:
            fields[key] = hit
    # Capture round-trip energy efficiency separately in metadata so callers know it is NOT coulombic EfficI
    rte_hit = _search_field(
        text,
        (r"(?:round[- ]?trip\s+efficiency|充放电能量效率|系统效率)[^\d\n]{0,30}(\d{2}(?:[.,]\d+)?)\s*(%)",),
        unit="%", default_unit_txt="%", min_v=70.0, max_v=99.5,
    )
    if rte_hit is not None:
        meta["round_trip_efficiency_pct"] = rte_hit[0]
    if "CycleLife80DOD" not in fields:
        cyc_hit = _search_field(
            text, (r"(?:cycle\s+life|循环寿命)[^\d\n]{0,30}(\d{3,5})\s*(cycles|次)\b",),
            unit="cycles", default_unit_txt="cycles", min_v=500.0, max_v=25000.0,
        )
        if cyc_hit is not None:
            meta["cycle_life_cycles"] = int(cyc_hit[0])
    if "EnergyKWh" not in fields and "VNom" in fields and "CapNomC10" in fields:
        meta["inferred_energy_kwh"] = round(fields["VNom"][0] * fields["CapNomC10"][0] / 1000.0, 3)
    return fields, meta


def _physics_checks(comp_type: str, fields: dict[str, _FieldHit]) -> list[str]:
    issues: list[str] = []
    if comp_type == "PAN":
        if all(k in fields for k in ("PNom", "Vmp", "Imp")):
            calc_p = fields["Vmp"][0] * fields["Imp"][0]
            rel_err = abs(calc_p - fields["PNom"][0]) / max(1.0, fields["PNom"][0])
            if rel_err > 0.03:
                issues.append(f"Vmp*Imp ({calc_p:.1f} W) differs from PNom ({fields['PNom'][0]:.1f} W) by {rel_err * 100:.1f}% (>3%)")
        if "Vmp" in fields and "Voc" in fields and fields["Vmp"][0] >= fields["Voc"][0]:
            issues.append(f"Vmp ({fields['Vmp'][0]} V) must be strictly less than Voc ({fields['Voc'][0]} V)")
        if "Imp" in fields and "ISC" in fields and fields["Imp"][0] >= fields["ISC"][0]:
            issues.append(f"Imp ({fields['Imp'][0]} A) must be strictly less than ISC ({fields['ISC'][0]} A)")
    elif comp_type == "OND":
        if "VMppMin" in fields and "VMPPMax" in fields and fields["VMppMin"][0] >= fields["VMPPMax"][0]:
            issues.append("VMppMin must be strictly less than VMPPMax")
        if "VMPPMax" in fields and "VAbsMax" in fields and fields["VMPPMax"][0] > fields["VAbsMax"][0]:
            issues.append("VMPPMax cannot exceed VAbsMax")
        if "EfficEuro" in fields and "EfficMax" in fields and fields["EfficEuro"][0] > fields["EfficMax"][0]:
            issues.append("EfficEuro cannot exceed EfficMax")
    elif comp_type == "BTR":
        if all(k in fields for k in ("VNom", "CapNomC10", "EnergyKWh")):
            calc_e = fields["VNom"][0] * fields["CapNomC10"][0] / 1000.0
            if abs(calc_e - fields["EnergyKWh"][0]) / max(0.1, fields["EnergyKWh"][0]) > 0.10:
                issues.append(f"VNom*CapNomC10 ({calc_e:.2f} kWh) diverges from EnergyKWh ({fields['EnergyKWh'][0]:.2f} kWh) by >10%")
    return issues


def extract_datasheet_draft(
    *,
    component_type: str,
    datasheet_text: str | None = None,
    datasheet_path: Path | None = None,
    manufacturer: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Extract a physics-validated PVsyst component draft ready for pvsyst_build_sourced_component."""
    ctype = component_type.strip().upper()
    if ctype not in ("PAN", "OND", "BTR"):
        raise ValueError("component_type must be 'PAN', 'OND', or 'BTR'")

    text, src_meta = read_datasheet_source(datasheet_text=datasheet_text, datasheet_path=datasheet_path)
    alnum_count = sum(ch.isalnum() for ch in text)
    if alnum_count < 60:
        return {
            "status": "needs_ocr_or_vision",
            "component_type": ctype,
            "source": src_meta,
            "missing_required_fields": list(_REQUIRED_FIELDS[ctype]),
            "extracted_fields": {},
            "declarations": [],
            "physics_issues": [],
            "llm_vision_handoff": (
                f"Source appears to be a scanned/image-only datasheet ({alnum_count} alphanumeric chars extracted). "
                f"Inspect the datasheet pages visually and supply required {ctype} fields: {', '.join(_REQUIRED_FIELDS[ctype])}."
            ),
        }

    if ctype == "PAN":
        extracted, extra_meta = _extract_pan(text)
    elif ctype == "OND":
        extracted, extra_meta = _extract_ond(text)
    else:
        extracted, extra_meta = _extract_btr(text)

    detected_mfg = _detect_manufacturer(text, ctype)
    detected_model = _detect_model(text)
    det_mfg = manufacturer or detected_mfg or "Unknown"
    det_model = model or detected_model or "ExtractedModel"
    missing_req = [k for k in _REQUIRED_FIELDS[ctype] if k not in extracted]
    physics_issues = _physics_checks(ctype, extracted)
    if model and detected_model and model.strip().casefold() != detected_model.strip().casefold():
        physics_issues.append(
            f"Requested model '{model}' does not match detected datasheet model '{detected_model}'"
        )

    src_id = "datasheet_extract"
    # Strict SourceTextRequest & SourceDeclarationRequest provenance contract
    src_text_bounded = text if len(text) <= 24000 else text[:24000]
    declarations: list[dict[str, Any]] = []
    for k, (v, u, ex, val_txt, u_txt) in extracted.items():
        if ex not in src_text_bounded:
            continue
        # Only emit into strict declarations when the unit token actually appears after the value in the excerpt
        v_pos = ex.find(val_txt)
        if v_pos < 0 or not u_txt or ex.find(u_txt, v_pos + len(val_txt)) < 0:
            extra_meta.setdefault("metadata_only_fields", {})[k] = {"value": v, "unit": u, "excerpt": ex}
            continue
        declarations.append({
            "field": k,
            "value": v,
            "unit": u,
            "source_id": src_id,
            "excerpt": ex,
            "source_value_text": val_txt,
            "source_unit_text": u_txt,
        })
    sources = {
        src_id: {
            "kind": "manufacturer",
            "title": f"{det_mfg} {detected_model or det_model} Datasheet",
            "locator": f"{src_meta.get('filename', 'inline_datasheet')} (sha256={src_meta['sha256'][:12]})",
            **({"model": detected_model} if detected_model else {}),
            "text": src_text_bounded,
        }
    }

    if physics_issues:
        status = "needs_review"
    elif missing_req:
        status = "incomplete"
    else:
        status = "ready"

    return {
        "status": status,
        "component_type": ctype,
        "manufacturer": det_mfg,
        "model": det_model,
        "source": src_meta,
        "extracted_count": len(extracted),
        "extracted_fields": {
            k: {"value": v, "unit": u, "confidence": "high", "snippet": ex}
            for k, (v, u, ex, _vt, _ut) in extracted.items()
        },
        "missing_required_fields": missing_req,
        "physics_issues": physics_issues,
        "metadata": extra_meta,
        "sources": sources,
        "declarations": declarations,
    }
