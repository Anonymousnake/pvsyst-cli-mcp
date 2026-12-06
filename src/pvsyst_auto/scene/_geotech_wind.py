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
    z = max(4.57, z_m)
    if exp_code == 0:
        alpha, zg, min_kz = 7.5, 975.36, 0.57
    elif exp_code == 1:
        alpha, zg, min_kz = 9.8, 755.90, 0.85
    else:
        alpha, zg, min_kz = 11.5, 640.08, 1.03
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
    tbl_tuples: list[tuple[float, float, float, float, float, float, int]],
    v_design_ms: float, ground_snow_kn_m2: float, dead_load_kn_m2: float,
    exp_code: int, k_zt: float, k_d: float, k_e: float, soil_code: int,
    pile_width_m: float, pile_kg_per_m: float, pile_yield_moment_knm: float,
    is_tracker: bool, validated_tracker_v_crit_ms: float | None, zone_edge_depth_m: float,
):
    min_x = min(t[0] - 0.5 * t[2] for t in tbl_tuples)
    max_x = max(t[0] + 0.5 * t[2] for t in tbl_tuples)
    min_y = min(t[1] - 0.5 * t[3] for t in tbl_tuples)
    max_y = max(t[1] + 0.5 * t[3] for t in tbl_tuples)

    cu, gamma_s, kp, fs, qb, min_emb = _soil_params_py(soil_code)
    perim = 4.0 * pile_width_m
    steel_toe_area = min(pile_width_m * pile_width_m, pile_kg_per_m / _STEEL_DENSITY)
    phi_u, phi_l, phi_c = 0.65, 0.70, 0.75

    rows = []
    n_int = n_per = n_cor = n_aero = n_bend = total_piles = 0
    max_up = max_comp = max_emb = sum_emb = total_steel_kg = 0.0

    for i, (cx, cy, w, l, tlt_deg, hub_m, n_piles) in enumerate(tbl_tuples):
        dx_edge = max(0.0, min(cx - min_x, max_x - cx))
        dy_edge = max(0.0, min(cy - min_y, max_y - cy))
        if dx_edge < zone_edge_depth_m and dy_edge < zone_edge_depth_m:
            zone, z_mult = 2, 1.65
            n_cor += 1
        elif dx_edge < zone_edge_depth_m or dy_edge < zone_edge_depth_m:
            zone, z_mult = 1, 1.35
            n_per += 1
        else:
            zone, z_mult = 0, 1.00
            n_int += 1

        kz = _kz_asce7_22_py(hub_m, exp_code)
        q_z = 0.000613 * kz * k_zt * k_e * v_design_ms * v_design_ms
        beta_abs = abs(tlt_deg)
        beta_rad = beta_abs * _DEG2RAD
        sin_b_eff = math.sin(max(5.0, beta_abs) * _DEG2RAD)

        p_wind_down = q_z * k_d * (0.90 + 1.10 * sin_b_eff) * z_mult
        p_wind_up = q_z * k_d * (1.05 + 1.15 * sin_b_eff) * z_mult
        w_down_v = p_wind_down * math.cos(beta_rad)
        w_up_v = p_wind_up * math.cos(beta_rad)
        w_horiz = max(p_wind_up, p_wind_down) * max(0.18, math.sin(beta_rad))

        cs_snow = 1.0 if beta_abs <= 15.0 else (0.0 if beta_abs >= 70.0 else (70.0 - beta_abs) / 55.0)
        p_snow_v = 0.7 * ground_snow_kn_m2 * cs_snow

        a_pile = (w * l) / n_piles
        d_kn, s_kn = dead_load_kn_m2 * a_pile, p_snow_v * a_pile
        w_down_kn, w_up_kn = w_down_v * a_pile, w_up_v * a_pile
        h_shear_kn = w_horiz * a_pile

        chord_m = min(w, l) if is_tracker else l
        ecc_m = (0.12 if is_tracker else 0.15) * chord_m
        m_aero_knm = max(w_up_kn, w_down_kn) * ecc_m
        m0_knm = h_shear_kn * hub_m + m_aero_knm
        leg_ot_delta = (m_aero_knm / max(0.5, 0.55 * chord_m)) if (not is_tracker and n_piles >= 2) else 0.0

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
            while c_sand * hi * hi * hi < h_shear_kn * hi + m0_knm and hi < 60.0:
                hi *= 2.0
            lo = 0.2
            for _ in range(42):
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
        bending_util = m_max_knm / pile_yield_moment_knm
        bending_overstressed = bending_util > 1.0
        if bending_overstressed:
            n_bend += 1

        if is_tracker:
            if validated_tracker_v_crit_ms is not None:
                aero_sf = validated_tracker_v_crit_ms / v_design_ms
                aero_flag = aero_sf < 1.15
            else:
                v_scr = (68.0 - 0.55 * min(55.0, beta_abs)) * math.sqrt(2.2 / max(1.0, chord_m)) / math.sqrt(z_mult)
                aero_sf = v_scr / v_design_ms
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
    pile_yield_moment_knm: float = 35.0,
    is_tracker: bool = False,
    validated_tracker_v_crit_ms: float | None = None,
    zone_edge_depth_m: float = 15.0,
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

    for name, val, lo, hi in (
        ("v_design_ms", v_design_ms, 10.0, 90.0),
        ("ground_snow_kn_m2", ground_snow_kn_m2, 0.0, 15.0),
        ("dead_load_kn_m2", dead_load_kn_m2, 0.05, 2.0),
        ("k_zt", k_zt, 1.0, 3.0),
        ("k_d", k_d, 0.7, 1.0),
        ("k_e", k_e, 0.6, 1.05),
        ("pile_width_m", pile_width_m, 0.06, 0.50),
        ("pile_kg_per_m", pile_kg_per_m, 3.0, 80.0),
        ("pile_yield_moment_knm", pile_yield_moment_knm, 2.0, 500.0),
        ("zone_edge_depth_m", zone_edge_depth_m, 1.0, 100.0),
    ):
        if isinstance(val, bool) or not (math.isfinite(float(val)) and lo <= float(val) <= hi):
            raise ValueError(f"Invalid wind/geotech parameter {name}")
    vc_opt: float | None = None
    if validated_tracker_v_crit_ms is not None:
        if isinstance(validated_tracker_v_crit_ms, bool) or not (math.isfinite(float(validated_tracker_v_crit_ms)) and 10.0 <= float(validated_tracker_v_crit_ms) <= 150.0):
            raise ValueError("validated_tracker_v_crit_ms must be in [10, 150] m/s")
        vc_opt = float(validated_tracker_v_crit_ms)

    tbl_tuples: list[tuple[float, float, float, float, float, float, int]] = []
    for i, t in enumerate(tables):
        g = normalize_table_geom(t)
        if g is not None:
            cx, cy, w, l = g["x"], g["y"], g["width_m"], g["length_m"]
            default_tlt = g["tilt_deg"] if ("tilt_deg" in t or not is_tracker) else float(t.get("stow_tilt_deg", 10.0))
        else:
            orig = t.get("origin_m")
            cx = float(t["x"]) if "x" in t else (float(orig[0]) if isinstance(orig, (list, tuple)) and len(orig) >= 2 else 0.0)
            cy = float(t["y"]) if "y" in t else (float(orig[1]) if isinstance(orig, (list, tuple)) and len(orig) >= 2 else 0.0)
            w = float(t.get("width_m", t.get("tracker_width_m", t.get("long_shed_m", 4.0))))
            l = float(t.get("length_m", t.get("axis_length_m", t.get("larg_shed_m", 2.2))))
            default_tlt = 10.0 if is_tracker else 22.0
        tlt = float(t.get("tilt_deg", t.get("stow_tilt_deg", default_tlt)))
        hub = float(t.get("hub_height_m", 1.8 if is_tracker else 1.5))
        np_raw = t.get("n_piles", max(2, int(round(max(w, l) / 5.0))))
        if isinstance(np_raw, bool) or not isinstance(np_raw, int) or np_raw < 1:
            raise ValueError(f"Invalid n_piles at table {i}")
        if not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(w) and w > 0.0 and math.isfinite(l) and l > 0.0 and math.isfinite(tlt) and -70.0 <= tlt <= 70.0 and math.isfinite(hub) and 0.3 <= hub <= 10.0):
            raise ValueError(f"Invalid table specification at index {i}")
        tbl_tuples.append((cx, cy, w, l, tlt, hub, np_raw))

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "audit_wind_foundation_geotech_rs"):
        res = rs.audit_wind_foundation_geotech_rs(
            tbl_tuples, float(v_design_ms), float(ground_snow_kn_m2), float(dead_load_kn_m2),
            exp_code, float(k_zt), float(k_d), float(k_e), soil_code,
            float(pile_width_m), float(pile_kg_per_m), float(pile_yield_moment_knm),
            bool(is_tracker), vc_opt, float(zone_edge_depth_m),
        )
        backend = "rust_geotech_wind"
    else:
        res = _audit_geotech_py(
            tbl_tuples, float(v_design_ms), float(ground_snow_kn_m2), float(dead_load_kn_m2),
            exp_code, float(k_zt), float(k_d), float(k_e), soil_code,
            float(pile_width_m), float(pile_kg_per_m), float(pile_yield_moment_knm),
            bool(is_tracker), vc_opt, float(zone_edge_depth_m),
        )
        backend = "python_geotech_wind"

    aero_basis = (
        "not_applicable_fixed" if not is_tracker
        else ("validated_v_crit" if vc_opt is not None else "unverified_requires_wind_tunnel_v_crit")
    )
    out: dict[str, Any] = {
        "backend": backend,
        "table_count": len(tbl_tuples),
        "exposure_category": exp_key.upper(),
        "soil_class": soil_key,
        "v_design_ms": round(float(v_design_ms), 2),
        "zone_counts": {"interior": int(res[0]), "perimeter": int(res[1]), "corner": int(res[2])},
        "aeroelastic_check_basis": aero_basis,
        "aeroelastic_unstable_count": int(res[3]),
        "bending_overstressed_count": int(res[4]),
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
                "pile_bending_utilization": round(float(v[11]), 3),
                "x": round(tbl_tuples[int(idx)][0], 3),
                "y": round(tbl_tuples[int(idx)][1], 3),
            }
            for idx, z, au, bo, v in res[11]
        ]
    return out
