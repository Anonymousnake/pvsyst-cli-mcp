"""IEC 61724-1:2021 Multi-Inverter SCADA QA, Weather-Corrected PR & Fault Diagnostics.

`rayon`-parallel utility-scale SCADA telemetry auditing engine with fixed reference-temperature
PR correction, clipping-filtered soiling regression, AC-rating-capped peer loss, and night-only
unassessed classification powered by the native Rust core.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import require_rust_core

_FAULT_CODE_TO_STR: tuple[str, ...] = (
    "healthy",
    "telemetry_dropout",
    "outage_or_trip",
    "severe_clipping",
    "string_fault_or_derate",
    "soiling_drift",
    "unassessed",
)


def diagnose_scada_iec61724(
    *,
    poa_wm2: list[float],
    tamb_c: list[float],
    inv_power_kw: list[list[float]],
    inv_rated_dc_kw: list[float],
    inv_rated_ac_kw: list[float],
    inv_names: list[str] | None = None,
    tmod_c: list[float] | None = None,
    dt_hours: float = 1.0,
    gamma_p_per_c: float = -0.0035,
    poa_min_wm2: float = 50.0,
    t_ref_c: float | None = None,
    curtailment_limit_kw: float | None = None,
) -> dict[str, Any]:
    """Run IEC 61724-1:2021 multi-inverter SCADA QA, PR, soiling drift & fault diagnosis."""
    n_h = len(poa_wm2)
    n_inv = len(inv_power_kw)
    if n_h == 0 or len(tamb_c) != n_h:
        raise ValueError("poa_wm2 and tamb_c must have matching non-zero length")
    if n_inv == 0 or len(inv_rated_dc_kw) != n_inv or len(inv_rated_ac_kw) != n_inv:
        raise ValueError("Inverter arrays must have matching non-zero count")
    if isinstance(dt_hours, bool) or not (math.isfinite(float(dt_hours)) and 0.0 < float(dt_hours) <= 24.0):
        raise ValueError("dt_hours must be in (0, 24]")
    if isinstance(gamma_p_per_c, bool) or not (math.isfinite(float(gamma_p_per_c)) and -0.01 <= float(gamma_p_per_c) <= 0.0):
        raise ValueError("gamma_p_per_c must be in [-0.01, 0.0]")
    if isinstance(poa_min_wm2, bool) or not (math.isfinite(float(poa_min_wm2)) and float(poa_min_wm2) >= 0.0):
        raise ValueError("poa_min_wm2 must be >= 0")
    tref_opt = float(t_ref_c) if t_ref_c is not None else None
    tref_val = tref_opt if tref_opt is not None else 25.0
    if not (math.isfinite(tref_val) and -40.0 <= tref_val <= 85.0):
        raise ValueError("t_ref_c must be finite in [-40, 85]")
    curt_opt = float(curtailment_limit_kw) if curtailment_limit_kw is not None else None
    if curt_opt is not None and (isinstance(curtailment_limit_kw, bool) or not (math.isfinite(curt_opt) and curt_opt > 0.0)):
        raise ValueError("curtailment_limit_kw must be finite and > 0")

    names = [str(inv_names[m]) for m in range(n_inv)] if (inv_names is not None and len(inv_names) == n_inv) else [f"INV-{m + 1:03d}" for m in range(n_inv)]

    rs = require_rust_core()
    res = rs.diagnose_scada_iec61724_rs(
        poa_wm2, tamb_c, inv_power_kw, inv_rated_dc_kw, inv_rated_ac_kw,
        tmod_c, float(dt_hours), float(gamma_p_per_c), float(poa_min_wm2), tref_opt, curt_opt,
    )
    backend = "rust_scada_iec61724"

    invs = []
    fault_counts: dict[str, int] = {}
    for m_raw, fc_raw, vals in res[8]:
        m = int(m_raw)
        fault = _FAULT_CODE_TO_STR[int(fc_raw)]
        fault_counts[fault] = fault_counts.get(fault, 0) + 1
        invs.append({
            "inverter_index": m,
            "inverter_id": names[m],
            "yield_kwh": round(float(vals[0]), 2),
            "specific_yield_kwh_kwp": round(float(vals[1]), 2),
            "raw_pr_pct": round(float(vals[2]), 2),
            "temp_corrected_pr_pct": round(float(vals[3]), 2),
            "availability_pct": round(float(vals[4]), 2),
            "data_completeness_pct": round(float(vals[5]), 2),
            "clipping_hours": round(float(vals[6]), 2),
            "outage_hours": round(float(vals[7]), 2),
            "missing_hours": round(float(vals[8]), 2),
            "peer_energy_loss_kwh": round(float(vals[9]), 2),
            "soiling_rate_pct_per_day": round(float(vals[10]), 4),
            "peer_z_score": round(float(vals[11]), 3),
            "fault_status": fault,
        })

    return {
        "backend": backend,
        "inverter_count": n_inv,
        "site_yield_mwh": round(float(res[0]), 3),
        "site_raw_pr_pct": round(float(res[1]), 2),
        "site_temp_corrected_pr_pct": round(float(res[2]), 2),
        "site_stc_pr_pct": round(float(res[3]), 2),
        "site_availability_pct": round(float(res[4]), 2),
        "site_data_completeness_pct": round(float(res[5]), 2),
        "irradiance_weighted_tmod_c": round(float(res[6]), 2),
        "reference_temp_c": round(tref_val, 2),
        "total_peer_energy_loss_mwh": round(float(res[7]), 3),
        "fault_summary": fault_counts,
        "inverters": invs,
    }
