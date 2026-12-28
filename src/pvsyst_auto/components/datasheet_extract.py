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
from pathlib import Path
import re
from typing import Any

from ._pan_text import extract_pan as _extract_pan, _search_field, supplier_pan_text
from ._pan_evidence import pan_field_provenance
from ._ond_ratings import TEST_VOLTAGES
from ._ond_text import bindable as _ond_bindable, extract_ond as _extract_ond, literal_model_alias
from ._pdf_table import _split_pages, extract_pdf_layout_text, prioritize_pdf_text
from .source_binding import (
    _bare_count_end,
    _contains_model,
    _norm_ws,
    _unit_token_follows_number,
)

_MAX_DATASHEET_BYTES = 32 * 1024 * 1024  # 32 MiB hard cap
_MAX_PDF_PAGES = 20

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
    with path.open("rb") as stream:
        raw_bytes = stream.read(_MAX_DATASHEET_BYTES + 1)
    size = len(raw_bytes)
    if size > _MAX_DATASHEET_BYTES:
        raise ValueError(f"Datasheet file exceeds {_MAX_DATASHEET_BYTES // (1024 * 1024)} MiB limit")
    sha = hashlib.sha256(raw_bytes).hexdigest()
    ext = path.suffix.lower()
    kind = ext[1:]
    page_meta = {"pages": 1}
    if ext == ".pdf":
        text, page_meta = extract_pdf_layout_text(path, max_pages=_MAX_PDF_PAGES)
    elif ext == ".pan":
        text = supplier_pan_text(raw_bytes)
        kind = "supplier_text"
    elif ext in (".txt", ".md", ".csv", ".json"):
        text = raw_bytes.decode("utf-8-sig", errors="replace")
    else:
        raise ValueError(f"Unsupported datasheet extension {ext!r}; use .pdf, .txt, .md, .csv, .json or supplier text .pan")
    return text, {"source_kind": kind, "filename": path.name, "sha256": sha, "bytes": size, **page_meta}


def _detect_manufacturer(text: str, comp_type: str) -> str | None:
    for mfg in _MFG_HINTS.get(comp_type, ()):
        if re.search(rf"\b{re.escape(mfg)}\b", text, re.I):
            return mfg
    m = re.search(r"(?:manufacturer|brand|厂家|制造商)\s*[:：=]\s*([A-Za-z0-9][A-Za-z0-9 ._-]{1,40})", text, re.I)
    return m.group(1).strip() if m else None


_NON_MODEL_PREFIXES = ("IEC-", "IEEE-", "ISO-", "UL-", "EN-", "VDE-", "DIN-", "ANSI-", "NEMA-", "RS-", "AC-", "DC-")


def _detect_model(text: str) -> str | None:
    m = re.search(r"(?:model(?:\s+name|\s+no\.?)?|型号)\s*[:：]\s*([A-Za-z0-9][A-Za-z0-9/._-]{2,48})", text, re.I)
    if m:
        return m.group(1).strip()
    for m2 in re.finditer(r"\b([A-Z]{2,6}\d*[A-Z0-9]*-[A-Z0-9]{2,}(?:-[A-Z0-9]+)?)\b", text):
        cand = m2.group(1)
        if not cand.startswith(_NON_MODEL_PREFIXES):
            return cand
    return None


def _intact_bare_count(src_text: str, excerpt: str, val_txt: str, *, expected_unit: str = "count") -> bool:
    ex_norm = _norm_ws(excerpt)
    text_norm = _norm_ws(src_text)
    if not ex_norm or not _unit_token_follows_number(ex_norm, val_txt, "", strict_lexer=True, expected_unit=expected_unit):
        return False
    for match in re.finditer(re.escape(ex_norm), text_norm):
        start, stop = match.span()
        if ex_norm.startswith(val_txt) and start and re.match(r"[0-9A-Za-z_.+-]", text_norm[start - 1]):
            continue
        if stop < len(text_norm) and ex_norm.endswith(val_txt) and not _bare_count_end(text_norm[stop:]):
            continue
        return True
    return False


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
    supplier = src_meta["source_kind"] == "supplier_text"
    if supplier and ctype != "PAN":
        raise ValueError("Supplier PAN text can only describe a module")
    if not supplier and (alnum_count := sum(ch.isalnum() for ch in text)) < 60:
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

    detected_mfg = _detect_manufacturer(text, ctype)
    if ctype == "PAN":
        extracted, extra_meta = _extract_pan(text, model, manufacturer=manufacturer or detected_mfg)
        if supplier:
            selected = extra_meta["selected_model"]
            names = {name.casefold() for name in extra_meta['detected_models']}
            if not extra_meta['ambiguities'] and (not selected or selected.casefold() not in names
                                                  or model and selected.casefold() != model.strip().casefold()):
                extra_meta["ambiguities"].append("Select an exact model from the supplier PAN text")
            if extra_meta["ambiguities"]:
                extracted = {}
                extra_meta.pop("field_lines", None)
                extra_meta.update(selected_model=None, selected_model_column=None)
            extra_meta["component_origin"] = "supplier_text"
    elif ctype == "OND":
        extracted, extra_meta = _extract_ond(text, model)
    else:
        extracted, extra_meta = _extract_btr(text)

    if ctype in ("PAN", "OND") and extra_meta["detected_models"]:
        detected_model = extra_meta["selected_model"]
    else:
        detected_model = _detect_model(text)
    if len(text) <= 24000:
        src_text_bounded = text
    elif src_meta.get("source_kind") == "pdf" and src_meta.get("page_char_counts"):
        src_text_bounded = prioritize_pdf_text(
            text,
            src_meta["page_char_counts"],
            max_chars=24000,
            model=model or detected_model,
            excerpts=tuple(ex for _, _, ex, _, _ in extracted.values()),
        )
    else:
        src_text_bounded = text[:24000]
    if model:
        names = extra_meta.get("detected_models") or []
        if (detected_model and not extra_meta.get("ambiguities")
                and literal_model_alias(src_text_bounded, model, names or [detected_model]) == detected_model):
            detected_model = model.strip()
        elif ctype == "OND" and not detected_model and len(names) == 1:
            detected_model = names[0]  # Preserve the genuine mismatch and actual source identity.
        elif not detected_model and not names and not extra_meta.get("ambiguities"):
            requested = " ".join(model.split())
            if requested and _contains_model(" ".join(src_text_bounded.split()), requested):
                detected_model = model.strip()
    det_mfg = manufacturer or detected_mfg or "Unknown"
    det_model = model or detected_model or "ExtractedModel"
    physics_issues = _physics_checks(ctype, extracted)
    if model and detected_model and model.strip().casefold() != detected_model.strip().casefold():
        physics_issues.append(
            f"Requested model '{model}' does not match detected datasheet model '{detected_model}'"
        )

    if ctype == "OND" and extra_meta["detected_models"] and not detected_model:
        physics_issues.append("Select an exact datasheet model: " + ", ".join(extra_meta["detected_models"]))

    src_id = "datasheet_extract"
    pages = _split_pages(text, src_meta["page_char_counts"]) if src_meta.get("page_char_counts") else []
    # Strict SourceTextRequest & SourceDeclarationRequest provenance contract
    declarations: list[dict[str, Any]] = []
    cite_voltages = ctype == "OND" and all(
        key in extracted and extracted[key][2] in src_text_bounded and _ond_bindable(extracted[key])
        for key in TEST_VOLTAGES
    )
    for k, (v, u, ex, val_txt, u_txt) in extracted.items():
        contextual = k in extra_meta.get("context_unit_fields", {})
        locations = [number for number, content in enumerate(pages, 1) if ex in content]
        bare_count = (
            u == "count" and u_txt == "" and val_txt.isascii() and val_txt.isdigit()
            and (k != "phases" or val_txt in ("1", "3"))
            and ex in src_text_bounded
            and _intact_bare_count(src_text_bounded, ex, val_txt)
        )
        bare_ratio = (
            u == "ratio" and u_txt == "" and ex in src_text_bounded
            and _intact_bare_count(src_text_bounded, ex, val_txt, expected_unit="ratio")
        )
        if not (bare_count or bare_ratio):
            if ex not in src_text_bounded or (ctype == "OND" and not _ond_bindable(extracted[k])) or (
                    k in TEST_VOLTAGES and not cite_voltages):
                extra_meta.setdefault("metadata_only_fields", {})[k] = {
                    "value": v, "unit": u, "excerpt": ex, "source_value_text": val_txt,
                    "source_unit_text": u_txt, "reason": "Requires explicit canonical citation",
                }
                continue
            v_pos = ex.find(val_txt)
            if (v_pos < 0 or not u_txt or (not contextual and ex.find(u_txt, v_pos + len(val_txt)) < 0)
                    or (contextual and pages and len(locations) != 1)):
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
            **({"page": locations[0]} if len(locations) == 1 else {}),
        })
    digest = src_meta["sha256"] if supplier else src_meta["sha256"][:12]
    locator = f"{src_meta.get('filename', 'inline_datasheet')} (sha256={digest})"
    page_refs = [f"{item['field']}={item['page']}" for item in declarations if "page" in item]
    if page_refs:
        locator += "; PDF pages: " + ", ".join(page_refs)
    sources = {
        src_id: {
            "kind": "site" if supplier else "manufacturer",
            "title": f"{det_mfg} {detected_model or det_model} " + ("Supplier record" if supplier else "Datasheet"),
            "locator": locator,
            **({"model": detected_model} if detected_model else {}),
            "text": src_text_bounded,
        }
    }

    if ctype in ("PAN", "BTR"):
        from .builder import _binding_fields
        from .source_binding import bind_source_values
        bind_model = detected_model or det_model
        binding = bind_source_values(
            manufacturer_model=f"{det_mfg} {bind_model}", sources=sources, declarations=declarations,
            field_specs=_binding_fields(ctype), strict_lexer=False,
        )
        accepted = binding["values"]
        for declaration in declarations:
            field = declaration["field"]
            if field not in accepted:
                extra_meta.setdefault("metadata_only_fields", {})[field] = {
                    **declaration, "reason": "Source binder rejected citation",
                }
        declarations = [item for item in declarations if item["field"] in accepted]
        if binding["issues"]:
            extra_meta["binding_issues"] = binding["issues"]
    declared = {item["field"] for item in declarations}
    if ctype == "PAN":
        extra_meta["pan_provenance"] = pan_field_provenance(extracted, extra_meta, declared)
    missing_req = [k for k in _REQUIRED_FIELDS[ctype] if k not in declared]
    unresolved = set()
    if ctype == "OND":
        ambiguous = set(extra_meta["ambiguous_fields"])
        topology = extra_meta.get("topology", {})
        if topology.get("status") == "ambiguous" and "NbMPPT" in declared:
            physics_issues.extend(topology["issues"])
            ambiguous.discard("NbInputs")
        for key in ("PMaxOUT", "NbMPPT", "NbInputs", "IDCMax", "EfficEuro", "Night_Loss", "phases", *TEST_VOLTAGES):
            if key in ambiguous:
                missing_req.append(key)
        if extra_meta.get("inferred_phases") == 1:
            missing_req.append("phases")
        unresolved = ambiguous.difference(missing_req)
        if unresolved:
            physics_issues.append("Ambiguous OND ratings: " + ", ".join(sorted(unresolved)))
    unsupported = [k for k in missing_req if k in extracted]
    if unsupported:
        physics_issues.append("Provide canonical citations for: " + ", ".join(unsupported))

    pan_info = {}
    if ctype == "PAN":
        pan_info = {key: extra_meta[key] for key in ("selected_model_column", "ambiguities")}
        pan_info["missing_bindable_fields"] = unsupported
    if pan_info.get("ambiguities"):
        status = "ambiguous_model"
    elif pan_info.get("missing_bindable_fields") or unresolved:
        status = "incomplete_citations"
    elif physics_issues:
        status = "needs_review"
    elif missing_req:
        status = "incomplete"
    else:
        status = "ready"

    return {
        "status": status,
        **pan_info,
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
