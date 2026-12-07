"""3D segmented ground-shadow view-factor bifacial rear irradiance engine (native Rust)."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo


def compute_bifacial_view_factor_3d(
    *,
    latitude_deg: float,
    candidates: list[dict[str, Any]],
    ghi_8760: list[float] | None = None,
    dhi_8760: list[float] | None = None,
    tamb_8760: list[float] | None = None,
    obstacle_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Evaluate 3D segmented ground-shadow view-factor rear-side irradiance & hourly-clipped DC/AC energy."""
    if isinstance(latitude_deg, bool) or not math.isfinite(float(latitude_deg)) or not (-89.0 <= float(latitude_deg) <= 89.0):
        raise ValueError("latitude_deg must be finite in [-89, 89]")
    if (ghi_8760 is None) != (dhi_8760 is None):
        raise ValueError("Provide both ghi_8760 and dhi_8760 or omit both")
    if ghi_8760 is None:
        ghi_8760, dhi_8760, ta_def = generate_clear_sky_meteo(float(latitude_deg))
        if tamb_8760 is None:
            tamb_8760 = ta_def
    if not ghi_8760 or len(dhi_8760) != len(ghi_8760):  # type: ignore[arg-type]
        raise ValueError("ghi_8760 and dhi_8760 must have matching non-zero length")
    for h, (gv, dv) in enumerate(zip(ghi_8760, dhi_8760)):  # type: ignore[arg-type]
        if not math.isfinite(float(gv)):
            raise ValueError(f"ghi_8760[{h}] must be finite")
        if not math.isfinite(float(dv)):
            raise ValueError(f"dhi_8760[{h}] must be finite")
    if tamb_8760 is not None:
        if len(tamb_8760) != len(ghi_8760):
            raise ValueError("tamb_8760 length must match ghi_8760 length")
        for h, tv in enumerate(tamb_8760):
            if not math.isfinite(float(tv)):
                raise ValueError(f"tamb_8760[{h}] must be finite")

    nested = []
    pwr_specs = []
    for idx, c in enumerate(candidates):
        tilt = float(c.get("tilt_deg", 25.0))
        pitch = float(c.get("pitch_m", 6.5))
        az = float(c.get("azimuth_deg", 0.0))
        cw = float(c.get("collector_width_m", 2.3))
        hub = float(c.get("hub_height_m", 1.5))
        alb = float(c.get("albedo", 0.25))
        bifi = float(c.get("bifaciality", 0.75))
        rshd = float(c.get("rear_structure_shading_frac", 0.05))
        rmism = float(c.get("rear_mismatch_frac", 0.08))
        cslope = float(c.get("cross_slope_deg", 0.0))
        is_trk = bool(c.get("is_tracker", False))
        bt = bool(c.get("backtracking", True))
        pmax = float(c.get("phi_max_deg", 55.0))
        dc_kw = float(c.get("dc_kw", 1000.0))
        dc_ac = float(c.get("dc_ac_ratio", 1.2))
        grid_lim = float(c.get("grid_limit_kw", 0.0))
        soil_pct = float(c.get("soiling_pct", 2.0))
        vals = (tilt, pitch, az, cw, hub, alb, bifi, rshd, rmism, cslope, pmax, dc_kw, dc_ac, grid_lim, soil_pct)
        if not all(math.isfinite(v) for v in vals) or pitch <= 0.0 or cw <= 0.0 or hub <= 0.0 or dc_kw <= 0.0 or dc_ac <= 0.0 or grid_lim < 0.0 or not (0.0 <= alb <= 0.95) or not (0.0 <= bifi <= 1.0) or not (0.0 <= rshd <= 0.5) or not (0.0 <= rmism <= 0.5) or not (-30.0 <= cslope <= 30.0) or not (0.0 <= pmax <= 90.0):
            raise ValueError(f"candidates[{idx}] has invalid bifacial view-factor parameters")
        nested.append(((tilt, pitch, az, cw, hub, alb, bifi), (rshd, rmism, cslope, is_trk, bt, pmax)))
        pwr_specs.append((dc_kw, dc_ac, grid_lim, soil_pct))

    obs = list(obstacle_tris or [])
    rs = require_rust_core()
    raw = rs.compute_bifacial_view_factor_3d_rs(float(latitude_deg), ghi_8760, dhi_8760, obs, nested, tamb_8760, pwr_specs)

    out = []
    for idx, ((f_kwh, r_kwh, rg_kwh, rs_kwh, bg_pct), (vf_u, vf_s, eg_kwh, ea_kwh, ge_kwh)) in enumerate(raw):
        out.append({
            "candidate_index": idx,
            "front_poa_kwh_m2": round(float(f_kwh), 2),
            "rear_eff_kwh_m2": round(float(r_kwh), 2),
            "rear_ground_kwh_m2": round(float(rg_kwh), 2),
            "rear_sky_kwh_m2": round(float(rs_kwh), 2),
            "bifacial_gain_pct": round(float(bg_pct), 3),
            "mean_rear_vf_unshaded": round(float(vf_u), 4),
            "mean_rear_vf_shaded": round(float(vf_s), 4),
            "e_grid_bifacial_kwh": round(float(eg_kwh), 2),
            "e_array_bifacial_kwh": round(float(ea_kwh), 2),
            "glob_eff_bifacial_kwh_m2": round(float(ge_kwh), 2),
        })
    return out, "rust_bifacial_vf"
