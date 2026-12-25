"""Zero-template utility ground sheds and single-axis tracker design workflow (mono or bifacial)."""
from __future__ import annotations

import math
from pathlib import Path

from pvsyst_auto.modeling._ground_geometry import flat_layout, pitch_and_rows, tracker_geometry
from pvsyst_auto.native.cli import (
    VAR_GROUPS,
    build_sfi,
    iter_result_csv,
    result_units,
    summarize_results,
)
from pvsyst_auto.project.bifacial import normalize_bifacial_spec
from pvsyst_auto.project.paths import project_entries, project_path, workspace_file, write_json
from pvsyst_auto.project.temperatures import design_limits, read_project_limits, verify_limits
from pvsyst_auto.project.template import synthesize_utility_project
from pvsyst_auto.results import IRRAD_UNIT_KIND, POWER_UNIT_KIND, fingerprint
from pvsyst_auto.scene.dome import DEFAULT_DOME_TILT_DEG
from pvsyst_auto.validation import is_finite_number
from pvsyst_auto.weather.preparation import inspect_met_calendar
from pvsyst_auto.project.synthesize import rebind_synthetic_meteo
from pvsyst_auto.workflows._design_evidence import bind_design_evidence
from pvsyst_auto.workflows._installed_scene import check_scene_count, fixed_scene_inventory, scene_limitation
from ._design_grid_limit import bound_limit, observe_limit, stage_limit, verify_saved_limit
from pvsyst_auto.workflows._simulation_weather import collect_simulation_weather_assets, native_cli_weather_inputs
from pvsyst_auto.workflows.simulation import (
    _record_exported_columns,
    record_workflow_failure,
    verify_and_read_simulation_results,
)
from pvsyst_auto.workflows.utility_validation import (
    BIFACIAL_EXTRA_VARS,
    DOME_ONLY_KEYS,
    GROUND_LAYOUT_KEYS,
    SUB_ORIENTATION_KEYS,
    TRACKER_ONLY_KEYS,
    UTILITY_SCOPES,
    _apportion_sub_orientations,
    _ond_pnom_kw,
    _pan_is_bifacial,
    _pan_physical_fields,
    plan_utility_capacity,
    resolve_utility_field_type,
    validate_utility_spec,
)

def _build_utility_kwargs(spec: dict, *, pan_name: str, ond_name: str, site_name: str, met_name: str,
                          plan: dict, pnom_ac: float, allow_missing_met: bool = False,
                          allow_missing_site: bool = False, horizon: dict | None = None,
                          workspace: Path | None = None, dry_run: bool = False,
                          gis_warnings: list[str] | None = None) -> dict:
    scope = spec["scope"]
    layout = flat_layout(spec.get("ground_layout"))
    gis_lat_override: float | None = None
    if layout.get("gis_name") is not None:
        if any(layout.get(k) is not None for k in ("site_polygon", "dxf_name", "pvc_name")):
            raise ValueError("ground_layout.gis_name is mutually exclusive with site_polygon, dxf_name, and pvc_name")
        from pvsyst_auto.scene.gis_import import parse_gis_site
        parsed_gis = parse_gis_site(
            workspace, layout["gis_name"],
            exclusion_keywords=layout.get("gis_exclusion_keywords"),
            auto_dem=bool(layout.get("auto_dem", False)),
            dem_grid_dim=int(layout.get("dem_grid_dim", 9)),
            offline=bool(layout.get("offline_dem", False)) or bool(dry_run),
        )
        if gis_warnings is not None:
            gis_warnings.extend(parsed_gis.get("warnings") or ())
        layout["site_polygon"] = parsed_gis["site_polygon"]
        if parsed_gis["exclusion_zones"]:
            layout["exclusion_zones"] = [*parsed_gis["exclusion_zones"], *list(layout.get("exclusion_zones") or [])]
        if layout.get("terrain") is None and len(parsed_gis.get("terrain_points") or ()) >= 3:
            layout["terrain"] = {
                "name": f"GIS_{Path(layout['gis_name']).stem}"[:40],
                "points": parsed_gis["terrain_points"],
                "drape_tables": True, "follow_slope": True,
            }
        gis_lat_override = parsed_gis["centroid_lat"]
    field_type, include_3d = resolve_utility_field_type(scope, layout)
    losses = dict(spec.get("losses") or {})

    pitch_m, module_rows = pitch_and_rows(scope, layout)
    shed_count = int(layout.get("shed_count", 10))
    module_columns = int(layout.get("module_columns", 25))
    raw_sub_orients = layout.get("sub_orientations")
    if (include_3d and not raw_sub_orients and layout.get("site_polygon") is None
            and layout.get("pvc_name") is None and layout.get("dxf_name") is None):
        face_mult = 2 if scope == "ground_dome" else 1
        scene_modules = face_mult * shed_count * module_rows * module_columns
        electrical_modules = int(plan["module_count"])
        reconciled_slots = plan.get("reconciled_available_slots")
        as_built = spec.get("purpose") == "as_built"
        spare_slots = (type(reconciled_slots) is int and reconciled_slots == scene_modules
                       and scene_modules >= electrical_modules)
        if as_built or not spare_slots:
            check_scene_count("3D", scene_modules, electrical_modules, as_built=as_built)
    orient_str = "moLandscape" if layout.get("module_orientation") == "landscape" else "moPortrait"
    tracker = tracker_geometry(layout, spec.get("azimuth"))

    bif_raw = spec.get("bifacial")
    bif_cfg = None
    if bif_raw is not None:
        normalized_bif = normalize_bifacial_spec(bif_raw, field_type=field_type)
        if normalized_bif.get("enabled"):
            if include_3d and "n_sheds_user" not in bif_raw:
                normalized_bif["n_sheds_user"] = shed_count
            bif_cfg = normalized_bif

    n_inv = int(plan["inverter_count"])
    mppt_per_inv = int(plan["mppt_per_inverter"])
    n_mppt_total = n_inv * mppt_per_inv
    pnom_per_mppt = pnom_ac / mppt_per_inv

    if raw_sub_orients and plan.get("explicit_subarrays"):
        resolved_sub_orients = [
            {
                "tilt_deg": float(item["tilt"]), "azimuth_deg": float(item["azimuth"]),
                "n_mod_serie": int(plan["series_modules"]), "n_inverter": 1, "n_inv_mppt": 1, "n_string_ch": 1,
                **({"label": item["label"]} if item.get("label") is not None else {}),
                **{k: item[k] for k in ("pitch_m", "collector_width_m", "shed_count", "module_rows", "module_columns",
                                        "inactive_band_width_1_m", "inactive_band_width_2_m", "electrical_effect",
                                        "shading_factor", "cell_width_m", "base_slope_deg") if item.get(k) is not None},
            }
            for item in raw_sub_orients
        ]
    else:
        resolved_sub_orients = _apportion_sub_orientations(raw_sub_orients, plan) if raw_sub_orients else None
    if spec.get("tilt") is not None:
        default_tilt = float(spec["tilt"])
    elif resolved_sub_orients:
        default_tilt = resolved_sub_orients[0]["tilt_deg"]
    else:
        default_tilt = DEFAULT_DOME_TILT_DEG if scope == "ground_dome" else 20.0
    default_azim = (
        float(spec["azimuth"]) if spec.get("azimuth") is not None
        else (resolved_sub_orients[0]["azimuth_deg"] if resolved_sub_orients else 0.0)
    )

    kwargs = {
        "project_comment": Path(spec["new_project"]).stem,
        "limits": design_limits(plan["design"]) if "design" in plan else None,
        "variant_comment": f"{scope} ({'3D' if include_3d else 'unlimited'})",
        "site_name": site_name,
        "met_name": met_name,
        "allow_missing_met": allow_missing_met,
        "allow_missing_site": allow_missing_site,
        "field_type": field_type,
        "pan_name": pan_name,
        "ond_name": ond_name,
        "n_mod_serie": int(plan["series_modules"]),
        "n_string_ch": int(plan["string_count"]),
        "n_inverter": n_inv,
        "n_inv_mppt": n_mppt_total,
        "independent_mppt": True,
        "pnom_ac_in_mppt": pnom_per_mppt,
        "tilt_deg": default_tilt if scope in ("ground_sheds", "ground_dome") else 0.0,
        "azimuth_deg": default_azim if scope in ("ground_sheds", "ground_dome") else 0.0,
        "sub_orientations": resolved_sub_orients,
        "subarray_allocations": plan.get("subarray_allocations"),
        "top_spacing_m": float(layout.get("top_spacing_m", 0.2)),
        "dome_wiring": str(layout.get("dome_wiring", "auto")),
        **tracker,
        "pitch_m": pitch_m,
        "collector_width_m": (float(layout["collector_width_m"])
                              if layout.get("collector_width_m") is not None else None),
        "shed_count": shed_count,
        "inactive_band_width_1_m": (float(layout["inactive_band_width_1_m"])
                                    if layout.get("inactive_band_width_1_m") is not None else None),
        "inactive_band_width_2_m": (float(layout["inactive_band_width_2_m"])
                                    if layout.get("inactive_band_width_2_m") is not None else None),
        "electrical_effect": layout.get("electrical_effect"),
        "shading_factor": (float(layout["shading_factor"])
                           if layout.get("shading_factor") is not None else None),
        "cell_width_m": (float(layout["cell_width_m"])
                         if layout.get("cell_width_m") is not None else None),
        "module_rows": module_rows,
        "module_columns": module_columns,
        "module_orient": orient_str,
        "spacing_x_m": float(layout.get("spacing_x_m", 0.02)),
        "spacing_y_m": float(layout.get("spacing_y_m", 0.02)),
        "bifacial": bif_cfg,
        "include_3d_scene": include_3d,
        "site_polygon": layout.get("site_polygon"),
        "exclusion_zones": layout.get("exclusion_zones"),
        "setback_m": float(layout.get("setback_m", 0.0)),
        "ground_clearance_m": float(layout.get("ground_clearance_m", 1.5 if scope == "ground_tracker" else 0.5)),
        "max_table_columns": layout.get("max_table_columns"),
        "obstacles": layout.get("obstacles"),
        "base_slope_deg": float(layout.get("base_slope_deg", 0.0)),
        "terrain": (
            {**layout["terrain"], "offline": True}
            if (dry_run and isinstance(layout.get("terrain"), dict) and layout["terrain"].get("auto_dem"))
            else layout.get("terrain")
        ),
        "pvc_name": layout.get("pvc_name"),
        "pvc_subset": layout.get("pvc_subset"),
        "pvc_orientation_tolerance_deg": layout.get("pvc_orientation_tolerance_deg"),
        "pvc_coordinate_system": layout.get("pvc_coordinate_system"),
        "site_latitude": (float(w_lat) if isinstance((w_lat := (spec.get("weather") or {}).get("latitude")), (int, float))
                          and not isinstance(w_lat, bool) and math.isfinite(w_lat) else gis_lat_override),
        "dxf_name": layout.get("dxf_name"),
        "dxf_layers": layout.get("dxf_layers"),
        "dxf_unit_scale": layout.get("dxf_unit_scale"),
        "electrical_shading": layout.get("electrical_shading"),
        "tilt_explicit": spec.get("tilt") is not None,
        "azimuth_explicit": ((spec.get("azimuth") is not None or layout.get("axis_azimuth_deg") is not None)
                             if scope == "ground_tracker" else (spec.get("azimuth") is not None)),
        "u_factor": float(losses.get("UFactor", 29.0)),
        "lid_loss": float(losses.get("LIDLoss", 0.0)),
        "pmism_mpp": float(losses["PMismMPP"]) if "PMismMPP" in losses else None,
        "module_quality_loss": float(losses["ModuleQualityLoss"]) if "ModuleQualityLoss" in losses else None,
        "ageing": losses.get("ageing"),
        "p50_p90": spec.get("p50_p90"),
        "with_bom": True,
    }
    raw_hz = spec.get("horizon")
    kwargs["horizon"] = horizon if horizon is not None else (
        raw_hz if isinstance(raw_hz, dict) and raw_hz.get("mode") in ("points", "profile") else None
    )
    return kwargs


def _extract_bifacial_metrics(csv_path: Path, units: dict) -> dict:
    """Compute annual bifacial irradiance and loss summaries from hourly or sub-hourly SFI CSV."""
    if not units.get("GlobBak"):
        raise ValueError("Bifacial simulation output lacks GlobBak column/unit")
    for name, kinds in (("GlobBak", IRRAD_UNIT_KIND), ("GlobGnd", IRRAD_UNIT_KIND), ("MismBak", POWER_UNIT_KIND)):
        if name in units and units[name] not in kinds:
            raise ValueError(f"Unsupported {name} unit: {units[name]!r}")
    present = tuple(c for c in ("GlobBak", "GlobGnd", "DiffGnd", "BeamBak", "DifSBak", "MismBak", "PRBifi")
                    if c in units)
    res = summarize_results(csv_path, present)
    if res["rows"] >= 2 and res["step_minutes"] is None:
        raise ValueError("Bifacial simulation output does not have a regular timestamp cadence")
    step_hours = (res["step_minutes"] or 60.0) / 60.0
    summ = res["summary"]
    bak_scale, bak_is_power = IRRAD_UNIT_KIND[units["GlobBak"]]
    out = {
        "rear_irradiation_kwh_m2": summ["GlobBak"]["sum"] * bak_scale * (step_hours if bak_is_power else 1.0),
    }
    if "GlobGnd" in summ:
        gnd_scale, gnd_is_power = IRRAD_UNIT_KIND[units["GlobGnd"]]
        out["ground_irradiation_kwh_m2"] = summ["GlobGnd"]["sum"] * gnd_scale * (step_hours if gnd_is_power else 1.0)
    if "MismBak" in summ:
        p_scale, p_is_power = POWER_UNIT_KIND[units["MismBak"]]
        out["rear_mismatch_loss_kwh"] = summ["MismBak"]["sum"] * p_scale * (step_hours if p_is_power else 1.0)
    if "PRBifi" in summ and summ["PRBifi"]["mean"] is not None:
        out["mean_pr_bifi"] = summ["PRBifi"]["mean"]
    return out


def _extract_electrical_shading_metrics(csv_path: Path, units: dict) -> dict:
    """Compute annual electrical shading loss summary (ShdElec) from hourly or sub-hourly SFI CSV."""
    shd_unit = units.get("ShdElec")
    if not shd_unit:
        raise ValueError("Partition shading output lacks ShdElec column/unit")
    p_info = POWER_UNIT_KIND.get(shd_unit)
    if p_info is None:
        raise ValueError(f"Unsupported ShdElec unit: {shd_unit!r}")
    res = summarize_results(csv_path, ("ShdElec",))
    if res["rows"] >= 2 and res["step_minutes"] is None:
        raise ValueError("Partition shading output does not have a regular timestamp cadence")
    step_hours = (res["step_minutes"] or 60.0) / 60.0
    p_scale, p_is_power = p_info
    return {
        "shd_elec_kwh": res["summary"]["ShdElec"]["sum"] * p_scale * (step_hours if p_is_power else 1.0),
        "shd_elec_unit": shd_unit,
    }


def preflight_utility_synthesis(
    store,
    *,
    spec: dict,
    pan_info: dict,
    ond_info: dict,
    capacity_plan: dict,
    sit_name: str,
    met_name: str,
    allow_missing_site: bool = False,
    allow_missing_met: bool = False,
    grid_limit: dict | None = None,
    horizon: dict | None = None,
    dry_run: bool = False,
) -> tuple[dict | None, list[dict], list[str]]:
    """Run deterministic in-memory utility synthesis and geometry/electrical/transformer validation."""
    issues: list[dict] = []
    warnings: list[str] = []
    pan_name = Path(pan_info["name"]).name
    ond_name = Path(ond_info["name"]).name
    nominal_dc_kw = float(capacity_plan["installed_dc_kw"])
    try:
        pnom_ac = _ond_pnom_kw(ond_info["electrical"])
        if spec.get("scope") == "fixed_unshaded_grid":
            from pvsyst_auto.workflows._fixed_design import synthesize_fixed
            kwargs, synth_preview = synthesize_fixed(store, spec, pan_name=pan_name, ond_name=ond_name,
                site_name=sit_name, met_name=met_name, plan=capacity_plan, allow_missing_site=allow_missing_site,
                allow_missing_met=allow_missing_met, horizon=horizon)
        else:
            kwargs = _build_utility_kwargs(
                spec, pan_name=pan_name, ond_name=ond_name,
                site_name=sit_name, met_name=met_name,
                plan=capacity_plan, pnom_ac=pnom_ac,
                allow_missing_met=allow_missing_met,
                allow_missing_site=allow_missing_site,
                horizon=horizon,
                workspace=getattr(store, "workspace", None),
                dry_run=dry_run,
                gis_warnings=warnings,
            )
            from pvsyst_auto.contracts.requests import UtilityProject
            synth_preview = synthesize_utility_project(store, config=UtilityProject.from_options(**kwargs))
        if spec.get("shade_aware_mppt"):
            from pvsyst_auto.workflows._shade_mppt import maybe_apply_shade_aware_mppt_synthesis
            synth_preview = maybe_apply_shade_aware_mppt_synthesis(
                store, kwargs=kwargs, synth_preview=synth_preview, capacity_plan=capacity_plan,
                ond_info=ond_info, spec=spec, synthesize_fn=synthesize_utility_project,
            )
            shd_mppt = (synth_preview.get("utility_summary") or {}).get("shade_aware_mppt")
            if isinstance(shd_mppt, dict) and not shd_mppt.get("subarrays_written"):
                fb_reason = shd_mppt.get("fallback_reason") or shd_mppt.get("subarray_write_reason") or shd_mppt.get("reason") or "not applicable"
                applied = shd_mppt.get("applied_mode") or "linear_shading"
                warnings.append(
                    f"shade_aware_mppt=true could not rewrite .VC0 subarrays ({fb_reason}); "
                    f"simulation uses applied_mode={applied} (not native pvModuleLayout)."
                )
        if spec.get("monthly_albedo") is not None:
            from pvsyst_auto.workflows._spatial_evidence import apply_project_albedo
            apply_project_albedo(synth_preview, spec["monthly_albedo"])
        if kwargs["limits"] is not None:
            synth_preview["design_temperatures_c"] = verify_limits(synth_preview["prj_text"], kwargs["limits"])
        elif capacity_plan.get("status") == "ready" or not dry_run:
            raise ValueError("A checked design temperature envelope is required to prepare a native project")
        else:
            warnings.append("Geometry preview only. No checked design temperatures were supplied.")
        summary = synth_preview["utility_summary"]
        as_built = spec.get("purpose") == "as_built"
        ground_3d = summary.get("ground_3d_layout")
        if isinstance(ground_3d, dict) and "total_modules" in ground_3d:
            check_scene_count("3D site_polygon/dxf", ground_3d["total_modules"], capacity_plan["module_count"], as_built=as_built)
        if (cad_meta := summary.get("cad_import")) is not None:
            for w in cad_meta.get("warnings") or ():
                if w not in warnings:
                    warnings.append(w)
            if as_built and cad_meta.get("format") == "pvc_1.4.1":
                check_scene_count("Inferred .pvc", cad_meta["inferred_module_count"], capacity_plan["module_count"], as_built=True)
            from pvsyst_auto.scene.cad_import import check_pvc_electrical_area
            check_pvc_electrical_area(cad_meta, summary, capacity_plan["module_count"], warnings)
        if synth_preview["utility_summary"]["bifacial_enabled"]:
            is_bifi_pan = _pan_is_bifacial(store, pan_info)
            if is_bifi_pan is False:
                issues.append({
                    "field": "bifacial",
                    "message": (
                        f"Selected PAN {pan_name} is monofacial (pvModule Flags lacks bifacial bit 23 / $00800000); "
                        "PVsystCLI ignores pvBiFacial unless the .PAN module declares bifaciality"
                    ),
                })
        trf_spec = spec.get("transformers")
        if trf_spec:
            from pvsyst_auto.energy.transformers import apply_transformers_to_variant_text
            vc0_with_trf, trf_summary = apply_transformers_to_variant_text(
                synth_preview["vc0_text"],
                mv=trf_spec.get("mv"),
                hv=trf_spec.get("hv"),
                default_ref_power_kw=nominal_dc_kw,
                components=getattr(store, "components", None),
            )
            synth_preview["vc0_text"] = vc0_with_trf
            synth_preview["utility_summary"]["transformers"] = trf_summary
            warnings.extend(trf_summary.get("warnings") or ())
        from pvsyst_auto.workflows._design_losses import (
            apply_design_losses_to_vc0_text,
            build_loss_baseline_disclosure,
            normalize_design_losses,
        )
        parsed_losses, loss_issues = normalize_design_losses(spec.get("losses"), allow_extended=True)
        if loss_issues:
            for field, msg in loss_issues:
                issues.append({"field": field, "message": msg})
            return None, issues, warnings
        dc_resistances = parsed_losses["dc_wiring"]
        dc_readback = None
        if any(parsed_losses.get(key) is not None for key in ("wind_factor", "soiling", "unavailability", "dc_wiring_loss_pct", "dc_wiring")):
            vc0_with_losses, ext_loss_meta = apply_design_losses_to_vc0_text(
                synth_preview["vc0_text"], store=store, parsed_losses=parsed_losses,
                capacity_plan=capacity_plan if dc_resistances is not None else None,
            )
            if dc_resistances is not None:
                dc_readback = ext_loss_meta["dc_wiring"]
            synth_preview["vc0_text"] = vc0_with_losses
            synth_preview["utility_summary"]["extended_losses"] = ext_loss_meta
        model = spec.get('loss_model') or {}
        if model.get('iam') or model.get('ac_cabling'):
            from pvsyst_auto.workflows._loss_model import apply_loss_settings, verify_loss_settings
            synth_preview['vc0_text'] = apply_loss_settings(synth_preview['vc0_text'],model)
            synth_preview['utility_summary']['loss_readback'] = verify_loss_settings(synth_preview['vc0_text'],model)
        if grid_limit:
            synth_preview["vc0_text"] = stage_limit(store, synth_preview["vc0_text"], grid_limit)
        synth_preview["loss_baseline_disclosure"] = build_loss_baseline_disclosure(
            vc0_text=synth_preview["vc0_text"], explicit_losses=spec.get("losses"), origin="synthesized",
            dc_wiring_readback=dc_readback,
        )
        if model.get('ac_cabling'):
            synth_preview['loss_baseline_disclosure']['ac_cabling'].update(source='loss_model', requested=model['ac_cabling'])
        if model.get('iam'):
            for row in synth_preview['loss_baseline_disclosure']['subarrays']:
                row.update(iam_source='loss_model', requested_iam=model['iam'])
        if trf_spec:
            synth_preview["loss_baseline_disclosure"]["transformers"].update(source="explicit", requested=trf_spec)
        from pvsyst_auto.pvobject import objects as parse_objects
        text = synth_preview["vc0_text"].lstrip("\ufeff")
        blocks = parse_objects(text)
        if spec.get("scope") == "ground_sheds":
            if summary.get("include_3d_scene"):
                summary["scene_inventory"] = fixed_scene_inventory(text, blocks, summary, spec, capacity_plan)
            if as_built:
                warnings.append(scene_limitation(summary))
        return synth_preview, issues, warnings
    except (ValueError, OSError, KeyError) as exc:
        issues.append({"field": "utility_synthesis", "message": str(exc)})
        return None, issues, warnings


def run_utility_design(
    cli, store, *,
    spec: dict,
    pan_info: dict,
    ond_info: dict,
    capacity_plan: dict,
    sit_name: str,
    met_name: str,
    weather_manifest_name: str = "",
    dry_run: bool = True,
    prepare_only: bool = False,
    preparation_context: dict | None = None,
    design_evidence: dict | None = None,
    allow_window_creation: bool | None = None,
    synthetic_weather: bool = False,
    report_language: str = "en",
    horizon: dict | None = None,
) -> dict:
    """Synthesize a zero-template utility ground project and optionally run a full-year CLI simulation."""
    new_project = spec["new_project"]
    year = spec["year"]
    pan_name = Path(pan_info["name"]).name
    ond_name = Path(ond_info["name"]).name
    scope = spec["scope"]
    variant = "VC0"

    result = {
        "status": "blocked",
        "stage": "preflight",
        "scope": scope,
        "dry_run": dry_run,
        "issues": [],
        "warnings": [],
        "transactions": [],
        "recovery": [],
        "metrics": None,
        "bifacial_metrics": None,
        "electrical_shading_metrics": None,
        "utility_summary": None,
        "capacity_plan": capacity_plan,
        "artifacts": {},
        "native_consumption_verified": False,
    }
    if prepare_only:
        from pvsyst_auto.project.synthesize import resolve_synthetic_bootstrap_met
        req = {
            "year": year,
            "new_project": new_project,
            "variant": variant,
            "pan_name": pan_name,
            "ond_name": ond_name,
            "site_name": sit_name,
            "met_name": resolve_synthetic_bootstrap_met(store.workspace, sit_name, cli_exe=getattr(cli, "cli", None) or getattr(cli, "exe", None)) if synthetic_weather else met_name,
        }
        for opt_key in ("tilt", "azimuth", "losses"):
            if spec.get(opt_key) is not None:
                req[opt_key] = spec[opt_key]
        prep_ctx = dict(preparation_context or {})
        if synthetic_weather:
            prep_ctx["bootstrap_met"] = req["met_name"]
        result.update(operation="prepare_project", prepared=False, simulated=False,
                      request=req, preparation_context=prep_ctx)

    def issue(field: str, message) -> None:
        result["issues"].append({"field": field, "message": str(message)})

    try:
        grid_limit = bound_limit(design_evidence)
    except ValueError as exc:
        issue("grid_export_limit_kw", exc)
        return result

    assets: dict = {}
    for kind, info in (("PAN", pan_info), ("OND", ond_info)):
        if info.get("path") and Path(info["path"]).is_file():
            assets[kind] = {"path": str(info["path"]), "sha256": fingerprint(info["path"]),
                            "library": info.get("library", "workspace")}

    weather_report, weather_warnings = collect_simulation_weather_assets(
        cli.workspace,
        site_name=sit_name,
        met_name=met_name,
        year=year,
        synthetic_weather=synthetic_weather,
        weather_manifest_name=weather_manifest_name,
        assets=assets,
        result=result,
        issue=issue,
        inspect_calendar=inspect_met_calendar,
    )

    paths: dict[str, Path] = {}
    try:
        project_path(cli.workspace, new_project)
        if any(store._belongs_to_project(p, new_project) for p in project_entries(store._root())):
            raise FileExistsError("Working project already exists; choose a new project filename")
        prefix = f"{Path(new_project).stem}_{'prepare' if prepare_only else 'annual'}_{year}"
        paths["manifest"] = workspace_file(cli.workspace, "Results", prefix + ".json", ".json")
        if not prepare_only:
            paths["csv"] = workspace_file(cli.workspace, "Results", prefix + ".csv", ".csv")
            paths["pdf"] = workspace_file(cli.workspace, "Results", prefix + ".pdf", ".pdf")
            paths["sfi"] = workspace_file(cli.workspace, "Models", prefix + ".SFI", ".SFI")
        if any(path.exists() for path in paths.values()):
            raise FileExistsError("An output/SFI/manifest already exists; choose a new working project")
        result["artifacts"] = {key: str(path) for key, path in paths.items()}
    except (ValueError, OSError) as exc:
        issue("outputs", exc)

    synth_preview = None
    nominal_dc_kw = float(capacity_plan["installed_dc_kw"])
    result["nominal_dc_power_kw"] = nominal_dc_kw
    if not result["issues"]:
        from pvsyst_auto.project.synthesize import resolve_synthetic_bootstrap_met
        effective_met = resolve_synthetic_bootstrap_met(store.workspace, sit_name, cli_exe=getattr(cli, "cli", None) or getattr(cli, "exe", None)) if synthetic_weather else met_name
        synth_preview, synth_issues, synth_warnings = preflight_utility_synthesis(
            store,
            spec=spec,
            pan_info=pan_info,
            ond_info=ond_info,
            capacity_plan=capacity_plan,
            sit_name=sit_name,
            met_name=effective_met,
            grid_limit=grid_limit,
            allow_missing_met=synthetic_weather,
            horizon=horizon,
            dry_run=dry_run,
        )
        result["issues"].extend(synth_issues)
        result["warnings"].extend(synth_warnings)
        if synth_preview is not None:
            result["utility_summary"] = synth_preview["utility_summary"]
            if "design_temperatures_c" not in synth_preview:
                issue("design_temperatures_c", "A checked design temperature envelope is required")
            else:
                result["design_temperatures_c"] = synth_preview["design_temperatures_c"]
            if synth_preview.get("loss_baseline_disclosure") is not None:
                result["loss_baseline_disclosure"] = synth_preview["loss_baseline_disclosure"]
            if spec.get("shade_aware_mppt"):
                shd_mppt = (synth_preview.get("utility_summary") or {}).get("shade_aware_mppt") or {}
                result["shading_outcome"] = {
                    "requested_mode": shd_mppt.get("requested_mode", "shade_aware_mppt"),
                    "applied_mode": shd_mppt.get("applied_mode", "linear_shading"),
                    "subarrays_written": bool(shd_mppt.get("subarrays_written", False)),
                    "native_module_layout": False,
                    "fallback_reason": shd_mppt.get("fallback_reason") or shd_mppt.get("subarray_write_reason") or shd_mppt.get("reason"),
                }

    if capacity_plan.get('network_assets'):
        from pvsyst_auto.workflows._network_design import verify_network_assets
        try:
            assets.update(verify_network_assets(store,capacity_plan))
        except (ValueError,OSError) as exc:
            issue('network',exc)
    result["inputs"] = assets
    bind_design_evidence(result, design_evidence, weather_report)
    if result["issues"]:
        return result

    result["status"] = "ready"
    result["stage"] = "preflight"
    if dry_run:
        return result

    manifest = paths["manifest"]

    def save(first: bool = False) -> None:
        write_json(manifest, result, first=first)

    def stage(name: str) -> None:
        result.update(status="running", stage=name)
        save()

    save(first=True)
    try:
        stage("synthesize")
        vc0_text = synth_preview["vc0_text"]
        trf_spec = spec.get("transformers")
        if synthetic_weather:
            from pvsyst_auto.project.paths import clear_pending_synthetic_bootstrap, mark_pending_synthetic_bootstrap
            mark_pending_synthetic_bootstrap(store.workspace, new_project, site_name=sit_name, bootstrap_met=effective_met)
            try:
                created = store.create_project(new_project, synth_preview["prj_text"], {variant: vc0_text})
            except BaseException:
                clear_pending_synthetic_bootstrap(store.workspace, new_project)
                raise
        else:
            created = store.create_project(new_project, synth_preview["prj_text"], {variant: vc0_text})
        result["transactions"].append({"tool": "create_project", "result": created})
        dc_readback = (synth_preview["utility_summary"].get("extended_losses") or {}).get("dc_wiring", {})
        if dc_readback.get("mode") == "resistance":
            from pvsyst_auto.workflows._dc_wiring import verify_dc_wiring_resistance
            _, saved_lines = store._text(store._read(store._path(new_project, variant)))
            verify_dc_wiring_resistance(saved_lines, dc_readback)
        result["project_temperatures_c"] = read_project_limits(store, new_project, result["design_temperatures_c"])
        result["working_files"] = store.inspect_project(new_project)["files"]
        validated = store.validate_structure(new_project, variant)
        if scope == "fixed_unshaded_grid" and design_evidence is not None:
            from pvsyst_auto.workflows._fixed_design import check_fixed_readback
            check_fixed_readback(store, new_project, variant, tilt=spec["tilt"], azimuth=spec["azimuth"],
                pan=pan_name, ond=ond_name, rows=capacity_plan["subarray_allocations"], losses=spec.get("losses") or {},
                evidence=design_evidence, albedo=spec.get("monthly_albedo"), planes=spec.get("fixed_planes"))
        elif scope != "fixed_unshaded_grid" and (design_evidence is not None or (
                spec.get("purpose") == "as_built" and result["utility_summary"].get("scene_inventory"))):
            from pvsyst_auto.workflows._spatial_evidence import ground_readback
            saved_readback = ground_readback(store, new_project, variant, spec, capacity_plan,
                                             result["utility_summary"], pan_name, ond_name)
            if design_evidence is not None:
                design_evidence["saved_readback"] = saved_readback
        if 'loss_readback' in result['utility_summary']:
            from pvsyst_auto.workflows._loss_model import verify_loss_settings
            saved, _ = store._text(store._read(store._path(new_project,variant)))
            if verify_loss_settings(saved,spec['loss_model']) != result['utility_summary']['loss_readback']:
                raise ValueError('Saved losses disagree with preflight')
        if validated["valid"] is not True:
            raise ValueError("Synthesized utility variant failed structural validation: "
                             + "; ".join(validated["issues"] + validated["unchecked_checks"]))
        if prepare_only:
            verify_saved_limit(store, new_project, variant, grid_limit)
            review = bool(weather_warnings or result["preparation_context"].get("review_required", False))
            result.update(
                status="needs_review" if review else "prepared",
                stage="prepared",
                prepared=True,
                working_project=new_project,
                working_variant=variant,
            )
            result["artifacts"].update(
                project=str(store._path(new_project)),
                variant=str(store._path(new_project, variant)),
            )
        else:
            stage("simulation")
            bifacial_enabled = bool(synth_preview["utility_summary"]["bifacial_enabled"])
            es_meta = (synth_preview["utility_summary"] or {}).get("electrical_shading")
            partition_enabled = isinstance(es_meta, dict) and es_meta.get("mode") == "partition"
            variables = list(VAR_GROUPS["all_common"])
            if (spec.get('losses') or {}).get('wind_factor') is not None:
                from pvsyst_auto.workflows._wind_thermal import thermal_variables
                variables.extend(thermal_variables())
            elif spec.get('roof_section') is not None:
                variables.append('viTArray')
            has_shading_model = scope != "fixed_unshaded_grid"
            if has_shading_model:
                variables.append("viGlobShd")
            if scope == "ground_tracker":
                variables.extend(["viPhiAng", "viPlTilt"])
            if bifacial_enabled:
                variables.extend(BIFACIAL_EXTRA_VARS)
            if trf_spec:
                variables.extend(["viEAcOhmL", "viEMVOhmL", "viEMVTrfL", "viEHVOhmL", "viEHVTrfL"])
            if weather_report is not None:
                variables.extend(["viDiffHor", "viT_Amb"])
            from pvsyst_auto.workflows._effects import effect_variables, record_effects
            native = store.inspect_parameters(new_project, variant)
            # Read the synthesized Sheds flag (also respects per-orientation overrides).
            shed_effect = any(v.get("FieldType") == "Sheds" and v.get("UsesElectricalEffect") == "True"
                              for v in (o["values"] for o in native["orientations"]))
            if partition_enabled or shed_effect:
                variables.append("viShdElec")
            # Only a single, front-only orientation admits this plant-wide comparison.
            reference_kw = None
            if (not bifacial_enabled and len(native.get('orientations') or []) == 1
                    and not native.get('grid_storage') and not spec.get('additional_circuits')):
                reference_kw = nominal_dc_kw
                variables.extend(('viEArrNom', 'viEArrRef', 'viGlobEff', 'viGlobInc'))
            horizon_evidence = {'horizon': native.get('horizon')}
            variables = effect_variables(variables, spec, native=horizon_evidence)
            build_sfi(paths["sfi"], variables)
            native_inputs = native_cli_weather_inputs(
                assets, synthetic_weather=synthetic_weather, weather_report=weather_report,
            )
            omit_dates = synthetic_weather or (result.get("meteo_calendar") or {}).get("coverage") == "generic_reference"
            verify_saved_limit(store, new_project, variant, grid_limit)
            result["annual_attempts"] = 1
            run = cli.run_simulation(
                new_project, variant,
                sfi=paths["sfi"],
                out_csv=paths["csv"],
                report_pdf=paths["pdf"],
                time_step="hour",
                start_date=None if omit_dates else f"{year}.01.01",
                end_date=None if omit_dates else f"{year}.12.31",
                report_language=report_language,
                log_level=3,
                report_pages=spec.get("report_pages"),
                allow_window_creation=allow_window_creation,
                **native_inputs,
            )
            result["run"] = run
            result["warnings"].extend(run.get("warnings", []))
            stage("results")

            def _validate_utility():
                observe_limit(paths["csv"], grid_limit)
                units = result_units(paths["csv"], strict=True)
                if has_shading_model and not units.get("GlobShd"):
                    raise ValueError("Native utility output lacks GlobShd column/unit")
                if partition_enabled and not units.get("ShdElec"):
                    raise ValueError("Native utility output lacks ShdElec column/unit")
                rows = 0
                headers = []
                ratio_indices: set[int] = set()
                globinc_idx: int | None = None
                for headers, row in iter_result_csv(paths["csv"], strict=True):
                    if rows == 0:
                        ratio_indices = {
                            idx for idx, name in enumerate(headers[1:], start=1)
                            if units.get(name) in ("ratio", "%")
                        }
                        if "GlobInc" in headers:
                            globinc_idx = headers.index("GlobInc")
                    globinc = row[globinc_idx] if globinc_idx is not None else 0.0
                    if not is_finite_number(globinc):
                        raise ValueError("Native utility output contains missing/nonfinite numeric data in GlobInc")
                    for idx, value in enumerate(row[1:], start=1):
                        if idx in ratio_indices:
                            if globinc > 0 and not is_finite_number(value):
                                raise ValueError(f"Native utility output has missing/nonfinite ratio {headers[idx]} during irradiation")
                        elif not isinstance(value, (int, float)) or not math.isfinite(value):
                            raise ValueError("Native utility output contains missing/nonfinite numeric data")
                    rows += 1
                if bifacial_enabled:
                    result["bifacial_metrics"] = _extract_bifacial_metrics(paths["csv"], units)
                if partition_enabled:
                    result["electrical_shading_metrics"] = _extract_electrical_shading_metrics(paths["csv"], units)
                result["utility_output"] = {"hourly_rows": rows, "numeric_columns": headers[1:], "units": units}
                if design_evidence is not None:
                    expected = ["GlobShd"] if has_shading_model else []
                    if scope == "ground_tracker":
                        expected.extend(["PhiAng", "PlTilt", "PlAzimt"])
                    if bifacial_enabled:
                        expected.append("GlobBak")
                    if partition_enabled:
                        expected.append("ShdElec")
                    design_evidence["spatial_observations"] = {
                        "available": {k: units[k] for k in expected if k in units},
                        "unobserved": [k for k in expected if k not in units], "hourly_rows": rows}

            diag_needs_review = verify_and_read_simulation_results(
                result,
                store=store,
                project=new_project,
                variant=variant,
                site_name=sit_name,
                met_name=met_name,
                year=year,
                nominal_dc_kw=nominal_dc_kw,
                csv_path=paths["csv"],
                pdf_path=paths["pdf"],
                assets=assets,
                synthetic_weather=synthetic_weather,
                weather_report=weather_report,
                validate_output=_validate_utility,
            )
            _record_exported_columns(result, result["utility_output"]["numeric_columns"])
            diag_needs_review |= record_effects(result, paths['csv'], spec, native=horizon_evidence,
                                                 monofacial_nameplate_kw=reference_kw)
            if (design_evidence or {}).get('source_report', {}).get('networks'):
                from pvsyst_auto.engineering.network_meters import native_coverage
                result['native_meter_coverage'] = native_coverage(paths['csv'], design_evidence, capacity_plan)
            lv = (spec.get('loss_model') or {}).get('ac_cabling')
            if (trf_spec or lv) and design_evidence is not None:
                from pvsyst_auto.engineering.ac_balance import reconcile_ac
                terms = ['EACOhmL'] if lv else []
                for level in ("mv", "hv"):
                    if (trf_spec or {}).get(level):
                        terms.append(f"E{level.upper()}TrfL")
                        if (trf_spec[level].get("cable") or {}).get("length_m", 0) > 0:
                            terms.append(f"E{level.upper()}OhmL")
                balance = design_evidence["ac_balance"] = reconcile_ac(paths["csv"], terms)
                if balance["status"] != "within_print_precision" or balance.get("all_zero_loss_columns"):
                    result["warnings"].append("Check the AC loss terms, hourly precision and any unobserved or inactive losses")
                    diag_needs_review = True
            rebound_ok = (
                rebind_synthetic_meteo(store, new_project, sit_name, paths["csv"], result, bootstrap_met=effective_met)
                if synthetic_weather else True
            )
            if grid_limit and synthetic_weather:
                verify_saved_limit(store, new_project, variant, grid_limit)
                result["working_files"] = store.inspect_project(new_project)["files"]
            if spec.get("p50_p90") is not None and isinstance(result.get("metrics"), dict) and "grid_energy_kwh" in result["metrics"]:
                from pvsyst_auto.energy.p50_p90 import compute_p50_p90_yields, resolve_p50_p90_config
                if (p50_cfg := resolve_p50_p90_config(spec["p50_p90"])) is not None:
                    p50_res = compute_p50_p90_yields(result["metrics"]["grid_energy_kwh"], p50_cfg, installed_dc_kw=nominal_dc_kw)
                    result["p50_p90"] = p50_res
                    result["metrics"]["p50_p90"] = p50_res
            flags = result["metrics"]["diagnostic_flags"]
            review = bool(
                run.get("warnings") or flags or weather_warnings
                or (design_evidence or {}).get("review_required")
                or result.get("weather_comparison", {}).get("needs_review", False)
                or diag_needs_review or not rebound_ok
            )
            result.update(
                status="needs_review" if review else "completed",
                stage="completed",
                native_consumption_verified=(not synthetic_weather or rebound_ok),
                working_project=new_project,
                working_variant=variant,
            )
    except BaseException as exc:
        if record_workflow_failure(result, cli, exc, save):
            raise
    if prepare_only and result["status"] == "failed":
        result["prepared"] = False
    save()
    return result
