"""ASCE 7-22 Structural Wind Zoning & Broms Geotechnical Pile Foundation Audit.

`rayon`-parallel per-table wind-pressure zoning (interior / perimeter / corner), ASCE 7-22
§26.10 velocity pressure & §2.3.1 LRFD strength-level combinations, Broms lateral/axial pile
embedment sizing with unplugged steel toe area & plastic-hinge yield-moment check, and
validated tracker aeroelastic stability verification powered by the native Rust core.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core
from pvsyst_auto.engineering.electrical_bom import normalize_table_geom

_EXPOSURE_MAP: dict[str, int] = {"b": 0, "c": 1, "d": 2}
_SOIL_MAP: dict[str, int] = {
    "dense_sand": 0,
    "medium_sand": 1,
    "stiff_clay": 2,
    "soft_clay": 3,
    "weathered_rock": 4,
}
_ZONE_NAMES: tuple[str, ...] = ("interior", "perimeter", "corner")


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

    rs = require_rust_core()
    res = rs.audit_wind_foundation_geotech_rs(
        tbl_tuples, float(v_design_ms), float(ground_snow_kn_m2), float(dead_load_kn_m2),
        exp_code, float(k_zt), float(k_d), float(k_e), soil_code,
        float(pile_width_m), float(pile_kg_per_m), my_opt,
        eff_is_tracker, vc_opt, float(zone_edge_depth_m),
        ls_opt, float(snow_exposure_factor), float(snow_thermal_factor),
    )
    backend = "rust_geotech_wind"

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
