"""Deterministic physics loss-chain and time-series anomaly diagnostics for PVsyst SFI CSV results.

Pure Python standard library implementation (no external ML dependencies). Operates in a single
streaming pass over any hourly or sub-hourly SFI CSV, respecting explicit units and actual
step_minutes, and optionally attributes root causes back to saved .VC0 parameters.
"""
from __future__ import annotations

import math
from pathlib import Path
import re

from pvsyst_auto.pvobject import root_block
from pvsyst_auto.engineering._generation_boundaries import GenerationBoundaries, inverter_label, report_zero_output
from pvsyst_auto.results import ENERGY_TO_KWH, IRRAD_UNIT_KIND, POWER_TO_KW, RegularResultCsv

from pvsyst_auto.engineering._diagnostics_checks import (
    SEVERITY_ORDER, DEFAULT_THRESHOLDS, _APPARENT_POWER_SCALE, _APPARENT_ENERGY_SCALE, _PR_SCALE, _HEX_FLAG,
    _LOAD_FLAG_BIT, _GRID_LIMIT_ENABLED_BIT, _GRID_LIMIT_APPARENT_BIT, _LOCAL_USE_COLUMNS,
    _GENERATION_COLUMNS, _INV_LIMIT_RULES, _validate_thresholds, _to_kwh, _scale_to_kw, _to_kw, _to_kva,
    _to_kwh_m2, _to_w_m2, _variant_context, _parse_monthly_tan_phi, _pf_from_dict,
    _extract_grid_limit_context, _finite_float,
)


def diagnose_simulation_csv(
    csv_path: str | Path,
    *,
    store=None,
    project: str | None = None,
    variant: str | None = None,
    thresholds: dict[str, float] | None = None,
) -> dict:
    """Run deterministic physics and time-series anomaly diagnostics on a PVsyst SFI CSV."""
    path = Path(csv_path)
    cfg = _validate_thresholds(thresholds)
    vc_info, load_ctx = _variant_context(store, project, variant)
    reader = RegularResultCsv(path, empty_message="Result CSV contains no simulation rows")
    units = reader.units
    has_grid_storage = bool(vc_info and vc_info.get("grid_storage") is not None)
    system_type = ((vc_info or {}).get("system_parameters") or {}).get("SystemType")
    has_local_use = bool(
        has_grid_storage or system_type == "Battery"
        or (load_ctx and (load_ctx.get("has_pvload") or load_ctx.get("load_flag_enabled")))
    )

    sums: dict[str, float] = {}
    counts: dict[str, int] = {}
    weighted_pr_num = weighted_pr_den = 0.0
    peak_egrid_raw: float | None = None
    peak_egrid_raw_by_month: dict[int, float] = {}
    peak_eap_raw: float | None = None
    egrid_exceeds_earray_count = 0
    egrid_exceeds_stamps: list[str] = []
    night_export_kwh_raw = 0.0
    night_export_count = 0
    night_export_stamps: list[str] = []
    boundaries = GenerationBoundaries()
    zero_out_count = 0
    zero_out_stamps: list[str] = []
    soc_low_count = soc_high_count = soc_total = 0
    irrad_hour_num = irrad_hour_den = power_hour_num = power_hour_den = 0.0
    from pvsyst_auto.engineering._storage_pr import BATTERY_CSV_COLUMNS, emit_storage_pr_finding, evaluate_storage_pr_context, storage_discharge_skip_reason
    headers, idx, rows, step_hours, has_storage_ctx, ebat_unit_ok, missing_ebat_rows, ebat_ov_raw, ebat_ov_cnt, ebat_neg_rows = [], {}, 0, 1.0, has_grid_storage, False, 0, 0.0, 0, 0

    try:
        for stamp, row, dt_hours in reader.iter_rows(validate_all_rows=True):
            if rows == 0:
                headers, idx, step_hours = reader.headers, reader.idx, dt_hours
                sums, counts = {name: 0.0 for name in idx}, {name: 0 for name in idx}
                pr_scale = _PR_SCALE.get(units.get("PR", ""))
                soc_col = "SOC_End" if "SOC_End" in idx else ("SOC" if "SOC" in idx else None)
                generation_indices = [idx[col] for col in _GENERATION_COLUMNS if col in idx]
                use_grid_fallback = not has_local_use and not any(col in idx for col in _LOCAL_USE_COLUMNS)
                has_storage_ctx = has_grid_storage or (vc_info is None and any(c in idx for c in BATTERY_CSV_COLUMNS))
                ebat_unit_ok = "EBatDis" in idx and _to_kwh(1.0, units.get("EBatDis", ""), step_hours) is not None
            rows += 1
            bat_dis = None
            for name, col_i in idx.items():
                # RegularResultCsv returns numeric cells, including NaN for blanks.
                value = row[col_i]
                val = value if math.isfinite(value) else None
                if name == "EBatDis":
                    if val is not None and val < 0:
                        ebat_neg_rows += 1
                        continue
                    bat_dis = val if ebat_unit_ok else None
                if val is not None:
                    sums[name] += val
                    counts[name] += 1

            gi_val = _finite_float(row[idx["GlobInc"]]) if "GlobInc" in idx else None
            gi_w_m2 = _to_w_m2(gi_val, units.get("GlobInc", ""), step_hours) if gi_val is not None else None
            eg_val = _finite_float(row[idx["E_Grid"]]) if "E_Grid" in idx else None
            ea_val = _finite_float(row[idx["EArray"]]) if "EArray" in idx else None
            eap_val = _finite_float(row[idx["EApGrid"]]) if "EApGrid" in idx else None
            if eg_val is not None:
                if peak_egrid_raw is None or eg_val > peak_egrid_raw:
                    peak_egrid_raw = eg_val
                if stamp.month not in peak_egrid_raw_by_month or eg_val > peak_egrid_raw_by_month[stamp.month]:
                    peak_egrid_raw_by_month[stamp.month] = eg_val
            if eap_val is not None and (peak_eap_raw is None or eap_val > peak_eap_raw):
                peak_eap_raw = eap_val
            pr_val = _finite_float(row[idx["PR"]]) if "PR" in idx else None
            hour_of_day = stamp.hour + stamp.minute / 60.0

            if gi_w_m2 is not None and gi_w_m2 > 0:
                if pr_val is not None and pr_scale is not None:
                    weighted_pr_num += gi_w_m2 * pr_val * pr_scale
                    weighted_pr_den += gi_w_m2
                irrad_hour_num += gi_w_m2 * hour_of_day
                irrad_hour_den += gi_w_m2

            phase_p = ea_val if ea_val is not None else eg_val
            if phase_p is not None and phase_p > 0:
                power_hour_num += phase_p * hour_of_day
                power_hour_den += phase_p

            if has_storage_ctx and bat_dis is None:
                missing_ebat_rows += 1
            elif bat_dis is not None and (ea_val is not None or eg_val is not None):
                ebat_ov_raw += bat_dis; ebat_ov_cnt += 1
            skip_no_discharge = (bat_dis is not None and bat_dis > 1e-6) or (has_storage_ctx and bat_dis is None)
            if eg_val is not None and ea_val is not None and not skip_no_discharge:
                if units.get("E_Grid", "") == units.get("EArray", "") and eg_val > ea_val + 1e-3 and eg_val > 0.01:
                    egrid_exceeds_earray_count += 1
                    if len(egrid_exceeds_stamps) < 5:
                        egrid_exceeds_stamps.append(str(stamp))

            if gi_w_m2 is not None and gi_w_m2 <= 0.1 and eg_val is not None and eg_val > 1e-4 and not skip_no_discharge:
                night_export_kwh_raw += eg_val
                night_export_count += 1
                if len(night_export_stamps) < 5:
                    night_export_stamps.append(str(stamp))

            if gi_w_m2 is not None and gi_w_m2 >= cfg["zero_output_irrad_min_w_m2"]:
                boundaries.observe(stamp,row,idx)
                for index in generation_indices:
                    if math.isfinite(row[index]):
                        out_val = row[index]
                        break
                else:
                    out_val = eg_val if use_grid_fallback else None
                if out_val is not None and out_val <= 1e-6:
                    zero_out_count += 1
                    if len(zero_out_stamps) < 5:
                        zero_out_stamps.append(str(stamp))

            if soc_col is not None:
                soc_val = _finite_float(row[idx[soc_col]])
                if soc_val is not None:
                    soc_norm = soc_val * (0.01 if units.get(soc_col) == "%" else 1.0)
                    soc_total += 1
                    if soc_norm <= 0.05:
                        soc_low_count += 1
                    elif soc_norm >= 0.95:
                        soc_high_count += 1
    except ValueError as exc:
        if str(exc) != reader._irregular_message:
            raise
        return {
            "status": "blocked",
            "issues": ["Result CSV timestamps do not have a regular cadence (missing, duplicate, or out-of-order rows); cannot establish interval duration for diagnostics"],
            "max_severity": "none", "finding_count": 0,
            "counts_by_severity": {"critical": 0, "high": 0, "medium": 0, "info": 0},
            "needs_review": False, "rows": reader.rows_count, "step_minutes": None, "is_bifacial": False,
            "weighted_pr": None, "analyzed_columns": list(reader.headers[1:]),
            "variant_attribution_used": vc_info is not None, "grid_limit_context": None,
            "coverage": [], "evaluated_rule_count": 0, "skipped_rule_count": 0, "findings": [],
        }

    eff_step_min = reader.step_minutes if reader.step_minutes is not None else 60.0
    vc_bifacial = bool(vc_info and any((o.get("bifacial") or {}).get("enabled") for o in (vc_info.get("orientations") or [])))
    is_bifacial = vc_bifacial or ("GlobBak" in idx and sums.get("GlobBak", 0.0) > 0)
    sub0 = (vc_info.get("subarrays") or [{}])[0].get("values", {}) if vc_info else {}
    orient0 = (vc_info.get("orientations") or [{}])[0].get("values", {}) if vc_info else {}
    has_planned_unavail = bool(vc_info and (
        (vc_info.get("system_unavailability") or {}).get("configured")
        or (vc_info.get("detailed_losses") or {}).get("system_unavailability", {}).get("enabled")
    ))
    peak_egrid_kw = _to_kw(peak_egrid_raw, units.get("E_Grid", ""), step_hours) if peak_egrid_raw is not None and "E_Grid" in idx else None
    peak_egrid_kw_by_month = {}
    if "E_Grid" in idx:
        eg_unit = units.get("E_Grid", "")
        for m, raw_peak in peak_egrid_raw_by_month.items():
            if (conv := _to_kw(raw_peak, eg_unit, step_hours)) is not None:
                peak_egrid_kw_by_month[m] = conv
    peak_eap_kva = _to_kva(peak_eap_raw, units.get("EApGrid", ""), step_hours) if peak_eap_raw is not None and "EApGrid" in idx else None
    grid_limit_context = _extract_grid_limit_context(
        vc_info, peak_egrid_kw=peak_egrid_kw, peak_eap_kva=peak_eap_kva, peak_egrid_kw_by_month=peak_egrid_kw_by_month or None,
    )

    findings: list[dict] = []
    coverage: list[dict] = []

    def record_coverage(code: str, evaluated: bool, columns: list[str], reason: str | None = None) -> None:
        coverage.append({"code": code, "evaluated": evaluated, "reason": None if evaluated else reason, "columns": list(columns)})

    def add(
        code: str, severity: str, category: str, metric: str, observed: float, threshold: float, unit: str,
        message: str, root_cause_hint: str, actions: list[str],
        *, affected_samples: int = 0, sample_timestamps: list[str] | None = None,
    ) -> None:
        findings.append({
            "code": code, "severity": severity, "category": category, "metric": metric,
            "observed": round(float(observed), 4), "threshold": round(float(threshold), 4), "unit": unit,
            "affected_samples": affected_samples, "sample_timestamps": list(sample_timestamps or []),
            "message": message, "root_cause_hint": root_cause_hint, "recommended_actions": actions,
        })

    earray_kwh = _to_kwh(sums["EArray"], units.get("EArray", ""), step_hours) if "EArray" in idx else None
    egrid_kwh = _to_kwh(sums["E_Grid"], units.get("E_Grid", ""), step_hours) if "E_Grid" in idx else None
    esolar_kwh = _to_kwh(sums["E_Solar"], units.get("E_Solar", ""), step_hours) if "E_Solar" in idx else None
    globinc_kwh_m2 = _to_kwh_m2(sums["GlobInc"], units.get("GlobInc", ""), step_hours) if "GlobInc" in idx else None
    base_kwh = earray_kwh if (earray_kwh is not None and earray_kwh > 0) else egrid_kwh
    base_denom_col = "EArray" if (earray_kwh is not None and earray_kwh > 0) else "E_Grid"
    delivered_kwh = (
        (max(0.0, egrid_kwh) if egrid_kwh is not None else 0.0)
        + (max(0.0, esolar_kwh) if esolar_kwh is not None else 0.0)
    ) if (egrid_kwh is not None or esolar_kwh is not None) else None

    def _base_denom_skip() -> tuple[str, list[str]]:
        bad = [c for c in ("EArray", "E_Grid") if c in idx and _to_kwh(sums[c], units.get(c, ""), step_hours) is None]
        return ("unrecognized_unit", bad) if (bad and base_kwh is None) else ("no_denominator", ["EArray", "E_Grid"])

    # --- 1. PR & Energy Integrity ---
    sys_flags_raw = ((vc_info or {}).get("system_parameters") or {}).get("Flags") or ""
    sys_zero_export = bool(re.fullmatch(r"\$[0-9A-Fa-f]{1,8}", sys_flags_raw) and (int(sys_flags_raw[1:], 16) & 0x08000000))
    gs_info = (vc_info or {}).get("grid_storage") if isinstance((vc_info or {}).get("grid_storage"), dict) else {}
    is_zero_export = bool(sys_zero_export or gs_info.get("allow_grid_export") is False)
    curt_candidates = [
        (c, val) for c in ("EGrdLim", "EUnused")
        if c in idx and (val := _to_kwh(sums[c], units.get(c, ""), step_hours)) is not None
    ]
    pre_curt_col, pre_curt_kwh = max(curt_candidates, key=lambda pair: abs(pair[1])) if curt_candidates else (None, None)
    curt_abs_kwh = abs(pre_curt_kwh) if (pre_curt_kwh is not None and abs(pre_curt_kwh) > 0.0) else 0.0
    curt_share_pct = (
        (curt_abs_kwh / (delivered_kwh + curt_abs_kwh)) * 100.0
        if (delivered_kwh is not None and delivered_kwh > 0.0 and curt_abs_kwh > 0.0)
        else None
    )
    high_curtailment = curt_share_pct is not None and curt_share_pct > 10.0
    effective_pr_uncurtailed: float | None = None

    storage_pr_ctx = evaluate_storage_pr_context(
        has_grid_storage=has_grid_storage, vc_lines=(load_ctx or {}).get("vc_lines"), store=store,
        egrid_kwh=egrid_kwh, earray_kwh=earray_kwh, globinc_kwh_m2=globinc_kwh_m2,
        ebat_ch_kwh=_to_kwh(sums["EBatCh"], units.get("EBatCh", ""), step_hours) if "EBatCh" in idx else None,
        ebat_dis_kwh=_to_kwh(sums["EBatDis"], units["EBatDis"], step_hours) if ebat_unit_ok else None,
        variant_attribution_used=(vc_info is not None), ebat_dis_count=counts.get("EBatDis", 0),
        ref_energy_count=max(counts.get("EArray", 0), counts.get("E_Grid", 0)),
        csv_overlap_dis_kwh=_to_kwh(ebat_ov_raw, units["EBatDis"], step_hours) if ebat_unit_ok else None,
        csv_overlap_count=ebat_ov_cnt, csv_negative_dis_rows=ebat_neg_rows,
    )
    weighted_pr = (weighted_pr_num / weighted_pr_den) if weighted_pr_den > 0 else None
    if weighted_pr is not None:
        record_coverage("PR_TOO_LOW", True, ["PR", "GlobInc"])
        record_coverage("PR_TOO_HIGH", True, ["PR", "GlobInc"])
        pr_min = cfg["bifacial_pr_min"] if is_bifacial else cfg["pr_min"]
        pr_max = cfg["bifacial_pr_max"] if is_bifacial else cfg["pr_max"]
        if weighted_pr < pr_min:
            ctx = f" (first subarray NModSerie={sub0.get('NModSerie')}, NStringCh={sub0.get('NStringCh')})" if sub0 else ""
            if storage_pr_ctx is not None:
                emit_storage_pr_finding(add, storage_pr_ctx, weighted_pr=weighted_pr, pr_min=pr_min, ctx=ctx, curt_share_pct=curt_share_pct, pre_curt_col=pre_curt_col)
            elif high_curtailment and delivered_kwh is not None and delivered_kwh > 0.0 and curt_abs_kwh > 0.0:
                effective_pr_uncurtailed = weighted_pr * (delivered_kwh + curt_abs_kwh) / delivered_kwh
                ze_prefix = "zero-export mode (allow_grid_export=false) and " if is_zero_export else ""
                if effective_pr_uncurtailed >= pr_min:
                    add("PR_TOO_LOW", "info", "shading_soiling_curtailment", "PR", weighted_pr, pr_min, "ratio",
                        f"Apparent PR ({weighted_pr:.4f}) is reduced by {ze_prefix}{curt_share_pct:.1f}% curtailment ({pre_curt_col}); "
                        f"effective uncurtailed PR is ~{effective_pr_uncurtailed:.4f} (normal >= {pr_min:.2f}){ctx}.",
                        "Expected apparent PR reduction under zero-export or high grid/battery curtailment, not a string-sizing or shading fault.",
                        ["Review GRID_CURTAILMENT_HIGH and evaluate larger storage capacity, load shifting, or partial grid export."])
                else:
                    add("PR_TOO_LOW", "critical" if effective_pr_uncurtailed < 0.50 else "high", "pr_integrity", "PR", weighted_pr, pr_min, "ratio",
                        f"Apparent PR ({weighted_pr:.4f}) is reduced by {ze_prefix}{curt_share_pct:.1f}% curtailment ({pre_curt_col}), "
                        f"and effective uncurtailed PR (~{effective_pr_uncurtailed:.4f}) remains below {pr_min:.2f}{ctx}.",
                        "Combined grid/zero-export curtailment plus underlying inverter, shading, or sizing losses.",
                        ["Review GRID_CURTAILMENT_HIGH first, then inspect IL_Vmax, IL_Pmax, and GlobShd/ShdElec."])
            else:
                ze_note = " (zero-export mode is active, but no significant curtailment was measured in EUnused/EGrdLim)" if is_zero_export else ""
                add("PR_TOO_LOW", "critical" if weighted_pr < 0.50 else "high", "pr_integrity", "PR", weighted_pr, pr_min, "ratio",
                    f"Irradiance-weighted PR ({weighted_pr:.4f}) is below expected minimum ({pr_min:.2f}){ze_note}{ctx}.",
                    "Severe inverter clipping/overvoltage, heavy shading, curtailment, or mis-sized strings/MPPT.",
                    ["Inspect IL_Vmax, IL_Pmax, GlobShd/ShdElec, and EUnused/EGrdLim columns.",
                     "Check string length (NModSerie), DC/AC ratio, and shading geometry in .VC0."])
        elif weighted_pr > pr_max:
            add("PR_TOO_HIGH", "high", "pr_integrity", "PR", weighted_pr, pr_max, "ratio",
                f"Irradiance-weighted PR ({weighted_pr:.4f}) exceeds physical upper bound ({pr_max:.2f}).",
                "Check module nameplate PNom, bifacial setting, or unexpected storage discharge/weather mismatch.",
                ["Verify PAN PNom and array module count match nominal DC power.",
                 "Confirm whether bifaciality or temperature-corrected PR (PRCorrTemp) is enabled."])
    elif storage_pr_ctx is not None and storage_pr_ctx.get("array_dc_pr") is not None:
        pr_min = cfg["bifacial_pr_min"] if is_bifacial else cfg["pr_min"]
        record_coverage("PR_TOO_LOW", True, ["EArray", "GlobInc"]); record_coverage("PR_TOO_HIGH", False, ["PR"], reason="missing_column")
        if storage_pr_ctx["array_dc_pr"] < pr_min:
            emit_storage_pr_finding(add, storage_pr_ctx, weighted_pr=None, pr_min=pr_min, ctx=(f" (first subarray NModSerie={sub0.get('NModSerie')}, NStringCh={sub0.get('NStringCh')})" if sub0 else ""), curt_share_pct=curt_share_pct, pre_curt_col=pre_curt_col)
    else:
        missing_pr = [c for c in ("PR", "GlobInc") if c not in idx]
        pr_ok = _PR_SCALE.get(units.get("PR", "")) is not None
        gi_ok = _to_w_m2(1.0, units.get("GlobInc", ""), step_hours) is not None
        if missing_pr:
            pr_reason, pr_cols = "missing_column", missing_pr
        elif not pr_ok or not gi_ok:
            pr_reason = "unrecognized_unit"
            pr_cols = [c for c, ok in (("PR", pr_ok), ("GlobInc", gi_ok)) if not ok]
        else:
            pr_reason, pr_cols = "no_denominator", ["PR", "GlobInc"]
        record_coverage("PR_TOO_LOW", False, pr_cols, reason=pr_reason)
        record_coverage("PR_TOO_HIGH", False, pr_cols, reason=pr_reason)

    storage_ebat_skip = storage_discharge_skip_reason(has_storage_ctx, idx, counts, ebat_unit_ok, missing_ebat_rows)
    if "E_Grid" in idx and "EArray" in idx:
        eg_u, ea_u = units.get("E_Grid", ""), units.get("EArray", "")
        if _to_kwh(1.0, eg_u, step_hours) is None or _to_kwh(1.0, ea_u, step_hours) is None or eg_u != ea_u:
            record_coverage("E_GRID_EXCEEDS_EARRAY", False, ["E_Grid", "EArray"], reason="unrecognized_unit")
        elif storage_ebat_skip:
            record_coverage("E_GRID_EXCEEDS_EARRAY", False, ["EBatDis"], reason=storage_ebat_skip)
        else:
            record_coverage("E_GRID_EXCEEDS_EARRAY", True, ["E_Grid", "EArray"])
    else:
        record_coverage("E_GRID_EXCEEDS_EARRAY", False, [c for c in ("E_Grid", "EArray") if c not in idx], reason="missing_column")
    if egrid_exceeds_earray_count > 0:
        add("E_GRID_EXCEEDS_EARRAY", "high", "pr_integrity", "E_Grid - EArray", float(egrid_exceeds_earray_count), 0.0, "samples",
            f"E_Grid exceeded EArray on {egrid_exceeds_earray_count} samples without battery discharge.",
            "Possible unit mismatch or non-PV AC generation source active in the system.",
            ["Verify SFI column units and inspect pvSystem for backup generator or storage."],
            affected_samples=egrid_exceeds_earray_count, sample_timestamps=egrid_exceeds_stamps)

    if "GlobInc" in idx and "E_Grid" in idx:
        gi_unit_ok = _to_w_m2(1.0, units.get("GlobInc", ""), step_hours) is not None
        eg_unit_ok = _to_kwh(1.0, units.get("E_Grid", ""), step_hours) is not None
        if not gi_unit_ok or not eg_unit_ok:
            record_coverage("NIGHTTIME_EXPORT", False, [c for c, ok in (("GlobInc", gi_unit_ok), ("E_Grid", eg_unit_ok)) if not ok], reason="unrecognized_unit")
        elif storage_ebat_skip:
            record_coverage("NIGHTTIME_EXPORT", False, ["EBatDis"], reason=storage_ebat_skip)
        else:
            record_coverage("NIGHTTIME_EXPORT", True, ["GlobInc", "E_Grid"])
    else:
        record_coverage("NIGHTTIME_EXPORT", False, [c for c in ("GlobInc", "E_Grid") if c not in idx], reason="missing_column")
    if night_export_count > 0 and "E_Grid" in idx:
        night_kwh = _to_kwh(night_export_kwh_raw, units.get("E_Grid", ""), step_hours) or 0.0
        if night_kwh > cfg["night_export_max_kwh"]:
            add("NIGHTTIME_EXPORT", "high", "pr_integrity", "E_Grid(night)", night_kwh, cfg["night_export_max_kwh"], "kWh",
                f"Positive grid export ({night_kwh:.2f} kWh across {night_export_count} samples) occurred at zero irradiance.",
                "Weather file timezone/timestamp misalignment or unlogged battery/generator discharge.",
                ["Verify MET timezone/LegalTime alignment and re-acquire weather via pvsyst_acquire_weather(prepare=True) if shifted."],
                affected_samples=night_export_count, sample_timestamps=night_export_stamps)

    # --- 2. Inverter Limit Losses ---
    if "IL_Vmax" in idx:
        il_vmax_kwh = _to_kwh(sums["IL_Vmax"], units.get("IL_Vmax", ""), step_hours)
        if il_vmax_kwh is None:
            record_coverage("INVERTER_OVERVOLTAGE", False, ["IL_Vmax"], reason="unrecognized_unit")
        else:
            record_coverage("INVERTER_OVERVOLTAGE", True, ["IL_Vmax"])
            if il_vmax_kwh > cfg["overvoltage_loss_max_kwh"]:
                n_ser = sub0.get("NModSerie")
                hint = (f"String voltage exceeded inverter VMPPMax/VAbsMax (current NModSerie={n_ser})."
                        if n_ser else "String open-circuit or MPP voltage exceeded inverter upper voltage limit.")
                add("INVERTER_OVERVOLTAGE", "critical" if (base_kwh and il_vmax_kwh / base_kwh > 0.01) else "high",
                    "inverter_limits", "IL_Vmax", il_vmax_kwh, cfg["overvoltage_loss_max_kwh"], "kWh",
                    f"Inverter over-voltage loss IL_Vmax = {il_vmax_kwh:.2f} kWh detected.", hint,
                    ["Reduce NModSerie via pvsyst_update_variant_parameters (or re-run pvsyst_suggest_sizing with colder min_ambient_c)."])
    else:
        record_coverage("INVERTER_OVERVOLTAGE", False, ["IL_Vmax"], reason="missing_column")

    for col, code, thresh_key, sev, desc, action in _INV_LIMIT_RULES:
        if col not in idx:
            record_coverage(code, False, [col], reason="missing_column")
            continue
        loss_kwh = _to_kwh(sums[col], units.get(col, ""), step_hours)
        if loss_kwh is None:
            record_coverage(code, False, [col], reason="unrecognized_unit")
            continue
        if not (base_kwh and base_kwh > 0):
            skip_reason, denom_cols = _base_denom_skip()
            record_coverage(code, False, [col, *denom_cols], reason=skip_reason)
            continue
        record_coverage(code, True, [col, base_denom_col])
        pct = (loss_kwh / base_kwh) * 100.0
        if pct > cfg[thresh_key]:
            final_sev = "high" if (col == "IL_Pmax" and pct > cfg[thresh_key] * 2.5) else sev
            extra = inverter_label(vc_info,sub0)
            add(code, final_sev, "inverter_limits", f"{col} / EArray", pct, cfg[thresh_key], "%",
                f"{desc} is {pct:.2f}% ({loss_kwh:.1f} kWh), above threshold {cfg[thresh_key]:.2f}%{extra}.",
                f"{col} accounts for {pct:.2f}% of array energy.", [action])

    # --- 3. Shading, Soiling & Grid Curtailment ---
    before = "GlobHrz" if counts.get("GlobHrz") == rows else "GlobInc"
    if all(counts.get(col) == rows for col in (before, "GlobShd")):
        before_shd = _to_kwh_m2(sums[before], units.get(before, ""), step_hours)
        after_shd = _to_kwh_m2(sums["GlobShd"], units.get("GlobShd", ""), step_hours)
        if before_shd is None or after_shd is None:
            record_coverage("SHADING_LOSS_HIGH", False, [c for c, v in ((before, before_shd), ("GlobShd", after_shd)) if v is None], reason="unrecognized_unit")
        elif not (before_shd and before_shd > 0):
            record_coverage("SHADING_LOSS_HIGH", False, [before, "GlobShd"], reason="no_denominator")
        else:
            record_coverage("SHADING_LOSS_HIGH", True, [before, "GlobShd"])
            shd_kwh_m2 = before_shd - after_shd
            pct = shd_kwh_m2 / before_shd * 100.0
            if pct > cfg["shading_loss_max_pct"]:
                pitch_note = f" (FieldType={orient0.get('FieldType')}, Pitch={orient0.get('Pitch')})" if orient0 else ""
                add("SHADING_LOSS_HIGH", "high" if pct > cfg["shading_loss_max_pct"] * 2 else "medium",
                    "shading_soiling_curtailment", f"({before} - GlobShd) / {before}", pct, cfg["shading_loss_max_pct"], "%",
                    f"Near-shading irradiance loss is {pct:.2f}% ({abs(shd_kwh_m2):.1f} kWh/m2){pitch_note}.",
                    "Row pitch too tight (high GCR), steep tilt, or nearby 3D obstacles casting shadows.",
                    ["Increase row pitch (lower GCR), enable backtracking on trackers, or adjust 3D obstacle clearance."])
    else:
        record_coverage("SHADING_LOSS_HIGH", False, [col for col in (before, "GlobShd") if counts.get(col) != rows], reason="missing_column")

    if "ShdElec" not in idx:
        record_coverage("ELECTRICAL_SHADING_HIGH", False, ["ShdElec"], reason="missing_column")
    elif (shd_elec_kwh := _to_kwh(sums["ShdElec"], units.get("ShdElec", ""), step_hours)) is None:
        record_coverage("ELECTRICAL_SHADING_HIGH", False, ["ShdElec"], reason="unrecognized_unit")
    elif not (base_kwh and base_kwh > 0):
        skip_reason, denom_cols = _base_denom_skip()
        record_coverage("ELECTRICAL_SHADING_HIGH", False, ["ShdElec", *denom_cols], reason=skip_reason)
    else:
        record_coverage("ELECTRICAL_SHADING_HIGH", True, ["ShdElec", base_denom_col])
        pct = (abs(shd_elec_kwh) / base_kwh) * 100.0
        if pct > cfg["electrical_shading_max_pct"]:
            add("ELECTRICAL_SHADING_HIGH", "high", "shading_soiling_curtailment", "ShdElec / EArray", pct, cfg["electrical_shading_max_pct"], "%",
                f"Electrical shading mismatch loss ShdElec is {pct:.2f}% ({abs(shd_elec_kwh):.1f} kWh).",
                "Partial shading hits across module strings in module_layout / string wiring.",
                ["Re-group shaded modules onto dedicated strings/MPPTs or switch table orientation (portrait vs landscape)."])

    if "SlgLoss" not in idx:
        record_coverage("SOILING_LOSS_HIGH", False, ["SlgLoss"], reason="missing_column")
    elif (slg_kwh_m2 := _to_kwh_m2(sums["SlgLoss"], units.get("SlgLoss", ""), step_hours)) is None:
        record_coverage("SOILING_LOSS_HIGH", False, ["SlgLoss"], reason="unrecognized_unit")
    elif "GlobInc" in idx and globinc_kwh_m2 is None:
        record_coverage("SOILING_LOSS_HIGH", False, ["SlgLoss", "GlobInc"], reason="unrecognized_unit")
    elif not (globinc_kwh_m2 and globinc_kwh_m2 > 0):
        record_coverage("SOILING_LOSS_HIGH", False, ["SlgLoss", "GlobInc"], reason="no_denominator")
    else:
        record_coverage("SOILING_LOSS_HIGH", True, ["SlgLoss", "GlobInc"])
        pct = (abs(slg_kwh_m2) / globinc_kwh_m2) * 100.0
        if pct > cfg["soiling_loss_max_pct"]:
            add("SOILING_LOSS_HIGH", "medium", "shading_soiling_curtailment", "SlgLoss / GlobInc", pct, cfg["soiling_loss_max_pct"], "%",
                f"Soiling loss is {pct:.2f}%, exceeding {cfg['soiling_loss_max_pct']:.1f}%.",
                "High constant or monthly soiling loss factors configured in .VC0.",
                ["Review soiling_updates in pvsyst_update_variant_parameters."])

    present_curt = [c for c in ("EGrdLim", "EUnused") if c in idx]
    if not present_curt:
        record_coverage("GRID_CURTAILMENT_HIGH", False, ["EGrdLim", "EUnused"], reason="missing_column")
    else:
        curt_col = pre_curt_col if pre_curt_col is not None else present_curt[0]
        curt_kwh = pre_curt_kwh if pre_curt_col is not None else _to_kwh(sums[curt_col], units.get(curt_col, ""), step_hours)
        if curt_kwh is None:
            record_coverage("GRID_CURTAILMENT_HIGH", False, present_curt, reason="unrecognized_unit")
        elif not (base_kwh and base_kwh > 0):
            skip_reason, denom_cols = _base_denom_skip()
            record_coverage("GRID_CURTAILMENT_HIGH", False, [curt_col, *denom_cols], reason=skip_reason)
        else:
            record_coverage("GRID_CURTAILMENT_HIGH", True, [curt_col, base_denom_col])
            pct = (abs(curt_kwh) / base_kwh) * 100.0
            if pct > cfg["curtailment_max_pct"]:
                if grid_limit_context and grid_limit_context["quantity"] == "apparent":
                    hint = (f"Apparent grid limit {grid_limit_context['configured_limit']:g} kVA "
                            f"with cos(phi)={grid_limit_context['cos_phi']:.4f} caps active dispatch at "
                            f"{grid_limit_context['active_dispatch_cap_kw']:.2f} kW "
                            f"(not {grid_limit_context['configured_limit']:g} kW); native EApGrid can "
                            f"legitimately exceed {grid_limit_context['configured_limit']:g} kVA.")
                elif is_zero_export:
                    hint = "Zero-export mode (allow_grid_export=false) curtails PV surplus when local load and battery are saturated."
                else:
                    hint = "Active grid injection limit (PLimGrid) or full battery preventing PV export."
                add("GRID_CURTAILMENT_HIGH", "medium", "shading_soiling_curtailment", f"{curt_col} / EArray", pct, cfg["curtailment_max_pct"], "%",
                    f"Grid limit / unused energy ({curt_col}) is {pct:.2f}% ({abs(curt_kwh):.1f} kWh).", hint,
                    ["Evaluate PeakShaving or larger battery capacity via pvsyst_create_grid_storage_system."])

    # --- 4. Storage & Load Balance ---
    if vc_info is None:
        record_coverage("LOAD_NOT_ENABLED", False, [], reason="missing_vc0")
    else:
        record_coverage("LOAD_NOT_ENABLED", True, [c for c in ("E_User", "E_Solar", "EFrGrid") if c in idx])
    if load_ctx and load_ctx.get("has_pvload") and load_ctx.get("load_flag_enabled") is False:
        e_user_total = _to_kwh(sums["E_User"], units.get("E_User", ""), step_hours) if "E_User" in idx else None
        if not any(c in idx for c in ("E_User", "E_Solar", "EFrGrid")) or (e_user_total is not None and abs(e_user_total) <= 1e-6):
            add("LOAD_NOT_ENABLED", "high", "storage_balance", "root_flags_bit19", 0.0, 1.0, "flag",
                f"Variant embeds PVObject_UserNeeds=pvLoad, but root pvVCalcul.Flags ({load_ctx.get('root_flags')}) has bit 19 ($00080000) clear and no load energy was consumed.",
                "PVsystCLI ignores PVObject_UserNeeds=pvLoad unless root pvVCalcul.Flags sets bit 19 ($00080000).",
                ["Ensure root pvVCalcul.Flags sets bit 19 ($00080000) when binding hourly load (e.g. bind a load manifest on a clean PV-only variant via pvsyst_create_grid_storage_system, or re-create the variant)."])

    if "E_Miss" not in idx:
        record_coverage("UNMET_LOAD_HIGH", False, ["E_Miss"], reason="missing_column")
    else:
        miss_kwh = _to_kwh(sums["E_Miss"], units.get("E_Miss", ""), step_hours)
        user_kwh = _to_kwh(sums["E_User"], units.get("E_User", ""), step_hours) if "E_User" in idx else None
        if miss_kwh is None or ("E_User" in idx and user_kwh is None):
            bad_cols = [c for c, ok in (("E_Miss", miss_kwh is not None), ("E_User", user_kwh is not None or "E_User" not in idx)) if not ok]
            record_coverage("UNMET_LOAD_HIGH", False, bad_cols, reason="unrecognized_unit")
        elif not (user_kwh and user_kwh > 0):
            record_coverage("UNMET_LOAD_HIGH", False, ["E_Miss", "E_User"], reason="no_denominator")
        else:
            record_coverage("UNMET_LOAD_HIGH", True, ["E_Miss", "E_User"])
            pct = (miss_kwh / user_kwh) * 100.0
            if pct > cfg["unmet_load_max_pct"]:
                add("UNMET_LOAD_HIGH", "high" if pct > 25.0 else "medium", "storage_balance", "E_Miss / E_User", pct, cfg["unmet_load_max_pct"], "%",
                    f"Unmet load E_Miss is {pct:.2f}% ({miss_kwh:.1f} / {user_kwh:.1f} kWh).",
                    "Battery capacity, discharge power limit, or PV sizing insufficient for load.",
                    ["Review battery parallel_count, max_discharge_ac_kw, or WeakGrid/PowerShift schedule."])

    active_soc_col = "SOC_End" if "SOC_End" in idx else ("SOC" if "SOC" in idx else None)
    if soc_total > 0 and active_soc_col is not None:
        record_coverage("SOC_PINNED_LOW", True, [active_soc_col])
        record_coverage("SOC_PINNED_HIGH", True, [active_soc_col])
        low_pct, high_pct = (soc_low_count / soc_total) * 100.0, (soc_high_count / soc_total) * 100.0
        if low_pct > cfg["soc_pinned_max_pct"]:
            add("SOC_PINNED_LOW", "medium", "storage_balance", "SOC <= 5%", low_pct, cfg["soc_pinned_max_pct"], "%",
                f"Battery SOC stayed <= 5% for {low_pct:.1f}% of the simulation ({soc_low_count} samples).",
                "Storage is under-charged relative to load or charging strategy is too restrictive.",
                ["Check charging_strategy, max_charge_ac_kw, or PV-to-load ratio."], affected_samples=soc_low_count)
        if high_pct > cfg["soc_pinned_max_pct"]:
            add("SOC_PINNED_HIGH", "medium", "storage_balance", "SOC >= 95%", high_pct, cfg["soc_pinned_max_pct"], "%",
                f"Battery SOC stayed >= 95% for {high_pct:.1f}% of the simulation ({soc_high_count} samples).",
                "Battery rarely discharges (e.g., restrictive discharge window or oversized battery).",
                ["Check discharging_strategy, discharge_start_hour/end_hour, or battery sizing."], affected_samples=soc_high_count)
    else:
        record_coverage("SOC_PINNED_LOW", False, ["SOC_End", "SOC"], reason="missing_column")
        record_coverage("SOC_PINNED_HIGH", False, ["SOC_End", "SOC"], reason="missing_column")

    # --- 5. Time-Series Anomalies ---
    local_use_in_csv = any(col in idx for col in _LOCAL_USE_COLUMNS)
    usable_gen_col = next((col for col in _GENERATION_COLUMNS if counts.get(col, 0) > 0), None)
    if usable_gen_col is None and not has_local_use and not local_use_in_csv and counts.get("E_Grid", 0) > 0:
        usable_gen_col = "E_Grid"
    report_zero_output(add, record_coverage, cfg, idx, units, step_hours, has_local_use, local_use_in_csv,
                       has_planned_unavail, usable_gen_col, zero_out_count, zero_out_stamps, _GENERATION_COLUMNS, _to_w_m2)

    phase_out_col = "EArray" if "EArray" in idx else ("E_Grid" if "E_Grid" in idx else None)
    if "GlobInc" not in idx or phase_out_col is None:
        missing_phase = ([c for c in ("GlobInc",) if c not in idx]
                         + (["EArray", "E_Grid"] if phase_out_col is None else []))
        record_coverage("IRRADIANCE_OUTPUT_PHASE_MISMATCH", False, missing_phase, reason="missing_column")
    elif _to_w_m2(1.0, units.get("GlobInc", ""), step_hours) is None:
        record_coverage("IRRADIANCE_OUTPUT_PHASE_MISMATCH", False, ["GlobInc"], reason="unrecognized_unit")
    elif irrad_hour_den <= 0 or power_hour_den <= 0:
        record_coverage("IRRADIANCE_OUTPUT_PHASE_MISMATCH", False, ["GlobInc", phase_out_col], reason="no_denominator")
    else:
        record_coverage("IRRADIANCE_OUTPUT_PHASE_MISMATCH", True, ["GlobInc", phase_out_col])
    if irrad_hour_den > 0 and power_hour_den > 0:
        irrad_center, power_center = irrad_hour_num / irrad_hour_den, power_hour_num / power_hour_den
        lag = abs(power_center - irrad_center)
        if lag > cfg["phase_lag_max_hours"]:
            add("IRRADIANCE_OUTPUT_PHASE_MISMATCH", "high", "time_series", "solar_centroid_lag", lag, cfg["phase_lag_max_hours"], "hours",
                f"Output solar centroid ({power_center:.2f}h) differs from GlobInc centroid ({irrad_center:.2f}h) by {lag:.2f} hours.",
                "Possible extreme asymmetric shading, tracker stall, or weather/load timestamp shift.",
                ["Inspect the hourly profile in the result CSV and verify MET timezone/LegalTime alignment."])

    counts_by_sev = {"critical": 0, "high": 0, "medium": 0, "info": 0}
    max_sev = "none"
    for item in findings:
        s = item["severity"]
        counts_by_sev[s] += 1
        if SEVERITY_ORDER[s] > SEVERITY_ORDER[max_sev]:
            max_sev = s
    needs_review = SEVERITY_ORDER[max_sev] >= SEVERITY_ORDER["high"]
    return {
        "status": "anomalies_detected" if needs_review else "ok",
        "max_severity": max_sev, "finding_count": len(findings), "counts_by_severity": counts_by_sev,
        "needs_review": needs_review, "rows": rows, "step_minutes": eff_step_min, "is_bifacial": is_bifacial,
        "weighted_pr": round(weighted_pr, 4) if weighted_pr is not None else None,
        **({"storage_pr_metrics": storage_pr_ctx} if storage_pr_ctx is not None else {}),
        **({"invalid_negative_discharge_rows": ebat_neg_rows} if ebat_neg_rows else {}),
        "analyzed_columns": list(headers[1:]), "variant_attribution_used": vc_info is not None,
        "grid_limit_context": grid_limit_context,
        "generation_boundaries": boundaries.summary(cfg["zero_output_irrad_min_w_m2"],step_hours,units),
        "evaluated_rule_count": sum(1 for item in coverage if item["evaluated"]),
        "skipped_rule_count": sum(1 for item in coverage if not item["evaluated"]),
        "coverage": coverage, "findings": findings,
    }


def compact_diagnostics_summary(diag: dict, *, max_findings: int = 5) -> dict:
    """Return a concise diagnostic summary suitable for embedding in high-level workflow results."""
    sorted_findings = sorted(diag.get("findings") or [], key=lambda f: -SEVERITY_ORDER.get(f.get("severity", "info"), 0))
    coverage = diag.get("coverage") or []
    summary = {
        "status": diag["status"], "max_severity": diag["max_severity"],
        "finding_count": diag["finding_count"], "needs_review": diag["needs_review"],
        "evaluated_rule_count": diag.get("evaluated_rule_count", sum(1 for item in coverage if item.get("evaluated"))),
        "skipped_rule_count": diag.get("skipped_rule_count", sum(1 for item in coverage if not item.get("evaluated"))),
        "top_findings": [
            {k: f[k] for k in ("code", "severity", "metric", "observed", "threshold", "unit", "message", "recommended_actions")}
            for f in sorted_findings[:max_findings]
        ],
    }
    if diag.get("generation_boundaries"):
        summary["generation_boundaries"] = diag["generation_boundaries"]
    if diag.get("issues"):
        summary["issues"] = list(diag["issues"])
    return summary


def diagnose_standalone(balance: dict[str, float], *, target_lol_pct: float = 5.0, has_genset: bool = False) -> dict:
    """Evaluate off-grid Stand-Alone PV+BESS (+ optional Genset) health & sizing diagnostics."""
    findings: list[dict] = []

    def add(code: str, severity: str, metric: str, observed: float, threshold: float, unit: str, message: str, action: str) -> None:
        findings.append({
            "code": code, "severity": severity, "category": "stand_alone_offgrid", "metric": metric,
            "observed": round(observed, 4), "threshold": round(threshold, 4), "unit": unit,
            "message": message, "recommended_actions": [action],
        })

    e_user, e_miss = float(balance.get("e_user_kwh", 0.0)), float(balance.get("e_missing_kwh", 0.0))
    e_avail, e_unused = float(balance.get("e_avail_kwh", 0.0)), float(balance.get("e_unused_kwh", 0.0))
    e_bkup, t_lol = float(balance.get("e_backup_kwh", 0.0)), float(balance.get("t_lol_hours", 0.0))
    lol_pct, soc_mean = float(balance.get("lol_pct", 0.0)), float(balance.get("soc_mean", 0.0))
    bkup_h = float(balance.get("backup_runtime_hours", 0.0))

    if lol_pct > target_lol_pct or e_miss > 0.0:
        sev = "high" if lol_pct > max(target_lol_pct, 2.0) else "medium"
        add("STANDALONE_LOL_HIGH", sev, "lol_pct", lol_pct, target_lol_pct, "%",
            f"Off-grid Loss of Load is {lol_pct:.2f}% ({t_lol:.1f} h/yr, missing {e_miss:.1f} kWh vs target {target_lol_pct:.1f}%).",
            "Increase PV array strings, expand battery parallel strings (n_batt_parall), or enable a backup .GEN generator.")
    if e_avail > 0.0 and (unused_pct := (e_unused / e_avail) * 100.0) > 25.0:
        add("STANDALONE_UNUSED_ENERGY_HIGH", "medium", "EUnused / E_Avail", unused_pct, 25.0, "%",
            f"Unused/curtailed PV energy is {unused_pct:.1f}% ({e_unused:.1f} kWh) due to full battery.",
            "Increase battery bank storage capacity or add daytime deferrable loads.")
    if 0.0 < soc_mean < 0.45:
        add("STANDALONE_SOC_LOW", "medium", "SOCmean", soc_mean * 100.0, 45.0, "%",
            f"Mean annual battery SOC is low ({soc_mean * 100.0:.1f}%), accelerating battery degradation.",
            "Increase PV nominal power or raise backup generator start threshold (v_bkup_encl).")
    if has_genset and e_user > 0.0:
        bkup_share_pct = (e_bkup / e_user) * 100.0
        if bkup_share_pct > 25.0 or bkup_h > 1500.0:
            add("STANDALONE_GENSET_RELIANCE_HIGH", "medium", "E_BkUp / E_User", bkup_share_pct, 25.0, "%",
                f"Backup generator supplies {bkup_share_pct:.1f}% of load ({e_bkup:.1f} kWh, {bkup_h:.1f} h/yr), increasing fuel OPEX.",
                "Upsize PV array and battery bank to improve solar fraction and cut diesel consumption.")

    counts = {sev: 0 for sev in SEVERITY_ORDER}
    for f in findings:
        counts[f["severity"]] += 1
    max_sev = max((f["severity"] for f in findings), key=lambda s: SEVERITY_ORDER[s], default="none")
    needs_review = any(f["severity"] in ("critical", "high", "medium") for f in findings)
    return {
        "status": "anomalies_detected" if needs_review else "ok",
        "max_severity": max_sev, "finding_count": len(findings),
        "counts_by_severity": counts, "needs_review": needs_review, "findings": findings,
    }
