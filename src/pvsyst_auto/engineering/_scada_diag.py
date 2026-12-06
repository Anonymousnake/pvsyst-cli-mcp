"""IEC 61724-1:2021 Multi-Inverter SCADA QA, Weather-Corrected PR & Fault Diagnostics (v0.39.0).

`rayon`-parallel utility-scale SCADA telemetry auditing engine with fixed reference-temperature
PR correction, clipping-filtered soiling regression, AC-rating-capped peer loss, night-only
unassessed classification, and exact 1:1 pure-Python fallback under ``PVSYST_DISABLE_RUST=1``.
"""
from __future__ import annotations

import math
from typing import Any

from pvsyst_auto._accel import get_rust_core

_FAULT_CODE_TO_STR: tuple[str, ...] = (
    "healthy",
    "telemetry_dropout",
    "outage_or_trip",
    "severe_clipping",
    "string_fault_or_derate",
    "soiling_drift",
    "unassessed",
)


def _median_py(vals: list[float]) -> float:
    n = len(vals)
    if n == 0:
        return 0.0
    s = sorted(vals)
    return s[n // 2] if (n % 2 == 1) else 0.5 * (s[n // 2 - 1] + s[n // 2])


def _diagnose_scada_py(
    poa_wm2: list[float], tamb_c: list[float], inv_power_kw: list[list[float]],
    inv_rated_dc_kw: list[float], inv_rated_ac_kw: list[float], tmod_c: list[float] | None,
    dt_hours: float, gamma_p_per_c: float, poa_min_wm2: float, t_ref_c: float,
    curtailment_limit_kw: float | None = None,
):
    n_h, n_inv = len(poa_wm2), len(inv_power_kw)
    tmod = list(tmod_c) if tmod_c is not None else [tamb_c[h] + poa_wm2[h] / 29.0 for h in range(n_h)]
    poa_day_sum = poa_tmod_sum = 0.0
    daytime_steps = 0
    for h in range(n_h):
        if poa_wm2[h] > 0.0 and poa_wm2[h] >= poa_min_wm2:
            poa_day_sum += poa_wm2[h]
            poa_tmod_sum += poa_wm2[h] * tmod[h]
            daytime_steps += 1
    t_mod_avg = poa_tmod_sum / poa_day_sum if poa_day_sum > 1e-6 else 25.0

    if curtailment_limit_kw is not None:
        site_curtailed = [
            sum(inv_power_kw[m][h] for m in range(n_inv) if not math.isnan(inv_power_kw[m][h]) and inv_power_kw[m][h] > 0.0) >= 0.985 * curtailment_limit_kw
            for h in range(n_h)
        ]
    else:
        site_curtailed = [False] * n_h

    peer_med_spec = [0.0] * n_h
    for h in range(n_h):
        if poa_wm2[h] <= 0.0 or poa_wm2[h] < poa_min_wm2:
            continue
        specs = [
            inv_power_kw[m][h] / inv_rated_dc_kw[m]
            for m in range(n_inv)
            if not math.isnan(inv_power_kw[m][h]) and inv_power_kw[m][h] > 0.005 * inv_rated_ac_kw[m]
        ]
        peer_med_spec[h] = _median_py(specs) if specs else 0.0

    day_idx = [int((h * dt_hours) // 24.0) for h in range(n_h)]
    max_days = (day_idx[-1] + 1) if day_idx else 1

    raw_rows = []
    for m in range(n_inv):
        p_dc, p_ac_r, series = inv_rated_dc_kw[m], inv_rated_ac_kw[m], inv_power_kw[m]
        e_ac = e_ref_raw = e_ref_tcorr = e_ref_stc = poa_avail = poa_valid = 0.0
        valid_day_cnt = 0
        clip_hrs = outage_hrs = missing_hrs = peer_loss = 0.0
        day_e = [0.0] * max_days
        day_ref = [0.0] * max_days
        for h in range(n_h):
            g = poa_wm2[h]
            if g <= 0.0 or g < poa_min_wm2:
                continue
            p_raw = series[h]
            if math.isnan(p_raw):
                missing_hrs += dt_hours
                continue
            valid_day_cnt += 1
            poa_valid += g
            p_pos = max(0.0, p_raw)
            e_step = p_pos * dt_hours
            tf_ref = max(0.2, 1.0 + gamma_p_per_c * (tmod[h] - t_ref_c))
            tf_stc = max(0.2, 1.0 + gamma_p_per_c * (tmod[h] - 25.0))
            ref_step = p_dc * (g / 1000.0) * dt_hours
            e_ac += e_step
            e_ref_raw += ref_step
            e_ref_tcorr += ref_step * tf_ref
            e_ref_stc += ref_step * tf_stc
            is_clipped = p_pos >= 0.985 * p_ac_r
            if p_pos > 0.005 * p_ac_r:
                poa_avail += g
            else:
                outage_hrs += dt_hours
            if is_clipped:
                clip_hrs += dt_hours
            peer_exp = min(p_ac_r, peer_med_spec[h] * p_dc)
            if peer_exp > p_pos:
                peer_loss += (peer_exp - p_pos) * dt_hours
            if g >= 400.0 and p_pos > 0.005 * p_ac_r and not is_clipped and not site_curtailed[h]:
                d = day_idx[h]
                day_e[d] += e_step
                day_ref[d] += ref_step * tf_ref

        n_d = sx = sy = sxx = sxy = 0.0
        for d in range(max_days):
            if day_ref[d] > 1e-3:
                x = float(d)
                y = 100.0 * (day_e[d] / day_ref[d])
                n_d += 1.0
                sx += x; sy += y; sxx += x * x; sxy += x * y
        denom = n_d * sxx - sx * sx
        soil = ((n_d * sxy - sx * sy) / denom) if (n_d >= 7.0 and abs(denom) > 1e-9) else 0.0

        raw_pr = 100.0 * e_ac / e_ref_raw if e_ref_raw > 1e-6 else 0.0
        tcorr_pr = 100.0 * e_ac / e_ref_tcorr if e_ref_tcorr > 1e-6 else 0.0
        avail = 100.0 * poa_avail / poa_valid if poa_valid > 1e-6 else 0.0
        comp = 100.0 * valid_day_cnt / daytime_steps if daytime_steps > 0 else 100.0
        raw_rows.append((m, e_ac, e_ac / p_dc, raw_pr, tcorr_pr, avail, comp, clip_hrs, outage_hrs, missing_hrs, peer_loss, soil, e_ref_raw, e_ref_tcorr, e_ref_stc))

    pr_vals = [r[4] for r in raw_rows if r[6] >= 50.0]
    fleet_med_pr = _median_py(pr_vals) if pr_vals else 0.0
    mad = _median_py([abs(v - fleet_med_pr) for v in pr_vals]) if pr_vals else 0.0
    robust_sigma = max(1.5, 1.4826 * mad)
    daytime_hrs = daytime_steps * dt_hours

    site_e = site_rr = site_rt = site_rs = sum_aw = sum_cw = sum_dc = total_loss = 0.0
    inv_rows = []
    for m, e_ac, sy_v, raw_pr, tcorr_pr, avail, comp, clip_h, out_h, miss_h, loss_kwh, soil, rr, rt, rs_v in raw_rows:
        dc_w = inv_rated_dc_kw[m]
        site_e += e_ac; site_rr += rr; site_rt += rt; site_rs += rs_v
        sum_aw += avail * dc_w; sum_cw += comp * dc_w; sum_dc += dc_w; total_loss += loss_kwh
        z = (tcorr_pr - fleet_med_pr) / robust_sigma
        if daytime_steps == 0:
            fc = 6
        elif comp < 85.0:
            fc = 1
        elif avail < 92.0:
            fc = 2
        elif daytime_hrs > 1e-6 and (clip_h / daytime_hrs) > 0.25 and tcorr_pr < fleet_med_pr - 3.0:
            fc = 3
        elif soil < -0.05 and tcorr_pr > fleet_med_pr - 15.0:
            fc = 5
        elif z < -2.5 or tcorr_pr < fleet_med_pr - 6.0:
            fc = 4
        else:
            fc = 0
        inv_rows.append((m, fc, [e_ac, sy_v, raw_pr, tcorr_pr, avail, comp, clip_h, out_h, miss_h, loss_kwh, soil, z]))

    return (
        site_e / 1000.0,
        100.0 * site_e / site_rr if site_rr > 1e-6 else 0.0,
        100.0 * site_e / site_rt if site_rt > 1e-6 else 0.0,
        100.0 * site_e / site_rs if site_rs > 1e-6 else 0.0,
        sum_aw / sum_dc if sum_dc > 1e-6 else 0.0,
        sum_cw / sum_dc if sum_dc > 1e-6 else 0.0,
        t_mod_avg,
        total_loss / 1000.0,
        inv_rows,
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

    rs = get_rust_core()
    if rs is not None and hasattr(rs, "diagnose_scada_iec61724_rs"):
        res = rs.diagnose_scada_iec61724_rs(
            poa_wm2, tamb_c, inv_power_kw, inv_rated_dc_kw, inv_rated_ac_kw,
            tmod_c, float(dt_hours), float(gamma_p_per_c), float(poa_min_wm2), tref_opt, curt_opt,
        )
        backend = "rust_scada_iec61724"
    else:
        poa_f = [float(x) for x in poa_wm2]
        tamb_f = [float(x) for x in tamb_c]
        for h in range(n_h):
            if not (math.isfinite(poa_f[h]) and poa_f[h] >= 0.0 and math.isfinite(tamb_f[h])):
                raise ValueError(f"Invalid poa_wm2 or tamb_c at step {h}")
        tmod_f: list[float] | None = None
        if tmod_c is not None:
            if len(tmod_c) != n_h:
                raise ValueError("tmod_c length must match poa_wm2")
            tmod_f = [float(x) for x in tmod_c]
            for h, v in enumerate(tmod_f):
                if not math.isfinite(v):
                    raise ValueError(f"Non-finite tmod_c at step {h}")
        dc_f = [float(x) for x in inv_rated_dc_kw]
        ac_f = [float(x) for x in inv_rated_ac_kw]
        pwr_f: list[list[float]] = []
        for m in range(n_inv):
            if not (math.isfinite(dc_f[m]) and dc_f[m] > 0.0 and math.isfinite(ac_f[m]) and ac_f[m] > 0.0):
                raise ValueError(f"Invalid inverter rating at index {m}")
            row = inv_power_kw[m]
            if len(row) != n_h:
                raise ValueError(f"Inverter {m} power series length mismatch")
            row_f = [float(v) for v in row]
            for h, v in enumerate(row_f):
                if math.isinf(v):
                    raise ValueError(f"Infinite power at inverter {m} step {h}")
            pwr_f.append(row_f)
        res = _diagnose_scada_py(
            poa_f, tamb_f, pwr_f, dc_f, ac_f, tmod_f, float(dt_hours), float(gamma_p_per_c), float(poa_min_wm2), tref_val, curt_opt,
        )
        backend = "python_scada_iec61724"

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
