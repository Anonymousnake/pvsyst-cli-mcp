"""IEC 60076-7:2018 Transformer Top-Oil & Winding Hot-Spot Thermal Ageing Engine (v0.39.0).

Analytical sub-stepped exponential differential-equation thermal model supporting ONAN /
ONAN_DIST / ONAF / OFAF / ODAF cooling modes, optional heat-run temperature-rise overrides,
Kraft vs thermally-upgraded insulation ageing, and full IEC 60076-7 Table 3 overload headroom
(hot-spot + top-oil + current limits) with exact 1:1 fallback under ``PVSYST_DISABLE_RUST=1``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

_COOLING_TO_CODE: dict[str, int] = {"onan": 0, "onaf": 1, "ofaf": 2, "odaf": 3, "onan_dist": 4}
_INSULATION_TO_CODE: dict[str, int] = {
    "kraft": 0,
    "non_thermally_upgraded": 0,
    "thermally_upgraded": 1,
    "upgraded": 1,
}
_IEC_DEFAULTS: dict[int, tuple[float, float, float, float, float, float, float, float, float]] = {
    0: (0.8, 1.3, 0.5, 2.0, 2.0, 210.0, 10.0, 52.0, 26.0),
    1: (0.8, 1.3, 0.5, 2.0, 2.0, 150.0, 7.0, 52.0, 26.0),
    2: (1.0, 1.3, 1.0, 1.3, 1.0, 90.0, 7.0, 56.0, 22.0),
    3: (1.0, 2.0, 1.0, 1.0, 1.0, 90.0, 7.0, 49.0, 29.0),
    4: (0.8, 1.6, 1.0, 1.0, 2.0, 180.0, 4.0, 55.0, 23.0),
}


def _ageing_rate_py(theta_h: float, ins_code: int) -> float:
    if ins_code == 0:
        return 2.0 ** max(-60.0, min(60.0, (theta_h - 98.0) / 6.0))
    tk = max(100.0, theta_h + 273.0)
    return math.exp(max(-60.0, min(60.0, 15000.0 / 383.0 - 15000.0 / tk)))


def _run_tx_pass_py(
    load_kva: list[float], tamb_c: list[float], rated_kva: float, alpha: float, dt_min: float,
    loss_ratio_r: float, params: tuple[float, ...], ins_code: int, limit_c: float, record_series: bool,
):
    x, y, k11, k21, k22, tau_o, tau_w, d_or, h_gr = params
    n = len(load_kva)
    n_sub = max(1, min(288, math.ceil(dt_min / 5.0)))
    sub_dt = dt_min / n_sub
    sub_dt_h = sub_dt / 60.0
    e_o = math.exp(-sub_dt / (k11 * tau_o))
    e_h1 = math.exp(-sub_dt / (k22 * tau_w))
    e_h2 = math.exp(-sub_dt / (tau_o / k22))

    k0 = (max(0.0, load_kva[0]) * alpha) / rated_kva
    theta_o = tamb_c[0] + d_or * (((1.0 + k0 * k0 * loss_ratio_r) / (1.0 + loss_ratio_r)) ** x)
    ky0 = (k0 ** y) * h_gr
    d_h1, d_h2 = k21 * ky0, (k21 - 1.0) * ky0

    warm_n = max(1, min(n, math.ceil(24.0 * 60.0 / dt_min)))
    for idx in range(n - warm_n, n):
        k = (max(0.0, load_kva[idx]) * alpha) / rated_kva
        d_ult = tamb_c[idx] + d_or * (((1.0 + k * k * loss_ratio_r) / (1.0 + loss_ratio_r)) ** x)
        ky = (k ** y) * h_gr
        for _ in range(n_sub):
            theta_o = d_ult + (theta_o - d_ult) * e_o
            d_h1 = k21 * ky + (d_h1 - k21 * ky) * e_h1
            d_h2 = (k21 - 1.0) * ky + (d_h2 - (k21 - 1.0) * ky) * e_h2

    top_s: list[float] = []
    hot_s: list[float] = []
    peak_o = peak_h = -math.inf
    sum_h = peak_k = hrs_110 = hrs_lim = sum_v = 0.0
    total_sub = n * n_sub

    for idx in range(n):
        k = (max(0.0, load_kva[idx]) * alpha) / rated_kva
        if k > peak_k:
            peak_k = k
        d_ult = tamb_c[idx] + d_or * (((1.0 + k * k * loss_ratio_r) / (1.0 + loss_ratio_r)) ** x)
        ky = (k ** y) * h_gr
        theta_h_prev = theta_o + (d_h1 - d_h2)
        theta_h = theta_h_prev
        for _ in range(n_sub):
            theta_o = d_ult + (theta_o - d_ult) * e_o
            d_h1 = k21 * ky + (d_h1 - k21 * ky) * e_h1
            d_h2 = (k21 - 1.0) * ky + (d_h2 - (k21 - 1.0) * ky) * e_h2
            theta_h = theta_o + (d_h1 - d_h2)
            theta_h_mid = 0.5 * (theta_h_prev + theta_h)
            if theta_o > peak_o:
                peak_o = theta_o
            if theta_h > peak_h:
                peak_h = theta_h
            sum_h += theta_h_mid
            if theta_h_mid > 110.0:
                hrs_110 += sub_dt_h
            if theta_h_mid > limit_c:
                hrs_lim += sub_dt_h
            sum_v += _ageing_rate_py(theta_h_mid, ins_code)
            theta_h_prev = theta_h
        if record_series:
            top_s.append(theta_o)
            hot_s.append(theta_h)
    return peak_o, peak_h, sum_h / total_sub, peak_k, hrs_110, hrs_lim, sum_v / total_sub, top_s, hot_s


def simulate_transformer_thermal_ageing(
    *,
    load_kva: list[float],
    tamb_c: list[float],
    rated_kva: float,
    dt_hours: float = 1.0,
    cooling_mode: str = "ONAN",
    loss_ratio_r: float = 6.0,
    insulation_type: str = "thermally_upgraded",
    design_life_years: float = 30.0,
    max_hotspot_limit_c: float = 120.0,
    max_top_oil_limit_c: float = 105.0,
    max_current_pu: float | None = None,
    rated_top_oil_rise_k: float | None = None,
    rated_hotspot_gradient_k: float | None = None,
    k21_override: float | None = None,
    phases: int = 3,
    return_series: bool = False,
) -> dict[str, Any]:
    """Run IEC 60076-7:2018 top-oil & hot-spot thermal ageing and overload headroom analysis."""
    n = len(load_kva)
    if n == 0 or len(tamb_c) != n:
        raise ValueError("load_kva and tamb_c must have matching non-zero length")
    if isinstance(phases, bool) or phases not in (1, 3):
        raise ValueError("phases must be 1 or 3")
    cm_key = str(cooling_mode).strip().lower()
    if cm_key not in _COOLING_TO_CODE:
        raise ValueError(f"Unknown cooling_mode {cooling_mode!r}; expected ONAN, ONAN_DIST, ONAF, OFAF, or ODAF")
    ins_key = str(insulation_type).strip().lower()
    if ins_key not in _INSULATION_TO_CODE:
        raise ValueError(f"Unknown insulation_type {insulation_type!r}; expected kraft or thermally_upgraded")
    cm_code = _COOLING_TO_CODE[cm_key]
    ins_code = _INSULATION_TO_CODE[ins_key]

    if isinstance(rated_kva, bool) or not (math.isfinite(float(rated_kva)) and float(rated_kva) > 0.0):
        raise ValueError("Invalid IEC 60076-7 parameter rated_kva")
    large_cutoff_kva = (100_000.0 / 3.0) if phases == 1 else 100_000.0
    eff_max_cur = float(max_current_pu) if max_current_pu is not None else (1.30 if float(rated_kva) > large_cutoff_kva else 1.50)
    if isinstance(max_current_pu, bool):
        raise ValueError("Invalid IEC 60076-7 parameter max_current_pu")
    for name, val, lo, hi, slo in (
        ("dt_hours", dt_hours, 0.0, 24.0, True),
        ("loss_ratio_r", loss_ratio_r, 0.0, 50.0, True),
        ("design_life_years", design_life_years, 0.0, 100.0, True),
        ("max_hotspot_limit_c", max_hotspot_limit_c, 60.0, 180.0, False),
        ("max_top_oil_limit_c", max_top_oil_limit_c, 50.0, 140.0, False),
        ("max_current_pu", eff_max_cur, 0.5, 2.5, False),
    ):
        if isinstance(val, bool) or not math.isfinite(float(val)):
            raise ValueError(f"Invalid IEC 60076-7 parameter {name}")
        fv = float(val)
        if (fv <= lo if slo else fv < lo) or (hi is not None and fv > hi):
            raise ValueError(f"IEC 60076-7 parameter {name} out of range")
    r_or_opt = float(rated_top_oil_rise_k) if rated_top_oil_rise_k is not None else None
    r_hg_opt = float(rated_hotspot_gradient_k) if rated_hotspot_gradient_k is not None else None
    k21_opt = float(k21_override) if k21_override is not None else None
    if r_or_opt is not None and not (math.isfinite(r_or_opt) and 15.0 <= r_or_opt <= 90.0):
        raise ValueError("rated_top_oil_rise_k must be in [15, 90] K")
    if r_hg_opt is not None and not (math.isfinite(r_hg_opt) and 5.0 <= r_hg_opt <= 60.0):
        raise ValueError("rated_hotspot_gradient_k must be in [5, 60] K")
    if k21_opt is not None and (isinstance(k21_override, bool) or not (math.isfinite(k21_opt) and 1.0 <= k21_opt <= 5.0)):
        raise ValueError("k21_override must be in [1.0, 5.0]")

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "simulate_transformer_thermal_ageing_rs"):
        res = rs.simulate_transformer_thermal_ageing_rs(
            load_kva, tamb_c, float(rated_kva), float(dt_hours), cm_code, float(loss_ratio_r),
            ins_code, float(design_life_years), float(max_hotspot_limit_c), float(max_top_oil_limit_c),
            eff_max_cur, r_or_opt, r_hg_opt, k21_opt, int(phases), bool(return_series),
        )
        backend = "rust_iec60076_7"
    else:
        load_f = [float(x) for x in load_kva]
        tamb_f = [float(x) for x in tamb_c]
        for i in range(n):
            if not (math.isfinite(load_f[i]) and load_f[i] >= 0.0):
                raise ValueError(f"Invalid load_kva at step {i}")
            if not (math.isfinite(tamb_f[i]) and -80.0 <= tamb_f[i] <= 100.0):
                raise ValueError(f"Invalid tamb_c at step {i}")
        base_p = _IEC_DEFAULTS[cm_code]
        params = (
            base_p[0], base_p[1], base_p[2],
            k21_opt if k21_opt is not None else base_p[3],
            base_p[4], base_p[5], base_p[6],
            r_or_opt if r_or_opt is not None else base_p[7],
            r_hg_opt if r_hg_opt is not None else base_p[8],
        )
        dt_min = float(dt_hours) * 60.0
        peak_o, peak_h, mean_h, peak_k, hrs_110, hrs_lim, mean_v, top_s, hot_s = _run_tx_pass_py(
            load_f, tamb_f, float(rated_kva), 1.0, dt_min, float(loss_ratio_r),
            params, ins_code, float(max_hotspot_limit_c), bool(return_series),
        )
        ann_days = mean_v * 365.0
        est_life = min(100.0, float(design_life_years) * 365.0 / ann_days) if ann_days > 1e-9 else 100.0
        if peak_k <= 1e-9:
            headroom = eff_max_cur
        else:
            alpha_cap = min(5.0, eff_max_cur / peak_k)
            def _ok(a: float) -> bool:
                po, ph, _, _, _, _, mv, _, _ = _run_tx_pass_py(load_f, tamb_f, float(rated_kva), a, dt_min, float(loss_ratio_r), params, ins_code, float(max_hotspot_limit_c), False)
                return po <= float(max_top_oil_limit_c) and ph <= float(max_hotspot_limit_c) and mv <= 1.0
            if not _ok(0.0):
                headroom = 0.0
            elif _ok(alpha_cap):
                headroom = alpha_cap
            else:
                lo, hi = 0.0, alpha_cap
                for _ in range(30):
                    mid = 0.5 * (lo + hi)
                    if _ok(mid):
                        lo = mid
                    else:
                        hi = mid
                headroom = lo
        ann_scale = 8760.0 / (n * float(dt_hours))
        res = (peak_o, peak_h, mean_h, peak_k, hrs_110 * ann_scale, hrs_lim * ann_scale, ann_days, mean_v, est_life, headroom, top_s, hot_s)
        backend = "python_iec60076_7"

    out: dict[str, Any] = {
        "backend": backend,
        "cooling_mode": cm_key.upper(),
        "insulation_type": "kraft" if ins_code == 0 else "thermally_upgraded",
        "rated_kva": round(float(rated_kva), 2),
        "max_top_oil_limit_c": round(float(max_top_oil_limit_c), 2),
        "max_hotspot_limit_c": round(float(max_hotspot_limit_c), 2),
        "max_current_pu_limit": round(eff_max_cur, 4),
        "peak_top_oil_c": round(float(res[0]), 2),
        "peak_hotspot_c": round(float(res[1]), 2),
        "mean_hotspot_c": round(float(res[2]), 2),
        "peak_load_pu": round(float(res[3]), 4),
        "hours_above_110c": round(float(res[4]), 2),
        "hours_above_limit_c": round(float(res[5]), 2),
        "annual_ageing_days": round(float(res[6]), 3),
        "mean_ageing_rate": round(float(res[7]), 6),
        "estimated_thermal_life_years": round(float(res[8]), 2),
        "overload_headroom_pu": round(float(res[9]), 4),
        "thermal_compliance": (
            float(res[0]) <= float(max_top_oil_limit_c)
            and float(res[1]) <= float(max_hotspot_limit_c)
            and float(res[3]) <= eff_max_cur
            and float(res[6]) <= 365.0
        ),
    }
    if return_series:
        out["top_oil_series_c"] = [round(float(v), 2) for v in res[10]]
        out["hotspot_series_c"] = [round(float(v), 2) for v in res[11]]
    return out
