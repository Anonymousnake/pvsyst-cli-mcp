"""ASCE 7-22 Structural Wind Zoning & Broms Geotechnical Pile Foundation Audit (v0.40.0).

`rayon`-parallel per-table wind-pressure zoning (interior / perimeter / corner), ASCE 7-22
§26.10 velocity pressure & §2.3.1 LRFD strength-level combinations, Broms lateral/axial pile
embedment sizing with unplugged steel toe area & plastic-hinge yield-moment check, and
validated tracker aeroelastic stability verification with 1:1 pure-Python fallback under
``PVSYST_DISABLE_RUST=1``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.engineering.electrical_bom import normalize_table_geom

_DEG2RAD = math.pi / 180.0
_STEEL_DENSITY = 7850.0
_EXPOSURE_MAP: dict[str, int] = {"b": 0, "c": 1, "d": 2}
_SOIL_MAP: dict[str, int] = {
    "dense_sand": 0,
    "medium_sand": 1,
    "stiff_clay": 2,
    "soft_clay": 3,
    "weathered_rock": 4,
}
_ZONE_NAMES: tuple[str, ...] = ("interior", "perimeter", "corner")


def _kz_asce7_22_py(z_m: float, exp_code: int) -> float:
    z = max(4.6, z_m)
    if exp_code == 0:
        alpha, zg, min_kz = 7.5, 1000.0, 0.57
    elif exp_code == 1:
        alpha, zg, min_kz = 9.8, 750.0, 0.85
    else:
        alpha, zg, min_kz = 11.5, 590.0, 1.03
    return max(min_kz, 2.41 * ((min(z, zg) / zg) ** (2.0 / alpha)))


def _soil_params_py(soil_code: int) -> tuple[float, float, float, float, float, float]:
    table = (
        (0.0, 19.0, 3.85, 55.0, 1800.0, 1.2),
        (0.0, 17.5, 3.00, 35.0, 1000.0, 1.2),
        (75.0, 18.5, 1.00, 45.0, 675.0, 1.2),
        (28.0, 16.5, 1.00, 20.0, 250.0, 1.4),
        (250.0, 22.0, 1.00, 140.0, 3500.0, 0.9),
    )
    return table[soil_code]


def _audit_geotech_py(
    tbl_tuples: list[tuple[float, float, float, float, float, float, float, int]],
    v_design_ms: float, ground_snow_kn_m2: float, dead_load_kn_m2: float,
    exp_code: int, k_zt: float, k_d: float, k_e: float, soil_code: int,
    pile_width_m: float, pile_kg_per_m: float, pile_yield_moment_knm: float | None,
    is_tracker: bool, validated_tracker_v_crit_ms: float | None, zone_edge_depth_m: float,
    leg_spacing_m: float | None = None, snow_exposure_factor: float = 0.9, snow_thermal_factor: float = 1.2,
):
    az_ref = tbl_tuples[0][5] * _DEG2RAD
    s_ref, c_ref = math.sin(az_ref), math.cos(az_ref)
    min_u = min_v = math.inf
    max_u = max_v = -math.inf
    local_geom: list[tuple[float, float, float, float]] = []
    for cx, cy, w, l, _tlt, az_deg, _hub, _np in tbl_tuples:
        u_c = cx * c_ref - cy * s_ref
        v_c = cx * s_ref + cy * c_ref
        d_az = az_deg * _DEG2RAD - az_ref
        sd, cd = abs(math.sin(d_az)), abs(math.cos(d_az))
        hu = 0.5 * (w * cd + l * sd)
        hv = 0.5 * (w * sd + l * cd)
        min_u, max_u = min(min_u, u_c - hu), max(max_u, u_c + hu)
        min_v, max_v = min(min_v, v_c - hv), max(max_v, v_c + hv)
        local_geom.append((u_c, v_c, hu, hv))

    cu, gamma_s, kp, fs, qb, min_emb = _soil_params_py(soil_code)
    perim = 4.0 * pile_width_m
    steel_toe_area = min(pile_width_m * pile_width_m, pile_kg_per_m / _STEEL_DENSITY)
    phi_u, phi_l, phi_c = 0.65, 0.70, 0.75

    rows = []
    n_int = n_per = n_cor = n_aero = n_bend = total_piles = 0
    max_up = max_comp = max_emb = sum_emb = total_steel_kg = 0.0

    for i, (_cx, _cy, w, l, tlt_deg, _az_deg, hub_m, n_piles) in enumerate(tbl_tuples):
        u_c, v_c, hu, hv = local_geom[i]
        du_edge = max(0.0, min((u_c - hu) - min_u, max_u - (u_c + hu)))
        dv_edge = max(0.0, min((v_c - hv) - min_v, max_v - (v_c + hv)))
        if du_edge < zone_edge_depth_m and dv_edge < zone_edge_depth_m:
            zone, z_mult = 2, 1.65
            n_cor += 1
        elif du_edge < zone_edge_depth_m or dv_edge < zone_edge_depth_m:
            zone, z_mult = 1, 1.35
            n_per += 1
        else:
            zone, z_mult = 0, 1.00
            n_int += 1

        kz = _kz_asce7_22_py(hub_m, exp_code)
        q_z = 0.000613 * kz * k_zt * k_e * v_design_ms * v_design_ms
        v_hub_ms = v_design_ms * math.sqrt(kz * k_zt)
        beta_abs = abs(tlt_deg)
        beta_rad = beta_abs * _DEG2RAD
        sin_b_eff = math.sin(max(5.0, beta_abs) * _DEG2RAD)

        p_wind_down = q_z * k_d * (0.90 + 1.10 * sin_b_eff) * z_mult
        p_wind_up = q_z * k_d * (1.05 + 1.15 * sin_b_eff) * z_mult
        w_down_v = p_wind_down * math.cos(beta_rad)
        w_up_v = p_wind_up * math.cos(beta_rad)
        w_horiz = max(p_wind_up, p_wind_down) * max(0.18, math.sin(beta_rad))

        cs_snow = 1.0 if beta_abs <= 15.0 else (0.0 if beta_abs >= 70.0 else (70.0 - beta_abs) / 55.0)
        p_snow_h = 0.7 * snow_exposure_factor * snow_thermal_factor * ground_snow_kn_m2 * cs_snow

        a_pile = (w * l) / n_piles
        d_kn = dead_load_kn_m2 * a_pile
        s_kn = p_snow_h * a_pile * math.cos(beta_rad)
        w_down_kn, w_up_kn = w_down_v * a_pile, w_up_v * a_pile
        h_shear_kn = w_horiz * a_pile

        chord_m = min(w, l) if is_tracker else l
        ecc_m = (0.12 if is_tracker else 0.15) * chord_m
        m_aero_knm = max(w_up_kn, w_down_kn) * ecc_m
        m0_knm = h_shear_kn * hub_m + m_aero_knm
        if not is_tracker and n_piles >= 2:
            leg_span = leg_spacing_m if leg_spacing_m is not None else max(0.5, 0.55 * chord_m)
            leg_ot_delta = (2.0 * m0_knm) / leg_span
        else:
            leg_ot_delta = 0.0

        p_comp_kn = max(
            1.4 * d_kn,
            1.2 * d_kn + 1.0 * s_kn + 0.5 * (w_down_kn + leg_ot_delta),
            1.2 * d_kn + (w_down_kn + leg_ot_delta) + 0.3 * s_kn,
        )
        p_uplift_kn = max(0.0, (w_up_kn + leg_ot_delta) - 0.9 * d_kn)

        l_up = p_uplift_kn / (phi_u * fs * perim)
        l_comp = max(0.0, p_comp_kn - phi_c * qb * steel_toe_area) / (phi_c * fs * perim)
        if cu <= 0.0:
            c_sand = 0.5 * phi_l * gamma_s * pile_width_m * kp
            hi = 4.0
            while c_sand * hi * hi * hi < h_shear_kn * hi + m0_knm and hi < 256.0:
                hi *= 2.0
            if c_sand * hi * hi * hi < h_shear_kn * hi + m0_knm:
                raise ValueError(f"Broms sand lateral embedment at table {i} exceeds 256 m bracket")
            lo = 0.2
            for _ in range(46):
                mid = 0.5 * (lo + hi)
                if c_sand * mid * mid * mid >= h_shear_kn * mid + m0_knm:
                    hi = mid
                else:
                    lo = mid
            l_lat = hi
            f_s = math.sqrt(h_shear_kn / max(1e-6, 1.5 * phi_l * gamma_s * pile_width_m * kp))
            m_max_knm = m0_knm + (2.0 / 3.0) * h_shear_kn * f_s
        else:
            p_ult_lin = phi_l * 9.0 * cu * pile_width_m
            f_d = h_shear_kn / p_ult_lin
            m_max_knm = m0_knm + h_shear_kn * (1.5 * pile_width_m + 0.5 * f_d)
            g_d = math.sqrt((m0_knm + h_shear_kn * 1.5 * pile_width_m) / (2.25 * phi_l * cu * pile_width_m) + 2.0 * f_d * f_d)
            l_lat = 1.5 * pile_width_m + f_d + g_d

        embed_m = max(min_emb, l_up, l_comp, l_lat)
        total_len_m = embed_m + hub_m + 0.15
        steel_kg = n_piles * total_len_m * pile_kg_per_m
        if pile_yield_moment_knm is not None:
            bending_util = m_max_knm / pile_yield_moment_knm
            bending_overstressed = bending_util > 1.0
        else:
            bending_util = math.nan
            bending_overstressed = False
        if bending_overstressed:
            n_bend += 1

        if is_tracker:
            if validated_tracker_v_crit_ms is not None:
                aero_sf = validated_tracker_v_crit_ms / v_hub_ms
                aero_flag = aero_sf < 1.15
            else:
                v_scr = (68.0 - 0.55 * min(55.0, beta_abs)) * math.sqrt(2.2 / max(1.0, chord_m)) / math.sqrt(z_mult)
                aero_sf = v_scr / v_hub_ms
                aero_flag = True
        else:
            aero_sf, aero_flag = 9.99, False
        if aero_flag:
            n_aero += 1

        max_comp = max(max_comp, p_comp_kn)
        max_up = max(max_up, p_uplift_kn)
        max_emb = max(max_emb, embed_m)
        sum_emb += embed_m
        total_piles += n_piles
        total_steel_kg += steel_kg
        rows.append((i, zone, aero_flag, bending_overstressed, [q_z, p_wind_up, p_wind_down, p_comp_kn, p_uplift_kn, h_shear_kn, m_max_knm, embed_m, total_len_m, steel_kg, aero_sf, bending_util]))

    return (n_int, n_per, n_cor, n_aero, n_bend, max_up, max_comp, max_emb, sum_emb / len(rows), total_piles, total_steel_kg / 1000.0, rows)


def _table_looks_like_tracker(t: dict[str, Any]) -> bool:
    if any(k in t for k in ("tracker_width_m", "axis_length_m", "axis_azimuth_deg", "axis_tilt_deg", "stow_tilt_deg", "max_phi_deg")):
        return True
    kind = str(t.get("table_type") or t.get("kind") or t.get("type") or "").strip().lower()
    return "tracker" in kind or kind == "sat"


def audit_wind_foundation_geotech(
    *,
    tables: list[dict[str, Any]],
    v_design_ms: float = 42.0,
    ground_snow_kn_m2: float = 0.5,
    dead_load_kn_m2: float = 0.22,
    exposure_category: str = "C",
    k_zt: float = 1.0,
    k_d: float = 0.85,
    k_e: float = 1.0,
    soil_class: str = "medium_sand",
    pile_width_m: float = 0.15,
    pile_kg_per_m: float = 13.4,
    pile_yield_moment_knm: float | None = None,
    is_tracker: bool | None = None,
    validated_tracker_v_crit_ms: float | None = None,
    zone_edge_depth_m: float = 15.0,
    leg_spacing_m: float | None = None,
    snow_exposure_factor: float = 0.9,
    snow_thermal_factor: float = 1.2,
    include_per_table: bool = True,
) -> dict[str, Any]:
    """Run ASCE 7-22 structural wind zoning & Broms geotechnical pile foundation audit."""
    if not tables:
        raise ValueError("tables must be non-empty")
    exp_key = str(exposure_category).strip().lower()
    if exp_key not in _EXPOSURE_MAP:
        raise ValueError(f"Unknown exposure_category {exposure_category!r}; expected B, C, or D")
    soil_key = str(soil_class).strip().lower()
    if soil_key not in _SOIL_MAP:
        raise ValueError(f"Unknown soil_class {soil_class!r}; expected one of {tuple(_SOIL_MAP)}")
    exp_code, soil_code = _EXPOSURE_MAP[exp_key], _SOIL_MAP[soil_key]

    eff_is_tracker = any(_table_looks_like_tracker(t) for t in tables if isinstance(t, dict)) if is_tracker is None else bool(is_tracker)

    for name, val, lo, hi in (
        ("v_design_ms", v_design_ms, 10.0, 90.0),
        ("ground_snow_kn_m2", ground_snow_kn_m2, 0.0, 15.0),
        ("dead_load_kn_m2", dead_load_kn_m2, 0.05, 2.0),
        ("k_zt", k_zt, 1.0, 3.0),
        ("k_d", k_d, 0.7, 1.0),
        ("k_e", k_e, 0.6, 1.05),
        ("pile_width_m", pile_width_m, 0.06, 0.50),
        ("pile_kg_per_m", pile_kg_per_m, 3.0, 80.0),
        ("zone_edge_depth_m", zone_edge_depth_m, 1.0, 100.0),
        ("snow_exposure_factor", snow_exposure_factor, 0.7, 1.2),
        ("snow_thermal_factor", snow_thermal_factor, 0.85, 1.3),
    ):
        if isinstance(val, bool) or not (math.isfinite(float(val)) and lo <= float(val) <= hi):
            raise ValueError(f"Invalid wind/geotech parameter {name}")
    my_opt: float | None = None
    if pile_yield_moment_knm is not None:
        if isinstance(pile_yield_moment_knm, bool) or not (math.isfinite(float(pile_yield_moment_knm)) and 2.0 <= float(pile_yield_moment_knm) <= 500.0):
            raise ValueError("pile_yield_moment_knm must be in [2, 500] kN*m")
        my_opt = float(pile_yield_moment_knm)
    ls_opt: float | None = None
    if leg_spacing_m is not None:
        if isinstance(leg_spacing_m, bool) or not (math.isfinite(float(leg_spacing_m)) and 0.3 <= float(leg_spacing_m) <= 20.0):
            raise ValueError("leg_spacing_m must be in [0.3, 20] m")
        ls_opt = float(leg_spacing_m)
    vc_opt: float | None = None
    if validated_tracker_v_crit_ms is not None:
        if isinstance(validated_tracker_v_crit_ms, bool) or not (math.isfinite(float(validated_tracker_v_crit_ms)) and 10.0 <= float(validated_tracker_v_crit_ms) <= 150.0):
            raise ValueError("validated_tracker_v_crit_ms must be in [10, 150] m/s")
        vc_opt = float(validated_tracker_v_crit_ms)

    tbl_tuples: list[tuple[float, float, float, float, float, float, float, int]] = []
    for i, t in enumerate(tables):
        g = normalize_table_geom(t)
        if g is not None:
            cx, cy = g["x"], g["y"]
            # Preserve explicit tracker / shed dimension aliases even when x/y coordinates are also present
            w = float(t["width_m"]) if "width_m" in t else (
                float(t["tracker_width_m"]) if "tracker_width_m" in t else (
                    float(t["long_shed_m"]) if "long_shed_m" in t else g["width_m"]
                )
            )
            l = float(t["length_m"]) if "length_m" in t else (
                float(t["axis_length_m"]) if "axis_length_m" in t else (
                    float(t["larg_shed_m"]) if "larg_shed_m" in t else g["length_m"]
                )
            )
            az = float(t.get("azimuth_deg", g.get("azimuth_deg", 0.0)))
            default_tlt = g["tilt_deg"] if ("tilt_deg" in t or not eff_is_tracker) else float(t.get("stow_tilt_deg", 10.0))
        else:
            orig = t.get("origin_m")
            cx = float(t["x"]) if "x" in t else (float(orig[0]) if isinstance(orig, (list, tuple)) and len(orig) >= 2 else 0.0)
            cy = float(t["y"]) if "y" in t else (float(orig[1]) if isinstance(orig, (list, tuple)) and len(orig) >= 2 else 0.0)
            w = float(t.get("width_m", t.get("tracker_width_m", t.get("long_shed_m", 4.0))))
            l = float(t.get("length_m", t.get("axis_length_m", t.get("larg_shed_m", 2.2))))
            az = float(t.get("azimuth_deg", t.get("axis_azimuth_deg", 0.0)))
            default_tlt = 10.0 if eff_is_tracker else 22.0
        tlt = float(t.get("tilt_deg", t.get("stow_tilt_deg", default_tlt)))
        hub = float(t.get("hub_height_m", 1.8 if eff_is_tracker else 1.5))
        np_raw = t.get("n_piles", max(2, int(round(max(w, l) / 5.0))))
        if isinstance(np_raw, bool) or not isinstance(np_raw, int) or np_raw < 1:
            raise ValueError(f"Invalid n_piles at table {i}")
        if not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(w) and w > 0.0 and math.isfinite(l) and l > 0.0 and math.isfinite(tlt) and -70.0 <= tlt <= 70.0 and math.isfinite(az) and -360.0 <= az <= 360.0 and math.isfinite(hub) and 0.3 <= hub <= 10.0):
            raise ValueError(f"Invalid table specification at index {i}")
        tbl_tuples.append((cx, cy, w, l, tlt, az, hub, np_raw))

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "audit_wind_foundation_geotech_rs"):
        res = rs.audit_wind_foundation_geotech_rs(
            tbl_tuples, float(v_design_ms), float(ground_snow_kn_m2), float(dead_load_kn_m2),
            exp_code, float(k_zt), float(k_d), float(k_e), soil_code,
            float(pile_width_m), float(pile_kg_per_m), my_opt,
            eff_is_tracker, vc_opt, float(zone_edge_depth_m),
            ls_opt, float(snow_exposure_factor), float(snow_thermal_factor),
        )
        backend = "rust_geotech_wind"
    else:
        res = _audit_geotech_py(
            tbl_tuples, float(v_design_ms), float(ground_snow_kn_m2), float(dead_load_kn_m2),
            exp_code, float(k_zt), float(k_d), float(k_e), soil_code,
            float(pile_width_m), float(pile_kg_per_m), my_opt,
            eff_is_tracker, vc_opt, float(zone_edge_depth_m),
            ls_opt, float(snow_exposure_factor), float(snow_thermal_factor),
        )
        backend = "python_geotech_wind"

    aero_basis = (
        "not_applicable_fixed" if not eff_is_tracker
        else ("validated_hub_gust_v_crit" if vc_opt is not None else "unverified_requires_wind_tunnel_v_crit")
    )
    bending_verified = my_opt is not None
    out: dict[str, Any] = {
        "backend": backend,
        "table_count": len(tbl_tuples),
        "is_tracker": eff_is_tracker,
        "exposure_category": exp_key.upper(),
        "soil_class": soil_key,
        "v_design_ms": round(float(v_design_ms), 2),
        "zone_counts": {"interior": int(res[0]), "perimeter": int(res[1]), "corner": int(res[2])},
        "aeroelastic_check_basis": aero_basis,
        "aeroelastic_unstable_count": int(res[3]),
        "bending_capacity_verified": bending_verified,
        "bending_overstressed_count": int(res[4]),
        "foundation_section_feasible": bending_verified and int(res[4]) == 0,
        "max_pile_uplift_kn": round(float(res[5]), 2),
        "max_pile_compression_kn": round(float(res[6]), 2),
        "max_embed_depth_m": round(float(res[7]), 3),
        "mean_embed_depth_m": round(float(res[8]), 3),
        "total_piles": int(res[9]),
        "total_foundation_steel_tonnes": round(float(res[10]), 3),
    }
    if include_per_table:
        out["tables"] = [
            {
                "table_index": int(idx),
                "wind_zone": _ZONE_NAMES[int(z)],
                "aeroelastic_unstable": bool(au),
                "bending_overstressed": bool(bo),
                "q_z_kpa": round(float(v[0]), 3),
                "p_wind_up_kpa": round(float(v[1]), 3),
                "p_wind_down_kpa": round(float(v[2]), 3),
                "pile_compression_kn": round(float(v[3]), 2),
                "pile_uplift_kn": round(float(v[4]), 2),
                "pile_shear_kn": round(float(v[5]), 2),
                "pile_moment_knm": round(float(v[6]), 2),
                "embed_depth_m": round(float(v[7]), 3),
                "total_pile_length_m": round(float(v[8]), 3),
                "steel_kg": round(float(v[9]), 2),
                "aero_safety_factor": round(float(v[10]), 3),
                "pile_bending_utilization": None if not math.isfinite(float(v[11])) else round(float(v[11]), 3),
                "x": round(tbl_tuples[int(idx)][0], 3),
                "y": round(tbl_tuples[int(idx)][1], 3),
            }
            for idx, z, au, bo, v in res[11]
        ]
    return out
