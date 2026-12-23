"""Rust-accelerated combinatorial PV-inverter electrical sizing search."""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core


def find_best_ond_config(
    *,
    n_inv_min: int,
    n_inv_max: int,
    n_series_min: int,
    n_series_max: int,
    max_strings_per_inv: int,
    nb_mppt: int,
    pnom_ac_kw: float,
    pnom_w: float,
    vmp_v: float,
    vnom_eff: float,
    target_dc_kw: float,
    target_dc_ac: float,
    min_dc_ac_ratio: float,
    max_dc_ac_ratio: float,
    capacity_tolerance_pct: float,
    orientation_count: int,
    voc_cold: float,
    vmp_hot: float,
    vmp_cold: float,
    imp_eff: float,
    isc_eff: float,
    max_str_per_mppt: int,
) -> dict[str, Any] | None:
    """Find optimal integer (n_inv, n_series, n_strings_per_inverter) for one OND via Rust."""
    rs = require_rust_core()
    hit = rs.find_best_ond_config_rs(
        int(n_inv_min), int(n_inv_max), int(n_series_min), int(n_series_max),
        int(max_strings_per_inv), int(nb_mppt), float(pnom_ac_kw), float(pnom_w),
        float(vmp_v), float(vnom_eff), float(target_dc_kw), float(target_dc_ac),
        float(min_dc_ac_ratio), float(max_dc_ac_ratio), float(capacity_tolerance_pct),
        int(orientation_count),
    )
    if hit is None:
        return None
    n_inv, n_ser, n_str, dc_total_kw, ac_total_kw, dc_ac, cap_err_pct, _ = hit
    vmp_stc_str = n_ser * vmp_v
    return {
        "n_inverters": int(n_inv),
        "n_series": int(n_ser),
        "n_strings_per_inverter": int(n_str),
        "total_strings": int(n_inv * n_str),
        "total_modules": int(n_inv * n_str * n_ser),
        "actual_dc_kw": round(float(dc_total_kw), 3),
        "actual_ac_kw": round(float(ac_total_kw), 3),
        "dc_ac_ratio": round(float(dc_ac), 4),
        "capacity_error_pct": round(float(cap_err_pct), 2) + 0.0,
        "string_voc_cold_v": round(n_ser * voc_cold, 2),
        "string_vmp_stc_v": round(vmp_stc_str, 2),
        "string_vmp_hot_v": round(n_ser * vmp_hot, 2),
        "string_vmp_cold_v": round(n_ser * vmp_cold, 2),
        "vnom_eff_v": round(vnom_eff, 1),
        "effective_imp_a": round(imp_eff, 2),
        "effective_isc_a": round(isc_eff, 2),
        "max_strings_per_mppt": int(max_str_per_mppt),
        "used_strings_per_mppt_max": int(math.ceil(n_str / nb_mppt)),
    }


def search_catalog_inverter_sizing_batch(
    *,
    candidates: list[tuple[float, float, float, float, float, int, int, float, float, float | None]],
    pnom_w: float,
    voc_cold: float,
    vmp_cold: float,
    vmp_hot: float,
    vmp_stc: float,
    vmax_std: float,
    imp_eff: float,
    isc_eff: float,
    target_dc_kw: float,
    target_dc_ac: float = 1.15,
    min_dc_ac_ratio: float = 0.85,
    max_dc_ac_ratio: float = 1.45,
    capacity_tolerance_pct: float = 10.0,
    orientation_count: int = 1,
) -> tuple[list[dict[str, Any]], str]:
    """Rayon-parallel full-catalog electrical sizing search via Rust."""
    rs = require_rust_core()
    raw = rs.search_catalog_inverter_sizing_rs(
        candidates, float(pnom_w), float(voc_cold), float(vmp_cold), float(vmp_hot),
        float(vmp_stc), float(vmax_std), float(imp_eff), float(isc_eff),
        float(target_dc_kw), float(target_dc_ac), float(min_dc_ac_ratio),
        float(max_dc_ac_ratio), float(capacity_tolerance_pct), int(orientation_count),
    )
    return [
        {
            "candidate_index": int(idx), "n_inverters": int(ni), "n_series": int(ns),
            "n_strings_per_inverter": int(nst), "actual_dc_kw": round(float(dc), 3),
            "actual_ac_kw": round(float(ac), 3), "dc_ac_ratio": round(float(r), 4),
            "capacity_error_pct": round(float(ce), 2) + 0.0, "cost": round(float(cost), 6),
            "max_strings_per_mppt": int(mpm),
        }
        for idx, ni, ns, nst, dc, ac, r, ce, cost, mpm in raw
    ], "rust_catalog_sizing"
