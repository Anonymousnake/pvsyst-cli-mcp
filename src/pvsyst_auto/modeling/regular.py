"""Regular fixed-tilt ground_sheds design resolver shared with unified modeling contracts."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from pvsyst_auto.engineering.sizing import _resolve_loose_component, suggest_sizing
from pvsyst_auto.modeling.contracts import (
    BackendPlan,
    COMPILER_VERSION,
    DesignIntent,
    SolvedDesign,
    compute_design_digest,
    sha256_file_bytes,
)
from pvsyst_auto.modeling.diagnostics import PHYSICAL_INFEASIBLE, ModelingDiagnostic
from pvsyst_auto.modeling.electrical import (
    build_orientation_reconciliation,
    build_physical_inverters,
    solve_regular_fixed_dimensions,
)

VALID_SLOT_POLICIES = frozenset(("auto", "locked", "allow_empty_slots"))


def _pan_dim(fields: dict[str, Any], *keys: str, default: float) -> float:
    import math

    for k in keys:
        raw = fields.get(k)
        if isinstance(raw, list) and raw:
            item = raw[0]
            raw = item[1] if isinstance(item, tuple) and len(item) >= 2 else item
        if raw is not None:
            try:
                val = float(raw)
                if val > 0 and math.isfinite(val):
                    return val
            except (TypeError, ValueError):
                pass
    return default


def _req_val(elec: dict[str, Any], key: str, label: str) -> float:
    import math

    entry = (elec.get("fields") or {}).get(key)
    if isinstance(entry, dict) and entry.get("status") == "declared":
        val = float(entry["value"])
        if math.isfinite(val) and val > 0:
            return val
    raise ValueError(f"{label} does not declare a positive {key}")


def resolve_regular_fixed_design(
    store,
    *,
    pan_name: str,
    ond_name: str,
    target_dc_kw: float | None,
    tilt_deg: float,
    azimuth_deg: float,
    locked_shed_count: int | None = None,
    locked_rows: int | None = None,
    locked_cols: int | None = None,
    auto_sizing: dict[str, Any] | None = None,
    slot_policy: str = "auto",
    layout_geometry: dict[str, Any] | None = None,
    project_settings: dict[str, Any] | None = None,
) -> tuple[SolvedDesign | None, BackendPlan | None, list[ModelingDiagnostic], dict[str, Any] | None]:
    """Resolve a regular fixed-tilt ground_sheds design, aligning 3D grid dims with electrical stringing."""
    from pvsyst_auto.components.store import electrical_inventory
    from pvsyst_auto.pvobject import pan_validation_fields
    from pvsyst_auto.workflows.utility_validation import plan_utility_capacity

    diags: list[ModelingDiagnostic] = []
    if slot_policy not in VALID_SLOT_POLICIES:
        raise ValueError("slot_policy must be 'auto', 'locked', or 'allow_empty_slots'")
    opts = {k: v for k, v in (auto_sizing or {}).items() if k != "slot_policy" and v is not None}
    pan_path, _, pan_text = _resolve_loose_component(store.components, "PAN", pan_name)
    ond_path, _, ond_text = _resolve_loose_component(store.components, "OND", ond_name)
    pan_elec = electrical_inventory("PAN", pan_text)
    ond_elec = electrical_inventory("OND", ond_text)
    pan_fields = pan_validation_fields(pan_text)
    pnom_w = _req_val(pan_elec, "PNom", "PAN")
    pnom_ac_kw = _req_val(ond_elec, "PNomConv", "OND")
    nb_mppt_f = (ond_elec.get("fields") or {}).get("NbMPPT") or {}
    mppt_per_inv = max(1, int(nb_mppt_f["value"]) if nb_mppt_f.get("status") == "declared" else 1)
    w_m = _pan_dim(pan_fields, "Width", "LargApp", default=1.134)
    h_m = _pan_dim(pan_fields, "Height", "LongApp", default=2.278)
    mod_area = w_m * h_m

    all_locked = locked_shed_count is not None and locked_rows is not None and locked_cols is not None
    eff_target_dc = target_dc_kw
    if all_locked and eff_target_dc is None:
        eff_target_dc = round(locked_shed_count * locked_rows * locked_cols * pnom_w / 1000.0, 3)
    if eff_target_dc is None:
        diags.append(
            ModelingDiagnostic(
                PHYSICAL_INFEASIBLE,
                "target_dc_kw",
                "Provide target_dc_kw or lock all three regular 3D dimensions (shed_count, module_rows, module_columns).",
            )
        )
        return None, None, diags, None

    if all_locked:
        slot_cap_kw = (locked_shed_count * locked_rows * locked_cols) * pnom_w / 1000.0
        if eff_target_dc > slot_cap_kw * 1.0001:
            diags.append(
                ModelingDiagnostic(
                    PHYSICAL_INFEASIBLE,
                    "ground_layout",
                    f"Locked 3D grid ({locked_shed_count}x{locked_rows}x{locked_cols} = {locked_shed_count * locked_rows * locked_cols} slots, "
                    f"{slot_cap_kw:.2f} kWp) is smaller than target_dc_kw ({eff_target_dc:.2f} kWp).",
                )
            )
            return None, None, diags, None

    suggested = suggest_sizing(
        store,
        pan_name=Path(pan_name).name,
        ond_name=Path(ond_name).name,
        target_dc_kw=eff_target_dc,
        **opts,
    )
    if suggested.get("status") != "ready" or suggested.get("capacity") is None:
        for iss in suggested.get("issues") or ():
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, str(iss.get("field", "sizing")), str(iss.get("message", iss))))
        return None, None, diags, suggested

    pan_info = {"name": Path(pan_name).name, "path": str(pan_path), "electrical": pan_elec}
    ond_info = {"name": Path(ond_name).name, "path": str(ond_path), "electrical": ond_elec}
    cap_plan = plan_utility_capacity(store, pan_info, ond_info, suggested["capacity"], require_even_strings=False)
    if cap_plan.get("status") != "ready":
        for iss in cap_plan.get("issues") or ():
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, str(iss.get("field", "capacity")), str(iss.get("message", iss))))
        return None, None, diags, suggested

    wired_mods = int(cap_plan["module_count"])
    s_mod = int(cap_plan["series_modules"])
    if all_locked:
        avail_slots = locked_shed_count * locked_rows * locked_cols
        if wired_mods > avail_slots:
            max_str = avail_slots // max(1, s_mod)
            if max_str < 1:
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        "ground_layout",
                        f"Locked 3D grid ({avail_slots} slots) is smaller than one {s_mod}-module string.",
                    )
                )
                return None, None, diags, suggested
            fit_target = round(max_str * s_mod * pnom_w / 1000.0, 3)
            suggested = suggest_sizing(
                store,
                pan_name=Path(pan_name).name,
                ond_name=Path(ond_name).name,
                target_dc_kw=fit_target,
                **{**opts, "capacity_tolerance_pct": max(float(opts.get("capacity_tolerance_pct", 8.0)), 15.0)},
            )
            if suggested.get("status") == "ready" and suggested.get("capacity"):
                cap_plan = plan_utility_capacity(store, pan_info, ond_info, suggested["capacity"], require_even_strings=False)
                wired_mods = int(cap_plan["module_count"])
                s_mod = int(cap_plan["series_modules"])

    dims, avail_slots, dim_err = solve_regular_fixed_dimensions(
        wired_mods,
        locked_shed_count=locked_shed_count,
        locked_rows=locked_rows,
        locked_cols=locked_cols,
        series_modules=s_mod,
        slot_policy=slot_policy,
    )
    if dim_err is not None or dims is None:
        diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, "ground_layout", dim_err or "Unable to resolve 3D shed dimensions."))
        return None, None, diags, suggested
    cap_plan = dict(cap_plan)
    cap_plan["reconciled_available_slots"] = avail_slots

    subarrays = list(cap_plan.get("subarray_allocations") or [])
    if not subarrays:
        subarrays = [{
            "orientation_id": 1,
            "label": "Regular_1",
            "n_mod_serie": int(cap_plan["series_modules"]),
            "n_string_ch": int(cap_plan["string_count"]),
            "n_inverter": int(cap_plan["inverter_count"]),
            "n_inv_mppt": None,
            "power_sharing_inverter_id": -1,
        }]

    cluster_meta = [{
        "orientation_id": 1,
        "label": "Regular_1",
        "tilt_deg": float(tilt_deg),
        "azimuth_deg": float(azimuth_deg),
        "table_count": dims["shed_count"],
        "available_slots": avail_slots,
        "installed_modules": wired_mods,
        "collector_area_m2": round(avail_slots * mod_area, 2),
    }]
    orient_recons = build_orientation_reconciliation(
        cluster_meta, subarrays, module_area_m2=mod_area, pnom_w=pnom_w, source="regular"
    )
    phys_invs = build_physical_inverters(
        subarrays, ond_name=Path(ond_name).name, pnom_ac_kw=pnom_ac_kw, mppt_per_inv=mppt_per_inv, pnom_w=pnom_w
    )
    file_hashes = {
        k: v
        for k, v in (("pan", sha256_file_bytes(pan_path)), ("ond", sha256_file_bytes(ond_path)))
        if v
    }
    locked_dims = {
        k: v
        for k, v in (
            ("shed_count", locked_shed_count),
            ("module_rows", locked_rows),
            ("module_columns", locked_cols),
        )
        if v is not None
    }
    float_geom_keys = ("pitch_m", "collector_width_m", "spacing_x_m", "spacing_y_m", "base_slope_deg")
    str_geom_keys = ("model_mode", "module_orientation")
    norm_geom: dict[str, Any] = {}
    if isinstance(layout_geometry, dict):
        for k in float_geom_keys:
            if layout_geometry.get(k) is not None and not isinstance(layout_geometry[k], bool):
                norm_geom[k] = round(float(layout_geometry[k]), 4)
        for k in str_geom_keys:
            if layout_geometry.get(k) is not None:
                norm_geom[k] = str(layout_geometry[k])
    effective_layout = {**norm_geom, **dims}
    if "pitch_m" in effective_layout and float(effective_layout["pitch_m"]) > 0:
        mod_orient = str(effective_layout.get("module_orientation") or "portrait").strip().lower()
        chord = h_m if mod_orient != "landscape" else w_m
        effective_layout["gcr"] = round((dims["module_rows"] * chord) / float(effective_layout["pitch_m"]), 4)
    intent = DesignIntent(
        source="regular",
        scope="ground_sheds",
        sizing_mode="auto_from_components",
        slot_policy=slot_policy,
        pan_name=Path(pan_name).name,
        ond_name=Path(ond_name).name,
        target_dc_kw=eff_target_dc,
        locked_dimensions=locked_dims,
        limits={**opts, **(project_settings or {})},
    )
    digest = compute_design_digest(
        intent=intent,
        file_hashes=file_hashes,
        orientations=orient_recons,
        subarrays=subarrays,
        resolved_layout=effective_layout,
    )
    solved = SolvedDesign(
        design_digest=digest,
        intent=intent,
        field_type="RegularSheds",
        module_area_m2=round(mod_area, 5),
        module_pnom_w=pnom_w,
        inverter_pnom_ac_kw=pnom_ac_kw,
        mppt_per_inverter=mppt_per_inv,
        orientations=tuple(orient_recons),
        physical_inverters=tuple(phys_invs),
        subarrays=tuple(subarrays),
        capacity_plan=cap_plan,
        resolved_layout=effective_layout,
        string_window={
            "soft_min": int((suggested.get("recommended") or {}).get("series_modules", s_mod)),
            "strict_min": int((suggested.get("recommended") or {}).get("series_modules", s_mod)),
            "ideal": s_mod,
            "max": int((suggested.get("recommended") or {}).get("series_modules", s_mod)),
        },
        assumptions=tuple(suggested.get("assumptions") or ()),
        file_hashes=file_hashes,
    )
    plan = BackendPlan(
        design_digest=digest,
        backend="pvsyst_8.1.7",
        compiler_version=COMPILER_VERSION,
        fidelity="exact" if solved.total_unwired_slots == 0 else "approximate",
        subarrays=tuple(subarrays),
        ground_layout_overrides=dims,
        notes=(
            (f"{solved.total_unwired_slots} spare slot(s) left unwired on locked {dims['shed_count']}x{dims['module_rows']}x{dims['module_columns']} grid.",)
            if solved.total_unwired_slots > 0
            else ()
        ),
    )
    return solved, plan, diags, suggested
