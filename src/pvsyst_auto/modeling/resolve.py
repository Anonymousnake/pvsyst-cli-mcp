"""Unified ground PV design resolver shared by pvsyst_suggest_sizing and pvsyst_simulate_design."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from pvsyst_auto.modeling._ground_geometry import flat_layout, resolve_utility_field_type, resolved_geometry
from pvsyst_auto.modeling._resolve_pvc import _PVCOrientation, _PVCSolvedDesign, resolve_pvc_design
from pvsyst_auto.modeling.contracts import DesignIntent, SolvedDesign
from pvsyst_auto.modeling.diagnostics import PHYSICAL_INFEASIBLE, ModelingDiagnostic
from pvsyst_auto.modeling.regular import resolve_regular_fixed_design


def verify_expected_design_digest(expected: str | None, actual: str) -> ModelingDiagnostic | None:
    """Verify caller-supplied expected_design_digest against the freshly computed digest."""
    if expected is None:
        return None
    clean = str(expected).strip().lower()
    if clean != actual.lower():
        return ModelingDiagnostic(
            category=PHYSICAL_INFEASIBLE,
            field="expected_design_digest",
            message=(
                f"Design digest mismatch: expected {clean[:12]}..., resolved {actual[:12]}.... "
                "Component files, .pvc geometry, or design inputs changed since dry_run; re-run dry_run before simulating."
            ),
        )
    return None


def resolve_ground_design(store, *, spec: dict[str, Any], pan_info: dict[str, Any], ond_info: dict[str, Any], force_pvc: bool = False):
    """Dispatch fixed-ground .pvc or regular fixed-tilt ground_sheds specs through the unified resolver."""
    scope = spec.get("scope")
    layout = flat_layout(spec.get("ground_layout"))
    auto_opts = dict(spec.get("auto_sizing") or {})
    slot_policy = str(auto_opts.get("slot_policy") or "auto")
    pan_name = Path(pan_info["name"]).name
    ond_name = Path(ond_info["name"]).name

    settings = {key: spec[key] for key in ("monthly_albedo", "bifacial", "losses", "transformers", "_source_binding")
                if spec.get(key) is not None}
    if layout.get("pvc_name") is not None and (
        force_pvc
        or spec.get("subarrays") is not None
        or spec.get("sizing_mode") == "auto_from_components"
    ):
        # PVC identity and selection already belong to DesignIntent.
        extra_layout = {k: v for k, v in layout.items() if not k.startswith("pvc_")}
        if extra_layout:
            settings["ground_layout"] = extra_layout
        topology = None
        if (layout.get("pvc_orientation_tolerance_deg") is not None and spec.get("target_dc_kw") is not None
                and not force_pvc and spec.get("subarrays") is None and spec.get("expected_design_digest") is None
                and auto_opts.get("slot_policy") is None):
            from pvsyst_auto.modeling._ground_design import resolve_generic_ground_design
            generic, _, _, _ = resolve_generic_ground_design(store, spec=spec, pan_info=pan_info, ond_info=ond_info)
            if generic:
                topology = generic.capacity_plan
        w_lat = (spec.get("weather") or {}).get("latitude")
        site_lat = float(w_lat) if isinstance(w_lat, (int, float)) and not isinstance(w_lat, bool) and math.isfinite(float(w_lat)) else None
        solved, plan, diags = resolve_pvc_design(
            store,
            pan_name=pan_name,
            ond_name=ond_name,
            pvc_name=str(layout["pvc_name"]),
            pvc_orientation_tolerance_deg=(
                float(layout["pvc_orientation_tolerance_deg"])
                if layout.get("pvc_orientation_tolerance_deg") is not None
                else None
            ),
            target_dc_kw=(float(spec["target_dc_kw"]) if spec.get("target_dc_kw") is not None else None),
            voltage_standard=str(auto_opts.get("voltage_standard") or "IEC"),
            min_ambient_c=float(auto_opts.get("min_ambient_c", -10.0)),
            min_operating_c=float(auto_opts.get("min_operating_c", 0.0)),
            max_operating_c=float(auto_opts.get("max_operating_c", 65.0)),
            min_dc_ac_ratio=float(auto_opts.get("min_dc_ac_ratio", 0.85)),
            max_dc_ac_ratio=float(auto_opts.get("max_dc_ac_ratio", 1.25)),
            beta_voc_pct_per_c=auto_opts.get("beta_voc_pct_per_c"),
            beta_vmp_pct_per_c=auto_opts.get("beta_vmp_pct_per_c"),
            alpha_isc_pct_per_c=auto_opts.get("alpha_isc_pct_per_c"),
            pvc_subset=layout.get("pvc_subset"),
            pvc_coordinate_system=layout.get("pvc_coordinate_system"),
            site_latitude=site_lat,
            slot_policy=slot_policy,
            explicit_subarrays=spec.get("subarrays"), target_topology=topology,
            project_settings=settings,
        )
        return solved, plan, diags, None

    if (
        scope == "ground_sheds"
        and spec.get("sizing_mode") == "auto_from_components"
        and spec.get("subarrays") is None
        and not layout.get("sub_orientations")
        and layout.get("pvc_name") is None
        and layout.get("site_polygon") is None
        and layout.get("dxf_name") is None
        and layout.get("gis_name") is None
    ):
        rows = layout.get("module_rows")
        if rows is None and layout.get("collector_width_m") is not None and not resolve_utility_field_type(scope, layout)[1]:
            from pvsyst_auto.engineering.sizing import _resolve_loose_component
            from pvsyst_auto.modeling.regular import ground_module_dimensions
            from pvsyst_auto.pvobject import pan_validation_fields

            # Reconcile slots with the width-derived rows, rather than letting grid
            # factorization choose unrelated rows and then changing them after sizing.
            _, _, pan_text = _resolve_loose_component(store.components, "PAN", pan_name)
            dims = ground_module_dimensions(pan_validation_fields(pan_text))
            rows = resolved_geometry(scope, layout, *dims)["module_rows"]
            # The regular solver overlays its computed dimensions before binding geometry.
            layout = {**layout, "_rows_from_width": True}
        return resolve_regular_fixed_design(
            store,
            pan_name=pan_name,
            ond_name=ond_name,
            target_dc_kw=(float(spec["target_dc_kw"]) if spec.get("target_dc_kw") is not None else None),
            tilt_deg=float(spec.get("tilt") if spec.get("tilt") is not None else 20.0),
            azimuth_deg=float(spec.get("azimuth") if spec.get("azimuth") is not None else 0.0),
            locked_shed_count=layout.get("shed_count"),
            locked_rows=rows,
            locked_cols=layout.get("module_columns"),
            auto_sizing=auto_opts,
            slot_policy=slot_policy,
            layout_geometry=layout,
            project_settings=settings,
        )

    from pvsyst_auto.modeling._ground_design import resolve_generic_ground_design
    return resolve_generic_ground_design(store, spec=spec, pan_info=pan_info, ond_info=ond_info)


def _engineering_snapshot(solved: SolvedDesign) -> dict[str, Any]:
    return {
        "design_digest": solved.design_digest,
        "dc_kw": round(float(solved.capacity_plan["installed_dc_kw"]), 3),
        "ac_kw": round(float(solved.capacity_plan["installed_ac_kw"]), 3),
        "dc_ac_ratio": round(float(solved.capacity_plan["dc_ac_ratio"]), 4),
        "module_count": int(solved.total_wired_modules),
        **{k: solved.resolved_layout[k] for k in ("pitch_m", "gcr") if solved.resolved_layout.get(k) is not None},
    }


def apply_ground_resolution(
    store,
    *,
    spec: dict[str, Any],
    components: dict[str, Any],
    result: dict[str, Any],
    preview_scene_out: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None, bool, bool]:
    """Run unified ground resolution and apply results onto spec & result.

    Returns (updated_spec, utility_plan_or_none, auto_sizing_review, blocked).
    """
    edit_payload = spec.get("edit")
    before_snap: dict[str, Any] | None = None
    before_orients: dict[int, dict[str, Any]] = {}
    ops_applied: list[int] = []
    force_pvc = False
    if edit_payload is not None:
        from pvsyst_auto.modeling.patch import (
            apply_ops_to_ground_spec,
            build_engineering_diff,
            validate_edit_payload,
        )
        exp_digest, ops, v_diags = validate_edit_payload(edit_payload)
        if v_diags:
            result["modeling_diagnostics"] = [d.to_dict() for d in v_diags]
            result["issues"].extend(d.to_issue() for d in v_diags)
            return spec, None, False, True
        base_spec = {k: v for k, v in spec.items() if k != "edit"}
        base_solved, _, base_diags, _ = resolve_ground_design(
            store, spec=base_spec, pan_info=components["PAN"], ond_info=components["OND"]
        )
        if base_solved is None or any(d.blocking for d in base_diags):
            if base_diags:
                result["modeling_diagnostics"] = [d.to_dict() for d in base_diags]
                result["issues"].extend(d.to_issue() for d in base_diags if d.blocking)
            else:
                diag = ModelingDiagnostic(PHYSICAL_INFEASIBLE, "edit", "Base design could not be resolved before applying edit.")
                result["modeling_diagnostics"] = [diag.to_dict()]
                result["issues"].append(diag.to_issue())
            return spec, None, False, True
        if exp_digest != base_solved.design_digest:
            stale = ModelingDiagnostic(
                PHYSICAL_INFEASIBLE,
                "edit.expected_design_digest",
                f"stale_design_digest: expected {exp_digest!r}, actual base design_digest is {base_solved.design_digest!r}.",
            )
            result["design_digest"] = base_solved.design_digest
            result["modeling_diagnostics"] = [stale.to_dict()]
            result["issues"].append(stale.to_issue())
            return spec, None, False, True
        patched_spec, a_diags = apply_ops_to_ground_spec(base_spec, ops)
        if patched_spec is None or a_diags:
            result["modeling_diagnostics"] = [d.to_dict() for d in a_diags]
            result["issues"].extend(d.to_issue() for d in a_diags)
            return spec, None, False, True
        from pvsyst_auto.workflows.utility_validation import validate_utility_spec
        u_issues: list[dict[str, Any]] = []
        validate_utility_spec(patched_spec, str(patched_spec.get("scope") or "ground_sheds"), u_issues)
        if u_issues:
            u_diags = [
                ModelingDiagnostic(
                    PHYSICAL_INFEASIBLE,
                    str(iss.get("field", "edit")) if isinstance(iss, dict) else "edit",
                    str(iss.get("message", iss)) if isinstance(iss, dict) else str(iss),
                )
                for iss in u_issues
            ]
            result["modeling_diagnostics"] = [d.to_dict() for d in u_diags]
            result["issues"].extend(d.to_issue() for d in u_diags)
            return spec, None, False, True
        force_pvc = (base_solved.intent.source == "pvc")
        # Re-discover PAN/OND if set_module / set_inverter changed equipment selection.
        if any(op["op"] in ("set_module", "set_inverter") for op in ops):
            from pvsyst_auto.engineering.review import discover_design_inputs
            p_mod = patched_spec.get("module") or {}
            p_inv = patched_spec.get("inverter") or {}
            redisc = discover_design_inputs(
                store,
                pan_name=p_mod.get("file_name") or "",
                ond_name=p_inv.get("file_name") or "",
                module_manufacturer=p_mod.get("manufacturer") or "",
                module_model=p_mod.get("model") or "",
                inverter_manufacturer=p_inv.get("manufacturer") or "",
                inverter_model=p_inv.get("model") or "",
            )
            new_res = redisc.get("resolved_components") or redisc.get("selected") or {}
            if "PAN" not in new_res or "OND" not in new_res:
                eq_diag = ModelingDiagnostic(
                    PHYSICAL_INFEASIBLE,
                    "edit.ops",
                    "target_not_found: edited module or inverter ID could not be resolved in workspace or built-in libraries.",
                )
                result["modeling_diagnostics"] = [eq_diag.to_dict()]
                result["issues"].append(eq_diag.to_issue())
                return spec, None, False, True
            components["PAN"] = new_res["PAN"]
            components["OND"] = new_res["OND"]
            result["selected"] = dict(components)
        before_snap = _engineering_snapshot(base_solved)
        before_orients = {
            o.orientation_id: {"tilt_deg": o.tilt_deg, "azimuth_deg": o.azimuth_deg}
            for o in base_solved.orientations
        }
        ops_applied = list(range(len(ops)))
        spec = patched_spec

    solved_design, backend_plan, m_diags, raw_sugg = resolve_ground_design(
        store, spec=spec, pan_info=components["PAN"], ond_info=components["OND"], force_pvc=force_pvc
    )
    if m_diags:
        result["modeling_diagnostics"] = [d.to_dict() for d in m_diags]
        for d in m_diags:
            if d.blocking:
                result["issues"].append(d.to_issue())
            else:
                result["warnings"].append(d.message)
    if any(d.blocking for d in m_diags):
        if raw_sugg is not None:
            result["preview"]["envelope"] = raw_sugg
        return spec, None, False, True
    if solved_design is None or backend_plan is None:
        if spec.get("expected_design_digest") is not None:
            unver = ModelingDiagnostic(
                PHYSICAL_INFEASIBLE,
                "expected_design_digest",
                "Cannot verify expected_design_digest for this layout or sizing mode. Run a new dry run without the old digest.",
            )
            result.setdefault("modeling_diagnostics", []).append(unver.to_dict())
            result["issues"].append(unver.to_issue())
            return spec, None, False, True
        return spec, None, False, False

    dg_err = verify_expected_design_digest(spec.get("expected_design_digest"), solved_design.design_digest)
    if dg_err is not None:
        result.setdefault("modeling_diagnostics", []).append(dg_err.to_dict())
        result["issues"].append(dg_err.to_issue())
        return spec, None, False, True

    result["design_digest"] = solved_design.design_digest
    result["design_summary"] = solved_design.summary_dict()
    result["backend_plan"] = backend_plan.to_dict()
    if before_snap is not None:
        from pvsyst_auto.modeling.patch import build_engineering_diff
        after_snap = _engineering_snapshot(solved_design)
        after_orients = {
            o.orientation_id: {"tilt_deg": o.tilt_deg, "azimuth_deg": o.azimuth_deg}
            for o in solved_design.orientations
        }
        o_changes = [
            {"orientation_id": oid, "before": before_orients.get(oid), "after": after_orients.get(oid)}
            for oid in sorted(set(before_orients) | set(after_orients))
            if before_orients.get(oid) != after_orients.get(oid)
        ]
        result["engineering_diff"] = build_engineering_diff(
            before_snap, after_snap, ops_applied=ops_applied, orientation_changes=o_changes
        )
    from pvsyst_auto.modeling.projectors import evaluate_projections
    from pvsyst_auto.modeling.scene import build_scene_from_ground, scene_summary

    tracker_cfg = solved_design.resolved_layout if solved_design.intent.scope == "ground_tracker" else None
    site_lat, site_lon = None, None
    for src_key in ("weather", "location"):
        cfg = spec.get(src_key)
        if not isinstance(cfg, dict):
            continue
        raw_lat, raw_lon = cfg.get("latitude"), cfg.get("longitude")
        if (
            isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool)
            and isinstance(raw_lon, (int, float)) and not isinstance(raw_lon, bool)
            and math.isfinite(float(raw_lat)) and math.isfinite(float(raw_lon))
            and -90.0 <= float(raw_lat) <= 90.0 and -180.0 <= float(raw_lon) <= 180.0
        ):
            site_lat, site_lon = float(raw_lat), float(raw_lon)
            break
    ground_scene = build_scene_from_ground(
        latitude_deg=site_lat,
        longitude_deg=site_lon,
        orientations=[
            {
                "orientation_id": o.orientation_id,
                "tilt_deg": o.tilt_deg,
                "azimuth_deg": o.azimuth_deg,
                "modules_assigned": o.wired_modules,
            }
            for o in solved_design.orientations
        ],
        multi_layout=spec.get('ground_layout') if 'module_dimensions_m' in solved_design.resolved_layout else None,
        module_width_m=solved_design.resolved_layout.get('module_dimensions_m', [1.134, 2.278])[0],
        module_length_m=solved_design.resolved_layout.get('module_dimensions_m', [1.134, 2.278])[1],
        source_kind="ground_pvc" if solved_design.intent.source == "pvc" else "ground_regular",
        tracker_spec=tracker_cfg,
    )
    result["scene_summary"] = scene_summary(ground_scene)
    if (spec.get('ground_layout') or {}).get('sub_orientations'):
        result['scene_summary']['geometry_basis'] = ('planned_3d_tables' if 'module_dimensions_m' in solved_design.resolved_layout
                                                       else 'aggregate_per_orientation')
    result["projection_reports"] = evaluate_projections(ground_scene, shading_mode="linear", wiring_mode="existing")
    if preview_scene_out is not None and solved_design.preview_scene:
        preview_scene_out.update(solved_design.preview_scene)

    updated = dict(spec)
    overrides = result["backend_plan"]["ground_layout_overrides"]
    geometry = solved_design.resolved_layout
    if geometry.get("module_rows_inferred"):
        rows = geometry["module_rows"]
        overrides["module_rows"] = rows
        orientation = geometry.get("module_orientation", "portrait")
        result["warnings"].append(
            f"Inferred module_rows={rows} from collector_width_m={geometry['collector_width_m']:.3f} m, "
            f"{orientation} module chord {geometry['module_chord_m']:.3f} m and row spacing "
            f"{geometry['spacing_y_m']:.3f} m. Set ground_layout.module_rows explicitly to override "
            f"NModInWidth={rows} for unlimited-shed electrical shading."
        )
    if geometry.get("module_rows_width_mismatch"):
        result["warnings"].append(geometry["module_rows_width_mismatch"])
    updated["ground_layout"] = {**dict(spec.get("ground_layout") or {}), **overrides}
    if solved_design.intent.source == "pvc" and spec.get("subarrays") is None:
        updated["subarrays"] = list(solved_design.subarrays)
    if updated.get("target_dc_kw") is None:
        updated["target_dc_kw"] = float(solved_design.capacity_plan["installed_dc_kw"])
    if preview_scene_out is not None and before_snap is not None:
        preview_scene_out["_effective_spec"] = updated
    result["preview"]["envelope"] = {
        "status": "resolved",
        "design_digest": solved_design.design_digest,
        "source": solved_design.intent.source,
    }
    auto_review = False
    if solved_design.intent.sizing_mode == "auto_from_components":
        auto_review = True
        result["sizing_assumptions"] = list(solved_design.assumptions)
        result["warnings"].append(
            "Electrical capacity envelope was auto-estimated from PAN/OND files (sizing_mode='auto_from_components'); review sizing_assumptions before engineering signoff"
        )
    return updated, solved_design.capacity_plan, auto_review, False
