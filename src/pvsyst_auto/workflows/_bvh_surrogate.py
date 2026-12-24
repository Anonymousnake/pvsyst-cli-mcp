"""3D SAH-BVH physical fast pre-screening surrogate for parametric PV sweeps.

Uses Rust ``prescreen_pv_candidates_bvh_rs`` to evaluate 8760h ray-cast shading + Hay tilted
irradiance + Faiman thermal physics across all sweep candidates in milliseconds, then routes
Top-K candidates back to native ``PVsystCLI.exe`` for authoritative simulation & verification.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from pvsyst_auto._accel import require_rust_core

_DEG2RAD = math.pi / 180.0


def generate_clear_sky_meteo(
    latitude_deg: float, n_hours: int = 8760,
    longitude_deg: float | None = None, timezone_offset_h: float | None = None,
) -> tuple[list[float], list[float], list[float]]:
    """Hourly clear-sky proxy on the Rust solar clock; default to the zone meridian."""
    if (longitude_deg is None) != (timezone_offset_h is None):
        raise ValueError("Provide both longitude_deg and timezone_offset_h or omit both")
    meridian_offset_deg = 0.0
    if longitude_deg is not None and timezone_offset_h is not None:
        if not (-180 <= longitude_deg <= 180 and -12 <= timezone_offset_h <= 14):
            raise ValueError("Invalid longitude_deg or timezone_offset_h")
        meridian_offset_deg = longitude_deg - 15.0 * timezone_offset_h
    lat_rad = latitude_deg * _DEG2RAD
    ghi: list[float] = []
    dhi: list[float] = []
    tamb: list[float] = []
    for h in range(n_hours):
        day = ((h // 24) % 365) + 1.0
        hod = (h % 24) + 0.5
        decl = 23.45 * _DEG2RAD * math.sin(2.0 * math.pi * (284.0 + day) / 365.0)
        # Match solar_vector_hour in pareto_opt.rs (equation of time in minutes).
        b = 2.0 * math.pi * (day - 81.0) / 365.0
        eot = 9.87 * math.sin(2.0 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)
        ha = ((hod - 12.0) * 15.0 + eot * 0.25 + meridian_offset_deg) * _DEG2RAD
        sin_alt = math.sin(lat_rad) * math.sin(decl) + math.cos(lat_rad) * math.cos(decl) * math.cos(ha)
        sin_alt = min(1.0, max(0.0, sin_alt))
        if sin_alt > 0.02:
            am = 1.0 / (sin_alt + 0.50572 * ((math.asin(sin_alt) / _DEG2RAD + 6.07995) ** -1.6364))
            dni = 1367.0 * (0.7 ** (am ** 0.678))
            g = dni * sin_alt * 1.15
            d = g * 0.16
        else:
            g, d = 0.0, 0.0
        # Smooth seasonal + diurnal ambient temperature proxy
        t_season = 18.0 - 10.0 * math.cos(2.0 * math.pi * (day - 15.0) / 365.0) * (1.0 if latitude_deg >= 0 else -1.0)
        t_diurnal = -5.0 * math.cos(2.0 * math.pi * (hod - 14.0) / 24.0)
        ghi.append(g)
        dhi.append(d)
        tamb.append(t_season + t_diurnal)
    return ghi, dhi, tamb


def raycast_bvh_shading(
    scene_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float], int]],
    sample_points: list[tuple[tuple[float, float, float], int]],
    sun_dirs: list[tuple[float, float, float]],
) -> tuple[list[float], str]:
    """Compute hourly beam shading fraction via the native Rust SAH-BVH engine."""
    if not sample_points:
        raise ValueError("sample_points must be non-empty")
    rs = require_rust_core()
    return list(rs.raycast_bvh_shading_rs(scene_tris, sample_points, sun_dirs)), "rust_bvh"


def prescreen_pv_candidates_bvh(
    *,
    latitude_deg: float,
    candidates: list[dict[str, Any]],
    ghi_8760: list[float] | None = None,
    dhi_8760: list[float] | None = None,
    tamb_8760: list[float] | None = None,
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Evaluate N PV design candidates with 3D SAH-BVH 8760h physics (Rust rayon)."""
    provided_weather = [x is not None for x in (ghi_8760, dhi_8760, tamb_8760)]
    if any(provided_weather) and not all(provided_weather):
        raise ValueError("Provide all three of (ghi_8760, dhi_8760, tamb_8760) or omit all three for clear-sky meteo")
    if all(provided_weather):
        n_w = len(ghi_8760)  # type: ignore[arg-type]
        if n_w == 0 or len(dhi_8760) != n_w or len(tamb_8760) != n_w:  # type: ignore[arg-type]
            raise ValueError("ghi_8760, dhi_8760, tamb_8760 must have matching non-zero length")
    else:
        ghi_8760, dhi_8760, tamb_8760 = generate_clear_sky_meteo(latitude_deg)
    obs = list(obstacle_tris or [])
    tuples: list[tuple[float, float, float, float, float, float, float, bool, bool, float, float, float]] = []
    for c in candidates:
        tuples.append((
            float(c.get("tilt_deg", 25.0)),
            float(c.get("pitch_m", 6.5)),
            float(c.get("azimuth_deg", 0.0)),
            float(c.get("collector_width_m", 2.3)),
            float(c.get("dc_ac_ratio", 1.2)),
            float(c.get("albedo", 0.2)),
            float(c.get("soiling_pct", 2.0)),
            bool(c.get("is_tracker", False)),
            bool(c.get("backtracking", True)),
            float(c.get("phi_max_deg", 55.0)),
            float(c.get("dc_kw", 1000.0)),
            float(c.get("grid_limit_kw", 0.0)),
        ))

    rs = require_rust_core()
    raw = rs.prescreen_pv_candidates_bvh_rs(float(latitude_deg), ghi_8760, dhi_8760, tamb_8760, obs, tuples)
    backend = "rust_bvh"

    results: list[dict[str, Any]] = []
    has_bifi = any(float(c.get("bifaciality") or 0.0) > 0.0 for c in candidates)
    bifi_res: list[dict[str, Any]] | None = None
    bifi_backend: str | None = None
    if has_bifi:
        from pvsyst_auto.workflows._bifacial_vf import compute_bifacial_view_factor_3d
        bifi_res, bifi_backend = compute_bifacial_view_factor_3d(
            latitude_deg=latitude_deg, candidates=candidates,
            ghi_8760=ghi_8760, dhi_8760=dhi_8760, tamb_8760=tamb_8760, obstacle_tris=obs or None,
        )

    for idx, (e_grid, e_array, glob_inc, glob_eff, shd_pct, pr) in enumerate(raw):
        eg_f, ea_f, gi_f, ge_f, pr_f = float(e_grid), float(e_array), float(glob_inc), float(glob_eff), float(pr)
        extra_bifi: dict[str, Any] = {}
        if bifi_res is not None and float(candidates[idx].get("bifaciality") or 0.0) > 0.0:
            br = bifi_res[idx]
            bg_pct = float(br["bifacial_gain_pct"])
            # Use exact hourly-clipped DC/AC bifacial energy (never exceeds inverter/grid cap!)
            eg_f = float(br["e_grid_bifacial_kwh"])
            ea_f = float(br["e_array_bifacial_kwh"])
            ge_f = float(br["glob_eff_bifacial_kwh_m2"])
            pr_f = (eg_f / (float(candidates[idx].get("dc_kw", 1000.0)) * gi_f)) if gi_f > 1.0 else pr_f
            extra_bifi = {
                "RearIrrad_pred_kwh_m2": br["rear_eff_kwh_m2"],
                "BifacialGain_pred_pct": bg_pct,
                "bifacial_vf_backend": bifi_backend,
            }
        results.append({
            "scenario_index": idx,
            "E_Grid_pred_kwh": round(eg_f, 2),
            "EArray_pred_kwh": round(ea_f, 2),
            "GlobInc_pred_kwh_m2": round(gi_f, 2),
            "GlobEff_pred_kwh_m2": round(ge_f, 2),
            "ShdBeamLoss_pred_pct": round(float(shd_pct), 3),
            "PR_pred": round(pr_f, 4),
            **extra_bifi,
        })
    return results, backend


def _extract_variant_site_context(workspace: Path, proj: str, var: str) -> dict[str, Any]:
    """Best-effort extraction of site latitude, base tilt/pitch/azimuth/dc_kw from project/variant files."""
    ctx: dict[str, Any] = {
        "latitude_deg": 35.0, "tilt_deg": 25.0, "pitch_m": 6.5, "azimuth_deg": 0.0,
        "collector_width_m": 2.3, "dc_ac_ratio": 1.2, "albedo": 0.2, "soiling_pct": 2.0,
        "is_tracker": False, "backtracking": True, "phi_max_deg": 55.0, "dc_kw": 1000.0,
    }
    try:
        prj_path = workspace / "Projects" / proj
        if prj_path.is_file():
            for line in prj_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                s = line.strip()
                if s.startswith("Latitude="):
                    v = float(s.split("=", 1)[1].strip())
                    if -89.0 <= v <= 89.0:
                        ctx["latitude_deg"] = v
        vc_path = workspace / "Projects" / f"{Path(proj).stem}.{var}"
        if vc_path.is_file():
            txt = vc_path.read_text(encoding="utf-8-sig", errors="replace")
            if "TrackingPlane" in txt or "pvTracker" in txt:
                ctx["is_tracker"] = True
            for line in txt.splitlines():
                s = line.strip()
                if "=" not in s:
                    continue
                k, v_str = s.split("=", 1)
                k, v_str = k.strip(), v_str.strip()
                try:
                    if k == "PlaneTilt":
                        ctx["tilt_deg"] = float(v_str)
                    elif k == "PlaneAzimut":
                        ctx["azimuth_deg"] = float(v_str)
                    elif k in ("Pitch", "PitchSheds"):
                        fv = float(v_str)
                        if fv > 0.5:
                            ctx["pitch_m"] = fv
                    elif k in ("WidthSheds", "CollWidth"):
                        fv = float(v_str)
                        if fv > 0.3:
                            ctx["collector_width_m"] = fv
                    elif k == "Albedo":
                        fv = float(v_str)
                        if 0.0 <= fv <= 0.9:
                            ctx["albedo"] = fv
                    elif k == "PhiLimit":
                        fv = float(v_str)
                        if 5.0 <= fv <= 85.0:
                            ctx["phi_max_deg"] = fv
                    elif k == "BiFacialityFactor" and "pvBiFacial" in txt:
                        fv = float(v_str)
                        if 0.0 < fv <= 1.0:
                            ctx["bifaciality"] = fv
                    elif k == "GroundAlbedo" and "pvBiFacial" in txt:
                        fv = float(v_str)
                        if 0.0 <= fv <= 0.95:
                            ctx["albedo"] = fv
                    elif k == "RearShdFactor" and "pvBiFacial" in txt:
                        fv = float(v_str)
                        if 0.0 <= fv <= 0.5:
                            ctx["rear_structure_shading_frac"] = fv
                    elif k == "MismatchLossFactor" and "pvBiFacial" in txt:
                        fv = float(v_str)
                        if 0.0 <= fv <= 0.5:
                            ctx["rear_mismatch_frac"] = fv
                    elif k == "HeightGr" and "pvBiFacial" in txt:
                        fv = float(v_str)
                        if fv > 0.0:
                            ctx["height_over_ground"] = fv
                except ValueError:
                    continue
        if "height_over_ground" in ctx and "hub_height_m" not in ctx:
            hg = float(ctx["height_over_ground"])
            ctx["hub_height_m"] = hg if ctx["is_tracker"] else (hg + 0.5 * ctx["collector_width_m"] * math.sin(math.radians(ctx["tilt_deg"])))
        ctx["obstacle_tris"] = []
        try:
            from pvsyst_auto.workflows._shade_mppt import extract_variant_3d_obstacles
            # Convert PVsyst native (+X West, +Y South) obstacle triangles into ENU (+X East, +Y North) for prescreen_pv_candidates_bvh
            raw_obs = extract_variant_3d_obstacles(workspace, proj, var, center_on_array=True)
            ctx["obstacle_tris"] = [((-a[0], -a[1], a[2]), (-b[0], -b[1], b[2]), (-c[0], -c[1], c[2])) for a, b, c in raw_obs]
        except Exception:
            ctx["obstacle_tris"] = []
    except OSError:
        pass
    return ctx


def run_physics_bvh_batch_sweep(
    *,
    cli: Any,
    proj: str,
    var: str,
    run_subset_fn: Any,
    expanded: list[dict[str, Any]],
    sort_metric: str,
    sort_descending: bool,
    surrogate_top_k: int,
    base_result: dict[str, Any],
    preflight_warnings: list[str],
    rank_fn: Any,
) -> dict[str, Any]:
    """Two-stage 3D SAH-BVH physics pre-screening -> Top-K authoritative PVsystCLI verification."""
    _METRIC_MAP = {
        "E_Grid": "E_Grid_pred_kwh",
        "EArray": "EArray_pred_kwh",
        "GlobInc": "GlobInc_pred_kwh_m2",
        "GlobEff": "GlobEff_pred_kwh_m2",
        "PR": "PR_pred",
        "ShdBLss": "ShdBeamLoss_pred_pct",
    }
    if sort_metric not in _METRIC_MAP:
        raise ValueError(
            f"surrogate_mode='physics_bvh' does not predict sort_by={sort_metric!r} "
            f"(supported: {', '.join(sorted(_METRIC_MAP))}); use surrogate_mode='rbf' for other KPIs"
        )
    n_total = len(expanded)
    base_ctx = _extract_variant_site_context(Path(cli.workspace), proj, var)

    cands: list[dict[str, Any]] = []
    for sc in expanded:
        params = sc.get("parameters") or sc.get("params") or {}
        c = dict(base_ctx)
        for tk in ("tilt", "plane_tilt", "shed_tilt"):
            if tk in params:
                c["tilt_deg"] = float(params[tk])
        for ak in ("azimuth", "plane_azimuth", "shed_azimuth"):
            if ak in params:
                c["azimuth_deg"] = float(params[ak])
        for wk in ("shed_width", "sheds_3d_width"):
            if wk in params and float(params[wk]) > 0.1:
                c["collector_width_m"] = float(params[wk])
        for pk in ("pitch", "shed_pitch", "sheds_3d_pitch", "tracker_pitch_ew"):
            if pk in params:
                c["pitch_m"] = float(params[pk])
                if pk == "tracker_pitch_ew":
                    c["is_tracker"] = True
        if "gcr" in params:
            gv = float(params["gcr"])
            gcr_frac = (gv / 100.0) if gv > 1.0 else gv
            if gcr_frac > 0.01:
                c["pitch_m"] = c["collector_width_m"] / gcr_frac
        if "albedo" in params:
            av = float(params["albedo"])
            c["albedo"] = av / 100.0 if av > 1.0 else av
        for sk in ("soiling", "soiling_loss_pct"):
            if sk in params:
                c["soiling_pct"] = float(params[sk])
        if "dc_ac_ratio" in params:
            c["dc_ac_ratio"] = float(params["dc_ac_ratio"])
        if "backtracking" in params:
            c["backtracking"] = bool(params["backtracking"])
            c["is_tracker"] = True
        for fk in ("phi_max", "tracker_phi_max"):
            if fk in params:
                c["phi_max_deg"] = float(params[fk])
                c["is_tracker"] = True
        for gk in ("grid_limitation_kw", "grid_limit_kw"):
            if gk in params and float(params[gk]) > 0.0:
                c["grid_limit_kw"] = float(params[gk])
        for bk in ("bifaciality", "bifaciality_factor"):
            if bk in params:
                c["bifaciality"] = float(params[bk])
        for hk in ("height_over_ground", "height_above_ground", "ground_clearance_m"):
            if hk in params and float(params[hk]) > 0.0:
                hg = float(params[hk])
                c["hub_height_m"] = hg if c["is_tracker"] else (hg + 0.5 * c["collector_width_m"] * math.sin(math.radians(c["tilt_deg"])))
        if "hub_height_m" in params and float(params["hub_height_m"]) > 0.0:
            c["hub_height_m"] = float(params["hub_height_m"])
        if "cross_slope_deg" in params:
            c["cross_slope_deg"] = float(params["cross_slope_deg"])
        cands.append(c)

    obs_tris = list(base_ctx.get("obstacle_tris") or [])
    preds, backend = prescreen_pv_candidates_bvh(
        latitude_deg=base_ctx["latitude_deg"], candidates=cands, obstacle_tris=obs_tris or None,
    )
    metric_key = _METRIC_MAP[sort_metric]
    for item in preds:
        item["predicted_score"] = item[metric_key]
    preds_sorted = sorted(preds, key=lambda x: x["predicted_score"], reverse=sort_descending)
    top_indices = [item["scenario_index"] for item in preds_sorted[:surrogate_top_k]]

    # Authoritative real PVsystCLI verification of Top-K candidates
    stage2_rows = run_subset_fn([expanded[i] for i in top_indices], "bvh_topk")
    s2_by_id = {str(r.get("id") or r.get("sim_id")): r for r in stage2_rows}
    verified_parsed: list[dict[str, Any]] = []
    failed_top: list[dict[str, Any]] = []
    for i in top_indices:
        sid = str(expanded[i].get("id") or expanded[i].get("sim_id"))
        row = s2_by_id.get(sid)
        vals = (row.get("values") if row else None) or (row.get("metrics") if row else None)
        err = str((row or {}).get("error") or "").strip()
        val_ok = isinstance(vals, dict) and sort_metric in vals and isinstance(vals[sort_metric], (int, float)) and math.isfinite(float(vals[sort_metric]))
        if row and val_ok and not err.lower().startswith("error"):
            verified_parsed.append({**row, "id": sid, "values": dict(vals), "hourly_file": "", "error": err})
        else:
            failed_top.append({
                "id": sid,
                "parameters": dict(expanded[i].get("parameters") or expanded[i].get("params") or {}),
                "comment": str(expanded[i].get("comment") or ""),
                "hourly_file": "",
                "error": err or f"Top-K verification failed or omitted {sort_metric}",
                "values": dict(vals) if isinstance(vals, dict) else {},
            })

    ranked = rank_fn({"scenarios": verified_parsed}, expanded, sort_by=sort_metric, sort_descending=sort_descending)
    all_failed = [*ranked["failed_scenarios"], *failed_top]
    warnings_out = list(preflight_warnings)
    issues_out = list(base_result.get("issues") or [])
    if failed_top:
        msg = f"Physics BVH Top-K verification failed for {len(failed_top)} of {len(top_indices)} candidate(s)"
        warnings_out.append(msg)
        issues_out.append(msg)
        status_out = "failed" if len(failed_top) == len(top_indices) else "needs_review"
    else:
        status_out = "completed"

    res = dict(base_result)
    res.update(
        status=status_out,
        stage="completed",
        native_consumption_verified=not bool(failed_top),
        issues=issues_out,
        recommendation_scope="verified_subset" if verified_parsed else "none",
        results_complete=not bool(failed_top),
        surrogate_screening={
            "enabled": True,
            "surrogate_mode": "physics_bvh",
            "physics_backend": backend,
            "scene_obstacle_triangles": len(obs_tris),
            "total_candidates": n_total,
            "anchors_evaluated": 0,
            "topk_verified_additional": len(top_indices) - len(failed_top),
            "topk_failed": len(failed_top),
            "total_cli_evaluated": base_result.get("batch_runs", len(verified_parsed)),
            "cli_calls_saved": max(0, n_total - base_result.get("batch_runs", len(verified_parsed))),
            "surrogate_predictions": preds_sorted[:min(20, n_total)],
        },
        scenario_count=len(verified_parsed),
        ranked_scenarios=ranked["ranked_scenarios"],
        best_scenario=ranked["best_scenario"],
        failed_scenarios=all_failed,
        warnings=warnings_out,
    )
    return res
