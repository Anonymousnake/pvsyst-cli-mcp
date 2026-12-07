"""IEC 60076-7:2018 Transformer Top-Oil & Winding Hot-Spot Thermal Ageing Engine.

Analytical sub-stepped exponential differential-equation thermal model supporting ONAN /
ONAN_DIST / ONAF / OFAF / ODAF cooling modes, optional heat-run temperature-rise overrides,
Kraft vs thermally-upgraded insulation ageing, and full IEC 60076-7 Table 3 overload headroom
(hot-spot + top-oil + current limits) powered by the native Rust core.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core

_COOLING_TO_CODE: dict[str, int] = {"onan": 0, "onaf": 1, "ofaf": 2, "odaf": 3, "onan_dist": 4}
_INSULATION_TO_CODE: dict[str, int] = {
    "kraft": 0,
    "non_thermally_upgraded": 0,
    "thermally_upgraded": 1,
    "upgraded": 1,
}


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

    rs = require_rust_core()
    res = rs.simulate_transformer_thermal_ageing_rs(
        load_kva, tamb_c, float(rated_kva), float(dt_hours), cm_code, float(loss_ratio_r),
        ins_code, float(design_life_years), float(max_hotspot_limit_c), float(max_top_oil_limit_c),
        eff_max_cur, r_or_opt, r_hg_opt, k21_opt, int(phases), bool(return_series),
    )
    backend = "rust_iec60076_7"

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
