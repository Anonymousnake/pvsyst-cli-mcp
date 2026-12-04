"""End-to-end datasheet audit, tiered questioning, synthesis, and catalog build orchestration."""
from __future__ import annotations

from datetime import datetime, timezone
import difflib
import hashlib
from pathlib import Path
import tempfile
from typing import Any

from pvsyst_auto.catalog.specs import (
    CATALOG_TYPES,
    EXTRA_FIELD_UNITS,
    FIELD_SPECS,
    LEGACY_TO_CATALOG_KEY,
    compute_missing_and_confirmable,
    normalize_datasheet_fields,
)
from pvsyst_auto.catalog.store import (
    CATALOG_SUBDIRS,
    CatalogStore,
    make_component_id,
    make_native_filename,
    validate_component_id,
    validate_explicit_native_filename,
)
from pvsyst_auto.catalog.validator import validate_datasheet_physics
from pvsyst_auto.components._physics_calib import extract_advanced_physics_kwargs
from pvsyst_auto.components.single_diode import (
    synthesize_btr_from_datasheet,
    synthesize_ond_from_datasheet,
    synthesize_pan_from_datasheet,
)
from pvsyst_auto.components.store import ComponentStore

_MAX_EXCERPT_CHARS = 240
_MAX_SOURCE_ID_CHARS = 64


def _bound_text(val: str, limit: int = _MAX_EXCERPT_CHARS) -> tuple[str, bool]:
    clean = " ".join(val.splitlines()).strip()
    if len(clean) <= limit:
        return clean, False
    return clean[: limit - 3] + "...", True


def _sanitize_source_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """Return a bounded, non-leaking source metadata record (never echoing full raw source text)."""
    out: dict[str, Any] = {}
    for k, v in meta.items():
        if k == "text" and isinstance(v, str):
            encoded = v.encode("utf-8", errors="replace")
            out["text_sha256"] = hashlib.sha256(encoded).hexdigest()
            out["text_length"] = len(v)
            continue
        if k in ("quote", "excerpt", "notes") and isinstance(v, str):
            bounded, truncated = _bound_text(v)
            out[k] = bounded
            if truncated:
                out[f"{k}_truncated"] = True
            continue
        if isinstance(v, str):
            bounded, truncated = _bound_text(v, limit=256)
            out[k] = bounded
            if truncated:
                out[f"{k}_truncated"] = True
        elif isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
    return out


def _canonical_alias_map(ctype: str) -> dict[str, str]:
    mapping = {key: key for key in FIELD_SPECS.get(ctype, {})}
    for key in EXTRA_FIELD_UNITS.get(ctype, {}):
        mapping[key] = key
    mapping.update(LEGACY_TO_CATALOG_KEY.get(ctype, {}))
    return mapping


def _validate_identity_and_sources(
    request: dict[str, Any],
) -> tuple[str, str, str, dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    raw_type = str(request.get("component_type") or "").strip().upper()
    ctype = "BESS" if raw_type == "BTR" else raw_type
    if ctype not in CATALOG_TYPES:
        errors.append({"field": "component_type", "code": "invalid_type", "message": "component_type must be PAN, OND, or BESS"})

    mfr = request.get("manufacturer")
    model = request.get("model")
    for name, val in (("manufacturer", mfr), ("model", model)):
        if not isinstance(val, str) or not val or val != val.strip() or not val.isprintable() or len(val.encode("utf-8")) > 80:
            errors.append({
                "field": name,
                "code": "invalid_identity",
                "message": f"{name} must be 1..80 UTF-8 bytes of printable text without surrounding spaces",
            })

    sources = request.get("sources")
    clean_sources: dict[str, dict[str, Any]] = {}
    if not isinstance(sources, dict) or not sources:
        errors.append({
            "field": "sources",
            "code": "missing_sources",
            "message": "Provide at least one cited datasheet source in sources (e.g. {'DS1': {'title': '...', 'page': 2}})",
        })
    else:
        for sid, meta in sources.items():
            if not isinstance(sid, str) or not sid.strip():
                errors.append({"field": "sources", "code": "invalid_source_id", "message": "Source IDs must be non-empty strings"})
                continue
            stripped = sid.strip()
            if (
                not stripped.isprintable()
                or any(ch in stripped for ch in ("\r", "\n", "\t"))
                or len(stripped) > _MAX_SOURCE_ID_CHARS
            ):
                errors.append({
                    "field": "sources",
                    "code": "invalid_source_id",
                    "message": f"Source ID {sid!r} must be single-line printable text <= {_MAX_SOURCE_ID_CHARS} chars",
                })
                continue
            if stripped in clean_sources:
                errors.append({
                    "field": f"sources.{stripped}",
                    "code": "duplicate_source_id",
                    "message": f"Duplicate source ID {stripped!r} after stripping whitespace",
                })
                continue
            if not isinstance(meta, dict) or not any(
                isinstance(meta.get(k), str) and meta[k].strip()
                for k in ("title", "document", "file", "url", "quote", "locator")
            ):
                errors.append({
                    "field": f"sources.{stripped}",
                    "code": "empty_source",
                    "message": f"Source {stripped!r} must include a non-empty title, document, file, url, locator, or quote",
                })
                continue
            clean_sources[stripped] = _sanitize_source_meta(meta)

    clean_field_sources: dict[str, dict[str, Any]] = {}
    field_sources = request.get("field_sources")
    alias_map = _canonical_alias_map(ctype) if ctype in CATALOG_TYPES else {}
    if field_sources is not None:
        if not isinstance(field_sources, dict):
            errors.append({"field": "field_sources", "code": "invalid_field_sources", "message": "field_sources must be a dict"})
        else:
            for fk, ref in field_sources.items():
                if not isinstance(fk, str) or not fk.strip():
                    errors.append({"field": "field_sources", "code": "invalid_field_sources", "message": "field_sources keys must be non-empty strings"})
                    continue
                sid = ref.get("source_id") if isinstance(ref, dict) else ref
                if not isinstance(sid, str) or sid.strip() not in clean_sources:
                    errors.append({
                        "field": f"field_sources.{fk}",
                        "code": "unknown_source_ref",
                        "message": f"Field {fk!r} cites unknown source {sid!r}",
                    })
                    continue
                canon = alias_map.get(fk, fk)
                rec: dict[str, Any] = {"source_id": sid.strip()}
                if isinstance(ref, dict):
                    if isinstance(ref.get("page"), int) and not isinstance(ref.get("page"), bool):
                        rec["page"] = ref["page"]
                    for txt_key in ("excerpt", "quote", "source_value_text", "source_unit_text", "locator"):
                        if isinstance(ref.get(txt_key), str) and ref[txt_key].strip():
                            bounded, trunc = _bound_text(ref[txt_key])
                            rec[txt_key] = bounded
                            if trunc:
                                rec[f"{txt_key}_truncated"] = True
                clean_field_sources[canon] = rec

    return ctype, str(mfr or ""), str(model or ""), clean_sources, clean_field_sources, errors


def _validate_accepted_assumptions(ctype: str, raw: Any) -> tuple[set[str], list[dict[str, Any]]]:
    if raw is None:
        return set(), []
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        return set(), [{"field": "accepted_assumptions", "code": "invalid_type", "message": "accepted_assumptions must be a list of field keys"}]
    specs = FIELD_SPECS.get(ctype, {})
    accepted: set[str] = set()
    errors: list[dict[str, Any]] = []
    for k in raw:
        spec = specs.get(k)
        if spec is None:
            errors.append({
                "field": "accepted_assumptions",
                "code": "unknown_assumption_field",
                "message": f"{k!r} is not a known field for {ctype}",
            })
        elif spec.tier == 1:
            errors.append({
                "field": k,
                "code": "tier1_cannot_be_assumed",
                "message": f"Tier-1 required field {k!r} cannot be accepted as an assumption; supply it from the datasheet or ask the user",
            })
        else:
            accepted.add(k)
    return accepted, errors


def _resolve_identifiers(
    ctype: str,
    mfr: str,
    model: str,
    request: dict[str, Any],
    errors: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    cid: str | None = None
    fname: str | None = None
    if "component_id" in request and request["component_id"] is not None:
        try:
            cid = validate_component_id(request["component_id"])
        except ValueError as exc:
            errors.append({"field": "component_id", "code": "invalid_component_id", "message": str(exc)})
    elif mfr and model:
        try:
            cid = make_component_id(ctype, mfr, model)
        except ValueError as exc:
            errors.append({"field": "component_id", "code": "invalid_component_id", "message": str(exc)})

    if "native_filename" in request and request["native_filename"] is not None:
        try:
            fname = validate_explicit_native_filename(ctype, request["native_filename"])
        except ValueError as exc:
            errors.append({"field": "native_filename", "code": "invalid_native_filename", "message": str(exc)})
    elif mfr and model:
        try:
            fname = make_native_filename(ctype, f"{mfr}_{model}")
        except ValueError as exc:
            errors.append({"field": "native_filename", "code": "invalid_native_filename", "message": str(exc)})
    return cid, fname


def audit_datasheet(request: dict[str, Any]) -> dict[str, Any]:
    """Audit extracted datasheet parameters with zero disk writes.

    Status outcomes:
    - ``blocked``: missing sources/identity, invalid IDs/filenames/units, missing Tier-1 fields, or Layer-1 physics errors.
    - ``needs_confirmation``: Tier-1 and physics pass, but Tier-3 fields need user value or explicit ``accepted_assumptions``.
    - ``ready``: all Tier-1 supplied, all Tier-3 supplied or explicitly confirmed, and all physics checks pass.
    """
    if not isinstance(request, dict):
        return {
            "status": "blocked",
            "component_type": None,
            "errors": [{"field": "request", "code": "invalid_request", "message": "Datasheet request must be a JSON object"}],
            "warnings": [],
            "missing_questions": [],
            "confirmable_gaps": [],
            "correction_suggestions": [],
            "unit_conversions": [],
            "normalized_values": {},
            "accepted_assumptions": {},
            "derived_metrics": {},
        }

    ctype, mfr, model, clean_sources, clean_field_sources, id_errors = _validate_identity_and_sources(request)
    raw_fields = request.get("fields")
    if not isinstance(raw_fields, dict):
        id_errors.append({"field": "fields", "code": "invalid_fields", "message": "fields must be a JSON object"})
        raw_fields = {}

    if ctype not in CATALOG_TYPES:
        return {
            "status": "blocked",
            "component_type": raw_type if (raw_type := request.get("component_type")) else None,
            "errors": id_errors,
            "warnings": [],
            "missing_questions": [],
            "confirmable_gaps": [],
            "correction_suggestions": [],
            "unit_conversions": [],
            "normalized_values": {},
            "accepted_assumptions": {},
            "derived_metrics": {},
        }

    component_id, native_filename = _resolve_identifiers(ctype, mfr, model, request, id_errors)
    accepted_keys, acc_errors = _validate_accepted_assumptions(ctype, request.get("accepted_assumptions"))
    normalized, conversions, norm_errors = normalize_datasheet_fields(ctype, raw_fields, request.get("units"))
    missing_questions, confirmable_gaps, resolved_assumptions = compute_missing_and_confirmable(
        ctype, normalized, accepted_keys,
    )

    effective_values = dict(normalized)
    for k, meta in resolved_assumptions.items():
        effective_values[k] = meta["value"]

    physics = validate_datasheet_physics(ctype, effective_values)
    all_errors = [*id_errors, *acc_errors, *norm_errors, *physics["errors"]]

    # Propagate field-level citations ONLY to fields genuinely derived/assembled during normalization.
    for conv in conversions:
        target_f = conv.get("field")
        if not isinstance(target_f, str) or target_f not in normalized or target_f in clean_field_sources:
            continue
        derived_from = conv.get("derived_from")
        if not derived_from and target_f == "idc_max_a" and conv.get("from") == "idc_max_per_mppt_a * nb_mppt":
            derived_from = ["idc_max_per_mppt_a", "nb_mppt"]
        if isinstance(derived_from, list) and derived_from and all(k in clean_field_sources for k in derived_from):
            src_ids = sorted({clean_field_sources[k]["source_id"] for k in derived_from})
            clean_field_sources[target_f] = {
                "source_id": src_ids[0],
                "source_ids": src_ids,
                "derived_from": list(derived_from),
            }

    cited_fields = sorted(k for k in normalized if k in clean_field_sources)
    uncited_fields = sorted(k for k in normalized if k not in clean_field_sources)
    if not normalized:
        coverage = "source_level_only"
    elif not uncited_fields:
        coverage = "complete"
    elif cited_fields:
        coverage = "partial"
    else:
        coverage = "source_level_only"

    if all_errors or missing_questions:
        status = "blocked"
    elif confirmable_gaps:
        status = "needs_confirmation"
    else:
        status = "ready"

    return {
        "status": status,
        "component_type": ctype,
        "component_id": component_id,
        "native_filename": native_filename,
        "identity": {"manufacturer": mfr, "model": model},
        "sources": clean_sources,
        "field_sources": clean_field_sources,
        "cited_fields": cited_fields,
        "uncited_fields": uncited_fields,
        "citation_coverage": coverage,
        "errors": all_errors,
        "warnings": physics["warnings"],
        "missing_questions": missing_questions,
        "confirmable_gaps": confirmable_gaps,
        "confirmable_assumption_keys": [g["field"] for g in confirmable_gaps],
        "correction_suggestions": physics["correction_suggestions"],
        "unit_conversions": conversions,
        "normalized_values": normalized,
        "accepted_assumptions": resolved_assumptions,
        "effective_values": effective_values,
        "derived_metrics": physics["derived_metrics"],
    }


def _synthesize_native_text(
    ctype: str, *, manufacturer: str, model: str, values: dict[str, Any], derived_metrics: dict[str, Any],
    source_note: str, cell_technology: str = "auto", iam_preset: str = "auto",
    advanced_physics: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    adv_kwargs = extract_advanced_physics_kwargs(ctype, advanced_physics)
    if ctype == "PAN":
        bif_val = values.get("bifaciality_factor") if values.get("is_bifacial") else None
        text, meta = synthesize_pan_from_datasheet(
            manufacturer=manufacturer, model=model, pnom_w=values["pnom_w"],
            isc_a=values["isc_a"], voc_v=values["voc_v"], imp_a=values["imp_a"], vmp_v=values["vmp_v"],
            width_m=values["width_m"], height_m=values["height_m"], depth_m=values["depth_m"], weight_kg=values["weight_kg"],
            n_cells_s=values["n_cells_s"], n_cells_p=values["n_cells_p"], n_diode=values["n_diode"],
            technol=values["technol"], mu_isc_ma_per_c=values["mu_isc_ma_per_c"],
            mu_voc_mv_per_c=values["mu_voc_mv_per_c"], mu_pmp_pct_per_c=values["mu_pmp_pct_per_c"],
            bifaciality_factor=bif_val, vmax_iec_v=values["vmax_iec_v"], vmax_ul_v=values["vmax_ul_v"],
            cell_technology=cell_technology, iam_preset=iam_preset, source_note=source_note, **adv_kwargs,
        )
        return text, meta, None

    if ctype == "OND":
        text, meta = synthesize_ond_from_datasheet(
            manufacturer=manufacturer, model=model, pnom_ac_kw=values["pnom_ac_kw"], pmax_ac_kw=values["pmax_ac_kw"],
            vmpp_min_v=values["vmpp_min_v"], vmpp_max_v=values["vmpp_max_v"], vabs_max_v=values["vabs_max_v"],
            effic_max_pct=values["effic_max_pct"], effic_euro_pct=values["effic_euro_pct"],
            vout_ac_v=values["vout_ac_v"], phases=values["phases"], nb_mppt=values["nb_mppt"], nb_inputs=values["nb_inputs"],
            idc_max_a=values["idc_max_a"], p_seuil_w=values["p_seuil_w"], night_loss_w=values["night_loss_w"],
            width_m=values["width_m"], height_m=values["height_m"], depth_m=values["depth_m"], weight_kg=values["weight_kg"],
            three_voltage_voltages=values.get("three_voltage_voltages"),
            three_voltage_effic_max=values.get("three_voltage_effic_max"),
            three_voltage_effic_euro=values.get("three_voltage_effic_euro"),
            three_voltage_curves=values.get("three_voltage_curves"), source_note=source_note, **adv_kwargs,
        )
        return text, meta, None

    # Dual-layer BESS: PVsyst .BTR + system-level BESS Spec JSON (reconciled on one basis)
    energy_kwh, vnom, power_kw = values["rated_energy_kwh"], values["nominal_voltage_v"], values["rated_power_kw"]
    i_ch, i_dis = values["max_charge_current_a"], values["max_discharge_current_a"]
    usable_kwh = derived_metrics.get(
        "usable_energy_kwh",
        values.get("usable_energy_kwh", round(energy_kwh * (values["dod_max_pct"] / 100.0), 3)),
    )
    text, meta = synthesize_btr_from_datasheet(
        manufacturer=manufacturer, model=model, chemistry=values["chemistry"],
        capacity_ah=values.get("capacity_ah"), energy_kwh=energy_kwh, nominal_voltage_v=vnom,
        n_cells_s=values["n_cells_s"], n_cells_p=values["n_cells_p"],
        internal_resistance_mohm=values["internal_resistance_mohm"], coulombic_efficiency=values["coulombic_efficiency"],
        max_charge_current_a=i_ch, max_discharge_current_a=i_dis, cycle_life_80dod=values["cycle_life_80dod"],
        soh_eol=values["soh_eol"], lifetime_years_20c=values["lifetime_years_20c"],
        width_m=values["width_m"], height_m=values["height_m"], depth_m=values["depth_m"], weight_kg=values["weight_kg"],
        source_note=source_note, **adv_kwargs,
    )
    bess_spec = {
        "schema_version": 1, "manufacturer": manufacturer, "model": model,
        "coupling_type": values["coupling_type"], "chemistry": values["chemistry"],
        "rated_energy_kwh": energy_kwh, "btr_nominal_energy_kwh": meta["energy_kwh"],
        "btr_capacity_ah": meta["capacity_ah"], "usable_energy_kwh": usable_kwh,
        "rated_power_kw": power_kw, "c_rate": round(power_kw / energy_kwh, 3),
        "duration_hours": round(energy_kwh / power_kw, 2), "nominal_voltage_v": vnom,
        "ac_voltage_v": values.get("ac_voltage_v"),
        "max_charge_current_a": meta["max_charge_current_a"],
        "max_discharge_current_a": meta["max_discharge_current_a"],
        "round_trip_efficiency_pct": values["round_trip_efficiency_pct"],
        "pcs_efficiency_pct": values.get("pcs_efficiency_pct"), "dod_max_pct": values["dod_max_pct"],
        "aux_power_kw": values["aux_power_kw"], "cycle_life_80dod": values["cycle_life_80dod"],
        "soh_eol": values["soh_eol"], "lifetime_years_20c": values["lifetime_years_20c"],
        "dimensions_m": {
            "width": values["width_m"], "height": values["height_m"],
            "depth": values["depth_m"], "weight_kg": values["weight_kg"],
        },
    }
    return text, meta, bess_spec


def _inspect_native_bytes(ctype: str, data: bytes) -> dict[str, Any]:
    native_kind = "BTR" if ctype == "BESS" else ctype
    with tempfile.TemporaryDirectory(prefix="pvsyst_catalog_inspect_") as td:
        tmp_store = ComponentStore(Path(td))
        report = tmp_store._inspect(native_kind, data)
    warnings = list(report.get("warnings", []))
    return {
        "structural_errors": list(report.get("structural_errors", [])),
        "warnings": warnings,
        "known_value_errors": list(report.get("known_value_errors", [])),
        "complete": report.get("format") == "text" and not warnings,
    }


def _run_native_cli_verification(ctype: str, native_filename: str, data: bytes, cli: Any | None) -> dict[str, Any]:
    """Probe PVsystCLI availability and validate in an isolated store without falsely claiming CLI load."""
    if cli is None:
        return {
            "check_passed": False,
            "native_verified": False,
            "verified": False,
            "cli_available": False,
            "python_validated": False,
            "native_cli_loaded": False,
            "error": "verify_native=True requires a configured PVsystCLI instance",
        }
    native_kind = "BTR" if ctype == "BESS" else ctype
    subdir, _ = CATALOG_SUBDIRS[ctype]
    try:
        version = cli.version()
    except Exception as exc:
        return {
            "check_passed": False,
            "native_verified": False,
            "verified": False,
            "cli_available": False,
            "python_validated": False,
            "native_cli_loaded": False,
            "error": f"PVsystCLI version probe failed: {exc}",
        }
    with tempfile.TemporaryDirectory(prefix="pvsyst_catalog_native_") as td:
        ws = Path(td)
        target_dir = ws / "ComposPV" / subdir
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / native_filename).write_bytes(data)
        tmp_store = ComponentStore(ws)
        validation = tmp_store.validate(native_kind, native_filename)
        is_complete = validation.get("format") == "text" and not validation.get("warnings")
        if validation.get("structural_errors") or validation.get("known_value_errors") or not is_complete:
            return {
                "check_passed": False,
                "native_verified": False,
                "verified": False,
                "cli_available": True,
                "cli_version": version,
                "python_validated": False,
                "python_complete": is_complete,
                "native_cli_loaded": False,
                "error": f"Isolated Python ComponentStore validation failed: {validation}",
            }
    return {
        "check_passed": True,
        "native_verified": False,
        "verified": False,
        "cli_available": True,
        "cli_version": version,
        "python_validated": True,
        "python_complete": True,
        "native_cli_loaded": False,
        "method": "cli_version_probe_and_isolated_python_validation",
        "note": (
            "PVsystCLI version probed and isolated Python ComponentStore validation passed; "
            "standalone PVsystCLI component loading is not executed so native_verified remains false."
        ),
    }


def _build_index_entry(
    ctype: str,
    *,
    manufacturer: str,
    model: str,
    native_filename: str,
    values: dict[str, Any],
    derived_metrics: dict[str, Any],
    accepted_assumptions: dict[str, dict[str, Any]],
    citation_coverage: str,
    native_verified: bool,
    native_cli_loaded: bool = False,
    synth_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    summary_specs: dict[str, Any] = {}
    if ctype == "PAN":
        for k in ("pnom_w", "voc_v", "isc_a", "vmp_v", "imp_a", "width_m", "height_m", "n_cells_s", "n_cells_p",
                  "vmax_iec_v", "vmax_ul_v", "bifaciality_factor", "technol"):
            if k in values:
                summary_specs[k] = values[k]
        summary_specs["bifacial"] = bool(values.get("is_bifacial") or (values.get("bifaciality_factor") or 0) > 0)
    elif ctype == "OND":
        for k in ("pnom_ac_kw", "pmax_ac_kw", "vout_ac_v", "phases", "vmpp_min_v", "vmpp_max_v", "vabs_max_v",
                  "nb_mppt", "nb_inputs", "idc_max_a", "isc_max_per_mppt_a", "effic_max_pct", "effic_euro_pct"):
            if k in values:
                summary_specs[k] = values[k]
        if "idc_max_per_mppt_a" in derived_metrics:
            summary_specs["idc_max_per_mppt_a"] = derived_metrics["idc_max_per_mppt_a"]
        if "application_class" in derived_metrics:
            summary_specs["application_class"] = derived_metrics["application_class"]
    else:
        for k in ("coupling_type", "chemistry", "rated_energy_kwh", "rated_power_kw", "nominal_voltage_v",
                  "ac_voltage_v", "max_charge_current_a", "max_discharge_current_a",
                  "round_trip_efficiency_pct", "pcs_efficiency_pct", "dod_max_pct", "aux_power_kw",
                  "cycle_life_80dod", "soh_eol", "lifetime_years_20c"):
            if k in values:
                summary_specs[k] = values[k]
        if synth_meta:
            for k in ("max_charge_current_a", "max_discharge_current_a"):
                if k in synth_meta:
                    summary_specs[k] = synth_meta[k]
        for k in ("c_rate", "duration_hours", "usable_energy_kwh"):
            if k in derived_metrics:
                summary_specs[k] = derived_metrics[k]

    return {
        "component_type": ctype,
        "manufacturer": manufacturer,
        "model": model,
        "native_filename": native_filename,
        "trust_tier": "datasheet_verified_with_assumptions" if accepted_assumptions else "datasheet_verified",
        "citation_coverage": citation_coverage,
        "native_verified": native_verified,
        "native_cli_loaded": native_cli_loaded,
        "assumption_fields": sorted(accepted_assumptions),
        "specs": summary_specs,
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def synthesize_audited_candidate(
    audit: dict[str, Any], *, verify_native: bool = False, cli: Any | None = None,
    cell_technology: str = "auto", iam_preset: str = "auto", advanced_physics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize and validate native PVsyst bytes directly from a ready `audit_datasheet` result."""
    ctype = audit["component_type"]
    mfr = audit["identity"]["manufacturer"]
    model = audit["identity"]["model"]
    values = audit["effective_values"]
    component_id = audit["component_id"]
    native_filename = audit["native_filename"]
    source_ids = sorted(audit["sources"])
    source_note = ("Catalog datasheet synthesis; cited " + ", ".join(source_ids))[:1000]

    try:
        native_text, synth_meta, bess_spec = _synthesize_native_text(
            ctype, manufacturer=mfr, model=model, values=values, derived_metrics=audit["derived_metrics"],
            source_note=source_note, cell_technology=cell_technology, iam_preset=iam_preset,
            advanced_physics=advanced_physics,
        )
    except (ValueError, TypeError) as exc:
        return {
            "ok": False,
            "error": {"field": "synthesis", "code": "synthesis_failed", "message": str(exc)},
        }

    bom = not native_text.isascii()
    native_bytes = (b"\xef\xbb\xbf" if bom else b"") + native_text.encode("utf-8")
    validation = _inspect_native_bytes(ctype, native_bytes)
    if validation["structural_errors"] or validation["known_value_errors"] or not validation["complete"]:
        return {
            "ok": False,
            "error": {
                "field": "native_file",
                "code": "native_validation_failed",
                "message": "Synthesized PVsyst file failed structural or completeness validation",
            },
            "native_validation": validation,
        }

    native_verify_report: dict[str, Any] = {
        "check_passed": True,
        "native_verified": False,
        "verified": False,
        "skipped": True,
        "native_cli_loaded": False,
    }
    if verify_native:
        native_verify_report = _run_native_cli_verification(ctype, native_filename, native_bytes, cli)
        if not native_verify_report.get("check_passed"):
            return {
                "ok": False,
                "error": {
                    "field": "verify_native",
                    "code": "native_cli_verification_failed",
                    "message": native_verify_report.get("error", "Native verification failed"),
                },
                "native_validation": validation,
                "native_verification": native_verify_report,
            }

    if bess_spec is not None:
        bess_spec["component_id"] = component_id
        bess_spec["btr_file_name"] = native_filename
        bess_spec["accepted_assumptions"] = audit["accepted_assumptions"]

    index_entry = _build_index_entry(
        ctype,
        manufacturer=mfr,
        model=model,
        native_filename=native_filename,
        values=values,
        derived_metrics=audit["derived_metrics"],
        accepted_assumptions=audit["accepted_assumptions"],
        citation_coverage=audit["citation_coverage"],
        native_verified=bool(native_verify_report.get("native_verified")),
        native_cli_loaded=bool(native_verify_report.get("native_cli_loaded")),
        synth_meta=synth_meta,
    )
    provenance_record = {
        "schema_version": 1,
        "component_id": component_id,
        "component_type": ctype,
        "identity": audit["identity"],
        "sources": audit["sources"],
        "field_sources": audit["field_sources"],
        "cited_fields": audit["cited_fields"],
        "uncited_fields": audit["uncited_fields"],
        "citation_coverage": audit["citation_coverage"],
        "normalized_values": audit["normalized_values"],
        "unit_conversions": audit["unit_conversions"],
        "accepted_assumptions": audit["accepted_assumptions"],
        "derived_metrics": audit["derived_metrics"],
        "synthesis_metadata": synth_meta,
        "warnings": audit["warnings"],
        "native_validation": validation,
        "native_verification": native_verify_report,
        "created_at_utc": index_entry["updated_at_utc"],
    }
    diff = "".join(
        difflib.unified_diff([], native_text.splitlines(keepends=True), fromfile="<datasheet>", tofile=native_filename)
    )
    return {
        "ok": True,
        "component_id": component_id,
        "native_filename": native_filename,
        "native_text": native_text,
        "native_bytes": native_bytes,
        "utf8_bom": bom,
        "synthesis_metadata": synth_meta,
        "native_validation": validation,
        "native_verification": native_verify_report,
        "index_entry": index_entry,
        "provenance_record": provenance_record,
        "bess_spec": bess_spec,
        "diff": diff[:32000],
        "diff_truncated": len(diff) > 32000,
    }


def build_catalog_component(
    request: dict[str, Any],
    *,
    catalog_dir: Path | str | None = None,
    dry_run: bool = True,
    overwrite: bool = False,
    verify_native: bool = False,
    cli: Any | None = None,
) -> dict[str, Any]:
    """Audit, synthesize, validate, and optionally persist a component into the independent catalog."""
    audit = audit_datasheet(request)
    if audit["status"] != "ready":
        return {
            **audit,
            "dry_run": dry_run,
            "created": False,
            "artifacts": {},
        }

    cand = synthesize_audited_candidate(audit, verify_native=verify_native, cli=cli)
    if not cand["ok"]:
        out = {
            **audit,
            "status": "blocked",
            "dry_run": dry_run,
            "created": False,
            "errors": [*audit["errors"], cand["error"]],
            "artifacts": {},
        }
        if "native_validation" in cand:
            out["native_validation"] = cand["native_validation"]
        if "native_verification" in cand:
            out["native_verification"] = cand["native_verification"]
        return out

    result: dict[str, Any] = {
        **audit,
        "status": "preview" if dry_run else "created",
        "dry_run": dry_run,
        "created": False,
        "component_id": cand["component_id"],
        "native_filename": cand["native_filename"],
        "synthesis_metadata": cand["synthesis_metadata"],
        "native_validation": cand["native_validation"],
        "native_verification": cand["native_verification"],
        "index_entry": cand["index_entry"],
        "bess_spec": cand["bess_spec"],
        "diff": cand["diff"],
        "diff_truncated": cand["diff_truncated"],
        "artifacts": {},
    }
    if dry_run:
        return result

    store = CatalogStore(catalog_dir)
    artifacts = store.save_component(
        component_id=cand["component_id"],
        component_type=audit["component_type"],
        native_filename=cand["native_filename"],
        native_bytes=cand["native_bytes"],
        index_entry=cand["index_entry"],
        provenance_record=cand["provenance_record"],
        bess_spec=cand["bess_spec"],
        overwrite=overwrite,
    )
    result["created"] = True
    result["artifacts"] = artifacts
    return result


def build_catalog_batch(
    requests: list[dict[str, Any]],
    *,
    catalog_dir: Path | str | None = None,
    dry_run: bool = True,
    overwrite: bool = False,
    verify_native: bool = False,
    cli: Any | None = None,
) -> dict[str, Any]:
    """Process multiple power bins / series models with full batch preflight before committing."""
    if not isinstance(requests, list):
        raise ValueError("Batch requests must be a list of datasheet JSON objects")

    previews: list[dict[str, Any]] = []
    seen_ids: dict[str, int] = {}
    seen_files: dict[tuple[str, str], int] = {}

    for idx, req in enumerate(requests):
        if not isinstance(req, dict):
            previews.append({
                "index": idx,
                "status": "blocked",
                "dry_run": dry_run,
                "created": False,
                "errors": [{"field": f"items[{idx}]", "code": "invalid_item", "message": "Batch item must be a JSON object"}],
                "artifacts": {},
            })
            continue
        try:
            prev = build_catalog_component(
                req,
                catalog_dir=catalog_dir,
                dry_run=True,
                overwrite=overwrite,
                verify_native=verify_native,
                cli=cli,
            )
        except (ValueError, OSError, RuntimeError) as exc:
            prev = {
                "status": "blocked",
                "dry_run": dry_run,
                "created": False,
                "errors": [{"field": f"items[{idx}]", "code": "preflight_error", "message": str(exc)}],
                "artifacts": {},
            }
        prev["index"] = idx
        if prev.get("status") == "preview":
            cid_cf = str(prev["component_id"]).casefold()
            ctype = str(prev["component_type"])
            fname_cf = str(prev["native_filename"]).casefold()
            dup_errs: list[dict[str, Any]] = []
            if cid_cf in seen_ids:
                dup_errs.append({
                    "field": "component_id",
                    "code": "duplicate_batch_id",
                    "message": f"Duplicate component_id {prev['component_id']!r} in batch (also at index {seen_ids[cid_cf]})",
                })
            else:
                seen_ids[cid_cf] = idx
            if (ctype, fname_cf) in seen_files:
                dup_errs.append({
                    "field": "native_filename",
                    "code": "duplicate_batch_filename",
                    "message": f"Duplicate native_filename {prev['native_filename']!r} in batch (also at index {seen_files[(ctype, fname_cf)]})",
                })
            else:
                seen_files[(ctype, fname_cf)] = idx
            if not dry_run and not dup_errs:
                try:
                    CatalogStore(catalog_dir).preflight_save(
                        component_id=prev["component_id"],
                        component_type=ctype,
                        native_filename=prev["native_filename"],
                        has_bess_spec=prev.get("bess_spec") is not None,
                        overwrite=overwrite,
                    )
                except (FileExistsError, ValueError, OSError) as exc:
                    dup_errs.append({"field": "catalog", "code": "catalog_preflight_failed", "message": str(exc)})
            if dup_errs:
                prev["status"] = "blocked"
                prev["errors"] = [*prev.get("errors", []), *dup_errs]
        previews.append(prev)

    if dry_run or any(it.get("status") != "preview" for it in previews):
        items = previews
    else:
        items = []
        for idx, req in enumerate(requests):
            try:
                res = build_catalog_component(
                    req,
                    catalog_dir=catalog_dir,
                    dry_run=False,
                    overwrite=overwrite,
                    verify_native=verify_native,
                    cli=cli,
                )
                res["index"] = idx
                items.append(res)
            except (FileExistsError, ValueError, OSError, RuntimeError) as exc:
                items.append({
                    "index": idx,
                    "status": "blocked",
                    "dry_run": False,
                    "created": False,
                    "component_id": previews[idx].get("component_id"),
                    "native_filename": previews[idx].get("native_filename"),
                    "errors": [{"field": "catalog", "code": "save_failed", "message": str(exc)}],
                    "artifacts": {},
                })

    counts: dict[str, int] = {}
    for item in items:
        st = str(item.get("status", "unknown"))
        counts[st] = counts.get(st, 0) + 1
    return {
        "total": len(items),
        "counts": counts,
        "committed_count": sum(1 for it in items if it.get("created")),
        "dry_run": dry_run,
        "items": items,
    }
