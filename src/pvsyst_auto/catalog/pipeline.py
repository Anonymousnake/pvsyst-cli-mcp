"""End-to-end datasheet audit, tiered questioning, synthesis, and catalog build orchestration."""
from __future__ import annotations

from datetime import datetime, timezone
import difflib
from pathlib import Path
import tempfile
from typing import Any

from pvsyst_auto.catalog.specs import (
    CATALOG_TYPES,
    FIELD_SPECS,
    compute_missing_and_confirmable,
    normalize_datasheet_fields,
)
from pvsyst_auto.catalog.store import (
    CATALOG_SUBDIRS,
    CatalogStore,
    make_component_id,
    make_native_filename,
)
from pvsyst_auto.catalog.validator import validate_datasheet_physics
from pvsyst_auto.components.single_diode import (
    synthesize_btr_from_datasheet,
    synthesize_ond_from_datasheet,
    synthesize_pan_from_datasheet,
)
from pvsyst_auto.components.store import ComponentStore


def _validate_identity_and_sources(request: dict[str, Any]) -> tuple[str, str, str, dict[str, dict[str, Any]], list[dict[str, Any]]]:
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
            if not isinstance(meta, dict) or not any(
                isinstance(meta.get(k), str) and meta[k].strip()
                for k in ("title", "document", "file", "url", "quote", "notes", "locator", "text")
            ):
                errors.append({
                    "field": f"sources.{sid}",
                    "code": "empty_source",
                    "message": f"Source {sid!r} must include a non-empty title, document, file, url, or quote",
                })
                continue
            clean_sources[sid.strip()] = dict(meta)

    field_sources = request.get("field_sources")
    if field_sources is not None:
        if not isinstance(field_sources, dict):
            errors.append({"field": "field_sources", "code": "invalid_field_sources", "message": "field_sources must be a dict"})
        else:
            for fk, ref in field_sources.items():
                sid = ref.get("source_id") if isinstance(ref, dict) else ref
                if not isinstance(sid, str) or sid.strip() not in clean_sources:
                    errors.append({
                        "field": f"field_sources.{fk}",
                        "code": "unknown_source_ref",
                        "message": f"Field {fk!r} cites unknown source {sid!r}",
                    })

    return ctype, str(mfr or ""), str(model or ""), clean_sources, errors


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


def audit_datasheet(request: dict[str, Any]) -> dict[str, Any]:
    """Audit extracted datasheet parameters with zero disk writes.

    Status outcomes:
    - ``blocked``: missing sources/identity, invalid units, missing Tier-1 fields, or Layer-1 physics errors.
    - ``needs_confirmation``: Tier-1 and physics pass, but Tier-3 fields need user value or explicit ``accepted_assumptions``.
    - ``ready``: all Tier-1 supplied, all Tier-3 supplied or explicitly confirmed, and all physics checks pass.
    """
    ctype, mfr, model, clean_sources, id_errors = _validate_identity_and_sources(request)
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

    if all_errors or missing_questions:
        status = "blocked"
    elif confirmable_gaps:
        status = "needs_confirmation"
    else:
        status = "ready"

    return {
        "status": status,
        "component_type": ctype,
        "identity": {"manufacturer": mfr, "model": model},
        "sources": clean_sources,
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
    ctype: str,
    *,
    manufacturer: str,
    model: str,
    values: dict[str, Any],
    source_note: str,
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    if ctype == "PAN":
        text, meta = synthesize_pan_from_datasheet(
            manufacturer=manufacturer,
            model=model,
            pnom_w=values["pnom_w"],
            isc_a=values["isc_a"],
            voc_v=values["voc_v"],
            imp_a=values["imp_a"],
            vmp_v=values["vmp_v"],
            width_m=values["width_m"],
            height_m=values["height_m"],
            depth_m=values["depth_m"],
            weight_kg=values["weight_kg"],
            n_cells_s=values["n_cells_s"],
            n_cells_p=values["n_cells_p"],
            n_diode=values["n_diode"],
            technol=values["technol"],
            mu_isc_ma_per_c=values["mu_isc_ma_per_c"],
            mu_voc_mv_per_c=values["mu_voc_mv_per_c"],
            mu_pmp_pct_per_c=values["mu_pmp_pct_per_c"],
            bifaciality_factor=values.get("bifaciality_factor"),
            vmax_iec_v=values["vmax_iec_v"],
            vmax_ul_v=values["vmax_ul_v"],
            source_note=source_note,
        )
        return text, meta, None

    if ctype == "OND":
        text, meta = synthesize_ond_from_datasheet(
            manufacturer=manufacturer,
            model=model,
            pnom_ac_kw=values["pnom_ac_kw"],
            pmax_ac_kw=values["pmax_ac_kw"],
            vmpp_min_v=values["vmpp_min_v"],
            vmpp_max_v=values["vmpp_max_v"],
            vabs_max_v=values["vabs_max_v"],
            effic_max_pct=values["effic_max_pct"],
            effic_euro_pct=values["effic_euro_pct"],
            vout_ac_v=values["vout_ac_v"],
            phases=values["phases"],
            nb_mppt=values["nb_mppt"],
            nb_inputs=values["nb_inputs"],
            idc_max_a=values["idc_max_a"],
            p_seuil_w=values["p_seuil_w"],
            night_loss_w=values["night_loss_w"],
            width_m=values["width_m"],
            height_m=values["height_m"],
            depth_m=values["depth_m"],
            weight_kg=values["weight_kg"],
            three_voltage_voltages=values.get("three_voltage_voltages"),
            three_voltage_effic_max=values.get("three_voltage_effic_max"),
            three_voltage_effic_euro=values.get("three_voltage_effic_euro"),
            three_voltage_curves=values.get("three_voltage_curves"),
            source_note=source_note,
        )
        return text, meta, None

    # Dual-layer BESS: PVsyst .BTR + system-level BESS Spec JSON
    energy_kwh = values["rated_energy_kwh"]
    vnom = values["nominal_voltage_v"]
    power_kw = values["rated_power_kw"]
    derived_i_max = round((power_kw * 1000.0) / vnom, 2)
    i_ch = values.get("max_charge_current_a", derived_i_max)
    i_dis = values.get("max_discharge_current_a", derived_i_max)
    text, meta = synthesize_btr_from_datasheet(
        manufacturer=manufacturer,
        model=model,
        chemistry=values["chemistry"],
        capacity_ah=values.get("capacity_ah"),
        energy_kwh=energy_kwh,
        nominal_voltage_v=vnom,
        n_cells_s=values["n_cells_s"],
        n_cells_p=values["n_cells_p"],
        internal_resistance_mohm=values["internal_resistance_mohm"],
        coulombic_efficiency=values["coulombic_efficiency"],
        max_charge_current_a=i_ch,
        max_discharge_current_a=i_dis,
        cycle_life_80dod=values["cycle_life_80dod"],
        soh_eol=values["soh_eol"],
        lifetime_years_20c=values["lifetime_years_20c"],
        width_m=values["width_m"],
        height_m=values["height_m"],
        depth_m=values["depth_m"],
        weight_kg=values["weight_kg"],
        source_note=source_note,
    )
    bess_spec = {
        "schema_version": 1,
        "manufacturer": manufacturer,
        "model": model,
        "coupling_type": values["coupling_type"],
        "chemistry": values["chemistry"],
        "rated_energy_kwh": energy_kwh,
        "usable_energy_kwh": values.get("usable_energy_kwh", round(energy_kwh * (values["dod_max_pct"] / 100.0), 3)),
        "rated_power_kw": power_kw,
        "c_rate": round(power_kw / energy_kwh, 3),
        "duration_hours": round(energy_kwh / power_kw, 2),
        "nominal_voltage_v": vnom,
        "ac_voltage_v": values.get("ac_voltage_v"),
        "round_trip_efficiency_pct": values["round_trip_efficiency_pct"],
        "pcs_efficiency_pct": values.get("pcs_efficiency_pct"),
        "dod_max_pct": values["dod_max_pct"],
        "aux_power_kw": values["aux_power_kw"],
        "cycle_life_80dod": values["cycle_life_80dod"],
        "soh_eol": values["soh_eol"],
        "lifetime_years_20c": values["lifetime_years_20c"],
        "dimensions_m": {
            "width": values["width_m"],
            "height": values["height_m"],
            "depth": values["depth_m"],
            "weight_kg": values["weight_kg"],
        },
    }
    return text, meta, bess_spec


def _inspect_native_bytes(ctype: str, data: bytes) -> dict[str, Any]:
    native_kind = "BTR" if ctype == "BESS" else ctype
    with tempfile.TemporaryDirectory(prefix="pvsyst_catalog_inspect_") as td:
        tmp_store = ComponentStore(Path(td))
        report = tmp_store._inspect(native_kind, data)
    return {
        "structural_errors": list(report.get("structural_errors", [])),
        "warnings": list(report.get("warnings", [])),
        "known_value_errors": list(report.get("known_value_errors", [])),
        "complete": bool(report.get("complete", False)),
    }


def _run_native_cli_verification(ctype: str, native_filename: str, data: bytes, cli: Any | None) -> dict[str, Any]:
    """Verify native PVsystCLI availability and component loadability in an isolated temp workspace."""
    if cli is None:
        return {"verified": False, "error": "verify_native=True requires a configured PVsystCLI instance"}
    native_kind = "BTR" if ctype == "BESS" else ctype
    subdir, _ = CATALOG_SUBDIRS[ctype]
    try:
        version = cli.version()
    except Exception as exc:
        return {"verified": False, "error": f"PVsystCLI version probe failed: {exc}"}
    with tempfile.TemporaryDirectory(prefix="pvsyst_catalog_native_") as td:
        ws = Path(td)
        target_dir = ws / "ComposPV" / subdir
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / native_filename).write_bytes(data)
        tmp_store = ComponentStore(ws)
        validation = tmp_store.validate(native_kind, native_filename)
        if validation.get("structural_errors") or validation.get("known_value_errors"):
            return {"verified": False, "cli_version": version, "error": f"Native store validation failed: {validation}"}
    return {"verified": True, "cli_version": version, "method": "cli_version_and_isolated_store_validation"}


def _build_index_entry(
    ctype: str,
    *,
    manufacturer: str,
    model: str,
    native_filename: str,
    values: dict[str, Any],
    derived_metrics: dict[str, Any],
    accepted_assumptions: dict[str, dict[str, Any]],
    native_verified: bool,
) -> dict[str, Any]:
    summary_specs: dict[str, Any] = {}
    if ctype == "PAN":
        for k in ("pnom_w", "voc_v", "isc_a", "vmp_v", "imp_a", "width_m", "height_m", "n_cells_s", "n_cells_p",
                  "vmax_iec_v", "bifaciality_factor", "technol"):
            if k in values:
                summary_specs[k] = values[k]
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
                  "ac_voltage_v", "round_trip_efficiency_pct", "dod_max_pct", "aux_power_kw", "cycle_life_80dod",
                  "soh_eol", "lifetime_years_20c"):
            if k in values:
                summary_specs[k] = values[k]
        for k in ("c_rate", "duration_hours", "usable_energy_kwh"):
            if k in derived_metrics:
                summary_specs[k] = derived_metrics[k]

    return {
        "component_type": ctype,
        "manufacturer": manufacturer,
        "model": model,
        "native_filename": native_filename,
        "trust_tier": "datasheet_verified_with_assumptions" if accepted_assumptions else "datasheet_verified",
        "native_verified": native_verified,
        "assumption_fields": sorted(accepted_assumptions),
        "specs": summary_specs,
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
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

    ctype = audit["component_type"]
    mfr = audit["identity"]["manufacturer"]
    model = audit["identity"]["model"]
    values = audit["effective_values"]
    source_ids = sorted(audit["sources"])
    source_note = ("Catalog datasheet synthesis; cited " + ", ".join(source_ids))[:1000]

    component_id = str(request.get("component_id") or "").strip() or make_component_id(ctype, mfr, model)
    requested_filename = str(request.get("native_filename") or "").strip() or f"{mfr}_{model}"
    native_filename = make_native_filename(ctype, requested_filename)

    native_text, synth_meta, bess_spec = _synthesize_native_text(
        ctype, manufacturer=mfr, model=model, values=values, source_note=source_note,
    )
    bom = not native_text.isascii()
    native_bytes = (b"\xef\xbb\xbf" if bom else b"") + native_text.encode("utf-8")
    validation = _inspect_native_bytes(ctype, native_bytes)
    if validation["structural_errors"] or validation["known_value_errors"]:
        return {
            **audit,
            "status": "blocked",
            "dry_run": dry_run,
            "created": False,
            "errors": [
                *audit["errors"],
                {"field": "native_file", "code": "native_validation_failed", "message": "Synthesized PVsyst file failed structural validation"},
            ],
            "native_validation": validation,
            "artifacts": {},
        }

    native_verify_report: dict[str, Any] = {"verified": False, "skipped": True}
    if verify_native:
        native_verify_report = _run_native_cli_verification(ctype, native_filename, native_bytes, cli)
        if not native_verify_report.get("verified"):
            return {
                **audit,
                "status": "blocked",
                "dry_run": dry_run,
                "created": False,
                "errors": [
                    *audit["errors"],
                    {"field": "verify_native", "code": "native_cli_verification_failed", "message": native_verify_report.get("error", "Native verification failed")},
                ],
                "native_verification": native_verify_report,
                "artifacts": {},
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
        native_verified=bool(native_verify_report.get("verified")),
    )
    provenance_record = {
        "schema_version": 1,
        "component_id": component_id,
        "component_type": ctype,
        "identity": audit["identity"],
        "sources": audit["sources"],
        "field_sources": request.get("field_sources") or {},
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
    result: dict[str, Any] = {
        **audit,
        "status": "preview" if dry_run else "created",
        "dry_run": dry_run,
        "created": False,
        "component_id": component_id,
        "native_filename": native_filename,
        "synthesis_metadata": synth_meta,
        "native_validation": validation,
        "native_verification": native_verify_report,
        "index_entry": index_entry,
        "bess_spec": bess_spec,
        "diff": diff[:32000],
        "diff_truncated": len(diff) > 32000,
        "artifacts": {},
    }
    if dry_run:
        return result

    store = CatalogStore(catalog_dir)
    artifacts = store.save_component(
        component_id=component_id,
        component_type=ctype,
        native_filename=native_filename,
        native_bytes=native_bytes,
        index_entry=index_entry,
        provenance_record=provenance_record,
        bess_spec=bess_spec,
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
    """Process multiple power bins / series models from one manufacturer datasheet."""
    items = [
        build_catalog_component(
            req,
            catalog_dir=catalog_dir,
            dry_run=dry_run,
            overwrite=overwrite,
            verify_native=verify_native,
            cli=cli,
        )
        for req in requests
    ]
    counts: dict[str, int] = {}
    for item in items:
        st = str(item.get("status", "unknown"))
        counts[st] = counts.get(st, 0) + 1
    return {
        "total": len(items),
        "counts": counts,
        "dry_run": dry_run,
        "items": items,
    }
