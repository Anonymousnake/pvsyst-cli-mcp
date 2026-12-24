"""Unified ground design resolver for tracker, dome, strict, and explicit-subarray specs."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from pvsyst_auto.modeling._ground_geometry import (
    flat_layout, resolve_utility_field_type, resolved_geometry, tracker_geometry,
)
from pvsyst_auto.modeling.contracts import (
    BackendPlan,
    COMPILER_VERSION,
    DesignIntent,
    SolvedDesign,
    compute_design_digest,
    sha256_file_bytes,
)
from pvsyst_auto.modeling.diagnostics import PHYSICAL_INFEASIBLE, ModelingDiagnostic
from pvsyst_auto.modeling.electrical import build_orientation_reconciliation, build_physical_inverters
from pvsyst_auto.modeling.regular import _req_val, ground_module_dimensions


def extract_layout_pitch_gcr(
    spec: dict[str, Any],
    *,
    width_m: float,
    height_m: float,
) -> tuple[float | None, float | None]:
    """Return the pitch and coverage used by native synthesis, including defaults."""
    scope = spec.get("scope") or "ground_sheds"
    layout = spec.get("ground_layout") or {}
    try:
        geom = resolved_geometry(scope, layout, width_m, height_m)
    except (TypeError, ValueError, ZeroDivisionError):
        return None, None
    return geom["pitch_m"], geom["gcr"]


def _canonical_ground_limits(spec: dict[str, Any], *, pitch_m: float | None, gcr: float | None) -> dict[str, Any]:
    """Capture geometry and option settings that affect the compiled PVsyst variant."""
    layout = flat_layout(spec.get("ground_layout"))
    if spec.get("scope") == "ground_tracker":
        layout.update(tracker_geometry(layout, spec.get("azimuth")))
    return {
        "tilt": spec.get("tilt"),
        "azimuth": spec.get("azimuth"),
        "pitch_m": pitch_m,
        "gcr": gcr,
        "ground_layout": layout,
        "monthly_albedo": spec.get("monthly_albedo"),
        "bifacial": spec.get("bifacial"),
        "transformers": spec.get("transformers"),
        "losses": spec.get("losses"),
        "terrain": layout.get("terrain"),
        "obstacles": layout.get("obstacles"),
        "shade_aware_mppt": bool(spec.get("shade_aware_mppt", False)),
        "shade_mppt_groups": spec.get("shade_mppt_groups"),
    }


def resolve_generic_ground_design(
    store,
    *,
    spec: dict[str, Any],
    pan_info: dict[str, Any],
    ond_info: dict[str, Any],
) -> tuple[SolvedDesign | None, BackendPlan | None, list[ModelingDiagnostic], dict[str, Any] | None]:
    """Resolve tracker, dome, strict, or explicit-subarray ground designs into a SolvedDesign with digest."""
    from pvsyst_auto.components.store import electrical_inventory
    from pvsyst_auto.engineering.sizing import _resolve_loose_component, prepare_design_envelope, suggest_sizing
    from pvsyst_auto.pvobject import pan_validation_fields
    from pvsyst_auto.workflows.design_helpers import ElectricalLimitError, SUBARRAY_ENV_KEYS, build_explicit_subarrays_plan
    from pvsyst_auto.workflows.utility_validation import plan_utility_capacity

    scope = str(spec.get("scope") or "ground_sheds")
    if scope not in ("ground_sheds", "ground_tracker", "ground_dome"):
        return None, None, [], None

    layout = flat_layout(spec.get("ground_layout"))
    pan_name = Path(pan_info["name"]).name
    ond_name = Path(ond_info["name"]).name
    pan_path, _, pan_text = _resolve_loose_component(store.components, "PAN", pan_name)
    ond_path, _, ond_text = _resolve_loose_component(store.components, "OND", ond_name)
    pan_elec = pan_info.get("electrical") or electrical_inventory("PAN", pan_text)
    ond_elec = ond_info.get("electrical") or electrical_inventory("OND", ond_text)
    pan_fields = pan_validation_fields(pan_text)
    pnom_w = _req_val(pan_elec, "PNom", "PAN")
    pnom_ac_kw = _req_val(ond_elec, "PNomConv", "OND")
    nb_mppt_f = (ond_elec.get("fields") or {}).get("NbMPPT") or {}
    mppt_per_inv = max(1, int(nb_mppt_f["value"]) if nb_mppt_f.get("status") == "declared" else 1)
    w_m, h_m = ground_module_dimensions(pan_fields)
    mod_area = w_m * h_m

    diags: list[ModelingDiagnostic] = []
    sizing_mode = str(spec.get("sizing_mode") or "strict")
    target = float(spec["target_dc_kw"]) if spec.get("target_dc_kw") is not None else None
    explicit_subarrays = spec.get("subarrays")
    raw_sugg: dict[str, Any] | None = None
    assumptions: tuple[str, ...] = ()

    if explicit_subarrays is not None:
        gl_sub = layout.get("sub_orientations")
        env_opts = {k: v for k, v in (spec.get("auto_sizing") or {}).items() if k in SUBARRAY_ENV_KEYS and v is not None}
        try:
            cap_plan = build_explicit_subarrays_plan(
                store, pan_info, ond_info, explicit_subarrays, target_dc_kw=target,
                orientations_count=(len(gl_sub) if isinstance(gl_sub, list) else None),
                sub_orientations=(gl_sub if isinstance(gl_sub, list) else None),
                enforce_mppt_window=spec.get("purpose") == "as_built",
                strict_dc_match=spec.get("purpose") == "as_built",
                **env_opts,
            )
        except ElectricalLimitError as exc:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, "subarrays", str(exc)))
            return None, None, diags, None
    elif sizing_mode == "auto_from_components":
        if target is None:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, "target_dc_kw", "Provide a positive target_dc_kw for auto_from_components sizing."))
            return None, None, diags, None
        auto_opts = {k: v for k, v in (spec.get("auto_sizing") or {}).items() if k != "slot_policy" and v is not None}
        asym_supported = scope in ("ground_sheds", "ground_tracker") and not (
            layout.get("sub_orientations") or layout.get("pvc_orientation_tolerance_deg") is not None
        )
        if auto_opts.get("allow_asymmetric_mppt") is None:
            auto_opts["allow_asymmetric_mppt"] = asym_supported
        suggested = suggest_sizing(
            store, pan_name=pan_name, ond_name=ond_name, target_dc_kw=target,
            require_even_strings=(scope == "ground_dome"), **auto_opts,
        )
        raw_sugg = suggested
        if suggested.get("status") != "ready" or suggested.get("capacity") is None:
            for iss in suggested.get("issues") or ():
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, str(iss.get("field", "auto_sizing")) if isinstance(iss, dict) else "auto_sizing", str(iss.get("message", iss)) if isinstance(iss, dict) else str(iss)))
            return None, None, diags, suggested
        assumptions = tuple(str(a) for a in (suggested.get("assumptions") or ()))
        cap_plan = plan_utility_capacity(store, pan_info, ond_info, suggested["capacity"], require_even_strings=(scope == "ground_dome"))
    elif spec.get("electrical_design") is not None:
        if target is None:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, "target_dc_kw", "Provide target_dc_kw alongside electrical_design."))
            return None, None, diags, None
        req = dict(spec["electrical_design"])
        req["target_dc_kw"] = target
        env = prepare_design_envelope(pan_elec, ond_elec, req)
        raw_sugg = env
        if env.get("status") != "ready" or env.get("capacity") is None:
            for iss in env.get("issues") or ():
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, str(iss.get("field", "electrical_design")) if isinstance(iss, dict) else "electrical_design", str(iss.get("message", iss)) if isinstance(iss, dict) else str(iss)))
            return None, None, diags, env
        cap_plan = plan_utility_capacity(store, pan_info, ond_info, env["capacity"], require_even_strings=(scope == "ground_dome"))
    elif spec.get("capacity") is not None:
        cap_plan = plan_utility_capacity(store, pan_info, ond_info, spec["capacity"], require_even_strings=(scope == "ground_dome"))
    else:
        return None, None, [], None

    if cap_plan.get("status") != "ready":
        for iss in cap_plan.get("issues") or ():
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, str(iss.get("field", "template_capacity")) if isinstance(iss, dict) else "template_capacity", str(iss.get("message", iss)) if isinstance(iss, dict) else str(iss)))
        return None, None, diags, raw_sugg

    subarrays = list(cap_plan.get("subarray_allocations") or [])
    if not subarrays:
        subarrays = [{
            "orientation_id": 1,
            "label": f"{scope}_1",
            "n_mod_serie": int(cap_plan["series_modules"]),
            "n_string_ch": int(cap_plan["string_count"]),
            "n_inverter": int(cap_plan["inverter_count"]),
            "n_inv_mppt": None,
            "power_sharing_inverter_id": -1,
        }]

    wired_mods = int(cap_plan["module_count"])
    shed_cnt = int(layout["shed_count"]) if (type(layout.get("shed_count")) is int and layout["shed_count"] >= 1) else None
    mod_rows = int(layout["module_rows"]) if (type(layout.get("module_rows")) is int and layout["module_rows"] >= 1) else None
    mod_cols = int(layout["module_columns"]) if (type(layout.get("module_columns")) is int and layout["module_columns"] >= 1) else None
    sub_orients = layout.get('sub_orientations')
    all_locked = bool(
        not sub_orients and shed_cnt
        and mod_rows
        and mod_cols
        and str(layout.get("model_mode") or "").lower() == "3d"
        and layout.get("site_polygon") is None
        and layout.get("dxf_name") is None
        and layout.get("gis_name") is None
        and layout.get("max_table_columns") is None
    )
    faces_per_shed = 2 if scope == "ground_dome" else 1
    avail_slots = (shed_cnt * mod_rows * mod_cols * faces_per_shed) if all_locked else wired_mods
    if all_locked and avail_slots < wired_mods:
        diags.append(
            ModelingDiagnostic(
                PHYSICAL_INFEASIBLE,
                "ground_layout",
                f"Locked 3D grid ({shed_cnt}x{mod_rows}x{mod_cols}"
                + ("x2 dome faces" if faces_per_shed == 2 else "")
                + f" = {avail_slots} slots) is smaller than wired electrical modules ({wired_mods}).",
            )
        )
        return None, None, diags, raw_sugg
    geometry = resolved_geometry(scope, layout, w_m, h_m, spec.get("azimuth"))

    if scope == "ground_tracker":
        tilt_deg = 0.0
        azim_deg = float(geometry["axis_azimuth_deg"])
        field_type = "Tracker"
    elif scope == "ground_dome":
        from pvsyst_auto.scene.dome import DEFAULT_DOME_TILT_DEG, opposite_azimuth_deg
        tilt_deg = float(spec["tilt"]) if spec.get("tilt") is not None else DEFAULT_DOME_TILT_DEG
        azim_deg = float(spec.get("azimuth") if spec.get("azimuth") is not None else 0.0)
        field_type = "Dome"
    else:
        tilt_deg = float(spec.get("tilt") if spec.get("tilt") is not None else 20.0)
        azim_deg = float(spec.get("azimuth") if spec.get("azimuth") is not None else 0.0)
        field_type = "Fixed"

    if isinstance(sub_orients, list) and sub_orients:
        from pvsyst_auto.scene.orientations import orientation_dimensions
        from pvsyst_auto.workflows.utility_validation import _apportion_sub_orientations
        _, multi_3d = resolve_utility_field_type(scope, layout)
        if not cap_plan.get('explicit_subarrays'):
            try:
                apportioned = _apportion_sub_orientations(sub_orients, cap_plan)
            except (KeyError, ValueError, TypeError, ZeroDivisionError) as exc:
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, 'ground_layout.sub_orientations', str(exc)))
                return None, None, diags, raw_sugg
            if not cap_plan.get('subarray_allocations'):
                subarrays = [{**row, 'orientation_id':idx} for idx,row in enumerate(apportioned,1)]
        cluster_meta = []
        for idx_o, so in enumerate(sub_orients, start=1):
            oid = int(so.get("orientation_id") or idx_o)
            mods_o = sum(int(sa["n_mod_serie"]) * int(sa["n_string_ch"]) for sa in subarrays if int(sa.get("orientation_id") or 1) == oid)
            if not mods_o:
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f'ground_layout.sub_orientations[{idx_o-1}]',
                                                'Every declared orientation needs at least one wired module'))
                return None,None,diags,raw_sugg
            slots_o = mods_o
            tables = int(so.get('shed_count') or shed_cnt or 10)
            if multi_3d:
                dims = {**so, 'module_count':mods_o, 'shed_count':tables}
                _,_,tables = orientation_dimensions(dims,mod_rows or 2)
                if all(so.get(k) for k in ('module_rows','module_columns','shed_count')):
                    slots_o = so['module_rows']*so['module_columns']*so['shed_count']
                    if slots_o < mods_o:
                        diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, f'ground_layout.sub_orientations[{idx_o-1}]',
                            f'Orientation {oid} has {slots_o} positions for {mods_o} wired modules'))
                        return None,None,diags,raw_sugg
            cluster_meta.append({
                "orientation_id": oid,
                "label": str(so.get("label") or f"Orient_{oid}"),
                "tilt_deg": float(so.get("tilt", so.get("tilt_deg",tilt_deg))),
                "azimuth_deg": float(so.get("azimuth", so.get("azimuth_deg",azim_deg))),
                "table_count": tables,
                "available_slots": slots_o,
                "installed_modules": mods_o,
                "collector_area_m2": round(slots_o * mod_area, 2),
            })
        orient_subarrays = subarrays
    elif scope == "ground_dome" and avail_slots % 2 == 0 and wired_mods % 2 == 0 and all(
        int(sa["n_string_ch"]) % 2 == 0 for sa in subarrays
    ):
        face_tables = shed_cnt or 1
        face_slots = avail_slots // 2
        face_mods = wired_mods // 2
        face_area = round(face_slots * mod_area, 2)
        cluster_meta = [
            {
                "orientation_id": 1,
                "label": "Dome_Front",
                "tilt_deg": tilt_deg,
                "azimuth_deg": azim_deg,
                "table_count": face_tables,
                "available_slots": face_slots,
                "installed_modules": face_mods,
                "collector_area_m2": face_area,
            },
            {
                "orientation_id": 2,
                "label": "Dome_Back",
                "tilt_deg": tilt_deg,
                "azimuth_deg": opposite_azimuth_deg(azim_deg),
                "table_count": face_tables,
                "available_slots": face_slots,
                "installed_modules": face_mods,
                "collector_area_m2": face_area,
            },
        ]
        orient_subarrays = [
            {**sa, "orientation_id": oid, "n_string_ch": int(sa["n_string_ch"]) // 2}
            for sa in subarrays
            for oid in (1, 2)
        ]
        phys_subarrays = [{**sa, "orientation_ids": (1, 2)} for sa in subarrays]
    else:
        cluster_meta = [{
            "orientation_id": 1,
            "label": f"{field_type}_1",
            "tilt_deg": tilt_deg,
            "azimuth_deg": azim_deg,
            "table_count": (shed_cnt or 1) * faces_per_shed,
            "available_slots": avail_slots,
            "installed_modules": wired_mods,
            "collector_area_m2": round(avail_slots * mod_area, 2),
        }]
        orient_subarrays = subarrays
        phys_subarrays = subarrays

    orients = build_orientation_reconciliation(
        cluster_meta,
        orient_subarrays,
        module_area_m2=mod_area,
        pnom_w=pnom_w,
        source="regular",
    )
    phys_invs = build_physical_inverters(
        phys_subarrays if not (isinstance(sub_orients, list) and sub_orients) else subarrays,
        ond_name=ond_name,
        pnom_ac_kw=pnom_ac_kw,
        mppt_per_inv=mppt_per_inv,
        pnom_w=pnom_w,
    )

    locked_dims = {
        k: int(layout[k])
        for k in ("shed_count", "module_rows", "module_columns")
        if type(layout.get(k)) is int and layout[k] >= 1
    }
    intent = DesignIntent(
        source="regular",
        scope=scope,
        sizing_mode=sizing_mode,
        slot_policy=str((spec.get("auto_sizing") or {}).get("slot_policy") or "auto"),
        pan_name=pan_name,
        ond_name=ond_name,
        target_dc_kw=target,
        locked_dimensions=locked_dims,
        explicit_subarrays=tuple(dict(s) for s in explicit_subarrays) if explicit_subarrays is not None else None,
        limits=_canonical_ground_limits(spec, pitch_m=geometry["pitch_m"], gcr=geometry["gcr"]),
    )
    file_hashes = {
        k: v
        for k, v in (("pan", sha256_file_bytes(pan_path)), ("ond", sha256_file_bytes(ond_path)))
        if v is not None
    }
    if spec.get('_source_binding'):
        file_hashes['design_sources'] = spec['_source_binding']
    resolved_layout = {
        **locked_dims, **geometry,
        **{k: layout[k] for k in ("model_mode", "module_orientation", "spacing_x_m", "setback_m",
                                  "exclusion_zones", "ground_clearance_m", "base_slope_deg") if k in layout},
    }
    if sub_orients and multi_3d:
        resolved_layout['module_dimensions_m'] = [w_m, h_m]
    digest = compute_design_digest(
        intent=intent,
        file_hashes=file_hashes,
        orientations=orients,
        subarrays=subarrays,
        resolved_layout=resolved_layout,
    )
    if not sub_orients:
        # The scene adapter uses module dimensions to pass the regular layout through.
        # These preview-only dimensions must not invalidate existing native design digests.
        resolved_layout["module_dimensions_m"] = [w_m, h_m]
    s_mod = int(cap_plan.get("series_modules") or subarrays[0]["n_mod_serie"])
    solved = SolvedDesign(
        design_digest=digest,
        intent=intent,
        field_type=field_type,
        module_area_m2=round(mod_area, 5),
        module_pnom_w=pnom_w,
        inverter_pnom_ac_kw=pnom_ac_kw,
        mppt_per_inverter=mppt_per_inv,
        orientations=tuple(orients),
        physical_inverters=tuple(phys_invs),
        subarrays=tuple(subarrays),
        capacity_plan=dict(cap_plan),
        resolved_layout=resolved_layout,
        string_window={
            "soft_min": s_mod,
            "strict_min": s_mod,
            "ideal": s_mod,
            "max": s_mod,
        },
        assumptions=assumptions,
        file_hashes=file_hashes,
    )
    bplan = BackendPlan(
        design_digest=digest,
        backend="pvsyst_8.1.7",
        compiler_version=COMPILER_VERSION,
        fidelity="exact" if solved.total_unwired_slots == 0 else "approximate",
        subarrays=tuple(subarrays),
        ground_layout_overrides={},
        notes=(),
    )
    return solved, bplan, [], raw_sugg


def fast_lookup_explicit_components(store, spec: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Run only the component half of discovery for explicit, template-independent designs."""
    if spec.get("template_project") or spec.get("variant"):
        return None
    selectors = [(kind, spec.get(key)) for kind, key in (("PAN", "module"), ("OND", "inverter"))]
    if any(not isinstance(sel, dict) or not isinstance(sel.get("file_name"), str) or not sel["file_name"].strip()
           for _, sel in selectors):
        return None

    # With a filename _resolve checks only the workspace/builtin paths, never the project catalog.
    # Reuse the full discovery verifier, including identity filters and workspace shadowing.
    from pvsyst_auto.engineering.review import _public, _resolve, _select
    basic = {"status": "ready", "candidates": {"templates": []}, "issues": [], "warnings": [],
             "fast_direct_lookup": True,
             "selection_rule": "Explicit loose filenames and declared identities; no project template was inspected."}
    components = {}
    try:
        for kind, sel in selectors:
            manufacturer, model = sel.get("manufacturer") or "", sel.get("model") or ""
            if not isinstance(manufacturer, str) or not isinstance(model, str):
                return None
            candidates = _resolve(store.components, kind, sel["file_name"], manufacturer, model, basic)
            basic["candidates"][kind] = [_public(item) for item in candidates]
            selected = _select(kind, candidates, basic)
            if selected is None or basic["issues"]:
                return None
            components[kind] = _public(selected)
    except (ValueError, OSError, KeyError):
        return None
    basic.update(selected=components, resolved_components=components)
    return basic, components


def preflight_digest_guard(
    store,
    *,
    spec: dict[str, Any],
    discover_fn,
    result: dict[str, Any],
    preview_scene_out: dict[str, Any],
    verbose: bool,
    compact_fn,
) -> tuple[bool, dict[str, Any] | None]:
    """Verify expected_design_digest / edit.expected_design_digest purely locally before any CLI call.

    Returns ``(blocked, pre_resolved)``. When the request has no expected digest, returns ``(False, None)``
    so normal preflight order is completely preserved.
    """
    top_dg = spec.get("expected_design_digest")
    edit_raw = spec.get("edit")
    edit_dg = edit_raw.get("expected_design_digest") if isinstance(edit_raw, dict) else None
    if top_dg is None and edit_dg is None:
        return False, None
    if top_dg is not None and edit_dg is not None and str(top_dg).strip().lower() != str(edit_dg).strip().lower():
        diag = ModelingDiagnostic(
            PHYSICAL_INFEASIBLE,
            "expected_design_digest",
            f"Conflicting expected_design_digest ({str(top_dg)[:12]}...) and edit.expected_design_digest ({str(edit_dg)[:12]}...).",
        )
        result["modeling_diagnostics"] = [diag.to_dict()]
        result["issues"].append(diag.to_issue())
        return True, None
    fast_hit = fast_lookup_explicit_components(store, spec)
    if fast_hit is not None:
        basic, components = fast_hit
    else:
        try:
            basic = discover_fn(None)
        except Exception:
            return False, None
        resolved = basic.get("resolved_components") or {}
        if basic.get("selected") and {"PAN", "OND"} <= set(basic["selected"]):
            components = {"PAN": basic["selected"]["PAN"], "OND": basic["selected"]["OND"]}
        elif {"PAN", "OND"} <= set(resolved):
            components = {"PAN": resolved["PAN"], "OND": resolved["OND"]}
        else:
            return False, None
    from pvsyst_auto.modeling.resolve import apply_ground_resolution
    try:
        new_spec, utility_plan, auto_sizing_review, res_blocked = apply_ground_resolution(
            store, spec=spec, components=components, result=result, preview_scene_out=preview_scene_out,
        )
    except Exception as exc:
        result["issues"].append({"field": "design_envelope", "message": str(exc)})
        return True, None
    result["preview"]["discovery"] = basic if verbose else compact_fn(basic)
    result["selected"] = components
    if res_blocked:
        return True, None
    return False, {
        "basic": basic,
        "components": components,
        "spec": new_spec,
        "utility_plan": utility_plan,
        "auto_sizing_review": auto_sizing_review,
    }
