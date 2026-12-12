"""End-to-end delivery wiring for v0.30.0–v0.40.0 Rust pre-construction & O&M engines (v0.40.0).

Connects GA clash audit, DEM hydrology, ASCE 7-22 wind/geotech pile audit, MV load-flow &
IEC 60909 short-circuit, full-stack Pareto optimization, IEC 60076-7 transformer thermal
ageing, and IEC 61724-1 SCADA diagnostics directly into Bankable Excel workbooks (via Rust
OpenXML streaming ``inject_fast_sheets_into_xlsx``) and AC1015 DXF general arrangement drawings.
"""
from __future__ import annotations

import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from pvsyst_auto.workflows._excel_fast import save_workbook_with_fast_sheets


def _literal_cell(val: Any) -> Any:
    """Force audit text cells to literal OOXML inline strings so leading '=' never emits a formula."""
    if val is None or val == "":
        return ""
    if isinstance(val, bool):
        return (4, 1.0 if val else 0.0, "", 0)
    if isinstance(val, (int, float)):
        try:
            fv = float(val)
        except OverflowError:
            return (2, 0.0, str(val), 0)
        return (1, fv, "", 0) if math.isfinite(fv) else ""
    return (2, 0.0, str(val), 0)


def _literal_num(val: Any) -> Any:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return ""
    try:
        fv = float(val)
    except OverflowError:
        return ""
    return (1, fv, "", 0) if math.isfinite(fv) else ""


def _sanitize_audit_rows(rows: list[list[Any]], *, numeric_cols: set[int] | None = None) -> list[list[Any]]:
    out: list[list[Any]] = []
    for r_i, row in enumerate(rows):
        if r_i == 0:
            out.append([_literal_cell(str(v)) for v in row])
        else:
            out.append([
                _literal_num(v) if (numeric_cols and c_i in numeric_cols) else _literal_cell(v)
                for c_i, v in enumerate(row)
            ])
    return out


def build_preconstruction_excel_sheets(
    *,
    mv_powerflow: dict[str, Any] | None = None,
    hydrology: dict[str, Any] | None = None,
    clash_audit: dict[str, Any] | None = None,
    geotech_wind: dict[str, Any] | None = None,
    pareto_opt: dict[str, Any] | None = None,
    tx_thermal: dict[str, Any] | None = None,
    scada_diag: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build Rust-streamable OpenXML worksheet payloads from v0.35–v0.40 audit outputs."""
    sheets: list[dict[str, Any]] = []

    if isinstance(mv_powerflow, dict):
        en = mv_powerflow.get("energy") or mv_powerflow
        vt = mv_powerflow.get("voltage_thermal") or mv_powerflow
        rq = mv_powerflow.get("reactive_svg_sizing") or mv_powerflow
        sc = mv_powerflow.get("iec60909_short_circuit") or mv_powerflow
        svg_ind = rq.get("required_svg_inductive_mvar", mv_powerflow.get("poi_svg_inductive_mvar", 0.0))
        svg_cap = rq.get("required_svg_capacitive_mvar", mv_powerflow.get("poi_svg_capacitive_mvar", 0.0))
        rows: list[list[Any]] = [
            ["Metric", "Value", "Unit / Notes"],
            ["Backend", mv_powerflow.get("backend", ""), "Rust rayon BFS + IEC 60909"],
            ["Annual MV Cable Loss", en.get("annual_mv_loss_mwh", 0.0), "MWh"],
            ["Annual MV Loss Ratio", en.get("annual_mv_loss_pct", 0.0), "%"],
            ["Max Bus Voltage", vt.get("max_bus_v_pu", 0.0), "pu"],
            ["Min Bus Voltage", vt.get("min_bus_v_pu", 0.0), "pu"],
            ["POI SVG Inductive / Capacitive", f"{svg_ind} / {svg_cap}", "MVAr"],
            ["Recommended SVG Rating", rq.get("recommended_svg_rating_mvar", 0.0), "MVAr"],
            ["Max 3-Phase Ik3''", sc.get("max_ik3_ka", mv_powerflow.get("max_bus_ik3_ka", 0.0)), "kA"],
            ["Recommended Switchgear Icu", sc.get("recommended_switchgear_icu_ka", 0.0), "kA"],
        ]
        sheets.append({"name": "MV_PowerFlow_SC", "rows": rows})

    if any(isinstance(x, dict) for x in (hydrology, clash_audit, geotech_wind)):
        rows = [["Domain", "Metric", "Value"]]
        if isinstance(clash_audit, dict):
            tot_cl = clash_audit.get("total_clashes", clash_audit.get("clash_count", 0))
            comp_ok = clash_audit.get("compliance_pass", clash_audit.get("passed", False))
            rows.extend([
                ["GA Clash Audit", "Total Clashes", tot_cl],
                ["GA Clash Audit", "Compliance Pass", str(comp_ok)],
            ])
        if isinstance(hydrology, dict):
            poly_cnt = hydrology.get("drainage_polyline_count", len(hydrology.get("drainage_polylines") or hydrology.get("drainage_gullies") or []))
            hi_cnt = hydrology.get("high_risk_asset_count", hydrology.get("high_risk_count", 0))
            rows.extend([
                ["DEM Hydrology", "SCS-CN Storm Runoff", f"{hydrology.get('scs_cn_runoff_mm', 0.0)} mm ({hydrology.get('total_storm_runoff_m3', 0.0)} m3)"],
                ["DEM Hydrology", "Drainage Polylines / Length", f"{poly_cnt} ({hydrology.get('total_drainage_length_m', 0.0)} m)"],
                ["DEM Hydrology", "High-Risk Assets", hi_cnt],
            ])
        if isinstance(geotech_wind, dict):
            zc = geotech_wind.get("zone_counts") or {}
            bend_ver = bool(geotech_wind.get("bending_capacity_verified", False))
            bend_lbl = str(geotech_wind.get("bending_overstressed_count", 0)) if bend_ver else "Unverified"
            sec_feas = "Yes" if geotech_wind.get("foundation_section_feasible", False) else ("No (Unverified)" if not bend_ver else "No (Overstressed)")
            rows.extend([
                ["ASCE 7-22 Geotech", "Design Wind Speed", f"{geotech_wind.get('v_design_ms', 0.0)} m/s ({geotech_wind.get('exposure_category', 'C')})"],
                ["ASCE 7-22 Geotech", "Soil Class", geotech_wind.get("soil_class", "")],
                ["ASCE 7-22 Geotech", "Zones (Int/Per/Cor)", f"{zc.get('interior', 0)} / {zc.get('perimeter', 0)} / {zc.get('corner', 0)}"],
                ["ASCE 7-22 Geotech", "Max Pile Uplift / Comp", f"{geotech_wind.get('max_pile_uplift_kn', 0.0)} / {geotech_wind.get('max_pile_compression_kn', 0.0)} kN"],
                ["ASCE 7-22 Geotech", "Max / Mean Embed Depth", f"{geotech_wind.get('max_embed_depth_m', 0.0)} / {geotech_wind.get('mean_embed_depth_m', 0.0)} m"],
                ["ASCE 7-22 Geotech", "Bending Overstressed / Aero Flags", f"{bend_lbl} / {geotech_wind.get('aeroelastic_unstable_count', 0)}"],
                ["ASCE 7-22 Geotech", "Section Feasible", sec_feas],
                ["ASCE 7-22 Geotech", "Total Foundation Steel", f"{geotech_wind.get('total_foundation_steel_tonnes', 0.0)} t ({geotech_wind.get('total_piles', 0)} piles)"],
            ])
        sheets.append({"name": "Civil_Hydro_Geotech", "rows": rows})

    if isinstance(pareto_opt, dict) and pareto_opt.get("status") != "suppressed_by_verification_gate" and pareto_opt.get("pareto_front"):
        rows = [["RankIdx", "Architecture", "GCR", "DC/AC", "BESS_kWh", "Y1_MWh", "LCOE", "IRR_pct", "NPV"]]
        for c in pareto_opt["pareto_front"]:
            if not isinstance(c, dict):
                continue
            rows.append([
                c.get("candidate_index"), c.get("architecture"), c.get("gcr"), c.get("dc_ac_ratio"),
                c.get("bess_kwh"), c.get("y1_export_mwh"), c.get("lcoe"), c.get("irr_pct"), c.get("npv"),
            ])
        if len(rows) > 1:
            sheets.append({"name": "Pareto_Front", "rows": rows})

    if isinstance(tx_thermal, dict) or isinstance(scada_diag, dict):
        rows = [["Domain", "Metric", "Value"]]
        if isinstance(tx_thermal, dict):
            rows.extend([
                ["IEC 60076-7 TX", "Peak Top-Oil / Hot-Spot", f"{tx_thermal.get('peak_top_oil_c', 0.0)} / {tx_thermal.get('peak_hotspot_c', 0.0)} C"],
                ["IEC 60076-7 TX", "Annual Ageing / Est Life", f"{tx_thermal.get('annual_ageing_days', 0.0)} d/yr / {tx_thermal.get('estimated_thermal_life_years', 0.0)} yr"],
                ["IEC 60076-7 TX", "Overload Headroom", f"{tx_thermal.get('overload_headroom_pu', 0.0)} pu (compliant={tx_thermal.get('thermal_compliance')})"],
            ])
        if isinstance(scada_diag, dict):
            rows.extend([
                ["IEC 61724-1 SCADA", "Site Yield / Temp-Corr PR", f"{scada_diag.get('site_yield_mwh', 0.0)} MWh / {scada_diag.get('site_temp_corrected_pr_pct', 0.0)}%"],
                ["IEC 61724-1 SCADA", "Availability / Completeness", f"{scada_diag.get('site_availability_pct', 0.0)}% / {scada_diag.get('site_data_completeness_pct', 0.0)}%"],
                ["IEC 61724-1 SCADA", "Fault Summary", str(scada_diag.get("fault_summary", {}))],
            ])
        sheets.append({"name": "SCADA_TX_Audit", "rows": rows})

    return sheets


def _merge_domain_sheet_rows(ws: Any, new_rows: list[list[Any]]) -> list[list[Any]]:
    """Preserve existing domain sections in a shared audit sheet when updating a subset of domains."""
    if not new_rows:
        return new_rows
    header = new_rows[0]
    if not header or header[0] != "Domain":
        return new_rows
    updated_domains = {str(r[0]) for r in new_rows[1:] if r}
    preserved: list[list[Any]] = []
    for row_idx, row in enumerate(ws.iter_rows(values_only=True)):
        if row_idx == 0:
            continue
        vals = list(row)
        if not any(v is not None for v in vals):
            continue
        if str(vals[0]) not in updated_domains:
            preserved.append(vals[: len(header)])
    return [header, *preserved, *new_rows[1:]]


def _replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(4):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.03 * (attempt + 1))


def inject_preconstruction_sheets_into_xlsx(
    xlsx_path: Path,
    *,
    replace_shared_sheets: bool = False,
    strip_sheets: tuple[str, ...] = (),
    **audit_payloads: Any,
) -> dict[str, Any]:
    """Stream-inject pre-construction & O&M audit sheets atomically into an existing or new `.xlsx`."""
    import openpyxl

    sheets = build_preconstruction_excel_sheets(**audit_payloads)
    strip_set = set(strip_sheets)
    target = Path(xlsx_path)
    if not sheets and not (strip_set and target.is_file()):
        return {"injected_sheets": [], "sheet_count": 0, "backend": "none"}
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        wb = openpyxl.load_workbook(target)
    else:
        wb = openpyxl.Workbook()
        if wb.active is not None:
            wb.remove(wb.active)
    stripped: list[str] = []
    for sname in list(wb.sheetnames):
        if sname in strip_set:
            wb.remove(wb[sname])
            stripped.append(sname)
    if not sheets:
        if not stripped:
            wb.close()
            return {"injected_sheets": [], "sheet_count": 0, "backend": "none"}
        if not wb.sheetnames:
            ws_info = wb.create_sheet(title="Gate_Notice")
            ws_info.append(["Notice", "Suppressed by verification gate"])
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".xlsx.stage.tmp", delete=False) as tf:
            stage_path = Path(tf.name)
        try:
            wb.save(stage_path)
            wb.close()
            _replace_with_retry(stage_path, target)
        finally:
            stage_path.unlink(missing_ok=True)
        return {"injected_sheets": [], "stripped_sheets": stripped, "sheet_count": 0, "backend": "openpyxl_strip"}
    fast_map: dict[str, dict[str, Any]] = {}
    for s in sheets:
        name = s["name"]
        rows = s["rows"]
        if name in wb.sheetnames and not replace_shared_sheets and name in ("Civil_Hydro_Geotech", "SCADA_TX_Audit"):
            rows = _merge_domain_sheet_rows(wb[name], rows)
        if name not in wb.sheetnames:
            wb.create_sheet(title=name)
        num_cols = {0, 2, 3, 4, 5, 6, 7, 8} if name == "Pareto_Front" else None
        fast_map[name] = {"rows": _sanitize_audit_rows(rows, numeric_cols=num_cols), "freeze_row": 1}

    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".xlsx.stage.tmp", delete=False) as tf:
        stage_path = Path(tf.name)
    try:
        meta = save_workbook_with_fast_sheets(wb, stage_path, fast_map)
        wb.close()
        _replace_with_retry(stage_path, target)
    finally:
        stage_path.unlink(missing_ok=True)
    return {
        "injected_sheets": meta["injected_sheets"],
        "stripped_sheets": stripped,
        "sheet_count": len(meta["injected_sheets"]),
        "backend": meta["backend"],
    }


def replay_manifest(bindings, sources, payloads, overrides, *, review_required):
    """Record run-time facts separately from the exporter and any unbound attachments."""
    from hashlib import sha256
    from pvsyst_auto._accel import EXPECTED_RUST_CORE_VERSION
    from pvsyst_auto.results import fingerprint
    from pvsyst_auto.workflows._change_evidence import change_evidence

    files = {}
    for name, path in sources.items():
        content = overrides.get(name, payloads.get(name))
        files[name] = sha256(content).hexdigest() if content is not None else fingerprint(path)
    runs = []
    for binding in bindings:
        task = binding["task"]
        comparison = task.get("baseline_vs_revised") or {}
        assets = [{key: asset.get(key) for key in ("folder", "name", "library", "sha256")}
                  for asset in (task.get("input_assets") or {}).values()]
        for key, digest in (task.get("result_files") or {}).items():
            name = "Results/" + Path(task["artifacts"][key]).name
            if files.get(name) != digest:
                raise ValueError(f"{name} differs from the recorded simulation output")
        base_source = comparison.get("source") or {}
        base_metrics = (comparison.get("baseline") or {}).get("metrics") or {}
        if base_source.get("mode") == "simulated_in_isolated_project":
            key = "Results/" + Path(base_source["csv"]).name
            if files.get(key) != base_metrics.get("sha256"):
                raise ValueError(f"{key} differs from the bound baseline")
        definition = task.get("output_definition")
        if definition and files.get("Models/" + definition["name"]) != definition["sha256"]:
            raise ValueError("Output definition does not match the simulation")
        if base_source.get("sfi_sha256"):
            for key, digest in (("Models/" + base_source["sfi_name"], base_source["sfi_sha256"]),
                                ("Results/" + Path(base_source["pdf"]).name, base_source["pdf_sha256"])):
                if files.get(key) != digest:
                    raise ValueError(f"{key} differs from the bound baseline")
        for name, digest in (task.get("working_files") or {}).items():
            key = "Projects/" + name
            if key in files and files[key] != digest:
                raise ValueError(f"{key} differs from the bound project")
        runs.append({
            "label": binding["label"], "run_manifest_name": binding["run_manifest_name"],
            "project": binding["project"], "variant": binding["variant"], "status": task["status"],
            "cli_build": task.get("cli_version"), "year": task.get("year"),
            "source_files_sha256": task.get("source_files"), "working_files_sha256": task.get("working_files"),
            "inputs": assets, "unresolved_database_references": task.get("database_references", []),
            "requested_changes": task.get("requested_changes"), "recorded_changes": task.get("changes"),
            "economic_assumptions": task.get("economic_assumptions"),
            "native_output_checked": task.get("native_consumption_verified") is True,
            "field_evidence": change_evidence(task), "baseline_deltas": comparison.get("deltas"),
            "baseline_mode": base_source.get("mode"), "baseline_csv_sha256": base_metrics.get("sha256"),
            "baseline_metrics": base_metrics or None, "revised_metrics": task.get("metrics"),
            "baseline_variant": task.get("source_variant"), "output_definition": definition,
            "baseline_sfi": base_source.get("sfi_name"), "operation": task.get("operation"),
            "csv": Path(task["artifacts"]["csv"]).name,
            "baseline_csv": Path(base_source["csv"]).name if base_source.get("csv") else None,
            "incremental_economics": (comparison.get("economics_comparison") or {}).get("incremental"),
            "warnings": task.get("warnings") or [],
            "historical_input_binding_verified": base_source.get("historical_input_binding_verified"),
        })
    return {"schema": 2, "exporter_core_version": EXPECTED_RUST_CORE_VERSION, "review_required": review_required,
            "source_artifacts_sha256": files, "runs": runs}
