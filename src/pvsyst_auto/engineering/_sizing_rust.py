"""Rust-accelerated combinatorial PV-inverter electrical sizing search (v0.28.0).

Maintains exact 1:1 numerical parity with pure-Python fallbacks under `PVSYST_DISABLE_RUST=1`.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core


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
    """Find optimal integer (n_inv, n_series, n_strings_per_inverter) for one OND (Rust or Python)."""
    rs = get_rust_core()
    hit: tuple[int, int, int, float, float, float, float, float] | None = None
    if rs is not None and hasattr(rs, "find_best_ond_config_rs"):
        hit = rs.find_best_ond_config_rs(
            int(n_inv_min), int(n_inv_max), int(n_series_min), int(n_series_max),
            int(max_strings_per_inv), int(nb_mppt), float(pnom_ac_kw), float(pnom_w),
            float(vmp_v), float(vnom_eff), float(target_dc_kw), float(target_dc_ac),
            float(min_dc_ac_ratio), float(max_dc_ac_ratio), float(capacity_tolerance_pct),
            int(orientation_count),
        )
    else:
        best_cost = float("inf")
        for n_inv in range(n_inv_min, n_inv_max + 1):
            ac_total_kw = n_inv * pnom_ac_kw
            if ac_total_kw <= 0:
                continue
            for n_ser in range(n_series_min, n_series_max + 1):
                str_kw = (n_ser * pnom_w) / 1000.0
                ideal_str = (target_dc_kw / n_inv) / str_kw
                lo_str = max(1, int(math.floor(ideal_str)) - 2)
                hi_str = min(max_strings_per_inv, int(math.ceil(ideal_str)) + 2)
                for n_str in range(lo_str, hi_str + 1):
                    if n_inv * n_str < orientation_count:
                        continue
                    dc_total_kw = n_inv * n_str * str_kw
                    cap_err_pct = abs(dc_total_kw - target_dc_kw) / target_dc_kw * 100.0
                    if cap_err_pct > capacity_tolerance_pct + 1e-9:
                        continue
                    dc_ac = dc_total_kw / ac_total_kw
                    if dc_ac < min_dc_ac_ratio - 1e-9 or dc_ac > max_dc_ac_ratio + 1e-9:
                        continue
                    vmp_stc_str = n_ser * vmp_v
                    v_err = abs(vmp_stc_str - vnom_eff) / max(1.0, vnom_eff)
                    ratio_err = abs(dc_ac - target_dc_ac) / max(0.1, target_dc_ac)
                    cap_err = cap_err_pct / max(1.0, capacity_tolerance_pct)
                    asym_pen = 0.05 if (n_str % nb_mppt != 0 and n_str > nb_mppt) else 0.0
                    cost = 0.45 * v_err + 0.30 * cap_err + 0.20 * ratio_err + asym_pen
                    if cost < best_cost:
                        best_cost = cost
                        hit = (n_inv, n_ser, n_str, dc_total_kw, ac_total_kw, dc_ac, cap_err_pct, cost)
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
        "capacity_error_pct": round(float(cap_err_pct), 2),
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
    """Rayon-parallel full-catalog electrical sizing search (Rust or exact pure-Python fallback)."""
    rs = get_rust_core()
    if rs is not None and hasattr(rs, "search_catalog_inverter_sizing_rs"):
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
                "capacity_error_pct": round(float(ce), 2), "cost": round(float(cost), 6),
                "max_strings_per_mppt": int(mpm),
            }
            for idx, ni, ns, nst, dc, ac, r, ce, cost, mpm in raw
        ], "rust_catalog_sizing"

    min_ac_needed = target_dc_kw * (1.0 - capacity_tolerance_pct / 100.0) / max_dc_ac_ratio
    max_ac_needed = target_dc_kw * (1.0 + capacity_tolerance_pct / 100.0) / min_dc_ac_ratio
    mid_dc_ac = 0.5 * (min_dc_ac_ratio + max_dc_ac_ratio)
    hits: list[tuple[float, int, dict[str, Any]]] = []
    for idx, c in enumerate(candidates):
        pnom_ac_kw, vmpp_min, vmpp_max, vabs_max, vnom_eff, nb_mppt, nb_inputs, idc_pm, isc_pm, idc_tot = c
        if pnom_ac_kw <= 0 or nb_mppt <= 0 or nb_inputs <= 0 or nb_mppt < orientation_count:
            continue
        v_sys_max = min(vabs_max, vmax_std)
        n_ser_max = min(
            int(math.floor(v_sys_max / voc_cold)) if voc_cold > 0 else 0,
            int(math.floor(vmpp_max / vmp_cold)) if vmp_cold > 0 else 0,
        )
        n_ser_min = int(math.ceil(vmpp_min / vmp_hot)) if vmp_hot > 0 else 9999
        if n_ser_max < 1 or n_ser_min > n_ser_max:
            continue
        max_str_pm = min(int(math.floor(idc_pm / imp_eff)), int(math.floor(isc_pm / isc_eff)))
        if max_str_pm < 1:
            continue
        max_str_tot = int(math.floor(idc_tot / imp_eff)) if (idc_tot and idc_tot > 0) else nb_inputs
        max_str_inv = min(nb_inputs, nb_mppt * max_str_pm, max_str_tot)
        if max_str_inv < max(1, orientation_count):
            continue
        n_inv_min = max(1, int(math.floor(min_ac_needed / pnom_ac_kw)))
        n_inv_max = max(n_inv_min, int(math.ceil(max_ac_needed / pnom_ac_kw)))
        if n_inv_max - n_inv_min > 80:
            center = max(1, int(round((target_dc_kw / mid_dc_ac) / pnom_ac_kw)))
            n_inv_min, n_inv_max = max(1, center - 20), center + 20
        best_cost = float("inf")
        best_hit: dict[str, Any] | None = None
        for n_inv in range(n_inv_min, n_inv_max + 1):
            ac_total = n_inv * pnom_ac_kw
            for n_ser in range(n_ser_min, n_ser_max + 1):
                str_kw = (n_ser * pnom_w) / 1000.0
                ideal_str = (target_dc_kw / n_inv) / str_kw
                for n_str in range(max(1, int(math.floor(ideal_str)) - 2), min(max_str_inv, int(math.ceil(ideal_str)) + 2) + 1):
                    if n_inv * n_str < orientation_count:
                        continue
                    dc_total = n_inv * n_str * str_kw
                    cap_err_pct = abs(dc_total - target_dc_kw) / target_dc_kw * 100.0
                    if cap_err_pct > capacity_tolerance_pct + 1e-9:
                        continue
                    dc_ac = dc_total / ac_total
                    if dc_ac < min_dc_ac_ratio - 1e-9 or dc_ac > max_dc_ac_ratio + 1e-9:
                        continue
                    v_err = abs(n_ser * vmp_stc - vnom_eff) / max(1.0, vnom_eff)
                    r_err = abs(dc_ac - target_dc_ac) / max(0.1, target_dc_ac)
                    c_err = cap_err_pct / max(1.0, capacity_tolerance_pct)
                    asym = 0.05 if (n_str % nb_mppt != 0 and n_str > nb_mppt) else 0.0
                    cost = 0.45 * v_err + 0.30 * c_err + 0.20 * r_err + asym
                    if cost < best_cost:
                        best_cost = cost
                        best_hit = {
                            "candidate_index": idx, "n_inverters": n_inv, "n_series": n_ser,
                            "n_strings_per_inverter": n_str, "actual_dc_kw": round(dc_total, 3),
                            "actual_ac_kw": round(ac_total, 3), "dc_ac_ratio": round(dc_ac, 4),
                            "capacity_error_pct": round(cap_err_pct, 2), "cost": round(cost, 6),
                            "max_strings_per_mppt": max_str_pm,
                        }
        if best_hit is not None:
            hits.append((best_cost, idx, best_hit))
    hits.sort(key=lambda x: (x[0], x[1]))
    return [h[2] for h in hits], "python_catalog_sizing"
