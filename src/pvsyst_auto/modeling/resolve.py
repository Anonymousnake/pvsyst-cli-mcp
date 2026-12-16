"""Unified ground PV design resolver shared by pvsyst_suggest_sizing and pvsyst_simulate_design."""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any

from pvsyst_auto.engineering.sizing import (
    DEFAULT_ALPHA_ISC_PCT_PER_C,
    DEFAULT_BETA_VMP_PCT_PER_C,
    _infer_beta_voc_pct,
    _inspect_ond_mppt_limits,
    _resolve_loose_component,
    suggest_sizing,
)
from pvsyst_auto.modeling.contracts import (
    BackendPlan,
    COMPILER_VERSION,
    DesignIntent,
    SOLVER_VERSION,
    OrientationReconciliation,
    SolvedDesign,
    compute_design_digest,
    sha256_file_bytes,
)
from pvsyst_auto.modeling.diagnostics import (
    BACKEND_UNSUPPORTED,
    CLI_UNVERIFIED_WARNING,
    PHYSICAL_INFEASIBLE,
    ModelingDiagnostic,
)
from pvsyst_auto.modeling.electrical import (
    build_orientation_reconciliation,
    build_physical_inverters,
)
from pvsyst_auto.modeling.regular import VALID_SLOT_POLICIES, _pan_dim, _req_val, resolve_regular_fixed_design
from pvsyst_auto.scene._pvc_capacity import pvc_capacity
from pvsyst_auto.scene.cad_import import parse_pvc_141
from pvsyst_auto.scene.pvc_clustering import build_pvc_explicit_subarray_blocks, cluster_fixed_pvc_orientations
from pvsyst_auto.validation import finite_number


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


@dataclass(frozen=True)
class _PVCOrientation(OrientationReconciliation):
    module_face_area_m2: float
    slot_basis: str


class _PVCSolvedDesign(SolvedDesign):
    def summary_dict(self) -> dict[str, Any]:
        return {
            **super().summary_dict(),
            "module_face_area_m2": round(sum(o.module_face_area_m2 for o in self.orientations), 6),
            "slot_basis": ("area_cap_fallback" if any(o.slot_basis == "area_cap_fallback" for o in self.orientations)
                           else "table_grid_counts"),
        }


def resolve_pvc_design(
    store,
    *,
    pan_name: str,
    ond_name: str,
    pvc_name: str,
    pvc_orientation_tolerance_deg: float | None = 3.0,
    target_dc_kw: float | None = None,
    voltage_standard: str = "IEC",
    min_ambient_c: float = -10.0,
    min_operating_c: float = 0.0,
    max_operating_c: float = 65.0,
    min_dc_ac_ratio: float = 0.85,
    max_dc_ac_ratio: float = 1.25,
    beta_voc_pct_per_c: float | None = None,
    beta_vmp_pct_per_c: float | None = None,
    alpha_isc_pct_per_c: float | None = None,
    pvc_subset: str | None = None,
    pvc_coordinate_system: str | None = None,
    site_latitude: float | None = None,
    slot_policy: str = "auto",
    explicit_subarrays: list[dict[str, Any]] | None = None,
    project_settings: dict[str, Any] | None = None,
    target_topology: dict[str, Any] | None = None,
) -> tuple[SolvedDesign | None, BackendPlan | None, list[ModelingDiagnostic]]:
    """Resolve a .pvc 3D scene and PAN/OND equipment into one verified SolvedDesign + BackendPlan."""
    from pvsyst_auto.components.store import electrical_inventory
    from pvsyst_auto.engineering.pvc_sizing import (
        _choose_cluster_stringing,
        _pack_blocks_onto_inverters,
        _split_orientation_mppt_blocks,
    )
    from pvsyst_auto.pvobject import pan_validation_fields
    from pvsyst_auto.workflows.design_helpers import build_explicit_subarrays_plan

    diags: list[ModelingDiagnostic] = []
    if slot_policy not in VALID_SLOT_POLICIES:
        raise ValueError("slot_policy must be 'auto', 'locked', or 'allow_empty_slots'")
    if isinstance(pvc_orientation_tolerance_deg, bool):
        raise ValueError("pvc_orientation_tolerance_deg must be a finite number")
    tol = (
        finite_number(pvc_orientation_tolerance_deg, "pvc_orientation_tolerance_deg", minimum=0.5, maximum=30.0)
        if pvc_orientation_tolerance_deg is not None
        else None
    )
    if voltage_standard not in ("IEC", "UL"):
        raise ValueError("voltage_standard must be 'IEC' or 'UL'")
    t_min = finite_number(min_ambient_c, "min_ambient_c", minimum=-60.0, maximum=40.0)
    t_op_min = finite_number(min_operating_c, "min_operating_c", minimum=-60.0, maximum=50.0)
    t_op_max = finite_number(max_operating_c, "max_operating_c", minimum=10.0, maximum=100.0)
    if not (t_min <= t_op_min <= t_op_max):
        raise ValueError("Require min_ambient_c <= min_operating_c <= max_operating_c")
    lo_r = finite_number(min_dc_ac_ratio, "min_dc_ac_ratio", minimum=0.4, maximum=2.5)
    hi_r = finite_number(max_dc_ac_ratio, "max_dc_ac_ratio", minimum=lo_r, maximum=3.0)
    eff_target_dc = (
        finite_number(target_dc_kw, "target_dc_kw", positive=True, maximum=10_000_000.0)
        if target_dc_kw is not None
        else None
    )

    ws_raw = getattr(store, "workspace", None) or getattr(getattr(store, "components", None), "workspace", None)
    if ws_raw is None:
        raise ValueError("pvc_name sizing requires a workspace-backed store")
    ws = Path(ws_raw)
    pan_path, _, pan_text = _resolve_loose_component(store.components, "PAN", pan_name)
    ond_path, _, ond_text = _resolve_loose_component(store.components, "OND", ond_name)
    pan_elec = electrical_inventory("PAN", pan_text)
    ond_elec = electrical_inventory("OND", ond_text)
    pan_fields = pan_validation_fields(pan_text)

    pnom_w = _req_val(pan_elec, "PNom", "PAN")
    voc_stc = _req_val(pan_elec, "Voc", "PAN")
    vmp_stc = _req_val(pan_elec, "Vmp", "PAN")
    imp_stc = _req_val(pan_elec, "Imp", "PAN")
    isc_stc = _req_val(pan_elec, "ISC", "PAN")
    v_max_mod = _req_val(pan_elec, "VMax" + voltage_standard, "PAN")
    pnom_ac_kw = _req_val(ond_elec, "PNomConv", "OND")
    vmpp_min = _req_val(ond_elec, "VMppMin", "OND")
    vmpp_max = _req_val(ond_elec, "VMPPMax", "OND")
    vabs_max = _req_val(ond_elec, "VAbsMax", "OND")
    v_abs_limit = min(vabs_max, v_max_mod)
    nb_mppt_f = (ond_elec.get("fields") or {}).get("NbMPPT") or {}
    mppt_per_inv = max(1, int(nb_mppt_f["value"]) if nb_mppt_f.get("status") == "declared" else 1)
    idc_f = (ond_elec.get("fields") or {}).get("IDCMax") or {}
    idc_max = float(idc_f["value"]) if idc_f.get("status") == "declared" and float(idc_f["value"]) > 0 else None

    w_m = _pan_dim(pan_fields, "Width", "LargApp", default=1.134)
    h_m = _pan_dim(pan_fields, "Height", "LongApp", default=2.278)
    mod_area = w_m * h_m

    assumptions: list[str] = []
    beta_voc = _infer_beta_voc_pct(pan_fields, voc_stc, beta_voc_pct_per_c, assumptions)
    beta_vmp = (
        finite_number(beta_vmp_pct_per_c, "beta_vmp_pct_per_c", minimum=-1.0, maximum=-0.05)
        if beta_vmp_pct_per_c is not None
        else DEFAULT_BETA_VMP_PCT_PER_C
    )
    alpha_isc = (
        finite_number(alpha_isc_pct_per_c, "alpha_isc_pct_per_c", minimum=0.0, maximum=0.3)
        if alpha_isc_pct_per_c is not None
        else DEFAULT_ALPHA_ISC_PCT_PER_C
    )

    cold_voc = max(voc_stc, voc_stc * (1.0 + (beta_voc / 100.0) * (t_min - 25.0)))
    cold_vmp = max(vmp_stc, vmp_stc * (1.0 + (beta_vmp / 100.0) * (t_op_min - 25.0)))
    hot_vmp = min(vmp_stc, vmp_stc * (1.0 + (beta_vmp / 100.0) * (t_op_max - 25.0)))
    mod_op_a = max(imp_stc, imp_stc * (1.0 + (alpha_isc / 100.0) * max(0.0, t_op_max - 25.0)))
    mod_sc_a = max(isc_stc, isc_stc * (1.0 + (alpha_isc / 100.0) * max(0.0, t_op_max - 25.0)))

    mppt_issues, uniform_isc = _inspect_ond_mppt_limits(ond_text)
    if mppt_issues:
        diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, "ond_name", "; ".join(mppt_issues)))
        return None, None, diags

    mppt_op_a = (
        (idc_max / mppt_per_inv)
        if (idc_max is not None and idc_max > 0)
        else max(mod_op_a * 2.0, (pnom_ac_kw * 1000.0 * 1.6) / (mppt_per_inv * max(vmpp_min, 0.5 * (vmpp_min + vmpp_max))))
    )
    max_spm = max(1, int(math.floor(mppt_op_a * 1.001 / mod_op_a)))
    if uniform_isc is not None and uniform_isc > 0:
        max_spm = max(1, min(max_spm, int(math.floor(uniform_isc * 1.001 / mod_sc_a))))

    s_max = int(math.floor(v_abs_limit / cold_voc))
    s_strict_max = min(s_max, int(math.floor(vmpp_max / cold_vmp)))
    s_strict_min = max(1, int(math.ceil(vmpp_min / hot_vmp)))
    s_soft_min = max(1, int(math.ceil((vmpp_min * 0.90) / hot_vmp)))
    v_nom_center = 0.5 * (vmpp_min + vmpp_max)
    s_ideal = max(s_strict_min, min(s_strict_max, int(round(v_nom_center / vmp_stc))))
    if s_soft_min > s_strict_max:
        diags.append(
            ModelingDiagnostic(
                PHYSICAL_INFEASIBLE,
                "module.inverter",
                f"No valid string length fits {pan_name} on {ond_name}: cold Voc limit allows at most {s_strict_max}S "
                f"while hot MPPT floor requires at least {s_soft_min}S.",
            )
        )
        return None, None, diags

    try:
        parsed = parse_pvc_141(
            ws,
            pvc_name,
            pvc_subset=pvc_subset,
            coordinate_system=pvc_coordinate_system or "gis_enu",
            site_latitude=site_latitude,
        )
    except ValueError as exc:
        diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, "ground_layout.pvc_name", str(exc)))
        return None, None, diags
    if parsed["scene_kind"] == "mixed":
        diags.append(
            ModelingDiagnostic(
                BACKEND_UNSUPPORTED,
                "ground_layout.pvc_name",
                f"{pvc_name} mixes fixed tables and trackers, which PVsyst cannot simulate in one variant; pass pvc_subset='fixed' or 'tracker'.",
            )
        )
        return None, None, diags

    if parsed["scene_kind"] == "fixed":
        if tol is not None:
            try:
                tagged_tables, clusters = cluster_fixed_pvc_orientations(
                    parsed["tables"], tol, is_south=(parsed.get("hemisphere") == "south")
                )
            except ValueError as exc:
                diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, "ground_layout.pvc_orientation_tolerance_deg", str(exc)))
                return None, None, diags
        else:
            tagged_tables = [{**t, "orientation_id": 1} for t in parsed["tables"]]
            mods_tot = parsed["inferred_module_count"]
            clusters = [{
                "orientation_id": 1,
                "tilt_deg": float(parsed.get("dominant_tilt_deg") or 20.0),
                "azimuth_deg": float(parsed.get("dominant_azimuth_deg") or 0.0),
                "table_count": len(parsed["tables"]),
                "module_count": mods_tot,
                "label": "PVC_Orient_1",
            }]
        scope = "ground_sheds"
        field_type = "RegularSheds"
    else:
        tagged_tables = [{**t, "orientation_id": 1} for t in parsed["tables"]]
        mods_tot = parsed["inferred_module_count"]
        clusters = [{
            "orientation_id": 1,
            "tilt_deg": 0.0,
            "azimuth_deg": float(parsed.get("dominant_axis_azimuth_deg") or 0.0),
            "table_count": len(parsed["tables"]),
            "module_count": mods_tot,
            "label": "PVC_Tracker_1",
        }]
        scope = "ground_tracker"
        field_type = "TrackHorizNSAxis"

    for table in tagged_tables:
        table.update(pvc_capacity([table], (w_m, h_m)))
    cluster_meta: list[dict[str, Any]] = []
    total_max_mods = 0
    for cl in clusters:
        members = [t for t in tagged_tables if t["orientation_id"] == cl["orientation_id"]]
        cl.update(pvc_capacity(members, (w_m, h_m)))
        if "slot_diagnostic" in cl:
            diags.append(ModelingDiagnostic(CLI_UNVERIFIED_WARNING, "ground_layout.pvc_name",
                                            cl["slot_diagnostic"], orientation_id=cl["orientation_id"]))
        total_max_mods += cl["available_slots"]
        cluster_meta.append({**cl, "installed_modules": cl["available_slots"]})

    if explicit_subarrays is not None:
        subarrays = [dict(s) for s in explicit_subarrays]
    elif target_topology and len(clusters) > 1:
        # Preserve uniform target-mode stringing; apportion it against physical cluster caps.
        from pvsyst_auto.scene.pvc_clustering import apportion_pvc_orientations
        n_inv = target_topology["inverter_count"]
        try:
            subarrays = apportion_pvc_orientations(
                clusters, n_mod_serie=target_topology["series_modules"], n_string_ch=target_topology["string_count"],
                n_inverter=n_inv, n_inv_mppt=mppt_per_inv * n_inv, independent_mppt=True, module_area_m2=mod_area,
            )
        except ValueError as exc:
            diags.append(ModelingDiagnostic(PHYSICAL_INFEASIBLE, "ground_layout.pvc_name", str(exc)))
            return None, None, diags
    else:
        scale_ratio = 1.0
        if eff_target_dc is not None and total_max_mods > 0:
            max_dc = total_max_mods * pnom_w / 1000.0
            if eff_target_dc > max_dc * 1.15:
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        "target_dc_kw",
                        f"Requested target_dc_kw ({eff_target_dc:.2f} kW) exceeds imported .pvc 3D collector area "
                        f"capacity ({max_dc:.2f} kW across {total_max_mods} modules); lower target_dc_kw or omit it for full-fill.",
                    )
                )
                return None, None, diags
            if eff_target_dc < max_dc:
                scale_ratio = eff_target_dc / max_dc

        mppt_blocks: list[dict[str, Any]] = []
        total_placed_mods = 0
        for cs in cluster_meta:
            max_m = cs["available_slots"]
            tgt_m = max(s_soft_min, int(round(max_m * scale_ratio))) if scale_ratio < 0.999 else None
            chosen = _choose_cluster_stringing(
                max_m,
                s_soft_min=s_soft_min,
                s_strict_min=s_strict_min,
                s_strict_max=s_strict_max,
                s_ideal=s_ideal,
                target_modules=tgt_m,
                max_str_per_mppt=max_spm,
            )
            if chosen is None:
                if slot_policy == "locked":
                    diags.append(
                        ModelingDiagnostic(
                            PHYSICAL_INFEASIBLE,
                            "ground_layout.pvc_name",
                            f"Orientation #{cs['orientation_id']} has {max_m} locked module slots, below minimum valid string length ({s_soft_min}S).",
                            orientation_id=cs["orientation_id"],
                        )
                    )
                    return None, None, diags
                diags.append(
                    ModelingDiagnostic(
                        CLI_UNVERIFIED_WARNING,
                        "ground_layout.pvc_name",
                        f"Orientation #{cs['orientation_id']} ({cs['tilt_deg']}deg/{cs['azimuth_deg']}deg, max_modules={max_m}) "
                        f"is smaller than minimum legal string length ({s_soft_min}S) and was left unwired.",
                        orientation_id=cs["orientation_id"],
                    )
                )
                continue
            n_mod, n_str = chosen
            placed = n_mod * n_str
            if slot_policy == "locked" and placed != max_m:
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        "ground_layout.pvc_name",
                        f"Orientation #{cs['orientation_id']} has {max_m} locked module slots, which cannot be fully wired "
                        f"into uniform {n_mod}-module strings ({placed} wired, {max_m - placed} leftover); "
                        "set auto_sizing.slot_policy='allow_empty_slots' to leave spare slots unwired.",
                        orientation_id=cs["orientation_id"],
                    )
                )
                return None, None, diags
            total_placed_mods += placed
            mppt_blocks.extend(_split_orientation_mppt_blocks(cs["orientation_id"], cs["label"], n_mod, n_str, max_spm))

        if not mppt_blocks:
            diags.append(
                ModelingDiagnostic(
                    PHYSICAL_INFEASIBLE,
                    "ground_layout.pvc_name",
                    f"No .pvc orientation can fit the minimum legal string length ({s_soft_min}S).",
                )
            )
            return None, None, diags

        total_dc_kw = round(total_placed_mods * pnom_w / 1000.0, 3)
        subarrays = _pack_blocks_onto_inverters(
            mppt_blocks,
            mppt_per_inv=mppt_per_inv,
            pnom_w=pnom_w,
            total_dc_kw=total_dc_kw,
            pnom_ac_kw=pnom_ac_kw,
            max_dc_ac_ratio=hi_r,
        )

    pan_info = {"name": pan_name, "path": str(pan_path), "electrical": pan_elec}
    ond_info = {"name": ond_name, "path": str(ond_path), "electrical": ond_elec}
    verified_plan = build_explicit_subarrays_plan(
        store,
        pan_info,
        ond_info,
        subarrays,
        target_dc_kw=eff_target_dc,
        min_ambient_c=t_min,
        min_operating_c=t_op_min,
        max_operating_c=t_op_max,
        orientations_count=len(clusters),
        voltage_standard=voltage_standard,
        beta_voc_pct_per_c=beta_voc_pct_per_c,
        beta_vmp_pct_per_c=beta_vmp_pct_per_c,
        alpha_isc_pct_per_c=alpha_isc_pct_per_c,
    )
    build_pvc_explicit_subarray_blocks(
        clusters,
        verified_plan["subarray_allocations"],
        field_type=field_type,
        pan_name=pan_name,
        ond_name=ond_name,
        independent_mppt=True,
        pnom_ac_in_mppt=round(pnom_ac_kw / mppt_per_inv, 4),
        lid_loss=1.5,
        pmism_mpp=None,
        module_quality_loss=None,
        dc_wiring_loss_pct=1.0,
        dc_wiring_resistance_mohm=0.0,
        module_area_m2=mod_area,
    )

    for w in verified_plan.get("warnings") or []:
        diags.append(ModelingDiagnostic(CLI_UNVERIFIED_WARNING, "electrical", str(w)))

    base_orientations = build_orientation_reconciliation(
        cluster_meta, subarrays, module_area_m2=mod_area, pnom_w=pnom_w, source="pvc"
    )
    orient_recons = [
        _PVCOrientation(**o.to_dict(), slot_basis=c["slot_basis"], module_face_area_m2=c["module_face_area_m2"])
        for o, c in zip(base_orientations, clusters)
    ]
    if slot_policy == "locked":
        for o in orient_recons:
            if o.wired_modules != o.available_slots:
                diags.append(
                    ModelingDiagnostic(
                        PHYSICAL_INFEASIBLE,
                        "ground_layout.pvc_name",
                        f"Orientation #{o.orientation_id} has {o.available_slots} locked module slots, but {o.wired_modules} wired "
                        f"({o.unwired_slots} leftover); set auto_sizing.slot_policy='allow_empty_slots' or adjust subarrays.",
                        orientation_id=o.orientation_id,
                    )
                )
        if any(d.blocking for d in diags):
            return None, None, diags
    phys_invs = build_physical_inverters(
        subarrays, ond_name=ond_name, pnom_ac_kw=pnom_ac_kw, mppt_per_inv=mppt_per_inv, pnom_w=pnom_w
    )
    dc_ac = verified_plan["dc_ac_ratio"]
    if dc_ac < lo_r or dc_ac > hi_r:
        diags.append(
            ModelingDiagnostic(
                CLI_UNVERIFIED_WARNING,
                "inverter",
                f"Resulting DC/AC ratio ({dc_ac:.3f}) lies outside preferred [{lo_r:.2f}, {hi_r:.2f}]; review inverter count or model.",
            )
        )

    pvc_path = ws / "UserData" / Path(pvc_name).name
    file_hashes = {
        k: v
        for k, v in (
            ("pan", sha256_file_bytes(pan_path)),
            ("ond", sha256_file_bytes(ond_path)),
            ("pvc", sha256_file_bytes(pvc_path)),
        )
        if v
    }
    resolved_layout = {
        "pvc_name": pvc_name,
        **({"pvc_orientation_tolerance_deg": tol} if (scope == "ground_sheds" and tol is not None) else {}),
        **({"pvc_subset": pvc_subset} if pvc_subset else {}),
    }
    intent = DesignIntent(
        source="pvc",
        scope=scope,
        sizing_mode="strict" if explicit_subarrays is not None else "auto_from_components",
        slot_policy=slot_policy,
        pan_name=Path(pan_name).name,
        ond_name=Path(ond_name).name,
        target_dc_kw=eff_target_dc,
        pvc_name=pvc_name,
        pvc_subset=pvc_subset,
        pvc_orientation_tolerance_deg=tol if scope == "ground_sheds" else None,
        pvc_coordinate_system=pvc_coordinate_system or "gis_enu",
        explicit_subarrays=tuple(subarrays) if explicit_subarrays is not None else None,
        limits={
            **(project_settings or {}),
            "voltage_standard": voltage_standard,
            "min_ambient_c": t_min,
            "min_operating_c": t_op_min,
            "max_operating_c": t_op_max,
            "min_dc_ac_ratio": lo_r,
            "max_dc_ac_ratio": hi_r,
            "beta_voc_pct_per_c": round(beta_voc, 4),
            "beta_vmp_pct_per_c": round(beta_vmp, 4),
            "alpha_isc_pct_per_c": round(alpha_isc, 4),
        },
    )
    digest = compute_design_digest(
        intent=intent,
        file_hashes=file_hashes,
        orientations=orient_recons,
        subarrays=subarrays,
        resolved_layout=resolved_layout,
    )
    # Tag series_modules onto preview tables by orientation for 1-to-1 inspector alignment.
    s_by_oid = {o.orientation_id: o.recommended_string_length for o in orient_recons}
    preview_tables = [
        {**t, **({"series_modules": s_by_oid[t["orientation_id"]]} if s_by_oid.get(t.get("orientation_id")) else {})}
        for t in tagged_tables
    ]
    preview_scene = {
        "tables": preview_tables,
        "obstacles": list(parsed.get("obstacles") or ()),
        **({"terrain_points": list(parsed["terrain_points"])} if len(parsed.get("terrain_points") or ()) >= 3 else {}),
    }
    solved = _PVCSolvedDesign(
        design_digest=digest,
        intent=intent,
        field_type=field_type,
        module_area_m2=round(mod_area, 5),
        module_pnom_w=pnom_w,
        inverter_pnom_ac_kw=pnom_ac_kw,
        mppt_per_inverter=mppt_per_inv,
        orientations=tuple(orient_recons),
        physical_inverters=tuple(phys_invs),
        subarrays=tuple(subarrays),
        capacity_plan=verified_plan,
        resolved_layout=resolved_layout,
        string_window={"soft_min": s_soft_min, "strict_min": s_strict_min, "ideal": s_ideal, "max": s_strict_max},
        assumptions=tuple(assumptions),
        preview_scene=preview_scene,
        file_hashes=file_hashes,
    )
    plan = BackendPlan(
        design_digest=digest,
        backend="pvsyst_8.1.7",
        compiler_version=COMPILER_VERSION,
        fidelity="exact" if solved.total_unwired_slots == 0 else "approximate",
        subarrays=tuple(subarrays),
        ground_layout_overrides=resolved_layout,
        notes=(
            (f"{solved.total_unwired_slots} spare slot(s) remain unwired across imported .pvc tables; 3D collector area kept intact.",)
            if solved.total_unwired_slots > 0
            else ()
        ),
    )
    return solved, plan, diags


def resolve_ground_design(store, *, spec: dict[str, Any], pan_info: dict[str, Any], ond_info: dict[str, Any], force_pvc: bool = False):
    """Dispatch fixed-ground .pvc or regular fixed-tilt ground_sheds specs through the unified resolver."""
    scope = spec.get("scope")
    layout = dict(spec.get("ground_layout") or {})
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
        return resolve_regular_fixed_design(
            store,
            pan_name=pan_name,
            ond_name=ond_name,
            target_dc_kw=(float(spec["target_dc_kw"]) if spec.get("target_dc_kw") is not None else None),
            tilt_deg=float(spec.get("tilt") if spec.get("tilt") is not None else 20.0),
            azimuth_deg=float(spec.get("azimuth") if spec.get("azimuth") is not None else 0.0),
            locked_shed_count=layout.get("shed_count"),
            locked_rows=layout.get("module_rows"),
            locked_cols=layout.get("module_columns"),
            auto_sizing=auto_opts,
            slot_policy=slot_policy,
            layout_geometry=layout,
            project_settings=settings,
        )

    from pvsyst_auto.modeling._ground_design import resolve_generic_ground_design
    return resolve_generic_ground_design(store, spec=spec, pan_info=pan_info, ond_info=ond_info)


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
        before_snap = {
            "design_digest": base_solved.design_digest,
            "dc_kw": round(float(base_solved.capacity_plan["installed_dc_kw"]), 3),
            "ac_kw": round(float(base_solved.capacity_plan["installed_ac_kw"]), 3),
            "dc_ac_ratio": round(float(base_solved.capacity_plan["dc_ac_ratio"]), 4),
            "module_count": int(base_solved.total_wired_modules),
            **(
                {"pitch_m": base_solved.resolved_layout["pitch_m"]}
                if base_solved.resolved_layout.get("pitch_m") is not None
                else {}
            ),
            **(
                {"gcr": base_solved.resolved_layout["gcr"]}
                if base_solved.resolved_layout.get("gcr") is not None
                else {}
            ),
        }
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
        after_snap = {
            "design_digest": solved_design.design_digest,
            "dc_kw": round(float(solved_design.capacity_plan["installed_dc_kw"]), 3),
            "ac_kw": round(float(solved_design.capacity_plan["installed_ac_kw"]), 3),
            "dc_ac_ratio": round(float(solved_design.capacity_plan["dc_ac_ratio"]), 4),
            "module_count": int(solved_design.total_wired_modules),
            **(
                {"pitch_m": solved_design.resolved_layout["pitch_m"]}
                if solved_design.resolved_layout.get("pitch_m") is not None
                else {}
            ),
            **(
                {"gcr": solved_design.resolved_layout["gcr"]}
                if solved_design.resolved_layout.get("gcr") is not None
                else {}
            ),
        }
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

    tracker_cfg = (spec.get("ground_layout") or {}).get("tracker")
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
        tracker_spec=tracker_cfg if isinstance(tracker_cfg, dict) else None,
    )
    result["scene_summary"] = scene_summary(ground_scene)
    if (spec.get('ground_layout') or {}).get('sub_orientations'):
        result['scene_summary']['geometry_basis'] = ('planned_3d_tables' if 'module_dimensions_m' in solved_design.resolved_layout
                                                       else 'aggregate_per_orientation')
    result["projection_reports"] = evaluate_projections(ground_scene, shading_mode="linear", wiring_mode="existing")
    if preview_scene_out is not None and solved_design.preview_scene:
        preview_scene_out.update(solved_design.preview_scene)

    updated = dict(spec)
    updated["ground_layout"] = {**dict(spec.get("ground_layout") or {}), **backend_plan.ground_layout_overrides}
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
